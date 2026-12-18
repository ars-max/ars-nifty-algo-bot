#!/bin/bash
set -e

echo "=== 1. Setting Timezone to Asia/Kolkata (IST) ==="
sudo timedatectl set-timezone Asia/Kolkata || true
date

echo "=== 2. Installing System Prerequisites ==="
sudo apt-get update -y
sudo apt-get install -y python3 python3-pip python3-venv git curl

# Only enable UFW firewall on a real Ubuntu VPS (skip inside GitHub Actions runner)
if [ "$GITHUB_ACTIONS" != "true" ]; then
  echo "=== 3. Configuring Ubuntu Firewall (UFW) ==="
  sudo apt-get install -y ufw
  sudo ufw allow 22/tcp
  sudo ufw allow 5000/tcp
  sudo ufw --force enable
fi

echo "=== 4. Creating Bot Directory & Virtual Environment ==="
mkdir -p ~/nifty_bot
python3 -m venv ~/nifty_bot/venv
source ~/nifty_bot/venv/bin/activate

echo "=== 5. Installing Python Libraries ==="
pip install --upgrade pip
pip install flask requests pyotp pandas matplotlib mplfinance python-dotenv tzdata growwapi

echo "=== SETUP COMPLETE! ==="
