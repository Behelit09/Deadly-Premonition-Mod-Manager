"""Headless Qt 6 UI tests for ui_loader, MainWindow, SetupDialog, IniSettingsDialog, and SaveManagerDialog."""

from __future__ import annotations

import io
import json
import shutil
import zipfile
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPushButton,
    QRadioButton,
    QStackedWidget,
    QTableWidget,
)

from dpmm.config import ManagerConfig, ModEntry, load_config, save_config
from dpmm.core import game_detect
from dpmm.core.archive_importer import import_archive
from dpmm.core.deployer import deploy_mods
from dpmm.core.github_client import GitHubClient
from dpmm.core.ini_parser import load_ini
from dpmm.core.pe_patcher import is_laa_patched
from dpmm.gui.ini_dialog import IniSettingsDialog
from dpmm.gui.main_window import MainWindow
from dpmm.gui.save_dialog import SaveBackupDialog, SaveManagerDialog
from dpmm.gui.setup_dialog import SetupDialog
from dpmm.gui.ui_loader import REQUIRED_OBJECT_NAMES, load_theme, load_ui, reload_theme
from dpmm.paths import AppPaths

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_isolated_paths(tmp_path: Path) -> AppPaths:
    res = tmp_path / "res"
    shutil.copytree(REPO_ROOT / "ui", res / "ui")
    shutil.copytree(REPO_ROOT / "themes", res / "themes")
    shutil.copytree(REPO_ROOT / "assets", res / "assets")
    if (REPO_ROOT / "media").is_dir():
        shutil.copytree(REPO_ROOT / "media", res / "media")
    paths = AppPaths.from_root(tmp_path / "app", res)
    paths.ensure_dirs()
    return paths


def _make_zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _make_minimal_pe32() -> bytes:
    buf = bytearray(0x200)
    buf[0:2] = b"MZ"
    pe_off = 0x80
    buf[0x3C:0x40] = pe_off.to_bytes(4, "little")
    buf[pe_off : pe_off + 4] = b"PE\x00\x00"
    buf[pe_off + 20 : pe_off + 22] = (0xE0).to_bytes(2, "little")
    buf[pe_off + 22 : pe_off + 24] = (0x0102).to_bytes(2, "little")
    buf[pe_off + 24 : pe_off + 26] = (0x010B).to_bytes(2, "little")
    return bytes(buf)


def test_ui_loader_override_precedence_and_theme_reload(qtbot, tmp_path: Path) -> None:
    paths = _make_isolated_paths(tmp_path)

    for ui_name, names in REQUIRED_OBJECT_NAMES.items():
        w = load_ui(ui_name, paths, required_names=names)
        assert w is not None

    # Override deleting optional labels still works cleanly for MainWindow
    orig_xml = (paths.ui_dir / "main_window.ui").read_text(encoding="utf-8")
    override_xml = orig_xml.replace(
        '<widget class="QLabel" name="conflictBannerLabel">',
        '<widget class="QLabel" name="removedBanner">',
    ).replace(
        '<widget class="QLabel" name="statusLabel">',
        '<widget class="QLabel" name="removedStatus">',
    ).replace(
        "Deadly Premonition Mod Manager",
        "Custom Override Title",
    )
    (paths.ui_override_dir / "main_window.ui").write_text(override_xml, encoding="utf-8")

    cfg = ManagerConfig(first_run_completed=True)
    win = MainWindow(paths, cfg=cfg)
    qtbot.addWidget(win)
    win.show()
    assert win.windowTitle() == "Custom Override Title"
    assert win.conflictBannerLabel is None
    assert win.statusLabel is None

    # Corrupt override raises RuntimeError mentioning file
    (paths.ui_override_dir / "setup_dialog.ui").write_text("<not-valid-xml", encoding="utf-8")
    with pytest.raises(RuntimeError, match="setup_dialog.ui"):
        load_ui("setup_dialog.ui", paths)

    with pytest.raises(FileNotFoundError, match="missing_file.ui"):
        load_ui("missing_file.ui", paths)

    # Custom theme override & reload
    app = QApplication.instance()
    (paths.themes_dir / "default.qss").write_text("QPushButton { color: #123456; }", encoding="utf-8")
    qss = reload_theme(app, paths)
    assert "#123456" in qss
    assert "#123456" in app.styleSheet()

    # Missing theme degrades gracefully
    assert load_theme(app, paths, name="nonexistent.qss") == ""


def test_main_window_navigation_toggle_reorder_conflicts_and_launch(
    qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _make_isolated_paths(tmp_path)
    gdir = tmp_path / "game"
    gdir.mkdir()
    (gdir / "DP.exe").write_bytes(_make_minimal_pe32())

    zip_a = tmp_path / "mod_a.zip"
    zip_a.write_bytes(_make_zip_bytes({"scripts/shared.asi": b"A", "scripts/a.ini": b"[Main]\nX=1\n"}))
    zip_b = tmp_path / "mod_b.zip"
    zip_b.write_bytes(_make_zip_bytes({"scripts/shared.asi": b"B"}))

    res_a = import_archive(zip_a, "mod_a", paths, mod_name="Mod A")
    res_b = import_archive(zip_b, "mod_b", paths, mod_name="Mod B")

    cfg = ManagerConfig(
        game_dir=str(gdir),
        first_run_completed=True,
        mods=[
            ModEntry(mod_id="mod_a", name="Mod A", enabled=True, order=0, files=res_a.files),
            ModEntry(mod_id="mod_b", name="Mod B", enabled=True, order=1, files=res_b.files),
        ],
    )
    save_config(paths.config_file, cfg)
    deploy_mods(cfg, paths)

    win = MainWindow(paths, cfg=cfg)
    qtbot.addWidget(win)
    win.show()

    assert win.pageStack.currentWidget() is win.myModsPage
    win.navBrowseModsBtn.click()
    assert win.pageStack.currentWidget() is win.browseModsPage
    win.navMyModsBtn.click()
    assert win.pageStack.currentWidget() is win.myModsPage

    assert win.conflictBannerLabel.isVisible()
    assert "shared.asi" in win.conflictBannerLabel.text()

    # Disable Mod B via checkbox -> conflict disappears
    cb_b = win.findChild(QCheckBox, "modEnableCheck_mod_b")
    assert cb_b is not None
    cb_b.setChecked(False)
    assert not win.conflictBannerLabel.isVisible()

    # Settings button disabled for Mod B (no .ini), enabled for Mod A
    btn_a = win.findChild(QPushButton, "modSettingsBtn_mod_a")
    btn_b = win.findChild(QPushButton, "modSettingsBtn_mod_b")
    assert btn_a is not None and btn_a.isEnabled()
    assert btn_b is not None and not btn_b.isEnabled()

    # Reorder Mod B up
    win.modsListWidget.setCurrentRow(1)
    win.moveUpBtn.click()
    assert [m.mod_id for m in cfg.mods] == ["mod_b", "mod_a"]

    # Launch game validation & invocation
    launched: list[tuple[Path, str, bool]] = []
    monkeypatch.setattr(
        "dpmm.gui.main_window.launch_game",
        lambda game_dir, api="dx9", reshade_enabled=False: launched.append(
            (game_dir, api, reshade_enabled)
        ),
    )
    win.launchGameBtn.click()
    assert launched == [(gdir, "dx9", False)]

    # Invalid game dir blocks launch
    cfg.game_dir = str(tmp_path / "missing_game")
    warned: list[str] = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: warned.append(str(a)))
    win.launchGameBtn.click()
    assert len(warned) == 1
    assert len(launched) == 1


def test_main_window_import_rejects_zip_slip(
    qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _make_isolated_paths(tmp_path)
    evil_zip = tmp_path / "evil.zip"
    evil_zip.write_bytes(_make_zip_bytes({"../../evil.txt": b"boom"}))

    cfg = ManagerConfig(first_run_completed=True)
    win = MainWindow(paths, cfg=cfg)
    qtbot.addWidget(win)
    win.show()

    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a, **kw: (str(evil_zip), ""))
    warnings: list[str] = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: warnings.append(str(a)))

    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QDialog

    def _drive_setup_mod_reject_evil() -> None:
        for w in QApplication.topLevelWidgets():
            if isinstance(w, QDialog) and w.isVisible() and w.objectName() == "setupModDialog":
                w.findChild(QPushButton, "browseLocalBtn").click()
                w.findChild(QPushButton, "installModBtn").click()
                w.reject()

    QTimer.singleShot(20, _drive_setup_mod_reject_evil)
    win.importModBtn.click()
    assert warnings
    assert cfg.mods == []
    assert win.modsListWidget.count() == 0


