# ==============================================================================
# A-R-S NIFTY 50 ALGO TERMINAL - Self-Healing Windows Runner (localsetup.ps1)
# Copy-Paste Safe (Zero foreach-in space issues) | Auto Python 3.12 Switch
# ==============================================================================
$ErrorActionPreference = "Continue"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

# 0. Allow local scripts for CurrentUser
try {
    $currentPolicy = Get-ExecutionPolicy -Scope CurrentUser
    if ($currentPolicy -eq "Restricted" -or $currentPolicy -eq "Undefined") {
        Set-ExecutionPolicy -ExecutionPolicy RemoteSigned -Scope CurrentUser -Force -ErrorAction SilentlyContinue
    }
} catch {
    Set-ExecutionPolicy -ExecutionPolicy Bypass -Scope Process -Force -ErrorAction SilentlyContinue
}

# 1. Locate repository root containing groww_bot.py
$parentDir = Split-Path $PSScriptRoot -Parent
if ($parentDir -and (Test-Path (Join-Path $parentDir "groww_bot.py")) -and (Split-Path $PSScriptRoot -Leaf) -eq "Windows") {
    Set-Location -Path $parentDir
} elseif (Test-Path (Join-Path $PSScriptRoot "groww_bot.py")) {
    Set-Location -Path $PSScriptRoot
} elseif ($parentDir -and (Test-Path (Join-Path $parentDir "groww_bot.py"))) {
    Set-Location -Path $parentDir
} else {
    Write-Host "[ERROR] Could not locate groww_bot.py!" -ForegroundColor Red
    Pause
    exit 1
}

Write-Host "==========================================================" -ForegroundColor Cyan
Write-Host "  A-R-S NIFTY 50 ALGO TERMINAL - Local Windows Runner" -ForegroundColor Cyan
Write-Host "  Working Directory: $(Get-Location)" -ForegroundColor DarkCyan
Write-Host "==========================================================" -ForegroundColor Cyan

# Helper: Only accept stable Python 3.10 - 3.13 (uses pipeline so copy-paste cannot merge 'in $')
function Find-CompatiblePython {
    $foundPath = @(
        "$env:LocalAppData\Programs\Python\Python312\python.exe",
        "$env:ProgramFiles\Python312\python.exe",
        "$env:LocalAppData\Programs\Python\Python311\python.exe",
        "$env:ProgramFiles\Python311\python.exe",
        "$env:LocalAppData\Programs\Python\Python313\python.exe",
        "$env:ProgramFiles\Python313\python.exe",
        "$env:LocalAppData\Programs\Python\Python310\python.exe",
        "$env:ProgramFiles\Python310\python.exe"
    ) | Where-Object { Test-Path $_ } | Select-Object -First 1

    if ($foundPath) {
        return $foundPath
    }

    $validVers = @("3.10", "3.11", "3.12", "3.13")
    $cmdMatch = Get-Command "python" -All -ErrorAction SilentlyContinue | Where-Object {
        $_.Source -and ($_.Source -notlike "*WindowsApps*")
    } | ForEach-Object {
        $src = $_.Source
        $ver = & $src -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')" 2>$null
        if ($validVers -contains $ver) { $src }
    } | Select-Object -First 1

    return $cmdMatch
}

# 2. Ensure stable Python 3.12 is installed
$pythonExe = Find-CompatiblePython

