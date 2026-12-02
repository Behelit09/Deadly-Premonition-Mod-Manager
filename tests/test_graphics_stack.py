"""Unit tests for dpmm.core.graphics_stack."""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import tarfile
import zipfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

import httpx
import pytest

from dpmm.config import ManagerConfig
from dpmm.core import graphics_stack
from dpmm.core.archive_importer import SecurityError
from dpmm.core.deployer import deploy_mods
from dpmm.core.github_client import GitHubClient
from dpmm.core.graphics_stack import (
    apply_graphics_api,
    build_launch_env,
    cleanup_game_install,
    detect_reshade_source,
    extract_reshade,
    install_asi_loader,
    install_default_zachfix,
    install_reshade_to_game,
    is_reshade_installed,
    launch_game,
    set_hkcu_vulkan_implicit_layer,
)
from dpmm.core.pe_patcher import apply_4gb_patch, is_laa_patched
from dpmm.paths import AppPaths


class _FakeWinreg:
    HKEY_CURRENT_USER = 0x80000001
    KEY_SET_VALUE = 0x0002
    KEY_READ = 0x20019
    REG_DWORD = 4

    def __init__(self) -> None:
        self.store: dict[tuple[int, str], dict[str, tuple[int, Any]]] = {}

    def CreateKeyEx(self, hive: int, subkey: str, reserved: int = 0, access: int = 0) -> tuple[int, str]:
        key = (hive, subkey)
        self.store.setdefault(key, {})
        return key

    def OpenKey(self, hive: int, subkey: str, reserved: int = 0, access: int = 0) -> tuple[int, str]:
        key = (hive, subkey)
        if key not in self.store:
            raise FileNotFoundError(subkey)
        return key

    def SetValueEx(self, key: tuple[int, str], name: str, reserved: int, reg_type: int, value: Any) -> None:
        self.store[key][name] = (reg_type, value)

    def QueryValueEx(self, key: tuple[int, str], name: str) -> tuple[Any, int]:
        vals = self.store.get(key, {})
        if name not in vals:
            raise FileNotFoundError(name)
        reg_type, val = vals[name]
        return val, reg_type

    def DeleteValue(self, key: tuple[int, str], name: str) -> None:
        vals = self.store.get(key)
        if vals is None or name not in vals:
            raise FileNotFoundError(name)
        del vals[name]

    def CloseKey(self, key: tuple[int, str]) -> None:
        return None


def _make_zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _make_targz_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in entries.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


