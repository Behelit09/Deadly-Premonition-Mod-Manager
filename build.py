"""PyInstaller build script for Deadly Premonition Mod Manager."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

HIDDEN_IMPORTS = [
    "PySide6.QtNetwork",
    "PySide6.QtUiTools",
    "PySide6.QtXml",
    "httpx",
    "pyppmd.c.c_ppmd",
    "pyppmd.c._ppmd",
    "pyppmd.cffi.cffi_ppmd",
    "bcj",
    "bcj._bcj",
    "bcj._bcjfilter",
    "inflate64",
    "inflate64._inflate64",
    "Cryptodome.Cipher.AES",
    "Cryptodome.Random",
    "compression.zstd",
    "brotli",
    "multivolumefile",
    "texttable",
    "psutil",
]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build Deadly Premonition Mod Manager Windows executable with PyInstaller."
    )
    parser.add_argument(
        "--name",
        default="DeadlyPremonitionModManager",
        help="Output executable name (default: DeadlyPremonitionModManager)",
    )
    parser.add_argument(
        "--distpath",
        default="dist",
        help="Output directory for built executable (default: dist)",
    )
    parser.add_argument(
        "--workpath",
        default="build",
        help="Working directory for PyInstaller temp/spec files (default: build)",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--onedir",
        action="store_true",
        help="Build a one-directory bundle (default)",
    )
    mode_group.add_argument(
        "--onefile",
        action="store_true",
        help="Build a single-file executable instead of a one-directory bundle",
    )
    parser.add_argument(
        "--console",
        action="store_true",
        help="Show a console window for debugging instead of windowed mode",
    )
    return parser.parse_args(argv)


def build_command(repo_root: Path, args: argparse.Namespace) -> list[str]:
    distpath = Path(args.distpath)
    if not distpath.is_absolute():
        distpath = repo_root / distpath

    workpath = Path(args.workpath)
    if not workpath.is_absolute():
        workpath = repo_root / workpath

    use_onefile = bool(args.onefile)
    stale_exe = distpath / f"{args.name}.exe"
    if not use_onefile and stale_exe.is_file():
        stale_exe.unlink()

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--name",
        args.name,
        "--distpath",
        str(distpath),
        "--workpath",
        str(workpath),
        "--specpath",
        str(workpath),
        "--onefile" if use_onefile else "--onedir",
        "--console" if args.console else "--windowed",
        "--paths",
        str(repo_root / "src"),
        "--add-data",
        f"{repo_root / 'ui'}{os.pathsep}ui",
        "--add-data",
        f"{repo_root / 'themes'}{os.pathsep}themes",
        "--add-data",
        f"{repo_root / 'assets'}{os.pathsep}assets",
        "--add-data",
        f"{repo_root / 'media'}{os.pathsep}media",
        "--collect-submodules",
        "pyppmd",
        "--collect-data",
        "certifi",
    ]

    for mod in HIDDEN_IMPORTS:
        cmd.extend(["--hidden-import", mod])

    icon_path = repo_root / "media" / "FK.ico"
    if icon_path.is_file():
        cmd.extend(["--icon", str(icon_path)])

    cmd.append(str(repo_root / "src" / "dpmm" / "__main__.py"))
    return cmd


def main(argv: list[str] | None = None) -> int:
    repo_root = Path(__file__).resolve().parent
    args = parse_args(argv)
    cmd = build_command(repo_root, args)
    proc = subprocess.run(cmd, cwd=repo_root, check=False)
    return proc.returncode


if __name__ == "__main__":
    raise SystemExit(main())
