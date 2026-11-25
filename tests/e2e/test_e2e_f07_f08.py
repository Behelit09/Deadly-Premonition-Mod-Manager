"""Opaque-box E2E tests for F07 (GitHub Client & Cache) and F08 (Graphics Stack & Setup Services)."""

from __future__ import annotations

import json
import os
import time
import winreg
import zipfile
from pathlib import Path

import httpx
import pytest


def _asset_field(asset: object, key: str) -> str:
    if isinstance(asset, dict):
        return str(asset.get(key, ""))
    return str(getattr(asset, key, ""))


def _entry_attr(entry: object, *names: str) -> str:
    if isinstance(entry, dict):
        for name in names:
            if name in entry and entry[name] is not None:
                return str(entry[name])
        return ""
    for name in names:
        val = getattr(entry, name, None)
        if val is not None:
            return str(val)
    return ""


def _extract_reshade_compat(extract_fn, src: object, dest_dir: Path):
    if isinstance(src, Path):
        return extract_fn(src, dest_dir)
    try:
        return extract_fn(src, dest_dir)
    except (TypeError, AttributeError):
        return extract_fn(src.path, dest_dir)


# =============================================================================
# F07 — GitHub Client & Cache (dpmm.core.github_client)
# =============================================================================


@pytest.mark.tier1
def test_f07_t1_get_latest_release_fetches_and_parses_assets(
    e2e_paths,
    mock_github_http,
) -> None:
    from dpmm.core.github_client import GitHubClient

    gh = GitHubClient(cache_dir=e2e_paths.cache_dir, client=mock_github_http.client)

    rel = gh.get_latest_release("ThirteenAG/Ultimate-ASI-Loader")

    tag = rel["tag_name"] if isinstance(rel, dict) else getattr(rel, "tag_name")
    assets = rel["assets"] if isinstance(rel, dict) else getattr(rel, "assets")
    assert tag == "v4.78"
    assert any(_asset_field(a, "name") == "Ultimate-ASI-Loader.zip" for a in assets)
    assert any(
        "Ultimate-ASI-Loader.zip"
        in (
            _asset_field(a, "browser_download_url")
            or _asset_field(a, "download_url")
            or _asset_field(a, "url")
        )
        for a in assets
    )
    assert len(mock_github_http.requests_log) == 1


@pytest.mark.tier1
def test_f07_t1_download_asset_streams_binary_to_destination(
    e2e_paths,
    mock_github_http,
) -> None:
    from dpmm.core.github_client import GitHubClient

    gh = GitHubClient(cache_dir=e2e_paths.cache_dir, client=mock_github_http.client)
    rel = gh.get_latest_release("ThirteenAG/Ultimate-ASI-Loader")
    assets = rel["assets"] if isinstance(rel, dict) else getattr(rel, "assets")
    asset = next(a for a in assets if _asset_field(a, "name") == "Ultimate-ASI-Loader.zip")
    url = (
        _asset_field(asset, "browser_download_url")
        or _asset_field(asset, "download_url")
        or _asset_field(asset, "url")
    )

    dest = e2e_paths.cache_dir / "sub" / "winmm.zip"
    gh.download_asset(url, dest)

    assert dest.is_file()
    with zipfile.ZipFile(dest, "r") as zf:
        assert "winmm.dll" in zf.namelist()


@pytest.mark.tier1
def test_f07_t1_fetch_catalog_returns_entries_and_populates_cache(
    e2e_paths,
    mock_github_http,
) -> None:
    from dpmm.core.github_client import GitHubClient

    gh = GitHubClient(cache_dir=e2e_paths.cache_dir, client=mock_github_http.client)
    fallback_path = e2e_paths.assets_dir / "catalog.json"

    entries = gh.fetch_catalog(mock_github_http.catalog_url, fallback_path)

    assert len(entries) >= 1
    assert any("zachfix" in _entry_attr(e, "id", "mod_id", "name").lower() for e in entries)
    cached_files = [p for p in e2e_paths.cache_dir.rglob("*") if p.is_file()]
    assert len(cached_files) >= 1


