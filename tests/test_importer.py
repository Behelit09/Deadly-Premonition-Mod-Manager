"""Tests for AppPaths, ManagerConfig, and archive_importer."""

from __future__ import annotations

import io
import json
import stat
import subprocess
import tarfile
import zipfile
from pathlib import Path

import py7zr
import pytest

from dpmm.config import ManagerConfig, ModEntry, load_config, save_config
from dpmm.core.archive_importer import SecurityError, _validate_member_path, import_archive
from dpmm.paths import AppPaths


def _make_zip(path: Path, entries: dict[str, bytes], symlinks: dict[str, str] | None = None) -> None:
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
        if symlinks:
            for name, target in symlinks.items():
                info = zipfile.ZipInfo(name)
                info.create_system = 3
                info.external_attr = (stat.S_IFLNK | 0o777) << 16
                zf.writestr(info, target.encode("utf-8"))


def _make_tar_gz(path: Path, entries: dict[str, bytes], symlinks: dict[str, str] | None = None) -> None:
    with tarfile.open(path, "w:gz") as tf:
        for name, data in entries.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
        if symlinks:
            for name, target in symlinks.items():
                info = tarfile.TarInfo(name=name)
                info.type = tarfile.SYMTYPE
                info.linkname = target
                tf.addfile(info)


def _make_7z(path: Path, src_root: Path, entries: dict[str, bytes]) -> None:
    src_root.mkdir(parents=True, exist_ok=True)
    with py7zr.SevenZipFile(path, "w") as szf:
        for rel, data in entries.items():
            dest = src_root / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            szf.write(dest, arcname=rel)


def test_app_paths_dirs_and_overrides(tmp_path: Path) -> None:
    app_root = tmp_path / "portable"
    res_root = tmp_path / "bundled"
    (res_root / "ui").mkdir(parents=True)
    (res_root / "themes").mkdir(parents=True)
    (res_root / "ui" / "main_window.ui").write_text("<ui>base</ui>", encoding="utf-8")
    (res_root / "themes" / "default.qss").write_text("QWidget {}", encoding="utf-8")

    paths = AppPaths.from_root(app_root, res_root)
    paths.ensure_dirs()

    for expected_dir in (
        paths.mods_dir,
        paths.defaults_dir,
        paths.vanilla_backup_dir,
        paths.mods_source_dir,
        paths.save_backups_dir,
        paths.cache_dir,
        paths.ui_override_dir,
        paths.themes_dir,
    ):
        assert expected_dir.is_dir()

    assert paths.resolve_ui_file("main_window.ui") == res_root / "ui" / "main_window.ui"
    assert paths.resolve_theme_file("default.qss") == res_root / "themes" / "default.qss"

    override_ui = paths.ui_override_dir / "main_window.ui"
    override_ui.write_text("<ui>custom</ui>", encoding="utf-8")
    override_qss = paths.themes_dir / "default.qss"
    override_qss.write_text("QWidget { color: red; }", encoding="utf-8")

    assert paths.resolve_ui_file("main_window.ui") == override_ui
    assert paths.resolve_theme_file("default.qss") == override_qss


