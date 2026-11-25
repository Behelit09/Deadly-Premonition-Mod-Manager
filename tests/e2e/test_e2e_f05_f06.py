"""Opaque-box E2E tests for F05 (Game Folder Auto-Detect) and F06 (Built-in 4GB LAA Patcher)."""

from __future__ import annotations

import hashlib
import struct
import winreg
from pathlib import Path

import pytest


def _write_winreg_sz(root: int, subkey: str, name: str, value: str) -> None:
    key = winreg.CreateKeyEx(root, subkey, 0, winreg.KEY_SET_VALUE)
    try:
        winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
    finally:
        winreg.CloseKey(key)


def _patch_failed(result: object) -> bool:
    for attr in ("success", "ok", "patched", "reverted"):
        if hasattr(result, attr):
            return not bool(getattr(result, attr))
    return False


# =============================================================================
# F05 — Game Folder Auto-Detect (dpmm.core.game_detect)
# =============================================================================


@pytest.mark.tier1
def test_f05_t1_validate_game_dir_true_when_dp_exe_file_present(
    fake_game_dir: Path,
) -> None:
    from dpmm.core.game_detect import validate_game_dir

    assert validate_game_dir(fake_game_dir) is True


@pytest.mark.tier1
def test_f05_t1_validate_game_dir_false_when_dp_exe_missing(tmp_path: Path) -> None:
    from dpmm.core.game_detect import validate_game_dir

    empty_game = tmp_path / "empty_game"
    empty_game.mkdir()

    assert validate_game_dir(empty_game) is False


@pytest.mark.tier1
def test_f05_t1_detect_game_dir_via_extra_candidates(
    tmp_path: Path,
    fake_game_dir: Path,
    isolate_winreg,
    patch_default_game_scan,
) -> None:
    from dpmm.core.game_detect import detect_game_dir

    missing = tmp_path / "nope"
    missing.mkdir()

    found = detect_game_dir(extra_candidates=[missing, fake_game_dir])

    assert found is not None
    assert found.resolve() == fake_game_dir.resolve()