@pytest.fixture
def fake_gh(app_paths: AppPaths) -> tuple[GitHubClient, dict[str, bool]]:
    state = {"offline": False}
    asi_zip = _make_zip_bytes({"winmm.dll": b"WINMM_BYTES", "dinput8.dll": b"DINPUT8_BYTES"})
    dxvk_tgz = _make_targz_bytes(
        {
            "dxvk-2.4/x32/d3d9.dll": b"DXVK_X32_BYTES",
            "dxvk-2.4/x64/d3d9.dll": b"DXVK_X64_BYTES",
        }
    )
    zachfix_zip = _make_zip_bytes(
        {
            "ZachFix.asi": b"ZF_ASI",
            "ZachFix.ini": b"; Header\n[Display]\nWidth=1280\n",
        }
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if state["offline"]:
            raise httpx.ConnectError("offline")
        url = str(request.url)
        if url.endswith("ThirteenAG/Ultimate-ASI-Loader/releases/latest"):
            return httpx.Response(
                200,
                json={
                    "tag_name": "v4.78",
                    "assets": [
                        {
                            "name": "Ultimate-ASI-Loader.zip",
                            "browser_download_url": "https://dl.invalid/Ultimate-ASI-Loader.zip",
                        }
                    ],
                },
            )
        if url == "https://dl.invalid/Ultimate-ASI-Loader.zip":
            return httpx.Response(200, content=asi_zip)
        if url.endswith("doitsujin/dxvk/releases/latest"):
            return httpx.Response(
                200,
                json={
                    "tag_name": "v2.4",
                    "assets": [
                        {
                            "name": "dxvk-2.4.tar.gz",
                            "browser_download_url": "https://dl.invalid/dxvk-2.4.tar.gz",
                        }
                    ],
                },
            )
        if url == "https://dl.invalid/dxvk-2.4.tar.gz":
            return httpx.Response(200, content=dxvk_tgz)
        if url.endswith("h714je/ZachFix/releases/latest"):
            return httpx.Response(
                200,
                json={
                    "tag_name": "v1.5",
                    "assets": [
                        {
                            "name": "ZachFix.zip",
                            "browser_download_url": "https://dl.invalid/ZachFix.zip",
                        }
                    ],
                },
            )
        if url == "https://dl.invalid/ZachFix.zip":
            return httpx.Response(200, content=zachfix_zip)
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    gh = GitHubClient(app_paths.cache_dir, client=client)
    return gh, state


def test_install_asi_loader_and_warm_cache_offline_reuse(
    tmp_path: Path, app_paths: AppPaths, game_dir: Path, fake_gh: tuple[GitHubClient, dict[str, bool]]
) -> None:
    gh, state = fake_gh
    winmm = install_asi_loader(game_dir, gh, app_paths.cache_dir)
    assert winmm.read_bytes() == b"WINMM_BYTES"

    # Second game dir works completely offline from warm cache
    state["offline"] = True
    game2 = tmp_path / "game2"
    game2.mkdir()
    gh2 = GitHubClient(app_paths.cache_dir, client=gh._client)
    winmm2 = install_asi_loader(game2, gh2, app_paths.cache_dir)
    assert winmm2.read_bytes() == b"WINMM_BYTES"


def test_detect_and_extract_reshade_sfx_and_zip_slip_blocking(
    tmp_path: Path, app_paths: AppPaths
) -> None:
    sfx = app_paths.mods_source_dir / "ReShade_Setup_6.3.3.exe"
    sfx.write_bytes(
        b"MZ"
        + b"\x90" * 64
        + _make_zip_bytes(
            {
                "ReShade32.dll": b"RS32_BIN",
                "ReShade32.json": b'{"file_format_version":"1.0.0"}',
            }
        )
    )
    src = detect_reshade_source(app_paths.mods_source_dir)
    assert src is not None and src.kind == "sfx_exe"

    out = tmp_path / "rs_out"
    art = extract_reshade(src, out)
    assert art.dll_path.read_bytes() == b"RS32_BIN"
    assert art.json_path is not None and json.loads(art.json_path.read_text(encoding="utf-8"))

    # Zip Slip inside SFX is blocked before writing anything
    evil_sfx = tmp_path / "ReShade_Setup_evil.exe"
    evil_sfx.write_bytes(
        b"MZ"
        + _make_zip_bytes({"ReShade32.dll": b"RS", "../escape.dll": b"EVIL"})
    )
    bad_out = tmp_path / "bad_out"
    with pytest.raises(SecurityError):
        extract_reshade(evil_sfx, bad_out)
    assert not (bad_out / "ReShade32.dll").exists()


def test_install_default_zachfix_and_deploy_subdirs(
    app_paths: AppPaths,
    manager_config: ManagerConfig,
    game_dir: Path,
    fake_gh: tuple[GitHubClient, dict[str, bool]],
) -> None:
    gh, _ = fake_gh
    entry = install_default_zachfix(manager_config, app_paths, gh)
    assert entry.mod_id == "zachfix"
    assert entry.enabled is True
    assert (app_paths.mods_dir / "zachfix" / "ZachFix" / "textures" / "override").is_dir()
    assert (app_paths.mods_dir / "zachfix" / "ZachFix" / "glyphs").is_dir()
    assert (game_dir / "ZachFix" / "textures" / "override").is_dir()
    assert (game_dir / "ZachFix" / "glyphs").is_dir()

    deploy_mods(manager_config, app_paths)
    assert (game_dir / "scripts" / "ZachFix.asi").read_bytes() == b"ZF_ASI"
    assert (game_dir / "ZachFix.ini").is_file()
    assert (game_dir / "ZachFix" / "textures" / "override").is_dir()
    assert (game_dir / "ZachFix" / "glyphs").is_dir()


def test_apply_graphics_api_vulkan_loose_dll_synthesizes_json_and_switches_dx9(
    app_paths: AppPaths,
    game_dir: Path,
    fake_gh: tuple[GitHubClient, dict[str, bool]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gh, _ = fake_gh
    fake_reg = _FakeWinreg()
    monkeypatch.setattr(graphics_stack, "winreg", fake_reg)

    (app_paths.mods_source_dir / "ReShade32.dll").write_bytes(b"LOOSE_RS32")

    st_vk = apply_graphics_api(
        game_dir, app_paths, api="vulkan", reshade_enabled=True, gh=gh, hkcu_layer=True
    )
    assert st_vk.reshade_active is True
    assert st_vk.hkcu_layer_registered is True
    assert (game_dir / "d3d9.dll").read_bytes() == b"DXVK_X32_BYTES"
    assert (game_dir / "ReShade32.dll").read_bytes() == b"LOOSE_RS32"
    layer_data = json.loads((game_dir / "ReShade32.json").read_text(encoding="utf-8"))
    assert layer_data["layer"]["name"] == "VK_LAYER_reshade"
    assert fake_reg.QueryValueEx(
        (_FakeWinreg.HKEY_CURRENT_USER, graphics_stack.VULKAN_IMPLICIT_LAYERS_SUBKEY),
        str(game_dir / "ReShade32.json"),
    ) == (0, _FakeWinreg.REG_DWORD)

    # Switch to DX9 with ReShade enabled -> d3d9.dll becomes ReShade32.dll and HKCU cleared
    st_dx9 = apply_graphics_api(
        game_dir, app_paths, api="dx9", reshade_enabled=True, gh=gh, hkcu_layer=False
    )
    assert st_dx9.reshade_active is True
    assert (game_dir / "d3d9.dll").read_bytes() == b"LOOSE_RS32"
    assert not (game_dir / "ReShade32.json").exists()
    with pytest.raises(FileNotFoundError):
        fake_reg.QueryValueEx(
            (_FakeWinreg.HKEY_CURRENT_USER, graphics_stack.VULKAN_IMPLICIT_LAYERS_SUBKEY),
            str(game_dir / "ReShade32.json"),
        )


def test_dxvk_tar_blocks_symlink_and_traversal(
    tmp_path: Path, game_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    evil_tgz = tmp_path / "evil_dxvk.tar.gz"
    with tarfile.open(evil_tgz, "w:gz") as tf:
        sym = tarfile.TarInfo("dxvk-2.4/x32/d3d9.dll")
        sym.type = tarfile.SYMTYPE
        sym.linkname = "../../secret"
        tf.addfile(sym)

    with pytest.raises(SecurityError):
        graphics_stack._extract_dxvk_x32_d3d9(evil_tgz)

    fake_reg = _FakeWinreg()
    monkeypatch.setattr(graphics_stack, "winreg", fake_reg)
    set_hkcu_vulkan_implicit_layer(game_dir / "ReShade32.json", False)
    assert fake_reg.store == {}


@pytest.mark.parametrize("malicious_kind", ["traversal", "symlink", "hardlink"])
def test_dxvk_tar_scans_all_members_after_x32_d3d9(
    tmp_path: Path, malicious_kind: str
) -> None:
    evil_tgz = tmp_path / f"dxvk_{malicious_kind}.tar.gz"
    with tarfile.open(evil_tgz, "w:gz") as tf:
        good = tarfile.TarInfo("dxvk-2.4/x32/d3d9.dll")
        good_bytes = b"DXVK_X32"
        good.size = len(good_bytes)
        tf.addfile(good, io.BytesIO(good_bytes))

        if malicious_kind == "traversal":
            bad = tarfile.TarInfo("../../evil.dll")
            bad_bytes = b"EVIL"
            bad.size = len(bad_bytes)
            tf.addfile(bad, io.BytesIO(bad_bytes))
        elif malicious_kind == "symlink":
            bad = tarfile.TarInfo("dxvk-2.4/x32/evil_sym")
            bad.type = tarfile.SYMTYPE
            bad.linkname = "../../secret"
            tf.addfile(bad)
        else:
            bad = tarfile.TarInfo("dxvk-2.4/x32/evil_hard")
            bad.type = tarfile.LNKTYPE
            bad.linkname = "dxvk-2.4/x32/d3d9.dll"
            tf.addfile(bad)

    with pytest.raises(SecurityError):
        graphics_stack._extract_dxvk_x32_d3d9(evil_tgz)


@contextmanager
def _asi_gh_client(cache_dir: Path, zip_bytes: bytes) -> Iterator[GitHubClient]:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("ThirteenAG/Ultimate-ASI-Loader/releases/latest"):
            return httpx.Response(
                200,
                json={
                    "tag_name": "v4.78",
                    "assets": [
                        {
                            "name": "Ultimate-ASI-Loader.zip",
                            "browser_download_url": "https://dl.invalid/Ultimate-ASI-Loader.zip",
                        }
                    ],
                },
            )
        if url == "https://dl.invalid/Ultimate-ASI-Loader.zip":
            return httpx.Response(200, content=zip_bytes)
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        yield GitHubClient(cache_dir, client=client)


def test_install_asi_loader_scans_all_entries_after_winmm(
    tmp_path: Path, game_dir: Path
) -> None:
    trav_zip = _make_zip_bytes({"winmm.dll": b"GOOD", "../../evil.dll": b"BAD"})
    with _asi_gh_client(tmp_path / "cache_trav", trav_zip) as gh_trav:
        with pytest.raises(SecurityError):
            install_asi_loader(game_dir, gh_trav, tmp_path / "cache_trav")
    assert not (game_dir / "winmm.dll").exists()

    sym_buf = io.BytesIO()
    with zipfile.ZipFile(sym_buf, "w") as zf:
        zf.writestr("winmm.dll", b"GOOD")
        sym_info = zipfile.ZipInfo("evil_link.dll")
        sym_info.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(sym_info, b"/etc/passwd")
    with _asi_gh_client(tmp_path / "cache_sym", sym_buf.getvalue()) as gh_sym:
        with pytest.raises(SecurityError):
            install_asi_loader(game_dir, gh_sym, tmp_path / "cache_sym")
    assert not (game_dir / "winmm.dll").exists()


def test_install_asi_loader_prefers_dinput8_over_earlier_other_dll(
    tmp_path: Path, game_dir: Path
) -> None:
    asi_zip = _make_zip_bytes({"aaa_other.dll": b"OTHER", "dinput8.dll": b"DIN8"})
    with _asi_gh_client(tmp_path / "cache_prio", asi_zip) as gh:
        dest = install_asi_loader(game_dir, gh, tmp_path / "cache_prio")
    assert dest.read_bytes() == b"DIN8"


def test_extract_reshade_via_7z_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sfx_exe = tmp_path / "ReShade_Setup_6.3.3.exe"
    sfx_exe.write_bytes(b"MZ" + b"\x00" * 64 + b"7z\xbc\xaf\x27\x1cDUMMY")
    out_dir = tmp_path / "out_7z"

    monkeypatch.setattr(graphics_stack.shutil, "which", lambda name: r"C:\fake\7z.exe" if name == "7z" else None)

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        out_arg = next(arg[2:] for arg in cmd if arg.startswith("-o"))
        Path(out_arg, "ReShade32.dll").write_bytes(b"RS_7Z_DLL")
        Path(out_arg, "ReShade32.json").write_bytes(b'{"file_format_version":"1.0.0"}')
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(graphics_stack.subprocess, "run", fake_run)
    art = extract_reshade(sfx_exe, out_dir)
    assert art.dll_path.read_bytes() == b"RS_7Z_DLL"
    assert art.json_path is not None and art.json_path.is_file()

    def fake_fail(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 2, "", "corrupt")

    monkeypatch.setattr(graphics_stack.subprocess, "run", fake_fail)
    fail_dir = tmp_path / "out_7z_fail"
    with pytest.raises(ValueError, match="Failed to extract"):
        extract_reshade(sfx_exe, fail_dir)
    assert not (fail_dir / "ReShade32.dll").exists()


def test_hkcu_toggle_build_launch_env_and_launch_game(
    game_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_reg = _FakeWinreg()
    monkeypatch.setattr(graphics_stack, "winreg", fake_reg)

    layer_json = game_dir / "ReShade32.json"
    layer_json.write_text(
        json.dumps({"layer": {"enable_environment": {"ENABLE_RESHADE": "1"}}}),
        encoding="utf-8",
    )

    set_hkcu_vulkan_implicit_layer(layer_json, False)
    set_hkcu_vulkan_implicit_layer(layer_json, True)
    assert fake_reg.QueryValueEx(
        (_FakeWinreg.HKEY_CURRENT_USER, graphics_stack.VULKAN_IMPLICIT_LAYERS_SUBKEY),
        str(layer_json),
    ) == (0, _FakeWinreg.REG_DWORD)
    assert fake_reg.QueryValueEx(
        (_FakeWinreg.HKEY_CURRENT_USER, graphics_stack.VULKAN_IMPLICIT_LAYERS_HKCU_SUBKEY),
        str(layer_json),
    ) == (0, _FakeWinreg.REG_DWORD)
    set_hkcu_vulkan_implicit_layer(layer_json, False)

    env = build_launch_env(
        game_dir,
        api="vulkan",
        reshade_enabled=True,
        base_env={"VK_ADD_LAYER_PATH": r"C:\Existing"},
    )
    parts = env["VK_ADD_LAYER_PATH"].split(os.pathsep)
    assert parts == [r"C:\Existing", str(game_dir)]
    assert str(game_dir) in env["VK_ADD_IMPLICIT_LAYER_PATH"].split(os.pathsep)
    assert "VK_LAYER_reshade" in env["VK_INSTANCE_LAYERS"].split(os.pathsep)
    assert env["RESHADE_BASE_PATH_OVERRIDE"] == str(game_dir)
    assert env["ENABLE_RESHADE"] == "1"

    captured: dict[str, Any] = {}

    def _fake_popen(cmd: list[str], **kwargs: Any) -> str:
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return "DUMMY_PROC"

    monkeypatch.setattr(subprocess, "Popen", _fake_popen)
    proc = launch_game(game_dir, api="vulkan", reshade_enabled=True, base_env={})
    assert proc == "DUMMY_PROC"
    assert captured["cmd"] == [str(game_dir / "DP.exe")]
    assert captured["kwargs"]["cwd"] == str(game_dir)
    assert str(game_dir) in captured["kwargs"]["env"]["VK_ADD_LAYER_PATH"]


@pytest.mark.parametrize(
    "bad_name",
    [
        "",
        "   ",
        ".",
        "..",
        "...",
        "../evil.zip",
        "sub/evil.zip",
        "sub\\evil.zip",
        "C:evil.zip",
        "evil\x00.zip",
        "bad<name>.zip",
        "bad:name.zip",
        "bad?name.zip",
        "bad*name.zip",
        'bad"name.zip',
        "bad|name.zip",
    ],
)
def test_safe_asset_filename_rejects_traversal_and_invalid_names(bad_name: str) -> None:
    assert graphics_stack.safe_asset_filename("valid-mod_1.0.zip") == "valid-mod_1.0.zip"
    with pytest.raises((SecurityError, ValueError)):
        graphics_stack.safe_asset_filename(bad_name)
    with pytest.raises((SecurityError, ValueError)):
        graphics_stack._safe_asset_filename(bad_name)


def test_release_asset_traversal_name_rejected_by_installers(
    app_paths: AppPaths, manager_config: ManagerConfig, game_dir: Path
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("ThirteenAG/Ultimate-ASI-Loader/releases/latest"):
            return httpx.Response(
                200,
                json={
                    "tag_name": "v1.0",
                    "assets": [
                        {
                            "name": "../../evil_asi.zip",
                            "browser_download_url": "https://dl.invalid/evil_asi.zip",
                        }
                    ],
                },
            )
        if url.endswith("h714je/ZachFix/releases/latest"):
            return httpx.Response(
                200,
                json={
                    "tag_name": "v1.0",
                    "assets": [
                        {
                            "name": "subdir\\evil_zachfix.zip",
                            "browser_download_url": "https://dl.invalid/evil_zf.zip",
                        }
                    ],
                },
            )
        if url.endswith("doitsujin/dxvk/releases/latest"):
            return httpx.Response(
                200,
                json={
                    "tag_name": "v1.0",
                    "assets": [
                        {
                            "name": "../evil_dxvk.tar.gz",
                            "browser_download_url": "https://dl.invalid/evil_dxvk.tar.gz",
                        }
                    ],
                },
            )
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        gh = GitHubClient(app_paths.cache_dir, client=client)
        with pytest.raises(SecurityError):
            install_asi_loader(game_dir, gh, app_paths.cache_dir)
        with pytest.raises(SecurityError):
            install_default_zachfix(manager_config, app_paths, gh)
        with pytest.raises(SecurityError):
            apply_graphics_api(game_dir, app_paths, api="vulkan", reshade_enabled=False, gh=gh)


def test_install_reshade_to_game_vulkan_and_dx9_offline(
    tmp_path: Path, app_paths: AppPaths, game_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(graphics_stack, "winreg", None)
    sfx_path = app_paths.mods_source_dir / "ReShade_Setup_6.8.0.exe"
    sfx_path.write_bytes(
        b"MZ"
        + _make_zip_bytes(
            {
                "ReShade32.dll": b"RS_BIN",
                "ReShade32.json": b'{"file_format_version":"1.0.0","layer":{"name":"VK_LAYER_reshade"}}',
            }
        )
    )

    assert not is_reshade_installed(game_dir, "vulkan", True)

    status_vk = install_reshade_to_game(game_dir, app_paths, "vulkan", hkcu_layer=False)
    assert status_vk.reshade_active is True
    assert (game_dir / "ReShade32.dll").read_bytes() == b"RS_BIN"
    assert (game_dir / "ReShade32.json").is_file()
    layer_json_data = json.loads((game_dir / "ReShade32.json").read_text(encoding="utf-8"))
    assert layer_json_data["layer"]["library_path"] == str((game_dir / "ReShade32.dll").resolve())
    assert (game_dir / "ReShade.ini").is_file()
    assert (game_dir / "reshade-shaders" / "Shaders").is_dir()
    assert (game_dir / "reshade-shaders" / "Textures").is_dir()
    assert status_vk.warnings  # Warns if DXVK d3d9.dll not installed yet
    assert is_reshade_installed(game_dir, "vulkan", True)

    status_dx9 = install_reshade_to_game(game_dir, app_paths, "dx9", hkcu_layer=False)
    assert status_dx9.reshade_active is True
    assert (game_dir / "d3d9.dll").read_bytes() == b"RS_BIN"
    assert (game_dir / "ReShade.ini").is_file()
    assert not (game_dir / "ReShade32.json").exists()
    assert not (game_dir / "ReShade32.dll").exists()
    assert is_reshade_installed(game_dir, "dx9", True)


def _make_pe32_bytes() -> bytes:
    import struct

    buf = bytearray(0x200)
    buf[0:2] = b"MZ"
    pe_off = 0x80
    struct.pack_into("<I", buf, 0x3C, pe_off)
    buf[pe_off : pe_off + 4] = b"PE\x00\x00"
    struct.pack_into("<H", buf, pe_off + 20, 0xE0)
    struct.pack_into("<H", buf, pe_off + 24, 0x010B)
    return bytes(buf)


def test_cleanup_game_install_restores_vanilla_reverts_patch_and_removes_artifacts(
    app_paths: AppPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dpmm.config import ModEntry, load_config, save_config

    fake_reg = _FakeWinreg()
    monkeypatch.setattr(graphics_stack, "winreg", fake_reg)

    gdir = tmp_path / "clean_game"
    (gdir / "savedata").mkdir(parents=True)
    orig_exe = _make_pe32_bytes()
    (gdir / "DP.exe").write_bytes(orig_exe)
    (gdir / "vanilla.txt").write_bytes(b"VANILLA_DATA")
    (gdir / "savedata" / "dp.sav").write_bytes(b"SAVE_DATA")

    # Apply 4GB patch (creates DP.exe.Backup)
    apply_4gb_patch(gdir / "DP.exe")
    assert is_laa_patched(gdir / "DP.exe")
    assert (gdir / "DP.exe.Backup").is_file()

    # Stage and deploy a mod that overrides vanilla.txt and adds scripts/ZachFix.asi
    mod_dir = app_paths.mods_dir / "zachfix"
    (mod_dir / "scripts").mkdir(parents=True)
    (mod_dir / "scripts" / "ZachFix.asi").write_bytes(b"ZF_ASI")
    (mod_dir / "vanilla.txt").write_bytes(b"MODDED_DATA")
    cfg = ManagerConfig(
        game_dir=str(gdir),
        graphics_api="vulkan",
        reshade_enabled=True,
        hkcu_vulkan_layer=True,
        mods=[
            ModEntry(
                mod_id="zachfix",
                name="ZachFix",
                enabled=True,
                order=0,
                files=["scripts/ZachFix.asi", "vanilla.txt"],
            )
        ],
    )
    save_config(app_paths.config_file, cfg)
    deploy_mods(cfg, app_paths)
    assert (gdir / "vanilla.txt").read_bytes() == b"MODDED_DATA"

    # Populate ASI/DXVK/ReShade artifacts + empty ZachFix subdirs
    for fname in (
        "winmm.dll",
        "d3d9.dll",
        "ReShade32.dll",
        "ReShade32.json",
        "ReShade.ini",
        "ReShade.log",
        "DP_d3d9.log",
        "DP.dxvk-cache",
    ):
        (gdir / fname).write_bytes(b"ARTIFACT")
    (gdir / "reshade-shaders" / "Shaders").mkdir(parents=True)
    (gdir / "reshade-shaders" / "Shaders" / "test.fx").write_text("// fx", encoding="utf-8")
    (gdir / "ZachFix" / "textures" / "override").mkdir(parents=True)
    (gdir / "ZachFix" / "glyphs").mkdir(parents=True)
    set_hkcu_vulkan_implicit_layer(gdir / "ReShade32.json", True)

    report = cleanup_game_install(cfg, app_paths)
    assert report.reverted_4gb_patch is True
    assert report.unregistered_vulkan_layer is True
    assert (gdir / "DP.exe").read_bytes() == orig_exe
    assert not is_laa_patched(gdir / "DP.exe")
    assert not (gdir / "DP.exe.Backup").exists()
    assert (gdir / "vanilla.txt").read_bytes() == b"VANILLA_DATA"
    for fname in (
        "winmm.dll",
        "d3d9.dll",
        "ReShade32.dll",
        "ReShade32.json",
        "ReShade.ini",
        "ReShade.log",
        "DP_d3d9.log",
        "DP.dxvk-cache",
    ):
        assert not (gdir / fname).exists()
    assert not (gdir / "reshade-shaders").exists()
    assert not (gdir / "ZachFix").exists()
    assert not (gdir / "scripts").exists()
    assert (gdir / "savedata" / "dp.sav").read_bytes() == b"SAVE_DATA"
    assert (mod_dir / "scripts" / "ZachFix.asi").is_file()
    with pytest.raises(FileNotFoundError):
        fake_reg.QueryValueEx(
            (_FakeWinreg.HKEY_CURRENT_USER, graphics_stack.VULKAN_IMPLICIT_LAYERS_HKCU_SUBKEY),
            str(gdir / "ReShade32.json"),
        )

    reloaded = load_config(app_paths.config_file)
    assert reloaded.graphics_api == "dx9"
    assert reloaded.reshade_enabled is False
    assert reloaded.hkcu_vulkan_layer is False
    assert reloaded.mods[0].enabled is False

    # Second call is cleanly idempotent
    second = cleanup_game_install(cfg, app_paths)
    assert second.reverted_4gb_patch is False
    assert second.removed_files == []
    assert second.removed_dirs == []
    assert second.warnings == []


def test_cleanup_game_install_warns_without_backup_and_preserves_custom_files(
    app_paths: AppPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(graphics_stack, "winreg", None)
    gdir = tmp_path / "edge_game"
    gdir.mkdir()
    (gdir / "DP.exe").write_bytes(_make_pe32_bytes())
    apply_4gb_patch(gdir / "DP.exe")
    (gdir / "DP.exe.Backup").unlink()

    custom_tex = gdir / "ZachFix" / "textures" / "override" / "custom.dds"
    custom_tex.parent.mkdir(parents=True)
    custom_tex.write_bytes(b"DDS")

    cfg = ManagerConfig(game_dir=str(gdir))
    report = cleanup_game_install(cfg, app_paths)
    assert report.reverted_4gb_patch is False
    assert any("DP.exe.Backup" in w for w in report.warnings)
    assert custom_tex.read_bytes() == b"DDS"

