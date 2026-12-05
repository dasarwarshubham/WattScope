@echo off
setlocal enabledelayedexpansion

echo ============================================================================
echo  PC Power Tracker - Windows x64 Build Script (PyInstaller)
echo ============================================================================
echo.

python --version >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python was not found in PATH. Activate your venv first.
    exit /b 1
)

echo [1/5] Generating multi-resolution app.ico...
python generate_icon.py
if errorlevel 1 (
    echo [ERROR] Failed to generate app.ico.
    exit /b 1
)

echo [2/5] Running unit test suite (tests\test_unit_core.py)...
python -m pytest tests\test_unit_core.py -v
if errorlevel 1 (
    echo [ERROR] Unit tests failed. Aborting build.
    exit /b 1
)

python -m PyInstaller --version >nul 2>&1
if errorlevel 1 (
    echo [ERROR] PyInstaller is not installed. Run: pip install -r requirements.txt
    exit /b 1
)

echo [3/5] Cleaning previous build and dist folders...
if exist build rmdir /s /q build
if exist dist rmdir /s /q dist
if exist PCPowerTracker.spec del /f /q PCPowerTracker.spec

set "BUNDLE_FLAG=--onedir"
set "OUTPUT_PATH=dist\PCPowerTracker\PCPowerTracker.exe"
if /i "%~1"=="onefile" (
    set "BUNDLE_FLAG=--onefile"
    set "OUTPUT_PATH=dist\PCPowerTracker.exe"
)

echo [4/5] Building executable with mode: %BUNDLE_FLAG% ...
python -m PyInstaller ^
    --noconfirm ^
    %BUNDLE_FLAG% ^
    --windowed ^
    --uac-admin ^
    --icon app.ico ^
    --add-data "app.ico;." ^
    --collect-all HardwareMonitor ^
    --collect-all pythonnet ^
    --collect-all clr_loader ^
    --collect-all tzdata ^
    --hidden-import win32timezone ^
    --hidden-import win32pdh ^
    --hidden-import wmi ^
    --hidden-import pythoncom ^
    --name PCPowerTracker ^
    main.py

if errorlevel 1 (
    echo [ERROR] PyInstaller build failed.
    exit /b 1
)

echo.
echo [5/5] Build succeeded!
echo  Executable location : %OUTPUT_PATH%
echo  Database storage    : %%APPDATA%%\PCPowerTracker\power_usage.db
echo ============================================================================
endlocal