def test_setup_dialog_patch_asi_zachfix_and_auto_detect(
    qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _make_isolated_paths(tmp_path)
    gdir = tmp_path / "game"
    gdir.mkdir()
    (gdir / "DP.exe").write_bytes(_make_minimal_pe32())

    asi_zip = _make_zip_bytes({"winmm.dll": b"ASI_LOADER"})
    zf_zip = _make_zip_bytes({"scripts/ZachFix.asi": b"ZF", "ZachFix.ini": b"[Display]\nHeight=720\n"})

    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "Ultimate-ASI-Loader" in url:
            return httpx.Response(
                200,
                json={
                    "tag_name": "v4.6",
                    "assets": [
                        {"name": "Ultimate-ASI-Loader.zip", "browser_download_url": "https://dl.test/asi.zip"}
                    ],
                },
            )
        if "dl.test/asi.zip" in url:
            return httpx.Response(200, content=asi_zip)
        if "ZachFix/releases/latest" in url:
            return httpx.Response(
                200,
                json={
                    "tag_name": "1.5",
                    "assets": [
                        {"name": "ZachFix.zip", "browser_download_url": "https://dl.test/zf.zip"}
                    ],
                },
            )
        if "dl.test/zf.zip" in url:
            return httpx.Response(200, content=zf_zip)
        return httpx.Response(404)

    gh = GitHubClient(paths.cache_dir, client=httpx.Client(transport=httpx.MockTransport(_handler)))
    cfg = ManagerConfig(game_dir=str(gdir))
    dlg = SetupDialog(paths, cfg=cfg, gh=gh)
    qtbot.addWidget(dlg)

    # Auto-detect returning None preserves existing text
    monkeypatch.setattr(game_detect, "detect_game_dir", lambda: None)
    monkeypatch.setattr(QMessageBox, "information", lambda *a: None)
    dlg.autoDetectBtn.click()
    assert dlg.gameDirEdit.text() == str(gdir)

    dlg.installAsiBtn.click()
    assert (gdir / "winmm.dll").read_bytes() == b"ASI_LOADER"

    dlg.applyPatchBtn.click()
    assert is_laa_patched(gdir / "DP.exe")
    assert (gdir / "DP.exe.Backup").is_file()

    dlg.revertPatchBtn.click()
    assert not is_laa_patched(gdir / "DP.exe")

    assert dlg.findChild(QPushButton, "installZachfixBtn") is None
    assert dlg.findChild(QLabel, "zachfixStatusLabel") is None

    dlg.closeBtn.click()
    loaded = load_config(paths.config_file)
    assert loaded.first_run_completed is True


def test_ini_settings_dialog_schema_custom_value_switch_save_and_reset(
    qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _make_isolated_paths(tmp_path)
    gdir = tmp_path / "game"
    gdir.mkdir()
    (gdir / "DP.exe").write_bytes(_make_minimal_pe32())

    mod_zip = tmp_path / "zf.zip"
    mod_zip.write_bytes(
        _make_zip_bytes(
            {
                "ZachFix.ini": (
                    "[Display]\n"
                    "; Window presentation mode\n"
                    "DisplayMode = CustomBorderless\n"
                    "RenderWidth = 1280\n"
                ).encode("utf-8"),
                "scripts/extra.ini": b"[Extra]\nFlag = 1\n",
            }
        )
    )
    res = import_archive(mod_zip, "zachfix", paths, mod_name="ZachFix")
    mod = ModEntry(mod_id="zachfix", name="ZachFix", enabled=True, order=0, files=res.files)
    cfg = ManagerConfig(game_dir=str(gdir), first_run_completed=True, mods=[mod])
    deploy_mods(cfg, paths)

    dlg = IniSettingsDialog(mod, paths, cfg=cfg)
    qtbot.addWidget(dlg)

    assert dlg.iniSelectorCombo.count() == 2
    idx_zf = dlg.iniSelectorCombo.findText("ZachFix.ini")
    dlg.iniSelectorCombo.setCurrentIndex(idx_zf)

    combo = dlg.settingsFormContainer.findChild(QComboBox, "field_Display_DisplayMode")
    edit = dlg.settingsFormContainer.findChild(QLineEdit, "field_Display_RenderWidth")
    assert combo is not None
    assert combo.currentText() == "CustomBorderless"
    assert "Window presentation mode" in combo.toolTip()
    assert edit is not None
    assert edit.text() == "1280"

    edit.setText("2560")
    dlg.saveIniBtn.click()

    assert load_ini(paths.mods_dir / "zachfix" / "ZachFix.ini").get("Display", "RenderWidth") == "2560"
    assert load_ini(gdir / "ZachFix.ini").get("Display", "RenderWidth") == "2560"
    assert load_ini(paths.defaults_dir / "zachfix" / "ZachFix.ini").get("Display", "RenderWidth") == "1280"

    # Switch to scripts/extra.ini and verify Display widgets detached
    idx_extra = dlg.iniSelectorCombo.findText("scripts/extra.ini")
    dlg.iniSelectorCombo.setCurrentIndex(idx_extra)
    assert dlg.settingsFormContainer.findChild(QLineEdit, "field_Display_RenderWidth") is None
    assert dlg.settingsFormContainer.findChild(QLineEdit, "field_Extra_Flag") is not None

    # Switch back and Reset to Default
    dlg.iniSelectorCombo.setCurrentIndex(idx_zf)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **kw: QMessageBox.StandardButton.Yes)
    dlg.resetDefaultBtn.click()

    assert load_ini(paths.mods_dir / "zachfix" / "ZachFix.ini").get("Display", "RenderWidth") == "1280"
    assert load_ini(gdir / "ZachFix.ini").get("Display", "RenderWidth") == "1280"
    edit_after = dlg.settingsFormContainer.findChild(QLineEdit, "field_Display_RenderWidth")
    assert edit_after is not None and edit_after.text() == "1280"


def test_save_manager_dialog_create_restore_delete_and_missing_sav(
    qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _make_isolated_paths(tmp_path)
    gdir = tmp_path / "game"
    gdir.mkdir()
    (gdir / "DP.exe").write_bytes(_make_minimal_pe32())
    cfg = ManagerConfig(game_dir=str(gdir), first_run_completed=True)

    assert SaveBackupDialog is SaveManagerDialog
    dlg = SaveManagerDialog(paths, cfg=cfg, game_dir=gdir)
    qtbot.addWidget(dlg)

    # Missing dp.sav warns cleanly
    warnings: list[str] = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: warnings.append(str(a)))
    dlg.createBackupBtn.click()
    assert len(warnings) == 1
    assert dlg.backupsTable.rowCount() == 0

    # Create dp.sav and back up
    sav_file = gdir / "savedata" / "dp.sav"
    sav_file.parent.mkdir(parents=True)
    sav_file.write_bytes(b"SAVE_V1")
    dlg.backupLabelEdit.setText("Chapter1")
    dlg.createBackupBtn.click()
    assert dlg.backupsTable.rowCount() == 1

    # Mutate dp.sav then restore -> creates safety backup
    sav_file.write_bytes(b"SAVE_V2")
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **kw: QMessageBox.StandardButton.Yes)
    dlg.backupsTable.selectRow(0)
    dlg.restoreBackupBtn.click()
    assert sav_file.read_bytes() == b"SAVE_V1"
    assert dlg.backupsTable.rowCount() == 2

    # Delete top row
    dlg.backupsTable.selectRow(0)
    dlg.deleteBackupBtn.click()
    assert dlg.backupsTable.rowCount() == 1


