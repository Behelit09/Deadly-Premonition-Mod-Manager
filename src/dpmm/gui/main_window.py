"""Main Window controller with My Mods, Browse Mods, Sidebar navigation, and live theme reload."""

from __future__ import annotations

import re
from pathlib import Path, PurePosixPath
from urllib.parse import urlparse

import httpx
from PySide6.QtCore import QPoint, QRectF, QSize, Qt, QTimer
from PySide6.QtGui import QCloseEvent, QColor, QPainter, QPainterPath, QPaintEvent, QPixmap, QShowEvent
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QStackedWidget,
    QWidget,
)

from dpmm.config import ManagerConfig, ModEntry, load_config, save_config
from dpmm.core import game_detect, github_client
from dpmm.core.archive_importer import SecurityError, import_archive
from dpmm.core.deployer import (
    deploy_mods,
    detect_conflicts,
    resolve_conflicts_overwrite,
    restore_vanilla,
    uninstall_mod,
)
from dpmm.core.github_client import DEFAULT_CATALOG_URL, CatalogEntry, ReleaseInfo
from dpmm.core.graphics_stack import (
    install_default_zachfix,
    is_reshade_installed,
    launch_game,
    safe_asset_filename,
)
from dpmm.core.mod_installer import (
    check_mod_updates,
    make_unique_mod_id,
    update_installed_mod,
)
from dpmm.gui.ini_dialog import IniSettingsDialog
from dpmm.gui.log_dialog import LogDialog
from dpmm.gui.reshade_options_dialog import ReShadeOptionsDialog
from dpmm.gui.save_dialog import SaveManagerDialog
from dpmm.gui.save_watcher import SaveBackupWatcher
from dpmm.gui.setup_dialog import SetupDialog
from dpmm.gui.setup_mod_dialog import SetupModDialog
from dpmm.gui.ui_loader import (
    apply_app_icon,
    center_on_screen,
    load_theme,
    load_ui,
    make_cover_pixmap,
    make_frosted_pixmap,
)
from dpmm.paths import AppPaths

_MOD_ID_CLEAN_RE = re.compile(r"[^A-Za-z0-9._-]+")
_BG_CANDIDATES = ("DP2.webp", "DP2.jpg", "DP2.png")


def _resolve_background_path(paths: AppPaths) -> Path | None:
    for base in (paths.media_dir, paths.resource_root / "media"):
        for name in _BG_CANDIDATES:
            cand = base / name
            if cand.is_file():
                return cand
    return None


