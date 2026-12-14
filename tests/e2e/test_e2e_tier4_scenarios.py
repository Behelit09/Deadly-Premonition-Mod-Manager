"""Opaque-box E2E Tier 4 tests: Real-world application scenarios (E2E-T4-01..E2E-T4-08)."""

from __future__ import annotations

import inspect
import os
import re
import shutil
import subprocess
import sys
import time
import winreg
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Callable

import httpx
import pytest


def _patch_httpx_client(monkeypatch: pytest.MonkeyPatch, mock_github_http: Any) -> None:
    real_client_cls = httpx.Client
    transport = getattr(mock_github_http, "transport", None) or getattr(
        mock_github_http.client, "_transport", None
    )
    assert transport is not None

    def _mocked_client(*args: Any, **kwargs: Any) -> httpx.Client:
        kwargs["transport"] = transport
        kwargs.setdefault("follow_redirects", True)
        return real_client_cls(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", _mocked_client)


def _create_main_window(paths: Any, cfg: Any, gh: Any, qtbot: Any) -> Any:
    from dpmm.config import save_config
    from dpmm.gui.main_window import MainWindow

    save_config(paths.config_file, cfg)
    sig = inspect.signature(MainWindow.__init__)
    params = sig.parameters
    kwargs: dict[str, Any] = {}
    if "paths" in params:
        kwargs["paths"] = paths
    if "cfg" in params:
        kwargs["cfg"] = cfg
    elif "config" in params:
        kwargs["config"] = cfg
    if "gh" in params:
        kwargs["gh"] = gh
    elif "gh_client" in params:
        kwargs["gh_client"] = gh
    elif "github_client" in params:
        kwargs["github_client"] = gh

    win = MainWindow(**kwargs) if kwargs else MainWindow(paths)
    qtbot.addWidget(win)
    return win


def _run_with_dialog(
    qtbot: Any,
    trigger_fn: Callable[[], Any],
    dialog_object_name: str,
    callback: Callable[[Any], None],
    timeout_ms: int = 5000,
) -> Any:
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication, QDialog, QPushButton

    state: dict[str, Any] = {"done": False, "error": None}
    deadline = time.monotonic() + (timeout_ms / 1000.0)

    def _find_dialog() -> Any:
        for w in QApplication.topLevelWidgets():
            if w.isVisible() and w.objectName() == dialog_object_name:
                return w
        active = QApplication.activeModalWidget()
        if active is not None and active.isVisible():
            if active.objectName() == dialog_object_name or isinstance(active, QDialog):
                return active
        return None

    def _poll() -> None:
        if state["done"]:
            return
        dlg = _find_dialog()
        if dlg is None:
            if time.monotonic() >= deadline:
                state["error"] = AssertionError(
                    f"Timed out waiting for dialog {dialog_object_name!r}"
                )
                state["done"] = True
                return
            QTimer.singleShot(15, _poll)
            return
        try:
            callback(dlg)
            QApplication.processEvents()
        except BaseException as exc:  # noqa: BLE001
            state["error"] = exc
        finally:
            if dlg.isVisible():
                close_btn = dlg.findChild(QPushButton, "closeBtn")
                if close_btn is not None and close_btn.isEnabled():
                    close_btn.click()
                    QApplication.processEvents()
                if dlg.isVisible():
                    dlg.close()
                    QApplication.processEvents()
            state["done"] = True

    QTimer.singleShot(0, _poll)
    result = trigger_fn()
    qtbot.waitUntil(lambda: state["done"], timeout=timeout_ms)
    if state["error"] is not None:
        raise state["error"]
    return result


def _find_list_row_widget(list_widget: Any, text_fragment: str) -> tuple[int, Any, Any]:
    from PySide6.QtWidgets import QAbstractButton, QLabel

    needle = text_fragment.lower()
    for idx in range(list_widget.count()):
        item = list_widget.item(idx)
        widget = list_widget.itemWidget(item)
        texts = [item.text().lower()]
        if widget is not None:
            for lbl in widget.findChildren(QLabel):
                texts.append(lbl.text().lower())
            for btn in widget.findChildren(QAbstractButton):
                texts.append(btn.text().lower())
        if any(needle in t for t in texts):
            return idx, item, widget
    raise AssertionError(f"Row containing {text_fragment!r} not found")


def _find_table_row(table: Any, text_fragment: str) -> int:
    needle = text_fragment.lower()
    for row in range(table.rowCount()):
        for col in range(table.columnCount()):
            cell = table.item(row, col)
            if cell is not None and needle in cell.text().lower():
                return row
    raise AssertionError(f"Table row containing {text_fragment!r} not found")


def _build_commented_zachfix_ini(schema: dict[str, Any]) -> str:
    lines = [
        "; ZachFix Default Commented INI",
        "; Preserves comments and blank lines",
        "",
    ]
    sections = schema.get("sections", schema)
    if isinstance(sections, dict):
        for sec_name, sec_body in sections.items():
            if not isinstance(sec_body, dict):
                continue
            keys_map = sec_body.get("keys", sec_body.get("options", sec_body))
            if not isinstance(keys_map, dict):
                continue
            lines.append(f"[{sec_name}]")
            for key_name, meta in keys_map.items():
                if not isinstance(meta, dict):
                    continue
                desc = meta.get("description") or meta.get("tooltip") or f"Option {key_name}"
                default_val = meta.get("default")
                if default_val is None and isinstance(meta.get("choices"), list) and meta["choices"]:
                    c0 = meta["choices"][0]
                    default_val = c0.get("value", c0) if isinstance(c0, dict) else c0
                if default_val is None:
                    default_val = "0"
                lines.append(f"; {desc}")
                lines.append(f"{key_name} = {default_val}")
            lines.append("")
    return "\n".join(lines)


@pytest.mark.tier4
def test_e2e_t4_01_zero_to_playable_first_launch(
    e2e_env: Any,
    qapp: Any,
    qtbot: Any,
    pe_helpers: Any,
    mock_github_http: Any,
    patch_default_game_scan: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E2E-T4-01: Clean first launch -> auto SetupDialog -> 4GB patch -> ASI -> ZachFix -> INI edit -> launch."""
    from PySide6.QtWidgets import (
        QComboBox,
        QFileDialog,
        QListWidget,
        QMessageBox,
        QPushButton,
        QRadioButton,
        QWidget,
    )
    from dpmm.config import load_config
    from dpmm.core.github_client import GitHubClient
    from dpmm.core.pe_patcher import is_laa_patched

    paths = e2e_env.paths
    game_dir = e2e_env.game_dir
    cfg = e2e_env.cfg
    cfg.game_dir = ""
    cfg.first_run_completed = False

    _patch_httpx_client(monkeypatch, mock_github_http)
    monkeypatch.setattr(
        QFileDialog, "getExistingDirectory", staticmethod(lambda *a, **k: str(game_dir))
    )
    monkeypatch.setattr(QMessageBox, "information", staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok))
    monkeypatch.setattr(QMessageBox, "warning", staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok))

    spawned: list[dict[str, Any]] = []

    class _DummyProc:
        pid = 1001

    monkeypatch.setattr(
        subprocess,
        "Popen",
        lambda cmd, **kw: spawned.append({"cmd": cmd, "kw": kw}) or _DummyProc(),
    )

    gh = GitHubClient(paths.cache_dir, client=mock_github_http.client)

    win_holder: dict[str, Any] = {}

    def _boot_main() -> None:
        win = _create_main_window(paths, cfg, gh, qtbot)
        win_holder["win"] = win
        win.show()

    def _complete_first_setup(dlg: Any) -> None:
        browse_btn = dlg.findChild(QPushButton, "browseGameDirBtn")
        patch_btn = dlg.findChild(QPushButton, "applyPatchBtn")
        asi_btn = dlg.findChild(QPushButton, "installAsiBtn")
        dx9_rad = dlg.findChild(QRadioButton, "apiDx9Radio")
        apply_gfx = dlg.findChild(QPushButton, "applyGraphicsBtn")
        assert all([browse_btn, patch_btn, asi_btn, dx9_rad, apply_gfx])

        browse_btn.click()
        patch_btn.click()
        asi_btn.click()
        dx9_rad.setChecked(True)
        apply_gfx.click()

    _run_with_dialog(qtbot, _boot_main, "setupDialog", _complete_first_setup)
    win = win_holder["win"]

    dp_exe = game_dir / "DP.exe"
    assert (game_dir / "DP.exe.Backup").is_file()
    assert is_laa_patched(dp_exe)
    patched = dp_exe.read_bytes()
    pe_off = int.from_bytes(patched[0x3C:0x40], "little")
    assert int.from_bytes(patched[pe_off + 88 : pe_off + 92], "little") == pe_helpers.checksum_oracle(
        patched, pe_off
    )
    assert (game_dir / "winmm.dll").is_file()
    assert (game_dir / "ZachFix" / "textures" / "override").is_dir()
    assert (game_dir / "ZachFix" / "glyphs").is_dir()
    assert load_config(paths.config_file).first_run_completed is True

    mods_list = win.findChild(QListWidget, "modsListWidget")
    assert mods_list is not None
    _, _, row_widget = _find_list_row_widget(mods_list, "ZachFix")
    buttons = row_widget.findChildren(QPushButton)
    settings_btn = next(
        (b for b in buttons if "setting" in b.text().lower() or "setting" in b.objectName().lower()),
        buttons[0],
    )

    def _edit_zachfix_ini(dlg: Any) -> None:
        container = dlg.findChild(QWidget, "settingsFormContainer")
        save_btn = dlg.findChild(QPushButton, "saveIniBtn")
        assert container and save_btn
        combos = [c for c in container.findChildren(QComboBox) if c.count() >= 2]
        if combos:
            combos[0].setCurrentIndex((combos[0].currentIndex() + 1) % combos[0].count())
        save_btn.click()

    _run_with_dialog(qtbot, settings_btn.click, "iniSettingsDialog", _edit_zachfix_ini)

    launch_btn = win.findChild(QPushButton, "launchGameBtn")
    assert launch_btn is not None
    launch_btn.click()

    assert len(spawned) == 1
    assert Path(spawned[0]["kw"]["cwd"]).resolve() == game_dir.resolve()
    assert "VK_ADD_LAYER_PATH" not in spawned[0]["kw"].get("env", {})


@pytest.mark.tier4
def test_e2e_t4_02_vulkan_dxvk_reshade_hkcu_then_revert_dx9(
    e2e_env: Any,
    qapp: Any,
    qtbot: Any,
    archive_builder: Any,
    mock_github_http: Any,
    isolate_winreg: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E2E-T4-02: Drop ReShade SFX -> enable Vulkan + ReShade + HKCU layer -> launch -> revert to DX9."""
    from PySide6.QtWidgets import QCheckBox, QMessageBox, QPushButton, QRadioButton
    from dpmm.core.github_client import GitHubClient

    paths = e2e_env.paths
    game_dir = e2e_env.game_dir
    cfg = e2e_env.cfg
    cfg.game_dir = str(game_dir)
    cfg.first_run_completed = True

    sfx_src = archive_builder.make_reshade_sfx_exe("ReShade_Setup_6.3.3.exe", include_json=True)
    sfx_dest = paths.mods_source_dir / sfx_src.name
    if sfx_src.resolve() != sfx_dest.resolve():
        shutil.copy2(sfx_src, sfx_dest)

    _patch_httpx_client(monkeypatch, mock_github_http)
    monkeypatch.setattr(QMessageBox, "information", staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok))
    monkeypatch.setattr(QMessageBox, "warning", staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok))

    launches: list[dict[str, Any]] = []

    class _DummyProc:
        pid = 2002

    monkeypatch.setattr(
        subprocess,
        "Popen",
        lambda cmd, **kw: launches.append({"cmd": cmd, "kw": kw}) or _DummyProc(),
    )

    gh = GitHubClient(paths.cache_dir, client=mock_github_http.client)
    win = _create_main_window(paths, cfg, gh, qtbot)
    win.show()

    open_setup = win.findChild(QPushButton, "openSetupBtn")
    launch_btn = win.findChild(QPushButton, "launchGameBtn")
    assert open_setup and launch_btn

    def _enable_vulkan(dlg: Any) -> None:
        detect_rs = dlg.findChild(QPushButton, "detectReshadeBtn")
        rs_chk = dlg.findChild(QCheckBox, "reshadeEnableCheck")
        vk_rad = dlg.findChild(QRadioButton, "apiVulkanRadio")
        hkcu_chk = dlg.findChild(QCheckBox, "hkcuVulkanCheck")
        apply_gfx = dlg.findChild(QPushButton, "applyGraphicsBtn")
        assert all([detect_rs, rs_chk, vk_rad, hkcu_chk, apply_gfx])

        detect_rs.click()
        rs_chk.setChecked(True)
        vk_rad.setChecked(True)
        hkcu_chk.setChecked(True)
        apply_gfx.click()

    _run_with_dialog(qtbot, open_setup.click, "setupDialog", _enable_vulkan)

    assert (game_dir / "d3d9.dll").is_file()
    assert (game_dir / "ReShade32.dll").is_file()
    assert (game_dir / "ReShade32.json").is_file()
    expected_rs_bytes = (game_dir / "ReShade32.dll").read_bytes()
    assert (game_dir / "d3d9.dll").read_bytes() != expected_rs_bytes
    assert (
        isolate_winreg.get_value(
            winreg.HKEY_CURRENT_USER,
            r"Software\WOW6432Node\Khronos\Vulkan\ImplicitLayers",
            str(game_dir / "ReShade32.json"),
        )
        == (winreg.REG_DWORD, 0)
    )

    launch_btn.click()
    assert len(launches) == 1
    assert str(game_dir) in launches[0]["kw"]["env"].get("VK_ADD_LAYER_PATH", "")

    def _revert_dx9(dlg: Any) -> None:
        dx9_rad = dlg.findChild(QRadioButton, "apiDx9Radio")
        hkcu_chk = dlg.findChild(QCheckBox, "hkcuVulkanCheck")
        apply_gfx = dlg.findChild(QPushButton, "applyGraphicsBtn")
        assert dx9_rad and hkcu_chk and apply_gfx
        dx9_rad.setChecked(True)
        hkcu_chk.setChecked(False)
        apply_gfx.click()

    _run_with_dialog(qtbot, open_setup.click, "setupDialog", _revert_dx9)

    assert (game_dir / "d3d9.dll").read_bytes() == expected_rs_bytes
    with pytest.raises(FileNotFoundError):
        isolate_winreg.get_value(
            winreg.HKEY_CURRENT_USER,
            r"Software\WOW6432Node\Khronos\Vulkan\ImplicitLayers",
            str(game_dir / "ReShade32.json"),
        )

    launch_btn.click()
    assert len(launches) == 2
    assert "VK_ADD_LAYER_PATH" not in launches[1]["kw"].get("env", {})


