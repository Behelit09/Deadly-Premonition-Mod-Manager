"""Opaque-box E2E tests for F09 (Comment-Preserving INI Engine) and F10 (Runtime QUiLoader & Theme Engine)."""

from __future__ import annotations

import inspect
from pathlib import Path

import pytest


# ---------------------------------------------------------------------------
# Local helpers (no top-level dpmm / PySide6 imports)
# ---------------------------------------------------------------------------


def _extract_schema_sections(schema: dict) -> dict:
    if isinstance(schema.get("sections"), dict):
        return schema["sections"]
    return {
        k: v
        for k, v in schema.items()
        if isinstance(v, dict)
    }


def _find_ini_comment(doc, section: str, key: str) -> str | None:
    for method_name in (
        "get_comment",
        "comment_for",
        "get_tooltip",
        "tooltip_for",
        "comment",
        "tooltip",
    ):
        fn = getattr(doc, method_name, None)
        if callable(fn):
            val = fn(section, key)
            if val is not None:
                return str(val)

    for attr_name in ("comments", "tooltips"):
        mapping = getattr(doc, attr_name, None)
        if isinstance(mapping, dict):
            if (section, key) in mapping:
                return str(mapping[(section, key)])
            sec_map = mapping.get(section)
            if isinstance(sec_map, dict) and key in sec_map:
                return str(sec_map[key])

    for list_method in ("entries", "items", "section_items", "keys_meta"):
        fn = getattr(doc, list_method, None)
        if callable(fn):
            try:
                items = fn(section)
            except TypeError:
                items = fn()
            for item in items or ():
                item_key = getattr(item, "key", None) or getattr(item, "name", None)
                if item_key == key:
                    for c_attr in ("comment", "tooltip", "description", "comments"):
                        c_val = getattr(item, c_attr, None)
                        if c_val:
                            if isinstance(c_val, (list, tuple)):
                                return "\n".join(str(x) for x in c_val)
                            return str(c_val)
    return None


def _load_ui_via_loader(ui_name: str, paths):
    import dpmm.gui.ui_loader as ui_loader

    for fn_name in ("load_ui", "load_ui_file", "load_widget"):
        fn = getattr(ui_loader, fn_name, None)
        if callable(fn):
            sig = inspect.signature(fn)
            params = list(sig.parameters.keys())
            if len(params) >= 2 and params[1] in ("paths", "app_paths"):
                return fn(ui_name, paths)
            if params and params[0] in ("ui_path", "path", "file_path"):
                return fn(paths.resolve_ui_file(ui_name))
            return fn(paths.resolve_ui_file(ui_name))
    raise AssertionError("dpmm.gui.ui_loader exposes no recognized load_ui function")


def _construct_main_window(cfg, paths, gh_client=None):
    from dpmm.config import save_config
    from dpmm.gui.main_window import MainWindow

    save_config(paths.config_file, cfg)
    sig = inspect.signature(MainWindow.__init__)
    kwargs = {}
    for pname in sig.parameters:
        if pname == "self":
            continue
        if pname in ("cfg", "config"):
            kwargs[pname] = cfg
        elif pname in ("paths", "app_paths"):
            kwargs[pname] = paths
        elif pname in ("gh", "gh_client", "github_client") and gh_client is not None:
            kwargs[pname] = gh_client
    return MainWindow(**kwargs)


def _find_widget(root, object_name: str):
    from PySide6.QtCore import QObject

    if root.objectName() == object_name:
        return root
    return root.findChild(QObject, object_name)


# ===========================================================================
# F09 — Comment-Preserving INI Engine
# ===========================================================================


