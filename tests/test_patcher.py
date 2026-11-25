"""Unit tests for dpmm.core.game_detect and dpmm.core.pe_patcher."""

from __future__ import annotations

import struct
from pathlib import Path

import pytest

from dpmm.core import game_detect
from dpmm.core.game_detect import detect_game_dir, validate_game_dir
from dpmm.core.pe_patcher import (
    apply_4gb_patch,
    compute_pe_checksum,
    is_laa_patched,
    revert_4gb_patch,
)


class _FakeWinreg:
    HKEY_CURRENT_USER = 0x80000001
    HKEY_LOCAL_MACHINE = 0x80000002
    KEY_READ = 0x20019
    REG_SZ = 1

    def __init__(self, data: dict[tuple[int, str], dict[str, str]]) -> None:
        self._data = {(hive, subkey.casefold()): vals for (hive, subkey), vals in data.items()}

    def OpenKey(self, hive: int, subkey: str, reserved: int = 0, access: int = 0) -> tuple[int, str]:
        key = (hive, subkey.casefold())
        prefix = key[1] + "\\"
        if key in self._data or any(h == hive and sk.startswith(prefix) for h, sk in self._data):
            return key
        raise FileNotFoundError(subkey)

    def QueryValueEx(self, key: tuple[int, str], name: str) -> tuple[str, int]:
        vals = self._data.get(key)
        if vals is None or name not in vals:
            raise FileNotFoundError(name)
        return vals[name], self.REG_SZ

    def EnumKey(self, key: tuple[int, str], index: int) -> str:
        hive, base = key
        prefix = base + "\\"
        children = sorted(
            {
                sk[len(prefix) :].split("\\", 1)[0]
                for (h, sk) in self._data
                if h == hive and sk.startswith(prefix) and sk != base
            }
        )
        if index >= len(children):
            raise OSError("No more data is available")
        return children[index]

    def CloseKey(self, key: tuple[int, str]) -> None:
        return None


def _build_pe_bytes(
    *,
    pe_off: int = 0x80,
    magic: int = 0x010B,
    characteristics: int = 0x0103,
    opt_size: int = 0xE0,
    extra_tail: bytes = b"",
) -> bytearray:
    total = pe_off + 24 + opt_size
    buf = bytearray(total)
    buf[0:2] = b"MZ"
    struct.pack_into("<I", buf, 0x3C, pe_off)
    buf[pe_off : pe_off + 4] = b"PE\x00\x00"
    struct.pack_into("<H", buf, pe_off + 4, 0x014C)
    struct.pack_into("<H", buf, pe_off + 20, opt_size)
    struct.pack_into("<H", buf, pe_off + 22, characteristics)
    struct.pack_into("<H", buf, pe_off + 24, magic)
    buf.extend(extra_tail)
    return buf


def _reference_checksum(data: bytes, pe_off: int) -> int:
    c = 0
    for i in range(0, len(data), 2):
        if i in (pe_off + 88, pe_off + 90):
            continue
        word = data[i] | ((data[i + 1] if i + 1 < len(data) else 0) << 8)
        c = (c + word) & 0xFFFFFFFF
        c = (c & 0xFFFF) + (c >> 16)
    c = (c & 0xFFFF) + (c >> 16)
    return (c + len(data)) & 0xFFFFFFFF