@pytest.mark.tier4
def test_e2e_t4_03_multi_format_import_conflict_order_and_restore_vanilla(
    e2e_env: Any,
    qapp: Any,
    qtbot: Any,
    archive_builder: Any,
    mock_github_http: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E2E-T4-03: Import .zip/.7z/.tar.gz via My Mods, resolve conflicts via order, restore vanilla."""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QCheckBox, QFileDialog, QLabel, QListWidget, QMessageBox, QPushButton
    from dpmm.core.github_client import GitHubClient

    paths = e2e_env.paths
    game_dir = e2e_env.game_dir
    cfg = e2e_env.cfg
    cfg.game_dir = str(game_dir)
    cfg.first_run_completed = True

    common_bin = game_dir / "updata" / "common.bin"
    orig_common = common_bin.read_bytes()

    arch_a = archive_builder.make_zip(
        "cam_mod.zip", {"Camera.asi": b"CAM_ASI", "Camera.ini": "[Cam]\nfov=80\n"}
    )
    arch_b = archive_builder.make_7z(
        "pack_b.7z", {"1234abcd.dds": b"TEX_B", "updata/common.bin": b"MOD_B_BYTES"}
    )
    arch_c = archive_builder.make_tar_gz(
        "pack_c.tar.gz", {"mod_c_wrap/updata/common.bin": b"MOD_C_BYTES"}
    )
    pending = iter([str(arch_a), str(arch_b), str(arch_c)])

    monkeypatch.setattr(
        QFileDialog, "getOpenFileName", staticmethod(lambda *a, **k: (next(pending), "Archives (*)"))
    )
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes))
    monkeypatch.setattr(QMessageBox, "information", staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok))

    gh = GitHubClient(paths.cache_dir, client=mock_github_http.client)
    win = _create_main_window(paths, cfg, gh, qtbot)
    win.show()

    import_btn = win.findChild(QPushButton, "importModBtn")
    mods_list = win.findChild(QListWidget, "modsListWidget")
    banner = win.findChild(QLabel, "conflictBannerLabel")
    move_up = win.findChild(QPushButton, "moveUpBtn")
    move_down = win.findChild(QPushButton, "moveDownBtn")
    restore_btn = win.findChild(QPushButton, "restoreVanillaBtn")
    assert all([import_btn, mods_list, banner, move_up, move_down, restore_btn])

    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication, QDialog

    for _ in range(3):
        def _drive_local_setup_mod() -> None:
            for w in QApplication.topLevelWidgets():
                if isinstance(w, QDialog) and w.isVisible() and w.objectName() == "setupModDialog":
                    w.findChild(QPushButton, "browseLocalBtn").click()
                    w.findChild(QPushButton, "installModBtn").click()

        QTimer.singleShot(20, _drive_local_setup_mod)
        import_btn.click()
    assert mods_list.count() == 3

    for idx in range(mods_list.count()):
        item = mods_list.item(idx)
        widget = mods_list.itemWidget(item)
        if widget is not None:
            cbs = widget.findChildren(QCheckBox)
            if cbs and not cbs[0].isChecked():
                cbs[0].setChecked(True)
        elif item.checkState() != Qt.CheckState.Checked:
            item.setCheckState(Qt.CheckState.Checked)

    assert banner.isVisible() and banner.text().strip()
    assert (game_dir / "scripts" / "Camera.asi").is_file()
    assert (game_dir / "ZachFix" / "textures" / "override" / "1234abcd.dds").is_file()
    assert common_bin.read_bytes() == b"MOD_C_BYTES"
    assert (paths.vanilla_backup_dir / "updata" / "common.bin").read_bytes() == orig_common

    row_c, _, _ = _find_list_row_widget(mods_list, "pack_c")
    mods_list.setCurrentRow(row_c)
    move_up.click()
    assert common_bin.read_bytes() == b"MOD_B_BYTES"
    assert (paths.vanilla_backup_dir / "updata" / "common.bin").read_bytes() == orig_common

    row_c_new, _, _ = _find_list_row_widget(mods_list, "pack_c")
    mods_list.setCurrentRow(row_c_new)
    move_down.click()
    assert common_bin.read_bytes() == b"MOD_C_BYTES"

    restore_btn.click()
    assert common_bin.read_bytes() == orig_common
    assert not (game_dir / "scripts" / "Camera.asi").exists()
    assert not (game_dir / "ZachFix" / "textures" / "override" / "1234abcd.dds").exists()


@pytest.mark.tier4
def test_e2e_t4_04_ini_settings_comments_hardlink_isolation_and_reset(
    e2e_env: Any,
    qapp: Any,
    qtbot: Any,
    archive_builder: Any,
    mock_github_http: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E2E-T4-04: ZachFix INI comments, schema dropdowns/tooltips, hardlink isolation, and reset-to-default."""
    from PySide6.QtWidgets import QComboBox, QListWidget, QMessageBox, QPushButton, QWidget
    from dpmm.config import ModEntry
    from dpmm.core.archive_importer import import_archive
    from dpmm.core.deployer import deploy_mods
    from dpmm.core.github_client import GitHubClient
    from dpmm.core.ini_parser import load_zachfix_schema

    paths = e2e_env.paths
    game_dir = e2e_env.game_dir
    cfg = e2e_env.cfg
    cfg.game_dir = str(game_dir)
    cfg.first_run_completed = True

    schema = load_zachfix_schema(paths.assets_dir / "zachfix_schema.json")
    ini_text = _build_commented_zachfix_ini(schema)
    zf_zip = archive_builder.make_zip("zachfix.zip", {"ZachFix.ini": ini_text})
    res = import_archive(zf_zip, mod_id="zachfix", paths=paths, mod_name="ZachFix")
    cfg.mods = [ModEntry(mod_id="zachfix", name="ZachFix", enabled=True, order=0, files=res.files)]
    deploy_mods(cfg, paths)

    deployed_ini = game_dir / "ZachFix.ini"
    staging_ini = paths.mods_dir / "zachfix" / "ZachFix.ini"
    default_ini = paths.defaults_dir / "zachfix" / "ZachFix.ini"
    pristine_bytes = default_ini.read_bytes()

    assert os.stat(deployed_ini).st_ino != os.stat(staging_ini).st_ino
    assert os.stat(deployed_ini).st_ino != os.stat(default_ini).st_ino

    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes))
    monkeypatch.setattr(QMessageBox, "information", staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok))

    gh = GitHubClient(paths.cache_dir, client=mock_github_http.client)
    win = _create_main_window(paths, cfg, gh, qtbot)
    win.show()

    mods_list = win.findChild(QListWidget, "modsListWidget")
    assert mods_list is not None
    _, _, row_widget = _find_list_row_widget(mods_list, "ZachFix")
    buttons = row_widget.findChildren(QPushButton)
    settings_btn = next(
        (b for b in buttons if "setting" in b.text().lower() or "setting" in b.objectName().lower()),
        buttons[0],
    )

    def _edit_and_save(dlg: Any) -> None:
        container = dlg.findChild(QWidget, "settingsFormContainer")
        save_btn = dlg.findChild(QPushButton, "saveIniBtn")
        assert container and save_btn
        combos = [c for c in container.findChildren(QComboBox) if c.count() >= 2]
        assert combos
        assert any(w.toolTip().strip() for w in container.findChildren(QWidget))
        for c in combos[:2]:
            c.setCurrentIndex((c.currentIndex() + 1) % c.count())
        save_btn.click()

    _run_with_dialog(qtbot, settings_btn.click, "iniSettingsDialog", _edit_and_save)

    assert default_ini.read_bytes() == pristine_bytes
    assert staging_ini.read_bytes() != pristine_bytes
    assert "; ZachFix Default Commented INI" in staging_ini.read_text(encoding="utf-8")
    assert "; ZachFix Default Commented INI" in deployed_ini.read_text(encoding="utf-8")

    def _reset_defaults(dlg: Any) -> None:
        reset_btn = dlg.findChild(QPushButton, "resetDefaultBtn")
        assert reset_btn is not None
        reset_btn.click()

    _run_with_dialog(qtbot, settings_btn.click, "iniSettingsDialog", _reset_defaults)
    assert staging_ini.read_bytes() == pristine_bytes
    assert deployed_ini.read_bytes() == pristine_bytes


