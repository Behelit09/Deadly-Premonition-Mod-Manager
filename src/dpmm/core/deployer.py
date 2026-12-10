"""Mod deployment, conflict detection, vanilla backup, and restoration."""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath
from typing import Literal

from dpmm.config import ManagerConfig, ModEntry, save_config
from dpmm.paths import AppPaths

_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_MOD_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")


@dataclass
class DeployedFileEntry:
    rel_path: str
    mod_id: str
    mode: Literal["hardlink", "copy", "ini_copy"]


@dataclass
class DeployManifest:
    deployed_files: list[DeployedFileEntry] = field(default_factory=list)
    created_dirs: list[str] = field(default_factory=list)


@dataclass
class DeployReport:
    deployed_files: list[str] = field(default_factory=list)
    hardlinked_count: int = 0
    copied_count: int = 0
    ini_copied_count: int = 0
    backed_up_files: list[str] = field(default_factory=list)
    restored_files: list[str] = field(default_factory=list)
    removed_files: list[str] = field(default_factory=list)
    conflicts: dict[str, list[str]] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


@dataclass
class RestoreReport:
    removed_files: list[str] = field(default_factory=list)
    restored_files: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class OverwriteReport:
    overwritten_files: list[str] = field(default_factory=list)
    removed_from_mods: list[tuple[str, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _validate_mod_id(mod_id: str, paths: AppPaths) -> str:
    if not mod_id or mod_id in {".", ".."} or not _MOD_ID_RE.fullmatch(mod_id):
        raise ValueError(f"Invalid mod_id: {mod_id!r}")
    if (paths.mods_dir / mod_id).resolve().parent != paths.mods_dir.resolve():
        raise ValueError(f"mod_id escapes mods_dir: {mod_id!r}")
    if (paths.defaults_dir / mod_id).resolve().parent != paths.defaults_dir.resolve():
        raise ValueError(f"mod_id escapes defaults_dir: {mod_id!r}")
    return mod_id


def _validate_game_dir(cfg: ManagerConfig) -> Path:
    if not cfg.game_dir or not cfg.game_dir.strip():
        raise ValueError("game_dir must not be empty")
    game_dir = Path(cfg.game_dir).resolve()
    if not game_dir.is_dir():
        raise FileNotFoundError(f"Game directory does not exist: {game_dir}")
    return game_dir


def _validate_rel_path(raw: str, root: Path | None = None) -> PurePosixPath:
    if not raw or "\x00" in raw:
        raise ValueError(f"Invalid relative path: {raw!r}")
    if raw.startswith(("/", "\\")) or _DRIVE_RE.match(raw):
        raise ValueError(f"Absolute path not allowed: {raw!r}")
    parts = [p for p in raw.replace("\\", "/").split("/") if p not in ("", ".")]
    if not parts or ".." in parts:
        raise ValueError(f"Path traversal not allowed: {raw!r}")
    rel = PurePosixPath(*parts)
    if root is not None:
        resolved_root = root.resolve()
        if not (resolved_root / Path(*rel.parts)).resolve().is_relative_to(resolved_root):
            raise ValueError(f"Relative path escapes root: {raw!r}")
    return rel


def _atomic_copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=dst.parent,
            prefix=".tmp_deploy_",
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


def _load_manifest(path: Path) -> DeployManifest:
    if not path.is_file():
        return DeployManifest()
    raw = json.loads(path.read_text(encoding="utf-8"))
    entries = [
        DeployedFileEntry(
            rel_path=str(item["rel_path"]),
            mod_id=str(item["mod_id"]),
            mode=item.get("mode", "copy"),
        )
        for item in raw.get("deployed_files", [])
    ]
    created_dirs = [str(d) for d in raw.get("created_dirs", [])]
    return DeployManifest(deployed_files=entries, created_dirs=created_dirs)


def _save_manifest(path: Path, manifest: DeployManifest) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "deployed_files": [asdict(e) for e in manifest.deployed_files],
        "created_dirs": manifest.created_dirs,
    }
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=".tmp_manifest_",
            suffix=".json",
            delete=False,
        ) as fh:
            tmp_path = fh.name
            json.dump(payload, fh, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _collect_mod_files(mod: ModEntry, paths: AppPaths) -> list[tuple[PurePosixPath, Path]]:
    _validate_mod_id(mod.mod_id, paths)
    staging_dir = paths.mods_dir / mod.mod_id
    results: list[tuple[PurePosixPath, Path]] = []
    if staging_dir.is_dir():
        for file_path in sorted(staging_dir.rglob("*")):
            if file_path.is_file() and not file_path.is_symlink():
                rel = _validate_rel_path(file_path.relative_to(staging_dir).as_posix(), staging_dir)
                results.append((rel, file_path))
    else:
        for rel_str in mod.files:
            rel = _validate_rel_path(rel_str, staging_dir)
            results.append((rel, staging_dir / Path(*rel.parts)))
    return results


def _collect_mod_dirs(mod: ModEntry, paths: AppPaths) -> list[PurePosixPath]:
    _validate_mod_id(mod.mod_id, paths)
    staging_dir = paths.mods_dir / mod.mod_id
    if not staging_dir.is_dir():
        return []
    results: list[PurePosixPath] = []
    for root, dirs, _ in os.walk(staging_dir, followlinks=False):
        root_path = Path(root)
        valid_dirs: list[str] = []
        for d in sorted(dirs):
            candidate = root_path / d
            if candidate.is_symlink():
                continue
            valid_dirs.append(d)
            rel = _validate_rel_path(candidate.relative_to(staging_dir).as_posix(), staging_dir)
            results.append(rel)
        dirs[:] = valid_dirs
    return results


def _prune_empty_dirs(root: Path, rel_dirs: list[str]) -> None:
    for rel_dir in reversed(rel_dirs):
        try:
            rel = _validate_rel_path(rel_dir, root)
        except ValueError:
            continue
        target_dir = root / Path(*rel.parts)
        try:
            if target_dir.is_dir():
                target_dir.rmdir()
        except OSError:
            pass


def _ensure_target_dir(
    game_dir: Path,
    rel_dir: PurePosixPath,
    created_dirs: list[str],
    created_set: set[str],
) -> None:
    current = game_dir
    parts_acc: list[str] = []
    for part in rel_dir.parts:
        parts_acc.append(part)
        current = current / part
        if not current.exists():
            current.mkdir()
            rel_dir_key = "/".join(parts_acc)
            if rel_dir_key.casefold() not in created_set:
                created_set.add(rel_dir_key.casefold())
                created_dirs.append(rel_dir_key)


def _ensure_target_parents(
    game_dir: Path,
    rel: PurePosixPath,
    created_dirs: list[str],
    created_set: set[str],
) -> None:
    if len(rel.parts) > 1:
        _ensure_target_dir(game_dir, rel.parent, created_dirs, created_set)


def detect_conflicts(mods: list[ModEntry], paths: AppPaths) -> dict[str, list[str]]:
    enabled_mods = sorted((m for m in mods if m.enabled), key=lambda m: m.order)
    by_casefold: dict[str, tuple[str, list[str]]] = {}

    for mod in enabled_mods:
        for rel, _ in _collect_mod_files(mod, paths):
            rel_str = rel.as_posix()
            key = rel_str.casefold()
            if key not in by_casefold:
                by_casefold[key] = (rel_str, [mod.mod_id])
            else:
                display, owners = by_casefold[key]
                if mod.mod_id not in owners:
                    owners.append(mod.mod_id)

    return {
        display: owners
        for display, owners in by_casefold.values()
        if len(owners) >= 2
    }


def deploy_mods(cfg: ManagerConfig, paths: AppPaths) -> DeployReport:
    game_dir = _validate_game_dir(cfg)
    enabled_mods = sorted((m for m in cfg.mods if m.enabled), key=lambda m: m.order)
    for mod in enabled_mods:
        _validate_mod_id(mod.mod_id, paths)
    paths.ensure_dirs()

    old_manifest = _load_manifest(paths.manifest_file)
    report = DeployReport(conflicts=detect_conflicts(cfg.mods, paths))

    winners: dict[str, tuple[PurePosixPath, str, Path]] = {}
    for mod in enabled_mods:
        for rel, src_path in _collect_mod_files(mod, paths):
            winners[rel.as_posix().casefold()] = (rel, mod.mod_id, src_path)

    for entry in old_manifest.deployed_files:
        rel = _validate_rel_path(entry.rel_path, game_dir)
        key = rel.as_posix().casefold()
        target = game_dir / Path(*rel.parts)

        if target.exists() or target.is_symlink():
            target.unlink()
            report.removed_files.append(rel.as_posix())

        backup = paths.vanilla_backup_dir / Path(*rel.parts)
        if backup.is_file() and key not in winners:
            _atomic_copy(backup, target)
            backup.unlink()
            report.restored_files.append(rel.as_posix())

    _prune_empty_dirs(game_dir, old_manifest.created_dirs)

    new_entries: list[DeployedFileEntry] = []
    created_dirs: list[str] = []
    created_set: set[str] = set()

    for rel, mod_id, src_path in winners.values():
        if not src_path.is_file():
            report.warnings.append(f"Missing staged file for {mod_id}: {rel.as_posix()}")
            continue

        target = game_dir / Path(*rel.parts)
        backup = paths.vanilla_backup_dir / Path(*rel.parts)

        if target.exists() or target.is_symlink():
            if target.is_file() and not backup.exists():
                _atomic_copy(target, backup)
                report.backed_up_files.append(rel.as_posix())
            if target.is_file() or target.is_symlink():
                target.unlink()

        _ensure_target_parents(game_dir, rel, created_dirs, created_set)

        mode: Literal["hardlink", "copy", "ini_copy"]
        if rel.suffix.lower() == ".ini":
            _atomic_copy(src_path, target)
            mode = "ini_copy"
            report.ini_copied_count += 1
        else:
            try:
                os.link(src_path, target)
                mode = "hardlink"
                report.hardlinked_count += 1
            except OSError:
                _atomic_copy(src_path, target)
                mode = "copy"
                report.copied_count += 1

        new_entries.append(
            DeployedFileEntry(rel_path=rel.as_posix(), mod_id=mod_id, mode=mode)
        )
        report.deployed_files.append(rel.as_posix())

    for mod in enabled_mods:
        for dir_rel in _collect_mod_dirs(mod, paths):
            _ensure_target_dir(game_dir, dir_rel, created_dirs, created_set)

    _save_manifest(
        paths.manifest_file,
        DeployManifest(deployed_files=new_entries, created_dirs=created_dirs),
    )
    return report


def disable_mod(mod_id: str, cfg: ManagerConfig, paths: AppPaths) -> DeployReport:
    _validate_mod_id(mod_id, paths)
    target_mod = next((m for m in cfg.mods if m.mod_id == mod_id), None)
    if target_mod is None:
        raise ValueError(f"Unknown mod_id: {mod_id}")
    target_mod.enabled = False
    report = deploy_mods(cfg, paths)
    save_config(paths.config_file, cfg)
    return report


def uninstall_mod(mod_id: str, cfg: ManagerConfig, paths: AppPaths) -> DeployReport:
    _validate_mod_id(mod_id, paths)
    idx = next((i for i, m in enumerate(cfg.mods) if m.mod_id == mod_id), None)
    if idx is None:
        raise ValueError(f"Unknown mod_id: {mod_id}")
    cfg.mods.pop(idx)
    for new_order, remaining in enumerate(sorted(cfg.mods, key=lambda m: m.order)):
        remaining.order = new_order

    has_valid_game_dir = bool(cfg.game_dir and cfg.game_dir.strip() and Path(cfg.game_dir).is_dir())
    if has_valid_game_dir:
        report = deploy_mods(cfg, paths)
    else:
        report = DeployReport(
            warnings=["Skipped game folder cleanup because game directory is not configured."]
        )

    for directory in (paths.mods_dir / mod_id, paths.defaults_dir / mod_id):
        if directory.exists():
            shutil.rmtree(directory)

    save_config(paths.config_file, cfg)
    return report


def restore_vanilla(cfg: ManagerConfig, paths: AppPaths) -> RestoreReport:
    game_dir = _validate_game_dir(cfg)
    paths.ensure_dirs()

    manifest = _load_manifest(paths.manifest_file)
    report = RestoreReport()

    for entry in manifest.deployed_files:
        rel = _validate_rel_path(entry.rel_path, game_dir)
        target = game_dir / Path(*rel.parts)
        if target.exists() or target.is_symlink():
            target.unlink()
            report.removed_files.append(rel.as_posix())

    _prune_empty_dirs(game_dir, manifest.created_dirs)

    if paths.vanilla_backup_dir.is_dir():
        for backup_file in sorted(paths.vanilla_backup_dir.rglob("*")):
            if not backup_file.is_file():
                continue
            rel = _validate_rel_path(
                backup_file.relative_to(paths.vanilla_backup_dir).as_posix(),
                game_dir,
            )
            target = game_dir / Path(*rel.parts)
            _atomic_copy(backup_file, target)
            backup_file.unlink()
            report.restored_files.append(rel.as_posix())

        for root, dirs, _ in os.walk(paths.vanilla_backup_dir, topdown=False):
            for d in dirs:
                try:
                    (Path(root) / d).rmdir()
                except OSError:
                    pass

    _save_manifest(paths.manifest_file, DeployManifest())
    for mod in cfg.mods:
        mod.enabled = False
    save_config(paths.config_file, cfg)
    return report


def _prune_empty_parents(stop_root: Path, start_dir: Path) -> None:
    current = start_dir
    resolved_stop = stop_root.resolve()
    while current.resolve() != resolved_stop and current.resolve().is_relative_to(resolved_stop):
        try:
            if current.is_dir():
                current.rmdir()
        except OSError:
            break
        current = current.parent


def resolve_conflicts_overwrite(cfg: ManagerConfig, paths: AppPaths) -> OverwriteReport:
    """Keep the highest-priority enabled mod's copy of each conflicting file and delete duplicates from lower mods."""
    enabled_mods = sorted((m for m in cfg.mods if m.enabled), key=lambda m: m.order)
    for mod in enabled_mods:
        _validate_mod_id(mod.mod_id, paths)

    by_casefold: dict[str, list[tuple[ModEntry, PurePosixPath, Path]]] = {}
    for mod in enabled_mods:
        for rel, src_path in _collect_mod_files(mod, paths):
            by_casefold.setdefault(rel.as_posix().casefold(), []).append((mod, rel, src_path))

    report = OverwriteReport()
    removed_keys_by_mod: dict[str, set[str]] = {}

    for key, occurrences in by_casefold.items():
        unique_by_mod: dict[str, tuple[ModEntry, PurePosixPath, Path]] = {}
        for mod, rel, src_path in occurrences:
            unique_by_mod[mod.mod_id] = (mod, rel, src_path)
        if len(unique_by_mod) < 2:
            continue

        ordered_items = list(unique_by_mod.values())
        winner_mod, winner_rel, _ = ordered_items[-1]
        loser_ids: list[str] = []

        for loser_mod, loser_rel, loser_src in ordered_items[:-1]:
            if loser_src.is_file() or loser_src.is_symlink():
                loser_src.unlink()
                _prune_empty_parents(paths.mods_dir / loser_mod.mod_id, loser_src.parent)
            default_copy = paths.defaults_dir / loser_mod.mod_id / Path(*loser_rel.parts)
            if default_copy.is_file() or default_copy.is_symlink():
                default_copy.unlink()
                _prune_empty_parents(paths.defaults_dir / loser_mod.mod_id, default_copy.parent)
            removed_keys_by_mod.setdefault(loser_mod.mod_id, set()).add(key)
            report.removed_from_mods.append((loser_mod.mod_id, loser_rel.as_posix()))
            loser_ids.append(loser_mod.mod_id)

        report.overwritten_files.append(
            f"{winner_rel.as_posix()} (kept {winner_mod.mod_id}, removed from {', '.join(loser_ids)})"
        )

    for mod in enabled_mods:
        removed_keys = removed_keys_by_mod.get(mod.mod_id)
        if removed_keys:
            mod.files = [
                f for f in mod.files if f.replace("\\", "/").strip("/").casefold() not in removed_keys
            ]

    if cfg.game_dir and cfg.game_dir.strip() and Path(cfg.game_dir).is_dir():
        deploy_report = deploy_mods(cfg, paths)
        report.warnings.extend(deploy_report.warnings)

    save_config(paths.config_file, cfg)
    return report
