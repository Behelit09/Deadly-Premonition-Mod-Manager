"""Unit tests for dpmm.core.github_client and bundled assets/catalog.json."""

from __future__ import annotations

import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest

from dpmm.core import github_client
from dpmm.core.github_client import DEFAULT_CATALOG_URL, GitHubClient


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def test_bundled_catalog_json_valid_and_contains_zachfix() -> None:
    catalog_path = _repo_root() / "assets" / "catalog.json"
    assert catalog_path.is_file()
    data = json.loads(catalog_path.read_text(encoding="utf-8"))
    assert isinstance(data, list) and len(data) == 1
    entry = data[0]
    assert entry["id"] == "zachfix"
    assert entry["repo"] == "h714je/ZachFix"
    assert entry["name"] == "ZachFix"


def test_get_latest_release_etag_304_refresh_and_cache_hit(tmp_path: Path) -> None:
    calls: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((str(request.url), request.headers.get("if-none-match")))
        if request.headers.get("if-none-match") == '"etag-v1"':
            return httpx.Response(304, headers={"ETag": '"etag-v1"'})
        return httpx.Response(
            200,
            headers={"ETag": '"etag-v1"'},
            json={
                "tag_name": "v1.5",
                "name": "ZachFix v1.5",
                "assets": [
                    {
                        "name": "ZachFix.zip",
                        "browser_download_url": "https://example.invalid/ZachFix.zip",
                        "size": 123,
                    }
                ],
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        gh = GitHubClient(tmp_path / "cache", client=client, cache_ttl_seconds=60.0)
        rel1 = gh.get_latest_release("h714je/ZachFix")
        assert rel1.tag_name == "v1.5"
        assert len(calls) == 1

        # Fresh hit makes zero HTTP calls
        rel2 = gh.get_latest_release("h714je/ZachFix")
        assert rel2.tag_name == "v1.5"
        assert len(calls) == 1

        # Age cache -> sends If-None-Match and refreshes mtime on 304
        cache_file = tmp_path / "cache" / "releases" / "h714je__ZachFix.json"
        old = time.time() - 3600
        os.utime(cache_file, (old, old))
        rel3 = gh.get_latest_release("h714je/ZachFix")
        assert rel3.tag_name == "v1.5"
        assert len(calls) == 2
        assert calls[1][1] == '"etag-v1"'
    finally:
        client.close()


def test_download_asset_streams_caches_and_cleans_on_error(tmp_path: Path) -> None:
    fail_next = {"flag": True}

    def handler(request: httpx.Request) -> httpx.Response:
        if fail_next["flag"]:
            return httpx.Response(502, text="bad gateway")
        return httpx.Response(200, content=b"PK\x03\x04ZIPDATA")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        gh = GitHubClient(tmp_path / "cache", client=client)
        bad_dest = tmp_path / "out" / "failed.zip"
        with pytest.raises(httpx.HTTPStatusError):
            gh.download_asset("https://example.invalid/mod.zip", bad_dest)
        assert not bad_dest.exists()

        fail_next["flag"] = False
        good_dest = tmp_path / "out" / "ok.zip"
        gh.download_asset("https://example.invalid/mod.zip", good_dest)
        assert good_dest.read_bytes() == b"PK\x03\x04ZIPDATA"
    finally:
        client.close()


def test_fetch_catalog_shorthand_stale_preference_and_html_rejection(tmp_path: Path) -> None:
    mode = {"state": "ok"}

    def handler(request: httpx.Request) -> httpx.Response:
        if mode["state"] == "ok":
            return httpx.Response(
                200,
                json=[{"id": "zachfix", "name": "ZachFix", "repo": "h714je/ZachFix", "version": "2.0"}],
            )
        if mode["state"] == "html":
            return httpx.Response(200, text="<html>portal</html>")
        return httpx.Response(500)

    fallback = _repo_root() / "assets" / "catalog.json"
    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        gh = GitHubClient(tmp_path / "cache", client=client, cache_ttl_seconds=60.0)
        # First test HTML rejection when uncached -> falls back to bundled catalog.json
        mode["state"] = "html"
        entries_fb = gh.fetch_catalog(DEFAULT_CATALOG_URL, fallback)
        assert entries_fb[0].mod_id == "zachfix"
        assert entries_fb[0].version == "1.5"
        assert list((tmp_path / "cache" / "catalog").glob("*.json")) == []

        # Populate valid cache with owner/repo shorthand
        mode["state"] = "ok"
        entries_ok = gh.fetch_catalog("Behelit09/Deadly-Premonition-Mod-Manager", fallback)
        assert entries_ok[0].version == "2.0"

        # Age cache and return 500 -> stale cache wins over bundled fallback
        for f in (tmp_path / "cache" / "catalog").glob("*.json"):
            old = time.time() - 3600
            os.utime(f, (old, old))
        mode["state"] = "500"
        entries_stale = gh.fetch_catalog("Behelit09/Deadly-Premonition-Mod-Manager", fallback)
        assert entries_stale[0].version == "2.0"
    finally:
        client.close()


def test_fetch_catalog_force_refresh_bypasses_cdn_and_etag(tmp_path: Path) -> None:
    seen: list[tuple[str, str | None, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            (
                str(request.url),
                request.headers.get("if-none-match"),
                request.headers.get("cache-control"),
            )
        )
        if "cb=" in str(request.url):
            return httpx.Response(
                200,
                json=[
                    {"id": "zachfix", "name": "ZachFix", "repo": "h714je/ZachFix"},
                    {"id": "crashfix", "name": "CrashFix", "repo": "Behelit09/DeadlyPremonition-CrashFix"},
                ],
            )
        return httpx.Response(
            200,
            headers={"ETag": '"etag-v1"'},
            json=[{"id": "zachfix", "name": "ZachFix", "repo": "h714je/ZachFix"}],
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        gh = GitHubClient(tmp_path / "cache", client=client, cache_ttl_seconds=3600.0)
        first = gh.fetch_catalog(DEFAULT_CATALOG_URL)
        assert [e.id for e in first] == ["zachfix"]

        refreshed = gh.fetch_catalog(DEFAULT_CATALOG_URL, force_refresh=True)
        assert [e.id for e in refreshed] == ["zachfix", "crashfix"]
        assert "cb=" in seen[-1][0]
        assert seen[-1][1] is None
        assert seen[-1][2] == "no-cache"


def test_invalid_repo_rejected(tmp_path: Path) -> None:
    fallback = _repo_root() / "assets" / "catalog.json"
    with httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(404))) as client:
        gh = GitHubClient(tmp_path / "cache", client=client)
        with pytest.raises(ValueError):
            gh.get_latest_release("../escape")
        with pytest.raises(ValueError):
            gh.fetch_catalog("owner/../evil", fallback_path=fallback)
        with pytest.raises(ValueError):
            gh.fetch_catalog("../evil", fallback_path=fallback)


def test_concurrent_cache_access_thread_safe_on_windows(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/releases/latest"):
            return httpx.Response(
                200,
                headers={"ETag": '"v1"'},
                json={
                    "tag_name": "v1.0",
                    "name": "Concurrent Mod",
                    "assets": [
                        {
                            "name": "mod.zip",
                            "browser_download_url": "https://example.invalid/mod.zip",
                        }
                    ],
                },
            )
        if url == "https://example.invalid/mod.zip":
            return httpx.Response(200, content=b"PK\x03\x04CONCURRENT")
        return httpx.Response(404)

    cache_dir = tmp_path / "cache_concurrent"
    shared_dest = tmp_path / "out" / "shared.zip"

    def worker(idx: int) -> tuple[str, bytes, bytes]:
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            gh = GitHubClient(cache_dir, client=client, cache_ttl_seconds=0.0)
            rel = gh.get_latest_release("conc/repo")
            own_dest = tmp_path / "out" / f"worker_{idx}.zip"
            gh.download_asset(rel.assets[0].browser_download_url, own_dest)
            gh.download_asset(rel.assets[0].browser_download_url, shared_dest)
            return rel.tag_name, own_dest.read_bytes(), shared_dest.read_bytes()

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(worker, range(8)))

    assert all(tag == "v1.0" and a == b"PK\x03\x04CONCURRENT" and b == b"PK\x03\x04CONCURRENT" for tag, a, b in results)


def test_download_asset_dest_before_cache_no_ab_ba_deadlock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression test: dest_path sorting before cache_dir must never AB-BA deadlock."""
    cache_dir = tmp_path / "z_cache"
    shared_dest = tmp_path / "a_out" / "shared.zip"
    assert os.path.normcase(os.path.abspath(shared_dest)) < os.path.normcase(
        os.path.abspath(cache_dir)
    )

    url = "https://example.invalid/shared.zip"
    payload = b"PK\x03\x04ORDERED_LOCKS"

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == url:
            return httpx.Response(200, content=payload)
        return httpx.Response(404)

    # Phase 1: deterministic barrier between cache-miss copy (line 381) and cache-hit copy (line 349)
    orig_copy = github_client._atomic_copy_file
    cache_ready = threading.Event()
    barrier = threading.Barrier(2, timeout=3.0)

    def synced_copy(src: Path, dst: Path) -> None:
        cache_ready.set()
        barrier.wait()
        orig_copy(src, dst)

    monkeypatch.setattr(github_client, "_atomic_copy_file", synced_copy)

    errors: list[BaseException] = []

    def miss_worker() -> None:
        try:
            with httpx.Client(transport=httpx.MockTransport(handler)) as client:
                GitHubClient(cache_dir, client=client).download_asset(url, shared_dest)
        except BaseException as exc:  # pragma: no cover - captured for assertion
            errors.append(exc)

    def hit_worker() -> None:
        try:
            assert cache_ready.wait(timeout=3.0)
            with httpx.Client(transport=httpx.MockTransport(handler)) as client:
                GitHubClient(cache_dir, client=client).download_asset(url, shared_dest)
        except BaseException as exc:  # pragma: no cover - captured for assertion
            errors.append(exc)

    t1 = threading.Thread(target=miss_worker, daemon=True)
    t2 = threading.Thread(target=hit_worker, daemon=True)
    t1.start()
    t2.start()
    t1.join(timeout=3.0)
    t2.join(timeout=3.0)
    assert not t1.is_alive() and not t2.is_alive()
    assert errors == []
    assert shared_dest.read_bytes() == payload

    # Phase 2: 8-thread concurrent storm with dest_path < cache_dir
    monkeypatch.undo()
    storm_barrier = threading.Barrier(8, timeout=3.0)
    storm_errors: list[BaseException] = []

    def storm_worker(idx: int) -> None:
        try:
            storm_barrier.wait()
            with httpx.Client(transport=httpx.MockTransport(handler)) as client:
                gh = GitHubClient(cache_dir, client=client)
                for _ in range(5):
                    gh.download_asset(url, shared_dest)
        except BaseException as exc:  # pragma: no cover - captured for assertion
            storm_errors.append(exc)

    threads = [threading.Thread(target=storm_worker, args=(i,), daemon=True) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=3.0)
    assert all(not t.is_alive() for t in threads)
    assert storm_errors == []
    assert shared_dest.read_bytes() == payload


def test_download_asset_cold_start_concurrent_mkdir_no_winerror5(tmp_path: Path) -> None:
    """Regression test: concurrent cold-start mkdir on Windows must not raise WinError 5/3."""
    for scenario in ("same_url", "distinct_urls"):
        for round_idx in range(10):
            round_dir = tmp_path / f"{scenario}_{round_idx}"
            cache_dir = round_dir / "z_cache"
            out_dir = round_dir / "a_out"
            assert os.path.normcase(os.path.abspath(out_dir)) < os.path.normcase(
                os.path.abspath(cache_dir)
            )

            barrier = threading.Barrier(8, timeout=5.0)
            errors: list[BaseException] = []

            def worker(idx: int) -> None:
                try:
                    if scenario == "same_url":
                        url = "https://example.invalid/shared.zip"
                        dest = out_dir / "shared.zip"
                        expected = b"PK\x03\x04SHARED"
                    else:
                        url = f"https://example.invalid/asset_{idx}.zip"
                        dest = out_dir / f"asset_{idx}.zip"
                        expected = f"PK\x03\x04ASSET_{idx}".encode("ascii")

                    def handler(request: httpx.Request, body: bytes = expected) -> httpx.Response:
                        return httpx.Response(200, content=body)

                    barrier.wait()
                    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
                        GitHubClient(cache_dir, client=client).download_asset(url, dest)
                    assert dest.read_bytes() == expected
                except BaseException as exc:  # pragma: no cover - captured for assertion
                    errors.append(exc)

            threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5.0)

            assert all(not t.is_alive() for t in threads)
            assert errors == [], f"{scenario} round {round_idx} errors: {errors!r}"


def test_get_latest_release_falls_back_to_prerelease_on_404(tmp_path: Path) -> None:
    def handler_prerelease(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/releases/latest"):
            return httpx.Response(404, json={"message": "Not Found"})
        if url.endswith("/releases?per_page=10"):
            return httpx.Response(
                200,
                json=[
                    {
                        "tag_name": "v0.2.0-draft",
                        "draft": True,
                        "prerelease": False,
                        "assets": [],
                    },
                    {
                        "tag_name": "v0.1.0",
                        "draft": False,
                        "prerelease": True,
                        "assets": [
                            {
                                "name": "CrashFix-v0.1.0.zip",
                                "browser_download_url": "https://example.invalid/CrashFix-v0.1.0.zip",
                            }
                        ],
                    },
                ],
            )
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler_prerelease)) as client:
        gh = GitHubClient(tmp_path / "cache1", client=client)
        rel = gh.get_latest_release("Behelit09/DeadlyPremonition-CrashFix")
        assert rel.tag_name == "v0.1.0"
        assert rel.assets[0].name == "CrashFix-v0.1.0.zip"

    def handler_empty(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/releases?per_page=10"):
            return httpx.Response(200, json=[])
        return httpx.Response(404, json={"message": "Not Found"})

    with httpx.Client(transport=httpx.MockTransport(handler_empty)) as client:
        gh = GitHubClient(tmp_path / "cache2", client=client)
        with pytest.raises(httpx.HTTPStatusError):
            gh.get_latest_release("Behelit09/EmptyRepo")


@pytest.mark.live_network
def test_live_github_api_smoke(tmp_path: Path) -> None:
    with GitHubClient(tmp_path / "live_cache") as gh:
        try:
            rel = gh.get_latest_release("ThirteenAG/Ultimate-ASI-Loader")
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            pytest.skip(f"Offline sandbox / no DNS for live GitHub check: {exc}")
        assert rel.tag_name
        assert len(rel.assets) >= 1
