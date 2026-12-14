"""Shared mod installation (local archive & GitHub Releases) and update checking services."""

from __future__ import annotations

import json
import re
from pathlib import Path, PurePosixPath

import httpx

from dpmm.config import ManagerConfig, ModEntry, save_config
from dpmm.core import game_detect
from dpmm.core.archive_importer import SecurityError, import_archive
from dpmm.core.deployer import deploy_mods
from dpmm.core.github_client import (
    CatalogEntry,
    GitHubClient,
    ReleaseInfo,
    _parse_catalog_payload,
    is_newer_version,
    parse_github_repo_input,
    pick_release_archive,
)
from dpmm.core.graphics_stack import ZACHFIX_REPO, install_default_zachfix, safe_asset_filename
from dpmm.paths import AppPaths

_MOD_ID_CLEAN_RE = re.compile(r"[^A-Za-z0-9._-]+")


def make_unique_mod_id(raw_name: str, existing_mods: list[ModEntry]) -> str:
    """Derive a collision-free filesystem-safe mod_id."""
    stem = raw_name[:-7] if raw_name.lower().endswith(".tar.gz") else Path(raw_name).stem
    base = _MOD_ID_CLEAN_RE.sub("_", stem).strip("._-") or "mod"
    existing_ids = {m.mod_id.casefold() for m in existing_mods}
    candidate = base
    counter = 2
    while candidate.casefold() in existing_ids:
        candidate = f"{base}_{counter}"
        counter += 1
    return candidate


def _snapshot_customized_inis(mod_id: str, paths: AppPaths) -> dict[str, bytes]:
    """Capture user-modified INI files that differ from stored defaults before an update."""
    staging = paths.mods_dir / mod_id
    defaults = paths.defaults_dir / mod_id
    if not staging.is_dir():
        return {}
    preserved: dict[str, bytes] = {}
    for ini_path in staging.rglob("*"):
        if not ini_path.is_file() or ini_path.suffix.lower() != ".ini":
            continue
        rel = ini_path.relative_to(staging).as_posix()
        def_path = defaults / Path(*PurePosixPath(rel).parts)
        try:
            cur_bytes = ini_path.read_bytes()
            if not def_path.is_file() or cur_bytes != def_path.read_bytes():
                preserved[rel] = cur_bytes
        except OSError:
            continue
    return preserved


def _restore_customized_inis(mod_id: str, paths: AppPaths, preserved: dict[str, bytes]) -> None:
    if not preserved:
        return
    staging = paths.mods_dir / mod_id
    for rel, payload in preserved.items():
        target = staging / Path(*PurePosixPath(rel).parts)
        if target.parent.is_dir():
            target.write_bytes(payload)


def _download_release_archive(
    repo: str,
    rel: ReleaseInfo,
    paths: AppPaths,
    gh: GitHubClient,
) -> Path:
    asset = pick_release_archive(rel.assets)
    filename = safe_asset_filename(asset.name)
    repo_slug = _MOD_ID_CLEAN_RE.sub("_", repo).strip("._-") or "github_mod"
    downloads_dir = paths.cache_dir / "github_mods" / repo_slug
    dest = downloads_dir / filename
    if dest.resolve().parent != downloads_dir.resolve():
        raise SecurityError(f"Unsafe GitHub release asset path: {filename!r}")
    gh.download_asset(asset.browser_download_url, dest)
    return dest


def install_local_mod_archive(
    archive_path: Path,
    cfg: ManagerConfig,
    paths: AppPaths,
) -> ModEntry:
    """Import a local mod archive into staging, append to *cfg*, and save config."""
    mod_id = make_unique_mod_id(archive_path.name, cfg.mods)
    res = import_archive(archive_path, mod_id, paths)
    next_order = (max((m.order for m in cfg.mods), default=-1) + 1) if cfg.mods else 0
    entry = ModEntry(
        mod_id=res.mod_id,
        name=res.name,
        enabled=True,
        order=next_order,
        source=f"archive:{archive_path.name}",
        files=list(res.files),
    )
    cfg.mods.append(entry)
    save_config(paths.config_file, cfg)
    return entry


