"""Opaque-box E2E tests for F01 (Isolated Storage & Config) and F02 (Archive Importer)."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest


# =============================================================================
# F01: Isolated Storage & Config (Tier 1 — 5 tests)
# =============================================================================


@pytest.mark.tier1
def test_f01_t1_app_paths_layout_and_ensure_dirs(tmp_path: Path) -> None:
    from dpmm.paths import AppPaths

    app_root = tmp_path / "app"
    res_root = tmp_path / "res"
    res_root.mkdir(parents=True)

    paths = AppPaths.from_root(app_root, resource_root=res_root)
    paths.ensure_dirs()

    expected_dirs = [
        paths.mods_dir,
        paths.defaults_dir,
        paths.vanilla_backup_dir,
        paths.mods_source_dir,
        paths.save_backups_dir,
        paths.cache_dir,
        paths.ui_override_dir,
        paths.themes_dir,
    ]
    for d in expected_dirs:
        assert d.is_dir(), f"Expected writable directory to exist: {d}"
        assert d.parent == app_root.resolve()

    assert paths.app_root == app_root.resolve()
    assert paths.resource_root == res_root.resolve()
    assert paths.ui_dir == res_root.resolve() / "ui"
    assert paths.assets_dir == res_root.resolve() / "assets"
    assert paths.config_file == app_root.resolve() / "config.json"
    assert paths.manifest_file == app_root.resolve() / "deploy_manifest.json"
    assert list(res_root.iterdir()) == []


@pytest.mark.tier1
def test_f01_t1_resolve_ui_file_precedence(tmp_path: Path) -> None:
    from dpmm.paths import AppPaths

    res_root = tmp_path / "res"
    (res_root / "ui").mkdir(parents=True)
    (res_root / "ui" / "main_window.ui").write_text("<ui>DEFAULT_MAIN</ui>", encoding="utf-8")
    (res_root / "ui" / "setup_dialog.ui").write_text("<ui>DEFAULT_SETUP</ui>", encoding="utf-8")

    paths = AppPaths.from_root(tmp_path / "app", resource_root=res_root)
    paths.ensure_dirs()
    override_main = paths.ui_override_dir / "main_window.ui"
    override_main.write_text("<ui>OVERRIDE_MAIN</ui>", encoding="utf-8")

    assert paths.resolve_ui_file("main_window.ui") == override_main
    assert paths.resolve_ui_file("setup_dialog.ui") == paths.ui_dir / "setup_dialog.ui"


@pytest.mark.tier1
def test_f01_t1_resolve_theme_file_precedence(tmp_path: Path) -> None:
    from dpmm.paths import AppPaths

    res_root = tmp_path / "res"
    (res_root / "themes").mkdir(parents=True)
    bundled_theme = res_root / "themes" / "default.qss"
    bundled_theme.write_text("QWidget { color: white; }", encoding="utf-8")

    paths = AppPaths.from_root(tmp_path / "app", resource_root=res_root)
    paths.ensure_dirs()

    override_theme = paths.themes_dir / "default.qss"
    override_theme.write_text("QWidget { color: red; }", encoding="utf-8")
    assert paths.resolve_theme_file() == override_theme

    override_theme.unlink()
    assert paths.resolve_theme_file() == bundled_theme.resolve()


@pytest.mark.tier1
def test_f01_t1_config_save_and_load_roundtrip(e2e_paths: Any, fake_game_dir: Path) -> None:
    from dpmm.config import ManagerConfig, ModEntry, load_config, save_config

    cfg = ManagerConfig(
        game_dir=str(fake_game_dir),
        graphics_api="vulkan",
        reshade_enabled=True,
        hkcu_vulkan_layer=True,
        first_run_completed=True,
        mods=[
            ModEntry(
                mod_id="zachfix",
                name="ZachFix",
                enabled=True,
                order=0,
                version="1.5",
                source="github:h714je/ZachFix",
                files=["scripts/ZachFix.asi", "ZachFix.ini"],
            ),
            ModEntry(
                mod_id="hd_tex",
                name="HD Textures",
                enabled=False,
                order=1,
                version="2.0",
                source="local",
                files=["ZachFix/textures/override/AABBCCDD.dds"],
            ),
        ],
    )

    save_config(e2e_paths.config_file, cfg)
    raw_json = json.loads(e2e_paths.config_file.read_text(encoding="utf-8"))
    assert raw_json["graphics_api"] == "vulkan"
    assert len(raw_json["mods"]) == 2

    loaded = load_config(e2e_paths.config_file)
    assert loaded == cfg
    assert [m.order for m in loaded.mods] == [0, 1]


@pytest.mark.tier1
def test_f01_t1_load_config_defaults_when_missing(e2e_paths: Any) -> None:
    from dpmm.config import ManagerConfig, load_config

    if e2e_paths.config_file.exists():
        e2e_paths.config_file.unlink()

    cfg = load_config(e2e_paths.config_file)
    assert cfg == ManagerConfig(
        game_dir="",
        graphics_api="dx9",
        reshade_enabled=False,
        hkcu_vulkan_layer=False,
        first_run_completed=False,
        mods=[],
    )


# =============================================================================
# F01: Isolated Storage & Config (Tier 2 — 5 tests)
# =============================================================================


@pytest.mark.tier2
def test_f01_t2_app_paths_default_resource_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dpmm.paths import AppPaths

    dev_paths = AppPaths.from_root(tmp_path / "app_dev", resource_root=None)
    assert dev_paths.ui_dir == dev_paths.resource_root / "ui"
    assert dev_paths.assets_dir == dev_paths.resource_root / "assets"

    frozen_res = tmp_path / "meipass_bundle"
    frozen_res.mkdir(parents=True)
    monkeypatch.setattr(sys, "_MEIPASS", str(frozen_res), raising=False)
    frozen_paths = AppPaths.from_root(tmp_path / "app_frozen", resource_root=None)
    assert frozen_paths.resource_root == frozen_res.resolve()
    assert frozen_paths.ui_dir == frozen_res.resolve() / "ui"


@pytest.mark.tier2
def test_f01_t2_save_config_atomic_no_leftover_temps_and_preserves_old_on_failure(
    e2e_paths: Any, fake_game_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dpmm.config import ManagerConfig, load_config, save_config

    cfg1 = ManagerConfig(game_dir=str(fake_game_dir), graphics_api="dx9", first_run_completed=True)
    save_config(e2e_paths.config_file, cfg1)

    cfg2 = ManagerConfig(
        game_dir=str(fake_game_dir),
        graphics_api="vulkan",
        reshade_enabled=True,
        first_run_completed=True,
    )

    def fail_replace(src: Any, dst: Any) -> None:
        raise OSError("Simulated disk full during atomic replace")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(OSError, match="Simulated disk full"):
        save_config(e2e_paths.config_file, cfg2)

    monkeypatch.undo()
    assert load_config(e2e_paths.config_file) == cfg1
    leftovers = [p for p in e2e_paths.app_root.iterdir() if p.name.startswith(".tmp_")]
    assert leftovers == []

    save_config(e2e_paths.config_file, cfg2)
    assert load_config(e2e_paths.config_file) == cfg2
    leftovers_after = [p for p in e2e_paths.app_root.iterdir() if p.name.startswith(".tmp_")]
    assert leftovers_after == []


@pytest.mark.tier2
def test_f01_t2_load_config_corrupt_json_raises_cleanly(e2e_paths: Any) -> None:
    from dpmm.config import load_config

    e2e_paths.config_file.write_text("{corrupt json", encoding="utf-8")
    with pytest.raises(ValueError):
        load_config(e2e_paths.config_file)


@pytest.mark.tier2
def test_f01_t2_config_mods_normalized_by_order_on_load(e2e_paths: Any) -> None:
    from dpmm.config import load_config

    e2e_paths.config_file.write_text(
        json.dumps(
            {
                "game_dir": "C:/Games/DP",
                "graphics_api": "dx9",
                "mods": [
                    {"mod_id": "m2", "name": "Mod 2", "enabled": True, "order": 2},
                    {"mod_id": "m0", "name": "Mod 0", "enabled": True, "order": 0},
                    {"mod_id": "m1", "name": "Mod 1", "enabled": False, "order": 1},
                ],
            }
        ),
        encoding="utf-8",
    )

    loaded = load_config(e2e_paths.config_file)
    assert [(m.mod_id, m.order) for m in loaded.mods] == [
        ("m0", 0),
        ("m1", 1),
        ("m2", 2),
    ]


@pytest.mark.tier2
def test_f01_t2_resolve_ui_and_theme_ignores_empty_override_dir(
    e2e_paths: Any, e2e_resource_root: Path
) -> None:
    assert list(e2e_paths.ui_override_dir.iterdir()) == []
    assert list(e2e_paths.themes_dir.iterdir()) == []

    assert e2e_paths.resolve_ui_file("main_window.ui") == e2e_resource_root.resolve() / "ui" / "main_window.ui"
    assert e2e_paths.resolve_theme_file("default.qss") == e2e_resource_root.resolve() / "themes" / "default.qss"


# =============================================================================
# F02: Archive Importer & DP Normalizer (Tier 1 — 6 tests)
# =============================================================================


@pytest.mark.tier1
def test_f02_t1_import_zip_standard_dp_layout(e2e_paths: Any, archive_builder: Any) -> None:
    from dpmm.core.archive_importer import import_archive

    entries = archive_builder.dp_layout_entries("standard")
    zip_path = archive_builder.make_zip("standard_mod.zip", entries)

    res = import_archive(zip_path, "std_mod", e2e_paths, mod_name="Standard Mod")
    assert res.mod_id == "std_mod"
    assert res.name == "Standard Mod"
    assert res.staging_dir == e2e_paths.mods_dir / "std_mod"

    for rel, raw in entries.items():
        staged = res.staging_dir / rel
        assert staged.is_file(), f"Missing normalized staged file: {rel}"
        assert staged.read_bytes() == raw

    assert "scripts/hud.ini" in res.ini_files
    default_ini = e2e_paths.defaults_dir / "std_mod" / "scripts" / "hud.ini"
    assert default_ini.is_file()
    assert default_ini.read_bytes() == entries["scripts/hud.ini"]


@pytest.mark.tier1
def test_f02_t1_import_tar_gz_strips_single_wrapper_dir(
    e2e_paths: Any, archive_builder: Any
) -> None:
    from dpmm.core.archive_importer import import_archive

    entries = archive_builder.dp_layout_entries("single_wrapper")
    tgz_path = archive_builder.make_tar_gz("wrapped_mod.tar.gz", entries)

    res = import_archive(tgz_path, "wrapped_mod", e2e_paths)
    assert (res.staging_dir / "scripts" / "hud.asi").is_file()
    assert (res.staging_dir / "updata" / "patch.bin").is_file()
    assert not (res.staging_dir / "CoolMod_v1.0").exists()


@pytest.mark.tier1
def test_f02_t1_import_7z_archive_via_py7zr(e2e_paths: Any, archive_builder: Any) -> None:
    from dpmm.core.archive_importer import import_archive

    ini_bytes = b"; 7z mod ini\n[Main]\nEnabled=1\n"
    sevenz_path = archive_builder.make_7z(
        "mod_7z.7z",
        {
            "scripts/my7z.asi": b"MZ_7Z_ASI",
            "scripts/my7z.ini": ini_bytes,
        },
    )

    res = import_archive(sevenz_path, "sevenz_mod", e2e_paths)
    assert (res.staging_dir / "scripts" / "my7z.asi").read_bytes() == b"MZ_7Z_ASI"
    assert (res.staging_dir / "scripts" / "my7z.ini").read_bytes() == ini_bytes
    assert (e2e_paths.defaults_dir / "sevenz_mod" / "scripts" / "my7z.ini").read_bytes() == ini_bytes
    assert "scripts/my7z.asi" in res.files
    assert "scripts/my7z.ini" in res.files


@pytest.mark.tier1
def test_f02_t1_normalize_loose_asi_and_matching_ini_vs_root_zachfix_ini(
    e2e_paths: Any, archive_builder: Any
) -> None:
    from dpmm.core.archive_importer import import_archive

    entries = {}
    entries.update(archive_builder.dp_layout_entries("loose_asi"))
    entries.update(archive_builder.dp_layout_entries("root_zachfix"))
    zip_path = archive_builder.make_zip("loose_and_zachfix.zip", entries)

    res = import_archive(zip_path, "loose_mod", e2e_paths)
    assert (res.staging_dir / "scripts" / "tweaks.asi").is_file()
    assert (res.staging_dir / "scripts" / "tweaks.ini").is_file()
    assert (res.staging_dir / "scripts" / "ZachFix.asi").is_file()
    assert (res.staging_dir / "ZachFix.ini").is_file()
    assert not (res.staging_dir / "scripts" / "ZachFix.ini").exists()
    assert (res.staging_dir / "readme.txt").is_file()


@pytest.mark.tier1
def test_f02_t1_normalize_dpfix_and_8hex_textures(e2e_paths: Any, archive_builder: Any) -> None:
    from dpmm.core.archive_importer import import_archive

    entries = archive_builder.dp_layout_entries("dpfix_and_hex_textures")
    zip_path = archive_builder.make_zip("textures.zip", entries)

    res = import_archive(zip_path, "tex_mod", e2e_paths)
    override_dir = res.staging_dir / "ZachFix" / "textures" / "override"
    assert (override_dir / "11223344.png").read_bytes() == b"PNG_HEX_1"
    assert (override_dir / "DEADbeef.dds").read_bytes() == b"DDS_HEX_2"
    assert (override_dir / "A1B2C3D4.tga").read_bytes() == b"TGA_HEX_3"
    assert (override_dir / "00112233.bmp").read_bytes() == b"BMP_HEX_4"
    assert not (override_dir / "not_a_hex_texture.png").exists()
    assert (res.staging_dir / "not_a_hex_texture.png").read_bytes() == b"NON_HEX_PNG"


@pytest.mark.tier1
def test_f02_t1_defaults_captured_for_nested_inis_and_preserved_on_reimport(
    e2e_paths: Any, archive_builder: Any
) -> None:
    from dpmm.core.archive_importer import import_archive

    v1_zip = archive_builder.make_zip("m1_v1.zip", {"scripts/foo.ini": b"; v1\nKey=1\n"})
    import_archive(v1_zip, "m1", e2e_paths)

    staged_ini = e2e_paths.mods_dir / "m1" / "scripts" / "foo.ini"
    default_ini = e2e_paths.defaults_dir / "m1" / "scripts" / "foo.ini"
    assert default_ini.read_bytes() == b"; v1\nKey=1\n"

    staged_ini.write_bytes(b"; user edited\nKey=99\n")
    v2_zip = archive_builder.make_zip("m1_v2.zip", {"scripts/foo.ini": b"; v2\nKey=2\n"})
    import_archive(v2_zip, "m1", e2e_paths)

    assert staged_ini.read_bytes() == b"; v2\nKey=2\n"
    assert default_ini.read_bytes() == b"; v1\nKey=1\n"


# =============================================================================
# F02: Archive Importer & DP Normalizer (Tier 2 — 7 tests)
# =============================================================================


@pytest.mark.tier2
def test_f02_t2_zip_slip_dotdot_blocked(
    tmp_path: Path, e2e_paths: Any, archive_builder: Any
) -> None:
    from dpmm.core.archive_importer import SecurityError, import_archive

    evil_zip = archive_builder.make_zip(
        "evil_dotdot.zip",
        {
            "../escaped.txt": b"PWNED",
            "scripts/../../evil.dll": b"EVIL_DLL",
        },
    )

    with pytest.raises((SecurityError, ValueError)):
        import_archive(evil_zip, "evil_mod", e2e_paths)

    assert not (tmp_path / "escaped.txt").exists()
    assert not (e2e_paths.mods_dir / "escaped.txt").exists()
    assert not (e2e_paths.app_root / "evil.dll").exists()
    assert not (e2e_paths.mods_dir / "evil_mod").exists()


@pytest.mark.tier2
def test_f02_t2_zip_slip_drive_letter_unc_and_absolute_paths_blocked(
    e2e_paths: Any, archive_builder: Any
) -> None:
    from dpmm.core.archive_importer import SecurityError, import_archive

    cases = [
        ("drive.zip", {"C:\\Temp\\pwn.txt": b"PWN"}, "evil_drive"),
        ("unc.zip", {"\\\\evilserver\\share\\pwn.dll": b"PWN"}, "evil_unc"),
        ("abs.zip", {"/etc/passwd": b"PWN"}, "evil_abs"),
    ]
    for fname, entries, mod_id in cases:
        zp = archive_builder.make_zip(fname, entries)
        with pytest.raises((SecurityError, ValueError)):
            import_archive(zp, mod_id, e2e_paths)
        assert not (e2e_paths.mods_dir / mod_id).exists()


@pytest.mark.tier2
def test_f02_t2_tar_gz_traversal_and_symlink_blocked(
    tmp_path: Path, e2e_paths: Any, archive_builder: Any
) -> None:
    from dpmm.core.archive_importer import SecurityError, import_archive

    trav_tgz = archive_builder.make_tar_gz(
        "trav.tar.gz",
        {"../escape_tar.txt": b"PWN"},
    )
    with pytest.raises((SecurityError, ValueError)):
        import_archive(trav_tgz, "tar_trav", e2e_paths)
    assert not (tmp_path / "escape_tar.txt").exists()
    assert not (e2e_paths.mods_dir / "tar_trav").exists()

    sym_tgz = archive_builder.make_tar_gz(
        "sym.tar.gz",
        {"scripts/ok.txt": b"ok"},
        symlinks={"scripts/badlink": "../../outside"},
    )
    with pytest.raises((SecurityError, ValueError)):
        import_archive(sym_tgz, "tar_sym", e2e_paths)
    assert not (e2e_paths.mods_dir / "tar_sym").exists()


@pytest.mark.tier2
def test_f02_t2_zip_symlink_entry_blocked(e2e_paths: Any, archive_builder: Any) -> None:
    from dpmm.core.archive_importer import SecurityError, import_archive

    sym_zip = archive_builder.make_zip(
        "sym.zip",
        {"scripts/ok.txt": b"ok"},
        symlinks={"scripts/link": "../../secret"},
    )
    with pytest.raises((SecurityError, ValueError)):
        import_archive(sym_zip, "sym_mod", e2e_paths)
    assert not (e2e_paths.mods_dir / "sym_mod").exists()


@pytest.mark.tier2
def test_f02_t2_corrupt_or_unsupported_archive_fails_cleanly_without_partial_staging(
    e2e_paths: Any, archive_builder: Any
) -> None:
    from dpmm.core.archive_importer import import_archive

    corrupt_zip = archive_builder.make_corrupt("broken.zip")
    unsupported_txt = archive_builder.make_corrupt("notes.txt", b"plain text")

    for bad_path, mod_id in ((corrupt_zip, "broken_zip"), (unsupported_txt, "bad_ext")):
        with pytest.raises(ValueError):
            import_archive(bad_path, mod_id, e2e_paths)
        assert not (e2e_paths.mods_dir / mod_id).exists()

    temp_leftovers = [p for p in e2e_paths.mods_dir.iterdir() if p.name.startswith(".")]
    assert temp_leftovers == []


@pytest.mark.tier2
def test_f02_t2_multi_root_archive_does_not_strip_unrelated_top_dirs(
    e2e_paths: Any, archive_builder: Any
) -> None:
    from dpmm.core.archive_importer import import_archive

    multi_zip = archive_builder.make_zip(
        "multi_root.zip",
        {
            "scripts/a.asi": b"MZ_A",
            "updata/b.bin": b"BIN_B",
        },
    )
    res = import_archive(multi_zip, "multi_mod", e2e_paths)
    assert (res.staging_dir / "scripts" / "a.asi").is_file()
    assert (res.staging_dir / "updata" / "b.bin").is_file()


@pytest.mark.tier2
def test_f02_t2_optional_rar_behavior_with_available_host_tools(
    e2e_paths: Any, archive_builder: Any
) -> None:
    from dpmm.core.archive_importer import import_archive

    dummy_rar = archive_builder.make_corrupt("invalid.rar", b"Rar!\x1a\x07\x00CORRUPT")
    with pytest.raises((ValueError, RuntimeError)):
        import_archive(dummy_rar, "rar_mod", e2e_paths)
    assert not (e2e_paths.mods_dir / "rar_mod").exists()