@pytest.mark.tier1
def test_e2e_f09_t1_01_comment_blank_line_and_formatting_preservation():
    """E2E-F09-T1-01: Full ';' comment, blank line & formatting preservation."""
    from dpmm.core.ini_parser import IniDocument

    raw = (
        "; ==========================================\n"
        "; ZachFix Configuration Banner\n"
        "; ==========================================\n"
        "\n"
        "[Display]\n"
        "; Target horizontal resolution\n"
        "Width = 1280\n"
        "Height=720\n"
        "VSync = 1 ; keep frame pacing smooth\n"
        "\n"
        "[Audio]\n"
        "; Master volume scale\n"
        "Volume = 100\n"
    )

    doc = IniDocument.parse(raw)
    doc.set("Display", "Width", "1920")
    out = doc.to_string()

    assert "; ZachFix Configuration Banner" in out
    assert "; Target horizontal resolution" in out
    assert "; Master volume scale" in out
    assert "; keep frame pacing smooth" in out
    assert "Height=720" in out
    assert "Volume = 100" in out
    assert "\n\n[Display]\n" in out
    assert "\n\n[Audio]\n" in out
    assert "1920" in out
    assert "Width = 1280" not in out

    reparsed = IniDocument.parse(out)
    assert reparsed.get("Display", "Width") == "1920"
    assert reparsed.get("Display", "Height") == "720"
    assert reparsed.get("Audio", "Volume") == "100"


@pytest.mark.tier1
def test_e2e_f09_t1_02_multi_section_read_write_roundtrip(tmp_path: Path):
    """E2E-F09-T1-02: Multi-section read/write roundtrip via load_ini / save_ini."""
    from dpmm.core.ini_parser import load_ini, save_ini

    ini_path = tmp_path / "ZachFix.ini"
    ini_path.write_text(
        "[General]\n"
        "Language = en\n"
        "IntroSkip = 0\n\n"
        "[Graphics]\n"
        "ShadowQuality = 2\n"
        "Anisotropy = 4\n\n"
        "[Input]\n"
        "MouseSensitivity = 5\n"
        "InvertY = false\n",
        encoding="utf-8",
    )

    doc = load_ini(ini_path)
    doc.set("General", "IntroSkip", "1")
    doc.set("Graphics", "Anisotropy", "16")
    doc.set("Input", "InvertY", "true")
    save_ini(ini_path, doc)

    reloaded = load_ini(ini_path)
    assert reloaded.get("General", "Language") == "en"
    assert reloaded.get("General", "IntroSkip") == "1"
    assert reloaded.get("Graphics", "ShadowQuality") == "2"
    assert reloaded.get("Graphics", "Anisotropy") == "16"
    assert reloaded.get("Input", "MouseSensitivity") == "5"
    assert reloaded.get("Input", "InvertY") == "true"


@pytest.mark.tier1
def test_e2e_f09_t1_03_atomic_save_integrity(tmp_path: Path, monkeypatch):
    """E2E-F09-T1-03: Atomic save leaves no temp files and preserves target on failure."""
    import os

    from dpmm.core.ini_parser import load_ini, save_ini

    ini_path = tmp_path / "atomic.ini"
    original_text = "[SectionA]\nKey = original\n"
    ini_path.write_text(original_text, encoding="utf-8")

    doc = load_ini(ini_path)
    doc.set("SectionA", "Key", "updated")
    save_ini(ini_path, doc)

    leftovers = [p for p in tmp_path.iterdir() if p.name != "atomic.ini"]
    assert leftovers == []
    assert load_ini(ini_path).get("SectionA", "Key") == "updated"

    # Simulate failure right at os.replace and confirm original bytes remain intact
    doc2 = load_ini(ini_path)
    doc2.set("SectionA", "Key", "corrupted_mid_write")

    def _boom(src, dst):
        raise OSError("simulated disk failure during replace")

    monkeypatch.setattr(os, "replace", _boom)
    with pytest.raises(OSError):
        save_ini(ini_path, doc2)

    assert load_ini(ini_path).get("SectionA", "Key") == "updated"