@pytest.mark.tier1
def test_f07_t1_cache_hit_avoids_redundant_network_requests(
    e2e_paths,
    mock_github_http,
) -> None:
    from dpmm.core.github_client import GitHubClient

    fallback_path = e2e_paths.assets_dir / "catalog.json"
    gh1 = GitHubClient(cache_dir=e2e_paths.cache_dir, client=mock_github_http.client)

    gh1.get_latest_release("h714je/ZachFix")
    gh1.fetch_catalog(mock_github_http.catalog_url, fallback_path)
    requests_after_cold = len(mock_github_http.requests_log)
    assert requests_after_cold == 2

    gh2 = GitHubClient(cache_dir=e2e_paths.cache_dir, client=mock_github_http.client)
    rel2 = gh2.get_latest_release("h714je/ZachFix")
    entries2 = gh2.fetch_catalog(mock_github_http.catalog_url, fallback_path)

    tag2 = rel2["tag_name"] if isinstance(rel2, dict) else getattr(rel2, "tag_name")
    assert tag2 == "v1.5"
    assert len(entries2) >= 1
    assert len(mock_github_http.requests_log) == requests_after_cold


@pytest.mark.tier1
def test_f07_t1_fetch_catalog_falls_back_to_bundled_json_when_offline(
    e2e_paths,
    mock_github_http,
) -> None:
    from dpmm.core.github_client import GitHubClient

    mock_github_http.set_failure("catalog.json", httpx.ConnectError("offline"))
    fallback_path = e2e_paths.assets_dir / "catalog.json"
    gh = GitHubClient(cache_dir=e2e_paths.cache_dir, client=mock_github_http.client)

    entries = gh.fetch_catalog(mock_github_http.catalog_url, fallback_path)

    assert len(entries) >= 1
    assert any("zachfix" in _entry_attr(e, "id", "mod_id", "name").lower() for e in entries)


@pytest.mark.tier2
def test_f07_t2_fetch_catalog_prefers_cached_json_over_bundled_fallback_on_http_500(
    tmp_path: Path,
    e2e_paths,
    mock_github_http,
) -> None:
    from dpmm.core.github_client import GitHubClient

    fallback_path = tmp_path / "bundled_fallback.json"
    fallback_path.write_text(
        json.dumps(
            [
                {
                    "id": "zachfix",
                    "name": "ZachFix",
                    "repo": "h714je/ZachFix",
                    "version": "1.0",
                    "description": "Bundled v1.0",
                }
            ]
        ),
        encoding="utf-8",
    )

    gh1 = GitHubClient(cache_dir=e2e_paths.cache_dir, client=mock_github_http.client)
    remote_entries = gh1.fetch_catalog(mock_github_http.catalog_url, fallback_path)
    assert len(remote_entries) >= 1

    # Age cache files so even a TTL-gated client attempts a refresh and sees HTTP 500
    old_ts = time.time() - 7200
    for f in e2e_paths.cache_dir.rglob("*"):
        if f.is_file():
            os.utime(f, (old_ts, old_ts))

    mock_github_http.set_failure("catalog.json", 500)
    gh2 = GitHubClient(cache_dir=e2e_paths.cache_dir, client=mock_github_http.client)
    entries = gh2.fetch_catalog(mock_github_http.catalog_url, fallback_path)

    assert len(entries) >= 1
    assert any("zachfix" in _entry_attr(e, "id", "mod_id", "name").lower() for e in entries)
    assert _entry_attr(entries[0], "version") == "1.5"


@pytest.mark.tier2
def test_f07_t2_corrupt_cache_file_recovers_via_network_or_fallback(
    e2e_paths,
    mock_github_http,
) -> None:
    from dpmm.core.github_client import GitHubClient

    fallback_path = e2e_paths.assets_dir / "catalog.json"
    gh1 = GitHubClient(cache_dir=e2e_paths.cache_dir, client=mock_github_http.client)
    gh1.get_latest_release("h714je/ZachFix")
    gh1.fetch_catalog(mock_github_http.catalog_url, fallback_path)

    # Corrupt all cached files
    cache_files = [p for p in e2e_paths.cache_dir.rglob("*") if p.is_file()]
    assert cache_files
    for cf in cache_files:
        cf.write_text("{bad json!!!", encoding="utf-8")

    gh2 = GitHubClient(cache_dir=e2e_paths.cache_dir, client=mock_github_http.client)
    rel = gh2.get_latest_release("h714je/ZachFix")
    entries = gh2.fetch_catalog(mock_github_http.catalog_url, fallback_path)

    tag = rel["tag_name"] if isinstance(rel, dict) else getattr(rel, "tag_name")
    assert tag == "v1.5"
    assert len(entries) >= 1
    for cf in cache_files:
        if cf.exists():
            json.loads(cf.read_text(encoding="utf-8"))