@pytest.mark.tier1
def test_f05_t1_detect_game_dir_via_mocked_steam_registry_and_libraryfolders_vdf(
    tmp_path: Path,
    pe_helpers,
    isolate_winreg,
    patch_default_game_scan,
) -> None:
    from dpmm.core.game_detect import detect_game_dir

    steam_root = tmp_path / "Steam"
    (steam_root / "steamapps").mkdir(parents=True)

    lib2 = tmp_path / "SteamLib2"
    dp_game = lib2 / "steamapps" / "common" / "Deadly Premonition The Director's Cut"
    dp_game.mkdir(parents=True)
    (dp_game / "DP.exe").write_bytes(pe_helpers.build_minimal_pe32(laa=False))

    vdf_content = (
        '"libraryfolders"\n'
        "{\n"
        '    "0"\n'
        "    {\n"
        f'        "path"\t\t"{str(steam_root).replace(chr(92), chr(92) * 2)}"\n'
        "    }\n"
        '    "1"\n'
        "    {\n"
        f'        "path"\t\t"{str(lib2).replace(chr(92), chr(92) * 2)}"\n'
        "    }\n"
        "}\n"
    )
    (steam_root / "steamapps" / "libraryfolders.vdf").write_text(
        vdf_content, encoding="utf-8"
    )

    _write_winreg_sz(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath", str(steam_root))
    _write_winreg_sz(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "InstallPath", str(steam_root))
    _write_winreg_sz(
        winreg.HKEY_LOCAL_MACHINE,
        r"SOFTWARE\WOW6432Node\Valve\Steam",
        "InstallPath",
        str(steam_root),
    )

    found = detect_game_dir(extra_candidates=[])

    assert found is not None
    assert found.resolve() == dp_game.resolve()


@pytest.mark.tier1
def test_f05_t1_detect_game_dir_via_mocked_gog_registry(
    tmp_path: Path,
    pe_helpers,
    isolate_winreg,
    patch_default_game_scan,
) -> None:
    from dpmm.core.game_detect import detect_game_dir

    gog_game = tmp_path / "GOG Games" / "Deadly Premonition"
    gog_game.mkdir(parents=True)
    (gog_game / "DP.exe").write_bytes(pe_helpers.build_minimal_pe32(laa=False))

    for subkey in (
        r"SOFTWARE\WOW6432Node\GOG.com\Games\1207659227",
        r"SOFTWARE\GOG.com\Games\1207659227",
    ):
        _write_winreg_sz(winreg.HKEY_LOCAL_MACHINE, subkey, "path", str(gog_game))
        _write_winreg_sz(
            winreg.HKEY_LOCAL_MACHINE,
            subkey,
            "gameName",
            "Deadly Premonition: The Director's Cut",
        )
        _write_winreg_sz(winreg.HKEY_LOCAL_MACHINE, subkey, "exe", str(gog_game / "DP.exe"))

    found = detect_game_dir(extra_candidates=[])

    assert found is not None
    assert found.resolve() == gog_game.resolve()


@pytest.mark.tier2
def test_f05_t2_validate_game_dir_false_if_dp_exe_is_a_directory(tmp_path: Path) -> None:
    from dpmm.core.game_detect import validate_game_dir

    bad_game = tmp_path / "bad_game"
    (bad_game / "DP.exe").mkdir(parents=True)

    assert validate_game_dir(bad_game) is False


@pytest.mark.tier2
def test_f05_t2_validate_game_dir_false_on_nonexistent_path(tmp_path: Path) -> None:
    from dpmm.core.game_detect import validate_game_dir

    assert validate_game_dir(tmp_path / "does_not_exist") is False


@pytest.mark.tier2
def test_f05_t2_detect_game_dir_returns_none_when_no_valid_install_exists(
    tmp_path: Path,
    isolate_winreg,
    patch_default_game_scan,
) -> None:
    from dpmm.core.game_detect import detect_game_dir

    empty_cand = tmp_path / "nope"
    empty_cand.mkdir()

    assert detect_game_dir(extra_candidates=[empty_cand]) is None


@pytest.mark.tier2
def test_f05_t2_detect_game_dir_handles_corrupt_libraryfolders_vdf_gracefully(
    tmp_path: Path,
    fake_game_dir: Path,
    isolate_winreg,
    patch_default_game_scan,
) -> None:
    from dpmm.core.game_detect import detect_game_dir

    steam_root = tmp_path / "SteamCorrupt"
    (steam_root / "steamapps").mkdir(parents=True)
    (steam_root / "steamapps" / "libraryfolders.vdf").write_text(
        '"libraryfolders" {{{{ \x00\x01 unclosed', encoding="utf-8"
    )
    _write_winreg_sz(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath", str(steam_root))

    found = detect_game_dir(extra_candidates=[fake_game_dir])

    assert found is not None
    assert found.resolve() == fake_game_dir.resolve()


@pytest.mark.tier2
def test_f05_t2_detect_game_dir_precedence_and_r5_isolation(
    tmp_path: Path,
    pe_helpers,
    isolate_winreg,
    patch_default_game_scan,
) -> None:
    from dpmm.core.game_detect import detect_game_dir, validate_game_dir

    cand1 = tmp_path / "cand1"
    cand1.mkdir()
    (cand1 / "DP.exe").write_bytes(pe_helpers.build_minimal_pe32(laa=False))

    steam_root = tmp_path / "Steam2"
    cand2 = steam_root / "steamapps" / "common" / "Deadly Premonition The Director's Cut"
    cand2.mkdir(parents=True)
    (cand2 / "DP.exe").write_bytes(pe_helpers.build_minimal_pe32(laa=False))
    _write_winreg_sz(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath", str(steam_root))

    found = detect_game_dir(extra_candidates=[cand1])

    assert found is not None
    assert validate_game_dir(found) is True
    assert found.resolve().is_relative_to(tmp_path.resolve())
    assert "deadly premonition modding\\deadly premonition the director's cut" not in str(found).lower()


# =============================================================================
# F06 — Built-in 4GB LAA Patcher (dpmm.core.pe_patcher)
# =============================================================================


@pytest.mark.tier1
def test_f06_t1_is_laa_patched_false_then_true(fake_game_dir: Path) -> None:
    from dpmm.core.pe_patcher import apply_4gb_patch, is_laa_patched

    exe = fake_game_dir / "DP.exe"

    assert is_laa_patched(exe) is False
    apply_4gb_patch(exe)
    assert is_laa_patched(exe) is True


@pytest.mark.tier1
def test_f06_t1_apply_patch_creates_backup_sets_0x0020_and_updates_checksum(
    fake_game_dir: Path,
    pe_helpers,
) -> None:
    from dpmm.core.pe_patcher import apply_4gb_patch, compute_pe_checksum

    exe = fake_game_dir / "DP.exe"
    pe_off = 0x80
    orig_bytes = exe.read_bytes()
    orig_char = struct.unpack_from("<H", orig_bytes, pe_off + 22)[0]
    assert (orig_char & 0x0020) == 0

    apply_4gb_patch(exe)

    backup = exe.with_name("DP.exe.Backup")
    assert backup.is_file()
    assert backup.read_bytes() == orig_bytes

    patched_bytes = exe.read_bytes()
    patched_char = struct.unpack_from("<H", patched_bytes, pe_off + 22)[0]
    patched_chk = struct.unpack_from("<I", patched_bytes, pe_off + 88)[0]

    assert patched_char == (orig_char | 0x0020)

    expected_chk = pe_helpers.checksum_oracle(patched_bytes, pe_off)
    assert patched_chk == expected_chk
    assert compute_pe_checksum(patched_bytes, pe_off) == expected_chk

    # Verify only Characteristics (pe_off+22..24) and CheckSum (pe_off+88..92) changed
    masked_orig = bytearray(orig_bytes)
    masked_patched = bytearray(patched_bytes)
    for buf in (masked_orig, masked_patched):
        buf[pe_off + 22 : pe_off + 24] = b"\x00\x00"
        buf[pe_off + 88 : pe_off + 92] = b"\x00\x00\x00\x00"
    assert masked_patched == masked_orig


@pytest.mark.tier1
def test_f06_t1_compute_pe_checksum_matches_independent_oracle(pe_helpers) -> None:
    from dpmm.core.pe_patcher import compute_pe_checksum

    v1 = bytearray(pe_helpers.build_minimal_pe32(laa=False, pe_off=0x80))
    v2 = bytearray(pe_helpers.build_minimal_pe32(laa=True, pe_off=0x100))
    # Odd-sized trailing payload to exercise 16-bit odd-byte carry handling
    v3 = bytearray(pe_helpers.build_minimal_pe32(laa=False, pe_off=0x80)) + b"\xAB\xCD\xEF"

    for data, pe_off in ((v1, 0x80), (v2, 0x100), (v3, 0x80)):
        assert compute_pe_checksum(data, pe_off) == pe_helpers.checksum_oracle(bytes(data), pe_off)


@pytest.mark.tier1
def test_f06_t1_revert_4gb_patch_restores_exact_original_binary(
    fake_game_dir: Path,
) -> None:
    from dpmm.core.pe_patcher import apply_4gb_patch, is_laa_patched, revert_4gb_patch

    exe = fake_game_dir / "DP.exe"
    orig_bytes = exe.read_bytes()
    orig_sha = hashlib.sha256(orig_bytes).hexdigest()

    apply_4gb_patch(exe)
    assert is_laa_patched(exe) is True

    revert_4gb_patch(exe)

    assert is_laa_patched(exe) is False
    restored = exe.read_bytes()
    assert restored == orig_bytes
    assert hashlib.sha256(restored).hexdigest() == orig_sha


@pytest.mark.tier1
def test_f06_t1_apply_revert_apply_roundtrip(
    fake_game_dir: Path,
    pe_helpers,
) -> None:
    from dpmm.core.pe_patcher import apply_4gb_patch, is_laa_patched, revert_4gb_patch

    exe = fake_game_dir / "DP.exe"
    orig_bytes = exe.read_bytes()

    apply_4gb_patch(exe)
    revert_4gb_patch(exe)
    apply_4gb_patch(exe)

    assert is_laa_patched(exe) is True
    assert exe.with_name("DP.exe.Backup").read_bytes() == orig_bytes
    patched_bytes = exe.read_bytes()
    chk = struct.unpack_from("<I", patched_bytes, 0x80 + 88)[0]
    assert chk == pe_helpers.checksum_oracle(patched_bytes, 0x80)


@pytest.mark.tier2
def test_f06_t2_apply_patch_idempotent_does_not_overwrite_backup(
    fake_game_dir: Path,
    pe_helpers,
) -> None:
    from dpmm.core.pe_patcher import apply_4gb_patch, is_laa_patched

    exe = fake_game_dir / "DP.exe"
    orig_bytes = exe.read_bytes()

    apply_4gb_patch(exe)
    apply_4gb_patch(exe)

    backup = exe.with_name("DP.exe.Backup")
    assert backup.read_bytes() == orig_bytes
    assert is_laa_patched(exe) is True
    patched_bytes = exe.read_bytes()
    chk = struct.unpack_from("<I", patched_bytes, 0x80 + 88)[0]
    assert chk == pe_helpers.checksum_oracle(patched_bytes, 0x80)


@pytest.mark.tier2
def test_f06_t2_rejects_non_mz_or_corrupt_file(tmp_path: Path) -> None:
    from dpmm.core.pe_patcher import apply_4gb_patch, is_laa_patched

    bad = tmp_path / "bad.exe"
    payload = b"NOT_A_PE_BINARY" * 100
    bad.write_bytes(payload)

    try:
        laa = is_laa_patched(bad)
        assert laa is False
    except ValueError:
        pass

    try:
        res = apply_4gb_patch(bad)
    except ValueError:
        pass
    else:
        assert _patch_failed(res)

    assert bad.read_bytes() == payload
    assert not bad.with_name("bad.exe.Backup").exists()


@pytest.mark.tier2
def test_f06_t2_rejects_pe32_plus_64bit_binary(tmp_path: Path, pe_helpers) -> None:
    from dpmm.core.pe_patcher import apply_4gb_patch

    pe64 = tmp_path / "DP64.exe"
    orig = pe_helpers.build_minimal_pe32(laa=False, is_pe64=True)
    pe64.write_bytes(orig)

    try:
        res = apply_4gb_patch(pe64)
    except ValueError:
        pass
    else:
        assert _patch_failed(res)

    assert pe64.read_bytes() == orig
    assert not pe64.with_name("DP64.exe.Backup").exists()


@pytest.mark.tier2
def test_f06_t2_rejects_truncated_or_out_of_bounds_e_lfanew(tmp_path: Path) -> None:
    from dpmm.core.pe_patcher import apply_4gb_patch

    oob = tmp_path / "oob.exe"
    oob_data = bytearray(0x100)
    oob_data[0:2] = b"MZ"
    struct.pack_into("<I", oob_data, 0x3C, 0xFFFFFF00)
    oob.write_bytes(bytes(oob_data))

    trunc = tmp_path / "trunc.exe"
    trunc_data = bytearray(0x88)
    trunc_data[0:2] = b"MZ"
    struct.pack_into("<I", trunc_data, 0x3C, 0x80)
    trunc_data[0x80:0x84] = b"PE\x00\x00"
    trunc.write_bytes(bytes(trunc_data))

    for target, orig_bytes in ((oob, bytes(oob_data)), (trunc, bytes(trunc_data))):
        try:
            res = apply_4gb_patch(target)
        except ValueError:
            pass
        else:
            assert _patch_failed(res)
        assert target.read_bytes() == orig_bytes
        assert not target.with_name(f"{target.name}.Backup").exists()


@pytest.mark.tier2
def test_f06_t2_revert_without_backup_fails_cleanly_without_corrupting_exe(
    fake_game_dir: Path,
) -> None:
    from dpmm.core.pe_patcher import apply_4gb_patch, revert_4gb_patch

    exe = fake_game_dir / "DP.exe"
    apply_4gb_patch(exe)
    patched_bytes = exe.read_bytes()
    exe.with_name("DP.exe.Backup").unlink()

    try:
        res = revert_4gb_patch(exe)
    except FileNotFoundError:
        pass
    else:
        assert _patch_failed(res)

    assert exe.is_file()
    assert exe.read_bytes() == patched_bytes


@pytest.mark.tier2
def test_f06_t2_missing_dp_exe_raises_file_not_found(tmp_path: Path) -> None:
    from dpmm.core.pe_patcher import apply_4gb_patch

    missing = tmp_path / "missing_DP.exe"
    with pytest.raises(FileNotFoundError):
        apply_4gb_patch(missing)
    assert not missing.with_name("missing_DP.exe.Backup").exists()
