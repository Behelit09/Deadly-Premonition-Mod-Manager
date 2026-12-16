"""ReShade Options Dialog for selecting and installing official shaders and 32-bit add-ons."""

from __future__ import annotations

from pathlib import Path

import httpx
from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QShowEvent
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from dpmm.config import ManagerConfig, load_config
from dpmm.core import game_detect, github_client
from dpmm.core.archive_importer import SecurityError
from dpmm.core.reshade_options import (
    EffectPackage,
    ReShadeAddon,
    fetch_reshade_catalog,
    install_reshade_packages_and_addons,
    is_reshade_addon_capable,
)
from dpmm.gui.ui_loader import center_on_screen, load_ui
from dpmm.paths import AppPaths


class ReShadeOptionsDialog(QDialog):
    """Modal dialog mimicking ReShade Setup's effect package and 32-bit add-on selector."""

    def __init__(
        self,
        paths: AppPaths,
        cfg: ManagerConfig | None = None,
        gh: github_client.GitHubClient | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.paths = paths
        self.paths.ensure_dirs()
        self.cfg = cfg if cfg is not None else load_config(self.paths.config_file)
        self._gh = gh
        self._centered_once = False
        self._effect_checks: list[tuple[EffectPackage, QCheckBox]] = []
        self._addon_checks: list[tuple[ReShadeAddon, QCheckBox]] = []

        load_ui("reshade_options_dialog.ui", self.paths, base_widget=self)

        self.effectsListWidget = self.findChild(QListWidget, "effectsListWidget")
        self.addonsListWidget = self.findChild(QListWidget, "addonsListWidget")
        self.addonSupportWarningLabel = self.findChild(QLabel, "addonSupportWarningLabel")
        self.reshadeOptionsStatusLabel = self.findChild(QLabel, "reshadeOptionsStatusLabel")
        self.refreshReshadeListBtn = self.findChild(QPushButton, "refreshReshadeListBtn")
        self.installReshadeOptionsBtn = self.findChild(QPushButton, "installReshadeOptionsBtn")
        self.cancelBtn = self.findChild(QPushButton, "cancelBtn")

        self._update_addon_warning()
        self._connect_signals()
        self.load_catalog(force_refresh=False)

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if not self._centered_once:
            self._centered_once = True
            center_on_screen(self)

    def _get_gh_client(self) -> tuple[github_client.GitHubClient, bool]:
        if self._gh is not None:
            return self._gh, False
        return github_client.GitHubClient(self.paths.cache_dir), True

    def _set_status(self, text: str) -> None:
        if self.reshadeOptionsStatusLabel is not None:
            self.reshadeOptionsStatusLabel.setText(text)

    def _update_addon_warning(self) -> None:
        if self.addonSupportWarningLabel is None:
            return
        addon_ok = is_reshade_addon_capable(self.paths.mods_source_dir)
        if addon_ok is False:
            self.addonSupportWarningLabel.setText(
                "Note: mods_source/ contains standard ReShade without full add-on support. "
                "Use ReShade_Setup_*_Addon.exe if a selected add-on does not load."
            )
            self.addonSupportWarningLabel.setVisible(True)
        else:
            self.addonSupportWarningLabel.setText("")
            self.addonSupportWarningLabel.setVisible(False)

    def _connect_signals(self) -> None:
        if self.refreshReshadeListBtn is not None:
            self.refreshReshadeListBtn.clicked.connect(lambda _=False: self.load_catalog(force_refresh=True))
        if self.installReshadeOptionsBtn is not None:
            self.installReshadeOptionsBtn.clicked.connect(self._on_install_clicked)
        if self.cancelBtn is not None:
            self.cancelBtn.clicked.connect(self.reject)

    def _add_selectable_row(
        self,
        list_widget: QListWidget,
        title: str,
        description: str,
        checked: bool,
        obj_name: str,
    ) -> QCheckBox:
        item = QListWidgetItem(list_widget)
        row_widget = QWidget(list_widget)
        row_widget.setStyleSheet("background: transparent;")
        layout = QVBoxLayout(row_widget)
        layout.setContentsMargins(8, 6, 8, 6)
        layout.setSpacing(2)

        checkbox = QCheckBox(title, row_widget)
        checkbox.setObjectName(obj_name)
        checkbox.setChecked(checked)
        layout.addWidget(checkbox)

        if description:
            desc_label = QLabel(description, row_widget)
            desc_label.setWordWrap(True)
            desc_label.setStyleSheet("color: #c8b6ad; font-size: 9pt; padding-left: 26px;")
            layout.addWidget(desc_label)

        row_widget.ensurePolished()
        layout.activate()
        hint = row_widget.sizeHint()
        item.setSizeHint(QSize(hint.width(), max(hint.height() + 8, 42)))
        list_widget.setItemWidget(item, row_widget)
        return checkbox

    def load_catalog(self, *, force_refresh: bool = False) -> None:
        if self.effectsListWidget is None or self.addonsListWidget is None:
            return
        self._set_status("Loading ReShade EffectPackages and Add-ons list...")
        client, owns = self._get_gh_client()
        try:
            packages, addons = fetch_reshade_catalog(
                client,
                self.paths.cache_dir,
                force_refresh=force_refresh,
            )
        except (OSError, ValueError, httpx.HTTPError, httpx.InvalidURL) as exc:
            self._set_status(f"Failed to load ReShade list: {exc}")
            if force_refresh:
                QMessageBox.warning(self, "ReShade List Error", str(exc))
            return
        finally:
            if owns:
                client.close()

        self.effectsListWidget.clear()
        self.addonsListWidget.clear()
        self._effect_checks.clear()
        self._addon_checks.clear()

        for pkg in packages:
            label = f"{pkg.name} (Required)" if pkg.required else pkg.name
            cb = self._add_selectable_row(
                self.effectsListWidget,
                label,
                pkg.description,
                pkg.enabled_by_default,
                f"effectCheck_{pkg.key}",
            )
            self._effect_checks.append((pkg, cb))

        for addon in addons:
            cb = self._add_selectable_row(
                self.addonsListWidget,
                addon.name,
                addon.description,
                False,
                f"addonCheck_{addon.key}",
            )
            self._addon_checks.append((addon, cb))

        self._set_status(
            f"Loaded {len(packages)} effect package(s) and {len(addons)} 32-bit add-on(s)."
        )

    def _on_install_clicked(self) -> None:
        if not game_detect.validate_game_dir(self.cfg.game_dir):
            QMessageBox.warning(
                self,
                "Invalid Game Folder",
                "Please select a valid Deadly Premonition folder in Setup first.",
            )
            return

        selected_packages = [pkg for pkg, cb in self._effect_checks if cb.isChecked()]
        selected_addons = [addon for addon, cb in self._addon_checks if cb.isChecked()]
        if not selected_packages and not selected_addons:
            QMessageBox.information(
                self,
                "Nothing Selected",
                "Select at least one effect package or add-on to install.",
            )
            return

        if self.installReshadeOptionsBtn is not None:
            self.installReshadeOptionsBtn.setEnabled(False)
        self._set_status("Downloading and installing selected ReShade options...")
        QApplication.processEvents()

        client, owns = self._get_gh_client()
        try:
            report = install_reshade_packages_and_addons(
                Path(self.cfg.game_dir),
                self.paths,
                client,
                selected_packages,
                selected_addons,
            )
        except (OSError, ValueError, SecurityError, httpx.HTTPError, httpx.InvalidURL) as exc:
            self._set_status(f"Install failed: {exc}")
            QMessageBox.warning(self, "ReShade Install Failed", str(exc))
            return
        finally:
            if owns:
                client.close()
            if self.installReshadeOptionsBtn is not None:
                self.installReshadeOptionsBtn.setEnabled(True)

        summary = (
            f"Installed {len(report.installed_packages)} effect package(s) "
            f"({report.effect_files_count} shader file(s), {report.texture_files_count} texture(s)) "
            f"and {len(report.addon_files)} add-on(s)."
        )
        if report.warnings:
            summary = f"{summary}\n\n" + "\n".join(report.warnings)
        self._set_status(summary.splitlines()[0])
        QMessageBox.information(self, "ReShade Options Installed", summary)
        self.accept()