@pytest.mark.tier2
def test_f07_t2_get_latest_release_http_404_or_403_raises_clear_error_when_uncached(
    e2e_paths,
    mock_github_http,
) -> None:
    from dpmm.core.github_client import GitHubClient

    gh = GitHubClient(cache_dir=e2e_paths.cache_dir, client=mock_github_http.client)

    mock_github_http.set_failure("missing/repo", 404)
    with pytest.raises((httpx.HTTPStatusError, RuntimeError, ValueError)):
        gh.get_latest_release("missing/repo")

    mock_github_http.set_failure("ratelimited/repo", 403)
    with pytest.raises((httpx.HTTPStatusError, RuntimeError, ValueError)):
        gh.get_latest_release("ratelimited/repo")

    assert list(e2e_paths.cache_dir.rglob("*.json")) == []


@pytest.mark.tier2
def test_f07_t2_download_asset_failure_leaves_no_partial_dest_file(
    e2e_paths,
    mock_github_http,
) -> None:
    from dpmm.core.github_client import GitHubClient

    gh = GitHubClient(cache_dir=e2e_paths.cache_dir, client=mock_github_http.client)
    rel = gh.get_latest_release("ThirteenAG/Ultimate-ASI-Loader")
    assets = rel["assets"] if isinstance(rel, dict) else getattr(rel, "assets")
    asset = next(a for a in assets if _asset_field(a, "name") == "Ultimate-ASI-Loader.zip")
    url = (
        _asset_field(asset, "browser_download_url")
        or _asset_field(asset, "download_url")
        or _asset_field(asset, "url")
    )

    dest_502 = e2e_paths.cache_dir / "dl_502.zip"
    mock_github_http.set_failure("Ultimate-ASI-Loader.zip", 502)
    with pytest.raises((httpx.HTTPError, RuntimeError, OSError)):
        gh.download_asset(url, dest_502)
    assert not dest_502.exists()

    dest_timeout = e2e_paths.cache_dir / "dl_timeout.zip"
    mock_github_http.set_failure("Ultimate-ASI-Loader.zip", httpx.ReadTimeout("mid-stream timeout"))
    with pytest.raises((httpx.HTTPError, RuntimeError, OSError)):
        gh.download_asset(url, dest_timeout)
    assert not dest_timeout.exists()


@pytest.mark.tier2
def test_f07_t2_timeout_on_catalog_falls_back_without_hanging(
    e2e_paths,
    mock_github_http,
) -> None:
    from dpmm.core.github_client import GitHubClient

    mock_github_http.set_failure("catalog.json", httpx.TimeoutException("timed out"))
    fallback_path = e2e_paths.assets_dir / "catalog.json"
    gh = GitHubClient(cache_dir=e2e_paths.cache_dir, client=mock_github_http.client)

    entries = gh.fetch_catalog(mock_github_http.catalog_url, fallback_path)

    assert len(entries) >= 1
    assert any("zachfix" in _entry_attr(e, "id", "mod_id", "name").lower() for e in entries)


@pytest.mark.tier2
def test_f07_t2_malformed_remote_catalog_json_falls_back_to_bundled_catalog(
    e2e_paths,
    mock_github_http,
) -> None:
    from dpmm.core.github_client import GitHubClient

    mock_github_http.set_custom_response(
        "catalog.json",
        200,
        "<html>oops captive portal</html>",
        headers={"content-type": "text/html"},
    )
    fallback_path = e2e_paths.assets_dir / "catalog.json"
    gh = GitHubClient(cache_dir=e2e_paths.cache_dir, client=mock_github_http.client)

    entries = gh.fetch_catalog(mock_github_http.catalog_url, fallback_path)

    assert len(entries) >= 1
    assert any("zachfix" in _entry_attr(e, "id", "mod_id", "name").lower() for e in entries)
    for f in e2e_paths.cache_dir.rglob("*"):
        if f.is_file():
            assert "<html>oops" not in f.read_text(encoding="utf-8", errors="ignore")


