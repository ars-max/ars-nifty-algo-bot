#!/usr/bin/env python3
"""Cross-platform launcher for groww_bot-v7.py (Windows / Ubuntu / macOS)."""
import os
import sys
import subprocess

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
BOT_SCRIPT = os.path.join(BASE_DIR, "groww_bot-v7.py")
ENV_FILE = os.path.join(BASE_DIR, ".env")
REQUIRED = ["flask", "requests", "pyotp", "pandas", "matplotlib", "mplfinance", "dotenv"]

def check_python():
    if sys.version_info < (3, 9):
        sys.exit("ERROR: Python 3.9+ is required.")

def check_env():
    if not os.path.exists(ENV_FILE):
        print("WARNING: .env file not found — falling back to config.json / OS env vars.")

def check_deps():
    missing = []
    for pkg in REQUIRED:
        try:
            __import__(pkg)
        except ImportError:
            missing.append("python-dotenv" if pkg == "dotenv" else pkg)
    if missing:
        print(f"Installing missing packages: {', '.join(missing)}")
        subprocess.check_call([sys.executable, "-m", "pip", "install", *missing])

def main():
    check_python()
    check_env()
    check_deps()
    print("Launching A-R-S Nifty 50 Algo Terminal v7.0...")
    raise SystemExit(subprocess.call([sys.executable, BOT_SCRIPT], cwd=BASE_DIR))

if __name__ == "__main__":
    main()