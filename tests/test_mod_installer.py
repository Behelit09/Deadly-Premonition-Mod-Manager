"""Unit tests for GitHub release URL mod installation and update checking."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

import httpx
import pytest

from dpmm.config import ManagerConfig, load_config
from dpmm.core.deployer import deploy_mods
from dpmm.core.github_client import (
    GitHubClient,
    ReleaseAsset,
    is_newer_version,
    parse_github_repo_input,
    pick_release_archive,
)
from dpmm.core.mod_installer import (
    check_mod_updates,
    install_github_mod_release,
    update_installed_mod,
)
from dpmm.paths import AppPaths


def _make_zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("https://github.com/h714je/ZachFix", ("h714je/ZachFix", None)),
        ("https://github.com/h714je/ZachFix.git", ("h714je/ZachFix", None)),
        ("https://github.com/owner/cool-mod/releases", ("owner/cool-mod", None)),
        ("https://github.com/owner/cool-mod/releases/latest", ("owner/cool-mod", None)),
        ("https://github.com/owner/cool-mod/releases/tag/v1.2.3", ("owner/cool-mod", "v1.2.3")),
        ("github.com/owner/cool-mod", ("owner/cool-mod", None)),
        ("owner/cool-mod", ("owner/cool-mod", None)),
    ],
)
def test_parse_github_repo_input_valid(raw: str, expected: tuple[str, str | None]) -> None:
    assert parse_github_repo_input(raw) == expected


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "   ",
        "not-a-repo",
        "https://gitlab.com/owner/repo",
        "https://github.com/onlyowner",
        "https://github.com/owner/repo/releases/tag/../evil",
    ],
)
def test_parse_github_repo_input_rejects_invalid(bad: str) -> None:
    with pytest.raises(ValueError):
        parse_github_repo_input(bad)


def test_is_newer_version() -> None:
    assert is_newer_version("v0.2.6", "v0.2.7") is True
    assert is_newer_version("0.2.6", "v0.2.7") is True
    assert is_newer_version("v0.2.7", "v0.2.7") is False
    assert is_newer_version("v0.2.8", "v0.2.7") is False
    assert is_newer_version("v0.5.0-beta", "v0.5.0") is True
    assert is_newer_version("", "v1.0.0") is True


def test_pick_release_archive_prefers_win32_over_x64() -> None:
    assets = [
        ReleaseAsset(name="Mod_x64.zip", browser_download_url="https://dl.test/x64.zip"),
        ReleaseAsset(name="Mod_win32.zip", browser_download_url="https://dl.test/win32.zip"),
    ]
    assert pick_release_archive(assets).name == "Mod_win32.zip"


def test_github_mod_install_check_updates_and_update_preserves_custom_ini(
    app_paths: AppPaths,
    tmp_path: Path,
) -> None:
    gdir = tmp_path / "game"
    gdir.mkdir()
    (gdir / "DP.exe").write_bytes(b"MZ")

    state = {"tag": "v1.0.0"}
    v1_zip = _make_zip_bytes(
        {
            "scripts/CoolMod.asi": b"COOL_V1",
            "scripts/CoolMod.ini": b"[General]\nSpeed=1\n",
        }
    )
    v2_zip = _make_zip_bytes(
        {
            "scripts/CoolMod.asi": b"COOL_V2",
            "scripts/CoolMod.ini": b"[General]\nSpeed=1\nNewKey=0\n",
        }
    )

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/repos/author/CoolMod/releases/latest"):
            tag = state["tag"]
            dl = "https://dl.test/cool_v1.zip" if tag == "v1.0.0" else "https://dl.test/cool_v2.zip"
            return httpx.Response(
                200,
                json={
                    "tag_name": tag,
                    "assets": [{"name": f"CoolMod-{tag}.zip", "browser_download_url": dl}],
                },
            )
        if url == "https://dl.test/cool_v1.zip":
            return httpx.Response(200, content=v1_zip)
        if url == "https://dl.test/cool_v2.zip":
            return httpx.Response(200, content=v2_zip)
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        gh = GitHubClient(app_paths.cache_dir, client=http_client)
        cfg = ManagerConfig(game_dir=str(gdir))

        entry = install_github_mod_release("https://github.com/author/CoolMod/releases", cfg, app_paths, gh)
        assert entry.version == "v1.0.0"
        assert entry.source == "github:author/CoolMod"
        deploy_mods(cfg, app_paths)

        # User customizes CoolMod.ini inside staging
        staged_ini = app_paths.mods_dir / entry.mod_id / "scripts" / "CoolMod.ini"
        staged_ini.write_text("[General]\nSpeed=5\n", encoding="utf-8")

        # Same tag -> no update
        updates0, errors0 = check_mod_updates(cfg, app_paths, gh)
        assert updates0 == {} and errors0 == []

        # New release appears on GitHub (force_refresh bypasses 1h local cache TTL)
        state["tag"] = "v1.1.0"
        updates1, errors1 = check_mod_updates(cfg, app_paths, gh)
        assert errors1 == []
        assert entry.mod_id in updates1
        repo, rel = updates1[entry.mod_id]
        assert repo == "author/CoolMod" and rel.tag_name == "v1.1.0"

        updated = update_installed_mod(entry.mod_id, repo, rel, cfg, app_paths, gh)
        assert updated.version == "v1.1.0"
        assert (gdir / "scripts" / "CoolMod.asi").read_bytes() == b"COOL_V2"
        # Customized INI preserved, while defaults updated to v2
        assert staged_ini.read_text(encoding="utf-8") == "[General]\nSpeed=5\n"
        assert "NewKey=0" in (app_paths.defaults_dir / entry.mod_id / "scripts" / "CoolMod.ini").read_text(encoding="utf-8")
        assert load_config(app_paths.config_file).mods[0].version == "v1.1.0"
