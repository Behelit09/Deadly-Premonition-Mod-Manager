"""Opaque-box E2E tests for F11 (Main Window) and F12 (Setup, INI Settings & Save Dialogs)."""

from __future__ import annotations

import inspect
import json
import subprocess
from pathlib import Path

import pytest


# ---------------------------------------------------------------------------
# Local helpers (no top-level dpmm / PySide6 imports)
# ---------------------------------------------------------------------------


def _find_widget(root, object_name: str):
    from PySide6.QtCore import QObject

    if root.objectName() == object_name:
        return root
    return root.findChild(QObject, object_name)


def _patch_dialogs_nonblocking(monkeypatch, *, confirm_yes: bool = True):
    from PySide6.QtWidgets import QMessageBox

    calls: list[tuple[str, str, str]] = []
    answer = (
        QMessageBox.StandardButton.Yes
        if confirm_yes
        else QMessageBox.StandardButton.No
    )

    def _make_handler(kind: str, ret):
        def _handler(parent, title, text, *args, **kwargs):
            calls.append((kind, str(title), str(text)))
            return ret

        return _handler

    monkeypatch.setattr(QMessageBox, "question", _make_handler("question", answer))
    monkeypatch.setattr(
        QMessageBox,
        "information",
        _make_handler("information", QMessageBox.StandardButton.Ok),
    )
    monkeypatch.setattr(
        QMessageBox,
        "warning",
        _make_handler("warning", QMessageBox.StandardButton.Ok),
    )
    monkeypatch.setattr(
        QMessageBox,
        "critical",
        _make_handler("critical", QMessageBox.StandardButton.Ok),
    )
    return calls