class MainWindow(QMainWindow):
    """Primary window hosting My Mods, Browse Mods, Setup, and Save Backup Manager."""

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
        self._first_show_handled = False
        self._catalog_loaded = False
        self._log_dialog: LogDialog | None = None
        self._available_updates: dict[str, tuple[str, ReleaseInfo]] = {}

        bg_path = _resolve_background_path(self.paths)
        self._bg_source = QPixmap(str(bg_path)) if bg_path is not None else QPixmap()
        self._bg_cached_key: tuple[int, int, float] | None = None
        self._bg_sharp = QPixmap()
        self._bg_frosted = QPixmap()

        load_ui("main_window.ui", self.paths, base_widget=self)
        app_inst = QApplication.instance()
        icon = apply_app_icon(app_inst if isinstance(app_inst, QApplication) else None, self.paths)
        if not icon.isNull():
            self.setWindowIcon(icon)
        if app_inst is not None:
            load_theme(app_inst, self.paths)

        self.sidebarWidget = self.findChild(QWidget, "sidebarWidget")
        self.navMyModsBtn = self.findChild(QPushButton, "navMyModsBtn")
        self.navBrowseModsBtn = self.findChild(QPushButton, "navBrowseModsBtn")
        self.openReshadeOptionsBtn = self.findChild(QPushButton, "openReshadeOptionsBtn")
        self.openLogBtn = self.findChild(QPushButton, "openLogBtn")
        self.openSetupBtn = self.findChild(QPushButton, "openSetupBtn")
        self.openSaveManagerBtn = self.findChild(QPushButton, "openSaveManagerBtn")

        self.pageStack = self.findChild(QStackedWidget, "pageStack")
        self.myModsPage = self.findChild(QWidget, "myModsPage")
        self.browseModsPage = self.findChild(QWidget, "browseModsPage")

        self.modsListWidget = self.findChild(QListWidget, "modsListWidget")
        self.importModBtn = self.findChild(QPushButton, "importModBtn")
        self.moveUpBtn = self.findChild(QPushButton, "moveUpBtn")
        self.moveDownBtn = self.findChild(QPushButton, "moveDownBtn")
        self.checkUpdatesBtn = self.findChild(QPushButton, "checkUpdatesBtn")
        self.removeModBtn = self.findChild(QPushButton, "removeModBtn")
        self.restoreVanillaBtn = self.findChild(QPushButton, "restoreVanillaBtn")
        self.launchGameBtn = self.findChild(QPushButton, "launchGameBtn")
        self.conflictBannerLabel = self.findChild(QLabel, "conflictBannerLabel")
        self.overwriteConflictsBtn = self.findChild(QPushButton, "overwriteConflictsBtn")

        self.catalogListWidget = self.findChild(QListWidget, "catalogListWidget")
        self.refreshCatalogBtn = self.findChild(QPushButton, "refreshCatalogBtn")
        self.statusLabel = self.findChild(QLabel, "statusLabel")

        if self.pageStack is not None and self.myModsPage is not None:
            self.pageStack.setCurrentWidget(self.myModsPage)

        self.save_watcher = SaveBackupWatcher(self.paths, self.cfg, parent=self)
        self.save_watcher.backup_created.connect(self._on_auto_save_created)
        self._configure_save_watcher()

        self._connect_signals()
        self._refresh_reshade_options_button()
        self._refresh_mods_list()

    def _configure_save_watcher(self) -> None:
        gdir = Path(self.cfg.game_dir) if game_detect.validate_game_dir(self.cfg.game_dir) else None
        self.save_watcher.configure(gdir, self.cfg.auto_save_backup)

    def _on_auto_save_created(self, info: object) -> None:
        backup_id = getattr(info, "backup_id", "auto_save")
        self._set_status(f"Auto-backed up save: {backup_id}")

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._log_dialog is not None:
            self._log_dialog.stop_monitoring()
            self._log_dialog.close()
        self.save_watcher.stop()
        super().closeEvent(event)

    def paintEvent(self, event: QPaintEvent) -> None:
        if not self._bg_source.isNull() and self.width() > 0 and self.height() > 0:
            dpr = max(1.0, round(float(self.devicePixelRatioF()), 2))
            cache_key = (self.width(), self.height(), dpr)
            if self._bg_cached_key != cache_key or self._bg_sharp.isNull() or self._bg_frosted.isNull():
                self._bg_cached_key = cache_key
                self._bg_sharp = make_cover_pixmap(self._bg_source, self.size(), dpr=dpr)
                self._bg_frosted = make_frosted_pixmap(self._bg_source, self.size(), dpr=dpr)

            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
            if not self._bg_sharp.isNull():
                painter.drawPixmap(0, 0, self._bg_sharp)
            painter.fillRect(self.rect(), QColor(16, 9, 11, 75))

            if not self._bg_frosted.isNull():
                glass_widgets: list[tuple[QWidget | None, float]] = [
                    (self.sidebarWidget, 0.0),
                    (self.modsListWidget, 7.0),
                    (self.catalogListWidget, 7.0),
                ]
                for widget, radius in glass_widgets:
                    if widget is None or not widget.isVisible():
                        continue
                    top_left = widget.mapTo(self, QPoint(0, 0))
                    rect = QRectF(float(top_left.x()), float(top_left.y()), float(widget.width()), float(widget.height()))
                    if rect.width() <= 0 or rect.height() <= 0:
                        continue
                    painter.save()
                    if radius > 0.0:
                        clip_path = QPainterPath()
                        clip_path.addRoundedRect(rect, radius, radius)
                        painter.setClipPath(clip_path)
                    else:
                        painter.setClipRect(rect)
                    painter.drawPixmap(0, 0, self._bg_frosted)
                    painter.restore()
            painter.end()
        super().paintEvent(event)

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if not self._first_show_handled:
            self._first_show_handled = True
            center_on_screen(self)
            if not self.cfg.first_run_completed:
                QTimer.singleShot(0, self._run_first_launch_flow)

    def _run_first_launch_flow(self) -> None:
        if not self.cfg.game_dir.strip():
            detected = game_detect.detect_game_dir()
            if detected is not None:
                self.cfg.game_dir = str(detected)
                save_config(self.paths.config_file, self.cfg)
        self.auto_install_default_zachfix()
        self.open_setup_dialog()

    def _ensure_zachfix_dirs(self) -> None:
        if not game_detect.validate_game_dir(self.cfg.game_dir):
            return
        gdir = Path(self.cfg.game_dir)
        for sub_rel in (Path("ZachFix") / "textures" / "override", Path("ZachFix") / "glyphs"):
            (gdir / sub_rel).mkdir(parents=True, exist_ok=True)

    def auto_install_default_zachfix(self) -> bool:
        """Ensure ZachFix is installed and enabled by default on first launch."""
        existing = next((m for m in self.cfg.mods if m.mod_id.casefold() == "zachfix"), None)
        if existing is not None and (self.paths.mods_dir / existing.mod_id).is_dir():
            self._ensure_zachfix_dirs()
            return False

        self._set_status("Installing ZachFix...")
        client, owns = self._get_gh_client()
        try:
            mod_entry = install_default_zachfix(self.cfg, self.paths, client)
            if game_detect.validate_game_dir(self.cfg.game_dir):
                deploy_mods(self.cfg, self.paths)
                self._ensure_zachfix_dirs()
            self._refresh_mods_list(select_mod_id=mod_entry.mod_id)
            self._set_status("ZachFix installed and enabled.")
            return True
        except (OSError, ValueError, RuntimeError, SecurityError, httpx.HTTPError, httpx.InvalidURL):
            self._set_status("ZachFix auto-install unavailable offline; install anytime from Browse Mods.")
            return False
        finally:
            if owns:
                client.close()

    def _connect_signals(self) -> None:
        if self.navMyModsBtn is not None:
            self.navMyModsBtn.clicked.connect(self._show_my_mods_page)
        if self.navBrowseModsBtn is not None:
            self.navBrowseModsBtn.clicked.connect(self._show_browse_mods_page)
        if self.openReshadeOptionsBtn is not None:
            self.openReshadeOptionsBtn.clicked.connect(self.open_reshade_options_dialog)
        if self.openLogBtn is not None:
            self.openLogBtn.clicked.connect(self.open_log_dialog)
        if self.openSetupBtn is not None:
            self.openSetupBtn.clicked.connect(self.open_setup_dialog)
        if self.openSaveManagerBtn is not None:
            self.openSaveManagerBtn.clicked.connect(self.open_save_manager)

        if self.importModBtn is not None:
            self.importModBtn.clicked.connect(self._on_import_mod)
        if self.moveUpBtn is not None:
            self.moveUpBtn.clicked.connect(self._on_move_up)
        if self.moveDownBtn is not None:
            self.moveDownBtn.clicked.connect(self._on_move_down)
        if self.checkUpdatesBtn is not None:
            self.checkUpdatesBtn.clicked.connect(self._on_check_updates)
        if self.removeModBtn is not None:
            self.removeModBtn.clicked.connect(self._on_remove_selected_mod)
        if self.modsListWidget is not None:
            self.modsListWidget.currentRowChanged.connect(lambda _row: self._update_mod_action_buttons())
        if self.restoreVanillaBtn is not None:
            self.restoreVanillaBtn.clicked.connect(self._on_restore_vanilla)
        if self.launchGameBtn is not None:
            self.launchGameBtn.clicked.connect(self._on_launch_game)
        if self.overwriteConflictsBtn is not None:
            self.overwriteConflictsBtn.clicked.connect(self._on_overwrite_conflicts)
        if self.refreshCatalogBtn is not None:
            self.refreshCatalogBtn.clicked.connect(
                lambda _=False: self._refresh_catalog(force_refresh=True)
            )

    def _set_status(self, message: str) -> None:
        if self.statusLabel is not None:
            self.statusLabel.setText(message)

    def _get_gh_client(self) -> tuple[github_client.GitHubClient, bool]:
        if self._gh is not None:
            return self._gh, False
        return github_client.GitHubClient(self.paths.cache_dir), True

    def _show_my_mods_page(self) -> None:
        if self.pageStack is not None and self.myModsPage is not None:
            self.pageStack.setCurrentWidget(self.myModsPage)

    def _show_browse_mods_page(self) -> None:
        if self.pageStack is not None and self.browseModsPage is not None:
            self.pageStack.setCurrentWidget(self.browseModsPage)
        if not self._catalog_loaded:
            self._refresh_catalog()

    def open_setup_dialog(self) -> None:
        prev_dir = self.cfg.game_dir
        dlg = SetupDialog(self.paths, self.cfg, gh=self._gh, parent=self)
        dlg.exec()
        self.cfg.first_run_completed = True
        save_config(self.paths.config_file, self.cfg)
        if game_detect.validate_game_dir(self.cfg.game_dir):
            if any(m.enabled for m in self.cfg.mods) and (
                self.cfg.game_dir != prev_dir
                or any(m.mod_id.casefold() == "zachfix" and m.enabled for m in self.cfg.mods)
            ):
                try:
                    deploy_mods(self.cfg, self.paths)
                except (OSError, ValueError) as exc:
                    QMessageBox.warning(self, "Deploy Failed", str(exc))
            if any(m.mod_id.casefold() == "zachfix" and m.enabled for m in self.cfg.mods):
                self._ensure_zachfix_dirs()
        self._configure_save_watcher()
        if self._log_dialog is not None:
            new_gdir = Path(self.cfg.game_dir) if game_detect.validate_game_dir(self.cfg.game_dir) else None
            self._log_dialog.set_game_dir(new_gdir)
        self._refresh_reshade_options_button()
        self._refresh_mods_list()

    def _refresh_reshade_options_button(self) -> None:
        if self.openReshadeOptionsBtn is None:
            return
        gdir_valid = game_detect.validate_game_dir(self.cfg.game_dir)
        installed = bool(
            gdir_valid
            and is_reshade_installed(
                Path(self.cfg.game_dir),
                self.cfg.graphics_api,
                self.cfg.reshade_enabled,
            )
        )
        self.openReshadeOptionsBtn.setEnabled(installed)

    def open_reshade_options_dialog(self) -> None:
        dlg = ReShadeOptionsDialog(self.paths, self.cfg, gh=self._gh, parent=self)
        dlg.exec()

    def open_log_dialog(self, *, enable_dbwin: bool = True) -> LogDialog:
        if self._log_dialog is None:
            self._log_dialog = LogDialog(
                self.paths,
                self.cfg,
                enable_dbwin=enable_dbwin,
                parent=self,
            )
        else:
            gdir = Path(self.cfg.game_dir) if game_detect.validate_game_dir(self.cfg.game_dir) else None
            self._log_dialog.set_game_dir(gdir)
        self._log_dialog.show()
        self._log_dialog.raise_()
        self._log_dialog.activateWindow()
        self._log_dialog.poll_now()
        return self._log_dialog

    def open_save_manager(self) -> None:
        gdir = Path(self.cfg.game_dir) if self.cfg.game_dir.strip() else None
        dlg = SaveManagerDialog(
            self.paths,
            self.cfg,
            game_dir=gdir,
            watcher=self.save_watcher,
            parent=self,
        )
        dlg.exec()

    def _mod_has_ini(self, mod: ModEntry) -> bool:
        staging = self.paths.mods_dir / mod.mod_id
        if staging.is_dir():
            return any(p.is_file() and p.suffix.lower() == ".ini" for p in staging.rglob("*"))
        return any(f.lower().endswith(".ini") for f in mod.files)

    def _refresh_conflicts(self) -> None:
        conflicts = detect_conflicts(self.cfg.mods, self.paths)
        has_conflicts = bool(conflicts)
        if self.conflictBannerLabel is not None:
            if has_conflicts:
                summary = "; ".join(f"{rel} ({', '.join(owners)})" for rel, owners in conflicts.items())
                self.conflictBannerLabel.setText(f"File conflicts: {summary}")
                self.conflictBannerLabel.setVisible(True)
            else:
                self.conflictBannerLabel.setText("")
                self.conflictBannerLabel.setVisible(False)
        if self.overwriteConflictsBtn is not None:
            self.overwriteConflictsBtn.setVisible(has_conflicts)

    def _on_overwrite_conflicts(self) -> None:
        conflicts = detect_conflicts(self.cfg.mods, self.paths)
        if not conflicts:
            self._refresh_conflicts()
            return

        name_by_id = {m.mod_id: m.name for m in self.cfg.mods}
        preview_lines: list[str] = []
        items = list(conflicts.items())
        for rel, owners in items[:8]:
            winner_name = name_by_id.get(owners[-1], owners[-1])
            loser_names = ", ".join(name_by_id.get(oid, oid) for oid in owners[:-1])
            preview_lines.append(f"- {rel}: keep '{winner_name}', remove from {loser_names}")
        if len(items) > 8:
            preview_lines.append(f"... and {len(items) - 8} more conflicting file(s).")

        reply = QMessageBox.question(
            self,
            "Overwrite Conflicting Files",
            "Are you sure you want to overwrite the conflicting files?\n\n"
            "For each conflict, the highest-priority enabled mod (lowest in the list) will keep its copy, "
            "and duplicate copies will be permanently deleted from the lower-priority mod(s):\n\n"
            + "\n".join(preview_lines),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        try:
            report = resolve_conflicts_overwrite(self.cfg, self.paths)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "Overwrite Failed", str(exc))
            return

        self._refresh_mods_list()
        self._set_status(
            f"Overwrote {len(report.overwritten_files)} conflicting file(s) "
            f"(removed {len(report.removed_from_mods)} duplicate(s))."
        )

    def _refresh_mods_list(self, select_mod_id: str | None = None) -> None:
        if self.modsListWidget is None:
            self._refresh_conflicts()
            return

        if select_mod_id is None:
            cur_item = self.modsListWidget.currentItem()
            if cur_item is not None:
                select_mod_id = cur_item.data(Qt.ItemDataRole.UserRole)

        self.cfg.mods.sort(key=lambda m: m.order)
        self.modsListWidget.clear()

        selected_row = -1
        for idx, mod in enumerate(self.cfg.mods):
            item = QListWidgetItem(self.modsListWidget)
            item.setData(Qt.ItemDataRole.UserRole, mod.mod_id)

            row_widget = QWidget(self.modsListWidget)
            row_widget.setStyleSheet("background: transparent;")
            layout = QHBoxLayout(row_widget)
            layout.setContentsMargins(8, 6, 8, 6)

            checkbox = QCheckBox(row_widget)
            checkbox.setObjectName(f"modEnableCheck_{mod.mod_id}")
            checkbox.blockSignals(True)
            checkbox.setChecked(mod.enabled)
            checkbox.blockSignals(False)
            checkbox.toggled.connect(
                lambda checked, mid=mod.mod_id: self._on_mod_toggled(mid, checked)
            )

            title = mod.name if not mod.version else f"{mod.name} ({mod.version})"
            label = QLabel(title, row_widget)
            label.setObjectName(f"modNameLabel_{mod.mod_id}")

            settings_btn = QPushButton("Settings", row_widget)
            settings_btn.setObjectName(f"modSettingsBtn_{mod.mod_id}")
            settings_btn.setMinimumHeight(30)
            has_ini = self._mod_has_ini(mod)
            settings_btn.setEnabled(has_ini)
            settings_btn.clicked.connect(lambda _=False, m=mod: self._open_ini_settings(m))

            layout.addWidget(checkbox)
            layout.addWidget(label, 1)
            if mod.mod_id in self._available_updates:
                _, latest_rel = self._available_updates[mod.mod_id]
                update_btn = QPushButton("Update", row_widget)
                update_btn.setObjectName(f"modUpdateBtn_{mod.mod_id}")
                update_btn.setProperty("updateAvailable", True)
                update_btn.setToolTip(f"Update from {mod.version or 'current'} to {latest_rel.tag_name}")
                update_btn.setMinimumHeight(30)
                update_btn.clicked.connect(lambda _=False, mid=mod.mod_id: self._on_update_mod(mid))
                layout.addWidget(update_btn)
            layout.addWidget(settings_btn)

            row_widget.ensurePolished()
            layout.activate()
            hint = row_widget.sizeHint()
            item.setSizeHint(QSize(hint.width(), max(hint.height() + 10, 48)))
            self.modsListWidget.setItemWidget(item, row_widget)
            if mod.mod_id == select_mod_id:
                selected_row = idx

        if selected_row >= 0:
            self.modsListWidget.setCurrentRow(selected_row)

        self._update_mod_action_buttons()
        self._refresh_conflicts()

    def _update_mod_action_buttons(self) -> None:
        if self.removeModBtn is None:
            return
        row = self.modsListWidget.currentRow() if self.modsListWidget is not None else -1
        self.removeModBtn.setEnabled(0 <= row < len(self.cfg.mods))

    def _on_mod_toggled(self, mod_id: str, enabled: bool) -> None:
        target = next((m for m in self.cfg.mods if m.mod_id == mod_id), None)
        if target is None:
            return
        target.enabled = enabled
        save_config(self.paths.config_file, self.cfg)
        if game_detect.validate_game_dir(self.cfg.game_dir):
            try:
                deploy_mods(self.cfg, self.paths)
            except (OSError, ValueError) as exc:
                QMessageBox.warning(self, "Deploy Failed", str(exc))
                self._refresh_conflicts()
                return
        self._refresh_conflicts()
        self._set_status(f"{target.name} {'enabled' if enabled else 'disabled'}.")

    def _open_ini_settings(self, mod: ModEntry) -> None:
        if not self._mod_has_ini(mod):
            QMessageBox.information(
                self,
                "No INI Settings",
                f"'{mod.name}' does not contain any editable .ini files.",
            )
            return
        dlg = IniSettingsDialog(mod, self.paths, self.cfg, parent=self)
        dlg.exec()

    def _make_unique_mod_id(self, archive_path: Path) -> str:
        return make_unique_mod_id(archive_path.name, self.cfg.mods)

    def _on_import_mod(self) -> None:
        dlg = SetupModDialog(self.paths, self.cfg, gh=self._gh, parent=self)
        if dlg.exec() != SetupModDialog.DialogCode.Accepted or dlg.installed_mod_entry is None:
            return

        entry = dlg.installed_mod_entry
        self._available_updates.pop(entry.mod_id, None)
        deploy_failed = False
        if game_detect.validate_game_dir(self.cfg.game_dir):
            try:
                deploy_mods(self.cfg, self.paths)
                if entry.mod_id.casefold() == "zachfix":
                    self._ensure_zachfix_dirs()
            except (OSError, ValueError) as exc:
                deploy_failed = True
                QMessageBox.warning(self, "Deploy Failed", str(exc))

        self._refresh_mods_list(select_mod_id=entry.mod_id)
        if not deploy_failed:
            ver = f" ({entry.version})" if entry.version else ""
            self._set_status(f"Installed mod '{entry.name}{ver}'.")

    def _on_check_updates(self) -> None:
        client, owns = self._get_gh_client()
        try:
            updates, errors = check_mod_updates(self.cfg, self.paths, client)
        finally:
            if owns:
                client.close()

        self._available_updates = updates
        self._refresh_mods_list()

        if updates:
            summary_lines = [
                f"- {next((m.name for m in self.cfg.mods if m.mod_id == mid), mid)}: "
                f"{next((m.version or 'unknown' for m in self.cfg.mods if m.mod_id == mid), 'unknown')} -> {rel.tag_name}"
                for mid, (_, rel) in updates.items()
            ]
            if errors:
                summary_lines.append("")
                summary_lines.extend(errors)
            self._set_status(f"Found {len(updates)} mod update(s).")
            QMessageBox.information(
                self,
                "Mod Updates Available",
                f"Updates available ({len(updates)}):\n\n" + "\n".join(summary_lines),
            )
        elif errors:
            self._set_status("Update check failed for some mods.")
            QMessageBox.warning(self, "Update Check Failed", "\n".join(errors))
        else:
            has_gh_mods = any(
                m.source.casefold().startswith(("github:", "catalog:")) or m.mod_id.casefold() == "zachfix"
                for m in self.cfg.mods
            )
            msg = (
                "All GitHub mods are up to date."
                if has_gh_mods
                else "No GitHub-sourced mods are installed to check."
            )
            self._set_status(msg)
            QMessageBox.information(self, "Check Updates", msg)

    def _on_update_mod(self, mod_id: str) -> None:
        update_info = self._available_updates.get(mod_id)
        if update_info is None:
            return
        repo, rel = update_info
        client, owns = self._get_gh_client()
        try:
            updated = update_installed_mod(mod_id, repo, rel, self.cfg, self.paths, client)
        except (OSError, ValueError, RuntimeError, SecurityError, httpx.HTTPError, httpx.InvalidURL) as exc:
            QMessageBox.warning(self, "Update Failed", str(exc))
            return
        finally:
            if owns:
                client.close()

        self._available_updates.pop(mod_id, None)
        self._refresh_mods_list(select_mod_id=mod_id)
        self._set_status(f"Updated '{updated.name}' to {rel.tag_name}.")

    def _move_selected_mod(self, delta: int) -> None:
        if self.modsListWidget is None:
            return
        row = self.modsListWidget.currentRow()
        if row < 0 or row >= len(self.cfg.mods):
            return
        new_row = row + delta
        if new_row < 0 or new_row >= len(self.cfg.mods):
            return

        self.cfg.mods[row], self.cfg.mods[new_row] = self.cfg.mods[new_row], self.cfg.mods[row]
        for idx, mod in enumerate(self.cfg.mods):
            mod.order = idx
        moved_id = self.cfg.mods[new_row].mod_id

        save_config(self.paths.config_file, self.cfg)
        if game_detect.validate_game_dir(self.cfg.game_dir):
            try:
                deploy_mods(self.cfg, self.paths)
            except (OSError, ValueError) as exc:
                QMessageBox.warning(self, "Deploy Failed", str(exc))
        self._refresh_mods_list(select_mod_id=moved_id)

    def _on_move_up(self) -> None:
        self._move_selected_mod(-1)

    def _on_move_down(self) -> None:
        self._move_selected_mod(1)

    def _on_remove_selected_mod(self) -> None:
        if self.modsListWidget is None:
            return
        row = self.modsListWidget.currentRow()
        if row < 0 or row >= len(self.cfg.mods):
            QMessageBox.information(self, "Remove Mod", "Please select a mod to remove.")
            return
        self._remove_mod_by_id(self.cfg.mods[row].mod_id)

    def _remove_mod_by_id(self, mod_id: str) -> None:
        idx = next((i for i, m in enumerate(self.cfg.mods) if m.mod_id == mod_id), None)
        if idx is None:
            return
        target = self.cfg.mods[idx]
        reply = QMessageBox.question(
            self,
            "Remove Mod",
            f"Remove '{target.name}' completely?\n\n"
            "This will remove its files from the game folder (restoring any vanilla backups) "
            "and delete its staged files from the Mod Manager.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        remaining = [m for m in self.cfg.mods if m.mod_id != mod_id]
        next_select = remaining[min(idx, len(remaining) - 1)].mod_id if remaining else None

        try:
            uninstall_mod(mod_id, self.cfg, self.paths)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "Remove Failed", str(exc))
            return

        self._available_updates.pop(mod_id, None)
        self._refresh_mods_list(select_mod_id=next_select)
        self._set_status(f"Removed '{target.name}'.")

    def _on_restore_vanilla(self) -> None:
        if not game_detect.validate_game_dir(self.cfg.game_dir):
            QMessageBox.warning(
                self,
                "Invalid Game Folder",
                "Please configure a valid Deadly Premonition folder in Setup first.",
            )
            return

        reply = QMessageBox.question(
            self,
            "Restore Vanilla",
            "Disable all mods and restore backed-up vanilla files?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        try:
            restore_vanilla(self.cfg, self.paths)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "Restore Failed", str(exc))
            return
        self._refresh_mods_list()
        self._set_status("Restored vanilla game files.")

    def _on_launch_game(self) -> None:
        if not game_detect.validate_game_dir(self.cfg.game_dir):
            QMessageBox.warning(
                self,
                "Invalid Game Folder",
                "Cannot launch game: Deadly Premonition folder (DP.exe) is not valid.",
            )
            return

        try:
            launch_game(
                Path(self.cfg.game_dir),
                api=self.cfg.graphics_api,
                reshade_enabled=self.cfg.reshade_enabled,
            )
            if self._log_dialog is not None:
                self._log_dialog.append_manager_event(
                    f"Launched DP.exe (API={self.cfg.graphics_api}, ReShade={self.cfg.reshade_enabled}).",
                    source="Manager",
                    severity="INFO",
                )
            self._set_status("Launched DP.exe.")
        except (FileNotFoundError, OSError) as exc:
            QMessageBox.warning(self, "Launch Failed", str(exc))

    def _refresh_catalog(self, force_refresh: bool = False) -> None:
        if self.catalogListWidget is None:
            return
        client, owns = self._get_gh_client()
        try:
            entries = client.fetch_catalog(
                DEFAULT_CATALOG_URL,
                fallback_path=self.paths.assets_dir / "catalog.json",
                force_refresh=force_refresh,
            )
        except (OSError, ValueError, httpx.HTTPError, httpx.InvalidURL) as exc:
            QMessageBox.warning(self, "Catalog Error", str(exc))
            return
        finally:
            if owns:
                client.close()

        self._catalog_loaded = True
        self.catalogListWidget.clear()
        for entry in entries:
            item = QListWidgetItem(self.catalogListWidget)
            item.setData(Qt.ItemDataRole.UserRole, entry.id)

            row_widget = QWidget(self.catalogListWidget)
            row_widget.setStyleSheet("background: transparent;")
            layout = QHBoxLayout(row_widget)
            layout.setContentsMargins(8, 6, 8, 6)

            ver = f" v{entry.version}" if entry.version else ""
            desc = f" — {entry.description}" if entry.description else ""
            info_label = QLabel(f"{entry.name}{ver}{desc}", row_widget)
            info_label.setWordWrap(True)

            install_btn = QPushButton("Install", row_widget)
            install_btn.setObjectName(f"installCatalogBtn_{entry.id}")
            install_btn.setMinimumHeight(30)
            install_btn.clicked.connect(
                lambda _=False, e=entry: self._install_catalog_entry(e)
            )

            layout.addWidget(info_label, 1)
            layout.addWidget(install_btn)

            row_widget.ensurePolished()
            layout.activate()
            hint = row_widget.sizeHint()
            item.setSizeHint(QSize(hint.width(), max(hint.height() + 10, 48)))
            self.catalogListWidget.setItemWidget(item, row_widget)
        if force_refresh:
            self._set_status(f"Refreshed catalog ({len(entries)} mod(s)).")

    def _install_catalog_entry(self, entry: CatalogEntry) -> None:
        client, owns = self._get_gh_client()
        try:
            if entry.id.casefold() == "zachfix":
                mod_entry = install_default_zachfix(self.cfg, self.paths, client)
            else:
                if entry.download_url:
                    dl_url = entry.download_url
                    raw_filename = PurePosixPath(urlparse(dl_url).path).name or f"{entry.id}.zip"
                    version = entry.version
                    source_tag = f"catalog:{entry.id}"
                else:
                    repo, _ = github_client.parse_github_repo_input(entry.repo)
                    rel = client.get_latest_release(repo)
                    supported = [
                        a
                        for a in rel.assets
                        if a.name.lower().endswith((".zip", ".7z", ".tar.gz", ".tgz"))
                    ]
                    if not supported:
                        raise RuntimeError(f"No supported archive asset found for {entry.name}")
                    asset = supported[0]
                    dl_url = asset.browser_download_url
                    raw_filename = asset.name
                    version = rel.tag_name
                    source_tag = f"github:{repo}"

                filename = safe_asset_filename(raw_filename)
                downloads_dir = self.paths.cache_dir / "catalog_downloads"
                dest = downloads_dir / filename
                if dest.resolve().parent != downloads_dir.resolve():
                    raise SecurityError(f"Unsafe catalog download path: {filename!r}")
                client.download_asset(dl_url, dest)
                res = import_archive(dest, entry.id, self.paths, mod_name=entry.name)
                existing = next((m for m in self.cfg.mods if m.mod_id == res.mod_id), None)
                if existing is not None:
                    existing.name = res.name
                    existing.enabled = True
                    existing.version = version
                    existing.source = source_tag
                    existing.files = list(res.files)
                    mod_entry = existing
                else:
                    next_order = (
                        (max((m.order for m in self.cfg.mods), default=-1) + 1)
                        if self.cfg.mods
                        else 0
                    )
                    mod_entry = ModEntry(
                        mod_id=res.mod_id,
                        name=res.name,
                        enabled=True,
                        order=next_order,
                        version=version,
                        source=source_tag,
                        files=list(res.files),
                    )
                    self.cfg.mods.append(mod_entry)
                save_config(self.paths.config_file, self.cfg)

            if game_detect.validate_game_dir(self.cfg.game_dir):
                deploy_mods(self.cfg, self.paths)
            self._refresh_mods_list(select_mod_id=mod_entry.mod_id)
            self._set_status(f"Installed '{mod_entry.name}'.")
            QMessageBox.information(
                self,
                "Installed",
                f"'{mod_entry.name}' has been installed.",
            )
        except (OSError, ValueError, RuntimeError, SecurityError, httpx.HTTPError, httpx.InvalidURL) as exc:
            QMessageBox.warning(self, "Install Failed", str(exc))
        finally:
            if owns:
                client.close()