@pytest.mark.tier4
def test_e2e_t4_05_save_corruption_recovery_with_pre_restore_safety(
    e2e_env: Any,
    qapp: Any,
    qtbot: Any,
    mock_github_http: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E2E-T4-05: Save clean -> corrupt live save -> restore clean (creates safety backup) -> delete clean."""
    from PySide6.QtWidgets import QLineEdit, QMessageBox, QPushButton, QTableWidget
    from dpmm.core.github_client import GitHubClient
    from dpmm.core.save_manager import list_backups

    paths = e2e_env.paths
    game_dir = e2e_env.game_dir
    cfg = e2e_env.cfg
    cfg.game_dir = str(game_dir)
    cfg.first_run_completed = True

    sav_file = game_dir / "savedata" / "dp.sav"
    sav_file.write_bytes(b"ACT1_CLEAN")

    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes))
    monkeypatch.setattr(QMessageBox, "information", staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok))

    gh = GitHubClient(paths.cache_dir, client=mock_github_http.client)
    win = _create_main_window(paths, cfg, gh, qtbot)
    win.show()
    open_save = win.findChild(QPushButton, "openSaveManagerBtn")
    assert open_save is not None

    def _create_act1(dlg: Any) -> None:
        dlg.findChild(QLineEdit, "backupLabelEdit").setText("Act1")
        dlg.findChild(QPushButton, "createBackupBtn").click()

    _run_with_dialog(qtbot, open_save.click, "saveManagerDialog", _create_act1)

    sav_file.write_bytes(b"ACT2_CORRUPT")

    def _restore_and_delete(dlg: Any) -> None:
        table = dlg.findChild(QTableWidget, "backupsTable")
        restore_btn = dlg.findChild(QPushButton, "restoreBackupBtn")
        delete_btn = dlg.findChild(QPushButton, "deleteBackupBtn")
        assert table and restore_btn and delete_btn

        row = _find_table_row(table, "Act1")
        table.selectRow(row)
        restore_btn.click()

        assert table.rowCount() == 2
        row_again = _find_table_row(table, "Act1")
        table.selectRow(row_again)
        delete_btn.click()

    _run_with_dialog(qtbot, open_save.click, "saveManagerDialog", _restore_and_delete)

    assert sav_file.read_bytes() == b"ACT1_CLEAN"
    remaining = list_backups(paths)
    assert len(remaining) == 1
    safety_bytes = [p.read_bytes() for p in paths.save_backups_dir.rglob("dp.sav")]
    assert safety_bytes == [b"ACT2_CORRUPT"]


@pytest.mark.tier4
def test_e2e_t4_06_offline_startup_catalog_fallback_and_warm_cache_recovery(
    e2e_env: Any,
    qapp: Any,
    qtbot: Any,
    mock_github_http: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E2E-T4-06: Offline startup uses bundled catalog.json; warm cache survives subsequent offline setup."""
    from PySide6.QtWidgets import QLabel, QListWidget, QMessageBox, QPushButton, QRadioButton
    from dpmm.core.github_client import GitHubClient
    from dpmm.core.graphics_stack import apply_graphics_api, install_asi_loader

    paths = e2e_env.paths
    game_dir = e2e_env.game_dir
    cfg = e2e_env.cfg
    cfg.game_dir = str(game_dir)
    cfg.first_run_completed = True

    _patch_httpx_client(monkeypatch, mock_github_http)
    monkeypatch.setattr(QMessageBox, "information", staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok))
    monkeypatch.setattr(QMessageBox, "warning", staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok))

    mock_github_http.set_failure("github", httpx.ConnectError("Offline"))
    gh = GitHubClient(paths.cache_dir, client=mock_github_http.client)
    win = _create_main_window(paths, cfg, gh, qtbot)
    win.show()

    nav_browse = win.findChild(QPushButton, "navBrowseModsBtn")
    refresh_btn = win.findChild(QPushButton, "refreshCatalogBtn")
    catalog_list = win.findChild(QListWidget, "catalogListWidget")
    status_lbl = win.findChild(QLabel, "statusLabel")
    assert nav_browse and refresh_btn and catalog_list and status_lbl

    nav_browse.click()
    refresh_btn.click()
    qtbot.waitUntil(lambda: catalog_list.count() >= 1, timeout=3000)
    _find_list_row_widget(catalog_list, "ZachFix")
    assert status_lbl.text().strip()

    # Warm cache during temporary connectivity, then drop offline again and install via SetupDialog
    mock_github_http.clear_failures()
    warm_gh = GitHubClient(paths.cache_dir, client=mock_github_http.client)
    install_asi_loader(game_dir, warm_gh, paths.cache_dir)
    apply_graphics_api(game_dir, paths, api="vulkan", reshade_enabled=False, gh=warm_gh)
    (game_dir / "winmm.dll").unlink()
    (game_dir / "d3d9.dll").unlink()

    mock_github_http.set_failure("github", httpx.ConnectError("Offline again"))
    open_setup = win.findChild(QPushButton, "openSetupBtn")
    assert open_setup is not None

    def _offline_cached_setup(dlg: Any) -> None:
        dlg.findChild(QPushButton, "installAsiBtn").click()
        dlg.findChild(QRadioButton, "apiVulkanRadio").setChecked(True)
        dlg.findChild(QPushButton, "applyGraphicsBtn").click()

    _run_with_dialog(qtbot, open_setup.click, "setupDialog", _offline_cached_setup)

    assert (game_dir / "winmm.dll").is_file()
    assert (game_dir / "d3d9.dll").is_file()