# =============================================================================
# F08 — Graphics Stack & Setup Services (dpmm.core.graphics_stack)
# =============================================================================


@pytest.mark.tier1
def test_f08_t1_install_asi_loader_downloads_and_places_winmm_dll(
    e2e_paths,
    fake_game_dir: Path,
    mock_github_http,
) -> None:
    from dpmm.core.github_client import GitHubClient
    from dpmm.core.graphics_stack import install_asi_loader

    gh = GitHubClient(cache_dir=e2e_paths.cache_dir, client=mock_github_http.client)

    installed_path = install_asi_loader(fake_game_dir, gh, e2e_paths.cache_dir)

    winmm = fake_game_dir / "winmm.dll"
    assert winmm.is_file()
    assert Path(installed_path).resolve() == winmm.resolve()
    assert winmm.read_bytes() == b"MZ_WINMM_ASI_LOADER"
    assert len(list(e2e_paths.cache_dir.rglob("*"))) >= 1


@pytest.mark.tier1
def test_f08_t1_detect_and_extract_reshade_sfx_exe(
    tmp_path: Path,
    e2e_paths,
    archive_builder,
) -> None:
    from dpmm.core.graphics_stack import detect_reshade_source, extract_reshade

    sfx_path = archive_builder.make_reshade_sfx_exe("ReShade_Setup_6.3.3.exe", include_json=True)
    target_sfx = e2e_paths.mods_source_dir / sfx_path.name
    target_sfx.write_bytes(sfx_path.read_bytes())

    src = detect_reshade_source(e2e_paths.mods_source_dir)
    assert src is not None

    dest_dir = tmp_path / "reshade_out"
    dest_dir.mkdir()
    _extract_reshade_compat(extract_reshade, src, dest_dir)

    dll = dest_dir / "ReShade32.dll"
    layer_json = dest_dir / "ReShade32.json"
    assert dll.is_file()
    assert len(dll.read_bytes()) > 0
    assert layer_json.is_file()
    json.loads(layer_json.read_text(encoding="utf-8"))


@pytest.mark.tier1
def test_f08_t1_detect_and_extract_loose_reshade32_dll(
    tmp_path: Path,
    e2e_paths,
) -> None:
    from dpmm.core.graphics_stack import detect_reshade_source, extract_reshade

    raw_dll = e2e_paths.mods_source_dir / "ReShade32.dll"
    payload = b"MZ_LOOSE_RESHADE32"
    raw_dll.write_bytes(payload)

    src = detect_reshade_source(e2e_paths.mods_source_dir)
    assert src is not None

    dest_dir = tmp_path / "reshade_loose_out"
    dest_dir.mkdir()
    _extract_reshade_compat(extract_reshade, src, dest_dir)

    extracted = dest_dir / "ReShade32.dll"
    assert extracted.is_file()
    assert extracted.read_bytes() == payload


@pytest.mark.tier1
def test_f08_t1_install_default_zachfix_enables_mod_and_creates_subdirs(
    e2e_env,
    mock_github_http,
) -> None:
    from dpmm.core.deployer import deploy_mods
    from dpmm.core.github_client import GitHubClient
    from dpmm.core.graphics_stack import install_default_zachfix

    gh = GitHubClient(cache_dir=e2e_env.paths.cache_dir, client=mock_github_http.client)

    entry = install_default_zachfix(e2e_env.cfg, e2e_env.paths, gh)

    assert entry.enabled is True
    assert any(m.mod_id == entry.mod_id for m in e2e_env.cfg.mods)

    staging_dir = e2e_env.paths.mods_dir / entry.mod_id
    assert (staging_dir / "ZachFix" / "textures" / "override").is_dir()
    assert (staging_dir / "ZachFix" / "glyphs").is_dir()

    deploy_mods(e2e_env.cfg, e2e_env.paths)
    assert (e2e_env.game_dir / "ZachFix" / "textures" / "override").is_dir()
    assert (e2e_env.game_dir / "ZachFix" / "glyphs").is_dir()


