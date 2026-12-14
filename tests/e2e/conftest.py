"""Shared E2E test fixtures and safety guards for Deadly Premonition Mod Manager."""

from __future__ import annotations

import functools
import io
import json
import os
import re
import stat
import struct
import sys
import tarfile
import types
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import pytest

REAL_GAME_DIR_NORM = "d:/deadly premonition modding/deadly premonition the director's cut"
_SAFE_INITIAL_CWD = os.getcwd()
_R5_HOOK_INSTALLED = False

_AUDITED_PATH_EVENTS = frozenset(
    {
        "open",
        "os.open",
        "os.scandir",
        "os.listdir",
        "os.stat",
        "os.lstat",
        "os.mkdir",
        "os.makedirs",
        "os.remove",
        "os.unlink",
        "os.rmdir",
        "os.replace",
        "os.rename",
        "os.link",
        "os.symlink",
        "os.chmod",
        "os.utime",
        "shutil.copyfile",
        "shutil.copymode",
        "shutil.copystat",
        "shutil.rmtree",
        "subprocess.Popen",
        "winreg.OpenKey",
        "winreg.CreateKey",
        "winreg.SetValue",
        "winreg.DeleteKey",
        "winreg.DeleteValue",
    }
)


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "tier1: Core workflow opaque-box E2E tests")
    config.addinivalue_line("markers", "tier2: Edge case, security, and error-handling E2E tests")
    config.addinivalue_line("markers", "tier3: Cross-feature pairwise combination E2E tests")
    config.addinivalue_line("markers", "tier4: End-to-end real-world application scenarios")
    config.addinivalue_line("markers", "m4_packaging: Tests requiring M4 packaging/docs/git artifacts")
    config.addinivalue_line("markers", "slow_build: Slow PyInstaller packaging tests")
    config.addinivalue_line("markers", "live_network: Optional read-only live network smoke tests")


def _norm_candidate_text(value: Any) -> str | None:
    if isinstance(value, os.PathLike):
        raw = os.fspath(value)
    elif isinstance(value, (str, bytes)):
        raw = value
    else:
        return None

    if isinstance(raw, bytes):
        text = raw.decode("utf-8", errors="ignore")
    else:
        text = raw

    if not text:
        return None

    replaced = text.replace("\\", "/")
    is_abs_drive = len(replaced) >= 3 and replaced[1] == ":" and replaced[2] == "/"
    if is_abs_drive or replaced.startswith("//"):
        normed = os.path.normpath(replaced).replace("\\", "/").lower()
    else:
        try:
            normed = os.path.abspath(replaced).replace("\\", "/").lower()
        except (OSError, ValueError):
            normed = replaced.lower()
    return normed


def _iter_event_texts(args: tuple[Any, ...]) -> list[str]:
    texts: list[str] = []
    for arg in args:
        if isinstance(arg, (list, tuple)):
            for item in arg:
                t = _norm_candidate_text(item)
                if t:
                    texts.append(t)
        else:
            t = _norm_candidate_text(arg)
            if t:
                texts.append(t)
    return texts


def _r5_audit_hook(event: str, args: tuple[Any, ...]) -> None:
    if event not in _AUDITED_PATH_EVENTS:
        return
    for text in _iter_event_texts(args):
        if REAL_GAME_DIR_NORM in text:
            raise PermissionError(
                f"R5 SAFETY VIOLATION: blocked '{event}' touching protected real game directory: {text}"
            )


def _assert_r5_safe_path(op: str, value: Any) -> None:
    text = _norm_candidate_text(value)
    if text and REAL_GAME_DIR_NORM in text:
        raise AssertionError(
            f"R5 SAFETY VIOLATION: blocked '{op}' touching protected real game directory: {text}"
        )


@pytest.fixture(scope="session", autouse=True)
def r5_real_game_guard(tmp_path_factory: pytest.TempPathFactory) -> Any:
    global _R5_HOOK_INSTALLED
    basetemp_norm = str(tmp_path_factory.getbasetemp()).replace("\\", "/").lower()
    assert REAL_GAME_DIR_NORM not in basetemp_norm, (
        f"R5 violation: pytest basetemp {basetemp_norm} overlaps real game dir"
    )
    if not _R5_HOOK_INSTALLED:
        sys.addaudithook(_r5_audit_hook)
        _R5_HOOK_INSTALLED = True

    orig_os_stat = os.stat
    orig_os_lstat = os.lstat
    orig_os_link = os.link
    orig_os_path_exists = os.path.exists
    orig_os_path_isfile = os.path.isfile
    orig_os_path_isdir = os.path.isdir
    orig_os_path_lexists = os.path.lexists
    orig_os_path_islink = os.path.islink
    orig_path_exists = Path.exists
    orig_path_is_file = Path.is_file
    orig_path_is_dir = Path.is_dir

    @functools.wraps(orig_os_stat)
    def guarded_os_stat(path: Any, *args: Any, **kwargs: Any) -> Any:
        _assert_r5_safe_path("os.stat", path)
        return orig_os_stat(path, *args, **kwargs)

    @functools.wraps(orig_os_lstat)
    def guarded_os_lstat(path: Any, *args: Any, **kwargs: Any) -> Any:
        _assert_r5_safe_path("os.lstat", path)
        return orig_os_lstat(path, *args, **kwargs)

    @functools.wraps(orig_os_link)
    def guarded_os_link(src: Any, dst: Any, *args: Any, **kwargs: Any) -> Any:
        _assert_r5_safe_path("os.link", src)
        _assert_r5_safe_path("os.link", dst)
        return orig_os_link(src, dst, *args, **kwargs)

    def _wrap_os_path_pred(op: str, orig: Callable[[Any], bool]) -> Callable[[Any], bool]:
        @functools.wraps(orig)
        def _guarded(path: Any) -> bool:
            _assert_r5_safe_path(op, path)
            return orig(path)

        return _guarded

    @functools.wraps(orig_path_exists)
    def guarded_path_exists(self: Path, *args: Any, **kwargs: Any) -> bool:
        _assert_r5_safe_path("Path.exists", self)
        return orig_path_exists(self, *args, **kwargs)

    @functools.wraps(orig_path_is_file)
    def guarded_path_is_file(self: Path, *args: Any, **kwargs: Any) -> bool:
        _assert_r5_safe_path("Path.is_file", self)
        return orig_path_is_file(self, *args, **kwargs)

    @functools.wraps(orig_path_is_dir)
    def guarded_path_is_dir(self: Path, *args: Any, **kwargs: Any) -> bool:
        _assert_r5_safe_path("Path.is_dir", self)
        return orig_path_is_dir(self, *args, **kwargs)

    os.stat = guarded_os_stat
    os.lstat = guarded_os_lstat
    os.link = guarded_os_link
    os.path.exists = _wrap_os_path_pred("os.path.exists", orig_os_path_exists)
    os.path.isfile = _wrap_os_path_pred("os.path.isfile", orig_os_path_isfile)
    os.path.isdir = _wrap_os_path_pred("os.path.isdir", orig_os_path_isdir)
    os.path.lexists = _wrap_os_path_pred("os.path.lexists", orig_os_path_lexists)
    os.path.islink = _wrap_os_path_pred("os.path.islink", orig_os_path_islink)
    Path.exists = guarded_path_exists  # type: ignore[method-assign]
    Path.is_file = guarded_path_is_file  # type: ignore[method-assign]
    Path.is_dir = guarded_path_is_dir  # type: ignore[method-assign]
    try:
        yield
    finally:
        os.stat = orig_os_stat
        os.lstat = orig_os_lstat
        os.link = orig_os_link
        os.path.exists = orig_os_path_exists
        os.path.isfile = orig_os_path_isfile
        os.path.isdir = orig_os_path_isdir
        os.path.lexists = orig_os_path_lexists
        os.path.islink = orig_os_path_islink
        Path.exists = orig_path_exists  # type: ignore[method-assign]
        Path.is_file = orig_path_is_file  # type: ignore[method-assign]
        Path.is_dir = orig_path_is_dir  # type: ignore[method-assign]


