"""Tests for dpmm.core.deployer."""

from __future__ import annotations

import errno
import io
import json
import os
import zipfile
from pathlib import Path

import httpx
import pytest

from dpmm.config import ManagerConfig, ModEntry
from dpmm.core.deployer import (
    _collect_mod_files,
    deploy_mods,
    detect_conflicts,
    disable_mod,
    resolve_conflicts_overwrite,
    restore_vanilla,
    uninstall_mod,
)
from dpmm.core.github_client import GitHubClient
from dpmm.core.graphics_stack import install_default_zachfix
from dpmm.paths import AppPaths


def _stage_mod(
    paths: AppPaths,
    mod_id: str,
    files: dict[str, bytes],
    *,
    order: int = 0,
    enabled: bool = True,
) -> ModEntry:
    mod_root = paths.mods_dir / mod_id
    def_root = paths.defaults_dir / mod_id
    rel_list: list[str] = []
    for rel, data in files.items():
        staged = mod_root / rel
        staged.parent.mkdir(parents=True, exist_ok=True)
        staged.write_bytes(data)
        if rel.lower().endswith(".ini"):
            dfile = def_root / rel
            dfile.parent.mkdir(parents=True, exist_ok=True)
            dfile.write_bytes(data)
        rel_list.append(rel)
    return ModEntry(mod_id=mod_id, name=mod_id, enabled=enabled, order=order, files=rel_list)


def _hardlinks_allowed(tmp_path: Path) -> bool:
    src = tmp_path / ".link_probe_src"
    dst = tmp_path / ".link_probe_dst"
    src.write_bytes(b"p")
    try:
        os.link(src, dst)
        return True
    except OSError:
        return False
    finally:
        for p in (dst, src):
            try:
                p.unlink()
            except OSError:
                pass