@pytest.mark.tier1
def test_f08_t1_apply_graphics_api_vulkan_with_reshade_then_switch_to_dx9(
    e2e_paths,
    fake_game_dir: Path,
    archive_builder,
    mock_github_http,
    isolate_winreg,
) -> None:
    from dpmm.core.github_client import GitHubClient
    from dpmm.core.graphics_stack import apply_graphics_api

    sfx_path = archive_builder.make_reshade_sfx_exe("ReShade_Setup_6.3.3.exe", include_json=True)
    (e2e_paths.mods_source_dir / sfx_path.name).write_bytes(sfx_path.read_bytes())

    gh = GitHubClient(cache_dir=e2e_paths.cache_dir, client=mock_github_http.client)

    apply_graphics_api(
        fake_game_dir,
        e2e_paths,
        api="vulkan",
        reshade_enabled=True,
        gh=gh,
        hkcu_layer=False,
    )

    d3d9 = fake_game_dir / "d3d9.dll"
    rs_dll = fake_game_dir / "ReShade32.dll"
    rs_json = fake_game_dir / "ReShade32.json"
    assert d3d9.is_file() and d3d9.read_bytes() == b"MZ_DXVK_X32_D3D9"
    assert rs_dll.is_file()
    expected_rs_bytes = rs_dll.read_bytes()
    assert rs_json.is_file()
    json.loads(rs_json.read_text(encoding="utf-8"))

    apply_graphics_api(
        fake_game_dir,
        e2e_paths,
        api="dx9",
        reshade_enabled=True,
        gh=gh,
        hkcu_layer=False,
    )

    assert d3d9.is_file()
    assert d3d9.read_bytes() == expected_rs_bytes
    assert d3d9.read_bytes() != b"MZ_DXVK_X32_D3D9"
    assert not rs_json.exists()


@pytest.mark.tier1
def test_f08_t1_build_launch_env_vk_add_layer_path_and_hkcu_registry_toggle(
    fake_game_dir: Path,
    isolate_winreg,
) -> None:
    from dpmm.core.graphics_stack import build_launch_env, set_hkcu_vulkan_implicit_layer

    layer_json = fake_game_dir / "ReShade32.json"
    layer_json.write_text('{"file_format_version": "1.0.0"}', encoding="utf-8")

    vk_env = build_launch_env(fake_game_dir, api="vulkan", reshade_enabled=True, base_env={})
    assert "VK_ADD_LAYER_PATH" in vk_env
    assert str(fake_game_dir) in vk_env["VK_ADD_LAYER_PATH"]

    dx9_env = build_launch_env(fake_game_dir, api="dx9", reshade_enabled=True, base_env={})
    assert "VK_ADD_LAYER_PATH" not in dx9_env

    vk_no_rs_env = build_launch_env(fake_game_dir, api="vulkan", reshade_enabled=False, base_env={})
    assert "VK_ADD_LAYER_PATH" not in vk_no_rs_env

    subkey = r"Software\WOW6432Node\Khronos\Vulkan\ImplicitLayers"
    set_hkcu_vulkan_implicit_layer(layer_json, True)
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_READ) as key:
        val, reg_type = winreg.QueryValueEx(key, str(layer_json))
        assert val == 0
        assert reg_type == winreg.REG_DWORD

    set_hkcu_vulkan_implicit_layer(layer_json, False)
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_READ) as key:
            with pytest.raises(FileNotFoundError):
                winreg.QueryValueEx(key, str(layer_json))
    except FileNotFoundError:
        pass


@pytest.mark.tier2
def test_f08_t2_missing_reshade_source_returns_none_and_handles_apply_cleanly(
    e2e_paths,
    fake_game_dir: Path,
    mock_github_http,
    isolate_winreg,
) -> None:
    from dpmm.core.github_client import GitHubClient
    from dpmm.core.graphics_stack import apply_graphics_api, detect_reshade_source

    assert detect_reshade_source(e2e_paths.mods_source_dir) is None

    gh = GitHubClient(cache_dir=e2e_paths.cache_dir, client=mock_github_http.client)
    try:
        status = apply_graphics_api(
            fake_game_dir,
            e2e_paths,
            api="vulkan",
            reshade_enabled=True,
            gh=gh,
            hkcu_layer=False,
        )
    except (FileNotFoundError, ValueError, RuntimeError):
        pass
    else:
        assert not getattr(status, "reshade_active", False)

    assert not (fake_game_dir / "ReShade32.json").exists()