if (-not $pythonExe) {
    Write-Host "`n[INFO] Python 3.15 lacks prebuilt wheels for pandas/matplotlib." -ForegroundColor Yellow
    Write-Host "[INFO] Installing stable Python 3.12.8 side-by-side automatically..." -ForegroundColor Yellow

    if (Get-Command "winget" -ErrorAction SilentlyContinue) {
        winget install --id Python.Python.3.12 -e --source winget --accept-package-agreements --accept-source-agreements
    }

    $pythonExe = Find-CompatiblePython

    if (-not $pythonExe) {
        $installerPath = Join-Path $env:TEMP "python-3.12.8-amd64.exe"
        Write-Host "[INFO] Downloading official Python 3.12.8 installer from python.org..." -ForegroundColor Cyan
        Invoke-WebRequest -Uri "https://www.python.org/ftp/python/3.12.8/python-3.12.8-amd64.exe" -OutFile $installerPath -UseBasicParsing
        Write-Host "[INFO] Running silent Python 3.12.8 install (takes ~45 seconds)..." -ForegroundColor Cyan
        Start-Process -FilePath $installerPath -ArgumentList "/quiet InstallAllUsers=0 PrependPath=0 Include_test=0" -Wait
        Remove-Item $installerPath -Force -ErrorAction SilentlyContinue
        $pythonExe = Find-CompatiblePython
    }

    if (-not $pythonExe) {
        Write-Host "[ERROR] Could not install Python 3.12 automatically." -ForegroundColor Red
        Write-Host "Download & install https://www.python.org/ftp/python/3.12.8/python-3.12.8-amd64.exe manually." -ForegroundColor Yellow
        Pause
        exit 1
    }
    Write-Host "[OK] Python 3.12 installed!" -ForegroundColor Green
}

Write-Host "`nUsing Compatible Python: $pythonExe" -ForegroundColor Green

# 3. Check existing venv - auto-delete if it was built with Python 3.15
$validVers = @("3.10", "3.11", "3.12", "3.13")
if (Test-Path ".\venv\Scripts\python.exe") {
    $venvVer = & .\venv\Scripts\python.exe -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')" 2>$null
    if (-not ($validVers -contains $venvVer)) {
        Write-Host "[1/4] Removing old Python $venvVer virtual environment and rebuilding with Python 3.12..." -ForegroundColor Yellow
        Remove-Item -Recurse -Force ".\venv"
    }
}

if (-not (Test-Path ".\venv\Scripts\python.exe")) {
    Write-Host "[1/4] Creating clean Python 3.12 Virtual Environment (venv)..." -ForegroundColor Green
    & $pythonExe -m venv venv
} else {
    Write-Host "[1/4] Compatible Virtual Environment ready." -ForegroundColor Gray
}

# 4. Install / Update Required Python Libraries
Write-Host "[2/4] Installing required Python libraries..." -ForegroundColor Green
.\venv\Scripts\python.exe -m pip install --upgrade pip --quiet --disable-pip-version-check
if (Test-Path ".\requirements.txt") {
    .\venv\Scripts\python.exe -m pip install -r .\requirements.txt --quiet --disable-pip-version-check
} else {
    .\venv\Scripts\python.exe -m pip install growwapi pyotp requests pandas flask matplotlib mplfinance gspread --quiet --disable-pip-version-check
}

if ($LASTEXITCODE -ne 0) {
    Write-Host "[ERROR] pip package installation failed. Check internet connection / Windows system clock." -ForegroundColor Red
    Pause
    exit 1
}

# 5. First-Time .env Configuration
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
    $gsheetUrl  = Read-Host "Enter GSHEET_URL (Optional Google Apps Script URL, press Enter to skip)"

    @"
GROWW_API_KEY=$apiKey
GROWW_TOTP_SECRET=$totpSecret
TG_TOKEN=$tgToken
TG_CHAT_ID=$tgChatId
WEB_USER=$webUser
WEB_PASS=$webPass
GSHEET_URL=$gsheetUrl
"@ | Out-File -FilePath ".\.env" -Encoding utf8

    Write-Host "Saved credentials to .env." -ForegroundColor Green
} else {
    Write-Host "[3/4] Loading saved credentials from .env..." -ForegroundColor Gray
}

Get-Content ".\.env" | ForEach-Object {
    if ($_ -match "^\s*([^#][^=]+)=(.*)$") {
        $name = $matches[1].Trim()
        $value = $matches[2].Trim().Trim('"').Trim("'")
        [Environment]::SetEnvironmentVariable($name, $value, "Process")
    }
}

.\venv\Scripts\python.exe -m py_compile groww_bot.py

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
Write-Host "Press Ctrl+C (or the Red Stop square in ISE) anytime to stop the bot.`n" -ForegroundColor Yellow

Start-Job -ScriptBlock {
    Start-Sleep -Seconds 3
    Start-Process "http://localhost:5000"
} | Out-Null

.\venv\Scripts\python.exe groww_bot.py