@pytest.mark.tier1
def test_e2e_f09_t1_04_zachfix_schema_21_sections_completeness(e2e_paths):
    """E2E-F09-T1-04: assets/zachfix_schema.json loads cleanly with all 21 sections."""
    from dpmm.core.ini_parser import load_zachfix_schema

    schema_path = e2e_paths.assets_dir / "zachfix_schema.json"
    schema = load_zachfix_schema(schema_path)
    assert isinstance(schema, dict)

    sections = _extract_schema_sections(schema)
    assert len(sections) == 21

    enum_count = 0
    for sec_name, sec_body in sections.items():
        assert isinstance(sec_body, dict) and len(sec_body) > 0, (
            f"Schema section {sec_name!r} should contain key definitions"
        )
        keys_map = sec_body.get("keys", sec_body.get("options", sec_body))
        assert isinstance(keys_map, dict) and len(keys_map) > 0, (
            f"Schema section {sec_name!r} should contain key definitions"
        )
        for key_name, meta in keys_map.items():
            assert isinstance(meta, dict)
            desc = meta.get("description") or meta.get("tooltip") or meta.get("desc")
            assert isinstance(desc, str) and desc.strip(), (
                f"Missing description/tooltip for {sec_name}.{key_name}"
            )
            choices = (
                meta.get("choices")
                or meta.get("options")
                or meta.get("enum")
                or meta.get("values")
            )
            if choices is not None:
                enum_count += 1
                assert len(choices) >= 2

    assert enum_count >= 1


@pytest.mark.tier1
def test_e2e_f09_t1_05_add_new_key_and_new_section():
    """E2E-F09-T1-05: Adding a new key and a brand-new section via IniDocument.set."""
    from dpmm.core.ini_parser import IniDocument

    raw = (
        "; Header comment\n"
        "[ExistingSection]\n"
        "OldKey = 1\n"
    )
    doc = IniDocument.parse(raw)
    doc.set("ExistingSection", "NewKey", "42")
    doc.set("BrandNewSection", "Flag", "true")

    assert "BrandNewSection" in doc.sections()
    assert doc.get("ExistingSection", "NewKey") == "42"
    assert doc.get("BrandNewSection", "Flag") == "true"

    out = doc.to_string()
    assert "; Header comment" in out
    reparsed = IniDocument.parse(out)
    assert reparsed.sections() == ["ExistingSection", "BrandNewSection"]
    assert reparsed.get("ExistingSection", "OldKey") == "1"
    assert reparsed.get("ExistingSection", "NewKey") == "42"
    assert reparsed.get("BrandNewSection", "Flag") == "true"


@pytest.mark.tier1
def test_e2e_f09_t1_06_comment_extraction_for_tooltips():
    """E2E-F09-T1-06: Preceding ';' comments are associated cleanly with target keys."""
    from dpmm.core.ini_parser import IniDocument

    raw = (
        "[Display]\n"
        "; Enable borderless fullscreen mode.\n"
        "; Recommended for modern Windows.\n"
        "Borderless = 1\n"
        "Scale = 100 ; Output scale percentage\n"
    )
    doc = IniDocument.parse(raw)
    comment = _find_ini_comment(doc, "Display", "Borderless")
    assert comment is not None, "IniDocument should expose parsed comment text for keys"
    assert "Enable borderless fullscreen mode" in comment
    assert not comment.lstrip().startswith(";")


@pytest.mark.tier2
def test_e2e_f09_t2_01_crlf_lf_and_utf8_bom_handling(tmp_path: Path):
    """E2E-F09-T2-01: UTF-8 BOM + CRLF line endings + non-ASCII comment survival."""
    from dpmm.core.ini_parser import load_ini, save_ini

    ini_path = tmp_path / "bom_crlf.ini"
    raw_bytes = (
        "\ufeff[FirstSection]\r\n"
        "; Café resolution — résumé note\r\n"
        "Width = 1280\r\n"
        "Height = 720\r\n"
    ).encode("utf-8")
    ini_path.write_bytes(raw_bytes)

    doc = load_ini(ini_path)
    assert "FirstSection" in doc.sections()
    assert doc.get("FirstSection", "Width") == "1280"

    doc.set("FirstSection", "Width", "2560")
    save_ini(ini_path, doc)

    text = ini_path.read_text(encoding="utf-8-sig")
    assert "Café resolution — résumé note" in text
    assert "\n\n\n" not in text

    reloaded = load_ini(ini_path)
    assert "FirstSection" in reloaded.sections()
    assert reloaded.get("FirstSection", "Width") == "2560"
    assert reloaded.get("FirstSection", "Height") == "720"