def install_github_mod_release(
    repo_input: str,
    cfg: ManagerConfig,
    paths: AppPaths,
    gh: GitHubClient,
) -> ModEntry:
    """Install (or update if already present) a mod from a GitHub repository's Releases."""
    repo, tag = parse_github_repo_input(repo_input)
    source_tag = f"github:{repo}"

    if repo.casefold() == ZACHFIX_REPO.casefold() and tag is None:
        return install_default_zachfix(cfg, paths, gh)

    rel = gh.get_release_by_tag(repo, tag) if tag else gh.get_latest_release(repo)
    archive_dest = _download_release_archive(repo, rel, paths, gh)

    repo_name = repo.split("/", 1)[1]
    existing = next(
        (m for m in cfg.mods if m.source.casefold() == source_tag.casefold()),
        None,
    )
    if existing is not None:
        return update_installed_mod(existing.mod_id, repo, rel, cfg, paths, gh, downloaded_archive=archive_dest)

    mod_id = make_unique_mod_id(repo_name, cfg.mods)
    res = import_archive(archive_dest, mod_id, paths, mod_name=repo_name)
    next_order = (max((m.order for m in cfg.mods), default=-1) + 1) if cfg.mods else 0
    entry = ModEntry(
        mod_id=res.mod_id,
        name=res.name,
        enabled=True,
        order=next_order,
        version=rel.tag_name,
        source=source_tag,
        files=list(res.files),
    )
    cfg.mods.append(entry)
    save_config(paths.config_file, cfg)
    return entry


def _load_local_catalog(paths: AppPaths) -> list[CatalogEntry]:
    cat_file = paths.assets_dir / "catalog.json"
    if not cat_file.is_file():
        return []
    try:
        return _parse_catalog_payload(json.loads(cat_file.read_text(encoding="utf-8")))
    except (OSError, ValueError, json.JSONDecodeError):
        return []


def resolve_mod_github_repo(
    mod: ModEntry,
    catalog_entries: list[CatalogEntry] | None = None,
) -> str | None:
    """Return 'owner/repo' if *mod* originates from a GitHub repository."""
    if mod.source.casefold().startswith("github:"):
        raw = mod.source.split(":", 1)[1].strip()
        try:
            repo, _ = parse_github_repo_input(raw)
            return repo
        except ValueError:
            return None

    if mod.source.casefold().startswith("catalog:") and catalog_entries:
        cat_id = mod.source.split(":", 1)[1].strip().casefold()
        for item in catalog_entries:
            if item.id.casefold() == cat_id and item.repo.strip():
                try:
                    repo, _ = parse_github_repo_input(item.repo)
                    return repo
                except ValueError:
                    return None

    if mod.mod_id.casefold() == "zachfix":
        return ZACHFIX_REPO

    return None


def check_mod_updates(
    cfg: ManagerConfig,
    paths: AppPaths,
    gh: GitHubClient,
) -> tuple[dict[str, tuple[str, ReleaseInfo]], list[str]]:
    """Query GitHub latest releases for all GitHub-backed mods in *cfg*."""
    catalog_entries = _load_local_catalog(paths)
    updates: dict[str, tuple[str, ReleaseInfo]] = {}
    errors: list[str] = []
    release_cache: dict[str, ReleaseInfo] = {}

    for mod in cfg.mods:
        repo = resolve_mod_github_repo(mod, catalog_entries)
        if not repo:
            continue
        cache_key = repo.casefold()
        try:
            rel = release_cache.get(cache_key)
            if rel is None:
                rel = gh.get_latest_release(repo, force_refresh=True)
                release_cache[cache_key] = rel
        except (OSError, ValueError, httpx.HTTPError, httpx.InvalidURL) as exc:
            errors.append(f"{mod.name} ({repo}): {exc}")
            continue

        if is_newer_version(mod.version, rel.tag_name):
            updates[mod.mod_id] = (repo, rel)

    return updates, errors


def update_installed_mod(
    mod_id: str,
    repo: str,
    rel: ReleaseInfo,
    cfg: ManagerConfig,
    paths: AppPaths,
    gh: GitHubClient,
    *,
    downloaded_archive: Path | None = None,
) -> ModEntry:
    """Download *rel*, replace staged files preserving user INIs, and redeploy if enabled."""
    target = next((m for m in cfg.mods if m.mod_id == mod_id), None)
    if target is None:
        raise ValueError(f"Unknown mod_id: {mod_id}")

    archive_path = (
        downloaded_archive
        if downloaded_archive is not None
        else _download_release_archive(repo, rel, paths, gh)
    )
    preserved_inis = _snapshot_customized_inis(target.mod_id, paths)
    res = import_archive(
        archive_path,
        target.mod_id,
        paths,
        mod_name=target.name,
        overwrite_defaults=True,
    )
    _restore_customized_inis(target.mod_id, paths, preserved_inis)

    if target.mod_id.casefold() == "zachfix":
        for sub_rel in (Path("ZachFix") / "textures" / "override", Path("ZachFix") / "glyphs"):
            (res.staging_dir / sub_rel).mkdir(parents=True, exist_ok=True)
            if game_detect.validate_game_dir(cfg.game_dir):
                (Path(cfg.game_dir) / sub_rel).mkdir(parents=True, exist_ok=True)

    target.version = rel.tag_name
    target.source = f"github:{repo}"
    target.files = list(res.files)
    save_config(paths.config_file, cfg)

    if target.enabled and game_detect.validate_game_dir(cfg.game_dir):
        deploy_mods(cfg, paths)

    return target
