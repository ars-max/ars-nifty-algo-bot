# ==============================================================================
# A-R-S NIFTY 50 ALGO TERMINAL — Windows Local Setup & Runner (localSetupV2.ps1)
# Matches Final Master Upgrade (Obsidian & Lime-Mint UI + Mobile LAN Preview)
# ==============================================================================
$ErrorActionPreference = "Stop"

# 0. Allow local scripts for CurrentUser so Right-Click -> Run with PowerShell works
try {
    $currentPolicy = Get-ExecutionPolicy -Scope CurrentUser
    if ($currentPolicy -eq "Restricted" -or $currentPolicy -eq "Undefined") {
        Set-ExecutionPolicy -ExecutionPolicy RemoteSigned -Scope CurrentUser -Force
        Write-Host "[OK] PowerShell ExecutionPolicy updated to RemoteSigned for CurrentUser." -ForegroundColor Green
    }
} catch {
    Set-ExecutionPolicy -ExecutionPolicy Bypass -Scope Process -Force -ErrorAction SilentlyContinue
}

# 1. Locate repository root containing groww_bot.py (parent-first if inside \Windows)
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

# Helper to find real Python (ignoring empty WindowsApps Store alias)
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

# 2. Verify Python installation; auto-install Python 3.12 via winget if missing
$pythonExe = Find-RealPython

if (-not $pythonExe) {
    Write-Host "`n[INFO] Python not found. Attempting automatic install via winget..." -ForegroundColor Yellow
    if (-not (Get-Command "winget" -ErrorAction SilentlyContinue)) {
        Write-Host "[ERROR] winget is unavailable on this Windows system." -ForegroundColor Red
        Write-Host "Install Python 3.12 from https://www.python.org/downloads/windows/ (check 'Add python.exe to PATH')." -ForegroundColor Yellow
        Pause
        exit 1
    }

    winget install --id Python.Python.3.12 -e --source winget --accept-package-agreements --accept-source-agreements

    $env:Path = [System.Environment]::GetEnvironmentVariable("Path", "Machine") + ";" + [System.Environment]::GetEnvironmentVariable("Path", "User")
    $pythonExe = Find-RealPython

    if (-not $pythonExe) {
        Write-Host "[ERROR] Python installed, but PowerShell must be restarted to refresh PATH." -ForegroundColor Red
        Write-Host "Close this window, open PowerShell again, and re-run localSetupV2.ps1." -ForegroundColor Yellow
        Pause
        exit 1
    }
    Write-Host "[OK] Python 3.12 installed!" -ForegroundColor Green
}

Write-Host "`nUsing Python: $pythonExe" -ForegroundColor Gray

# 3. Create Python Virtual Environment (venv) if missing
if (-not (Test-Path ".\venv\Scripts\python.exe")) {
    Write-Host "[1/4] Creating Python Virtual Environment (venv)..." -ForegroundColor Green
    & $pythonExe -m venv venv
} else {
    Write-Host "[1/4] Virtual Environment already exists." -ForegroundColor Gray
}

# 4. Install / Update Dependencies (uses requirements.txt if present)
Write-Host "[2/4] Installing required Python libraries..." -ForegroundColor Green
.\venv\Scripts\python.exe -m pip install --upgrade pip --quiet
if (Test-Path ".\requirements.txt") {
    .\venv\Scripts\python.exe -m pip install -r .\requirements.txt --quiet
} else {
    .\venv\Scripts\python.exe -m pip install growwapi pyotp requests pandas flask matplotlib mplfinance gspread --quiet
}

# 5. First-Time .env Configuration (including optional GSHEET_URL)
if (-not (Test-Path ".\.env")) {
    Write-Host "`n[3/4] First-time setup: Enter your credentials (saved locally in .env)" -ForegroundColor Yellow
    $apiKey     = Read-Host "Enter GROWW_API_KEY (TOTP Token)"
    $totpSecret = Read-Host "Enter GROWW_TOTP_SECRET (Base32 Secret)"
    $tgToken    = Read-Host "Enter TG_TOKEN (Telegram Bot Token)"
    $tgChatId   = Read-Host "Enter TG_CHAT_ID (Telegram Group/Chat ID)"
    $webUser    = Read-Host "Enter WEB_USER (Dashboard Username, default: admin)"
    if ([string]::IsNullOrWhiteSpace($webUser)) { $webUser = "admin" }
    $webPass    = Read-Host "Enter WEB_PASS (Dashboard Password, default: admin123)"
    if ([string]::IsNullOrWhiteSpace($webPass)) { $webPass = "admin123" }
    $gsheetUrl  = Read-Host "Enter GSHEET_URL (Optional Google Apps Script / Sheet URL, press Enter to skip)"

    @"
GROWW_API_KEY=$apiKey
GROWW_TOTP_SECRET=$totpSecret
TG_TOKEN=$tgToken
TG_CHAT_ID=$tgChatId
WEB_USER=$webUser
WEB_PASS=$webPass
GSHEET_URL=$gsheetUrl
"@ | Out-File -FilePath ".\.env" -Encoding utf8

    Write-Host "Saved credentials to .env (ignored by Git)." -ForegroundColor Green
} else {
    Write-Host "[3/4] Loading saved credentials from .env..." -ForegroundColor Gray
}

# Load .env variables into current process
Get-Content ".\.env" | ForEach-Object {
    if ($_ -match "^\s*([^#][^=]+)=(.*)$") {
        $name = $matches[1].Trim()
        $value = $matches[2].Trim().Trim('"').Trim("'")
        [Environment]::SetEnvironmentVariable($name, $value, "Process")
    }
}

# Verify syntax before launching
.\venv\Scripts\python.exe -m py_compile groww_bot.py

# Detect Local Wi-Fi / LAN IPv4 Address (for testing Mobile App UI on same Wi-Fi)
$localIP = (Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue | Where-Object {
    $_.IPAddress -notlike "127.*" -and $_.IPAddress -notlike "169.254.*" -and $_.PrefixOrigin -ne "WellKnown"
} | Select-Object -First 1).IPAddress

# 6. Launch Bot & Open Obsidian Dashboard
Write-Host "`n[4/4] Starting A-R-S NIFTY 50 ALGO TERMINAL..." -ForegroundColor Green
Write-Host "Desktop URL   : http://localhost:5000" -ForegroundColor Cyan
if ($localIP) {
    Write-Host "Mobile UI URL : http://$($localIP):5000 (Open on phone over same Wi-Fi)" -ForegroundColor Green
}
Write-Host "Username      : $env:WEB_USER" -ForegroundColor Cyan
Write-Host "Press Ctrl+C in this window anytime to stop the bot.`n" -ForegroundColor Yellow

Start-Job -ScriptBlock {
    Start-Sleep -Seconds 3
    Start-Process "http://localhost:5000"
} | Out-Null

# Prevent PowerShell ISE from treating Flask's stderr startup banner as a fatal error
$ErrorActionPreference = "Continue"
.\venv\Scripts\python.exe groww_bot.py
