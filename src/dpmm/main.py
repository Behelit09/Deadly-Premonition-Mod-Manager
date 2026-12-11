"""Application entrypoint for Deadly Premonition Mod Manager."""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QLockFile, Qt
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import QApplication, QMessageBox, QWidget

from dpmm.config import load_config
from dpmm.gui.main_window import MainWindow
from dpmm.gui.ui_loader import apply_app_icon, load_theme
from dpmm.paths import AppPaths

DEFAULT_SINGLE_INSTANCE_KEY = "DeadlyPremonitionModManager.SingleInstance"


def _default_app_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def single_instance_key_for_root(app_root: Path | None) -> str:
    """Return a stable single-instance lock/IPC key scoped to *app_root* when supplied."""
    if app_root is None:
        return DEFAULT_SINGLE_INSTANCE_KEY
    digest = hashlib.sha256(str(app_root.resolve()).casefold().encode("utf-8")).hexdigest()[:16]
    return f"DeadlyPremonitionModManager.{digest}"


class SingleInstanceGuard:
    """Ensure only one manager instance runs and activate the existing window on relaunch."""

    def __init__(
        self,
        key: str = DEFAULT_SINGLE_INSTANCE_KEY,
        lock_dir: Path | None = None,
    ) -> None:
        self.key = key
        self.lock_dir = Path(lock_dir) if lock_dir is not None else Path(tempfile.gettempdir())
        self.lock_path = self.lock_dir / f"{key}.lock"
        self._lock = QLockFile(str(self.lock_path))
        self._lock.setStaleLockTime(0)
        self._server: QLocalServer | None = None
        self._on_activate: Callable[[], None] | None = None

    def acquire(self) -> bool:
        """Acquire the process lock and start the local activation server."""
        self.lock_dir.mkdir(parents=True, exist_ok=True)
        if not self._lock.tryLock(0):
            if self._lock.error() == QLockFile.LockError.LockFailedError:
                return False
            probe = QLocalSocket()
            probe.connectToServer(self.key)
            if probe.waitForConnected(200):
                probe.disconnectFromServer()
                return False

        QLocalServer.removeServer(self.key)
        server = QLocalServer()
        server.newConnection.connect(self._handle_new_connection)
        if server.listen(self.key):
            self._server = server
        return True

    def notify_existing(self, timeout_ms: int = 500) -> bool:
        """Notify an already-running instance to restore and focus its window."""
        socket = QLocalSocket()
        socket.connectToServer(self.key)
        if not socket.waitForConnected(timeout_ms):
            return False
        socket.write(b"ACTIVATE\n")
        socket.flush()
        socket.waitForBytesWritten(timeout_ms)
        socket.disconnectFromServer()
        return True

    def set_activate_callback(self, callback: Callable[[], None]) -> None:
        self._on_activate = callback

    def _handle_new_connection(self) -> None:
        if self._server is None:
            return
        while self._server.hasPendingConnections():
            client = self._server.nextPendingConnection()
            if client is not None:
                client.waitForReadyRead(200)
                client.readAll()
                client.disconnectFromServer()
                client.deleteLater()
        if self._on_activate is not None:
            self._on_activate()

    def release(self) -> None:
        """Close the local IPC server and release the lock file."""
        server = self._server
        self._server = None
        if server is not None:
            try:
                server.close()
                server.deleteLater()
            except RuntimeError:
                pass
        if self._lock.isLocked():
            self._lock.unlock()


def _activate_window(window: QWidget) -> None:
    if window.isMinimized():
        state = (window.windowState() & ~Qt.WindowState.WindowMinimized) | Qt.WindowState.WindowActive
        window.setWindowState(state)
        window.showNormal()
    else:
        window.show()
    window.raise_()
    window.activateWindow()

    active_modal = QApplication.activeModalWidget()
    if active_modal is not None and active_modal is not window:
        if active_modal.isMinimized():
            active_modal.showNormal()
        active_modal.raise_()
        active_modal.activateWindow()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="dpmm", description="Deadly Premonition Mod Manager")
    parser.add_argument("--app-root", type=Path, default=None, help="Override portable app root directory")
    parser.add_argument(
        "--no-first-run",
        action="store_true",
        help="Skip automatic first-run Setup Dialog on launch",
    )
    args, _unknown = parser.parse_known_args(argv)

    app_root = args.app_root if args.app_root is not None else _default_app_root()
    instance_key = single_instance_key_for_root(args.app_root)

    if sys.platform == "win32":
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                "DeadlyPremonitionModManager.App"
            )
        except (AttributeError, OSError):
            pass

    app = QApplication.instance()
    owns_app = app is None
    if app is None:
        app = QApplication(sys.argv if argv is None else ["dpmm", *argv])

    assert isinstance(app, QApplication)

    guard = SingleInstanceGuard(instance_key)
    if not guard.acquire():
        if not guard.notify_existing():
            QMessageBox.information(
                None,
                "Already Running",
                "Deadly Premonition Mod Manager is already running.",
            )
        return 0

    paths = AppPaths.from_root(app_root)
    paths.ensure_dirs()
    cfg = load_config(paths.config_file)
    if args.no_first_run:
        cfg.first_run_completed = True

    apply_app_icon(app, paths)
    load_theme(app, paths)
    window = MainWindow(paths, cfg=cfg)
    window._instance_guard = guard  # type: ignore[attr-defined]
    guard.set_activate_callback(lambda: _activate_window(window))
    app.aboutToQuit.connect(guard.release)
    window.show()
    if owns_app:
        try:
            return app.exec()
        finally:
            guard.release()
    window.destroyed.connect(guard.release)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
