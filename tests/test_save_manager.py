"""Tests for dpmm.core.save_manager."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from dpmm.core.save_manager import (
    create_auto_backup_if_changed,
    create_backup,
    delete_backup,
    list_backups,
    restore_backup,
)
from dpmm.paths import AppPaths


def test_empty_backups_and_missing_save(app_paths: AppPaths, game_dir: Path) -> None:
    assert list_backups(app_paths) == []
    with pytest.raises(FileNotFoundError):
        create_backup(game_dir, app_paths, label="slot1")


def test_rapid_backups_no_collision(
    app_paths: AppPaths,
    game_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sav = game_dir / "savedata" / "dp.sav"
    sav.parent.mkdir(parents=True, exist_ok=True)
    sav.write_bytes(b"SAVE_DATA_1")

    fixed_now = datetime(2026, 11, 25, 12, 0, 0, 123456, tzinfo=timezone.utc)

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now

    monkeypatch.setattr("dpmm.core.save_manager.datetime", FixedDateTime)

    b1 = create_backup(game_dir, app_paths, label="Chapter 1")
    b2 = create_backup(game_dir, app_paths, label="Chapter 1")
    b3 = create_backup(game_dir, app_paths, label="Chapter 1")

    ids = {b1.backup_id, b2.backup_id, b3.backup_id}
    assert len(ids) == 3
    assert len(list_backups(app_paths)) == 3


def test_restore_backup_creates_pre_restore_safety_backup(
    app_paths: AppPaths,
    game_dir: Path,
) -> None:
    sav = game_dir / "savedata" / "dp.sav"
    sav.parent.mkdir(parents=True, exist_ok=True)

    sav.write_bytes(b"OLD_SAVE")
    old_info = create_backup(game_dir, app_paths, label="before_boss")

    sav.write_bytes(b"CURRENT_SAVE")
    restored, safety = restore_backup(old_info.backup_id, game_dir, app_paths)

    assert restored.backup_id == old_info.backup_id
    assert safety is not None
    assert safety.is_safety_backup is True
    assert safety.file_path.read_bytes() == b"CURRENT_SAVE"
    assert sav.read_bytes() == b"OLD_SAVE"


def test_restore_backup_when_current_save_missing(
    app_paths: AppPaths,
    game_dir: Path,
) -> None:
    sav = game_dir / "savedata" / "dp.sav"
    sav.parent.mkdir(parents=True, exist_ok=True)
    sav.write_bytes(b"BACKUP_BYTES")
    info = create_backup(game_dir, app_paths, label="clean")

    sav.unlink()
    restored, safety = restore_backup(info.backup_id, game_dir, app_paths)
    assert restored.backup_id == info.backup_id
    assert safety is None
    assert sav.read_bytes() == b"BACKUP_BYTES"


def test_delete_backup_and_traversal_rejected(
    app_paths: AppPaths,
    game_dir: Path,
) -> None:
    sav = game_dir / "savedata" / "dp.sav"
    sav.parent.mkdir(parents=True, exist_ok=True)
    sav.write_bytes(b"SAVE")
    info = create_backup(game_dir, app_paths, label="temp")

    delete_backup(info.backup_id, app_paths)
    assert list_backups(app_paths) == []

    with pytest.raises(FileNotFoundError):
        delete_backup(info.backup_id, app_paths)

    for bad_id in ("", ".", "..", "../escape", "a/b", r"a\b", "C:evil"):
        with pytest.raises(ValueError):
            delete_backup(bad_id, app_paths)
        with pytest.raises(ValueError):
            restore_backup(bad_id, game_dir, app_paths)


def test_auto_backup_if_changed_dedupes_and_prunes_only_auto_backups(
    app_paths: AppPaths,
    game_dir: Path,
) -> None:
    sav = game_dir / "savedata" / "dp.sav"
    sav.parent.mkdir(parents=True, exist_ok=True)

    # Missing or empty dp.sav -> no backup
    info, h = create_auto_backup_if_changed(game_dir, app_paths, None)
    assert info is None and h is None
    sav.write_bytes(b"")
    info, h = create_auto_backup_if_changed(game_dir, app_paths, None)
    assert info is None and h is None

    # Create a manual backup that must never be pruned
    sav.write_bytes(b"MANUAL_SAVE")
    manual = create_backup(game_dir, app_paths, label="manual_keep")

    # 3 distinct auto saves with max_auto_backups=2 -> oldest auto pruned, manual preserved
    sav.write_bytes(b"AUTO_1")
    b1, h1 = create_auto_backup_if_changed(game_dir, app_paths, None, max_auto_backups=2)
    assert b1 is not None and b1.is_auto_backup is True and h1 is not None

    # Same content -> skipped
    b_dup, h_dup = create_auto_backup_if_changed(game_dir, app_paths, h1, max_auto_backups=2)
    assert b_dup is None and h_dup == h1

    sav.write_bytes(b"AUTO_2")
    b2, h2 = create_auto_backup_if_changed(game_dir, app_paths, h1, max_auto_backups=2)
    sav.write_bytes(b"AUTO_3")
    b3, h3 = create_auto_backup_if_changed(game_dir, app_paths, h2, max_auto_backups=2)
    assert b2 is not None and b3 is not None and h3 != h2

    remaining = list_backups(app_paths)
    rem_ids = {b.backup_id for b in remaining}
    assert manual.backup_id in rem_ids
    assert b1.backup_id not in rem_ids
    assert b2.backup_id in rem_ids and b3.backup_id in rem_ids