@pytest.mark.tier2
def test_e2e_f09_t2_02_values_containing_equals_and_semicolon():
    """E2E-F09-T2-02: Values containing '=' are not truncated on parse/save roundtrip."""
    from dpmm.core.ini_parser import IniDocument

    raw = (
        "[Custom]\n"
        "Format = A=B=C\n"
        "Path = C:\\Games\\DP\\mods\n"
        "Other = 1\n"
    )
    doc = IniDocument.parse(raw)
    assert doc.get("Custom", "Format") == "A=B=C"
    assert doc.get("Custom", "Path") == "C:\\Games\\DP\\mods"

    doc.set("Custom", "Other", "2")
    reparsed = IniDocument.parse(doc.to_string())
    assert reparsed.get("Custom", "Format") == "A=B=C"
    assert reparsed.get("Custom", "Path") == "C:\\Games\\DP\\mods"
    assert reparsed.get("Custom", "Other") == "2"


@pytest.mark.tier2
def test_e2e_f09_t2_03_missing_key_section_defaults_without_mutation():
    """E2E-F09-T2-03: Querying missing section/key returns default without mutating doc."""
    from dpmm.core.ini_parser import IniDocument

    doc = IniDocument.parse("[Only]\nKnown = yes\n")
    sig = inspect.signature(doc.get)
    if "default" in sig.parameters or len(sig.parameters) >= 3:
        missing_sec = doc.get("MissingSection", "MissingKey", "fallback")
        missing_key = doc.get("Only", "NoSuchKey", "fallback")
        assert missing_sec == "fallback"
        assert missing_key == "fallback"
    else:
        assert doc.get("MissingSection", "MissingKey") is None
        assert doc.get("Only", "NoSuchKey") is None

    assert doc.sections() == ["Only"]


@pytest.mark.tier2
def test_e2e_f09_t2_04_empty_and_comment_only_ini():
    """E2E-F09-T2-04: Empty and comment-only INI documents parse and mutate cleanly."""
    from dpmm.core.ini_parser import IniDocument

    empty_doc = IniDocument.parse("")
    assert empty_doc.sections() == []
    assert empty_doc.to_string() == ""

    comment_text = "; just a comment\n; line 2\n"
    comment_doc = IniDocument.parse(comment_text)
    assert comment_doc.sections() == []
    assert comment_doc.to_string() == comment_text

    comment_doc.set("Added", "Key", "Value")
    out = comment_doc.to_string()
    assert "; just a comment" in out
    assert "[Added]" in out
    reparsed = IniDocument.parse(out)
    assert reparsed.get("Added", "Key") == "Value"


@pytest.mark.tier2
def test_e2e_f09_t2_05_duplicate_keys_and_missing_schema_file(tmp_path: Path):
    """E2E-F09-T2-05: Duplicate keys parse deterministically; missing schema raises FileNotFoundError."""
    from dpmm.core.ini_parser import IniDocument, load_zachfix_schema

    dup_ini = (
        "[DupSection]\n"
        "Mode = first\n"
        "Mode = second\n"
    )
    doc = IniDocument.parse(dup_ini)
    assert doc.get("DupSection", "Mode") in ("first", "second")

    doc.set("DupSection", "Mode", "third")
    assert IniDocument.parse(doc.to_string()).get("DupSection", "Mode") == "third"

    missing_schema = tmp_path / "does_not_exist_schema.json"
    with pytest.raises(FileNotFoundError):
        load_zachfix_schema(missing_schema)


# ===========================================================================
# F10 — Runtime QUiLoader & Theme Engine
# ===========================================================================


