"""Save backup and atomic restore for Deadly Premonition savedata/dp.sav."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from dpmm.paths import AppPaths

_LABEL_CLEAN_RE = re.compile(r"[^A-Za-z0-9._-]+")


@dataclass
class SaveBackupInfo:
    backup_id: str
    created_at: str
    label: str
    file_path: Path
    size_bytes: int
    is_safety_backup: bool = False
    is_auto_backup: bool = False


def _validate_backup_id(backup_id: str, save_backups_dir: Path) -> Path:
    if (
        not backup_id
        or backup_id in {".", ".."}
        or any(ch in backup_id for ch in ("/", "\\", ":", "\x00"))
    ):
        raise ValueError(f"Invalid backup_id: {backup_id!r}")
    base = save_backups_dir.resolve()
    target = (base / backup_id).resolve()
    if target.parent != base:
        raise ValueError(f"backup_id escapes save_backups_dir: {backup_id!r}")
    return target


def _atomic_copy_file(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=dst.parent,
            prefix=".tmp_sav_",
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


def _atomic_write_json(dst: Path, payload: dict[str, object]) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=dst.parent,
            prefix=".tmp_meta_",
            suffix=".json",
            delete=False,
        ) as fh:
            tmp_path = fh.name
            json.dump(payload, fh, indent=2)
            fh.write("\n")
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


def _read_backup_info(backup_dir: Path) -> SaveBackupInfo:
    sav_path = backup_dir / "dp.sav"
    meta_path = backup_dir / "meta.json"
    meta: dict[str, object] = {}
    if meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            meta = {}

    stat_res = sav_path.stat()
    created_at = meta.get("created_at")
    if not created_at:
        created_at = datetime.fromtimestamp(stat_res.st_mtime, tz=timezone.utc).isoformat()
    return SaveBackupInfo(
        backup_id=str(meta.get("backup_id", backup_dir.name)),
        created_at=str(created_at),
        label=str(meta.get("label", "")),
        file_path=sav_path,
        size_bytes=int(meta.get("size_bytes", stat_res.st_size)),
        is_safety_backup=bool(meta.get("is_safety_backup", False)),
        is_auto_backup=bool(meta.get("is_auto_backup", False)),
    )


def list_backups(paths: AppPaths) -> list[SaveBackupInfo]:
    if not paths.save_backups_dir.is_dir():
        return []

    backups: list[SaveBackupInfo] = []
    for entry in paths.save_backups_dir.iterdir():
        if entry.is_dir() and (entry / "dp.sav").is_file():
            backups.append(_read_backup_info(entry))

    backups.sort(key=lambda b: (b.created_at, b.backup_id), reverse=True)
    return backups


def create_backup(
    game_dir: Path,
    paths: AppPaths,
    label: str = "",
    *,
    is_safety_backup: bool = False,
    is_auto_backup: bool = False,
) -> SaveBackupInfo:
    paths.save_backups_dir.mkdir(parents=True, exist_ok=True)
    src_sav = Path(game_dir) / "savedata" / "dp.sav"
    if not src_sav.is_file():
        raise FileNotFoundError(f"Save file not found: {src_sav}")

    now = datetime.now(timezone.utc)
    safe_label = _LABEL_CLEAN_RE.sub("_", label.strip()).strip("_")[:40]
    base_id = now.strftime("%Y%m%d_%H%M%S_%f")
    if safe_label:
        base_id = f"{base_id}_{safe_label}"

    backup_id = base_id
    counter = 1
    while (paths.save_backups_dir / backup_id).exists():
        backup_id = f"{base_id}_{counter}"
        counter += 1

    backup_dir = paths.save_backups_dir / backup_id
    backup_dir.mkdir(parents=False, exist_ok=False)

    dst_sav = backup_dir / "dp.sav"
    _atomic_copy_file(src_sav, dst_sav)

    size_bytes = dst_sav.stat().st_size
    created_at = now.isoformat()
    _atomic_write_json(
        backup_dir / "meta.json",
        {
            "backup_id": backup_id,
            "created_at": created_at,
            "label": label,
            "size_bytes": size_bytes,
            "is_safety_backup": is_safety_backup,
            "is_auto_backup": is_auto_backup,
        },
    )

    return SaveBackupInfo(
        backup_id=backup_id,
        created_at=created_at,
        label=label,
        file_path=dst_sav,
        size_bytes=size_bytes,
        is_safety_backup=is_safety_backup,
        is_auto_backup=is_auto_backup,
    )


def restore_backup(
    backup_id: str,
    game_dir: Path,
    paths: AppPaths,
) -> tuple[SaveBackupInfo, SaveBackupInfo | None]:
    backup_dir = _validate_backup_id(backup_id, paths.save_backups_dir)
    backup_sav = backup_dir / "dp.sav"
    if not backup_sav.is_file():
        raise FileNotFoundError(f"Backup not found: {backup_id}")

    restored_info = _read_backup_info(backup_dir)
    target_sav = Path(game_dir) / "savedata" / "dp.sav"

    safety_info: SaveBackupInfo | None = None
    if target_sav.is_file():
        safety_info = create_backup(
            game_dir,
            paths,
            label="pre_restore_safety",
            is_safety_backup=True,
        )

    _atomic_copy_file(backup_sav, target_sav)
    return restored_info, safety_info


def delete_backup(backup_id: str, paths: AppPaths) -> None:
    backup_dir = _validate_backup_id(backup_id, paths.save_backups_dir)
    if not backup_dir.is_dir():
        raise FileNotFoundError(f"Backup not found: {backup_id}")
    shutil.rmtree(backup_dir)


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(65536):
            h.update(chunk)
    return h.hexdigest()


def create_auto_backup_if_changed(
    game_dir: Path,
    paths: AppPaths,
    last_hash: str | None,
    *,
    max_auto_backups: int = 20,
) -> tuple[SaveBackupInfo | None, str | None]:
    """Create an auto backup if savedata/dp.sav exists, is non-empty, and changed since *last_hash*."""
    src_sav = Path(game_dir) / "savedata" / "dp.sav"
    if not src_sav.is_file() or src_sav.stat().st_size == 0:
        return None, last_hash

    digest = file_sha256(src_sav)
    if digest == last_hash:
        return None, last_hash

    info = create_backup(game_dir, paths, label="auto_save", is_auto_backup=True)

    keep = max(1, int(max_auto_backups))
    auto_backups = [b for b in list_backups(paths) if b.is_auto_backup]
    for old in auto_backups[keep:]:
        try:
            delete_backup(old.backup_id, paths)
        except (FileNotFoundError, ValueError, OSError):
            pass

    return info, digest
