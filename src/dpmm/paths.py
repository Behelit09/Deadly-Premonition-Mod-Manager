"""Application and resource path resolution."""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class AppPaths:
    app_root: Path
    resource_root: Path
    mods_dir: Path
    defaults_dir: Path
    vanilla_backup_dir: Path
    mods_source_dir: Path
    save_backups_dir: Path
    cache_dir: Path
    ui_override_dir: Path
    themes_dir: Path
    ui_dir: Path
    assets_dir: Path
    media_dir: Path
    config_file: Path
    manifest_file: Path

    @classmethod
    def from_root(cls, app_root: Path, resource_root: Path | None = None) -> AppPaths:
        resolved_app = Path(app_root).resolve()
        if resource_root is None:
            default_res = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[2]))
            resolved_res = default_res.resolve()
        else:
            resolved_res = Path(resource_root).resolve()

        return cls(
            app_root=resolved_app,
            resource_root=resolved_res,
            mods_dir=resolved_app / "mods",
            defaults_dir=resolved_app / "defaults",
            vanilla_backup_dir=resolved_app / "vanilla_backup",
            mods_source_dir=resolved_app / "mods_source",
            save_backups_dir=resolved_app / "save_backups",
            cache_dir=resolved_app / "cache",
            ui_override_dir=resolved_app / "ui_override",
            themes_dir=resolved_app / "themes",
            ui_dir=resolved_res / "ui",
            assets_dir=resolved_res / "assets",
            media_dir=resolved_app / "media",
            config_file=resolved_app / "config.json",
            manifest_file=resolved_app / "deploy_manifest.json",
        )

    def ensure_dirs(self) -> None:
        for directory in (
            self.mods_dir,
            self.defaults_dir,
            self.vanilla_backup_dir,
            self.mods_source_dir,
            self.save_backups_dir,
            self.cache_dir,
            self.ui_override_dir,
            self.themes_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)

    def resolve_ui_file(self, name: str) -> Path:
        override = self.ui_override_dir / name
        if override.is_file():
            return override
        return self.ui_dir / name

    def resolve_theme_file(self, name: str = "default.qss") -> Path:
        custom = self.themes_dir / name
        if custom.is_file():
            return custom
        return self.resource_root / "themes" / name

    def resolve_media_file(self, name: str) -> Path:
        custom = self.media_dir / name
        if custom.is_file():
            return custom
        return self.resource_root / "media" / name
