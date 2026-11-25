"""Opaque-box E2E tests for F03 (Mod Deployer & Conflict Engine) and F04 (Save Backup Core)."""

from __future__ import annotations

import errno
import json
import os
import shutil
from pathlib import Path
from typing import Any

import pytest


def _import_mod_from_entries(
    archive_builder: Any,
    e2e_paths: Any,
    mod_id: str,
    entries: dict[str, bytes | str],
    *,
    name: str | None = None,
    enabled: bool = True,
    order: int = 0,
) -> Any:
    from dpmm.config import ModEntry
    from dpmm.core.archive_importer import import_archive

    zp = archive_builder.make_zip(f"{mod_id}.zip", entries)
    res = import_archive(zp, mod_id, e2e_paths, mod_name=name or mod_id)
    return ModEntry(
        mod_id=res.mod_id,
        name=res.name,
        enabled=enabled,
        order=order,
        files=res.files,
    )


# =============================================================================
# F03: Mod Deployer & Conflict Engine (Tier 1 — 6 tests)
# =============================================================================


@pytest.mark.tier1
def test_f03_t1_deploy_uses_hardlink_for_non_ini_and_atomic_copy_for_ini(
    e2e_env: Any, archive_builder: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dpmm.core.deployer import deploy_mods

    original_ini = b"; m1 settings\n[General]\nMode=1\n"
    m1 = _import_mod_from_entries(
        archive_builder,
        e2e_env.paths,
        "m1",
        {
            "updata/new.bin": b"NEW_MOD_BINARY_DATA",
            "scripts/m1.ini": original_ini,
        },
        order=0,
    )
    e2e_env.cfg.mods.append(m1)

    real_link = os.link
    link_attempts: list[tuple[Path, Path, bool]] = []

    def spy_link(src: Any, dst: Any) -> None:
        try:
            real_link(src, dst)
            link_attempts.append((Path(src), Path(dst), True))
        except OSError:
            link_attempts.append((Path(src), Path(dst), False))
            raise

    monkeypatch.setattr(os, "link", spy_link)
    report = deploy_mods(e2e_env.cfg, e2e_env.paths)
    assert "updata/new.bin" in report.deployed_files
    assert "scripts/m1.ini" in report.deployed_files

    staged_bin = e2e_env.paths.mods_dir / "m1" / "updata" / "new.bin"
    deployed_bin = e2e_env.game_dir / "updata" / "new.bin"
    assert deployed_bin.read_bytes() == b"NEW_MOD_BINARY_DATA"

    assert len(link_attempts) == 1
    assert link_attempts[0][0].resolve() == staged_bin.resolve()
    assert link_attempts[0][1].resolve() == deployed_bin.resolve()
    if link_attempts[0][2]:
        assert os.stat(deployed_bin).st_ino == os.stat(staged_bin).st_ino
        assert report.hardlinked_count == 1
    else:
        assert report.copied_count == 1

    staged_ini = e2e_env.paths.mods_dir / "m1" / "scripts" / "m1.ini"
    default_ini = e2e_env.paths.defaults_dir / "m1" / "scripts" / "m1.ini"
    deployed_ini = e2e_env.game_dir / "scripts" / "m1.ini"
    assert report.ini_copied_count == 1
    assert os.stat(deployed_ini).st_ino != os.stat(staged_ini).st_ino

    deployed_ini.write_bytes(b"; edited in game dir\n[General]\nMode=999\n")
    assert staged_ini.read_bytes() == original_ini
    assert default_ini.read_bytes() == original_ini


@pytest.mark.tier1
def test_f03_t1_vanilla_backup_created_before_overwrite_and_restored_on_disable(
    e2e_env: Any, archive_builder: Any
) -> None:
    from dpmm.core.deployer import deploy_mods, disable_mod

    m1 = _import_mod_from_entries(
        archive_builder,
        e2e_env.paths,
        "m1",
        {
            "updata/common.bin": b"MOD_COMMON_BIN",
            "scripts/added.asi": b"MZ_ADDED_ASI",
        },
        order=0,
    )
    e2e_env.cfg.mods.append(m1)

    deploy_mods(e2e_env.cfg, e2e_env.paths)
    assert (e2e_env.game_dir / "updata" / "common.bin").read_bytes() == b"MOD_COMMON_BIN"
    assert (e2e_env.game_dir / "scripts" / "added.asi").read_bytes() == b"MZ_ADDED_ASI"
    assert (
        e2e_env.paths.vanilla_backup_dir / "updata" / "common.bin"
    ).read_bytes() == b"VANILLA_COMMON_BIN"

    disable_mod("m1", e2e_env.cfg, e2e_env.paths)
    assert e2e_env.cfg.mods[0].enabled is False
    assert (e2e_env.game_dir / "updata" / "common.bin").read_bytes() == b"VANILLA_COMMON_BIN"
    assert not (e2e_env.game_dir / "scripts" / "added.asi").exists()


@pytest.mark.tier1
def test_f03_t1_load_order_priority_and_detect_conflicts(
    e2e_env: Any, archive_builder: Any
) -> None:
    from dpmm.core.deployer import deploy_mods, detect_conflicts

    m1 = _import_mod_from_entries(
        archive_builder,
        e2e_env.paths,
        "m1",
        {"updata/common.bin": b"FROM_M1"},
        order=0,
    )
    m2 = _import_mod_from_entries(
        archive_builder,
        e2e_env.paths,
        "m2",
        {"updata/common.bin": b"FROM_M2"},
        order=1,
    )
    e2e_env.cfg.mods.extend([m1, m2])

    conflicts = detect_conflicts(e2e_env.cfg.mods, e2e_env.paths)
    assert conflicts == {"updata/common.bin": ["m1", "m2"]}

    report = deploy_mods(e2e_env.cfg, e2e_env.paths)
    assert report.conflicts == {"updata/common.bin": ["m1", "m2"]}
    assert (e2e_env.game_dir / "updata" / "common.bin").read_bytes() == b"FROM_M2"


@pytest.mark.tier1
def test_f03_t1_uninstall_mod_removes_files_staging_defaults_and_config_entry(
    e2e_env: Any, archive_builder: Any
) -> None:
    from dpmm.config import load_config
    from dpmm.core.deployer import deploy_mods, uninstall_mod

    m1 = _import_mod_from_entries(
        archive_builder,
        e2e_env.paths,
        "m1",
        {
            "updata/common.bin": b"MOD_COMMON_BIN",
            "scripts/m1.asi": b"MZ_M1",
            "scripts/m1.ini": b"[M1]\nVal=1\n",
        },
        order=0,
    )
    e2e_env.cfg.mods.append(m1)
    deploy_mods(e2e_env.cfg, e2e_env.paths)

    uninstall_mod("m1", e2e_env.cfg, e2e_env.paths)
    assert e2e_env.cfg.mods == []
    assert load_config(e2e_env.paths.config_file).mods == []
    assert not (e2e_env.paths.mods_dir / "m1").exists()
    assert not (e2e_env.paths.defaults_dir / "m1").exists()
    assert not (e2e_env.game_dir / "scripts" / "m1.asi").exists()
    assert not (e2e_env.game_dir / "scripts" / "m1.ini").exists()
    assert (e2e_env.game_dir / "updata" / "common.bin").read_bytes() == b"VANILLA_COMMON_BIN"


@pytest.mark.tier1
def test_f03_t1_restore_vanilla_cleans_all_mods_and_restores_all_backups(
    e2e_env: Any, archive_builder: Any
) -> None:
    from dpmm.core.deployer import deploy_mods, restore_vanilla

    vanilla_common = (e2e_env.game_dir / "updata" / "common.bin").read_bytes()
    vanilla_hook = (e2e_env.game_dir / "scripts" / "vanilla_hook.ini").read_bytes()

    m1 = _import_mod_from_entries(
        archive_builder,
        e2e_env.paths,
        "m1",
        {
            "updata/common.bin": b"M1_COMMON",
            "scripts/mod1.asi": b"MZ_MOD1",
        },
        order=0,
    )
    m2 = _import_mod_from_entries(
        archive_builder,
        e2e_env.paths,
        "m2",
        {
            "scripts/vanilla_hook.ini": b"; overwritten hook\n[Core]\nEnabled=0\n",
            "addon/extra.dat": b"EXTRA_DAT",
        },
        order=1,
    )
    e2e_env.cfg.mods.extend([m1, m2])
    deploy_mods(e2e_env.cfg, e2e_env.paths)

    restore_vanilla(e2e_env.cfg, e2e_env.paths)
    assert (e2e_env.game_dir / "updata" / "common.bin").read_bytes() == vanilla_common
    assert (e2e_env.game_dir / "scripts" / "vanilla_hook.ini").read_bytes() == vanilla_hook
    assert not (e2e_env.game_dir / "scripts" / "mod1.asi").exists()
    assert not (e2e_env.game_dir / "addon" / "extra.dat").exists()

    manifest = json.loads(e2e_env.paths.manifest_file.read_text(encoding="utf-8"))
    assert manifest["deployed_files"] == []
    assert all(not m.enabled for m in e2e_env.cfg.mods)


@pytest.mark.tier1
def test_f03_t1_redeploy_after_reordering_flips_winner(
    e2e_env: Any, archive_builder: Any
) -> None:
    from dpmm.core.deployer import deploy_mods

    m1 = _import_mod_from_entries(
        archive_builder,
        e2e_env.paths,
        "m1",
        {"updata/common.bin": b"FROM_M1"},
        order=0,
    )
    m2 = _import_mod_from_entries(
        archive_builder,
        e2e_env.paths,
        "m2",
        {"updata/common.bin": b"FROM_M2"},
        order=1,
    )
    e2e_env.cfg.mods.extend([m1, m2])
    deploy_mods(e2e_env.cfg, e2e_env.paths)
    assert (e2e_env.game_dir / "updata" / "common.bin").read_bytes() == b"FROM_M2"

    m2.order = 0
    m1.order = 1
    deploy_mods(e2e_env.cfg, e2e_env.paths)
    assert (e2e_env.game_dir / "updata" / "common.bin").read_bytes() == b"FROM_M1"
    assert (
        e2e_env.paths.vanilla_backup_dir / "updata" / "common.bin"
    ).read_bytes() == b"VANILLA_COMMON_BIN"


# =============================================================================
# F03: Mod Deployer & Conflict Engine (Tier 2 — 7 tests)
# =============================================================================


@pytest.mark.tier2
def test_f03_t2_cross_drive_exdev_falls_back_to_copy2(
    e2e_env: Any, archive_builder: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dpmm.core.deployer import deploy_mods

    m1 = _import_mod_from_entries(
        archive_builder,
        e2e_env.paths,
        "m1",
        {"updata/big.bin": b"CROSS_DRIVE_PAYLOAD"},
        order=0,
    )
    e2e_env.cfg.mods.append(m1)

    def fail_link_exdev(src: Any, dst: Any) -> None:
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    monkeypatch.setattr(os, "link", fail_link_exdev)
    report = deploy_mods(e2e_env.cfg, e2e_env.paths)

    staged = e2e_env.paths.mods_dir / "m1" / "updata" / "big.bin"
    deployed = e2e_env.game_dir / "updata" / "big.bin"
    assert deployed.is_file()
    assert deployed.read_bytes() == b"CROSS_DRIVE_PAYLOAD"
    assert os.stat(deployed).st_ino != os.stat(staged).st_ino
    assert report.copied_count >= 1


@pytest.mark.tier2
def test_f03_t2_vanilla_backup_never_overwritten_on_subsequent_deploys(
    e2e_env: Any, archive_builder: Any
) -> None:
    from dpmm.core.deployer import deploy_mods, restore_vanilla

    m1 = _import_mod_from_entries(
        archive_builder,
        e2e_env.paths,
        "m1",
        {"updata/common.bin": b"M1_COMMON"},
        order=0,
    )
    e2e_env.cfg.mods.append(m1)
    deploy_mods(e2e_env.cfg, e2e_env.paths)

    m2 = _import_mod_from_entries(
        archive_builder,
        e2e_env.paths,
        "m2",
        {"updata/common.bin": b"M2_COMMON"},
        order=1,
    )
    e2e_env.cfg.mods.append(m2)
    deploy_mods(e2e_env.cfg, e2e_env.paths)

    assert (
        e2e_env.paths.vanilla_backup_dir / "updata" / "common.bin"
    ).read_bytes() == b"VANILLA_COMMON_BIN"
    restore_vanilla(e2e_env.cfg, e2e_env.paths)
    assert (e2e_env.game_dir / "updata" / "common.bin").read_bytes() == b"VANILLA_COMMON_BIN"


@pytest.mark.tier2
def test_f03_t2_disabled_mod_excluded_from_conflicts_and_deployment(
    e2e_env: Any, archive_builder: Any
) -> None:
    from dpmm.core.deployer import deploy_mods, detect_conflicts

    m1 = _import_mod_from_entries(
        archive_builder,
        e2e_env.paths,
        "m1",
        {"updata/common.bin": b"M1_COMMON"},
        enabled=True,
        order=0,
    )
    m2 = _import_mod_from_entries(
        archive_builder,
        e2e_env.paths,
        "m2",
        {
            "updata/common.bin": b"M2_COMMON",
            "scripts/m2_only.asi": b"MZ_M2_ONLY",
        },
        enabled=False,
        order=1,
    )
    e2e_env.cfg.mods.extend([m1, m2])

    assert detect_conflicts(e2e_env.cfg.mods, e2e_env.paths) == {}
    deploy_mods(e2e_env.cfg, e2e_env.paths)
    assert (e2e_env.game_dir / "updata" / "common.bin").read_bytes() == b"M1_COMMON"
    assert not (e2e_env.game_dir / "scripts" / "m2_only.asi").exists()


@pytest.mark.tier2
def test_f03_t2_deploy_cleans_stale_files_when_mod_files_shrink(
    e2e_env: Any, archive_builder: Any
) -> None:
    from dpmm.core.deployer import deploy_mods

    m1 = _import_mod_from_entries(
        archive_builder,
        e2e_env.paths,
        "m1",
        {
            "scripts/a.asi": b"MZ_A",
            "scripts/b.asi": b"MZ_B",
        },
        order=0,
    )
    e2e_env.cfg.mods.append(m1)
    deploy_mods(e2e_env.cfg, e2e_env.paths)
    assert (e2e_env.game_dir / "scripts" / "b.asi").is_file()

    (e2e_env.paths.mods_dir / "m1" / "scripts" / "b.asi").unlink()
    m1.files = ["scripts/a.asi"]
    deploy_mods(e2e_env.cfg, e2e_env.paths)

    assert (e2e_env.game_dir / "scripts" / "a.asi").is_file()
    assert not (e2e_env.game_dir / "scripts" / "b.asi").exists()


@pytest.mark.tier2
def test_f03_t2_disable_reapplies_lower_priority_mod_before_vanilla(
    e2e_env: Any, archive_builder: Any
) -> None:
    from dpmm.core.deployer import deploy_mods, disable_mod

    m1 = _import_mod_from_entries(
        archive_builder,
        e2e_env.paths,
        "m1",
        {"updata/common.bin": b"M1_LAYER"},
        order=0,
    )
    m2 = _import_mod_from_entries(
        archive_builder,
        e2e_env.paths,
        "m2",
        {"updata/common.bin": b"M2_LAYER"},
        order=1,
    )
    e2e_env.cfg.mods.extend([m1, m2])
    deploy_mods(e2e_env.cfg, e2e_env.paths)
    assert (e2e_env.game_dir / "updata" / "common.bin").read_bytes() == b"M2_LAYER"

    disable_mod("m2", e2e_env.cfg, e2e_env.paths)
    assert (e2e_env.game_dir / "updata" / "common.bin").read_bytes() == b"M1_LAYER"

    disable_mod("m1", e2e_env.cfg, e2e_env.paths)
    assert (e2e_env.game_dir / "updata" / "common.bin").read_bytes() == b"VANILLA_COMMON_BIN"


@pytest.mark.tier2
def test_f03_t2_deploy_with_empty_or_invalid_game_dir_fails_safely(
    tmp_path: Path, e2e_env: Any, archive_builder: Any
) -> None:
    from dpmm.core.deployer import deploy_mods

    m1 = _import_mod_from_entries(
        archive_builder,
        e2e_env.paths,
        "m1",
        {"scripts/a.asi": b"MZ_A"},
        order=0,
    )
    e2e_env.cfg.mods.append(m1)

    e2e_env.cfg.game_dir = ""
    with pytest.raises(ValueError):
        deploy_mods(e2e_env.cfg, e2e_env.paths)

    missing_dir = tmp_path / "nonexistent_game_dir"
    e2e_env.cfg.game_dir = str(missing_dir)
    with pytest.raises(FileNotFoundError):
        deploy_mods(e2e_env.cfg, e2e_env.paths)

    assert not missing_dir.exists()
    assert not e2e_env.paths.manifest_file.exists()


@pytest.mark.tier2
def test_f03_t2_case_insensitive_windows_conflict_detection(
    e2e_env: Any, archive_builder: Any
) -> None:
    from dpmm.core.deployer import detect_conflicts

    m1 = _import_mod_from_entries(
        archive_builder,
        e2e_env.paths,
        "m1",
        {"Scripts/Foo.asi": b"MZ_FOO_1"},
        order=0,
    )
    m2 = _import_mod_from_entries(
        archive_builder,
        e2e_env.paths,
        "m2",
        {"scripts/foo.asi": b"MZ_FOO_2"},
        order=1,
    )
    e2e_env.cfg.mods.extend([m1, m2])

    conflicts = detect_conflicts(e2e_env.cfg.mods, e2e_env.paths)
    assert len(conflicts) == 1
    owners = next(iter(conflicts.values()))
    assert owners == ["m1", "m2"]


# =============================================================================
# F04: Save Backup Core (Tier 1 — 5 tests)
# =============================================================================


@pytest.mark.tier1
def test_f04_t1_create_and_list_backup(e2e_paths: Any, fake_game_dir: Path) -> None:
    from dpmm.core.save_manager import create_backup, list_backups

    live_save = fake_game_dir / "savedata" / "dp.sav"
    expected_bytes = live_save.read_bytes()

    info = create_backup(fake_game_dir, e2e_paths, label="chapter1")
    backups = list_backups(e2e_paths)

    assert any(b.backup_id == info.backup_id for b in backups)
    assert info.file_path.is_file()
    assert info.file_path.is_relative_to(e2e_paths.save_backups_dir)
    assert info.file_path.read_bytes() == expected_bytes
    assert info.size_bytes == len(expected_bytes)
    assert info.label == "chapter1"


@pytest.mark.tier1
def test_f04_t1_restore_backup_creates_pre_restore_safety_backup(
    e2e_paths: Any, fake_game_dir: Path
) -> None:
    from dpmm.core.save_manager import create_backup, list_backups, restore_backup

    live_save = fake_game_dir / "savedata" / "dp.sav"
    s1 = b"SAVE_STATE_1_" + b"\x01" * 128
    s2 = b"SAVE_STATE_2_" + b"\x02" * 256
    live_save.write_bytes(s1)

    b1 = create_backup(fake_game_dir, e2e_paths, label="slot1")
    live_save.write_bytes(s2)

    restored, safety = restore_backup(b1.backup_id, fake_game_dir, e2e_paths)
    assert restored.backup_id == b1.backup_id
    assert live_save.read_bytes() == s1
    assert safety is not None
    assert safety.is_safety_backup is True
    assert safety.file_path.read_bytes() == s2
    assert any(b.backup_id == safety.backup_id for b in list_backups(e2e_paths))


@pytest.mark.tier1
def test_f04_t1_delete_backup_removes_entry_from_disk_and_listing(
    e2e_paths: Any, fake_game_dir: Path
) -> None:
    from dpmm.core.save_manager import create_backup, delete_backup, list_backups

    b1 = create_backup(fake_game_dir, e2e_paths, label="first")
    b2 = create_backup(fake_game_dir, e2e_paths, label="second")

    delete_backup(b1.backup_id, e2e_paths)
    remaining = list_backups(e2e_paths)
    assert [b.backup_id for b in remaining] == [b2.backup_id]
    assert not b1.file_path.exists()
    assert b2.file_path.is_file()


@pytest.mark.tier1
def test_f04_t1_multiple_backups_listed_newest_first(
    e2e_paths: Any, fake_game_dir: Path
) -> None:
    from dpmm.core.save_manager import create_backup, list_backups

    b1 = create_backup(fake_game_dir, e2e_paths, label="first")
    b2 = create_backup(fake_game_dir, e2e_paths, label="second")
    b3 = create_backup(fake_game_dir, e2e_paths, label="third")

    listed = list_backups(e2e_paths)
    assert len(listed) == 3
    assert len({b.backup_id for b in listed}) == 3
    assert [b.backup_id for b in listed] == [b3.backup_id, b2.backup_id, b1.backup_id]
    assert [b.label for b in listed] == ["third", "second", "first"]


@pytest.mark.tier1
def test_f04_t1_label_sanitization_creates_valid_windows_path(
    e2e_paths: Any, fake_game_dir: Path
) -> None:
    from dpmm.core.save_manager import create_backup, restore_backup

    live_save = fake_game_dir / "savedata" / "dp.sav"
    orig_bytes = live_save.read_bytes()

    info = create_backup(fake_game_dir, e2e_paths, label="Chapter 2: Rainy / Woods?")
    assert info.file_path.is_file()
    assert info.file_path.read_bytes() == orig_bytes

    live_save.write_bytes(b"MODIFIED")
    restore_backup(info.backup_id, fake_game_dir, e2e_paths)
    assert live_save.read_bytes() == orig_bytes


# =============================================================================
# F04: Save Backup Core (Tier 2 — 6 tests)
# =============================================================================


@pytest.mark.tier2
def test_f04_t2_create_backup_missing_save_file_raises(
    e2e_paths: Any, fake_game_dir: Path
) -> None:
    from dpmm.core.save_manager import create_backup

    (fake_game_dir / "savedata" / "dp.sav").unlink()
    with pytest.raises(FileNotFoundError):
        create_backup(fake_game_dir, e2e_paths, label="missing")

    assert list(e2e_paths.save_backups_dir.iterdir()) == []


@pytest.mark.tier2
def test_f04_t2_restore_nonexistent_backup_id_raises_without_modifying_live_save(
    e2e_paths: Any, fake_game_dir: Path
) -> None:
    from dpmm.core.save_manager import list_backups, restore_backup

    live_save = fake_game_dir / "savedata" / "dp.sav"
    live_save.write_bytes(b"LIVE_SAVE_UNCHANGED")

    with pytest.raises(FileNotFoundError):
        restore_backup("does_not_exist", fake_game_dir, e2e_paths)

    assert live_save.read_bytes() == b"LIVE_SAVE_UNCHANGED"
    assert list_backups(e2e_paths) == []


@pytest.mark.tier2
def test_f04_t2_restore_when_live_save_missing_returns_none_safety_backup_and_recreates_dir(
    e2e_paths: Any, fake_game_dir: Path
) -> None:
    from dpmm.core.save_manager import create_backup, restore_backup

    live_save = fake_game_dir / "savedata" / "dp.sav"
    s1 = b"BACKED_UP_SAVE"
    live_save.write_bytes(s1)

    b1 = create_backup(fake_game_dir, e2e_paths, label="good")
    shutil.rmtree(fake_game_dir / "savedata")

    restored, safety = restore_backup(b1.backup_id, fake_game_dir, e2e_paths)
    assert restored.backup_id == b1.backup_id
    assert safety is None
    assert live_save.is_file()
    assert live_save.read_bytes() == s1


@pytest.mark.tier2
def test_f04_t2_rapid_consecutive_backups_never_collide(
    e2e_paths: Any, fake_game_dir: Path
) -> None:
    from dpmm.core.save_manager import create_backup, list_backups

    ids = [
        create_backup(fake_game_dir, e2e_paths, label="spam").backup_id
        for _ in range(5)
    ]
    assert len(set(ids)) == 5
    assert len(list_backups(e2e_paths)) == 5


@pytest.mark.tier2
def test_f04_t2_delete_traversal_and_missing_backup_id_rejected(
    e2e_paths: Any,
) -> None:
    from dpmm.core.save_manager import delete_backup

    outside_dir = e2e_paths.app_root / "evil_escape"
    outside_dir.mkdir(parents=True, exist_ok=True)

    with pytest.raises(ValueError):
        delete_backup("../evil_escape", e2e_paths)
    assert outside_dir.is_dir()

    with pytest.raises(FileNotFoundError):
        delete_backup("missing_id", e2e_paths)


@pytest.mark.tier2
def test_f04_t2_list_backups_ignores_stray_empty_dirs_and_non_backup_files(
    e2e_paths: Any, fake_game_dir: Path
) -> None:
    from dpmm.core.save_manager import create_backup, list_backups

    valid = create_backup(fake_game_dir, e2e_paths, label="valid")
    (e2e_paths.save_backups_dir / "stray.txt").write_text("ignore me", encoding="utf-8")
    (e2e_paths.save_backups_dir / "empty_folder").mkdir(exist_ok=True)

    listed = list_backups(e2e_paths)
    assert [b.backup_id for b in listed] == [valid.backup_id]
