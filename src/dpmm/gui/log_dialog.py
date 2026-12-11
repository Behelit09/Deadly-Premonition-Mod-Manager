"""Live Game Log & Debug Monitor dialog controller."""

from __future__ import annotations

import os
from collections import deque
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtGui import QCloseEvent, QColor, QDesktopServices, QShowEvent, QTextCharFormat, QTextCursor
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QWidget,
)

from dpmm.config import ManagerConfig, load_config
from dpmm.core import game_detect
from dpmm.core.live_log import (
    GameLogTailer,
    GameProcessSnapshot,
    GameProcessTracker,
    LogEntry,
    LogSeverity,
    LogSourceCategory,
    Win32DebugStringListener,
)
from dpmm.gui.ui_loader import center_on_screen, load_ui
from dpmm.paths import AppPaths

_SOURCE_INDEX_TO_CATEGORY: tuple[LogSourceCategory, ...] = (
    "All",
    "DebugOutput",
    "DXVK",
    "ReShade",
    "CrashASI",
    "Manager",
)

_SEVERITY_COLORS: dict[LogSeverity, str] = {
    "ERR": "#ff7b82",
    "WARN": "#f0be6b",
    "DBG": "#84d2e8",
    "INFO": "#ede3db",
}


def _format_uptime(seconds: float) -> str:
    total = max(0, int(seconds))
    hrs, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    return f"{hrs:02d}:{mins:02d}:{secs:02d}"