@pytest.mark.tier2
def test_f08_t2_corrupt_reshade_setup_exe_raises_clean_error_no_partial_dll(
    tmp_path: Path,
    e2e_paths,
    archive_builder,
) -> None:
    from dpmm.core.graphics_stack import extract_reshade

    corrupt_exe = e2e_paths.mods_source_dir / "ReShade_Setup_bad.exe"
    corrupt_src = archive_builder.make_corrupt("ReShade_Setup_bad.exe", payload=b"NOT_A_ZIP_OR_SFX" * 10)
    corrupt_exe.write_bytes(corrupt_src.read_bytes())

    dest_dir = tmp_path / "bad_reshade_out"
    dest_dir.mkdir()

    with pytest.raises((ValueError, zipfile.BadZipFile, RuntimeError, OSError)):
        extract_reshade(corrupt_exe, dest_dir)

    assert not (dest_dir / "ReShade32.dll").exists()


@pytest.mark.tier2
def test_f08_t2_dx9_without_reshade_cleans_d3d9_and_reshade_json(
    e2e_paths,
    fake_game_dir: Path,
    mock_github_http,
    isolate_winreg,
) -> None:
    from dpmm.core.github_client import GitHubClient
    from dpmm.core.graphics_stack import apply_graphics_api

    (fake_game_dir / "d3d9.dll").write_bytes(b"STALE_D3D9")
    (fake_game_dir / "ReShade32.json").write_text("{}", encoding="utf-8")

    gh = GitHubClient(cache_dir=e2e_paths.cache_dir, client=mock_github_http.client)
    apply_graphics_api(
        fake_game_dir,
        e2e_paths,
        api="dx9",
        reshade_enabled=False,
        gh=gh,
        hkcu_layer=False,
    )

    assert not (fake_game_dir / "d3d9.dll").exists()
    assert not (fake_game_dir / "ReShade32.json").exists()


@pytest.mark.tier2
def test_f08_t2_build_launch_env_preserves_existing_vk_add_layer_path(
    fake_game_dir: Path,
) -> None:
    from dpmm.core.graphics_stack import build_launch_env

    existing = r"C:\Existing\Layers"
    env = build_launch_env(
        fake_game_dir,
        api="vulkan",
        reshade_enabled=True,
        base_env={"VK_ADD_LAYER_PATH": existing},
    )

    parts = env["VK_ADD_LAYER_PATH"].split(os.pathsep)
    assert existing in parts
    assert str(fake_game_dir) in parts


@pytest.mark.tier2
def test_f08_t2_hkcu_layer_removal_idempotent_when_absent(
    fake_game_dir: Path,
    isolate_winreg,
) -> None:
    from dpmm.core.graphics_stack import set_hkcu_vulkan_implicit_layer

    layer_json = fake_game_dir / "ReShade32.json"
    set_hkcu_vulkan_implicit_layer(layer_json, False)
    subkey = r"Software\WOW6432Node\Khronos\Vulkan\ImplicitLayers"
    with pytest.raises(FileNotFoundError):
        isolate_winreg.get_value(winreg.HKEY_CURRENT_USER, subkey, str(layer_json))


@pytest.mark.tier2
def test_f08_t2_network_error_during_asi_or_dxvk_leaves_no_partial_dlls(
    e2e_paths,
    fake_game_dir: Path,
    mock_github_http,
    isolate_winreg,
) -> None:
    from dpmm.core.github_client import GitHubClient
    from dpmm.core.graphics_stack import apply_graphics_api, install_asi_loader

    gh = GitHubClient(cache_dir=e2e_paths.cache_dir, client=mock_github_http.client)

    mock_github_http.set_failure("Ultimate-ASI-Loader", 503)
    with pytest.raises((httpx.HTTPError, RuntimeError, OSError)):
        install_asi_loader(fake_game_dir, gh, e2e_paths.cache_dir)
    assert not (fake_game_dir / "winmm.dll").exists()

    mock_github_http.clear_failures()
    mock_github_http.set_failure("dxvk", httpx.ConnectError("offline"))
    with pytest.raises((httpx.HTTPError, RuntimeError, OSError)):
        apply_graphics_api(
            fake_game_dir,
            e2e_paths,
            api="vulkan",
            reshade_enabled=False,
            gh=gh,
            hkcu_layer=False,
        )
    assert not (fake_game_dir / "d3d9.dll").exists()
