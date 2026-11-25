"""Setup Dialog controller for game folder, ASI Loader, 4GB LAA patch, ReShade, ZachFix, and Graphics API."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import httpx
from PySide6.QtWidgets import (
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
from dpmm.core.deployer import deploy_mods
from dpmm.core.graphics_stack import (
    apply_graphics_api,
    detect_reshade_source,
    install_asi_loader,
    install_default_zachfix,
)
from dpmm.core.pe_patcher import apply_4gb_patch, is_laa_patched, revert_4gb_patch
from dpmm.gui.ui_loader import load_ui
from dpmm.paths import AppPaths

_ORIG_DETECT_GAME_DIR = game_detect.detect_game_dir
detect_game_dir = _ORIG_DETECT_GAME_DIR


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

        load_ui("setup_dialog.ui", self.paths, base_widget=self)

        self.gameDirEdit = self.findChild(QLineEdit, "gameDirEdit")
        self.browseGameDirBtn = self.findChild(QPushButton, "browseGameDirBtn")
        self.autoDetectBtn = self.findChild(QPushButton, "autoDetectBtn")
        self.asiStatusLabel = self.findChild(QLabel, "asiStatusLabel")
        self.installAsiBtn = self.findChild(QPushButton, "installAsiBtn")
        self.patchStatusLabel = self.findChild(QLabel, "patchStatusLabel")
        self.applyPatchBtn = self.findChild(QPushButton, "applyPatchBtn")
        self.revertPatchBtn = self.findChild(QPushButton, "revertPatchBtn")
        self.reshadeStatusLabel = self.findChild(QLabel, "reshadeStatusLabel")
        self.detectReshadeBtn = self.findChild(QPushButton, "detectReshadeBtn")
        self.reshadeEnableCheck = self.findChild(QCheckBox, "reshadeEnableCheck")
        self.zachfixStatusLabel = self.findChild(QLabel, "zachfixStatusLabel")
        self.installZachfixBtn = self.findChild(QPushButton, "installZachfixBtn")
        self.apiDx9Radio = self.findChild(QRadioButton, "apiDx9Radio")
        self.apiVulkanRadio = self.findChild(QRadioButton, "apiVulkanRadio")
        self.hkcuVulkanCheck = self.findChild(QCheckBox, "hkcuVulkanCheck")
        self.applyGraphicsBtn = self.findChild(QPushButton, "applyGraphicsBtn")
        self.closeBtn = self.findChild(QPushButton, "closeBtn")

        self._populate_from_config()
        self._connect_signals()
        self._refresh_statuses()

    def _populate_from_config(self) -> None:
        if self.gameDirEdit is not None:
            self.gameDirEdit.setText(self.cfg.game_dir)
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
        if self.installAsiBtn is not None:
            self.installAsiBtn.clicked.connect(self._on_install_asi)
        if self.applyPatchBtn is not None:
            self.applyPatchBtn.clicked.connect(self._on_apply_patch)
        if self.revertPatchBtn is not None:
            self.revertPatchBtn.clicked.connect(self._on_revert_patch)
        if self.detectReshadeBtn is not None:
            self.detectReshadeBtn.clicked.connect(self._on_detect_reshade)
        if self.installZachfixBtn is not None:
            self.installZachfixBtn.clicked.connect(self._on_install_zachfix)
        if self.applyGraphicsBtn is not None:
            self.applyGraphicsBtn.clicked.connect(self._on_apply_graphics)
        if self.closeBtn is not None:
            self.closeBtn.clicked.connect(self.accept)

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

        self._on_detect_reshade()

        if self.zachfixStatusLabel is not None:
            zf_mod = next((m for m in self.cfg.mods if m.mod_id.casefold() == "zachfix"), None)
            if zf_mod is not None and (self.paths.mods_dir / zf_mod.mod_id).is_dir():
                state = "Enabled" if zf_mod.enabled else "Disabled"
                ver = f" v{zf_mod.version}" if zf_mod.version else ""
                self.zachfixStatusLabel.setText(f"Installed{ver} ({state})")
            else:
                self.zachfixStatusLabel.setText("Not installed")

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
        except (OSError, ValueError, RuntimeError, SecurityError, httpx.HTTPError) as exc:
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

    def _on_detect_reshade(self) -> None:
        if self.reshadeStatusLabel is None:
            return
        src = detect_reshade_source(self.paths.mods_source_dir)
        if src is None:
            self.reshadeStatusLabel.setText("Not found in mods_source/")
        else:
            self.reshadeStatusLabel.setText(f"Found: {src.path.name}")

    def _on_install_zachfix(self) -> None:
        gdir = self._require_valid_game_dir()
        if gdir is None:
            return
        self.cfg.game_dir = str(gdir)
        client, owns = self._get_gh_client()
        try:
            install_default_zachfix(self.cfg, self.paths, client)
            deploy_mods(self.cfg, self.paths)
        except (OSError, ValueError, RuntimeError, SecurityError, httpx.HTTPError) as exc:
            QMessageBox.warning(self, "ZachFix Install Error", str(exc))
        finally:
            if owns:
                client.close()
        self._refresh_statuses()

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
        except (OSError, ValueError, RuntimeError, SecurityError, httpx.HTTPError) as exc:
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

        if status.warnings:
            QMessageBox.information(self, "Graphics API Applied", "\n".join(status.warnings))

    def _persist_on_close(self) -> None:
        if self.gameDirEdit is not None:
            self.cfg.game_dir = self.gameDirEdit.text().strip()
        self.cfg.graphics_api = self._selected_api()
        if self.reshadeEnableCheck is not None:
            self.cfg.reshade_enabled = self.reshadeEnableCheck.isChecked()
        if self.hkcuVulkanCheck is not None:
            self.cfg.hkcu_vulkan_layer = self.hkcuVulkanCheck.isChecked()
        self.cfg.first_run_completed = True
        save_config(self.paths.config_file, self.cfg)

    def accept(self) -> None:
        self._persist_on_close()
        super().accept()

    def reject(self) -> None:
        self._persist_on_close()
        super().reject()
