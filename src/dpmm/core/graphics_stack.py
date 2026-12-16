"""Graphics stack services: ASI Loader, ReShade 32-bit, ZachFix setup, DX9/Vulkan DXVK, HKCU Vulkan layer, and game launcher."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Literal

try:
    import winreg
except ImportError:  # pragma: no cover - non-Windows fallback
    winreg = None  # type: ignore[assignment]

from dpmm.config import ManagerConfig, ModEntry, save_config
from dpmm.core.archive_importer import SecurityError, import_archive
from dpmm.core.deployer import restore_vanilla
from dpmm.core.github_client import GitHubClient, ReleaseAsset
from dpmm.core.pe_patcher import is_laa_patched, revert_4gb_patch
from dpmm.paths import AppPaths

ASI_LOADER_REPO = "ThirteenAG/Ultimate-ASI-Loader"
DXVK_REPO = "doitsujin/dxvk"
ZACHFIX_REPO = "h714je/ZachFix"
VULKAN_IMPLICIT_LAYERS_SUBKEY = r"Software\WOW6432Node\Khronos\Vulkan\ImplicitLayers"
VULKAN_IMPLICIT_LAYERS_HKCU_SUBKEY = r"Software\Khronos\Vulkan\ImplicitLayers"

_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_RESHADE_EXE_RE = re.compile(r"^reshade_setup_.*\.exe$", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class ReShadeSource:
    path: Path
    kind: Literal["sfx_exe", "dll"]


@dataclass(frozen=True, slots=True)
class ReShadeArtifacts:
    dll_path: Path
    json_path: Path | None


@dataclass(frozen=True, slots=True)
class GraphicsStatus:
    api: Literal["dx9", "vulkan"]
    reshade_active: bool
    hkcu_layer_registered: bool
    d3d9_path: Path | None
    reshade_dll_path: Path | None
    reshade_json_path: Path | None
    warnings: list[str] = field(default_factory=list)


@dataclass
class FullCleanupReport:
    removed_files: list[str] = field(default_factory=list)
    removed_dirs: list[str] = field(default_factory=list)
    restored_files: list[str] = field(default_factory=list)
    reverted_4gb_patch: bool = False
    unregistered_vulkan_layer: bool = False
    warnings: list[str] = field(default_factory=list)


_CLEANUP_GAME_FILES = (
    "winmm.dll",
    "d3d9.dll",
    "ReShade32.dll",
    "ReShade32.json",
    "ReShade.ini",
    "ReShade.log",
    "DP_d3d9.log",
    "DPLauncher_d3d9.log",
    "DP.dxvk-cache",
    "DPLauncher.dxvk-cache",
)
_CLEANUP_EMPTY_DIRS = (
    Path("ZachFix") / "textures" / "override",
    Path("ZachFix") / "textures",
    Path("ZachFix") / "glyphs",
    Path("ZachFix"),
    Path("scripts"),
)


def _atomic_write_bytes(dst: Path, payload: bytes) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=dst.parent,
            prefix=".tmp_gfx_",
            delete=False,
        ) as fh:
            tmp_path = fh.name
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, dst)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _atomic_copy_file(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=dst.parent,
            prefix=".tmp_gfx_",
            delete=False,
        ) as fh:
            tmp_path = fh.name
        shutil.copy2(src, tmp_path)
        os.replace(tmp_path, dst)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _validate_archive_member_path(raw: str) -> PurePosixPath | None:
    if "\x00" in raw:
        raise SecurityError("Null byte in archive member path")
    if raw.startswith(("/", "\\")) or _DRIVE_RE.match(raw):
        raise SecurityError(f"Unsafe absolute path in archive: {raw!r}")
    parts = [part for part in raw.replace("\\", "/").split("/") if part not in ("", ".")]
    for part in parts:
        if part == ".." or part.rstrip(". ") == "":
            raise SecurityError(f"Path traversal in archive: {raw!r}")
    if not parts:
        return None
    return PurePosixPath(*parts)


def _is_zip_symlink(info: zipfile.ZipInfo) -> bool:
    mode = (info.external_attr >> 16) & 0o170000
    return stat.S_ISLNK(mode)


_WINDOWS_ILLEGAL_FILENAME_CHARS = '<>:"|?*'


def safe_asset_filename(name: str) -> str:
    if "\x00" in name:
        raise SecurityError("Null byte in asset filename")
    cleaned = name.strip()
    if (
        not cleaned
        or cleaned in (".", "..")
        or cleaned.rstrip(". ") == ""
        or "/" in name
        or "\\" in name
        or _DRIVE_RE.match(cleaned)
        or any(ch in _WINDOWS_ILLEGAL_FILENAME_CHARS for ch in cleaned)
    ):
        raise SecurityError(f"Unsafe asset filename: {name!r}")
    return cleaned


_safe_asset_filename = safe_asset_filename


def _pick_asi_loader_asset(assets: list[ReleaseAsset]) -> ReleaseAsset:
    zips = [
        a
        for a in assets
        if a.name.lower().endswith(".zip")
        and "x64" not in a.name.lower()
        and "win64" not in a.name.lower()
    ]
    if not zips:
        raise RuntimeError("No Win32 .zip asset found in Ultimate-ASI-Loader release")

    for a in zips:
        low = a.name.lower()
        if "winmm" in low and ("win32" in low or "x86" in low):
            return a
    for a in zips:
        if a.name.lower() == "ultimate-asi-loader.zip":
            return a
    for a in zips:
        if "winmm" in a.name.lower():
            return a
    return zips[0]


def install_asi_loader(game_dir: Path, gh: GitHubClient, cache_dir: Path) -> Path:
    """Download Ultimate ASI Loader (Win32) and install winmm.dll atomically into *game_dir*."""
    target_game = Path(game_dir)
    if not target_game.is_dir():
        raise FileNotFoundError(f"Game directory does not exist: {target_game}")

    rel = gh.get_latest_release(ASI_LOADER_REPO)
    asset = _pick_asi_loader_asset(rel.assets)
    archive_path = Path(cache_dir) / "asi_loader" / _safe_asset_filename(asset.name)
    gh.download_asset(asset.browser_download_url, archive_path)

    winmm_bytes: bytes | None = None
    dinput8_bytes: bytes | None = None
    other_dll_bytes: bytes | None = None
    try:
        with zipfile.ZipFile(archive_path, "r") as zf:
            for info in zf.infolist():
                if _is_zip_symlink(info):
                    raise SecurityError(f"Symlink blocked in ASI Loader archive: {info.filename!r}")
                rel_path = _validate_archive_member_path(info.filename)
                if info.is_dir() or rel_path is None:
                    continue
                base = rel_path.name.lower()
                if base == "winmm.dll" and winmm_bytes is None:
                    winmm_bytes = zf.read(info)
                elif base == "dinput8.dll" and dinput8_bytes is None:
                    dinput8_bytes = zf.read(info)
                elif base.endswith(".dll") and other_dll_bytes is None:
                    other_dll_bytes = zf.read(info)
    except SecurityError:
        raise
    except (zipfile.BadZipFile, EOFError, zlib.error) as exc:
        raise ValueError(f"Invalid or corrupted ASI Loader archive: {archive_path.name}") from exc

    payload = (
        winmm_bytes
        if winmm_bytes is not None
        else (dinput8_bytes if dinput8_bytes is not None else other_dll_bytes)
    )
    if not payload:
        raise ValueError("No winmm.dll or Win32 ASI Loader DLL found in archive")

    dest = target_game / "winmm.dll"
    _atomic_write_bytes(dest, payload)
    return dest


def detect_reshade_source(mods_source_dir: Path) -> ReShadeSource | None:
    """Locate ReShade_Setup_*.exe or ReShade32.dll inside *mods_source_dir*."""
    src_dir = Path(mods_source_dir)
    if not src_dir.is_dir():
        return None

    exe_matches = [
        p for p in src_dir.iterdir() if p.is_file() and _RESHADE_EXE_RE.fullmatch(p.name)
    ]
    if exe_matches:
        exe_matches.sort(key=lambda p: p.name.casefold(), reverse=True)
        return ReShadeSource(path=exe_matches[0], kind="sfx_exe")

    for entry in src_dir.iterdir():
        if entry.is_file() and entry.name.casefold() == "reshade32.dll":
            return ReShadeSource(path=entry, kind="dll")

    return None


def _default_reshade_layer_json(dll_path: Path | None = None) -> bytes:
    lib_path = str(dll_path.resolve()) if dll_path is not None else ".\\ReShade32.dll"
    payload = {
        "file_format_version": "1.0.0",
        "layer": {
            "name": "VK_LAYER_reshade",
            "type": "GLOBAL",
            "library_path": lib_path,
            "api_version": "1.3.0",
            "implementation_version": "1",
            "description": "ReShade Vulkan Layer",
            "disable_environment": {
                "DISABLE_VK_LAYER_reshade_1": "1",
            },
        },
    }
    return (json.dumps(payload, indent=2) + "\n").encode("utf-8")


def _normalize_reshade_layer_json(json_bytes: bytes | None, dll_path: Path) -> bytes:
    if json_bytes:
        try:
            payload = json.loads(json_bytes.decode("utf-8", errors="replace"))
            if isinstance(payload, dict) and isinstance(payload.get("layer"), dict):
                payload["layer"]["library_path"] = str(dll_path.resolve())
                return (json.dumps(payload, indent=2) + "\n").encode("utf-8")
        except (ValueError, TypeError):
            pass
    return _default_reshade_layer_json(dll_path)


def _default_reshade_ini() -> str:
    return (
        "[GENERAL]\n"
        "EffectSearchPaths=.\\reshade-shaders\\Shaders\\**\n"
        "TextureSearchPaths=.\\reshade-shaders\\Textures\\**\n"
        "PresetPath=.\\ReShadePreset.ini\n"
    )


def _ensure_reshade_support_files(game_dir: Path) -> None:
    (game_dir / "reshade-shaders" / "Shaders").mkdir(parents=True, exist_ok=True)
    (game_dir / "reshade-shaders" / "Textures").mkdir(parents=True, exist_ok=True)
    ini_path = game_dir / "ReShade.ini"
    if not ini_path.exists():
        _atomic_write_bytes(ini_path, _default_reshade_ini().encode("utf-8"))


def _extract_reshade_from_zip(sfx_path: Path) -> tuple[bytes, bytes | None]:
    dll_bytes: bytes | None = None
    json_bytes: bytes | None = None
    try:
        with zipfile.ZipFile(sfx_path, "r") as zf:
            for info in zf.infolist():
                if _is_zip_symlink(info):
                    raise SecurityError(f"Symlink blocked in ReShade archive: {info.filename!r}")
                rel_path = _validate_archive_member_path(info.filename)
                if info.is_dir() or rel_path is None:
                    continue
                base = rel_path.name.casefold()
                if base == "reshade32.dll" and dll_bytes is None:
                    dll_bytes = zf.read(info)
                elif base == "reshade32.json" and json_bytes is None:
                    json_bytes = zf.read(info)
    except SecurityError:
        raise
    except (zipfile.BadZipFile, EOFError, zlib.error) as exc:
        raise ValueError(f"Invalid or corrupted ReShade archive: {sfx_path.name}") from exc
    if not dll_bytes:
        raise ValueError(f"ReShade32.dll not found inside {sfx_path.name}")
    return dll_bytes, json_bytes


def _extract_reshade_via_7z(sfx_path: Path, scratch_parent: Path) -> tuple[bytes, bytes | None]:
    seven_zip = shutil.which("7z") or shutil.which("7z.exe")
    if seven_zip is None:
        default_7z = Path(r"C:\Program Files\7-Zip\7z.exe")
        if default_7z.is_file():
            seven_zip = str(default_7z)
    if seven_zip is None:
        raise ValueError(f"Corrupt or unsupported ReShade SFX archive: {sfx_path}")

    with tempfile.TemporaryDirectory(dir=scratch_parent, prefix=".tmp_rs7z_") as tmp_dir:
        proc = subprocess.run(
            [seven_zip, "x", "-y", f"-o{tmp_dir}", str(sfx_path), "ReShade32.dll", "ReShade32.json"],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise ValueError(f"Failed to extract ReShade SFX archive {sfx_path.name}")
        tmp_root = Path(tmp_dir)
        dll_candidates = [
            p for p in tmp_root.rglob("*") if p.is_file() and not p.is_symlink() and p.name.casefold() == "reshade32.dll"
        ]
        if not dll_candidates:
            raise ValueError(f"ReShade32.dll not found inside {sfx_path.name}")
        dll_bytes = dll_candidates[0].read_bytes()
        if not dll_bytes:
            raise ValueError("Extracted ReShade32.dll is empty")
        json_candidates = [
            p for p in tmp_root.rglob("*") if p.is_file() and not p.is_symlink() and p.name.casefold() == "reshade32.json"
        ]
        json_bytes = json_candidates[0].read_bytes() if json_candidates else None
        return dll_bytes, json_bytes


def extract_reshade(source: ReShadeSource | Path, dest_dir: Path) -> ReShadeArtifacts:
    """Extract ReShade32.dll (and ReShade32.json if present) atomically into *dest_dir*."""
    if isinstance(source, ReShadeSource):
        src_path = Path(source.path)
        kind = source.kind
    elif hasattr(source, "path"):
        src_path = Path(source.path)  # type: ignore[union-attr]
        kind = "dll" if src_path.suffix.casefold() == ".dll" else "sfx_exe"
    else:
        src_path = Path(source)
        kind = "dll" if src_path.suffix.casefold() == ".dll" else "sfx_exe"

    if not src_path.is_file():
        raise FileNotFoundError(f"ReShade source not found: {src_path}")

    target_dir = Path(dest_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    dst_dll = target_dir / "ReShade32.dll"
    dst_json = target_dir / "ReShade32.json"

    if kind == "dll":
        if src_path.stat().st_size == 0:
            raise ValueError(f"ReShade32.dll is empty: {src_path}")
        _atomic_copy_file(src_path, dst_dll)
        sibling_json = next(
            (
                p
                for p in src_path.parent.iterdir()
                if p.is_file() and p.name.casefold() == "reshade32.json"
            ),
            None,
        )
        if sibling_json is not None:
            _atomic_copy_file(sibling_json, dst_json)
            return ReShadeArtifacts(dll_path=dst_dll, json_path=dst_json)
        return ReShadeArtifacts(dll_path=dst_dll, json_path=None)

    try:
        dll_bytes, json_bytes = _extract_reshade_from_zip(src_path)
    except SecurityError:
        raise
    except (zipfile.BadZipFile, EOFError, zlib.error, ValueError):
        dll_bytes, json_bytes = _extract_reshade_via_7z(src_path, target_dir)

    _atomic_write_bytes(dst_dll, dll_bytes)
    if json_bytes is not None:
        _atomic_write_bytes(dst_json, json_bytes)
        return ReShadeArtifacts(dll_path=dst_dll, json_path=dst_json)
    return ReShadeArtifacts(dll_path=dst_dll, json_path=None)


def _pick_zachfix_asset(assets: list[ReleaseAsset]) -> ReleaseAsset:
    archives = [
        a
        for a in assets
        if a.name.lower().endswith((".zip", ".7z", ".tar.gz", ".tgz"))
        and "x64" not in a.name.lower()
    ]
    if not archives:
        raise RuntimeError("No supported archive asset found in ZachFix release")
    for a in archives:
        if a.name.lower().endswith(".zip"):
            return a
    return archives[0]


def install_default_zachfix(cfg: ManagerConfig, paths: AppPaths, gh: GitHubClient) -> ModEntry:
    """Download, import, enable ZachFix, and create ZachFix/textures/override and ZachFix/glyphs."""
    paths.ensure_dirs()
    rel = gh.get_latest_release(ZACHFIX_REPO)
    asset = _pick_zachfix_asset(rel.assets)

    archive_path = paths.cache_dir / "zachfix" / _safe_asset_filename(asset.name)
    gh.download_asset(asset.browser_download_url, archive_path)

    res = import_archive(archive_path, mod_id="zachfix", paths=paths, mod_name="ZachFix")

    for sub_rel in (Path("ZachFix") / "textures" / "override", Path("ZachFix") / "glyphs"):
        (res.staging_dir / sub_rel).mkdir(parents=True, exist_ok=True)
        if cfg.game_dir and Path(cfg.game_dir).is_dir():
            (Path(cfg.game_dir) / sub_rel).mkdir(parents=True, exist_ok=True)

    existing = next((m for m in cfg.mods if m.mod_id == res.mod_id), None)
    if existing is not None:
        existing.name = res.name
        existing.enabled = True
        existing.version = rel.tag_name
        existing.source = f"github:{ZACHFIX_REPO}"
        existing.files = list(res.files)
        entry = existing
    else:
        next_order = (max((m.order for m in cfg.mods), default=-1) + 1) if cfg.mods else 0
        entry = ModEntry(
            mod_id=res.mod_id,
            name=res.name,
            enabled=True,
            order=next_order,
            version=rel.tag_name,
            source=f"github:{ZACHFIX_REPO}",
            files=list(res.files),
        )
        cfg.mods.append(entry)

    save_config(paths.config_file, cfg)
    return entry


def _pick_dxvk_asset(assets: list[ReleaseAsset]) -> ReleaseAsset:
    targzs = [
        a
        for a in assets
        if a.name.lower().endswith((".tar.gz", ".tgz"))
        and "native" not in a.name.lower()
    ]
    if not targzs:
        targzs = [a for a in assets if a.name.lower().endswith((".tar.gz", ".tgz"))]
    if not targzs:
        raise RuntimeError("No .tar.gz archive found in DXVK release")
    return targzs[0]


def _extract_dxvk_x32_d3d9(archive_path: Path) -> bytes:
    d3d9_data: bytes | None = None
    try:
        with tarfile.open(archive_path, "r:gz") as tf:
            for member in tf.getmembers():
                if (
                    member.issym()
                    or member.islnk()
                    or member.isdev()
                    or member.ischr()
                    or member.isblk()
                    or member.isfifo()
                ):
                    raise SecurityError(
                        f"Symlink/hardlink/special file blocked in DXVK archive: {member.name!r}"
                    )
                rel_path = _validate_archive_member_path(member.name)
                if rel_path is None or not member.isreg():
                    continue
                parts_lower = [p.casefold() for p in rel_path.parts]
                if (
                    len(parts_lower) >= 2
                    and parts_lower[-2:] == ["x32", "d3d9.dll"]
                    and d3d9_data is None
                ):
                    extracted = tf.extractfile(member)
                    if extracted is not None:
                        with extracted:
                            data = extracted.read()
                        if data:
                            d3d9_data = data
    except SecurityError:
        raise
    except (tarfile.TarError, EOFError, zlib.error, OSError) as exc:
        raise ValueError(f"Invalid or corrupted DXVK archive: {archive_path.name}") from exc
    if not d3d9_data:
        raise ValueError(f"x32/d3d9.dll not found in DXVK archive: {archive_path.name}")
    return d3d9_data


def set_hkcu_vulkan_implicit_layer(layer_json_path: Path, enabled: bool) -> None:
    """Register or remove ReShade32.json under HKCU Khronos Vulkan ImplicitLayers."""
    if winreg is None:
        return

    value_name = str(Path(layer_json_path))
    subkeys = (VULKAN_IMPLICIT_LAYERS_HKCU_SUBKEY, VULKAN_IMPLICIT_LAYERS_SUBKEY)
    if enabled:
        for subkey in subkeys:
            key = winreg.CreateKeyEx(
                winreg.HKEY_CURRENT_USER,
                subkey,
                0,
                winreg.KEY_SET_VALUE,
            )
            try:
                winreg.SetValueEx(key, value_name, 0, winreg.REG_DWORD, 0)
            finally:
                winreg.CloseKey(key)
    else:
        query_access = getattr(winreg, "KEY_QUERY_VALUE", getattr(winreg, "KEY_READ", 0x0001))
        for subkey in subkeys:
            try:
                read_key = winreg.OpenKey(
                    winreg.HKEY_CURRENT_USER,
                    subkey,
                    0,
                    query_access,
                )
            except (FileNotFoundError, PermissionError):
                continue
            try:
                winreg.QueryValueEx(read_key, value_name)
            except FileNotFoundError:
                continue
            finally:
                winreg.CloseKey(read_key)

            try:
                key = winreg.OpenKey(
                    winreg.HKEY_CURRENT_USER,
                    subkey,
                    0,
                    winreg.KEY_SET_VALUE,
                )
            except FileNotFoundError:
                continue
            try:
                winreg.DeleteValue(key, value_name)
            except FileNotFoundError:
                pass
            finally:
                winreg.CloseKey(key)


def apply_graphics_api(
    game_dir: Path,
    paths: AppPaths,
    api: Literal["dx9", "vulkan"],
    reshade_enabled: bool,
    gh: GitHubClient | None = None,
    hkcu_layer: bool = False,
) -> GraphicsStatus:
    """Configure DirectX 9 or Vulkan (DXVK x32) + optional 32-bit ReShade in *game_dir*."""
    target_game = Path(game_dir)
    if not target_game.is_dir():
        raise FileNotFoundError(f"Game directory does not exist: {target_game}")
    if api not in ("dx9", "vulkan"):
        raise ValueError(f"Unsupported graphics API: {api!r}")

    paths.ensure_dirs()
    d3d9_path = target_game / "d3d9.dll"
    rs_dll_path = target_game / "ReShade32.dll"
    rs_json_path = target_game / "ReShade32.json"
    warnings: list[str] = []

    if api == "dx9":
        rs_json_path.unlink(missing_ok=True)
        set_hkcu_vulkan_implicit_layer(rs_json_path, False)

        if reshade_enabled:
            src = detect_reshade_source(paths.mods_source_dir)
            if src is None:
                d3d9_path.unlink(missing_ok=True)
                rs_dll_path.unlink(missing_ok=True)
                raise FileNotFoundError("No ReShade 32-bit source found in mods_source/")
            with tempfile.TemporaryDirectory(dir=paths.cache_dir, prefix=".tmp_rs_") as tmp_dir:
                artifacts = extract_reshade(src, Path(tmp_dir))
                _atomic_copy_file(artifacts.dll_path, d3d9_path)
            rs_json_path.unlink(missing_ok=True)
            rs_dll_path.unlink(missing_ok=True)
            _ensure_reshade_support_files(target_game)
            return GraphicsStatus(
                api="dx9",
                reshade_active=True,
                hkcu_layer_registered=False,
                d3d9_path=d3d9_path,
                reshade_dll_path=None,
                reshade_json_path=None,
                warnings=warnings,
            )

        d3d9_path.unlink(missing_ok=True)
        rs_dll_path.unlink(missing_ok=True)
        return GraphicsStatus(
            api="dx9",
            reshade_active=False,
            hkcu_layer_registered=False,
            d3d9_path=None,
            reshade_dll_path=None,
            reshade_json_path=None,
            warnings=warnings,
        )

    # api == "vulkan"
    owns_gh = gh is None
    client = gh if gh is not None else GitHubClient(paths.cache_dir)
    try:
        rel = client.get_latest_release(DXVK_REPO)
        asset = _pick_dxvk_asset(rel.assets)
        dxvk_archive = paths.cache_dir / "dxvk" / _safe_asset_filename(asset.name)
        client.download_asset(asset.browser_download_url, dxvk_archive)
    finally:
        if owns_gh:
            client.close()

    dxvk_d3d9 = _extract_dxvk_x32_d3d9(dxvk_archive)
    _atomic_write_bytes(d3d9_path, dxvk_d3d9)

    if reshade_enabled:
        src = detect_reshade_source(paths.mods_source_dir)
        if src is None:
            rs_json_path.unlink(missing_ok=True)
            rs_dll_path.unlink(missing_ok=True)
            set_hkcu_vulkan_implicit_layer(rs_json_path, False)
            warnings.append("ReShade source not found in mods_source/; Vulkan DXVK applied without ReShade.")
            return GraphicsStatus(
                api="vulkan",
                reshade_active=False,
                hkcu_layer_registered=False,
                d3d9_path=d3d9_path,
                reshade_dll_path=None,
                reshade_json_path=None,
                warnings=warnings,
            )

        artifacts = extract_reshade(src, target_game)
        raw_json = artifacts.json_path.read_bytes() if artifacts.json_path is not None else None
        _atomic_write_bytes(rs_json_path, _normalize_reshade_layer_json(raw_json, artifacts.dll_path))
        _ensure_reshade_support_files(target_game)
        set_hkcu_vulkan_implicit_layer(rs_json_path, hkcu_layer)
        return GraphicsStatus(
            api="vulkan",
            reshade_active=True,
            hkcu_layer_registered=hkcu_layer,
            d3d9_path=d3d9_path,
            reshade_dll_path=artifacts.dll_path,
            reshade_json_path=rs_json_path,
            warnings=warnings,
        )

    rs_json_path.unlink(missing_ok=True)
    rs_dll_path.unlink(missing_ok=True)
    set_hkcu_vulkan_implicit_layer(rs_json_path, False)
    return GraphicsStatus(
        api="vulkan",
        reshade_active=False,
        hkcu_layer_registered=False,
        d3d9_path=d3d9_path,
        reshade_dll_path=None,
        reshade_json_path=None,
        warnings=warnings,
    )


def is_reshade_installed(
    game_dir: Path,
    api: Literal["dx9", "vulkan"],
    reshade_enabled: bool = True,
) -> bool:
    """Return True if ReShade 32-bit files appear installed for the selected *api*."""
    target_game = Path(game_dir)
    if not target_game.is_dir():
        return False
    if api == "vulkan":
        return (target_game / "ReShade32.dll").is_file() and (target_game / "ReShade32.json").is_file()
    return reshade_enabled and (target_game / "d3d9.dll").is_file()


def install_reshade_to_game(
    game_dir: Path,
    paths: AppPaths,
    api: Literal["dx9", "vulkan"],
    *,
    hkcu_layer: bool = False,
) -> GraphicsStatus:
    """Install ReShade 32-bit from mods_source/ into *game_dir* without downloading DXVK."""
    target_game = Path(game_dir)
    if not target_game.is_dir():
        raise FileNotFoundError(f"Game directory does not exist: {target_game}")
    if api not in ("dx9", "vulkan"):
        raise ValueError(f"Unsupported graphics API: {api!r}")

    paths.ensure_dirs()
    src = detect_reshade_source(paths.mods_source_dir)
    if src is None:
        raise FileNotFoundError("No ReShade 32-bit source found in mods_source/")

    d3d9_path = target_game / "d3d9.dll"
    rs_dll_path = target_game / "ReShade32.dll"
    rs_json_path = target_game / "ReShade32.json"
    warnings: list[str] = []

    if api == "dx9":
        rs_json_path.unlink(missing_ok=True)
        set_hkcu_vulkan_implicit_layer(rs_json_path, False)
        with tempfile.TemporaryDirectory(dir=paths.cache_dir, prefix=".tmp_rs_") as tmp_dir:
            artifacts = extract_reshade(src, Path(tmp_dir))
            _atomic_copy_file(artifacts.dll_path, d3d9_path)
        rs_dll_path.unlink(missing_ok=True)
        _ensure_reshade_support_files(target_game)
        return GraphicsStatus(
            api="dx9",
            reshade_active=True,
            hkcu_layer_registered=False,
            d3d9_path=d3d9_path,
            reshade_dll_path=None,
            reshade_json_path=None,
            warnings=warnings,
        )

    artifacts = extract_reshade(src, target_game)
    raw_json = artifacts.json_path.read_bytes() if artifacts.json_path is not None else None
    _atomic_write_bytes(rs_json_path, _normalize_reshade_layer_json(raw_json, artifacts.dll_path))
    _ensure_reshade_support_files(target_game)
    set_hkcu_vulkan_implicit_layer(rs_json_path, hkcu_layer)
    if not d3d9_path.is_file():
        warnings.append(
            "DXVK (d3d9.dll) is not installed yet — click Apply Graphics API to download and install DXVK for Vulkan."
        )
    return GraphicsStatus(
        api="vulkan",
        reshade_active=True,
        hkcu_layer_registered=hkcu_layer,
        d3d9_path=d3d9_path if d3d9_path.is_file() else None,
        reshade_dll_path=artifacts.dll_path,
        reshade_json_path=rs_json_path,
        warnings=warnings,
    )


def _append_env_path(env: dict[str, str], var_name: str, value: str) -> None:
    existing = env.get(var_name, "")
    parts = [p for p in existing.split(os.pathsep) if p] if existing else []
    if value not in parts:
        parts.append(value)
    env[var_name] = os.pathsep.join(parts)


def build_launch_env(
    game_dir: Path,
    api: Literal["dx9", "vulkan"],
    reshade_enabled: bool,
    base_env: dict[str, str] | None = None,
) -> dict[str, str]:
    """Build process environment for launching DP.exe, configuring Vulkan ReShade layer env."""
    env = dict(os.environ if base_env is None else base_env)
    if api == "vulkan" and reshade_enabled:
        target_game = Path(game_dir)
        layer_dir = str(target_game)
        _append_env_path(env, "VK_ADD_LAYER_PATH", layer_dir)
        _append_env_path(env, "VK_ADD_IMPLICIT_LAYER_PATH", layer_dir)
        _append_env_path(env, "VK_INSTANCE_LAYERS", "VK_LAYER_reshade")
        if "RESHADE_BASE_PATH_OVERRIDE" not in env:
            env["RESHADE_BASE_PATH_OVERRIDE"] = layer_dir

        layer_json = target_game / "ReShade32.json"
        if layer_json.is_file():
            try:
                raw = json.loads(layer_json.read_text(encoding="utf-8"))
                enable_env = raw.get("layer", {}).get("enable_environment")
                if isinstance(enable_env, dict):
                    for k, v in enable_env.items():
                        if isinstance(k, str) and k not in env:
                            env[k] = str(v)
            except (OSError, json.JSONDecodeError, AttributeError):
                pass
    return env


def launch_game(
    game_dir: Path,
    api: Literal["dx9", "vulkan"] = "dx9",
    reshade_enabled: bool = False,
    base_env: dict[str, str] | None = None,
) -> subprocess.Popen[bytes]:
    """Launch DP.exe with cwd=*game_dir* and graphics-API environment variables."""
    target_game = Path(game_dir)
    exe_path = target_game / "DP.exe"
    if not exe_path.is_file():
        raise FileNotFoundError(f"DP.exe not found in {target_game}")

    env = build_launch_env(target_game, api=api, reshade_enabled=reshade_enabled, base_env=base_env)
    return subprocess.Popen([str(exe_path)], cwd=str(target_game), env=env)


def cleanup_game_install(cfg: ManagerConfig, paths: AppPaths) -> FullCleanupReport:
    """Undeploy mods, remove ASI/DXVK/ReShade artifacts, revert 4GB patch, and restore vanilla files."""
    if not cfg.game_dir or not cfg.game_dir.strip():
        raise ValueError("game_dir must not be empty")
    game_dir = Path(cfg.game_dir).resolve()
    if not game_dir.is_dir():
        raise FileNotFoundError(f"Game directory does not exist: {game_dir}")

    vanilla = restore_vanilla(cfg, paths)
    report = FullCleanupReport(
        removed_files=list(vanilla.removed_files),
        restored_files=list(vanilla.restored_files),
        warnings=list(vanilla.warnings),
    )

    exe_path = game_dir / "DP.exe"
    backup_path = game_dir / "DP.exe.Backup"
    if exe_path.is_file() and backup_path.is_file():
        revert_4gb_patch(exe_path)
        backup_path.unlink(missing_ok=True)
        report.reverted_4gb_patch = True
        if "DP.exe" not in report.restored_files:
            report.restored_files.append("DP.exe")
        if "DP.exe.Backup" not in report.removed_files:
            report.removed_files.append("DP.exe.Backup")
    elif exe_path.is_file():
        try:
            if is_laa_patched(exe_path):
                report.warnings.append(
                    "DP.exe is 4GB-patched but DP.exe.Backup was not found; could not revert DP.exe."
                )
        except (OSError, ValueError):
            pass

    try:
        set_hkcu_vulkan_implicit_layer(game_dir / "ReShade32.json", False)
        report.unregistered_vulkan_layer = True
    except OSError as exc:
        report.warnings.append(f"Could not unregister HKCU Vulkan layer: {exc}")

    for rel_name in _CLEANUP_GAME_FILES:
        target = game_dir / rel_name
        if target.is_file() or target.is_symlink():
            target.unlink()
            if rel_name not in report.removed_files:
                report.removed_files.append(rel_name)

    for addon_file in sorted(game_dir.glob("*.addon32")):
        if addon_file.is_file() or addon_file.is_symlink():
            addon_file.unlink()
            if addon_file.name not in report.removed_files:
                report.removed_files.append(addon_file.name)

    rs_shaders = game_dir / "reshade-shaders"
    if rs_shaders.is_symlink():
        rs_shaders.unlink()
        report.removed_dirs.append("reshade-shaders")
    elif rs_shaders.is_dir():
        shutil.rmtree(rs_shaders)
        report.removed_dirs.append("reshade-shaders")

    for rel_dir in _CLEANUP_EMPTY_DIRS:
        candidate = game_dir / rel_dir
        if candidate.is_dir() and not candidate.is_symlink():
            try:
                candidate.rmdir()
                report.removed_dirs.append(rel_dir.as_posix())
            except OSError:
                pass

    cfg.graphics_api = "dx9"
    cfg.reshade_enabled = False
    cfg.hkcu_vulkan_layer = False
    save_config(paths.config_file, cfg)
    return report
