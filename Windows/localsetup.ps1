# ==============================================================================
# Nifty 50 Groww Algo Bot - Windows Local Testing & Setup Script
# ==============================================================================
$ErrorActionPreference = "Stop"
Set-Location -Path $PSScriptRoot

Write-Host "==========================================================" -ForegroundColor Cyan
Write-Host "  Nifty 50 Groww Algo Bot - Local Windows Runner" -ForegroundColor Cyan
Write-Host "==========================================================" -ForegroundColor Cyan

# 1. Check if Python is installed
if (-not (Get-Command "python" -ErrorAction SilentlyContinue)) {
    Write-Host "[ERROR] Python is not installed or not added to PATH!" -ForegroundColor Red
    Write-Host "Please install Python 3.10+ from https://www.python.org/downloads/ and check 'Add Python to PATH'." -ForegroundColor Yellow
    Pause
    exit 1
}

# 2. Create Virtual Environment if not exists
if (-not (Test-Path ".\venv")) {
    Write-Host "`n[1/4] Creating Python Virtual Environment (venv)..." -ForegroundColor Green
    python -m venv venv
} else {
    Write-Host "`n[1/4] Virtual Environment already exists." -ForegroundColor Gray
}

# 3. Install / Update Required Python Libraries
Write-Host "[2/4] Installing required libraries (growwapi, flask, mplfinance, etc.)..." -ForegroundColor Green
.\venv\Scripts\python.exe -m pip install --upgrade pip --quiet
.\venv\Scripts\python.exe -m pip install growwapi pyotp requests pandas flask matplotlib mplfinance --quiet

# 4. Configure .env File for Local Secrets (Prompt once if missing)
if (-not (Test-Path ".\.env")) {
    Write-Host "`n[3/4] First-time setup: Enter your credentials (saved locally in .env)" -ForegroundColor Yellow
    $apiKey     = Read-Host "Enter GROWW_API_KEY (TOTP Token)"
    $totpSecret = Read-Host "Enter GROWW_TOTP_SECRET (Base32 Secret)"
    $tgToken    = Read-Host "Enter TG_TOKEN (Telegram Bot Token)"
    $tgChatId   = Read-Host "Enter TG_CHAT_ID (Telegram Chat ID)"
    $webUser    = Read-Host "Enter WEB_USER (Dashboard Username, default: admin)"
    if ([string]::IsNullOrWhiteSpace($webUser)) { $webUser = "admin" }
    $webPass    = Read-Host "Enter WEB_PASS (Dashboard Password, default: admin123)"
    if ([string]::IsNullOrWhiteSpace($webPass)) { $webPass = "admin123" }

    @"
GROWW_API_KEY=$apiKey
GROWW_TOTP_SECRET=$totpSecret
TG_TOKEN=$tgToken
TG_CHAT_ID=$tgChatId
WEB_USER=$webUser
WEB_PASS=$webPass
"@ | Out-File -FilePath ".\.env" -Encoding utf8

    Write-Host "Saved credentials to .env (ignored by Git)." -ForegroundColor Green
} else {
    Write-Host "[3/4] Loading saved credentials from .env..." -ForegroundColor Gray
}

# Load .env variables into current PowerShell session
Get-Content ".\.env" | ForEach-Object {
    if ($_ -match "^\s*([^#][^=]+)=(.*)$") {
        $name = $matches[1].Trim()
        $value = $matches[2].Trim()
        [Environment]::SetEnvironmentVariable($name, $value, "Process")
    }
}

# 5. Start Bot & Open Dashboard in Browser
Write-Host "`n[4/4] Starting Groww Algo Bot..." -ForegroundColor Green
Write-Host "Dashboard URL : http://127.0.0.1:5000" -ForegroundColor Cyan
Write-Host "Username      : $env:WEB_USER" -ForegroundColor Cyan
Write-Host "Press Ctrl+C in this window anytime to stop the bot.`n" -ForegroundColor Yellow

# Open browser automatically after 3 seconds
Start-Job -ScriptBlock {
    Start-Sleep -Seconds 3
    Start-Process "http://127.0.0.1:5000"
} | Out-Null

# Run the Python bot
.\venv\Scripts\python.exe groww_bot.py
