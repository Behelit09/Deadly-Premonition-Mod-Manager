"""Unit tests for dpmm.core.live_log."""

from __future__ import annotations

import struct
from pathlib import Path

import pytest

from dpmm.core import live_log
from dpmm.core.live_log import (
    GameLogTailer,
    GameProcessTracker,
    Win32DebugStringListener,
    classify_source_and_severity,
    discover_game_log_files,
)
from dpmm.core.pe_patcher import apply_4gb_patch


def _make_pe32_bytes() -> bytes:
    buf = bytearray(0x200)
    buf[0:2] = b"MZ"
    pe_off = 0x80
    struct.pack_into("<I", buf, 0x3C, pe_off)
    buf[pe_off : pe_off + 4] = b"PE\x00\x00"
    struct.pack_into("<H", buf, pe_off + 20, 0xE0)
    struct.pack_into("<H", buf, pe_off + 24, 0x010B)
    return bytes(buf)


def test_classify_source_and_severity() -> None:
    assert classify_source_and_severity("DP_d3d9.log", "warn: OpenVR missing") == ("DXVK", "WARN")
    assert classify_source_and_severity("ReShade.log", "ERROR | Failed to compile effect") == ("ReShade", "ERR")
    assert classify_source_and_severity("CrashLogger.log", "Exception 0xC0000005") == ("CrashASI", "ERR")
    assert classify_source_and_severity("DebugOutput", "NPC state=walk") == ("DebugOutput", "DBG")
    assert classify_source_and_severity("Process", "Attached to DP.exe") == ("Manager", "INFO")


def test_discover_and_tail_game_logs_with_partial_and_truncation(tmp_path: Path) -> None:
    gdir = tmp_path / "game"
    (gdir / "dp_debug").mkdir(parents=True)
    (gdir / "scripts" / "CrashLogs").mkdir(parents=True)

    (gdir / "update.log").write_text("installer line\n", encoding="utf-8")
    dxvk_log = gdir / "DP_d3d9.log"
    dxvk_log.write_text("info: DXVK v2.5\n", encoding="utf-8")
    rs_log = gdir / "ReShade.log"
    rs_log.write_text("INFO | Initializing ReShade\n", encoding="utf-8")
    dbg_log = gdir / "dp_debug" / "dp_debug.log"
    dbg_log.write_text("[05:16:07.387] Attached\n", encoding="utf-8")
    crash_old = gdir / "scripts" / "CrashLogs" / "crash_1.txt"
    crash_new = gdir / "scripts" / "CrashLogs" / "crash_2.txt"
    crash_old.write_text("old crash\n", encoding="utf-8")
    crash_new.write_text("FATAL: Access violation at 0x005E1F3D\n", encoding="utf-8")

    discovered = [p.name for p in discover_game_log_files(gdir)]
    assert "update.log" not in discovered
    assert "DP_d3d9.log" in discovered
    assert "ReShade.log" in discovered
    assert "dp_debug.log" in discovered
    assert "crash_2.txt" in discovered

    tailer = GameLogTailer(gdir)
    init_entries = tailer.initial_tail(max_lines_per_file=50)
    assert any(e.source == "DP_d3d9.log" and "DXVK v2.5" in e.text for e in init_entries)
    assert any(e.source == "crash_2.txt" and e.severity == "ERR" for e in init_entries)
    assert tailer.poll() == []

    # Append partial line without newline, then finish it
    with dxvk_log.open("a", encoding="utf-8") as fh:
        fh.write("warn: partial_")
    assert tailer.poll() == []
    with dxvk_log.open("a", encoding="utf-8") as fh:
        fh.write("line\n")
    appended = tailer.poll()
    assert len(appended) == 1
    assert appended[0].severity == "WARN"
    assert appended[0].text == "warn: partial_line"

    # Simulate game restart overwriting DXVK log with shorter content
    dxvk_log.write_text("info: Fresh session\n", encoding="utf-8")
    restarted = tailer.poll()
    assert len(restarted) == 1
    assert "Fresh session" in restarted[0].text


def test_game_process_tracker_lifecycle_and_laa_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gdir = tmp_path / "game"
    gdir.mkdir()
    (gdir / "DP.exe").write_bytes(_make_pe32_bytes())
    apply_4gb_patch(gdir / "DP.exe")

    tracker = GameProcessTracker(gdir)
    assert tracker._laa_limit_mb == 4096

    class _Mem:
        rss = 3600 * 1024 * 1024
        private = 3600 * 1024 * 1024

    class _MMap:
        def __init__(self, path: str) -> None:
            self.path = path

    state: dict[str, bool] = {"running": True}

    class _FakeProc:
        pid = 4321
        info = {"pid": 4321, "name": "DP.exe"}

        def name(self) -> str:
            return "DP.exe"

        def is_running(self) -> bool:
            return state["running"]

        def create_time(self) -> float:
            return 1000.0

        def cpu_percent(self, interval=None) -> float:
            return 18.5

        def memory_info(self) -> _Mem:
            return _Mem()

        def num_threads(self) -> int:
            return 9

        def memory_maps(self):
            return [_MMap(r"C:\Game\winmm.dll"), _MMap(r"C:\Game\scripts\ZachFix.asi")]

    monkeypatch.setattr(live_log.psutil, "process_iter", lambda attrs=None: [_FakeProc()] if state["running"] else [])
    monkeypatch.setattr(live_log.time, "time", lambda: 1065.0)

    snap1, ev1 = tracker.poll()
    assert snap1.running is True
    assert snap1.pid == 4321
    assert snap1.laa_limit_mb == 4096
    assert "High 32-bit memory" in snap1.status_note
    assert snap1.loaded_hooks == ("winmm.dll", "ZachFix.asi")
    assert len(ev1) == 1 and "Attached to DP.exe" in ev1[0].text

    state["running"] = False
    snap2, ev2 = tracker.poll()
    assert snap2.running is False
    assert len(ev2) == 1 and "exited" in ev2[0].text


def test_dbwin_listener_drain_filters_by_pid() -> None:
    listener = Win32DebugStringListener()
    listener._queue.put((100, "Ignore unrelated app"))
    listener._queue.put((4321, "ERROR: Game hook fault"))
    entries = listener.drain(allowed_pids={4321})
    assert len(entries) == 1
    assert entries[0].category == "DebugOutput"
    assert entries[0].severity == "ERR"
    assert entries[0].text == "ERROR: Game hook fault"
