@echo off
chcp 65001 >nul
cd /d "%~dp0"

if not exist ".venv\Scripts\pythonw.exe" (
    if not exist ".venv\Scripts\python.exe" (
        echo [ERROR] .venv not found. Please run install.bat first.
        pause
        exit /b 1
    )
)
if not exist "config.json" (
    echo [ERROR] config.json not found. Please run install.bat first.
    pause
    exit /b 1
)

if exist ".venv\Scripts\pythonw.exe" (
    start "" ".venv\Scripts\pythonw.exe" -X utf8 run.py --gui %*
) else (
    ".venv\Scripts\python.exe" -X utf8 -u run.py --gui %*
)
