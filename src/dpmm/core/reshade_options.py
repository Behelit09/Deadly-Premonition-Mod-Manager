"""Official ReShade EffectPackages.ini and Addons.ini catalog + 32-bit installer."""

from __future__ import annotations

import configparser
import hashlib
import os
import tempfile
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from urllib.parse import urlparse

import httpx

from dpmm.core.archive_importer import SecurityError
from dpmm.core.github_client import GitHubClient
from dpmm.core.graphics_stack import (
    _atomic_copy_file,
    _atomic_write_bytes,
    _ensure_reshade_support_files,
    _is_zip_symlink,
    _validate_archive_member_path,
    detect_reshade_source,
    safe_asset_filename,
)
from dpmm.paths import AppPaths

EFFECT_PACKAGES_INI_URL = (
    "https://raw.githubusercontent.com/crosire/reshade-shaders/list/EffectPackages.ini"
)
ADDONS_INI_URL = "https://raw.githubusercontent.com/crosire/reshade-shaders/list/Addons.ini"

_EFFECT_EXTS = {".fx", ".fxh"}


@dataclass(frozen=True, slots=True)
class EffectPackage:
    key: str
    name: str
    description: str
    download_url: str
    install_path: str = r".\reshade-shaders\Shaders"
    texture_install_path: str = r".\reshade-shaders\Textures"
    enabled_by_default: bool = False
    required: bool = False
    deny_effect_files: tuple[str, ...] = ()
    effect_files: tuple[str, ...] = ()
    repository_url: str = ""


@dataclass(frozen=True, slots=True)
class ReShadeAddon:
    key: str
    name: str
    description: str
    download_url_32: str
    repository_url: str = ""


@dataclass
class ReShadeInstallReport:
    installed_packages: list[str] = field(default_factory=list)
    installed_addons: list[str] = field(default_factory=list)
    effect_files_count: int = 0
    texture_files_count: int = 0
    addon_files: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _new_ini_parser() -> configparser.ConfigParser:
    parser = configparser.ConfigParser(
        interpolation=None,
        comment_prefixes=("#", ";"),
        strict=False,
    )
    parser.optionxform = str  # preserve case if inspected
    return parser


def _parse_bool_flag(raw: str | None) -> bool:
    return (raw or "").strip().lower() in ("1", "true", "yes")


def _get_ci(section: configparser.SectionProxy, key: str, default: str = "") -> str:
    key_cf = key.casefold()
    for k, v in section.items():
        if k.casefold() == key_cf:
            return v
    return default


def parse_effect_packages_ini(ini_text: str) -> list[EffectPackage]:
    """Parse ReShade EffectPackages.ini into validated EffectPackage entries."""
    parser = _new_ini_parser()
    parser.read_string(ini_text)
    packages: list[EffectPackage] = []
    for sec_name in parser.sections():
        sec = parser[sec_name]
        name = _get_ci(sec, "PackageName").strip()
        dl_url = _get_ci(sec, "DownloadUrl").strip()
        if not name or not dl_url:
            continue
        deny_raw = _get_ci(sec, "DenyEffectFiles")
        deny = tuple(
            item.strip().casefold() for item in deny_raw.split(",") if item.strip()
        )
        deny_set = set(deny)
        eff_raw = _get_ci(sec, "EffectFiles")
        seen_effects: set[str] = set()
        eff_list: list[str] = []
        for item in eff_raw.split(","):
            cleaned = item.strip()
            if not cleaned:
                continue
            cf = cleaned.casefold()
            if cf in deny_set or cf in seen_effects:
                continue
            seen_effects.add(cf)
            eff_list.append(cleaned)
        required = _parse_bool_flag(_get_ci(sec, "Required"))
        enabled = required or _parse_bool_flag(_get_ci(sec, "Enabled"))
        packages.append(
            EffectPackage(
                key=sec_name,
                name=name,
                description=_get_ci(sec, "PackageDescription").strip(),
                download_url=dl_url,
                install_path=_get_ci(sec, "InstallPath", r".\reshade-shaders\Shaders").strip()
                or r".\reshade-shaders\Shaders",
                texture_install_path=_get_ci(
                    sec, "TextureInstallPath", r".\reshade-shaders\Textures"
                ).strip()
                or r".\reshade-shaders\Textures",
                enabled_by_default=enabled,
                required=required,
                deny_effect_files=deny,
                effect_files=tuple(eff_list),
                repository_url=_get_ci(sec, "RepositoryUrl").strip(),
            )
        )
    return packages


def parse_addons_ini(ini_text: str) -> list[ReShadeAddon]:
    """Parse ReShade Addons.ini, keeping active entries with 32-bit downloads."""
    parser = _new_ini_parser()
    parser.read_string(ini_text)
    addons: list[ReShadeAddon] = []
    for sec_name in parser.sections():
        sec = parser[sec_name]
        name = _get_ci(sec, "PackageName").strip()
        dl_url_32 = _get_ci(sec, "DownloadUrl32").strip()
        if not name or not dl_url_32:
            continue
        addons.append(
            ReShadeAddon(
                key=sec_name,
                name=name,
                description=_get_ci(sec, "PackageDescription").strip(),
                download_url_32=dl_url_32,
                repository_url=_get_ci(sec, "RepositoryUrl").strip(),
            )
        )
    return addons