class LogDialog(QDialog):
    """Non-blocking Live Game Log, Crash/ASI file tailer, and DP.exe debug monitor."""

    def __init__(
        self,
        paths: AppPaths,
        cfg: ManagerConfig | None = None,
        *,
        enable_dbwin: bool = True,
        poll_interval_ms: int = 500,
        max_entries: int = 5000,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.paths = paths
        self.paths.ensure_dirs()
        self.cfg = cfg if cfg is not None else load_config(self.paths.config_file)
        self._centered_once = False
        self._paused = False
        self._max_entries = max(100, max_entries)
        self._entries: deque[LogEntry] = deque(maxlen=self._max_entries)
        self._visible_count = 0

        game_dir = self._valid_game_dir()
        self._tailer = GameLogTailer(game_dir)
        self._tracker = GameProcessTracker(game_dir)
        self._dbwin = Win32DebugStringListener()
        self._enable_dbwin = enable_dbwin

        load_ui("log_dialog.ui", self.paths, base_widget=self)

        self.procStatusLabel = self.findChild(QLabel, "procStatusLabel")
        self.loadedStackLabel = self.findChild(QLabel, "loadedStackLabel")
        self.sourceFilterCombo = self.findChild(QComboBox, "sourceFilterCombo")
        self.searchFilterEdit = self.findChild(QLineEdit, "searchFilterEdit")
        self.errorsOnlyCheck = self.findChild(QCheckBox, "errorsOnlyCheck")
        self.autoScrollCheck = self.findChild(QCheckBox, "autoScrollCheck")
        self.logOutputView = self.findChild(QPlainTextEdit, "logOutputView")
        self.pauseLogBtn = self.findChild(QPushButton, "pauseLogBtn")
        self.clearLogBtn = self.findChild(QPushButton, "clearLogBtn")
        self.copyLogBtn = self.findChild(QPushButton, "copyLogBtn")
        self.exportLogBtn = self.findChild(QPushButton, "exportLogBtn")
        self.openLogsFolderBtn = self.findChild(QPushButton, "openLogsFolderBtn")
        self.logCountLabel = self.findChild(QLabel, "logCountLabel")
        self.closeBtn = self.findChild(QPushButton, "closeBtn")

        if self.logOutputView is not None:
            self.logOutputView.setMaximumBlockCount(self._max_entries)

        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(max(100, poll_interval_ms))
        self._poll_timer.timeout.connect(self.poll_now)

        self._connect_signals()
        self._bootstrap_initial_state()

    def _valid_game_dir(self) -> Path | None:
        if game_detect.validate_game_dir(self.cfg.game_dir):
            return Path(self.cfg.game_dir)
        return None

    def set_game_dir(self, game_dir: Path | None) -> None:
        self._tailer.set_game_dir(game_dir)
        self._tracker.set_game_dir(game_dir)
        self._tracker.refresh_laa_limit()

    def _connect_signals(self) -> None:
        if self.sourceFilterCombo is not None:
            self.sourceFilterCombo.currentIndexChanged.connect(lambda _idx=0: self._rebuild_view())
        if self.searchFilterEdit is not None:
            self.searchFilterEdit.textChanged.connect(lambda _txt="": self._rebuild_view())
        if self.errorsOnlyCheck is not None:
            self.errorsOnlyCheck.toggled.connect(lambda _checked=False: self._rebuild_view())
        if self.pauseLogBtn is not None:
            self.pauseLogBtn.clicked.connect(self._on_toggle_pause)
        if self.clearLogBtn is not None:
            self.clearLogBtn.clicked.connect(self._on_clear_logs)
        if self.copyLogBtn is not None:
            self.copyLogBtn.clicked.connect(self._on_copy_all)
        if self.exportLogBtn is not None:
            self.exportLogBtn.clicked.connect(self._on_export_logs)
        if self.openLogsFolderBtn is not None:
            self.openLogsFolderBtn.clicked.connect(self._on_open_logs_folder)
        if self.closeBtn is not None:
            self.closeBtn.clicked.connect(self.close)

    def _bootstrap_initial_state(self) -> None:
        if self._enable_dbwin:
            started = self._dbwin.start()
            if not started and self._dbwin.unavailable_reason:
                self._append_entries(
                    [
                        LogEntry(
                            timestamp=datetime.now().strftime("%H:%M:%S"),
                            source="Manager",
                            category="Manager",
                            severity="WARN",
                            text=self._dbwin.unavailable_reason,
                        )
                    ],
                    render=False,
                )

        initial = self._tailer.initial_tail(max_lines_per_file=100)
        if initial:
            self._append_entries(initial, render=False)
        else:
            self._append_entries(
                [
                    LogEntry(
                        timestamp=datetime.now().strftime("%H:%M:%S"),
                        source="Manager",
                        category="Manager",
                        severity="INFO",
                        text="Live log monitor ready. Launch Deadly Premonition to stream live debug output and logs.",
                    )
                ],
                render=False,
            )
        self._rebuild_view()
        self.poll_now()

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if not self._centered_once:
            self._centered_once = True
            center_on_screen(self)
        self.set_game_dir(self._valid_game_dir())
        if not self._paused and not self._poll_timer.isActive():
            self._poll_timer.start()

    def closeEvent(self, event: QCloseEvent) -> None:
        self.stop_monitoring()
        super().closeEvent(event)

    def stop_monitoring(self) -> None:
        self._poll_timer.stop()
        self._dbwin.stop()

    def append_manager_event(
        self,
        text: str,
        *,
        source: str = "Manager",
        severity: LogSeverity = "INFO",
    ) -> None:
        entry = LogEntry(
            timestamp=datetime.now().strftime("%H:%M:%S"),
            source=source,
            category="Manager",
            severity=severity,
            text=text,
        )
        self._append_entries([entry], render=True)

    def _selected_category(self) -> LogSourceCategory:
        if self.sourceFilterCombo is None:
            return "All"
        idx = self.sourceFilterCombo.currentIndex()
        if 0 <= idx < len(_SOURCE_INDEX_TO_CATEGORY):
            return _SOURCE_INDEX_TO_CATEGORY[idx]
        return "All"

    def _matches_filters(self, entry: LogEntry) -> bool:
        cat = self._selected_category()
        if cat != "All" and entry.category != cat:
            return False
        if self.errorsOnlyCheck is not None and self.errorsOnlyCheck.isChecked():
            if entry.severity not in ("WARN", "ERR"):
                return False
        needle = self.searchFilterEdit.text().strip().casefold() if self.searchFilterEdit is not None else ""
        if needle:
            haystack = f"{entry.source} {entry.severity} {entry.text}".casefold()
            if needle not in haystack:
                return False
        return True

    def _format_for_entry(self, entry: LogEntry) -> QTextCharFormat:
        fmt = QTextCharFormat()
        color_hex = _SEVERITY_COLORS.get(entry.severity, "#ede3db")
        if entry.source == "Process" and entry.severity == "INFO":
            color_hex = "#8fd19e"
        fmt.setForeground(QColor(color_hex))
        return fmt

    def _append_to_view(self, entry: LogEntry) -> None:
        if self.logOutputView is None:
            return
        cursor = self.logOutputView.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        if not self.logOutputView.document().isEmpty():
            cursor.insertText("\n")
        cursor.insertText(entry.formatted(), self._format_for_entry(entry))
        self._visible_count += 1
        if self.autoScrollCheck is None or self.autoScrollCheck.isChecked():
            sb = self.logOutputView.verticalScrollBar()
            if sb is not None:
                sb.setValue(sb.maximum())

    def _append_entries(self, entries: list[LogEntry], *, render: bool) -> None:
        if not entries:
            return
        for entry in entries:
            self._entries.append(entry)
            if render and self._matches_filters(entry):
                self._append_to_view(entry)
        if render:
            self._update_count_label()

    def _rebuild_view(self) -> None:
        if self.logOutputView is None:
            return
        self.logOutputView.clear()
        self._visible_count = 0
        for entry in self._entries:
            if self._matches_filters(entry):
                self._append_to_view(entry)
        self._update_count_label()

    def _update_count_label(self) -> None:
        if self.logCountLabel is not None:
            total = len(self._entries)
            self.logCountLabel.setText(f"Showing {self._visible_count} / {total} lines")

    def _update_telemetry_labels(self, snap: GameProcessSnapshot) -> None:
        if self.procStatusLabel is not None:
            if snap.running and snap.pid is not None:
                pct = min(100.0, (snap.commit_mb / max(1, snap.laa_limit_mb)) * 100.0)
                self.procStatusLabel.setText(
                    f"RUNNING: {snap.exe_name} (PID {snap.pid}) | "
                    f"Uptime {_format_uptime(snap.uptime_seconds)} | "
                    f"CPU {snap.cpu_percent:.1f}% | "
                    f"Memory {snap.commit_mb:.0f} / {snap.laa_limit_mb} MB ({pct:.0f}%) — {snap.status_note}"
                )
            else:
                gdir = self._valid_game_dir()
                gdir_state = f"Game folder ready ({snap.laa_limit_mb} MB mode)" if gdir else "Game folder not configured"
                self.procStatusLabel.setText(f"IDLE: Waiting for DP.exe... | {gdir_state}")

        if self.loadedStackLabel is not None:
            if snap.running:
                hooks_text = ", ".join(snap.loaded_hooks) if snap.loaded_hooks else "None detected yet"
                self.loadedStackLabel.setText(f"Threads: {snap.threads} | Loaded hooks/modules: {hooks_text}")
            else:
                self.loadedStackLabel.setText("Loaded hooks/modules: —")

    def poll_now(self) -> None:
        """Poll game process telemetry, tailed log files, and DBWIN output."""
        if self._paused:
            return

        snap, proc_events = self._tracker.poll()
        self._update_telemetry_labels(snap)

        file_entries = self._tailer.poll()
        allowed_pids = self._tracker.active_pids if snap.running else None
        dbwin_entries = (
            self._dbwin.drain(allowed_pids=allowed_pids)
            if (self._enable_dbwin and allowed_pids)
            else []
        )
        # Drain stale background OS debug lines while game is closed so buffer doesn't fill
        if self._enable_dbwin and not snap.running:
            self._dbwin.drain(allowed_pids=set())

        combined = [*proc_events, *file_entries, *dbwin_entries]
        if combined:
            self._append_entries(combined, render=True)

    def _on_toggle_pause(self) -> None:
        self._paused = not self._paused
        if self.pauseLogBtn is not None:
            self.pauseLogBtn.setText("Resume" if self._paused else "Pause")
        if self._paused:
            self._poll_timer.stop()
        else:
            if self.isVisible():
                self._poll_timer.start()
            self.poll_now()

    def _on_clear_logs(self) -> None:
        self._entries.clear()
        self._visible_count = 0
        if self.logOutputView is not None:
            self.logOutputView.clear()
        self._update_count_label()

    def _on_copy_all(self) -> None:
        if self.logOutputView is None:
            return
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(self.logOutputView.toPlainText())

    def _on_export_logs(self) -> None:
        default_name = f"dpmm-live-log-{datetime.now().strftime('%Y%m%d-%H%M%S')}.log"
        target_path, _ = QFileDialog.getSaveFileName(
            self,
            "Save Live Log",
            str(self.paths.app_root / default_name),
            "Log Files (*.log *.txt);;All Files (*)",
        )
        if not target_path:
            return
        try:
            text = self.logOutputView.toPlainText() if self.logOutputView is not None else ""
            Path(target_path).write_text(text, encoding="utf-8")
        except OSError as exc:
            QMessageBox.warning(self, "Save Log Failed", str(exc))

    def _on_open_logs_folder(self) -> None:
        gdir = self._valid_game_dir()
        if gdir is None:
            QMessageBox.information(
                self,
                "Game Folder Not Set",
                "Configure a valid game folder in Setup first.",
            )
            return
        crash_dir = gdir / "scripts" / "CrashLogs"
        target = crash_dir if crash_dir.is_dir() else gdir
        if hasattr(os, "startfile"):
            try:
                os.startfile(target)  # type: ignore[attr-defined]
                return
            except OSError:
                pass
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))