@pytest.mark.tier1
def test_e2e_f10_t1_01_all_four_ui_files_load_with_documented_objectnames(
    qapp, e2e_paths
):
    """E2E-F10-T1-01: All 4 .ui files load via QUiLoader with every documented objectName."""
    expected_widgets = {
        "main_window.ui": [
            "mainWindow",
            "sidebarWidget",
            "navMyModsBtn",
            "navBrowseModsBtn",
            "openSetupBtn",
            "openSaveManagerBtn",
            "reloadThemeBtn",
            "pageStack",
            "myModsPage",
            "browseModsPage",
            "modsListWidget",
            "importModBtn",
            "moveUpBtn",
            "moveDownBtn",
            "restoreVanillaBtn",
            "launchGameBtn",
            "conflictBannerLabel",
            "catalogListWidget",
            "refreshCatalogBtn",
            "statusLabel",
        ],
        "setup_dialog.ui": [
            "setupDialog",
            "gameDirEdit",
            "browseGameDirBtn",
            "autoDetectBtn",
            "asiStatusLabel",
            "installAsiBtn",
            "patchStatusLabel",
            "applyPatchBtn",
            "revertPatchBtn",
            "reshadeStatusLabel",
            "detectReshadeBtn",
            "reshadeEnableCheck",
            "zachfixStatusLabel",
            "installZachfixBtn",
            "apiDx9Radio",
            "apiVulkanRadio",
            "hkcuVulkanCheck",
            "applyGraphicsBtn",
            "closeBtn",
        ],
        "ini_settings_dialog.ui": [
            "iniSettingsDialog",
            "iniSelectorCombo",
            "settingsScrollArea",
            "settingsFormContainer",
            "saveIniBtn",
            "resetDefaultBtn",
            "closeBtn",
        ],
        "save_manager_dialog.ui": [
            "saveManagerDialog",
            "saveStatusLabel",
            "backupsTable",
            "createBackupBtn",
            "backupLabelEdit",
            "restoreBackupBtn",
            "deleteBackupBtn",
            "closeBtn",
        ],
    }

    loaded = []
    try:
        for ui_file, object_names in expected_widgets.items():
            widget = _load_ui_via_loader(ui_file, e2e_paths)
            assert widget is not None
            loaded.append(widget)
            for name in object_names:
                found = _find_widget(widget, name)
                assert found is not None, f"{ui_file} missing objectName {name!r}"
    finally:
        for w in loaded:
            w.close()
            w.deleteLater()
        qapp.processEvents()


@pytest.mark.tier1
def test_e2e_f10_t1_02_ui_override_precedence_over_ui(qapp, e2e_paths):
    """E2E-F10-T1-02: ui_override/ takes precedence over bundled ui/."""
    bundled = e2e_paths.ui_dir / "main_window.ui"
    override = e2e_paths.ui_override_dir / "main_window.ui"
    xml_text = bundled.read_text(encoding="utf-8")
    assert "statusLabel" in xml_text

    # Mutate statusLabel's initial text in the override XML
    import xml.etree.ElementTree as ET

    tree = ET.ElementTree(ET.fromstring(xml_text))
    root = tree.getroot()
    updated = False
    for elem in root.iter("widget"):
        if elem.attrib.get("name") == "statusLabel":
            prop = elem.find("./property[@name='text']/string")
            if prop is None:
                prop_el = ET.SubElement(elem, "property", {"name": "text"})
                prop = ET.SubElement(prop_el, "string")
            prop.text = "OVERRIDE_ACTIVE"
            updated = True
            break
    assert updated
    tree.write(override, encoding="utf-8", xml_declaration=True)

    assert e2e_paths.resolve_ui_file("main_window.ui") == override
    widget = _load_ui_via_loader("main_window.ui", e2e_paths)
    try:
        status = _find_widget(widget, "statusLabel")
        assert status is not None
        assert status.text() == "OVERRIDE_ACTIVE"
    finally:
        widget.close()
        widget.deleteLater()
        qapp.processEvents()


