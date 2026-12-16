"""Unit and security tests for dpmm.core.reshade_options."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

import httpx
import pytest

from dpmm.config import ManagerConfig
from dpmm.core.archive_importer import SecurityError
from dpmm.core.github_client import GitHubClient
from dpmm.core.graphics_stack import cleanup_game_install
from dpmm.core.reshade_options import (
    ADDONS_INI_URL,
    EFFECT_PACKAGES_INI_URL,
    fetch_reshade_catalog,
    install_reshade_packages_and_addons,
    is_reshade_addon_capable,
    parse_addons_ini,
    parse_effect_packages_ini,
)
from dpmm.paths import AppPaths


def _make_zip(files: dict[str, bytes], *, symlink_name: str | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in files.items():
            zf.writestr(name, data)
        if symlink_name is not None:
            info = zipfile.ZipInfo(symlink_name)
            info.create_system = 3
            info.external_attr = (0o120777 << 16)
            zf.writestr(info, b"/etc/passwd")
    return buf.getvalue()


def test_parse_effect_packages_and_addons_ini() -> None:
    eff_ini = """
[00]
Enabled=1
Required=1
PackageName=Standard effects
PackageDescription=Utility effects (100% safe)
InstallPath=.\\reshade-shaders\\Shaders
TextureInstallPath=.\\reshade-shaders\\Textures
DownloadUrl=https://example.test/slim.zip

[01]
PackageName=SweetFX
PackageDescription=SweetFX shaders
InstallPath=.\\reshade-shaders\\Shaders
TextureInstallPath=.\\reshade-shaders\\Textures
DownloadUrl=https://example.test/sweetfx.zip
EffectFiles=CAS.fx, SMAA.fx, Template.fx
DenyEffectFiles=Template.fx, Unused.fx
"""
    pkgs = parse_effect_packages_ini(eff_ini)
    assert len(pkgs) == 2
    assert pkgs[0].required is True and pkgs[0].enabled_by_default is True
    assert pkgs[0].description == "Utility effects (100% safe)"
    assert pkgs[1].enabled_by_default is False
    assert pkgs[1].deny_effect_files == ("template.fx", "unused.fx")
    assert pkgs[1].effect_files == ("CAS.fx", "SMAA.fx")

    addons_ini = """
# [00]
# PackageName=Commented Out
# DownloadUrl32=https://example.test/ignored.addon32

[01]
PackageName=Swap chain override
PackageDescription=Windowed/borderless options
DownloadUrl32=https://example.test/swapchain_override.addon32
DownloadUrl64=https://example.test/swapchain_override.addon64

[02]
PackageName=64-bit Only Addon
DownloadUrl64=https://example.test/only64.addon64
"""
    addons = parse_addons_ini(addons_ini)
    assert len(addons) == 1
    assert addons[0].name == "Swap chain override"
    assert addons[0].download_url_32.endswith(".addon32")


def test_fetch_install_effects_and_addons_and_cleanup(tmp_path: Path) -> None:
    root = tmp_path / "app"
    res = tmp_path / "res"
    paths = AppPaths.from_root(root, res)
    paths.ensure_dirs()
    (paths.mods_source_dir / "ReShade_Setup_6.8.0.exe").write_bytes(b"MZ_FAKE")

    gdir = tmp_path / "game"
    gdir.mkdir()
    (gdir / "DP.exe").write_bytes(b"MZ_DP")

    slim_zip = _make_zip(
        {
            "reshade-shaders-slim/README.md": b"readme",
            "reshade-shaders-slim/Shaders/DisplayDepth.fx": b"// display depth",
            "reshade-shaders-slim/Shaders/Template.fx": b"// denied",
            "reshade-shaders-slim/Textures/lut.png": b"PNGDATA",
        }
    )
    zipped_addon = _make_zip({"bin/ShaderToggler.addon32": b"ADDON_ZIP_BIN"})

    eff_ini = f"""
[00]
Enabled=1
Required=1
PackageName=Standard effects
PackageDescription=Core shaders
InstallPath=.\\reshade-shaders\\Shaders
TextureInstallPath=.\\reshade-shaders\\Textures
DownloadUrl=https://example.test/slim.zip
DenyEffectFiles=Template.fx
"""
    addons_ini = f"""
[00]
PackageName=Swap chain override
PackageDescription=Direct addon32
DownloadUrl32=https://example.test/swapchain.addon32

