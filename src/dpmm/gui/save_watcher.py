"""Live file-system watcher that automatically backs up savedata/dp.sav on in-game saves."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QFileSystemWatcher, QObject, QTimer, Signal

from dpmm.config import ManagerConfig
from dpmm.core.save_manager import SaveBackupInfo, create_auto_backup_if_changed, file_sha256
from dpmm.paths import AppPaths


class SaveBackupWatcher(QObject):
    """Watch <game_dir>/savedata/dp.sav and create auto-backups whenever its SHA-256 changes."""

    backup_created = Signal(object)

    def __init__(
        self,
        paths: AppPaths,
        cfg: ManagerConfig,
        *,
        debounce_ms: int = 1500,
        poll_interval_ms: int = 5000,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.paths = paths
        self.cfg = cfg
        self._game_dir: Path | None = None
        self._enabled = False
        self._last_hash: str | None = None

        self._watcher = QFileSystemWatcher(self)
        self._watcher.directoryChanged.connect(self._on_fs_changed)
        self._watcher.fileChanged.connect(self._on_fs_changed)

        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(max(10, debounce_ms))
        self._debounce.timeout.connect(self.check_now)

        self._poll = QTimer(self)
        self._poll.setInterval(max(50, poll_interval_ms))
        self._poll.timeout.connect(self.check_now)

    def configure(self, game_dir: Path | None, enabled: bool) -> None:
        self.stop()
        if not enabled or game_dir is None or not str(game_dir).strip() or str(game_dir) == ".":
            return
        resolved = Path(game_dir)
        if not resolved.is_dir():
            return

        self._game_dir = resolved
        self._enabled = True
        self.sync_current_hash()
        self._refresh_watch_paths()
        self._poll.start()

    def stop(self) -> None:
        self._enabled = False
        self._debounce.stop()
        self._poll.stop()
        files = self._watcher.files()
        if files:
            self._watcher.removePaths(files)
        dirs = self._watcher.directories()
        if dirs:
            self._watcher.removePaths(dirs)
        self._game_dir = None

    def sync_current_hash(self) -> None:
        if self._game_dir is None:
            self._last_hash = None
            return
        sav = self._game_dir / "savedata" / "dp.sav"
        if sav.is_file():
            try:
                if sav.stat().st_size > 0:
                    self._last_hash = file_sha256(sav)
                    return
            except OSError:
                pass
        self._last_hash = None

    def _refresh_watch_paths(self) -> None:
        if not self._enabled or self._game_dir is None:
            return
        savedata_dir = self._game_dir / "savedata"
        sav_file = savedata_dir / "dp.sav"
        if savedata_dir.is_dir():
            s_dir = str(savedata_dir)
            if s_dir not in self._watcher.directories():
                self._watcher.addPath(s_dir)
        elif str(self._game_dir) not in self._watcher.directories():
            self._watcher.addPath(str(self._game_dir))
        if sav_file.is_file():
            s_file = str(sav_file)
            if s_file not in self._watcher.files():
                self._watcher.addPath(s_file)

    def _on_fs_changed(self, _path: str) -> None:
        if not self._enabled:
            return
        self._refresh_watch_paths()
        self._debounce.start()

    def check_now(self) -> SaveBackupInfo | None:
        if not self._enabled or self._game_dir is None:
            return None
        self._refresh_watch_paths()
        try:
            info, new_hash = create_auto_backup_if_changed(
                self._game_dir,
                self.paths,
                self._last_hash,
                max_auto_backups=self.cfg.max_auto_save_backups,
            )
        except OSError:
            return None
        self._last_hash = new_hash
        if info is not None:
            self.backup_created.emit(info)
        return info
