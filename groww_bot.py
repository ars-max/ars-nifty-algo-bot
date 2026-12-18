#!/usr/bin/env python3
"""
A-R-S NIFTY 50 ALGO TERMINAL — v7.2 (24/7 Production + Off-Hours Diagnostics)

CHANGELOG (v7.0 -> v7.2):
- Strategy: 100% locked v6/v7 rules unchanged (+16.0 TGT / -15.0 SL, strict closed-candle cl rule).
- Diagnostics: Added public Login Screen Market Status badge (Open / Pre-Market / After Hours / Weekend).
- Diagnostics: Added header API connection badge (CONNECTED / STANDBY / DISCONNECTED).
- Diagnostics: Fixed ₹0.00 confusion — shows '— (Not Connected)' until Groww sync completes + 'Synced: HH:MM:SS IST'.
- Diagnostics: Added 1-time off-hours/weekend Startup Diagnostics (.env keys check, IST drift, Static IP, Groww auth, lot size, next session countdown) + off-hours portfolio & telemetry sync.
- Diagnostics: Added 1-click 'Self-Test' button (/api/selftest) checking Groww API ping (ms), Margin API, and Telegram test alert.
- Fix: _client_ip() now resolves public IP on LAN/Wi-Fi requests instead of private 192.168.x.x.
- Fix: Pending SL-Limit /status & Thinking Monitor now show 'below trigger' / 'above trigger' instead of misleading negative PnL.
"""

import os
import sys
import csv
import copy
import json
import time
import atexit
import signal
import secrets
import ipaddress
import platform
import threading
import subprocess
import datetime as dt
from collections import deque
from functools import wraps
from zoneinfo import ZoneInfo

import pyotp
import requests
import pandas as pd
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import mplfinance as mpf
from flask import (
    Flask, render_template_string, jsonify, request,
    session, redirect, url_for, send_file,
)

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

try:
    from growwapi import GrowwAPI
except ImportError:
    GrowwAPI = None

# ==============================================================================
# 1. CORE STRATEGY PARAMETERS, IST TIME & RUNTIME CONFIG
# ==============================================================================
VERSION = "v7.2"
IST = ZoneInfo("Asia/Kolkata")

PAPER_MODE = os.environ.get("PAPER_MODE", "true").strip().lower() in ("1", "true", "yes")
LOTS = int(os.environ.get("LOTS", 1))
MAX_LOTS = int(os.environ.get("MAX_LOTS", 50))
LOT_SIZE = int(os.environ.get("LOT_SIZE", 65))
ITM_OFFSET = 150

SL_PTS = 15.0
TGT_PTS = 16.0
DAY_MAX_LOSS = -60.0
DAY_MAX_PROFIT = 60.0
SIDEWAYS_PROFIT = 15.0
MAX_TRADES = 5
TRAIL_TRIGGER_PTS = 10.0
TRAIL_LOCK_PTS = 1.0

PRE_MARKET_REFRESH_TIME = dt.time(9, 10)
START_RANGE = dt.time(9, 16)
END_RANGE = dt.time(9, 29)
STRIKE_TIME = dt.time(9, 28)
PRE_ENTRY_RECHECK_TIME = dt.time(9, 29, 15)
TRADE_START_TIME = dt.time(9, 30, 5)
ENTRY_CUTOFF_TIME = dt.time(15, 0)
HARD_EXIT_TIME = dt.time(15, 18)
EXPIRY_NOON_CUTOFF = dt.time(14, 0)

EST_BROKERAGE_PER_ORDER = 20.0
EST_CHARGES_PCT_TURNOVER = 0.0012

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOCK_FILE = os.path.join(BASE_DIR, ".ars_bot_v7.lock")

STATE_LOCK = threading.Lock()
_AUTH_LOCK = threading.Lock()
_CONSEC_API_FAILS = 0
_LAST_THINK_SIG = ""
_LOCK_HANDLE = None
_SLEEP_PROC = None
_SHUTDOWN_NOTIFIED = False

THINK_RING = deque(maxlen=100)
LOG_RING = deque(maxlen=250)


def now_ist() -> dt.datetime:
    return dt.datetime.now(IST).replace(tzinfo=None)


def today_ist() -> dt.date:
    return now_ist().date()


def to_chart_ts(bar_dt: dt.datetime) -> int:
    return int(bar_dt.replace(tzinfo=dt.timezone.utc).timestamp())


def get_public_market_status():
    now_t = now_ist()
    t = now_t.time()
    if now_t.weekday() >= 5:
        return "WEEKEND — MARKET CLOSED", "amber", "Next session: Mon 09:10 AM IST"
    if t < dt.time(9, 15):
        return "PRE-MARKET STANDBY", "amber", "Market opens: 09:15 AM IST"
    if t >= dt.time(15, 30):
        return "AFTER MARKET HOURS", "amber", "Next session: Next trading day 09:10 AM IST"
    return "LIVE MARKET HOURS", "emerald", f"IST: {now_t:%H:%M:%S}"


