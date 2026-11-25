"""Archive importer with Zip Slip / symlink blocking and Deadly Premonition layout normalization."""

from __future__ import annotations

import lzma
import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import py7zr

from dpmm.paths import AppPaths

_MOD_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_HEX8_TEX_RE = re.compile(r"^[0-9a-f]{8}\.(dds|png|tga|bmp)$", re.IGNORECASE)

_KNOWN_DP_ROOTS = {
    "scripts",
    "zachfix",
    "updata",
    "updata_eu",
    "addon",
    "dpfix",
    "savedata",
}

_CANONICAL_DP_DIRS = {
    "scripts": "scripts",
    "zachfix": "ZachFix",
    "updata": "updata",
    "updata_eu": "updata_eu",
    "addon": "addon",
}


class SecurityError(ValueError):
    """Raised when an archive or mod identifier attempts path traversal or symlink escape."""


@dataclass(frozen=True)
class ImportResult:
    mod_id: str
    name: str
    staging_dir: Path
    files: list[str]
    ini_files: list[str]


def _validate_mod_id(mod_id: str, paths: AppPaths) -> None:
    if not mod_id or mod_id in {".", ".."} or not _MOD_ID_RE.fullmatch(mod_id):
        raise SecurityError(f"Invalid mod_id: {mod_id!r}")
    if (paths.mods_dir / mod_id).resolve().parent != paths.mods_dir.resolve():
        raise SecurityError(f"mod_id escapes mods_dir: {mod_id!r}")
    if (paths.defaults_dir / mod_id).resolve().parent != paths.defaults_dir.resolve():
        raise SecurityError(f"mod_id escapes defaults_dir: {mod_id!r}")


def _validate_member_path(raw: str) -> PurePosixPath | None:
    if "\x00" in raw:
        raise SecurityError("Null byte in archive member path")
    if raw.startswith(("/", "\\")):
        raise SecurityError(f"Absolute or UNC path in archive: {raw!r}")
    if _DRIVE_RE.match(raw):
        raise SecurityError(f"Drive-letter path in archive: {raw!r}")

    normalized = raw.replace("\\", "/")
    parts = [part for part in normalized.split("/") if part not in ("", ".")]
    for part in parts:
        if part == ".." or part.rstrip(". ") == "":
            raise SecurityError(f"Path traversal or invalid path segment in archive: {raw!r}")
    if not parts:
        return None
    return PurePosixPath(*parts)


def _ntfs_member_key(rel: PurePosixPath) -> str:
    return "/".join(seg.rstrip(". ").casefold() for seg in rel.parts)


def _check_ntfs_collision(seen_keys: set[str], rel: PurePosixPath) -> None:
    key = _ntfs_member_key(rel)
    if key in seen_keys:
        raise ValueError(
            f"Duplicate case-insensitive or trailing-dot/space archive entry: {rel.as_posix()}"
        )
    seen_keys.add(key)


def _atomic_copy_file(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=dst.parent,
            prefix=".tmp_copy_",
            delete=False,
        ) as fh:
            tmp_path = fh.name
        shutil.copy2(src, tmp_path)
        os.replace(tmp_path, dst)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _safe_extract_zip(archive_path: Path, extract_root: Path) -> None:
    extract_resolved = extract_root.resolve()
    try:
        with zipfile.ZipFile(archive_path, "r") as zf:
            infos = zf.infolist()
            validated: list[tuple[zipfile.ZipInfo, PurePosixPath | None]] = []
            seen_keys: set[str] = set()
            for info in infos:
                if stat.S_ISLNK(info.external_attr >> 16):
                    raise SecurityError(f"Symlink blocked in zip archive: {info.filename!r}")
                rel = _validate_member_path(info.filename)
                if not info.is_dir() and rel is not None:
                    _check_ntfs_collision(seen_keys, rel)
                validated.append((info, rel))

            for info, rel in validated:
                if info.is_dir() or rel is None:
                    continue
                target = extract_root / Path(*rel.parts)
                if not target.resolve().is_relative_to(extract_resolved):
                    raise SecurityError(f"Archive member escapes extraction dir: {info.filename!r}")
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src_fh, open(target, "wb") as dst_fh:
                    shutil.copyfileobj(src_fh, dst_fh)
    except SecurityError:
        raise
    except (zipfile.BadZipFile, EOFError, zlib.error) as exc:
        raise ValueError(f"Invalid or corrupted zip archive: {archive_path}") from exc


