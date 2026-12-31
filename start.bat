@echo off
setlocal EnableExtensions
chcp 65001 >nul
set "PYTHONUTF8=1"
cd /d "%~dp0"

set "VENV_PY=%~dp0.venv\Scripts\python.exe"

if not exist "%VENV_PY%" (
    echo [Setup] Creating Python virtual environment ^(.venv^)...
    where py >nul 2>&1
    if %errorlevel%==0 (
        py -3 -m venv ".venv"
    ) else (
        python -m venv ".venv"
    )
    if errorlevel 1 (
        echo [Error] Python 3 not found. Install Python 3.12+ from https://www.python.org/downloads/ and check "Add python.exe to PATH".
        pause
        exit /b 1
    )
)

"%VENV_PY%" -c "import telethon, dotenv, qrcode" >nul 2>&1
if errorlevel 1 (
    echo [Setup] Installing required packages from requirements.txt...
    "%VENV_PY%" -m pip install --upgrade pip >nul 2>&1
    "%VENV_PY%" -m pip install -r "requirements.txt"
    if errorlevel 1 (
        echo [Error] Failed to install dependencies from requirements.txt.
        pause
        exit /b 1
    )
)

if not exist ".env" (
    if exist ".env.example" (
        copy ".env.example" ".env" >nul
        echo [Setup] Created .env from .env.example.
    )
    echo [Action Required] Open .env and fill BOT_TOKEN, ADMIN_ID, API_ID, API_HASH, and your ACCOUNT_n_SESSION values.
    echo Tip: Run scripts\generate_session.bat to generate each Telegram account session string.
    pause
    exit /b 1
)

echo [Bot] Starting Telegram Auto-Forwarder ^& Scheduled Promo Bot...
"%VENV_PY%" "advanced_forwarder.py"
set "EXIT_CODE=%errorlevel%"
if not "%EXIT_CODE%"=="0" (
    echo.
    echo [Bot] Exited with code %EXIT_CODE%.
    pause
)
exit /b %EXIT_CODE%
