<#
.SYNOPSIS
    Starts the Telegram Auto-Forwarder & Scheduled Promo Bot in Windows PowerShell.
    Automatically creates .venv and installs requirements.txt on first run.
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\scripts\start.ps1
    # Or simply run .\start.bat (no ExecutionPolicy required).
#>

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONUTF8 = "1"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location -LiteralPath $RepoRoot

$VenvPython = Join-Path $RepoRoot ".venv\Scripts\python.exe"

if (-not (Test-Path -LiteralPath $VenvPython)) {
    Write-Host "[Setup] Creating Python virtual environment (.venv)..."
    if (Get-Command py -ErrorAction SilentlyContinue) {
        & py -3 -m venv ".venv"
    } elseif (Get-Command python -ErrorAction SilentlyContinue) {
        & python -m venv ".venv"
    } else {
        Write-Error "Python 3 not found. Install Python 3.12+ from https://www.python.org/downloads/ and add it to PATH."
        exit 1
    }
}

& $VenvPython -c "import telethon, dotenv, qrcode" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host "[Setup] Installing required packages from requirements.txt..."
    & $VenvPython -m pip install -r "requirements.txt"
    if ($LASTEXITCODE -ne 0) {
        Write-Error "Failed to install dependencies from requirements.txt."
        exit $LASTEXITCODE
    }
}

if (-not (Test-Path -LiteralPath ".env")) {
    if (Test-Path -LiteralPath ".env.example") {
        Copy-Item -LiteralPath ".env.example" -Destination ".env"
        Write-Host "[Setup] Created .env from .env.example."
    }
    Write-Error "Fill BOT_TOKEN, ADMIN_ID, API_ID, API_HASH, and ACCOUNT_n_SESSION in .env before starting."
    exit 1
}

& $VenvPython "advanced_forwarder.py"
exit $LASTEXITCODE
