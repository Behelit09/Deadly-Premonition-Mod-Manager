"""GitHub Releases and mod catalog client with atomic ETag/JSON and binary caching."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Iterator
from urllib.parse import urlparse

import httpx

DEFAULT_CATALOG_URL = (
    "https://gist.githubusercontent.com/Behelit09/"
    "741fd93b2f79ce0337320af24b9a427c/raw/DPModList.json"
)

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_ARCHIVE_SUFFIXES = (".zip", ".7z", ".tar.gz", ".tgz", ".rar")
_LEADING_VER_INT_RE = re.compile(r"^\d+")
_CACHE_LOCKS_GUARD = threading.Lock()
_CACHE_LOCKS: dict[str, threading.RLock] = {}
_DOWNLOAD_LOCKS_GUARD = threading.Lock()
_DOWNLOAD_LOCKS: dict[str, threading.RLock] = {}
# Leaf lock: never acquire any _path_lock while holding _MKDIR_LOCK.
_MKDIR_LOCK = threading.Lock()


def _ensure_parent_dir(path: Path) -> Path:
    parent = path.parent
    with _MKDIR_LOCK:
        for attempt in range(6):
            try:
                parent.mkdir(parents=True, exist_ok=True)
                return parent
            except PermissionError:
                if parent.is_dir():
                    return parent
                if attempt == 5:
                    raise
                time.sleep(0.01 * (attempt + 1))
    return parent


def _path_lock(path: Path) -> threading.RLock:
    key = os.path.normcase(os.path.abspath(path))
    with _CACHE_LOCKS_GUARD:
        lock = _CACHE_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _CACHE_LOCKS[key] = lock
        return lock


def _download_lock(path: Path) -> threading.RLock:
    key = os.path.normcase(os.path.abspath(path))
    with _DOWNLOAD_LOCKS_GUARD:
        lock = _DOWNLOAD_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _DOWNLOAD_LOCKS[key] = lock
        return lock


@contextmanager
def _ordered_path_locks(first: Path, second: Path) -> Iterator[None]:
    k1 = os.path.normcase(os.path.abspath(first))
    k2 = os.path.normcase(os.path.abspath(second))
    if k1 <= k2:
        lock_a, lock_b = _path_lock(first), _path_lock(second)
    else:
        lock_a, lock_b = _path_lock(second), _path_lock(first)
    with lock_a:
        with lock_b:
            yield


def _replace_with_retry(src: str | Path, dst: Path, attempts: int = 12) -> None:
    for idx in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if idx == attempts - 1:
                raise
            time.sleep(0.01 * (idx + 1))


@dataclass(frozen=True, slots=True)
class ReleaseAsset:
    name: str
    browser_download_url: str
    size: int = 0
    content_type: str = ""

    @property
    def download_url(self) -> str:
        return self.browser_download_url

    @property
    def url(self) -> str:
        return self.browser_download_url


@dataclass(frozen=True, slots=True)
class ReleaseInfo:
    tag_name: str
    name: str
    assets: list[ReleaseAsset]
    html_url: str = ""


@dataclass(frozen=True, slots=True)
class CatalogEntry:
    id: str
    name: str
    repo: str
    version: str = ""
    description: str = ""
    author: str = ""
    download_url: str = ""

    @property
    def mod_id(self) -> str:
        return self.id


def _validate_repo(repo: str) -> tuple[str, str]:
    cleaned = repo.strip().strip("/")
    if not _REPO_RE.fullmatch(cleaned) or ".." in cleaned:
        raise ValueError(f"Invalid GitHub repository identifier: {repo!r}")
    owner, name = cleaned.split("/", 1)
    return owner, name


def parse_github_repo_input(raw: str) -> tuple[str, str | None]:
    """Parse a GitHub URL or 'owner/repo' string into ('owner/repo', optional_tag)."""
    text = raw.strip()
    if not text:
        raise ValueError("Please enter a GitHub repository URL or owner/repo.")

    tag: str | None = None
    if "://" in text or text.lower().startswith("github.com/"):
        normalized_url = text if "://" in text else f"https://{text}"
        parsed = urlparse(normalized_url)
        host = (parsed.hostname or "").casefold()
        if host not in ("github.com", "www.github.com"):
            raise ValueError(f"Unsupported host {host!r}; expected github.com.")
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) < 2:
            raise ValueError(f"Incomplete GitHub repository URL: {raw!r}")
        owner = parts[0]
        repo_name = parts[1][:-4] if parts[1].lower().endswith(".git") else parts[1]
        if len(parts) >= 5 and parts[2].lower() == "releases" and parts[3].lower() == "tag":
            tag = parts[4].strip() or None
        repo_str = f"{owner}/{repo_name}"
    else:
        cleaned = text[:-4] if text.lower().endswith(".git") else text
        repo_str = cleaned.strip("/")

    owner, name = _validate_repo(repo_str)
    if tag is not None and ("/" in tag or "\\" in tag or ".." in tag or "\x00" in tag):
        raise ValueError(f"Invalid release tag in URL: {tag!r}")
    return f"{owner}/{name}", tag


def pick_release_archive(assets: list[ReleaseAsset]) -> ReleaseAsset:
    """Choose the best 32-bit-compatible mod archive from GitHub release assets."""
    archives = [
        a for a in assets if a.name.lower().endswith(_ARCHIVE_SUFFIXES)
    ]
    if not archives:
        raise RuntimeError("No supported archive asset (.zip, .7z, .tar.gz, .rar) found in release.")

    win32 = [
        a
        for a in archives
        if "x64" not in a.name.lower() and "win64" not in a.name.lower()
    ]
    pool = win32 or archives
    for ext in (".zip", ".7z", ".tar.gz", ".tgz", ".rar"):
        for asset in pool:
            if asset.name.lower().endswith(ext):
                return asset
    return pool[0]


def _parse_version_tuple(raw: str) -> tuple[tuple[int, ...], bool] | None:
    cleaned = raw.strip().lstrip("vV")
    if not cleaned or not cleaned[0].isdigit():
        return None
    head, sep, tail = cleaned.partition("-")
    nums: list[int] = []
    for part in head.split("."):
        m = _LEADING_VER_INT_RE.match(part)
        if not m:
            break
        nums.append(int(m.group(0)))
    if not nums:
        return None
    is_prerelease = bool(sep and tail)
    return tuple(nums), is_prerelease


def is_newer_version(current_version: str, latest_tag: str) -> bool:
    """Return True if *latest_tag* represents a newer version than *current_version*."""
    cur = current_version.strip().lstrip("vV")
    lat = latest_tag.strip().lstrip("vV")
    if not lat:
        return False
    if not cur:
        return True
    if cur.casefold() == lat.casefold():
        return False

    cur_parsed = _parse_version_tuple(current_version)
    lat_parsed = _parse_version_tuple(latest_tag)
    if cur_parsed is not None and lat_parsed is not None:
        cur_nums, cur_pre = cur_parsed
        lat_nums, lat_pre = lat_parsed
        max_len = max(len(cur_nums), len(lat_nums))
        c_pad = cur_nums + (0,) * (max_len - len(cur_nums))
        l_pad = lat_nums + (0,) * (max_len - len(lat_nums))
        if c_pad != l_pad:
            return l_pad > c_pad
        if cur_pre != lat_pre:
            return cur_pre and not lat_pre
        return cur.casefold() != lat.casefold()

    return True


def _atomic_write_json(path: Path, payload: Any) -> None:
    _ensure_parent_dir(path)
    with _path_lock(path):
        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=path.parent,
                prefix=".tmp_gh_",
                suffix=".json",
                delete=False,
            ) as fh:
                tmp_path = fh.name
                json.dump(payload, fh, indent=2)
                fh.write("\n")
                fh.flush()
                os.fsync(fh.fileno())
            _replace_with_retry(tmp_path, path)
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass


def _files_equal(src: Path, dst: Path) -> bool:
    try:
        if not dst.is_file() or not src.is_file():
            return False
        src_stat = src.stat()
        dst_stat = dst.stat()
        if dst_stat.st_nlink != 1 or src_stat.st_size != dst_stat.st_size:
            return False
        with src.open("rb") as f1, dst.open("rb") as f2:
            while True:
                b1 = f1.read(65536)
                b2 = f2.read(65536)
                if b1 != b2:
                    return False
                if not b1:
                    return True
    except OSError:
        return False


def _atomic_copy_file(src: Path, dst: Path) -> None:
    _ensure_parent_dir(dst)
    with _ordered_path_locks(src, dst):
        if _files_equal(src, dst):
            return
        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=dst.parent,
                prefix=".tmp_dl_",
                delete=False,
            ) as fh:
                tmp_path = fh.name
            shutil.copy2(src, tmp_path)
            _replace_with_retry(tmp_path, dst)
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass


def _parse_release_payload(payload: Any) -> ReleaseInfo:
    if not isinstance(payload, dict):
        raise ValueError("Release JSON payload must be an object")
    tag_name = payload.get("tag_name")
    raw_assets = payload.get("assets")
    if not isinstance(tag_name, str) or not tag_name.strip() or not isinstance(raw_assets, list):
        raise ValueError("Release JSON payload missing required tag_name or assets")

    assets: list[ReleaseAsset] = []
    for item in raw_assets:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        dl_url = item.get("browser_download_url") or item.get("download_url") or item.get("url")
        if not isinstance(name, str) or not name or not isinstance(dl_url, str) or not dl_url:
            continue
        assets.append(
            ReleaseAsset(
                name=name,
                browser_download_url=dl_url,
                size=int(item.get("size", 0) or 0),
                content_type=str(item.get("content_type", "") or ""),
            )
        )

    return ReleaseInfo(
        tag_name=tag_name,
        name=str(payload.get("name") or tag_name),
        assets=assets,
        html_url=str(payload.get("html_url") or ""),
    )


def _parse_catalog_payload(payload: Any) -> list[CatalogEntry]:
    if isinstance(payload, dict):
        raw_items = payload.get("mods") if "mods" in payload else payload.get("catalog")
    else:
        raw_items = payload

    if not isinstance(raw_items, list):
        raise ValueError("Catalog JSON must be a list or contain a 'mods'/'catalog' list")

    entries: list[CatalogEntry] = []
    for item in raw_items:
        if not isinstance(item, dict):
            raise ValueError("Catalog entry must be a JSON object")
        entry_id = item.get("id") or item.get("mod_id")
        name = item.get("name")
        repo = item.get("repo", "")
        if not isinstance(entry_id, str) or not entry_id.strip():
            raise ValueError("Catalog entry missing valid 'id'")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Catalog entry missing valid 'name'")
        entries.append(
            CatalogEntry(
                id=entry_id.strip(),
                name=name.strip(),
                repo=str(repo).strip(),
                version=str(item.get("version", "") or ""),
                description=str(item.get("description", "") or ""),
                author=str(item.get("author", "") or ""),
                download_url=str(item.get("download_url", "") or ""),
            )
        )
    return entries


class GitHubClient:
    """Thin GitHub REST/raw client with atomic metadata and binary asset caching."""

    def __init__(
        self,
        cache_dir: Path,
        client: httpx.Client | None = None,
        cache_ttl_seconds: float = 3600.0,
    ) -> None:
        self.cache_dir = Path(cache_dir)
        self.cache_ttl_seconds = float(cache_ttl_seconds)
        if client is None:
            self._client = httpx.Client(
                follow_redirects=True,
                timeout=15.0,
                headers={"User-Agent": "DeadlyPremonitionModManager/0.1"},
            )
            self._owns_client = True
        else:
            self._client = client
            self._owns_client = False

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> GitHubClient:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def _release_cache_path(self, owner: str, name: str, tag: str | None = None) -> Path:
        if tag:
            safe_tag = _SAFE_FILENAME_RE.sub("_", tag).strip("._") or "tag"
            return self.cache_dir / "releases" / f"{owner}__{name}__{safe_tag}.json"
        return self.cache_dir / "releases" / f"{owner}__{name}.json"

    def _catalog_cache_path(self, url: str) -> Path:
        digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
        return self.cache_dir / "catalog" / f"{digest}.json"

    def _asset_cache_path(self, url: str) -> Path:
        digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
        raw_name = PurePosixPath(urlparse(url).path).name or "asset.bin"
        safe_name = _SAFE_FILENAME_RE.sub("_", raw_name).strip("._") or "asset.bin"
        return self.cache_dir / "assets" / f"{digest}_{safe_name}"

    def _read_cached_release(self, cache_file: Path) -> tuple[ReleaseInfo | None, str | None, bool]:
        with _path_lock(cache_file):
            if not cache_file.is_file():
                return None, None, False
            try:
                raw = json.loads(cache_file.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and "payload" in raw:
                    etag = str(raw.get("etag") or "") or None
                    payload = raw["payload"]
                else:
                    etag = None
                    payload = raw
                info = _parse_release_payload(payload)
                age = time.time() - cache_file.stat().st_mtime
                is_fresh = 0.0 <= age < self.cache_ttl_seconds
                return info, etag, is_fresh
            except (OSError, json.JSONDecodeError, ValueError, TypeError):
                return None, None, False

    def _read_cached_catalog(
        self, cache_file: Path
    ) -> tuple[list[CatalogEntry] | None, str | None, bool]:
        with _path_lock(cache_file):
            if not cache_file.is_file():
                return None, None, False
            try:
                raw = json.loads(cache_file.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and "payload" in raw:
                    etag = str(raw.get("etag") or "") or None
                    payload = raw["payload"]
                else:
                    etag = None
                    payload = raw
                entries = _parse_catalog_payload(payload)
                age = time.time() - cache_file.stat().st_mtime
                is_fresh = 0.0 <= age < self.cache_ttl_seconds
                return entries, etag, is_fresh
            except (OSError, json.JSONDecodeError, ValueError, TypeError):
                return None, None, False

    def _fetch_release_endpoint(
        self,
        url: str,
        cache_file: Path,
        *,
        force_refresh: bool = False,
    ) -> ReleaseInfo:
        cached_info, cached_etag, is_fresh = self._read_cached_release(cache_file)
        if cached_info is not None and is_fresh and not force_refresh:
            return cached_info

        headers = {"Accept": "application/vnd.github+json"}
        if cached_etag:
            headers["If-None-Match"] = cached_etag

        try:
            resp = self._client.get(url, headers=headers)
            if resp.status_code == 304 and cached_info is not None:
                with _path_lock(cache_file):
                    os.utime(cache_file, None)
                return cached_info
            resp.raise_for_status()
            payload = resp.json()
            info = _parse_release_payload(payload)
            _atomic_write_json(
                cache_file,
                {"etag": resp.headers.get("ETag", ""), "payload": payload},
            )
            return info
        except (httpx.HTTPError, ValueError, json.JSONDecodeError, TypeError):
            if cached_info is not None and not force_refresh:
                return cached_info
            raise

    def _fetch_latest_non_draft_release(
        self, owner: str, name: str, cache_file: Path
    ) -> ReleaseInfo | None:
        url = f"https://api.github.com/repos/{owner}/{name}/releases?per_page=10"
        try:
            resp = self._client.get(url, headers={"Accept": "application/vnd.github+json"})
            resp.raise_for_status()
            items = resp.json()
        except (httpx.HTTPError, ValueError, json.JSONDecodeError, TypeError):
            return None
        if not isinstance(items, list):
            return None
        for item in items:
            if not isinstance(item, dict) or item.get("draft", False):
                continue
            try:
                info = _parse_release_payload(item)
            except ValueError:
                continue
            _atomic_write_json(cache_file, {"etag": "", "payload": item})
            return info
        return None

    def get_latest_release(self, repo: str, *, force_refresh: bool = False) -> ReleaseInfo:
        owner, name = _validate_repo(repo)
        cache_file = self._release_cache_path(owner, name)
        url = f"https://api.github.com/repos/{owner}/{name}/releases/latest"
        try:
            return self._fetch_release_endpoint(url, cache_file, force_refresh=force_refresh)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
            # GitHub's /releases/latest excludes pre-releases; fall back to newest non-draft release.
            fallback = self._fetch_latest_non_draft_release(owner, name, cache_file)
            if fallback is not None:
                return fallback
            raise

    def get_release_by_tag(
        self, repo: str, tag: str, *, force_refresh: bool = False
    ) -> ReleaseInfo:
        owner, name = _validate_repo(repo)
        cleaned_tag = tag.strip()
        if not cleaned_tag or "/" in cleaned_tag or "\\" in cleaned_tag or ".." in cleaned_tag:
            raise ValueError(f"Invalid GitHub release tag: {tag!r}")
        cache_file = self._release_cache_path(owner, name, tag=cleaned_tag)
        url = f"https://api.github.com/repos/{owner}/{name}/releases/tags/{cleaned_tag}"
        return self._fetch_release_endpoint(url, cache_file, force_refresh=force_refresh)

    def download_asset(self, url: str, dest: Path) -> Path:
        dest_path = Path(dest)
        cache_path = self._asset_cache_path(url)
        with _ordered_path_locks(cache_path, dest_path):
            if cache_path.is_file() and cache_path.stat().st_size > 0:
                _atomic_copy_file(cache_path, dest_path)
                return dest_path

        with _download_lock(cache_path):
            with _path_lock(cache_path):
                already_cached = cache_path.is_file() and cache_path.stat().st_size > 0
            if not already_cached:
                _ensure_parent_dir(cache_path)
                tmp_path: str | None = None
                try:
                    with tempfile.NamedTemporaryFile(
                        mode="wb",
                        dir=cache_path.parent,
                        prefix=".tmp_asset_",
                        delete=False,
                    ) as fh:
                        tmp_path = fh.name
                        with self._client.stream("GET", url) as resp:
                            resp.raise_for_status()
                            for chunk in resp.iter_bytes():
                                if chunk:
                                    fh.write(chunk)
                        fh.flush()
                        os.fsync(fh.fileno())
                    with _path_lock(cache_path):
                        _replace_with_retry(tmp_path, cache_path)
                    tmp_path = None
                finally:
                    if tmp_path is not None:
                        try:
                            os.unlink(tmp_path)
                        except OSError:
                            pass

        _atomic_copy_file(cache_path, dest_path)
        return dest_path

    def fetch_catalog(
        self,
        repo_url_or_raw: str = DEFAULT_CATALOG_URL,
        fallback_path: Path | None = None,
        *,
        force_refresh: bool = False,
    ) -> list[CatalogEntry]:
        raw_target = repo_url_or_raw.strip()
        if raw_target.lower().startswith(("http://", "https://")):
            url = raw_target
        else:
            owner, name = _validate_repo(raw_target)
            url = f"https://raw.githubusercontent.com/{owner}/{name}/main/assets/catalog.json"

        cache_file = self._catalog_cache_path(url)
        cached_entries, cached_etag, is_fresh = self._read_cached_catalog(cache_file)
        if cached_entries is not None and is_fresh and not force_refresh:
            return cached_entries

        headers: dict[str, str] = {}
        if force_refresh:
            headers["Cache-Control"] = "no-cache"
            headers["Pragma"] = "no-cache"
        elif cached_etag:
            headers["If-None-Match"] = cached_etag

        try:
            host = (urlparse(url).hostname or "").casefold()
            if force_refresh and host in ("gist.githubusercontent.com", "raw.githubusercontent.com"):
                resp = self._client.get(url, headers=headers, params={"cb": str(time.time_ns())})
                if resp.status_code in (400, 404):
                    resp = self._client.get(url, headers=headers)
            else:
                resp = self._client.get(url, headers=headers)
            if not force_refresh and resp.status_code == 304 and cached_entries is not None:
                with _path_lock(cache_file):
                    os.utime(cache_file, None)
                return cached_entries
            resp.raise_for_status()
            payload = resp.json()
            entries = _parse_catalog_payload(payload)
            _atomic_write_json(
                cache_file,
                {"etag": resp.headers.get("ETag", ""), "payload": payload},
            )
            return entries
        except (httpx.HTTPError, ValueError, json.JSONDecodeError, TypeError):
            if cached_entries is not None:
                return cached_entries
            if fallback_path is not None:
                fb = Path(fallback_path)
                if fb.is_file():
                    fb_payload = json.loads(fb.read_text(encoding="utf-8"))
                    return _parse_catalog_payload(fb_payload)
            raise
