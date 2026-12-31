@echo off
setlocal EnableExtensions
chcp 65001 >nul
set "PYTHONUTF8=1"
cd /d "%~dp0.."

set "VENV_PY=%CD%\.venv\Scripts\python.exe"

if not exist "%VENV_PY%" (
    echo [Setup] Creating Python virtual environment ^(.venv^)...
    where py >nul 2>&1
    if %errorlevel%==0 (
        py -3 -m venv ".venv"
    ) else (
        python -m venv ".venv"
    )
    if errorlevel 1 (
        echo [Error] Python 3 not found. Install Python 3.12+ from https://www.python.org/downloads/
        pause
        exit /b 1
    )
)

"%VENV_PY%" -c "import telethon, dotenv, qrcode" >nul 2>&1
if errorlevel 1 (
    echo [Setup] Installing required packages from requirements.txt...
    "%VENV_PY%" -m pip install -r "requirements.txt"
    if errorlevel 1 (
        echo [Error] Failed to install dependencies.
        pause
        exit /b 1
    )
)

"%VENV_PY%" "scripts\generate_session.py"
pause
