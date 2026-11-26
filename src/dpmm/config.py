"""Configuration persistence for Deadly Premonition Mod Manager."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Literal


@dataclass
class ModEntry:
    mod_id: str
    name: str
    enabled: bool = True
    order: int = 0
    version: str = ""
    source: str = ""
    files: list[str] = field(default_factory=list)


@dataclass
class ManagerConfig:
    game_dir: str = ""
    graphics_api: Literal["dx9", "vulkan"] = "dx9"
    reshade_enabled: bool = False
    hkcu_vulkan_layer: bool = False
    first_run_completed: bool = False
    auto_save_backup: bool = True
    max_auto_save_backups: int = 20
    mods: list[ModEntry] = field(default_factory=list)


def load_config(path: Path) -> ManagerConfig:
    if not path.exists():
        return ManagerConfig()

    raw = json.loads(path.read_text(encoding="utf-8"))
    api = raw.get("graphics_api", "dx9")
    if api not in ("dx9", "vulkan"):
        api = "dx9"

    mods = [
        ModEntry(
            mod_id=str(item["mod_id"]),
            name=str(item.get("name", item["mod_id"])),
            enabled=bool(item.get("enabled", True)),
            order=int(item.get("order", idx)),
            version=str(item.get("version", "")),
            source=str(item.get("source", "")),
            files=[str(f) for f in item.get("files", [])],
        )
        for idx, item in enumerate(raw.get("mods", []))
    ]
    mods.sort(key=lambda m: m.order)

    return ManagerConfig(
        game_dir=str(raw.get("game_dir", "")),
        graphics_api=api,
        reshade_enabled=bool(raw.get("reshade_enabled", False)),
        hkcu_vulkan_layer=bool(raw.get("hkcu_vulkan_layer", False)),
        first_run_completed=bool(raw.get("first_run_completed", False)),
        auto_save_backup=bool(raw.get("auto_save_backup", True)),
        max_auto_save_backups=max(1, int(raw.get("max_auto_save_backups", 20))),
        mods=mods,
    )


def save_config(path: Path, cfg: ManagerConfig) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    cfg.mods.sort(key=lambda m: m.order)

    payload = {
        "game_dir": cfg.game_dir,
        "graphics_api": cfg.graphics_api,
        "reshade_enabled": cfg.reshade_enabled,
        "hkcu_vulkan_layer": cfg.hkcu_vulkan_layer,
        "first_run_completed": cfg.first_run_completed,
        "auto_save_backup": cfg.auto_save_backup,
        "max_auto_save_backups": max(1, int(cfg.max_auto_save_backups)),
        "mods": [asdict(m) for m in cfg.mods],
    }

    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=".tmp_config_",
            suffix=".json",
            delete=False,
        ) as fh:
            tmp_path = fh.name
            json.dump(payload, fh, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
