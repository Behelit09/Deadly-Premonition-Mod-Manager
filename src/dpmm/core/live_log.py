"""Live game log tailing, process telemetry, and Win32 OutputDebugString capture."""

from __future__ import annotations

import ctypes
import queue
import re
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

import psutil

from dpmm.core.pe_patcher import is_laa_patched

LogSeverity = Literal["INFO", "WARN", "ERR", "DBG"]
LogSourceCategory = Literal["All", "DebugOutput", "DXVK", "ReShade", "CrashASI", "Manager"]

_TARGET_EXE_NAMES = ("dp.exe", "dplauncher.exe")
_HOOK_SUFFIXES = (".asi", "winmm.dll", "d3d9.dll", "reshade32.dll", "dp_debug_core.dll", "dp_debug_core.live.dll")
_LEADING_TIME_RE = re.compile(r"^\[?(\d{2}:\d{2}:\d{2}(?:\.\d{1,3})?)\]?\s*")
_ERR_RE = re.compile(
    r"\b(?:error|err|fatal|exception|crash(?:ed)?|access violation|segfault|unhandled|failed to)\b|0xc000[0-9a-f]{4}",
    re.IGNORECASE,
)
_WARN_RE = re.compile(
    r"\b(?:warn(?:ing)?|missing|not found|deprecated|unable to|failed|retry)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class LogEntry:
    timestamp: str
    source: str
    category: LogSourceCategory
    severity: LogSeverity
    text: str

    def formatted(self) -> str:
        return f"[{self.timestamp}] [{self.source}] [{self.severity}] {self.text}"


@dataclass(frozen=True, slots=True)
class GameProcessSnapshot:
    running: bool
    pid: int | None = None
    exe_name: str = ""
    uptime_seconds: float = 0.0
    cpu_percent: float = 0.0
    rss_mb: float = 0.0
    commit_mb: float = 0.0
    laa_limit_mb: int = 2048
    threads: int = 0
    loaded_hooks: tuple[str, ...] = ()
    status_note: str = "Waiting for DP.exe"


def _now_timestamp() -> str:
    return datetime.now().strftime("%H:%M:%S")


def classify_source_and_severity(source_name: str, line: str) -> tuple[LogSourceCategory, LogSeverity]:
    low_src = source_name.casefold()
    if low_src == "debugoutput":
        category: LogSourceCategory = "DebugOutput"
    elif "d3d9" in low_src or "dxvk" in low_src:
        category = "DXVK"
    elif "reshade" in low_src:
        category = "ReShade"
    elif low_src in ("process", "manager"):
        category = "Manager"
    else:
        category = "CrashASI"

    if _ERR_RE.search(line):
        severity: LogSeverity = "ERR"
    elif _WARN_RE.search(line):
        severity = "WARN"
    elif category == "DebugOutput":
        severity = "DBG"
    else:
        severity = "INFO"

    return category, severity


def _make_entry(source: str, raw_line: str) -> LogEntry | None:
    stripped = raw_line.strip()
    if not stripped:
        return None
    ts = _now_timestamp()
    match = _LEADING_TIME_RE.match(stripped)
    if match:
        ts = match.group(1)
        body = stripped[match.end() :].strip() or stripped
    else:
        body = stripped
    category, severity = classify_source_and_severity(source, body)
    return LogEntry(timestamp=ts, source=source, category=category, severity=severity, text=body)


def discover_game_log_files(game_dir: Path | None) -> list[Path]:
    """Return ordered game, DXVK, ReShade, debug, and crash log files under *game_dir*."""
    if game_dir is None or not game_dir.is_dir():
        return []

    found: list[Path] = []
    seen: set[Path] = set()

    def _add(p: Path) -> None:
        try:
            rp = p.resolve()
        except OSError:
            return
        if p.is_file() and rp not in seen:
            seen.add(rp)
            found.append(p)

    for pattern in ("*.log",):
        for p in sorted(game_dir.glob(pattern)):
            if p.name.casefold() != "update.log":
                _add(p)

    for sub_dir in (game_dir / "dp_debug", game_dir / "scripts", game_dir / "scripts" / "CrashLogs"):
        if sub_dir.is_dir():
            for p in sorted(sub_dir.glob("*.log")):
                _add(p)

    crash_dir = game_dir / "scripts" / "CrashLogs"
    if crash_dir.is_dir():
        crashes = sorted(
            (p for p in crash_dir.glob("crash_*.txt") if p.is_file()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if crashes:
            _add(crashes[0])

    return found


class GameLogTailer:
    """Incrementally tail active game/mod log files and handle truncation on restart."""

    def __init__(self, game_dir: Path | None = None) -> None:
        self._game_dir: Path | None = Path(game_dir) if game_dir is not None else None
        self._offsets: dict[Path, int] = {}
        self._partials: dict[Path, str] = {}

    def set_game_dir(self, game_dir: Path | None) -> None:
        resolved = Path(game_dir).resolve() if game_dir is not None else None
        current = self._game_dir.resolve() if self._game_dir is not None else None
        if resolved != current:
            self._game_dir = Path(game_dir) if game_dir is not None else None
            self._offsets.clear()
            self._partials.clear()

    def initial_tail(self, max_lines_per_file: int = 120) -> list[LogEntry]:
        """Read the tail of existing log files and arm incremental byte offsets."""
        entries: list[LogEntry] = []
        self._offsets.clear()
        self._partials.clear()
        for path in discover_game_log_files(self._game_dir):
            try:
                size = path.stat().st_size
                read_start = max(0, size - 65536)
                with path.open("rb") as fh:
                    fh.seek(read_start)
                    chunk = fh.read(size - read_start)
                self._offsets[path] = size
            except OSError:
                continue

            text = chunk.decode("utf-8", errors="replace")
            lines = text.splitlines()
            if read_start > 0 and lines:
                lines = lines[1:]
            for line in lines[-max_lines_per_file:]:
                entry = _make_entry(path.name, line)
                if entry is not None:
                    entries.append(entry)
        return entries

    def poll(self) -> list[LogEntry]:
        """Read newly appended lines across all tracked and newly created log files."""
        entries: list[LogEntry] = []
        for path in discover_game_log_files(self._game_dir):
            try:
                size = path.stat().st_size
            except OSError:
                continue

            prev = self._offsets.get(path)
            if prev is None:
                prev = 0
            elif size < prev:
                prev = 0
                self._partials.pop(path, None)

            if size == prev:
                continue

            try:
                with path.open("rb") as fh:
                    fh.seek(prev)
                    chunk = fh.read(size - prev)
                self._offsets[path] = prev + len(chunk)
            except OSError:
                continue

            decoded = self._partials.pop(path, "") + chunk.decode("utf-8", errors="replace")
            if not decoded:
                continue

            ends_with_nl = decoded.endswith(("\n", "\r"))
            lines = decoded.splitlines()
            if not ends_with_nl and lines:
                self._partials[path] = lines.pop()

            for line in lines:
                entry = _make_entry(path.name, line)
                if entry is not None:
                    entries.append(entry)
        return entries


class GameProcessTracker:
    """Monitor DP.exe / DPLauncher.exe lifecycle, memory/LAA headroom, and loaded hooks."""

    def __init__(self, game_dir: Path | None = None) -> None:
        self._game_dir: Path | None = Path(game_dir) if game_dir is not None else None
        self._laa_limit_mb: int = self._detect_laa_limit(self._game_dir)
        self._last_pid: int | None = None
        self._last_exe_name: str = ""
        self._tracked_proc: psutil.Process | None = None
        self._last_maps_check: float = 0.0
        self._cached_hooks: tuple[str, ...] = ()

    @staticmethod
    def _detect_laa_limit(game_dir: Path | None) -> int:
        if game_dir is None:
            return 2048
        exe = game_dir / "DP.exe"
        if not exe.is_file():
            return 2048
        try:
            return 4096 if is_laa_patched(exe) else 2048
        except (OSError, ValueError):
            return 2048

    def set_game_dir(self, game_dir: Path | None) -> None:
        resolved = Path(game_dir).resolve() if game_dir is not None else None
        current = self._game_dir.resolve() if self._game_dir is not None else None
        if resolved != current:
            self._game_dir = Path(game_dir) if game_dir is not None else None
            self._laa_limit_mb = self._detect_laa_limit(self._game_dir)

    def refresh_laa_limit(self) -> None:
        self._laa_limit_mb = self._detect_laa_limit(self._game_dir)

    @property
    def active_pids(self) -> set[int]:
        return {self._last_pid} if self._last_pid is not None else set()

    def _find_target_process(self) -> psutil.Process | None:
        if self._tracked_proc is not None:
            try:
                if self._tracked_proc.is_running() and (self._tracked_proc.name() or "").casefold() in _TARGET_EXE_NAMES:
                    return self._tracked_proc
            except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
                self._tracked_proc = None

        candidates: dict[str, psutil.Process] = {}
        for proc in psutil.process_iter(["pid", "name"]):
            try:
                name = (proc.info.get("name") or "").casefold()
            except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
                continue
            if name in _TARGET_EXE_NAMES and name not in candidates:
                candidates[name] = proc
                if name == "dp.exe":
                    break

        chosen = candidates.get("dp.exe") or candidates.get("dplauncher.exe")
        if chosen is not None:
            try:
                chosen.cpu_percent(interval=None)
            except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
                pass
        self._tracked_proc = chosen
        return chosen

    def _scan_loaded_hooks(self, proc: psutil.Process, now: float) -> tuple[str, ...]:
        if now - self._last_maps_check < 3.0 and self._cached_hooks:
            return self._cached_hooks
        self._last_maps_check = now
        hooks: list[str] = []
        seen: set[str] = set()
        try:
            for mmap in proc.memory_maps():
                p = Path(mmap.path)
                low = p.name.casefold()
                if any(low.endswith(sfx) for sfx in _HOOK_SUFFIXES) and low not in seen:
                    seen.add(low)
                    hooks.append(p.name)
        except (psutil.NoSuchProcess, psutil.AccessDenied, AttributeError, NotImplementedError, OSError):
            return self._cached_hooks
        hooks.sort(key=str.casefold)
        self._cached_hooks = tuple(hooks)
        return self._cached_hooks

    def poll(self) -> tuple[GameProcessSnapshot, list[LogEntry]]:
        """Sample game process state and emit lifecycle attach/exit events."""
        events: list[LogEntry] = []
        proc = self._find_target_process()
        if proc is None:
            if self._last_pid is not None:
                events.append(
                    LogEntry(
                        timestamp=_now_timestamp(),
                        source="Process",
                        category="Manager",
                        severity="INFO",
                        text=f"{self._last_exe_name or 'DP.exe'} (PID {self._last_pid}) exited.",
                    )
                )
                self._last_pid = None
                self._last_exe_name = ""
                self._cached_hooks = ()
            return (
                GameProcessSnapshot(
                    running=False,
                    laa_limit_mb=self._laa_limit_mb,
                    status_note="Waiting for DP.exe...",
                ),
                events,
            )

        try:
            pid = proc.pid
            exe_name = proc.name()
            now = time.time()
            uptime = max(0.0, now - proc.create_time())
            cpu = proc.cpu_percent(interval=None)
            mem = proc.memory_info()
            rss_mb = mem.rss / (1024 * 1024)
            commit_raw = getattr(mem, "private", getattr(mem, "vms", mem.rss))
            commit_mb = commit_raw / (1024 * 1024)
            threads = proc.num_threads()
            hooks = self._scan_loaded_hooks(proc, time.monotonic())
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            self._tracked_proc = None
            return (
                GameProcessSnapshot(
                    running=False,
                    laa_limit_mb=self._laa_limit_mb,
                    status_note="Waiting for DP.exe...",
                ),
                events,
            )

        if pid != self._last_pid:
            self._last_pid = pid
            self._last_exe_name = exe_name
            self._laa_limit_mb = self._detect_laa_limit(self._game_dir)
            events.append(
                LogEntry(
                    timestamp=_now_timestamp(),
                    source="Process",
                    category="Manager",
                    severity="INFO",
                    text=(
                        f"Attached to {exe_name} (PID {pid}) — "
                        f"32-bit limit {self._laa_limit_mb} MB"
                    ),
                )
            )

        ratio = commit_mb / max(1, self._laa_limit_mb)
        note = "High 32-bit memory (>85%)" if ratio >= 0.85 else "Running smoothly"
        snap = GameProcessSnapshot(
            running=True,
            pid=pid,
            exe_name=exe_name,
            uptime_seconds=uptime,
            cpu_percent=cpu,
            rss_mb=rss_mb,
            commit_mb=commit_mb,
            laa_limit_mb=self._laa_limit_mb,
            threads=threads,
            loaded_hooks=hooks,
            status_note=note,
        )
        return snap, events


class Win32DebugStringListener:
    """Capture live OutputDebugString messages from DBWIN_BUFFER on Windows."""

    def __init__(self) -> None:
        self._queue: queue.Queue[tuple[int, str]] = queue.Queue(maxsize=2000)
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self.available: bool = False
        self.unavailable_reason: str = ""

    def start(self) -> bool:
        if sys.platform != "win32":
            self.available = False
            self.unavailable_reason = "OutputDebugString capture is Windows-only."
            return False
        if self._thread is not None and self._thread.is_alive():
            return self.available

        self._stop_event.clear()
        ready_probe = threading.Event()
        self._thread = threading.Thread(
            target=self._run_loop,
            args=(ready_probe,),
            name="dpmm-dbwin-listener",
            daemon=True,
        )
        self._thread.start()
        ready_probe.wait(timeout=0.5)
        return self.available

    def _run_loop(self, ready_probe: threading.Event) -> None:
        k32 = ctypes.windll.kernel32
        buffer_ready = k32.CreateEventW(None, False, False, "Local\\DBWIN_BUFFER_READY")
        if not buffer_ready:
            self.available = False
            self.unavailable_reason = "Could not create DBWIN_BUFFER_READY event."
            ready_probe.set()
            return
        already_held = k32.GetLastError() == 183  # ERROR_ALREADY_EXISTS
        if already_held:
            k32.CloseHandle(buffer_ready)
            self.available = False
            self.unavailable_reason = "Another debugger/DebugView is already capturing OutputDebugString."
            ready_probe.set()
            return

        data_ready = k32.CreateEventW(None, False, False, "Local\\DBWIN_DATA_READY")
        mapping = k32.CreateFileMappingW(ctypes.c_void_p(-1), None, 0x04, 0, 4096, "Local\\DBWIN_BUFFER")
        view = k32.MapViewOfFile(mapping, 0x0004, 0, 0, 4096) if mapping else None

        if not data_ready or not mapping or not view:
            if view:
                k32.UnmapViewOfFile(view)
            if mapping:
                k32.CloseHandle(mapping)
            if data_ready:
                k32.CloseHandle(data_ready)
            k32.CloseHandle(buffer_ready)
            self.available = False
            self.unavailable_reason = "DBWIN shared buffer could not be mapped."
            ready_probe.set()
            return

        self.available = True
        ready_probe.set()
        try:
            while not self._stop_event.is_set():
                k32.SetEvent(buffer_ready)
                wait_rc = k32.WaitForSingleObject(data_ready, 150)
                if wait_rc != 0:
                    continue
                raw = ctypes.string_at(view, 4096)
                pid = int.from_bytes(raw[:4], "little", signed=False)
                msg_bytes = raw[4:].split(b"\x00", 1)[0]
                text = msg_bytes.decode("utf-8", errors="replace").strip()
                if text:
                    try:
                        self._queue.put_nowait((pid, text))
                    except queue.Full:
                        try:
                            self._queue.get_nowait()
                            self._queue.put_nowait((pid, text))
                        except queue.Empty:
                            pass
        finally:
            k32.UnmapViewOfFile(view)
            k32.CloseHandle(mapping)
            k32.CloseHandle(data_ready)
            k32.CloseHandle(buffer_ready)

    def drain(self, allowed_pids: set[int] | None = None) -> list[LogEntry]:
        entries: list[LogEntry] = []
        while True:
            try:
                pid, text = self._queue.get_nowait()
            except queue.Empty:
                break
            if allowed_pids is not None and pid not in allowed_pids:
                continue
            entry = _make_entry("DebugOutput", text)
            if entry is not None:
                entries.append(entry)
        return entries

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=0.5)
        self._thread = None