@pytest.mark.tier1
def test_e2e_f10_t1_03_default_qss_startup_application(qapp, e2e_paths):
    """E2E-F10-T1-03: themes/default.qss is resolved and applied via MainWindow / reloadThemeBtn."""
    from dpmm.config import ManagerConfig

    theme_path = e2e_paths.resolve_theme_file("default.qss")
    assert theme_path.is_file()
    assert theme_path == (e2e_paths.resource_root / "themes" / "default.qss")
    qss_text = theme_path.read_text(encoding="utf-8")
    assert qss_text.strip()

    qapp.setStyleSheet("")
    cfg = ManagerConfig(first_run_completed=True)
    win = _construct_main_window(cfg, e2e_paths)
    try:
        win.show()
        qapp.processEvents()
        applied = (qapp.styleSheet() or win.styleSheet()).strip()
        if not applied:
            # If initial QSS is applied by dpmm.main bootstrap rather than MainWindow.__init__,
            # verify MainWindow's theme loader via reloadThemeBtn applies bundled default.qss.
            reload_btn = _find_widget(win, "reloadThemeBtn")
            assert reload_btn is not None
            reload_btn.click()
            qapp.processEvents()
            applied = (qapp.styleSheet() or win.styleSheet()).strip()
        assert applied == qss_text.strip()
    finally:
        qapp.setStyleSheet("")
        win.close()
        win.deleteLater()
        qapp.processEvents()


@pytest.mark.tier1
def test_e2e_f10_t1_04_live_reload_theme_without_restart(qapp, qtbot, e2e_paths):
    """E2E-F10-T1-04: Clicking reloadThemeBtn live-reloads updated QSS without restart."""
    from PySide6.QtCore import Qt
    from dpmm.config import ManagerConfig

    custom_qss = e2e_paths.themes_dir / "default.qss"
    custom_qss.write_text("QMainWindow { background-color: #112233; }\n", encoding="utf-8")

    cfg = ManagerConfig(first_run_completed=True)
    win = _construct_main_window(cfg, e2e_paths)
    qtbot.addWidget(win)
    win.show()
    qapp.processEvents()

    custom_qss.write_text("QMainWindow { background-color: #123456; }\n", encoding="utf-8")
    reload_btn = _find_widget(win, "reloadThemeBtn")
    assert reload_btn is not None
    qtbot.mouseClick(reload_btn, Qt.MouseButton.LeftButton)
    qapp.processEvents()

    applied = qapp.styleSheet() or win.styleSheet()
    assert "#123456" in applied


@pytest.mark.tier1
def test_e2e_f10_t1_05_theme_override_precedence(e2e_paths):
    """E2E-F10-T1-05: app_root/themes/default.qss takes precedence over resource_root/themes/."""
    custom_qss = e2e_paths.themes_dir / "default.qss"
    custom_qss.write_text("QWidget { color: #abcdef; }\n", encoding="utf-8")

    resolved = e2e_paths.resolve_theme_file("default.qss")
    assert resolved == custom_qss


@pytest.mark.tier2
def test_e2e_f10_t2_01_ui_override_missing_non_critical_widget_graceful(
    qapp, qtbot, e2e_paths
):
    """E2E-F10-T2-01: MainWindow gracefully handles ui_override missing optional status/banner labels."""
    import xml.etree.ElementTree as ET

    from PySide6.QtCore import Qt
    from dpmm.config import ManagerConfig

    xml_text = (e2e_paths.ui_dir / "main_window.ui").read_text(encoding="utf-8")
    root = ET.fromstring(xml_text)

    # Remove statusLabel and conflictBannerLabel from their parent elements
    for parent in root.iter():
        for child in list(parent):
            if child.tag == "widget" and child.attrib.get("name") in (
                "statusLabel",
                "conflictBannerLabel",
            ):
                parent.remove(child)

    override_path = e2e_paths.ui_override_dir / "main_window.ui"
    ET.ElementTree(root).write(override_path, encoding="utf-8", xml_declaration=True)

    cfg = ManagerConfig(first_run_completed=True)
    win = _construct_main_window(cfg, e2e_paths)
    qtbot.addWidget(win)
    win.show()
    qapp.processEvents()

    nav_browse = _find_widget(win, "navBrowseModsBtn")
    nav_my = _find_widget(win, "navMyModsBtn")
    stack = _find_widget(win, "pageStack")
    browse_page = _find_widget(win, "browseModsPage")
    my_page = _find_widget(win, "myModsPage")

    qtbot.mouseClick(nav_browse, Qt.MouseButton.LeftButton)
    qapp.processEvents()
    assert stack.currentWidget() is browse_page

    qtbot.mouseClick(nav_my, Qt.MouseButton.LeftButton)
    qapp.processEvents()
    assert stack.currentWidget() is my_page


