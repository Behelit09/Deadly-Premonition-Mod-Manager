"""Runtime Qt Designer (.ui) loader with ui_override/ support and external QSS theme loader."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from collections.abc import Iterable
from pathlib import Path

from PySide6.QtCore import QFile, QIODevice, QObject, QRect, QRectF, QSize, Qt
from PySide6.QtGui import QIcon, QImage, QPainter, QPixmap
from PySide6.QtUiTools import QUiLoader
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QGraphicsBlurEffect,
    QGraphicsPixmapItem,
    QGraphicsScene,
    QWidget,
)

from dpmm.paths import AppPaths

REQUIRED_OBJECT_NAMES: dict[str, tuple[str, ...]] = {
    "main_window.ui": (
        "mainWindow",
        "sidebarWidget",
        "navMyModsBtn",
        "navBrowseModsBtn",
        "openSetupBtn",
        "openSaveManagerBtn",
        "pageStack",
        "myModsPage",
        "browseModsPage",
        "modsListWidget",
        "importModBtn",
        "moveUpBtn",
        "moveDownBtn",
        "restoreVanillaBtn",
        "launchGameBtn",
        "conflictBannerLabel",
        "catalogListWidget",
        "refreshCatalogBtn",
        "statusLabel",
    ),
    "setup_dialog.ui": (
        "setupDialog",
        "gameDirEdit",
        "browseGameDirBtn",
        "autoDetectBtn",
        "asiStatusLabel",
        "installAsiBtn",
        "patchStatusLabel",
        "applyPatchBtn",
        "revertPatchBtn",
        "reshadeStatusLabel",
        "detectReshadeBtn",
        "reshadeEnableCheck",
        "apiDx9Radio",
        "apiVulkanRadio",
        "hkcuVulkanCheck",
        "applyGraphicsBtn",
        "closeBtn",
    ),
    "ini_settings_dialog.ui": (
        "iniSettingsDialog",
        "iniSelectorCombo",
        "settingsScrollArea",
        "settingsFormContainer",
        "saveIniBtn",
        "resetDefaultBtn",
        "closeBtn",
    ),
    "save_manager_dialog.ui": (
        "saveManagerDialog",
        "saveStatusLabel",
        "backupsTable",
        "createBackupBtn",
        "backupLabelEdit",
        "restoreBackupBtn",
        "deleteBackupBtn",
        "closeBtn",
    ),
}


class BoundLoader(QUiLoader):
    """QUiLoader subclass that binds the root .ui widget onto an existing Python QWidget subclass."""

    def __init__(self, base_widget: QWidget | None = None) -> None:
        super().__init__(base_widget)
        self._base_widget = base_widget

    def createWidget(
        self,
        class_name: str,
        parent: QWidget | None = None,
        name: str = "",
    ) -> QWidget:
        if parent is None and self._base_widget is not None:
            if name:
                self._base_widget.setObjectName(name)
            return self._base_widget
        widget = super().createWidget(class_name, parent, name)
        if parent is None and name and widget is not None:
            widget.setObjectName(name)
        return widget


def _resolve_ui_path(ui_name_or_path: str | Path, paths: AppPaths | None) -> Path:
    if isinstance(ui_name_or_path, Path):
        if paths is not None:
            if ".." in ui_name_or_path.parts:
                raise ValueError(f"Invalid UI path: {str(ui_name_or_path)!r}")
            if not ui_name_or_path.is_absolute() and len(ui_name_or_path.parts) == 1:
                return paths.resolve_ui_file(ui_name_or_path.name)
        return ui_name_or_path

    raw = str(ui_name_or_path).strip()
    if not raw:
        raise ValueError("UI file name must not be empty")

    candidate = Path(raw)
    if candidate.is_absolute() or "/" in raw or "\\" in raw:
        if ".." in candidate.parts and paths is not None:
            raise ValueError(f"Invalid UI path: {raw!r}")
        return candidate

    if paths is None:
        raise ValueError(f"AppPaths is required to resolve relative UI name: {raw!r}")
    return paths.resolve_ui_file(raw)


def _has_object_name(root: QWidget, name: str) -> bool:
    if root.objectName() == name:
        return True
    return root.findChild(QObject, name) is not None


def load_ui(
    ui_name_or_path: str | Path,
    paths: AppPaths | None = None,
    *,
    parent: QWidget | None = None,
    required_names: Iterable[str] | None = None,
    base_widget: QWidget | None = None,
) -> QWidget:
    """Load a Qt Designer .ui file via QUiLoader, preferring ui_override/ over ui/."""
    ui_path = _resolve_ui_path(ui_name_or_path, paths)
    if not ui_path.is_file():
        raise FileNotFoundError(f"UI file not found: {ui_path}")

    try:
        tree = ET.parse(ui_path)
    except ET.ParseError as exc:
        raise RuntimeError(f"Corrupt UI XML in {ui_path.name}: {exc}") from exc

    title_nodes = tree.getroot().findall("./widget/property[@name='windowTitle']/string")
    override_first_title = (
        title_nodes[0].text
        if len(title_nodes) > 1 and title_nodes[0].text is not None
        else None
    )

    qfile = QFile(str(ui_path))
    if not qfile.open(QIODevice.OpenModeFlag.ReadOnly):
        raise RuntimeError(f"Unable to open UI file {ui_path.name}: {qfile.errorString()}")
    try:
        loader = BoundLoader(base_widget)
        widget = loader.load(qfile, parent)
    finally:
        qfile.close()

    if widget is None:
        raise RuntimeError(f"Failed to load UI file {ui_path.name}")

    if override_first_title is not None:
        widget.setWindowTitle(override_first_title)

    if required_names is not None:
        missing = [name for name in required_names if not _has_object_name(widget, name)]
        if missing:
            raise RuntimeError(
                f"UI file {ui_path.name} missing required objectName(s): {', '.join(missing)}"
            )

    # Smooth pixel scrolling instead of jarring item-by-item jumps on tall rows.
    for view in widget.findChildren(QAbstractItemView):
        view.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        vbar = view.verticalScrollBar()
        if vbar is not None and vbar.singleStep() < 16:
            vbar.setSingleStep(16)

    return widget


def load_theme(
    app: QApplication | None,
    paths: AppPaths,
    name: str = "default.qss",
) -> str:
    """Load QSS stylesheet from themes/ (app_root first, then resource_root) onto QApplication."""
    theme_path = paths.resolve_theme_file(name)
    if not theme_path.is_file():
        return ""
    try:
        qss = theme_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""

    target_app = app or QApplication.instance()
    if "__THEME_DIR__" in qss:
        theme_dir = theme_path.parent
        if not (theme_dir / "check_checked.png").is_file():
            bundled_theme_dir = paths.resource_root / "themes"
            if (bundled_theme_dir / "check_checked.png").is_file():
                theme_dir = bundled_theme_dir
        qss = qss.replace("__THEME_DIR__", theme_dir.as_posix())
    if isinstance(target_app, QApplication):
        target_app.setStyleSheet(qss)
    return qss


def reload_theme(
    app: QApplication | None,
    paths: AppPaths,
    name: str = "default.qss",
) -> str:
    """Re-read and re-apply QSS stylesheet onto QApplication."""
    return load_theme(app, paths, name=name)


def center_on_screen(widget: QWidget) -> None:
    """Move *widget* to the center of its current or primary screen's available geometry."""
    screen = widget.screen() or QApplication.primaryScreen()
    if screen is None:
        return
    avail = screen.availableGeometry()
    hint = widget.sizeHint()
    w = max(widget.width(), hint.width())
    h = max(widget.height(), hint.height())
    x = avail.x() + max(0, (avail.width() - w) // 2)
    y = avail.y() + max(0, (avail.height() - h) // 2)
    widget.move(x, y)


def make_cover_pixmap(src: QPixmap, target_size: QSize, dpr: float = 1.0) -> QPixmap:
    """Scale and center-crop *src* at physical HiDPI resolution to cover *target_size*."""
    if src.isNull() or target_size.width() <= 0 or target_size.height() <= 0:
        return QPixmap()

    scale_factor = max(1.0, float(dpr))
    phys_w = max(1, round(target_size.width() * scale_factor))
    phys_h = max(1, round(target_size.height() * scale_factor))
    phys_size = QSize(phys_w, phys_h)

    scaled = src.scaled(
        phys_size,
        Qt.AspectRatioMode.KeepAspectRatioByExpanding,
        Qt.TransformationMode.SmoothTransformation,
    )
    crop_x = max(0, (scaled.width() - phys_w) // 2)
    crop_y = max(0, (scaled.height() - phys_h) // 2)
    cropped = scaled.copy(QRect(crop_x, crop_y, phys_w, phys_h))
    cropped.setDevicePixelRatio(scale_factor)
    return cropped


def make_frosted_pixmap(
    src: QPixmap,
    target_size: QSize,
    blur_factor: int = 7,
    *,
    blur_radius: float = 10.0,
    dpr: float = 1.0,
) -> QPixmap:
    """Render full-resolution HiDPI Gaussian frosted glass from *src* covering *target_size*."""
    cover = make_cover_pixmap(src, target_size, dpr=dpr)
    if cover.isNull() or QApplication.instance() is None:
        return cover

    scale_factor = max(1.0, float(dpr))
    phys_w = cover.width()
    phys_h = cover.height()

    src_item_pix = cover.copy()
    src_item_pix.setDevicePixelRatio(1.0)

    scene = QGraphicsScene()
    item = QGraphicsPixmapItem(src_item_pix)
    blur = QGraphicsBlurEffect()
    blur.setBlurRadius(max(1.0, float(blur_radius) * scale_factor))
    blur.setBlurHints(QGraphicsBlurEffect.BlurHint.QualityHint)
    item.setGraphicsEffect(blur)
    scene.addItem(item)
    scene.setSceneRect(0.0, 0.0, float(phys_w), float(phys_h))

    out_img = QImage(phys_w, phys_h, QImage.Format.Format_ARGB32_Premultiplied)
    out_img.fill(Qt.GlobalColor.black)
    painter = QPainter(out_img)
    scene.render(painter, QRectF(0.0, 0.0, float(phys_w), float(phys_h)), scene.sceneRect())
    painter.end()

    frosted = QPixmap.fromImage(out_img)
    frosted.setDevicePixelRatio(scale_factor)
    return frosted


def apply_app_icon(
    app: QApplication | None,
    paths: AppPaths,
    name: str = "FK.ico",
) -> QIcon:
    """Load *name* from media/ and apply it as the QApplication window icon."""
    icon_path = paths.resolve_media_file(name)
    if not icon_path.is_file():
        return QIcon()
    icon = QIcon(str(icon_path))
    if not icon.isNull() and isinstance(app, QApplication):
        app.setWindowIcon(icon)
    return icon
