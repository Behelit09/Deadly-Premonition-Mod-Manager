"""Built-in PE32 4GB Large-Address-Aware (LAA) patcher and PE checksum calculator."""

from __future__ import annotations

import os
import struct
import tempfile
from dataclasses import dataclass
from pathlib import Path

IMAGE_FILE_LARGE_ADDRESS_AWARE = 0x0020
PE32_OPTIONAL_MAGIC = 0x010B
MIN_PE_OPTIONAL_HEADER_SIZE = 0x60


@dataclass(frozen=True, slots=True)
class PatchResult:
    exe_path: Path
    backup_path: Path
    patched: bool
    already_patched: bool
    checksum: int
    pe_offset: int

    @property
    def success(self) -> bool:
        return True

    @property
    def ok(self) -> bool:
        return True


def _parse_pe32(data: bytes | bytearray) -> int:
    if len(data) < 0x40:
        raise ValueError("File is too small to contain a valid DOS header")
    if data[0:2] != b"MZ":
        raise ValueError("Missing MZ DOS signature")

    pe_off = struct.unpack_from("<I", data, 0x3C)[0]
    if pe_off < 0x40 or pe_off + 92 > len(data):
        raise ValueError(f"Invalid or out-of-bounds PE header offset: {pe_off:#x}")
    if data[pe_off : pe_off + 4] != b"PE\x00\x00":
        raise ValueError("Missing PE\\x00\\x00 signature")

    opt_size = struct.unpack_from("<H", data, pe_off + 20)[0]
    if opt_size < MIN_PE_OPTIONAL_HEADER_SIZE or pe_off + 24 + opt_size > len(data):
        raise ValueError(f"Invalid or truncated PE optional header size: {opt_size}")

    magic = struct.unpack_from("<H", data, pe_off + 24)[0]
    if magic != PE32_OPTIONAL_MAGIC:
        raise ValueError(
            f"Unsupported PE optional header magic {magic:#06x}; expected 32-bit PE32 (0x010B)"
        )
    return pe_off


def compute_pe_checksum(data: bytearray | bytes, pe_off: int) -> int:
    """Compute standard 16-bit carry-folded PE header checksum skipping CheckSum at pe_off+88."""
    length = len(data)
    chk_off = pe_off + 88
    checksum = 0

    even_len = length & ~1
    for i in range(0, even_len, 2):
        if i == chk_off or i == chk_off + 2:
            continue
        word = data[i] | (data[i + 1] << 8)
        checksum += word
        checksum = (checksum & 0xFFFF) + (checksum >> 16)

    if length & 1:
        checksum += data[-1]
        checksum = (checksum & 0xFFFF) + (checksum >> 16)

    checksum = (checksum & 0xFFFF) + (checksum >> 16)
    return (checksum + length) & 0xFFFFFFFF


def _atomic_write_bytes(dst: Path, payload: bytes | bytearray) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=dst.parent,
            prefix=".tmp_pe_",
            delete=False,
        ) as fh:
            tmp_path = fh.name
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, dst)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def is_laa_patched(exe_path: Path) -> bool:
    """Return True if *exe_path* is a valid PE32 binary with IMAGE_FILE_LARGE_ADDRESS_AWARE set."""
    exe = Path(exe_path)
    if not exe.is_file():
        raise FileNotFoundError(f"Executable not found: {exe}")
    data = exe.read_bytes()
    pe_off = _parse_pe32(data)
    chars = struct.unpack_from("<H", data, pe_off + 22)[0]
    return bool(chars & IMAGE_FILE_LARGE_ADDRESS_AWARE)


def apply_4gb_patch(exe_path: Path) -> PatchResult:
    """Create DP.exe.Backup if absent, set LAA flag (0x0020), and update PE CheckSum."""
    exe = Path(exe_path)
    if not exe.is_file():
        raise FileNotFoundError(f"Executable not found: {exe}")

    raw = exe.read_bytes()
    pe_off = _parse_pe32(raw)

    backup_path = exe.with_name(f"{exe.name}.Backup")
    if not backup_path.exists():
        _atomic_write_bytes(backup_path, raw)

    buf = bytearray(raw)
    orig_chars = struct.unpack_from("<H", buf, pe_off + 22)[0]
    already_patched = bool(orig_chars & IMAGE_FILE_LARGE_ADDRESS_AWARE)

    struct.pack_into("<H", buf, pe_off + 22, orig_chars | IMAGE_FILE_LARGE_ADDRESS_AWARE)
    checksum = compute_pe_checksum(buf, pe_off)
    struct.pack_into("<I", buf, pe_off + 88, checksum)

    if buf != raw:
        _atomic_write_bytes(exe, buf)

    return PatchResult(
        exe_path=exe,
        backup_path=backup_path,
        patched=True,
        already_patched=already_patched,
        checksum=checksum,
        pe_offset=pe_off,
    )


def revert_4gb_patch(exe_path: Path) -> PatchResult:
    """Restore *exe_path* atomically from its *.Backup file."""
    exe = Path(exe_path)
    if not exe.is_file():
        raise FileNotFoundError(f"Executable not found: {exe}")

    backup_path = exe.with_name(f"{exe.name}.Backup")
    if not backup_path.is_file():
        raise FileNotFoundError(f"Backup executable not found: {backup_path}")

    backup_bytes = backup_path.read_bytes()
    pe_off = _parse_pe32(backup_bytes)
    checksum = struct.unpack_from("<I", backup_bytes, pe_off + 88)[0]

    _atomic_write_bytes(exe, backup_bytes)

    return PatchResult(
        exe_path=exe,
        backup_path=backup_path,
        patched=False,
        already_patched=False,
        checksum=checksum,
        pe_offset=pe_off,
    )