@pytest.mark.tier4
def test_e2e_t4_07_beginner_ui_override_and_live_qss_customization(
    e2e_env: Any,
    e2e_resource_root: Path,
    qapp: Any,
    qtbot: Any,
    mock_github_http: Any,
) -> None:
    """E2E-T4-07: User customizes ui_override/main_window.ui + themes/default.qss and live-reloads QSS."""
    from PySide6.QtWidgets import QPushButton, QStackedWidget
    from dpmm.core.github_client import GitHubClient

    paths = e2e_env.paths
    cfg = e2e_env.cfg
    cfg.game_dir = str(e2e_env.game_dir)
    cfg.first_run_completed = True

    ui_xml = (e2e_resource_root / "ui" / "main_window.ui").read_text(encoding="utf-8")
    custom_ui = ui_xml.replace(
        '<widget class="QMainWindow" name="mainWindow">',
        '<widget class="QMainWindow" name="mainWindow"><property name="windowTitle"><string>My Custom DP Manager</string></property>',
        1,
    )
    (paths.ui_override_dir / "main_window.ui").write_text(custom_ui, encoding="utf-8")

    qss_path = paths.themes_dir / "default.qss"
    qss_path.write_text("QMainWindow { background-color: #202428; }\n", encoding="utf-8")
    qapp.setStyleSheet(paths.resolve_theme_file("default.qss").read_text(encoding="utf-8"))

    gh = GitHubClient(paths.cache_dir, client=mock_github_http.client)
    win = _create_main_window(paths, cfg, gh, qtbot)
    win.show()

    assert "My Custom DP Manager" in win.windowTitle()
    assert "#202428" in qapp.styleSheet()

    qss_path.write_text("QMainWindow { background-color: #abcdef; }\n", encoding="utf-8")
    from dpmm.gui.ui_loader import reload_theme

    nav_browse = win.findChild(QPushButton, "navBrowseModsBtn")
    nav_my = win.findChild(QPushButton, "navMyModsBtn")
    stack = win.findChild(QStackedWidget, "pageStack")
    assert nav_browse and nav_my and stack

    reload_theme(qapp, paths)
    assert "#abcdef" in qapp.styleSheet()

    nav_browse.click()
    assert stack.currentWidget().objectName() == "browseModsPage"
    nav_my.click()
    assert stack.currentWidget().objectName() == "myModsPage"


