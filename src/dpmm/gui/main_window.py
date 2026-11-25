"""Main Window controller with My Mods, Browse Mods, Sidebar navigation, and live theme reload."""

from __future__ import annotations

import re
from pathlib import Path, PurePosixPath
from urllib.parse import urlparse

import httpx
from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QShowEvent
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
from dpmm.core.deployer import deploy_mods, detect_conflicts, restore_vanilla
from dpmm.core.github_client import DEFAULT_CATALOG_URL, CatalogEntry
from dpmm.core.graphics_stack import install_default_zachfix, launch_game, safe_asset_filename
from dpmm.gui.ini_dialog import IniSettingsDialog
from dpmm.gui.save_dialog import SaveManagerDialog
from dpmm.gui.setup_dialog import SetupDialog
from dpmm.gui.ui_loader import load_theme, load_ui, reload_theme
from dpmm.paths import AppPaths

_MOD_ID_CLEAN_RE = re.compile(r"[^A-Za-z0-9._-]+")


class MainWindow(QMainWindow):
    """Primary window hosting My Mods, Browse Mods, Setup, Save Backup Manager, and theme controls."""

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

        load_ui("main_window.ui", self.paths, base_widget=self)
        if QApplication.instance() is not None:
            load_theme(QApplication.instance(), self.paths)

        self.sidebarWidget = self.findChild(QWidget, "sidebarWidget")
        self.navMyModsBtn = self.findChild(QPushButton, "navMyModsBtn")
        self.navBrowseModsBtn = self.findChild(QPushButton, "navBrowseModsBtn")
        self.openSetupBtn = self.findChild(QPushButton, "openSetupBtn")
        self.openSaveManagerBtn = self.findChild(QPushButton, "openSaveManagerBtn")
        self.reloadThemeBtn = self.findChild(QPushButton, "reloadThemeBtn")

        self.pageStack = self.findChild(QStackedWidget, "pageStack")
        self.myModsPage = self.findChild(QWidget, "myModsPage")
        self.browseModsPage = self.findChild(QWidget, "browseModsPage")

        self.modsListWidget = self.findChild(QListWidget, "modsListWidget")
        self.importModBtn = self.findChild(QPushButton, "importModBtn")
        self.moveUpBtn = self.findChild(QPushButton, "moveUpBtn")
        self.moveDownBtn = self.findChild(QPushButton, "moveDownBtn")
        self.restoreVanillaBtn = self.findChild(QPushButton, "restoreVanillaBtn")
        self.launchGameBtn = self.findChild(QPushButton, "launchGameBtn")
        self.conflictBannerLabel = self.findChild(QLabel, "conflictBannerLabel")

        self.catalogListWidget = self.findChild(QListWidget, "catalogListWidget")
        self.refreshCatalogBtn = self.findChild(QPushButton, "refreshCatalogBtn")
        self.statusLabel = self.findChild(QLabel, "statusLabel")

        if self.pageStack is not None and self.myModsPage is not None:
            self.pageStack.setCurrentWidget(self.myModsPage)

        self._connect_signals()
        self._refresh_mods_list()

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if not self._first_show_handled:
            self._first_show_handled = True
            if not self.cfg.first_run_completed:
                QTimer.singleShot(0, self.open_setup_dialog)

    def _connect_signals(self) -> None:
        if self.navMyModsBtn is not None:
            self.navMyModsBtn.clicked.connect(self._show_my_mods_page)
        if self.navBrowseModsBtn is not None:
            self.navBrowseModsBtn.clicked.connect(self._show_browse_mods_page)
        if self.openSetupBtn is not None:
            self.openSetupBtn.clicked.connect(self.open_setup_dialog)
        if self.openSaveManagerBtn is not None:
            self.openSaveManagerBtn.clicked.connect(self.open_save_manager)
        if self.reloadThemeBtn is not None:
            self.reloadThemeBtn.clicked.connect(self._on_reload_theme)

        if self.importModBtn is not None:
            self.importModBtn.clicked.connect(self._on_import_mod)
        if self.moveUpBtn is not None:
            self.moveUpBtn.clicked.connect(self._on_move_up)
        if self.moveDownBtn is not None:
            self.moveDownBtn.clicked.connect(self._on_move_down)
        if self.restoreVanillaBtn is not None:
            self.restoreVanillaBtn.clicked.connect(self._on_restore_vanilla)
        if self.launchGameBtn is not None:
            self.launchGameBtn.clicked.connect(self._on_launch_game)
        if self.refreshCatalogBtn is not None:
            self.refreshCatalogBtn.clicked.connect(self._refresh_catalog)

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
        if (
            self.cfg.game_dir != prev_dir
            and game_detect.validate_game_dir(self.cfg.game_dir)
            and any(m.enabled for m in self.cfg.mods)
        ):
            try:
                deploy_mods(self.cfg, self.paths)
            except (OSError, ValueError) as exc:
                QMessageBox.warning(self, "Deploy Failed", str(exc))
        self._refresh_mods_list()

    def open_save_manager(self) -> None:
        gdir = Path(self.cfg.game_dir) if self.cfg.game_dir.strip() else None
        dlg = SaveManagerDialog(self.paths, self.cfg, game_dir=gdir, parent=self)
        dlg.exec()

    def _on_reload_theme(self) -> None:
        reload_theme(QApplication.instance(), self.paths)
        self._set_status("Theme reloaded.")

    def _mod_has_ini(self, mod: ModEntry) -> bool:
        staging = self.paths.mods_dir / mod.mod_id
        if staging.is_dir():
            return any(p.is_file() and p.suffix.lower() == ".ini" for p in staging.rglob("*"))
        return any(f.lower().endswith(".ini") for f in mod.files)

    def _refresh_conflicts(self) -> None:
        conflicts = detect_conflicts(self.cfg.mods, self.paths)
        if self.conflictBannerLabel is None:
            return
        if conflicts:
            summary = "; ".join(f"{rel} ({', '.join(owners)})" for rel, owners in conflicts.items())
            self.conflictBannerLabel.setText(f"File conflicts: {summary}")
            self.conflictBannerLabel.setVisible(True)
        else:
            self.conflictBannerLabel.setText("")
            self.conflictBannerLabel.setVisible(False)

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
            layout = QHBoxLayout(row_widget)
            layout.setContentsMargins(6, 4, 6, 4)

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
            has_ini = self._mod_has_ini(mod)
            settings_btn.setEnabled(has_ini)
            settings_btn.clicked.connect(lambda _=False, m=mod: self._open_ini_settings(m))

            layout.addWidget(checkbox)
            layout.addWidget(label, 1)
            layout.addWidget(settings_btn)

            item.setSizeHint(row_widget.sizeHint())
            self.modsListWidget.setItemWidget(item, row_widget)
            if mod.mod_id == select_mod_id:
                selected_row = idx

        if selected_row >= 0:
            self.modsListWidget.setCurrentRow(selected_row)

        self._refresh_conflicts()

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
        stem = archive_path.name[:-7] if archive_path.name.lower().endswith(".tar.gz") else archive_path.stem
        base = _MOD_ID_CLEAN_RE.sub("_", stem).strip("._-") or "mod"
        existing_ids = {m.mod_id.casefold() for m in self.cfg.mods}
        candidate = base
        counter = 2
        while candidate.casefold() in existing_ids:
            candidate = f"{base}_{counter}"
            counter += 1
        return candidate

    def _on_import_mod(self) -> None:
        selected, _ = QFileDialog.getOpenFileName(
            self,
            "Import Mod Archive",
            str(self.paths.mods_source_dir),
            "Mod Archives (*.zip *.7z *.tar.gz *.tgz *.rar);;All Files (*)",
        )
        if not selected:
            return

        archive_path = Path(selected)
        mod_id = self._make_unique_mod_id(archive_path)
        try:
            res = import_archive(archive_path, mod_id, self.paths)
        except (SecurityError, ValueError, FileNotFoundError, RuntimeError, OSError) as exc:
            QMessageBox.warning(self, "Import Failed", str(exc))
            return

        next_order = (max((m.order for m in self.cfg.mods), default=-1) + 1) if self.cfg.mods else 0
        self.cfg.mods.append(
            ModEntry(
                mod_id=res.mod_id,
                name=res.name,
                enabled=True,
                order=next_order,
                source=f"archive:{archive_path.name}",
                files=list(res.files),
            )
        )
        save_config(self.paths.config_file, self.cfg)
        deploy_failed = False
        if game_detect.validate_game_dir(self.cfg.game_dir):
            try:
                deploy_mods(self.cfg, self.paths)
            except (OSError, ValueError) as exc:
                deploy_failed = True
                QMessageBox.warning(self, "Deploy Failed", str(exc))
        self._refresh_mods_list(select_mod_id=res.mod_id)
        if not deploy_failed:
            self._set_status(f"Imported mod '{res.name}'.")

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
            self._set_status("Launched DP.exe.")
        except (FileNotFoundError, OSError) as exc:
            QMessageBox.warning(self, "Launch Failed", str(exc))

    def _refresh_catalog(self) -> None:
        if self.catalogListWidget is None:
            return
        client, owns = self._get_gh_client()
        try:
            entries = client.fetch_catalog(
                DEFAULT_CATALOG_URL,
                fallback_path=self.paths.assets_dir / "catalog.json",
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
            layout = QHBoxLayout(row_widget)
            layout.setContentsMargins(6, 4, 6, 4)

            ver = f" v{entry.version}" if entry.version else ""
            desc = f" — {entry.description}" if entry.description else ""
            info_label = QLabel(f"{entry.name}{ver}{desc}", row_widget)
            info_label.setWordWrap(True)

            install_btn = QPushButton("Install", row_widget)
            install_btn.setObjectName(f"installCatalogBtn_{entry.id}")
            install_btn.clicked.connect(
                lambda _=False, e=entry: self._install_catalog_entry(e)
            )

            layout.addWidget(info_label, 1)
            layout.addWidget(install_btn)

            item.setSizeHint(row_widget.sizeHint())
            self.catalogListWidget.setItemWidget(item, row_widget)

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
                else:
                    rel = client.get_latest_release(entry.repo)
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
                    existing.source = f"catalog:{entry.id}"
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
                        source=f"catalog:{entry.id}",
                        files=list(res.files),
                    )
                    self.cfg.mods.append(mod_entry)
                save_config(self.paths.config_file, self.cfg)

            if game_detect.validate_game_dir(self.cfg.game_dir):
                deploy_mods(self.cfg, self.paths)
            self._refresh_mods_list(select_mod_id=mod_entry.mod_id)
            self._set_status(f"Installed '{mod_entry.name}'.")
        except (OSError, ValueError, RuntimeError, SecurityError, httpx.HTTPError, httpx.InvalidURL) as exc:
            QMessageBox.warning(self, "Install Failed", str(exc))
        finally:
            if owns:
                client.close()