def _fetch_text_with_cache(
    gh: GitHubClient,
    url: str,
    cache_file: Path,
    *,
    force_refresh: bool = False,
) -> str:
    if not force_refresh and cache_file.is_file() and cache_file.stat().st_size > 0:
        return cache_file.read_text(encoding="utf-8")
    try:
        resp = gh._client.get(url)
        resp.raise_for_status()
        text = resp.text
        if not text.strip():
            raise ValueError(f"Empty INI response from {url}")
        _atomic_write_bytes(cache_file, text.encode("utf-8"))
        return text
    except (httpx.HTTPError, ValueError, OSError):
        if cache_file.is_file() and cache_file.stat().st_size > 0:
            return cache_file.read_text(encoding="utf-8")
        raise


def fetch_reshade_catalog(
    gh: GitHubClient,
    cache_dir: Path,
    *,
    force_refresh: bool = False,
    effect_packages_url: str = EFFECT_PACKAGES_INI_URL,
    addons_url: str = ADDONS_INI_URL,
) -> tuple[list[EffectPackage], list[ReShadeAddon]]:
    """Fetch and parse ReShade's official EffectPackages.ini and 32-bit Addons.ini."""
    cat_dir = Path(cache_dir) / "reshade_catalog"
    eff_text = _fetch_text_with_cache(
        gh,
        effect_packages_url,
        cat_dir / "EffectPackages.ini",
        force_refresh=force_refresh,
    )
    add_text = _fetch_text_with_cache(
        gh,
        addons_url,
        cat_dir / "Addons.ini",
        force_refresh=force_refresh,
    )
    return parse_effect_packages_ini(eff_text), parse_addons_ini(add_text)


def is_reshade_addon_capable(mods_source_dir: Path) -> bool | None:
    """Return True for *_Addon.exe, False for standard ReShade_Setup_*.exe, or None if unknown."""
    src = detect_reshade_source(mods_source_dir)
    if src is None or src.kind != "sfx_exe":
        return None
    return "addon" in src.path.stem.casefold()


def _resolve_game_subpath(game_dir: Path, raw_rel: str) -> Path:
    cleaned = raw_rel.strip()
    if cleaned.startswith((".\\", "./")):
        cleaned = cleaned[2:]
    rel = _validate_archive_member_path(cleaned)
    if rel is None:
        return game_dir.resolve()
    resolved_game = game_dir.resolve()
    candidate = (resolved_game / Path(*rel.parts)).resolve()
    if candidate != resolved_game and resolved_game not in candidate.parents:
        raise SecurityError(f"ReShade target path escapes game directory: {raw_rel!r}")
    return candidate


def _extract_effect_package_zip(
    archive_path: Path,
    game_dir: Path,
    pkg: EffectPackage,
    *,
    allowed_effects: set[str] | None = None,
) -> tuple[int, int]:
    shaders_dest = _resolve_game_subpath(game_dir, pkg.install_path)
    textures_dest = _resolve_game_subpath(game_dir, pkg.texture_install_path)
    deny_set = set(pkg.deny_effect_files)
    allowed_cf = {e.casefold() for e in allowed_effects} if allowed_effects is not None else None
    shaders_written = 0
    textures_written = 0

    try:
        with zipfile.ZipFile(archive_path, "r") as zf:
            members: list[tuple[zipfile.ZipInfo, PurePosixPath]] = []
            for info in zf.infolist():
                if _is_zip_symlink(info):
                    raise SecurityError(f"Symlink blocked in shader archive: {info.filename!r}")
                rel = _validate_archive_member_path(info.filename)
                if info.is_dir() or rel is None:
                    continue
                members.append((info, rel))

            # Strip single GitHub archive wrapper directory (e.g. 'reshade-shaders-slim/') when shared.
            top_dirs = {rel.parts[0] for _, rel in members if len(rel.parts) > 1}
            strip_top = (
                len(top_dirs) == 1
                and next(iter(top_dirs)).casefold() not in ("shaders", "textures")
            )

            for info, rel in members:
                parts = rel.parts[1:] if (strip_top and len(rel.parts) > 1) else rel.parts
                if not parts:
                    continue
                parts_cf = [p.casefold() for p in parts]
                base_cf = parts[-1].casefold()

                dest_root: Path | None = None
                sub_parts: tuple[str, ...] = ()

                if "shaders" in parts_cf:
                    idx = parts_cf.index("shaders")
                    sub_parts = parts[idx + 1 :]
                    if sub_parts:
                        if base_cf in deny_set:
                            continue
                        if (
                            allowed_cf is not None
                            and Path(base_cf).suffix == ".fx"
                            and base_cf not in allowed_cf
                        ):
                            continue
                        dest_root = shaders_dest
                elif "textures" in parts_cf:
                    idx = parts_cf.index("textures")
                    sub_parts = parts[idx + 1 :]
                    if sub_parts:
                        dest_root = textures_dest
                elif Path(base_cf).suffix in _EFFECT_EXTS:
                    if base_cf in deny_set:
                        continue
                    if (
                        allowed_cf is not None
                        and Path(base_cf).suffix == ".fx"
                        and base_cf not in allowed_cf
                    ):
                        continue
                    dest_root = shaders_dest
                    sub_parts = parts

                if dest_root is None or not sub_parts:
                    continue

                target = (dest_root / Path(*sub_parts)).resolve()
                if dest_root not in target.parents:
                    raise SecurityError(f"Shader member escapes target directory: {info.filename!r}")
                _atomic_write_bytes(target, zf.read(info))
                if dest_root == textures_dest:
                    textures_written += 1
                else:
                    shaders_written += 1
    except SecurityError:
        raise
    except (zipfile.BadZipFile, EOFError, zlib.error) as exc:
        raise ValueError(f"Invalid shader archive for {pkg.name}: {archive_path.name}") from exc

    return shaders_written, textures_written


