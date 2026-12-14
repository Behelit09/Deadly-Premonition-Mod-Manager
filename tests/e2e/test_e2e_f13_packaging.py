"""Opaque-box E2E tests for F13 (Packaging, Docs & Git Setup)."""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest


REPO_ROOT = Path(__file__).resolve().parents[2]

EXPECTED_UI_OBJECT_NAMES: dict[str, list[str]] = {
    "main_window.ui": [
        "mainWindow",
        "sidebarWidget",
        "navMyModsBtn",
        "navBrowseModsBtn",
        "openLogBtn",
        "openSetupBtn",
        "openSaveManagerBtn",
        "pageStack",
        "myModsPage",
        "browseModsPage",
        "modsListWidget",
        "importModBtn",
        "moveUpBtn",
        "moveDownBtn",
        "checkUpdatesBtn",
        "removeModBtn",
        "restoreVanillaBtn",
        "launchGameBtn",
        "conflictBannerLabel",
        "overwriteConflictsBtn",
        "catalogListWidget",
        "refreshCatalogBtn",
        "statusLabel",
    ],
    "setup_dialog.ui": [
        "setupDialog",
        "gameDirEdit",
        "browseGameDirBtn",
        "autoDetectBtn",
        "steamLaunchEdit",
        "steamCopyHintLabel",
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
        "restoreGameBtn",
        "closeBtn",
    ],
    "ini_settings_dialog.ui": [
        "iniSettingsDialog",
        "iniSelectorCombo",
        "settingsScrollArea",
        "settingsFormContainer",
        "saveIniBtn",
        "resetDefaultBtn",
        "closeBtn",
    ],
    "save_manager_dialog.ui": [
        "saveManagerDialog",
        "saveStatusLabel",
        "backupsTable",
        "createBackupBtn",
        "backupLabelEdit",
        "restoreBackupBtn",
        "deleteBackupBtn",
        "closeBtn",
    ],
    "log_dialog.ui": [
        "logDialog",
        "procStatusLabel",
        "loadedStackLabel",
        "sourceFilterCombo",
        "searchFilterEdit",
        "errorsOnlyCheck",
        "autoScrollCheck",
        "logOutputView",
        "pauseLogBtn",
        "clearLogBtn",
        "copyLogBtn",
        "exportLogBtn",
        "openLogsFolderBtn",
        "logCountLabel",
        "closeBtn",
    ],
    "setup_mod_dialog.ui": [
        "setupModDialog",
        "localModeRadio",
        "localPathEdit",
        "browseLocalBtn",
        "githubModeRadio",
        "githubUrlEdit",
        "githubHintLabel",
        "installModBtn",
        "cancelBtn",
    ],
}


def _collect_ui_names(ui_path: Path) -> set[str]:
    tree = ET.parse(ui_path)
    names: set[str] = set()
    for elem in tree.getroot().iter("widget"):
        name = elem.attrib.get("name")
        if name:
            names.add(name)
    return names


def _find_built_exes(dist_dir: Path) -> list[Path]:
    if not dist_dir.exists():
        return []
    return sorted(p for p in dist_dir.rglob("*.exe") if p.is_file())


def _run_git(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(REPO_ROOT), *args],
        capture_output=True,
        text=True,
        check=False,
    )


# ===========================================================================
# F13 — Packaging, Docs & Git Setup
# ===========================================================================


@pytest.mark.tier1
@pytest.mark.m4_packaging
def test_e2e_f13_t1_01_ui_customization_md_objectname_parity():
    """E2E-F13-T1-01: UI_CUSTOMIZATION.md documents all required objectNames and .ui files match."""
    doc_path = REPO_ROOT / "UI_CUSTOMIZATION.md"
    assert doc_path.is_file(), f"Missing {doc_path}"
    doc_text = doc_path.read_text(encoding="utf-8")

    assert "ui_override" in doc_text
    assert "default.qss" in doc_text
    assert "launch_designer.bat" in doc_text

    for ui_filename, required_names in EXPECTED_UI_OBJECT_NAMES.items():
        ui_path = REPO_ROOT / "ui" / ui_filename
        assert ui_path.is_file(), f"Missing {ui_path}"
        xml_names = _collect_ui_names(ui_path)
        for obj_name in required_names:
            assert obj_name in xml_names, (
                f"{ui_filename} is missing required objectName {obj_name!r}"
            )
            assert obj_name in doc_text, (
                f"UI_CUSTOMIZATION.md is missing documented objectName {obj_name!r}"
            )