class _MockHKey:
    def __init__(self, root: int, subkey: str) -> None:
        self.root = root
        self.subkey = subkey
        self.closed = False

    def Close(self) -> None:
        self.closed = True

    def __enter__(self) -> _MockHKey:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.Close()


class MockWinreg:
    HKEY_CLASSES_ROOT = 0x80000000
    HKEY_CURRENT_USER = 0x80000001
    HKEY_LOCAL_MACHINE = 0x80000002
    HKEY_USERS = 0x80000003

    KEY_QUERY_VALUE = 0x0001
    KEY_SET_VALUE = 0x0002
    KEY_CREATE_SUB_KEY = 0x0004
    KEY_ENUMERATE_SUB_KEYS = 0x0008
    KEY_READ = 0x20019
    KEY_WRITE = 0x20006
    KEY_ALL_ACCESS = 0xF003F
    KEY_WOW64_64KEY = 0x0100
    KEY_WOW64_32KEY = 0x0200

    REG_NONE = 0
    REG_SZ = 1
    REG_EXPAND_SZ = 2
    REG_BINARY = 3
    REG_DWORD = 4
    REG_MULTI_SZ = 7

    def __init__(self) -> None:
        self.keys: dict[tuple[int, str], dict[str, tuple[int, Any]]] = {}
        self._display_names: dict[tuple[int, str], str] = {}
        self._value_names: dict[tuple[int, str], dict[str, str]] = {}

    @staticmethod
    def _norm_subkey(subkey: str) -> str:
        parts = [p for p in subkey.replace("/", "\\").split("\\") if p]
        return "\\".join(parts).lower()

    def _ensure_key_path(self, root: int, disp_path: str) -> str:
        parts = [p for p in disp_path.replace("/", "\\").split("\\") if p]
        if not parts:
            self.keys.setdefault((root, ""), {})
            self._display_names.setdefault((root, ""), "")
            self._value_names.setdefault((root, ""), {})
            return ""
        acc_disp = ""
        acc_norm = ""
        for part in parts:
            acc_disp = f"{acc_disp}\\{part}" if acc_disp else part
            acc_norm = acc_disp.lower()
            self.keys.setdefault((root, acc_norm), {})
            self._display_names.setdefault((root, acc_norm), acc_disp)
            self._value_names.setdefault((root, acc_norm), {})
        return acc_norm

    def _resolve_target(self, key: Any, sub_key: str | None) -> tuple[int, str, str]:
        if isinstance(key, _MockHKey):
            root = key.root
            base = key.subkey
            base_disp = self._display_names.get((root, base), base)
        else:
            root = int(key)
            base = ""
            base_disp = ""

        if sub_key:
            clean_sub = "\\".join(p for p in sub_key.replace("/", "\\").split("\\") if p)
            full_disp = f"{base_disp}\\{clean_sub}" if (base_disp and clean_sub) else (clean_sub or base_disp)
        else:
            full_disp = base_disp

        return root, self._norm_subkey(full_disp), full_disp

    def set_value(self, root: int, subkey: str, name: str, reg_type: int, value: Any) -> None:
        norm = self._ensure_key_path(root, subkey)
        bucket = self.keys[root, norm]
        names = self._value_names[root, norm]
        name_norm = name.lower()
        bucket[name_norm] = (reg_type, value)
        names[name_norm] = name

    def get_value(self, root: int, subkey: str, name: str) -> tuple[int, Any]:
        norm = self._norm_subkey(subkey)
        bucket = self.keys.get((root, norm))
        if bucket is None or name.lower() not in bucket:
            raise FileNotFoundError(2, "The system cannot find the file specified")
        return bucket[name.lower()]

    def CreateKey(self, key: Any, sub_key: str | None) -> _MockHKey:
        root, _, disp = self._resolve_target(key, sub_key)
        norm = self._ensure_key_path(root, disp)
        return _MockHKey(root, norm)

    def CreateKeyEx(
        self, key: Any, sub_key: str | None, reserved: int = 0, access: int = KEY_WRITE
    ) -> _MockHKey:
        return self.CreateKey(key, sub_key)

    def OpenKey(
        self, key: Any, sub_key: str | None = "", reserved: int = 0, access: int = KEY_READ
    ) -> _MockHKey:
        root, norm, _ = self._resolve_target(key, sub_key)
        if (root, norm) not in self.keys:
            raise FileNotFoundError(2, "The system cannot find the file specified")
        return _MockHKey(root, norm)

    def OpenKeyEx(
        self, key: Any, sub_key: str | None = "", reserved: int = 0, access: int = KEY_READ
    ) -> _MockHKey:
        return self.OpenKey(key, sub_key, reserved, access)

    def CloseKey(self, hkey: Any) -> None:
        if isinstance(hkey, _MockHKey):
            hkey.Close()

    def SetValueEx(
        self, key: _MockHKey, value_name: str | None, reserved: int, reg_type: int, value: Any
    ) -> None:
        name = value_name or ""
        bucket = self.keys.setdefault((key.root, key.subkey), {})
        names = self._value_names.setdefault((key.root, key.subkey), {})
        name_norm = name.lower()
        bucket[name_norm] = (reg_type, value)
        names[name_norm] = name

    def QueryValueEx(self, key: _MockHKey, value_name: str | None) -> tuple[Any, int]:
        name = (value_name or "").lower()
        bucket = self.keys.get((key.root, key.subkey))
        if bucket is None or name not in bucket:
            raise FileNotFoundError(2, "The system cannot find the file specified")
        reg_type, value = bucket[name]
        return value, reg_type

    def DeleteValue(self, key: _MockHKey, value_name: str | None) -> None:
        name = (value_name or "").lower()
        bucket = self.keys.get((key.root, key.subkey))
        if bucket is None or name not in bucket:
            raise FileNotFoundError(2, "The system cannot find the file specified")
        del bucket[name]
        self._value_names.get((key.root, key.subkey), {}).pop(name, None)

    def DeleteKey(self, key: Any, sub_key: str) -> None:
        root, norm, _ = self._resolve_target(key, sub_key)
        if (root, norm) not in self.keys:
            raise FileNotFoundError(2, "The system cannot find the file specified")
        del self.keys[(root, norm)]
        self._display_names.pop((root, norm), None)
        self._value_names.pop((root, norm), None)

    def _direct_children(self, root: int, parent_norm: str) -> list[str]:
        prefix = f"{parent_norm}\\" if parent_norm else ""
        children: list[str] = []
        seen: set[str] = set()
        for r, sk in self.keys:
            if r != root or not sk.startswith(prefix) or sk == parent_norm:
                continue
            rest = sk[len(prefix) :]
            if "\\" in rest or not rest:
                continue
            if rest not in seen:
                seen.add(rest)
                disp = self._display_names.get((r, sk), sk)
                children.append(disp.split("\\")[-1])
        return children

    def EnumKey(self, key: _MockHKey, index: int) -> str:
        children = self._direct_children(key.root, key.subkey)
        if index < 0 or index >= len(children):
            raise OSError(259, "No more data is available")
        return children[index]

    def EnumValue(self, key: _MockHKey, index: int) -> tuple[str, Any, int]:
        bucket = self.keys.get((key.root, key.subkey), {})
        items = list(bucket.items())
        if index < 0 or index >= len(items):
            raise OSError(259, "No more data is available")
        name_norm, (reg_type, value) = items[index]
        disp_name = self._value_names.get((key.root, key.subkey), {}).get(name_norm, name_norm)
        return disp_name, value, reg_type

    def QueryInfoKey(self, key: _MockHKey) -> tuple[int, int, int]:
        children = self._direct_children(key.root, key.subkey)
        values = self.keys.get((key.root, key.subkey), {})
        return len(children), len(values), 0


