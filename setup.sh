#!/bin/bash
set -e

echo "=== 1. Setting Timezone to Asia/Kolkata (IST) ==="
sudo timedatectl set-timezone Asia/Kolkata

echo "=== 2. Updating Ubuntu & Installing Prerequisites ==="
sudo apt-get update -y
sudo apt-get install -y python3 python3-pip python3-venv git ufw curl cron

echo "=== 3. Configuring Firewall (UFW) ==="
if [ -z "$GITHUB_ACTIONS" ]; then
    sudo ufw allow 22/tcp
    sudo ufw allow 5000/tcp
    sudo ufw --force enable
fi

echo "=== 4. Setting up Virtual Environment & Libraries ==="
mkdir -p ~/nifty_bot
cd ~/nifty_bot
python3 -m venv venv
source venv/bin/activate
pip install --upgrade pip
pip install growwapi pyotp requests pandas flask matplotlib mplfinance

echo "=== 5. Creating Systemd Service ==="
if [ -z "$GITHUB_ACTIONS" ]; then
    sudo bash -c "cat <<EOF > /etc/systemd/system/niftybot.service
[Unit]
Description=Nifty 50 Groww Algo Trading Bot & Live Monitor
After=network.target

[Service]
Type=simple
User=$USER
WorkingDirectory=/home/$USER/nifty_bot
EnvironmentFile=-/home/$USER/nifty_bot/.env
ExecStart=/home/$USER/nifty_bot/venv/bin/python /home/$USER/nifty_bot/groww_bot.py
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF"

    echo "$USER ALL=(ALL) NOPASSWD: /bin/systemctl restart niftybot.service, /bin/systemctl status niftybot.service" | sudo tee /etc/sudoers.d/niftybot
    sudo systemctl daemon-reload
    sudo systemctl enable niftybot.service
fi

echo "=== SETUP COMPLETE! ==="