def test_main_entrypoint_and_browse_install_restore_vanilla(
    qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dpmm import main as main_mod

    app_root = tmp_path / "portable"
    gdir = tmp_path / "game"
    gdir.mkdir()
    (gdir / "DP.exe").write_bytes(_make_minimal_pe32())
    (gdir / "ZachFix.ini").write_text("[Display]\nHeight=480\n", encoding="utf-8")

    res = tmp_path / "res"
    shutil.copytree(REPO_ROOT / "ui", res / "ui")
    shutil.copytree(REPO_ROOT / "themes", res / "themes")
    shutil.copytree(REPO_ROOT / "assets", res / "assets")
    orig_from_root = AppPaths.from_root
    monkeypatch.setattr(
        main_mod.AppPaths,
        "from_root",
        classmethod(lambda cls, r, rr=None: orig_from_root(r, res if rr is None else rr)),
    )

    assert main_mod.main(["--app-root", str(app_root), "--no-first-run"]) == 0
    for w in QApplication.topLevelWidgets():
        if isinstance(w, MainWindow):
            w.close()

    # Browse Mods install + Restore Vanilla
    zf_zip = _make_zip_bytes({"scripts/ZachFix.asi": b"ZF", "ZachFix.ini": b"[Display]\nHeight=720\n"})

    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "ZachFix/releases/latest" in url:
            return httpx.Response(
                200,
                json={
                    "tag_name": "1.5",
                    "assets": [
                        {"name": "ZachFix.zip", "browser_download_url": "https://dl.test/zf.zip"}
                    ],
                },
            )
        if "dl.test/zf.zip" in url:
            return httpx.Response(200, content=zf_zip)
        return httpx.Response(404)

    paths = AppPaths.from_root(app_root, res)
    paths.ensure_dirs()
    cfg = ManagerConfig(game_dir=str(gdir), first_run_completed=True)
    gh = GitHubClient(paths.cache_dir, client=httpx.Client(transport=httpx.MockTransport(_handler)))
    win = MainWindow(paths, cfg=cfg, gh=gh)
    qtbot.addWidget(win)

    installed_popups: list[tuple[str, str]] = []
    monkeypatch.setattr(
        QMessageBox,
        "information",
        lambda _p, title, txt, *a: (installed_popups.append((title, txt)), QMessageBox.StandardButton.Ok)[1],
    )
    win.navBrowseModsBtn.click()
    assert win.catalogListWidget.count() == 1
    install_btn = win.findChild(QPushButton, "installCatalogBtn_zachfix")
    assert install_btn is not None
    install_btn.click()
    assert installed_popups == [("Installed", "'ZachFix' has been installed.")]

    assert (gdir / "ZachFix.ini").read_text(encoding="utf-8") == "[Display]\nHeight=720\n"
    assert win.modsListWidget.count() == 1

    monkeypatch.setattr(QMessageBox, "question", lambda *a, **kw: QMessageBox.StandardButton.Yes)
    win.restoreVanillaBtn.click()
    assert (gdir / "ZachFix.ini").read_text(encoding="utf-8") == "[Display]\nHeight=480\n"


def test_ui_loader_rejects_path_traversal(tmp_path: Path) -> None:
    paths = _make_isolated_paths(tmp_path)
    with pytest.raises(ValueError, match="Invalid UI path"):
        load_ui(Path("../secret.ui"), paths)
    with pytest.raises(ValueError, match="Invalid UI path"):
        load_ui("../secret.ui", paths)


def test_ini_settings_dialog_reset_with_extra_key_does_not_reinsert_on_save(
    qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _make_isolated_paths(tmp_path)
    mod_zip = tmp_path / "extra_key.zip"
    mod_zip.write_bytes(_make_zip_bytes({"scripts/custom.ini": b"[General]\nMode = 1\n"}))
    res = import_archive(mod_zip, "custom_mod", paths, mod_name="Custom Mod")
    mod = ModEntry(mod_id="custom_mod", name="Custom Mod", enabled=False, order=0, files=res.files)
    cfg = ManagerConfig(first_run_completed=True, mods=[mod])

    staging_ini = paths.mods_dir / "custom_mod" / "scripts" / "custom.ini"
    staging_ini.write_text("[General]\nMode = 2\nExtraKey = tempval\n", encoding="utf-8")

    dlg = IniSettingsDialog(mod, paths, cfg=cfg)
    qtbot.addWidget(dlg)

    assert dlg.settingsFormContainer.findChild(QLineEdit, "field_General_ExtraKey") is not None
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **kw: QMessageBox.StandardButton.Yes)
    dlg.resetDefaultBtn.click()
    assert dlg.settingsFormContainer.findChild(QLineEdit, "field_General_ExtraKey") is None

    dlg.saveIniBtn.click()
    saved = load_ini(staging_ini)
    assert saved.get("General", "Mode") == "1"
    assert saved.get("General", "ExtraKey") is None


def test_setup_dialog_close_and_reject_do_not_persist_unapplied_graphics(
    qtbot, tmp_path: Path
) -> None:
    paths = _make_isolated_paths(tmp_path)
    gdir = tmp_path / "game"
    gdir.mkdir()
    (gdir / "DP.exe").write_bytes(_make_minimal_pe32())

    cfg = ManagerConfig(
        game_dir="",
        graphics_api="dx9",
        reshade_enabled=False,
        hkcu_vulkan_layer=False,
        first_run_completed=False,
    )
    save_config(paths.config_file, cfg)

    # 1) Toggle controls and click Close without clicking Apply Graphics API
    dlg = SetupDialog(paths, cfg=cfg)
    qtbot.addWidget(dlg)
    dlg.gameDirEdit.setText(str(gdir))
    dlg.apiVulkanRadio.setChecked(True)
    dlg.reshadeEnableCheck.setChecked(True)
    dlg.hkcuVulkanCheck.setChecked(True)
    dlg.closeBtn.click()

    assert cfg.game_dir == str(gdir)
    assert cfg.first_run_completed is True
    assert cfg.graphics_api == "dx9"
    assert cfg.reshade_enabled is False
    assert cfg.hkcu_vulkan_layer is False
    disk = load_config(paths.config_file)
    assert disk.game_dir == str(gdir)
    assert disk.first_run_completed is True
    assert disk.graphics_api == "dx9"
    assert disk.reshade_enabled is False
    assert disk.hkcu_vulkan_layer is False

    # 2) Toggle controls and reject() without clicking Apply Graphics API
    dlg2 = SetupDialog(paths, cfg=cfg)
    qtbot.addWidget(dlg2)
    dlg2.apiVulkanRadio.setChecked(True)
    dlg2.reshadeEnableCheck.setChecked(True)
    dlg2.hkcuVulkanCheck.setChecked(True)
    dlg2.reject()

    assert cfg.graphics_api == "dx9"
    assert cfg.reshade_enabled is False
    assert cfg.hkcu_vulkan_layer is False
    disk2 = load_config(paths.config_file)
    assert disk2.graphics_api == "dx9"
    assert disk2.reshade_enabled is False
    assert disk2.hkcu_vulkan_layer is False


def test_main_window_setup_dialog_deploys_enabled_mods_when_game_dir_becomes_valid(
    qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _make_isolated_paths(tmp_path)
    gdir = tmp_path / "game"
    gdir.mkdir()
    (gdir / "DP.exe").write_bytes(_make_minimal_pe32())

    mod_zip = tmp_path / "preinstalled.zip"
    mod_zip.write_bytes(_make_zip_bytes({"scripts/PreMod.asi": b"PRE"}))
    res = import_archive(mod_zip, "premod", paths, mod_name="PreMod")
    (paths.mods_dir / "premod" / "ZachFix" / "textures" / "override").mkdir(parents=True)

    cfg = ManagerConfig(
        game_dir="",
        first_run_completed=True,
        mods=[ModEntry(mod_id="premod", name="PreMod", enabled=True, order=0, files=res.files)],
    )
    save_config(paths.config_file, cfg)

    win = MainWindow(paths, cfg=cfg)
    qtbot.addWidget(win)

    def _fake_exec(self_dlg: SetupDialog) -> int:
        self_dlg.gameDirEdit.setText(str(gdir))
        self_dlg.accept()
        return 1

    monkeypatch.setattr(SetupDialog, "exec", _fake_exec)
    win.openSetupBtn.click()

    assert (gdir / "scripts" / "PreMod.asi").read_bytes() == b"PRE"
    assert (gdir / "ZachFix" / "textures" / "override").is_dir()


def test_main_window_install_catalog_entry_query_url_and_blocks_unsafe_filenames(
    qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dpmm.core.github_client import CatalogEntry

    paths = _make_isolated_paths(tmp_path)
    gdir = tmp_path / "game"
    gdir.mkdir()
    (gdir / "DP.exe").write_bytes(_make_minimal_pe32())

    mod_zip = _make_zip_bytes({"scripts/CoolMod.asi": b"COOL"})

    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://cdn.example.test/cool_mod.zip?token=abc123":
            return httpx.Response(200, content=mod_zip)
        if url.endswith("evil/repo/releases/latest"):
            return httpx.Response(
                200,
                json={
                    "tag_name": "v1.0",
                    "assets": [
                        {
                            "name": "../evil.zip",
                            "browser_download_url": "https://cdn.example.test/evil.zip",
                        }
                    ],
                },
            )
        return httpx.Response(404)

    gh = GitHubClient(paths.cache_dir, client=httpx.Client(transport=httpx.MockTransport(_handler)))
    cfg = ManagerConfig(game_dir=str(gdir), first_run_completed=True)
    win = MainWindow(paths, cfg=cfg, gh=gh)
    qtbot.addWidget(win)

    # 1) download_url with query params resolves clean filename "cool_mod.zip"
    installed_popups: list[tuple[str, str]] = []
    monkeypatch.setattr(
        QMessageBox,
        "information",
        lambda _p, title, txt, *a: (installed_popups.append((title, txt)), QMessageBox.StandardButton.Ok)[1],
    )
    good_entry = CatalogEntry(
        id="cool_mod",
        name="Cool Mod",
        repo="",
        version="1.2",
        download_url="https://cdn.example.test/cool_mod.zip?token=abc123",
    )
    win._install_catalog_entry(good_entry)
    assert installed_popups == [("Installed", "'Cool Mod' has been installed.")]
    assert (paths.cache_dir / "catalog_downloads" / "cool_mod.zip").is_file()
    assert (gdir / "scripts" / "CoolMod.asi").read_bytes() == b"COOL"

    # 2) Traversal asset.name or unsafe download_url filename blocked before download_asset
    dl_calls: list[tuple[str, Path]] = []
    orig_download = gh.download_asset

    def _tracked_download(url: str, dest: Path) -> Path:
        dl_calls.append((url, dest))
        return orig_download(url, dest)

    monkeypatch.setattr(gh, "download_asset", _tracked_download)
    warnings: list[str] = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: warnings.append(str(a)))

    bad_release_entry = CatalogEntry(id="evil_mod", name="Evil Mod", repo="evil/repo")
    win._install_catalog_entry(bad_release_entry)

    bad_url_entry = CatalogEntry(
        id="bad_url",
        name="Bad URL",
        repo="",
        download_url="https://cdn.example.test/..",
    )
    win._install_catalog_entry(bad_url_entry)

    assert dl_calls == []
    assert len(warnings) == 2
    assert [m.mod_id for m in cfg.mods] == ["cool_mod"]


def test_beta02_removed_buttons_first_launch_zachfix_reshade_centering_and_row_heights(
    qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _make_isolated_paths(tmp_path)
    gdir = tmp_path / "game"
    gdir.mkdir()
    (gdir / "DP.exe").write_bytes(_make_minimal_pe32())

    # Media resolution works for DP2.webp and York art
    assert paths.resolve_media_file("DP2.webp").is_file()
    assert paths.resolve_media_file("York_Character_Art-e1622018782835-327x1024.png").is_file()

    # Drop a ReShade_Setup_6.8.0.exe SFX ZIP into mods_source/
    sfx_path = paths.mods_source_dir / "ReShade_Setup_6.8.0.exe"
    sfx_path.write_bytes(
        b"MZ"
        + _make_zip_bytes(
            {
                "ReShade32.dll": b"RS32_BYTES",
                "ReShade32.json": b'{"file_format_version":"1.0.0","layer":{"name":"VK_LAYER_reshade"}}',
            }
        )
    )

    zf_zip = _make_zip_bytes({"scripts/ZachFix.asi": b"ZF", "ZachFix.ini": b"[Display]\nHeight=720\n"})

    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "ZachFix/releases/latest" in url:
            return httpx.Response(
                200,
                json={
                    "tag_name": "v0.2.6",
                    "assets": [
                        {"name": "ZachFix.zip", "browser_download_url": "https://dl.test/zf.zip"}
                    ],
                },
            )
        if "dl.test/zf.zip" in url:
            return httpx.Response(200, content=zf_zip)
        return httpx.Response(404)

    gh = GitHubClient(paths.cache_dir, client=httpx.Client(transport=httpx.MockTransport(_handler)))
    cfg = ManagerConfig(game_dir=str(gdir), first_run_completed=False)
    win = MainWindow(paths, cfg=cfg, gh=gh)
    qtbot.addWidget(win)

    assert win.findChild(QPushButton, "reloadThemeBtn") is None

    monkeypatch.setattr("dpmm.core.graphics_stack.winreg", None)
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **kw: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **kw: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(SetupDialog, "exec", lambda self: 1)

    win.show()
    qtbot.waitUntil(lambda: (gdir / "ZachFix.ini").is_file(), timeout=3000)
    QApplication.processEvents()
    assert not win._bg_source.isNull()
    assert win._bg_source.width() == 1920 and win._bg_source.height() == 1080
    assert not win._bg_sharp.isNull()
    assert not win._bg_frosted.isNull()
    assert win._bg_sharp.size() == win._bg_frosted.size()

    assert (gdir / "scripts" / "ZachFix.asi").is_file()
    assert (gdir / "ZachFix" / "textures" / "override").is_dir()
    assert (gdir / "ZachFix" / "glyphs").is_dir()
    assert win.modsListWidget.count() == 1
    assert win.modsListWidget.item(0).sizeHint().height() >= 48
    settings_btn = win.findChild(QPushButton, "modSettingsBtn_zachfix")
    assert settings_btn is not None and settings_btn.minimumHeight() >= 30

    # Catalog row height check too
    win.navBrowseModsBtn.click()
    assert win.catalogListWidget.count() == 1
    assert win.catalogListWidget.item(0).sizeHint().height() >= 48

    # SetupDialog centers on show and Install ReShade installs directly
    dlg = SetupDialog(paths, cfg=cfg, gh=gh)
    qtbot.addWidget(dlg)
    dlg.move(0, 0)
    dlg.show()
    QApplication.processEvents()
    avail = (dlg.screen() or QApplication.primaryScreen()).availableGeometry()
    if avail.width() > dlg.width() + 20:
        assert dlg.x() > 0 or dlg.y() > 0

    dlg.apiVulkanRadio.setChecked(True)
    dlg.detectReshadeBtn.click()
    assert (gdir / "ReShade32.dll").read_bytes() == b"RS32_BYTES"
    assert (gdir / "ReShade32.json").is_file()
    assert dlg.reshadeEnableCheck.isChecked()
    assert "Installed (Vulkan)" in dlg.reshadeStatusLabel.text()

    dlg.apiDx9Radio.setChecked(True)
    dlg.detectReshadeBtn.click()
    assert (gdir / "d3d9.dll").read_bytes() == b"RS32_BYTES"
    assert not (gdir / "ReShade32.json").exists()
    assert "Installed (DX9)" in dlg.reshadeStatusLabel.text()


def test_beta03_live_save_watcher_auto_backup_and_fk_icon(
    qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib.util
    from dpmm.gui.save_watcher import SaveBackupWatcher
    from dpmm.gui.ui_loader import apply_app_icon

    spec = importlib.util.spec_from_file_location("dpmm_build_script", REPO_ROOT / "build.py")
    assert spec is not None and spec.loader is not None
    build_script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(build_script)

    paths = _make_isolated_paths(tmp_path)
    gdir = tmp_path / "game"
    (gdir / "savedata").mkdir(parents=True)
    (gdir / "DP.exe").write_bytes(_make_minimal_pe32())
    sav = gdir / "savedata" / "dp.sav"
    sav.write_bytes(b"INITIAL_SAVE")

    # Icon loading and PyInstaller --icon flag check
    icon = apply_app_icon(QApplication.instance(), paths)
    assert not icon.isNull()
    cmd = build_script.build_command(REPO_ROOT, build_script.parse_args([]))
    assert "--icon" in cmd
    assert any(part.endswith("FK.ico") for part in cmd)

    # Watcher ignores initial save, triggers on change, and SaveManagerDialog shows Auto row + toggle
    cfg = ManagerConfig(game_dir=str(gdir), first_run_completed=True, auto_save_backup=True)
    watcher = SaveBackupWatcher(paths, cfg, debounce_ms=20, poll_interval_ms=60000)
    watcher.configure(gdir, True)
    assert watcher.check_now() is None

    sav.write_bytes(b"IN_GAME_AUTOSAVE_1")
    created = watcher.check_now()
    assert created is not None and created.is_auto_backup is True

    dlg = SaveManagerDialog(paths, cfg=cfg, game_dir=gdir, watcher=watcher)
    qtbot.addWidget(dlg)
    assert dlg.autoBackupCheck is not None and dlg.autoBackupCheck.isChecked()
    assert dlg.backupsTable.rowCount() == 1
    assert dlg.backupsTable.item(0, 4).text() == "Auto"

    # Toggling autoBackupCheck off persists config and stops watcher
    dlg.autoBackupCheck.setChecked(False)
    assert cfg.auto_save_backup is False
    assert load_config(paths.config_file).auto_save_backup is False
    sav.write_bytes(b"IN_GAME_AUTOSAVE_2")
    assert watcher.check_now() is None
    watcher.stop()


def test_beta04_theme_checkbox_radio_and_multires_fk_ico(qtbot, tmp_path: Path) -> None:
    import struct
    from PySide6.QtGui import QIcon

    paths = _make_isolated_paths(tmp_path)
    for icon_name in ("check_unchecked.png", "check_checked.png", "radio_unchecked.png", "radio_checked.png"):
        assert (paths.resource_root / "themes" / icon_name).is_file()

    app = QApplication.instance()
    assert app is not None
    qss = load_theme(app, paths)
    assert "__THEME_DIR__" not in qss
    assert "QCheckBox::indicator:checked" in qss
    assert "QRadioButton::indicator:checked" in qss
    assert "check_checked.png" in qss
    assert "radio_checked.png" in qss

    ico_path = paths.resolve_media_file("FK.ico")
    assert ico_path.is_file()
    raw = ico_path.read_bytes()
    _, typ, count = struct.unpack_from("<HHH", raw, 0)
    assert typ == 1 and count >= 6
    widths = {((raw[6 + i * 16]) or 256) for i in range(count)}
    assert {16, 32, 48, 128, 256}.issubset(widths)
    assert not QIcon(str(ico_path)).isNull()


def test_beta051_setup_restore_game_button_and_single_instance_guard(
    qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dpmm.core.pe_patcher import apply_4gb_patch
    from dpmm.main import SingleInstanceGuard, main as dpmm_main, single_instance_key_for_root

    # --- SetupDialog.restoreGameBtn UI flow ---
    paths = _make_isolated_paths(tmp_path)
    gdir = tmp_path / "game"
    (gdir / "savedata").mkdir(parents=True)
    orig_exe = _make_minimal_pe32()
    (gdir / "DP.exe").write_bytes(orig_exe)
    (gdir / "savedata" / "dp.sav").write_bytes(b"USER_SAVE")
    apply_4gb_patch(gdir / "DP.exe")
    (gdir / "winmm.dll").write_bytes(b"ASI")
    (gdir / "d3d9.dll").write_bytes(b"DXVK")

    cfg = ManagerConfig(
        game_dir=str(gdir),
        graphics_api="vulkan",
        reshade_enabled=True,
        hkcu_vulkan_layer=True,
        first_run_completed=True,
    )
    save_config(paths.config_file, cfg)

    monkeypatch.setattr("dpmm.core.graphics_stack.winreg", None)
    dlg = SetupDialog(paths, cfg=cfg)
    qtbot.addWidget(dlg)
    assert dlg.restoreGameBtn is not None

    monkeypatch.setattr(QMessageBox, "question", lambda *a, **kw: QMessageBox.StandardButton.No)
    dlg.restoreGameBtn.click()
    assert (gdir / "winmm.dll").is_file()
    assert is_laa_patched(gdir / "DP.exe")

    info_calls: list[str] = []
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **kw: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **kw: (info_calls.append(str(a)), QMessageBox.StandardButton.Ok)[1])
    dlg.restoreGameBtn.click()

    assert len(info_calls) == 1
    assert not (gdir / "winmm.dll").exists()
    assert not (gdir / "d3d9.dll").exists()
    assert (gdir / "DP.exe").read_bytes() == orig_exe
    assert not (gdir / "DP.exe.Backup").exists()
    assert (gdir / "savedata" / "dp.sav").read_bytes() == b"USER_SAVE"
    assert dlg.apiDx9Radio.isChecked()
    assert not dlg.reshadeEnableCheck.isChecked()
    assert not dlg.hkcuVulkanCheck.isChecked()
    assert dlg.asiStatusLabel.text() == "Not installed"
    assert dlg.patchStatusLabel.text() == "Unpatched (2GB limit)"

    # --- SingleInstanceGuard lock + IPC activation ---
    lock_dir = tmp_path / "locks"
    key = f"dpmm_test_guard_{tmp_path.name}"
    g1 = SingleInstanceGuard(key=key, lock_dir=lock_dir)
    g2 = SingleInstanceGuard(key=key, lock_dir=lock_dir)
    activated: list[str] = []
    g1.set_activate_callback(lambda: activated.append("raised"))
    try:
        assert g1.acquire() is True
        assert g2.acquire() is False
        assert g2.notify_existing() is True
        qtbot.waitUntil(lambda: activated == ["raised"], timeout=2000)
    finally:
        g2.release()
        g1.release()

    g3 = SingleInstanceGuard(key=key, lock_dir=lock_dir)
    try:
        assert g3.acquire() is True
    finally:
        g3.release()

    # --- dpmm.main.main rejects second instance without touching config or creating MainWindow ---
    second_root = tmp_path / "app_root_2"
    second_root.mkdir()
    sentinel_cfg = second_root / "config.json"
    sentinel_cfg.write_text('{"sentinel": true}', encoding="utf-8")

    app_key = single_instance_key_for_root(second_root)
    holder = SingleInstanceGuard(key=app_key)
    holder_hits: list[str] = []
    holder.set_activate_callback(lambda: holder_hits.append("focused"))
    monkeypatch.setattr("dpmm.main.MainWindow", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Should not create second MainWindow")))
    try:
        assert holder.acquire() is True
        rc = dpmm_main(["--app-root", str(second_root), "--no-first-run"])
        assert rc == 0
        qtbot.waitUntil(lambda: holder_hits == ["focused"], timeout=2000)
        assert sentinel_cfg.read_text(encoding="utf-8") == '{"sentinel": true}'
    finally:
        holder.release()


def test_beta052_remove_mod_buttons_row_and_bottom_bar(
    qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _make_isolated_paths(tmp_path)
    gdir = tmp_path / "game"
    (gdir / "scripts").mkdir(parents=True)
    (gdir / "DP.exe").write_bytes(_make_minimal_pe32())
    (gdir / "vanilla.txt").write_bytes(b"ORIG_VANILLA")

    zip_a = tmp_path / "mod_a.zip"
    zip_a.write_bytes(
        _make_zip_bytes(
            {
                "scripts/shared.asi": b"A_ASI",
                "vanilla.txt": b"MOD_A_VANILLA",
                "mod_a.ini": b"[General]\nEnabled=1\n",
            }
        )
    )
    zip_b = tmp_path / "mod_b.zip"
    zip_b.write_bytes(_make_zip_bytes({"scripts/shared.asi": b"B_ASI", "extra/b.bin": b"B_ONLY"}))

    res_a = import_archive(zip_a, "mod_a", paths, mod_name="Mod A")
    res_b = import_archive(zip_b, "mod_b", paths, mod_name="Mod B")

    cfg = ManagerConfig(
        game_dir=str(gdir),
        first_run_completed=True,
        mods=[
            ModEntry(mod_id="mod_a", name="Mod A", enabled=True, order=0, files=res_a.files),
            ModEntry(mod_id="mod_b", name="Mod B", enabled=True, order=1, files=res_b.files),
        ],
    )
    save_config(paths.config_file, cfg)
    deploy_mods(cfg, paths)
    assert (gdir / "extra" / "b.bin").is_file()
    assert (gdir / "vanilla.txt").read_bytes() == b"MOD_A_VANILLA"

    win = MainWindow(paths, cfg=cfg)
    qtbot.addWidget(win)
    win.show()

    assert win.removeModBtn is not None
    assert not win.removeModBtn.isEnabled()
    assert win.conflictBannerLabel.isVisible()
    assert win.findChild(QPushButton, "modRemoveBtn_mod_a") is None
    assert win.findChild(QPushButton, "modRemoveBtn_mod_b") is None

    # Canceling removal via bottom Remove leaves mod intact
    win.modsListWidget.setCurrentRow(1)
    assert win.removeModBtn.isEnabled()
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **kw: QMessageBox.StandardButton.No)
    win.removeModBtn.click()
    assert [m.mod_id for m in cfg.mods] == ["mod_a", "mod_b"]
    assert (gdir / "extra" / "b.bin").is_file()

    # Confirming bottom Remove on mod_b undeploys mod_b, restores mod_a winner, deletes staging/defaults
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **kw: QMessageBox.StandardButton.Yes)
    win.removeModBtn.click()
    assert [m.mod_id for m in cfg.mods] == ["mod_a"]
    assert not (gdir / "extra" / "b.bin").exists()
    assert (gdir / "scripts" / "shared.asi").read_bytes() == b"A_ASI"
    assert not (paths.mods_dir / "mod_b").exists()
    assert not (paths.defaults_dir / "mod_b").exists()
    assert not win.conflictBannerLabel.isVisible()
    assert "Removed 'Mod B'" in win.statusLabel.text()

    # Selecting remaining mod_a enables bottom Remove button and clicking removes it + restores vanilla
    win.modsListWidget.setCurrentRow(0)
    assert win.removeModBtn.isEnabled()
    win.removeModBtn.click()
    assert cfg.mods == []
    assert win.modsListWidget.count() == 0
    assert not win.removeModBtn.isEnabled()
    assert (gdir / "vanilla.txt").read_bytes() == b"ORIG_VANILLA"
    assert not (gdir / "scripts" / "shared.asi").exists()
    assert not (paths.mods_dir / "mod_a").exists()
    assert load_config(paths.config_file).mods == []


def test_beta053_conflict_overwrite_button_and_confirmation(
    qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _make_isolated_paths(tmp_path)
    gdir = tmp_path / "game"
    gdir.mkdir()
    (gdir / "DP.exe").write_bytes(_make_minimal_pe32())

    zip_a = tmp_path / "mod_a.zip"
    zip_a.write_bytes(_make_zip_bytes({"scripts/shared.asi": b"A_ASI", "unique_a.bin": b"UA"}))
    zip_b = tmp_path / "mod_b.zip"
    zip_b.write_bytes(_make_zip_bytes({"scripts/shared.asi": b"B_ASI", "unique_b.bin": b"UB"}))

    res_a = import_archive(zip_a, "mod_a", paths, mod_name="Mod A")
    res_b = import_archive(zip_b, "mod_b", paths, mod_name="Mod B")

    cfg = ManagerConfig(
        game_dir=str(gdir),
        first_run_completed=True,
        mods=[
            ModEntry(mod_id="mod_a", name="Mod A", enabled=True, order=0, files=res_a.files),
            ModEntry(mod_id="mod_b", name="Mod B", enabled=True, order=1, files=res_b.files),
        ],
    )
    save_config(paths.config_file, cfg)
    deploy_mods(cfg, paths)

    win = MainWindow(paths, cfg=cfg)
    qtbot.addWidget(win)
    win.show()

    assert win.overwriteConflictsBtn is not None
    assert win.conflictBannerLabel.isVisible()
    assert win.overwriteConflictsBtn.isVisible()

    # Answering No cancels without deleting conflicting duplicate
    prompts: list[str] = []
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda _parent, title, text, *a: (prompts.append(text), QMessageBox.StandardButton.No)[1],
    )
    win.overwriteConflictsBtn.click()
    assert len(prompts) == 1
    assert "Are you sure" in prompts[0]
    assert "Mod B" in prompts[0] and "Mod A" in prompts[0]
    assert (paths.mods_dir / "mod_a" / "scripts" / "shared.asi").is_file()
    assert win.conflictBannerLabel.isVisible()
    assert win.overwriteConflictsBtn.isVisible()

    # Answering Yes resolves conflict (keeps Mod B, removes duplicate from Mod A) and hides banner + button
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **kw: QMessageBox.StandardButton.Yes)
    win.overwriteConflictsBtn.click()
    assert not (paths.mods_dir / "mod_a" / "scripts" / "shared.asi").exists()
    assert (paths.mods_dir / "mod_a" / "unique_a.bin").is_file()
    assert (paths.mods_dir / "mod_b" / "scripts" / "shared.asi").read_bytes() == b"B_ASI"
    assert (gdir / "scripts" / "shared.asi").read_bytes() == b"B_ASI"
    assert not win.conflictBannerLabel.isVisible()
    assert not win.overwriteConflictsBtn.isVisible()
    assert "Overwrote 1 conflicting file(s)" in win.statusLabel.text()


def test_beta054_remove_button_position_steam_launch_copy_and_command_args(
    qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QHBoxLayout
    from dpmm.gui.setup_dialog import build_steam_launch_option
    from dpmm.main import main as dpmm_main

    paths = _make_isolated_paths(tmp_path)
    fake_exe = paths.app_root / "DeadlyPremonitionModManager.exe"
    fake_exe.write_bytes(b"MZ")

    # MainWindow: removeModBtn is immediately left of restoreVanillaBtn in myModsActionsLayout
    win = MainWindow(paths, cfg=ManagerConfig(first_run_completed=True))
    qtbot.addWidget(win)
    actions_layout = win.findChild(QHBoxLayout, "myModsActionsLayout")
    assert actions_layout is not None
    order_names: list[str] = []
    for i in range(actions_layout.count()):
        w = actions_layout.itemAt(i).widget()
        if w is not None:
            order_names.append(w.objectName())
    assert order_names == [
        "importModBtn",
        "moveUpBtn",
        "moveDownBtn",
        "checkUpdatesBtn",
        "removeModBtn",
        "restoreVanillaBtn",
        "launchGameBtn",
    ]

    # SetupDialog: Steam launch option detects path automatically (non-frozen & frozen) and copies on click
    dlg = SetupDialog(paths, cfg=ManagerConfig(first_run_completed=True))
    qtbot.addWidget(dlg)
    dlg.show()
    QApplication.processEvents()

    expected_cmd = f'"{fake_exe.resolve()}" %command%'
    assert dlg.steamLaunchEdit is not None
    assert dlg.steamCopyHintLabel is not None
    assert dlg.steamLaunchEdit.isReadOnly()
    assert dlg.steamLaunchEdit.text() == expected_cmd
    gap_px = dlg.steamCopyHintLabel.geometry().top() - dlg.steamLaunchEdit.geometry().bottom()
    assert gap_px >= 10, f"Expected generous gap between steamLaunchEdit and steamCopyHintLabel, got {gap_px}px"

    QApplication.clipboard().clear()
    qtbot.mouseClick(dlg.steamLaunchEdit, Qt.MouseButton.LeftButton)
    assert QApplication.clipboard().text() == expected_cmd
    assert "Copied to clipboard" in dlg.steamCopyHintLabel.text()

    frozen_exe = tmp_path / "portable" / "DeadlyPremonitionModManager.exe"
    frozen_exe.parent.mkdir()
    frozen_exe.write_bytes(b"MZ")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(frozen_exe))
    assert build_steam_launch_option(paths) == f'"{frozen_exe.resolve()}" %command%'

    # dpmm.main.main ignores Steam %command% positional arguments without SystemExit
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    created: list[str] = []
    monkeypatch.setattr(
        "dpmm.main.MainWindow",
        lambda p, cfg=None: (created.append("ok"), win)[1],
    )
    steam_app_root = tmp_path / "steam_launch_root"
    steam_app_root.mkdir()
    try:
        rc = dpmm_main(
            [
                "--app-root",
                str(steam_app_root),
                "--no-first-run",
                r"D:\Games\Deadly Premonition\DPLauncher.exe",
            ]
        )
        assert rc == 0
        assert created == ["ok"]
    finally:
        guard = getattr(win, "_instance_guard", None)
        if guard is not None:
            guard.release()


def test_beta056_sidebar_log_button_and_live_log_dialog(
    qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from PySide6.QtWidgets import QVBoxLayout
    from dpmm.core.live_log import Win32DebugStringListener

    paths = _make_isolated_paths(tmp_path)
    gdir = tmp_path / "game"
    (gdir / "scripts" / "CrashLogs").mkdir(parents=True)
    (gdir / "DP.exe").write_bytes(_make_minimal_pe32())
    dxvk_log = gdir / "DP_d3d9.log"
    dxvk_log.write_text("info: DXVK booted\nwarn: OpenVR missing\n", encoding="utf-8")
    rs_log = gdir / "ReShade.log"
    rs_log.write_text("ERROR | Shader compile failure\n", encoding="utf-8")

    cfg = ManagerConfig(game_dir=str(gdir), first_run_completed=True)
    win = MainWindow(paths, cfg=cfg)
    qtbot.addWidget(win)
    win.show()

    # openLogBtn must sit directly above openSetupBtn in sidebarLayout
    sidebar_layout = win.findChild(QVBoxLayout, "sidebarLayout")
    assert sidebar_layout is not None
    btn_names = [
        sidebar_layout.itemAt(i).widget().objectName()
        for i in range(sidebar_layout.count())
        if sidebar_layout.itemAt(i).widget() is not None
    ]
    assert btn_names.index("openLogBtn") == btn_names.index("openSetupBtn") - 1

    monkeypatch.setattr(Win32DebugStringListener, "start", lambda self: False)
    win.openLogBtn.click()
    dlg = win._log_dialog
    assert dlg is not None and dlg.isVisible()
    assert "DXVK booted" in dlg.logOutputView.toPlainText()
    assert "Shader compile failure" in dlg.logOutputView.toPlainText()

    # Live append while open
    with dxvk_log.open("a", encoding="utf-8") as fh:
        fh.write("info: Swapchain created\n")
    dlg.poll_now()
    assert "Swapchain created" in dlg.logOutputView.toPlainText()

    # Errors-only filter hides plain INFO lines
    dlg.errorsOnlyCheck.setChecked(True)
    filtered_text = dlg.logOutputView.toPlainText()
    assert "OpenVR missing" in filtered_text
    assert "Shader compile failure" in filtered_text
    assert "Swapchain created" not in filtered_text
    dlg.errorsOnlyCheck.setChecked(False)

    # Search filter and Copy All
    dlg.searchFilterEdit.setText("Swapchain")
    assert "Swapchain created" in dlg.logOutputView.toPlainText()
    assert "Shader compile failure" not in dlg.logOutputView.toPlainText()
    dlg.copyLogBtn.click()
    assert "Swapchain created" in QApplication.clipboard().text()
    dlg.searchFilterEdit.clear()

    # Pause / Clear / Save Log / Close cleanly
    dlg.pauseLogBtn.click()
    assert dlg.pauseLogBtn.text() == "Resume"
    with dxvk_log.open("a", encoding="utf-8") as fh:
        fh.write("info: While paused\n")
    dlg.poll_now()
    assert "While paused" not in dlg.logOutputView.toPlainText()

    dlg.pauseLogBtn.click()
    assert dlg.pauseLogBtn.text() == "Pause"
    assert "While paused" in dlg.logOutputView.toPlainText()

    out_log = tmp_path / "exported.log"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **kw: (str(out_log), ""))
    dlg.exportLogBtn.click()
    assert "While paused" in out_log.read_text(encoding="utf-8")

    dlg.clearLogBtn.click()
    assert dlg.logOutputView.toPlainText() == ""
    win.close()


def test_beta057_setup_mod_dialog_github_install_check_updates_and_row_update(
    qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QDialog, QHBoxLayout

    paths = _make_isolated_paths(tmp_path)
    gdir = tmp_path / "game"
    gdir.mkdir()
    (gdir / "DP.exe").write_bytes(_make_minimal_pe32())

    state = {"tag": "v1.0.0"}
    v1_zip = _make_zip_bytes(
        {
            "scripts/NiceMod.asi": b"NICE_V1",
            "scripts/NiceMod.ini": b"[Main]\nVal=1\n",
        }
    )
    v2_zip = _make_zip_bytes(
        {
            "scripts/NiceMod.asi": b"NICE_V2",
            "scripts/NiceMod.ini": b"[Main]\nVal=1\n",
        }
    )

    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/repos/tester/NiceMod/releases/latest"):
            tag = state["tag"]
            dl = f"https://dl.test/nice_{tag}.zip"
            return httpx.Response(
                200,
                json={"tag_name": tag, "assets": [{"name": f"NiceMod-{tag}.zip", "browser_download_url": dl}]},
            )
        if url == "https://dl.test/nice_v1.0.0.zip":
            return httpx.Response(200, content=v1_zip)
        if url == "https://dl.test/nice_v2.0.0.zip":
            return httpx.Response(200, content=v2_zip)
        return httpx.Response(404)

    gh = GitHubClient(paths.cache_dir, client=httpx.Client(transport=httpx.MockTransport(_handler)))
    cfg = ManagerConfig(game_dir=str(gdir), first_run_completed=True)
    win = MainWindow(paths, cfg=cfg, gh=gh)
    qtbot.addWidget(win)
    win.show()

    assert win.importModBtn.text() == "Setup Mod"
    assert win.checkUpdatesBtn is not None and win.checkUpdatesBtn.text() == "Check Updates"

    def _drive_github_install() -> None:
        for w in QApplication.topLevelWidgets():
            if isinstance(w, QDialog) and w.isVisible() and w.objectName() == "setupModDialog":
                local_radio = w.findChild(QRadioButton, "localModeRadio")
                local_edit = w.findChild(QLineEdit, "localPathEdit")
                browse_btn = w.findChild(QPushButton, "browseLocalBtn")
                gh_radio = w.findChild(QRadioButton, "githubModeRadio")
                url_edit = w.findChild(QLineEdit, "githubUrlEdit")
                inst_btn = w.findChild(QPushButton, "installModBtn")
                assert (
                    local_radio is not None
                    and local_edit is not None
                    and browse_btn is not None
                    and gh_radio is not None
                    and url_edit is not None
                    and inst_btn is not None
                )
                assert local_radio.isChecked() and not gh_radio.isChecked()
                assert local_edit.isEnabled() and browse_btn.isEnabled() and not url_edit.isEnabled()

                gh_radio.setChecked(True)
                assert gh_radio.isChecked() and not local_radio.isChecked()
                assert not local_edit.isEnabled() and not browse_btn.isEnabled() and url_edit.isEnabled()

                local_radio.setChecked(True)
                assert local_radio.isChecked() and not gh_radio.isChecked()

                gh_radio.setChecked(True)
                assert gh_radio.isChecked() and not local_radio.isChecked()
                url_edit.setText("https://github.com/tester/NiceMod/releases")
                inst_btn.click()

    QTimer.singleShot(20, _drive_github_install)
    win.importModBtn.click()

    assert len(cfg.mods) == 1
    mod_id = cfg.mods[0].mod_id
    assert cfg.mods[0].version == "v1.0.0"
    assert cfg.mods[0].source == "github:tester/NiceMod"
    assert (gdir / "scripts" / "NiceMod.asi").read_bytes() == b"NICE_V1"
    assert win.findChild(QPushButton, f"modUpdateBtn_{mod_id}") is None

    # Check Updates when newer tag exists on GitHub -> Update button appears immediately left of Settings
    state["tag"] = "v2.0.0"
    info_msgs: list[str] = []
    monkeypatch.setattr(
        QMessageBox,
        "information",
        lambda _p, _t, txt, *a: (info_msgs.append(txt), QMessageBox.StandardButton.Ok)[1],
    )
    win.checkUpdatesBtn.click()
    assert any("v2.0.0" in m for m in info_msgs)

    row_widget = win.modsListWidget.itemWidget(win.modsListWidget.item(0))
    row_layout = row_widget.layout()
    assert isinstance(row_layout, QHBoxLayout)
    row_names = [
        row_layout.itemAt(i).widget().objectName()
        for i in range(row_layout.count())
        if row_layout.itemAt(i).widget() is not None
    ]
    upd_idx = row_names.index(f"modUpdateBtn_{mod_id}")
    set_idx = row_names.index(f"modSettingsBtn_{mod_id}")
    assert upd_idx == set_idx - 1

    update_btn = win.findChild(QPushButton, f"modUpdateBtn_{mod_id}")
    assert update_btn is not None
    update_btn.click()

    assert cfg.mods[0].version == "v2.0.0"
    assert (gdir / "scripts" / "NiceMod.asi").read_bytes() == b"NICE_V2"
    active_row = win.modsListWidget.itemWidget(win.modsListWidget.item(0))
    assert active_row is not None and active_row.findChild(QPushButton, f"modUpdateBtn_{mod_id}") is None
    assert "v2.0.0" in win.statusLabel.text()


def test_beta058_gist_catalog_force_refresh_and_repo_update_tracking(
    qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dpmm.core.github_client import DEFAULT_CATALOG_URL

    assert (
        DEFAULT_CATALOG_URL
        == "https://gist.githubusercontent.com/Behelit09/741fd93b2f79ce0337320af24b9a427c/raw/DPModList.json"
    )

    paths = _make_isolated_paths(tmp_path)
    gdir = tmp_path / "game"
    gdir.mkdir()
    (gdir / "DP.exe").write_bytes(_make_minimal_pe32())

    mapfix_zip = _make_zip_bytes({"scripts/MapFix.asi": b"MAPFIX"})
    state = {"include_second": False}

    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == DEFAULT_CATALOG_URL:
            items = [
                {
                    "id": "MapFix",
                    "name": "DeadlyPremonition-MapFix",
                    "repo": "Behelit09/Deadly-Premonition-The-Director-s-Cut-MapFix",
                    "version": "0.4.0",
                    "description": "Map fix",
                }
            ]
            if state["include_second"]:
                items.append(
                    {
                        "id": "DeadlyPremonition-FreeCam",
                        "name": "DeadlyPremonition-FreeCam",
                        "repo": "Behelit09/DeadlyPremonition-FreeCam",
                        "version": "1.2.4",
                        "description": "FreeCam",
                    }
                )
            return httpx.Response(200, json=items)
        if url.endswith("/repos/Behelit09/Deadly-Premonition-The-Director-s-Cut-MapFix/releases/latest"):
            return httpx.Response(
                200,
                json={
                    "tag_name": "0.4.0",
                    "assets": [
                        {
                            "name": "MapFix-0.4.0.zip",
                            "browser_download_url": "https://dl.test/mapfix.zip",
                        }
                    ],
                },
            )
        if url == "https://dl.test/mapfix.zip":
            return httpx.Response(200, content=mapfix_zip)
        return httpx.Response(404)

    gh = GitHubClient(
        paths.cache_dir,
        client=httpx.Client(transport=httpx.MockTransport(_handler)),
        cache_ttl_seconds=3600.0,
    )
    cfg = ManagerConfig(game_dir=str(gdir), first_run_completed=True)
    win = MainWindow(paths, cfg=cfg, gh=gh)
    qtbot.addWidget(win)

    win.navBrowseModsBtn.click()
    assert win.catalogListWidget.count() == 1

    # Simulate Gist edit while cache TTL has not expired -> Refresh Catalog bypasses fresh cache
    state["include_second"] = True
    win.refreshCatalogBtn.click()
    assert win.catalogListWidget.count() == 2

    installed_popups: list[tuple[str, str]] = []
    monkeypatch.setattr(
        QMessageBox,
        "information",
        lambda _p, title, txt, *a: (installed_popups.append((title, txt)), QMessageBox.StandardButton.Ok)[1],
    )
    install_btn = win.findChild(QPushButton, "installCatalogBtn_MapFix")
    assert install_btn is not None
    install_btn.click()

    assert installed_popups == [("Installed", "'DeadlyPremonition-MapFix' has been installed.")]
    assert len(cfg.mods) == 1
    assert cfg.mods[0].source == "github:Behelit09/Deadly-Premonition-The-Director-s-Cut-MapFix"
    assert (gdir / "scripts" / "MapFix.asi").read_bytes() == b"MAPFIX"


def test_v070_reshade_options_button_enablement_and_dialog_install(
    qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QCheckBox, QDialog, QVBoxLayout
    from dpmm.core.graphics_stack import install_reshade_to_game
    from dpmm.core.reshade_options import ADDONS_INI_URL, EFFECT_PACKAGES_INI_URL

    paths = _make_isolated_paths(tmp_path)
    gdir = tmp_path / "game"
    gdir.mkdir()
    (gdir / "DP.exe").write_bytes(_make_minimal_pe32())
    (paths.mods_source_dir / "ReShade_Setup_6.8.0_Addon.exe").write_bytes(
        _make_zip_bytes(
            {
                "ReShade32.dll": b"RS32",
                "ReShade32.json": b'{"layer": {"name": "VK_LAYER_reshade"}}',
            }
        )
    )

    slim_zip = _make_zip_bytes(
        {
            "reshade-shaders-slim/Shaders/DisplayDepth.fx": b"// dd",
            "reshade-shaders-slim/Textures/lut.png": b"LUT",
        }
    )
    eff_ini = (
        "[00]\n"
        "Enabled=1\n"
        "Required=1\n"
        "PackageName=Standard effects\n"
        "PackageDescription=Core utility shaders\n"
        "InstallPath=.\\reshade-shaders\\Shaders\n"
        "TextureInstallPath=.\\reshade-shaders\\Textures\n"
        "DownloadUrl=https://dl.test/slim.zip\n"
        "[01]\n"
        "PackageName=OptionalFX\n"
        "PackageDescription=Extra shaders\n"
        "DownloadUrl=https://dl.test/opt.zip\n"
    )
    addons_ini = (
        "[00]\n"
        "PackageName=Swap chain override\n"
        "PackageDescription=Windowed override\n"
        "DownloadUrl32=https://dl.test/swapchain_override.addon32\n"
    )

    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == EFFECT_PACKAGES_INI_URL:
            return httpx.Response(200, text=eff_ini)
        if url == ADDONS_INI_URL:
            return httpx.Response(200, text=addons_ini)
        if url == "https://dl.test/slim.zip":
            return httpx.Response(200, content=slim_zip)
        if url == "https://dl.test/swapchain_override.addon32":
            return httpx.Response(200, content=b"ADDON32_DATA")
        return httpx.Response(404)

    gh = GitHubClient(paths.cache_dir, client=httpx.Client(transport=httpx.MockTransport(_handler)))
    cfg = ManagerConfig(game_dir=str(gdir), graphics_api="vulkan", reshade_enabled=False, first_run_completed=True)
    win = MainWindow(paths, cfg=cfg, gh=gh)
    qtbot.addWidget(win)
    win.show()

    # Button placement above Setup and initially disabled when ReShade is not installed
    sidebar_layout = win.findChild(QVBoxLayout, "sidebarLayout")
    assert sidebar_layout is not None
    btn_names = [
        sidebar_layout.itemAt(i).widget().objectName()
        for i in range(sidebar_layout.count())
        if sidebar_layout.itemAt(i).widget() is not None
    ]
    assert btn_names.index("openReshadeOptionsBtn") < btn_names.index("openSetupBtn")
    assert win.openReshadeOptionsBtn is not None and not win.openReshadeOptionsBtn.isEnabled()

    # Install ReShade -> ReShade Options button activates
    install_reshade_to_game(gdir, paths, "vulkan")
    cfg.reshade_enabled = True
    win._refresh_reshade_options_button()
    assert win.openReshadeOptionsBtn.isEnabled()

    info_popups: list[tuple[str, str]] = []
    monkeypatch.setattr(
        QMessageBox,
        "information",
        lambda _p, title, txt, *a: (info_popups.append((title, txt)), QMessageBox.StandardButton.Ok)[1],
    )
    errors: list[BaseException] = []
    attempts = {"n": 0}

    def _drive_reshade_options() -> None:
        attempts["n"] += 1
        target = next(
            (
                w
                for w in QApplication.topLevelWidgets()
                if isinstance(w, QDialog) and w.isVisible() and w.objectName() == "reshadeOptionsDialog"
            ),
            None,
        )
        if target is None:
            if attempts["n"] < 50:
                QTimer.singleShot(20, _drive_reshade_options)
            return
        try:
            from PySide6.QtWidgets import QAbstractItemView

            assert (
                target.effectsListWidget.verticalScrollMode()
                == QAbstractItemView.ScrollMode.ScrollPerPixel
            )
            assert target.effectsListWidget.verticalScrollBar().singleStep() >= 16
            assert (
                target.addonsListWidget.verticalScrollMode()
                == QAbstractItemView.ScrollMode.ScrollPerPixel
            )
            eff0 = target.findChild(QCheckBox, "effectCheck_00")
            eff1 = target.findChild(QCheckBox, "effectCheck_01")
            addon0 = target.findChild(QCheckBox, "addonCheck_00")
            inst_btn = target.findChild(QPushButton, "installReshadeOptionsBtn")
            assert eff0 is not None and eff1 is not None and addon0 is not None and inst_btn is not None
            assert eff0.isChecked() and not eff1.isChecked() and not addon0.isChecked()
            addon0.setChecked(True)
            inst_btn.click()
        except BaseException as exc:
            errors.append(exc)
            target.reject()

    QTimer.singleShot(20, _drive_reshade_options)
    win.openReshadeOptionsBtn.click()
    assert not errors

    assert (gdir / "reshade-shaders" / "Shaders" / "DisplayDepth.fx").read_bytes() == b"// dd"
    assert (gdir / "reshade-shaders" / "Textures" / "lut.png").read_bytes() == b"LUT"
    assert (gdir / "swapchain_override.addon32").read_bytes() == b"ADDON32_DATA"
    assert any(title == "ReShade Options Installed" for title, _ in info_popups)


def test_v071_reshade_options_tristate_expand_pick_one_and_select_all(
    qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from PySide6.QtCore import Qt, QTimer
    from PySide6.QtWidgets import QCheckBox, QDialog, QWidget
    from dpmm.core.graphics_stack import install_reshade_to_game
    from dpmm.core.reshade_options import ADDONS_INI_URL, EFFECT_PACKAGES_INI_URL

    paths = _make_isolated_paths(tmp_path)
    gdir = tmp_path / "game"
    gdir.mkdir()
    (gdir / "DP.exe").write_bytes(_make_minimal_pe32())
    (paths.mods_source_dir / "ReShade_Setup_6.8.0_Addon.exe").write_bytes(
        _make_zip_bytes(
            {
                "ReShade32.dll": b"RS32",
                "ReShade32.json": b'{"layer": {"name": "VK_LAYER_reshade"}}',
            }
        )
    )
    install_reshade_to_game(gdir, paths, "vulkan")

    sweetfx_zip = _make_zip_bytes(
        {
            "SweetFX-master/Shaders/ReShade.fxh": b"// header",
            "SweetFX-master/Shaders/CAS.fx": b"// cas",
            "SweetFX-master/Shaders/SMAA.fx": b"// smaa",
        }
    )
    eff_ini = (
        "[00]\n"
        "PackageName=SweetFX\n"
        "PackageDescription=Classic shaders\n"
        "DownloadUrl=https://dl.test/sweetfx.zip\n"
        "EffectFiles=CAS.fx,SMAA.fx\n"
    )
    addons_ini = ""

    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == EFFECT_PACKAGES_INI_URL:
            return httpx.Response(200, text=eff_ini)
        if url == ADDONS_INI_URL:
            return httpx.Response(200, text="[99]\n")
        if url == "https://dl.test/sweetfx.zip":
            return httpx.Response(200, content=sweetfx_zip)
        return httpx.Response(404)

    gh = GitHubClient(paths.cache_dir, client=httpx.Client(transport=httpx.MockTransport(_handler)))
    cfg = ManagerConfig(game_dir=str(gdir), graphics_api="vulkan", reshade_enabled=True, first_run_completed=True)
    win = MainWindow(paths, cfg=cfg, gh=gh)
    qtbot.addWidget(win)
    win.show()

    monkeypatch.setattr(QMessageBox, "information", lambda *a: QMessageBox.StandardButton.Ok)
    errors: list[BaseException] = []
    attempts = {"n": 0}

    def _drive_tristate() -> None:
        attempts["n"] += 1
        target = next(
            (
                w
                for w in QApplication.topLevelWidgets()
                if isinstance(w, QDialog) and w.isVisible() and w.objectName() == "reshadeOptionsDialog"
            ),
            None,
        )
        if target is None:
            if attempts["n"] < 50:
                QTimer.singleShot(20, _drive_tristate)
            return
        try:
            pkg_cb = target.findChild(QCheckBox, "effectCheck_00")
            sub_box = target.findChild(QWidget, "effectsSubWidget_00")
            fx0 = target.findChild(QCheckBox, "effectFileCheck_00_0")
            fx1 = target.findChild(QCheckBox, "effectFileCheck_00_1")
            inst_btn = target.findChild(QPushButton, "installReshadeOptionsBtn")
            assert pkg_cb and sub_box and fx0 and fx1 and inst_btn
            assert pkg_cb.checkState() == Qt.CheckState.Unchecked
            assert not sub_box.isVisible()

            # 1st click -> PartiallyChecked, expands author's effects list with none checked yet
            pkg_cb.click()
            assert pkg_cb.checkState() == Qt.CheckState.PartiallyChecked
            assert sub_box.isVisible()
            assert not fx0.isChecked() and not fx1.isChecked()

            # 2nd click -> Checked (selects ALL effects)
            pkg_cb.click()
            assert pkg_cb.checkState() == Qt.CheckState.Checked
            assert fx0.isChecked() and fx1.isChecked()

            # 3rd click -> Unchecked (clears and collapses), then 1st click again and pick ONLY CAS.fx
            pkg_cb.click()
            assert pkg_cb.checkState() == Qt.CheckState.Unchecked
            assert not sub_box.isVisible()

            pkg_cb.click()
            assert pkg_cb.checkState() == Qt.CheckState.PartiallyChecked
            fx0.setChecked(True)  # CAS.fx only
            assert not fx1.isChecked()
            inst_btn.click()
        except BaseException as exc:
            errors.append(exc)
            target.reject()

    QTimer.singleShot(20, _drive_tristate)
    win.openReshadeOptionsBtn.click()
    assert not errors

    assert (gdir / "reshade-shaders" / "Shaders" / "CAS.fx").is_file()
    assert (gdir / "reshade-shaders" / "Shaders" / "ReShade.fxh").is_file()
    assert not (gdir / "reshade-shaders" / "Shaders" / "SMAA.fx").exists()



