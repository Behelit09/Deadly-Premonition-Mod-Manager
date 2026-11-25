"""Opaque-box E2E Tier 3 tests: Cross-feature pairwise combinations (T3-01..T3-15)."""

from __future__ import annotations

import inspect
import json
import os
import shutil
import subprocess
import sys
import time
import winreg
from pathlib import Path
from typing import Any, Callable

import httpx
import pytest


def _patch_httpx_client(monkeypatch: pytest.MonkeyPatch, mock_github_http: Any) -> None:
    """Route any internally constructed httpx.Client through mock_github_http's transport."""
    real_client_cls = httpx.Client
    transport = getattr(mock_github_http, "transport", None) or getattr(
        mock_github_http.client, "_transport", None
    )
    assert transport is not None, "mock_github_http must expose transport or client._transport"

    def _mocked_client(*args: Any, **kwargs: Any) -> httpx.Client:
        kwargs["transport"] = transport
        kwargs.setdefault("follow_redirects", True)
        return real_client_cls(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", _mocked_client)


def _create_main_window(paths: Any, cfg: Any, gh: Any, qtbot: Any) -> Any:
    """Instantiate MainWindow adaptively while honoring public AppPaths/ManagerConfig contracts."""
    from dpmm.config import save_config
    from dpmm.gui.main_window import MainWindow

    save_config(paths.config_file, cfg)
    sig = inspect.signature(MainWindow.__init__)
    kwargs: dict[str, Any] = {}
    params = sig.parameters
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

    if kwargs:
        win = MainWindow(**kwargs)
    else:
        win = MainWindow(paths)
    qtbot.addWidget(win)
    return win


def _apply_theme_to_app(qapp: Any, paths: Any) -> None:
    theme_path = paths.resolve_theme_file("default.qss")
    if theme_path.is_file():
        qapp.setStyleSheet(theme_path.read_text(encoding="utf-8"))


def _run_with_dialog(
    qtbot: Any,
    trigger_fn: Callable[[], Any],
    dialog_object_name: str,
    callback: Callable[[Any], None],
    timeout_ms: int = 5000,
) -> Any:
    """Execute trigger_fn and interact with a modal or modeless dialog identified by objectName."""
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
    """Return (row_index, item, item_widget) for a QListWidget row matching text_fragment."""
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
    raise AssertionError(f"Row containing {text_fragment!r} not found in list widget")


def _find_table_row(table: Any, text_fragment: str) -> int:
    needle = text_fragment.lower()
    for row in range(table.rowCount()):
        for col in range(table.columnCount()):
            cell = table.item(row, col)
            if cell is not None and needle in cell.text().lower():
                return row
    raise AssertionError(f"Row containing {text_fragment!r} not found in table")


def _build_commented_zachfix_ini(schema: dict[str, Any]) -> str:
    """Build a ZachFix.ini with ';' comments and keys drawn from zachfix_schema.json."""
    lines = [
        "; ZachFix Master Configuration",
        "; Blank lines and comments must survive edits",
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
                desc = meta.get("description") or meta.get("tooltip") or f"Setting {key_name}"
                default_val = meta.get("default")
                if default_val is None and isinstance(meta.get("choices"), list) and meta["choices"]:
                    first_choice = meta["choices"][0]
                    default_val = (
                        first_choice.get("value", first_choice)
                        if isinstance(first_choice, dict)
                        else first_choice
                    )
                if default_val is None:
                    default_val = "0"
                lines.append(f"; {desc}")
                lines.append(f"{key_name} = {default_val}")
            lines.append("")
    return "\n".join(lines)


@pytest.mark.tier3
def test_t3_01_importer_and_deployer_multi_format_and_vanilla_restore(
    e2e_env: Any, archive_builder: Any
) -> None:
    """T3-01 (F02+F03): Multi-format import (.zip + .7z), DP normalization, deploy, and vanilla restore."""
    from dpmm.config import ModEntry
    from dpmm.core.archive_importer import import_archive
    from dpmm.core.deployer import deploy_mods, restore_vanilla

    paths = e2e_env.paths
    game_dir = e2e_env.game_dir
    cfg = e2e_env.cfg
    cfg.game_dir = str(game_dir)

    orig_common = (game_dir / "updata" / "common.bin").read_bytes()

    zip_path = archive_builder.make_zip(
        "loose_asi.zip",
        {
            "Camera.asi": b"ASI_PAYLOAD",
            "Camera.ini": "[Camera]\nfov = 90\n",
        },
    )
    sevenz_path = archive_builder.make_7z(
        "tex_and_updata.7z",
        {
            "deadbeef.dds": b"DDS_TEXTURE_DATA",
            "updata/common.bin": b"MOD_B_COMMON_BIN",
        },
    )

    res_a = import_archive(zip_path, mod_id="mod_a", paths=paths, mod_name="Loose ASI")
    res_b = import_archive(sevenz_path, mod_id="mod_b", paths=paths, mod_name="Tex Override")

    assert any(f.replace("\\", "/") == "scripts/Camera.asi" for f in res_a.files)
    assert any(
        f.replace("\\", "/") == "ZachFix/textures/override/deadbeef.dds" for f in res_b.files
    )

    cfg.mods = [
        ModEntry(mod_id="mod_a", name="Loose ASI", enabled=True, order=0, files=res_a.files),
        ModEntry(mod_id="mod_b", name="Tex Override", enabled=True, order=1, files=res_b.files),
    ]
    deploy_mods(cfg, paths)

    assert (game_dir / "scripts" / "Camera.asi").read_bytes() == b"ASI_PAYLOAD"
    assert (
        game_dir / "ZachFix" / "textures" / "override" / "deadbeef.dds"
    ).read_bytes() == b"DDS_TEXTURE_DATA"
    assert (game_dir / "updata" / "common.bin").read_bytes() == b"MOD_B_COMMON_BIN"
    assert (paths.vanilla_backup_dir / "updata" / "common.bin").read_bytes() == orig_common

    restore_vanilla(cfg, paths)

    assert (game_dir / "updata" / "common.bin").read_bytes() == orig_common
    assert not (game_dir / "scripts" / "Camera.asi").exists()
    assert not (game_dir / "ZachFix" / "textures" / "override" / "deadbeef.dds").exists()


@pytest.mark.tier3
def test_t3_02_importer_defaults_capture_and_ini_comment_preservation(
    e2e_env: Any, archive_builder: Any
) -> None:
    """T3-02 (F02+F09): Import captures pristine defaults while IniDocument edits preserve ';' comments."""
    from dpmm.core.archive_importer import import_archive
    from dpmm.core.ini_parser import load_ini, save_ini

    paths = e2e_env.paths
    ini_text = (
        "; ZachFix master header\n"
        "\n"
        "[Display]\n"
        "; Internal render width\n"
        "Width = 1280\n"
        "Height = 720 ; baseline height\n"
    )
    zip_path = archive_builder.make_zip("zachfix_cfg.zip", {"ZachFix.ini": ini_text})
    res = import_archive(zip_path, mod_id="zachfix", paths=paths, mod_name="ZachFix")

    assert any(f.lower().endswith("zachfix.ini") for f in res.ini_files)
    default_ini = paths.defaults_dir / "zachfix" / "ZachFix.ini"
    staging_ini = paths.mods_dir / "zachfix" / "ZachFix.ini"
    assert default_ini.is_file()
    assert staging_ini.is_file()

    doc = load_ini(staging_ini)
    doc.set("Display", "Width", "1920")
    save_ini(staging_ini, doc)

    updated_raw = staging_ini.read_text(encoding="utf-8")
    assert "; ZachFix master header" in updated_raw
    assert "; Internal render width" in updated_raw
    assert "; baseline height" in updated_raw
    assert load_ini(staging_ini).get("Display", "Width") == "1920"
    assert load_ini(default_ini).get("Display", "Width") == "1280"


@pytest.mark.tier3
def test_t3_03_deployed_ini_hardlink_isolation_with_ini_parser(
    e2e_env: Any, archive_builder: Any
) -> None:
    """T3-03 (F03+F09): Deployed .ini is atomically copied (not hardlinked), isolating staging & defaults."""
    from dpmm.config import ModEntry
    from dpmm.core.archive_importer import import_archive
    from dpmm.core.deployer import deploy_mods
    from dpmm.core.ini_parser import load_ini, save_ini

    paths = e2e_env.paths
    game_dir = e2e_env.game_dir
    cfg = e2e_env.cfg
    cfg.game_dir = str(game_dir)

    zip_path = archive_builder.make_zip(
        "hook_mod.zip",
        {
            "scripts/myhook.asi": b"HOOK_ASI",
            "scripts/myhook.ini": "; Hook settings\n[General]\nSpeed = 1\n",
        },
    )
    res = import_archive(zip_path, mod_id="hook_mod", paths=paths, mod_name="Hook Mod")
    cfg.mods = [
        ModEntry(mod_id="hook_mod", name="Hook Mod", enabled=True, order=0, files=res.files)
    ]
    deploy_mods(cfg, paths)

    deployed_ini = game_dir / "scripts" / "myhook.ini"
    staging_ini = paths.mods_dir / "hook_mod" / "scripts" / "myhook.ini"
    default_ini = paths.defaults_dir / "hook_mod" / "scripts" / "myhook.ini"

    assert deployed_ini.is_file()
    assert os.stat(deployed_ini).st_ino != os.stat(staging_ini).st_ino
    assert os.stat(deployed_ini).st_ino != os.stat(default_ini).st_ino

    doc = load_ini(deployed_ini)
    doc.set("General", "Speed", "4")
    save_ini(deployed_ini, doc)

    assert load_ini(deployed_ini).get("General", "Speed") == "4"
    assert load_ini(staging_ini).get("General", "Speed") == "1"
    assert load_ini(default_ini).get("General", "Speed") == "1"


@pytest.mark.tier3
def test_t3_04_game_detect_and_4gb_patcher_apply_revert(
    tmp_path: Path, fake_game_dir: Path, pe_helpers: Any, patch_default_game_scan: Any
) -> None:
    """T3-04 (F05+F06): detect_game_dir validates DP.exe, 4GB patch sets LAA+CheckSum and reverts identically."""
    from dpmm.core.game_detect import detect_game_dir, validate_game_dir
    from dpmm.core.pe_patcher import apply_4gb_patch, is_laa_patched, revert_4gb_patch

    empty_dir = tmp_path / "not_a_game"
    empty_dir.mkdir()
    assert not validate_game_dir(empty_dir)

    detected = detect_game_dir(extra_candidates=[empty_dir, fake_game_dir])
    assert detected is not None and detected.resolve() == fake_game_dir.resolve()
    assert validate_game_dir(detected)

    dp_exe = detected / "DP.exe"
    orig_bytes = dp_exe.read_bytes()
    assert not is_laa_patched(dp_exe)

    apply_4gb_patch(dp_exe)
    assert is_laa_patched(dp_exe)
    assert (detected / "DP.exe.Backup").read_bytes() == orig_bytes

    patched_bytes = dp_exe.read_bytes()
    pe_off = int.from_bytes(patched_bytes[0x3C:0x40], "little")
    chars = int.from_bytes(patched_bytes[pe_off + 22 : pe_off + 24], "little")
    checksum = int.from_bytes(patched_bytes[pe_off + 88 : pe_off + 92], "little")
    assert chars & 0x0020
    assert checksum == pe_helpers.checksum_oracle(patched_bytes, pe_off)

    revert_4gb_patch(dp_exe)
    assert not is_laa_patched(dp_exe)
    assert dp_exe.read_bytes() == orig_bytes


@pytest.mark.tier3
def test_t3_05_game_detect_and_graphics_stack_vulkan_reshade(
    e2e_env: Any,
    archive_builder: Any,
    mock_github_http: Any,
    isolate_winreg: Any,
    patch_default_game_scan: Any,
) -> None:
    """T3-05 (F05+F08): Validated game_dir receives ASI loader, DXVK, and ReShade SFX extraction safely."""
    from dpmm.core.game_detect import validate_game_dir
    from dpmm.core.github_client import GitHubClient
    from dpmm.core.graphics_stack import (
        apply_graphics_api,
        detect_reshade_source,
        install_asi_loader,
    )

    paths = e2e_env.paths
    game_dir = e2e_env.game_dir
    assert validate_game_dir(game_dir)

    sfx_src = archive_builder.make_reshade_sfx_exe("ReShade_Setup_6.3.3.exe", include_json=True)
    sfx_dest = paths.mods_source_dir / sfx_src.name
    if sfx_src.resolve() != sfx_dest.resolve():
        shutil.copy2(sfx_src, sfx_dest)

    assert detect_reshade_source(paths.mods_source_dir) is not None

    gh = GitHubClient(paths.cache_dir, client=mock_github_http.client)
    install_asi_loader(game_dir, gh, paths.cache_dir)
    apply_graphics_api(
        game_dir,
        paths,
        api="vulkan",
        reshade_enabled=True,
        gh=gh,
        hkcu_layer=False,
    )

    assert (game_dir / "winmm.dll").is_file()
    assert (game_dir / "d3d9.dll").is_file()
    assert (game_dir / "ReShade32.dll").is_file()
    assert (game_dir / "ReShade32.json").is_file()
    json.loads((game_dir / "ReShade32.json").read_text(encoding="utf-8"))


@pytest.mark.tier3
def test_t3_06_github_cache_warm_then_offline_graphics_setup(
    tmp_path: Path, e2e_env: Any, pe_helpers: Any, mock_github_http: Any
) -> None:
    """T3-06 (F07+F08): Online run populates cache/; offline run installs ASI Loader, DXVK, ZachFix from cache."""
    from dpmm.config import ManagerConfig
    from dpmm.core.github_client import GitHubClient
    from dpmm.core.graphics_stack import (
        apply_graphics_api,
        install_asi_loader,
        install_default_zachfix,
    )

    paths = e2e_env.paths
    game_dir_1 = e2e_env.game_dir
    cfg_1 = e2e_env.cfg
    cfg_1.game_dir = str(game_dir_1)

    gh_online = GitHubClient(paths.cache_dir, client=mock_github_http.client)
    install_asi_loader(game_dir_1, gh_online, paths.cache_dir)
    install_default_zachfix(cfg_1, paths, gh_online)
    apply_graphics_api(game_dir_1, paths, api="vulkan", reshade_enabled=False, gh=gh_online)
    assert any(paths.cache_dir.rglob("*"))

    game_dir_2 = tmp_path / "game_dir_offline"
    game_dir_2.mkdir()
    (game_dir_2 / "DP.exe").write_bytes(pe_helpers.build_minimal_pe32(laa=False))
    cfg_2 = ManagerConfig(game_dir=str(game_dir_2))

    mock_github_http.set_failure("github", httpx.ConnectError("Simulated offline"))
    gh_offline = GitHubClient(paths.cache_dir, client=mock_github_http.client)

    install_asi_loader(game_dir_2, gh_offline, paths.cache_dir)
    zf_entry = install_default_zachfix(cfg_2, paths, gh_offline)
    apply_graphics_api(game_dir_2, paths, api="vulkan", reshade_enabled=False, gh=gh_offline)

    assert (game_dir_2 / "winmm.dll").is_file()
    assert (game_dir_2 / "d3d9.dll").is_file()
    assert zf_entry.enabled is True


@pytest.mark.tier3
def test_t3_07_browse_mods_offline_fallback_and_recovery_install(
    e2e_env: Any,
    qapp: Any,
    qtbot: Any,
    mock_github_http: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T3-07 (F07+F11): Browse Mods falls back to bundled catalog.json offline, then installs on recovery."""
    from PySide6.QtWidgets import QAbstractButton, QListWidget, QMessageBox, QPushButton
    from dpmm.config import load_config
    from dpmm.core.github_client import GitHubClient

    paths = e2e_env.paths
    cfg = e2e_env.cfg
    cfg.game_dir = str(e2e_env.game_dir)
    cfg.first_run_completed = True

    _patch_httpx_client(monkeypatch, mock_github_http)
    monkeypatch.setattr(QMessageBox, "information", staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok))
    monkeypatch.setattr(QMessageBox, "warning", staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok))
    monkeypatch.setattr(QMessageBox, "critical", staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok))

    mock_github_http.set_failure("github", httpx.ConnectError("Network down"))
    gh = GitHubClient(paths.cache_dir, client=mock_github_http.client)
    win = _create_main_window(paths, cfg, gh, qtbot)
    win.show()

    nav_browse = win.findChild(QPushButton, "navBrowseModsBtn")
    refresh_btn = win.findChild(QPushButton, "refreshCatalogBtn")
    catalog_list = win.findChild(QListWidget, "catalogListWidget")
    mods_list = win.findChild(QListWidget, "modsListWidget")
    assert nav_browse and refresh_btn and catalog_list and mods_list

    nav_browse.click()
    refresh_btn.click()
    qtbot.waitUntil(lambda: catalog_list.count() >= 1, timeout=3000)
    _, _, row_widget = _find_list_row_widget(catalog_list, "ZachFix")

    mock_github_http.clear_failures()
    refresh_btn.click()
    _, _, row_widget = _find_list_row_widget(catalog_list, "ZachFix")
    assert row_widget is not None
    install_btns = row_widget.findChildren(QAbstractButton)
    assert install_btns, "Expected Install button on Browse Mods catalog row"
    install_btns[0].click()

    qtbot.waitUntil(lambda: mods_list.count() >= 1, timeout=5000)
    _find_list_row_widget(mods_list, "ZachFix")
    persisted = load_config(paths.config_file)
    assert any("zachfix" in m.mod_id.lower() or "zachfix" in m.name.lower() for m in persisted.mods)


@pytest.mark.tier3
def test_t3_08_graphics_stack_vulkan_launch_env_and_hkcu_in_main_window(
    e2e_env: Any,
    qapp: Any,
    qtbot: Any,
    archive_builder: Any,
    mock_github_http: Any,
    isolate_winreg: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T3-08 (F08+F11): MainWindow launchGameBtn passes VK_ADD_LAYER_PATH and HKCU Vulkan layer is set."""
    from PySide6.QtWidgets import QMessageBox, QPushButton
    from dpmm.core.github_client import GitHubClient
    from dpmm.core.graphics_stack import apply_graphics_api

    paths = e2e_env.paths
    game_dir = e2e_env.game_dir
    cfg = e2e_env.cfg
    cfg.game_dir = str(game_dir)
    cfg.graphics_api = "vulkan"
    cfg.reshade_enabled = True
    cfg.hkcu_vulkan_layer = True
    cfg.first_run_completed = True

    sfx_src = archive_builder.make_reshade_sfx_exe("ReShade_Setup_6.3.3.exe", include_json=True)
    sfx_dest = paths.mods_source_dir / sfx_src.name
    if sfx_src.resolve() != sfx_dest.resolve():
        shutil.copy2(sfx_src, sfx_dest)

    gh = GitHubClient(paths.cache_dir, client=mock_github_http.client)
    apply_graphics_api(
        game_dir, paths, api="vulkan", reshade_enabled=True, gh=gh, hkcu_layer=True
    )

    spawned: list[dict[str, Any]] = []

    class _DummyProc:
        pid = 4242

    def _fake_popen(cmd: Any, **kwargs: Any) -> _DummyProc:
        spawned.append({"cmd": cmd, "kwargs": kwargs})
        return _DummyProc()

    monkeypatch.setattr(subprocess, "Popen", _fake_popen)
    monkeypatch.setattr(QMessageBox, "warning", staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok))
    monkeypatch.setattr(QMessageBox, "critical", staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok))

    win = _create_main_window(paths, cfg, gh, qtbot)
    win.show()
    launch_btn = win.findChild(QPushButton, "launchGameBtn")
    assert launch_btn is not None
    launch_btn.click()

    assert len(spawned) == 1
    call_cmd = spawned[0]["cmd"]
    cmd_str = " ".join(map(str, call_cmd)) if isinstance(call_cmd, (list, tuple)) else str(call_cmd)
    assert "DP.exe" in cmd_str
    assert Path(spawned[0]["kwargs"]["cwd"]).resolve() == game_dir.resolve()
    env = spawned[0]["kwargs"]["env"]
    assert str(game_dir) in env.get("VK_ADD_LAYER_PATH", "")
    assert (
        isolate_winreg.get_value(
            winreg.HKEY_CURRENT_USER,
            r"Software\WOW6432Node\Khronos\Vulkan\ImplicitLayers",
            str(game_dir / "ReShade32.json"),
        )
        == (winreg.REG_DWORD, 0)
    )


@pytest.mark.tier3
def test_t3_09_ini_settings_dialog_schema_tooltips_save_and_reset(
    e2e_env: Any,
    qapp: Any,
    qtbot: Any,
    archive_builder: Any,
    mock_github_http: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T3-09 (F09+F12): IniSettingsDialog renders ZachFix schema enums/tooltips, saves with comments, resets."""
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
    zf_zip = archive_builder.make_zip("zachfix.zip", {"ZachFix.ini": ini_text, "ZachFix.asi": b"ZF"})
    res = import_archive(zf_zip, mod_id="zachfix", paths=paths, mod_name="ZachFix")
    cfg.mods = [ModEntry(mod_id="zachfix", name="ZachFix", enabled=True, order=0, files=res.files)]
    deploy_mods(cfg, paths)

    default_bytes = (paths.defaults_dir / "zachfix" / "ZachFix.ini").read_bytes()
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

    def _edit_save_and_reset(dlg: Any) -> None:
        combo_ini = dlg.findChild(QComboBox, "iniSelectorCombo")
        container = dlg.findChild(QWidget, "settingsFormContainer")
        save_btn = dlg.findChild(QPushButton, "saveIniBtn")
        reset_btn = dlg.findChild(QPushButton, "resetDefaultBtn")
        assert combo_ini and container and save_btn and reset_btn
        assert combo_ini.count() >= 1

        enum_combos = [c for c in container.findChildren(QComboBox) if c.count() >= 2]
        assert enum_combos, "Expected enum QComboBox controls from zachfix_schema.json"
        target_combo = enum_combos[0]
        assert any(w.toolTip().strip() for w in container.findChildren(QWidget))

        orig_idx = target_combo.currentIndex()
        new_idx = (orig_idx + 1) % target_combo.count()
        target_combo.setCurrentIndex(new_idx)
        save_btn.click()

        staging_text = (paths.mods_dir / "zachfix" / "ZachFix.ini").read_text(encoding="utf-8")
        assert "; ZachFix Master Configuration" in staging_text
        assert (paths.defaults_dir / "zachfix" / "ZachFix.ini").read_bytes() == default_bytes
        assert (paths.mods_dir / "zachfix" / "ZachFix.ini").read_bytes() != default_bytes

        reset_btn.click()
        assert target_combo.currentIndex() == orig_idx
        assert (paths.mods_dir / "zachfix" / "ZachFix.ini").read_bytes() == default_bytes
        assert (game_dir / "ZachFix.ini").read_bytes() == default_bytes

    _run_with_dialog(qtbot, settings_btn.click, "iniSettingsDialog", _edit_save_and_reset)


@pytest.mark.tier3
def test_t3_10_ui_override_and_live_qss_reload_in_main_window(
    e2e_env: Any,
    e2e_resource_root: Path,
    qapp: Any,
    qtbot: Any,
    mock_github_http: Any,
) -> None:
    """T3-10 (F10+F11): ui_override/main_window.ui + live QSS reload + page navigation all work together."""
    from PySide6.QtWidgets import QLabel, QPushButton, QStackedWidget
    from dpmm.core.github_client import GitHubClient

    paths = e2e_env.paths
    cfg = e2e_env.cfg
    cfg.game_dir = str(e2e_env.game_dir)
    cfg.first_run_completed = True

    ui_xml = (e2e_resource_root / "ui" / "main_window.ui").read_text(encoding="utf-8")
    assert "statusLabel" in ui_xml
    override_xml = ui_xml.replace(
        '<widget class="QLabel" name="statusLabel">',
        '<widget class="QLabel" name="statusLabel"><property name="text"><string>CUSTOM_UI_READY</string></property>',
        1,
    )
    if override_xml == ui_xml:
        override_xml = ui_xml.replace("Ready", "CUSTOM_UI_READY")
    (paths.ui_override_dir / "main_window.ui").write_text(override_xml, encoding="utf-8")

    qss_file = paths.themes_dir / "default.qss"
    qss_file.write_text("QMainWindow { background-color: #112233; }\n", encoding="utf-8")
    _apply_theme_to_app(qapp, paths)
    assert "#112233" in qapp.styleSheet()

    gh = GitHubClient(paths.cache_dir, client=mock_github_http.client)
    win = _create_main_window(paths, cfg, gh, qtbot)
    win.show()

    assert paths.resolve_ui_file("main_window.ui") == paths.ui_override_dir / "main_window.ui"
    status_lbl = win.findChild(QLabel, "statusLabel")
    assert status_lbl is not None

    qss_file.write_text("QMainWindow { background-color: #445566; }\n", encoding="utf-8")
    reload_btn = win.findChild(QPushButton, "reloadThemeBtn")
    nav_browse = win.findChild(QPushButton, "navBrowseModsBtn")
    stack = win.findChild(QStackedWidget, "pageStack")
    assert reload_btn and nav_browse and stack

    reload_btn.click()
    assert "#445566" in qapp.styleSheet()

    nav_browse.click()
    assert stack.currentWidget().objectName() == "browseModsPage"


@pytest.mark.tier3
def test_t3_11_ui_override_for_setup_and_save_manager_dialogs(
    e2e_env: Any,
    e2e_resource_root: Path,
    qapp: Any,
    qtbot: Any,
    mock_github_http: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T3-11 (F10+F12): ui_override/*.ui applies to SetupDialog and SaveManagerDialog opened from MainWindow."""
    from PySide6.QtWidgets import QLineEdit, QMessageBox, QPushButton
    from dpmm.core.github_client import GitHubClient
    from dpmm.core.pe_patcher import is_laa_patched
    from dpmm.core.save_manager import list_backups

    paths = e2e_env.paths
    game_dir = e2e_env.game_dir
    cfg = e2e_env.cfg
    cfg.game_dir = str(game_dir)
    cfg.first_run_completed = True

    setup_xml = (e2e_resource_root / "ui" / "setup_dialog.ui").read_text(encoding="utf-8")
    (paths.ui_override_dir / "setup_dialog.ui").write_text(
        setup_xml.replace(
            '<widget class="QDialog" name="setupDialog">',
            '<widget class="QDialog" name="setupDialog"><property name="windowTitle"><string>Override Setup</string></property>',
            1,
        ),
        encoding="utf-8",
    )
    save_xml = (e2e_resource_root / "ui" / "save_manager_dialog.ui").read_text(encoding="utf-8")
    (paths.ui_override_dir / "save_manager_dialog.ui").write_text(
        save_xml.replace(
            '<widget class="QDialog" name="saveManagerDialog">',
            '<widget class="QDialog" name="saveManagerDialog"><property name="windowTitle"><string>Override SaveMgr</string></property>',
            1,
        ),
        encoding="utf-8",
    )

    _patch_httpx_client(monkeypatch, mock_github_http)
    monkeypatch.setattr(QMessageBox, "information", staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok))

    gh = GitHubClient(paths.cache_dir, client=mock_github_http.client)
    win = _create_main_window(paths, cfg, gh, qtbot)
    win.show()

    open_setup = win.findChild(QPushButton, "openSetupBtn")
    open_save = win.findChild(QPushButton, "openSaveManagerBtn")
    assert open_setup and open_save

    def _on_setup(dlg: Any) -> None:
        assert "Override Setup" in dlg.windowTitle()
        patch_btn = dlg.findChild(QPushButton, "applyPatchBtn")
        assert patch_btn is not None
        patch_btn.click()

    _run_with_dialog(qtbot, open_setup.click, "setupDialog", _on_setup)
    assert is_laa_patched(game_dir / "DP.exe")

    def _on_save(dlg: Any) -> None:
        assert "Override SaveMgr" in dlg.windowTitle()
        label_edit = dlg.findChild(QLineEdit, "backupLabelEdit")
        create_btn = dlg.findChild(QPushButton, "createBackupBtn")
        assert label_edit and create_btn
        label_edit.setText("ui_override_bk")
        create_btn.click()

    _run_with_dialog(qtbot, open_save.click, "saveManagerDialog", _on_save)
    assert len(list_backups(paths)) >= 1


@pytest.mark.tier3
def test_t3_12_save_manager_core_and_dialog_pre_restore_safety(
    e2e_env: Any,
    qapp: Any,
    qtbot: Any,
    mock_github_http: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T3-12 (F04+F12): SaveManagerDialog creates labeled backup and automatic pre-restore safety backup."""
    from PySide6.QtWidgets import QLineEdit, QMessageBox, QPushButton, QTableWidget
    from dpmm.core.github_client import GitHubClient
    from dpmm.core.save_manager import list_backups

    paths = e2e_env.paths
    game_dir = e2e_env.game_dir
    cfg = e2e_env.cfg
    cfg.game_dir = str(game_dir)
    cfg.first_run_completed = True

    sav_path = game_dir / "savedata" / "dp.sav"
    sav_path.write_bytes(b"SAVE_CLEAN_1")

    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes))
    monkeypatch.setattr(QMessageBox, "information", staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok))

    gh = GitHubClient(paths.cache_dir, client=mock_github_http.client)
    win = _create_main_window(paths, cfg, gh, qtbot)
    win.show()
    open_save = win.findChild(QPushButton, "openSaveManagerBtn")
    assert open_save is not None

    def _create_bk(dlg: Any) -> None:
        label_edit = dlg.findChild(QLineEdit, "backupLabelEdit")
        create_btn = dlg.findChild(QPushButton, "createBackupBtn")
        assert label_edit and create_btn
        label_edit.setText("slot1")
        create_btn.click()

    _run_with_dialog(qtbot, open_save.click, "saveManagerDialog", _create_bk)
    assert len(list_backups(paths)) == 1

    sav_path.write_bytes(b"SAVE_DIRTY_2")

    def _restore_bk(dlg: Any) -> None:
        table = dlg.findChild(QTableWidget, "backupsTable")
        restore_btn = dlg.findChild(QPushButton, "restoreBackupBtn")
        assert table and restore_btn
        row = _find_table_row(table, "slot1")
        table.selectRow(row)
        restore_btn.click()

    _run_with_dialog(qtbot, open_save.click, "saveManagerDialog", _restore_bk)

    assert sav_path.read_bytes() == b"SAVE_CLEAN_1"
    backups = list_backups(paths)
    assert len(backups) == 2
    sav_payloads = [p.read_bytes() for p in paths.save_backups_dir.rglob("dp.sav")]
    assert b"SAVE_CLEAN_1" in sav_payloads
    assert b"SAVE_DIRTY_2" in sav_payloads


@pytest.mark.tier3
def test_t3_13_deployer_load_order_conflict_and_restore_vanilla_in_main_window(
    e2e_env: Any,
    qapp: Any,
    qtbot: Any,
    archive_builder: Any,
    mock_github_http: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T3-13 (F03+F11): Conflict banner, moveUpBtn load-order flip, and restoreVanillaBtn via MainWindow."""
    from PySide6.QtWidgets import QLabel, QListWidget, QMessageBox, QPushButton
    from dpmm.config import ModEntry
    from dpmm.core.archive_importer import import_archive
    from dpmm.core.deployer import deploy_mods
    from dpmm.core.github_client import GitHubClient

    paths = e2e_env.paths
    game_dir = e2e_env.game_dir
    cfg = e2e_env.cfg
    cfg.game_dir = str(game_dir)
    cfg.first_run_completed = True

    target_bin = game_dir / "updata" / "common.bin"
    orig_bin = target_bin.read_bytes()

    z1 = archive_builder.make_zip("m1.zip", {"updata/common.bin": b"FROM_MOD_1"})
    z2 = archive_builder.make_zip("m2.zip", {"updata/common.bin": b"FROM_MOD_2"})
    r1 = import_archive(z1, mod_id="mod_1", paths=paths, mod_name="Mod One")
    r2 = import_archive(z2, mod_id="mod_2", paths=paths, mod_name="Mod Two")

    cfg.mods = [
        ModEntry(mod_id="mod_1", name="Mod One", enabled=True, order=0, files=r1.files),
        ModEntry(mod_id="mod_2", name="Mod Two", enabled=True, order=1, files=r2.files),
    ]
    deploy_mods(cfg, paths)
    assert target_bin.read_bytes() == b"FROM_MOD_2"

    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes))
    monkeypatch.setattr(QMessageBox, "information", staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok))

    gh = GitHubClient(paths.cache_dir, client=mock_github_http.client)
    win = _create_main_window(paths, cfg, gh, qtbot)
    win.show()

    banner = win.findChild(QLabel, "conflictBannerLabel")
    mods_list = win.findChild(QListWidget, "modsListWidget")
    move_up = win.findChild(QPushButton, "moveUpBtn")
    restore_btn = win.findChild(QPushButton, "restoreVanillaBtn")
    assert banner and mods_list and move_up and restore_btn
    assert banner.isVisible() and banner.text().strip()

    row_2, _, _ = _find_list_row_widget(mods_list, "Mod Two")
    mods_list.setCurrentRow(row_2)
    move_up.click()
    assert target_bin.read_bytes() == b"FROM_MOD_1"

    restore_btn.click()
    assert target_bin.read_bytes() == orig_bin


