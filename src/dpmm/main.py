"""Application entrypoint for Deadly Premonition Mod Manager."""

from __future__ import annotations

import argparse
import ctypes
import sys
from pathlib import Path

from PySide6.QtWidgets import QApplication

from dpmm.config import load_config
from dpmm.gui.main_window import MainWindow
from dpmm.gui.ui_loader import apply_app_icon, load_theme
from dpmm.paths import AppPaths


def _default_app_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="dpmm", description="Deadly Premonition Mod Manager")
    parser.add_argument("--app-root", type=Path, default=None, help="Override portable app root directory")
    parser.add_argument(
        "--no-first-run",
        action="store_true",
        help="Skip automatic first-run Setup Dialog on launch",
    )
    args = parser.parse_args(argv)

    app_root = args.app_root if args.app_root is not None else _default_app_root()
    paths = AppPaths.from_root(app_root)
    paths.ensure_dirs()
    cfg = load_config(paths.config_file)
    if args.no_first_run:
        cfg.first_run_completed = True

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
    apply_app_icon(app, paths)
    load_theme(app, paths)
    window = MainWindow(paths, cfg=cfg)
    window.show()
    if owns_app:
        return app.exec()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