@pytest.fixture
def isolate_winreg(monkeypatch: pytest.MonkeyPatch) -> MockWinreg:
    import winreg as real_winreg

    mock_reg = MockWinreg()
    mock_module = types.ModuleType("winreg")
    for attr in (
        "HKEY_CLASSES_ROOT",
        "HKEY_CURRENT_USER",
        "HKEY_LOCAL_MACHINE",
        "HKEY_USERS",
        "KEY_QUERY_VALUE",
        "KEY_SET_VALUE",
        "KEY_CREATE_SUB_KEY",
        "KEY_ENUMERATE_SUB_KEYS",
        "KEY_READ",
        "KEY_WRITE",
        "KEY_ALL_ACCESS",
        "KEY_WOW64_64KEY",
        "KEY_WOW64_32KEY",
        "REG_NONE",
        "REG_SZ",
        "REG_EXPAND_SZ",
        "REG_BINARY",
        "REG_DWORD",
        "REG_MULTI_SZ",
        "CreateKey",
        "CreateKeyEx",
        "OpenKey",
        "OpenKeyEx",
        "CloseKey",
        "SetValueEx",
        "QueryValueEx",
        "DeleteValue",
        "DeleteKey",
        "EnumKey",
        "EnumValue",
        "QueryInfoKey",
    ):
        val = getattr(mock_reg, attr)
        setattr(mock_module, attr, val)
        monkeypatch.setattr(real_winreg, attr, val, raising=False)

    monkeypatch.setitem(sys.modules, "winreg", mock_module)
    for mod_name in ("dpmm.core.game_detect", "dpmm.core.graphics_stack"):
        loaded = sys.modules.get(mod_name)
        if loaded is not None and hasattr(loaded, "winreg"):
            monkeypatch.setattr(loaded, "winreg", mock_module, raising=False)
    return mock_reg


@pytest.fixture(scope="session")
def qapp() -> Any:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app
    app.processEvents()