[01]
PackageName=Shader Toggler
PackageDescription=Zipped addon32
DownloadUrl32=https://example.test/toggler.zip
"""

    state = {"offline": False}

    def handler(request: httpx.Request) -> httpx.Response:
        if state["offline"]:
            return httpx.Response(503)
        url = str(request.url)
        if url == EFFECT_PACKAGES_INI_URL:
            return httpx.Response(200, text=eff_ini)
        if url == ADDONS_INI_URL:
            return httpx.Response(200, text=addons_ini)
        if url == "https://example.test/slim.zip":
            return httpx.Response(200, content=slim_zip)
        if url == "https://example.test/swapchain.addon32":
            return httpx.Response(200, content=b"ADDON_RAW_BIN")
        if url == "https://example.test/toggler.zip":
            return httpx.Response(200, content=zipped_addon)
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        gh = GitHubClient(paths.cache_dir, client=client)
        pkgs, addons = fetch_reshade_catalog(gh, paths.cache_dir)
        assert len(pkgs) == 1 and len(addons) == 2

        # Cached catalog survives offline fallback
        state["offline"] = True
        pkgs2, addons2 = fetch_reshade_catalog(gh, paths.cache_dir, force_refresh=True)
        assert pkgs2 == pkgs and addons2 == addons
        state["offline"] = False

        assert is_reshade_addon_capable(paths.mods_source_dir) is False
        report = install_reshade_packages_and_addons(gdir, paths, gh, pkgs, addons)

        # Partial effect selection skips other .fx files while preserving .fxh headers and Textures
        sweetfx_zip = _make_zip(
            {
                "SweetFX-master/Shaders/ReShade.fxh": b"// header",
                "SweetFX-master/Shaders/CAS.fx": b"// cas",
                "SweetFX-master/Shaders/SMAA.fx": b"// smaa",
                "SweetFX-master/Textures/smaa_lut.png": b"LUT",
            }
        )
        sweetfx_pkg = parse_effect_packages_ini(
            "[01]\nPackageName=SweetFX\nDownloadUrl=https://example.test/sweetfx.zip\nEffectFiles=CAS.fx,SMAA.fx\n"
        )[0]
        paths_partial = AppPaths.from_root(tmp_path / "app2", res)
        paths_partial.ensure_dirs()
        gdir_partial = tmp_path / "game_partial"
        gdir_partial.mkdir()
        (gdir_partial / "DP.exe").write_bytes(b"MZ")

        def partial_handler(request: httpx.Request) -> httpx.Response:
            if str(request.url) == "https://example.test/sweetfx.zip":
                return httpx.Response(200, content=sweetfx_zip)
            return httpx.Response(404)

        with httpx.Client(transport=httpx.MockTransport(partial_handler)) as c2:
            gh2 = GitHubClient(paths_partial.cache_dir, client=c2)
            p_report = install_reshade_packages_and_addons(
                gdir_partial,
                paths_partial,
                gh2,
                [sweetfx_pkg],
                [],
                selected_effects={"01": {"CAS.fx"}},
            )
        assert p_report.effect_files_count == 2  # ReShade.fxh + CAS.fx
        assert (gdir_partial / "reshade-shaders" / "Shaders" / "CAS.fx").is_file()
        assert (gdir_partial / "reshade-shaders" / "Shaders" / "ReShade.fxh").is_file()
        assert not (gdir_partial / "reshade-shaders" / "Shaders" / "SMAA.fx").exists()
        assert (gdir_partial / "reshade-shaders" / "Textures" / "smaa_lut.png").is_file()

    assert report.effect_files_count == 1
    assert report.texture_files_count == 1
    assert sorted(report.addon_files) == ["ShaderToggler.addon32", "swapchain.addon32"]
    assert any("ReShade_Setup_*_Addon.exe" in w for w in report.warnings)

    assert (gdir / "reshade-shaders" / "Shaders" / "DisplayDepth.fx").is_file()
    assert not (gdir / "reshade-shaders" / "Shaders" / "Template.fx").exists()
    assert (gdir / "reshade-shaders" / "Textures" / "lut.png").is_file()
    assert (gdir / "swapchain.addon32").read_bytes() == b"ADDON_RAW_BIN"
    assert (gdir / "ShaderToggler.addon32").read_bytes() == b"ADDON_ZIP_BIN"
    assert (gdir / "ReShade.ini").is_file()

    # Full cleanup removes both reshade-shaders/ and *.addon32
    cfg = ManagerConfig(game_dir=str(gdir), reshade_enabled=True)
    cleanup_report = cleanup_game_install(cfg, paths)
    assert "reshade-shaders" in cleanup_report.removed_dirs
    assert not (gdir / "swapchain.addon32").exists()
    assert not (gdir / "ShaderToggler.addon32").exists()


def test_reshade_options_security_blocks_traversal_and_symlinks(tmp_path: Path) -> None:
    paths = AppPaths.from_root(tmp_path / "app", tmp_path / "res")
    paths.ensure_dirs()
    gdir = tmp_path / "game"
    gdir.mkdir()

    symlink_zip = _make_zip(
        {"repo-main/Shaders/Ok.fx": b"ok"},
        symlink_name="repo-main/Shaders/evil_link.fx",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=symlink_zip)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        gh = GitHubClient(paths.cache_dir, client=client)
        bad_path_pkg = parse_effect_packages_ini(
            "[00]\nPackageName=Bad\nDownloadUrl=https://example.test/s.zip\nInstallPath=..\\..\\evil\n"
        )
        with pytest.raises(SecurityError):
            install_reshade_packages_and_addons(gdir, paths, gh, bad_path_pkg, [])

        symlink_pkg = parse_effect_packages_ini(
            "[00]\nPackageName=Sym\nDownloadUrl=https://example.test/sym.zip\n"
        )
        with pytest.raises(SecurityError, match="Symlink"):
            install_reshade_packages_and_addons(gdir, paths, gh, symlink_pkg, [])