def _safe_extract_tar_gz(archive_path: Path, extract_root: Path) -> None:
    extract_resolved = extract_root.resolve()
    try:
        with tarfile.open(archive_path, "r:gz") as tf:
            members = tf.getmembers()
            validated: list[tuple[tarfile.TarInfo, PurePosixPath | None]] = []
            seen_keys: set[str] = set()
            for member in members:
                if (
                    member.issym()
                    or member.islnk()
                    or member.isdev()
                    or member.ischr()
                    or member.isblk()
                    or member.isfifo()
                ):
                    raise SecurityError(f"Unsafe link or special file in tar archive: {member.name!r}")
                rel = _validate_member_path(member.name)
                if member.isreg() and rel is not None:
                    _check_ntfs_collision(seen_keys, rel)
                validated.append((member, rel))

            for member, rel in validated:
                if not member.isreg() or rel is None:
                    continue
                target = extract_root / Path(*rel.parts)
                if not target.resolve().is_relative_to(extract_resolved):
                    raise SecurityError(f"Archive member escapes extraction dir: {member.name!r}")
                target.parent.mkdir(parents=True, exist_ok=True)
                src_fh = tf.extractfile(member)
                if src_fh is None:
                    continue
                with src_fh, open(target, "wb") as dst_fh:
                    shutil.copyfileobj(src_fh, dst_fh)
    except SecurityError:
        raise
    except (tarfile.TarError, EOFError, OSError) as exc:
        raise ValueError(f"Invalid or corrupted tar.gz archive: {archive_path}") from exc


def _safe_extract_7z(archive_path: Path, extract_root: Path) -> None:
    try:
        with py7zr.SevenZipFile(archive_path, mode="r") as szf:
            seen_keys: set[str] = set()
            for info in szf.list():
                if getattr(info, "is_symlink", False):
                    raise SecurityError(f"Symlink blocked in 7z archive: {info.filename!r}")
                is_file = getattr(info, "is_file", False)
                is_dir = getattr(info, "is_directory", False)
                if not (is_file or is_dir):
                    raise SecurityError(
                        f"Unsafe special entry blocked in 7z archive: {info.filename!r}"
                    )
                rel = _validate_member_path(info.filename)
                if is_file and rel is not None:
                    _check_ntfs_collision(seen_keys, rel)
            szf.extractall(path=extract_root)
    except SecurityError:
        raise
    except (py7zr.exceptions.Bad7zFile, lzma.LZMAError, EOFError) as exc:
        raise ValueError(f"Invalid or corrupted 7z archive: {archive_path}") from exc


def _find_rar_extractor() -> tuple[str, Path] | None:
    candidates_7z = [
        shutil.which("7z"),
        r"C:\Program Files\7-Zip\7z.exe",
        r"C:\Program Files (x86)\7-Zip\7z.exe",
        str(Path.home() / "scoop" / "shims" / "7z.exe"),
    ]
    for cand in candidates_7z:
        if cand and Path(cand).is_file():
            return ("7z", Path(cand))

    candidates_unrar = [
        shutil.which("unrar"),
        str(Path.home() / "scoop" / "shims" / "unrar.exe"),
    ]
    for cand in candidates_unrar:
        if cand and Path(cand).is_file():
            return ("unrar", Path(cand))

    return None


def _parse_7z_slt(output: str) -> None:
    blocks = re.split(r"\r?\n\r?\n", output)
    seen_keys: set[str] = set()
    for block in blocks:
        fields: dict[str, str] = {}
        for line in block.splitlines():
            if " = " in line:
                key, value = line.split(" = ", 1)
                fields[key.strip()] = value.strip()
        path_val = fields.get("Path")
        if not path_val or "Size" not in fields:
            continue
        rel = _validate_member_path(path_val)
        mode = fields.get("Mode", "")
        attrs = fields.get("Attributes", "")
        symlink_target = fields.get("Symbolic Link", "")
        if symlink_target or mode.startswith("l") or "L" in attrs:
            raise SecurityError(f"Symlink blocked in RAR archive: {path_val!r}")
        is_dir = fields.get("Folder") == "+" or "D" in attrs or mode.startswith("d")
        if not is_dir and rel is not None:
            _check_ntfs_collision(seen_keys, rel)


