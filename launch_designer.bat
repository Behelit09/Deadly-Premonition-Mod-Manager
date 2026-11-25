@echo off
setlocal

set "SCRIPT_DIR=%~dp0"
set "DESIGNER_EXE=%SCRIPT_DIR%.venv\Scripts\pyside6-designer.exe"

if not exist "%DESIGNER_EXE%" (
    echo [ERROR] Qt Designer was not found at:
    echo   "%DESIGNER_EXE%"
    echo.
    echo Run "uv sync" first from the project root to create .venv and install PySide6.
    exit /b 1
)

if "%~1"=="" (
    set "TARGET_UI=%SCRIPT_DIR%ui\main_window.ui"
) else (
    set "TARGET_UI=%~1"
    if not exist "%~1" (
        if exist "%SCRIPT_DIR%%~1" (
            set "TARGET_UI=%SCRIPT_DIR%%~1"
        )
    )
)

if not exist "%TARGET_UI%" (
    echo [ERROR] UI file not found: "%TARGET_UI%"
    exit /b 1
)

start "" "%DESIGNER_EXE%" "%TARGET_UI%"
endlocal