@pytest.fixture
def isolated_detect(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    safe_empty = tmp_path / "empty_scan"
    safe_empty.mkdir(exist_ok=True)
    monkeypatch.setattr(game_detect, "DEFAULT_STEAM_ROOTS", (safe_empty,))
    monkeypatch.setattr(game_detect, "DEFAULT_GAME_CANDIDATES", (safe_empty,))
    monkeypatch.setattr(game_detect, "winreg", _FakeWinreg({}))


# --- game_detect tests ---


def test_validate_game_dir_cases(tmp_path: Path) -> None:
    valid = tmp_path / "valid"
    valid.mkdir()
    (valid / "DP.exe").write_bytes(b"MZ")
    assert validate_game_dir(valid) is True
    assert validate_game_dir(str(valid)) is True

    missing = tmp_path / "missing"
    assert validate_game_dir(missing) is False
    assert validate_game_dir("") is False

    dir_exe = tmp_path / "dir_exe"
    (dir_exe / "DP.exe").mkdir(parents=True)
    assert validate_game_dir(dir_exe) is False


def test_validate_game_dir_rejects_empty_path_even_if_cwd_has_dp_exe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    valid = tmp_path / "cwd_game"
    valid.mkdir()
    (valid / "DP.exe").write_bytes(b"MZ")
    monkeypatch.chdir(valid)

    assert validate_game_dir("") is False
    assert validate_game_dir("   ") is False
    assert validate_game_dir(Path("")) is False


def test_detect_game_dir_legacy_vdf_with_preceding_numeric_fields_and_apps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, isolated_detect: None
) -> None:
    steam_root = tmp_path / "Steam"
    (steam_root / "steamapps").mkdir(parents=True)
    lib_legacy = tmp_path / "LegacyLib"
    dp_dir = lib_legacy / "steamapps" / "common" / "Deadly Premonition The Director's Cut"
    dp_dir.mkdir(parents=True)
    (dp_dir / "DP.exe").write_bytes(b"MZ")

    escaped_lib = str(lib_legacy).replace("\\", "\\\\")
    vdf_path = steam_root / "steamapps" / "libraryfolders.vdf"
    vdf_path.write_text(
        '"LibraryFolders"\n'
        "{\n"
        '\t"TimeNextStatsReport"\t\t"1700000000"\n'
        '\t"ContentStatsID"\t\t"123456789"\n'
        f'\t"1"\t\t"{escaped_lib}"\n'
        '\t"apps"\n'
        "\t{\n"
        '\t\t"247660"\t\t"987654321"\n'
        "\t}\n"
        "}\n",
        encoding="utf-8",
    )

    parsed = game_detect._parse_library_folders_vdf(vdf_path)
    assert parsed == [lib_legacy]

    fake_reg = _FakeWinreg(
        {
            (_FakeWinreg.HKEY_CURRENT_USER, r"Software\Valve\Steam"): {
                "SteamPath": str(steam_root)
            }
        }
    )
    monkeypatch.setattr(game_detect, "winreg", fake_reg)

    found = detect_game_dir()
    assert found is not None
    assert found.resolve() == dp_dir.resolve()


def test_detect_game_dir_steam_modern_and_legacy_vdf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, isolated_detect: None
) -> None:
    steam_root = tmp_path / "Steam"
    (steam_root / "steamapps").mkdir(parents=True)
    lib_legacy = tmp_path / "LegacyLib"
    dp_dir = lib_legacy / "steamapps" / "common" / "Deadly Premonition The Director's Cut"
    dp_dir.mkdir(parents=True)
    (dp_dir / "DP.exe").write_bytes(b"MZ")

    escaped_lib = str(lib_legacy).replace("\\", "\\\\")
    (steam_root / "steamapps" / "libraryfolders.vdf").write_text(
        f'"LibraryFolders"\n{{\n  "1"\t"{escaped_lib}"\n}}\n',
        encoding="utf-8-sig",
    )

    fake_reg = _FakeWinreg(
        {
            (_FakeWinreg.HKEY_CURRENT_USER, r"Software\Valve\Steam"): {
                "SteamPath": str(steam_root)
            }
        }
    )
    monkeypatch.setattr(game_detect, "winreg", fake_reg)

    found = detect_game_dir()
    assert found is not None
    assert found.resolve() == dp_dir.resolve()


