"""Deadly Premonition: The Director's Cut installation detection and validation."""

from __future__ import annotations

import re
from pathlib import Path

try:
    import winreg
except ImportError:  # pragma: no cover - non-Windows fallback
    winreg = None  # type: ignore[assignment]

DEFAULT_STEAM_ROOTS: tuple[Path, ...] = (
    Path(r"C:\Program Files (x86)\Steam"),
    Path(r"C:\Program Files\Steam"),
)

DEFAULT_GAME_CANDIDATES: tuple[Path, ...] = (
    Path(r"C:\Program Files (x86)\Steam\steamapps\common\Deadly Premonition The Director's Cut"),
    Path(r"C:\Program Files\Steam\steamapps\common\Deadly Premonition The Director's Cut"),
    Path(r"C:\GOG Games\Deadly Premonition"),
    Path(r"C:\GOG Games\Deadly Premonition - The Director's Cut"),
    Path(r"C:\Program Files (x86)\GOG Galaxy\Games\Deadly Premonition"),
    Path(r"C:\Program Files (x86)\GOG.com\Deadly Premonition"),
)

_STEAM_APP_DIR_NAME = "Deadly Premonition The Director's Cut"
_GOG_GAME_ID = "1207659227"
_VDF_PATH_RE = re.compile(r'"path"[ \t]+"([^"\r\n]+)"', re.IGNORECASE)
_VDF_LEGACY_LIB_RE = re.compile(r'^[ \t]*"\d+"[ \t]+"([^"\r\n]+)"', re.MULTILINE)


def validate_game_dir(path: Path | str) -> bool:
    """Return True iff *path* is an existing directory containing a DP.exe file."""
    if not path:
        return False
    if isinstance(path, str) and not path.strip():
        return False
    try:
        candidate = Path(path)
        if not candidate.parts:
            return False
        return (candidate / "DP.exe").is_file()
    except (OSError, ValueError):
        return False


def _read_reg_sz(root: int, subkey: str, value_name: str) -> str | None:
    if winreg is None:
        return None
    try:
        key = winreg.OpenKey(root, subkey, 0, winreg.KEY_READ)
    except OSError:
        return None
    try:
        value, _reg_type = winreg.QueryValueEx(key, value_name)
    except OSError:
        return None
    finally:
        try:
            winreg.CloseKey(key)
        except OSError:
            pass

    if isinstance(value, str):
        cleaned = value.strip()
        return cleaned or None
    return None


def _parse_library_folders_vdf(vdf_path: Path) -> list[Path]:
    """Extract library folder paths from Steam's libraryfolders.vdf, ignoring corrupt data."""
    try:
        text = vdf_path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return []

    if not text or "\x00" in text:
        return []

    libraries: list[Path] = []
    seen: set[str] = set()
    for pattern in (_VDF_PATH_RE, _VDF_LEGACY_LIB_RE):
        for raw_match in pattern.findall(text):
            unescaped = raw_match.replace("\\\\", "\\").strip()
            if not unescaped or "\x00" in unescaped:
                continue
            try:
                lib_path = Path(unescaped)
            except (OSError, ValueError):
                continue
            if not lib_path.is_absolute():
                continue
            key = unescaped.casefold()
            if key in seen:
                continue
            seen.add(key)
            libraries.append(lib_path)
    return libraries


def _steam_candidates() -> list[Path]:
    roots: list[Path] = []
    seen_roots: set[str] = set()

    def _add_root(raw: Path | str | None) -> None:
        if not raw:
            return
        text = str(raw).strip()
        if not text:
            return
        norm = text.rstrip("\\/").casefold()
        if norm in seen_roots:
            return
        seen_roots.add(norm)
        roots.append(Path(text))

    if winreg is not None:
        for hive, subkey, value_name in (
            (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath"),
            (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "InstallPath"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Valve\Steam", "InstallPath"),
        ):
            _add_root(_read_reg_sz(hive, subkey, value_name))

    for default_root in DEFAULT_STEAM_ROOTS:
        _add_root(default_root)

    candidates: list[Path] = []
    seen_libs: set[str] = set()

    def _add_library(lib_path: Path) -> None:
        norm = str(lib_path).rstrip("\\/").casefold()
        if norm in seen_libs:
            return
        seen_libs.add(norm)
        candidates.append(lib_path / "steamapps" / "common" / _STEAM_APP_DIR_NAME)

    for root in roots:
        _add_library(root)
        for lib in _parse_library_folders_vdf(root / "steamapps" / "libraryfolders.vdf"):
            _add_library(lib)

    return candidates


def _gog_candidates() -> list[Path]:
    if winreg is None:
        return []

    candidates: list[Path] = []
    seen: set[str] = set()

    def _add_candidate(path: Path | None) -> None:
        if path is None:
            return
        norm = str(path).rstrip("\\/").casefold()
        if not norm or norm in seen:
            return
        seen.add(norm)
        candidates.append(path)

    def _inspect_gog_game_key(subkey: str) -> None:
        game_name = _read_reg_sz(winreg.HKEY_LOCAL_MACHINE, subkey, "gameName") or ""
        is_dp_id = subkey.rstrip("\\").endswith(f"\\{_GOG_GAME_ID}")
        if not is_dp_id and "deadly premonition" not in game_name.casefold():
            return
        reg_path = _read_reg_sz(winreg.HKEY_LOCAL_MACHINE, subkey, "path")
        if reg_path:
            _add_candidate(Path(reg_path))
        reg_exe = _read_reg_sz(winreg.HKEY_LOCAL_MACHINE, subkey, "exe")
        if reg_exe:
            _add_candidate(Path(reg_exe).parent)

    for base in (r"SOFTWARE\WOW6432Node\GOG.com\Games", r"SOFTWARE\GOG.com\Games"):
        _inspect_gog_game_key(f"{base}\\{_GOG_GAME_ID}")
        try:
            parent_key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, base, 0, winreg.KEY_READ)
        except OSError:
            continue
        try:
            idx = 0
            while True:
                try:
                    child = winreg.EnumKey(parent_key, idx)
                except OSError:
                    break
                idx += 1
                _inspect_gog_game_key(f"{base}\\{child}")
        finally:
            try:
                winreg.CloseKey(parent_key)
            except OSError:
                pass

    return candidates


def detect_game_dir(extra_candidates: list[Path] | None = None) -> Path | None:
    """Locate a valid Deadly Premonition installation directory, or return None."""
    if extra_candidates:
        for cand in extra_candidates:
            if validate_game_dir(cand):
                return Path(cand)

    for cand in _steam_candidates():
        if validate_game_dir(cand):
            return cand

    for cand in _gog_candidates():
        if validate_game_dir(cand):
            return cand

    for cand in DEFAULT_GAME_CANDIDATES:
        if validate_game_dir(cand):
            return Path(cand)

    return None
