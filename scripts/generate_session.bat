@echo off
setlocal EnableExtensions
chcp 65001 >nul
set "PYTHONUTF8=1"
cd /d "%~dp0.."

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
if not errorlevel 1 goto :run_gen

echo [Setup] Installing required packages from requirements.txt...
".venv\Scripts\python.exe" -m pip install -r "requirements.txt"
if errorlevel 1 goto :pip_failed

:run_gen
".venv\Scripts\python.exe" "scripts\generate_session.py"
pause
exit /b %errorlevel%

:python_missing
echo [Error] Python 3 not found. Install Python 3.12+ from https://www.python.org/downloads/ and check "Add python.exe to PATH".
pause
exit /b 1

:pip_failed
echo [Error] Failed to install dependencies from requirements.txt.
pause
exit /b 1