def _install_addon_download(
    downloaded_path: Path,
    game_dir: Path,
    addon: ReShadeAddon,
    expected_name: str,
) -> list[str]:
    resolved_game = game_dir.resolve()
    installed_files: list[str] = []

    if zipfile.is_zipfile(downloaded_path):
        with zipfile.ZipFile(downloaded_path, "r") as zf:
            for info in zf.infolist():
                if _is_zip_symlink(info):
                    raise SecurityError(f"Symlink blocked in addon archive: {info.filename!r}")
                rel = _validate_archive_member_path(info.filename)
                if info.is_dir() or rel is None:
                    continue
                if rel.name.casefold().endswith(".addon32"):
                    fname = safe_asset_filename(rel.name)
                    dest = (resolved_game / fname).resolve()
                    if dest.parent != resolved_game:
                        raise SecurityError(f"Unsafe addon destination: {fname!r}")
                    _atomic_write_bytes(dest, zf.read(info))
                    installed_files.append(fname)
        if not installed_files:
            raise ValueError(f"No .addon32 file found inside archive for {addon.name}")
        return installed_files

    fname = safe_asset_filename(expected_name)
    if not fname.casefold().endswith(".addon32"):
        stem = Path(fname).stem or safe_asset_filename(addon.key)
        fname = safe_asset_filename(f"{stem}.addon32")
    dest = (resolved_game / fname).resolve()
    if dest.parent != resolved_game:
        raise SecurityError(f"Unsafe addon destination: {fname!r}")
    _atomic_copy_file(downloaded_path, dest)
    return [fname]


def _download_cache_target(base_dir: Path, prefix_key: str, url: str, fallback_ext: str) -> tuple[Path, str]:
    url_hash = hashlib.sha256(url.encode("utf-8")).hexdigest()[:10]
    raw_name = PurePosixPath(urlparse(url).path).name or f"{prefix_key}{fallback_ext}"
    cleaned_name = safe_asset_filename(raw_name)
    return base_dir / f"{url_hash}_{cleaned_name}", cleaned_name


def install_reshade_packages_and_addons(
    game_dir: Path,
    paths: AppPaths,
    gh: GitHubClient,
    packages: list[EffectPackage],
    addons: list[ReShadeAddon],
    *,
    selected_effects: dict[str, set[str]] | None = None,
) -> ReShadeInstallReport:
    """Download and install selected ReShade effect packages and 32-bit add-ons."""
    target_game = Path(game_dir)
    if not target_game.is_dir():
        raise FileNotFoundError(f"Game directory does not exist: {target_game}")

    paths.ensure_dirs()
    _ensure_reshade_support_files(target_game)
    report = ReShadeInstallReport()

    eff_cache_dir = paths.cache_dir / "reshade_effects"
    for pkg in packages:
        archive_path, _ = _download_cache_target(eff_cache_dir, pkg.key, pkg.download_url, ".zip")
        gh.download_asset(pkg.download_url, archive_path)
        allowed = selected_effects.get(pkg.key) if selected_effects is not None else None
        sh_count, tx_count = _extract_effect_package_zip(
            archive_path, target_game, pkg, allowed_effects=allowed
        )
        report.installed_packages.append(pkg.name)
        report.effect_files_count += sh_count
        report.texture_files_count += tx_count

    addon_cache_dir = paths.cache_dir / "reshade_addons"
    for addon in addons:
        dl_path, raw_name = _download_cache_target(
            addon_cache_dir, addon.key, addon.download_url_32, ".addon32"
        )
        gh.download_asset(addon.download_url_32, dl_path)
        installed_names = _install_addon_download(dl_path, target_game, addon, raw_name)
        report.installed_addons.append(addon.name)
        report.addon_files.extend(installed_names)

    if addons and is_reshade_addon_capable(paths.mods_source_dir) is False:
        report.warnings.append(
            "Add-on(s) installed, but mods_source/ has standard ReShade without full add-on support. "
            "Use ReShade_Setup_*_Addon.exe if add-ons do not load in-game."
        )

    return report