@pytest.mark.tier2
def test_e2e_f10_t2_02_corrupt_xml_in_ui_override_safe_handling(qapp, e2e_paths):
    """E2E-F10-T2-02: Corrupt XML in ui_override/ either falls back cleanly or raises RuntimeError."""
    from dpmm.config import ManagerConfig

    corrupt_override = e2e_paths.ui_override_dir / "main_window.ui"
    corrupt_override.write_text("<ui><broken", encoding="utf-8")

    cfg = ManagerConfig(first_run_completed=True)
    win = None
    try:
        try:
            win = _construct_main_window(cfg, e2e_paths)
        except RuntimeError as exc:
            assert "main_window.ui" in str(exc) or "ui" in str(exc).lower()
        else:
            # Clean fallback to bundled main_window.ui
            assert _find_widget(win, "navMyModsBtn") is not None
    finally:
        if win is not None:
            win.close()
            win.deleteLater()
        qapp.processEvents()


@pytest.mark.tier2
def test_e2e_f10_t2_03_missing_default_qss_graceful_degradation(
    qapp, qtbot, e2e_paths
):
    """E2E-F10-T2-03: Missing default.qss in both theme dirs degrades gracefully without crash."""
    from PySide6.QtCore import Qt
    from dpmm.config import ManagerConfig

    for candidate in (
        e2e_paths.themes_dir / "default.qss",
        e2e_paths.resource_root / "themes" / "default.qss",
    ):
        if candidate.exists():
            candidate.unlink()

    cfg = ManagerConfig(first_run_completed=True)
    win = _construct_main_window(cfg, e2e_paths)
    qtbot.addWidget(win)
    win.show()
    qapp.processEvents()

    reload_btn = _find_widget(win, "reloadThemeBtn")
    qtbot.mouseClick(reload_btn, Qt.MouseButton.LeftButton)
    qapp.processEvents()
    assert win.isVisible()


@pytest.mark.tier2
def test_e2e_f10_t2_04_invalid_qss_syntax_on_live_reload(qapp, qtbot, e2e_paths):
    """E2E-F10-T2-04: Malformed QSS syntax during live reload keeps app responsive."""
    from PySide6.QtCore import Qt
    from dpmm.config import ManagerConfig

    custom_qss = e2e_paths.themes_dir / "default.qss"
    custom_qss.write_text("QWidget { color: ;;; ???\n", encoding="utf-8")

    cfg = ManagerConfig(first_run_completed=True)
    win = _construct_main_window(cfg, e2e_paths)
    qtbot.addWidget(win)
    win.show()
    qapp.processEvents()

    reload_btn = _find_widget(win, "reloadThemeBtn")
    qtbot.mouseClick(reload_btn, Qt.MouseButton.LeftButton)
    qapp.processEvents()

    # App remains responsive to navigation after malformed QSS reload
    nav_browse = _find_widget(win, "navBrowseModsBtn")
    qtbot.mouseClick(nav_browse, Qt.MouseButton.LeftButton)
    qapp.processEvents()
    assert _find_widget(win, "pageStack").currentWidget() is _find_widget(
        win, "browseModsPage"
    )


@pytest.mark.tier2
def test_e2e_f10_t2_05_missing_ui_filename_resolution(qapp, e2e_paths):
    """E2E-F10-T2-05: Loading a non-existent .ui file raises FileNotFoundError naming the file."""
    with pytest.raises(FileNotFoundError, match="nonexistent\\.ui"):
        _load_ui_via_loader("nonexistent.ui", e2e_paths)