def test_config_roundtrip_and_sorting(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.json"
    assert load_config(cfg_path) == ManagerConfig()

    cfg = ManagerConfig(
        game_dir=str(tmp_path / "game"),
        graphics_api="vulkan",
        reshade_enabled=True,
        hkcu_vulkan_layer=True,
        first_run_completed=True,
        mods=[
            ModEntry(mod_id="b", name="Mod B", enabled=False, order=2, files=["scripts/b.asi"]),
            ModEntry(mod_id="a", name="Mod A", enabled=True, order=0, version="1.0", files=["scripts/a.asi"]),
        ],
    )
    save_config(cfg_path, cfg)

    assert not list(tmp_path.glob(".tmp_config_*"))
    loaded = load_config(cfg_path)
    assert loaded.graphics_api == "vulkan"
    assert loaded.reshade_enabled is True
    assert loaded.hkcu_vulkan_layer is True
    assert loaded.first_run_completed is True
    assert [m.mod_id for m in loaded.mods] == ["a", "b"]


@pytest.mark.parametrize("ext", ["zip", "tar.gz", "tgz", "7z"])
def test_import_supported_archive_formats(tmp_path: Path, app_paths: AppPaths, ext: str) -> None:
    archive = tmp_path / f"CoolMod.{ext}"
    entries = {
        "CoolMod_v1/scripts/CoolMod.asi": b"ASI",
        "CoolMod_v1/scripts/CoolMod.ini": b"[Main]\nEnabled=1\n",
    }
    if ext == "zip":
        _make_zip(archive, entries)
    elif ext in ("tar.gz", "tgz"):
        _make_tar_gz(archive, entries)
    else:
        _make_7z(archive, tmp_path / "src_7z", entries)

    res = import_archive(archive, "cool_mod", app_paths)
    assert res.mod_id == "cool_mod"
    assert res.name == "CoolMod"
    assert res.files == ["scripts/CoolMod.asi", "scripts/CoolMod.ini"]
    assert res.ini_files == ["scripts/CoolMod.ini"]
    assert (app_paths.mods_dir / "cool_mod" / "scripts" / "CoolMod.asi").read_bytes() == b"ASI"
    assert (app_paths.defaults_dir / "cool_mod" / "scripts" / "CoolMod.ini").is_file()


def test_dp_layout_normalization_rules(tmp_path: Path, app_paths: AppPaths) -> None:
    archive = tmp_path / "dp_pack.zip"
    _make_zip(
        archive,
        {
            "__MACOSX/._junk": b"mac",
            "WrapperDir/.DS_Store": b"ds",
            "WrapperDir/ZachFix.asi": b"ZASI",
            "WrapperDir/ZachFix.ini": b"[Display]\nWidth=1920\n",
            "WrapperDir/ExtraFix.asi": b"EASI",
            "WrapperDir/ExtraFix.ini": b"[Extra]\nFlag=1\n",
            "WrapperDir/dpfix/tex_override/sub/deadbeef.dds": b"DDS1",
            "WrapperDir/CAFEBABE.png": b"PNGHEX",
            "WrapperDir/readme_logo.png": b"PNGNORMAL",
            "WrapperDir/UpData/patch.bin": b"UP",
            "WrapperDir/updata_eu/eu.bin": b"EU",
            "WrapperDir/Addon/extra.bin": b"ADD",
        },
    )

    res = import_archive(archive, "zachfix", app_paths, mod_name="ZachFix")
    assert res.name == "ZachFix"
    assert res.files == sorted(
        [
            "ZachFix.ini",
            "ZachFix/textures/override/CAFEBABE.png",
            "ZachFix/textures/override/sub/deadbeef.dds",
            "addon/extra.bin",
            "readme_logo.png",
            "scripts/ExtraFix.asi",
            "scripts/ExtraFix.ini",
            "scripts/ZachFix.asi",
            "updata/patch.bin",
            "updata_eu/eu.bin",
        ]
    )
    assert res.ini_files == ["ZachFix.ini", "scripts/ExtraFix.ini"]


def test_known_dp_root_dir_is_not_stripped(tmp_path: Path, app_paths: AppPaths) -> None:
    archive = tmp_path / "bare_scripts.zip"
    _make_zip(archive, {"Scripts/MapFix.asi": b"ASI"})
    res = import_archive(archive, "mapfix", app_paths)
    assert res.files == ["scripts/MapFix.asi"]


def test_defaults_not_overwritten_unless_requested(tmp_path: Path, app_paths: AppPaths) -> None:
    arc1 = tmp_path / "mod_v1.zip"
    _make_zip(arc1, {"ZachFix.ini": b"[Main]\nVal=1\n"})
    import_archive(arc1, "zach", app_paths)

    default_ini = app_paths.defaults_dir / "zach" / "ZachFix.ini"
    assert default_ini.read_bytes() == b"[Main]\nVal=1\n"

    arc2 = tmp_path / "mod_v2.zip"
    _make_zip(arc2, {"ZachFix.ini": b"[Main]\nVal=2\n"})
    import_archive(arc2, "zach", app_paths, overwrite_defaults=False)
    assert (app_paths.mods_dir / "zach" / "ZachFix.ini").read_bytes() == b"[Main]\nVal=2\n"
    assert default_ini.read_bytes() == b"[Main]\nVal=1\n"

    import_archive(arc2, "zach", app_paths, overwrite_defaults=True)
    assert default_ini.read_bytes() == b"[Main]\nVal=2\n"


@pytest.mark.parametrize(
    "bad_member",
    [
        "../evil.txt",
        "sub/../../evil.txt",
        "/abs/evil.txt",
        r"C:\evil.txt",
        r"\\server\share\evil.txt",
    ],
)
def test_zip_slip_and_bad_paths_blocked(tmp_path: Path, app_paths: AppPaths, bad_member: str) -> None:
    archive = tmp_path / "evil.zip"
    _make_zip(archive, {bad_member: b"pwn"})
    with pytest.raises(SecurityError):
        import_archive(archive, "evil_mod", app_paths)


def test_null_byte_member_path_blocked() -> None:
    with pytest.raises(SecurityError):
        _validate_member_path("bad\x00name.txt")


def test_tar_slip_and_symlinks_blocked(tmp_path: Path, app_paths: AppPaths) -> None:
    tar_trav = tmp_path / "trav.tar.gz"
    _make_tar_gz(tar_trav, {"../../evil.txt": b"pwn"})
    with pytest.raises(SecurityError):
        import_archive(tar_trav, "evil_tar", app_paths)

    tar_sym = tmp_path / "sym.tar.gz"
    _make_tar_gz(tar_sym, {"good.txt": b"ok"}, symlinks={"evil_link": "/etc/passwd"})
    with pytest.raises(SecurityError):
        import_archive(tar_sym, "evil_tar_sym", app_paths)

    zip_sym = tmp_path / "sym.zip"
    _make_zip(zip_sym, {"good.txt": b"ok"}, symlinks={"evil_link": "../outside"})
    with pytest.raises(SecurityError):
        import_archive(zip_sym, "evil_zip_sym", app_paths)


def test_7z_traversal_and_symlink_blocked(
    tmp_path: Path,
    app_paths: AppPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive = tmp_path / "sample.7z"
    _make_7z(archive, tmp_path / "src_7z", {"ok.txt": b"hi"})

    class FakeInfo:
        def __init__(self, filename: str, is_symlink: bool = False) -> None:
            self.filename = filename
            self.is_symlink = is_symlink

    class Fake7z:
        def __init__(self, *_a, **_kw) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_a) -> None:
            pass

        def list(self):
            return [FakeInfo("ok.txt", is_symlink=True)]

    monkeypatch.setattr("dpmm.core.archive_importer.py7zr.SevenZipFile", Fake7z)
    with pytest.raises(SecurityError):
        import_archive(archive, "evil_7z", app_paths)


@pytest.mark.parametrize("bad_id", ["", ".", "..", "../escape", "a/b", "a\\b", "c:mod"])
def test_bad_mod_id_rejected(tmp_path: Path, app_paths: AppPaths, bad_id: str) -> None:
    archive = tmp_path / "ok.zip"
    _make_zip(archive, {"scripts/a.asi": b"1"})
    with pytest.raises(SecurityError):
        import_archive(archive, bad_id, app_paths)


def test_rar_missing_tool_and_mocked_7z_extract(
    tmp_path: Path,
    app_paths: AppPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rar_file = tmp_path / "mod.rar"
    rar_file.write_bytes(b"Rar!\x1a\x07\x00")

    monkeypatch.setattr("dpmm.core.archive_importer._find_rar_extractor", lambda: None)
    with pytest.raises(RuntimeError):
        import_archive(rar_file, "rar_mod", app_paths)

    monkeypatch.setattr(
        "dpmm.core.archive_importer._find_rar_extractor",
        lambda: ("7z", Path("C:/fake/7z.exe")),
    )

    def fake_run(cmd, **_kw):
        if cmd[1] == "l":
            slt = (
                "Path = ModWrap/scripts/Test.asi\n"
                "Size = 3\n"
                "Attributes = A\n"
                "Mode = -rw-rw-rw-\n\n"
            )
            return subprocess.CompletedProcess(cmd, 0, stdout=slt, stderr="")
        out_arg = next(arg for arg in cmd if arg.startswith("-o"))
        out_dir = Path(out_arg[2:])
        dest = out_dir / "ModWrap" / "scripts" / "Test.asi"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"RAR")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr("dpmm.core.archive_importer.subprocess.run", fake_run)
    res = import_archive(rar_file, "rar_mod", app_paths)
    assert res.files == ["scripts/Test.asi"]
    assert (app_paths.mods_dir / "rar_mod" / "scripts" / "Test.asi").read_bytes() == b"RAR"


def test_rar_traversal_blocked_before_extract(
    tmp_path: Path,
    app_paths: AppPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rar_file = tmp_path / "bad.rar"
    rar_file.write_bytes(b"Rar!\x1a\x07\x00")

    monkeypatch.setattr(
        "dpmm.core.archive_importer._find_rar_extractor",
        lambda: ("7z", Path("C:/fake/7z.exe")),
    )

    def fake_run(cmd, **_kw):
        assert cmd[1] == "l"
        slt = "Path = ../evil.asi\nSize = 3\nAttributes = A\n\n"
        return subprocess.CompletedProcess(cmd, 0, stdout=slt, stderr="")

    monkeypatch.setattr("dpmm.core.archive_importer.subprocess.run", fake_run)
    with pytest.raises(SecurityError):
        import_archive(rar_file, "rar_bad", app_paths)


def test_uppercase_8hex_texture_normalization_and_collision(
    tmp_path: Path, app_paths: AppPaths
) -> None:
    upper_zip = tmp_path / "upper_hex.zip"
    _make_zip(
        upper_zip,
        {
            "Wrap1/Wrap2/misc/CAFEBABE.DDS": b"DDS_UPPER",
            "Wrap1/Wrap2/misc/0123ABCD.PNG": b"PNG_UPPER",
        },
    )
    res = import_archive(upper_zip, "upper_hex", app_paths)
    assert res.files == [
        "ZachFix/textures/override/0123ABCD.PNG",
        "ZachFix/textures/override/CAFEBABE.DDS",
    ]

    collide_zip = tmp_path / "collide_hex.zip"
    _make_zip(
        collide_zip,
        {
            "dirA/deadbeef.dds": b"LOWER",
            "dirB/DEADBEEF.DDS": b"UPPER",
        },
    )
    with pytest.raises(ValueError, match="collision"):
        import_archive(collide_zip, "collide_hex", app_paths)


@pytest.mark.parametrize("ext", ["zip", "tar.gz", "7z"])
def test_intra_archive_case_collision_rejected_and_preserves_existing_mod(
    tmp_path: Path, app_paths: AppPaths, ext: str
) -> None:
    good_zip = tmp_path / "good_existing.zip"
    _make_zip(
        good_zip,
        {
            "scripts/Good.asi": b"GOOD_ASI",
            "scripts/Good.ini": b"[Good]\nVal=1\n",
        },
    )
    import_archive(good_zip, "my_mod", app_paths)

    colliding = tmp_path / f"collide.{ext}"
    entries = {
        "scripts/Foo.asi": b"FIRST",
        "Scripts/foo.asi": b"SECOND",
    }
    if ext == "zip":
        _make_zip(colliding, entries)
    elif ext == "tar.gz":
        _make_tar_gz(colliding, entries)
    else:
        src_root = tmp_path / "src_7z_collide"
        src_root.mkdir(parents=True, exist_ok=True)
        with py7zr.SevenZipFile(colliding, "w") as szf:
            for idx, (arc_name, data) in enumerate(entries.items()):
                disk_file = src_root / f"item_{idx}.bin"
                disk_file.write_bytes(data)
                szf.write(disk_file, arcname=arc_name)

    with pytest.raises(ValueError):
        import_archive(colliding, "my_mod", app_paths)

    assert (app_paths.mods_dir / "my_mod" / "scripts" / "Good.asi").read_bytes() == b"GOOD_ASI"
    assert (app_paths.defaults_dir / "my_mod" / "scripts" / "Good.ini").read_bytes() == b"[Good]\nVal=1\n"


def test_trailing_dot_space_collision_and_dot_only_segment_blocked(
    tmp_path: Path, app_paths: AppPaths
) -> None:
    dot_zip = tmp_path / "trailing_dot.zip"
    _make_zip(
        dot_zip,
        {
            "scripts/mod.ini": b"FIRST",
            "scripts/mod.ini.": b"SECOND",
        },
    )
    with pytest.raises(ValueError):
        import_archive(dot_zip, "dot_mod", app_paths)

    space_zip = tmp_path / "trailing_space.zip"
    _make_zip(
        space_zip,
        {
            "scripts/mod.ini": b"FIRST",
            "scripts/mod.ini ": b"SECOND",
        },
    )
    with pytest.raises(ValueError):
        import_archive(space_zip, "space_mod", app_paths)

    dots_zip = tmp_path / "dot_seg.zip"
    _make_zip(dots_zip, {"scripts/.../evil.txt": b"BAD"})
    with pytest.raises(SecurityError):
        import_archive(dots_zip, "dots_seg_mod", app_paths)


def test_7z_special_non_file_non_dir_entry_blocked(
    tmp_path: Path,
    app_paths: AppPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive = tmp_path / "special.7z"
    _make_7z(archive, tmp_path / "src_7z_special", {"ok.txt": b"hi"})

    class SpecialInfo:
        def __init__(self, filename: str) -> None:
            self.filename = filename
            self.is_symlink = False
            self.is_file = False
            self.is_directory = False

    class Fake7z:
        def __init__(self, *_a, **_kw) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_a) -> None:
            pass

        def list(self):
            return [SpecialInfo("junction_entry")]

        def extractall(self, **_kw) -> None:
            raise AssertionError("extractall must not be called for special entry")

    monkeypatch.setattr("dpmm.core.archive_importer.py7zr.SevenZipFile", Fake7z)
    with pytest.raises(SecurityError):
        import_archive(archive, "special_7z", app_paths)


def test_rar_prelist_case_collision_blocked_before_extract(
    tmp_path: Path,
    app_paths: AppPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rar_file = tmp_path / "collide.rar"
    rar_file.write_bytes(b"Rar!\x1a\x07\x00")

    monkeypatch.setattr(
        "dpmm.core.archive_importer._find_rar_extractor",
        lambda: ("7z", Path("C:/fake/7z.exe")),
    )

    def fake_run_7z(cmd, **_kw):
        assert cmd[1] == "l"
        slt = (
            "Path = scripts/Foo.asi\nSize = 3\nAttributes = A\n\n"
            "Path = Scripts/foo.asi\nSize = 3\nAttributes = A\n\n"
        )
        return subprocess.CompletedProcess(cmd, 0, stdout=slt, stderr="")

    monkeypatch.setattr("dpmm.core.archive_importer.subprocess.run", fake_run_7z)
    with pytest.raises(ValueError):
        import_archive(rar_file, "rar_collide", app_paths)

    monkeypatch.setattr(
        "dpmm.core.archive_importer._find_rar_extractor",
        lambda: ("unrar", Path("C:/fake/unrar.exe")),
    )

    def fake_run_unrar(cmd, **_kw):
        assert cmd[1] == "lt"
        lt_out = (
            "Name: scripts/Foo.asi\nType: File\n\n"
            "Name: Scripts/foo.asi.\nType: File\n\n"
        )
        return subprocess.CompletedProcess(cmd, 0, stdout=lt_out, stderr="")

    monkeypatch.setattr("dpmm.core.archive_importer.subprocess.run", fake_run_unrar)
    with pytest.raises(ValueError):
        import_archive(rar_file, "rar_collide_unrar", app_paths)
