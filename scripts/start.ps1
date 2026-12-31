<#
.SYNOPSIS
    Starts the Telegram Auto-Forwarder & Scheduled Promo Bot in Windows PowerShell.
.EXAMPLE
    .\scripts\start.ps1
#>

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONUTF8 = "1"

$RepoRoot = Resolve-Path (Join-Path $PSScriptRoot "..")
Set-Location $RepoRoot

if (-not (Test-Path ".env")) {
    Write-Error "Missing .env file. Run: Copy-Item .env.example .env, then fill your tokens and 4 account sessions."
    exit 1
}

$VenvPython = Join-Path $RepoRoot ".venv\Scripts\python.exe"
if (Test-Path $VenvPython) {
    & $VenvPython "advanced_forwarder.py"
} else {
    & python "advanced_forwarder.py"
}