def _safe_extract_rar(archive_path: Path, extract_root: Path) -> None:
    tool = _find_rar_extractor()
    if tool is None:
        raise RuntimeError("Cannot extract .rar archive: neither 7z nor unrar is installed.")
    kind, exe = tool

    if kind == "7z":
        list_res = subprocess.run(
            [str(exe), "l", "-slt", "--", str(archive_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if list_res.returncode != 0:
            raise ValueError(f"Failed to inspect RAR archive: {list_res.stderr.strip()}")
        _parse_7z_slt(list_res.stdout)

        ext_res = subprocess.run(
            [str(exe), "x", "-y", f"-o{extract_root}", "--", str(archive_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if ext_res.returncode != 0:
            raise ValueError(f"Failed to extract RAR archive: {ext_res.stderr.strip()}")
    else:
        list_res = subprocess.run(
            [str(exe), "lt", "--", str(archive_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if list_res.returncode != 0:
            raise ValueError(f"Failed to inspect RAR archive: {list_res.stderr.strip()}")
        seen_keys: set[str] = set()
        current_rel: PurePosixPath | None = None
        current_is_dir = False
        for line in list_res.stdout.splitlines():
            stripped = line.strip()
            if not stripped:
                if current_rel is not None and not current_is_dir:
                    _check_ntfs_collision(seen_keys, current_rel)
                current_rel = None
                current_is_dir = False
                continue
            if stripped.startswith("Name:"):
                if current_rel is not None and not current_is_dir:
                    _check_ntfs_collision(seen_keys, current_rel)
                current_rel = _validate_member_path(stripped.split(":", 1)[1].strip())
                current_is_dir = False
            elif stripped.startswith("Type:"):
                type_val = stripped.split(":", 1)[1].strip().lower()
                if "symlink" in type_val:
                    raise SecurityError("Symlink blocked in RAR archive")
                if "directory" in type_val:
                    current_is_dir = True
        if current_rel is not None and not current_is_dir:
            _check_ntfs_collision(seen_keys, current_rel)

        ext_res = subprocess.run(
            [str(exe), "x", "-y", "--", str(archive_path), str(extract_root) + os.sep],
            capture_output=True,
            text=True,
            check=False,
        )
        if ext_res.returncode != 0:
            raise ValueError(f"Failed to extract RAR archive: {ext_res.stderr.strip()}")


def _verify_no_symlinks_on_disk(extract_root: Path) -> list[tuple[PurePosixPath, Path]]:
    extract_resolved = extract_root.resolve()
    collected: list[tuple[PurePosixPath, Path]] = []

    for root, dirs, files in os.walk(extract_root, followlinks=False):
        root_path = Path(root)
        if root_path.is_symlink():
            raise SecurityError(f"Extracted directory is a symlink: {root_path}")
        for d in dirs:
            d_path = root_path / d
            if d_path.is_symlink():
                raise SecurityError(f"Extracted symlink blocked: {d_path}")
        for f in files:
            f_path = root_path / f
            if f_path.is_symlink():
                raise SecurityError(f"Extracted symlink blocked: {f_path}")
            if not f_path.resolve().is_relative_to(extract_resolved):
                raise SecurityError(f"Extracted file escapes root: {f_path}")
            rel = PurePosixPath(f_path.relative_to(extract_root).as_posix())
            if rel.parts and rel.parts[0].lower() == "__macosx":
                continue
            if rel.name.lower() in {".ds_store", "thumbs.db"}:
                continue
            collected.append((rel, f_path))

    return collected


def _strip_wrapper_dirs(items: list[tuple[PurePosixPath, Path]]) -> list[tuple[PurePosixPath, Path]]:
    current = items
    while current:
        if not all(len(rel.parts) >= 2 for rel, _ in current):
            break
        top_dirs = {rel.parts[0].lower() for rel, _ in current}
        if len(top_dirs) != 1:
            break
        only_top = next(iter(top_dirs))
        if only_top in _KNOWN_DP_ROOTS:
            break
        current = [(PurePosixPath(*rel.parts[1:]), src) for rel, src in current]
    return current


def _normalize_dp_paths(items: list[tuple[PurePosixPath, Path]]) -> list[tuple[PurePosixPath, Path]]:
    stripped = _strip_wrapper_dirs(items)
    loose_asi_stems = {
        rel.stem.lower()
        for rel, _ in stripped
        if len(rel.parts) == 1 and rel.suffix.lower() == ".asi"
    }

    normalized: list[tuple[PurePosixPath, Path]] = []
    seen_casefold: set[str] = set()

    for rel, src in sorted(stripped, key=lambda pair: pair[0].as_posix().lower()):
        top = rel.parts[0].lower()
        if top in _CANONICAL_DP_DIRS:
            dest_rel = PurePosixPath(_CANONICAL_DP_DIRS[top], *rel.parts[1:])
        elif len(rel.parts) >= 3 and top == "dpfix" and rel.parts[1].lower() == "tex_override":
            dest_rel = PurePosixPath("ZachFix", "textures", "override", *rel.parts[2:])
        elif _HEX8_TEX_RE.fullmatch(rel.name):
            dest_rel = PurePosixPath("ZachFix", "textures", "override", rel.name)
        elif len(rel.parts) == 1 and rel.suffix.lower() == ".asi":
            dest_rel = PurePosixPath("scripts", rel.name)
        elif len(rel.parts) == 1 and rel.name.lower() == "zachfix.ini":
            dest_rel = PurePosixPath("ZachFix.ini")
        elif len(rel.parts) == 1 and rel.suffix.lower() == ".ini" and rel.stem.lower() in loose_asi_stems:
            dest_rel = PurePosixPath("scripts", rel.name)
        else:
            dest_rel = rel

        key = dest_rel.as_posix().casefold()
        if key in seen_casefold:
            raise ValueError(f"Case-insensitive path collision after normalization: {dest_rel.as_posix()}")
        seen_casefold.add(key)
        normalized.append((dest_rel, src))

    return normalized


def _derive_mod_name(archive_path: Path, mod_name: str | None) -> str:
    if mod_name and mod_name.strip():
        return mod_name.strip()
    lower = archive_path.name.lower()
    if lower.endswith(".tar.gz"):
        return archive_path.name[:-7]
    return archive_path.stem


def import_archive(
    archive_path: Path,
    mod_id: str,
    paths: AppPaths,
    mod_name: str | None = None,
    overwrite_defaults: bool = False,
) -> ImportResult:
    archive_path = Path(archive_path)
    if not archive_path.is_file():
        raise FileNotFoundError(f"Archive not found: {archive_path}")

    paths.ensure_dirs()
    _validate_mod_id(mod_id, paths)

    lower_name = archive_path.name.lower()
    with tempfile.TemporaryDirectory(dir=paths.mods_dir, prefix=f".extract_{mod_id}_") as tmp_extract_str:
        extract_root = Path(tmp_extract_str)
        if lower_name.endswith(".zip"):
            _safe_extract_zip(archive_path, extract_root)
        elif lower_name.endswith(".tar.gz") or lower_name.endswith(".tgz"):
            _safe_extract_tar_gz(archive_path, extract_root)
        elif lower_name.endswith(".7z"):
            _safe_extract_7z(archive_path, extract_root)
        elif lower_name.endswith(".rar"):
            _safe_extract_rar(archive_path, extract_root)
        else:
            raise ValueError(f"Unsupported archive format: {archive_path.name}")

        raw_files = _verify_no_symlinks_on_disk(extract_root)
        if not raw_files:
            raise ValueError(f"Archive contains no importable files: {archive_path.name}")

        normalized = _normalize_dp_paths(raw_files)

        stage_tmp = Path(tempfile.mkdtemp(dir=paths.mods_dir, prefix=f".stage_{mod_id}_"))
        try:
            deployed_rel_list: list[str] = []
            ini_rel_list: list[str] = []

            for dest_rel, src_file in normalized:
                stage_dest = stage_tmp / Path(*dest_rel.parts)
                stage_dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_file, stage_dest)

                rel_str = dest_rel.as_posix()
                deployed_rel_list.append(rel_str)
                if dest_rel.suffix.lower() == ".ini":
                    ini_rel_list.append(rel_str)

            final_staging = paths.mods_dir / mod_id
            if final_staging.exists():
                shutil.rmtree(final_staging)
            os.replace(stage_tmp, final_staging)
        except BaseException:
            shutil.rmtree(stage_tmp, ignore_errors=True)
            raise

    mod_defaults_dir = paths.defaults_dir / mod_id
    for rel_str in ini_rel_list:
        src_ini = final_staging / Path(*PurePosixPath(rel_str).parts)
        default_ini = mod_defaults_dir / Path(*PurePosixPath(rel_str).parts)
        if overwrite_defaults or not default_ini.exists():
            _atomic_copy_file(src_ini, default_ini)

    return ImportResult(
        mod_id=mod_id,
        name=_derive_mod_name(archive_path, mod_name),
        staging_dir=final_staging,
        files=sorted(deployed_rel_list),
        ini_files=sorted(ini_rel_list),
    )
