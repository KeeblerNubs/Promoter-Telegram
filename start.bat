@echo off
setlocal EnableExtensions
chcp 65001 >nul
set "PYTHONUTF8=1"
cd /d "%~dp0"

if exist ".venv\Scripts\python.exe" goto :check_deps

echo [Setup] Creating Python virtual environment (.venv)...
where py >nul 2>&1
if errorlevel 1 goto :use_python_for_venv
py -3 -m venv ".venv"
if errorlevel 1 goto :python_missing
goto :check_deps

:use_python_for_venv
python -m venv ".venv"
if errorlevel 1 goto :python_missing

:check_deps
".venv\Scripts\python.exe" -c "import telethon, dotenv, qrcode" >nul 2>&1
if not errorlevel 1 goto :check_env

echo [Setup] Installing required packages from requirements.txt...
".venv\Scripts\python.exe" -m pip install --upgrade pip >nul 2>&1
".venv\Scripts\python.exe" -m pip install -r "requirements.txt"
if errorlevel 1 goto :pip_failed

:check_env
if exist ".env" goto :run_bot
if exist ".env.example" copy ".env.example" ".env" >nul
echo [Setup] Created .env from .env.example.
echo [Action Required] Open .env and fill BOT_TOKEN, ADMIN_ID, API_ID, API_HASH, and ACCOUNT_n_SESSION values.
echo Tip: Double-click scripts\generate_session.bat to generate each Telegram account session string.
pause
exit /b 1

:run_bot
echo [Bot] Starting Telegram Auto-Forwarder ^& Scheduled Promo Bot...
".venv\Scripts\python.exe" "advanced_forwarder.py"
set "EXIT_CODE=%errorlevel%"
if "%EXIT_CODE%"=="0" exit /b 0
echo.
echo [Bot] Exited with code %EXIT_CODE%.
pause
exit /b %EXIT_CODE%

:python_missing
echo [Error] Python 3 not found. Install Python 3.12+ from https://www.python.org/downloads/ and check "Add python.exe to PATH".
pause
exit /b 1

:pip_failed
echo [Error] Failed to install dependencies from requirements.txt.
pause
exit /b 1
