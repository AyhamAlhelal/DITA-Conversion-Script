@echo off
setlocal
cd /d "%~dp0"

REM Ensure UTF-8 console output and suppress HuggingFace symlink warnings on Windows
set PYTHONUTF8=1
set HF_HUB_DISABLE_SYMLINKS_WARNING=1

REM Verify that Python is available in PATH
python --version >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python is not installed or not added to PATH.
    echo Please install Python 3.10+ from python.org and check "Add Python to PATH".
    pause
    exit /b 1
)

REM Create isolated virtual environment and install dependencies on first run
if not exist ".venv\Scripts\python.exe" (
    echo [SETUP] First-time setup: creating virtual environment...
    python -m venv .venv
    if errorlevel 1 (
        echo [ERROR] Failed to create virtual environment.
        pause
        exit /b 1
    )

    echo [SETUP] Installing Docling. This may take several minutes on first run...
    ".venv\Scripts\python.exe" -m pip install --upgrade pip
    ".venv\Scripts\python.exe" -m pip install docling
    if errorlevel 1 (
        echo [ERROR] Failed to install Docling.
        pause
        exit /b 1
    )
)

REM Run the conversion script
echo [INFO] Running table-to-DITA conversion...
".venv\Scripts\python.exe" "convert_table.py"

if errorlevel 1 (
    echo.
    echo [FAILED] Conversion ended with an error. Review the messages above.
) else (
    echo.
    echo [DONE] template.dita has been updated successfully.
)

pause
endlocal