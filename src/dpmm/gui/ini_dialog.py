"""Dynamic INI Settings Dialog controller with ZachFix schema dropdowns, tooltips, and Reset to Default."""

from __future__ import annotations

from pathlib import Path, PurePosixPath
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtGui import QShowEvent
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFormLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QWidget,
)

from dpmm.config import ManagerConfig, ModEntry, load_config
from dpmm.core.deployer import deploy_mods
from dpmm.core.game_detect import validate_game_dir
from dpmm.core.ini_parser import (
    IniDocument,
    load_ini,
    load_zachfix_schema,
    lookup_schema_field,
    save_ini,
)
from dpmm.gui.ui_loader import center_on_screen, load_ui
from dpmm.paths import AppPaths


class IniSettingsDialog(QDialog):
    """Schema-assisted INI settings editor for a single staged mod."""

    def __init__(
        self,
        mod_entry: ModEntry,
        paths: AppPaths,
        cfg: ManagerConfig | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.mod_entry = mod_entry
        self.paths = paths
        self.cfg = cfg if cfg is not None else load_config(self.paths.config_file)
        self._centered_once = False

        load_ui("ini_settings_dialog.ui", self.paths, base_widget=self)

        self.iniSelectorCombo = self.findChild(QComboBox, "iniSelectorCombo")
        self.settingsScrollArea = self.findChild(QScrollArea, "settingsScrollArea")
        self.settingsFormContainer = self.findChild(QWidget, "settingsFormContainer")
        self.saveIniBtn = self.findChild(QPushButton, "saveIniBtn")
        self.resetDefaultBtn = self.findChild(QPushButton, "resetDefaultBtn")
        self.closeBtn = self.findChild(QPushButton, "closeBtn")

        self._current_rel_ini: str | None = None
        self._doc: IniDocument | None = None
        self._field_bindings: list[tuple[str, str, QWidget]] = []

        self._connect_signals()
        self._populate_ini_selector()

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if not self._centered_once:
            self._centered_once = True
            center_on_screen(self)

    def _connect_signals(self) -> None:
        if self.iniSelectorCombo is not None:
            self.iniSelectorCombo.currentTextChanged.connect(self._on_ini_selected)
        if self.saveIniBtn is not None:
            self.saveIniBtn.clicked.connect(self._on_save)
        if self.resetDefaultBtn is not None:
            self.resetDefaultBtn.clicked.connect(self._on_reset_default)
        if self.closeBtn is not None:
            self.closeBtn.clicked.connect(self.accept)

    def _discover_ini_files(self) -> list[str]:
        staging_dir = self.paths.mods_dir / self.mod_entry.mod_id
        if not staging_dir.is_dir():
            return []
        found = [
            p.relative_to(staging_dir).as_posix()
            for p in staging_dir.rglob("*")
            if p.is_file() and p.suffix.lower() == ".ini"
        ]
        return sorted(found, key=str.casefold)

    def _populate_ini_selector(self) -> None:
        if self.iniSelectorCombo is None:
            return
        self.iniSelectorCombo.blockSignals(True)
        self.iniSelectorCombo.clear()
        inis = self._discover_ini_files()
        for rel in inis:
            self.iniSelectorCombo.addItem(rel)
        self.iniSelectorCombo.blockSignals(False)

        if inis:
            self._on_ini_selected(inis[0])
        else:
            self._clear_form()
            if self.saveIniBtn is not None:
                self.saveIniBtn.setEnabled(False)
            if self.resetDefaultBtn is not None:
                self.resetDefaultBtn.setEnabled(False)

    def _ensure_form_layout(self) -> QFormLayout | None:
        if self.settingsFormContainer is None:
            return None
        layout = self.settingsFormContainer.layout()
        if isinstance(layout, QFormLayout):
            return layout
        new_layout = QFormLayout(self.settingsFormContainer)
        return new_layout

    def _clear_form(self) -> None:
        self._field_bindings.clear()
        if self.settingsFormContainer is None:
            return
        layout = self.settingsFormContainer.layout()
        if layout is not None:
            while layout.count():
                item = layout.takeAt(0)
                w = item.widget()
                if w is not None:
                    w.setParent(None)
                    w.deleteLater()
        for child in list(self.settingsFormContainer.children()):
            if isinstance(child, QWidget):
                child.setParent(None)
                child.deleteLater()

    def _load_schema_for(self, rel_ini: str) -> dict[str, Any]:
        if PurePosixPath(rel_ini).name.casefold() != "zachfix.ini":
            return {}
        schema_path = self.paths.assets_dir / "zachfix_schema.json"
        if not schema_path.is_file():
            return {}
        try:
            return load_zachfix_schema(schema_path)
        except (OSError, ValueError):
            return {}

    def _on_ini_selected(self, rel_ini: str) -> None:
        self._clear_form()
        self._current_rel_ini = rel_ini or None
        self._doc = None
        if self.saveIniBtn is not None:
            self.saveIniBtn.setEnabled(False)
        if self.resetDefaultBtn is not None:
            self.resetDefaultBtn.setEnabled(False)
        if not rel_ini:
            return

        ini_path = self.paths.mods_dir / self.mod_entry.mod_id / Path(*PurePosixPath(rel_ini).parts)
        if not ini_path.is_file():
            return

        try:
            self._doc = load_ini(ini_path)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "Load INI Failed", str(exc))
            return
        schema = self._load_schema_for(rel_ini)
        form_layout = self._ensure_form_layout()
        if form_layout is None:
            return

        for section in self._doc.sections():
            header = QLabel(f"[{section}]", self.settingsFormContainer)
            header.setObjectName(f"sectionHeader_{section}")
            header.setStyleSheet("font-weight: bold; margin-top: 6px;")
            form_layout.addRow(header)

            for key, value in self._doc.items(section):
                meta = lookup_schema_field(schema, section, key) if schema else None
                raw_choices = None
                if meta is not None:
                    for attr in ("choices", "options", "enum", "values"):
                        cand = meta.get(attr)
                        if isinstance(cand, list) and cand:
                            raw_choices = cand
                            break

                editor: QWidget
                if raw_choices is not None:
                    combo = QComboBox(self.settingsFormContainer)
                    combo.setObjectName(f"field_{section}_{key}")
                    choice_values: list[str] = []
                    for choice in raw_choices:
                        if isinstance(choice, dict) and "value" in choice:
                            choice_str = str(choice["value"])
                        else:
                            choice_str = str(choice)
                        choice_values.append(choice_str)
                        combo.addItem(choice_str)
                    if value in choice_values:
                        combo.setCurrentIndex(choice_values.index(value))
                    else:
                        combo.addItem(value)
                        combo.setCurrentIndex(combo.count() - 1)
                    editor = combo
                else:
                    line_edit = QLineEdit(value, self.settingsFormContainer)
                    line_edit.setObjectName(f"field_{section}_{key}")
                    editor = line_edit

                ini_comment = self._doc.get_comment(section, key) or ""
                schema_tip = ""
                if meta is not None:
                    schema_tip = str(meta.get("tooltip") or meta.get("description") or "").strip()
                tooltip_parts = [p for p in (ini_comment, schema_tip) if p]
                tooltip = "\n".join(dict.fromkeys(tooltip_parts))
                if tooltip:
                    editor.setToolTip(tooltip)

                label = QLabel(key, self.settingsFormContainer)
                if tooltip:
                    label.setToolTip(tooltip)
                form_layout.addRow(label, editor)
                self._field_bindings.append((section, key, editor))

        if self.saveIniBtn is not None:
            self.saveIniBtn.setEnabled(True)
        if self.resetDefaultBtn is not None:
            default_ini = (
                self.paths.defaults_dir / self.mod_entry.mod_id / Path(*PurePosixPath(rel_ini).parts)
            )
            self.resetDefaultBtn.setEnabled(default_ini.is_file())

    def _staging_ini_path(self) -> Path | None:
        if not self._current_rel_ini:
            return None
        return (
            self.paths.mods_dir
            / self.mod_entry.mod_id
            / Path(*PurePosixPath(self._current_rel_ini).parts)
        )

    def _default_ini_path(self) -> Path | None:
        if not self._current_rel_ini:
            return None
        return (
            self.paths.defaults_dir
            / self.mod_entry.mod_id
            / Path(*PurePosixPath(self._current_rel_ini).parts)
        )

    def _sync_to_game_dir_if_enabled(self) -> None:
        if self.mod_entry.enabled and validate_game_dir(self.cfg.game_dir):
            deploy_mods(self.cfg, self.paths)

    def _on_save(self) -> None:
        ini_path = self._staging_ini_path()
        if ini_path is None or self._doc is None:
            return

        for section, key, editor in self._field_bindings:
            if isinstance(editor, QComboBox):
                val = editor.currentText()
            elif isinstance(editor, QLineEdit):
                val = editor.text()
            else:
                continue
            self._doc.set(section, key, val)

        try:
            save_ini(ini_path, self._doc)
            self._sync_to_game_dir_if_enabled()
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "Save INI Failed", str(exc))

    def _on_reset_default(self) -> None:
        ini_path = self._staging_ini_path()
        default_path = self._default_ini_path()
        if ini_path is None or default_path is None or not default_path.is_file():
            QMessageBox.warning(
                self,
                "Default Missing",
                "No pristine default INI file found for this selection.",
            )
            return

        reply = QMessageBox.question(
            self,
            "Reset to Default",
            f"Reset {self._current_rel_ini} back to its original default settings?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        try:
            default_doc = load_ini(default_path)
            save_ini(ini_path, default_doc)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "Reset INI Failed", str(exc))
            return
        self._doc = default_doc
        try:
            self._sync_to_game_dir_if_enabled()
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "Deploy Failed", str(exc))

        if any(default_doc.get(section, key) is None for section, key, _ in self._field_bindings):
            if self._current_rel_ini:
                self._on_ini_selected(self._current_rel_ini)
            return

        # Update existing form widgets in place so both callers holding widget refs and UI stay synced
        for section, key, editor in self._field_bindings:
            val = default_doc.get(section, key)
            if val is None:
                continue
            if isinstance(editor, QComboBox):
                idx = editor.findText(val)
                if idx < 0:
                    editor.addItem(val)
                    idx = editor.count() - 1
                editor.setCurrentIndex(idx)
            elif isinstance(editor, QLineEdit):
                editor.setText(val)