def test_hardlink_and_ini_isolation(
    tmp_path: Path,
    app_paths: AppPaths,
    game_dir: Path,
    manager_config: ManagerConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = _stage_mod(
        app_paths,
        "zachfix",
        {
            "scripts/ZachFix.asi": b"ASI_BYTES",
            "ZachFix.ini": b"[Display]\nWidth=1280\n",
        },
    )
    manager_config.mods = [mod]

    report = deploy_mods(manager_config, app_paths)
    deployed_asi = game_dir / "scripts" / "ZachFix.asi"
    staged_asi = app_paths.mods_dir / "zachfix" / "scripts" / "ZachFix.asi"
    deployed_ini = game_dir / "ZachFix.ini"
    staged_ini = app_paths.mods_dir / "zachfix" / "ZachFix.ini"
    default_ini = app_paths.defaults_dir / "zachfix" / "ZachFix.ini"

    assert report.ini_copied_count == 1
    assert deployed_asi.read_bytes() == b"ASI_BYTES"

    if _hardlinks_allowed(tmp_path):
        assert report.hardlinked_count == 1
        assert report.copied_count == 0
        assert os.stat(deployed_asi).st_nlink > 1
        assert os.stat(deployed_asi).st_ino == os.stat(staged_asi).st_ino
    else:
        # Windows AppContainer sandbox blocks CreateHardLinkW; verify graceful fallback
        assert report.copied_count == 1
        # Also verify deployer calls os.link for .asi and NEVER for .ini
        link_calls: list[tuple[Path, Path]] = []

        def tracked_link(src, dst):
            link_calls.append((Path(src), Path(dst)))
            Path(dst).write_bytes(Path(src).read_bytes())

        monkeypatch.setattr("dpmm.core.deployer.os.link", tracked_link)
        tracked_report = deploy_mods(manager_config, app_paths)
        assert tracked_report.hardlinked_count == 1
        assert tracked_report.ini_copied_count == 1
        assert link_calls == [(staged_asi, deployed_asi)]

    assert os.stat(deployed_ini).st_nlink == 1
    assert os.stat(deployed_ini).st_ino != os.stat(staged_ini).st_ino

    deployed_ini.write_text("[Display]\nWidth=3840\n", encoding="utf-8")
    assert staged_ini.read_text(encoding="utf-8") == "[Display]\nWidth=1280\n"
    assert default_ini.read_text(encoding="utf-8") == "[Display]\nWidth=1280\n"


def test_cross_drive_exdev_copy_fallback(
    app_paths: AppPaths,
    game_dir: Path,
    manager_config: ManagerConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = _stage_mod(app_paths, "tex", {"ZachFix/textures/override/deadbeef.dds": b"DDS_DATA"})
    manager_config.mods = [mod]

    def fake_link(_src, _dst):
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    monkeypatch.setattr("dpmm.core.deployer.os.link", fake_link)
    report = deploy_mods(manager_config, app_paths)

    assert report.hardlinked_count == 0
    assert report.copied_count == 1
    deployed = game_dir / "ZachFix" / "textures" / "override" / "deadbeef.dds"
    assert deployed.read_bytes() == b"DDS_DATA"
    assert os.stat(deployed).st_nlink == 1


def test_conflicts_case_insensitive_and_load_order(
    app_paths: AppPaths,
    game_dir: Path,
    manager_config: ManagerConfig,
) -> None:
    m1 = _stage_mod(app_paths, "mod1", {"scripts/Shared.asi": b"MOD1"}, order=1, enabled=True)
    m2 = _stage_mod(app_paths, "mod2", {"scripts/shared.asi": b"MOD2"}, order=2, enabled=True)
    m3 = _stage_mod(app_paths, "mod3", {"scripts/shared.asi": b"MOD3"}, order=0, enabled=False)
    manager_config.mods = [m2, m3, m1]

    conflicts = detect_conflicts(manager_config.mods, app_paths)
    assert conflicts == {"scripts/Shared.asi": ["mod1", "mod2"]}

    report = deploy_mods(manager_config, app_paths)
    assert report.conflicts == {"scripts/Shared.asi": ["mod1", "mod2"]}
    assert (game_dir / "scripts" / "shared.asi").read_bytes() == b"MOD2"


def test_multi_deploy_preserves_vanilla_backup(
    app_paths: AppPaths,
    game_dir: Path,
    manager_config: ManagerConfig,
) -> None:
    vanilla_file = game_dir / "scripts" / "common.asi"
    vanilla_file.parent.mkdir(parents=True, exist_ok=True)
    vanilla_file.write_bytes(b"VANILLA")

    m1 = _stage_mod(app_paths, "mod1", {"scripts/common.asi": b"MOD1"}, order=1)
    m2 = _stage_mod(app_paths, "mod2", {"scripts/common.asi": b"MOD2"}, order=2, enabled=False)
    manager_config.mods = [m1, m2]

    r1 = deploy_mods(manager_config, app_paths)
    assert r1.backed_up_files == ["scripts/common.asi"]
    assert vanilla_file.read_bytes() == b"MOD1"
    backup_file = app_paths.vanilla_backup_dir / "scripts" / "common.asi"
    assert backup_file.read_bytes() == b"VANILLA"

    m2.enabled = True
    r2 = deploy_mods(manager_config, app_paths)
    assert r2.backed_up_files == []
    assert vanilla_file.read_bytes() == b"MOD2"
    assert backup_file.read_bytes() == b"VANILLA"

    disable_mod("mod2", manager_config, app_paths)
    assert vanilla_file.read_bytes() == b"MOD1"
    assert backup_file.read_bytes() == b"VANILLA"

    disable_mod("mod1", manager_config, app_paths)
    assert vanilla_file.read_bytes() == b"VANILLA"
    assert not backup_file.exists()


def test_uninstall_mod_and_restore_vanilla(
    app_paths: AppPaths,
    game_dir: Path,
    manager_config: ManagerConfig,
) -> None:
    preexisting_dir = game_dir / "scripts"
    preexisting_dir.mkdir()
    vanilla_bin = preexisting_dir / "base.asi"
    vanilla_bin.write_bytes(b"BASE_VANILLA")

    m1 = _stage_mod(
        app_paths,
        "mod1",
        {
            "scripts/base.asi": b"OVERRIDE",
            "new_dir/sub/extra.bin": b"EXTRA",
        },
        order=0,
    )
    m2 = _stage_mod(app_paths, "mod2", {"addon/cool.bin": b"COOL"}, order=1)
    manager_config.mods = [m1, m2]
    deploy_mods(manager_config, app_paths)

    assert (game_dir / "new_dir" / "sub" / "extra.bin").is_file()
    assert (game_dir / "addon" / "cool.bin").is_file()

    uninstall_mod("mod2", manager_config, app_paths)
    assert not (game_dir / "addon" / "cool.bin").exists()
    assert not (game_dir / "addon").exists()
    assert not (app_paths.mods_dir / "mod2").exists()
    assert not (app_paths.defaults_dir / "mod2").exists()
    assert [m.mod_id for m in manager_config.mods] == ["mod1"]

    restore_report = restore_vanilla(manager_config, app_paths)
    assert "scripts/base.asi" in restore_report.restored_files
    assert vanilla_bin.read_bytes() == b"BASE_VANILLA"
    assert not (game_dir / "new_dir").exists()
    assert preexisting_dir.is_dir()
    assert all(not m.enabled for m in manager_config.mods)


def test_invalid_game_dir_rejected(app_paths: AppPaths, tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        deploy_mods(ManagerConfig(game_dir=""), app_paths)

    with pytest.raises(FileNotFoundError):
        deploy_mods(ManagerConfig(game_dir=str(tmp_path / "missing_game")), app_paths)


@pytest.mark.parametrize("bad_id", ["", ".", "..", "../../victim", "a/b", "a\\b", "c:mod"])
def test_traversal_mod_id_rejected_across_deployer(
    tmp_path: Path,
    app_paths: AppPaths,
    manager_config: ManagerConfig,
    bad_id: str,
) -> None:
    victim_dir = tmp_path / "victim"
    victim_dir.mkdir(parents=True, exist_ok=True)
    victim_file = victim_dir / "important.txt"
    victim_file.write_text("KEEP", encoding="utf-8")

    bad_mod = ModEntry(mod_id=bad_id, name="Evil", enabled=True, order=0, files=[])
    manager_config.mods = [bad_mod]

    with pytest.raises(ValueError):
        _collect_mod_files(bad_mod, app_paths)

    with pytest.raises(ValueError):
        deploy_mods(manager_config, app_paths)

    with pytest.raises(ValueError):
        disable_mod(bad_id, manager_config, app_paths)

    with pytest.raises(ValueError):
        uninstall_mod(bad_id, manager_config, app_paths)

    assert victim_file.read_text(encoding="utf-8") == "KEEP"
    assert len(manager_config.mods) == 1


def test_install_default_zachfix_empty_game_dir_then_deploy_and_restore(
    app_paths: AppPaths,
    game_dir: Path,
) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("ZachFix.asi", b"ZF_ASI")
        zf.writestr("ZachFix.ini", b"[Display]\nWidth=1280\n")
    zf_zip = buf.getvalue()

    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("h714je/ZachFix/releases/latest"):
            return httpx.Response(
                200,
                json={
                    "tag_name": "v1.5",
                    "assets": [
                        {"name": "ZachFix.zip", "browser_download_url": "https://dl.invalid/ZachFix.zip"}
                    ],
                },
            )
        if url == "https://dl.invalid/ZachFix.zip":
            return httpx.Response(200, content=zf_zip)
        return httpx.Response(404)

    cfg = ManagerConfig(game_dir="")
    with httpx.Client(transport=httpx.MockTransport(_handler)) as client:
        gh = GitHubClient(app_paths.cache_dir, client=client)
        entry = install_default_zachfix(cfg, app_paths, gh)

    assert entry.enabled is True
    assert not (game_dir / "ZachFix").exists()

    # Now user sets game_dir and deploys
    cfg.game_dir = str(game_dir)
    deploy_mods(cfg, app_paths)

    override_dir = game_dir / "ZachFix" / "textures" / "override"
    glyphs_dir = game_dir / "ZachFix" / "glyphs"
    assert override_dir.is_dir()
    assert glyphs_dir.is_dir()

    manifest = json.loads(app_paths.manifest_file.read_text(encoding="utf-8"))
    assert "ZachFix/textures/override" in manifest["created_dirs"]
    assert "ZachFix/glyphs" in manifest["created_dirs"]

    # Disable removes empty mod dirs; re-enabling + deploy recreates them
    disable_mod("zachfix", cfg, app_paths)
    assert not glyphs_dir.exists()
    assert not override_dir.exists()

    cfg.mods[0].enabled = True
    deploy_mods(cfg, app_paths)
    assert override_dir.is_dir()
    assert glyphs_dir.is_dir()

    # User places a custom texture in override dir; restore_vanilla removes empty glyphs
    # while preserving override dir and the user's file
    user_tex = override_dir / "deadbeef.dds"
    user_tex.write_bytes(b"USER_TEX")
    restore_vanilla(cfg, app_paths)
    assert not glyphs_dir.exists()
    assert override_dir.is_dir()
    assert user_tex.read_bytes() == b"USER_TEX"


def test_uninstall_mod_without_game_dir_cleans_staging_and_reindexes_order(
    app_paths: AppPaths,
) -> None:
    from dpmm.config import load_config, save_config

    m1 = _stage_mod(app_paths, "mod1", {"a.asi": b"A"}, order=0)
    m2 = _stage_mod(app_paths, "mod2", {"b.asi": b"B"}, order=1)
    cfg = ManagerConfig(game_dir="", mods=[m1, m2])
    save_config(app_paths.config_file, cfg)

    report = uninstall_mod("mod1", cfg, app_paths)
    assert report.warnings
    assert not (app_paths.mods_dir / "mod1").exists()
    assert not (app_paths.defaults_dir / "mod1").exists()
    assert (app_paths.mods_dir / "mod2").is_dir()

    reloaded = load_config(app_paths.config_file)
    assert [(m.mod_id, m.order) for m in reloaded.mods] == [("mod2", 0)]


def test_resolve_conflicts_overwrite_keeps_highest_order_winner_and_cleans_losers(
    app_paths: AppPaths,
    game_dir: Path,
) -> None:
    from dpmm.config import load_config, save_config

    m1 = _stage_mod(
        app_paths,
        "mod1",
        {"scripts/Shared.asi": b"MOD1", "extra/keep1.bin": b"KEEP1"},
        order=0,
        enabled=True,
    )
    m2 = _stage_mod(
        app_paths,
        "mod2",
        {"scripts/shared.asi": b"MOD2", "extra/keep2.bin": b"KEEP2"},
        order=1,
        enabled=True,
    )
    m3_disabled = _stage_mod(
        app_paths,
        "mod3",
        {"scripts/shared.asi": b"MOD3_DISABLED"},
        order=2,
        enabled=False,
    )
    cfg = ManagerConfig(game_dir=str(game_dir), mods=[m1, m2, m3_disabled])
    save_config(app_paths.config_file, cfg)
    deploy_mods(cfg, app_paths)

    assert detect_conflicts(cfg.mods, app_paths) == {"scripts/Shared.asi": ["mod1", "mod2"]}

    report = resolve_conflicts_overwrite(cfg, app_paths)
    assert len(report.overwritten_files) == 1
    assert report.removed_from_mods == [("mod1", "scripts/Shared.asi")]
    assert detect_conflicts(cfg.mods, app_paths) == {}

    assert not (app_paths.mods_dir / "mod1" / "scripts" / "Shared.asi").exists()
    assert not (app_paths.mods_dir / "mod1" / "scripts").exists()
    assert (app_paths.mods_dir / "mod1" / "extra" / "keep1.bin").is_file()
    assert (app_paths.mods_dir / "mod2" / "scripts" / "shared.asi").read_bytes() == b"MOD2"
    assert (app_paths.mods_dir / "mod3" / "scripts" / "shared.asi").read_bytes() == b"MOD3_DISABLED"
    assert (game_dir / "scripts" / "shared.asi").read_bytes() == b"MOD2"
    assert (game_dir / "extra" / "keep1.bin").read_bytes() == b"KEEP1"

    reloaded = load_config(app_paths.config_file)
    assert reloaded.mods[0].files == ["extra/keep1.bin"]
