# UI Customization Guide

**Deadly Premonition Mod Manager** loads its interface layouts from Qt Designer `.ui` files and its styling from an external Qt Style Sheet (`themes/default.qss`) at runtime. You can customize layouts, spacing, colors, and fonts without editing any Python code or modifying the built-in templates.

---

## 1. Customizing `.ui` Layouts with Qt Designer

### Step 1: Launch Qt Designer
Run the included launcher from the Mod Manager folder:

```bat
launch_designer.bat
```

By default, `launch_designer.bat` opens `ui/main_window.ui` in `pyside6-designer.exe`. To open a specific dialog instead, pass its path as an argument:

```bat
launch_designer.bat ui\setup_dialog.ui
launch_designer.bat ui\setup_mod_dialog.ui
launch_designer.bat ui\log_dialog.ui
launch_designer.bat ui\ini_settings_dialog.ui
launch_designer.bat ui\save_manager_dialog.ui
```

Available built-in `.ui` files:
- `ui/main_window.ui` — Main window, sidebar navigation, **My Mods**, and **Browse Mods**
- `ui/setup_dialog.ui` — Setup Dialog (game folder, ASI Loader, 4GB patch, ReShade, ZachFix, Graphics API)
- `ui/setup_mod_dialog.ui` — Setup Mod Dialog (install from local archive or GitHub Releases URL)
- `ui/log_dialog.ui` — Live Game Log & Debug Monitor Dialog
- `ui/ini_settings_dialog.ui` — Mod INI Settings Dialog
- `ui/save_manager_dialog.ui` — Save Backup Manager Dialog

### Step 2: Save Your Changes to `ui_override/`
1. **Do not overwrite** files inside `ui/` directly — keep them intact as clean fallbacks.
2. Make your layout edits in Qt Designer (adjusting window sizes, margins, layouts, or button text).
3. Choose **File -> Save As...** and save the file into `ui_override/` with the **exact same filename**:
   - `ui_override/main_window.ui`
   - `ui_override/setup_dialog.ui`
   - `ui_override/setup_mod_dialog.ui`
   - `ui_override/log_dialog.ui`
   - `ui_override/ini_settings_dialog.ui`
   - `ui_override/save_manager_dialog.ui`
4. Keep every required `objectName` from the reference tables below and keep each widget's Qt class compatible (for example, keep buttons as `QPushButton` and labels as `QLabel`).
5. Restart **Deadly Premonition Mod Manager**. When a matching file exists in `ui_override/`, the manager automatically loads it instead of the built-in `ui/` file.

### Step 3: Revert a Layout Override
To restore the default layout for any window or dialog, delete its `.ui` file from `ui_override/` and restart the application.

---

## 2. Customizing the Theme (`themes/default.qss`)

All colors, borders, padding, and fonts are defined in `themes/default.qss`.

1. Open `themes/default.qss` in any text editor.
2. Style built-in widgets by class name and `#objectName`, for example:

```css
/* Customize the sidebar and Launch Game button */
QWidget#sidebarWidget {
    background-color: #10141a;
    border-right: 1px solid #2b3442;
}

QPushButton#launchGameBtn {
    background-color: #2f7a4d;
    border-color: #46a36a;
    font-weight: 600;
}

/* Dynamically generated mod/catalog row widgets (per-mod IDs use #<prefix>_<mod_id>, e.g. QPushButton#modSettingsBtn_zachfix) */
QListWidget#modsListWidget QCheckBox {
    spacing: 8px;
}

QListWidget#modsListWidget QLabel {
    font-weight: 600;
}

QListWidget#modsListWidget QPushButton,
QListWidget#catalogListWidget QPushButton {
    padding: 4px 10px;
}
```

3. Save `themes/default.qss`.
4. Restart **Deadly Premonition Mod Manager** to preview your updated theme and `.ui` changes.

> **Custom Background Artwork:** You can replace `media/DP2.webp` (or add `media/DP2.jpg` / `media/DP2.png` for the Main Window background) or `media/York_Character_Art-e1622018782835-327x1024.png` (Setup Dialog right-side artwork) in the `media/` folder beside the application.