def _build_ui_xmls() -> dict[str, str]:
    main_window_ui = """<?xml version="1.0" encoding="UTF-8"?>
<ui version="4.0">
 <class>mainWindow</class>
 <widget class="QMainWindow" name="mainWindow">
  <property name="windowTitle"><string>Deadly Premonition Mod Manager</string></property>
  <widget class="QWidget" name="centralWidget">
   <layout class="QHBoxLayout" name="rootLayout">
    <item>
     <widget class="QWidget" name="sidebarWidget">
      <layout class="QVBoxLayout" name="sidebarLayout">
       <item><widget class="QPushButton" name="navMyModsBtn"><property name="text"><string>My Mods</string></property></widget></item>
       <item><widget class="QPushButton" name="navBrowseModsBtn"><property name="text"><string>Browse Mods</string></property></widget></item>
       <item><widget class="QPushButton" name="openSetupBtn"><property name="text"><string>Setup</string></property></widget></item>
       <item><widget class="QPushButton" name="openSaveManagerBtn"><property name="text"><string>Save Backup Manager</string></property></widget></item>
      </layout>
     </widget>
    </item>
    <item>
     <widget class="QWidget" name="contentArea">
      <layout class="QVBoxLayout" name="contentLayout">
       <item>
        <widget class="QStackedWidget" name="pageStack">
         <widget class="QWidget" name="myModsPage">
          <layout class="QVBoxLayout" name="myModsLayout">
           <item><widget class="QLabel" name="conflictBannerLabel"><property name="text"><string/></property></widget></item>
           <item><widget class="QListWidget" name="modsListWidget"/></item>
           <item><widget class="QPushButton" name="importModBtn"><property name="text"><string>Import Mod</string></property></widget></item>
           <item><widget class="QPushButton" name="moveUpBtn"><property name="text"><string>Move Up</string></property></widget></item>
           <item><widget class="QPushButton" name="moveDownBtn"><property name="text"><string>Move Down</string></property></widget></item>
           <item><widget class="QPushButton" name="restoreVanillaBtn"><property name="text"><string>Restore Vanilla</string></property></widget></item>
           <item><widget class="QPushButton" name="launchGameBtn"><property name="text"><string>Launch Game</string></property></widget></item>
          </layout>
         </widget>
         <widget class="QWidget" name="browseModsPage">
          <layout class="QVBoxLayout" name="browseModsLayout">
           <item><widget class="QListWidget" name="catalogListWidget"/></item>
           <item><widget class="QPushButton" name="refreshCatalogBtn"><property name="text"><string>Refresh Catalog</string></property></widget></item>
          </layout>
         </widget>
        </widget>
       </item>
       <item><widget class="QLabel" name="statusLabel"><property name="text"><string>Ready</string></property></widget></item>
      </layout>
     </widget>
    </item>
   </layout>
  </widget>
 </widget>
 <resources/>
 <connections/>
</ui>
"""

    setup_dialog_ui = """<?xml version="1.0" encoding="UTF-8"?>
<ui version="4.0">
 <class>setupDialog</class>
 <widget class="QDialog" name="setupDialog">
  <property name="windowTitle"><string>First-Launch Setup</string></property>
  <layout class="QVBoxLayout" name="setupLayout">
   <item><widget class="QLineEdit" name="gameDirEdit"/></item>
   <item><widget class="QPushButton" name="browseGameDirBtn"><property name="text"><string>Browse...</string></property></widget></item>
   <item><widget class="QPushButton" name="autoDetectBtn"><property name="text"><string>Auto-Detect</string></property></widget></item>
   <item><widget class="QLabel" name="asiStatusLabel"><property name="text"><string>ASI Loader: Not Installed</string></property></widget></item>
   <item><widget class="QPushButton" name="installAsiBtn"><property name="text"><string>Install ASI Loader</string></property></widget></item>
   <item><widget class="QLabel" name="patchStatusLabel"><property name="text"><string>4GB Patch: Unpatched</string></property></widget></item>
   <item><widget class="QPushButton" name="applyPatchBtn"><property name="text"><string>Apply 4GB Patch</string></property></widget></item>
   <item><widget class="QPushButton" name="revertPatchBtn"><property name="text"><string>Revert 4GB Patch</string></property></widget></item>
   <item><widget class="QLabel" name="reshadeStatusLabel"><property name="text"><string>ReShade: Not Detected</string></property></widget></item>
   <item><widget class="QPushButton" name="detectReshadeBtn"><property name="text"><string>Install ReShade</string></property></widget></item>
   <item><widget class="QCheckBox" name="reshadeEnableCheck"><property name="text"><string>Enable ReShade</string></property></widget></item>
   <item><widget class="QRadioButton" name="apiDx9Radio"><property name="text"><string>DirectX 9</string></property></widget></item>
   <item><widget class="QRadioButton" name="apiVulkanRadio"><property name="text"><string>Vulkan (DXVK)</string></property></widget></item>
   <item><widget class="QCheckBox" name="hkcuVulkanCheck"><property name="text"><string>Register HKCU Vulkan Layer</string></property></widget></item>
   <item><widget class="QPushButton" name="applyGraphicsBtn"><property name="text"><string>Apply Graphics API</string></property></widget></item>
   <item><widget class="QPushButton" name="closeBtn"><property name="text"><string>Close</string></property></widget></item>
  </layout>
 </widget>
 <resources/>
 <connections/>
</ui>
"""

    ini_settings_dialog_ui = """<?xml version="1.0" encoding="UTF-8"?>
<ui version="4.0">
 <class>iniSettingsDialog</class>
 <widget class="QDialog" name="iniSettingsDialog">
  <property name="windowTitle"><string>Mod INI Settings</string></property>
  <layout class="QVBoxLayout" name="iniLayout">
   <item><widget class="QComboBox" name="iniSelectorCombo"/></item>
   <item>
    <widget class="QScrollArea" name="settingsScrollArea">
     <property name="widgetResizable"><bool>true</bool></property>
     <widget class="QWidget" name="settingsFormContainer"/>
    </widget>
   </item>
   <item><widget class="QPushButton" name="saveIniBtn"><property name="text"><string>Save</string></property></widget></item>
   <item><widget class="QPushButton" name="resetDefaultBtn"><property name="text"><string>Reset to Default</string></property></widget></item>
   <item><widget class="QPushButton" name="closeBtn"><property name="text"><string>Close</string></property></widget></item>
  </layout>
 </widget>
 <resources/>
 <connections/>
</ui>
"""

    save_manager_dialog_ui = """<?xml version="1.0" encoding="UTF-8"?>
<ui version="4.0">
 <class>saveManagerDialog</class>
 <widget class="QDialog" name="saveManagerDialog">
  <property name="windowTitle"><string>Save Backup Manager</string></property>
  <layout class="QVBoxLayout" name="saveLayout">
   <item><widget class="QLabel" name="saveStatusLabel"><property name="text"><string>Ready</string></property></widget></item>
   <item><widget class="QTableWidget" name="backupsTable"/></item>
   <item><widget class="QLineEdit" name="backupLabelEdit"/></item>
   <item><widget class="QPushButton" name="createBackupBtn"><property name="text"><string>Create Backup</string></property></widget></item>
   <item><widget class="QPushButton" name="restoreBackupBtn"><property name="text"><string>Restore Selected</string></property></widget></item>
   <item><widget class="QPushButton" name="deleteBackupBtn"><property name="text"><string>Delete Selected</string></property></widget></item>
   <item><widget class="QPushButton" name="closeBtn"><property name="text"><string>Close</string></property></widget></item>
  </layout>
 </widget>
 <resources/>
 <connections/>
</ui>
"""

    setup_mod_dialog_ui = """<?xml version="1.0" encoding="UTF-8"?>
<ui version="4.0">
 <class>setupModDialog</class>
 <widget class="QDialog" name="setupModDialog">
  <property name="windowTitle"><string>Setup Mod</string></property>
  <layout class="QVBoxLayout" name="setupModLayout">
   <item><widget class="QRadioButton" name="localModeRadio"><property name="text"><string>Local</string></property><property name="checked"><bool>true</bool></property></widget></item>
   <item><widget class="QLineEdit" name="localPathEdit"/></item>
   <item><widget class="QPushButton" name="browseLocalBtn"><property name="text"><string>Browse...</string></property></widget></item>
   <item><widget class="QRadioButton" name="githubModeRadio"><property name="text"><string>GitHub</string></property></widget></item>
   <item><widget class="QLineEdit" name="githubUrlEdit"/></item>
   <item><widget class="QLabel" name="githubHintLabel"><property name="text"><string/></property></widget></item>
   <item><widget class="QPushButton" name="installModBtn"><property name="text"><string>Install Mod</string></property></widget></item>
   <item><widget class="QPushButton" name="cancelBtn"><property name="text"><string>Cancel</string></property></widget></item>
  </layout>
 </widget>
 <resources/>
 <connections/>
</ui>
"""

    return {
        "main_window.ui": main_window_ui,
        "setup_dialog.ui": setup_dialog_ui,
        "setup_mod_dialog.ui": setup_mod_dialog_ui,
        "ini_settings_dialog.ui": ini_settings_dialog_ui,
        "save_manager_dialog.ui": save_manager_dialog_ui,
    }