def _patch_github_client(monkeypatch, mock_github_http):
    import httpx
    import dpmm.core.github_client as gh_mod

    real_client_cls = httpx.Client
    transport = getattr(mock_github_http, "transport", None) or getattr(
        mock_github_http.client, "_transport", None
    )
    assert transport is not None, "mock_github_http must expose transport or client._transport"

    def _mocked_httpx_client(*args, **kwargs):
        kwargs["transport"] = transport
        kwargs.setdefault("follow_redirects", True)
        return real_client_cls(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", _mocked_httpx_client)

    orig_cls = gh_mod.GitHubClient

    class _PatchedGitHubClient(orig_cls):
        def __init__(self, cache_dir: Path, client=None):
            super().__init__(cache_dir, client=mock_github_http.client)

    monkeypatch.setattr(gh_mod, "GitHubClient", _PatchedGitHubClient)
    return _PatchedGitHubClient


def _construct_with_sig(cls, cfg=None, paths=None, gh_client=None, extra=None):
    sig = inspect.signature(cls.__init__)
    kwargs = {}
    for pname in sig.parameters:
        if pname == "self":
            continue
        if pname in ("cfg", "config") and cfg is not None:
            kwargs[pname] = cfg
        elif pname in ("paths", "app_paths") and paths is not None:
            kwargs[pname] = paths
        elif pname in ("gh", "gh_client", "github_client") and gh_client is not None:
            kwargs[pname] = gh_client
        elif extra and pname in extra:
            kwargs[pname] = extra[pname]
    return cls(**kwargs)


def _construct_main_window(cfg, paths, gh_client=None):
    from dpmm.config import save_config
    from dpmm.gui.main_window import MainWindow

    save_config(paths.config_file, cfg)
    return _construct_with_sig(MainWindow, cfg=cfg, paths=paths, gh_client=gh_client)


def _find_list_row_widget_info(list_widget, needle: str):
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QCheckBox, QLabel, QPushButton

    for row in range(list_widget.count()):
        item = list_widget.item(row)
        w = list_widget.itemWidget(item)
        texts = [item.text()]
        data_val = item.data(Qt.ItemDataRole.UserRole)
        if data_val is not None:
            texts.append(str(data_val))
        if w is not None:
            for lbl in w.findChildren(QLabel):
                texts.append(lbl.text())
            for chk in w.findChildren(QCheckBox):
                texts.append(chk.text())
            for btn in w.findChildren(QPushButton):
                texts.append(btn.text())
        if any(needle.lower() in t.lower() for t in texts if t):
            return row, item, w
    return None, None, None


def _toggle_mod_row(list_widget, qapp, needle: str, enabled: bool):
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QAbstractButton, QCheckBox

    row, item, w = _find_list_row_widget_info(list_widget, needle)
    assert item is not None, f"Mod row matching {needle!r} not found in modsListWidget"
    if w is not None:
        checks = w.findChildren(QCheckBox)
        if not checks:
            checks = [b for b in w.findChildren(QAbstractButton) if b.isCheckable()]
        if checks:
            chk = checks[0]
            if chk.isChecked() != enabled:
                chk.click()
                qapp.processEvents()
            return
    target_state = Qt.CheckState.Checked if enabled else Qt.CheckState.Unchecked
    if item.checkState() != target_state:
        item.setCheckState(target_state)
        qapp.processEvents()


def _find_mod_settings_button(list_widget, needle: str):
    from PySide6.QtWidgets import QPushButton

    _, item, w = _find_list_row_widget_info(list_widget, needle)
    assert item is not None and w is not None, f"Row widget for {needle!r} not found"
    buttons = w.findChildren(QPushButton)
    for btn in buttons:
        txt = (btn.text() + " " + btn.objectName()).lower()
        if "setting" in txt or "ini" in txt or "config" in txt:
            return btn
    assert buttons, f"No QPushButton found in row {needle!r}"
    return buttons[0]


def _make_ini_dialog(mod_entry, paths, cfg):
    from dpmm.gui.ini_dialog import IniSettingsDialog

    mod_dir = paths.mods_dir / mod_entry.mod_id
    defaults_dir = paths.defaults_dir / mod_entry.mod_id
    ini_files = sorted(mod_dir.rglob("*.ini"))
    extra = {
        "mod_id": mod_entry.mod_id,
        "mod": mod_entry,
        "mod_entry": mod_entry,
        "ini_files": ini_files,
        "defaults_dir": defaults_dir,
        "mod_dir": mod_dir,
        "game_dir": Path(cfg.game_dir) if cfg.game_dir else None,
        "schema_path": paths.assets_dir / "zachfix_schema.json",
    }
    return _construct_with_sig(IniSettingsDialog, cfg=cfg, paths=paths, extra=extra)


def _make_save_dialog(cfg, paths):
    from dpmm.config import save_config
    from dpmm.gui.save_dialog import SaveManagerDialog

    save_config(paths.config_file, cfg)
    extra = {"game_dir": Path(cfg.game_dir) if cfg.game_dir else None}
    return _construct_with_sig(SaveManagerDialog, cfg=cfg, paths=paths, extra=extra)


def _make_setup_dialog(cfg, paths, gh_client=None):
    from dpmm.config import save_config
    from dpmm.gui.setup_dialog import SetupDialog

    save_config(paths.config_file, cfg)
    return _construct_with_sig(SetupDialog, cfg=cfg, paths=paths, gh_client=gh_client)


def _table_find_row(table, needle: str) -> int | None:
    for r in range(table.rowCount()):
        for c in range(table.columnCount()):
            cell = table.item(r, c)
            if cell is not None and needle.lower() in cell.text().lower():
                return r
    return None


# ===========================================================================
# F11 — Main Window (My Mods & Browse Mods)
# ===========================================================================


@pytest.mark.tier1
def test_e2e_f11_t1_01_startup_and_sidebar_navigation(qapp, qtbot, e2e_env, monkeypatch):
    """E2E-F11-T1-01: Startup lands on My Mods and sidebar buttons switch pages cleanly."""
    from PySide6.QtCore import Qt

    _patch_dialogs_nonblocking(monkeypatch)
    e2e_env.cfg.first_run_completed = True
    win = _construct_main_window(e2e_env.cfg, e2e_env.paths)
    qtbot.addWidget(win)
    win.show()
    qapp.processEvents()

    stack = _find_widget(win, "pageStack")
    my_page = _find_widget(win, "myModsPage")
    browse_page = _find_widget(win, "browseModsPage")
    nav_my = _find_widget(win, "navMyModsBtn")
    nav_browse = _find_widget(win, "navBrowseModsBtn")
    open_setup = _find_widget(win, "openSetupBtn")
    open_save = _find_widget(win, "openSaveManagerBtn")

    assert stack.currentWidget() is my_page
    for btn in (open_setup, open_save):
        assert btn.isEnabled() and btn.isVisible()

    qtbot.mouseClick(nav_browse, Qt.MouseButton.LeftButton)
    qapp.processEvents()
    assert stack.currentWidget() is browse_page

    qtbot.mouseClick(nav_my, Qt.MouseButton.LeftButton)
    qapp.processEvents()
    assert stack.currentWidget() is my_page


@pytest.mark.tier1
def test_e2e_f11_t1_02_my_mods_list_rendering_and_toggle_deploy(
    qapp, qtbot, e2e_env, archive_builder, monkeypatch
):
    """E2E-F11-T1-02: My Mods renders rows with settings/toggle; toggling deploys & removes."""
    from dpmm.config import ModEntry, load_config
    from dpmm.core.archive_importer import import_archive
    from dpmm.core.deployer import deploy_mods

    _patch_dialogs_nonblocking(monkeypatch)
    zip_a = archive_builder.make_zip(
        "mod_a.zip",
        {"scripts/alpha.asi": b"ALPHA_ASI", "scripts/alpha.ini": b"[A]\nKey=1\n"},
    )
    zip_b = archive_builder.make_zip(
        "mod_b.zip",
        {"scripts/beta.asi": b"BETA_ASI"},
    )

    res_a = import_archive(zip_a, "mod_a", e2e_env.paths, mod_name="Alpha Mod")
    res_b = import_archive(zip_b, "mod_b", e2e_env.paths, mod_name="Beta Mod")

    e2e_env.cfg.first_run_completed = True
    e2e_env.cfg.mods = [
        ModEntry(mod_id="mod_a", name="Alpha Mod", enabled=True, order=0, files=res_a.files),
        ModEntry(mod_id="mod_b", name="Beta Mod", enabled=False, order=1, files=res_b.files),
    ]
    deploy_mods(e2e_env.cfg, e2e_env.paths)
    assert (e2e_env.game_dir / "scripts" / "alpha.asi").is_file()
    assert not (e2e_env.game_dir / "scripts" / "beta.asi").exists()

    win = _construct_main_window(e2e_env.cfg, e2e_env.paths)
    qtbot.addWidget(win)
    win.show()
    qapp.processEvents()

    mods_list = _find_widget(win, "modsListWidget")
    assert mods_list.count() == 2

    # Toggle Beta ON
    _toggle_mod_row(mods_list, qapp, "Beta Mod", True)
    assert (e2e_env.game_dir / "scripts" / "beta.asi").read_bytes() == b"BETA_ASI"
    persisted = load_config(e2e_env.paths.config_file)
    assert next(m for m in persisted.mods if m.mod_id == "mod_b").enabled is True

    # Toggle Alpha OFF
    _toggle_mod_row(mods_list, qapp, "Alpha Mod", False)
    assert not (e2e_env.game_dir / "scripts" / "alpha.asi").exists()
    persisted = load_config(e2e_env.paths.config_file)
    assert next(m for m in persisted.mods if m.mod_id == "mod_a").enabled is False


@pytest.mark.tier1
def test_e2e_f11_t1_03_load_order_reordering_and_conflict_banner(
    qapp, qtbot, e2e_env, archive_builder, monkeypatch
):
    """E2E-F11-T1-03: Conflict banner displays overlapping path; moveUpBtn flips winning file."""
    from PySide6.QtCore import Qt
    from dpmm.config import ModEntry, load_config
    from dpmm.core.archive_importer import import_archive
    from dpmm.core.deployer import deploy_mods

    _patch_dialogs_nonblocking(monkeypatch)
    zip_first = archive_builder.make_zip("first.zip", {"scripts/shared.txt": b"FROM_FIRST"})
    zip_second = archive_builder.make_zip("second.zip", {"scripts/shared.txt": b"FROM_SECOND"})

    res_1 = import_archive(zip_first, "mod_first", e2e_env.paths, mod_name="First Mod")
    res_2 = import_archive(zip_second, "mod_second", e2e_env.paths, mod_name="Second Mod")

    e2e_env.cfg.first_run_completed = True
    e2e_env.cfg.mods = [
        ModEntry(mod_id="mod_first", name="First Mod", enabled=True, order=0, files=res_1.files),
        ModEntry(mod_id="mod_second", name="Second Mod", enabled=True, order=1, files=res_2.files),
    ]
    deploy_mods(e2e_env.cfg, e2e_env.paths)
    assert (e2e_env.game_dir / "scripts" / "shared.txt").read_bytes() == b"FROM_SECOND"

    win = _construct_main_window(e2e_env.cfg, e2e_env.paths)
    qtbot.addWidget(win)
    win.show()
    qapp.processEvents()

    banner = _find_widget(win, "conflictBannerLabel")
    assert banner.isVisible()
    assert "shared.txt" in banner.text() or "conflict" in banner.text().lower()

    mods_list = _find_widget(win, "modsListWidget")
    row, _, _ = _find_list_row_widget_info(mods_list, "Second Mod")
    mods_list.setCurrentRow(row)
    qapp.processEvents()

    move_up = _find_widget(win, "moveUpBtn")
    qtbot.mouseClick(move_up, Qt.MouseButton.LeftButton)
    qapp.processEvents()

    # Now Second Mod is first (order=0) and First Mod is last (order=1) -> First Mod wins!
    assert (e2e_env.game_dir / "scripts" / "shared.txt").read_bytes() == b"FROM_FIRST"
    persisted = load_config(e2e_env.paths.config_file)
    ordered_ids = [m.mod_id for m in sorted(persisted.mods, key=lambda m: m.order)]
    assert ordered_ids == ["mod_second", "mod_first"]


@pytest.mark.tier1
def test_e2e_f11_t1_04_import_archive_and_restore_vanilla(
    qapp, qtbot, e2e_env, archive_builder, monkeypatch
):
    """E2E-F11-T1-04: importModBtn imports & deploys mod; restoreVanillaBtn restores exact vanilla."""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QFileDialog

    _patch_dialogs_nonblocking(monkeypatch, confirm_yes=True)
    vanilla_target = e2e_env.game_dir / "updata" / "test.bin"
    vanilla_target.parent.mkdir(parents=True, exist_ok=True)
    vanilla_target.write_bytes(b"ORIGINAL_VANILLA_BYTES")

    mod_zip = archive_builder.make_zip(
        "overhaul.zip",
        {
            "updata/test.bin": b"MODDED_BYTES",
            "scripts/extra.asi": b"EXTRA_ASI",
        },
    )
    monkeypatch.setattr(
        QFileDialog,
        "getOpenFileName",
        lambda *args, **kwargs: (str(mod_zip), "Archives (*.zip)"),
    )

    e2e_env.cfg.first_run_completed = True
    win = _construct_main_window(e2e_env.cfg, e2e_env.paths)
    qtbot.addWidget(win)
    win.show()
    qapp.processEvents()

    def _drive_setup_mod_local() -> None:
        from PySide6.QtWidgets import QApplication, QDialog, QPushButton

        for w in QApplication.topLevelWidgets():
            if isinstance(w, QDialog) and w.isVisible() and w.objectName() == "setupModDialog":
                w.findChild(QPushButton, "browseLocalBtn").click()
                w.findChild(QPushButton, "installModBtn").click()

    from PySide6.QtCore import QTimer

    QTimer.singleShot(20, _drive_setup_mod_local)
    import_btn = _find_widget(win, "importModBtn")
    qtbot.mouseClick(import_btn, Qt.MouseButton.LeftButton)
    qapp.processEvents()

    mods_list = _find_widget(win, "modsListWidget")
    assert mods_list.count() == 1
    _toggle_mod_row(mods_list, qapp, "overhaul", True)
    assert vanilla_target.read_bytes() == b"MODDED_BYTES"
    assert (e2e_env.game_dir / "scripts" / "extra.asi").is_file()

    restore_btn = _find_widget(win, "restoreVanillaBtn")
    qtbot.mouseClick(restore_btn, Qt.MouseButton.LeftButton)
    qapp.processEvents()

    assert vanilla_target.read_bytes() == b"ORIGINAL_VANILLA_BYTES"
    assert not (e2e_env.game_dir / "scripts" / "extra.asi").exists()


@pytest.mark.tier1
def test_e2e_f11_t1_05_launch_game_with_mocked_popen(qapp, qtbot, e2e_env, monkeypatch):
    """E2E-F11-T1-05: launchGameBtn invokes subprocess.Popen with DP.exe, cwd=game_dir, VK_ADD_LAYER_PATH."""
    from PySide6.QtCore import Qt

    _patch_dialogs_nonblocking(monkeypatch)
    popen_calls: list[dict] = []

    class _FakeProc:
        pid = 9999
        returncode = None

        def poll(self):
            return None

        def wait(self, timeout=None):
            return 0

    def _fake_popen(cmd, *args, **kwargs):
        popen_calls.append({"cmd": cmd, "args": args, "kwargs": kwargs})
        return _FakeProc()

    monkeypatch.setattr(subprocess, "Popen", _fake_popen)

    e2e_env.cfg.first_run_completed = True
    e2e_env.cfg.graphics_api = "vulkan"
    e2e_env.cfg.reshade_enabled = True
    (e2e_env.game_dir / "ReShade32.json").write_text("{}", encoding="utf-8")

    win = _construct_main_window(e2e_env.cfg, e2e_env.paths)
    qtbot.addWidget(win)
    win.show()
    qapp.processEvents()

    launch_btn = _find_widget(win, "launchGameBtn")
    qtbot.mouseClick(launch_btn, Qt.MouseButton.LeftButton)
    qapp.processEvents()

    assert len(popen_calls) == 1
    call = popen_calls[0]
    cmd_str = " ".join(call["cmd"]) if isinstance(call["cmd"], (list, tuple)) else str(call["cmd"])
    assert "DP.exe" in cmd_str
    cwd = call["kwargs"].get("cwd")
    assert cwd is not None and Path(cwd).resolve() == e2e_env.game_dir.resolve()
    env = call["kwargs"].get("env", {})
    assert str(e2e_env.game_dir) in env.get("VK_ADD_LAYER_PATH", "")


@pytest.mark.tier1
def test_e2e_f11_t1_06_browse_mods_catalog_refresh_and_install(
    qapp, qtbot, e2e_env, mock_github_http, monkeypatch
):
    """E2E-F11-T1-06: Browse Mods displays catalog, refreshes, and installs ZachFix into My Mods."""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QPushButton
    from dpmm.core.github_client import GitHubClient

    _patch_dialogs_nonblocking(monkeypatch)
    _patch_github_client(monkeypatch, mock_github_http)

    gh_client = GitHubClient(
        cache_dir=e2e_env.paths.cache_dir, client=mock_github_http.client
    )
    e2e_env.cfg.first_run_completed = True
    win = _construct_main_window(
        e2e_env.cfg, e2e_env.paths, gh_client=gh_client
    )
    qtbot.addWidget(win)
    win.show()
    qapp.processEvents()

    qtbot.mouseClick(_find_widget(win, "navBrowseModsBtn"), Qt.MouseButton.LeftButton)
    qapp.processEvents()

    refresh_btn = _find_widget(win, "refreshCatalogBtn")
    qtbot.mouseClick(refresh_btn, Qt.MouseButton.LeftButton)
    qapp.processEvents()

    catalog_list = _find_widget(win, "catalogListWidget")
    assert catalog_list.count() >= 1
    row, item, row_widget = _find_list_row_widget_info(catalog_list, "ZachFix")
    assert item is not None

    if row_widget is not None:
        install_btns = [
            b
            for b in row_widget.findChildren(QPushButton)
            if any(k in b.text().lower() for k in ("install", "download", "get", "add"))
        ] or row_widget.findChildren(QPushButton)
        assert install_btns, "Catalog row should provide an Install button"
        qtbot.mouseClick(install_btns[0], Qt.MouseButton.LeftButton)
    else:
        catalog_list.setCurrentRow(row)
        catalog_list.itemDoubleClicked.emit(item)
    qapp.processEvents()

    qtbot.mouseClick(_find_widget(win, "navMyModsBtn"), Qt.MouseButton.LeftButton)
    qapp.processEvents()
    mods_list = _find_widget(win, "modsListWidget")
    _, z_item, _ = _find_list_row_widget_info(mods_list, "ZachFix")
    assert z_item is not None


@pytest.mark.tier2
def test_e2e_f11_t2_01_browse_mods_bundled_catalog_fallback_on_network_error(
    qapp, qtbot, e2e_env, mock_github_http, monkeypatch
):
    """E2E-F11-T2-01: Browse Mods falls back to bundled assets/catalog.json when offline."""
    import httpx
    from PySide6.QtCore import Qt
    from dpmm.core.github_client import GitHubClient

    _patch_dialogs_nonblocking(monkeypatch)
    _patch_github_client(monkeypatch, mock_github_http)
    mock_github_http.set_failure("catalog.json", httpx.ConnectError("offline"))
    mock_github_http.set_failure("Behelit09", httpx.ConnectError("offline"))

    gh_client = GitHubClient(
        cache_dir=e2e_env.paths.cache_dir, client=mock_github_http.client
    )
    e2e_env.cfg.first_run_completed = True
    win = _construct_main_window(
        e2e_env.cfg, e2e_env.paths, gh_client=gh_client
    )
    qtbot.addWidget(win)
    win.show()
    qapp.processEvents()

    qtbot.mouseClick(_find_widget(win, "navBrowseModsBtn"), Qt.MouseButton.LeftButton)
    qapp.processEvents()
    qtbot.mouseClick(_find_widget(win, "refreshCatalogBtn"), Qt.MouseButton.LeftButton)
    qapp.processEvents()

    catalog_list = _find_widget(win, "catalogListWidget")
    _, item, _ = _find_list_row_widget_info(catalog_list, "ZachFix")
    assert item is not None
    status = _find_widget(win, "statusLabel")
    assert status.text().strip() != ""


@pytest.mark.tier2
def test_e2e_f11_t2_02_launch_game_when_game_dir_missing_or_invalid(
    qapp, qtbot, e2e_env, monkeypatch
):
    """E2E-F11-T2-02: launchGameBtn aborts safely without Popen when game_dir is invalid."""
    from PySide6.QtCore import Qt

    msg_calls = _patch_dialogs_nonblocking(monkeypatch)
    popen_calls = []
    monkeypatch.setattr(
        subprocess, "Popen", lambda *a, **kw: popen_calls.append((a, kw))
    )

    e2e_env.cfg.first_run_completed = True
    e2e_env.cfg.game_dir = ""
    win = _construct_main_window(e2e_env.cfg, e2e_env.paths)
    qtbot.addWidget(win)
    win.show()
    qapp.processEvents()

    qtbot.mouseClick(_find_widget(win, "launchGameBtn"), Qt.MouseButton.LeftButton)
    qapp.processEvents()

    assert popen_calls == []
    status_text = _find_widget(win, "statusLabel").text()
    assert msg_calls or status_text.strip() != ""


@pytest.mark.tier2
def test_e2e_f11_t2_03_move_up_down_boundaries_and_no_selection(
    qapp, qtbot, e2e_env, archive_builder, monkeypatch
):
    """E2E-F11-T2-03: moveUpBtn / moveDownBtn at boundaries or no selection never crash."""
    from PySide6.QtCore import Qt
    from dpmm.config import ModEntry, load_config
    from dpmm.core.archive_importer import import_archive

    _patch_dialogs_nonblocking(monkeypatch)
    z1 = archive_builder.make_zip("m1.zip", {"scripts/m1.asi": b"1"})
    z2 = archive_builder.make_zip("m2.zip", {"scripts/m2.asi": b"2"})
    r1 = import_archive(z1, "m1", e2e_env.paths, mod_name="Mod One")
    r2 = import_archive(z2, "m2", e2e_env.paths, mod_name="Mod Two")

    e2e_env.cfg.first_run_completed = True
    e2e_env.cfg.mods = [
        ModEntry(mod_id="m1", name="Mod One", enabled=True, order=0, files=r1.files),
        ModEntry(mod_id="m2", name="Mod Two", enabled=True, order=1, files=r2.files),
    ]
    win = _construct_main_window(e2e_env.cfg, e2e_env.paths)
    qtbot.addWidget(win)
    win.show()
    qapp.processEvents()

    mods_list = _find_widget(win, "modsListWidget")
    move_up = _find_widget(win, "moveUpBtn")
    move_down = _find_widget(win, "moveDownBtn")

    mods_list.setCurrentRow(-1)
    qtbot.mouseClick(move_up, Qt.MouseButton.LeftButton)
    qtbot.mouseClick(move_down, Qt.MouseButton.LeftButton)

    mods_list.setCurrentRow(0)
    qtbot.mouseClick(move_up, Qt.MouseButton.LeftButton)

    mods_list.setCurrentRow(1)
    qtbot.mouseClick(move_down, Qt.MouseButton.LeftButton)
    qapp.processEvents()

    persisted = load_config(e2e_env.paths.config_file)
    assert [m.mod_id for m in sorted(persisted.mods, key=lambda m: m.order)] == ["m1", "m2"]


@pytest.mark.tier2
def test_e2e_f11_t2_04_import_malicious_zip_slip_archive(
    qapp, qtbot, e2e_env, archive_builder, monkeypatch
):
    """E2E-F11-T2-04: Importing a Zip Slip archive via importModBtn is blocked cleanly."""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QFileDialog

    msg_calls = _patch_dialogs_nonblocking(monkeypatch)
    evil_zip = archive_builder.make_zip("evil.zip", {"../../evil.dll": b"EVIL"})
    monkeypatch.setattr(
        QFileDialog,
        "getOpenFileName",
        lambda *args, **kwargs: (str(evil_zip), "Archives (*.zip)"),
    )

    e2e_env.cfg.first_run_completed = True
    win = _construct_main_window(e2e_env.cfg, e2e_env.paths)
    qtbot.addWidget(win)
    win.show()
    qapp.processEvents()

    def _drive_setup_mod_evil() -> None:
        from PySide6.QtWidgets import QApplication, QDialog, QPushButton

        for w in QApplication.topLevelWidgets():
            if isinstance(w, QDialog) and w.isVisible() and w.objectName() == "setupModDialog":
                w.findChild(QPushButton, "browseLocalBtn").click()
                w.findChild(QPushButton, "installModBtn").click()
                w.reject()

    from PySide6.QtCore import QTimer

    QTimer.singleShot(20, _drive_setup_mod_evil)
    qtbot.mouseClick(_find_widget(win, "importModBtn"), Qt.MouseButton.LeftButton)
    qapp.processEvents()

    assert _find_widget(win, "modsListWidget").count() == 0
    assert not (e2e_env.paths.app_root.parent / "evil.dll").exists()
    assert not (e2e_env.paths.app_root / "evil.dll").exists()
    status_text = _find_widget(win, "statusLabel").text()
    assert msg_calls or status_text.strip() != ""


@pytest.mark.tier2
def test_e2e_f11_t2_05_conflict_banner_clears_when_conflicting_mod_disabled(
    qapp, qtbot, e2e_env, archive_builder, monkeypatch
):
    """E2E-F11-T2-05: Disabling one conflicting mod clears/hides conflictBannerLabel."""
    from dpmm.config import ModEntry
    from dpmm.core.archive_importer import import_archive
    from dpmm.core.deployer import deploy_mods

    _patch_dialogs_nonblocking(monkeypatch)
    z1 = archive_builder.make_zip("c1.zip", {"scripts/dup.asi": b"ONE"})
    z2 = archive_builder.make_zip("c2.zip", {"scripts/dup.asi": b"TWO"})
    r1 = import_archive(z1, "c1", e2e_env.paths, mod_name="Conflict One")
    r2 = import_archive(z2, "c2", e2e_env.paths, mod_name="Conflict Two")

    e2e_env.cfg.first_run_completed = True
    e2e_env.cfg.mods = [
        ModEntry(mod_id="c1", name="Conflict One", enabled=True, order=0, files=r1.files),
        ModEntry(mod_id="c2", name="Conflict Two", enabled=True, order=1, files=r2.files),
    ]
    deploy_mods(e2e_env.cfg, e2e_env.paths)

    win = _construct_main_window(e2e_env.cfg, e2e_env.paths)
    qtbot.addWidget(win)
    win.show()
    qapp.processEvents()

    banner = _find_widget(win, "conflictBannerLabel")
    assert banner.isVisible()

    mods_list = _find_widget(win, "modsListWidget")
    _toggle_mod_row(mods_list, qapp, "Conflict Two", False)

    assert (not banner.isVisible()) or (banner.text().strip() == "")


@pytest.mark.tier2
def test_e2e_f11_t2_06_settings_button_on_mod_with_no_ini_files(
    qapp, qtbot, e2e_env, archive_builder, monkeypatch
):
    """E2E-F11-T2-06: Mod with zero .ini files disables Settings button or shows clean notice."""
    from PySide6.QtCore import Qt
    from dpmm.config import ModEntry
    from dpmm.core.archive_importer import import_archive

    msg_calls = _patch_dialogs_nonblocking(monkeypatch)
    z = archive_builder.make_zip("no_ini.zip", {"scripts/cool.asi": b"COOL"})
    res = import_archive(z, "no_ini", e2e_env.paths, mod_name="Cool ASI")

    e2e_env.cfg.first_run_completed = True
    e2e_env.cfg.mods = [
        ModEntry(mod_id="no_ini", name="Cool ASI", enabled=True, order=0, files=res.files)
    ]

    win = _construct_main_window(e2e_env.cfg, e2e_env.paths)
    qtbot.addWidget(win)
    win.show()
    qapp.processEvents()

    mods_list = _find_widget(win, "modsListWidget")
    settings_btn = _find_mod_settings_button(mods_list, "Cool ASI")
    if settings_btn.isEnabled() and settings_btn.isVisible():
        qtbot.mouseClick(settings_btn, Qt.MouseButton.LeftButton)
        qapp.processEvents()
        status_text = _find_widget(win, "statusLabel").text()
        assert msg_calls or "ini" in status_text.lower() or "no " in status_text.lower()
    else:
        assert not settings_btn.isEnabled() or not settings_btn.isVisible()


# ===========================================================================
# F12 — Setup, INI Settings & Save Dialogs
# ===========================================================================


@pytest.mark.tier1
def test_e2e_f12_t1_01_first_launch_auto_open_and_sidebar_reopen_setup(
    qapp, qtbot, e2e_env, monkeypatch
):
    """E2E-F12-T1-01: SetupDialog auto-opens on first launch, marks completed, and reopens."""
    from PySide6.QtCore import Qt, QTimer
    from PySide6.QtWidgets import QApplication, QDialog
    from dpmm.config import load_config

    _patch_dialogs_nonblocking(monkeypatch)
    seen_titles: list[str] = []

    def _auto_close_setup():
        for w in QApplication.topLevelWidgets():
            if isinstance(w, QDialog) and w.isVisible():
                if _find_widget(w, "gameDirEdit") is not None:
                    seen_titles.append(w.objectName() or w.windowTitle())
                    close_btn = _find_widget(w, "closeBtn")
                    if close_btn is not None:
                        close_btn.click()
                    else:
                        w.accept()

    timer = QTimer()
    timer.setInterval(40)
    timer.timeout.connect(_auto_close_setup)
    timer.start()

    try:
        e2e_env.cfg.first_run_completed = False
        win = _construct_main_window(e2e_env.cfg, e2e_env.paths)
        qtbot.addWidget(win)
        win.show()
        qtbot.waitUntil(lambda: len(seen_titles) >= 1, timeout=3000)
        qapp.processEvents()

        persisted = load_config(e2e_env.paths.config_file)
        assert persisted.first_run_completed is True

        qtbot.mouseClick(_find_widget(win, "openSetupBtn"), Qt.MouseButton.LeftButton)
        qtbot.waitUntil(lambda: len(seen_titles) >= 2, timeout=3000)
    finally:
        timer.stop()


@pytest.mark.tier1
def test_e2e_f12_t1_02_setup_dialog_full_hardware_platform_actions(
    qapp, qtbot, e2e_env, archive_builder, mock_github_http, isolate_winreg, pe_helpers, monkeypatch
):
    """E2E-F12-T1-02: SetupDialog applies 4GB patch, ASI, ReShade, ZachFix, Vulkan+HKCU, and reverts."""
    from PySide6.QtCore import Qt
    from dpmm.core.github_client import GitHubClient
    from dpmm.core.pe_patcher import is_laa_patched

    _patch_dialogs_nonblocking(monkeypatch)
    _patch_github_client(monkeypatch, mock_github_http)

    orig_dp_bytes = (e2e_env.game_dir / "DP.exe").read_bytes()
    sfx_path = archive_builder.make_reshade_sfx_exe(
        "ReShade_Setup_6.3.3.exe", include_json=True
    )
    target_sfx = e2e_env.paths.mods_source_dir / "ReShade_Setup_6.3.3.exe"
    target_sfx.write_bytes(sfx_path.read_bytes())

    gh_client = GitHubClient(
        cache_dir=e2e_env.paths.cache_dir, client=mock_github_http.client
    )
    dlg = _make_setup_dialog(
        e2e_env.cfg, e2e_env.paths, gh_client=gh_client
    )
    qtbot.addWidget(dlg)
    dlg.show()
    qapp.processEvents()

    game_edit = _find_widget(dlg, "gameDirEdit")
    game_edit.setText(str(e2e_env.game_dir))
    qapp.processEvents()

    # 4GB Patch
    qtbot.mouseClick(_find_widget(dlg, "applyPatchBtn"), Qt.MouseButton.LeftButton)
    qapp.processEvents()
    assert (e2e_env.game_dir / "DP.exe.Backup").is_file()
    assert is_laa_patched(e2e_env.game_dir / "DP.exe")
    assert _find_widget(dlg, "patchStatusLabel").text().strip() != ""

    # ASI Loader
    qtbot.mouseClick(_find_widget(dlg, "installAsiBtn"), Qt.MouseButton.LeftButton)
    qapp.processEvents()
    assert (e2e_env.game_dir / "winmm.dll").is_file()

    # ReShade install + enable
    qtbot.mouseClick(_find_widget(dlg, "detectReshadeBtn"), Qt.MouseButton.LeftButton)
    qapp.processEvents()
    reshade_chk = _find_widget(dlg, "reshadeEnableCheck")
    assert reshade_chk.isChecked()

    # Vulkan + HKCU + Apply Graphics
    vulkan_radio = _find_widget(dlg, "apiVulkanRadio")
    if not vulkan_radio.isChecked():
        vulkan_radio.click()
    hkcu_chk = _find_widget(dlg, "hkcuVulkanCheck")
    if not hkcu_chk.isChecked():
        hkcu_chk.click()
    qapp.processEvents()

    qtbot.mouseClick(_find_widget(dlg, "applyGraphicsBtn"), Qt.MouseButton.LeftButton)
    qapp.processEvents()
    assert (e2e_env.game_dir / "d3d9.dll").is_file()
    assert (e2e_env.game_dir / "ReShade32.dll").is_file()
    assert (e2e_env.game_dir / "ReShade32.json").is_file()

    # Revert 4GB Patch
    qtbot.mouseClick(_find_widget(dlg, "revertPatchBtn"), Qt.MouseButton.LeftButton)
    qapp.processEvents()
    assert (e2e_env.game_dir / "DP.exe").read_bytes() == orig_dp_bytes


@pytest.mark.tier1
def test_e2e_f12_t1_03_ini_settings_dialog_dynamic_controls_tooltips_and_enums(
    qapp, qtbot, e2e_env, archive_builder, monkeypatch
):
    """E2E-F12-T1-03: IniSettingsDialog builds controls, ZachFix enum QComboBoxes, and tooltips."""
    from PySide6.QtWidgets import QComboBox, QWidget
    from dpmm.config import ModEntry
    from dpmm.core.archive_importer import import_archive

    _patch_dialogs_nonblocking(monkeypatch)
    schema = json.loads((e2e_env.paths.assets_dir / "zachfix_schema.json").read_text(encoding="utf-8"))
    sections = schema.get("sections", schema)
    first_sec = next(iter(sections))
    enum_sec = None
    enum_key = None
    for sec_name, sec_body in sections.items():
        if not isinstance(sec_body, dict):
            continue
        keys_map = sec_body.get("keys", sec_body.get("options", sec_body))
        if not isinstance(keys_map, dict):
            continue
        for k_name, meta in keys_map.items():
            if isinstance(meta, dict) and (
                meta.get("choices") or meta.get("options") or meta.get("enum") or meta.get("values")
            ):
                enum_sec, enum_key = sec_name, k_name
                break
        if enum_sec:
            break
    assert enum_sec and enum_key

    ini_text = (
        f"[{enum_sec}]\n"
        f"; Custom tooltip from INI comment\n"
        f"{enum_key} = 1\n"
    )
    if first_sec != enum_sec:
        first_sec_body = sections[first_sec]
        first_keys_map = (
            first_sec_body.get("keys", first_sec_body.get("options", first_sec_body))
            if isinstance(first_sec_body, dict)
            else {}
        )
        if isinstance(first_keys_map, dict) and first_keys_map:
            first_key = next(iter(first_keys_map))
            ini_text += f"\n[{first_sec}]\n; First section note\n{first_key} = 0\n"

    zf_zip = archive_builder.make_zip("zachfix.zip", {"ZachFix.ini": ini_text.encode("utf-8")})
    res = import_archive(zf_zip, "zachfix", e2e_env.paths, mod_name="ZachFix")
    entry = ModEntry(mod_id="zachfix", name="ZachFix", enabled=True, order=0, files=res.files)
    e2e_env.cfg.mods = [entry]

    dlg = _make_ini_dialog(entry, e2e_env.paths, e2e_env.cfg)
    qtbot.addWidget(dlg)
    dlg.show()
    qapp.processEvents()

    selector = _find_widget(dlg, "iniSelectorCombo")
    assert selector.count() >= 1
    assert any("ZachFix.ini" in selector.itemText(i) for i in range(selector.count()))

    container = _find_widget(dlg, "settingsFormContainer")
    combos = container.findChildren(QComboBox)
    assert len(combos) >= 1, "Expected QComboBox for ZachFix enum key"
    assert combos[0].count() >= 2

    widgets_with_tooltips = [
        w for w in container.findChildren(QWidget) if w.toolTip().strip()
    ]
    assert len(widgets_with_tooltips) >= 1


@pytest.mark.tier1
def test_e2e_f12_t1_04_ini_settings_dialog_save_and_reset_to_default(
    qapp, qtbot, e2e_env, archive_builder, monkeypatch
):
    """E2E-F12-T1-04: saveIniBtn preserves comments and protects defaults/; resetDefaultBtn restores."""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QCheckBox, QComboBox, QLineEdit, QSpinBox
    from dpmm.config import ModEntry
    from dpmm.core.archive_importer import import_archive
    from dpmm.core.deployer import deploy_mods

    _patch_dialogs_nonblocking(monkeypatch, confirm_yes=True)
    pristine_ini = (
        "; ZachFix pristine banner\n"
        "[General]\n"
        "; Toggle intro skip\n"
        "SkipIntro = 0\n"
        "CustomName = DefaultLabel\n"
    )
    zf_zip = archive_builder.make_zip(
        "zachfix_ini.zip", {"ZachFix.ini": pristine_ini.encode("utf-8")}
    )
    res = import_archive(zf_zip, "zachfix", e2e_env.paths, mod_name="ZachFix")
    entry = ModEntry(mod_id="zachfix", name="ZachFix", enabled=True, order=0, files=res.files)
    e2e_env.cfg.mods = [entry]
    deploy_mods(e2e_env.cfg, e2e_env.paths)

    staging_ini = e2e_env.paths.mods_dir / "zachfix" / "ZachFix.ini"
    default_ini = e2e_env.paths.defaults_dir / "zachfix" / "ZachFix.ini"
    deployed_ini = e2e_env.game_dir / "ZachFix.ini"
    assert default_ini.read_text(encoding="utf-8") == pristine_ini

    dlg = _make_ini_dialog(entry, e2e_env.paths, e2e_env.cfg)
    qtbot.addWidget(dlg)
    dlg.show()
    qapp.processEvents()

    container = _find_widget(dlg, "settingsFormContainer")
    changed = False
    for le in container.findChildren(QLineEdit):
        if le.text() == "DefaultLabel":
            le.setText("EditedLabel")
            changed = True
    for sb in container.findChildren(QSpinBox):
        sb.setValue(1 if sb.value() == 0 else 0)
        changed = True
    for cb in container.findChildren(QComboBox):
        if cb.count() >= 2:
            cb.setCurrentIndex(1 if cb.currentIndex() == 0 else 0)
            changed = True
    for chk in container.findChildren(QCheckBox):
        chk.setChecked(not chk.isChecked())
        changed = True
    assert changed, "Expected at least one editable widget in settingsFormContainer"
    qapp.processEvents()

    qtbot.mouseClick(_find_widget(dlg, "saveIniBtn"), Qt.MouseButton.LeftButton)
    qapp.processEvents()

    # Defaults must stay pristine; staging updated with comments preserved
    assert default_ini.read_text(encoding="utf-8") == pristine_ini
    staging_after_save = staging_ini.read_text(encoding="utf-8")
    assert "; ZachFix pristine banner" in staging_after_save
    assert "; Toggle intro skip" in staging_after_save
    assert staging_after_save != pristine_ini

    # Reset to Default
    qtbot.mouseClick(_find_widget(dlg, "resetDefaultBtn"), Qt.MouseButton.LeftButton)
    qapp.processEvents()

    assert staging_ini.read_text(encoding="utf-8") == pristine_ini
    if deployed_ini.exists():
        assert deployed_ini.read_text(encoding="utf-8") == pristine_ini


@pytest.mark.tier1
def test_e2e_f12_t1_05_save_manager_dialog_create_labeled_backup_and_table(
    qapp, qtbot, e2e_env, monkeypatch
):
    """E2E-F12-T1-05: SaveManagerDialog creates labeled backup and lists it in backupsTable."""
    from PySide6.QtCore import Qt

    _patch_dialogs_nonblocking(monkeypatch)
    sav_path = e2e_env.game_dir / "savedata" / "dp.sav"
    sav_path.parent.mkdir(parents=True, exist_ok=True)
    sav_path.write_bytes(b"SAVE_V1")

    dlg = _make_save_dialog(e2e_env.cfg, e2e_env.paths)
    qtbot.addWidget(dlg)
    dlg.show()
    qapp.processEvents()

    status_lbl = _find_widget(dlg, "saveStatusLabel")
    assert status_lbl.text().strip() != ""

    label_edit = _find_widget(dlg, "backupLabelEdit")
    label_edit.setText("chapter2")
    qtbot.mouseClick(_find_widget(dlg, "createBackupBtn"), Qt.MouseButton.LeftButton)
    qapp.processEvents()

    table = _find_widget(dlg, "backupsTable")
    assert table.rowCount() >= 1
    assert _table_find_row(table, "chapter2") is not None

    backup_files = [
        p
        for p in e2e_env.paths.save_backups_dir.rglob("*")
        if p.is_file() and p.read_bytes() == b"SAVE_V1"
    ]
    assert len(backup_files) == 1


@pytest.mark.tier1
def test_e2e_f12_t1_06_save_manager_dialog_restore_with_safety_backup_and_delete(
    qapp, qtbot, e2e_env, monkeypatch
):
    """E2E-F12-T1-06: Restore creates pre-restore safety backup; Delete removes chosen backup."""
    from PySide6.QtCore import Qt
    from dpmm.core.save_manager import create_backup

    _patch_dialogs_nonblocking(monkeypatch, confirm_yes=True)
    sav_path = e2e_env.game_dir / "savedata" / "dp.sav"
    sav_path.parent.mkdir(parents=True, exist_ok=True)
    sav_path.write_bytes(b"SAVE_V1")
    create_backup(e2e_env.game_dir, e2e_env.paths, label="slot_a")

    sav_path.write_bytes(b"SAVE_V2")

    dlg = _make_save_dialog(e2e_env.cfg, e2e_env.paths)
    qtbot.addWidget(dlg)
    dlg.show()
    qapp.processEvents()

    table = _find_widget(dlg, "backupsTable")
    row_a = _table_find_row(table, "slot_a")
    assert row_a is not None
    table.selectRow(row_a)
    table.setCurrentCell(row_a, 0)
    qapp.processEvents()

    qtbot.mouseClick(_find_widget(dlg, "restoreBackupBtn"), Qt.MouseButton.LeftButton)
    qapp.processEvents()

    assert sav_path.read_bytes() == b"SAVE_V1"
    assert table.rowCount() >= 2
    safety_files = [
        p
        for p in e2e_env.paths.save_backups_dir.rglob("*")
        if p.is_file() and p.read_bytes() == b"SAVE_V2"
    ]
    assert len(safety_files) == 1

    # Delete slot_a row
    row_a_after = _table_find_row(table, "slot_a")
    assert row_a_after is not None
    count_before_delete = table.rowCount()
    table.selectRow(row_a_after)
    table.setCurrentCell(row_a_after, 0)
    qtbot.mouseClick(_find_widget(dlg, "deleteBackupBtn"), Qt.MouseButton.LeftButton)
    qapp.processEvents()

    assert table.rowCount() == count_before_delete - 1
    assert _table_find_row(table, "slot_a") is None
    assert safety_files[0].exists()


@pytest.mark.tier2
def test_e2e_f12_t2_01_setup_dialog_invalid_game_dir_blocks_actions(
    qapp, qtbot, e2e_env, mock_github_http, monkeypatch, tmp_path: Path
):
    """E2E-F12-T2-01: Invalid gameDirEdit without DP.exe blocks Patch/ASI/Graphics safely."""
    from PySide6.QtCore import Qt
    from dpmm.core.github_client import GitHubClient

    msg_calls = _patch_dialogs_nonblocking(monkeypatch)
    _patch_github_client(monkeypatch, mock_github_http)

    empty_dir = tmp_path / "not_a_game_dir"
    empty_dir.mkdir(parents=True, exist_ok=True)
    e2e_env.cfg.game_dir = str(empty_dir)

    gh_client = GitHubClient(
        cache_dir=e2e_env.paths.cache_dir, client=mock_github_http.client
    )
    dlg = _make_setup_dialog(
        e2e_env.cfg, e2e_env.paths, gh_client=gh_client
    )
    qtbot.addWidget(dlg)
    dlg.show()
    qapp.processEvents()

    _find_widget(dlg, "gameDirEdit").setText(str(empty_dir))
    qapp.processEvents()

    qtbot.mouseClick(_find_widget(dlg, "applyPatchBtn"), Qt.MouseButton.LeftButton)
    qtbot.mouseClick(_find_widget(dlg, "installAsiBtn"), Qt.MouseButton.LeftButton)
    qtbot.mouseClick(_find_widget(dlg, "applyGraphicsBtn"), Qt.MouseButton.LeftButton)
    qapp.processEvents()

    assert list(empty_dir.iterdir()) == []
    assert msg_calls or _find_widget(dlg, "patchStatusLabel").text().strip() != ""


@pytest.mark.tier2
def test_e2e_f12_t2_02_setup_dialog_auto_detect_when_no_install_found(
    qapp, qtbot, e2e_env, isolate_winreg, patch_default_game_scan, monkeypatch
):
    """E2E-F12-T2-02: autoDetectBtn when detect_game_dir returns None preserves valid text."""
    from PySide6.QtCore import Qt
    import dpmm.core.game_detect as game_detect
    import dpmm.gui.setup_dialog as setup_dialog_mod

    msg_calls = _patch_dialogs_nonblocking(monkeypatch)
    monkeypatch.setattr(game_detect, "detect_game_dir", lambda *a, **kw: None)
    if hasattr(setup_dialog_mod, "detect_game_dir"):
        monkeypatch.setattr(setup_dialog_mod, "detect_game_dir", lambda *a, **kw: None)

    e2e_env.cfg.game_dir = ""
    dlg = _make_setup_dialog(e2e_env.cfg, e2e_env.paths)
    qtbot.addWidget(dlg)
    dlg.show()
    qapp.processEvents()

    edit = _find_widget(dlg, "gameDirEdit")
    edit.setText(str(e2e_env.game_dir))
    qtbot.mouseClick(_find_widget(dlg, "autoDetectBtn"), Qt.MouseButton.LeftButton)
    qapp.processEvents()

    assert edit.text() == str(e2e_env.game_dir)
    assert msg_calls or any(
        _find_widget(dlg, lbl).text().strip() != ""
        for lbl in ("patchStatusLabel", "asiStatusLabel", "reshadeStatusLabel")
    )


@pytest.mark.tier2
def test_e2e_f12_t2_03_ini_settings_dialog_multiple_ini_switching(
    qapp, qtbot, e2e_env, archive_builder, monkeypatch
):
    """E2E-F12-T2-03: Switching iniSelectorCombo rebuilds settingsFormContainer cleanly."""
    from PySide6.QtWidgets import QLineEdit
    from dpmm.config import ModEntry
    from dpmm.core.archive_importer import import_archive

    _patch_dialogs_nonblocking(monkeypatch)
    z = archive_builder.make_zip(
        "multi_ini.zip",
        {
            "scripts/alpha.ini": b"[Alpha]\nAlphaKey = val_alpha\n",
            "scripts/beta.ini": b"[Beta]\nBetaKey = val_beta\n",
        },
    )
    res = import_archive(z, "multi_ini", e2e_env.paths, mod_name="Multi INI")
    entry = ModEntry(mod_id="multi_ini", name="Multi INI", enabled=True, order=0, files=res.files)
    e2e_env.cfg.mods = [entry]

    dlg = _make_ini_dialog(entry, e2e_env.paths, e2e_env.cfg)
    qtbot.addWidget(dlg)
    dlg.show()
    qapp.processEvents()

    combo = _find_widget(dlg, "iniSelectorCombo")
    container = _find_widget(dlg, "settingsFormContainer")
    assert combo.count() == 2

    beta_idx = next(
        i for i in range(combo.count()) if "beta.ini" in combo.itemText(i).lower()
    )
    combo.setCurrentIndex(beta_idx)
    qapp.processEvents()

    texts = [le.text() for le in container.findChildren(QLineEdit)]
    assert "val_beta" in texts
    assert "val_alpha" not in texts


@pytest.mark.tier2
def test_e2e_f12_t2_04_ini_settings_dialog_custom_unknown_enum_value(
    qapp, qtbot, e2e_env, archive_builder, monkeypatch
):
    """E2E-F12-T2-04: Out-of-schema custom value on an enum key is preserved on save."""
    from PySide6.QtCore import Qt
    from dpmm.config import ModEntry
    from dpmm.core.archive_importer import import_archive
    from dpmm.core.ini_parser import load_ini

    _patch_dialogs_nonblocking(monkeypatch)
    schema = json.loads((e2e_env.paths.assets_dir / "zachfix_schema.json").read_text(encoding="utf-8"))
    sections = schema.get("sections", schema)
    enum_sec, enum_key = None, None
    for sec_name, sec_body in sections.items():
        if not isinstance(sec_body, dict):
            continue
        keys_map = sec_body.get("keys", sec_body.get("options", sec_body))
        if not isinstance(keys_map, dict):
            continue
        for k_name, meta in keys_map.items():
            if isinstance(meta, dict) and (
                meta.get("choices") or meta.get("options") or meta.get("enum") or meta.get("values")
            ):
                enum_sec, enum_key = sec_name, k_name
                break
        if enum_sec:
            break
    assert enum_sec and enum_key

    ini_text = f"[{enum_sec}]\n{enum_key} = 9999\n"
    zf_zip = archive_builder.make_zip("custom_enum.zip", {"ZachFix.ini": ini_text.encode("utf-8")})
    res = import_archive(zf_zip, "zachfix_custom", e2e_env.paths, mod_name="ZachFix Custom")
    entry = ModEntry(
        mod_id="zachfix_custom", name="ZachFix Custom", enabled=True, order=0, files=res.files
    )
    e2e_env.cfg.mods = [entry]

    dlg = _make_ini_dialog(entry, e2e_env.paths, e2e_env.cfg)
    qtbot.addWidget(dlg)
    dlg.show()
    qapp.processEvents()

    qtbot.mouseClick(_find_widget(dlg, "saveIniBtn"), Qt.MouseButton.LeftButton)
    qapp.processEvents()

    saved_doc = load_ini(e2e_env.paths.mods_dir / "zachfix_custom" / "ZachFix.ini")
    assert saved_doc.get(enum_sec, enum_key) == "9999"


@pytest.mark.tier2
def test_e2e_f12_t2_05_save_manager_dialog_when_dp_sav_missing(
    qapp, qtbot, e2e_env, monkeypatch
):
    """E2E-F12-T2-05: Missing savedata/dp.sav blocks backup creation; restore recreates savedata/."""
    from PySide6.QtCore import Qt
    from dpmm.core.save_manager import create_backup

    msg_calls = _patch_dialogs_nonblocking(monkeypatch, confirm_yes=True)
    sav_path = e2e_env.game_dir / "savedata" / "dp.sav"

    # Prepare one existing backup, then remove live savedata/dp.sav and savedata/
    sav_path.parent.mkdir(parents=True, exist_ok=True)
    sav_path.write_bytes(b"VALID_BACKUP")
    create_backup(e2e_env.game_dir, e2e_env.paths, label="existing")
    sav_path.unlink()
    sav_path.parent.rmdir()

    dlg = _make_save_dialog(e2e_env.cfg, e2e_env.paths)
    qtbot.addWidget(dlg)
    dlg.show()
    qapp.processEvents()

    table = _find_widget(dlg, "backupsTable")
    initial_rows = table.rowCount()
    assert initial_rows == 1

    # Attempt createBackupBtn when dp.sav missing
    _find_widget(dlg, "backupLabelEdit").setText("empty_attempt")
    qtbot.mouseClick(_find_widget(dlg, "createBackupBtn"), Qt.MouseButton.LeftButton)
    qapp.processEvents()
    assert table.rowCount() == initial_rows
    assert msg_calls or _find_widget(dlg, "saveStatusLabel").text().strip() != ""

    # Restore existing backup even though savedata/ dir is absent
    row_idx = _table_find_row(table, "existing")
    assert row_idx is not None
    table.selectRow(row_idx)
    table.setCurrentCell(row_idx, 0)
    qtbot.mouseClick(_find_widget(dlg, "restoreBackupBtn"), Qt.MouseButton.LeftButton)
    qapp.processEvents()

    assert sav_path.read_bytes() == b"VALID_BACKUP"


@pytest.mark.tier2
def test_e2e_f12_t2_06_save_manager_dialog_restore_delete_no_selection(
    qapp, qtbot, e2e_env, monkeypatch
):
    """E2E-F12-T2-06: Clicking restoreBackupBtn / deleteBackupBtn with empty selection is safe."""
    from PySide6.QtCore import Qt
    from dpmm.core.save_manager import create_backup

    _patch_dialogs_nonblocking(monkeypatch, confirm_yes=True)
    sav_path = e2e_env.game_dir / "savedata" / "dp.sav"
    sav_path.parent.mkdir(parents=True, exist_ok=True)
    sav_path.write_bytes(b"UNCHANGED")
    create_backup(e2e_env.game_dir, e2e_env.paths, label="keep_me")

    dlg = _make_save_dialog(e2e_env.cfg, e2e_env.paths)
    qtbot.addWidget(dlg)
    dlg.show()
    qapp.processEvents()

    table = _find_widget(dlg, "backupsTable")
    table.clearSelection()
    table.setCurrentCell(-1, -1)
    qapp.processEvents()

    qtbot.mouseClick(_find_widget(dlg, "restoreBackupBtn"), Qt.MouseButton.LeftButton)
    qtbot.mouseClick(_find_widget(dlg, "deleteBackupBtn"), Qt.MouseButton.LeftButton)
    qapp.processEvents()

    assert table.rowCount() == 1
    assert _table_find_row(table, "keep_me") is not None
    assert sav_path.read_bytes() == b"UNCHANGED"
