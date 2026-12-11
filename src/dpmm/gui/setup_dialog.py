"""Setup Dialog controller for game folder, ASI Loader, 4GB LAA patch, ReShade, and Graphics API."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Literal

import httpx
from PySide6.QtCore import QEvent, QObject, Qt, QTimer, QUrl
from PySide6.QtGui import QColor, QDesktopServices, QLinearGradient, QPainter, QPaintEvent, QPixmap, QShowEvent
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QFileDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QRadioButton,
    QWidget,
)

from dpmm.config import ManagerConfig, load_config, save_config
from dpmm.core import game_detect, github_client
from dpmm.core.archive_importer import SecurityError
from dpmm.core.graphics_stack import (
    apply_graphics_api,
    cleanup_game_install,
    detect_reshade_source,
    install_asi_loader,
    install_reshade_to_game,
    is_reshade_installed,
)
from dpmm.core.pe_patcher import apply_4gb_patch, is_laa_patched, revert_4gb_patch
from dpmm.gui.ui_loader import center_on_screen, load_ui
from dpmm.paths import AppPaths

_ORIG_DETECT_GAME_DIR = game_detect.detect_game_dir
detect_game_dir = _ORIG_DETECT_GAME_DIR

_YORK_ART_NAME = "York_Character_Art-e1622018782835-327x1024.png"
_STEAM_HINT_DEFAULT = "Click the box above to copy, then paste into Steam -> Properties -> Launch Options."


def build_steam_launch_option(paths: AppPaths) -> str:
    """Resolve the current Mod Manager executable path and return Steam's `%command%` launch option."""
    if getattr(sys, "frozen", False):
        exe_path = Path(sys.executable).resolve()
    else:
        direct_exe = paths.app_root / "DeadlyPremonitionModManager.exe"
        dist_exe = paths.app_root / "dist" / "DeadlyPremonitionModManager" / "DeadlyPremonitionModManager.exe"
        if direct_exe.is_file():
            exe_path = direct_exe.resolve()
        elif dist_exe.is_file():
            exe_path = dist_exe.resolve()
        else:
            exe_path = direct_exe.resolve()
    return f'"{exe_path}" %command%'