def _build_zachfix_schema_21() -> dict[str, Any]:
    sections_spec: list[tuple[str, dict[str, dict[str, Any]]]] = [
        ("Display", {
            "WindowMode": {"type": "enum", "choices": ["0", "1", "2"], "default": "1", "tooltip": "0=Fullscreen, 1=Borderless, 2=Windowed"},
            "Width": {"type": "int", "default": "1920", "tooltip": "Output horizontal resolution"},
            "Height": {"type": "int", "default": "1080", "tooltip": "Output vertical resolution"},
        }),
        ("Rendering", {
            "RenderWidth": {"type": "int", "default": "1920", "tooltip": "Internal rendering width"},
            "RenderHeight": {"type": "int", "default": "1080", "tooltip": "Internal rendering height"},
        }),
        ("Framerate", {
            "TargetFPS": {"type": "enum", "choices": ["30", "60", "120", "0"], "default": "60", "tooltip": "Frame rate cap"},
        }),
        ("Shadows", {
            "ShadowQuality": {"type": "enum", "choices": ["Low", "Medium", "High", "Ultra"], "default": "High", "tooltip": "Dynamic shadow map resolution"},
        }),
        ("Textures", {
            "EnableOverride": {"type": "bool", "choices": ["0", "1"], "default": "1", "tooltip": "Enable ZachFix/textures/override"},
        }),
        ("AntiAliasing", {
            "Mode": {"type": "enum", "choices": ["None", "FXAA", "SMAA"], "default": "SMAA", "tooltip": "Anti-aliasing mode"},
        }),
        ("AmbientOcclusion", {
            "Strength": {"type": "enum", "choices": ["Off", "Low", "Medium", "High"], "default": "Medium", "tooltip": "SSAO intensity"},
        }),
        ("DepthOfField", {
            "Enabled": {"type": "bool", "choices": ["0", "1"], "default": "1", "tooltip": "Toggle depth of field"},
        }),
        ("Reflections", {
            "Quality": {"type": "enum", "choices": ["Low", "Medium", "High"], "default": "High", "tooltip": "Planar reflection quality"},
        }),
        ("HUD", {
            "Scale": {"type": "enum", "choices": ["Auto", "100%", "125%", "150%"], "default": "Auto", "tooltip": "HUD scaling preset"},
        }),
        ("Audio", {
            "FixVoiceSync": {"type": "bool", "choices": ["0", "1"], "default": "1", "tooltip": "Fix cutscene audio desync"},
        }),
        ("Input", {
            "RawMouseInput": {"type": "bool", "choices": ["0", "1"], "default": "1", "tooltip": "Use raw mouse polling"},
        }),
        ("Controller", {
            "ButtonPrompts": {"type": "enum", "choices": ["Auto", "Xbox", "PlayStation", "Keyboard"], "default": "Auto", "tooltip": "In-game prompt icons"},
        }),
        ("Camera", {
            "FOV": {"type": "int", "default": "75", "tooltip": "Camera field of view"},
        }),
        ("Lighting", {
            "Bloom": {"type": "bool", "choices": ["0", "1"], "default": "1", "tooltip": "Enable bloom post-processing"},
        }),
        ("Rain", {
            "RainIntensity": {"type": "enum", "choices": ["Vanilla", "Enhanced"], "default": "Enhanced", "tooltip": "Greenvale rain shader mode"},
        }),
        ("Driving", {
            "SteeringSensitivity": {"type": "int", "default": "5", "tooltip": "Vehicle steering sensitivity"},
        }),
        ("CrashFixes", {
            "ChapterFix": {"type": "bool", "choices": ["0", "1"], "default": "1", "tooltip": "Mitigate known chapter transition crashes"},
        }),
        ("Window", {
            "PauseOnFocusLoss": {"type": "bool", "choices": ["0", "1"], "default": "0", "tooltip": "Pause game when window loses focus"},
        }),
        ("Logging", {
            "LogLevel": {"type": "enum", "choices": ["Off", "Error", "Info", "Debug"], "default": "Error", "tooltip": "ZachFix log verbosity"},
        }),
        ("Misc", {
            "SkipIntro": {"type": "bool", "choices": ["0", "1"], "default": "1", "tooltip": "Skip startup logos"},
        }),
    ]
    return {
        "version": 1,
        "sections": {name: {"keys": keys} for name, keys in sections_spec},
    }


