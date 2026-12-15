# ==============================================================================
# A-R-S Nifty 50 Groww Algo Bot - Windows Local Setup & Runner (localSetupV2.ps1)
# ==============================================================================
$ErrorActionPreference = "Stop"
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

# 0. Permanently allow local scripts for CurrentUser (so Right-Click -> Run with PowerShell works forever)
try {
    $currentPolicy = Get-ExecutionPolicy -Scope CurrentUser
    if ($currentPolicy -eq "Restricted" -or $currentPolicy -eq "Undefined") {
        Set-ExecutionPolicy -ExecutionPolicy RemoteSigned -Scope CurrentUser -Force
        Write-Host "[OK] Windows PowerShell ExecutionPolicy updated to RemoteSigned for CurrentUser." -ForegroundColor Green
    }
} catch {
    # Fallback to Process scope if Group Policy restricts CurrentUser
    Set-ExecutionPolicy -ExecutionPolicy Bypass -Scope Process -Force -ErrorAction SilentlyContinue
}

# 1. Automatically locate the root repository folder containing groww_bot.py
# Check parent folder first so a stray copy inside \Windows does not trap the working directory
$parentDir = Split-Path $PSScriptRoot -Parent
if ($parentDir -and (Test-Path (Join-Path $parentDir "groww_bot.py")) -and (Split-Path $PSScriptRoot -Leaf) -eq "Windows") {
    Set-Location -Path $parentDir
} elseif (Test-Path (Join-Path $PSScriptRoot "groww_bot.py")) {
    Set-Location -Path $PSScriptRoot
} elseif ($parentDir -and (Test-Path (Join-Path $parentDir "groww_bot.py"))) {
    Set-Location -Path $parentDir
} else {
    Write-Host "[ERROR] Could not locate groww_bot.py!" -ForegroundColor Red
    Write-Host "Place this script inside the repository root or the \Windows subfolder." -ForegroundColor Yellow
    Pause
    exit 1
}

Write-Host "==========================================================" -ForegroundColor Cyan
Write-Host "  A-R-S NIFTY 50 ALGO TERMINAL - Local Windows Runner" -ForegroundColor Cyan
Write-Host "  Working Directory: $(Get-Location)" -ForegroundColor DarkCyan
Write-Host "==========================================================" -ForegroundColor Cyan

# Helper function to find real Python (ignoring WindowsApps Store redirect)
function Find-RealPython {
    $cmd = Get-Command "python" -ErrorAction SilentlyContinue
    if ($cmd -and ($cmd.Source -notlike "*WindowsApps*")) {
        return $cmd.Source
    }
    $searchPaths = @(
        "$env:LocalAppData\Programs\Python\Python3*\python.exe",
        "$env:ProgramFiles\Python3*\python.exe"
    )
    foreach ($pattern in $searchPaths) {
        $found = Get-Item $pattern -ErrorAction SilentlyContinue | Sort-Object Name -Descending | Select-Object -First 1
        if ($found) { return $found.FullName }
    }
    return $null
}

# 2. Check for Python; if missing, auto-install via winget
$pythonExe = Find-RealPython

if (-not $pythonExe) {
    Write-Host "`n[INFO] Python is not installed. Attempting automatic installation via winget..." -ForegroundColor Yellow
    if (-not (Get-Command "winget" -ErrorAction SilentlyContinue)) {
        Write-Host "[ERROR] winget is not available on this Windows version!" -ForegroundColor Red
        Write-Host "Please download and install Python 3.12 manually from https://www.python.org/downloads/windows/ (check 'Add python.exe to PATH')." -ForegroundColor Yellow
        Pause
        exit 1
    }

    winget install --id Python.Python.3.12 -e --source winget --accept-package-agreements --accept-source-agreements

    # Refresh PATH in current PowerShell session so new python.exe is detected immediately
    $env:Path = [System.Environment]::GetEnvironmentVariable("Path", "Machine") + ";" + [System.Environment]::GetEnvironmentVariable("Path", "User")
    $pythonExe = Find-RealPython

    if (-not $pythonExe) {
        Write-Host "[ERROR] Python installation finished, but PowerShell needs a restart to detect it." -ForegroundColor Red
        Write-Host "Please close this PowerShell window, open a new one, and run localSetupV2.ps1 again." -ForegroundColor Yellow
        Pause
        exit 1
    }
    Write-Host "[OK] Python 3.12 installed successfully!" -ForegroundColor Green
}

Write-Host "`nUsing Python: $pythonExe" -ForegroundColor Gray

# 3. Create Virtual Environment if not exists
if (-not (Test-Path ".\venv")) {
    Write-Host "[1/4] Creating Python Virtual Environment (venv)..." -ForegroundColor Green
    & $pythonExe -m venv venv
} else {
    Write-Host "[1/4] Virtual Environment already exists." -ForegroundColor Gray
}

# 4. Install / Update Required Python Libraries
Write-Host "[2/4] Installing required libraries (growwapi, flask, mplfinance, etc.)..." -ForegroundColor Green
.\venv\Scripts\python.exe -m pip install --upgrade pip --quiet
.\venv\Scripts\python.exe -m pip install python-dotenv
.\venv\Scripts\python.exe -m pip install growwapi pyotp requests pandas flask matplotlib mplfinance six --quiet

# 5. Configure .env File for Local Secrets (Prompt once if missing)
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

# Get Local Wi-Fi / Ethernet IPv4 Address (for mobile access on same network)
$localIP = (Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue | Where-Object {
    $_.IPAddress -notlike "127.*" -and $_.IPAddress -notlike "169.254.*" -and $_.PrefixOrigin -ne "WellKnown"
} | Select-Object -First 1).IPAddress

# 6. Start Bot & Open Dashboard in Browser
Write-Host "`n[4/4] Starting A-R-S Groww Algo Bot..." -ForegroundColor Green
Write-Host "Local PC URL  : http://localhost:5000" -ForegroundColor Cyan
if ($localIP) {
    Write-Host "Mobile/LAN URL: http://$($localIP):5000 (Same Wi-Fi)" -ForegroundColor Cyan
}
Write-Host "Username      : $env:WEB_USER" -ForegroundColor Cyan
Write-Host "Press Ctrl+C in this window anytime to stop the bot.`n" -ForegroundColor Yellow

Start-Job -ScriptBlock {
    Start-Sleep -Seconds 3
    Start-Process "http://localhost:5000"
} | Out-Null

# Relax ErrorActionPreference before running Python so Flask's stderr banner does not trigger NativeCommandError in ISE
$ErrorActionPreference = "Continue"
.\venv\Scripts\python.exe groww_bot.py