def next_session_countdown_str():
    now_t = now_ist()
    target_date = now_t.date()
    if now_t.time() >= PRE_MARKET_REFRESH_TIME:
        target_date += dt.timedelta(days=1)
    while target_date.weekday() >= 5:
        target_date += dt.timedelta(days=1)
    target_dt = dt.datetime.combine(target_date, PRE_MARKET_REFRESH_TIME)
    delta = target_dt - now_t
    total_mins = max(0, int(delta.total_seconds() // 60))
    hrs, mins = divmod(total_mins, 60)
    return f"{hrs}h {mins}m ({target_date:%a %d %b}, 09:10 AM IST)"


def load_config():
    cfg_path = os.path.join(BASE_DIR, "config.json")
    file_cfg = {}
    if os.path.exists(cfg_path):
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                file_cfg = json.load(f)
        except Exception:
            pass
    return {
        "groww_totp_token": os.environ.get("GROWW_API_KEY", file_cfg.get("groww_totp_token", "")),
        "groww_totp_secret": os.environ.get("GROWW_TOTP_SECRET", file_cfg.get("groww_totp_secret", "")),
        "tg_token": os.environ.get("TG_TOKEN", file_cfg.get("tg_token", "")),
        "tg_chat_id": os.environ.get("TG_CHAT_ID", file_cfg.get("tg_chat_id", "")),
        "gsheet_url": os.environ.get("GSHEET_URL", file_cfg.get("gsheet_url", "")),
        "web_user": os.environ.get("WEB_USER", file_cfg.get("web_user", "admin")),
        "web_pass": os.environ.get("WEB_PASS", file_cfg.get("web_pass", "ars123")),
        "expected_static_ip": os.environ.get("EXPECTED_STATIC_IP", file_cfg.get("expected_static_ip", "")).strip(),
        "flask_secret": os.environ.get("FLASK_SECRET", file_cfg.get("flask_secret", secrets.token_hex(24))),
        "port": int(os.environ.get("PORT", file_cfg.get("port", 5000))),
    }


cfg = load_config()
groww = None
ACTIVE_INSTRUMENTS = {"CE": None, "PE": None}
LAST_CLOSED_CL = {"CE": 0.0, "PE": 0.0}

MFA_STORE = {}
LOGIN_ATTEMPTS = {}

# ==============================================================================
# 2. GLOBAL BOT STATE (SINGLE SOURCE OF TRUTH)
# ==============================================================================
def make_empty_grid():
    return {"p6": 0.0, "hi": 0.0, "m6": 0.0, "m12": 0.0, "m24": 0.0}


def make_empty_eval():
    return {
        "state": "IDLE",
        "mode_badge": "1ST TRADE MODE",
        "band": "-",
        "cl": 0.0,
        "ltp": 0.0,
        "entry_level": None,
        "entry_label": "-",
        "dist_pts": None,
        "dist_text": "Waiting...",
        "pullback_need_pts": 0.0,
        "pullback_line": 0.0,
        "pullback_text": "",
        "closer_switch": False,
        "highlight_key": None,
        "highlight_color": "none",
    }


BOT_STATE = {
    "version": VERSION,
    "status": "Initializing...",
    "banner_type": "info",
    "banner_text": f"Starting A-R-S Nifty 50 Algo Terminal {VERSION} (24/7 Engine)...",
    "paper_mode": PAPER_MODE,
    "connected": False,
    "api_state": "STANDBY",  # CONNECTED | STANDBY | DISCONNECTED
    "off_hours": False,
    "direction_mode": "AUTO",
    "paused": False,
    "lots": LOTS,
    "lot_size": LOT_SIZE,
    "max_affordable_lots": 1,
    "available_cash": 0.0,
    "margin_synced": False,
    "est_margin_per_lot": 15000.0,
    "tgt_pts": TGT_PTS,
    "sl_pts": SL_PTS,
    "day_max_profit": DAY_MAX_PROFIT,
    "day_max_loss": DAY_MAX_LOSS,
    "trades_count": 0,
    "day_pnl_pts": 0.0,
    "day_pnl_rs": 0.0,
    "est_charges_rs": 0.0,
    "real_net_pnl_rs": 0.0,
    "active_trade": False,
    "order_filled": False,
    "active_order_id": None,
    "active_sl_order_id": None,
    "active_lots_used": 0,
    "active_leg": "-",
    "active_zone": "-",
    "active_symbol": "-",
    "planned_entry": 0.0,
    "entry_price": 0.0,
    "sl_price": 0.0,
    "tgt_price": 0.0,
    "active_ltp": 0.0,
    "active_pts": 0.0,
    "trailed_be": False,
    "force_square_off": False,
    "manual_buy_leg": None,
    "reentry_leg": None,
    "reentry_price": 0.0,
    "sl_streak": 0,
    "cooldown_until": None,
    "expiry": "-",
    "is_expiry_day": False,
    "itm_offset": ITM_OFFSET,
    "preview_mode": True,
    "static_ip": "checking...",
    "static_ip_status": "INFO",
    "ist_drift_sec": 0.0,
    "nifty_spot": 0.0,
    "nifty_change": 0.0,
    "nifty_change_pct": 0.0,
    "nifty_high": 0.0,
    "nifty_low": 0.0,
    "vix_spot": 0.0,
    "vix_change_pct": 0.0,
    "ce_greeks": {"delta": "-", "iv": "-", "oi": "-"},
    "pe_greeks": {"delta": "-", "iv": "-", "oi": "-"},
    "holdings": [],
    "open_positions": [],
    "portfolio_updated": "-",
    "ce_symbol": "-",
    "pe_symbol": "-",
    "ce_strike": 0,
    "pe_strike": 0,
    "ce_ltp": 0.0,
    "pe_ltp": 0.0,
    "ce_grid": make_empty_grid(),
    "pe_grid": make_empty_grid(),
    "ce_eval": make_empty_eval(),
    "pe_eval": make_empty_eval(),
    "ce_candles": [],
    "pe_candles": [],
    "ce_markers": [],
    "pe_markers": [],
    "strategy_mode_badge": "1ST TRADE MODE",
    "thinking_state": "idle",
    "thinking_line": f"Initializing A-R-S {VERSION} 24/7 engine...",
    "thinking_logs": [],
    "logs": [],
    "trade_history": [],
    "filters": {
        "trail_be": False,
        "vwap_filter": False,
        "sl_cooldown": False,
        "expiry_cutoff": False,
    },
}


def tick_round(p):
    return round(round(float(p) / 0.05) * 0.05, 2)


def calc_est_charges(entry_p, exit_p, qty):
    turnover = (float(entry_p) + float(exit_p)) * qty
    return round((2.0 * EST_BROKERAGE_PER_ORDER) + (turnover * EST_CHARGES_PCT_TURNOVER), 2)


def format_active_status_line():
    if not BOT_STATE["active_trade"]:
        return BOT_STATE["thinking_line"]
    leg = BOT_STATE["active_leg"]
    ep = float(BOT_STATE["entry_price"] or 0.0)
    ltp = float(BOT_STATE["active_ltp"] or 0.0)
    tgt = float(BOT_STATE["tgt_price"] or 0.0)
    sl = float(BOT_STATE["sl_price"] or 0.0)
    if BOT_STATE["order_filled"]:
        pts = round(ltp - ep, 2) if ltp > 0 else 0.0
        return f"ACTIVE {leg} (FILLED) @ {ep:.2f} | LTP {ltp:.2f} ({pts:+.2f} pts) | TGT {tgt:.2f} | SL {sl:.2f}"
    if ltp > 0:
        diff = round(ep - ltp, 2)
        dir_txt = f"{abs(diff):.2f} pts below trigger" if diff >= 0 else f"{abs(diff):.2f} pts above trigger"
        return f"PENDING {leg} @ {ep:.2f} | LTP {ltp:.2f} ({dir_txt}) | TGT {tgt:.2f} | SL {sl:.2f}"
    return f"PENDING {leg} @ {ep:.2f} | Waiting for LTP | TGT {tgt:.2f} | SL {sl:.2f}"


def _clear_active_trade():
    BOT_STATE["active_trade"] = False
    BOT_STATE["order_filled"] = False
    BOT_STATE["active_order_id"] = None
    BOT_STATE["active_sl_order_id"] = None
    BOT_STATE["active_lots_used"] = 0
    BOT_STATE["active_leg"] = "-"
    BOT_STATE["active_zone"] = "-"
    BOT_STATE["active_symbol"] = "-"
    BOT_STATE["planned_entry"] = 0.0
    BOT_STATE["entry_price"] = 0.0
    BOT_STATE["sl_price"] = 0.0
    BOT_STATE["tgt_price"] = 0.0
    BOT_STATE["active_ltp"] = 0.0
    BOT_STATE["active_pts"] = 0.0
    BOT_STATE["trailed_be"] = False
    BOT_STATE["force_square_off"] = False


def reset_daily_state_for_new_day():
    global _LAST_THINK_SIG
    with STATE_LOCK:
        _LAST_THINK_SIG = ""
        THINK_RING.clear()
        LOG_RING.clear()
        ACTIVE_INSTRUMENTS["CE"] = None
        ACTIVE_INSTRUMENTS["PE"] = None
        LAST_CLOSED_CL["CE"] = 0.0
        LAST_CLOSED_CL["PE"] = 0.0
        BOT_STATE["trades_count"] = 0
        BOT_STATE["day_pnl_pts"] = 0.0
        BOT_STATE["day_pnl_rs"] = 0.0
        BOT_STATE["est_charges_rs"] = 0.0
        BOT_STATE["real_net_pnl_rs"] = 0.0
        BOT_STATE["trade_history"] = []
        BOT_STATE["ce_symbol"] = "-"
        BOT_STATE["pe_symbol"] = "-"
        BOT_STATE["ce_strike"] = 0
        BOT_STATE["pe_strike"] = 0
        BOT_STATE["ce_ltp"] = 0.0
        BOT_STATE["pe_ltp"] = 0.0
        BOT_STATE["ce_greeks"] = {"delta": "-", "iv": "-", "oi": "-"}
        BOT_STATE["pe_greeks"] = {"delta": "-", "iv": "-", "oi": "-"}
        BOT_STATE["ce_grid"] = make_empty_grid()
        BOT_STATE["pe_grid"] = make_empty_grid()
        BOT_STATE["ce_eval"] = make_empty_eval()
        BOT_STATE["pe_eval"] = make_empty_eval()
        BOT_STATE["ce_candles"] = []
        BOT_STATE["pe_candles"] = []
        BOT_STATE["ce_markers"] = []
        BOT_STATE["pe_markers"] = []
        BOT_STATE["reentry_leg"] = None
        BOT_STATE["reentry_price"] = 0.0
        BOT_STATE["sl_streak"] = 0
        BOT_STATE["cooldown_until"] = None
        BOT_STATE["strategy_mode_badge"] = "1ST TRADE MODE"
        BOT_STATE["thinking_logs"] = []
        BOT_STATE["logs"] = []
        BOT_STATE["preview_mode"] = True
        BOT_STATE["off_hours"] = False
        _clear_active_trade()


# ==============================================================================
# 3. SYSTEM PROTECTION (LOCK, SLEEP, STATIC IP, IST DRIFT, DIAGNOSTICS)
# ==============================================================================
def acquire_single_instance_lock():
    global _LOCK_HANDLE
    try:
        _LOCK_HANDLE = open(LOCK_FILE, "w")
        if platform.system() == "Windows":
            import msvcrt
            msvcrt.locking(_LOCK_HANDLE.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(_LOCK_HANDLE.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        _LOCK_HANDLE.write(f"{os.getpid()} | {now_ist().isoformat()}\n")
        _LOCK_HANDLE.flush()
    except Exception:
        print(f"ERROR: Another instance of groww_bot-{VERSION}.py is already running!", flush=True)
        sys.exit(1)


def release_single_instance_lock():
    global _LOCK_HANDLE, _SLEEP_PROC
    try:
        if _SLEEP_PROC:
            _SLEEP_PROC.terminate()
            _SLEEP_PROC = None
        if _LOCK_HANDLE:
            _LOCK_HANDLE.close()
            _LOCK_HANDLE = None
        if os.path.exists(LOCK_FILE):
            os.remove(LOCK_FILE)
    except Exception:
        pass


def prevent_system_sleep():
    global _SLEEP_PROC
    sys_name = platform.system()
    try:
        if sys_name == "Windows":
            import ctypes
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x00000001)
        elif sys_name == "Darwin":
            _SLEEP_PROC = subprocess.Popen(
                ["caffeinate", "-di", "-w", str(os.getpid())],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
    except Exception:
        pass


def check_static_ip(strict_live=None):
    is_live = (not BOT_STATE["paper_mode"]) if strict_live is None else strict_live
    ip = "UNKNOWN"
    for url in ("https://api.ipify.org", "https://ifconfig.me/ip"):
        try:
            r = requests.get(url, timeout=5)
            if r.status_code == 200 and r.text.strip():
                ip = r.text.strip()
                break
        except Exception:
            continue

    BOT_STATE["static_ip"] = ip
    exp = cfg.get("expected_static_ip", "")
    if not is_live:
        BOT_STATE["static_ip_status"] = "INFO" if not exp else ("OK" if ip == exp else "MISMATCH")
        return True
    if exp and ip != exp:
        BOT_STATE["static_ip_status"] = "MISMATCH"
        log(f"LIVE IP MISMATCH! Current={ip} | Expected={exp}", alert=True)
        return False
    BOT_STATE["static_ip_status"] = "OK" if exp else "INFO"
    return True


def check_ist_clock_drift():
    try:
        r = requests.get("https://worldtimeapi.org/api/timezone/Asia/Kolkata", timeout=5)
        if r.status_code == 200:
            srv_str = r.json().get("datetime", "")[:19]
            srv_dt = dt.datetime.strptime(srv_str, "%Y-%m-%dT%H:%M:%S")
            drift = round((now_ist() - srv_dt).total_seconds(), 2)
            BOT_STATE["ist_drift_sec"] = drift
            if abs(drift) > 5.0:
                log(f"IST Clock Drift Warning: {drift:+.1f}s vs NTP!", alert=True)
    except Exception:
        pass


def log_env_key_audit():
    checks = {
        "GROWW_API_KEY": bool(cfg.get("groww_totp_token")),
        "GROWW_TOTP_SECRET": bool(cfg.get("groww_totp_secret")),
        "TG_TOKEN": bool(cfg.get("tg_token")),
        "TG_CHAT_ID": bool(cfg.get("tg_chat_id")),
        "GSHEET_URL": bool(cfg.get("gsheet_url")),
    }
    summary = " | ".join(f"{k}: {'OK' if v else 'MISSING'}" for k, v in checks.items())
    log(f"🔑 .env Audit — {summary}")


# ==============================================================================
# 4. LOGGING, THINKING MONITOR, TELEGRAM, SNAPSHOTS & GOOGLE SHEET
# ==============================================================================
def _async_post(fn, *args, **kwargs):
    threading.Thread(target=fn, args=args, kwargs=kwargs, daemon=True).start()


def send_tg(msg):
    token, chat_id = cfg.get("tg_token", ""), cfg.get("tg_chat_id", "")
    if not token or not chat_id:
        return False
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data={"chat_id": chat_id, "text": msg},
            timeout=10,
        )
        return r.status_code == 200
    except Exception as e:
        print(f"TG send error: {e}", flush=True)
        return False


def send_tg_doc(path, caption=""):
    token, chat_id = cfg.get("tg_token", ""), cfg.get("tg_chat_id", "")
    if not token or not chat_id or not os.path.exists(path):
        return
    try:
        with open(path, "rb") as f:
            requests.post(
                f"https://api.telegram.org/bot{token}/sendDocument",
                data={"chat_id": chat_id, "caption": caption},
                files={"document": f},
                timeout=20,
            )
    except Exception as e:
        print(f"TG doc error: {e}", flush=True)


def log(msg, alert=False, category="system"):
    ts = now_ist().strftime("%H:%M:%S")
    entry = f"[{ts}] {msg}"
    print(entry, flush=True)
    with STATE_LOCK:
        LOG_RING.append({"ts": ts, "cat": category, "msg": msg})
        BOT_STATE["logs"] = list(LOG_RING)[-120:]
    try:
        with open(os.path.join(BASE_DIR, "bot_log.txt"), "a", encoding="utf-8") as f:
            f.write(f"{today_ist()} {entry}\n")
    except Exception:
        pass
    if alert:
        _async_post(send_tg, msg)


def record_thinking(state_key, line, dedupe_sig=None):
    global _LAST_THINK_SIG
    ts = now_ist().strftime("%H:%M:%S")
    with STATE_LOCK:
        BOT_STATE["thinking_state"] = state_key
        BOT_STATE["thinking_line"] = line
        sig = dedupe_sig if dedupe_sig is not None else f"{state_key}|{line}"
        if sig == _LAST_THINK_SIG:
            return
        _LAST_THINK_SIG = sig
        THINK_RING.append({"ts": ts, "state": state_key, "msg": line})
        BOT_STATE["thinking_logs"] = list(THINK_RING)
        LOG_RING.append({"ts": ts, "cat": "thinking", "msg": f"[THINK] {line}"})
        BOT_STATE["logs"] = list(LOG_RING)[-120:]


def add_chart_marker(leg_key, candle_dt, position, color, shape, text):
    ts = to_chart_ts(candle_dt)
    key = "ce_markers" if leg_key == "CE" else "pe_markers"
    with STATE_LOCK:
        BOT_STATE[key].append({"time": ts, "position": position, "color": color, "shape": shape, "text": text})
        BOT_STATE[key] = sorted(BOT_STATE[key], key=lambda m: m["time"])


def push_to_gsheet(row_dict):
    gs_url = cfg.get("gsheet_url", "").strip()
    if not gs_url:
        return
    try:
        requests.post(gs_url, json=row_dict, timeout=10)
    except Exception as e:
        log(f"Google Sheet sync note: {e}")


def _send_chart_snapshot_worker(symbol, candle_list, h_val, entry=None, sl=None, tgt=None, caption=""):
    if not candle_list or h_val <= 0:
        return
    img_path = os.path.join(BASE_DIR, f"snap_{symbol}_{int(time.time() * 1000)}.png")
    try:
        df = pd.DataFrame(candle_list, columns=["Date", "Open", "High", "Low", "Close"])
        df["Date"] = pd.to_datetime(df["Date"])
        df.set_index("Date", inplace=True)

        hlines = [h_val + 6, h_val, h_val - 6, h_val - 12, h_val - 24]
        colors = ["#bdf56e", "#38bdf8", "#cbd5e1", "#fbbf24", "#60a5fa"]
        if entry:
            hlines.append(entry); colors.append("#3b82f6")
        if sl:
            hlines.append(sl); colors.append("#f87171")
        if tgt:
            hlines.append(tgt); colors.append("#34d399")

        mpf.plot(
            df, type="candle", style="nightclouds",
            title=f"{symbol} (H+6..H-24)",
            hlines=dict(hlines=hlines, colors=colors, linewidths=0.9),
            savefig=dict(fname=img_path, dpi=110, bbox_inches="tight"),
            warn_too_much_data=2000,
        )
        token, chat_id = cfg.get("tg_token", ""), cfg.get("tg_chat_id", "")
        if token and chat_id and os.path.exists(img_path):
            with open(img_path, "rb") as f:
                requests.post(
                    f"https://api.telegram.org/bot{token}/sendPhoto",
                    data={"chat_id": chat_id, "caption": caption},
                    files={"photo": f},
                    timeout=20,
                )
    except Exception as e:
        print(f"Snapshot error ({symbol}): {e}", flush=True)
    finally:
        plt.close("all")
        try:
            if os.path.exists(img_path):
                os.remove(img_path)
        except Exception:
            pass


def send_chart_snapshot(symbol, candle_list, h_val, entry=None, sl=None, tgt=None, caption=""):
    _async_post(_send_chart_snapshot_worker, symbol, list(candle_list), h_val, entry, sl, tgt, caption)


# ==============================================================================
# 5. CSV SLIPPAGE TRACKER & ATOMIC STATE PERSISTENCE (4-LEVEL RECOVERY)
# ==============================================================================
def state_file_path(today_str):
    return os.path.join(BASE_DIR, f"state_{today_str}.json")


def save_daily_state_atomic(today_str, trades, pnl_pts, reentry_leg, reentry_price, sl_streak, cooldown_until):
    with STATE_LOCK:
        payload = {
            "date": today_str,
            "trades": trades,
            "day_pnl_pts": round(pnl_pts, 2),
            "reentry_leg": reentry_leg,
            "reentry_price": round(float(reentry_price or 0.0), 2),
            "sl_streak": sl_streak,
            "cooldown_until": cooldown_until.isoformat() if cooldown_until else None,
            "ce_markers": list(BOT_STATE.get("ce_markers", [])),
            "pe_markers": list(BOT_STATE.get("pe_markers", [])),
            "updated_at": now_ist().isoformat(),
        }
    target = state_file_path(today_str)
    tmp = target + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)
    except Exception as e:
        log(f"Atomic state save error: {e}")


def load_daily_state_atomic(today_str):
    p = state_file_path(today_str)
    if not os.path.exists(p):
        return None
    try:
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        log(f"Atomic state load error: {e}")
        return None


def record_csv(trade_no, symbol, leg_key, entry_t, planned_entry, actual_fill, exit_t, exit_p, reason, pts, lots_used):
    today_str = str(today_ist())
    qty = lots_used * LOT_SIZE
    rupees = round(pts * qty, 2)
    slippage = round(actual_fill - planned_entry, 2)
    charges = calc_est_charges(actual_fill, exit_p, qty)
    net_rs = round(rupees - charges, 2)

    fname = os.path.join(BASE_DIR, f"trades_{today_str}.csv")
    exists = os.path.exists(fname)
    try:
        with open(fname, "a", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            if not exists:
                w.writerow([
                    "Date", "Trade No", "Symbol", "Leg", "Lots", "Qty",
                    "Entry Time", "Planned Entry", "Actual Fill", "Slippage_Pts",
                    "Exit Time", "Exit Price", "Reason", "Points", "Rupees",
                    "Est_Charges", "Net_Rupees",
                ])
            w.writerow([
                today_str, trade_no, symbol, leg_key, lots_used, qty,
                entry_t, round(planned_entry, 2), round(actual_fill, 2), f"{slippage:+.2f}",
                exit_t, round(exit_p, 2), reason, f"{pts:+.2f}", f"{rupees:+.2f}",
                f"{charges:.2f}", f"{net_rs:+.2f}",
            ])
    except Exception as e:
        log(f"CSV write error: {e}")

    row_obj = {
        "trade_no": trade_no, "symbol": symbol, "leg": leg_key, "lots": lots_used,
        "entry_time": entry_t, "planned_entry": round(planned_entry, 2),
        "entry_price": round(actual_fill, 2), "slippage": slippage,
        "exit_time": exit_t, "exit_price": round(exit_p, 2),
        "reason": reason, "pts": round(pts, 2), "rs": rupees,
        "charges": charges, "net_rs": net_rs,
    }
    with STATE_LOCK:
        BOT_STATE["trade_history"].append(row_obj)

    _async_post(push_to_gsheet, {
        "date": today_str, "trade_no": trade_no, "symbol": symbol,
        "lots": lots_used, "qty": qty, "entry_time": entry_t,
        "entry_price": round(actual_fill, 2), "exit_time": exit_t,
        "exit_price": round(exit_p, 2), "reason": reason,
        "points": round(pts, 2), "rupees": rupees,
    })


def restore_state_from_csv(today_str):
    fname = os.path.join(BASE_DIR, f"trades_{today_str}.csv")
    if not os.path.exists(fname):
        return 0, 0.0, 0.0, 0.0, []
    trades, pts_sum, rs_sum, chg_sum = 0, 0.0, 0.0, 0.0
    history = []
    try:
        with open(fname, "r", encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                trades += 1
                pts = float(str(row.get("Points", "0")).replace("+", "") or 0)
                rs = float(str(row.get("Rupees", "0")).replace("+", "") or 0)
                lots_u = int(float(row.get("Lots", 1) or 1))
                planned = float(row.get("Planned Entry", row.get("Entry Price", 0)) or 0)
                actual = float(row.get("Actual Fill", row.get("Entry Price", 0)) or 0)
                slip = float(str(row.get("Slippage_Pts", actual - planned)).replace("+", "") or 0)
                exit_p = float(row.get("Exit Price", 0) or 0)
                chg = float(row.get("Est_Charges", calc_est_charges(actual, exit_p, lots_u * LOT_SIZE)) or 0)
                net_rs = float(str(row.get("Net_Rupees", rs - chg)).replace("+", "") or 0)

                pts_sum += pts
                rs_sum += rs
                chg_sum += chg
                history.append({
                    "trade_no": int(row.get("Trade No", trades)),
                    "symbol": row.get("Symbol", "-"),
                    "leg": row.get("Leg", "CE" if "CE" in str(row.get("Symbol", "")) else "PE"),
                    "lots": lots_u,
                    "entry_time": row.get("Entry Time", "-"),
                    "planned_entry": round(planned, 2),
                    "entry_price": round(actual, 2),
                    "slippage": round(slip, 2),
                    "exit_time": row.get("Exit Time", "-"),
                    "exit_price": round(exit_p, 2),
                    "reason": row.get("Reason", "-"),
                    "pts": round(pts, 2),
                    "rs": round(rs, 2),
                    "charges": round(chg, 2),
                    "net_rs": round(net_rs, 2),
                })
        log(f"♻️ CSV->UI Restored: trades={trades}, PnL={pts_sum:+.2f} pts (₹{rs_sum:+,.0f})", alert=True)
        return trades, round(pts_sum, 2), round(rs_sum, 2), round(chg_sum, 2), history
    except Exception as e:
        log(f"CSV restore error: {e}")
        return 0, 0.0, 0.0, 0.0, []


# ==============================================================================
# 6. GROWW 24/7 AUTH, WATCHDOG, MARKET DATA & SAFE EXECUTION
# ==============================================================================
def force_relogin(reason="Scheduled refresh", retries=5, wait_sec=15, send_alert=True):
    global groww, _CONSEC_API_FAILS
    with _AUTH_LOCK:
        last_err = None
        for attempt in range(1, retries + 1):
            try:
                if GrowwAPI is None:
                    raise RuntimeError("growwapi package is not installed.")
                if not cfg["groww_totp_token"] or not cfg["groww_totp_secret"]:
                    raise RuntimeError("GROWW_API_KEY or GROWW_TOTP_SECRET is empty!")
                totp_code = pyotp.TOTP(cfg["groww_totp_secret"]).now()
                access_token = GrowwAPI.get_access_token(
                    api_key=cfg["groww_totp_token"], totp=totp_code
                )
                groww = GrowwAPI(access_token)
                _CONSEC_API_FAILS = 0
                with STATE_LOCK:
                    BOT_STATE["connected"] = True
                    BOT_STATE["api_state"] = "STANDBY" if BOT_STATE["off_hours"] else "CONNECTED"
                mode = "PAPER MODE" if BOT_STATE["paper_mode"] else "LIVE REAL MONEY"
                log(f"✅ Groww Token Active ({reason}) [{mode}] — {now_ist():%H:%M:%S} IST", alert=send_alert)
                return True
            except Exception as e:
                last_err = e
                log(f"Groww login attempt {attempt}/{retries} failed ({reason}): {e}")
                if attempt < retries:
                    time.sleep(wait_sec)
        with STATE_LOCK:
            BOT_STATE["connected"] = False
            BOT_STATE["api_state"] = "DISCONNECTED"
        log(f"❌ Groww login failed ({reason}): {last_err}", alert=send_alert)
        return False


def _note_api_result(ok: bool):
    global _CONSEC_API_FAILS
    if ok:
        _CONSEC_API_FAILS = 0
        return
    _CONSEC_API_FAILS += 1
    if _CONSEC_API_FAILS >= 3:
        log("🔄 3 consecutive API errors — auto-relogin watchdog triggered!", alert=True)
        force_relogin(reason="Watchdog auto-reauth", retries=3, wait_sec=10)


def fetch_ltp(inst):
    if not groww or not inst:
        return 0.0
    try:
        sym = f"{inst['exch']}_{inst['symbol']}"
        res = groww.get_ltp(segment=inst.get("segment", "FNO"), exchange_trading_symbols=sym)
        if isinstance(res, dict):
            payload = res.get("payload") if isinstance(res.get("payload"), dict) else res
            val = payload.get(sym, res.get(sym, 0.0))
            _note_api_result(True)
            return float(val or 0.0)
    except Exception as e:
        log(f"LTP fetch error ({inst['symbol']}): {e}")
        _note_api_result(False)
    return 0.0


def verify_session_alive(nifty_inst):
    if fetch_ltp(nifty_inst) > 0:
        return True
    log("⚠️ Token recheck failed — issuing fresh token before 9:30 AM...", alert=True)
    return force_relogin(reason="Pre-market 09:29:15 recheck")


def candles(inst, start_dt, end_dt):
    if not groww or not inst:
        return []
    s_str = start_dt.strftime("%Y-%m-%d %H:%M:%S")
    e_str = end_dt.strftime("%Y-%m-%d %H:%M:%S")
    res = None
    try:
        if hasattr(groww, "get_historical_candles") and inst.get("groww_symbol"):
            res = groww.get_historical_candles(
                exchange=inst["exch"], segment=inst.get("segment", "FNO"),
                groww_symbol=inst["groww_symbol"], start_time=s_str, end_time=e_str,
                candle_interval="1minute",
            )
        else:
            res = groww.get_historical_candle_data(
                trading_symbol=inst["symbol"], exchange=inst["exch"],
                segment=inst.get("segment", "FNO"), start_time=s_str, end_time=e_str,
                interval_in_minutes=1,
            )
        _note_api_result(True)
    except Exception as e:
        log(f"Candle fetch error ({inst['symbol']}): {e}")
        _note_api_result(False)
        return []

    raw = []
    if isinstance(res, dict):
        raw = res.get("candles") or (res.get("payload") or {}).get("candles") or []

    out = []
    for row in raw:
        try:
            t_val = row[0]
            if isinstance(t_val, (int, float)):
                bar_dt = dt.datetime.fromtimestamp(t_val, tz=IST).replace(tzinfo=None)
            else:
                bar_dt = dt.datetime.fromisoformat(str(t_val).replace("Z", ""))
            out.append((bar_dt, float(row[1]), float(row[2]), float(row[3]), float(row[4])))
        except Exception:
            continue
    return sorted(out, key=lambda x: x[0])


def get_scrip_master(retries=3):
    if not groww:
        return []
    for i in range(1, retries + 1):
        try:
            df = groww.get_all_instruments()
            recs = df.to_dict("records") if hasattr(df, "to_dict") else list(df)
            if recs:
                return recs
        except Exception as e:
            log(f"Scrip master error ({i}/{retries}): {e}")
            time.sleep(5)
    return []


def get_dynamic_itm_offset(today, is_expiry_day):
    if is_expiry_day:
        return 50
    if today.weekday() == 2:
        return 100
    return ITM_OFFSET


def get_dynamic_lot_size(master):
    for item in master:
        if item.get("segment") == "FNO" and item.get("underlying_symbol") == "NIFTY" and item.get("lot_size"):
            try:
                return int(float(item["lot_size"]))
            except Exception:
                pass
    return LOT_SIZE


def pick_expiry(master, today):
    exps = set()
    for item in master:
        if item.get("segment") == "FNO" and item.get("underlying_symbol") == "NIFTY":
            e = str(item.get("expiry_date", ""))[:10]
            try:
                d = dt.datetime.strptime(e, "%Y-%m-%d").date()
                if d >= today:
                    exps.add(d)
            except Exception:
                pass
    s = sorted(exps)
    if not s:
        return today, False
    return s[0], (s[0] == today)


def get_opt(master, expiry, strike, opt_type):
    exp_str = expiry.strftime("%Y-%m-%d")
    for item in master:
        if (
            item.get("segment") == "FNO"
            and item.get("underlying_symbol") == "NIFTY"
            and str(item.get("expiry_date", "")).startswith(exp_str)
            and item.get("instrument_type") == opt_type
            and abs(float(item.get("strike_price", 0)) - strike) < 1
        ):
            return {
                "symbol": item["trading_symbol"],
                "groww_symbol": item.get("groww_symbol", ""),
                "exch": "NSE",
                "segment": "FNO",
            }
    return None


def safe_place(inst, side, otype, qty_override=None, price=0.0, trigger=None):
    if BOT_STATE["paper_mode"]:
        return f"PAPER-{int(time.time() * 1000)}"
    if not groww or not inst:
        return None
    try:
        qty = int(qty_override if qty_override is not None else BOT_STATE["lots"] * LOT_SIZE)
        kwargs = {
            "trading_symbol": inst["symbol"],
            "quantity": qty,
            "validity": "DAY",
            "exchange": inst["exch"],
            "segment": inst.get("segment", "FNO"),
            "product": "MIS",
            "order_type": otype,
            "transaction_type": side,
        }
        if price:
            kwargs["price"] = tick_round(price)
        if trigger:
            kwargs["trigger_price"] = tick_round(trigger)
        res = groww.place_order(**kwargs)
        oid = res.get("groww_order_id") or res.get("order_id") if isinstance(res, dict) else None
        return str(oid) if oid else None
    except Exception as e:
        log(f"❌ PLACE ORDER FAILED {side} {inst['symbol']}: {e}", alert=True)
        return None


def safe_cancel(order_id, segment="FNO"):
    if not order_id or str(order_id).startswith("PAPER-") or BOT_STATE["paper_mode"] or not groww:
        return True
    try:
        if hasattr(groww, "cancel_order"):
            groww.cancel_order(groww_order_id=str(order_id), segment=segment)
            log(f"🗑️ Cancelled pending order {order_id}")
            return True
    except Exception as e:
        log(f"safe_cancel note ({order_id}): {e}")
    return False


def get_order_fill_status(order_id, segment="FNO"):
    if not order_id or BOT_STATE["paper_mode"] or not groww:
        return False, 0.0, "PENDING"
    try:
        if hasattr(groww, "get_order_detail"):
            d = groww.get_order_detail(groww_order_id=str(order_id), segment=segment)
        elif hasattr(groww, "get_order_status"):
            d = groww.get_order_status(groww_order_id=str(order_id), segment=segment)
        else:
            return False, 0.0, "UNKNOWN"
        if isinstance(d, dict):
            payload = d.get("payload") if isinstance(d.get("payload"), dict) else d
            st = str(payload.get("order_status", payload.get("status", ""))).upper()
            avg_p = float(payload.get("average_fill_price", payload.get("avg_price", 0.0)) or 0.0)
            if st in ("EXECUTED", "COMPLETE", "FILLED"):
                return True, avg_p, st
            if st in ("REJECTED", "CANCELLED", "EXPIRED"):
                return False, 0.0, st
            return False, avg_p, st
    except Exception:
        pass
    return False, 0.0, "PENDING"


def get_live_net_qty(symbol):
    if BOT_STATE["paper_mode"] or not groww:
        return 1
    try:
        if hasattr(groww, "get_positions_for_user"):
            res = groww.get_positions_for_user(segment="FNO")
            positions = res.get("positions", []) if isinstance(res, dict) else (res or [])
            for p in positions:
                if p.get("trading_symbol") == symbol:
                    return int(float(p.get("quantity", 0) or 0))
        return 0
    except Exception as e:
        log(f"Position check error ({symbol}): {e}")
        return -1


def safe_exit_market(inst, sl_oid, qty):
    safe_cancel(sl_oid)
    if BOT_STATE["paper_mode"]:
        return True
    live_qty = get_live_net_qty(inst["symbol"])
    if live_qty == 0:
        log(f"ℹ️ {inst['symbol']} already flat at broker — skipping MARKET exit.")
        return False
    exit_qty = live_qty if live_qty > 0 else qty
    safe_place(inst, "SELL", "MARKET", qty_override=exit_qty)
    return True


def reconcile_live_broker_state(legs):
    if BOT_STATE["paper_mode"] or not groww:
        return None
    try:
        if hasattr(groww, "get_order_list"):
            ol = groww.get_order_list(segment="FNO")
            orders = ol.get("order_list", []) if isinstance(ol, dict) else (ol or [])
            syms = {legs[k]["symbol"] for k in ("CE", "PE") if legs.get(k)}
            for o in orders:
                st = str(o.get("order_status", "")).upper()
                sym = o.get("trading_symbol", "")
                oid = o.get("groww_order_id") or o.get("order_id")
                if sym in syms and st in ("OPEN", "PENDING", "TRIGGER_PENDING", "NEW"):
                    safe_cancel(oid, segment="FNO")
                    log(f"♻️ Cancelled orphan pending order {oid} ({sym})", alert=True)

        if hasattr(groww, "get_positions_for_user"):
            pos_res = groww.get_positions_for_user(segment="FNO")
            positions = pos_res.get("positions", []) if isinstance(pos_res, dict) else (pos_res or [])
            for p in positions:
                net_qty = int(float(p.get("quantity", 0) or 0))
                sym = p.get("trading_symbol", "")
                if net_qty > 0:
                    for k in ("CE", "PE"):
                        if legs.get(k) and legs[k]["symbol"] == sym:
                            avg_p = float(p.get("credit_price", p.get("avg_price", 0.0)) or 0.0)
                            lots_rec = max(1, net_qty // max(1, LOT_SIZE))
                            log(f"♻️ RECOVERED LIVE POSITION: {sym} x {lots_rec}L @ {avg_p}", alert=True)
                            return {"leg": k, "entry_price": avg_p, "lots_used": lots_rec}
    except Exception as e:
        log(f"Broker reconciliation note: {e}")
    return None


def refresh_market_telemetry():
    ce_l = fetch_ltp(ACTIVE_INSTRUMENTS.get("CE"))
    pe_l = fetch_ltp(ACTIVE_INSTRUMENTS.get("PE"))
    with STATE_LOCK:
        if ce_l > 0:
            BOT_STATE["ce_ltp"] = round(ce_l, 2)
        if pe_l > 0:
            BOT_STATE["pe_ltp"] = round(pe_l, 2)
        if BOT_STATE["active_trade"]:
            cur = BOT_STATE["ce_ltp"] if BOT_STATE["active_leg"] == "CE" else BOT_STATE["pe_ltp"]
            if cur > 0:
                BOT_STATE["active_ltp"] = cur
                BOT_STATE["active_pts"] = round(cur - BOT_STATE["entry_price"], 2)

    if not groww:
        return
    try:
        q_n = groww.get_quote(exchange=groww.EXCHANGE_NSE, segment=groww.SEGMENT_CASH, trading_symbol="NIFTY")
        if isinstance(q_n, dict):
            ohlc = q_n.get("ohlc", {})
            ltp = q_n.get("last_price") or ohlc.get("close", 0)
            if ltp:
                with STATE_LOCK:
                    BOT_STATE["nifty_spot"] = round(float(ltp), 2)
                    BOT_STATE["nifty_change"] = round(float(q_n.get("day_change", 0) or 0), 2)
                    BOT_STATE["nifty_change_pct"] = round(float(q_n.get("day_change_perc", 0) or 0), 2)
                    BOT_STATE["nifty_high"] = round(float(ohlc.get("high", ltp) or ltp), 2)
                    BOT_STATE["nifty_low"] = round(float(ohlc.get("low", ltp) or ltp), 2)
    except Exception:
        pass
    try:
        q_v = groww.get_quote(exchange=groww.EXCHANGE_NSE, segment=groww.SEGMENT_CASH, trading_symbol="INDIAVIX")
        if isinstance(q_v, dict):
            v_ltp = q_v.get("last_price") or q_v.get("ohlc", {}).get("close", 0)
            if v_ltp:
                with STATE_LOCK:
                    BOT_STATE["vix_spot"] = round(float(v_ltp), 2)
                    BOT_STATE["vix_change_pct"] = round(float(q_v.get("day_change_perc", 0) or 0), 2)
    except Exception:
        pass
    if BOT_STATE["expiry"] != "-" and (BOT_STATE["ce_strike"] or BOT_STATE["pe_strike"]):
        try:
            oc = groww.get_option_chain(exchange=groww.EXCHANGE_NSE, underlying="NIFTY", expiry_date=BOT_STATE["expiry"])
            strikes = oc.get("strikes", {}) if isinstance(oc, dict) else {}
            for leg_k, st_key in (("ce", "ce_strike"), ("pe", "pe_strike")):
                node = strikes.get(str(int(BOT_STATE[st_key])), {}).get(leg_k.upper(), {})
                if node:
                    g = node.get("greeks", {})
                    with STATE_LOCK:
                        BOT_STATE[f"{leg_k}_greeks"] = {
                            "delta": round(float(g.get("delta", 0) or 0), 2),
                            "iv": f"{round(float(g.get('iv', 0) or 0), 1)}%",
                            "oi": f"{int(node.get('open_interest', 0) or 0):,}",
                        }
        except Exception:
            pass


def refresh_portfolio():
    if not groww:
        return False
    try:
        if hasattr(groww, "get_available_margin_details"):
            m = groww.get_available_margin_details()
            payload = m.get("payload") if isinstance(m.get("payload"), dict) else m
            cash = float(payload.get("clear_cash", payload.get("fno_margin_details", {}).get("option_buy_balance_available", 0.0)) or 0.0)
            est_per_lot = max(5000.0, float(BOT_STATE.get("ce_ltp") or 200.0) * LOT_SIZE)
            with STATE_LOCK:
                BOT_STATE["available_cash"] = round(cash, 2)
                BOT_STATE["margin_synced"] = True
                BOT_STATE["est_margin_per_lot"] = round(est_per_lot, 2)
                BOT_STATE["max_affordable_lots"] = max(1, int(cash // est_per_lot)) if cash > 0 else 1
        if hasattr(groww, "get_holdings_for_user"):
            h_res = groww.get_holdings_for_user()
            h_list = (h_res.get("holdings") if isinstance(h_res, dict) else h_res) or []
            with STATE_LOCK:
                BOT_STATE["holdings"] = h_list
        if hasattr(groww, "get_positions_for_user"):
            p_res = groww.get_positions_for_user(segment="FNO")
            p_list = (p_res.get("positions") if isinstance(p_res, dict) else p_res) or []
            with STATE_LOCK:
                BOT_STATE["open_positions"] = [p for p in p_list if int(float(p.get("quantity", 0) or 0)) != 0]
        with STATE_LOCK:
            BOT_STATE["portfolio_updated"] = now_ist().strftime("%H:%M:%S IST")
        return True
    except Exception as e:
        log(f"Portfolio sync note: {e}")
        return False


def update_dashboard_candles(legs, today):
    start_dt = dt.datetime.combine(today, dt.time(9, 15))
    end_dt = now_ist()
    now_min = end_dt.replace(second=0, microsecond=0)
    for k in ("CE", "PE"):
        inst = legs.get(k)
        if not inst:
            continue
        c = candles(inst, start_dt, end_dt)
        if c:
            completed = [x for x in c if x[0] < now_min]
            if completed:
                LAST_CLOSED_CL[k] = completed[-1][4]
            lk = k.lower()
            with STATE_LOCK:
                BOT_STATE[f"{lk}_candles"] = [
                    {"time": to_chart_ts(x[0]), "open": x[1], "high": x[2], "low": x[3], "close": x[4]}
                    for x in c
                ]


def fetch_daily_nifty_and_legs(today, nifty_inst, master):
    idx = []
    for attempt in range(1, 7):
        idx_all = candles(nifty_inst, dt.datetime.combine(today, dt.time(9, 15)), now_ist())
        if idx_all:
            idx = [x for x in idx_all if x[0].hour == 9 and x[0].minute == 28] or [idx_all[-1]]
            break
        log(f"⏳ Waiting for live Nifty candles (attempt {attempt}/6)...")
        if attempt == 3:
            force_relogin(reason="09:28 candle fetch retry")
        time.sleep(8)

    if not idx:
        if fetch_ltp(nifty_inst) > 0:
            log("⚠️ Historical candle API lagged, but Nifty LTP is live! Retrying...", alert=True)
            return None, None, None
        return [], None, None

    atm = round(idx[0][4] / 50) * 50
    expiry, is_expiry_day = pick_expiry(master, today)
    dyn_off = get_dynamic_itm_offset(today, is_expiry_day)
    legs = {
        "CE": get_opt(master, expiry, atm - dyn_off, "CE"),
        "PE": get_opt(master, expiry, atm + dyn_off, "PE"),
    }
    if not legs["CE"] or not legs["PE"]:
        log("❌ Option legs missing from scrip master — will retry.", alert=True)
        return None, None, None

    trackers = {}
    leg_candles = {}
    for k, leg in legs.items():
        h_val = 0.0
        for attempt in range(1, 5):
            c = candles(
                leg,
                dt.datetime.combine(today, START_RANGE),
                dt.datetime.combine(today, END_RANGE) + dt.timedelta(minutes=1),
            )
            if c:
                h_val = round(max(x[2] for x in c), 2)
                if h_val > 0:
                    trackers[k] = make_leg_tracker(h_val)
                    leg_candles[k] = c
                    break
            log(f"⏳ Retrying 9:16-9:29 candles for {k} ({attempt}/4)...")
            time.sleep(5)
        if k not in trackers:
            log(f"❌ Invalid H=0.0 for {k} — refusing to start with corrupted levels!", alert=True)
            return None, None, None

    return legs, trackers, (expiry, is_expiry_day, atm - dyn_off, atm + dyn_off, dyn_off, leg_candles)


# ==============================================================================
# 7. SINGLE SOURCE OF TRUTH: LOCKED v6 STRATEGY ENGINE
# ==============================================================================
def make_leg_tracker(h_val):
    h = round(float(h_val), 2)
    return {"H": h, "M": round(h - 12.0, 2), "L": round(h - 24.0, 2), "zone_low": round(h - 6.0, 2), "zone_high": round(h + 6.0, 2)}


def tracker_to_grid(tracker):
    return {"p6": tracker["zone_high"], "hi": tracker["H"], "m6": tracker["zone_low"], "m12": tracker["M"], "m24": tracker["L"]}


def get_angel_entry_level(cl, grid, trades_done, is_expiry_day):
    if trades_done == 0:
        if cl >= grid["m12"]:
            return grid["p6"], "1ST: H+6", "p6"
        if cl <= grid["m24"]:
            return grid["m6"], "1ST: H-6", "m6"
        return grid["hi"], "1ST: H", "hi"
    else:
        if cl > grid["m12"]:
            return None, None, None
        if (not is_expiry_day) and cl <= grid["m24"]:
            return grid["m6"], "NEXT: H-6", "m6"
        return grid["hi"], "NEXT: H", "hi"


def _candle_band_label(cl, grid):
    if cl <= grid["m24"]:
        return "<= H-24"
    if cl >= grid["m12"]:
        return ">= H-12"
    return "H-24..H-12"


def evaluate_leg_entry_and_switch(ce_cl, pe_cl, ce_ltp, pe_ltp, ce_grid, pe_grid, trades_done, is_expiry_day, reentry_leg=None, reentry_price=0.0):
    if reentry_leg in ("CE", "PE"):
        mode_badge = "RE-ENTRY ACTIVE"
    elif trades_done == 0:
        mode_badge = "1ST TRADE MODE"
    else:
        mode_badge = "EXPIRY: NO H-6" if is_expiry_day else "2ND+ TRADE MODE"

    results = {}
    for leg_k, cl, ltp, grid in (("CE", ce_cl, ce_ltp, ce_grid), ("PE", pe_cl, pe_ltp, pe_grid)):
        ev = make_empty_eval()
        ev["mode_badge"] = mode_badge
        ev["cl"] = round(float(cl or 0.0), 2)
        ev["ltp"] = round(float(ltp or 0.0), 2)
        if not grid or grid["hi"] <= 0 or cl <= 0:
            results[leg_k] = ev
            continue

        ev["band"] = _candle_band_label(cl, grid)
        if reentry_leg == leg_k and reentry_price > 0:
            ev["state"] = "REENTRY"
            ev["entry_level"] = round(reentry_price, 2)
            ev["entry_label"] = f"RE-ENTRY @ {reentry_price:.2f}"
            if ltp > 0:
                d = round(reentry_price - ltp, 2)
                ev["dist_pts"] = d
                ev["dist_text"] = f"{d:.2f} pts away" if d >= 0 else f"{abs(d):.2f} pts above"
            ev["highlight_key"] = "hi"
            ev["highlight_color"] = "lime"
            results[leg_k] = ev
            continue

        lvl, lbl, hkey = get_angel_entry_level(cl, grid, trades_done, is_expiry_day)
        if lvl is None:
            need = round(cl - grid["m12"], 2)
            ev["state"] = "WAIT_PULLBACK"
            ev["pullback_need_pts"] = need
            ev["pullback_line"] = grid["m12"]
            ev["pullback_text"] = f"Need close <= {grid['m12']:.2f} (H-12) — {need:.2f} pts above"
            ev["dist_text"] = f"Pullback {need:.2f} pts"
            ev["highlight_key"] = "m12"
            ev["highlight_color"] = "amber"
        else:
            ev["state"] = "READY"
            ev["entry_level"] = round(lvl, 2)
            ev["entry_label"] = lbl
            ev["highlight_key"] = hkey
            ev["highlight_color"] = "lime"
            if ltp > 0:
                d = round(lvl - ltp, 2)
                ev["dist_pts"] = d
                ev["dist_text"] = f"{d:.2f} pts away" if d >= 0 else f"Pullback {abs(d):.2f} pts"
            else:
                ev["dist_text"] = f"Target @ {lvl:.2f}"
        results[leg_k] = ev

    ce_ev, pe_ev = results["CE"], results["PE"]
    ce_d, pe_d = ce_ev["dist_pts"], pe_ev["dist_pts"]
    ce_valid = ce_ev["state"] in ("READY", "REENTRY") and ce_d is not None and ce_d >= 0
    pe_valid = pe_ev["state"] in ("READY", "REENTRY") and pe_d is not None and pe_d >= 0

    if ce_valid and pe_valid:
        if (pe_d + 3.0) < ce_d:
            pe_ev["closer_switch"] = True
        elif (ce_d + 3.0) < pe_d:
            ce_ev["closer_switch"] = True
    elif pe_valid and not ce_valid:
        pe_ev["closer_switch"] = True
    elif ce_valid and not pe_valid:
        ce_ev["closer_switch"] = True

    with STATE_LOCK:
        BOT_STATE["strategy_mode_badge"] = mode_badge
        BOT_STATE["ce_eval"] = ce_ev
        BOT_STATE["pe_eval"] = pe_ev

    if BOT_STATE["paused"]:
        record_thinking("idle", "Bot paused by user — standing by.", "paused")
    elif BOT_STATE["active_trade"]:
        t_state = "lock" if BOT_STATE["order_filled"] else "scan"
        line = format_active_status_line()
        record_thinking(t_state, line, f"active|{BOT_STATE['active_leg']}|{BOT_STATE['order_filled']}|{round(BOT_STATE['active_ltp'], 1)}")
    else:
        ce_sum = f"CE: WAIT_PULLBACK (cl {ce_ev['cl']:.1f} > H-12 {ce_ev['pullback_line']:.1f})" if ce_ev["state"] == "WAIT_PULLBACK" else f"CE: {ce_ev['entry_label']} @ {ce_ev['entry_level']} ({ce_ev['dist_text']})"
        pe_sum = f"PE: WAIT_PULLBACK (cl {pe_ev['cl']:.1f} > H-12 {pe_ev['pullback_line']:.1f})" if pe_ev["state"] == "WAIT_PULLBACK" else f"PE: {pe_ev['entry_label']} @ {pe_ev['entry_level']} ({pe_ev['dist_text']})"
        near = (ce_valid and ce_d <= 3.0) or (pe_valid and pe_d <= 3.0)
        t_state = "dive" if near else ("scan" if (ce_valid or pe_valid) else "wait")
        record_thinking(t_state, f"Monitoring {BOT_STATE['direction_mode']} | {ce_sum}  •  {pe_sum}")

    return ce_ev, pe_ev


def wait_and_adjust_entry(leg_key, inst, entry, grid, is_first, is_expiry_day, is_reentry, opp_key, opp_inst, opp_grid, today, legs, trades_done):
    last_candle_min = None
    allow_m6 = not is_expiry_day
    planned_entry = float(entry)
    lots_used = int(BOT_STATE["lots"])

    with STATE_LOCK:
        BOT_STATE["active_trade"] = True
        BOT_STATE["order_filled"] = False
        BOT_STATE["active_lots_used"] = lots_used
        BOT_STATE["active_leg"] = leg_key
        BOT_STATE["active_zone"] = "RE-ENTRY" if is_reentry else "PENDING SL-LIMIT"
        BOT_STATE["active_symbol"] = inst["symbol"]
        BOT_STATE["planned_entry"] = planned_entry
        BOT_STATE["entry_price"] = entry
        BOT_STATE["sl_price"] = round(entry - float(BOT_STATE["sl_pts"]), 2)
        BOT_STATE["tgt_price"] = round(entry + float(BOT_STATE["tgt_pts"]), 2)
        BOT_STATE["status"] = f"Pending {leg_key} SL-Limit @ {entry:.2f}"

    log(f"⏳ [{leg_key}] PENDING SL-LIMIT BUY @ {entry} (SL:{BOT_STATE['sl_price']} | TGT:{BOT_STATE['tgt_price']} | {lots_used}L)", alert=True)
    oid = safe_place(inst, "BUY", "SL", qty_override=lots_used * LOT_SIZE, price=tick_round(entry + 1.0), trigger=tick_round(entry))
    BOT_STATE["active_order_id"] = oid
    if oid is None and not BOT_STATE["paper_mode"]:
        _clear_active_trade()
        return "CANCEL", planned_entry, entry, lots_used

    while now_ist().time() < HARD_EXIT_TIME:
        if BOT_STATE["force_square_off"]:
            BOT_STATE["force_square_off"] = False
            safe_cancel(oid)
            _clear_active_trade()
            return "CANCEL", planned_entry, entry, lots_used

        if now_ist().time() >= ENTRY_CUTOFF_TIME:
            safe_cancel(oid)
            log(f"⏰ [{leg_key}] 3:00 PM ENTRY CUTOFF — Pending order cancelled.", alert=True)
            _clear_active_trade()
            return "CANCEL", planned_entry, entry, lots_used

        time.sleep(3.5)
        now_t = now_ist()
        cur_min = now_t.replace(second=0, microsecond=0)

        new_bar = False
        if cur_min != last_candle_min and now_t.second >= 4:
            last_candle_min = cur_min
            update_dashboard_candles(legs, today)
            new_bar = True

        refresh_market_telemetry()
        ltp = BOT_STATE["ce_ltp"] if leg_key == "CE" else BOT_STATE["pe_ltp"]
        BOT_STATE["active_ltp"] = ltp
        record_thinking("scan", format_active_status_line(), f"pend|{leg_key}|{round(ltp, 1)}")

        if BOT_STATE["paper_mode"]:
            if ltp > 0 and ltp >= entry:
                return "FILLED", planned_entry, entry, lots_used
        else:
            filled, avg_fill, st = get_order_fill_status(oid)
            if filled:
                return "FILLED", planned_entry, (avg_fill if avg_fill > 0 else entry), lots_used
            if st in ("REJECTED", "CANCELLED", "EXPIRED"):
                log(f"⚠️ [{leg_key}] Order {oid} ended: {st}", alert=True)
                _clear_active_trade()
                return "CANCEL", planned_entry, entry, lots_used

        if not is_reentry and opp_inst and opp_grid and LAST_CLOSED_CL["CE"] > 0 and LAST_CLOSED_CL["PE"] > 0:
            ce_ev, pe_ev = evaluate_leg_entry_and_switch(
                LAST_CLOSED_CL["CE"], LAST_CLOSED_CL["PE"],
                BOT_STATE["ce_ltp"], BOT_STATE["pe_ltp"],
                grid if leg_key == "CE" else opp_grid,
                opp_grid if leg_key == "CE" else grid,
                trades_done, is_expiry_day,
            )
            opp_ev = pe_ev if leg_key == "CE" else ce_ev
            cur_ev = ce_ev if leg_key == "CE" else pe_ev
            if opp_ev["closer_switch"] and opp_ev["state"] == "READY" and opp_ev["dist_pts"] is not None and opp_ev["dist_pts"] >= 0:
                if cur_ev["dist_pts"] is None or (opp_ev["dist_pts"] + 3.0) < cur_ev["dist_pts"]:
                    safe_cancel(oid)
                    log(f"🔄 CLOSER SWITCH: {leg_key} ({cur_ev['dist_text']}) -> {opp_key} ({opp_ev['dist_text']})", alert=True)
                    _clear_active_trade()
                    return "SWITCH", opp_key, opp_ev["entry_level"], lots_used

        if not is_reentry and new_bar:
            cl = LAST_CLOSED_CL[leg_key]
            if cl > 0:
                new_entry = entry
                if is_first:
                    if cl <= grid["m24"] and entry > grid["m6"]:
                        new_entry = grid["m6"]
                    elif cl <= grid["m12"] and entry > grid["hi"]:
                        new_entry = grid["hi"]
                else:
                    if allow_m6 and cl <= grid["m24"] and entry > grid["m6"]:
                        new_entry = grid["m6"]

                if new_entry < entry:
                    safe_cancel(oid)
                    entry = new_entry
                    planned_entry = entry
                    with STATE_LOCK:
                        BOT_STATE["planned_entry"] = planned_entry
                        BOT_STATE["entry_price"] = entry
                        BOT_STATE["sl_price"] = round(entry - float(BOT_STATE["sl_pts"]), 2)
                        BOT_STATE["tgt_price"] = round(entry + float(BOT_STATE["tgt_pts"]), 2)
                    log(f"📉 [{leg_key}] ENTRY ADJUSTED DOWN to {entry} on close {cl}", alert=True)
                    oid = safe_place(inst, "BUY", "SL", qty_override=lots_used * LOT_SIZE, price=tick_round(entry + 1.0), trigger=tick_round(entry))
                    BOT_STATE["active_order_id"] = oid

    safe_cancel(oid)
    _clear_active_trade()
    return "CANCEL", planned_entry, entry, lots_used


def _accumulate_pnl(pts, lots_used, entry_p, exit_p):
    qty = lots_used * LOT_SIZE
    rs = round(pts * qty, 2)
    chg = calc_est_charges(entry_p, exit_p, qty)
    with STATE_LOCK:
        BOT_STATE["day_pnl_pts"] = round(BOT_STATE["day_pnl_pts"] + pts, 2)
        BOT_STATE["day_pnl_rs"] = round(BOT_STATE["day_pnl_rs"] + rs, 2)
        BOT_STATE["est_charges_rs"] = round(BOT_STATE["est_charges_rs"] + chg, 2)
        BOT_STATE["real_net_pnl_rs"] = round(BOT_STATE["day_pnl_rs"] - BOT_STATE["est_charges_rs"], 2)


def execute_triggered_trade(leg_key, zone_name, inst, planned_entry, entry_price, tracker, trade_no, legs, today, lots_used=None):
    lots_used = int(lots_used if lots_used is not None else BOT_STATE["lots"])
    sl_pts = float(BOT_STATE["sl_pts"])
    tgt_pts = float(BOT_STATE["tgt_pts"])
    sl = round(entry_price - sl_pts, 2)
    tgt = round(entry_price + tgt_pts, 2)
    trailed_be = False
    entry_dt = now_ist()
    entry_time = entry_dt.strftime("%H:%M:%S")
    h_val = tracker["H"]
    qty = lots_used * LOT_SIZE

    with STATE_LOCK:
        BOT_STATE["active_trade"] = True
        BOT_STATE["order_filled"] = True
        BOT_STATE["active_lots_used"] = lots_used
        BOT_STATE["active_leg"] = leg_key
        BOT_STATE["active_zone"] = zone_name
        BOT_STATE["active_symbol"] = inst["symbol"]
        BOT_STATE["planned_entry"] = planned_entry
        BOT_STATE["entry_price"] = entry_price
        BOT_STATE["sl_price"] = sl
        BOT_STATE["tgt_price"] = tgt
        BOT_STATE["active_ltp"] = entry_price
        BOT_STATE["active_pts"] = 0.0
        BOT_STATE["trailed_be"] = False
        BOT_STATE["force_square_off"] = False
        BOT_STATE["status"] = f"Active {leg_key} @ {entry_price:.2f}"

    sl_oid = None
    if not BOT_STATE["paper_mode"]:
        sl_oid = safe_place(inst, "SELL", "SL", qty_override=qty, price=tick_round(sl - 1.0), trigger=tick_round(sl))
        BOT_STATE["active_sl_order_id"] = sl_oid
        if sl_oid is None:
            log(f"CRITICAL: SL order FAILED for {inst['symbol']} — checking net qty & exiting!", alert=True)
            safe_exit_market(inst, None, qty)
            _clear_active_trade()
            return 0.0, "SL", entry_price, lots_used

    add_chart_marker(leg_key, entry_dt, "belowBar", "#bdf56e", "arrowUp", f"BUY @ {entry_price}")
    log(f"🟢 [{leg_key}] ENTRY FILLED [{zone_name}]: {inst['symbol']} @ {entry_price} ({lots_used}L) | TGT (+{tgt_pts}): {tgt} | SL (-{sl_pts}): {sl}", alert=True)
    send_chart_snapshot(inst["symbol"], candles(inst, dt.datetime.combine(today, dt.time(9, 15)), now_ist()), h_val, entry_price, sl, tgt,
                        caption=f"🟢 [{leg_key}] BUY FILLED [{zone_name}]: {inst['symbol']}\n🔵 Entry: {entry_price} | 🟢 TGT (+{tgt_pts}): {tgt} | 🔴 SL (-{sl_pts}): {sl}")

    last_bar_min = None
    while now_ist().time() < HARD_EXIT_TIME:
        if BOT_STATE["force_square_off"]:
            safe_exit_market(inst, sl_oid, qty)
            exit_p = BOT_STATE["active_ltp"] or entry_price
            pts = round(exit_p - entry_price, 2)
            add_chart_marker(leg_key, now_ist(), "aboveBar", "#f59e0b", "arrowDown", f"SQ-OFF @ {exit_p}")
            log(f"🛑 [{leg_key}] MANUAL SQUARE OFF: {inst['symbol']} @ {exit_p} ({pts:+.2f} pts)", alert=True)
            record_csv(trade_no, inst["symbol"], leg_key, entry_time, planned_entry, entry_price, now_ist().strftime("%H:%M:%S"), exit_p, "MANUAL EXIT", pts, lots_used)
            _clear_active_trade()
            return pts, "MANUAL", exit_p, lots_used

        time.sleep(3.5)
        cur_min = now_ist().replace(second=0, microsecond=0)
        if cur_min != last_bar_min and now_ist().second >= 4:
            last_bar_min = cur_min
            update_dashboard_candles(legs, today)
            refresh_portfolio()

        refresh_market_telemetry()
        cur_ltp = BOT_STATE["ce_ltp"] if leg_key == "CE" else BOT_STATE["pe_ltp"]
        if cur_ltp <= 0:
            continue
        with STATE_LOCK:
            BOT_STATE["active_ltp"] = cur_ltp
            BOT_STATE["active_pts"] = round(cur_ltp - entry_price, 2)
        record_thinking("lock", format_active_status_line(), f"fill|{leg_key}|{round(cur_ltp, 1)}")

        if BOT_STATE["filters"].get("trail_be") and not trailed_be and cur_ltp >= entry_price + TRAIL_TRIGGER_PTS:
            sl = round(entry_price + TRAIL_LOCK_PTS, 2)
            BOT_STATE["sl_price"] = sl
            BOT_STATE["trailed_be"] = True
            trailed_be = True
            log(f"🛡️ [{leg_key}] SL trailed to Entry+{TRAIL_LOCK_PTS} ({sl})", alert=True)

        if cur_ltp <= sl:
            if not BOT_STATE["paper_mode"]:
                sl_filled, _, _ = get_order_fill_status(sl_oid)
                if not sl_filled:
                    safe_exit_market(inst, sl_oid, qty)
            pts = round(sl - entry_price, 2)
            lbl = "TRAIL SL HIT" if trailed_be else "SL HIT"
            add_chart_marker(leg_key, now_ist(), "aboveBar", "#f87171", "arrowDown", f"SL @ {sl}")
            log(f"🔴 [{leg_key}] {lbl} [{zone_name}]: {inst['symbol']} @ {sl} ({pts:+.2f} pts)", alert=True)
            send_chart_snapshot(inst["symbol"], candles(inst, dt.datetime.combine(today, dt.time(9, 15)), now_ist()), h_val, entry_price, sl, tgt,
                                caption=f"🔴 [{leg_key}] {lbl} [{zone_name}]: {inst['symbol']} ({pts:+.2f} pts)")
            record_csv(trade_no, inst["symbol"], leg_key, entry_time, planned_entry, entry_price, now_ist().strftime("%H:%M:%S"), sl, lbl, pts, lots_used)
            _clear_active_trade()
            return pts, "SL", sl, lots_used

        if cur_ltp >= tgt:
            safe_cancel(sl_oid)
            if not BOT_STATE["paper_mode"]:
                live_qty = get_live_net_qty(inst["symbol"])
                if live_qty > 0:
                    safe_place(inst, "SELL", "LIMIT", qty_override=live_qty, price=tick_round(tgt))
            add_chart_marker(leg_key, now_ist(), "aboveBar", "#34d399", "arrowDown", f"TGT @ {tgt}")
            log(f"✅ [{leg_key}] TARGET HIT [{zone_name}]: {inst['symbol']} @ {tgt} (+{tgt_pts} pts)", alert=True)
            send_chart_snapshot(inst["symbol"], candles(inst, dt.datetime.combine(today, dt.time(9, 15)), now_ist()), h_val, entry_price, sl, tgt,
                                caption=f"✅ [{leg_key}] TARGET HIT [{zone_name}]: {inst['symbol']} (+{tgt_pts} pts)")
            record_csv(trade_no, inst["symbol"], leg_key, entry_time, planned_entry, entry_price, now_ist().strftime("%H:%M:%S"), tgt, "TARGET HIT", tgt_pts, lots_used)
            _clear_active_trade()
            return tgt_pts, "TGT", tgt, lots_used

    exit_p = BOT_STATE["active_ltp"] or entry_price
    pts = round(exit_p - entry_price, 2)
    safe_exit_market(inst, sl_oid, qty)
    add_chart_marker(leg_key, now_ist(), "aboveBar", "#fbbf24", "arrowDown", f"TIME @ {exit_p}")
    log(f"⏰ [{leg_key}] 3:18 PM TIME EXIT: {inst['symbol']} @ {exit_p} ({pts:+.2f} pts)", alert=True)
    record_csv(trade_no, inst["symbol"], leg_key, entry_time, planned_entry, entry_price, now_ist().strftime("%H:%M:%S"), exit_p, "TIME EXIT", pts, lots_used)
    _clear_active_trade()
    return pts, "TIME", exit_p, lots_used


# ==============================================================================
# 8. TELEGRAM REMOTE COMMANDS
# ==============================================================================
def start_telegram_commands():
    token = cfg.get("tg_token", "")
    chat_id = str(cfg.get("tg_chat_id", "")).strip()
    if not token or not chat_id:
        return
    offset = 0
    while True:
        try:
            r = requests.get(f"https://api.telegram.org/bot{token}/getUpdates", params={"offset": offset, "timeout": 25}, timeout=35)
            if r.status_code != 200:
                time.sleep(5)
                continue
            for u in r.json().get("result", []):
                offset = u["update_id"] + 1
                msg = u.get("message") or {}
                if str(msg.get("chat", {}).get("id", "")) != chat_id:
                    continue
                txt = (msg.get("text") or "").strip().split()
                if not txt:
                    continue
                cmd = txt[0].lower().split("@")[0]
                if cmd == "/status":
                    line = format_active_status_line() if BOT_STATE["active_trade"] else BOT_STATE["thinking_line"]
                    send_tg(
                        f"📡 {VERSION} | {BOT_STATE['status']}\n"
                        f"API: {BOT_STATE['api_state']} | Mode: {'PAPER' if BOT_STATE['paper_mode'] else 'LIVE'} | Paused: {BOT_STATE['paused']}\n"
                        f"Lots: {BOT_STATE['lots']} | Trades: {BOT_STATE['trades_count']}\n"
                        f"{line}"
                    )
                elif cmd == "/pnl":
                    send_tg(f"💰 Day PnL: {BOT_STATE['day_pnl_pts']:+.2f} pts (₹{BOT_STATE['day_pnl_rs']:+,.2f})\nEst Charges: ₹{BOT_STATE['est_charges_rs']:,.2f}\nReal Net: ₹{BOT_STATE['real_net_pnl_rs']:+,.2f}")
                elif cmd == "/pause":
                    BOT_STATE["paused"] = True
                    send_tg("⏸ Bot PAUSED via Telegram.")
                elif cmd == "/resume":
                    BOT_STATE["paused"] = False
                    send_tg("▶️ Bot RESUMED via Telegram.")
                elif cmd == "/exit":
                    BOT_STATE["force_square_off"] = True
                    send_tg("🛑 Emergency Square-Off requested.")
                elif cmd == "/lots" and len(txt) > 1:
                    try:
                        n = max(1, min(MAX_LOTS, int(txt[1])))
                        if not BOT_STATE["paper_mode"] and n > BOT_STATE["max_affordable_lots"]:
                            send_tg(f"⚠️ Blocked: Margin allows max {BOT_STATE['max_affordable_lots']} lot(s).")
                        else:
                            BOT_STATE["lots"] = n
                            send_tg(f"✅ Lots updated to {n} (next trade).")
                    except Exception:
                        send_tg("Usage: /lots <number>")
                elif cmd == "/ip":
                    send_tg(f"🌐 Static IP: {BOT_STATE['static_ip']} [{BOT_STATE['static_ip_status']}]")
        except Exception:
            time.sleep(5)


# ==============================================================================
# 9. FLASK WEB SERVER, LOGO, MFA & OBSIDIAN + LIME-MINT UI (v7.2)
# ==============================================================================
app = Flask(__name__)
app.secret_key = cfg["flask_secret"]

ARS_SVG_LOGO = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">
  <defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">
    <stop offset="0%" stop-color="#a855f7"/><stop offset="100%" stop-color="#22d3ee"/>
  </linearGradient></defs>
  <rect width="64" height="64" rx="16" fill="#101712" stroke="#26382b" stroke-width="2"/>
  <path d="M14 46L26 18h4l12 28h-6l-2.5-6h-11L20 46h-6zm10.5-11h7L28 26.5 24.5 35z" fill="url(#g)"/>
  <circle cx="48" cy="20" r="4" fill="#bdf56e"/>
</svg>"""


@app.route("/logo-asset")
def logo_asset():
    for name in ("logo.png", "logo.jpg", "logo.jpeg", "logo.svg"):
        p = os.path.join(BASE_DIR, name)
        if os.path.exists(p):
            return send_file(p)
    return ARS_SVG_LOGO, 200, {"Content-Type": "image/svg+xml"}


def _cleanup_security_stores():
    now_ts = time.time()
    for k in [k for k, v in MFA_STORE.items() if v.get("exp", 0) < now_ts]:
        MFA_STORE.pop(k, None)
    for k in [k for k, v in LOGIN_ATTEMPTS.items() if v.get("locked_until", 0) < now_ts and v.get("count", 0) == 0]:
        LOGIN_ATTEMPTS.pop(k, None)


def _client_ip():
    raw_ip = (
        request.headers.get("CF-Connecting-IP")
        or request.headers.get("X-Forwarded-For", "")
        or request.remote_addr
        or "unknown"
    ).split(",")[0].strip()
    try:
        ip_obj = ipaddress.ip_address(raw_ip)
        if ip_obj.is_private or ip_obj.is_loopback:
            pub_ip = BOT_STATE.get("static_ip", "")
            if pub_ip and pub_ip not in ("checking...", "UNKNOWN"):
                return pub_ip
    except ValueError:
        pass
    return raw_ip


def _is_locked(ip):
    info = LOGIN_ATTEMPTS.get(ip)
    return bool(info and info.get("locked_until", 0) > time.time())


def _record_fail(ip):
    info = LOGIN_ATTEMPTS.setdefault(ip, {"count": 0, "locked_until": 0})
    info["count"] += 1
    if info["count"] >= 5:
        info["locked_until"] = time.time() + 600
        info["count"] = 0
        _async_post(send_tg, f"🚨 Brute-Force Lock: IP {ip} blocked for 10 mins.")
    else:
        _async_post(send_tg, f"⚠️ Failed Web Login ({info['count']}/5) from IP: {ip}")


def requires_auth(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get("authed"):
            if request.path.startswith("/api/"):
                return jsonify({"error": "Unauthorized"}), 401
            return redirect(url_for("login_page"))
        return f(*args, **kwargs)
    return decorated


LOGIN_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="icon" href="/logo-asset"><title>ARS Terminal v7.2 — MFA Login</title><script src="https://cdn.tailwindcss.com"></script>
<style>body{background:#0b0f0c;color:#e2f0e6;font-family:Inter,system-ui,sans-serif}.obs-card{background:#101712;border:1px solid #1e2a22;border-radius:16px}.lime-btn{background:#bdf56e;color:#0b120c;font-weight:800}</style></head>
<body class="min-h-screen flex items-center justify-center p-4"><div class="obs-card w-full max-w-sm p-6">
<div class="mb-4 px-3 py-2 rounded-xl border text-center {% if mkt_color == 'emerald' %}bg-emerald-950/40 border-emerald-700/60 text-emerald-300{% else %}bg-amber-950/35 border-amber-700/50 text-amber-300{% endif %}">
  <div class="text-[11px] font-extrabold tracking-wide">● {{ mkt_label }}</div>
  <div class="text-[10px] opacity-85 mt-0.5">{{ mkt_sub }} • {{ mkt_ist }}</div>
</div>
<div class="text-center mb-5"><img src="/logo-asset" class="w-12 h-12 mx-auto rounded-xl border border-[#26382b] mb-2"><div class="inline-flex px-2.5 py-1 rounded-full bg-[#18241b] border border-[#26382b] text-[11px] font-bold text-[#bdf56e] mb-2">A-R-S ALGO • v7.2</div>
<h1 class="text-xl font-extrabold text-white">Terminal Sign In</h1><p class="text-xs text-[#8fa395] mt-1">6-digit Telegram OTP MFA enabled</p></div>
{% if err %}<div class="mb-3 px-3 py-2 rounded-lg bg-rose-950/50 border border-rose-800/70 text-rose-300 text-xs">{{ err }}</div>{% endif %}
{% if step == 'otp' %}
<form method="post" action="/login/verify" class="space-y-3"><input name="otp" maxlength="6" autofocus required placeholder="6-digit OTP" class="w-full px-3 py-2.5 rounded-xl bg-[#0b0f0c] border border-[#25352a] text-white text-center tracking-[0.4em] font-bold text-lg"><button class="w-full py-2.5 rounded-xl lime-btn text-sm">Verify & Enter</button></form>
{% else %}
<form method="post" action="/login" class="space-y-3"><input name="username" required placeholder="Username" class="w-full px-3 py-2.5 rounded-xl bg-[#0b0f0c] border border-[#25352a] text-white text-sm"><input name="password" type="password" required placeholder="Password" class="w-full px-3 py-2.5 rounded-xl bg-[#0b0f0c] border border-[#25352a] text-white text-sm"><button class="w-full py-2.5 rounded-xl lime-btn text-sm">Send Telegram OTP</button></form>
{% endif %}</div></body></html>"""


@app.route("/login", methods=["GET", "POST"])
def login_page():
    _cleanup_security_stores()
    ip = _client_ip()
    lbl, col, sub = get_public_market_status()
    ist_str = now_ist().strftime("%I:%M:%S %p IST")
    if request.method == "GET":
        return render_template_string(LOGIN_HTML, step="creds", err=None, mkt_label=lbl, mkt_color=col, mkt_sub=sub, mkt_ist=ist_str)
    if _is_locked(ip):
        return render_template_string(LOGIN_HTML, step="creds", err="Too many failed attempts. Try after 10 mins.", mkt_label=lbl, mkt_color=col, mkt_sub=sub, mkt_ist=ist_str)
    u, p = request.form.get("username", ""), request.form.get("password", "")
    if u == cfg["web_user"] and p == cfg["web_pass"]:
        otp = f"{secrets.randbelow(900000) + 100000}"
        sid = secrets.token_urlsafe(16)
        session["mfa_sid"] = sid
        MFA_STORE[sid] = {"otp": otp, "exp": time.time() + 300, "user": u, "ip": ip}
        _async_post(send_tg, f"🔐 ARS {VERSION} Login OTP: {otp}\nIP: {ip} (valid 5 mins)")
        return render_template_string(LOGIN_HTML, step="otp", err=None, mkt_label=lbl, mkt_color=col, mkt_sub=sub, mkt_ist=ist_str)
    _record_fail(ip)
    return render_template_string(LOGIN_HTML, step="creds", err="Invalid username or password.", mkt_label=lbl, mkt_color=col, mkt_sub=sub, mkt_ist=ist_str)


@app.route("/login/verify", methods=["POST"])
def login_verify():
    ip = _client_ip()
    lbl, col, sub = get_public_market_status()
    ist_str = now_ist().strftime("%I:%M:%S %p IST")
    if _is_locked(ip):
        return render_template_string(LOGIN_HTML, step="creds", err="Too many failed attempts. Try after 10 mins.", mkt_label=lbl, mkt_color=col, mkt_sub=sub, mkt_ist=ist_str)
    rec = MFA_STORE.get(session.get("mfa_sid"))
    if rec and time.time() <= rec["exp"] and request.form.get("otp", "").strip() == rec["otp"]:
        MFA_STORE.pop(session.get("mfa_sid"), None)
        LOGIN_ATTEMPTS.pop(ip, None)
        session["authed"] = True
        session["user"] = rec["user"]
        _async_post(send_tg, f"✅ Web Login Success: {rec['user']} | IP: {ip}")
        return redirect(url_for("index"))
    _record_fail(ip)
    return render_template_string(LOGIN_HTML, step="otp", err="Invalid or expired OTP.", mkt_label=lbl, mkt_color=col, mkt_sub=sub, mkt_ist=ist_str)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login_page"))


HTML_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="icon" href="/logo-asset">
<link rel="apple-touch-icon" href="/logo-asset">
<title>A-R-S Nifty 50 Algo Terminal v7.2</title>
<script src="https://cdn.tailwindcss.com"></script>
<script src="https://unpkg.com/lightweight-charts@4.1.1/dist/lightweight-charts.standalone.production.js"></script>
<style>
  body{background:#0b0f0c;color:#e2f0e6;font-family:Inter,system-ui,sans-serif}
  .mono{font-family:ui-monospace,SFMono-Regular,Menlo,monospace}
  .obs-card{background:#101712;border:1px solid #1e2a22;border-radius:16px}
  .obs-tile{background:#121b15;border:1px solid #223127;border-radius:14px;transition:all .15s}
  .obs-tile.active-lime{background:#bdf56e;color:#0b120c;border-color:#bdf56e}
  .lime-btn{background:#bdf56e;color:#0b120c;font-weight:800}
  @keyframes kf-wait{0%,100%{transform:rotate(-5deg)}50%{transform:rotate(5deg)}}
  @keyframes kf-scan{0%,100%{transform:translateX(-2px)}50%{transform:translateX(2px)}}
  @keyframes kf-dive{0%,100%{transform:translateY(0) scale(1)}50%{transform:translateY(2px) scale(1.1)}}
  @keyframes kf-lock{0%,100%{opacity:1;transform:scale(1)}50%{opacity:.72;transform:scale(1.06)}}
  .kf-svg{width:24px;height:24px;will-change:transform,opacity}
  .kf-wait{animation:kf-wait 3.2s ease-in-out infinite;color:#f59e0b}
  .kf-scan{animation:kf-scan 2.1s ease-in-out infinite;color:#bdf56e}
  .kf-dive{animation:kf-dive .75s ease-in-out infinite;color:#34d399}
  .kf-lock{animation:kf-lock 1.3s ease-in-out infinite;color:#2dd4bf}
  .kf-idle{opacity:.55;color:#94a3b8}
</style>
</head>
<body class="pb-16 lg:pb-6">
<header class="px-3 sm:px-6 pt-3 flex flex-wrap items-center justify-between gap-2">
  <div class="flex items-center gap-2.5">
    <img src="/logo-asset" alt="ARS" class="w-9 h-9 rounded-xl border border-[#26382b] object-cover">
    <div>
      <div class="flex items-center gap-2">
        <span class="font-extrabold text-sm sm:text-base text-white">NIFTY 50 ALGO TERMINAL</span>
        <span class="px-1.5 py-0.5 rounded text-[10px] font-bold bg-[#1d2c21] text-[#bdf56e] border border-[#2e4635]">v7.2</span>
        <span id="hdr-mode" class="px-2 py-0.5 rounded text-[10px] font-bold bg-amber-500/20 text-amber-300">PAPER MODE</span>
        <span id="hdr-api" class="px-2 py-0.5 rounded text-[10px] font-bold bg-amber-500/15 text-amber-300 border border-amber-700/40">API: ● STANDBY</span>
      </div>
      <div class="text-[11px] text-[#8fa395]">24/7 Auto-Token • Strict Strategy • TGT +16 / SL -15</div>
    </div>
  </div>
  <div class="flex flex-wrap items-center gap-2 mono text-[11px]">
    <div class="px-2.5 py-1 rounded-lg bg-[#141e17] border border-[#25352a] flex items-center gap-1.5">
      <span>NIFTY <b id="hdr-nifty" class="text-white">-</b> <span id="hdr-nifty-chg" class="text-[10px] text-slate-400">0.0%</span></span>
    </div>
    <span id="ip-badge" class="px-2 py-1 rounded-lg bg-[#141e17] border border-[#25352a] text-slate-300">IP: checking</span>
    <!-- India VIX & Nifty Intraday Range next to IP -->
    <div class="px-2.5 py-1 rounded-lg bg-[#141e17] border border-[#25352a] flex items-center gap-2">
      <span>VIX <b id="hdr-vix" class="text-amber-300">-</b> <span id="hdr-vix-chg" class="text-[10px] text-slate-400">0.0%</span></span>
      <span class="text-[#2b3f31]">|</span>
      <span>RNG <b id="hdr-nifty-rng" class="text-slate-200">-</b></span>
    </div>
    <span id="ist-clock" class="px-2 py-1 rounded-lg bg-[#141e17] border border-[#25352a] text-[#bdf56e]">LIVE IST --:--:--</span>
    <button onclick="runSelfTest()" id="btn-selftest" class="px-2 py-1 rounded-lg bg-[#141e17] border border-[#25352a] hover:border-[#bdf56e] text-slate-200 font-bold" title="Run API & Telegram Self-Test">🩺 Self-Test</button>
    <button onclick="toggleAudio()" id="btn-audio" class="px-2 py-1 rounded-lg bg-[#141e17] border border-[#25352a] text-slate-200 hover:border-[#bdf56e]" title="Toggle Audio Chime">🔔</button>
    <button onclick="togglePortfolioDrawer(true)" class="px-2.5 py-1 rounded-lg bg-[#18241b] border border-[#2c4232] hover:border-[#bdf56e] text-[#bdf56e] font-bold">💼 Portfolio</button>
    <a href="/logout" class="px-2.5 py-1 rounded-lg bg-rose-950/40 border border-rose-800/60 text-rose-300 font-bold">Logout</a>
  </div>
</header>

<div id="alert-banner" class="mx-3 sm:mx-6 mt-3 px-4 py-2 rounded-xl border text-xs font-medium flex items-center justify-between gap-2 bg-[#131d16] border-[#25392b] text-slate-200">
  <span id="banner-msg">Connecting...</span>
  <span id="expiry-badge" class="mono text-[11px] px-2 py-0.5 rounded bg-black/30 text-slate-300 shrink-0">EXP: -</span>
</div>

<section class="px-3 sm:px-6 mt-3 grid grid-cols-2 sm:grid-cols-3 xl:grid-cols-6 gap-2">
  <button onclick="setDirection('AUTO')" id="tile-AUTO" class="obs-tile active-lime p-2.5 text-left flex items-center gap-2"><span class="text-base">⚡</span><div><div class="text-xs font-extrabold">AUTO</div><div class="text-[10px] opacity-80">CE then PE</div></div></button>
  <button onclick="setDirection('CE')" id="tile-CE" class="obs-tile p-2.5 text-left flex items-center gap-2"><span class="text-base">📈</span><div><div class="text-xs font-bold">CALL (CE)</div><div class="text-[10px] text-slate-400">CE Only</div></div></button>
  <button onclick="setDirection('PE')" id="tile-PE" class="obs-tile p-2.5 text-left flex items-center gap-2"><span class="text-base">📉</span><div><div class="text-xs font-bold">PUT (PE)</div><div class="text-[10px] text-slate-400">PE Only</div></div></button>
  <button onclick="toggleMode()" class="obs-tile p-2.5 text-left flex items-center gap-2"><span class="text-base">🛡️</span><div><div id="tile-mode-lbl" class="text-xs font-bold">Paper Mode</div><div class="text-[10px] text-slate-400">Tap to switch</div></div></button>
  <button onclick="sendControl({action:'toggle_pause'})" class="obs-tile p-2.5 text-left flex items-center gap-2"><span id="pause-icon" class="text-base">⏸</span><div><div id="pause-lbl" class="text-xs font-bold">Pause</div><div class="text-[10px] text-slate-400">Toggle</div></div></button>
  <button onclick="if(confirm('Square off open position?')) sendControl({action:'square_off'})" class="obs-tile p-2.5 text-left flex items-center gap-2 border-rose-900/60 bg-rose-950/20"><span class="text-base">🛑</span><div><div class="text-xs font-bold text-rose-300">Square Off</div><div class="text-[10px] text-rose-400/80">Emergency Exit</div></div></button>
</section>

<section class="px-3 sm:px-6 mt-3 grid grid-cols-1 md:grid-cols-2 xl:grid-cols-4 gap-3">
  <div class="obs-card p-4 flex flex-col justify-between">
    <div class="flex justify-between items-center"><span class="text-[11px] font-semibold uppercase tracking-wider text-[#8fa395]">Net Day PnL</span><span id="trades-badge" class="text-[11px] mono text-slate-400">Trades: 0</span></div>
    <div class="my-2"><div id="pnl-pts" class="text-2xl font-extrabold mono text-emerald-400">+0.00 pts</div><div id="pnl-rs" class="text-sm mono text-slate-300 mt-0.5">(₹0.00)</div><div id="pnl-net-sub" class="text-[11px] mono text-[#8fa395] mt-1">Net (after charges): ₹0.00</div></div>
    <div class="w-full h-2 bg-[#1c261f] rounded-full overflow-hidden"><div id="pnl-bar" class="h-full bg-[#bdf56e]" style="width:50%"></div></div>
  </div>

  <div class="obs-card p-4 flex flex-col justify-between">
    <div class="flex justify-between items-center"><span class="text-[11px] font-semibold uppercase tracking-wider text-[#8fa395]">Active Trade</span><span id="active-state-badge" class="text-[10px] px-2 py-0.5 rounded bg-[#18221b] text-slate-400 font-bold">IDLE</span></div>
    <div class="my-2">
      <div id="active-title" class="text-lg font-extrabold mono text-white">IDLE</div>
      <div id="active-sub" class="text-xs text-[#8fa395] mt-0.5">Waiting for signal</div>
      <div id="active-lots-line" class="text-[11px] mono text-[#bdf56e] mt-1 hidden">Lots Used: 1</div>
      <div id="rr-box" class="mt-2 pt-2 border-t border-[#1e2a22]/70">
        <div class="flex items-center justify-between mb-1">
          <span class="text-[9px] uppercase tracking-wider text-[#8fa395]">Risk–Reward</span>
          <span id="trail-badge" class="hidden text-[9px] px-1.5 py-0.5 rounded bg-emerald-500/20 text-[#bdf56e] font-bold border border-[#bdf56e]/40">TRAILED BE</span>
        </div>
        <div class="w-full h-1.5 bg-[#1c261f] rounded-full overflow-hidden">
          <div id="rr-bar" class="h-full bg-[#bdf56e] transition-all duration-300" style="width:0%"></div>
        </div>
        <div class="flex justify-between text-[9px] mono mt-1 text-slate-400">
          <span id="rr-sl" class="text-rose-400">SL: -</span>
          <span id="rr-ent" class="text-slate-200">ENT: -</span>
          <span id="rr-tgt" class="text-emerald-400">TGT: -</span>
        </div>
      </div>
    </div>
    <div class="grid grid-cols-2 gap-2 pt-2 border-t border-[#1e2a22]">
      <button onclick="sendControl({action:'quick_buy',leg:'CE'})" class="py-1.5 rounded-lg bg-emerald-500/15 border border-emerald-500/30 text-emerald-300 text-xs font-bold">⚡ Quick CE</button>
      <button onclick="sendControl({action:'quick_buy',leg:'PE'})" class="py-1.5 rounded-lg bg-rose-500/15 border border-rose-500/30 text-rose-300 text-xs font-bold">⚡ Quick PE</button>
    </div>
  </div>

  <div class="obs-card p-4 flex flex-col justify-between">
    <div class="flex justify-between items-center gap-1"><span class="text-[11px] font-semibold uppercase tracking-wider text-[#8fa395]">Next Entry Zone</span><span id="strategy-mode-badge" class="text-[10px] mono px-1.5 py-0.5 rounded bg-[#1d2c21] text-[#bdf56e] font-bold">1ST TRADE MODE</span></div>
    <div class="grid grid-cols-3 gap-1 mt-2 text-center mono text-[9px]">
      <div id="band-low" class="py-0.5 rounded bg-[#141e17] text-slate-400 border border-[#223127]">&lt;= H-24</div>
      <div id="band-mid" class="py-0.5 rounded bg-[#141e17] text-slate-400 border border-[#223127]">H-24..H-12</div>
      <div id="band-high" class="py-0.5 rounded bg-[#141e17] text-slate-400 border border-[#223127]">&gt;= H-12</div>
    </div>
    <div class="grid grid-cols-2 gap-1.5 my-2 text-[10px] mono">
      <div class="p-1.5 rounded-lg bg-[#141e17] border border-[#223127]"><div class="flex justify-between"><span class="text-emerald-400 font-bold">CE</span><span id="ce-closer-tag" class="hidden text-[#bdf56e] font-bold">⚡ CLOSER</span></div><div id="ce-trig-txt" class="text-slate-200 font-semibold mt-0.5">Waiting...</div><div id="ce-trig-sub" class="text-[9px] text-[#8fa395]">-</div></div>
      <div class="p-1.5 rounded-lg bg-[#141e17] border border-[#223127]"><div class="flex justify-between"><span class="text-rose-400 font-bold">PE</span><span id="pe-closer-tag" class="hidden text-[#bdf56e] font-bold">⚡ CLOSER</span></div><div id="pe-trig-txt" class="text-slate-200 font-semibold mt-0.5">Waiting...</div><div id="pe-trig-sub" class="text-[9px] text-[#8fa395]">-</div></div>
    </div>
    <div class="flex items-center justify-between mb-1"><span class="text-[9px] text-[#8fa395]">Levels (H+6..H-24)</span><div class="flex gap-1 text-[9px] mono"><button onclick="setGridLeg('CE')" id="gtog-CE" class="px-1.5 py-0.5 rounded bg-[#bdf56e] text-[#0b120c] font-bold">CE</button><button onclick="setGridLeg('PE')" id="gtog-PE" class="px-1.5 py-0.5 rounded bg-[#18221b] text-slate-300">PE</button></div></div>
    <div class="grid grid-cols-5 gap-1 text-center mono text-[9px]">
      <div id="gb-p6" class="bg-[#18221b] p-1 rounded border border-[#233227]"><div class="text-[#8fa395]">H+6</div><div id="g-p6" class="font-bold">-</div></div>
      <div id="gb-hi" class="bg-[#18221b] p-1 rounded border border-[#233227]"><div class="text-[#8fa395]">H</div><div id="g-hi" class="font-bold">-</div></div>
      <div id="gb-m6" class="bg-[#18221b] p-1 rounded border border-[#233227]"><div class="text-[#8fa395]">H-6</div><div id="g-m6" class="font-bold">-</div></div>
      <div id="gb-m12" class="bg-[#18221b] p-1 rounded border border-[#233227]"><div class="text-[#8fa395]">H-12</div><div id="g-m12" class="font-bold">-</div></div>
      <div id="gb-m24" class="bg-[#18221b] p-1 rounded border border-[#233227]"><div class="text-[#8fa395]">H-24</div><div id="g-m24" class="font-bold">-</div></div>
    </div>
  </div>

  <div class="obs-card p-4 flex flex-col justify-between">
    <div class="flex justify-between items-center"><span class="text-[11px] font-semibold uppercase tracking-wider text-[#8fa395]">Lot & Risk Control</span><span id="max-lot-lbl" class="text-[10px] mono text-[#bdf56e]">Max: 1 Lot</span></div>
    <div class="my-1"><div class="text-[10px] text-[#8fa395]">Available Margin</div><div id="cash-val" class="text-lg font-extrabold mono text-white">— (Not Connected)</div><div id="cash-synced" class="text-[9px] mono text-[#8fa395]">Synced: -</div></div>
    <div class="flex items-center justify-between gap-1 bg-[#0e1310] p-1.5 rounded-xl border border-[#212e25]">
      <span id="lot-qty-lbl" class="text-[11px] mono font-bold text-slate-200 pl-1">1L (65)</span>
      <div class="flex items-center gap-1"><input id="lots-input" type="number" min="1" max="50" value="1" class="w-12 h-7 text-center mono text-xs font-bold bg-[#0b0f0c] border border-[#26352b] rounded-lg text-white"><button id="lots-set-btn" onclick="applyLots()" class="lime-btn px-2.5 h-7 rounded-lg text-xs">Set</button></div>
    </div>
    <div id="lot-guard-note" class="text-[10px] text-[#8fa395] mt-1">Applies from next trade.</div>
    <div class="mt-2 flex items-center justify-between gap-1.5 text-[11px]">
      <div class="flex items-center gap-1"><span class="text-emerald-400 font-semibold">TGT</span><input id="tgt-input" type="number" step="0.5" value="16" class="w-12 h-7 text-center mono bg-[#0e1310] border border-[#233227] rounded-lg text-white"></div>
      <div class="flex items-center gap-1"><span class="text-rose-400 font-semibold">SL</span><input id="sl-input" type="number" step="0.5" value="15" class="w-12 h-7 text-center mono bg-[#0e1310] border border-[#233227] rounded-lg text-white"></div>
      <button onclick="applyRisk()" class="px-2.5 h-7 rounded-lg bg-[#1f2d23] text-[#bdf56e] font-bold text-xs">Apply</button>
    </div>
  </div>
</section>

<section class="px-3 sm:px-6 mt-2.5">
  <div class="obs-card p-2.5 flex flex-wrap items-center justify-between gap-2">
    <div class="text-[11px] font-bold text-slate-200">🎛️ Optional Add-Ons</div>
    <div class="flex flex-wrap gap-1.5">
      <button onclick="toggleFilter('trail_be')" id="flt-trail_be" class="px-2.5 py-1 rounded-lg text-[11px] font-semibold border border-[#243328] bg-[#151e18] text-slate-300">🛡️ Trail BE (+10): OFF</button>
      <button onclick="toggleFilter('vwap_filter')" id="flt-vwap_filter" class="px-2.5 py-1 rounded-lg text-[11px] font-semibold border border-[#243328] bg-[#151e18] text-slate-300">📊 Spot Filter: OFF</button>
      <button onclick="toggleFilter('sl_cooldown')" id="flt-sl_cooldown" class="px-2.5 py-1 rounded-lg text-[11px] font-semibold border border-[#243328] bg-[#151e18] text-slate-300">⏸️ 2-SL Cooldown: OFF</button>
      <button onclick="toggleFilter('expiry_cutoff')" id="flt-expiry_cutoff" class="px-2.5 py-1 rounded-lg text-[11px] font-semibold border border-[#243328] bg-[#151e18] text-slate-300">⏰ Expiry 2PM Cutoff: OFF</button>
    </div>
  </div>
</section>

<section class="px-3 sm:px-6 mt-2.5">
  <button onclick="openThinkingLogs()" class="w-full h-8 px-3 rounded-xl bg-[#0e1510] border border-[#213126] hover:border-[#bdf56e]/60 flex items-center gap-2.5 text-left transition">
    <svg id="kf-icon" class="kf-svg kf-idle shrink-0" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 12c3-5 8-7 13-5l5-2-3 5c2 2 1 6-3 7l-6 2-2-4-4-3z"/><circle cx="15.5" cy="9.5" r="1" fill="currentColor"/></svg>
    <span class="px-1.5 py-0.5 rounded bg-[#1a291f] text-[#bdf56e] text-[9px] font-black tracking-wider shrink-0">LIVE</span>
    <span id="thinking-ticker" class="mono text-[11px] text-slate-200 truncate">Initializing A-R-S v7.2 engine...</span>
  </button>
</section>

<div class="px-3 mt-3 flex lg:hidden gap-2">
  <button onclick="setMobileChart('CE')" id="mob-tab-CE" class="flex-1 py-2 rounded-xl font-bold text-xs bg-[#bdf56e] text-[#0b120c]">📈 CALL (CE)</button>
  <button onclick="setMobileChart('PE')" id="mob-tab-PE" class="flex-1 py-2 rounded-xl font-bold text-xs bg-[#151e18] text-slate-300 border border-[#233227]">📉 PUT (PE)</button>
</div>

<section class="px-3 sm:px-6 mt-3 grid grid-cols-1 lg:grid-cols-2 gap-3">
  <div id="card-chart-CE" class="obs-card p-3">
    <div class="flex flex-wrap justify-between items-center gap-2 pb-2 border-b border-[#1e2a22]">
      <div>
        <span class="text-emerald-400 font-extrabold text-sm">📈 CALL (CE) <span id="ce-sym" class="mono text-xs text-slate-300">-</span></span>
        <div id="ce-greeks" class="text-[10px] mono text-[#8fa395]">Δ - | IV - | OI -</div>
      </div>
      <div class="flex items-center gap-2">
        <span id="ce-ltp-badge" class="mono text-xs font-bold text-emerald-300">LTP: -</span>
        <button onclick="toggleExpandChart('CE')" class="px-2 py-0.5 rounded bg-[#18221b] text-xs text-slate-300 border border-[#25352a]" title="Expand/Restore">⛶</button>
      </div>
    </div>
    <div id="tv-ce" class="w-full h-[300px] mt-2"></div>
  </div>
  <div id="card-chart-PE" class="obs-card p-3 hidden lg:block">
    <div class="flex flex-wrap justify-between items-center gap-2 pb-2 border-b border-[#1e2a22]">
      <div>
        <span class="text-rose-400 font-extrabold text-sm">📉 PUT (PE) <span id="pe-sym" class="mono text-xs text-slate-300">-</span></span>
        <div id="pe-greeks" class="text-[10px] mono text-[#8fa395]">Δ - | IV - | OI -</div>
      </div>
      <div class="flex items-center gap-2">
        <span id="pe-ltp-badge" class="mono text-xs font-bold text-rose-300">LTP: -</span>
        <button onclick="toggleExpandChart('PE')" class="px-2 py-0.5 rounded bg-[#18221b] text-xs text-slate-300 border border-[#25352a]" title="Expand/Restore">⛶</button>
      </div>
    </div>
    <div id="tv-pe" class="w-full h-[300px] mt-2"></div>
  </div>
</section>

<section class="px-3 sm:px-6 mt-3">
  <div class="obs-card overflow-hidden">
    <div class="flex items-center justify-between px-4 pt-3 border-b border-[#1e2a22] text-xs font-bold">
      <div class="flex gap-5"><button onclick="switchTab('trades')" id="tab-btn-trades" class="pb-2.5 border-b-2 border-[#bdf56e] text-[#bdf56e]">Algo Trades Today</button><button onclick="switchTab('logs')" id="tab-btn-logs" class="pb-2.5 border-b-2 border-transparent text-slate-400">Live System Logs</button></div>
      <div id="log-filters" class="hidden gap-1 pb-2 text-[10px]"><button onclick="setLogFilter('all')" id="lf-all" class="px-2 py-0.5 rounded bg-[#bdf56e] text-[#0b120c]">All Logs</button><button onclick="setLogFilter('thinking')" id="lf-thinking" class="px-2 py-0.5 rounded bg-[#18221b] text-slate-300">Bot Thinking</button><button onclick="setLogFilter('trade')" id="lf-trade" class="px-2 py-0.5 rounded bg-[#18221b] text-slate-300">Trades</button></div>
    </div>
    <div id="tab-trades" class="p-3 overflow-x-auto"><table class="w-full text-left text-xs"><thead class="text-[#8fa395] border-b border-[#1e2a22]"><tr><th class="py-2 px-2">#</th><th class="py-2 px-2">Option</th><th class="py-2 px-2">Lots</th><th class="py-2 px-2">Entry</th><th class="py-2 px-2">Exit</th><th class="py-2 px-2">Slippage</th><th class="py-2 px-2">Status</th><th class="py-2 px-2 text-right">Net Result</th></tr></thead><tbody id="trades-tbody" class="divide-y divide-[#1a241d] mono"><tr><td colspan="8" class="py-5 text-center text-slate-500">No completed algo trades yet today.</td></tr></tbody></table></div>
    <div id="tab-logs" class="hidden p-3"><div id="logs-box" class="bg-[#090d0a] border border-[#1d2820] rounded-xl p-3 h-60 overflow-y-auto mono text-[11px] space-y-1 text-slate-300"></div></div>
  </div>
</section>

<!-- Slide-Over Portfolio Drawer -->
<div id="port-backdrop" onclick="togglePortfolioDrawer(false)" class="hidden fixed inset-0 bg-black/60 backdrop-blur-[1px] z-40"></div>
<aside id="port-drawer" class="fixed top-0 right-0 h-full w-full max-w-sm bg-[#0e1410] border-l border-[#1f2e23] z-50 translate-x-full transition-transform duration-200 flex flex-col">
  <div class="px-4 py-3 border-b border-[#1e2a22] flex items-center justify-between">
    <div><div class="font-extrabold text-sm text-white">💼 Groww Portfolio</div><div id="port-updated" class="text-[10px] mono text-[#8fa395]">Updated: -</div></div>
    <div class="flex items-center gap-2">
      <button onclick="syncPortfolio()" class="px-2 py-1 rounded-lg bg-[#1a261e] border border-[#2a3f30] text-[#bdf56e] text-xs font-bold">↻ Sync</button>
      <button onclick="togglePortfolioDrawer(false)" class="w-7 h-7 rounded-lg bg-[#18221b] text-slate-300 font-bold">×</button>
    </div>
  </div>
  <div class="p-4 space-y-4 overflow-y-auto flex-1 text-xs">
    <div class="obs-card p-3"><div class="text-[10px] uppercase text-[#8fa395]">Available Margin</div><div id="drw-cash" class="text-xl font-extrabold mono text-[#bdf56e] mt-0.5">— (Not Connected)</div></div>
    <div class="obs-card p-3 space-y-2">
      <div class="text-[11px] font-bold text-white">🧮 Slippage & Charges Calculator</div>
      <div class="grid grid-cols-3 gap-1.5 mono text-[10px]">
        <div><label class="text-[#8fa395]">Lots</label><input id="sc-lots" type="number" min="1" value="1" oninput="calcSlippage()" class="w-full mt-0.5 px-1.5 py-1 rounded bg-[#0b0f0c] border border-[#26352b] text-white"></div>
        <div><label class="text-[#8fa395]">Entry</label><input id="sc-ent" type="number" step="0.5" value="200" oninput="calcSlippage()" class="w-full mt-0.5 px-1.5 py-1 rounded bg-[#0b0f0c] border border-[#26352b] text-white"></div>
        <div><label class="text-[#8fa395]">Slip (pts)</label><input id="sc-slip" type="number" step="0.1" value="0.5" oninput="calcSlippage()" class="w-full mt-0.5 px-1.5 py-1 rounded bg-[#0b0f0c] border border-[#26352b] text-white"></div>
      </div>
      <div class="pt-1 border-t border-[#1e2a22] flex justify-between mono text-[10px]">
        <span class="text-[#8fa395]">Slip Cost: <b id="sc-slip-rs" class="text-rose-400">₹32.50</b></span>
        <span class="text-[#8fa395]">Est Tax/Brk: <b id="sc-chg-rs" class="text-amber-300">₹71.20</b></span>
      </div>
      <div class="text-[10px] mono text-right text-slate-300">Net Drag / Trade: <b id="sc-total-rs" class="text-white">₹103.70</b></div>
    </div>
    <div><div class="flex justify-between items-center mb-1.5"><span class="font-bold text-slate-200">Open Positions</span><span id="pos-cnt" class="text-[10px] mono px-1.5 py-0.5 rounded bg-[#18221b] text-[#bdf56e]">0</span></div><div id="drw-positions" class="space-y-1.5 mono text-[10px] text-slate-400">No open positions.</div></div>
    <div><div class="flex justify-between items-center mb-1.5"><span class="font-bold text-slate-200">Demat Holdings</span><span id="hold-cnt" class="text-[10px] mono px-1.5 py-0.5 rounded bg-[#18221b] text-[#bdf56e]">0</span></div><div id="drw-holdings" class="space-y-1.5 mono text-[10px] text-slate-400">No holdings loaded.</div></div>
  </div>
</aside>

<!-- Styled Paper -> Live Safety Modal -->
<div id="live-modal" class="hidden fixed inset-0 bg-black/70 z-50 flex items-center justify-center p-4">
  <div class="obs-card max-w-sm w-full p-5 space-y-3 border-rose-800/60">
    <div class="text-base font-extrabold text-rose-300">⚠️ Switch to LIVE REAL MONEY?</div>
    <p class="text-xs text-slate-300">Real orders will be placed on your Groww account. Static IP verification will be strictly enforced.</p>
    <div class="flex justify-end gap-2 pt-2">
      <button onclick="document.getElementById('live-modal').classList.add('hidden')" class="px-3 py-1.5 rounded-lg bg-[#18221b] text-slate-300 text-xs font-bold">Cancel</button>
      <button onclick="confirmLiveMode()" class="px-3 py-1.5 rounded-lg bg-rose-600 text-white text-xs font-bold">Confirm LIVE</button>
    </div>
  </div>
</div>

<!-- Compact Mobile Bottom Nav Bar -->
<nav class="lg:hidden fixed bottom-0 left-0 right-0 bg-[#0d130f]/95 border-t border-[#1e2a22] grid grid-cols-5 text-[10px] py-1.5 z-30">
  <button onclick="window.scrollTo({top:0,behavior:'smooth'})" class="text-[#bdf56e] font-bold">Home</button>
  <button onclick="setMobileChart('CE');document.getElementById('tv-ce').scrollIntoView({behavior:'smooth'})" class="text-slate-300">CE</button>
  <button onclick="setMobileChart('PE');document.getElementById('tv-pe').scrollIntoView({behavior:'smooth'})" class="text-slate-300">PE</button>
  <button onclick="togglePortfolioDrawer(true)" class="text-slate-300">Portfolio</button>
  <button onclick="switchTab('logs');document.getElementById('tab-logs').scrollIntoView({behavior:'smooth'})" class="text-slate-300">Logs</button>
</nav>

<script>
let gridLeg='CE',logFilter='all',currentPaper=true,lastThinkKey='',lastLogCount=-1,audioOn=true,_lotSize=65,_lastTradeCount=-1;
const mkChart=el=>{const c=LightweightCharts.createChart(document.getElementById(el),{layout:{background:{color:'#0e1410'},textColor:'#9db0a2'},grid:{vertLines:{color:'#18231b'},horzLines:{color:'#18231b'}},timeScale:{timeVisible:true,secondsVisible:false}});const s=c.addCandlestickSeries({upColor:'#34d399',downColor:'#f87171',borderVisible:false,wickUpColor:'#34d399',wickDownColor:'#f87171'});return{c,s,lines:[]};};
const ceChart=mkChart('tv-ce'),peChart=mkChart('tv-pe');
function syncLines(ch,g,nextEntry){if(!g||!g.hi)return;ch.lines.forEach(l=>ch.s.removePriceLine(l));ch.lines=[['H+6',g.p6,'#bdf56e'],['H',g.hi,'#38bdf8'],['H-6',g.m6,'#cbd5e1'],['H-12',g.m12,'#fbbf24'],['H-24',g.m24,'#60a5fa']].map(([t,p,col])=>ch.s.createPriceLine({price:p,color:col,lineWidth:1,title:t}));if(nextEntry)ch.lines.push(ch.s.createPriceLine({price:nextEntry,color:'#bdf56e',lineWidth:2,lineStyle:2,title:'NEXT ENTRY'}));}
function toggleAudio(){audioOn=!audioOn;document.getElementById('btn-audio').textContent=audioOn?'🔔':'🔕';}
function playChime(freq=880){if(!audioOn)return;try{const ctx=new(window.AudioContext||window.webkitAudioContext)(),o=ctx.createOscillator(),g=ctx.createGain();o.frequency.value=freq;g.gain.setValueAtTime(.08,ctx.currentTime);g.gain.exponentialRampToValueAtTime(.001,ctx.currentTime+.25);o.connect(g);g.connect(ctx.destination);o.start();o.stop(ctx.currentTime+.26);}catch(e){}}
function togglePortfolioDrawer(open){document.getElementById('port-drawer').classList.toggle('translate-x-full',!open);document.getElementById('port-backdrop').classList.toggle('hidden',!open);if(open)calcSlippage();}
function syncPortfolio(){fetch('/api/portfolio/sync',{method:'POST'}).then(()=>poll());}
function runSelfTest(){const b=document.getElementById('btn-selftest');b.textContent='⏳ Testing...';b.disabled=true;fetch('/api/selftest',{method:'POST'}).then(r=>r.json()).then(()=>{switchTab('logs');setLogFilter('all');poll();}).finally(()=>{b.textContent='🩺 Self-Test';b.disabled=false;});}
function calcSlippage(){const lots=parseFloat(document.getElementById('sc-lots').value||1),ent=parseFloat(document.getElementById('sc-ent').value||200),slip=parseFloat(document.getElementById('sc-slip').value||0.5),qty=lots*_lotSize,sc=slip*qty,chg=40+(ent*2*qty*0.0012);document.getElementById('sc-slip-rs').textContent='₹'+sc.toFixed(2);document.getElementById('sc-chg-rs').textContent='₹'+chg.toFixed(2);document.getElementById('sc-total-rs').textContent='₹'+(sc+chg).toFixed(2);}
function sendControl(body){fetch('/api/control',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}).then(async r=>{if(!r.ok){const j=await r.json().catch(()=>({}));if(j.error)alert(j.error);}poll();});}
function setDirection(d){sendControl({action:'direction',mode:d});}
function toggleMode(){if(currentPaper)document.getElementById('live-modal').classList.remove('hidden');else sendControl({action:'set_mode',paper:true});}
function confirmLiveMode(){document.getElementById('live-modal').classList.add('hidden');sendControl({action:'set_mode',paper:false});}
function toggleFilter(k){sendControl({action:'toggle_filter',key:k});}
function applyLots(){sendControl({action:'set_lots',lots:parseInt(document.getElementById('lots-input').value||1)});}
function applyRisk(){sendControl({action:'set_risk',tgt:parseFloat(document.getElementById('tgt-input').value||16),sl:parseFloat(document.getElementById('sl-input').value||15)});}
function setGridLeg(l){gridLeg=l;document.getElementById('gtog-CE').className=l==='CE'?'px-1.5 py-0.5 rounded bg-[#bdf56e] text-[#0b120c] font-bold':'px-1.5 py-0.5 rounded bg-[#18221b] text-slate-300';document.getElementById('gtog-PE').className=l==='PE'?'px-1.5 py-0.5 rounded bg-[#bdf56e] text-[#0b120c] font-bold':'px-1.5 py-0.5 rounded bg-[#18221b] text-slate-300';poll();}
function setMobileChart(leg){document.getElementById('card-chart-CE').classList.toggle('hidden',leg!=='CE');document.getElementById('card-chart-PE').classList.toggle('hidden',leg!=='PE');document.getElementById('card-chart-PE').classList.toggle('block',leg==='PE');document.getElementById('mob-tab-CE').className=leg==='CE'?'flex-1 py-2 rounded-xl font-bold text-xs bg-[#bdf56e] text-[#0b120c]':'flex-1 py-2 rounded-xl font-bold text-xs bg-[#151e18] text-slate-300 border border-[#233227]';document.getElementById('mob-tab-PE').className=leg==='PE'?'flex-1 py-2 rounded-xl font-bold text-xs bg-[#bdf56e] text-[#0b120c]':'flex-1 py-2 rounded-xl font-bold text-xs bg-[#151e18] text-slate-300 border border-[#233227]';}
function toggleExpandChart(leg){document.getElementById('card-chart-'+leg).classList.toggle('lg:col-span-2');}
function switchTab(t){document.getElementById('tab-trades').classList.toggle('hidden',t!=='trades');document.getElementById('tab-logs').classList.toggle('hidden',t!=='logs');document.getElementById('log-filters').classList.toggle('hidden',t!=='logs');document.getElementById('log-filters').classList.toggle('flex',t==='logs');document.getElementById('tab-btn-trades').className=t==='trades'?'pb-2.5 border-b-2 border-[#bdf56e] text-[#bdf56e]':'pb-2.5 border-b-2 border-transparent text-slate-400';document.getElementById('tab-btn-logs').className=t==='logs'?'pb-2.5 border-b-2 border-[#bdf56e] text-[#bdf56e]':'pb-2.5 border-b-2 border-transparent text-slate-400';}
function openThinkingLogs(){switchTab('logs');setLogFilter('thinking');}
function setLogFilter(f){logFilter=f;['all','thinking','trade'].forEach(k=>document.getElementById('lf-'+k).className=k===f?'px-2 py-0.5 rounded bg-[#bdf56e] text-[#0b120c]':'px-2 py-0.5 rounded bg-[#18221b] text-slate-300');lastLogCount=-1;poll();}
function renderGrid(g,ev){['p6','hi','m6','m12','m24'].forEach(k=>{document.getElementById('g-'+k).textContent=(g&&g[k])?g[k].toFixed(1):'-';const b=document.getElementById('gb-'+k);b.className=(ev&&ev.highlight_key===k&&ev.highlight_color==='lime')?'bg-emerald-500/20 p-1 rounded border border-[#bdf56e]':(ev&&ev.highlight_key===k&&ev.highlight_color==='amber')?'bg-amber-500/20 p-1 rounded border border-amber-400':'bg-[#18221b] p-1 rounded border border-[#233227]';});}
document.addEventListener('keydown',e=>{if(e.key==='Escape'){togglePortfolioDrawer(false);document.getElementById('live-modal').classList.add('hidden');}});
async function poll(){try{const r=await fetch('/api/state');if(r.status===401)return location.href='/login';const d=await r.json();currentPaper=d.paper_mode;_lotSize=d.lot_size||65;
if(_lastTradeCount>=0&&d.trades_count>_lastTradeCount)playChime(980);_lastTradeCount=d.trades_count;
document.getElementById('ist-clock').textContent='LIVE IST '+d.server_ist;
document.getElementById('hdr-mode').textContent=d.paper_mode?'PAPER MODE':'LIVE MONEY';
document.getElementById('tile-mode-lbl').textContent=d.paper_mode?'Paper Mode':'Live Mode';
const apiEl=document.getElementById('hdr-api'),ast=d.api_state||'STANDBY';
apiEl.textContent='API: ● '+ast;
apiEl.className='px-2 py-0.5 rounded text-[10px] font-bold border '+(ast==='CONNECTED'?'bg-emerald-500/15 text-emerald-300 border-emerald-700/50':ast==='DISCONNECTED'?'bg-rose-500/15 text-rose-300 border-rose-700/50':'bg-amber-500/15 text-amber-300 border-amber-700/40');
document.getElementById('hdr-nifty').textContent=d.nifty_spot?d.nifty_spot.toFixed(1):'-';
const ncp=d.nifty_change_pct||0,ncEl=document.getElementById('hdr-nifty-chg');ncEl.textContent=(ncp>=0?'+':'')+ncp.toFixed(2)+'%';ncEl.className='text-[10px] '+(ncp>=0?'text-emerald-400':'text-rose-400');
const ipb=document.getElementById('ip-badge');ipb.textContent='IP: '+d.static_ip+(d.static_ip_status==='OK'?' ✓':d.static_ip_status==='MISMATCH'?' ✗':'');
ipb.className='px-2 py-1 rounded-lg border '+(d.static_ip_status==='MISMATCH'?'bg-rose-950/60 border-rose-700 text-rose-300':d.static_ip_status==='OK'?'bg-emerald-950/50 border-emerald-700 text-emerald-300':'bg-[#141e17] border-[#25352a] text-slate-300');
document.getElementById('hdr-vix').textContent=d.vix_spot?d.vix_spot.toFixed(2):'-';
const vcp=d.vix_change_pct||0,vcEl=document.getElementById('hdr-vix-chg');vcEl.textContent=(vcp>=0?'+':'')+vcp.toFixed(2)+'%';vcEl.className='text-[10px] '+(vcp>=0?'text-rose-400':'text-emerald-400');
const nL=d.nifty_low||0,nH=d.nifty_high||0;document.getElementById('hdr-nifty-rng').textContent=(nL>0&&nH>0)?`${nL.toFixed(0)}–${nH.toFixed(0)}`:'-';
document.getElementById('banner-msg').textContent=d.banner_text;
document.getElementById('expiry-badge').textContent='EXP: '+d.expiry+(d.is_expiry_day?' (EXPIRY)':'');
document.getElementById('trades-badge').textContent='Trades: '+d.trades_count;
document.getElementById('pnl-pts').textContent=(d.day_pnl_pts>=0?'+':'')+d.day_pnl_pts.toFixed(2)+' pts';
document.getElementById('pnl-rs').textContent='(₹'+d.day_pnl_rs.toFixed(2)+')';
document.getElementById('pnl-net-sub').textContent='Net (after charges): ₹'+d.real_net_pnl_rs.toFixed(2);
document.getElementById('pnl-bar').style.width=Math.max(0,Math.min(100,50+(d.day_pnl_pts/120)*100))+'%';
document.getElementById('pause-lbl').textContent=d.paused?'Resume':'Pause';
document.getElementById('pause-icon').textContent=d.paused?'▶️':'⏸';
['AUTO','CE','PE'].forEach(m=>document.getElementById('tile-'+m).classList.toggle('active-lime',d.direction_mode===m));
const fNames={trail_be:'🛡️ Trail BE (+10)',vwap_filter:'📊 Spot Filter',sl_cooldown:'⏸️ 2-SL Cooldown',expiry_cutoff:'⏰ Expiry 2PM Cutoff'};
Object.entries(fNames).forEach(([k,lbl])=>{const on=!!(d.filters&&d.filters[k]);const el=document.getElementById('flt-'+k);el.textContent=lbl+': '+(on?'ON':'OFF');el.className='px-2.5 py-1 rounded-lg text-[11px] font-semibold border '+(on?'border-[#bdf56e] bg-[#bdf56e]/15 text-[#bdf56e]':'border-[#243328] bg-[#151e18] text-slate-300');});
const ab=document.getElementById('active-state-badge');document.getElementById('trail-badge').classList.toggle('hidden',!d.trailed_be);
if(d.active_trade){ab.textContent=d.order_filled?'FILLED':'PENDING SL-LIMIT';ab.className='text-[10px] px-2 py-0.5 rounded font-bold '+(d.order_filled?'bg-emerald-500/20 text-emerald-300':'bg-amber-500/20 text-amber-300');document.getElementById('active-title').textContent=d.active_leg+' @ '+d.entry_price.toFixed(2);
if(d.order_filled){document.getElementById('active-sub').textContent='LTP '+d.active_ltp.toFixed(2)+' ('+(d.active_pts>=0?'+':'')+d.active_pts.toFixed(2)+' pts)';}else{const diff=d.entry_price-d.active_ltp;document.getElementById('active-sub').textContent=d.active_ltp>0?`LTP ${d.active_ltp.toFixed(2)} (${Math.abs(diff).toFixed(2)} pts ${diff>=0?'below':'above'} trigger)`:'Waiting for LTP...';}
const ll=document.getElementById('active-lots-line');ll.classList.remove('hidden');ll.textContent='Lots Used: '+d.active_lots_used;
const pct=(d.tgt_price>d.sl_price)?Math.max(0,Math.min(100,((d.active_ltp-d.sl_price)/(d.tgt_price-d.sl_price))*100)):0;document.getElementById('rr-bar').style.width=pct+'%';document.getElementById('rr-sl').textContent='SL: '+d.sl_price.toFixed(1);document.getElementById('rr-ent').textContent='ENT: '+d.entry_price.toFixed(1);document.getElementById('rr-tgt').textContent='TGT: '+d.tgt_price.toFixed(1);}
else{ab.textContent='IDLE';ab.className='text-[10px] px-2 py-0.5 rounded bg-[#18221b] text-slate-400 font-bold';document.getElementById('active-title').textContent='IDLE';document.getElementById('active-sub').textContent=d.status;document.getElementById('active-lots-line').classList.add('hidden');document.getElementById('rr-bar').style.width='0%';document.getElementById('rr-sl').textContent='SL: -';document.getElementById('rr-ent').textContent='ENT: -';document.getElementById('rr-tgt').textContent='TGT: -';}
const cashStr=(d.connected&&d.margin_synced)?('₹'+d.available_cash.toFixed(2)):'— (Not Connected)';
document.getElementById('cash-val').textContent=cashStr;
document.getElementById('cash-synced').textContent='Synced: '+(d.portfolio_updated||'-');
document.getElementById('drw-cash').textContent=cashStr;
document.getElementById('max-lot-lbl').textContent='Max: '+d.max_affordable_lots+' Lot';
document.getElementById('lot-qty-lbl').textContent=d.lots+'L ('+(d.lots*d.lot_size)+')';
const wL=parseInt(document.getElementById('lots-input').value||1),over=!d.paper_mode&&wL>d.max_affordable_lots;
document.getElementById('lots-set-btn').disabled=over;
document.getElementById('lot-guard-note').textContent=over?'Margin too low for '+wL+' lots.':'Applies from next trade.';
document.getElementById('strategy-mode-badge').textContent=d.strategy_mode_badge;
const ce=d.ce_eval||{},pe=d.pe_eval||{},bRef=(gridLeg==='CE'?ce:pe).band||'';
document.getElementById('band-low').className='py-0.5 rounded border '+(bRef==='<= H-24'?'bg-[#bdf56e]/20 border-[#bdf56e] text-[#bdf56e] font-bold':'bg-[#141e17] text-slate-400 border-[#223127]');
document.getElementById('band-mid').className='py-0.5 rounded border '+(bRef==='H-24..H-12'?'bg-[#bdf56e]/20 border-[#bdf56e] text-[#bdf56e] font-bold':'bg-[#141e17] text-slate-400 border-[#223127]');
document.getElementById('band-high').className='py-0.5 rounded border '+(bRef==='>= H-12'?'bg-[#bdf56e]/20 border-[#bdf56e] text-[#bdf56e] font-bold':'bg-[#141e17] text-slate-400 border-[#223127]');
const paint=(p,ev)=>{document.getElementById(p+'-closer-tag').classList.toggle('hidden',!ev.closer_switch);if(ev.state==='WAIT_PULLBACK'){document.getElementById(p+'-trig-txt').textContent='🔒 WAIT PULLBACK';document.getElementById(p+'-trig-sub').textContent=ev.pullback_text;}else if(ev.state==='READY'||ev.state==='REENTRY'){document.getElementById(p+'-trig-txt').textContent='✅ '+ev.entry_label+' ('+ev.entry_level+')';document.getElementById(p+'-trig-sub').textContent=ev.dist_text;}else{document.getElementById(p+'-trig-txt').textContent='Waiting...';document.getElementById(p+'-trig-sub').textContent='-';}};
paint('ce',ce);paint('pe',pe);renderGrid(gridLeg==='CE'?d.ce_grid:d.pe_grid,gridLeg==='CE'?ce:pe);
const tk=d.thinking_state+'|'+d.thinking_line;if(tk!==lastThinkKey){lastThinkKey=tk;document.getElementById('kf-icon').setAttribute('class','kf-svg shrink-0 kf-'+(d.thinking_state||'idle'));document.getElementById('thinking-ticker').textContent=d.thinking_line;}
document.getElementById('ce-sym').textContent=d.ce_symbol;document.getElementById('pe-sym').textContent=d.pe_symbol;
document.getElementById('ce-ltp-badge').textContent='LTP: '+d.ce_ltp;document.getElementById('pe-ltp-badge').textContent='LTP: '+d.pe_ltp;
if(d.ce_greeks)document.getElementById('ce-greeks').textContent=`Δ ${d.ce_greeks.delta} | IV ${d.ce_greeks.iv} | OI ${d.ce_greeks.oi}`;
if(d.pe_greeks)document.getElementById('pe-greeks').textContent=`Δ ${d.pe_greeks.delta} | IV ${d.pe_greeks.iv} | OI ${d.pe_greeks.oi}`;
if(d.ce_candles.length){ceChart.s.setData(d.ce_candles);ceChart.s.setMarkers(d.ce_markers);syncLines(ceChart,d.ce_grid,ce.entry_level);}
if(d.pe_candles.length){peChart.s.setData(d.pe_candles);peChart.s.setMarkers(d.pe_markers);syncLines(peChart,d.pe_grid,pe.entry_level);}
document.getElementById('port-updated').textContent='Updated: '+(d.portfolio_updated||'-');
document.getElementById('pos-cnt').textContent=(d.open_positions||[]).length;
document.getElementById('hold-cnt').textContent=(d.holdings||[]).length;
document.getElementById('drw-positions').innerHTML=(d.open_positions||[]).length?d.open_positions.map(p=>`<div class="p-2 rounded bg-[#141e17] border border-[#223127] flex justify-between"><span>${p.trading_symbol||'-'}</span><span class="text-[#bdf56e]">Qty ${p.quantity||0}</span></div>`).join(''):'No open positions.';
document.getElementById('drw-holdings').innerHTML=(d.holdings||[]).length?d.holdings.map(h=>`<div class="p-2 rounded bg-[#141e17] border border-[#223127] flex justify-between"><span>${h.trading_symbol||'-'}</span><span class="text-slate-200">Qty ${h.quantity||0}</span></div>`).join(''):'No holdings loaded.';
const tb=document.getElementById('trades-tbody');
if(d.trade_history.length){tb.innerHTML=d.trade_history.map(t=>`<tr><td class="py-1.5 px-2">${t.trade_no}</td><td class="py-1.5 px-2">${t.symbol}</td><td class="py-1.5 px-2">${t.lots}</td><td class="py-1.5 px-2">${t.entry_price}</td><td class="py-1.5 px-2">${t.exit_price}</td><td class="py-1.5 px-2 ${t.slippage>0?'text-rose-400':'text-emerald-400'}">${(t.slippage>=0?'+':'')+t.slippage.toFixed(2)}</td><td class="py-1.5 px-2">${t.reason}</td><td class="py-1.5 px-2 text-right font-bold ${t.net_rs>=0?'text-emerald-400':'text-rose-400'}">₹${t.net_rs.toFixed(2)}</td></tr>`).join('');}
if(d.logs.length!==lastLogCount){lastLogCount=d.logs.length;const box=document.getElementById('logs-box');const items=d.logs.filter(x=>logFilter==='all'?true:logFilter==='thinking'?x.cat==='thinking':(x.msg.includes('ENTRY')||x.msg.includes('TARGET')||x.msg.includes('SL HIT')||x.msg.includes('SWITCH')));box.innerHTML=items.slice().reverse().map(x=>`<div class="${x.cat==='thinking'?'text-[#bdf56e]/90':'text-slate-300'}">[${x.ts}] ${x.msg}</div>`).join('');}
}catch(e){}}
poll();setInterval(poll,3000);
</script>
</body>
</html>"""


@app.route("/")
@requires_auth
def index():
    return render_template_string(HTML_TEMPLATE)


@app.route("/api/state")
@requires_auth
def api_state():
    with STATE_LOCK:
        payload = copy.deepcopy(BOT_STATE)
    payload["server_ist"] = now_ist().strftime("%I:%M:%S %p")
    return jsonify(payload)


@app.route("/api/portfolio/sync", methods=["POST"])
@requires_auth
def api_portfolio_sync():
    ok = refresh_portfolio()
    return jsonify({"ok": ok, "updated": BOT_STATE["portfolio_updated"]})


@app.route("/api/selftest", methods=["POST"])
@requires_auth
def api_selftest():
    log(f"🩺 Self-Test started ({VERSION})...")
    check_static_ip()
    ping_ms = None
    groww_ok = False
    if groww:
        try:
            t0 = time.time()
            q = groww.get_quote(exchange=groww.EXCHANGE_NSE, segment=groww.SEGMENT_CASH, trading_symbol="NIFTY")
            ping_ms = round((time.time() - t0) * 1000)
            ltp = (q.get("last_price") or q.get("ohlc", {}).get("close", 0)) if isinstance(q, dict) else 0
            groww_ok = bool(ltp)
            log(f"🩺 Groww API Ping: {'OK' if groww_ok else 'EMPTY'} ({ping_ms} ms) | NIFTY: {ltp}")
        except Exception as e:
            log(f"🩺 Groww API Ping FAILED: {e}")
    else:
        log("🩺 Groww API: Not connected yet (session not logged in).")
    port_ok = refresh_portfolio() if groww else False
    log(f"🩺 Margin/Portfolio API: {'OK' if port_ok else 'SKIPPED/FAILED'} | Available: ₹{BOT_STATE['available_cash']:,.2f}")
    tg_ok = send_tg(f"🩺 ARS {VERSION} Self-Test OK\nIP: {BOT_STATE['static_ip']} [{BOT_STATE['static_ip_status']}]\nGroww: {'OK' if groww_ok else 'NO'} ({ping_ms} ms)\nMargin: ₹{BOT_STATE['available_cash']:,.2f}")
    log(f"🩺 Telegram Alert Test: {'OK' if tg_ok else 'FAILED (check TG_TOKEN / TG_CHAT_ID)'}")
    return jsonify({"ok": True, "groww_ok": groww_ok, "ping_ms": ping_ms, "portfolio_ok": port_ok, "tg_ok": tg_ok})


@app.route("/api/control", methods=["POST"])
@requires_auth
def api_control():
    global LOTS, TGT_PTS, SL_PTS, PAPER_MODE
    data = request.get_json(silent=True) or {}
    action = data.get("action")
    if action == "direction" and data.get("mode") in ("AUTO", "CE", "PE"):
        BOT_STATE["direction_mode"] = data["mode"]
    elif action == "toggle_pause":
        BOT_STATE["paused"] = not BOT_STATE["paused"]
    elif action == "square_off":
        BOT_STATE["force_square_off"] = True
    elif action == "quick_buy" and data.get("leg") in ("CE", "PE"):
        BOT_STATE["manual_buy_leg"] = data["leg"]
    elif action == "toggle_filter" and data.get("key") in BOT_STATE["filters"]:
        k = data["key"]
        BOT_STATE["filters"][k] = not BOT_STATE["filters"][k]
    elif action == "set_mode":
        want_paper = bool(data.get("paper", True))
        if not want_paper and not check_static_ip(strict_live=True):
            return jsonify({"ok": False, "error": "LIVE blocked: Static IP mismatch!"}), 403
        BOT_STATE["paper_mode"] = want_paper
        PAPER_MODE = want_paper
    elif action == "set_lots":
        n = max(1, min(MAX_LOTS, int(data.get("lots", 1))))
        if not BOT_STATE["paper_mode"] and n > BOT_STATE["max_affordable_lots"]:
            return jsonify({"ok": False, "error": "Insufficient margin"}), 400
        BOT_STATE["lots"] = n
        LOTS = n
    elif action == "set_risk":
        BOT_STATE["tgt_pts"] = float(data.get("tgt", 16.0))
        BOT_STATE["sl_pts"] = float(data.get("sl", 15.0))
        TGT_PTS, SL_PTS = BOT_STATE["tgt_pts"], BOT_STATE["sl_pts"]
    return jsonify({"ok": True})


def start_web_server():
    app.run(host="0.0.0.0", port=cfg["port"], debug=False, use_reloader=False, threaded=True)


# ==============================================================================
# 10. SHUTDOWN HANDLERS & 24/7 TRADING SESSION ENGINE
# ==============================================================================
def notify_bot_stopped(reason="Bot stopped"):
    global _SHUTDOWN_NOTIFIED
    if _SHUTDOWN_NOTIFIED:
        return
    _SHUTDOWN_NOTIFIED = True
    send_tg(f"🛑 Bot Stopped [{VERSION}]\nReason: {reason}\nDay PnL: {BOT_STATE['day_pnl_pts']:+.2f} pts (₹{BOT_STATE['day_pnl_rs']:+,.2f})")


def _handle_exit(signum, frame):
    release_single_instance_lock()
    notify_bot_stopped(f"Signal {signum}")
    raise SystemExit(0)


atexit.register(release_single_instance_lock)
for _s in ("SIGINT", "SIGTERM"):
    try:
        signal.signal(getattr(signal, _s), _handle_exit)
    except Exception:
        pass


def run_trading_session(today, legs, trackers, meta, master):
    expiry, is_expiry_day, ce_strike, pe_strike, dyn_off, leg_candles = meta
    today_str = str(today)

    ACTIVE_INSTRUMENTS["CE"], ACTIVE_INSTRUMENTS["PE"] = legs["CE"], legs["PE"]
    with STATE_LOCK:
        BOT_STATE["expiry"] = expiry.strftime("%Y-%m-%d")
        BOT_STATE["is_expiry_day"] = is_expiry_day
        BOT_STATE["itm_offset"] = dyn_off
        BOT_STATE["ce_strike"], BOT_STATE["pe_strike"] = ce_strike, pe_strike
        BOT_STATE["ce_symbol"], BOT_STATE["pe_symbol"] = legs["CE"]["symbol"], legs["PE"]["symbol"]
        BOT_STATE["ce_grid"] = tracker_to_grid(trackers["CE"])
        BOT_STATE["pe_grid"] = tracker_to_grid(trackers["PE"])
        BOT_STATE["preview_mode"] = False
        BOT_STATE["off_hours"] = False
        BOT_STATE["api_state"] = "CONNECTED" if BOT_STATE["connected"] else "DISCONNECTED"

    for k in ("CE", "PE"):
        tr = trackers[k]
        send_chart_snapshot(
            legs[k]["symbol"], leg_candles.get(k, []), tr["H"],
            caption=f"📸 {legs[k]['symbol']} 9:16-9:29 Levels\n🔵 H: {tr['H']} | 🟡 H-12: {tr['M']} | 🔵 H-24: {tr['L']}\n🟢 Zone [H-6..H+6]: {tr['zone_low']}..{tr['zone_high']}",
        )

    trades, pnl, rs_sum, chg_sum, hist = restore_state_from_csv(today_str)
    with STATE_LOCK:
        BOT_STATE["trades_count"] = trades
        BOT_STATE["day_pnl_pts"] = pnl
        BOT_STATE["day_pnl_rs"] = rs_sum
        BOT_STATE["est_charges_rs"] = chg_sum
        BOT_STATE["real_net_pnl_rs"] = round(rs_sum - chg_sum, 2)
        BOT_STATE["trade_history"] = hist

    st_saved = load_daily_state_atomic(today_str)
    reentry_leg = st_saved.get("reentry_leg") if st_saved else None
    reentry_price = float(st_saved.get("reentry_price", 0.0)) if st_saved else 0.0
    sl_streak = int(st_saved.get("sl_streak", 0)) if st_saved else 0
    cooldown_until = dt.datetime.fromisoformat(st_saved["cooldown_until"]) if (st_saved and st_saved.get("cooldown_until")) else None
    if st_saved:
        with STATE_LOCK:
            BOT_STATE["ce_markers"] = st_saved.get("ce_markers", [])
            BOT_STATE["pe_markers"] = st_saved.get("pe_markers", [])
    BOT_STATE["reentry_leg"], BOT_STATE["reentry_price"] = reentry_leg, reentry_price

    update_dashboard_candles(legs, today)
    refresh_market_telemetry()
    refresh_portfolio()

    rec_pos = reconcile_live_broker_state(legs)
    if rec_pos:
        k = rec_pos["leg"]
        trades += 1
        BOT_STATE["trades_count"] = trades
        res, outcome, exit_p, lu = execute_triggered_trade(
            k, "RECOVERED ACTIVE", legs[k], rec_pos["entry_price"], rec_pos["entry_price"],
            trackers[k], trades, legs, today, lots_used=rec_pos["lots_used"],
        )
        pnl = round(pnl + res, 2)
        _accumulate_pnl(res, lu, rec_pos["entry_price"], exit_p)
        save_daily_state_atomic(today_str, trades, pnl, reentry_leg, reentry_price, sl_streak, cooldown_until)

    BOT_STATE["banner_text"] = f"{VERSION} Active — Strict Strategy | TGT +{TGT_PTS} / SL -{SL_PTS} | 24/7 Engine ON."
    last_checked_min = None

    while now_ist().time() < HARD_EXIT_TIME and today_ist() == today:
        if pnl >= float(BOT_STATE["day_max_profit"]) or pnl <= float(BOT_STATE["day_max_loss"]):
            BOT_STATE["status"] = "Daily PnL Limit Reached"
            break
        if trades >= MAX_TRADES and pnl >= SIDEWAYS_PROFIT:
            BOT_STATE["status"] = "Sideways Profit Lock"
            break
        if BOT_STATE["filters"].get("expiry_cutoff") and is_expiry_day and now_ist().time() >= EXPIRY_NOON_CUTOFF:
            BOT_STATE["status"] = "Expiry 2PM Cutoff"
            break

        if BOT_STATE.get("manual_buy_leg") in ("CE", "PE") and not BOT_STATE["paused"]:
            m_leg = BOT_STATE["manual_buy_leg"]
            BOT_STATE["manual_buy_leg"] = None
            ltp_now = BOT_STATE[f"{m_leg.lower()}_ltp"]
            if ltp_now > 0:
                trades += 1
                BOT_STATE["trades_count"] = trades
                res, outcome, exit_p, lu = execute_triggered_trade(m_leg, "⚡ QUICK BUY", legs[m_leg], ltp_now, ltp_now, trackers[m_leg], trades, legs, today)
                pnl = round(pnl + res, 2)
                _accumulate_pnl(res, lu, ltp_now, exit_p)
                save_daily_state_atomic(today_str, trades, pnl, reentry_leg, reentry_price, sl_streak, cooldown_until)
                continue

        if BOT_STATE["paused"]:
            BOT_STATE["status"] = "Paused by User"
            record_thinking("idle", "Bot paused by user — standing by.", "paused")
            time.sleep(2)
            continue

        if now_ist().time() >= ENTRY_CUTOFF_TIME:
            BOT_STATE["status"] = "Entry Cutoff (After 3:00 PM)"
            time.sleep(10)
            continue

        if cooldown_until and now_ist() < cooldown_until:
            BOT_STATE["status"] = f"2-SL Cooldown until {cooldown_until:%H:%M:%S}"
            time.sleep(5)
            continue

        if reentry_leg is not None:
            k = reentry_leg
            status, planned, fill_p, lu = wait_and_adjust_entry(
                k, legs[k], reentry_price, tracker_to_grid(trackers[k]),
                is_first=False, is_expiry_day=is_expiry_day, is_reentry=True,
                opp_key=None, opp_inst=None, opp_grid=None, today=today, legs=legs, trades_done=trades,
            )
            if status == "FILLED":
                trades += 1
                BOT_STATE["trades_count"] = trades
                res, outcome, exit_p, lu = execute_triggered_trade(k, "RE-ENTRY", legs[k], planned, fill_p, trackers[k], trades, legs, today, lots_used=lu)
                pnl = round(pnl + res, 2)
                _accumulate_pnl(res, lu, fill_p, exit_p)
                if outcome == "SL" and fill_p <= trackers[k]["H"]:
                    reentry_leg, reentry_price = k, fill_p
                    sl_streak += 1
                else:
                    reentry_leg, reentry_price = None, 0.0
                    if outcome == "TGT":
                        sl_streak = 0
                BOT_STATE["reentry_leg"], BOT_STATE["reentry_price"] = reentry_leg, reentry_price
            else:
                reentry_leg, reentry_price = None, 0.0
            save_daily_state_atomic(today_str, trades, pnl, reentry_leg, reentry_price, sl_streak, cooldown_until)
            continue

        BOT_STATE["status"] = f"Watching SL-Limit Levels ({BOT_STATE['direction_mode']})"
        now_t = now_ist()
        cur_min = now_t.replace(second=0, microsecond=0)
        if cur_min == last_checked_min or now_t.second < 4:
            time.sleep(1.5)
            continue
        last_checked_min = cur_min

        update_dashboard_candles(legs, today)
        refresh_market_telemetry()
        refresh_portfolio()

        ce_ev, pe_ev = evaluate_leg_entry_and_switch(
            LAST_CLOSED_CL["CE"], LAST_CLOSED_CL["PE"],
            BOT_STATE["ce_ltp"], BOT_STATE["pe_ltp"],
            BOT_STATE["ce_grid"], BOT_STATE["pe_grid"], trades, is_expiry_day,
        )

        leg_order = ["CE", "PE"] if BOT_STATE["direction_mode"] == "AUTO" else [BOT_STATE["direction_mode"]]
        for k in leg_order:
            ev = ce_ev if k == "CE" else pe_ev
            if ev["state"] != "READY" or ev["entry_level"] is None:
                continue
            opp_k = "PE" if k == "CE" else "CE"
            status, planned, fill_p, lu = wait_and_adjust_entry(
                k, legs[k], ev["entry_level"], tracker_to_grid(trackers[k]),
                is_first=(trades == 0), is_expiry_day=is_expiry_day, is_reentry=False,
                opp_key=opp_k, opp_inst=legs[opp_k], opp_grid=tracker_to_grid(trackers[opp_k]),
                today=today, legs=legs, trades_done=trades,
            )
            if status == "SWITCH":
                last_checked_min = None
                break
            if status == "FILLED":
                trades += 1
                BOT_STATE["trades_count"] = trades
                res, outcome, exit_p, lu = execute_triggered_trade(k, ev["entry_label"], legs[k], planned, fill_p, trackers[k], trades, legs, today, lots_used=lu)
                pnl = round(pnl + res, 2)
                _accumulate_pnl(res, lu, fill_p, exit_p)
                if outcome == "TGT":
                    sl_streak = 0
                    reentry_leg, reentry_price = None, 0.0
                elif outcome == "SL":
                    sl_streak += 1
                    reentry_leg, reentry_price = (k, fill_p) if fill_p <= trackers[k]["H"] else (None, 0.0)
                    if BOT_STATE["filters"].get("sl_cooldown") and sl_streak >= 2:
                        cooldown_until = now_ist() + dt.timedelta(minutes=30)
                        sl_streak = 0
                        log(f"⏸️ 2 consecutive SLs — Cooldown until {cooldown_until:%H:%M:%S}", alert=True)
                BOT_STATE["reentry_leg"], BOT_STATE["reentry_price"] = reentry_leg, reentry_price
                save_daily_state_atomic(today_str, trades, pnl, reentry_leg, reentry_price, sl_streak, cooldown_until)
                break

    summary = f"📊 Day Summary ({today}) | Trades: {trades} | Net PnL: {pnl:+.2f} pts (₹{BOT_STATE['day_pnl_rs']:+,.2f} | Real Net ₹{BOT_STATE['real_net_pnl_rs']:+,.2f})"
    log(summary, alert=True)
    csv_file = os.path.join(BASE_DIR, f"trades_{today_str}.csv")
    if os.path.exists(csv_file):
        send_tg_doc(csv_file, caption=summary)


def main():
    global LOT_SIZE
    acquire_single_instance_lock()
    prevent_system_sleep()

    threading.Thread(target=start_web_server, daemon=True).start()
    threading.Thread(target=start_telegram_commands, daemon=True).start()

    check_ist_clock_drift()
    nifty = {"symbol": "NIFTY", "groww_symbol": "NSE-NIFTY", "exch": "NSE", "segment": "CASH"}
    off_hours_synced_key = None

    while True:
        today = today_ist()
        now_t = now_ist().time()

        # Market Closed / Weekend / Pre-Market Diagnostics
        if today.weekday() >= 5 or now_t >= HARD_EXIT_TIME or now_t < PRE_MARKET_REFRESH_TIME:
            if today.weekday() >= 5:
                reason_lbl = "WEEKEND"
            elif now_t < PRE_MARKET_REFRESH_TIME:
                reason_lbl = "PRE-MARKET"
            else:
                reason_lbl = "AFTER MARKET HOURS"

            with STATE_LOCK:
                BOT_STATE["off_hours"] = True
                BOT_STATE["status"] = f"Standby ({reason_lbl} — Next 09:10 AM IST)"
                BOT_STATE["banner_text"] = f"Market closed ({reason_lbl}). Strategy checking paused until next trading day 09:10 AM IST."

            sync_key = f"{today}|{reason_lbl}"
            if off_hours_synced_key != sync_key:
                log(f"🕒 IST Clock connected: {now_ist():%Y-%m-%d %H:%M:%S} IST (drift {BOT_STATE['ist_drift_sec']:+.1f}s)")
                log(f"🌙 Market Closed ({reason_lbl}) — Strategy checking & order execution are paused.")
                log(f"⏳ Next token refresh in {next_session_countdown_str()}")
                log_env_key_audit()
                check_static_ip()
                log(f"🌐 Static IP: {BOT_STATE['static_ip']} [{BOT_STATE['static_ip_status']}]")

                if force_relogin(reason=f"Off-hours startup check ({reason_lbl})", retries=2, wait_sec=5, send_alert=False):
                    refresh_market_telemetry()
                    refresh_portfolio()
                    log(f"💼 Off-hours sync OK — Available Margin: ₹{BOT_STATE['available_cash']:,.2f} | Nifty: {BOT_STATE['nifty_spot']} | VIX: {BOT_STATE['vix_spot']}")
                    with STATE_LOCK:
                        BOT_STATE["api_state"] = "STANDBY"
                else:
                    log("⚠️ Off-hours Groww login failed — will retry at next session (09:10 AM IST).")

                record_thinking(
                    "idle",
                    f"Standby ({reason_lbl}) — Clock & API checked. Strategy paused until 09:10 AM IST.",
                    f"standby|{sync_key}",
                )
                off_hours_synced_key = sync_key

            time.sleep(30)
            continue

        off_hours_synced_key = None
        BOT_STATE["off_hours"] = False

        if not check_static_ip():
            BOT_STATE["status"] = "Retrying Static IP check..."
            BOT_STATE["banner_text"] = "LIVE IP MISMATCH — retrying in 60s."
            time.sleep(60)
            continue

        reset_daily_state_for_new_day()
        if not force_relogin(reason="Daily 09:10 AM IST fresh session"):
            time.sleep(30)
            continue

        master = get_scrip_master()
        if not master:
            log("Empty scrip master — retrying in 20s...")
            time.sleep(20)
            continue
        LOT_SIZE = get_dynamic_lot_size(master)
        BOT_STATE["lot_size"] = LOT_SIZE

        while now_ist().time() < PRE_ENTRY_RECHECK_TIME:
            time.sleep(5)
        verify_session_alive(nifty)

        while now_ist().time() < TRADE_START_TIME:
            time.sleep(2)

        legs, trackers, meta = fetch_daily_nifty_and_legs(today, nifty, master)
        if legs is None:
            time.sleep(20)
            continue
        if legs == []:
            BOT_STATE["status"] = "Market Holiday (Verified via LTP + Candles)"
            log("ℹ️ Verified NSE holiday today — standing by until tomorrow.", alert=True)
            while today_ist() == today:
                time.sleep(60)
            continue

        run_trading_session(today, legs, trackers, meta, master)

        while today_ist() == today:
            time.sleep(60)


if __name__ == "__main__":
    main()#!/usr/bin/env python3
"""
A-R-S NIFTY 50 ALGO TERMINAL — v7.2 (24/7 Production + Off-Hours Diagnostics)

CHANGELOG (v7.0 -> v7.2):
- Strategy: 100% locked v6/v7 rules unchanged (+16.0 TGT / -15.0 SL, strict closed-candle cl rule).
- Diagnostics: Added public Login Screen Market Status badge (Open / Pre-Market / After Hours / Weekend).
- Diagnostics: Added header API connection badge (CONNECTED / STANDBY / DISCONNECTED).
- Diagnostics: Fixed ₹0.00 confusion — shows '— (Not Connected)' until Groww sync completes + 'Synced: HH:MM:SS IST'.
- Diagnostics: Added 1-time off-hours/weekend Startup Diagnostics (.env keys check, IST drift, Static IP, Groww auth, lot size, next session countdown) + off-hours portfolio & telemetry sync.
- Diagnostics: Added 1-click 'Self-Test' button (/api/selftest) checking Groww API ping (ms), Margin API, and Telegram test alert.
- Fix: _client_ip() now resolves public IP on LAN/Wi-Fi requests instead of private 192.168.x.x.
- Fix: Pending SL-Limit /status & Thinking Monitor now show 'below trigger' / 'above trigger' instead of misleading negative PnL.
"""

import os
import sys
import csv
import copy
import json
import time
import atexit
import signal
import secrets
import ipaddress
import platform
import threading
import subprocess
import datetime as dt
from collections import deque
from functools import wraps
from zoneinfo import ZoneInfo

import pyotp
import requests
import pandas as pd
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import mplfinance as mpf
from flask import (
    Flask, render_template_string, jsonify, request,
    session, redirect, url_for, send_file,
)

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

try:
    from growwapi import GrowwAPI
except ImportError:
    GrowwAPI = None

# ==============================================================================
# 1. CORE STRATEGY PARAMETERS, IST TIME & RUNTIME CONFIG
# ==============================================================================
VERSION = "v7.2"
IST = ZoneInfo("Asia/Kolkata")

PAPER_MODE = os.environ.get("PAPER_MODE", "true").strip().lower() in ("1", "true", "yes")
LOTS = int(os.environ.get("LOTS", 1))
MAX_LOTS = int(os.environ.get("MAX_LOTS", 50))
LOT_SIZE = int(os.environ.get("LOT_SIZE", 65))
ITM_OFFSET = 150

SL_PTS = 15.0
TGT_PTS = 16.0
DAY_MAX_LOSS = -60.0
DAY_MAX_PROFIT = 60.0
SIDEWAYS_PROFIT = 15.0
MAX_TRADES = 5
TRAIL_TRIGGER_PTS = 10.0
TRAIL_LOCK_PTS = 1.0

PRE_MARKET_REFRESH_TIME = dt.time(9, 10)
START_RANGE = dt.time(9, 16)
END_RANGE = dt.time(9, 29)
STRIKE_TIME = dt.time(9, 28)
PRE_ENTRY_RECHECK_TIME = dt.time(9, 29, 15)
TRADE_START_TIME = dt.time(9, 30, 5)
ENTRY_CUTOFF_TIME = dt.time(15, 0)
HARD_EXIT_TIME = dt.time(15, 18)
EXPIRY_NOON_CUTOFF = dt.time(14, 0)

EST_BROKERAGE_PER_ORDER = 20.0
EST_CHARGES_PCT_TURNOVER = 0.0012

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOCK_FILE = os.path.join(BASE_DIR, ".ars_bot_v7.lock")

STATE_LOCK = threading.Lock()
_AUTH_LOCK = threading.Lock()
_CONSEC_API_FAILS = 0
_LAST_THINK_SIG = ""
_LOCK_HANDLE = None
_SLEEP_PROC = None
_SHUTDOWN_NOTIFIED = False

THINK_RING = deque(maxlen=100)
LOG_RING = deque(maxlen=250)


def now_ist() -> dt.datetime:
    return dt.datetime.now(IST).replace(tzinfo=None)


def today_ist() -> dt.date:
    return now_ist().date()


def to_chart_ts(bar_dt: dt.datetime) -> int:
    return int(bar_dt.replace(tzinfo=dt.timezone.utc).timestamp())


def get_public_market_status():
    now_t = now_ist()
    t = now_t.time()
    if now_t.weekday() >= 5:
        return "WEEKEND — MARKET CLOSED", "amber", "Next session: Mon 09:10 AM IST"
    if t < dt.time(9, 15):
        return "PRE-MARKET STANDBY", "amber", "Market opens: 09:15 AM IST"
    if t >= dt.time(15, 30):
        return "AFTER MARKET HOURS", "amber", "Next session: Next trading day 09:10 AM IST"
    return "LIVE MARKET HOURS", "emerald", f"IST: {now_t:%H:%M:%S}"


def next_session_countdown_str():
    now_t = now_ist()
    target_date = now_t.date()
    if now_t.time() >= PRE_MARKET_REFRESH_TIME:
        target_date += dt.timedelta(days=1)
    while target_date.weekday() >= 5:
        target_date += dt.timedelta(days=1)
    target_dt = dt.datetime.combine(target_date, PRE_MARKET_REFRESH_TIME)
    delta = target_dt - now_t
    total_mins = max(0, int(delta.total_seconds() // 60))
    hrs, mins = divmod(total_mins, 60)
    return f"{hrs}h {mins}m ({target_date:%a %d %b}, 09:10 AM IST)"


def load_config():
    cfg_path = os.path.join(BASE_DIR, "config.json")
    file_cfg = {}
    if os.path.exists(cfg_path):
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                file_cfg = json.load(f)
        except Exception:
            pass
    return {
        "groww_totp_token": os.environ.get("GROWW_API_KEY", file_cfg.get("groww_totp_token", "")),
        "groww_totp_secret": os.environ.get("GROWW_TOTP_SECRET", file_cfg.get("groww_totp_secret", "")),
        "tg_token": os.environ.get("TG_TOKEN", file_cfg.get("tg_token", "")),
        "tg_chat_id": os.environ.get("TG_CHAT_ID", file_cfg.get("tg_chat_id", "")),
        "gsheet_url": os.environ.get("GSHEET_URL", file_cfg.get("gsheet_url", "")),
        "web_user": os.environ.get("WEB_USER", file_cfg.get("web_user", "admin")),
        "web_pass": os.environ.get("WEB_PASS", file_cfg.get("web_pass", "ars123")),
        "expected_static_ip": os.environ.get("EXPECTED_STATIC_IP", file_cfg.get("expected_static_ip", "")).strip(),
        "flask_secret": os.environ.get("FLASK_SECRET", file_cfg.get("flask_secret", secrets.token_hex(24))),
        "port": int(os.environ.get("PORT", file_cfg.get("port", 5000))),
    }


cfg = load_config()
groww = None
ACTIVE_INSTRUMENTS = {"CE": None, "PE": None}
LAST_CLOSED_CL = {"CE": 0.0, "PE": 0.0}

MFA_STORE = {}
LOGIN_ATTEMPTS = {}

# ==============================================================================
# 2. GLOBAL BOT STATE (SINGLE SOURCE OF TRUTH)
# ==============================================================================
def make_empty_grid():
    return {"p6": 0.0, "hi": 0.0, "m6": 0.0, "m12": 0.0, "m24": 0.0}


def make_empty_eval():
    return {
        "state": "IDLE",
        "mode_badge": "1ST TRADE MODE",
        "band": "-",
        "cl": 0.0,
        "ltp": 0.0,
        "entry_level": None,
        "entry_label": "-",
        "dist_pts": None,
        "dist_text": "Waiting...",
        "pullback_need_pts": 0.0,
        "pullback_line": 0.0,
        "pullback_text": "",
        "closer_switch": False,
        "highlight_key": None,
        "highlight_color": "none",
    }


BOT_STATE = {
    "version": VERSION,
    "status": "Initializing...",
    "banner_type": "info",
    "banner_text": f"Starting A-R-S Nifty 50 Algo Terminal {VERSION} (24/7 Engine)...",
    "paper_mode": PAPER_MODE,
    "connected": False,
    "api_state": "STANDBY",  # CONNECTED | STANDBY | DISCONNECTED
    "off_hours": False,
    "direction_mode": "AUTO",
    "paused": False,
    "lots": LOTS,
    "lot_size": LOT_SIZE,
    "max_affordable_lots": 1,
    "available_cash": 0.0,
    "margin_synced": False,
    "est_margin_per_lot": 15000.0,
    "tgt_pts": TGT_PTS,
    "sl_pts": SL_PTS,
    "day_max_profit": DAY_MAX_PROFIT,
    "day_max_loss": DAY_MAX_LOSS,
    "trades_count": 0,
    "day_pnl_pts": 0.0,
    "day_pnl_rs": 0.0,
    "est_charges_rs": 0.0,
    "real_net_pnl_rs": 0.0,
    "active_trade": False,
    "order_filled": False,
    "active_order_id": None,
    "active_sl_order_id": None,
    "active_lots_used": 0,
    "active_leg": "-",
    "active_zone": "-",
    "active_symbol": "-",
    "planned_entry": 0.0,
    "entry_price": 0.0,
    "sl_price": 0.0,
    "tgt_price": 0.0,
    "active_ltp": 0.0,
    "active_pts": 0.0,
    "trailed_be": False,
    "force_square_off": False,
    "manual_buy_leg": None,
    "reentry_leg": None,
    "reentry_price": 0.0,
    "sl_streak": 0,
    "cooldown_until": None,
    "expiry": "-",
    "is_expiry_day": False,
    "itm_offset": ITM_OFFSET,
    "preview_mode": True,
    "static_ip": "checking...",
    "static_ip_status": "INFO",
    "ist_drift_sec": 0.0,
    "nifty_spot": 0.0,
    "nifty_change": 0.0,
    "nifty_change_pct": 0.0,
    "nifty_high": 0.0,
    "nifty_low": 0.0,
    "vix_spot": 0.0,
    "vix_change_pct": 0.0,
    "ce_greeks": {"delta": "-", "iv": "-", "oi": "-"},
    "pe_greeks": {"delta": "-", "iv": "-", "oi": "-"},
    "holdings": [],
    "open_positions": [],
    "portfolio_updated": "-",
    "ce_symbol": "-",
    "pe_symbol": "-",
    "ce_strike": 0,
    "pe_strike": 0,
    "ce_ltp": 0.0,
    "pe_ltp": 0.0,
    "ce_grid": make_empty_grid(),
    "pe_grid": make_empty_grid(),
    "ce_eval": make_empty_eval(),
    "pe_eval": make_empty_eval(),
    "ce_candles": [],
    "pe_candles": [],
    "ce_markers": [],
    "pe_markers": [],
    "strategy_mode_badge": "1ST TRADE MODE",
    "thinking_state": "idle",
    "thinking_line": f"Initializing A-R-S {VERSION} 24/7 engine...",
    "thinking_logs": [],
    "logs": [],
    "trade_history": [],
    "filters": {
        "trail_be": False,
        "vwap_filter": False,
        "sl_cooldown": False,
        "expiry_cutoff": False,
    },
}


def tick_round(p):
    return round(round(float(p) / 0.05) * 0.05, 2)


def calc_est_charges(entry_p, exit_p, qty):
    turnover = (float(entry_p) + float(exit_p)) * qty
    return round((2.0 * EST_BROKERAGE_PER_ORDER) + (turnover * EST_CHARGES_PCT_TURNOVER), 2)


def format_active_status_line():
    if not BOT_STATE["active_trade"]:
        return BOT_STATE["thinking_line"]
    leg = BOT_STATE["active_leg"]
    ep = float(BOT_STATE["entry_price"] or 0.0)
    ltp = float(BOT_STATE["active_ltp"] or 0.0)
    tgt = float(BOT_STATE["tgt_price"] or 0.0)
    sl = float(BOT_STATE["sl_price"] or 0.0)
    if BOT_STATE["order_filled"]:
        pts = round(ltp - ep, 2) if ltp > 0 else 0.0
        return f"ACTIVE {leg} (FILLED) @ {ep:.2f} | LTP {ltp:.2f} ({pts:+.2f} pts) | TGT {tgt:.2f} | SL {sl:.2f}"
    if ltp > 0:
        diff = round(ep - ltp, 2)
        dir_txt = f"{abs(diff):.2f} pts below trigger" if diff >= 0 else f"{abs(diff):.2f} pts above trigger"
        return f"PENDING {leg} @ {ep:.2f} | LTP {ltp:.2f} ({dir_txt}) | TGT {tgt:.2f} | SL {sl:.2f}"
    return f"PENDING {leg} @ {ep:.2f} | Waiting for LTP | TGT {tgt:.2f} | SL {sl:.2f}"


def _clear_active_trade():
    BOT_STATE["active_trade"] = False
    BOT_STATE["order_filled"] = False
    BOT_STATE["active_order_id"] = None
    BOT_STATE["active_sl_order_id"] = None
    BOT_STATE["active_lots_used"] = 0
    BOT_STATE["active_leg"] = "-"
    BOT_STATE["active_zone"] = "-"
    BOT_STATE["active_symbol"] = "-"
    BOT_STATE["planned_entry"] = 0.0
    BOT_STATE["entry_price"] = 0.0
    BOT_STATE["sl_price"] = 0.0
    BOT_STATE["tgt_price"] = 0.0
    BOT_STATE["active_ltp"] = 0.0
    BOT_STATE["active_pts"] = 0.0
    BOT_STATE["trailed_be"] = False
    BOT_STATE["force_square_off"] = False


def reset_daily_state_for_new_day():
    global _LAST_THINK_SIG
    with STATE_LOCK:
        _LAST_THINK_SIG = ""
        THINK_RING.clear()
        LOG_RING.clear()
        ACTIVE_INSTRUMENTS["CE"] = None
        ACTIVE_INSTRUMENTS["PE"] = None
        LAST_CLOSED_CL["CE"] = 0.0
        LAST_CLOSED_CL["PE"] = 0.0
        BOT_STATE["trades_count"] = 0
        BOT_STATE["day_pnl_pts"] = 0.0
        BOT_STATE["day_pnl_rs"] = 0.0
        BOT_STATE["est_charges_rs"] = 0.0
        BOT_STATE["real_net_pnl_rs"] = 0.0
        BOT_STATE["trade_history"] = []
        BOT_STATE["ce_symbol"] = "-"
        BOT_STATE["pe_symbol"] = "-"
        BOT_STATE["ce_strike"] = 0
        BOT_STATE["pe_strike"] = 0
        BOT_STATE["ce_ltp"] = 0.0
        BOT_STATE["pe_ltp"] = 0.0
        BOT_STATE["ce_greeks"] = {"delta": "-", "iv": "-", "oi": "-"}
        BOT_STATE["pe_greeks"] = {"delta": "-", "iv": "-", "oi": "-"}
        BOT_STATE["ce_grid"] = make_empty_grid()
        BOT_STATE["pe_grid"] = make_empty_grid()
        BOT_STATE["ce_eval"] = make_empty_eval()
        BOT_STATE["pe_eval"] = make_empty_eval()
        BOT_STATE["ce_candles"] = []
        BOT_STATE["pe_candles"] = []
        BOT_STATE["ce_markers"] = []
        BOT_STATE["pe_markers"] = []
        BOT_STATE["reentry_leg"] = None
        BOT_STATE["reentry_price"] = 0.0
        BOT_STATE["sl_streak"] = 0
        BOT_STATE["cooldown_until"] = None
        BOT_STATE["strategy_mode_badge"] = "1ST TRADE MODE"
        BOT_STATE["thinking_logs"] = []
        BOT_STATE["logs"] = []
        BOT_STATE["preview_mode"] = True
        BOT_STATE["off_hours"] = False
        _clear_active_trade()


# ==============================================================================
# 3. SYSTEM PROTECTION (LOCK, SLEEP, STATIC IP, IST DRIFT, DIAGNOSTICS)
# ==============================================================================
def acquire_single_instance_lock():
    global _LOCK_HANDLE
    try:
        _LOCK_HANDLE = open(LOCK_FILE, "w")
        if platform.system() == "Windows":
            import msvcrt
            msvcrt.locking(_LOCK_HANDLE.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(_LOCK_HANDLE.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        _LOCK_HANDLE.write(f"{os.getpid()} | {now_ist().isoformat()}\n")
        _LOCK_HANDLE.flush()
    except Exception:
        print(f"ERROR: Another instance of groww_bot-{VERSION}.py is already running!", flush=True)
        sys.exit(1)


def release_single_instance_lock():
    global _LOCK_HANDLE, _SLEEP_PROC
    try:
        if _SLEEP_PROC:
            _SLEEP_PROC.terminate()
            _SLEEP_PROC = None
        if _LOCK_HANDLE:
            _LOCK_HANDLE.close()
            _LOCK_HANDLE = None
        if os.path.exists(LOCK_FILE):
            os.remove(LOCK_FILE)
    except Exception:
        pass


def prevent_system_sleep():
    global _SLEEP_PROC
    sys_name = platform.system()
    try:
        if sys_name == "Windows":
            import ctypes
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x00000001)
        elif sys_name == "Darwin":
            _SLEEP_PROC = subprocess.Popen(
                ["caffeinate", "-di", "-w", str(os.getpid())],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
    except Exception:
        pass


def check_static_ip(strict_live=None):
    is_live = (not BOT_STATE["paper_mode"]) if strict_live is None else strict_live
    ip = "UNKNOWN"
    for url in ("https://api.ipify.org", "https://ifconfig.me/ip"):
        try:
            r = requests.get(url, timeout=5)
            if r.status_code == 200 and r.text.strip():
                ip = r.text.strip()
                break
        except Exception:
            continue

    BOT_STATE["static_ip"] = ip
    exp = cfg.get("expected_static_ip", "")
    if not is_live:
        BOT_STATE["static_ip_status"] = "INFO" if not exp else ("OK" if ip == exp else "MISMATCH")
        return True
    if exp and ip != exp:
        BOT_STATE["static_ip_status"] = "MISMATCH"
        log(f"LIVE IP MISMATCH! Current={ip} | Expected={exp}", alert=True)
        return False
    BOT_STATE["static_ip_status"] = "OK" if exp else "INFO"
    return True


def check_ist_clock_drift():
    try:
        r = requests.get("https://worldtimeapi.org/api/timezone/Asia/Kolkata", timeout=5)
        if r.status_code == 200:
            srv_str = r.json().get("datetime", "")[:19]
            srv_dt = dt.datetime.strptime(srv_str, "%Y-%m-%dT%H:%M:%S")
            drift = round((now_ist() - srv_dt).total_seconds(), 2)
            BOT_STATE["ist_drift_sec"] = drift
            if abs(drift) > 5.0:
                log(f"IST Clock Drift Warning: {drift:+.1f}s vs NTP!", alert=True)
    except Exception:
        pass


def log_env_key_audit():
    checks = {
        "GROWW_API_KEY": bool(cfg.get("groww_totp_token")),
        "GROWW_TOTP_SECRET": bool(cfg.get("groww_totp_secret")),
        "TG_TOKEN": bool(cfg.get("tg_token")),
        "TG_CHAT_ID": bool(cfg.get("tg_chat_id")),
        "GSHEET_URL": bool(cfg.get("gsheet_url")),
    }
    summary = " | ".join(f"{k}: {'OK' if v else 'MISSING'}" for k, v in checks.items())
    log(f"🔑 .env Audit — {summary}")


# ==============================================================================
# 4. LOGGING, THINKING MONITOR, TELEGRAM, SNAPSHOTS & GOOGLE SHEET
# ==============================================================================
def _async_post(fn, *args, **kwargs):
    threading.Thread(target=fn, args=args, kwargs=kwargs, daemon=True).start()


def send_tg(msg):
    token, chat_id = cfg.get("tg_token", ""), cfg.get("tg_chat_id", "")
    if not token or not chat_id:
        return False
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data={"chat_id": chat_id, "text": msg},
            timeout=10,
        )
        return r.status_code == 200
    except Exception as e:
        print(f"TG send error: {e}", flush=True)
        return False


def send_tg_doc(path, caption=""):
    token, chat_id = cfg.get("tg_token", ""), cfg.get("tg_chat_id", "")
    if not token or not chat_id or not os.path.exists(path):
        return
    try:
        with open(path, "rb") as f:
            requests.post(
                f"https://api.telegram.org/bot{token}/sendDocument",
                data={"chat_id": chat_id, "caption": caption},
                files={"document": f},
                timeout=20,
            )
    except Exception as e:
        print(f"TG doc error: {e}", flush=True)


def log(msg, alert=False, category="system"):
    ts = now_ist().strftime("%H:%M:%S")
    entry = f"[{ts}] {msg}"
    print(entry, flush=True)
    with STATE_LOCK:
        LOG_RING.append({"ts": ts, "cat": category, "msg": msg})
        BOT_STATE["logs"] = list(LOG_RING)[-120:]
    try:
        with open(os.path.join(BASE_DIR, "bot_log.txt"), "a", encoding="utf-8") as f:
            f.write(f"{today_ist()} {entry}\n")
    except Exception:
        pass
    if alert:
        _async_post(send_tg, msg)


def record_thinking(state_key, line, dedupe_sig=None):
    global _LAST_THINK_SIG
    ts = now_ist().strftime("%H:%M:%S")
    with STATE_LOCK:
        BOT_STATE["thinking_state"] = state_key
        BOT_STATE["thinking_line"] = line
        sig = dedupe_sig if dedupe_sig is not None else f"{state_key}|{line}"
        if sig == _LAST_THINK_SIG:
            return
        _LAST_THINK_SIG = sig
        THINK_RING.append({"ts": ts, "state": state_key, "msg": line})
        BOT_STATE["thinking_logs"] = list(THINK_RING)
        LOG_RING.append({"ts": ts, "cat": "thinking", "msg": f"[THINK] {line}"})
        BOT_STATE["logs"] = list(LOG_RING)[-120:]


def add_chart_marker(leg_key, candle_dt, position, color, shape, text):
    ts = to_chart_ts(candle_dt)
    key = "ce_markers" if leg_key == "CE" else "pe_markers"
    with STATE_LOCK:
        BOT_STATE[key].append({"time": ts, "position": position, "color": color, "shape": shape, "text": text})
        BOT_STATE[key] = sorted(BOT_STATE[key], key=lambda m: m["time"])


def push_to_gsheet(row_dict):
    gs_url = cfg.get("gsheet_url", "").strip()
    if not gs_url:
        return
    try:
        requests.post(gs_url, json=row_dict, timeout=10)
    except Exception as e:
        log(f"Google Sheet sync note: {e}")


def _send_chart_snapshot_worker(symbol, candle_list, h_val, entry=None, sl=None, tgt=None, caption=""):
    if not candle_list or h_val <= 0:
        return
    img_path = os.path.join(BASE_DIR, f"snap_{symbol}_{int(time.time() * 1000)}.png")
    try:
        df = pd.DataFrame(candle_list, columns=["Date", "Open", "High", "Low", "Close"])
        df["Date"] = pd.to_datetime(df["Date"])
        df.set_index("Date", inplace=True)

        hlines = [h_val + 6, h_val, h_val - 6, h_val - 12, h_val - 24]
        colors = ["#bdf56e", "#38bdf8", "#cbd5e1", "#fbbf24", "#60a5fa"]
        if entry:
            hlines.append(entry); colors.append("#3b82f6")
        if sl:
            hlines.append(sl); colors.append("#f87171")
        if tgt:
            hlines.append(tgt); colors.append("#34d399")

        mpf.plot(
            df, type="candle", style="nightclouds",
            title=f"{symbol} (H+6..H-24)",
            hlines=dict(hlines=hlines, colors=colors, linewidths=0.9),
            savefig=dict(fname=img_path, dpi=110, bbox_inches="tight"),
            warn_too_much_data=2000,
        )
        token, chat_id = cfg.get("tg_token", ""), cfg.get("tg_chat_id", "")
        if token and chat_id and os.path.exists(img_path):
            with open(img_path, "rb") as f:
                requests.post(
                    f"https://api.telegram.org/bot{token}/sendPhoto",
                    data={"chat_id": chat_id, "caption": caption},
                    files={"photo": f},
                    timeout=20,
                )
    except Exception as e:
        print(f"Snapshot error ({symbol}): {e}", flush=True)
    finally:
        plt.close("all")
        try:
            if os.path.exists(img_path):
                os.remove(img_path)
        except Exception:
            pass


def send_chart_snapshot(symbol, candle_list, h_val, entry=None, sl=None, tgt=None, caption=""):
    _async_post(_send_chart_snapshot_worker, symbol, list(candle_list), h_val, entry, sl, tgt, caption)


# ==============================================================================
# 5. CSV SLIPPAGE TRACKER & ATOMIC STATE PERSISTENCE (4-LEVEL RECOVERY)
# ==============================================================================
def state_file_path(today_str):
    return os.path.join(BASE_DIR, f"state_{today_str}.json")


def save_daily_state_atomic(today_str, trades, pnl_pts, reentry_leg, reentry_price, sl_streak, cooldown_until):
    with STATE_LOCK:
        payload = {
            "date": today_str,
            "trades": trades,
            "day_pnl_pts": round(pnl_pts, 2),
            "reentry_leg": reentry_leg,
            "reentry_price": round(float(reentry_price or 0.0), 2),
            "sl_streak": sl_streak,
            "cooldown_until": cooldown_until.isoformat() if cooldown_until else None,
            "ce_markers": list(BOT_STATE.get("ce_markers", [])),
            "pe_markers": list(BOT_STATE.get("pe_markers", [])),
            "updated_at": now_ist().isoformat(),
        }
    target = state_file_path(today_str)
    tmp = target + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)
    except Exception as e:
        log(f"Atomic state save error: {e}")


def load_daily_state_atomic(today_str):
    p = state_file_path(today_str)
    if not os.path.exists(p):
        return None
    try:
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        log(f"Atomic state load error: {e}")
        return None


def record_csv(trade_no, symbol, leg_key, entry_t, planned_entry, actual_fill, exit_t, exit_p, reason, pts, lots_used):
    today_str = str(today_ist())
    qty = lots_used * LOT_SIZE
    rupees = round(pts * qty, 2)
    slippage = round(actual_fill - planned_entry, 2)
    charges = calc_est_charges(actual_fill, exit_p, qty)
    net_rs = round(rupees - charges, 2)

    fname = os.path.join(BASE_DIR, f"trades_{today_str}.csv")
    exists = os.path.exists(fname)
    try:
        with open(fname, "a", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            if not exists:
                w.writerow([
                    "Date", "Trade No", "Symbol", "Leg", "Lots", "Qty",
                    "Entry Time", "Planned Entry", "Actual Fill", "Slippage_Pts",
                    "Exit Time", "Exit Price", "Reason", "Points", "Rupees",
                    "Est_Charges", "Net_Rupees",
                ])
            w.writerow([
                today_str, trade_no, symbol, leg_key, lots_used, qty,
                entry_t, round(planned_entry, 2), round(actual_fill, 2), f"{slippage:+.2f}",
                exit_t, round(exit_p, 2), reason, f"{pts:+.2f}", f"{rupees:+.2f}",
                f"{charges:.2f}", f"{net_rs:+.2f}",
            ])
    except Exception as e:
        log(f"CSV write error: {e}")

    row_obj = {
        "trade_no": trade_no, "symbol": symbol, "leg": leg_key, "lots": lots_used,
        "entry_time": entry_t, "planned_entry": round(planned_entry, 2),
        "entry_price": round(actual_fill, 2), "slippage": slippage,
        "exit_time": exit_t, "exit_price": round(exit_p, 2),
        "reason": reason, "pts": round(pts, 2), "rs": rupees,
        "charges": charges, "net_rs": net_rs,
    }
    with STATE_LOCK:
        BOT_STATE["trade_history"].append(row_obj)

    _async_post(push_to_gsheet, {
        "date": today_str, "trade_no": trade_no, "symbol": symbol,
        "lots": lots_used, "qty": qty, "entry_time": entry_t,
        "entry_price": round(actual_fill, 2), "exit_time": exit_t,
        "exit_price": round(exit_p, 2), "reason": reason,
        "points": round(pts, 2), "rupees": rupees,
    })


def restore_state_from_csv(today_str):
    fname = os.path.join(BASE_DIR, f"trades_{today_str}.csv")
    if not os.path.exists(fname):
        return 0, 0.0, 0.0, 0.0, []
    trades, pts_sum, rs_sum, chg_sum = 0, 0.0, 0.0, 0.0
    history = []
    try:
        with open(fname, "r", encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                trades += 1
                pts = float(str(row.get("Points", "0")).replace("+", "") or 0)
                rs = float(str(row.get("Rupees", "0")).replace("+", "") or 0)
                lots_u = int(float(row.get("Lots", 1) or 1))
                planned = float(row.get("Planned Entry", row.get("Entry Price", 0)) or 0)
                actual = float(row.get("Actual Fill", row.get("Entry Price", 0)) or 0)
                slip = float(str(row.get("Slippage_Pts", actual - planned)).replace("+", "") or 0)
                exit_p = float(row.get("Exit Price", 0) or 0)
                chg = float(row.get("Est_Charges", calc_est_charges(actual, exit_p, lots_u * LOT_SIZE)) or 0)
                net_rs = float(str(row.get("Net_Rupees", rs - chg)).replace("+", "") or 0)

                pts_sum += pts
                rs_sum += rs
                chg_sum += chg
                history.append({
                    "trade_no": int(row.get("Trade No", trades)),
                    "symbol": row.get("Symbol", "-"),
                    "leg": row.get("Leg", "CE" if "CE" in str(row.get("Symbol", "")) else "PE"),
                    "lots": lots_u,
                    "entry_time": row.get("Entry Time", "-"),
                    "planned_entry": round(planned, 2),
                    "entry_price": round(actual, 2),
                    "slippage": round(slip, 2),
                    "exit_time": row.get("Exit Time", "-"),
                    "exit_price": round(exit_p, 2),
                    "reason": row.get("Reason", "-"),
                    "pts": round(pts, 2),
                    "rs": round(rs, 2),
                    "charges": round(chg, 2),
                    "net_rs": round(net_rs, 2),
                })
        log(f"♻️ CSV->UI Restored: trades={trades}, PnL={pts_sum:+.2f} pts (₹{rs_sum:+,.0f})", alert=True)
        return trades, round(pts_sum, 2), round(rs_sum, 2), round(chg_sum, 2), history
    except Exception as e:
        log(f"CSV restore error: {e}")
        return 0, 0.0, 0.0, 0.0, []


# ==============================================================================
# 6. GROWW 24/7 AUTH, WATCHDOG, MARKET DATA & SAFE EXECUTION
# ==============================================================================
def force_relogin(reason="Scheduled refresh", retries=5, wait_sec=15, send_alert=True):
    global groww, _CONSEC_API_FAILS
    with _AUTH_LOCK:
        last_err = None
        for attempt in range(1, retries + 1):
            try:
                if GrowwAPI is None:
                    raise RuntimeError("growwapi package is not installed.")
                if not cfg["groww_totp_token"] or not cfg["groww_totp_secret"]:
                    raise RuntimeError("GROWW_API_KEY or GROWW_TOTP_SECRET is empty!")
                totp_code = pyotp.TOTP(cfg["groww_totp_secret"]).now()
                access_token = GrowwAPI.get_access_token(
                    api_key=cfg["groww_totp_token"], totp=totp_code
                )
                groww = GrowwAPI(access_token)
                _CONSEC_API_FAILS = 0
                with STATE_LOCK:
                    BOT_STATE["connected"] = True
                    BOT_STATE["api_state"] = "STANDBY" if BOT_STATE["off_hours"] else "CONNECTED"
                mode = "PAPER MODE" if BOT_STATE["paper_mode"] else "LIVE REAL MONEY"
                log(f"✅ Groww Token Active ({reason}) [{mode}] — {now_ist():%H:%M:%S} IST", alert=send_alert)
                return True
            except Exception as e:
                last_err = e
                log(f"Groww login attempt {attempt}/{retries} failed ({reason}): {e}")
                if attempt < retries:
                    time.sleep(wait_sec)
        with STATE_LOCK:
            BOT_STATE["connected"] = False
            BOT_STATE["api_state"] = "DISCONNECTED"
        log(f"❌ Groww login failed ({reason}): {last_err}", alert=send_alert)
        return False


def _note_api_result(ok: bool):
    global _CONSEC_API_FAILS
    if ok:
        _CONSEC_API_FAILS = 0
        return
    _CONSEC_API_FAILS += 1
    if _CONSEC_API_FAILS >= 3:
        log("🔄 3 consecutive API errors — auto-relogin watchdog triggered!", alert=True)
        force_relogin(reason="Watchdog auto-reauth", retries=3, wait_sec=10)


def fetch_ltp(inst):
    if not groww or not inst:
        return 0.0
    try:
        sym = f"{inst['exch']}_{inst['symbol']}"
        res = groww.get_ltp(segment=inst.get("segment", "FNO"), exchange_trading_symbols=sym)
        if isinstance(res, dict):
            payload = res.get("payload") if isinstance(res.get("payload"), dict) else res
            val = payload.get(sym, res.get(sym, 0.0))
            _note_api_result(True)
            return float(val or 0.0)
    except Exception as e:
        log(f"LTP fetch error ({inst['symbol']}): {e}")
        _note_api_result(False)
    return 0.0


def verify_session_alive(nifty_inst):
    if fetch_ltp(nifty_inst) > 0:
        return True
    log("⚠️ Token recheck failed — issuing fresh token before 9:30 AM...", alert=True)
    return force_relogin(reason="Pre-market 09:29:15 recheck")


def candles(inst, start_dt, end_dt):
    if not groww or not inst:
        return []
    s_str = start_dt.strftime("%Y-%m-%d %H:%M:%S")
    e_str = end_dt.strftime("%Y-%m-%d %H:%M:%S")
    res = None
    try:
        if hasattr(groww, "get_historical_candles") and inst.get("groww_symbol"):
            res = groww.get_historical_candles(
                exchange=inst["exch"], segment=inst.get("segment", "FNO"),
                groww_symbol=inst["groww_symbol"], start_time=s_str, end_time=e_str,
                candle_interval="1minute",
            )
        else:
            res = groww.get_historical_candle_data(
                trading_symbol=inst["symbol"], exchange=inst["exch"],
                segment=inst.get("segment", "FNO"), start_time=s_str, end_time=e_str,
                interval_in_minutes=1,
            )
        _note_api_result(True)
    except Exception as e:
        log(f"Candle fetch error ({inst['symbol']}): {e}")
        _note_api_result(False)
        return []

    raw = []
    if isinstance(res, dict):
        raw = res.get("candles") or (res.get("payload") or {}).get("candles") or []

    out = []
    for row in raw:
        try:
            t_val = row[0]
            if isinstance(t_val, (int, float)):
                bar_dt = dt.datetime.fromtimestamp(t_val, tz=IST).replace(tzinfo=None)
            else:
                bar_dt = dt.datetime.fromisoformat(str(t_val).replace("Z", ""))
            out.append((bar_dt, float(row[1]), float(row[2]), float(row[3]), float(row[4])))
        except Exception:
            continue
    return sorted(out, key=lambda x: x[0])


def get_scrip_master(retries=3):
    if not groww:
        return []
    for i in range(1, retries + 1):
        try:
            df = groww.get_all_instruments()
            recs = df.to_dict("records") if hasattr(df, "to_dict") else list(df)
            if recs:
                return recs
        except Exception as e:
            log(f"Scrip master error ({i}/{retries}): {e}")
            time.sleep(5)
    return []


def get_dynamic_itm_offset(today, is_expiry_day):
    if is_expiry_day:
        return 50
    if today.weekday() == 2:
        return 100
    return ITM_OFFSET


def get_dynamic_lot_size(master):
    for item in master:
        if item.get("segment") == "FNO" and item.get("underlying_symbol") == "NIFTY" and item.get("lot_size"):
            try:
                return int(float(item["lot_size"]))
            except Exception:
                pass
    return LOT_SIZE


def pick_expiry(master, today):
    exps = set()
    for item in master:
        if item.get("segment") == "FNO" and item.get("underlying_symbol") == "NIFTY":
            e = str(item.get("expiry_date", ""))[:10]
            try:
                d = dt.datetime.strptime(e, "%Y-%m-%d").date()
                if d >= today:
                    exps.add(d)
            except Exception:
                pass
    s = sorted(exps)
    if not s:
        return today, False
    return s[0], (s[0] == today)


def get_opt(master, expiry, strike, opt_type):
    exp_str = expiry.strftime("%Y-%m-%d")
    for item in master:
        if (
            item.get("segment") == "FNO"
            and item.get("underlying_symbol") == "NIFTY"
            and str(item.get("expiry_date", "")).startswith(exp_str)
            and item.get("instrument_type") == opt_type
            and abs(float(item.get("strike_price", 0)) - strike) < 1
        ):
            return {
                "symbol": item["trading_symbol"],
                "groww_symbol": item.get("groww_symbol", ""),
                "exch": "NSE",
                "segment": "FNO",
            }
    return None


def safe_place(inst, side, otype, qty_override=None, price=0.0, trigger=None):
    if BOT_STATE["paper_mode"]:
        return f"PAPER-{int(time.time() * 1000)}"
    if not groww or not inst:
        return None
    try:
        qty = int(qty_override if qty_override is not None else BOT_STATE["lots"] * LOT_SIZE)
        kwargs = {
            "trading_symbol": inst["symbol"],
            "quantity": qty,
            "validity": "DAY",
            "exchange": inst["exch"],
            "segment": inst.get("segment", "FNO"),
            "product": "MIS",
            "order_type": otype,
            "transaction_type": side,
        }
        if price:
            kwargs["price"] = tick_round(price)
        if trigger:
            kwargs["trigger_price"] = tick_round(trigger)
        res = groww.place_order(**kwargs)
        oid = res.get("groww_order_id") or res.get("order_id") if isinstance(res, dict) else None
        return str(oid) if oid else None
    except Exception as e:
        log(f"❌ PLACE ORDER FAILED {side} {inst['symbol']}: {e}", alert=True)
        return None


def safe_cancel(order_id, segment="FNO"):
    if not order_id or str(order_id).startswith("PAPER-") or BOT_STATE["paper_mode"] or not groww:
        return True
    try:
        if hasattr(groww, "cancel_order"):
            groww.cancel_order(groww_order_id=str(order_id), segment=segment)
            log(f"🗑️ Cancelled pending order {order_id}")
            return True
    except Exception as e:
        log(f"safe_cancel note ({order_id}): {e}")
    return False


def get_order_fill_status(order_id, segment="FNO"):
    if not order_id or BOT_STATE["paper_mode"] or not groww:
        return False, 0.0, "PENDING"
    try:
        if hasattr(groww, "get_order_detail"):
            d = groww.get_order_detail(groww_order_id=str(order_id), segment=segment)
        elif hasattr(groww, "get_order_status"):
            d = groww.get_order_status(groww_order_id=str(order_id), segment=segment)
        else:
            return False, 0.0, "UNKNOWN"
        if isinstance(d, dict):
            payload = d.get("payload") if isinstance(d.get("payload"), dict) else d
            st = str(payload.get("order_status", payload.get("status", ""))).upper()
            avg_p = float(payload.get("average_fill_price", payload.get("avg_price", 0.0)) or 0.0)
            if st in ("EXECUTED", "COMPLETE", "FILLED"):
                return True, avg_p, st
            if st in ("REJECTED", "CANCELLED", "EXPIRED"):
                return False, 0.0, st
            return False, avg_p, st
    except Exception:
        pass
    return False, 0.0, "PENDING"


def get_live_net_qty(symbol):
    if BOT_STATE["paper_mode"] or not groww:
        return 1
    try:
        if hasattr(groww, "get_positions_for_user"):
            res = groww.get_positions_for_user(segment="FNO")
            positions = res.get("positions", []) if isinstance(res, dict) else (res or [])
            for p in positions:
                if p.get("trading_symbol") == symbol:
                    return int(float(p.get("quantity", 0) or 0))
        return 0
    except Exception as e:
        log(f"Position check error ({symbol}): {e}")
        return -1


def safe_exit_market(inst, sl_oid, qty):
    safe_cancel(sl_oid)
    if BOT_STATE["paper_mode"]:
        return True
    live_qty = get_live_net_qty(inst["symbol"])
    if live_qty == 0:
        log(f"ℹ️ {inst['symbol']} already flat at broker — skipping MARKET exit.")
        return False
    exit_qty = live_qty if live_qty > 0 else qty
    safe_place(inst, "SELL", "MARKET", qty_override=exit_qty)
    return True


def reconcile_live_broker_state(legs):
    if BOT_STATE["paper_mode"] or not groww:
        return None
    try:
        if hasattr(groww, "get_order_list"):
            ol = groww.get_order_list(segment="FNO")
            orders = ol.get("order_list", []) if isinstance(ol, dict) else (ol or [])
            syms = {legs[k]["symbol"] for k in ("CE", "PE") if legs.get(k)}
            for o in orders:
                st = str(o.get("order_status", "")).upper()
                sym = o.get("trading_symbol", "")
                oid = o.get("groww_order_id") or o.get("order_id")
                if sym in syms and st in ("OPEN", "PENDING", "TRIGGER_PENDING", "NEW"):
                    safe_cancel(oid, segment="FNO")
                    log(f"♻️ Cancelled orphan pending order {oid} ({sym})", alert=True)

        if hasattr(groww, "get_positions_for_user"):
            pos_res = groww.get_positions_for_user(segment="FNO")
            positions = pos_res.get("positions", []) if isinstance(pos_res, dict) else (pos_res or [])
            for p in positions:
                net_qty = int(float(p.get("quantity", 0) or 0))
                sym = p.get("trading_symbol", "")
                if net_qty > 0:
                    for k in ("CE", "PE"):
                        if legs.get(k) and legs[k]["symbol"] == sym:
                            avg_p = float(p.get("credit_price", p.get("avg_price", 0.0)) or 0.0)
                            lots_rec = max(1, net_qty // max(1, LOT_SIZE))
                            log(f"♻️ RECOVERED LIVE POSITION: {sym} x {lots_rec}L @ {avg_p}", alert=True)
                            return {"leg": k, "entry_price": avg_p, "lots_used": lots_rec}
    except Exception as e:
        log(f"Broker reconciliation note: {e}")
    return None


def refresh_market_telemetry():
    ce_l = fetch_ltp(ACTIVE_INSTRUMENTS.get("CE"))
    pe_l = fetch_ltp(ACTIVE_INSTRUMENTS.get("PE"))
    with STATE_LOCK:
        if ce_l > 0:
            BOT_STATE["ce_ltp"] = round(ce_l, 2)
        if pe_l > 0:
            BOT_STATE["pe_ltp"] = round(pe_l, 2)
        if BOT_STATE["active_trade"]:
            cur = BOT_STATE["ce_ltp"] if BOT_STATE["active_leg"] == "CE" else BOT_STATE["pe_ltp"]
            if cur > 0:
                BOT_STATE["active_ltp"] = cur
                BOT_STATE["active_pts"] = round(cur - BOT_STATE["entry_price"], 2)

    if not groww:
        return
    try:
        q_n = groww.get_quote(exchange=groww.EXCHANGE_NSE, segment=groww.SEGMENT_CASH, trading_symbol="NIFTY")
        if isinstance(q_n, dict):
            ohlc = q_n.get("ohlc", {})
            ltp = q_n.get("last_price") or ohlc.get("close", 0)
            if ltp:
                with STATE_LOCK:
                    BOT_STATE["nifty_spot"] = round(float(ltp), 2)
                    BOT_STATE["nifty_change"] = round(float(q_n.get("day_change", 0) or 0), 2)
                    BOT_STATE["nifty_change_pct"] = round(float(q_n.get("day_change_perc", 0) or 0), 2)
                    BOT_STATE["nifty_high"] = round(float(ohlc.get("high", ltp) or ltp), 2)
                    BOT_STATE["nifty_low"] = round(float(ohlc.get("low", ltp) or ltp), 2)
    except Exception:
        pass
    try:
        q_v = groww.get_quote(exchange=groww.EXCHANGE_NSE, segment=groww.SEGMENT_CASH, trading_symbol="INDIAVIX")
        if isinstance(q_v, dict):
            v_ltp = q_v.get("last_price") or q_v.get("ohlc", {}).get("close", 0)
            if v_ltp:
                with STATE_LOCK:
                    BOT_STATE["vix_spot"] = round(float(v_ltp), 2)
                    BOT_STATE["vix_change_pct"] = round(float(q_v.get("day_change_perc", 0) or 0), 2)
    except Exception:
        pass
    if BOT_STATE["expiry"] != "-" and (BOT_STATE["ce_strike"] or BOT_STATE["pe_strike"]):
        try:
            oc = groww.get_option_chain(exchange=groww.EXCHANGE_NSE, underlying="NIFTY", expiry_date=BOT_STATE["expiry"])
            strikes = oc.get("strikes", {}) if isinstance(oc, dict) else {}
            for leg_k, st_key in (("ce", "ce_strike"), ("pe", "pe_strike")):
                node = strikes.get(str(int(BOT_STATE[st_key])), {}).get(leg_k.upper(), {})
                if node:
                    g = node.get("greeks", {})
                    with STATE_LOCK:
                        BOT_STATE[f"{leg_k}_greeks"] = {
                            "delta": round(float(g.get("delta", 0) or 0), 2),
                            "iv": f"{round(float(g.get('iv', 0) or 0), 1)}%",
                            "oi": f"{int(node.get('open_interest', 0) or 0):,}",
                        }
        except Exception:
            pass


def refresh_portfolio():
    if not groww:
        return False
    try:
        if hasattr(groww, "get_available_margin_details"):
            m = groww.get_available_margin_details()
            payload = m.get("payload") if isinstance(m.get("payload"), dict) else m
            cash = float(payload.get("clear_cash", payload.get("fno_margin_details", {}).get("option_buy_balance_available", 0.0)) or 0.0)
            est_per_lot = max(5000.0, float(BOT_STATE.get("ce_ltp") or 200.0) * LOT_SIZE)
            with STATE_LOCK:
                BOT_STATE["available_cash"] = round(cash, 2)
                BOT_STATE["margin_synced"] = True
                BOT_STATE["est_margin_per_lot"] = round(est_per_lot, 2)
                BOT_STATE["max_affordable_lots"] = max(1, int(cash // est_per_lot)) if cash > 0 else 1
        if hasattr(groww, "get_holdings_for_user"):
            h_res = groww.get_holdings_for_user()
            h_list = (h_res.get("holdings") if isinstance(h_res, dict) else h_res) or []
            with STATE_LOCK:
                BOT_STATE["holdings"] = h_list
        if hasattr(groww, "get_positions_for_user"):
            p_res = groww.get_positions_for_user(segment="FNO")
            p_list = (p_res.get("positions") if isinstance(p_res, dict) else p_res) or []
            with STATE_LOCK:
                BOT_STATE["open_positions"] = [p for p in p_list if int(float(p.get("quantity", 0) or 0)) != 0]
        with STATE_LOCK:
            BOT_STATE["portfolio_updated"] = now_ist().strftime("%H:%M:%S IST")
        return True
    except Exception as e:
        log(f"Portfolio sync note: {e}")
        return False


def update_dashboard_candles(legs, today):
    start_dt = dt.datetime.combine(today, dt.time(9, 15))
    end_dt = now_ist()
    now_min = end_dt.replace(second=0, microsecond=0)
    for k in ("CE", "PE"):
        inst = legs.get(k)
        if not inst:
            continue
        c = candles(inst, start_dt, end_dt)
        if c:
            completed = [x for x in c if x[0] < now_min]
            if completed:
                LAST_CLOSED_CL[k] = completed[-1][4]
            lk = k.lower()
            with STATE_LOCK:
                BOT_STATE[f"{lk}_candles"] = [
                    {"time": to_chart_ts(x[0]), "open": x[1], "high": x[2], "low": x[3], "close": x[4]}
                    for x in c
                ]


def fetch_daily_nifty_and_legs(today, nifty_inst, master):
    idx = []
    for attempt in range(1, 7):
        idx_all = candles(nifty_inst, dt.datetime.combine(today, dt.time(9, 15)), now_ist())
        if idx_all:
            idx = [x for x in idx_all if x[0].hour == 9 and x[0].minute == 28] or [idx_all[-1]]
            break
        log(f"⏳ Waiting for live Nifty candles (attempt {attempt}/6)...")
        if attempt == 3:
            force_relogin(reason="09:28 candle fetch retry")
        time.sleep(8)

    if not idx:
        if fetch_ltp(nifty_inst) > 0:
            log("⚠️ Historical candle API lagged, but Nifty LTP is live! Retrying...", alert=True)
            return None, None, None
        return [], None, None

    atm = round(idx[0][4] / 50) * 50
    expiry, is_expiry_day = pick_expiry(master, today)
    dyn_off = get_dynamic_itm_offset(today, is_expiry_day)
    legs = {
        "CE": get_opt(master, expiry, atm - dyn_off, "CE"),
        "PE": get_opt(master, expiry, atm + dyn_off, "PE"),
    }
    if not legs["CE"] or not legs["PE"]:
        log("❌ Option legs missing from scrip master — will retry.", alert=True)
        return None, None, None

    trackers = {}
    leg_candles = {}
    for k, leg in legs.items():
        h_val = 0.0
        for attempt in range(1, 5):
            c = candles(
                leg,
                dt.datetime.combine(today, START_RANGE),
                dt.datetime.combine(today, END_RANGE) + dt.timedelta(minutes=1),
            )
            if c:
                h_val = round(max(x[2] for x in c), 2)
                if h_val > 0:
                    trackers[k] = make_leg_tracker(h_val)
                    leg_candles[k] = c
                    break
            log(f"⏳ Retrying 9:16-9:29 candles for {k} ({attempt}/4)...")
            time.sleep(5)
        if k not in trackers:
            log(f"❌ Invalid H=0.0 for {k} — refusing to start with corrupted levels!", alert=True)
            return None, None, None

    return legs, trackers, (expiry, is_expiry_day, atm - dyn_off, atm + dyn_off, dyn_off, leg_candles)


# ==============================================================================
# 7. SINGLE SOURCE OF TRUTH: LOCKED v6 STRATEGY ENGINE
# ==============================================================================
def make_leg_tracker(h_val):
    h = round(float(h_val), 2)
    return {"H": h, "M": round(h - 12.0, 2), "L": round(h - 24.0, 2), "zone_low": round(h - 6.0, 2), "zone_high": round(h + 6.0, 2)}


def tracker_to_grid(tracker):
    return {"p6": tracker["zone_high"], "hi": tracker["H"], "m6": tracker["zone_low"], "m12": tracker["M"], "m24": tracker["L"]}


def get_angel_entry_level(cl, grid, trades_done, is_expiry_day):
    if trades_done == 0:
        if cl >= grid["m12"]:
            return grid["p6"], "1ST: H+6", "p6"
        if cl <= grid["m24"]:
            return grid["m6"], "1ST: H-6", "m6"
        return grid["hi"], "1ST: H", "hi"
    else:
        if cl > grid["m12"]:
            return None, None, None
        if (not is_expiry_day) and cl <= grid["m24"]:
            return grid["m6"], "NEXT: H-6", "m6"
        return grid["hi"], "NEXT: H", "hi"


def _candle_band_label(cl, grid):
    if cl <= grid["m24"]:
        return "<= H-24"
    if cl >= grid["m12"]:
        return ">= H-12"
    return "H-24..H-12"


def evaluate_leg_entry_and_switch(ce_cl, pe_cl, ce_ltp, pe_ltp, ce_grid, pe_grid, trades_done, is_expiry_day, reentry_leg=None, reentry_price=0.0):
    if reentry_leg in ("CE", "PE"):
        mode_badge = "RE-ENTRY ACTIVE"
    elif trades_done == 0:
        mode_badge = "1ST TRADE MODE"
    else:
        mode_badge = "EXPIRY: NO H-6" if is_expiry_day else "2ND+ TRADE MODE"

    results = {}
    for leg_k, cl, ltp, grid in (("CE", ce_cl, ce_ltp, ce_grid), ("PE", pe_cl, pe_ltp, pe_grid)):
        ev = make_empty_eval()
        ev["mode_badge"] = mode_badge
        ev["cl"] = round(float(cl or 0.0), 2)
        ev["ltp"] = round(float(ltp or 0.0), 2)
        if not grid or grid["hi"] <= 0 or cl <= 0:
            results[leg_k] = ev
            continue

        ev["band"] = _candle_band_label(cl, grid)
        if reentry_leg == leg_k and reentry_price > 0:
            ev["state"] = "REENTRY"
            ev["entry_level"] = round(reentry_price, 2)
            ev["entry_label"] = f"RE-ENTRY @ {reentry_price:.2f}"
            if ltp > 0:
                d = round(reentry_price - ltp, 2)
                ev["dist_pts"] = d
                ev["dist_text"] = f"{d:.2f} pts away" if d >= 0 else f"{abs(d):.2f} pts above"
            ev["highlight_key"] = "hi"
            ev["highlight_color"] = "lime"
            results[leg_k] = ev
            continue

        lvl, lbl, hkey = get_angel_entry_level(cl, grid, trades_done, is_expiry_day)
        if lvl is None:
            need = round(cl - grid["m12"], 2)
            ev["state"] = "WAIT_PULLBACK"
            ev["pullback_need_pts"] = need
            ev["pullback_line"] = grid["m12"]
            ev["pullback_text"] = f"Need close <= {grid['m12']:.2f} (H-12) — {need:.2f} pts above"
            ev["dist_text"] = f"Pullback {need:.2f} pts"
            ev["highlight_key"] = "m12"
            ev["highlight_color"] = "amber"
        else:
            ev["state"] = "READY"
            ev["entry_level"] = round(lvl, 2)
            ev["entry_label"] = lbl
            ev["highlight_key"] = hkey
            ev["highlight_color"] = "lime"
            if ltp > 0:
                d = round(lvl - ltp, 2)
                ev["dist_pts"] = d
                ev["dist_text"] = f"{d:.2f} pts away" if d >= 0 else f"Pullback {abs(d):.2f} pts"
            else:
                ev["dist_text"] = f"Target @ {lvl:.2f}"
        results[leg_k] = ev

    ce_ev, pe_ev = results["CE"], results["PE"]
    ce_d, pe_d = ce_ev["dist_pts"], pe_ev["dist_pts"]
    ce_valid = ce_ev["state"] in ("READY", "REENTRY") and ce_d is not None and ce_d >= 0
    pe_valid = pe_ev["state"] in ("READY", "REENTRY") and pe_d is not None and pe_d >= 0

    if ce_valid and pe_valid:
        if (pe_d + 3.0) < ce_d:
            pe_ev["closer_switch"] = True
        elif (ce_d + 3.0) < pe_d:
            ce_ev["closer_switch"] = True
    elif pe_valid and not ce_valid:
        pe_ev["closer_switch"] = True
    elif ce_valid and not pe_valid:
        ce_ev["closer_switch"] = True

    with STATE_LOCK:
        BOT_STATE["strategy_mode_badge"] = mode_badge
        BOT_STATE["ce_eval"] = ce_ev
        BOT_STATE["pe_eval"] = pe_ev

    if BOT_STATE["paused"]:
        record_thinking("idle", "Bot paused by user — standing by.", "paused")
    elif BOT_STATE["active_trade"]:
        t_state = "lock" if BOT_STATE["order_filled"] else "scan"
        line = format_active_status_line()
        record_thinking(t_state, line, f"active|{BOT_STATE['active_leg']}|{BOT_STATE['order_filled']}|{round(BOT_STATE['active_ltp'], 1)}")
    else:
        ce_sum = f"CE: WAIT_PULLBACK (cl {ce_ev['cl']:.1f} > H-12 {ce_ev['pullback_line']:.1f})" if ce_ev["state"] == "WAIT_PULLBACK" else f"CE: {ce_ev['entry_label']} @ {ce_ev['entry_level']} ({ce_ev['dist_text']})"
        pe_sum = f"PE: WAIT_PULLBACK (cl {pe_ev['cl']:.1f} > H-12 {pe_ev['pullback_line']:.1f})" if pe_ev["state"] == "WAIT_PULLBACK" else f"PE: {pe_ev['entry_label']} @ {pe_ev['entry_level']} ({pe_ev['dist_text']})"
        near = (ce_valid and ce_d <= 3.0) or (pe_valid and pe_d <= 3.0)
        t_state = "dive" if near else ("scan" if (ce_valid or pe_valid) else "wait")
        record_thinking(t_state, f"Monitoring {BOT_STATE['direction_mode']} | {ce_sum}  •  {pe_sum}")

    return ce_ev, pe_ev


def wait_and_adjust_entry(leg_key, inst, entry, grid, is_first, is_expiry_day, is_reentry, opp_key, opp_inst, opp_grid, today, legs, trades_done):
    last_candle_min = None
    allow_m6 = not is_expiry_day
    planned_entry = float(entry)
    lots_used = int(BOT_STATE["lots"])

    with STATE_LOCK:
        BOT_STATE["active_trade"] = True
        BOT_STATE["order_filled"] = False
        BOT_STATE["active_lots_used"] = lots_used
        BOT_STATE["active_leg"] = leg_key
        BOT_STATE["active_zone"] = "RE-ENTRY" if is_reentry else "PENDING SL-LIMIT"
        BOT_STATE["active_symbol"] = inst["symbol"]
        BOT_STATE["planned_entry"] = planned_entry
        BOT_STATE["entry_price"] = entry
        BOT_STATE["sl_price"] = round(entry - float(BOT_STATE["sl_pts"]), 2)
        BOT_STATE["tgt_price"] = round(entry + float(BOT_STATE["tgt_pts"]), 2)
        BOT_STATE["status"] = f"Pending {leg_key} SL-Limit @ {entry:.2f}"

    log(f"⏳ [{leg_key}] PENDING SL-LIMIT BUY @ {entry} (SL:{BOT_STATE['sl_price']} | TGT:{BOT_STATE['tgt_price']} | {lots_used}L)", alert=True)
    oid = safe_place(inst, "BUY", "SL", qty_override=lots_used * LOT_SIZE, price=tick_round(entry + 1.0), trigger=tick_round(entry))
    BOT_STATE["active_order_id"] = oid
    if oid is None and not BOT_STATE["paper_mode"]:
        _clear_active_trade()
        return "CANCEL", planned_entry, entry, lots_used

    while now_ist().time() < HARD_EXIT_TIME:
        if BOT_STATE["force_square_off"]:
            BOT_STATE["force_square_off"] = False
            safe_cancel(oid)
            _clear_active_trade()
            return "CANCEL", planned_entry, entry, lots_used

        if now_ist().time() >= ENTRY_CUTOFF_TIME:
            safe_cancel(oid)
            log(f"⏰ [{leg_key}] 3:00 PM ENTRY CUTOFF — Pending order cancelled.", alert=True)
            _clear_active_trade()
            return "CANCEL", planned_entry, entry, lots_used

        time.sleep(3.5)
        now_t = now_ist()
        cur_min = now_t.replace(second=0, microsecond=0)

        new_bar = False
        if cur_min != last_candle_min and now_t.second >= 4:
            last_candle_min = cur_min
            update_dashboard_candles(legs, today)
            new_bar = True

        refresh_market_telemetry()
        ltp = BOT_STATE["ce_ltp"] if leg_key == "CE" else BOT_STATE["pe_ltp"]
        BOT_STATE["active_ltp"] = ltp
        record_thinking("scan", format_active_status_line(), f"pend|{leg_key}|{round(ltp, 1)}")

        if BOT_STATE["paper_mode"]:
            if ltp > 0 and ltp >= entry:
                return "FILLED", planned_entry, entry, lots_used
        else:
            filled, avg_fill, st = get_order_fill_status(oid)
            if filled:
                return "FILLED", planned_entry, (avg_fill if avg_fill > 0 else entry), lots_used
            if st in ("REJECTED", "CANCELLED", "EXPIRED"):
                log(f"⚠️ [{leg_key}] Order {oid} ended: {st}", alert=True)
                _clear_active_trade()
                return "CANCEL", planned_entry, entry, lots_used

        if not is_reentry and opp_inst and opp_grid and LAST_CLOSED_CL["CE"] > 0 and LAST_CLOSED_CL["PE"] > 0:
            ce_ev, pe_ev = evaluate_leg_entry_and_switch(
                LAST_CLOSED_CL["CE"], LAST_CLOSED_CL["PE"],
                BOT_STATE["ce_ltp"], BOT_STATE["pe_ltp"],
                grid if leg_key == "CE" else opp_grid,
                opp_grid if leg_key == "CE" else grid,
                trades_done, is_expiry_day,
            )
            opp_ev = pe_ev if leg_key == "CE" else ce_ev
            cur_ev = ce_ev if leg_key == "CE" else pe_ev
            if opp_ev["closer_switch"] and opp_ev["state"] == "READY" and opp_ev["dist_pts"] is not None and opp_ev["dist_pts"] >= 0:
                if cur_ev["dist_pts"] is None or (opp_ev["dist_pts"] + 3.0) < cur_ev["dist_pts"]:
                    safe_cancel(oid)
                    log(f"🔄 CLOSER SWITCH: {leg_key} ({cur_ev['dist_text']}) -> {opp_key} ({opp_ev['dist_text']})", alert=True)
                    _clear_active_trade()
                    return "SWITCH", opp_key, opp_ev["entry_level"], lots_used

        if not is_reentry and new_bar:
            cl = LAST_CLOSED_CL[leg_key]
            if cl > 0:
                new_entry = entry
                if is_first:
                    if cl <= grid["m24"] and entry > grid["m6"]:
                        new_entry = grid["m6"]
                    elif cl <= grid["m12"] and entry > grid["hi"]:
                        new_entry = grid["hi"]
                else:
                    if allow_m6 and cl <= grid["m24"] and entry > grid["m6"]:
                        new_entry = grid["m6"]

                if new_entry < entry:
                    safe_cancel(oid)
                    entry = new_entry
                    planned_entry = entry
                    with STATE_LOCK:
                        BOT_STATE["planned_entry"] = planned_entry
                        BOT_STATE["entry_price"] = entry
                        BOT_STATE["sl_price"] = round(entry - float(BOT_STATE["sl_pts"]), 2)
                        BOT_STATE["tgt_price"] = round(entry + float(BOT_STATE["tgt_pts"]), 2)
                    log(f"📉 [{leg_key}] ENTRY ADJUSTED DOWN to {entry} on close {cl}", alert=True)
                    oid = safe_place(inst, "BUY", "SL", qty_override=lots_used * LOT_SIZE, price=tick_round(entry + 1.0), trigger=tick_round(entry))
                    BOT_STATE["active_order_id"] = oid

    safe_cancel(oid)
    _clear_active_trade()
    return "CANCEL", planned_entry, entry, lots_used


def _accumulate_pnl(pts, lots_used, entry_p, exit_p):
    qty = lots_used * LOT_SIZE
    rs = round(pts * qty, 2)
    chg = calc_est_charges(entry_p, exit_p, qty)
    with STATE_LOCK:
        BOT_STATE["day_pnl_pts"] = round(BOT_STATE["day_pnl_pts"] + pts, 2)
        BOT_STATE["day_pnl_rs"] = round(BOT_STATE["day_pnl_rs"] + rs, 2)
        BOT_STATE["est_charges_rs"] = round(BOT_STATE["est_charges_rs"] + chg, 2)
        BOT_STATE["real_net_pnl_rs"] = round(BOT_STATE["day_pnl_rs"] - BOT_STATE["est_charges_rs"], 2)


def execute_triggered_trade(leg_key, zone_name, inst, planned_entry, entry_price, tracker, trade_no, legs, today, lots_used=None):
    lots_used = int(lots_used if lots_used is not None else BOT_STATE["lots"])
    sl_pts = float(BOT_STATE["sl_pts"])
    tgt_pts = float(BOT_STATE["tgt_pts"])
    sl = round(entry_price - sl_pts, 2)
    tgt = round(entry_price + tgt_pts, 2)
    trailed_be = False
    entry_dt = now_ist()
    entry_time = entry_dt.strftime("%H:%M:%S")
    h_val = tracker["H"]
    qty = lots_used * LOT_SIZE

    with STATE_LOCK:
        BOT_STATE["active_trade"] = True
        BOT_STATE["order_filled"] = True
        BOT_STATE["active_lots_used"] = lots_used
        BOT_STATE["active_leg"] = leg_key
        BOT_STATE["active_zone"] = zone_name
        BOT_STATE["active_symbol"] = inst["symbol"]
        BOT_STATE["planned_entry"] = planned_entry
        BOT_STATE["entry_price"] = entry_price
        BOT_STATE["sl_price"] = sl
        BOT_STATE["tgt_price"] = tgt
        BOT_STATE["active_ltp"] = entry_price
        BOT_STATE["active_pts"] = 0.0
        BOT_STATE["trailed_be"] = False
        BOT_STATE["force_square_off"] = False
        BOT_STATE["status"] = f"Active {leg_key} @ {entry_price:.2f}"

    sl_oid = None
    if not BOT_STATE["paper_mode"]:
        sl_oid = safe_place(inst, "SELL", "SL", qty_override=qty, price=tick_round(sl - 1.0), trigger=tick_round(sl))
        BOT_STATE["active_sl_order_id"] = sl_oid
        if sl_oid is None:
            log(f"CRITICAL: SL order FAILED for {inst['symbol']} — checking net qty & exiting!", alert=True)
            safe_exit_market(inst, None, qty)
            _clear_active_trade()
            return 0.0, "SL", entry_price, lots_used

    add_chart_marker(leg_key, entry_dt, "belowBar", "#bdf56e", "arrowUp", f"BUY @ {entry_price}")
    log(f"🟢 [{leg_key}] ENTRY FILLED [{zone_name}]: {inst['symbol']} @ {entry_price} ({lots_used}L) | TGT (+{tgt_pts}): {tgt} | SL (-{sl_pts}): {sl}", alert=True)
    send_chart_snapshot(inst["symbol"], candles(inst, dt.datetime.combine(today, dt.time(9, 15)), now_ist()), h_val, entry_price, sl, tgt,
                        caption=f"🟢 [{leg_key}] BUY FILLED [{zone_name}]: {inst['symbol']}\n🔵 Entry: {entry_price} | 🟢 TGT (+{tgt_pts}): {tgt} | 🔴 SL (-{sl_pts}): {sl}")

    last_bar_min = None
    while now_ist().time() < HARD_EXIT_TIME:
        if BOT_STATE["force_square_off"]:
            safe_exit_market(inst, sl_oid, qty)
            exit_p = BOT_STATE["active_ltp"] or entry_price
            pts = round(exit_p - entry_price, 2)
            add_chart_marker(leg_key, now_ist(), "aboveBar", "#f59e0b", "arrowDown", f"SQ-OFF @ {exit_p}")
            log(f"🛑 [{leg_key}] MANUAL SQUARE OFF: {inst['symbol']} @ {exit_p} ({pts:+.2f} pts)", alert=True)
            record_csv(trade_no, inst["symbol"], leg_key, entry_time, planned_entry, entry_price, now_ist().strftime("%H:%M:%S"), exit_p, "MANUAL EXIT", pts, lots_used)
            _clear_active_trade()
            return pts, "MANUAL", exit_p, lots_used

        time.sleep(3.5)
        cur_min = now_ist().replace(second=0, microsecond=0)
        if cur_min != last_bar_min and now_ist().second >= 4:
            last_bar_min = cur_min
            update_dashboard_candles(legs, today)
            refresh_portfolio()

        refresh_market_telemetry()
        cur_ltp = BOT_STATE["ce_ltp"] if leg_key == "CE" else BOT_STATE["pe_ltp"]
        if cur_ltp <= 0:
            continue
        with STATE_LOCK:
            BOT_STATE["active_ltp"] = cur_ltp
            BOT_STATE["active_pts"] = round(cur_ltp - entry_price, 2)
        record_thinking("lock", format_active_status_line(), f"fill|{leg_key}|{round(cur_ltp, 1)}")

        if BOT_STATE["filters"].get("trail_be") and not trailed_be and cur_ltp >= entry_price + TRAIL_TRIGGER_PTS:
            sl = round(entry_price + TRAIL_LOCK_PTS, 2)
            BOT_STATE["sl_price"] = sl
            BOT_STATE["trailed_be"] = True
            trailed_be = True
            log(f"🛡️ [{leg_key}] SL trailed to Entry+{TRAIL_LOCK_PTS} ({sl})", alert=True)

        if cur_ltp <= sl:
            if not BOT_STATE["paper_mode"]:
                sl_filled, _, _ = get_order_fill_status(sl_oid)
                if not sl_filled:
                    safe_exit_market(inst, sl_oid, qty)
            pts = round(sl - entry_price, 2)
            lbl = "TRAIL SL HIT" if trailed_be else "SL HIT"
            add_chart_marker(leg_key, now_ist(), "aboveBar", "#f87171", "arrowDown", f"SL @ {sl}")
            log(f"🔴 [{leg_key}] {lbl} [{zone_name}]: {inst['symbol']} @ {sl} ({pts:+.2f} pts)", alert=True)
            send_chart_snapshot(inst["symbol"], candles(inst, dt.datetime.combine(today, dt.time(9, 15)), now_ist()), h_val, entry_price, sl, tgt,
                                caption=f"🔴 [{leg_key}] {lbl} [{zone_name}]: {inst['symbol']} ({pts:+.2f} pts)")
            record_csv(trade_no, inst["symbol"], leg_key, entry_time, planned_entry, entry_price, now_ist().strftime("%H:%M:%S"), sl, lbl, pts, lots_used)
            _clear_active_trade()
            return pts, "SL", sl, lots_used

        if cur_ltp >= tgt:
            safe_cancel(sl_oid)
            if not BOT_STATE["paper_mode"]:
                live_qty = get_live_net_qty(inst["symbol"])
                if live_qty > 0:
                    safe_place(inst, "SELL", "LIMIT", qty_override=live_qty, price=tick_round(tgt))
            add_chart_marker(leg_key, now_ist(), "aboveBar", "#34d399", "arrowDown", f"TGT @ {tgt}")
            log(f"✅ [{leg_key}] TARGET HIT [{zone_name}]: {inst['symbol']} @ {tgt} (+{tgt_pts} pts)", alert=True)
            send_chart_snapshot(inst["symbol"], candles(inst, dt.datetime.combine(today, dt.time(9, 15)), now_ist()), h_val, entry_price, sl, tgt,
                                caption=f"✅ [{leg_key}] TARGET HIT [{zone_name}]: {inst['symbol']} (+{tgt_pts} pts)")
            record_csv(trade_no, inst["symbol"], leg_key, entry_time, planned_entry, entry_price, now_ist().strftime("%H:%M:%S"), tgt, "TARGET HIT", tgt_pts, lots_used)
            _clear_active_trade()
            return tgt_pts, "TGT", tgt, lots_used

    exit_p = BOT_STATE["active_ltp"] or entry_price
    pts = round(exit_p - entry_price, 2)
    safe_exit_market(inst, sl_oid, qty)
    add_chart_marker(leg_key, now_ist(), "aboveBar", "#fbbf24", "arrowDown", f"TIME @ {exit_p}")
    log(f"⏰ [{leg_key}] 3:18 PM TIME EXIT: {inst['symbol']} @ {exit_p} ({pts:+.2f} pts)", alert=True)
    record_csv(trade_no, inst["symbol"], leg_key, entry_time, planned_entry, entry_price, now_ist().strftime("%H:%M:%S"), exit_p, "TIME EXIT", pts, lots_used)
    _clear_active_trade()
    return pts, "TIME", exit_p, lots_used


# ==============================================================================
# 8. TELEGRAM REMOTE COMMANDS
# ==============================================================================
def start_telegram_commands():
    token = cfg.get("tg_token", "")
    chat_id = str(cfg.get("tg_chat_id", "")).strip()
    if not token or not chat_id:
        return
    offset = 0
    while True:
        try:
            r = requests.get(f"https://api.telegram.org/bot{token}/getUpdates", params={"offset": offset, "timeout": 25}, timeout=35)
            if r.status_code != 200:
                time.sleep(5)
                continue
            for u in r.json().get("result", []):
                offset = u["update_id"] + 1
                msg = u.get("message") or {}
                if str(msg.get("chat", {}).get("id", "")) != chat_id:
                    continue
                txt = (msg.get("text") or "").strip().split()
                if not txt:
                    continue
                cmd = txt[0].lower().split("@")[0]
                if cmd == "/status":
                    line = format_active_status_line() if BOT_STATE["active_trade"] else BOT_STATE["thinking_line"]
                    send_tg(
                        f"📡 {VERSION} | {BOT_STATE['status']}\n"
                        f"API: {BOT_STATE['api_state']} | Mode: {'PAPER' if BOT_STATE['paper_mode'] else 'LIVE'} | Paused: {BOT_STATE['paused']}\n"
                        f"Lots: {BOT_STATE['lots']} | Trades: {BOT_STATE['trades_count']}\n"
                        f"{line}"
                    )
                elif cmd == "/pnl":
                    send_tg(f"💰 Day PnL: {BOT_STATE['day_pnl_pts']:+.2f} pts (₹{BOT_STATE['day_pnl_rs']:+,.2f})\nEst Charges: ₹{BOT_STATE['est_charges_rs']:,.2f}\nReal Net: ₹{BOT_STATE['real_net_pnl_rs']:+,.2f}")
                elif cmd == "/pause":
                    BOT_STATE["paused"] = True
                    send_tg("⏸ Bot PAUSED via Telegram.")
                elif cmd == "/resume":
                    BOT_STATE["paused"] = False
                    send_tg("▶️ Bot RESUMED via Telegram.")
                elif cmd == "/exit":
                    BOT_STATE["force_square_off"] = True
                    send_tg("🛑 Emergency Square-Off requested.")
                elif cmd == "/lots" and len(txt) > 1:
                    try:
                        n = max(1, min(MAX_LOTS, int(txt[1])))
                        if not BOT_STATE["paper_mode"] and n > BOT_STATE["max_affordable_lots"]:
                            send_tg(f"⚠️ Blocked: Margin allows max {BOT_STATE['max_affordable_lots']} lot(s).")
                        else:
                            BOT_STATE["lots"] = n
                            send_tg(f"✅ Lots updated to {n} (next trade).")
                    except Exception:
                        send_tg("Usage: /lots <number>")
                elif cmd == "/ip":
                    send_tg(f"🌐 Static IP: {BOT_STATE['static_ip']} [{BOT_STATE['static_ip_status']}]")
        except Exception:
            time.sleep(5)


# ==============================================================================
# 9. FLASK WEB SERVER, LOGO, MFA & OBSIDIAN + LIME-MINT UI (v7.2)
# ==============================================================================
app = Flask(__name__)
app.secret_key = cfg["flask_secret"]

ARS_SVG_LOGO = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">
  <defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">
    <stop offset="0%" stop-color="#a855f7"/><stop offset="100%" stop-color="#22d3ee"/>
  </linearGradient></defs>
  <rect width="64" height="64" rx="16" fill="#101712" stroke="#26382b" stroke-width="2"/>
  <path d="M14 46L26 18h4l12 28h-6l-2.5-6h-11L20 46h-6zm10.5-11h7L28 26.5 24.5 35z" fill="url(#g)"/>
  <circle cx="48" cy="20" r="4" fill="#bdf56e"/>
</svg>"""


@app.route("/logo-asset")
def logo_asset():
    for name in ("logo.png", "logo.jpg", "logo.jpeg", "logo.svg"):
        p = os.path.join(BASE_DIR, name)
        if os.path.exists(p):
            return send_file(p)
    return ARS_SVG_LOGO, 200, {"Content-Type": "image/svg+xml"}


def _cleanup_security_stores():
    now_ts = time.time()
    for k in [k for k, v in MFA_STORE.items() if v.get("exp", 0) < now_ts]:
        MFA_STORE.pop(k, None)
    for k in [k for k, v in LOGIN_ATTEMPTS.items() if v.get("locked_until", 0) < now_ts and v.get("count", 0) == 0]:
        LOGIN_ATTEMPTS.pop(k, None)


def _client_ip():
    raw_ip = (
        request.headers.get("CF-Connecting-IP")
        or request.headers.get("X-Forwarded-For", "")
        or request.remote_addr
        or "unknown"
    ).split(",")[0].strip()
    try:
        ip_obj = ipaddress.ip_address(raw_ip)
        if ip_obj.is_private or ip_obj.is_loopback:
            pub_ip = BOT_STATE.get("static_ip", "")
            if pub_ip and pub_ip not in ("checking...", "UNKNOWN"):
                return pub_ip
    except ValueError:
        pass
    return raw_ip


def _is_locked(ip):
    info = LOGIN_ATTEMPTS.get(ip)
    return bool(info and info.get("locked_until", 0) > time.time())


def _record_fail(ip):
    info = LOGIN_ATTEMPTS.setdefault(ip, {"count": 0, "locked_until": 0})
    info["count"] += 1
    if info["count"] >= 5:
        info["locked_until"] = time.time() + 600
        info["count"] = 0
        _async_post(send_tg, f"🚨 Brute-Force Lock: IP {ip} blocked for 10 mins.")
    else:
        _async_post(send_tg, f"⚠️ Failed Web Login ({info['count']}/5) from IP: {ip}")


def requires_auth(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get("authed"):
            if request.path.startswith("/api/"):
                return jsonify({"error": "Unauthorized"}), 401
            return redirect(url_for("login_page"))
        return f(*args, **kwargs)
    return decorated


LOGIN_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="icon" href="/logo-asset"><title>ARS Terminal v7.2 — MFA Login</title><script src="https://cdn.tailwindcss.com"></script>
<style>body{background:#0b0f0c;color:#e2f0e6;font-family:Inter,system-ui,sans-serif}.obs-card{background:#101712;border:1px solid #1e2a22;border-radius:16px}.lime-btn{background:#bdf56e;color:#0b120c;font-weight:800}</style></head>
<body class="min-h-screen flex items-center justify-center p-4"><div class="obs-card w-full max-w-sm p-6">
<div class="mb-4 px-3 py-2 rounded-xl border text-center {% if mkt_color == 'emerald' %}bg-emerald-950/40 border-emerald-700/60 text-emerald-300{% else %}bg-amber-950/35 border-amber-700/50 text-amber-300{% endif %}">
  <div class="text-[11px] font-extrabold tracking-wide">● {{ mkt_label }}</div>
  <div class="text-[10px] opacity-85 mt-0.5">{{ mkt_sub }} • {{ mkt_ist }}</div>
</div>
<div class="text-center mb-5"><img src="/logo-asset" class="w-12 h-12 mx-auto rounded-xl border border-[#26382b] mb-2"><div class="inline-flex px-2.5 py-1 rounded-full bg-[#18241b] border border-[#26382b] text-[11px] font-bold text-[#bdf56e] mb-2">A-R-S ALGO • v7.2</div>
<h1 class="text-xl font-extrabold text-white">Terminal Sign In</h1><p class="text-xs text-[#8fa395] mt-1">6-digit Telegram OTP MFA enabled</p></div>
{% if err %}<div class="mb-3 px-3 py-2 rounded-lg bg-rose-950/50 border border-rose-800/70 text-rose-300 text-xs">{{ err }}</div>{% endif %}
{% if step == 'otp' %}
<form method="post" action="/login/verify" class="space-y-3"><input name="otp" maxlength="6" autofocus required placeholder="6-digit OTP" class="w-full px-3 py-2.5 rounded-xl bg-[#0b0f0c] border border-[#25352a] text-white text-center tracking-[0.4em] font-bold text-lg"><button class="w-full py-2.5 rounded-xl lime-btn text-sm">Verify & Enter</button></form>
{% else %}
<form method="post" action="/login" class="space-y-3"><input name="username" required placeholder="Username" class="w-full px-3 py-2.5 rounded-xl bg-[#0b0f0c] border border-[#25352a] text-white text-sm"><input name="password" type="password" required placeholder="Password" class="w-full px-3 py-2.5 rounded-xl bg-[#0b0f0c] border border-[#25352a] text-white text-sm"><button class="w-full py-2.5 rounded-xl lime-btn text-sm">Send Telegram OTP</button></form>
{% endif %}</div></body></html>"""


@app.route("/login", methods=["GET", "POST"])
def login_page():
    _cleanup_security_stores()
    ip = _client_ip()
    lbl, col, sub = get_public_market_status()
    ist_str = now_ist().strftime("%I:%M:%S %p IST")
    if request.method == "GET":
        return render_template_string(LOGIN_HTML, step="creds", err=None, mkt_label=lbl, mkt_color=col, mkt_sub=sub, mkt_ist=ist_str)
    if _is_locked(ip):
        return render_template_string(LOGIN_HTML, step="creds", err="Too many failed attempts. Try after 10 mins.", mkt_label=lbl, mkt_color=col, mkt_sub=sub, mkt_ist=ist_str)
    u, p = request.form.get("username", ""), request.form.get("password", "")
    if u == cfg["web_user"] and p == cfg["web_pass"]:
        otp = f"{secrets.randbelow(900000) + 100000}"
        sid = secrets.token_urlsafe(16)
        session["mfa_sid"] = sid
        MFA_STORE[sid] = {"otp": otp, "exp": time.time() + 300, "user": u, "ip": ip}
        _async_post(send_tg, f"🔐 ARS {VERSION} Login OTP: {otp}\nIP: {ip} (valid 5 mins)")
        return render_template_string(LOGIN_HTML, step="otp", err=None, mkt_label=lbl, mkt_color=col, mkt_sub=sub, mkt_ist=ist_str)
    _record_fail(ip)
    return render_template_string(LOGIN_HTML, step="creds", err="Invalid username or password.", mkt_label=lbl, mkt_color=col, mkt_sub=sub, mkt_ist=ist_str)


@app.route("/login/verify", methods=["POST"])
def login_verify():
    ip = _client_ip()
    lbl, col, sub = get_public_market_status()
    ist_str = now_ist().strftime("%I:%M:%S %p IST")
    if _is_locked(ip):
        return render_template_string(LOGIN_HTML, step="creds", err="Too many failed attempts. Try after 10 mins.", mkt_label=lbl, mkt_color=col, mkt_sub=sub, mkt_ist=ist_str)
    rec = MFA_STORE.get(session.get("mfa_sid"))
    if rec and time.time() <= rec["exp"] and request.form.get("otp", "").strip() == rec["otp"]:
        MFA_STORE.pop(session.get("mfa_sid"), None)
        LOGIN_ATTEMPTS.pop(ip, None)
        session["authed"] = True
        session["user"] = rec["user"]
        _async_post(send_tg, f"✅ Web Login Success: {rec['user']} | IP: {ip}")
        return redirect(url_for("index"))
    _record_fail(ip)
    return render_template_string(LOGIN_HTML, step="otp", err="Invalid or expired OTP.", mkt_label=lbl, mkt_color=col, mkt_sub=sub, mkt_ist=ist_str)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login_page"))


HTML_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="icon" href="/logo-asset">
<link rel="apple-touch-icon" href="/logo-asset">
<title>A-R-S Nifty 50 Algo Terminal v7.2</title>
<script src="https://cdn.tailwindcss.com"></script>
<script src="https://unpkg.com/lightweight-charts@4.1.1/dist/lightweight-charts.standalone.production.js"></script>
<style>
  body{background:#0b0f0c;color:#e2f0e6;font-family:Inter,system-ui,sans-serif}
  .mono{font-family:ui-monospace,SFMono-Regular,Menlo,monospace}
  .obs-card{background:#101712;border:1px solid #1e2a22;border-radius:16px}
  .obs-tile{background:#121b15;border:1px solid #223127;border-radius:14px;transition:all .15s}
  .obs-tile.active-lime{background:#bdf56e;color:#0b120c;border-color:#bdf56e}
  .lime-btn{background:#bdf56e;color:#0b120c;font-weight:800}
  @keyframes kf-wait{0%,100%{transform:rotate(-5deg)}50%{transform:rotate(5deg)}}
  @keyframes kf-scan{0%,100%{transform:translateX(-2px)}50%{transform:translateX(2px)}}
  @keyframes kf-dive{0%,100%{transform:translateY(0) scale(1)}50%{transform:translateY(2px) scale(1.1)}}
  @keyframes kf-lock{0%,100%{opacity:1;transform:scale(1)}50%{opacity:.72;transform:scale(1.06)}}
  .kf-svg{width:24px;height:24px;will-change:transform,opacity}
  .kf-wait{animation:kf-wait 3.2s ease-in-out infinite;color:#f59e0b}
  .kf-scan{animation:kf-scan 2.1s ease-in-out infinite;color:#bdf56e}
  .kf-dive{animation:kf-dive .75s ease-in-out infinite;color:#34d399}
  .kf-lock{animation:kf-lock 1.3s ease-in-out infinite;color:#2dd4bf}
  .kf-idle{opacity:.55;color:#94a3b8}
</style>
</head>
<body class="pb-16 lg:pb-6">
<header class="px-3 sm:px-6 pt-3 flex flex-wrap items-center justify-between gap-2">
  <div class="flex items-center gap-2.5">
    <img src="/logo-asset" alt="ARS" class="w-9 h-9 rounded-xl border border-[#26382b] object-cover">
    <div>
      <div class="flex items-center gap-2">
        <span class="font-extrabold text-sm sm:text-base text-white">NIFTY 50 ALGO TERMINAL</span>
        <span class="px-1.5 py-0.5 rounded text-[10px] font-bold bg-[#1d2c21] text-[#bdf56e] border border-[#2e4635]">v7.2</span>
        <span id="hdr-mode" class="px-2 py-0.5 rounded text-[10px] font-bold bg-amber-500/20 text-amber-300">PAPER MODE</span>
        <span id="hdr-api" class="px-2 py-0.5 rounded text-[10px] font-bold bg-amber-500/15 text-amber-300 border border-amber-700/40">API: ● STANDBY</span>
      </div>
      <div class="text-[11px] text-[#8fa395]">24/7 Auto-Token • Strict Strategy • TGT +16 / SL -15</div>
    </div>
  </div>
  <div class="flex flex-wrap items-center gap-2 mono text-[11px]">
    <div class="px-2.5 py-1 rounded-lg bg-[#141e17] border border-[#25352a] flex items-center gap-1.5">
      <span>NIFTY <b id="hdr-nifty" class="text-white">-</b> <span id="hdr-nifty-chg" class="text-[10px] text-slate-400">0.0%</span></span>
    </div>
    <span id="ip-badge" class="px-2 py-1 rounded-lg bg-[#141e17] border border-[#25352a] text-slate-300">IP: checking</span>
    <!-- India VIX & Nifty Intraday Range next to IP -->
    <div class="px-2.5 py-1 rounded-lg bg-[#141e17] border border-[#25352a] flex items-center gap-2">
      <span>VIX <b id="hdr-vix" class="text-amber-300">-</b> <span id="hdr-vix-chg" class="text-[10px] text-slate-400">0.0%</span></span>
      <span class="text-[#2b3f31]">|</span>
      <span>RNG <b id="hdr-nifty-rng" class="text-slate-200">-</b></span>
    </div>
    <span id="ist-clock" class="px-2 py-1 rounded-lg bg-[#141e17] border border-[#25352a] text-[#bdf56e]">LIVE IST --:--:--</span>
    <button onclick="runSelfTest()" id="btn-selftest" class="px-2 py-1 rounded-lg bg-[#141e17] border border-[#25352a] hover:border-[#bdf56e] text-slate-200 font-bold" title="Run API & Telegram Self-Test">🩺 Self-Test</button>
    <button onclick="toggleAudio()" id="btn-audio" class="px-2 py-1 rounded-lg bg-[#141e17] border border-[#25352a] text-slate-200 hover:border-[#bdf56e]" title="Toggle Audio Chime">🔔</button>
    <button onclick="togglePortfolioDrawer(true)" class="px-2.5 py-1 rounded-lg bg-[#18241b] border border-[#2c4232] hover:border-[#bdf56e] text-[#bdf56e] font-bold">💼 Portfolio</button>
    <a href="/logout" class="px-2.5 py-1 rounded-lg bg-rose-950/40 border border-rose-800/60 text-rose-300 font-bold">Logout</a>
  </div>
</header>

<div id="alert-banner" class="mx-3 sm:mx-6 mt-3 px-4 py-2 rounded-xl border text-xs font-medium flex items-center justify-between gap-2 bg-[#131d16] border-[#25392b] text-slate-200">
  <span id="banner-msg">Connecting...</span>
  <span id="expiry-badge" class="mono text-[11px] px-2 py-0.5 rounded bg-black/30 text-slate-300 shrink-0">EXP: -</span>
</div>

<section class="px-3 sm:px-6 mt-3 grid grid-cols-2 sm:grid-cols-3 xl:grid-cols-6 gap-2">
  <button onclick="setDirection('AUTO')" id="tile-AUTO" class="obs-tile active-lime p-2.5 text-left flex items-center gap-2"><span class="text-base">⚡</span><div><div class="text-xs font-extrabold">AUTO</div><div class="text-[10px] opacity-80">CE then PE</div></div></button>
  <button onclick="setDirection('CE')" id="tile-CE" class="obs-tile p-2.5 text-left flex items-center gap-2"><span class="text-base">📈</span><div><div class="text-xs font-bold">CALL (CE)</div><div class="text-[10px] text-slate-400">CE Only</div></div></button>
  <button onclick="setDirection('PE')" id="tile-PE" class="obs-tile p-2.5 text-left flex items-center gap-2"><span class="text-base">📉</span><div><div class="text-xs font-bold">PUT (PE)</div><div class="text-[10px] text-slate-400">PE Only</div></div></button>
  <button onclick="toggleMode()" class="obs-tile p-2.5 text-left flex items-center gap-2"><span class="text-base">🛡️</span><div><div id="tile-mode-lbl" class="text-xs font-bold">Paper Mode</div><div class="text-[10px] text-slate-400">Tap to switch</div></div></button>
  <button onclick="sendControl({action:'toggle_pause'})" class="obs-tile p-2.5 text-left flex items-center gap-2"><span id="pause-icon" class="text-base">⏸</span><div><div id="pause-lbl" class="text-xs font-bold">Pause</div><div class="text-[10px] text-slate-400">Toggle</div></div></button>
  <button onclick="if(confirm('Square off open position?')) sendControl({action:'square_off'})" class="obs-tile p-2.5 text-left flex items-center gap-2 border-rose-900/60 bg-rose-950/20"><span class="text-base">🛑</span><div><div class="text-xs font-bold text-rose-300">Square Off</div><div class="text-[10px] text-rose-400/80">Emergency Exit</div></div></button>
</section>

<section class="px-3 sm:px-6 mt-3 grid grid-cols-1 md:grid-cols-2 xl:grid-cols-4 gap-3">
  <div class="obs-card p-4 flex flex-col justify-between">
    <div class="flex justify-between items-center"><span class="text-[11px] font-semibold uppercase tracking-wider text-[#8fa395]">Net Day PnL</span><span id="trades-badge" class="text-[11px] mono text-slate-400">Trades: 0</span></div>
    <div class="my-2"><div id="pnl-pts" class="text-2xl font-extrabold mono text-emerald-400">+0.00 pts</div><div id="pnl-rs" class="text-sm mono text-slate-300 mt-0.5">(₹0.00)</div><div id="pnl-net-sub" class="text-[11px] mono text-[#8fa395] mt-1">Net (after charges): ₹0.00</div></div>
    <div class="w-full h-2 bg-[#1c261f] rounded-full overflow-hidden"><div id="pnl-bar" class="h-full bg-[#bdf56e]" style="width:50%"></div></div>
  </div>

  <div class="obs-card p-4 flex flex-col justify-between">
    <div class="flex justify-between items-center"><span class="text-[11px] font-semibold uppercase tracking-wider text-[#8fa395]">Active Trade</span><span id="active-state-badge" class="text-[10px] px-2 py-0.5 rounded bg-[#18221b] text-slate-400 font-bold">IDLE</span></div>
    <div class="my-2">
      <div id="active-title" class="text-lg font-extrabold mono text-white">IDLE</div>
      <div id="active-sub" class="text-xs text-[#8fa395] mt-0.5">Waiting for signal</div>
      <div id="active-lots-line" class="text-[11px] mono text-[#bdf56e] mt-1 hidden">Lots Used: 1</div>
      <div id="rr-box" class="mt-2 pt-2 border-t border-[#1e2a22]/70">
        <div class="flex items-center justify-between mb-1">
          <span class="text-[9px] uppercase tracking-wider text-[#8fa395]">Risk–Reward</span>
          <span id="trail-badge" class="hidden text-[9px] px-1.5 py-0.5 rounded bg-emerald-500/20 text-[#bdf56e] font-bold border border-[#bdf56e]/40">TRAILED BE</span>
        </div>
        <div class="w-full h-1.5 bg-[#1c261f] rounded-full overflow-hidden">
          <div id="rr-bar" class="h-full bg-[#bdf56e] transition-all duration-300" style="width:0%"></div>
        </div>
        <div class="flex justify-between text-[9px] mono mt-1 text-slate-400">
          <span id="rr-sl" class="text-rose-400">SL: -</span>
          <span id="rr-ent" class="text-slate-200">ENT: -</span>
          <span id="rr-tgt" class="text-emerald-400">TGT: -</span>
        </div>
      </div>
    </div>
    <div class="grid grid-cols-2 gap-2 pt-2 border-t border-[#1e2a22]">
      <button onclick="sendControl({action:'quick_buy',leg:'CE'})" class="py-1.5 rounded-lg bg-emerald-500/15 border border-emerald-500/30 text-emerald-300 text-xs font-bold">⚡ Quick CE</button>
      <button onclick="sendControl({action:'quick_buy',leg:'PE'})" class="py-1.5 rounded-lg bg-rose-500/15 border border-rose-500/30 text-rose-300 text-xs font-bold">⚡ Quick PE</button>
    </div>
  </div>

  <div class="obs-card p-4 flex flex-col justify-between">
    <div class="flex justify-between items-center gap-1"><span class="text-[11px] font-semibold uppercase tracking-wider text-[#8fa395]">Next Entry Zone</span><span id="strategy-mode-badge" class="text-[10px] mono px-1.5 py-0.5 rounded bg-[#1d2c21] text-[#bdf56e] font-bold">1ST TRADE MODE</span></div>
    <div class="grid grid-cols-3 gap-1 mt-2 text-center mono text-[9px]">
      <div id="band-low" class="py-0.5 rounded bg-[#141e17] text-slate-400 border border-[#223127]">&lt;= H-24</div>
      <div id="band-mid" class="py-0.5 rounded bg-[#141e17] text-slate-400 border border-[#223127]">H-24..H-12</div>
      <div id="band-high" class="py-0.5 rounded bg-[#141e17] text-slate-400 border border-[#223127]">&gt;= H-12</div>
    </div>
    <div class="grid grid-cols-2 gap-1.5 my-2 text-[10px] mono">
      <div class="p-1.5 rounded-lg bg-[#141e17] border border-[#223127]"><div class="flex justify-between"><span class="text-emerald-400 font-bold">CE</span><span id="ce-closer-tag" class="hidden text-[#bdf56e] font-bold">⚡ CLOSER</span></div><div id="ce-trig-txt" class="text-slate-200 font-semibold mt-0.5">Waiting...</div><div id="ce-trig-sub" class="text-[9px] text-[#8fa395]">-</div></div>
      <div class="p-1.5 rounded-lg bg-[#141e17] border border-[#223127]"><div class="flex justify-between"><span class="text-rose-400 font-bold">PE</span><span id="pe-closer-tag" class="hidden text-[#bdf56e] font-bold">⚡ CLOSER</span></div><div id="pe-trig-txt" class="text-slate-200 font-semibold mt-0.5">Waiting...</div><div id="pe-trig-sub" class="text-[9px] text-[#8fa395]">-</div></div>
    </div>
    <div class="flex items-center justify-between mb-1"><span class="text-[9px] text-[#8fa395]">Levels (H+6..H-24)</span><div class="flex gap-1 text-[9px] mono"><button onclick="setGridLeg('CE')" id="gtog-CE" class="px-1.5 py-0.5 rounded bg-[#bdf56e] text-[#0b120c] font-bold">CE</button><button onclick="setGridLeg('PE')" id="gtog-PE" class="px-1.5 py-0.5 rounded bg-[#18221b] text-slate-300">PE</button></div></div>
    <div class="grid grid-cols-5 gap-1 text-center mono text-[9px]">
      <div id="gb-p6" class="bg-[#18221b] p-1 rounded border border-[#233227]"><div class="text-[#8fa395]">H+6</div><div id="g-p6" class="font-bold">-</div></div>
      <div id="gb-hi" class="bg-[#18221b] p-1 rounded border border-[#233227]"><div class="text-[#8fa395]">H</div><div id="g-hi" class="font-bold">-</div></div>
      <div id="gb-m6" class="bg-[#18221b] p-1 rounded border border-[#233227]"><div class="text-[#8fa395]">H-6</div><div id="g-m6" class="font-bold">-</div></div>
      <div id="gb-m12" class="bg-[#18221b] p-1 rounded border border-[#233227]"><div class="text-[#8fa395]">H-12</div><div id="g-m12" class="font-bold">-</div></div>
      <div id="gb-m24" class="bg-[#18221b] p-1 rounded border border-[#233227]"><div class="text-[#8fa395]">H-24</div><div id="g-m24" class="font-bold">-</div></div>
    </div>
  </div>

  <div class="obs-card p-4 flex flex-col justify-between">
    <div class="flex justify-between items-center"><span class="text-[11px] font-semibold uppercase tracking-wider text-[#8fa395]">Lot & Risk Control</span><span id="max-lot-lbl" class="text-[10px] mono text-[#bdf56e]">Max: 1 Lot</span></div>
    <div class="my-1"><div class="text-[10px] text-[#8fa395]">Available Margin</div><div id="cash-val" class="text-lg font-extrabold mono text-white">— (Not Connected)</div><div id="cash-synced" class="text-[9px] mono text-[#8fa395]">Synced: -</div></div>
    <div class="flex items-center justify-between gap-1 bg-[#0e1310] p-1.5 rounded-xl border border-[#212e25]">
      <span id="lot-qty-lbl" class="text-[11px] mono font-bold text-slate-200 pl-1">1L (65)</span>
      <div class="flex items-center gap-1"><input id="lots-input" type="number" min="1" max="50" value="1" class="w-12 h-7 text-center mono text-xs font-bold bg-[#0b0f0c] border border-[#26352b] rounded-lg text-white"><button id="lots-set-btn" onclick="applyLots()" class="lime-btn px-2.5 h-7 rounded-lg text-xs">Set</button></div>
    </div>
    <div id="lot-guard-note" class="text-[10px] text-[#8fa395] mt-1">Applies from next trade.</div>
    <div class="mt-2 flex items-center justify-between gap-1.5 text-[11px]">
      <div class="flex items-center gap-1"><span class="text-emerald-400 font-semibold">TGT</span><input id="tgt-input" type="number" step="0.5" value="16" class="w-12 h-7 text-center mono bg-[#0e1310] border border-[#233227] rounded-lg text-white"></div>
      <div class="flex items-center gap-1"><span class="text-rose-400 font-semibold">SL</span><input id="sl-input" type="number" step="0.5" value="15" class="w-12 h-7 text-center mono bg-[#0e1310] border border-[#233227] rounded-lg text-white"></div>
      <button onclick="applyRisk()" class="px-2.5 h-7 rounded-lg bg-[#1f2d23] text-[#bdf56e] font-bold text-xs">Apply</button>
    </div>
  </div>
</section>

<section class="px-3 sm:px-6 mt-2.5">
  <div class="obs-card p-2.5 flex flex-wrap items-center justify-between gap-2">
    <div class="text-[11px] font-bold text-slate-200">🎛️ Optional Add-Ons</div>
    <div class="flex flex-wrap gap-1.5">
      <button onclick="toggleFilter('trail_be')" id="flt-trail_be" class="px-2.5 py-1 rounded-lg text-[11px] font-semibold border border-[#243328] bg-[#151e18] text-slate-300">🛡️ Trail BE (+10): OFF</button>
      <button onclick="toggleFilter('vwap_filter')" id="flt-vwap_filter" class="px-2.5 py-1 rounded-lg text-[11px] font-semibold border border-[#243328] bg-[#151e18] text-slate-300">📊 Spot Filter: OFF</button>
      <button onclick="toggleFilter('sl_cooldown')" id="flt-sl_cooldown" class="px-2.5 py-1 rounded-lg text-[11px] font-semibold border border-[#243328] bg-[#151e18] text-slate-300">⏸️ 2-SL Cooldown: OFF</button>
      <button onclick="toggleFilter('expiry_cutoff')" id="flt-expiry_cutoff" class="px-2.5 py-1 rounded-lg text-[11px] font-semibold border border-[#243328] bg-[#151e18] text-slate-300">⏰ Expiry 2PM Cutoff: OFF</button>
    </div>
  </div>
</section>

<section class="px-3 sm:px-6 mt-2.5">
  <button onclick="openThinkingLogs()" class="w-full h-8 px-3 rounded-xl bg-[#0e1510] border border-[#213126] hover:border-[#bdf56e]/60 flex items-center gap-2.5 text-left transition">
    <svg id="kf-icon" class="kf-svg kf-idle shrink-0" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 12c3-5 8-7 13-5l5-2-3 5c2 2 1 6-3 7l-6 2-2-4-4-3z"/><circle cx="15.5" cy="9.5" r="1" fill="currentColor"/></svg>
    <span class="px-1.5 py-0.5 rounded bg-[#1a291f] text-[#bdf56e] text-[9px] font-black tracking-wider shrink-0">LIVE</span>
    <span id="thinking-ticker" class="mono text-[11px] text-slate-200 truncate">Initializing A-R-S v7.2 engine...</span>
  </button>
</section>

<div class="px-3 mt-3 flex lg:hidden gap-2">
  <button onclick="setMobileChart('CE')" id="mob-tab-CE" class="flex-1 py-2 rounded-xl font-bold text-xs bg-[#bdf56e] text-[#0b120c]">📈 CALL (CE)</button>
  <button onclick="setMobileChart('PE')" id="mob-tab-PE" class="flex-1 py-2 rounded-xl font-bold text-xs bg-[#151e18] text-slate-300 border border-[#233227]">📉 PUT (PE)</button>
</div>

<section class="px-3 sm:px-6 mt-3 grid grid-cols-1 lg:grid-cols-2 gap-3">
  <div id="card-chart-CE" class="obs-card p-3">
    <div class="flex flex-wrap justify-between items-center gap-2 pb-2 border-b border-[#1e2a22]">
      <div>
        <span class="text-emerald-400 font-extrabold text-sm">📈 CALL (CE) <span id="ce-sym" class="mono text-xs text-slate-300">-</span></span>
        <div id="ce-greeks" class="text-[10px] mono text-[#8fa395]">Δ - | IV - | OI -</div>
      </div>
      <div class="flex items-center gap-2">
        <span id="ce-ltp-badge" class="mono text-xs font-bold text-emerald-300">LTP: -</span>
        <button onclick="toggleExpandChart('CE')" class="px-2 py-0.5 rounded bg-[#18221b] text-xs text-slate-300 border border-[#25352a]" title="Expand/Restore">⛶</button>
      </div>
    </div>
    <div id="tv-ce" class="w-full h-[300px] mt-2"></div>
  </div>
  <div id="card-chart-PE" class="obs-card p-3 hidden lg:block">
    <div class="flex flex-wrap justify-between items-center gap-2 pb-2 border-b border-[#1e2a22]">
      <div>
        <span class="text-rose-400 font-extrabold text-sm">📉 PUT (PE) <span id="pe-sym" class="mono text-xs text-slate-300">-</span></span>
        <div id="pe-greeks" class="text-[10px] mono text-[#8fa395]">Δ - | IV - | OI -</div>
      </div>
      <div class="flex items-center gap-2">
        <span id="pe-ltp-badge" class="mono text-xs font-bold text-rose-300">LTP: -</span>
        <button onclick="toggleExpandChart('PE')" class="px-2 py-0.5 rounded bg-[#18221b] text-xs text-slate-300 border border-[#25352a]" title="Expand/Restore">⛶</button>
      </div>
    </div>
    <div id="tv-pe" class="w-full h-[300px] mt-2"></div>
  </div>
</section>

<section class="px-3 sm:px-6 mt-3">
  <div class="obs-card overflow-hidden">
    <div class="flex items-center justify-between px-4 pt-3 border-b border-[#1e2a22] text-xs font-bold">
      <div class="flex gap-5"><button onclick="switchTab('trades')" id="tab-btn-trades" class="pb-2.5 border-b-2 border-[#bdf56e] text-[#bdf56e]">Algo Trades Today</button><button onclick="switchTab('logs')" id="tab-btn-logs" class="pb-2.5 border-b-2 border-transparent text-slate-400">Live System Logs</button></div>
      <div id="log-filters" class="hidden gap-1 pb-2 text-[10px]"><button onclick="setLogFilter('all')" id="lf-all" class="px-2 py-0.5 rounded bg-[#bdf56e] text-[#0b120c]">All Logs</button><button onclick="setLogFilter('thinking')" id="lf-thinking" class="px-2 py-0.5 rounded bg-[#18221b] text-slate-300">Bot Thinking</button><button onclick="setLogFilter('trade')" id="lf-trade" class="px-2 py-0.5 rounded bg-[#18221b] text-slate-300">Trades</button></div>
    </div>
    <div id="tab-trades" class="p-3 overflow-x-auto"><table class="w-full text-left text-xs"><thead class="text-[#8fa395] border-b border-[#1e2a22]"><tr><th class="py-2 px-2">#</th><th class="py-2 px-2">Option</th><th class="py-2 px-2">Lots</th><th class="py-2 px-2">Entry</th><th class="py-2 px-2">Exit</th><th class="py-2 px-2">Slippage</th><th class="py-2 px-2">Status</th><th class="py-2 px-2 text-right">Net Result</th></tr></thead><tbody id="trades-tbody" class="divide-y divide-[#1a241d] mono"><tr><td colspan="8" class="py-5 text-center text-slate-500">No completed algo trades yet today.</td></tr></tbody></table></div>
    <div id="tab-logs" class="hidden p-3"><div id="logs-box" class="bg-[#090d0a] border border-[#1d2820] rounded-xl p-3 h-60 overflow-y-auto mono text-[11px] space-y-1 text-slate-300"></div></div>
  </div>
</section>

<!-- Slide-Over Portfolio Drawer -->
<div id="port-backdrop" onclick="togglePortfolioDrawer(false)" class="hidden fixed inset-0 bg-black/60 backdrop-blur-[1px] z-40"></div>
<aside id="port-drawer" class="fixed top-0 right-0 h-full w-full max-w-sm bg-[#0e1410] border-l border-[#1f2e23] z-50 translate-x-full transition-transform duration-200 flex flex-col">
  <div class="px-4 py-3 border-b border-[#1e2a22] flex items-center justify-between">
    <div><div class="font-extrabold text-sm text-white">💼 Groww Portfolio</div><div id="port-updated" class="text-[10px] mono text-[#8fa395]">Updated: -</div></div>
    <div class="flex items-center gap-2">
      <button onclick="syncPortfolio()" class="px-2 py-1 rounded-lg bg-[#1a261e] border border-[#2a3f30] text-[#bdf56e] text-xs font-bold">↻ Sync</button>
      <button onclick="togglePortfolioDrawer(false)" class="w-7 h-7 rounded-lg bg-[#18221b] text-slate-300 font-bold">×</button>
    </div>
  </div>
  <div class="p-4 space-y-4 overflow-y-auto flex-1 text-xs">
    <div class="obs-card p-3"><div class="text-[10px] uppercase text-[#8fa395]">Available Margin</div><div id="drw-cash" class="text-xl font-extrabold mono text-[#bdf56e] mt-0.5">— (Not Connected)</div></div>
    <div class="obs-card p-3 space-y-2">
      <div class="text-[11px] font-bold text-white">🧮 Slippage & Charges Calculator</div>
      <div class="grid grid-cols-3 gap-1.5 mono text-[10px]">
        <div><label class="text-[#8fa395]">Lots</label><input id="sc-lots" type="number" min="1" value="1" oninput="calcSlippage()" class="w-full mt-0.5 px-1.5 py-1 rounded bg-[#0b0f0c] border border-[#26352b] text-white"></div>
        <div><label class="text-[#8fa395]">Entry</label><input id="sc-ent" type="number" step="0.5" value="200" oninput="calcSlippage()" class="w-full mt-0.5 px-1.5 py-1 rounded bg-[#0b0f0c] border border-[#26352b] text-white"></div>
        <div><label class="text-[#8fa395]">Slip (pts)</label><input id="sc-slip" type="number" step="0.1" value="0.5" oninput="calcSlippage()" class="w-full mt-0.5 px-1.5 py-1 rounded bg-[#0b0f0c] border border-[#26352b] text-white"></div>
      </div>
      <div class="pt-1 border-t border-[#1e2a22] flex justify-between mono text-[10px]">
        <span class="text-[#8fa395]">Slip Cost: <b id="sc-slip-rs" class="text-rose-400">₹32.50</b></span>
        <span class="text-[#8fa395]">Est Tax/Brk: <b id="sc-chg-rs" class="text-amber-300">₹71.20</b></span>
      </div>
      <div class="text-[10px] mono text-right text-slate-300">Net Drag / Trade: <b id="sc-total-rs" class="text-white">₹103.70</b></div>
    </div>
    <div><div class="flex justify-between items-center mb-1.5"><span class="font-bold text-slate-200">Open Positions</span><span id="pos-cnt" class="text-[10px] mono px-1.5 py-0.5 rounded bg-[#18221b] text-[#bdf56e]">0</span></div><div id="drw-positions" class="space-y-1.5 mono text-[10px] text-slate-400">No open positions.</div></div>
    <div><div class="flex justify-between items-center mb-1.5"><span class="font-bold text-slate-200">Demat Holdings</span><span id="hold-cnt" class="text-[10px] mono px-1.5 py-0.5 rounded bg-[#18221b] text-[#bdf56e]">0</span></div><div id="drw-holdings" class="space-y-1.5 mono text-[10px] text-slate-400">No holdings loaded.</div></div>
  </div>
</aside>

<!-- Styled Paper -> Live Safety Modal -->
<div id="live-modal" class="hidden fixed inset-0 bg-black/70 z-50 flex items-center justify-center p-4">
  <div class="obs-card max-w-sm w-full p-5 space-y-3 border-rose-800/60">
    <div class="text-base font-extrabold text-rose-300">⚠️ Switch to LIVE REAL MONEY?</div>
    <p class="text-xs text-slate-300">Real orders will be placed on your Groww account. Static IP verification will be strictly enforced.</p>
    <div class="flex justify-end gap-2 pt-2">
      <button onclick="document.getElementById('live-modal').classList.add('hidden')" class="px-3 py-1.5 rounded-lg bg-[#18221b] text-slate-300 text-xs font-bold">Cancel</button>
      <button onclick="confirmLiveMode()" class="px-3 py-1.5 rounded-lg bg-rose-600 text-white text-xs font-bold">Confirm LIVE</button>
    </div>
  </div>
</div>

<!-- Compact Mobile Bottom Nav Bar -->
<nav class="lg:hidden fixed bottom-0 left-0 right-0 bg-[#0d130f]/95 border-t border-[#1e2a22] grid grid-cols-5 text-[10px] py-1.5 z-30">
  <button onclick="window.scrollTo({top:0,behavior:'smooth'})" class="text-[#bdf56e] font-bold">Home</button>
  <button onclick="setMobileChart('CE');document.getElementById('tv-ce').scrollIntoView({behavior:'smooth'})" class="text-slate-300">CE</button>
  <button onclick="setMobileChart('PE');document.getElementById('tv-pe').scrollIntoView({behavior:'smooth'})" class="text-slate-300">PE</button>
  <button onclick="togglePortfolioDrawer(true)" class="text-slate-300">Portfolio</button>
  <button onclick="switchTab('logs');document.getElementById('tab-logs').scrollIntoView({behavior:'smooth'})" class="text-slate-300">Logs</button>
</nav>

<script>
let gridLeg='CE',logFilter='all',currentPaper=true,lastThinkKey='',lastLogCount=-1,audioOn=true,_lotSize=65,_lastTradeCount=-1;
const mkChart=el=>{const c=LightweightCharts.createChart(document.getElementById(el),{layout:{background:{color:'#0e1410'},textColor:'#9db0a2'},grid:{vertLines:{color:'#18231b'},horzLines:{color:'#18231b'}},timeScale:{timeVisible:true,secondsVisible:false}});const s=c.addCandlestickSeries({upColor:'#34d399',downColor:'#f87171',borderVisible:false,wickUpColor:'#34d399',wickDownColor:'#f87171'});return{c,s,lines:[]};};
const ceChart=mkChart('tv-ce'),peChart=mkChart('tv-pe');
function syncLines(ch,g,nextEntry){if(!g||!g.hi)return;ch.lines.forEach(l=>ch.s.removePriceLine(l));ch.lines=[['H+6',g.p6,'#bdf56e'],['H',g.hi,'#38bdf8'],['H-6',g.m6,'#cbd5e1'],['H-12',g.m12,'#fbbf24'],['H-24',g.m24,'#60a5fa']].map(([t,p,col])=>ch.s.createPriceLine({price:p,color:col,lineWidth:1,title:t}));if(nextEntry)ch.lines.push(ch.s.createPriceLine({price:nextEntry,color:'#bdf56e',lineWidth:2,lineStyle:2,title:'NEXT ENTRY'}));}
function toggleAudio(){audioOn=!audioOn;document.getElementById('btn-audio').textContent=audioOn?'🔔':'🔕';}
function playChime(freq=880){if(!audioOn)return;try{const ctx=new(window.AudioContext||window.webkitAudioContext)(),o=ctx.createOscillator(),g=ctx.createGain();o.frequency.value=freq;g.gain.setValueAtTime(.08,ctx.currentTime);g.gain.exponentialRampToValueAtTime(.001,ctx.currentTime+.25);o.connect(g);g.connect(ctx.destination);o.start();o.stop(ctx.currentTime+.26);}catch(e){}}
function togglePortfolioDrawer(open){document.getElementById('port-drawer').classList.toggle('translate-x-full',!open);document.getElementById('port-backdrop').classList.toggle('hidden',!open);if(open)calcSlippage();}
function syncPortfolio(){fetch('/api/portfolio/sync',{method:'POST'}).then(()=>poll());}
function runSelfTest(){const b=document.getElementById('btn-selftest');b.textContent='⏳ Testing...';b.disabled=true;fetch('/api/selftest',{method:'POST'}).then(r=>r.json()).then(()=>{switchTab('logs');setLogFilter('all');poll();}).finally(()=>{b.textContent='🩺 Self-Test';b.disabled=false;});}
function calcSlippage(){const lots=parseFloat(document.getElementById('sc-lots').value||1),ent=parseFloat(document.getElementById('sc-ent').value||200),slip=parseFloat(document.getElementById('sc-slip').value||0.5),qty=lots*_lotSize,sc=slip*qty,chg=40+(ent*2*qty*0.0012);document.getElementById('sc-slip-rs').textContent='₹'+sc.toFixed(2);document.getElementById('sc-chg-rs').textContent='₹'+chg.toFixed(2);document.getElementById('sc-total-rs').textContent='₹'+(sc+chg).toFixed(2);}
function sendControl(body){fetch('/api/control',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}).then(async r=>{if(!r.ok){const j=await r.json().catch(()=>({}));if(j.error)alert(j.error);}poll();});}
function setDirection(d){sendControl({action:'direction',mode:d});}
function toggleMode(){if(currentPaper)document.getElementById('live-modal').classList.remove('hidden');else sendControl({action:'set_mode',paper:true});}
function confirmLiveMode(){document.getElementById('live-modal').classList.add('hidden');sendControl({action:'set_mode',paper:false});}
function toggleFilter(k){sendControl({action:'toggle_filter',key:k});}
function applyLots(){sendControl({action:'set_lots',lots:parseInt(document.getElementById('lots-input').value||1)});}
function applyRisk(){sendControl({action:'set_risk',tgt:parseFloat(document.getElementById('tgt-input').value||16),sl:parseFloat(document.getElementById('sl-input').value||15)});}
function setGridLeg(l){gridLeg=l;document.getElementById('gtog-CE').className=l==='CE'?'px-1.5 py-0.5 rounded bg-[#bdf56e] text-[#0b120c] font-bold':'px-1.5 py-0.5 rounded bg-[#18221b] text-slate-300';document.getElementById('gtog-PE').className=l==='PE'?'px-1.5 py-0.5 rounded bg-[#bdf56e] text-[#0b120c] font-bold':'px-1.5 py-0.5 rounded bg-[#18221b] text-slate-300';poll();}
function setMobileChart(leg){document.getElementById('card-chart-CE').classList.toggle('hidden',leg!=='CE');document.getElementById('card-chart-PE').classList.toggle('hidden',leg!=='PE');document.getElementById('card-chart-PE').classList.toggle('block',leg==='PE');document.getElementById('mob-tab-CE').className=leg==='CE'?'flex-1 py-2 rounded-xl font-bold text-xs bg-[#bdf56e] text-[#0b120c]':'flex-1 py-2 rounded-xl font-bold text-xs bg-[#151e18] text-slate-300 border border-[#233227]';document.getElementById('mob-tab-PE').className=leg==='PE'?'flex-1 py-2 rounded-xl font-bold text-xs bg-[#bdf56e] text-[#0b120c]':'flex-1 py-2 rounded-xl font-bold text-xs bg-[#151e18] text-slate-300 border border-[#233227]';}
function toggleExpandChart(leg){document.getElementById('card-chart-'+leg).classList.toggle('lg:col-span-2');}
function switchTab(t){document.getElementById('tab-trades').classList.toggle('hidden',t!=='trades');document.getElementById('tab-logs').classList.toggle('hidden',t!=='logs');document.getElementById('log-filters').classList.toggle('hidden',t!=='logs');document.getElementById('log-filters').classList.toggle('flex',t==='logs');document.getElementById('tab-btn-trades').className=t==='trades'?'pb-2.5 border-b-2 border-[#bdf56e] text-[#bdf56e]':'pb-2.5 border-b-2 border-transparent text-slate-400';document.getElementById('tab-btn-logs').className=t==='logs'?'pb-2.5 border-b-2 border-[#bdf56e] text-[#bdf56e]':'pb-2.5 border-b-2 border-transparent text-slate-400';}
function openThinkingLogs(){switchTab('logs');setLogFilter('thinking');}
function setLogFilter(f){logFilter=f;['all','thinking','trade'].forEach(k=>document.getElementById('lf-'+k).className=k===f?'px-2 py-0.5 rounded bg-[#bdf56e] text-[#0b120c]':'px-2 py-0.5 rounded bg-[#18221b] text-slate-300');lastLogCount=-1;poll();}
function renderGrid(g,ev){['p6','hi','m6','m12','m24'].forEach(k=>{document.getElementById('g-'+k).textContent=(g&&g[k])?g[k].toFixed(1):'-';const b=document.getElementById('gb-'+k);b.className=(ev&&ev.highlight_key===k&&ev.highlight_color==='lime')?'bg-emerald-500/20 p-1 rounded border border-[#bdf56e]':(ev&&ev.highlight_key===k&&ev.highlight_color==='amber')?'bg-amber-500/20 p-1 rounded border border-amber-400':'bg-[#18221b] p-1 rounded border border-[#233227]';});}
document.addEventListener('keydown',e=>{if(e.key==='Escape'){togglePortfolioDrawer(false);document.getElementById('live-modal').classList.add('hidden');}});
async function poll(){try{const r=await fetch('/api/state');if(r.status===401)return location.href='/login';const d=await r.json();currentPaper=d.paper_mode;_lotSize=d.lot_size||65;
if(_lastTradeCount>=0&&d.trades_count>_lastTradeCount)playChime(980);_lastTradeCount=d.trades_count;
document.getElementById('ist-clock').textContent='LIVE IST '+d.server_ist;
document.getElementById('hdr-mode').textContent=d.paper_mode?'PAPER MODE':'LIVE MONEY';
document.getElementById('tile-mode-lbl').textContent=d.paper_mode?'Paper Mode':'Live Mode';
const apiEl=document.getElementById('hdr-api'),ast=d.api_state||'STANDBY';
apiEl.textContent='API: ● '+ast;
apiEl.className='px-2 py-0.5 rounded text-[10px] font-bold border '+(ast==='CONNECTED'?'bg-emerald-500/15 text-emerald-300 border-emerald-700/50':ast==='DISCONNECTED'?'bg-rose-500/15 text-rose-300 border-rose-700/50':'bg-amber-500/15 text-amber-300 border-amber-700/40');
document.getElementById('hdr-nifty').textContent=d.nifty_spot?d.nifty_spot.toFixed(1):'-';
const ncp=d.nifty_change_pct||0,ncEl=document.getElementById('hdr-nifty-chg');ncEl.textContent=(ncp>=0?'+':'')+ncp.toFixed(2)+'%';ncEl.className='text-[10px] '+(ncp>=0?'text-emerald-400':'text-rose-400');
const ipb=document.getElementById('ip-badge');ipb.textContent='IP: '+d.static_ip+(d.static_ip_status==='OK'?' ✓':d.static_ip_status==='MISMATCH'?' ✗':'');
ipb.className='px-2 py-1 rounded-lg border '+(d.static_ip_status==='MISMATCH'?'bg-rose-950/60 border-rose-700 text-rose-300':d.static_ip_status==='OK'?'bg-emerald-950/50 border-emerald-700 text-emerald-300':'bg-[#141e17] border-[#25352a] text-slate-300');
document.getElementById('hdr-vix').textContent=d.vix_spot?d.vix_spot.toFixed(2):'-';
const vcp=d.vix_change_pct||0,vcEl=document.getElementById('hdr-vix-chg');vcEl.textContent=(vcp>=0?'+':'')+vcp.toFixed(2)+'%';vcEl.className='text-[10px] '+(vcp>=0?'text-rose-400':'text-emerald-400');
const nL=d.nifty_low||0,nH=d.nifty_high||0;document.getElementById('hdr-nifty-rng').textContent=(nL>0&&nH>0)?`${nL.toFixed(0)}–${nH.toFixed(0)}`:'-';
document.getElementById('banner-msg').textContent=d.banner_text;
document.getElementById('expiry-badge').textContent='EXP: '+d.expiry+(d.is_expiry_day?' (EXPIRY)':'');
document.getElementById('trades-badge').textContent='Trades: '+d.trades_count;
document.getElementById('pnl-pts').textContent=(d.day_pnl_pts>=0?'+':'')+d.day_pnl_pts.toFixed(2)+' pts';
document.getElementById('pnl-rs').textContent='(₹'+d.day_pnl_rs.toFixed(2)+')';
document.getElementById('pnl-net-sub').textContent='Net (after charges): ₹'+d.real_net_pnl_rs.toFixed(2);
document.getElementById('pnl-bar').style.width=Math.max(0,Math.min(100,50+(d.day_pnl_pts/120)*100))+'%';
document.getElementById('pause-lbl').textContent=d.paused?'Resume':'Pause';
document.getElementById('pause-icon').textContent=d.paused?'▶️':'⏸';
['AUTO','CE','PE'].forEach(m=>document.getElementById('tile-'+m).classList.toggle('active-lime',d.direction_mode===m));
const fNames={trail_be:'🛡️ Trail BE (+10)',vwap_filter:'📊 Spot Filter',sl_cooldown:'⏸️ 2-SL Cooldown',expiry_cutoff:'⏰ Expiry 2PM Cutoff'};
Object.entries(fNames).forEach(([k,lbl])=>{const on=!!(d.filters&&d.filters[k]);const el=document.getElementById('flt-'+k);el.textContent=lbl+': '+(on?'ON':'OFF');el.className='px-2.5 py-1 rounded-lg text-[11px] font-semibold border '+(on?'border-[#bdf56e] bg-[#bdf56e]/15 text-[#bdf56e]':'border-[#243328] bg-[#151e18] text-slate-300');});
const ab=document.getElementById('active-state-badge');document.getElementById('trail-badge').classList.toggle('hidden',!d.trailed_be);
if(d.active_trade){ab.textContent=d.order_filled?'FILLED':'PENDING SL-LIMIT';ab.className='text-[10px] px-2 py-0.5 rounded font-bold '+(d.order_filled?'bg-emerald-500/20 text-emerald-300':'bg-amber-500/20 text-amber-300');document.getElementById('active-title').textContent=d.active_leg+' @ '+d.entry_price.toFixed(2);
if(d.order_filled){document.getElementById('active-sub').textContent='LTP '+d.active_ltp.toFixed(2)+' ('+(d.active_pts>=0?'+':'')+d.active_pts.toFixed(2)+' pts)';}else{const diff=d.entry_price-d.active_ltp;document.getElementById('active-sub').textContent=d.active_ltp>0?`LTP ${d.active_ltp.toFixed(2)} (${Math.abs(diff).toFixed(2)} pts ${diff>=0?'below':'above'} trigger)`:'Waiting for LTP...';}
const ll=document.getElementById('active-lots-line');ll.classList.remove('hidden');ll.textContent='Lots Used: '+d.active_lots_used;
const pct=(d.tgt_price>d.sl_price)?Math.max(0,Math.min(100,((d.active_ltp-d.sl_price)/(d.tgt_price-d.sl_price))*100)):0;document.getElementById('rr-bar').style.width=pct+'%';document.getElementById('rr-sl').textContent='SL: '+d.sl_price.toFixed(1);document.getElementById('rr-ent').textContent='ENT: '+d.entry_price.toFixed(1);document.getElementById('rr-tgt').textContent='TGT: '+d.tgt_price.toFixed(1);}
else{ab.textContent='IDLE';ab.className='text-[10px] px-2 py-0.5 rounded bg-[#18221b] text-slate-400 font-bold';document.getElementById('active-title').textContent='IDLE';document.getElementById('active-sub').textContent=d.status;document.getElementById('active-lots-line').classList.add('hidden');document.getElementById('rr-bar').style.width='0%';document.getElementById('rr-sl').textContent='SL: -';document.getElementById('rr-ent').textContent='ENT: -';document.getElementById('rr-tgt').textContent='TGT: -';}
const cashStr=(d.connected&&d.margin_synced)?('₹'+d.available_cash.toFixed(2)):'— (Not Connected)';
document.getElementById('cash-val').textContent=cashStr;
document.getElementById('cash-synced').textContent='Synced: '+(d.portfolio_updated||'-');
document.getElementById('drw-cash').textContent=cashStr;
document.getElementById('max-lot-lbl').textContent='Max: '+d.max_affordable_lots+' Lot';
document.getElementById('lot-qty-lbl').textContent=d.lots+'L ('+(d.lots*d.lot_size)+')';
const wL=parseInt(document.getElementById('lots-input').value||1),over=!d.paper_mode&&wL>d.max_affordable_lots;
document.getElementById('lots-set-btn').disabled=over;
document.getElementById('lot-guard-note').textContent=over?'Margin too low for '+wL+' lots.':'Applies from next trade.';
document.getElementById('strategy-mode-badge').textContent=d.strategy_mode_badge;
const ce=d.ce_eval||{},pe=d.pe_eval||{},bRef=(gridLeg==='CE'?ce:pe).band||'';
document.getElementById('band-low').className='py-0.5 rounded border '+(bRef==='<= H-24'?'bg-[#bdf56e]/20 border-[#bdf56e] text-[#bdf56e] font-bold':'bg-[#141e17] text-slate-400 border-[#223127]');
document.getElementById('band-mid').className='py-0.5 rounded border '+(bRef==='H-24..H-12'?'bg-[#bdf56e]/20 border-[#bdf56e] text-[#bdf56e] font-bold':'bg-[#141e17] text-slate-400 border-[#223127]');
document.getElementById('band-high').className='py-0.5 rounded border '+(bRef==='>= H-12'?'bg-[#bdf56e]/20 border-[#bdf56e] text-[#bdf56e] font-bold':'bg-[#141e17] text-slate-400 border-[#223127]');
const paint=(p,ev)=>{document.getElementById(p+'-closer-tag').classList.toggle('hidden',!ev.closer_switch);if(ev.state==='WAIT_PULLBACK'){document.getElementById(p+'-trig-txt').textContent='🔒 WAIT PULLBACK';document.getElementById(p+'-trig-sub').textContent=ev.pullback_text;}else if(ev.state==='READY'||ev.state==='REENTRY'){document.getElementById(p+'-trig-txt').textContent='✅ '+ev.entry_label+' ('+ev.entry_level+')';document.getElementById(p+'-trig-sub').textContent=ev.dist_text;}else{document.getElementById(p+'-trig-txt').textContent='Waiting...';document.getElementById(p+'-trig-sub').textContent='-';}};
paint('ce',ce);paint('pe',pe);renderGrid(gridLeg==='CE'?d.ce_grid:d.pe_grid,gridLeg==='CE'?ce:pe);
const tk=d.thinking_state+'|'+d.thinking_line;if(tk!==lastThinkKey){lastThinkKey=tk;document.getElementById('kf-icon').setAttribute('class','kf-svg shrink-0 kf-'+(d.thinking_state||'idle'));document.getElementById('thinking-ticker').textContent=d.thinking_line;}
document.getElementById('ce-sym').textContent=d.ce_symbol;document.getElementById('pe-sym').textContent=d.pe_symbol;
document.getElementById('ce-ltp-badge').textContent='LTP: '+d.ce_ltp;document.getElementById('pe-ltp-badge').textContent='LTP: '+d.pe_ltp;
if(d.ce_greeks)document.getElementById('ce-greeks').textContent=`Δ ${d.ce_greeks.delta} | IV ${d.ce_greeks.iv} | OI ${d.ce_greeks.oi}`;
if(d.pe_greeks)document.getElementById('pe-greeks').textContent=`Δ ${d.pe_greeks.delta} | IV ${d.pe_greeks.iv} | OI ${d.pe_greeks.oi}`;
if(d.ce_candles.length){ceChart.s.setData(d.ce_candles);ceChart.s.setMarkers(d.ce_markers);syncLines(ceChart,d.ce_grid,ce.entry_level);}
if(d.pe_candles.length){peChart.s.setData(d.pe_candles);peChart.s.setMarkers(d.pe_markers);syncLines(peChart,d.pe_grid,pe.entry_level);}
document.getElementById('port-updated').textContent='Updated: '+(d.portfolio_updated||'-');
document.getElementById('pos-cnt').textContent=(d.open_positions||[]).length;
document.getElementById('hold-cnt').textContent=(d.holdings||[]).length;
document.getElementById('drw-positions').innerHTML=(d.open_positions||[]).length?d.open_positions.map(p=>`<div class="p-2 rounded bg-[#141e17] border border-[#223127] flex justify-between"><span>${p.trading_symbol||'-'}</span><span class="text-[#bdf56e]">Qty ${p.quantity||0}</span></div>`).join(''):'No open positions.';
document.getElementById('drw-holdings').innerHTML=(d.holdings||[]).length?d.holdings.map(h=>`<div class="p-2 rounded bg-[#141e17] border border-[#223127] flex justify-between"><span>${h.trading_symbol||'-'}</span><span class="text-slate-200">Qty ${h.quantity||0}</span></div>`).join(''):'No holdings loaded.';
const tb=document.getElementById('trades-tbody');
if(d.trade_history.length){tb.innerHTML=d.trade_history.map(t=>`<tr><td class="py-1.5 px-2">${t.trade_no}</td><td class="py-1.5 px-2">${t.symbol}</td><td class="py-1.5 px-2">${t.lots}</td><td class="py-1.5 px-2">${t.entry_price}</td><td class="py-1.5 px-2">${t.exit_price}</td><td class="py-1.5 px-2 ${t.slippage>0?'text-rose-400':'text-emerald-400'}">${(t.slippage>=0?'+':'')+t.slippage.toFixed(2)}</td><td class="py-1.5 px-2">${t.reason}</td><td class="py-1.5 px-2 text-right font-bold ${t.net_rs>=0?'text-emerald-400':'text-rose-400'}">₹${t.net_rs.toFixed(2)}</td></tr>`).join('');}
if(d.logs.length!==lastLogCount){lastLogCount=d.logs.length;const box=document.getElementById('logs-box');const items=d.logs.filter(x=>logFilter==='all'?true:logFilter==='thinking'?x.cat==='thinking':(x.msg.includes('ENTRY')||x.msg.includes('TARGET')||x.msg.includes('SL HIT')||x.msg.includes('SWITCH')));box.innerHTML=items.slice().reverse().map(x=>`<div class="${x.cat==='thinking'?'text-[#bdf56e]/90':'text-slate-300'}">[${x.ts}] ${x.msg}</div>`).join('');}
}catch(e){}}
poll();setInterval(poll,3000);
</script>
</body>
</html>"""


@app.route("/")
@requires_auth
def index():
    return render_template_string(HTML_TEMPLATE)


@app.route("/api/state")
@requires_auth
def api_state():
    with STATE_LOCK:
        payload = copy.deepcopy(BOT_STATE)
    payload["server_ist"] = now_ist().strftime("%I:%M:%S %p")
    return jsonify(payload)


@app.route("/api/portfolio/sync", methods=["POST"])
@requires_auth
def api_portfolio_sync():
    ok = refresh_portfolio()
    return jsonify({"ok": ok, "updated": BOT_STATE["portfolio_updated"]})


@app.route("/api/selftest", methods=["POST"])
@requires_auth
def api_selftest():
    log(f"🩺 Self-Test started ({VERSION})...")
    check_static_ip()
    ping_ms = None
    groww_ok = False
    if groww:
        try:
            t0 = time.time()
            q = groww.get_quote(exchange=groww.EXCHANGE_NSE, segment=groww.SEGMENT_CASH, trading_symbol="NIFTY")
            ping_ms = round((time.time() - t0) * 1000)
            ltp = (q.get("last_price") or q.get("ohlc", {}).get("close", 0)) if isinstance(q, dict) else 0
            groww_ok = bool(ltp)
            log(f"🩺 Groww API Ping: {'OK' if groww_ok else 'EMPTY'} ({ping_ms} ms) | NIFTY: {ltp}")
        except Exception as e:
            log(f"🩺 Groww API Ping FAILED: {e}")
    else:
        log("🩺 Groww API: Not connected yet (session not logged in).")
    port_ok = refresh_portfolio() if groww else False
    log(f"🩺 Margin/Portfolio API: {'OK' if port_ok else 'SKIPPED/FAILED'} | Available: ₹{BOT_STATE['available_cash']:,.2f}")
    tg_ok = send_tg(f"🩺 ARS {VERSION} Self-Test OK\nIP: {BOT_STATE['static_ip']} [{BOT_STATE['static_ip_status']}]\nGroww: {'OK' if groww_ok else 'NO'} ({ping_ms} ms)\nMargin: ₹{BOT_STATE['available_cash']:,.2f}")
    log(f"🩺 Telegram Alert Test: {'OK' if tg_ok else 'FAILED (check TG_TOKEN / TG_CHAT_ID)'}")
    return jsonify({"ok": True, "groww_ok": groww_ok, "ping_ms": ping_ms, "portfolio_ok": port_ok, "tg_ok": tg_ok})


@app.route("/api/control", methods=["POST"])
@requires_auth
def api_control():
    global LOTS, TGT_PTS, SL_PTS, PAPER_MODE
    data = request.get_json(silent=True) or {}
    action = data.get("action")
    if action == "direction" and data.get("mode") in ("AUTO", "CE", "PE"):
        BOT_STATE["direction_mode"] = data["mode"]
    elif action == "toggle_pause":
        BOT_STATE["paused"] = not BOT_STATE["paused"]
    elif action == "square_off":
        BOT_STATE["force_square_off"] = True
    elif action == "quick_buy" and data.get("leg") in ("CE", "PE"):
        BOT_STATE["manual_buy_leg"] = data["leg"]
    elif action == "toggle_filter" and data.get("key") in BOT_STATE["filters"]:
        k = data["key"]
        BOT_STATE["filters"][k] = not BOT_STATE["filters"][k]
    elif action == "set_mode":
        want_paper = bool(data.get("paper", True))
        if not want_paper and not check_static_ip(strict_live=True):
            return jsonify({"ok": False, "error": "LIVE blocked: Static IP mismatch!"}), 403
        BOT_STATE["paper_mode"] = want_paper
        PAPER_MODE = want_paper
    elif action == "set_lots":
        n = max(1, min(MAX_LOTS, int(data.get("lots", 1))))
        if not BOT_STATE["paper_mode"] and n > BOT_STATE["max_affordable_lots"]:
            return jsonify({"ok": False, "error": "Insufficient margin"}), 400
        BOT_STATE["lots"] = n
        LOTS = n
    elif action == "set_risk":
        BOT_STATE["tgt_pts"] = float(data.get("tgt", 16.0))
        BOT_STATE["sl_pts"] = float(data.get("sl", 15.0))
        TGT_PTS, SL_PTS = BOT_STATE["tgt_pts"], BOT_STATE["sl_pts"]
    return jsonify({"ok": True})


def start_web_server():
    app.run(host="0.0.0.0", port=cfg["port"], debug=False, use_reloader=False, threaded=True)


# ==============================================================================
# 10. SHUTDOWN HANDLERS & 24/7 TRADING SESSION ENGINE
# ==============================================================================
def notify_bot_stopped(reason="Bot stopped"):
    global _SHUTDOWN_NOTIFIED
    if _SHUTDOWN_NOTIFIED:
        return
    _SHUTDOWN_NOTIFIED = True
    send_tg(f"🛑 Bot Stopped [{VERSION}]\nReason: {reason}\nDay PnL: {BOT_STATE['day_pnl_pts']:+.2f} pts (₹{BOT_STATE['day_pnl_rs']:+,.2f})")


def _handle_exit(signum, frame):
    release_single_instance_lock()
    notify_bot_stopped(f"Signal {signum}")
    raise SystemExit(0)


atexit.register(release_single_instance_lock)
for _s in ("SIGINT", "SIGTERM"):
    try:
        signal.signal(getattr(signal, _s), _handle_exit)
    except Exception:
        pass


def run_trading_session(today, legs, trackers, meta, master):
    expiry, is_expiry_day, ce_strike, pe_strike, dyn_off, leg_candles = meta
    today_str = str(today)

    ACTIVE_INSTRUMENTS["CE"], ACTIVE_INSTRUMENTS["PE"] = legs["CE"], legs["PE"]
    with STATE_LOCK:
        BOT_STATE["expiry"] = expiry.strftime("%Y-%m-%d")
        BOT_STATE["is_expiry_day"] = is_expiry_day
        BOT_STATE["itm_offset"] = dyn_off
        BOT_STATE["ce_strike"], BOT_STATE["pe_strike"] = ce_strike, pe_strike
        BOT_STATE["ce_symbol"], BOT_STATE["pe_symbol"] = legs["CE"]["symbol"], legs["PE"]["symbol"]
        BOT_STATE["ce_grid"] = tracker_to_grid(trackers["CE"])
        BOT_STATE["pe_grid"] = tracker_to_grid(trackers["PE"])
        BOT_STATE["preview_mode"] = False
        BOT_STATE["off_hours"] = False
        BOT_STATE["api_state"] = "CONNECTED" if BOT_STATE["connected"] else "DISCONNECTED"

    for k in ("CE", "PE"):
        tr = trackers[k]
        send_chart_snapshot(
            legs[k]["symbol"], leg_candles.get(k, []), tr["H"],
            caption=f"📸 {legs[k]['symbol']} 9:16-9:29 Levels\n🔵 H: {tr['H']} | 🟡 H-12: {tr['M']} | 🔵 H-24: {tr['L']}\n🟢 Zone [H-6..H+6]: {tr['zone_low']}..{tr['zone_high']}",
        )

    trades, pnl, rs_sum, chg_sum, hist = restore_state_from_csv(today_str)
    with STATE_LOCK:
        BOT_STATE["trades_count"] = trades
        BOT_STATE["day_pnl_pts"] = pnl
        BOT_STATE["day_pnl_rs"] = rs_sum
        BOT_STATE["est_charges_rs"] = chg_sum
        BOT_STATE["real_net_pnl_rs"] = round(rs_sum - chg_sum, 2)
        BOT_STATE["trade_history"] = hist

    st_saved = load_daily_state_atomic(today_str)
    reentry_leg = st_saved.get("reentry_leg") if st_saved else None
    reentry_price = float(st_saved.get("reentry_price", 0.0)) if st_saved else 0.0
    sl_streak = int(st_saved.get("sl_streak", 0)) if st_saved else 0
    cooldown_until = dt.datetime.fromisoformat(st_saved["cooldown_until"]) if (st_saved and st_saved.get("cooldown_until")) else None
    if st_saved:
        with STATE_LOCK:
            BOT_STATE["ce_markers"] = st_saved.get("ce_markers", [])
            BOT_STATE["pe_markers"] = st_saved.get("pe_markers", [])
    BOT_STATE["reentry_leg"], BOT_STATE["reentry_price"] = reentry_leg, reentry_price

    update_dashboard_candles(legs, today)
    refresh_market_telemetry()
    refresh_portfolio()

    rec_pos = reconcile_live_broker_state(legs)
    if rec_pos:
        k = rec_pos["leg"]
        trades += 1
        BOT_STATE["trades_count"] = trades
        res, outcome, exit_p, lu = execute_triggered_trade(
            k, "RECOVERED ACTIVE", legs[k], rec_pos["entry_price"], rec_pos["entry_price"],
            trackers[k], trades, legs, today, lots_used=rec_pos["lots_used"],
        )
        pnl = round(pnl + res, 2)
        _accumulate_pnl(res, lu, rec_pos["entry_price"], exit_p)
        save_daily_state_atomic(today_str, trades, pnl, reentry_leg, reentry_price, sl_streak, cooldown_until)

    BOT_STATE["banner_text"] = f"{VERSION} Active — Strict Strategy | TGT +{TGT_PTS} / SL -{SL_PTS} | 24/7 Engine ON."
    last_checked_min = None

    while now_ist().time() < HARD_EXIT_TIME and today_ist() == today:
        if pnl >= float(BOT_STATE["day_max_profit"]) or pnl <= float(BOT_STATE["day_max_loss"]):
            BOT_STATE["status"] = "Daily PnL Limit Reached"
            break
        if trades >= MAX_TRADES and pnl >= SIDEWAYS_PROFIT:
            BOT_STATE["status"] = "Sideways Profit Lock"
            break
        if BOT_STATE["filters"].get("expiry_cutoff") and is_expiry_day and now_ist().time() >= EXPIRY_NOON_CUTOFF:
            BOT_STATE["status"] = "Expiry 2PM Cutoff"
            break

        if BOT_STATE.get("manual_buy_leg") in ("CE", "PE") and not BOT_STATE["paused"]:
            m_leg = BOT_STATE["manual_buy_leg"]
            BOT_STATE["manual_buy_leg"] = None
            ltp_now = BOT_STATE[f"{m_leg.lower()}_ltp"]
            if ltp_now > 0:
                trades += 1
                BOT_STATE["trades_count"] = trades
                res, outcome, exit_p, lu = execute_triggered_trade(m_leg, "⚡ QUICK BUY", legs[m_leg], ltp_now, ltp_now, trackers[m_leg], trades, legs, today)
                pnl = round(pnl + res, 2)
                _accumulate_pnl(res, lu, ltp_now, exit_p)
                save_daily_state_atomic(today_str, trades, pnl, reentry_leg, reentry_price, sl_streak, cooldown_until)
                continue

        if BOT_STATE["paused"]:
            BOT_STATE["status"] = "Paused by User"
            record_thinking("idle", "Bot paused by user — standing by.", "paused")
            time.sleep(2)
            continue

        if now_ist().time() >= ENTRY_CUTOFF_TIME:
            BOT_STATE["status"] = "Entry Cutoff (After 3:00 PM)"
            time.sleep(10)
            continue

        if cooldown_until and now_ist() < cooldown_until:
            BOT_STATE["status"] = f"2-SL Cooldown until {cooldown_until:%H:%M:%S}"
            time.sleep(5)
            continue

        if reentry_leg is not None:
            k = reentry_leg
            status, planned, fill_p, lu = wait_and_adjust_entry(
                k, legs[k], reentry_price, tracker_to_grid(trackers[k]),
                is_first=False, is_expiry_day=is_expiry_day, is_reentry=True,
                opp_key=None, opp_inst=None, opp_grid=None, today=today, legs=legs, trades_done=trades,
            )
            if status == "FILLED":
                trades += 1
                BOT_STATE["trades_count"] = trades
                res, outcome, exit_p, lu = execute_triggered_trade(k, "RE-ENTRY", legs[k], planned, fill_p, trackers[k], trades, legs, today, lots_used=lu)
                pnl = round(pnl + res, 2)
                _accumulate_pnl(res, lu, fill_p, exit_p)
                if outcome == "SL" and fill_p <= trackers[k]["H"]:
                    reentry_leg, reentry_price = k, fill_p
                    sl_streak += 1
                else:
                    reentry_leg, reentry_price = None, 0.0
                    if outcome == "TGT":
                        sl_streak = 0
                BOT_STATE["reentry_leg"], BOT_STATE["reentry_price"] = reentry_leg, reentry_price
            else:
                reentry_leg, reentry_price = None, 0.0
            save_daily_state_atomic(today_str, trades, pnl, reentry_leg, reentry_price, sl_streak, cooldown_until)
            continue

        BOT_STATE["status"] = f"Watching SL-Limit Levels ({BOT_STATE['direction_mode']})"
        now_t = now_ist()
        cur_min = now_t.replace(second=0, microsecond=0)
        if cur_min == last_checked_min or now_t.second < 4:
            time.sleep(1.5)
            continue
        last_checked_min = cur_min

        update_dashboard_candles(legs, today)
        refresh_market_telemetry()
        refresh_portfolio()

        ce_ev, pe_ev = evaluate_leg_entry_and_switch(
            LAST_CLOSED_CL["CE"], LAST_CLOSED_CL["PE"],
            BOT_STATE["ce_ltp"], BOT_STATE["pe_ltp"],
            BOT_STATE["ce_grid"], BOT_STATE["pe_grid"], trades, is_expiry_day,
        )

        leg_order = ["CE", "PE"] if BOT_STATE["direction_mode"] == "AUTO" else [BOT_STATE["direction_mode"]]
        for k in leg_order:
            ev = ce_ev if k == "CE" else pe_ev
            if ev["state"] != "READY" or ev["entry_level"] is None:
                continue
            opp_k = "PE" if k == "CE" else "CE"
            status, planned, fill_p, lu = wait_and_adjust_entry(
                k, legs[k], ev["entry_level"], tracker_to_grid(trackers[k]),
                is_first=(trades == 0), is_expiry_day=is_expiry_day, is_reentry=False,
                opp_key=opp_k, opp_inst=legs[opp_k], opp_grid=tracker_to_grid(trackers[opp_k]),
                today=today, legs=legs, trades_done=trades,
            )
            if status == "SWITCH":
                last_checked_min = None
                break
            if status == "FILLED":
                trades += 1
                BOT_STATE["trades_count"] = trades
                res, outcome, exit_p, lu = execute_triggered_trade(k, ev["entry_label"], legs[k], planned, fill_p, trackers[k], trades, legs, today, lots_used=lu)
                pnl = round(pnl + res, 2)
                _accumulate_pnl(res, lu, fill_p, exit_p)
                if outcome == "TGT":
                    sl_streak = 0
                    reentry_leg, reentry_price = None, 0.0
                elif outcome == "SL":
                    sl_streak += 1
                    reentry_leg, reentry_price = (k, fill_p) if fill_p <= trackers[k]["H"] else (None, 0.0)
                    if BOT_STATE["filters"].get("sl_cooldown") and sl_streak >= 2:
                        cooldown_until = now_ist() + dt.timedelta(minutes=30)
                        sl_streak = 0
                        log(f"⏸️ 2 consecutive SLs — Cooldown until {cooldown_until:%H:%M:%S}", alert=True)
                BOT_STATE["reentry_leg"], BOT_STATE["reentry_price"] = reentry_leg, reentry_price
                save_daily_state_atomic(today_str, trades, pnl, reentry_leg, reentry_price, sl_streak, cooldown_until)
                break

    summary = f"📊 Day Summary ({today}) | Trades: {trades} | Net PnL: {pnl:+.2f} pts (₹{BOT_STATE['day_pnl_rs']:+,.2f} | Real Net ₹{BOT_STATE['real_net_pnl_rs']:+,.2f})"
    log(summary, alert=True)
    csv_file = os.path.join(BASE_DIR, f"trades_{today_str}.csv")
    if os.path.exists(csv_file):
        send_tg_doc(csv_file, caption=summary)


def main():
    global LOT_SIZE
    acquire_single_instance_lock()
    prevent_system_sleep()

    threading.Thread(target=start_web_server, daemon=True).start()
    threading.Thread(target=start_telegram_commands, daemon=True).start()

    check_ist_clock_drift()
    nifty = {"symbol": "NIFTY", "groww_symbol": "NSE-NIFTY", "exch": "NSE", "segment": "CASH"}
    off_hours_synced_key = None

    while True:
        today = today_ist()
        now_t = now_ist().time()

        # Market Closed / Weekend / Pre-Market Diagnostics
        if today.weekday() >= 5 or now_t >= HARD_EXIT_TIME or now_t < PRE_MARKET_REFRESH_TIME:
            if today.weekday() >= 5:
                reason_lbl = "WEEKEND"
            elif now_t < PRE_MARKET_REFRESH_TIME:
                reason_lbl = "PRE-MARKET"
            else:
                reason_lbl = "AFTER MARKET HOURS"

            with STATE_LOCK:
                BOT_STATE["off_hours"] = True
                BOT_STATE["status"] = f"Standby ({reason_lbl} — Next 09:10 AM IST)"
                BOT_STATE["banner_text"] = f"Market closed ({reason_lbl}). Strategy checking paused until next trading day 09:10 AM IST."

            sync_key = f"{today}|{reason_lbl}"
            if off_hours_synced_key != sync_key:
                log(f"🕒 IST Clock connected: {now_ist():%Y-%m-%d %H:%M:%S} IST (drift {BOT_STATE['ist_drift_sec']:+.1f}s)")
                log(f"🌙 Market Closed ({reason_lbl}) — Strategy checking & order execution are paused.")
                log(f"⏳ Next token refresh in {next_session_countdown_str()}")
                log_env_key_audit()
                check_static_ip()
                log(f"🌐 Static IP: {BOT_STATE['static_ip']} [{BOT_STATE['static_ip_status']}]")

                if force_relogin(reason=f"Off-hours startup check ({reason_lbl})", retries=2, wait_sec=5, send_alert=False):
                    refresh_market_telemetry()
                    refresh_portfolio()
                    log(f"💼 Off-hours sync OK — Available Margin: ₹{BOT_STATE['available_cash']:,.2f} | Nifty: {BOT_STATE['nifty_spot']} | VIX: {BOT_STATE['vix_spot']}")
                    with STATE_LOCK:
                        BOT_STATE["api_state"] = "STANDBY"
                else:
                    log("⚠️ Off-hours Groww login failed — will retry at next session (09:10 AM IST).")

                record_thinking(
                    "idle",
                    f"Standby ({reason_lbl}) — Clock & API checked. Strategy paused until 09:10 AM IST.",
                    f"standby|{sync_key}",
                )
                off_hours_synced_key = sync_key

            time.sleep(30)
            continue

        off_hours_synced_key = None
        BOT_STATE["off_hours"] = False

        if not check_static_ip():
            BOT_STATE["status"] = "Retrying Static IP check..."
            BOT_STATE["banner_text"] = "LIVE IP MISMATCH — retrying in 60s."
            time.sleep(60)
            continue

        reset_daily_state_for_new_day()
        if not force_relogin(reason="Daily 09:10 AM IST fresh session"):
            time.sleep(30)
            continue

        master = get_scrip_master()
        if not master:
            log("Empty scrip master — retrying in 20s...")
            time.sleep(20)
            continue
        LOT_SIZE = get_dynamic_lot_size(master)
        BOT_STATE["lot_size"] = LOT_SIZE

        while now_ist().time() < PRE_ENTRY_RECHECK_TIME:
            time.sleep(5)
        verify_session_alive(nifty)

        while now_ist().time() < TRADE_START_TIME:
            time.sleep(2)

        legs, trackers, meta = fetch_daily_nifty_and_legs(today, nifty, master)
        if legs is None:
            time.sleep(20)
            continue
        if legs == []:
            BOT_STATE["status"] = "Market Holiday (Verified via LTP + Candles)"
            log("ℹ️ Verified NSE holiday today — standing by until tomorrow.", alert=True)
            while today_ist() == today:
                time.sleep(60)
            continue

        run_trading_session(today, legs, trackers, meta, master)

        while today_ist() == today:
            time.sleep(60)


if __name__ == "__main__":
    main()
