"""Setup Mod Dialog for installing mods from local archives or GitHub Releases."""

from __future__ import annotations

from pathlib import Path

import httpx
from PySide6.QtGui import QShowEvent
from PySide6.QtWidgets import (
    QButtonGroup,
    QDialog,
    QFileDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QRadioButton,
    QWidget,
)

from dpmm.config import ManagerConfig, ModEntry, load_config
from dpmm.core import github_client
from dpmm.core.archive_importer import SecurityError
from dpmm.core.mod_installer import install_github_mod_release, install_local_mod_archive
from dpmm.gui.ui_loader import center_on_screen, load_ui
from dpmm.paths import AppPaths


class SetupModDialog(QDialog):
    """Modal dialog letting the user install a mod from a local archive or GitHub Releases URL."""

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
        self.installed_mod_entry: ModEntry | None = None

        load_ui("setup_mod_dialog.ui", self.paths, base_widget=self)

        self.localModeRadio = self.findChild(QRadioButton, "localModeRadio")
        self.localPathEdit = self.findChild(QLineEdit, "localPathEdit")
        self.browseLocalBtn = self.findChild(QPushButton, "browseLocalBtn")
        self.githubModeRadio = self.findChild(QRadioButton, "githubModeRadio")
        self.githubUrlEdit = self.findChild(QLineEdit, "githubUrlEdit")
        self.githubHintLabel = self.findChild(QLabel, "githubHintLabel")
        self.installModBtn = self.findChild(QPushButton, "installModBtn")
        self.cancelBtn = self.findChild(QPushButton, "cancelBtn")

        # Keep both radio buttons mutually exclusive even though they live in separate QGroupBoxes.
        self._mode_group = QButtonGroup(self)
        self._mode_group.setExclusive(True)
        if self.localModeRadio is not None:
            self._mode_group.addButton(self.localModeRadio)
        if self.githubModeRadio is not None:
            self._mode_group.addButton(self.githubModeRadio)

        self._connect_signals()
        self._sync_mode_state()

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if not self._centered_once:
            self._centered_once = True
            center_on_screen(self)

    def _connect_signals(self) -> None:
        if self.localModeRadio is not None:
            self.localModeRadio.toggled.connect(lambda _=False: self._sync_mode_state())
        if self.githubModeRadio is not None:
            self.githubModeRadio.toggled.connect(lambda _=False: self._sync_mode_state())
        if self.browseLocalBtn is not None:
            self.browseLocalBtn.clicked.connect(self._on_browse_local)
        if self.installModBtn is not None:
            self.installModBtn.clicked.connect(self._on_install)
        if self.cancelBtn is not None:
            self.cancelBtn.clicked.connect(self.reject)

    def _is_github_mode(self) -> bool:
        return bool(self.githubModeRadio is not None and self.githubModeRadio.isChecked())

    def _sync_mode_state(self) -> None:
        gh_mode = self._is_github_mode()
        if self.localPathEdit is not None:
            self.localPathEdit.setEnabled(not gh_mode)
        if self.browseLocalBtn is not None:
            self.browseLocalBtn.setEnabled(not gh_mode)
        if self.githubUrlEdit is not None:
            self.githubUrlEdit.setEnabled(gh_mode)

    def _get_gh_client(self) -> tuple[github_client.GitHubClient, bool]:
        if self._gh is not None:
            return self._gh, False
        return github_client.GitHubClient(self.paths.cache_dir), True

    def _on_browse_local(self) -> None:
        if self.localModeRadio is not None:
            self.localModeRadio.setChecked(True)
        selected, _ = QFileDialog.getOpenFileName(
            self,
            "Select Mod Archive",
            str(self.paths.mods_source_dir),
            "Mod Archives (*.zip *.7z *.tar.gz *.tgz *.rar);;All Files (*)",
        )
        if selected and self.localPathEdit is not None:
            self.localPathEdit.setText(selected)

    def _on_install(self) -> None:
        if self._is_github_mode():
            raw_url = self.githubUrlEdit.text().strip() if self.githubUrlEdit is not None else ""
            if not raw_url:
                QMessageBox.warning(
                    self,
                    "Missing GitHub URL",
                    "Please enter a GitHub repository URL or owner/repo.",
                )
                return

            client, owns = self._get_gh_client()
            try:
                entry = install_github_mod_release(raw_url, self.cfg, self.paths, client)
            except (
                SecurityError,
                ValueError,
                FileNotFoundError,
                RuntimeError,
                OSError,
                httpx.HTTPError,
                httpx.InvalidURL,
            ) as exc:
                QMessageBox.warning(self, "GitHub Install Failed", str(exc))
                return
            finally:
                if owns:
                    client.close()

            self.installed_mod_entry = entry
            self.accept()
            return

        raw_path = self.localPathEdit.text().strip() if self.localPathEdit is not None else ""
        if not raw_path:
            QMessageBox.warning(
                self,
                "No Archive Selected",
                "Please choose a local mod archive file first.",
            )
            return

        archive_path = Path(raw_path)
        try:
            entry = install_local_mod_archive(archive_path, self.cfg, self.paths)
        except (SecurityError, ValueError, FileNotFoundError, RuntimeError, OSError) as exc:
            QMessageBox.warning(self, "Import Failed", str(exc))
            return

        self.installed_mod_entry = entry
        self.accept()
