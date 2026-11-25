"""Shared pytest fixtures for M1 tests (strictly tmp_path-isolated per R5)."""

from __future__ import annotations

from pathlib import Path

import pytest

from dpmm.config import ManagerConfig
from dpmm.paths import AppPaths

REAL_GAME_DIR = Path(r"D:\Deadly Premonition Modding\Deadly Premonition The Director's Cut")


@pytest.fixture
def app_paths(tmp_path: Path) -> AppPaths:
    paths = AppPaths.from_root(tmp_path / "app", tmp_path / "res")
    paths.ensure_dirs()
    return paths


@pytest.fixture
def game_dir(tmp_path: Path) -> Path:
    gdir = tmp_path / "game"
    gdir.mkdir(parents=True, exist_ok=True)
    (gdir / "DP.exe").write_bytes(b"MZ" + b"\x00" * 128)
    return gdir


@pytest.fixture
def manager_config(game_dir: Path) -> ManagerConfig:
    return ManagerConfig(game_dir=str(game_dir))
