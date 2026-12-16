"""ReShade Options Dialog for selecting and installing official shaders and 32-bit add-ons."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import httpx
from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QShowEvent
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QHBoxLayout,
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


@dataclass
class _EffectRowControl:
    package: EffectPackage
    item: QListWidgetItem
    row_widget: QWidget
    layout: QVBoxLayout
    package_cb: QCheckBox
    toggle_btn: QPushButton | None = None
    sub_widget: QWidget | None = None
    effect_cbs: list[tuple[str, QCheckBox]] = field(default_factory=list)
    syncing: bool = False


class ReShadeOptionsDialog(QDialog):
    """Modal dialog mimicking ReShade Setup's tri-state effect package and 32-bit add-on selector."""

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
        self._effect_rows: list[_EffectRowControl] = []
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
            self.refreshReshadeListBtn.clicked.connect(
                lambda _=False: self.load_catalog(force_refresh=True)
            )
        if self.installReshadeOptionsBtn is not None:
            self.installReshadeOptionsBtn.clicked.connect(self._on_install_clicked)
        if self.cancelBtn is not None:
            self.cancelBtn.clicked.connect(self.reject)

    def _resize_effect_row(self, ctrl: _EffectRowControl) -> None:
        if self.effectsListWidget is None:
            return
        ctrl.row_widget.ensurePolished()
        ctrl.layout.activate()
        ctrl.row_widget.adjustSize()
        hint = ctrl.row_widget.sizeHint()
        ctrl.item.setSizeHint(QSize(hint.width(), max(hint.height() + 8, 42)))
        self.effectsListWidget.doItemsLayout()

    def _set_expanded(self, ctrl: _EffectRowControl, expanded: bool) -> None:
        if ctrl.sub_widget is None:
            return
        ctrl.sub_widget.setVisible(expanded)
        if ctrl.toggle_btn is not None:
            count = len(ctrl.effect_cbs)
            arrow = "▾" if expanded else "▸"
            ctrl.toggle_btn.setText(f"{arrow} Effects ({count})")
        self._resize_effect_row(ctrl)

    def _on_package_clicked(self, ctrl: _EffectRowControl) -> None:
        if not ctrl.effect_cbs:
            return
        state = ctrl.package_cb.checkState()
        ctrl.syncing = True
        try:
            if state == Qt.CheckState.PartiallyChecked:
                # 1st click: expand author's effects list so user can pick specific shaders
                for _, child_cb in ctrl.effect_cbs:
                    child_cb.setChecked(False)
                self._set_expanded(ctrl, True)
            elif state == Qt.CheckState.Checked:
                # 2nd click: mark all effects in this package
                for _, child_cb in ctrl.effect_cbs:
                    child_cb.setChecked(True)
                self._resize_effect_row(ctrl)
            else:
                # 3rd click: clear all and collapse
                for _, child_cb in ctrl.effect_cbs:
                    child_cb.setChecked(False)
                self._set_expanded(ctrl, False)
        finally:
            ctrl.syncing = False

    def _on_child_effect_toggled(self, ctrl: _EffectRowControl) -> None:
        if ctrl.syncing:
            return
        checked_count = sum(1 for _, cb in ctrl.effect_cbs if cb.isChecked())
        total = len(ctrl.effect_cbs)
        if total == 0:
            return
        if checked_count == total:
            ctrl.package_cb.setCheckState(Qt.CheckState.Checked)
        elif checked_count > 0 or (ctrl.sub_widget is not None and ctrl.sub_widget.isVisible()):
            ctrl.package_cb.setCheckState(Qt.CheckState.PartiallyChecked)
        else:
            ctrl.package_cb.setCheckState(Qt.CheckState.Unchecked)

    def _add_effect_package_row(self, pkg: EffectPackage) -> None:
        if self.effectsListWidget is None:
            return
        item = QListWidgetItem(self.effectsListWidget)
        row_widget = QWidget(self.effectsListWidget)
        row_widget.setStyleSheet("background: transparent;")
        layout = QVBoxLayout(row_widget)
        layout.setContentsMargins(8, 6, 8, 6)
        layout.setSpacing(4)

        top_row = QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(8)

        label = f"{pkg.name} (Required)" if pkg.required else pkg.name
        pkg_cb = QCheckBox(label, row_widget)
        pkg_cb.setObjectName(f"effectCheck_{pkg.key}")
        has_children = bool(pkg.effect_files)
        pkg_cb.setTristate(has_children)
        pkg_cb.setChecked(pkg.enabled_by_default)
        top_row.addWidget(pkg_cb, 1)

        toggle_btn: QPushButton | None = None
        if has_children:
            toggle_btn = QPushButton(f"▸ Effects ({len(pkg.effect_files)})", row_widget)
            toggle_btn.setObjectName(f"effectToggleBtn_{pkg.key}")
            toggle_btn.setFlat(True)
            toggle_btn.setStyleSheet("color: #e2b98a; font-size: 9pt; padding: 2px 6px;")
            top_row.addWidget(toggle_btn)

        layout.addLayout(top_row)

        if pkg.description:
            desc_label = QLabel(pkg.description, row_widget)
            desc_label.setWordWrap(True)
            desc_label.setStyleSheet("color: #c8b6ad; font-size: 9pt; padding-left: 26px;")
            layout.addWidget(desc_label)

        sub_widget: QWidget | None = None
        effect_cbs: list[tuple[str, QCheckBox]] = []
        if has_children:
            sub_widget = QWidget(row_widget)
            sub_widget.setObjectName(f"effectsSubWidget_{pkg.key}")
            sub_widget.setStyleSheet("background: transparent;")
            sub_layout = QVBoxLayout(sub_widget)
            sub_layout.setContentsMargins(26, 4, 4, 2)
            sub_layout.setSpacing(3)
            for idx, eff_name in enumerate(pkg.effect_files):
                child_cb = QCheckBox(eff_name, sub_widget)
                child_cb.setObjectName(f"effectFileCheck_{pkg.key}_{idx}")
                child_cb.setChecked(pkg.enabled_by_default)
                sub_layout.addWidget(child_cb)
                effect_cbs.append((eff_name, child_cb))
            sub_widget.setVisible(False)
            layout.addWidget(sub_widget)

        ctrl = _EffectRowControl(
            package=pkg,
            item=item,
            row_widget=row_widget,
            layout=layout,
            package_cb=pkg_cb,
            toggle_btn=toggle_btn,
            sub_widget=sub_widget,
            effect_cbs=effect_cbs,
        )

        pkg_cb.clicked.connect(lambda _=False, c=ctrl: self._on_package_clicked(c))
        for _, child_cb in effect_cbs:
            child_cb.toggled.connect(lambda _=False, c=ctrl: self._on_child_effect_toggled(c))
        if toggle_btn is not None and sub_widget is not None:
            toggle_btn.clicked.connect(
                lambda _=False, c=ctrl, sw=sub_widget: self._set_expanded(c, not sw.isVisible())
            )

        self.effectsListWidget.setItemWidget(item, row_widget)
        self._resize_effect_row(ctrl)
        self._effect_rows.append(ctrl)

    def _add_addon_row(self, addon: ReShadeAddon) -> QCheckBox:
        assert self.addonsListWidget is not None
        item = QListWidgetItem(self.addonsListWidget)
        row_widget = QWidget(self.addonsListWidget)
        row_widget.setStyleSheet("background: transparent;")
        layout = QVBoxLayout(row_widget)
        layout.setContentsMargins(8, 6, 8, 6)
        layout.setSpacing(2)

        checkbox = QCheckBox(addon.name, row_widget)
        checkbox.setObjectName(f"addonCheck_{addon.key}")
        checkbox.setChecked(False)
        layout.addWidget(checkbox)

        if addon.description:
            desc_label = QLabel(addon.description, row_widget)
            desc_label.setWordWrap(True)
            desc_label.setStyleSheet("color: #c8b6ad; font-size: 9pt; padding-left: 26px;")
            layout.addWidget(desc_label)

        row_widget.ensurePolished()
        layout.activate()
        hint = row_widget.sizeHint()
        item.setSizeHint(QSize(hint.width(), max(hint.height() + 8, 42)))
        self.addonsListWidget.setItemWidget(item, row_widget)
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
        self._effect_rows.clear()
        self._addon_checks.clear()

        for pkg in packages:
            self._add_effect_package_row(pkg)

        for addon in addons:
            cb = self._add_addon_row(addon)
            self._addon_checks.append((addon, cb))

        self._set_status(
            f"Loaded {len(packages)} effect package(s) and {len(addons)} 32-bit add-on(s)."
        )

    def _collect_selected_effects(self) -> tuple[list[EffectPackage], dict[str, set[str]]]:
        selected_packages: list[EffectPackage] = []
        selected_effects: dict[str, set[str]] = {}
        for ctrl in self._effect_rows:
            pkg = ctrl.package
            if ctrl.effect_cbs:
                chosen = {name for name, cb in ctrl.effect_cbs if cb.isChecked()}
                if not chosen:
                    continue
                selected_packages.append(pkg)
                if len(chosen) < len(ctrl.effect_cbs):
                    selected_effects[pkg.key] = chosen
            elif ctrl.package_cb.isChecked():
                selected_packages.append(pkg)
        return selected_packages, selected_effects

    def _on_install_clicked(self) -> None:
        if not game_detect.validate_game_dir(self.cfg.game_dir):
            QMessageBox.warning(
                self,
                "Invalid Game Folder",
                "Please select a valid Deadly Premonition folder in Setup first.",
            )
            return

        selected_packages, selected_effects = self._collect_selected_effects()
        selected_addons = [addon for addon, cb in self._addon_checks if cb.isChecked()]
        if not selected_packages and not selected_addons:
            QMessageBox.information(
                self,
                "Nothing Selected",
                "Select at least one effect package, individual shader, or add-on to install.",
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
                selected_effects=selected_effects,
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