class SetupDialog(QDialog):
    """First-run and sidebar-accessible environment setup wizard."""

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

        york_path = self.paths.resolve_media_file(_YORK_ART_NAME)
        self._york_pixmap = QPixmap(str(york_path)) if york_path.is_file() else QPixmap()

        load_ui("setup_dialog.ui", self.paths, base_widget=self)

        self.gameDirEdit = self.findChild(QLineEdit, "gameDirEdit")
        self.browseGameDirBtn = self.findChild(QPushButton, "browseGameDirBtn")
        self.autoDetectBtn = self.findChild(QPushButton, "autoDetectBtn")
        self.steamLaunchEdit = self.findChild(QLineEdit, "steamLaunchEdit")
        self.steamCopyHintLabel = self.findChild(QLabel, "steamCopyHintLabel")
        self.asiStatusLabel = self.findChild(QLabel, "asiStatusLabel")
        self.installAsiBtn = self.findChild(QPushButton, "installAsiBtn")
        self.patchStatusLabel = self.findChild(QLabel, "patchStatusLabel")
        self.applyPatchBtn = self.findChild(QPushButton, "applyPatchBtn")
        self.revertPatchBtn = self.findChild(QPushButton, "revertPatchBtn")
        self.reshadeStatusLabel = self.findChild(QLabel, "reshadeStatusLabel")
        self.openModsSourceBtn = self.findChild(QPushButton, "openModsSourceBtn")
        self.detectReshadeBtn = self.findChild(QPushButton, "detectReshadeBtn")
        self.reshadeEnableCheck = self.findChild(QCheckBox, "reshadeEnableCheck")
        self.apiDx9Radio = self.findChild(QRadioButton, "apiDx9Radio")
        self.apiVulkanRadio = self.findChild(QRadioButton, "apiVulkanRadio")
        self.hkcuVulkanCheck = self.findChild(QCheckBox, "hkcuVulkanCheck")
        self.applyGraphicsBtn = self.findChild(QPushButton, "applyGraphicsBtn")
        self.restoreGameBtn = self.findChild(QPushButton, "restoreGameBtn")
        self.closeBtn = self.findChild(QPushButton, "closeBtn")

        self._steam_hint_timer = QTimer(self)
        self._steam_hint_timer.setSingleShot(True)
        self._steam_hint_timer.timeout.connect(self._reset_steam_copy_hint)

        self._populate_from_config()
        self._connect_signals()
        self._refresh_statuses()

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if not self._centered_once:
            self._centered_once = True
            center_on_screen(self)

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        grad = QLinearGradient(0.0, 0.0, float(self.width()), 0.0)
        grad.setColorAt(0.0, QColor("#130b0d"))
        grad.setColorAt(1.0, QColor("#2b0d13"))
        painter.fillRect(self.rect(), grad)

        if not self._york_pixmap.isNull() and self.height() > 20:
            target_h = max(1, int(self.height() * 0.94))
            scaled = self._york_pixmap.scaledToHeight(target_h, Qt.TransformationMode.SmoothTransformation)
            x = self.width() - scaled.width() - 10
            y = self.height() - scaled.height()
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
            painter.drawPixmap(x, y, scaled)
        painter.end()
        super().paintEvent(event)

    def _populate_from_config(self) -> None:
        if self.gameDirEdit is not None:
            self.gameDirEdit.setText(self.cfg.game_dir)
        if self.steamLaunchEdit is not None:
            self.steamLaunchEdit.setText(build_steam_launch_option(self.paths))
        if self.steamCopyHintLabel is not None:
            self.steamCopyHintLabel.setText(_STEAM_HINT_DEFAULT)
        if self.apiVulkanRadio is not None and self.apiDx9Radio is not None:
            if self.cfg.graphics_api == "vulkan":
                self.apiVulkanRadio.setChecked(True)
            else:
                self.apiDx9Radio.setChecked(True)
        if self.reshadeEnableCheck is not None:
            self.reshadeEnableCheck.setChecked(self.cfg.reshade_enabled)
        if self.hkcuVulkanCheck is not None:
            self.hkcuVulkanCheck.setChecked(self.cfg.hkcu_vulkan_layer)

    def _connect_signals(self) -> None:
        if self.gameDirEdit is not None:
            self.gameDirEdit.textChanged.connect(self._on_game_dir_changed)
        if self.browseGameDirBtn is not None:
            self.browseGameDirBtn.clicked.connect(self._on_browse_game_dir)
        if self.autoDetectBtn is not None:
            self.autoDetectBtn.clicked.connect(self._on_auto_detect)
        if self.steamLaunchEdit is not None:
            self.steamLaunchEdit.installEventFilter(self)
        if self.installAsiBtn is not None:
            self.installAsiBtn.clicked.connect(self._on_install_asi)
        if self.applyPatchBtn is not None:
            self.applyPatchBtn.clicked.connect(self._on_apply_patch)
        if self.revertPatchBtn is not None:
            self.revertPatchBtn.clicked.connect(self._on_revert_patch)
        if self.openModsSourceBtn is not None:
            self.openModsSourceBtn.clicked.connect(self._on_open_mods_source)
        if self.detectReshadeBtn is not None:
            self.detectReshadeBtn.clicked.connect(self._on_detect_reshade)
        if self.apiDx9Radio is not None:
            self.apiDx9Radio.toggled.connect(lambda _=False: self._refresh_reshade_status())
        if self.apiVulkanRadio is not None:
            self.apiVulkanRadio.toggled.connect(lambda _=False: self._refresh_reshade_status())
        if self.applyGraphicsBtn is not None:
            self.applyGraphicsBtn.clicked.connect(self._on_apply_graphics)
        if self.restoreGameBtn is not None:
            self.restoreGameBtn.clicked.connect(self._on_restore_game)
        if self.closeBtn is not None:
            self.closeBtn.clicked.connect(self.accept)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if (
            watched is self.steamLaunchEdit
            and event.type() == QEvent.Type.MouseButtonRelease
            and getattr(event, "button", lambda: None)() == Qt.MouseButton.LeftButton
        ):
            self._copy_steam_launch_option()
        return super().eventFilter(watched, event)

    def _copy_steam_launch_option(self) -> None:
        if self.steamLaunchEdit is None:
            return
        cmd = self.steamLaunchEdit.text().strip()
        if not cmd:
            return
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(cmd)
        self.steamLaunchEdit.selectAll()
        if self.steamCopyHintLabel is not None:
            self.steamCopyHintLabel.setText("Copied to clipboard! Paste into Steam Launch Options.")
            self._steam_hint_timer.start(2500)

    def _reset_steam_copy_hint(self) -> None:
        if self.steamCopyHintLabel is not None:
            self.steamCopyHintLabel.setText(_STEAM_HINT_DEFAULT)

    def _current_game_dir(self) -> Path | None:
        text = self.gameDirEdit.text().strip() if self.gameDirEdit is not None else self.cfg.game_dir
        if not text:
            return None
        candidate = Path(text)
        if not game_detect.validate_game_dir(candidate):
            return None
        return candidate

    def _require_valid_game_dir(self) -> Path | None:
        gdir = self._current_game_dir()
        if gdir is None:
            QMessageBox.warning(
                self,
                "Invalid Game Folder",
                "Please select a valid Deadly Premonition folder containing DP.exe.",
            )
            return None
        return gdir

    def _get_gh_client(self) -> tuple[github_client.GitHubClient, bool]:
        if self._gh is not None:
            return self._gh, False
        return github_client.GitHubClient(self.paths.cache_dir), True

    def _on_game_dir_changed(self, text: str) -> None:
        self.cfg.game_dir = text.strip()
        self._refresh_statuses()

    def _refresh_reshade_status(self) -> None:
        if self.reshadeStatusLabel is None:
            return
        gdir = self._current_game_dir()
        api = self._selected_api()
        src = detect_reshade_source(self.paths.mods_source_dir)
        if gdir is not None and is_reshade_installed(gdir, api, self.cfg.reshade_enabled):
            api_label = "Vulkan" if api == "vulkan" else "DX9"
            self.reshadeStatusLabel.setText(f"Installed ({api_label})")
        elif src is not None:
            self.reshadeStatusLabel.setText(f"Ready to install: {src.path.name}")
        else:
            self.reshadeStatusLabel.setText("Not found in mods_source/")

    def _refresh_statuses(self) -> None:
        gdir = self._current_game_dir()
        if self.asiStatusLabel is not None:
            if gdir is None:
                self.asiStatusLabel.setText("Game folder not set")
            elif (gdir / "winmm.dll").is_file():
                self.asiStatusLabel.setText("Installed (winmm.dll present)")
            else:
                self.asiStatusLabel.setText("Not installed")

        if self.patchStatusLabel is not None:
            if gdir is None:
                self.patchStatusLabel.setText("Game folder not set")
            else:
                exe = gdir / "DP.exe"
                try:
                    patched = is_laa_patched(exe)
                    self.patchStatusLabel.setText(
                        "4GB LAA Patched" if patched else "Unpatched (2GB limit)"
                    )
                except (OSError, ValueError):
                    self.patchStatusLabel.setText("DP.exe is not a valid PE32 binary")

        self._refresh_reshade_status()

    def _on_browse_game_dir(self) -> None:
        start_dir = self.gameDirEdit.text().strip() if self.gameDirEdit is not None else ""
        chosen = QFileDialog.getExistingDirectory(
            self,
            "Select Deadly Premonition Game Folder",
            start_dir,
        )
        if chosen and self.gameDirEdit is not None:
            self.gameDirEdit.setText(chosen)

    def _on_auto_detect(self) -> None:
        fn = detect_game_dir if detect_game_dir is not _ORIG_DETECT_GAME_DIR else game_detect.detect_game_dir
        found = fn()
        if found is not None and self.gameDirEdit is not None:
            self.gameDirEdit.setText(str(found))
        elif found is None:
            QMessageBox.information(
                self,
                "Auto-Detect",
                "Could not automatically locate Deadly Premonition. Please browse manually.",
            )

    def _on_install_asi(self) -> None:
        gdir = self._require_valid_game_dir()
        if gdir is None:
            return
        client, owns = self._get_gh_client()
        try:
            install_asi_loader(gdir, client, self.paths.cache_dir)
        except (OSError, ValueError, RuntimeError, SecurityError, httpx.HTTPError, httpx.InvalidURL) as exc:
            QMessageBox.warning(self, "ASI Loader Error", str(exc))
        finally:
            if owns:
                client.close()
        self._refresh_statuses()

    def _on_apply_patch(self) -> None:
        gdir = self._require_valid_game_dir()
        if gdir is None:
            return
        try:
            apply_4gb_patch(gdir / "DP.exe")
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "4GB Patch Error", str(exc))
        self._refresh_statuses()

    def _on_revert_patch(self) -> None:
        gdir = self._require_valid_game_dir()
        if gdir is None:
            return
        try:
            revert_4gb_patch(gdir / "DP.exe")
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "Revert Patch Error", str(exc))
        self._refresh_statuses()

    def _on_open_mods_source(self) -> None:
        self.paths.mods_source_dir.mkdir(parents=True, exist_ok=True)
        if hasattr(os, "startfile"):
            try:
                os.startfile(self.paths.mods_source_dir)  # type: ignore[attr-defined]
                return
            except OSError:
                pass
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.paths.mods_source_dir)))

    def _on_detect_reshade(self) -> None:
        src = detect_reshade_source(self.paths.mods_source_dir)
        if src is None:
            if self.reshadeStatusLabel is not None:
                self.reshadeStatusLabel.setText("Not found in mods_source/")
            QMessageBox.information(
                self,
                "ReShade Not Found",
                "Drop ReShade_Setup_*.exe or ReShade32.dll into:\n"
                f"{self.paths.mods_source_dir}\n\nthen click Install ReShade again.",
            )
            return

        if self.reshadeEnableCheck is not None:
            self.reshadeEnableCheck.setChecked(True)
        self.cfg.reshade_enabled = True

        gdir = self._current_game_dir()
        if gdir is None:
            save_config(self.paths.config_file, self.cfg)
            if self.reshadeStatusLabel is not None:
                self.reshadeStatusLabel.setText(f"Found: {src.path.name} (select game folder to install)")
            return

        api = self._selected_api()
        hkcu_layer = bool(self.hkcuVulkanCheck is not None and self.hkcuVulkanCheck.isChecked())
        try:
            status = install_reshade_to_game(gdir, self.paths, api, hkcu_layer=hkcu_layer)
        except (OSError, ValueError, RuntimeError, SecurityError) as exc:
            QMessageBox.warning(self, "ReShade Install Error", str(exc))
            self._refresh_reshade_status()
            return

        self.cfg.game_dir = str(gdir)
        self.cfg.graphics_api = api
        self.cfg.reshade_enabled = True
        self.cfg.hkcu_vulkan_layer = hkcu_layer
        save_config(self.paths.config_file, self.cfg)

        self._refresh_reshade_status()
        if status.warnings:
            QMessageBox.information(self, "ReShade Installed", "\n".join(status.warnings))
        else:
            mode_msg = (
                "ReShade 32-bit Vulkan layer installed (ReShade32.dll + ReShade32.json + ReShade.ini)."
                if api == "vulkan"
                else "ReShade 32-bit installed as d3d9.dll + ReShade.ini for DirectX 9."
            )
            QMessageBox.information(
                self,
                "ReShade Installed",
                f"{mode_msg}\nPress Home in-game to open the ReShade overlay.",
            )

    def _selected_api(self) -> Literal["dx9", "vulkan"]:
        if self.apiVulkanRadio is not None and self.apiVulkanRadio.isChecked():
            return "vulkan"
        return "dx9"

    def _on_apply_graphics(self) -> None:
        gdir = self._require_valid_game_dir()
        if gdir is None:
            return

        api = self._selected_api()
        reshade_enabled = bool(
            self.reshadeEnableCheck is not None and self.reshadeEnableCheck.isChecked()
        )
        hkcu_layer = bool(
            self.hkcuVulkanCheck is not None and self.hkcuVulkanCheck.isChecked()
        )

        client, owns = self._get_gh_client()
        try:
            status = apply_graphics_api(
                gdir,
                self.paths,
                api,
                reshade_enabled,
                gh=client,
                hkcu_layer=hkcu_layer,
            )
        except (OSError, ValueError, RuntimeError, SecurityError, httpx.HTTPError, httpx.InvalidURL) as exc:
            QMessageBox.warning(self, "Graphics API Error", str(exc))
            return
        finally:
            if owns:
                client.close()

        self.cfg.game_dir = str(gdir)
        self.cfg.graphics_api = api
        self.cfg.reshade_enabled = reshade_enabled
        self.cfg.hkcu_vulkan_layer = hkcu_layer
        save_config(self.paths.config_file, self.cfg)
        self._refresh_reshade_status()

        if status.warnings:
            QMessageBox.information(self, "Graphics API Applied", "\n".join(status.warnings))

    def _on_restore_game(self) -> None:
        gdir = self._require_valid_game_dir()
        if gdir is None:
            return

        reply = QMessageBox.question(
            self,
            "Restore Original Game Files",
            "This will clean all manager-installed modifications from the game folder:\n"
            "- Undeploy all mods and restore vanilla backups\n"
            "- Remove Ultimate ASI Loader (winmm.dll)\n"
            "- Revert the 4GB LAA patch using DP.exe.Backup (if present)\n"
            "- Remove DXVK (d3d9.dll), ReShade32.*, ReShade.ini, reshade-shaders/, and unregister the Vulkan layer\n\n"
            "Your save files (savedata/dp.sav), save backups, and staged mods in the manager will NOT be deleted.\n\n"
            "Continue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        self.cfg.game_dir = str(gdir)
        try:
            report = cleanup_game_install(self.cfg, self.paths)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "Restore Failed", str(exc))
            return

        self._populate_from_config()
        self._refresh_statuses()

        if (
            not report.removed_files
            and not report.removed_dirs
            and not report.restored_files
            and not report.reverted_4gb_patch
            and not report.warnings
        ):
            summary = "Game folder is already clean."
        else:
            lines = [
                f"Removed {len(report.removed_files)} file(s) and {len(report.removed_dirs)} folder(s).",
            ]
            if report.restored_files:
                lines.append(f"Restored {len(report.restored_files)} original file(s).")
            if report.reverted_4gb_patch:
                lines.append("Reverted 4GB LAA patch on DP.exe.")
            if report.warnings:
                lines.append("")
                lines.extend(report.warnings)
            summary = "\n".join(lines)

        QMessageBox.information(self, "Game Files Restored", summary)

    def _persist_on_close(self) -> None:
        if self.gameDirEdit is not None:
            self.cfg.game_dir = self.gameDirEdit.text().strip()
        self.cfg.first_run_completed = True
        save_config(self.paths.config_file, self.cfg)

    def accept(self) -> None:
        self._persist_on_close()
        super().accept()

    def reject(self) -> None:
        self._persist_on_close()
        super().reject()