@pytest.fixture
def e2e_resource_root(tmp_path: Path) -> Path:
    res = tmp_path / "resource_root"
    (res / "ui").mkdir(parents=True, exist_ok=True)
    (res / "themes").mkdir(parents=True, exist_ok=True)
    (res / "assets").mkdir(parents=True, exist_ok=True)

    for filename, content in _build_ui_xmls().items():
        (res / "ui" / filename).write_text(content, encoding="utf-8")

    (res / "themes" / "default.qss").write_text(
        "QMainWindow { background-color: #1e1e24; color: #f0f0f0; }\n"
        "QPushButton { background-color: #2d2d38; color: #f0f0f0; padding: 6px; }\n",
        encoding="utf-8",
    )

    (res / "assets" / "catalog.json").write_text(
        json.dumps(
            [
                {
                    "id": "zachfix",
                    "name": "ZachFix",
                    "repo": "h714je/ZachFix",
                    "version": "1.5",
                    "description": "Community fix for Deadly Premonition: The Director's Cut.",
                    "author": "h714je",
                }
            ],
            indent=2,
        ),
        encoding="utf-8",
    )

    (res / "assets" / "zachfix_schema.json").write_text(
        json.dumps(_build_zachfix_schema_21(), indent=2),
        encoding="utf-8",
    )
    return res


@pytest.fixture
def e2e_paths(tmp_path: Path, e2e_resource_root: Path) -> Any:
    from dpmm.paths import AppPaths

    paths = AppPaths.from_root(tmp_path / "app_root", resource_root=e2e_resource_root)
    paths.ensure_dirs()
    return paths


class PEHelpers:
    @staticmethod
    def checksum_oracle(data: bytes, pe_off: int) -> int:
        buf = bytearray(data)
        if len(buf) % 2 == 1:
            buf.append(0)
        checksum = 0
        for i in range(0, len(buf), 2):
            if i == pe_off + 88 or i == pe_off + 90:
                continue
            word = buf[i] | (buf[i + 1] << 8)
            checksum += word
            checksum = (checksum & 0xFFFF) + (checksum >> 16)
        checksum = (checksum & 0xFFFF) + (checksum >> 16)
        return (checksum + len(data)) & 0xFFFFFFFF

    @classmethod
    def build_minimal_pe32(
        cls,
        laa: bool = False,
        pe_off: int = 0x80,
        is_pe64: bool = False,
    ) -> bytes:
        total_size = max(0x400, pe_off + 0x200)
        if total_size % 2 == 1:
            total_size += 1
        data = bytearray(total_size)

        data[0:2] = b"MZ"
        struct.pack_into("<I", data, 0x3C, pe_off)
        data[pe_off : pe_off + 4] = b"PE\x00\x00"

        machine = 0x8664 if is_pe64 else 0x014C
        opt_size = 0x00F0 if is_pe64 else 0x00E0
        characteristics = (0x0002 if is_pe64 else 0x0102) | (0x0020 if laa else 0)

        struct.pack_into("<HH", data, pe_off + 4, machine, 1)
        struct.pack_into("<HH", data, pe_off + 20, opt_size, characteristics)

        magic = 0x020B if is_pe64 else 0x010B
        struct.pack_into("<H", data, pe_off + 24, magic)
        struct.pack_into("<II", data, pe_off + 56, 0x1000, 0x200)
        struct.pack_into("<II", data, pe_off + 80, 0x2000, 0x200)

        sec_off = pe_off + 24 + opt_size
        data[sec_off : sec_off + 8] = b".text\x00\x00\x00"
        struct.pack_into("<IIII", data, sec_off + 8, 0x200, 0x1000, 0x200, 0x200)
        struct.pack_into("<I", data, sec_off + 36, 0x60000020)

        text_off = min(0x200, len(data) - 4)
        if text_off > sec_off + 40:
            data[text_off : text_off + 4] = b"\xC3\x90\x90\x90"

        chk = cls.checksum_oracle(bytes(data), pe_off)
        struct.pack_into("<I", data, pe_off + 88, chk)
        return bytes(data)


@pytest.fixture
def pe_helpers() -> PEHelpers:
    return PEHelpers()


@pytest.fixture
def fake_game_dir(tmp_path: Path, pe_helpers: PEHelpers) -> Path:
    game_dir = tmp_path / "fake_game"
    (game_dir / "savedata").mkdir(parents=True, exist_ok=True)
    (game_dir / "updata").mkdir(parents=True, exist_ok=True)
    (game_dir / "scripts").mkdir(parents=True, exist_ok=True)

    (game_dir / "DP.exe").write_bytes(pe_helpers.build_minimal_pe32(laa=False))
    (game_dir / "savedata" / "dp.sav").write_bytes(b"DPSAV1" + bytes(range(256)))
    (game_dir / "updata" / "common.bin").write_bytes(b"VANILLA_COMMON_BIN")
    (game_dir / "scripts" / "vanilla_hook.ini").write_bytes(
        b"; vanilla hook config\n[Core]\nEnabled=1\n"
    )
    (game_dir / "ZachFix.ini").write_bytes(
        b"; vanilla zachfix\n[Display]\nWidth=1280\nHeight=720\n"
    )
    return game_dir


@dataclass
class E2EEnv:
    paths: Any
    game_dir: Path
    cfg: Any


@pytest.fixture
def e2e_env(e2e_paths: Any, fake_game_dir: Path) -> E2EEnv:
    from dpmm.config import ManagerConfig, save_config

    cfg = ManagerConfig(game_dir=str(fake_game_dir), first_run_completed=True)
    save_config(e2e_paths.config_file, cfg)
    return E2EEnv(paths=e2e_paths, game_dir=fake_game_dir, cfg=cfg)