---

## 3. Required `objectName` Reference

Every `objectName` listed below must remain present inside its `.ui` file so the Python controller can locate and bind controls at runtime.

### `ui/main_window.ui`

| `objectName` | Widget Class | Purpose |
|---|---|---|
| `mainWindow` | `QMainWindow` | Root main window |
| `sidebarWidget` | `QWidget` | Left navigation sidebar container |
| `navMyModsBtn` | `QPushButton` | Switch to **My Mods** page |
| `navBrowseModsBtn` | `QPushButton` | Switch to **Browse Mods** page |
| `openLogBtn` | `QPushButton` | Open the Live Game Log & Debug Monitor |
| `openSetupBtn` | `QPushButton` | Open the Setup Dialog |
| `openSaveManagerBtn` | `QPushButton` | Open the Save Backup Manager Dialog |
| `pageStack` | `QStackedWidget` | Container switching between pages |
| `myModsPage` | `QWidget` | **My Mods** page container |
| `browseModsPage` | `QWidget` | **Browse Mods** page container |
| `modsListWidget` | `QListWidget` | Installed mods list with load order |
| `importModBtn` | `QPushButton` | Open **Setup Mod** dialog (local archive or GitHub Releases) |
| `moveUpBtn` | `QPushButton` | Move selected mod up in load order |
| `moveDownBtn` | `QPushButton` | Move selected mod down in load order |
| `checkUpdatesBtn` | `QPushButton` | Check installed GitHub mods for newer Releases |
| `removeModBtn` | `QPushButton` | Remove selected mod from manager and game folder |
| `restoreVanillaBtn` | `QPushButton` | Undeploy mods and restore vanilla backups |
| `launchGameBtn` | `QPushButton` | Launch `DP.exe` with active mods and API env |
| `conflictBannerLabel` | `QLabel` | File conflict warning banner |
| `overwriteConflictsBtn` | `QPushButton` | Resolve file conflicts by overwriting lower-priority copies |
| `catalogListWidget` | `QListWidget` | Available mods catalog list |
| `refreshCatalogBtn` | `QPushButton` | Refresh catalog from GitHub or fallback |
| `statusLabel` | `QLabel` | Bottom status bar message label |

### `ui/setup_dialog.ui`

| `objectName` | Widget Class | Purpose |
|---|---|---|
| `setupDialog` | `QDialog` | Root Setup Dialog window |
| `gameDirEdit` | `QLineEdit` | Game folder path input (`DP.exe`) |
| `browseGameDirBtn` | `QPushButton` | Browse for game folder |
| `autoDetectBtn` | `QPushButton` | Auto-detect Steam/GOG game folder |
| `steamLaunchEdit` | `QLineEdit` | Click-to-copy Steam Launch Options command (`%command%`) |
| `steamCopyHintLabel` | `QLabel` | Copy status / instruction hint below `steamLaunchEdit` |
| `asiStatusLabel` | `QLabel` | Ultimate ASI Loader status text |
| `installAsiBtn` | `QPushButton` | Download and install `winmm.dll` |
| `patchStatusLabel` | `QLabel` | 4GB LAA patch status text |
| `applyPatchBtn` | `QPushButton` | Apply 4GB LAA patch to `DP.exe` |
| `revertPatchBtn` | `QPushButton` | Revert `DP.exe` from `DP.exe.Backup` |
| `reshadeStatusLabel` | `QLabel` | ReShade 32-bit detection status text |
| `openModsSourceBtn` | `QPushButton` | Open `mods_source/` folder (optional) |
| `detectReshadeBtn` | `QPushButton` | Install ReShade 32-bit from `mods_source/` |
| `reshadeEnableCheck` | `QCheckBox` | Enable ReShade 32-bit with Graphics API |
| `apiDx9Radio` | `QRadioButton` | Select DirectX 9 graphics API |
| `apiVulkanRadio` | `QRadioButton` | Select Vulkan (DXVK) graphics API |
| `hkcuVulkanCheck` | `QCheckBox` | Register HKCU Vulkan implicit layer |
| `applyGraphicsBtn` | `QPushButton` | Apply Graphics API and ReShade settings |
| `restoreGameBtn` | `QPushButton` | Undeploy mods, remove ASI/DXVK/ReShade, and revert 4GB patch |
| `closeBtn` | `QPushButton` | Close the Setup Dialog |