@pytest.mark.tier1
@pytest.mark.m4_packaging
def test_e2e_f13_t1_02_launch_designer_bat_valid_target():
    """E2E-F13-T1-02: launch_designer.bat targets .venv\\Scripts\\pyside6-designer.exe cleanly."""
    bat_path = REPO_ROOT / "launch_designer.bat"
    assert bat_path.is_file(), f"Missing {bat_path}"
    text = bat_path.read_text(encoding="utf-8")
    normalized = text.replace("/", "\\").lower()

    assert ".venv\\scripts\\pyside6-designer.exe" in normalized
    assert "ui\\" in normalized or "main_window.ui" in normalized
    assert "c:\\users\\" not in normalized


@pytest.mark.tier1
@pytest.mark.m4_packaging
@pytest.mark.slow_build
def test_e2e_f13_t1_03_build_py_pyinstaller_exe_build():
    """E2E-F13-T1-03: build.py bundles ui/themes/assets and produces a Windows .exe via PyInstaller."""
    build_script = REPO_ROOT / "build.py"
    assert build_script.is_file(), f"Missing {build_script}"
    script_text = build_script.read_text(encoding="utf-8")
    for required_token in ("ui", "themes", "assets", "dpmm"):
        assert required_token in script_text

    proc = subprocess.run(
        [sys.executable, str(build_script)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert proc.returncode == 0, f"build.py failed:\n{proc.stdout}\n{proc.stderr}"
    exes = _find_built_exes(REPO_ROOT / "dist")
    assert len(exes) >= 1, "Expected PyInstaller to produce an .exe inside dist/"


@pytest.mark.tier1
@pytest.mark.m4_packaging
@pytest.mark.slow_build
def test_e2e_f13_t1_04_built_exe_frozen_apppaths_and_smoke_execution(
    tmp_path: Path, monkeypatch
):
    """E2E-F13-T1-04: Frozen AppPaths resolves _MEIPASS resources; built .exe smoke-runs in tmp_path."""
    from dpmm.paths import AppPaths

    fake_meipass = tmp_path / "_MEIPASS"
    for sub in ("ui", "themes", "assets"):
        (fake_meipass / sub).mkdir(parents=True, exist_ok=True)
    (fake_meipass / "ui" / "main_window.ui").write_text("<ui/>", encoding="utf-8")
    (fake_meipass / "themes" / "default.qss").write_text("QWidget {}", encoding="utf-8")
    (fake_meipass / "assets" / "catalog.json").write_text("[]", encoding="utf-8")

    exe_app_root = tmp_path / "frozen_app_root"
    exe_app_root.mkdir()
    monkeypatch.setattr(sys, "_MEIPASS", str(fake_meipass), raising=False)
    frozen_paths = AppPaths.from_root(exe_app_root)
    frozen_paths.ensure_dirs()

    assert frozen_paths.resource_root == fake_meipass.resolve()
    assert frozen_paths.resolve_ui_file("main_window.ui") == (
        fake_meipass / "ui" / "main_window.ui"
    ).resolve()
    assert frozen_paths.resolve_theme_file("default.qss") == (
        fake_meipass / "themes" / "default.qss"
    ).resolve()
    assert frozen_paths.mods_dir == (exe_app_root / "mods").resolve()

    exes = _find_built_exes(REPO_ROOT / "dist")
    if not exes:
        build_proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "build.py")],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        assert build_proc.returncode == 0, build_proc.stderr
        exes = _find_built_exes(REPO_ROOT / "dist")
    assert exes, "No built .exe found in dist/"

    built_exe = exes[0]
    portable_dir = tmp_path / "portable_run"
    if built_exe.parent == (REPO_ROOT / "dist"):
        portable_dir.mkdir(parents=True, exist_ok=True)
        run_exe = portable_dir / built_exe.name
        shutil.copy2(built_exe, run_exe)
    else:
        shutil.copytree(built_exe.parent, portable_dir)
        run_exe = portable_dir / built_exe.name

    import os

    env = os.environ.copy()
    env["QT_QPA_PLATFORM"] = "offscreen"
    proc = subprocess.Popen(
        [str(run_exe)],
        cwd=portable_dir,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        time.sleep(2.5)
        rc = proc.poll()
        if rc is not None:
            out, err = proc.communicate(timeout=5)
            assert rc == 0, f"Built exe exited early with {rc}: {out!r} {err!r}"
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


@pytest.mark.tier1
@pytest.mark.m4_packaging
def test_e2e_f13_t1_05_git_repo_remote_origin_and_initial_commit():
    """E2E-F13-T1-05: Git repo resides in Mod Manager src with origin remote and initial commit."""
    assert (REPO_ROOT / ".git").exists()

    top = _run_git(["rev-parse", "--show-toplevel"])
    assert top.returncode == 0, top.stderr
    assert Path(top.stdout.strip()).resolve() == REPO_ROOT.resolve()

    remote = _run_git(["remote", "get-url", "origin"])
    assert remote.returncode == 0, remote.stderr
    assert (
        remote.stdout.strip()
        == "https://github.com/Behelit09/Deadly-Premonition-Mod-Manager.git"
    )

    count = _run_git(["rev-list", "--count", "HEAD"])
    assert count.returncode == 0, count.stderr
    assert int(count.stdout.strip()) >= 1

    tree = _run_git(["ls-tree", "-r", "--name-only", "HEAD"])
    assert tree.returncode == 0, tree.stderr
    tracked = set(tree.stdout.splitlines())
    for required_file in (
        "README.md",
        "UI_CUSTOMIZATION.md",
        "build.py",
        "launch_designer.bat",
    ):
        assert required_file in tracked, f"{required_file} missing from HEAD commit"
    for required_prefix in ("src/", "ui/", "themes/", "assets/", "tests/"):
        assert any(p.startswith(required_prefix) for p in tracked), (
            f"Prefix {required_prefix} missing from HEAD commit"
        )


@pytest.mark.tier2
@pytest.mark.m4_packaging
def test_e2e_f13_t2_01_gitignore_excludes_runtime_build_and_cache():
    """E2E-F13-T2-01: .gitignore excludes runtime dirs, config/manifest, build artifacts, and keeps .gitkeep."""
    assert (REPO_ROOT / ".gitignore").is_file()

    ignored_paths = [
        "mods/foo",
        "defaults/foo",
        "vanilla_backup/x",
        "mods_source/y",
        "save_backups/z",
        "cache/c",
        "config.json",
        "deploy_manifest.json",
        "dist/dpmm.exe",
        "build/dpmm",
        ".venv/Scripts/python.exe",
        "src/dpmm/__pycache__/paths.cpython-314.pyc",
    ]
    for rel in ignored_paths:
        res = _run_git(["check-ignore", "-q", rel])
        assert res.returncode == 0, f"Expected .gitignore to ignore {rel!r}"

    kept_paths = [
        "ui_override/.gitkeep",
        "assets/catalog.json",
        "assets/zachfix_schema.json",
    ]
    for rel in kept_paths:
        res = _run_git(["check-ignore", "-q", rel])
        assert res.returncode == 1, f"Expected .gitignore NOT to ignore {rel!r}"


@pytest.mark.tier2
@pytest.mark.m4_packaging
def test_e2e_f13_t2_02_no_hardcoded_user_paths_or_real_game_dir_in_docs_and_scripts():
    """E2E-F13-T2-02: Docs & scripts contain no hardcoded C:\\Users paths, real game path, or Electron."""
    files_to_scan = [
        REPO_ROOT / "README.md",
        REPO_ROOT / "UI_CUSTOMIZATION.md",
        REPO_ROOT / "launch_designer.bat",
        REPO_ROOT / "build.py",
    ]
    for path in files_to_scan:
        assert path.is_file(), f"Missing {path}"
        content = path.read_text(encoding="utf-8")
        low = content.lower()
        assert "c:\\users\\" not in low and "c:/users/" not in low, (
            f"Hardcoded user profile path found in {path.name}"
        )
        assert "deadly premonition modding\\deadly premonition the director's cut" not in low, (
            f"Real game folder path reference found in {path.name}"
        )
        assert "deadly premonition modding/deadly premonition the director's cut" not in low, (
            f"Real game folder path reference found in {path.name}"
        )
        assert "electron" not in low, f"Stale Electron reference found in {path.name}"

        for match in re.findall(r"ui[/\\]([A-Za-z0-9_]+\.ui)", content):
            assert (REPO_ROOT / "ui" / match).is_file(), (
                f"{path.name} references non-existent ui/{match}"
            )


@pytest.mark.tier2
@pytest.mark.m4_packaging
def test_e2e_f13_t2_03_ui_customization_md_no_stale_objectnames():
    """E2E-F13-T2-03: Every objectName documented in UI_CUSTOMIZATION.md exists in ui/*.ui."""
    doc_text = (REPO_ROOT / "UI_CUSTOMIZATION.md").read_text(encoding="utf-8")
    all_ui_names: set[str] = set()
    for ui_file in (REPO_ROOT / "ui").glob("*.ui"):
        all_ui_names |= _collect_ui_names(ui_file)
    assert all_ui_names

    # Extract backtick-enclosed camelCase widget identifiers from documented tables/lists
    # outside fenced code blocks so illustrative prose examples do not trigger false positives.
    doc_no_fences = re.sub(r"```.*?```", "", doc_text, flags=re.DOTALL)
    token_pattern = re.compile(
        r"`([a-z][A-Za-z0-9]*(?:Window|Dialog|Widget|Btn|Button|Label|Edit|Combo|Check|Radio|Stack|Page|Table|Area|Container))`"
    )
    structured_lines = [
        line
        for line in doc_no_fences.splitlines()
        if line.lstrip().startswith("|")
        or re.match(r"^\s*(?:[-*+]|\d+\.)\s+", line)
    ]
    candidate_lines = structured_lines or doc_no_fences.splitlines()
    documented_tokens: set[str] = set()
    for line in candidate_lines:
        is_table_row = line.lstrip().startswith("|")
        if not is_table_row and any(
            marker in line.lower()
            for marker in ("for example", "e.g.", "such as", "placeholder")
        ):
            continue
        documented_tokens.update(token_pattern.findall(line))
    if not documented_tokens:
        documented_tokens = set(token_pattern.findall(doc_no_fences))
    assert documented_tokens, "Expected backticked objectNames in UI_CUSTOMIZATION.md"

    stale = sorted(tok for tok in documented_tokens if tok not in all_ui_names)
    assert stale == [], f"Stale/missing objectNames in UI_CUSTOMIZATION.md: {stale}"


@pytest.mark.tier2
@pytest.mark.m4_packaging
@pytest.mark.slow_build
def test_e2e_f13_t2_04_build_py_clean_rerun_idempotency():
    """E2E-F13-T2-04: Re-running build.py when build/ and dist/ already exist succeeds cleanly."""
    build_script = REPO_ROOT / "build.py"
    assert build_script.is_file()

    (REPO_ROOT / "build").mkdir(exist_ok=True)
    (REPO_ROOT / "dist").mkdir(exist_ok=True)

    for attempt in range(2):
        proc = subprocess.run(
            [sys.executable, str(build_script)],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        assert proc.returncode == 0, (
            f"build.py run #{attempt + 1} failed:\n{proc.stdout}\n{proc.stderr}"
        )

    assert len(_find_built_exes(REPO_ROOT / "dist")) >= 1


@pytest.mark.tier2
@pytest.mark.m4_packaging
def test_e2e_f13_t2_05_git_root_boundary_and_clean_tracked_files():
    """E2E-F13-T2-05: No .git outside Mod Manager src and no binary/save/archive junk tracked."""
    assert not (REPO_ROOT.parent / ".git").exists()
    assert not (REPO_ROOT.parent.parent / ".git").exists()

    tracked = _run_git(["ls-files"])
    assert tracked.returncode == 0, tracked.stderr
    forbidden_suffixes = (".sav", ".dll", ".exe", ".zip", ".7z", ".rar", ".tar.gz")
    bad_files = [
        f
        for f in tracked.stdout.splitlines()
        if f.lower().endswith(forbidden_suffixes)
    ]
    assert bad_files == [], f"Unexpected binary/archive files tracked in git: {bad_files}"