class ArchiveBuilder:
    def __init__(self, base_dir: Path) -> None:
        self.base_dir = base_dir
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self._stage_seq = 0

    @staticmethod
    def _to_bytes(val: bytes | str) -> bytes:
        return val.encode("utf-8") if isinstance(val, str) else val

    def make_zip(
        self,
        filename: str,
        entries: dict[str, bytes | str],
        symlinks: dict[str, str] | None = None,
    ) -> Path:
        out = self.base_dir / filename
        out.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for name, payload in entries.items():
                info = zipfile.ZipInfo(name)
                zf.writestr(info, self._to_bytes(payload))
            for link_name, target in (symlinks or {}).items():
                info = zipfile.ZipInfo(link_name)
                info.create_system = 3
                info.external_attr = (stat.S_IFLNK | 0o777) << 16
                zf.writestr(info, target.encode("utf-8"))
        return out

    def make_tar_gz(
        self,
        filename: str,
        entries: dict[str, bytes | str],
        symlinks: dict[str, str] | None = None,
        hardlinks: dict[str, str] | None = None,
    ) -> Path:
        out = self.base_dir / filename
        out.parent.mkdir(parents=True, exist_ok=True)
        with tarfile.open(out, "w:gz") as tf:
            for name, payload in entries.items():
                raw = self._to_bytes(payload)
                info = tarfile.TarInfo(name)
                info.size = len(raw)
                info.mode = 0o644
                tf.addfile(info, io.BytesIO(raw))
            for link_name, target in (symlinks or {}).items():
                info = tarfile.TarInfo(link_name)
                info.type = tarfile.SYMTYPE
                info.linkname = target
                tf.addfile(info)
            for link_name, target in (hardlinks or {}).items():
                info = tarfile.TarInfo(link_name)
                info.type = tarfile.LNKTYPE
                info.linkname = target
                tf.addfile(info)
        return out

    def make_7z(self, filename: str, entries: dict[str, bytes | str]) -> Path:
        import py7zr

        out = self.base_dir / filename
        out.parent.mkdir(parents=True, exist_ok=True)
        self._stage_seq += 1
        stage = self.base_dir / f"_7z_stage_{self._stage_seq}"
        stage.mkdir(parents=True, exist_ok=True)
        for rel, payload in entries.items():
            target = stage / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(self._to_bytes(payload))

        with py7zr.SevenZipFile(out, "w") as szf:
            for rel in entries:
                szf.write(stage / rel, arcname=rel)
        return out

    def make_corrupt(
        self,
        filename: str,
        payload: bytes = b"NOT_AN_ARCHIVE_CORRUPT_DATA",
    ) -> Path:
        out = self.base_dir / filename
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(payload)
        return out

    def make_reshade_sfx_exe(
        self,
        filename: str = "ReShade_Setup_6.3.3.exe",
        include_json: bool = True,
    ) -> Path:
        out = self.base_dir / filename
        out.parent.mkdir(parents=True, exist_ok=True)
        zip_buf = io.BytesIO()
        with zipfile.ZipFile(zip_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("ReShade32.dll", b"MZ_RESHADE32_DLL_PAYLOAD")
            if include_json:
                zf.writestr(
                    "ReShade32.json",
                    json.dumps(
                        {
                            "file_format_version": "1.0.0",
                            "layer": {
                                "name": "VK_LAYER_reshade",
                                "type": "GLOBAL",
                                "library_path": ".\\ReShade32.dll",
                                "api_version": "1.3.0",
                            },
                        }
                    ),
                )
        stub = b"MZ" + b"\x90" * 126
        out.write_bytes(stub + zip_buf.getvalue())
        return out

    @staticmethod
    def dp_layout_entries(variant: str) -> dict[str, bytes]:
        if variant == "standard":
            return {
                "scripts/hud.asi": b"MZ_HUD_ASI",
                "scripts/hud.ini": b"; HUD settings\n[HUD]\nScale=100\n",
                "ZachFix/textures/override/AABBCCDD.dds": b"DDS_TEX_1",
                "updata/patch.bin": b"UPDATA_PATCH",
                "updata_eu/patch_eu.bin": b"UPDATA_EU_PATCH",
                "addon/voice.dat": b"ADDON_VOICE",
            }
        if variant == "single_wrapper":
            return {
                f"CoolMod_v1.0/{k}": v
                for k, v in ArchiveBuilder.dp_layout_entries("standard").items()
            }
        if variant == "loose_asi":
            return {
                "tweaks.asi": b"MZ_TWEAKS_ASI",
                "tweaks.ini": b"; Tweaks config\n[General]\nFastLoad=1\n",
                "readme.txt": b"Tweaks mod readme",
            }
        if variant == "root_zachfix":
            return {
                "ZachFix.asi": b"MZ_ZACHFIX_ASI",
                "ZachFix.ini": b"; ZachFix config\n[Display]\nWidth=1920\n",
            }
        if variant == "dpfix_and_hex_textures":
            return {
                "dpfix/tex_override/11223344.png": b"PNG_HEX_1",
                "DEADbeef.dds": b"DDS_HEX_2",
                "A1B2C3D4.tga": b"TGA_HEX_3",
                "00112233.bmp": b"BMP_HEX_4",
                "not_a_hex_texture.png": b"NON_HEX_PNG",
            }
        raise ValueError(f"Unknown DP layout variant: {variant!r}")


@pytest.fixture
def archive_builder(tmp_path: Path) -> ArchiveBuilder:
    return ArchiveBuilder(tmp_path / "archives")


class MockGitHubHTTP:
    def __init__(self, archive_builder: ArchiveBuilder, httpx_mod: Any) -> None:
        self._httpx = httpx_mod
        self.catalog_url = (
            "https://raw.githubusercontent.com/Behelit09/"
            "Deadly-Premonition-Mod-Manager/main/assets/catalog.json"
        )
        self.requests_log: list[tuple[str, str]] = []
        self._failures: list[tuple[str, Any]] = []
        self._custom_responses: list[tuple[str, tuple[int, bytes, dict[str, str]]]] = []

        asi_zip = archive_builder.make_zip(
            "_http_asi_loader.zip",
            {
                "winmm.dll": b"MZ_WINMM_ASI_LOADER",
                "dinput8.dll": b"MZ_DINPUT8_ASI_LOADER",
            },
        ).read_bytes()

        dxvk_tgz = archive_builder.make_tar_gz(
            "_http_dxvk.tar.gz",
            {
                "dxvk-2.4/x32/d3d9.dll": b"MZ_DXVK_X32_D3D9",
                "dxvk-2.4/x64/d3d9.dll": b"MZ_DXVK_X64_D3D9",
            },
        ).read_bytes()

        zachfix_zip = archive_builder.make_zip(
            "_http_zachfix.zip",
            {
                "ZachFix.asi": b"MZ_ZACHFIX_ASI",
                "ZachFix.ini": b"; ZachFix config\n[Display]\nWidth=1920\nHeight=1080\n",
            },
        ).read_bytes()

        self._routes: dict[str, tuple[int, bytes, dict[str, str]]] = {
            "https://api.github.com/repos/ThirteenAG/Ultimate-ASI-Loader/releases/latest": (
                200,
                json.dumps(
                    {
                        "tag_name": "v4.78",
                        "assets": [
                            {
                                "name": "Ultimate-ASI-Loader.zip",
                                "browser_download_url": (
                                    "https://github.com/ThirteenAG/Ultimate-ASI-Loader/"
                                    "releases/download/v4.78/Ultimate-ASI-Loader.zip"
                                ),
                            }
                        ],
                    }
                ).encode("utf-8"),
                {"content-type": "application/json"},
            ),
            "https://github.com/ThirteenAG/Ultimate-ASI-Loader/releases/download/v4.78/Ultimate-ASI-Loader.zip": (
                200,
                asi_zip,
                {"content-type": "application/zip"},
            ),
            "https://api.github.com/repos/doitsujin/dxvk/releases/latest": (
                200,
                json.dumps(
                    {
                        "tag_name": "v2.4",
                        "assets": [
                            {
                                "name": "dxvk-2.4.tar.gz",
                                "browser_download_url": (
                                    "https://github.com/doitsujin/dxvk/"
                                    "releases/download/v2.4/dxvk-2.4.tar.gz"
                                ),
                            }
                        ],
                    }
                ).encode("utf-8"),
                {"content-type": "application/json"},
            ),
            "https://github.com/doitsujin/dxvk/releases/download/v2.4/dxvk-2.4.tar.gz": (
                200,
                dxvk_tgz,
                {"content-type": "application/gzip"},
            ),
            "https://api.github.com/repos/h714je/ZachFix/releases/latest": (
                200,
                json.dumps(
                    {
                        "tag_name": "v1.5",
                        "assets": [
                            {
                                "name": "ZachFix.zip",
                                "browser_download_url": (
                                    "https://github.com/h714je/ZachFix/"
                                    "releases/download/v1.5/ZachFix.zip"
                                ),
                            }
                        ],
                    }
                ).encode("utf-8"),
                {"content-type": "application/json"},
            ),
            "https://github.com/h714je/ZachFix/releases/download/v1.5/ZachFix.zip": (
                200,
                zachfix_zip,
                {"content-type": "application/zip"},
            ),
            self.catalog_url: (
                200,
                json.dumps(
                    [
                        {
                            "id": "zachfix",
                            "name": "ZachFix",
                            "repo": "h714je/ZachFix",
                            "version": "1.5",
                            "description": "Community fix for Deadly Premonition: The Director's Cut.",
                            "author": "h714je",
                        }
                    ]
                ).encode("utf-8"),
                {"content-type": "application/json"},
            ),
        }

        transport = httpx_mod.MockTransport(self._handle_request)
        self.client = httpx_mod.Client(transport=transport)

    def set_failure(self, pattern: str, exc_or_status: int | Exception | type[Exception] | Callable[[Any], Any]) -> None:
        self._failures.append((pattern, exc_or_status))

    def set_custom_response(
        self,
        pattern: str,
        status_code: int,
        content: bytes | str,
        headers: dict[str, str] | None = None,
    ) -> None:
        raw = content.encode("utf-8") if isinstance(content, str) else content
        self._custom_responses.append((pattern, (status_code, raw, headers or {})))

    def clear_failures(self) -> None:
        self._failures.clear()
        self._custom_responses.clear()

    def _handle_request(self, request: Any) -> Any:
        url = str(request.url)
        self.requests_log.append((request.method, url))

        for pattern, exc_or_status in reversed(self._failures):
            if pattern in url or re.search(pattern, url):
                if isinstance(exc_or_status, Exception):
                    raise exc_or_status
                if isinstance(exc_or_status, type) and issubclass(exc_or_status, Exception):
                    raise exc_or_status(f"Injected failure for {url}")
                if callable(exc_or_status):
                    return exc_or_status(request)
                return self._httpx.Response(
                    status_code=int(exc_or_status),
                    json={"message": f"Mock failure {exc_or_status}"},
                    request=request,
                )

        for pattern, (status_code, body, headers) in reversed(self._custom_responses):
            if pattern in url or re.search(pattern, url):
                return self._httpx.Response(
                    status_code=status_code,
                    content=body,
                    headers=headers,
                    request=request,
                )

        if url in self._routes:
            status_code, body, headers = self._routes[url]
            return self._httpx.Response(
                status_code=status_code,
                content=body,
                headers=headers,
                request=request,
            )

        if url.endswith("catalog.json"):
            status_code, body, headers = self._routes[self.catalog_url]
            return self._httpx.Response(
                status_code=status_code,
                content=body,
                headers=headers,
                request=request,
            )

        return self._httpx.Response(
            status_code=404,
            json={"message": f"Unmocked URL: {url}"},
            request=request,
        )


@pytest.fixture
def mock_github_http(archive_builder: ArchiveBuilder) -> MockGitHubHTTP:
    import httpx

    mock_http = MockGitHubHTTP(archive_builder, httpx)
    try:
        yield mock_http
    finally:
        mock_http.client.close()


@pytest.fixture
def patch_default_game_scan(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    safe_empty_scan = tmp_path / "isolated_default_scan"
    safe_empty_scan.mkdir(parents=True, exist_ok=True)

    try:
        import dpmm.core.game_detect as game_detect
    except ImportError:
        return safe_empty_scan

    for attr_name in dir(game_detect):
        if attr_name.startswith("__"):
            continue
        val = getattr(game_detect, attr_name)
        if isinstance(val, Path):
            monkeypatch.setattr(game_detect, attr_name, safe_empty_scan, raising=False)
        elif isinstance(val, (list, tuple)) and all(isinstance(x, (Path, str)) for x in val):
            if any(
                "deadly premonition" in str(x).lower()
                or "steam" in str(x).lower()
                or "gog" in str(x).lower()
                or ":" in str(x)
                for x in val
            ):
                replacement: Any = [safe_empty_scan] if isinstance(val, list) else (safe_empty_scan,)
                monkeypatch.setattr(game_detect, attr_name, replacement, raising=False)

    return safe_empty_scan