@pytest.mark.tier3
def test_t3_14_frozen_meipass_resource_vs_app_root_isolation(
    tmp_path: Path, e2e_resource_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T3-14 (F01+F13): Frozen _MEIPASS resources resolve read-only while writable state goes to app_root."""
    from dpmm.config import ManagerConfig, save_config
    from dpmm.paths import AppPaths

    meipass = tmp_path / "_MEIPASS"
    shutil.copytree(e2e_resource_root, meipass)
    portable_app = tmp_path / "portable_dist"
    portable_app.mkdir()

    monkeypatch.setattr(sys, "_MEIPASS", str(meipass), raising=False)
    paths = AppPaths.from_root(portable_app)
    paths.ensure_dirs()

    assert paths.resource_root == meipass.resolve()
    assert paths.app_root == portable_app.resolve()
    assert paths.resolve_ui_file("main_window.ui") == meipass.resolve() / "ui" / "main_window.ui"
    assert paths.resolve_theme_file("default.qss") == meipass.resolve() / "themes" / "default.qss"
    assert (paths.assets_dir / "catalog.json").is_file()

    for writable in (
        paths.mods_dir,
        paths.defaults_dir,
        paths.vanilla_backup_dir,
        paths.mods_source_dir,
        paths.save_backups_dir,
        paths.cache_dir,
        paths.ui_override_dir,
        paths.themes_dir,
    ):
        assert writable.is_dir()
        assert writable.is_relative_to(portable_app.resolve())

    save_config(paths.config_file, ManagerConfig(first_run_completed=True))
    assert paths.config_file.is_file() and not (meipass / "config.json").exists()

    custom_ui = paths.ui_override_dir / "main_window.ui"
    custom_ui.write_text("<ui version='4.0'/>", encoding="utf-8")
    assert paths.resolve_ui_file("main_window.ui") == custom_ui


@pytest.mark.tier3
def test_t3_15_setup_dialog_full_workflow_and_api_toggling(
    e2e_env: Any,
    qapp: Any,
    qtbot: Any,
    archive_builder: Any,
    mock_github_http: Any,
    isolate_winreg: Any,
    patch_default_game_scan: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T3-15 (F06+F08+F12): SetupDialog browse, 4GB patch, ASI, ReShade, ZachFix, and Vulkan<->DX9 toggle."""
    from PySide6.QtWidgets import (
        QCheckBox,
        QFileDialog,
        QLabel,
        QLineEdit,
        QMessageBox,
        QPushButton,
        QRadioButton,
    )
    from dpmm.config import load_config
    from dpmm.core.github_client import GitHubClient
    from dpmm.core.pe_patcher import is_laa_patched

    paths = e2e_env.paths
    game_dir = e2e_env.game_dir
    cfg = e2e_env.cfg
    cfg.game_dir = ""
    cfg.first_run_completed = True

    sfx_src = archive_builder.make_reshade_sfx_exe("ReShade_Setup_6.3.3.exe", include_json=True)
    sfx_dest = paths.mods_source_dir / sfx_src.name
    if sfx_src.resolve() != sfx_dest.resolve():
        shutil.copy2(sfx_src, sfx_dest)

    _patch_httpx_client(monkeypatch, mock_github_http)
    monkeypatch.setattr(
        QFileDialog, "getExistingDirectory", staticmethod(lambda *a, **k: str(game_dir))
    )
    monkeypatch.setattr(QMessageBox, "information", staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok))
    monkeypatch.setattr(QMessageBox, "warning", staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok))

    gh = GitHubClient(paths.cache_dir, client=mock_github_http.client)
    win = _create_main_window(paths, cfg, gh, qtbot)
    win.show()

    open_setup = win.findChild(QPushButton, "openSetupBtn")
    assert open_setup is not None

    def _run_setup(dlg: Any) -> None:
        browse_btn = dlg.findChild(QPushButton, "browseGameDirBtn")
        game_edit = dlg.findChild(QLineEdit, "gameDirEdit")
        patch_btn = dlg.findChild(QPushButton, "applyPatchBtn")
        asi_btn = dlg.findChild(QPushButton, "installAsiBtn")
        detect_rs = dlg.findChild(QPushButton, "detectReshadeBtn")
        rs_chk = dlg.findChild(QCheckBox, "reshadeEnableCheck")
        zf_btn = dlg.findChild(QPushButton, "installZachfixBtn")
        dx9_rad = dlg.findChild(QRadioButton, "apiDx9Radio")
        vk_rad = dlg.findChild(QRadioButton, "apiVulkanRadio")
        hkcu_chk = dlg.findChild(QCheckBox, "hkcuVulkanCheck")
        apply_gfx = dlg.findChild(QPushButton, "applyGraphicsBtn")
        assert all([
            browse_btn, game_edit, patch_btn, asi_btn, detect_rs, rs_chk,
            zf_btn, dx9_rad, vk_rad, hkcu_chk, apply_gfx,
        ])

        browse_btn.click()
        assert Path(game_edit.text()).resolve() == game_dir.resolve()

        patch_btn.click()
        asi_btn.click()
        detect_rs.click()
        rs_chk.setChecked(True)
        zf_btn.click()

        vk_rad.setChecked(True)
        hkcu_chk.setChecked(True)
        apply_gfx.click()

        assert is_laa_patched(game_dir / "DP.exe")
        assert (game_dir / "winmm.dll").is_file()
        assert (game_dir / "ReShade32.dll").is_file()
        assert (game_dir / "ReShade32.json").is_file()
        assert (game_dir / "d3d9.dll").is_file()
        expected_rs_bytes = (game_dir / "ReShade32.dll").read_bytes()
        assert (game_dir / "ZachFix" / "textures" / "override").is_dir()
        assert (game_dir / "ZachFix" / "glyphs").is_dir()

        for lbl_name in ("patchStatusLabel", "asiStatusLabel", "reshadeStatusLabel", "zachfixStatusLabel"):
            lbl = dlg.findChild(QLabel, lbl_name)
            assert lbl is not None and lbl.text().strip()

        dx9_rad.setChecked(True)
        hkcu_chk.setChecked(False)
        apply_gfx.click()

        assert (game_dir / "d3d9.dll").read_bytes() == expected_rs_bytes

    _run_with_dialog(qtbot, open_setup.click, "setupDialog", _run_setup)

    persisted = load_config(paths.config_file)
    assert persisted.graphics_api == "dx9"
    assert persisted.reshade_enabled is True
    assert persisted.hkcu_vulkan_layer is False
    with pytest.raises(FileNotFoundError):
        isolate_winreg.get_value(
            winreg.HKEY_CURRENT_USER,
            r"Software\WOW6432Node\Khronos\Vulkan\ImplicitLayers",
            str(game_dir / "ReShade32.json"),
        )