@pytest.mark.tier4
@pytest.mark.m4_packaging
@pytest.mark.slow_build
def test_e2e_t4_08_packaging_docs_parity_git_and_r5_audit(tmp_path: Path) -> None:
    """E2E-T4-08: Verify UI_CUSTOMIZATION.md parity, launch_designer.bat, build.py .exe, git & R5."""
    repo_root = Path(__file__).resolve().parents[2]

    ui_doc = repo_root / "UI_CUSTOMIZATION.md"
    launch_bat = repo_root / "launch_designer.bat"
    build_py = repo_root / "build.py"
    readme = repo_root / "README.md"
    assert ui_doc.is_file()
    assert launch_bat.is_file()
    assert build_py.is_file()

    expected_object_names = {
        "main_window.ui": {
            "mainWindow", "sidebarWidget", "navMyModsBtn", "navBrowseModsBtn", "openSetupBtn",
            "openSaveManagerBtn", "pageStack", "myModsPage", "browseModsPage",
            "modsListWidget", "importModBtn", "moveUpBtn", "moveDownBtn", "restoreVanillaBtn",
            "launchGameBtn", "conflictBannerLabel", "catalogListWidget", "refreshCatalogBtn",
            "statusLabel",
        },
        "setup_dialog.ui": {
            "setupDialog", "gameDirEdit", "browseGameDirBtn", "autoDetectBtn", "asiStatusLabel",
            "installAsiBtn", "patchStatusLabel", "applyPatchBtn", "revertPatchBtn",
            "reshadeStatusLabel", "detectReshadeBtn", "reshadeEnableCheck",
            "apiDx9Radio", "apiVulkanRadio", "hkcuVulkanCheck",
            "applyGraphicsBtn", "closeBtn",
        },
        "ini_settings_dialog.ui": {
            "iniSettingsDialog", "iniSelectorCombo", "settingsScrollArea",
            "settingsFormContainer", "saveIniBtn", "resetDefaultBtn", "closeBtn",
        },
        "save_manager_dialog.ui": {
            "saveManagerDialog", "saveStatusLabel", "backupsTable", "createBackupBtn",
            "backupLabelEdit", "restoreBackupBtn", "deleteBackupBtn", "closeBtn",
        },
    }

    doc_text = ui_doc.read_text(encoding="utf-8")
    for required_topic in ("ui_override", "themes/default.qss", "launch_designer.bat"):
        assert required_topic in doc_text

    for ui_name, req_names in expected_object_names.items():
        ui_file = repo_root / "ui" / ui_name
        assert ui_file.is_file()
        root = ET.fromstring(ui_file.read_text(encoding="utf-8"))
        xml_names = {el.attrib["name"] for el in root.iter() if "name" in el.attrib}
        missing_in_xml = req_names - xml_names
        assert not missing_in_xml, f"{ui_name} missing objectNames: {missing_in_xml}"
        for obj_name in req_names:
            assert obj_name in doc_text, f"{obj_name} missing from UI_CUSTOMIZATION.md"

    bat_text = launch_bat.read_text(encoding="utf-8")
    assert r"pyside6-designer.exe" in bat_text.lower()
    assert not re.search(r"[A-Za-z]:\\Users\\", bat_text)

    for text_path in (ui_doc, launch_bat, build_py, readme):
        if text_path.is_file():
            content = text_path.read_text(encoding="utf-8")
            assert not re.search(r"[A-Za-z]:\\Users\\", content), f"Hardcoded user path in {text_path.name}"
            assert r"Deadly Premonition Modding\Deadly Premonition The Director's Cut" not in content

    build_res = subprocess.run(
        [sys.executable, str(build_py)],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert build_res.returncode == 0, f"build.py failed:\n{build_res.stdout}\n{build_res.stderr}"

    exes = list((repo_root / "dist").rglob("*.exe"))
    assert exes, "build.py did not produce a .exe in dist/"
    exe_path = exes[0]

    smoke_dir = tmp_path / "frozen_smoke"
    if exe_path.parent == (repo_root / "dist"):
        smoke_dir.mkdir(parents=True, exist_ok=True)
        run_exe = smoke_dir / exe_path.name
        shutil.copy2(exe_path, run_exe)
    else:
        shutil.copytree(exe_path.parent, smoke_dir)
        run_exe = smoke_dir / exe_path.name

    smoke_env = os.environ.copy()
    smoke_env["QT_QPA_PLATFORM"] = "offscreen"
    proc = subprocess.Popen(
        [str(run_exe)],
        cwd=str(smoke_dir),
        env=smoke_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        _, stderr_bytes = proc.communicate(timeout=3)
        stderr_out = stderr_bytes.decode("utf-8", errors="replace")
        assert proc.returncode == 0, (
            f"Built exe exited non-zero ({proc.returncode}): {stderr_out}"
        )
    except subprocess.TimeoutExpired:
        proc.terminate()
        try:
            _, stderr_bytes = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            _, stderr_bytes = proc.communicate(timeout=5)
        stderr_out = stderr_bytes.decode("utf-8", errors="replace")
        assert "Traceback" not in stderr_out, f"Built exe raised traceback:\n{stderr_out}"

    assert not (repo_root.parent / ".git").exists()
    assert not (repo_root.parent.parent / ".git").exists()

    top = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert Path(top.stdout.strip()).resolve() == repo_root.resolve()

    remote = subprocess.run(
        ["git", "-C", str(repo_root), "remote", "get-url", "origin"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert remote.stdout.strip() == "https://github.com/Behelit09/Deadly-Premonition-Mod-Manager.git"

    rev_count = subprocess.run(
        ["git", "-C", str(repo_root), "rev-list", "--count", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert int(rev_count.stdout.strip()) >= 1