### `ui/ini_settings_dialog.ui`

| `objectName` | Widget Class | Purpose |
|---|---|---|
| `iniSettingsDialog` | `QDialog` | Root Mod INI Settings Dialog window |
| `iniSelectorCombo` | `QComboBox` | Select which `.ini` file to edit |
| `settingsScrollArea` | `QScrollArea` | Scroll area for generated INI fields |
| `settingsFormContainer` | `QWidget` | Form container populated with INI controls |
| `saveIniBtn` | `QPushButton` | Save changes to the `.ini` file |
| `resetDefaultBtn` | `QPushButton` | Reset `.ini` from `defaults/` |
| `closeBtn` | `QPushButton` | Close the INI Settings Dialog |

### `ui/save_manager_dialog.ui`

| `objectName` | Widget Class | Purpose |
|---|---|---|
| `saveManagerDialog` | `QDialog` | Root Save Backup Manager Dialog window |
| `saveStatusLabel` | `QLabel` | Current `savedata/dp.sav` status text |
| `backupsTable` | `QTableWidget` | Table listing saved backups |
| `createBackupBtn` | `QPushButton` | Create a new backup of `dp.sav` |
| `backupLabelEdit` | `QLineEdit` | Optional label for a new backup |
| `restoreBackupBtn` | `QPushButton` | Restore the selected backup |
| `deleteBackupBtn` | `QPushButton` | Delete the selected backup |
| `closeBtn` | `QPushButton` | Close the Save Backup Manager Dialog |

### `ui/log_dialog.ui`

| `objectName` | Widget Class | Purpose |
|---|---|---|
| `logDialog` | `QDialog` | Root Live Game Log & Debug Monitor dialog |
| `procStatusLabel` | `QLabel` | Live `DP.exe` running state, CPU, and 32-bit memory telemetry |
| `loadedStackLabel` | `QLabel` | Active threads and detected loaded hooks/DLLs |
| `sourceFilterCombo` | `QComboBox` | Filter log lines by source category |
| `searchFilterEdit` | `QLineEdit` | Filter log lines by substring |
| `errorsOnlyCheck` | `QCheckBox` | Show warnings and errors only |
| `autoScrollCheck` | `QCheckBox` | Keep log view scrolled to newest entry |
| `logOutputView` | `QPlainTextEdit` | Color-highlighted live log console |
| `pauseLogBtn` | `QPushButton` | Pause or resume live log polling |
| `clearLogBtn` | `QPushButton` | Clear displayed log lines |
| `copyLogBtn` | `QPushButton` | Copy displayed log lines to clipboard |
| `exportLogBtn` | `QPushButton` | Save log output to a `.log` file |
| `openLogsFolderBtn` | `QPushButton` | Open game or `CrashLogs` folder |
| `logCountLabel` | `QLabel` | Visible / total buffered line counter |
| `closeBtn` | `QPushButton` | Close the Live Game Log dialog |

### `ui/setup_mod_dialog.ui`

| `objectName` | Widget Class | Purpose |
|---|---|---|
| `setupModDialog` | `QDialog` | Root Setup Mod dialog window |
| `localModeRadio` | `QRadioButton` | Select installation from a local mod archive |
| `localPathEdit` | `QLineEdit` | Selected local archive file path |
| `browseLocalBtn` | `QPushButton` | Browse for local mod archive |
| `githubModeRadio` | `QRadioButton` | Select installation from a GitHub Releases URL |
| `githubUrlEdit` | `QLineEdit` | GitHub repository or release tag URL input |
| `githubHintLabel` | `QLabel` | Explanation text for GitHub Releases installation |
| `installModBtn` | `QPushButton` | Install mod using the selected option |
| `cancelBtn` | `QPushButton` | Cancel and close the Setup Mod dialog |
