"""Save Backup Manager Dialog controller for savedata/dp.sav backups and atomic restores."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QShowEvent
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QWidget,
)

from dpmm.config import ManagerConfig, load_config, save_config
from dpmm.core.save_manager import (
    create_backup,
    delete_backup,
    list_backups,
    restore_backup,
)
from dpmm.gui.save_watcher import SaveBackupWatcher
from dpmm.gui.ui_loader import center_on_screen, load_ui
from dpmm.paths import AppPaths


class SaveManagerDialog(QDialog):
    """Manage save backups for savedata/dp.sav with automatic pre-restore safety backups."""

    def __init__(
        self,
        paths: AppPaths,
        cfg: ManagerConfig | None = None,
        game_dir: Path | None = None,
        watcher: SaveBackupWatcher | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.paths = paths
        self.paths.ensure_dirs()
        self.cfg = cfg if cfg is not None else load_config(self.paths.config_file)
        self._watcher = watcher
        self._centered_once = False
        if game_dir is not None:
            self._game_dir = Path(game_dir)
        elif self.cfg.game_dir.strip():
            self._game_dir = Path(self.cfg.game_dir)
        else:
            self._game_dir = Path()

        load_ui("save_manager_dialog.ui", self.paths, base_widget=self)

        self.saveStatusLabel = self.findChild(QLabel, "saveStatusLabel")
        self.autoBackupCheck = self.findChild(QCheckBox, "autoBackupCheck")
        self.backupsTable = self.findChild(QTableWidget, "backupsTable")
        self.backupLabelEdit = self.findChild(QLineEdit, "backupLabelEdit")
        self.createBackupBtn = self.findChild(QPushButton, "createBackupBtn")
        self.restoreBackupBtn = self.findChild(QPushButton, "restoreBackupBtn")
        self.deleteBackupBtn = self.findChild(QPushButton, "deleteBackupBtn")
        self.closeBtn = self.findChild(QPushButton, "closeBtn")

        if self.autoBackupCheck is not None:
            self.autoBackupCheck.setChecked(self.cfg.auto_save_backup)

        self._setup_table()
        self._connect_signals()
        self._refresh()

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if not self._centered_once:
            self._centered_once = True
            center_on_screen(self)

    def _setup_table(self) -> None:
        if self.backupsTable is None:
            return
        self.backupsTable.setColumnCount(5)
        self.backupsTable.setHorizontalHeaderLabels(
            ["Backup ID", "Label", "Created", "Size", "Type"]
        )
        header = self.backupsTable.horizontalHeader()
        if header is not None:
            header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
            header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
            header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
            header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
            header.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)

    def _connect_signals(self) -> None:
        if self.autoBackupCheck is not None:
            self.autoBackupCheck.toggled.connect(self._on_auto_backup_toggled)
        if self.createBackupBtn is not None:
            self.createBackupBtn.clicked.connect(self._on_create_backup)
        if self.restoreBackupBtn is not None:
            self.restoreBackupBtn.clicked.connect(self._on_restore_backup)
        if self.deleteBackupBtn is not None:
            self.deleteBackupBtn.clicked.connect(self._on_delete_backup)
        if self.closeBtn is not None:
            self.closeBtn.clicked.connect(self.accept)
        if self._watcher is not None:
            self._watcher.backup_created.connect(self._on_watcher_backup_created)

    def _on_watcher_backup_created(self, _info: object) -> None:
        self._refresh()

    def _on_auto_backup_toggled(self, checked: bool) -> None:
        self.cfg.auto_save_backup = checked
        save_config(self.paths.config_file, self.cfg)
        if self._watcher is not None:
            gdir = self._game_dir if str(self._game_dir) not in ("", ".") else None
            self._watcher.configure(gdir, checked)

    def done(self, result: int) -> None:
        if self._watcher is not None:
            try:
                self._watcher.backup_created.disconnect(self._on_watcher_backup_created)
            except (RuntimeError, TypeError):
                pass
        super().done(result)

    def _refresh(self) -> None:
        if self.saveStatusLabel is not None:
            if not str(self._game_dir) or str(self._game_dir) == ".":
                self.saveStatusLabel.setText("Game directory not configured.")
            else:
                sav_path = self._game_dir / "savedata" / "dp.sav"
                if sav_path.is_file():
                    self.saveStatusLabel.setText(
                        f"Save file detected: {sav_path} ({sav_path.stat().st_size} bytes)"
                    )
                else:
                    self.saveStatusLabel.setText(f"Save file not found: {sav_path}")

        if self.backupsTable is None:
            return

        backups = list_backups(self.paths)
        self.backupsTable.setRowCount(len(backups))
        for row_idx, info in enumerate(backups):
            id_item = QTableWidgetItem(info.backup_id)
            id_item.setData(Qt.ItemDataRole.UserRole, info.backup_id)
            id_item.setFlags(id_item.flags() & ~Qt.ItemFlag.ItemIsEditable)

            label_item = QTableWidgetItem(info.label)
            label_item.setFlags(label_item.flags() & ~Qt.ItemFlag.ItemIsEditable)

            created_item = QTableWidgetItem(info.created_at)
            created_item.setFlags(created_item.flags() & ~Qt.ItemFlag.ItemIsEditable)

            size_item = QTableWidgetItem(f"{info.size_bytes} B")
            size_item.setFlags(size_item.flags() & ~Qt.ItemFlag.ItemIsEditable)

            kind_label = "Safety" if info.is_safety_backup else ("Auto" if info.is_auto_backup else "Manual")
            type_item = QTableWidgetItem(kind_label)
            type_item.setFlags(type_item.flags() & ~Qt.ItemFlag.ItemIsEditable)

            self.backupsTable.setItem(row_idx, 0, id_item)
            self.backupsTable.setItem(row_idx, 1, label_item)
            self.backupsTable.setItem(row_idx, 2, created_item)
            self.backupsTable.setItem(row_idx, 3, size_item)
            self.backupsTable.setItem(row_idx, 4, type_item)

    def _selected_backup_id(self) -> str | None:
        if self.backupsTable is None:
            return None
        row = self.backupsTable.currentRow()
        if row < 0:
            return None
        item = self.backupsTable.item(row, 0)
        if item is None:
            return None
        val = item.data(Qt.ItemDataRole.UserRole)
        return str(val or item.text())

    def _on_create_backup(self) -> None:
        if not str(self._game_dir) or str(self._game_dir) == "." or not self._game_dir.is_dir():
            QMessageBox.warning(
                self,
                "Invalid Game Folder",
                "Cannot create save backup because the game folder is not valid.",
            )
            return

        label = self.backupLabelEdit.text().strip() if self.backupLabelEdit is not None else ""
        try:
            create_backup(self._game_dir, self.paths, label=label)
        except (FileNotFoundError, ValueError, OSError) as exc:
            title = "Save File Not Found" if isinstance(exc, FileNotFoundError) else "Backup Failed"
            QMessageBox.warning(self, title, str(exc))
            self._refresh()
            return
        if self.backupLabelEdit is not None:
            self.backupLabelEdit.clear()
        self._refresh()

    def _on_restore_backup(self) -> None:
        backup_id = self._selected_backup_id()
        if not backup_id:
            return
        if not str(self._game_dir) or str(self._game_dir) == "." or not self._game_dir.is_dir():
            QMessageBox.warning(
                self,
                "Invalid Game Folder",
                "Cannot restore save backup because the game folder is not valid.",
            )
            return

        reply = QMessageBox.question(
            self,
            "Restore Save Backup",
            f"Restore backup '{backup_id}' to savedata/dp.sav?\n"
            "A pre-restore safety backup will be created automatically if dp.sav exists.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        try:
            restore_backup(backup_id, self._game_dir, self.paths)
            if self._watcher is not None:
                self._watcher.sync_current_hash()
        except (FileNotFoundError, ValueError, OSError) as exc:
            QMessageBox.warning(self, "Restore Failed", str(exc))
        self._refresh()

    def _on_delete_backup(self) -> None:
        backup_id = self._selected_backup_id()
        if not backup_id:
            return

        reply = QMessageBox.question(
            self,
            "Delete Save Backup",
            f"Permanently delete backup '{backup_id}'?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        try:
            delete_backup(backup_id, self.paths)
        except (FileNotFoundError, ValueError, OSError) as exc:
            QMessageBox.warning(self, "Delete Failed", str(exc))
        self._refresh()


SaveBackupDialog = SaveManagerDialog