def test_detect_game_dir_gog_registry_fallback_and_corrupt_vdf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, isolated_detect: None
) -> None:
    steam_root = tmp_path / "BadSteam"
    (steam_root / "steamapps").mkdir(parents=True)
    (steam_root / "steamapps" / "libraryfolders.vdf").write_bytes(b"\x00\xffcorrupt{{")

    gog_dir = tmp_path / "GOG" / "DP"
    gog_dir.mkdir(parents=True)
    (gog_dir / "DP.exe").write_bytes(b"MZ")

    fake_reg = _FakeWinreg(
        {
            (_FakeWinreg.HKEY_CURRENT_USER, r"Software\Valve\Steam"): {
                "SteamPath": str(steam_root)
            },
            (_FakeWinreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\GOG.com\Games\999999"): {
                "gameName": "Deadly Premonition: The Director's Cut",
                "exe": str(gog_dir / "DP.exe"),
            },
        }
    )
    monkeypatch.setattr(game_detect, "winreg", fake_reg)

    found = detect_game_dir()
    assert found is not None
    assert found.resolve() == gog_dir.resolve()


def test_detect_game_dir_returns_none_when_nothing_valid(isolated_detect: None) -> None:
    assert detect_game_dir() is None


# --- pe_patcher tests ---


def test_compute_pe_checksum_odd_tail_and_pe_offsets() -> None:
    for pe_off, tail in ((0x80, b""), (0x100, b"\x01\x02\x03"), (0x90, b"\xFF")):
        pe = _build_pe_bytes(pe_off=pe_off, extra_tail=tail)
        assert compute_pe_checksum(pe, pe_off) == _reference_checksum(bytes(pe), pe_off)


def test_apply_and_revert_4gb_patch_preserves_backup_and_roundtrips(tmp_path: Path) -> None:
    exe = tmp_path / "DP.exe"
    raw = _build_pe_bytes(pe_off=0x100, characteristics=0x0103, extra_tail=b"\x11\x22\x33")
    struct.pack_into("<I", raw, 0x100 + 88, compute_pe_checksum(raw, 0x100))
    orig_bytes = bytes(raw)
    exe.write_bytes(orig_bytes)

    assert is_laa_patched(exe) is False

    res1 = apply_4gb_patch(exe)
    assert res1.success is True
    assert res1.patched is True
    assert res1.already_patched is False
    assert is_laa_patched(exe) is True
    assert res1.backup_path.read_bytes() == orig_bytes

    patched_bytes = exe.read_bytes()
    assert struct.unpack_from("<H", patched_bytes, 0x100 + 22)[0] == 0x0123
    assert struct.unpack_from("<I", patched_bytes, 0x100 + 88)[0] == _reference_checksum(
        patched_bytes, 0x100
    )

    # Idempotent second apply preserves DP.exe.Backup
    res2 = apply_4gb_patch(exe)
    assert res2.already_patched is True
    assert res2.backup_path.read_bytes() == orig_bytes

    rev = revert_4gb_patch(exe)
    assert rev.success is True
    assert rev.patched is False
    assert is_laa_patched(exe) is False
    assert exe.read_bytes() == orig_bytes
    assert res1.backup_path.is_file()


def test_pe_patcher_rejects_invalid_and_pe32_plus_without_creating_backup(tmp_path: Path) -> None:
    pe64 = tmp_path / "DP64.exe"
    pe64_bytes = bytes(_build_pe_bytes(magic=0x020B))
    pe64.write_bytes(pe64_bytes)
    with pytest.raises(ValueError, match="0x010B"):
        apply_4gb_patch(pe64)
    assert pe64.read_bytes() == pe64_bytes
    assert not pe64.with_name("DP64.exe.Backup").exists()

    non_mz = tmp_path / "bad.exe"
    non_mz.write_bytes(b"NOPE" * 64)
    with pytest.raises(ValueError):
        is_laa_patched(non_mz)
    with pytest.raises(ValueError):
        apply_4gb_patch(non_mz)
    assert not non_mz.with_name("bad.exe.Backup").exists()

    with pytest.raises(FileNotFoundError):
        apply_4gb_patch(tmp_path / "missing.exe")


def test_revert_without_backup_raises_without_modifying_exe(tmp_path: Path) -> None:
    exe = tmp_path / "DP.exe"
    data = bytes(_build_pe_bytes(characteristics=0x0123))
    exe.write_bytes(data)

    with pytest.raises(FileNotFoundError):
        revert_4gb_patch(exe)
    assert exe.read_bytes() == data
