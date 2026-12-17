#!/usr/bin/env python3
"""
A-R-S NIFTY 50 ALGO TERMINAL — Master Build (Obsidian & Lime-Mint UI v5)
Combines:
  - Matte Obsidian & Lime-Mint UI (Desktop + Mobile PWA) from groww_bot_v5.py
  - Telegram Alert & mplfinance Snapshot Style from groww_bot-old.py
  - Fixed [H - 6, H + 6] Reversal Zone Strategy (+16 TGT / -15 SL, CE -> PE)
  - CSV Reporting & Background Google Sheet Sync
"""

import os
import re
import csv
import json
import time
import atexit
import threading
import datetime as dt
from urllib.parse import urlparse, parse_qs

import pyotp
import requests
import pandas as pd
import matplotlib
matplotlib.use("Agg")
import mplfinance as mpf
from flask import Flask, render_template_string, jsonify, request, Response, send_file

try:
    from growwapi import GrowwAPI
except ImportError:
    GrowwAPI = None

# ==============================================================================
# 1. CORE STRATEGY PARAMETERS & RUNTIME CONFIG
# ==============================================================================
PAPER_MODE = True
LOTS = 1
MAX_LOTS = 50
LOT_SIZE = 65
ITM_OFFSET = 150

SL_PTS = 15.0
TGT_PTS = 16.0
DAY_MAX_LOSS = -60.0
DAY_MAX_PROFIT = 60.0
SIDEWAYS_PROFIT = 16.0
MAX_TRADES = 5
TRAIL_TRIGGER_PTS = 10.0
TRAIL_LOCK_PTS = 1.0

START_RANGE = dt.time(9, 16)
END_RANGE = dt.time(9, 29)
STRIKE_TIME = dt.time(9, 28)
TRADE_START_TIME = dt.time(9, 30)
ENTRY_CUTOFF_TIME = dt.time(15, 0)
HARD_EXIT_TIME = dt.time(15, 18)
EXPIRY_NOON_CUTOFF = dt.time(14, 0)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_LOCK = threading.Lock()


def load_dotenv_local():
    env_path = os.path.join(BASE_DIR, ".env")
    if os.path.exists(env_path):
        try:
            with open(env_path, "r", encoding="utf-8") as f:
                for raw in f:
                    line = raw.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    k = k.strip()
                    v = v.strip().strip('"').strip("'")
                    if k and k not in os.environ:
                        os.environ[k] = v
        except Exception:
            pass


def extract_base32_secret(raw_val):
    if not raw_val:
        return ""
    val = str(raw_val).strip()
    if val.lower().startswith("otpauth://"):
        parsed = urlparse(val)
        qs = parse_qs(parsed.query)
        if "secret" in qs and qs["secret"]:
            val = qs["secret"][0]
    return re.sub(r"[^A-Z2-7]", "", val.upper())


def load_config():
    load_dotenv_local()
    config_file = os.path.join(BASE_DIR, "config.json")
    file_cfg = {}
    if os.path.exists(config_file):
        try:
            with open(config_file, "r", encoding="utf-8") as f:
                file_cfg = json.load(f)
        except Exception:
            file_cfg = {}

    token = (
        os.environ.get("GROWW_API_KEY")
        or file_cfg.get("groww_api_key")
        or file_cfg.get("groww_totp_token")
        or ""
    ).strip()
    raw_secret = os.environ.get("GROWW_TOTP_SECRET") or file_cfg.get("groww_totp_secret") or ""
    return {
        "groww_api_key": token,
        "groww_totp_token": token,
        "groww_totp_secret": extract_base32_secret(raw_secret),
        "tg_token": (os.environ.get("TG_TOKEN") or file_cfg.get("tg_token") or "").strip(),
        "tg_chat_id": (os.environ.get("TG_CHAT_ID") or file_cfg.get("tg_chat_id") or "").strip(),
        "web_user": (os.environ.get("WEB_USER") or file_cfg.get("web_user") or "admin").strip(),
        "web_pass": (os.environ.get("WEB_PASS") or file_cfg.get("web_pass") or "admin123").strip(),
        "gsheet_url": (os.environ.get("GSHEET_URL") or file_cfg.get("gsheet_url") or "").strip(),
    }


cfg = load_config()
groww = None

# ==============================================================================
# 2. GLOBAL BOT STATE (SHARED WITH OBSIDIAN & LIME-MINT WEB UI)
# ==============================================================================
def make_empty_grid():
    return {"p6": 0.0, "hi": 0.0, "m6": 0.0, "m12": 0.0, "m24": 0.0}


BOT_STATE = {
    "status": "Initializing...",
    "banner_type": "info",          # info | success | danger | closed
    "banner_text": "Starting A-R-S Nifty 50 Algo Terminal...",
    "paper_mode": PAPER_MODE,
    "connected": False,
    "direction_mode": "AUTO",       # AUTO | CE | PE
    "paused": False,
    "lots": LOTS,
    "lot_size": LOT_SIZE,
    "max_affordable_lots": 1,
    "tgt_pts": TGT_PTS,
    "sl_pts": SL_PTS,
    "day_max_profit": DAY_MAX_PROFIT,
    "day_max_loss": DAY_MAX_LOSS,

    # Optional Strategy Filters (OFF by default)
    "filters": {
        "trail_be": False,          # Move SL to Entry+1 when profit >= +10 pts
        "vwap_filter": False,       # Spot filter (Nifty Spot >= low)
        "sl_cooldown": False,       # 2 consecutive SLs -> 30-min pause
        "expiry_cutoff": False,     # No new entries after 2:00 PM on expiry day
    },
    "cooldown_until": "",
    "consecutive_sl": 0,

    # Market Telemetry
    "nifty_spot": 0.0,
    "nifty_change": 0.0,
    "nifty_change_pct": 0.0,
    "nifty_high": 0.0,
    "nifty_low": 0.0,
    "nifty_vwap": 0.0,
    "vix_spot": 0.0,
    "vix_change_pct": 0.0,
    "expiry": "-",
    "is_expiry_day": False,
    "itm_offset": ITM_OFFSET,
    "preview_mode": False,
    "preview_date": "",

    # CE & PE Leg Data
    "ce_symbol": "-",
    "pe_symbol": "-",
    "ce_strike": 0,
    "pe_strike": 0,
    "ce_ltp": 0.0,
    "pe_ltp": 0.0,
    "ce_grid": make_empty_grid(),
    "pe_grid": make_empty_grid(),
    "ce_zone_bounds": "-",
    "pe_zone_bounds": "-",
    "ce_next_entry": 0.0,
    "pe_next_entry": 0.0,
    "ce_next_label": "-",
    "pe_next_label": "-",
    "ce_dist": 0.0,
    "pe_dist": 0.0,
    "ce_dist_text": "-",
    "pe_dist_text": "-",

    "ce_sentiment": "CE: Waiting for Grid",
    "pe_sentiment": "PE: Waiting for Grid",
    "ce_greeks": {"delta": "-", "iv": "-", "oi": "-"},
    "pe_greeks": {"delta": "-", "iv": "-", "oi": "-"},
    "ce_candles": [],
    "pe_candles": [],
    "ce_markers": [],
    "pe_markers": [],

    # Active Order / Position State
    "active_trade": False,
    "order_filled": False,
    "active_leg": "-",
    "active_zone": "-",
    "active_symbol": "-",
    "entry_price": 0.0,
    "sl_price": 0.0,
    "tgt_price": 0.0,
    "active_ltp": 0.0,
    "active_pts": 0.0,
    "trailed_be": False,
    "force_square_off": False,
    "manual_buy_leg": None,

    # PnL, Portfolio & History
    "day_pnl_pts": 0.0,
    "day_pnl_rs": 0.0,
    "trades_count": 0,
    "trade_history": [],
    "available_cash": 0.0,
    "holdings": [],
    "positions": [],
    "portfolio_updated": "-",
    "logs": [],
    "last_event": {"id": 0, "type": "info", "msg": ""},
}

ACTIVE_INSTRUMENTS = {"CE": None, "PE": None}


# ==============================================================================
# 3. FIXED [H - 6, H + 6] REVERSAL STRATEGY (PRESERVED UNCHANGED)
# ==============================================================================
def make_leg_tracker(h_val):
    h = round(float(h_val), 2)
    m = round(h - 12.0, 2)        # H - 12
    l = round(h - 24.0, 2)        # H - 24
    zone_low = round(h - 6.0, 2)  # Fixed 12-pt zone bottom: H - 6
    zone_high = round(h + 6.0, 2) # Fixed 12-pt zone top: H + 6
    return {
        "H": h,
        "M": m,
        "L": l,
        "zone_low": zone_low,
        "zone_high": zone_high,
        "below_m_seen": False,
        "at_or_below_l_seen": False,
        "touched_zone": False,
        "post_target_lock": False,
        "entry_taken": False,
        "reentry_armed_price": None,
        "reentry_used": False,
    }


def replay_today_candles(tracker, leg, today):
    """Replays completed 09:30 -> now candles on startup so tracker flags stay accurate after a restart."""
    if not leg or tracker["H"] <= 0:
        return []
    now_min = dt.datetime.now().replace(second=0, microsecond=0)
    c_day = candles(leg, dt.datetime.combine(today, TRADE_START_TIME), dt.datetime.now())
    completed = [x for x in c_day if x[0] < now_min]
    for bar in completed:
        _, o, hi, lo, cl = bar[:5]
        body_low = min(o, cl)
        if lo <= tracker["L"] or body_low <= tracker["L"]:
            tracker["at_or_below_l_seen"] = True
        if body_low < tracker["M"] or lo < tracker["M"]:
            tracker["below_m_seen"] = True

    return completed


def tracker_to_grid(tracker):
    return {
        "p6": tracker["zone_high"],
        "hi": tracker["H"],
        "m6": tracker["zone_low"],
        "m12": tracker["M"],
        "m24": tracker["L"],
    }


def in_fixed_zone(price, tracker):
    return tracker["zone_low"] <= round(float(price), 2) <= tracker["zone_high"]


def update_leg_display_hints(leg_key, tracker, closed_c):
    """Updates UI next-entry badge, distance, and sentiment strictly from the [H-6, H+6] tracker."""
    if not closed_c or tracker["H"] <= 0:
        return
    cl = closed_c[4]
    lk = leg_key.lower()
    if tracker["post_target_lock"]:
        lvl, lbl, sent = tracker["H"], "WAIT PULLBACK", f"{leg_key}: Post-Target Lock (await touch)"
    elif tracker["at_or_below_l_seen"]:
        lvl, lbl, sent = tracker["zone_low"], "H-6 (LOWER)", f"{leg_key}: Reversal from <= L (H-24)"
    elif tracker["below_m_seen"]:
        lvl, lbl, sent = tracker["H"], "H (MIDDLE)", f"{leg_key}: Reversal from < M (H-12)"
    else:
        lvl, lbl, sent = tracker["zone_high"], "H+6 (UPPER)", f"{leg_key}: Watching [H-6..H+6] Zone"

    diff = round(cl - lvl, 2)
    if diff > 0:
        dist_text = f"+{diff:.2f} pts above"
    elif diff < 0:
        dist_text = f"{abs(diff):.2f} pts away"
    else:
        dist_text = "at level"

    BOT_STATE[f"{lk}_next_entry"] = round(lvl, 2)
    BOT_STATE[f"{lk}_next_label"] = lbl
    BOT_STATE[f"{lk}_dist"] = diff
    BOT_STATE[f"{lk}_dist_text"] = dist_text
    BOT_STATE[f"{lk}_sentiment"] = sent


def evaluate_reversal_entry(tracker, prev_c, closed_c):
    """
    Fixed [H - 6, H + 6] reversal logic centered on H:
    - All entries must land inside [H - 6, H + 6]; no entries outside this 12-pt zone.
    - No chasing above/below without touch/reversal.
    - After a target hit, post_target_lock blocks immediate continuation until price
      pulls back and touches a horizontal level/zone meeting criteria (single valid entry).
    """
    if not closed_c:
        return None, None

    _, o, hi, lo, cl = closed_c[:5]
    body_low = min(o, cl)
    h = tracker["H"]
    m = tracker["M"]
    l = tracker["L"]
    z_low = tracker["zone_low"]
    z_high = tracker["zone_high"]

    # Track pullback depth prior to reversal
    if lo <= l or body_low <= l:
        tracker["at_or_below_l_seen"] = True
    if body_low < m or lo < m:
        tracker["below_m_seen"] = True

    # Detect touch inside fixed 12-point zone [H - 6, H + 6]
    touched_now = (lo <= z_high) and (hi >= z_low)
    if touched_now:
        tracker["touched_zone"] = True

    # If target was hit, require pullback/touch into zone or lower grid level before unlocking
    if tracker["post_target_lock"]:
        if touched_now or lo <= m:
            tracker["post_target_lock"] = False
            tracker["entry_taken"] = False
            tracker["touched_zone"] = touched_now
        else:
            return None, None

    # Allow 1-time re-entry if SL was hit and price returns to touch the re-entry level
    if tracker["reentry_armed_price"] is not None and not tracker["reentry_used"]:
        re_p = tracker["reentry_armed_price"]
        if in_fixed_zone(re_p, tracker) and lo <= re_p <= hi and cl >= re_p:
            tracker["reentry_used"] = True
            tracker["entry_taken"] = True
            tracker["reentry_armed_price"] = None
            return "RE-ENTRY (H-6..H+6)", re_p

    if tracker["entry_taken"]:
        return None, None

    # Must be a green reversal candle touching the EXACT entry line right now (never outside line)
    if cl <= o:
        return None, None

    # 3. Lower reversal at or below L (H - 24) -> MUST touch exact line H - 6 (z_low)
    if tracker["at_or_below_l_seen"] and lo <= z_low <= hi and cl >= z_low:
        tracker["at_or_below_l_seen"] = False
        tracker["below_m_seen"] = False
        tracker["touched_zone"] = False
        tracker["entry_taken"] = True
        return "LOWER REVERSAL (H-6)", z_low

    # 2. Middle reversal after moving below M (H - 12) -> MUST touch exact line H
    if tracker["below_m_seen"] and lo <= h <= hi and cl >= h:
        tracker["below_m_seen"] = False
        tracker["touched_zone"] = False
        tracker["entry_taken"] = True
        return "MIDDLE REVERSAL (H)", h

    # 1. Upper reversal without dropping below M (H - 12) -> MUST touch exact line H + 6 (z_high)
    if not tracker["below_m_seen"] and lo <= z_high <= hi and cl >= z_high:
        tracker["touched_zone"] = False
        tracker["entry_taken"] = True
        return "UPPER REVERSAL (H+6)", z_high

    return None, None


# ==============================================================================
# 4. LOGGING, TELEGRAM (groww_bot-old.py STYLE), MPLFINANCE & GOOGLE SHEET SYNC
# ==============================================================================
def push_event(ev_type, msg):
    BOT_STATE["last_event"] = {
        "id": int(time.time() * 1000),
        "type": ev_type,            # entry | target | sl | trail | info
        "msg": msg,
    }


def add_chart_marker(leg_key, candle_dt, position, color, shape, text):
    ts = int(candle_dt.timestamp()) + 19800
    key = "ce_markers" if leg_key == "CE" else "pe_markers"
    BOT_STATE[key].append({
        "time": ts,
        "position": position,
        "color": color,
        "shape": shape,
        "text": text,
    })
    BOT_STATE[key] = sorted(BOT_STATE[key], key=lambda m: m["time"])


def send_tg(msg):
    t, cids = cfg.get("tg_token"), cfg.get("tg_chat_id", "")
    if not t or not cids:
        return
    for cid in [x.strip() for x in cids.split(",") if x.strip()]:
        try:
            requests.post(
                f"https://api.telegram.org/bot{t}/sendMessage",
                data={"chat_id": cid, "text": msg},
                timeout=5,
            )
        except Exception:
            pass


def send_tg_photo(filepath, caption=""):
    t, cids = cfg.get("tg_token"), cfg.get("tg_chat_id", "")
    if not t or not cids:
        return
    for cid in [x.strip() for x in cids.split(",") if x.strip()]:
        try:
            with open(filepath, "rb") as f:
                requests.post(
                    f"https://api.telegram.org/bot{t}/sendPhoto",
                    data={"chat_id": cid, "caption": caption},
                    files={"photo": f},
                    timeout=15,
                )
        except Exception as e:
            print("Photo send error:", e)


def send_tg_doc(filepath, caption=""):
    t, cids = cfg.get("tg_token"), cfg.get("tg_chat_id", "")
    if not t or not cids:
        return
    for cid in [x.strip() for x in cids.split(",") if x.strip()]:
        try:
            with open(filepath, "rb") as f:
                requests.post(
                    f"https://api.telegram.org/bot{t}/sendDocument",
                    data={"chat_id": cid, "caption": caption},
                    files={"document": f},
                    timeout=10,
                )
        except Exception:
            pass


def log(msg, alert=False):
    line = f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
    print(line, flush=True)
    BOT_STATE["logs"].append(line)
    if len(BOT_STATE["logs"]) > 250:
        BOT_STATE["logs"] = BOT_STATE["logs"][-250:]
    try:
        with open(os.path.join(BASE_DIR, "bot_log.txt"), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    if alert:
        send_tg(msg)


def push_to_gsheet(row_dict):
    gs_url = cfg.get("gsheet_url", "").strip()
    if not gs_url:
        return
    try:
        requests.post(gs_url, json=row_dict, timeout=10)
    except Exception as e:
        log(f"⚠️ Google Sheet sync note: {e}")


def record_csv(trade_no, symbol, leg_key, entry_t, entry_p, exit_t, exit_p, reason, pts, lots_used):
    today_str = str(dt.date.today())
    qty = lots_used * LOT_SIZE
    rupees = round(pts * qty, 2)
    fname = os.path.join(BASE_DIR, f"trades_{today_str}.csv")
    exists = os.path.exists(fname)
    try:
        with open(fname, "a", encoding="utf-8", newline="") as f:
            writer = csv.writer(f)
            if not exists:
                writer.writerow([
                    "Date", "Trade No", "Symbol", "Lots", "Qty",
                    "Entry Time", "Entry Price", "Exit Time", "Exit Price",
                    "Reason", "Points", "Rupees"
                ])
            writer.writerow([
                today_str, trade_no, symbol, lots_used, qty,
                entry_t, round(entry_p, 2), exit_t, round(exit_p, 2),
                reason, f"{pts:+.2f}", f"{rupees:+.2f}"
            ])
    except Exception as e:
        log(f"CSV write error: {e}")

    BOT_STATE["trade_history"].append({
        "no": trade_no,
        "leg": leg_key,
        "symbol": symbol,
        "lots": lots_used,
        "qty": qty,
        "entry_time": entry_t,
        "entry": round(entry_p, 2),
        "exit_time": exit_t,
        "exit": round(exit_p, 2),
        "reason": reason,
        "pts": round(pts, 2),
        "rs": rupees,
    })

    payload = {
        "date": today_str,
        "trade_no": trade_no,
        "symbol": symbol,
        "side": "BUY",
        "lots": lots_used,
        "qty": qty,
        "entry_time": entry_t,
        "entry_price": round(entry_p, 2),
        "exit_time": exit_t,
        "exit_price": round(exit_p, 2),
        "reason": reason,
        "points": round(pts, 2),
        "rupees": rupees,
    }
    threading.Thread(target=push_to_gsheet, args=(payload,), daemon=True).start()
    return fname


def send_chart_snapshot(symbol, candle_data, h_val, entry=None, sl=None, tgt=None, caption=""):
    """Exact mplfinance 'charles' style chart snapshot from groww_bot-old.py."""
    try:
        if not candle_data:
            return
        df = pd.DataFrame([c[:5] for c in candle_data], columns=["Date", "Open", "High", "Low", "Close"])
        df["Date"] = pd.to_datetime(df["Date"])
        df.set_index("Date", inplace=True)

        m_val = round(h_val - 12.0, 2)
        l_val = round(h_val - 24.0, 2)
        lines = [h_val, m_val, l_val]
        colors = ["dodgerblue", "gold", "deepskyblue"]
        if entry and sl and tgt:
            lines.extend([entry, tgt, sl])
            colors.extend(["purple", "green", "red"])

        img_path = os.path.join(BASE_DIR, f"{symbol}_snap.png")
        hlines = dict(hlines=lines, colors=colors, linestyle="-.", linewidths=1.5)
        mpf.plot(
            df,
            type="candle",
            style="charles",
            title=f"{symbol} (H:{h_val} | M:{m_val} | L:{l_val})",
            hlines=hlines,
            savefig=img_path,
        )
        send_tg_photo(img_path, caption=caption)
    except Exception as e:
        log(f"Chart snapshot error: {e}")


# ==============================================================================
# 5. GROWW AUTH, MARKET DATA & PORTFOLIO
# ==============================================================================
def login():
    global groww
    if GrowwAPI is None:
        raise RuntimeError("growwapi package is not installed.")
    if not cfg["groww_totp_token"] or not cfg["groww_totp_secret"]:
        raise RuntimeError("GROWW_API_KEY or GROWW_TOTP_SECRET is empty!")
    totp_code = pyotp.TOTP(cfg["groww_totp_secret"]).now()
    access_token = GrowwAPI.get_access_token(api_key=cfg["groww_totp_token"], totp=totp_code)
    groww = GrowwAPI(access_token)
    BOT_STATE["connected"] = True
    mode = "PAPER MODE" if BOT_STATE["paper_mode"] else "LIVE REAL MONEY"
    log(f"✅ Groww Connection Successful! [{mode}]\n🌐 A-R-S NIFTY 50 ALGO TERMINAL active.", alert=True)


def get_scrip_master():
    df = groww.get_all_instruments()
    return df.to_dict("records")


def pick_expiry(master, ref_date):
    expiries = set()
    for item in master:
        if item.get("exchange") == "NSE" and item.get("segment") == "FNO" and item.get("underlying_symbol") == "NIFTY":
            try:
                exp = dt.datetime.strptime(str(item["expiry_date"])[:10], "%Y-%m-%d").date()
                if exp >= ref_date:
                    expiries.add(exp)
            except Exception:
                pass
    sorted_exp = sorted(list(expiries))
    is_expiry_day = (sorted_exp[0] == ref_date)
    return (sorted_exp[1] if is_expiry_day else sorted_exp[0]), is_expiry_day


def get_opt(master, expiry, strike, opt_type):
    exp_str = expiry.strftime("%Y-%m-%d")
    for item in master:
        if (
            item.get("segment") == "FNO"
            and item.get("underlying_symbol") == "NIFTY"
            and str(item.get("expiry_date", "")).startswith(exp_str)
            and item.get("instrument_type") == opt_type
        ):
            if abs(float(item.get("strike_price", 0)) - strike) < 1:
                return {
                    "symbol": item["trading_symbol"],
                    "groww_symbol": item.get("groww_symbol", ""),
                    "exch": "NSE",
                    "segment": "FNO",
                }
    return None


def candles(inst, start_dt, end_dt):
    if not groww or not inst:
        return []
    s_str = start_dt.strftime("%Y-%m-%d %H:%M:%S")
    e_str = end_dt.strftime("%Y-%m-%d %H:%M:%S")
    res = None
    try:
        if hasattr(groww, "get_historical_candles") and inst.get("groww_symbol"):
            res = groww.get_historical_candles(
                exchange=inst["exch"],
                segment=inst.get("segment", "FNO"),
                groww_symbol=inst["groww_symbol"],
                start_time=s_str,
                end_time=e_str,
                candle_interval="1minute",
            )
        else:
            res = groww.get_historical_candle_data(
                trading_symbol=inst["symbol"],
                exchange=inst["exch"],
                segment=inst.get("segment", "FNO"),
                start_time=s_str,
                end_time=e_str,
                interval_in_minutes=1,
            )
    except Exception:
        try:
            res = groww.get_historical_candle_data(
                trading_symbol=inst["symbol"],
                exchange=inst["exch"],
                segment=inst.get("segment", "FNO"),
                start_time=s_str,
                end_time=e_str,
                interval_in_minutes=1,
            )
        except Exception as e2:
            log(f"Candle fetch error ({inst['symbol']}): {e2}")
            return []

    raw_list = []
    if isinstance(res, dict):
        raw_list = res.get("candles") or res.get("payload", {}).get("candles") or []

    out = []
    for r in raw_list:
        t = dt.datetime.fromtimestamp(r[0]) if isinstance(r[0], (int, float)) else dt.datetime.fromisoformat(str(r[0])[:19])
        out.append((t, float(r[1]), float(r[2]), float(r[3]), float(r[4])))
    return out


def update_dashboard_candles(legs, session_date, end_dt=None):
    start_day = dt.datetime.combine(session_date, dt.time(9, 15))
    end_day = end_dt or dt.datetime.now()
    ist_offset = 19800
    for k, leg in legs.items():
        if not leg:
            continue
        c_list = candles(leg, start_day, end_day)
        seen = {}
        for x in c_list:
            ts = int(x[0].timestamp()) + ist_offset
            seen[ts] = {"time": ts, "open": round(x[1], 2), "high": round(x[2], 2), "low": round(x[3], 2), "close": round(x[4], 2)}
        formatted = [seen[key] for key in sorted(seen.keys())]
        if k == "CE":
            BOT_STATE["ce_candles"] = formatted
            if c_list:
                BOT_STATE["ce_ltp"] = round(c_list[-1][4], 2)
        else:
            BOT_STATE["pe_candles"] = formatted
            if c_list:
                BOT_STATE["pe_ltp"] = round(c_list[-1][4], 2)


def update_affordable_lots():
    cash = float(BOT_STATE.get("available_cash") or 0.0)
    ref_prem = max(BOT_STATE.get("ce_ltp", 0.0), BOT_STATE.get("pe_ltp", 0.0), 200.0)
    cost_per_lot = ref_prem * LOT_SIZE
    if cash <= 0 or cost_per_lot <= 0:
        BOT_STATE["max_affordable_lots"] = 0
    else:
        BOT_STATE["max_affordable_lots"] = min(MAX_LOTS, int(cash // cost_per_lot))


def refresh_market_telemetry():
    if not groww:
        return
    try:
        q_nifty = groww.get_quote(exchange=groww.EXCHANGE_NSE, segment=groww.SEGMENT_CASH, trading_symbol="NIFTY")
        if isinstance(q_nifty, dict):
            ohlc = q_nifty.get("ohlc", {})
            ltp = q_nifty.get("last_price") or ohlc.get("close", 0)
            if ltp:
                BOT_STATE["nifty_spot"] = round(float(ltp), 2)
                BOT_STATE["nifty_change"] = round(float(q_nifty.get("day_change", 0)), 2)
                BOT_STATE["nifty_change_pct"] = round(float(q_nifty.get("day_change_perc", 0)), 2)
                BOT_STATE["nifty_high"] = round(float(ohlc.get("high", ltp)), 2)
                BOT_STATE["nifty_low"] = round(float(ohlc.get("low", ltp)), 2)
    except Exception:
        pass

    try:
        q_vix = groww.get_quote(exchange=groww.EXCHANGE_NSE, segment=groww.SEGMENT_CASH, trading_symbol="INDIAVIX")
        if isinstance(q_vix, dict):
            v_ltp = q_vix.get("last_price") or q_vix.get("ohlc", {}).get("close", 0)
            if v_ltp:
                BOT_STATE["vix_spot"] = round(float(v_ltp), 2)
                BOT_STATE["vix_change_pct"] = round(float(q_vix.get("day_change_perc", 0)), 2)
    except Exception:
        pass

    if BOT_STATE["expiry"] != "-" and (BOT_STATE["ce_strike"] or BOT_STATE["pe_strike"]):
        try:
            oc = groww.get_option_chain(exchange=groww.EXCHANGE_NSE, underlying="NIFTY", expiry_date=BOT_STATE["expiry"])
            strikes = oc.get("strikes", {}) if isinstance(oc, dict) else {}
            for leg_k, st_key in [("ce", "ce_strike"), ("pe", "pe_strike")]:
                node = strikes.get(str(int(BOT_STATE[st_key])), {}).get(leg_k.upper(), {})
                if node:
                    g = node.get("greeks", {})
                    if node.get("ltp"):
                        BOT_STATE[f"{leg_k}_ltp"] = round(float(node["ltp"]), 2)
                    BOT_STATE[f"{leg_k}_greeks"] = {
                        "delta": round(float(g.get("delta", 0)), 2),
                        "iv": f"{round(float(g.get('iv', 0)), 1)}%",
                        "oi": f"{int(node.get('open_interest', 0)):,}",
                    }
        except Exception:
            pass
    update_affordable_lots()


def refresh_portfolio():
    if not groww:
        return
    try:
        try:
            margin_res = groww.get_available_margin_details()
            if isinstance(margin_res, dict):
                cash = (
                    margin_res.get("clear_cash")
                    if margin_res.get("clear_cash") is not None else
                    margin_res.get("net_available_margin")
                    if margin_res.get("net_available_margin") is not None else
                    margin_res.get("available_cash")
                )
                if cash is None and isinstance(margin_res.get("fno_margin_details"), dict):
                    cash = margin_res["fno_margin_details"].get("net_available_margin")
                if cash is not None:
                    BOT_STATE["available_cash"] = round(float(cash), 2)
        except Exception:
            pass

        holdings_out = []
        try:
            h_res = groww.get_holdings_for_user()
            raw_holdings = h_res.get("holdings", []) if isinstance(h_res, dict) else (h_res if isinstance(h_res, list) else [])
            for item in raw_holdings:
                qty = float(item.get("quantity", 0))
                avg = float(item.get("average_price", 0))
                ltp = float(item.get("ltp") or item.get("close_price") or avg)
                pnl = round((ltp - avg) * qty, 2)
                holdings_out.append({
                    "symbol": item.get("trading_symbol") or item.get("isin", "UNKNOWN"),
                    "qty": int(qty) if qty.is_integer() else qty,
                    "avg": round(avg, 2),
                    "ltp": round(ltp, 2),
                    "pnl": pnl,
                })
        except Exception:
            pass

        positions_out = []
        try:
            p_res = groww.get_positions_for_user()
            raw_pos = p_res.get("positions", []) if isinstance(p_res, dict) else (p_res if isinstance(p_res, list) else [])
            for item in raw_pos:
                qty = int(float(item.get("net_quantity", item.get("quantity", 0))))
                avg = float(item.get("average_price") or item.get("net_buy_avg_price") or 0)
                ltp = float(item.get("ltp") or avg)
                positions_out.append({
                    "symbol": item.get("trading_symbol", "UNKNOWN"),
                    "qty": qty,
                    "avg": round(avg, 2),
                    "ltp": round(ltp, 2),
                })
        except Exception:
            pass

        BOT_STATE["holdings"] = holdings_out
        BOT_STATE["positions"] = positions_out
        BOT_STATE["portfolio_updated"] = dt.datetime.now().strftime("%H:%M:%S")
        update_affordable_lots()
    except Exception as e:
        log(f"Portfolio refresh error: {e}")


def place(inst, side, otype, qty_override=None, price=0.0, trigger=None):
    qty = qty_override or (BOT_STATE["lots"] * LOT_SIZE)
    if BOT_STATE["paper_mode"]:
        log(f"PAPER {side} {inst['symbol']} qty={qty} {otype} price={price} trigger={trigger}")
        return "PAPER"
    order_type = (
        groww.ORDER_TYPE_STOP_LOSS if otype == "SL"
        else (groww.ORDER_TYPE_LIMIT if otype == "LIMIT" else groww.ORDER_TYPE_MARKET)
    )
    txn_type = groww.TRANSACTION_TYPE_BUY if side == "BUY" else groww.TRANSACTION_TYPE_SELL
    params = {
        "trading_symbol": inst["symbol"],
        "quantity": qty,
        "validity": groww.VALIDITY_DAY,
        "exchange": groww.EXCHANGE_NSE,
        "segment": groww.SEGMENT_FNO,
        "product": groww.PRODUCT_MIS,
        "order_type": order_type,
        "transaction_type": txn_type,
        "price": round(price, 2) if otype != "MARKET" else 0.0,
    }
    if trigger:
        params["trigger_price"] = round(trigger, 2)
    res = groww.place_order(**params)
    return res.get("groww_order_id", "UNKNOWN")


def _clear_active_trade():
    BOT_STATE["active_trade"] = False
    BOT_STATE["order_filled"] = False
    BOT_STATE["active_leg"] = "-"
    BOT_STATE["active_zone"] = "-"
    BOT_STATE["active_symbol"] = "-"
    BOT_STATE["entry_price"] = 0.0
    BOT_STATE["sl_price"] = 0.0
    BOT_STATE["tgt_price"] = 0.0
    BOT_STATE["active_ltp"] = 0.0
    BOT_STATE["active_pts"] = 0.0
    BOT_STATE["trailed_be"] = False
    BOT_STATE["force_square_off"] = False


def execute_triggered_trade(leg_key, zone_name, inst, entry_price, tracker, trade_no, legs, today):
    lots_used = BOT_STATE["lots"]
    sl_pts = float(BOT_STATE["sl_pts"])
    tgt_pts = float(BOT_STATE["tgt_pts"])
    sl = round(entry_price - sl_pts, 2)
    tgt = round(entry_price + tgt_pts, 2)
    trailed_be = False
    entry_dt = dt.datetime.now()
    entry_time = entry_dt.strftime("%H:%M:%S")
    h_val = tracker["H"]

    BOT_STATE["active_trade"] = True
    BOT_STATE["order_filled"] = True
    BOT_STATE["active_leg"] = leg_key
    BOT_STATE["active_zone"] = zone_name
    BOT_STATE["active_symbol"] = inst["symbol"]
    BOT_STATE["entry_price"] = entry_price
    BOT_STATE["sl_price"] = sl
    BOT_STATE["tgt_price"] = tgt
    BOT_STATE["active_ltp"] = entry_price
    BOT_STATE["active_pts"] = 0.0
    BOT_STATE["trailed_be"] = False
    BOT_STATE["force_square_off"] = False

    place(inst, "BUY", "LIMIT", qty_override=lots_used * LOT_SIZE, price=round(entry_price + 0.5, 2))
    add_chart_marker(leg_key, entry_dt, "belowBar", "#bdf56e", "arrowUp", f"BUY @ {entry_price}")
    push_event("entry", f"BUY {leg_key} [{zone_name}] @ {entry_price} | TGT {tgt} | SL {sl}")
    log(
        f"🟢 [{leg_key}] ENTRY TRIGGERED [{zone_name}]: {inst['symbol']} @ {entry_price} | TGT (+{tgt_pts}): {tgt} | SL (-{sl_pts}): {sl}",
        alert=True,
    )
    c_today = candles(inst, dt.datetime.combine(today, dt.time(9, 15)), dt.datetime.now())
    send_chart_snapshot(
        inst["symbol"],
        c_today,
        h_val,
        entry_price,
        sl,
        tgt,
        caption=f"🟢 [{leg_key}] BUY TRIGGERED [{zone_name}]: {inst['symbol']}\n🔵 Entry: {entry_price} | 🟢 TGT (+{tgt_pts}): {tgt} | 🔴 SL (-{sl_pts}): {sl}",
    )

    while dt.datetime.now().time() < HARD_EXIT_TIME:
        if BOT_STATE["force_square_off"]:
            place(inst, "SELL", "MARKET", qty_override=lots_used * LOT_SIZE)
            exit_p = BOT_STATE["active_ltp"] or entry_price
            pts = round(exit_p - entry_price, 2)
            add_chart_marker(leg_key, dt.datetime.now(), "aboveBar", "#f59e0b", "arrowDown", f"SQ-OFF @ {exit_p}")
            push_event("sl", f"MANUAL EXIT {leg_key} @ {exit_p} ({pts:+.2f} pts)")
            log(f"🛑 [{leg_key}] MANUAL SQUARE OFF: {inst['symbol']} @ {exit_p} ({pts:+.2f} pts)", alert=True)
            record_csv(trade_no, inst["symbol"], leg_key, entry_time, entry_price, dt.datetime.now().strftime("%H:%M:%S"), exit_p, "MANUAL EXIT", pts, lots_used)
            _clear_active_trade()
            return pts, "MANUAL"

        time.sleep(8)
        update_dashboard_candles(legs, today)
        refresh_market_telemetry()
        refresh_portfolio()

        cur_ltp = BOT_STATE["ce_ltp"] if leg_key == "CE" else BOT_STATE["pe_ltp"]
        now = dt.datetime.now().replace(second=0, microsecond=0)
        c = candles(inst, now - dt.timedelta(minutes=1), now)

        hi = max(c[-1][2], cur_ltp) if c else cur_ltp
        lo = min(c[-1][3], cur_ltp) if c and cur_ltp > 0 else (c[-1][3] if c else cur_ltp)
        cl = cur_ltp if cur_ltp > 0 else (c[-1][4] if c else entry_price)
        BOT_STATE["active_ltp"] = cl
        BOT_STATE["active_pts"] = round(cl - entry_price, 2)

        if BOT_STATE["filters"].get("trail_be") and not trailed_be and hi >= entry_price + TRAIL_TRIGGER_PTS:
            sl = round(entry_price + TRAIL_LOCK_PTS, 2)
            BOT_STATE["sl_price"] = sl
            BOT_STATE["trailed_be"] = True
            trailed_be = True
            push_event("trail", f"Trailing SL locked at {sl} (+{TRAIL_LOCK_PTS})")
            log(f"🛡️ [{leg_key}] SL trailed to Entry+{TRAIL_LOCK_PTS} ({sl}) after +{TRAIL_TRIGGER_PTS} pts.", alert=True)

        if lo > 0 and lo <= sl:
            place(inst, "SELL", "MARKET", qty_override=lots_used * LOT_SIZE)
            c_now = candles(inst, dt.datetime.combine(today, dt.time(9, 15)), dt.datetime.now())
            pts = round(sl - entry_price, 2)
            lbl = "TRAIL SL HIT" if trailed_be else "SL HIT"
            add_chart_marker(leg_key, dt.datetime.now(), "aboveBar", "#f87171", "arrowDown", f"SL @ {sl}")
            push_event("sl", f"{lbl} {leg_key} @ {sl} ({pts:+.2f} pts)")
            log(f"🔴 [{leg_key}] {lbl} [{zone_name}]: {inst['symbol']} @ {sl} ({pts:+.2f} pts)", alert=True)
            send_chart_snapshot(inst["symbol"], c_now, h_val, entry_price, sl, tgt, caption=f"🔴 [{leg_key}] {lbl} [{zone_name}]: {inst['symbol']} ({pts:+.2f} pts)")
            record_csv(trade_no, inst["symbol"], leg_key, entry_time, entry_price, dt.datetime.now().strftime("%H:%M:%S"), sl, lbl, pts, lots_used)
            _clear_active_trade()
            return pts, "SL"

        if hi >= tgt:
            place(inst, "SELL", "LIMIT", qty_override=lots_used * LOT_SIZE, price=tgt)
            c_now = candles(inst, dt.datetime.combine(today, dt.time(9, 15)), dt.datetime.now())
            add_chart_marker(leg_key, dt.datetime.now(), "aboveBar", "#34d399", "arrowDown", f"TGT @ {tgt}")
            push_event("target", f"TARGET HIT {leg_key} @ {tgt} (+{tgt_pts} pts)")
            log(f"✅ [{leg_key}] TARGET HIT [{zone_name}]: {inst['symbol']} @ {tgt} (+{tgt_pts} pts)", alert=True)
            send_chart_snapshot(inst["symbol"], c_now, h_val, entry_price, sl, tgt, caption=f"✅ [{leg_key}] TARGET HIT [{zone_name}]: {inst['symbol']} (+{tgt_pts} pts)")
            record_csv(trade_no, inst["symbol"], leg_key, entry_time, entry_price, dt.datetime.now().strftime("%H:%M:%S"), tgt, "TARGET HIT", tgt_pts, lots_used)
            _clear_active_trade()
            return tgt_pts, "TGT"

    exit_p = BOT_STATE["active_ltp"] or entry_price
    pts = round(exit_p - entry_price, 2)
    place(inst, "SELL", "MARKET", qty_override=lots_used * LOT_SIZE)
    add_chart_marker(leg_key, dt.datetime.now(), "aboveBar", "#fbbf24", "arrowDown", f"TIME @ {exit_p}")
    log(f"⏰ [{leg_key}] 3:18 PM TIME EXIT: {inst['symbol']} @ {exit_p} ({pts:+.2f} pts)", alert=True)
    record_csv(trade_no, inst["symbol"], leg_key, entry_time, entry_price, dt.datetime.now().strftime("%H:%M:%S"), exit_p, "TIME EXIT", pts, lots_used)
    _clear_active_trade()
    return pts, "TIME"


def load_last_session_preview():
    try:
        log("🔄 Loading last trading session candles & H/M/L levels for preview...")
        nifty = {"symbol": "NIFTY", "groww_symbol": "NSE-NIFTY", "exch": "NSE", "segment": "CASH"}
        last_session = None
        close_928 = 0.0

        for days_back in range(0, 7):
            candidate = dt.date.today() - dt.timedelta(days=days_back)
            if candidate.weekday() >= 5:
                continue
            if days_back == 0 and dt.datetime.now().time() < TRADE_START_TIME:
                continue
            day_candles = candles(nifty, dt.datetime.combine(candidate, dt.time(9, 15)), dt.datetime.combine(candidate, dt.time(15, 30)))
            if day_candles:
                last_session = candidate
                match_928 = [x for x in day_candles if x[0].hour == 9 and x[0].minute == 28]
                close_928 = match_928[0][4] if match_928 else day_candles[min(13, len(day_candles) - 1)][4]
                break

        if not last_session:
            return

        master = get_scrip_master()
        atm = round(close_928 / 50) * 50
        ce_strike, pe_strike = atm - ITM_OFFSET, atm + ITM_OFFSET
        expiry, is_exp = pick_expiry(master, last_session)
        legs = {"CE": get_opt(master, expiry, ce_strike, "CE"), "PE": get_opt(master, expiry, pe_strike, "PE")}

        BOT_STATE["preview_mode"] = True
        BOT_STATE["preview_date"] = last_session.strftime("%Y-%m-%d (%a)")
        BOT_STATE["expiry"] = expiry.strftime("%Y-%m-%d")
        BOT_STATE["is_expiry_day"] = is_exp
        BOT_STATE["ce_strike"] = ce_strike
        BOT_STATE["pe_strike"] = pe_strike
        if legs["CE"]:
            BOT_STATE["ce_symbol"] = legs["CE"]["symbol"]
        if legs["PE"]:
            BOT_STATE["pe_symbol"] = legs["PE"]["symbol"]

        update_dashboard_candles(legs, last_session, end_dt=dt.datetime.combine(last_session, dt.time(15, 30)))
        for k, leg in legs.items():
            if not leg:
                continue
            c = candles(leg, dt.datetime.combine(last_session, START_RANGE), dt.datetime.combine(last_session, END_RANGE) + dt.timedelta(minutes=1))
            if c:
                h_val = round(max(x[2] for x in c), 2)
                tr = make_leg_tracker(h_val)
                lk = k.lower()
                BOT_STATE[f"{lk}_grid"] = tracker_to_grid(tr)
                BOT_STATE[f"{lk}_zone_bounds"] = f"{tr['zone_low']}..{tr['zone_high']}"
                update_leg_display_hints(k, tr, c[-1])
        refresh_market_telemetry()
    except Exception as e:
        log(f"Last session preview note: {e}")


def keep_alive_off_hours(status_label, notice_text, banner_type="closed"):
    BOT_STATE["status"] = status_label
    BOT_STATE["banner_type"] = banner_type
    BOT_STATE["banner_text"] = notice_text
    log(f"ℹ️ {notice_text}", alert=True)
    load_last_session_preview()
    while True:
        refresh_market_telemetry()
        refresh_portfolio()
        time.sleep(60)


def _emergency_cleanup():
    if BOT_STATE.get("active_trade"):
        log("⚠️ Process exiting with active position — check orders/positions.")


atexit.register(_emergency_cleanup)


# ==============================================================================
# 6. FLASK WEB SERVER & MATTE OBSIDIAN + LIME-MINT UI (v5)
# ==============================================================================
app = Flask(__name__)


def check_auth(username, password):
    return username == cfg["web_user"] and password == cfg["web_pass"]


def requires_auth(f):
    from functools import wraps
    @wraps(f)
    def decorated(*args, **kwargs):
        auth = request.authorization
        if not auth or not check_auth(auth.username, auth.password):
            return Response(
                "Access Denied — Please enter your A-R-S Terminal credentials.",
                401,
                {"WWW-Authenticate": 'Basic realm="A-R-S Nifty 50 Algo Terminal"'},
            )
        return f(*args, **kwargs)
    return decorated


ARS_LOGO_SVG = """<svg viewBox="0 0 180 120" fill="none" xmlns="http://www.w3.org/2000/svg" class="w-full h-full">
  <defs>
    <linearGradient id="arsGrad" x1="0%" y1="100%" x2="100%" y2="0%">
      <stop offset="0%" stop-color="#8b5cf6"/>
      <stop offset="55%" stop-color="#6366f1"/>
      <stop offset="100%" stop-color="#2dd4bf"/>
    </linearGradient>
    <linearGradient id="barGrad" x1="0%" y1="100%" x2="0%" y2="0%">
      <stop offset="0%" stop-color="#6366f1" stop-opacity="0.35"/>
      <stop offset="100%" stop-color="#2dd4bf"/>
    </linearGradient>
  </defs>
  <rect x="68" y="32" width="11" height="24" rx="2" fill="url(#barGrad)"/>
  <rect x="86" y="20" width="11" height="36" rx="2" fill="url(#barGrad)"/>
  <rect x="104" y="27" width="11" height="29" rx="2" fill="url(#barGrad)"/>
  <rect x="122" y="14" width="11" height="42" rx="2" fill="url(#barGrad)"/>
  <rect x="140" y="6" width="11" height="50" rx="2" fill="url(#barGrad)"/>
  <text x="10" y="96" font-family="Inter, system-ui, sans-serif" font-weight="900" font-size="64" letter-spacing="-3" fill="url(#arsGrad)">ARS</text>
  <path d="M16 108 L44 78 L64 84 L86 58 L112 64 L164 10" stroke="#a855f7" stroke-width="6" stroke-linecap="round" stroke-linejoin="round"/>
  <path d="M16 108 L44 78 L64 84 L86 58 L112 64 L164 10" stroke="#2dd4bf" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"/>
  <polygon points="168,5 151,10 163,22" fill="#a855f7"/>
  <circle cx="44" cy="78" r="5" fill="#0e1310" stroke="#38bdf8" stroke-width="3"/>
  <circle cx="64" cy="84" r="5" fill="#0e1310" stroke="#38bdf8" stroke-width="3"/>
  <circle cx="86" cy="58" r="5" fill="#0e1310" stroke="#2dd4bf" stroke-width="3"/>
  <circle cx="112" cy="64" r="5" fill="#0e1310" stroke="#2dd4bf" stroke-width="3"/>
</svg>"""


@app.route("/logo-asset")
def logo_asset():
    for fn in ("logo.png", "logo.jpg", "logo.jpeg", "logo.svg"):
        p = os.path.join(BASE_DIR, fn)
        if os.path.exists(p):
            return send_file(p)
    return Response(ARS_LOGO_SVG, mimetype="image/svg+xml")


@app.route("/api/state")
@requires_auth
def api_state():
    payload = dict(BOT_STATE)
    payload["server_ist"] = dt.datetime.now().strftime("%I:%M:%S %p")
    return jsonify(payload)


@app.route("/api/control", methods=["POST"])
@requires_auth
def api_control():
    global LOTS, TGT_PTS, SL_PTS, PAPER_MODE
    data = request.get_json(silent=True) or {}
    action = data.get("action")

    with STATE_LOCK:
        if action == "set_direction":
            val = data.get("mode", "AUTO")
            if val in ("AUTO", "CE", "PE"):
                BOT_STATE["direction_mode"] = val
                log(f"🧭 Direction Mode switched to {val}")

        elif action == "toggle_pause":
            BOT_STATE["paused"] = not BOT_STATE["paused"]
            state_str = "PAUSED" if BOT_STATE["paused"] else "RESUMED"
            log(f"⏯️ Algo entries {state_str} via Web Terminal.")

        elif action == "square_off":
            if BOT_STATE["active_trade"]:
                BOT_STATE["force_square_off"] = True
                log("🛑 Emergency Square-Off requested from Web Terminal!", alert=True)
            else:
                return jsonify({"ok": False, "msg": "No active trade open to square off."})

        elif action == "toggle_paper":
            if BOT_STATE["active_trade"]:
                return jsonify({"ok": False, "msg": "Cannot switch Paper/Live while a trade is open!"})
            target_paper = bool(data.get("paper_mode", True))
            PAPER_MODE = target_paper
            BOT_STATE["paper_mode"] = target_paper
            lbl = "PAPER MODE" if target_paper else "LIVE REAL MONEY"
            log(f"🛡️ Switched Execution Mode to [{lbl}] from Web Dashboard.", alert=True)

        elif action == "set_lots":
            try:
                req_lots = int(data.get("lots", 1))
            except Exception:
                return jsonify({"ok": False, "msg": "Invalid lot number."})
            if req_lots < 1 or req_lots > MAX_LOTS:
                return jsonify({"ok": False, "msg": f"Lots must be between 1 and {MAX_LOTS}."})
            update_affordable_lots()
            max_aff = BOT_STATE["max_affordable_lots"]
            if not BOT_STATE["paper_mode"] and max_aff > 0 and req_lots > max_aff:
                return jsonify({
                    "ok": False,
                    "msg": f"Insufficient Groww Margin (₹{BOT_STATE['available_cash']:,.2f}). Max affordable: {max_aff} Lot(s).",
                })
            LOTS = req_lots
            BOT_STATE["lots"] = req_lots
            log(f"📦 Lot Size updated to {req_lots} Lot(s) ({req_lots * LOT_SIZE} Qty).")

        elif action == "set_risk":
            try:
                new_tgt = round(float(data.get("tgt_pts", BOT_STATE["tgt_pts"])), 1)
                new_sl = round(float(data.get("sl_pts", BOT_STATE["sl_pts"])), 1)
                if not (3.0 <= new_tgt <= 100.0 and 3.0 <= new_sl <= 100.0):
                    return jsonify({"ok": False, "msg": "TGT and SL must be between 3 and 100 pts."})
                TGT_PTS, SL_PTS = new_tgt, new_sl
                BOT_STATE["tgt_pts"] = new_tgt
                BOT_STATE["sl_pts"] = new_sl
                log(f"⚙️ Risk parameters updated: Target = +{new_tgt} pts | SL = -{new_sl} pts.")
            except Exception:
                return jsonify({"ok": False, "msg": "Invalid Target/SL numeric input."})

        elif action == "toggle_filter":
            fk = data.get("key")
            if fk in BOT_STATE["filters"]:
                BOT_STATE["filters"][fk] = not BOT_STATE["filters"][fk]
                st = "ON" if BOT_STATE["filters"][fk] else "OFF"
                log(f"🎛️ Optional Filter [{fk}] turned {st}.")

        elif action == "quick_buy":
            leg_req = data.get("leg")
            if BOT_STATE["active_trade"]:
                return jsonify({"ok": False, "msg": "A trade is already active!"})
            if leg_req not in ("CE", "PE") or not ACTIVE_INSTRUMENTS.get(leg_req):
                return jsonify({"ok": False, "msg": f"{leg_req} contract is not active yet (Wait for 9:30 AM)."})
            BOT_STATE["manual_buy_leg"] = leg_req
            log(f"⚡ 1-Click Quick Buy queued for {leg_req}!", alert=True)

        elif action == "refresh_portfolio":
            threading.Thread(target=refresh_portfolio, daemon=True).start()

    return jsonify({"ok": True, "state": BOT_STATE})


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no" />
  <meta name="theme-color" content="#0b0f0c" />
  <meta name="apple-mobile-web-app-capable" content="yes" />
  <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent" />
  <meta name="apple-mobile-web-app-title" content="ARS Algo" />
  <link rel="icon" type="image/svg+xml" href="/logo-asset" />
  <link rel="apple-touch-icon" href="/logo-asset" />
  <title>A-R-S NIFTY 50 ALGO TERMINAL</title>
  <script src="https://cdn.tailwindcss.com"></script>
  <script src="https://unpkg.com/lightweight-charts@4.2.0/dist/lightweight-charts.standalone.production.js"></script>
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&family=JetBrains+Mono:wght@500;700&display=swap" rel="stylesheet">
  <style>
    :root {
      --bg-obsidian: #0b0f0c;
      --bg-sidebar: #0e1310;
      --bg-card: #131a15;
      --bg-tile: #161f19;
      --border-obs: #212e25;
      --lime-mint: #bdf56e;
    }
    body {
      font-family: 'Inter', system-ui, sans-serif;
      background-color: var(--bg-obsidian);
      color: #e2e8f0;
      overflow-x: hidden;
    }
    .mono { font-family: 'JetBrains Mono', monospace; }
    .obs-card { background: var(--bg-card); border: 1px solid var(--border-obs); border-radius: 14px; }
    .obs-tile { background: var(--bg-tile); border: 1px solid var(--border-obs); border-radius: 14px; transition: all 0.18s ease; }
    .obs-tile:hover { border-color: #364d3c; }
    .obs-tile.active-lime {
      background: linear-gradient(145deg, #c6f87e 0%, #a5eb4b 100%);
      color: #0b120c;
      border-color: #d6fb9f;
      box-shadow: 0 0 24px rgba(189, 245, 110, 0.22);
    }
    .lime-btn { background: var(--lime-mint); color: #0b120c; font-weight: 700; transition: all 0.15s ease; }
    .lime-btn:hover { filter: brightness(1.06); }
    .nav-item.active { background: #1a261d; color: var(--lime-mint); border-left: 3px solid var(--lime-mint); }
    ::-webkit-scrollbar { width: 6px; height: 6px; }
    ::-webkit-scrollbar-track { background: #0b0f0c; }
    ::-webkit-scrollbar-thumb { background: #243328; border-radius: 3px; }
  </style>
</head>
<body class="min-h-screen flex flex-col lg:flex-row pb-20 lg:pb-0">

  <!-- LEFT SIDEBAR (DESKTOP WORKSPACE) -->
  <aside class="hidden lg:flex lg:flex-col lg:w-60 bg-[#0e1310] border-r border-[#1e2a22] shrink-0 justify-between sticky top-0 h-screen">
    <div>
      <div class="p-4 flex items-center gap-3 border-b border-[#1e2a22]">
        <img src="/logo-asset" alt="ARS" class="w-12 h-9 object-contain rounded" />
        <div>
          <div class="font-extrabold text-white tracking-tight text-base leading-none">ARS</div>
          <div class="text-[10px] tracking-widest text-[#8fa395] uppercase mt-1">H-6..H+6 ZONE</div>
        </div>
      </div>
      <div class="px-3 pt-4 pb-1 text-[10px] font-semibold uppercase tracking-widest text-[#63786a]">Workspace</div>
      <nav class="space-y-1 px-2 text-sm font-medium">
        <button onclick="scrollToSection('sec-top')" id="nav-top" class="nav-item active w-full flex items-center gap-3 px-3 py-2.5 rounded-lg text-left text-slate-300 hover:bg-[#151e18]">
          <span>⊞</span><span>Dashboard</span>
        </button>
        <button onclick="scrollToSection('sec-charts')" id="nav-charts" class="nav-item w-full flex items-center gap-3 px-3 py-2.5 rounded-lg text-left text-slate-300 hover:bg-[#151e18]">
          <span>📈</span><span>CE / PE Charts</span>
        </button>
        <button onclick="scrollToSection('sec-filters')" id="nav-filters" class="nav-item w-full flex items-center gap-3 px-3 py-2.5 rounded-lg text-left text-slate-300 hover:bg-[#151e18]">
          <span>🎛️</span><span>Strategy Filters</span>
        </button>
        <button onclick="togglePortfolio(true)" class="nav-item w-full flex items-center justify-between px-3 py-2.5 rounded-lg text-left text-slate-300 hover:bg-[#151e18]">
          <span class="flex items-center gap-3"><span>💼</span><span>Portfolio</span></span>
          <span id="side-hold-cnt" class="text-[11px] px-1.5 py-0.5 rounded bg-[#1d2a20] text-[#bdf56e] mono">0</span>
        </button>
        <button onclick="openLogsTab()" id="nav-logs" class="nav-item w-full flex items-center gap-3 px-3 py-2.5 rounded-lg text-left text-slate-300 hover:bg-[#151e18]">
          <span>📟</span><span>Live System Logs</span>
        </button>
      </nav>
    </div>

    <div class="p-4 border-t border-[#1e2a22] space-y-1.5 text-xs">
      <div class="flex items-center gap-2">
        <span id="conn-dot" class="w-2.5 h-2.5 rounded-full bg-emerald-400 animate-pulse"></span>
        <span id="conn-txt" class="text-slate-300 font-medium">Groww API Connected</span>
      </div>
      <div class="text-[#8fa395] mono text-[11px]" id="sidebar-clock">🕒 --:--:-- IST</div>
    </div>
  </aside>

  <!-- MAIN CONTENT AREA -->
  <div class="flex-1 flex flex-col min-w-0" id="sec-top">

    <!-- STICKY TOP HEADER -->
    <header class="sticky top-0 z-30 bg-[#0e1310]/95 backdrop-blur border-b border-[#1e2a22] px-3 sm:px-6 py-2.5">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="flex items-center gap-2.5">
          <img src="/logo-asset" alt="ARS" class="w-9 h-7 object-contain lg:hidden" />
          <div>
            <div class="flex items-center gap-2">
              <h1 class="text-sm sm:text-lg font-extrabold tracking-tight text-white">A-R-S NIFTY 50 ALGO TERMINAL</h1>
              <span id="hdr-mode-badge" class="text-[10px] font-bold px-2 py-0.5 rounded uppercase tracking-wider bg-amber-500/20 text-amber-300 border border-amber-500/30">PAPER MODE</span>
            </div>
            <div id="hdr-substatus" class="text-[11px] text-[#8fa395] truncate max-w-[240px] sm:max-w-md">Initializing...</div>
          </div>
        </div>

        <div class="flex items-center gap-2 sm:gap-3 flex-wrap">
          <div class="obs-card px-2.5 py-1.5 flex items-center gap-3 text-xs">
            <div>
              <div class="text-[9px] uppercase text-[#7f9486]">Nifty 50 Spot</div>
              <div class="mono font-bold text-white"><span id="nifty-val">--</span> <span id="nifty-chg" class="text-[11px] text-emerald-400"></span></div>
            </div>
            <div class="h-6 w-px bg-[#212e25]"></div>
            <div class="hidden sm:block">
              <div class="text-[9px] uppercase text-[#7f9486]">India VIX</div>
              <div class="mono font-bold text-white"><span id="vix-val">--</span> <span id="vix-chg" class="text-[11px] text-slate-400"></span></div>
            </div>
            <div class="hidden sm:block h-6 w-px bg-[#212e25]"></div>
            <div>
              <div class="text-[9px] uppercase text-[#7f9486]">Live IST</div>
              <div id="top-clock" class="mono font-bold text-[#bdf56e]">--:--:--</div>
            </div>
          </div>

          <div class="hidden md:flex items-center bg-[#151e18] p-1 rounded-xl border border-[#233227] text-xs font-bold">
            <button id="pill-paper" onclick="requestPaperSwitch(true)" class="px-3 py-1 rounded-lg bg-[#bdf56e] text-[#0b120c] transition">PAPER</button>
            <button id="pill-live" onclick="requestPaperSwitch(false)" class="px-3 py-1 rounded-lg text-slate-400 hover:text-white transition">LIVE REAL</button>
          </div>

          <button onclick="toggleSound()" id="btn-sound" class="obs-card px-2.5 py-2 text-xs font-semibold text-slate-200 hover:border-[#bdf56e]/50" title="Toggle Audio Alerts">🔔</button>
          <button onclick="togglePortfolio(true)" class="obs-card px-3 py-2 text-xs font-semibold text-slate-200 hover:border-[#bdf56e]/50 flex items-center gap-1.5">
            <span>💼</span><span class="hidden sm:inline">Portfolio</span>
            <span id="hdr-hold-cnt" class="px-1.5 py-0.2 rounded bg-[#1f2d23] text-[#bdf56e] mono text-[10px]">0</span>
          </button>
        </div>
      </div>
    </header>

    <!-- DYNAMIC COLOR-CODED NOTIFICATION BANNER -->
    <div id="alert-banner" class="mx-3 sm:mx-6 mt-3 px-4 py-2.5 rounded-xl border text-xs sm:text-sm font-medium flex items-center justify-between gap-2 bg-[#131d16] border-[#25392b] text-slate-200">
      <div class="flex items-center gap-2">
        <span id="banner-icon">📡</span>
        <span id="banner-msg">Connecting to Groww Trading API...</span>
      </div>
      <span id="expiry-badge" class="mono text-[11px] px-2 py-0.5 rounded bg-black/30 text-slate-300 shrink-0">EXP: -</span>
    </div>

    <!-- 6-TILE ACTION ROW -->
    <section class="px-3 sm:px-6 mt-3 grid grid-cols-2 sm:grid-cols-3 xl:grid-cols-6 gap-2.5">
      <button onclick="setDirection('AUTO')" id="tile-AUTO" class="obs-tile active-lime p-3 text-left min-h-[58px] flex items-center gap-2.5">
        <span class="text-lg">⚡</span>
        <div><div class="text-xs font-extrabold leading-tight">AUTO</div><div class="text-[10px] opacity-80">CE then PE</div></div>
      </button>

      <button onclick="setDirection('CE')" id="tile-CE" class="obs-tile p-3 text-left min-h-[58px] flex items-center gap-2.5">
        <span class="text-lg text-emerald-400">📈</span>
        <div><div class="text-xs font-bold leading-tight">CALL (CE)</div><div class="text-[10px] text-slate-400">CE Leg Only</div></div>
      </button>

      <button onclick="setDirection('PE')" id="tile-PE" class="obs-tile p-3 text-left min-h-[58px] flex items-center gap-2.5">
        <span class="text-lg text-rose-400">📉</span>
        <div><div class="text-xs font-bold leading-tight">PUT (PE)</div><div class="text-[10px] text-slate-400">PE Leg Only</div></div>
      </button>

      <button onclick="requestPaperSwitch(!currentPaperMode)" id="tile-mode" class="obs-tile p-3 text-left min-h-[58px] flex items-center justify-between">
        <div class="flex items-center gap-2">
          <span class="text-lg">🛡️</span>
          <div><div id="tile-mode-lbl" class="text-xs font-bold">Paper Mode</div><div class="text-[10px] text-slate-400">Tap to switch</div></div>
        </div>
        <div id="mode-dot" class="w-3 h-3 rounded-full bg-amber-400"></div>
      </button>

      <button onclick="sendControl({action:'toggle_pause'})" id="tile-pause" class="obs-tile p-3 text-left min-h-[58px] flex items-center gap-2.5">
        <span id="pause-icon" class="text-lg">⏸</span>
        <div><div id="pause-lbl" class="text-xs font-bold">Pause</div><div class="text-[10px] text-slate-400">Spacebar</div></div>
      </button>

      <button onclick="confirmSquareOff()" class="obs-tile p-3 text-left min-h-[58px] flex items-center gap-2.5 border-rose-900/60 bg-rose-950/20 hover:bg-rose-900/30">
        <span class="text-lg">🛑</span>
        <div><div class="text-xs font-bold text-rose-300">Square Off</div><div class="text-[10px] text-rose-400/80">Emergency Exit</div></div>
      </button>
    </section>

    <!-- 4 CORE KPI & CONTROL CARDS -->
    <section class="px-3 sm:px-6 mt-3 grid grid-cols-1 md:grid-cols-2 xl:grid-cols-4 gap-3">

      <!-- Card 1: Net Day PnL -->
      <div class="obs-card p-4 flex flex-col justify-between">
        <div class="flex justify-between items-center">
          <span class="text-[11px] font-semibold uppercase tracking-wider text-[#8fa395]">Net Day PnL</span>
          <span id="trades-badge" class="text-[11px] mono text-slate-400">Trades: 0</span>
        </div>
        <div class="my-2">
          <div id="pnl-pts" class="text-2xl sm:text-3xl font-extrabold mono text-emerald-400">+0.00 pts</div>
          <div id="pnl-rs" class="text-sm mono text-slate-300 mt-0.5">(₹0.00)</div>
        </div>
        <div>
          <div class="w-full h-2 bg-[#1c261f] rounded-full overflow-hidden">
            <div id="pnl-bar" class="h-full bg-[#bdf56e] transition-all duration-300" style="width: 50%"></div>
          </div>
          <div class="flex justify-between text-[10px] mono mt-1.5">
            <span class="text-rose-400">Max SL -60 pts</span>
            <span class="text-emerald-400">Target +60 pts</span>
          </div>
        </div>
      </div>

      <!-- Card 2: Active Trade R:R + Quick Buy -->
      <div class="obs-card p-4 flex flex-col justify-between">
        <div class="flex justify-between items-center">
          <span class="text-[11px] font-semibold uppercase tracking-wider text-[#8fa395]">Active Trade & Quick Scalp</span>
          <span id="trail-badge" class="hidden text-[10px] px-1.5 py-0.5 rounded bg-emerald-500/20 text-emerald-300 font-bold">TRAILED BE</span>
        </div>
        <div class="my-2">
          <div id="active-title" class="text-xl font-extrabold mono text-white">IDLE</div>
          <div id="active-sub" class="text-xs text-[#8fa395] mt-0.5">Fixed Zone [H-6..H+6] Reversal</div>
        </div>
        <div id="rr-box" class="mb-2">
          <div class="w-full h-2 bg-[#1c261f] rounded-full overflow-hidden relative">
            <div id="rr-bar" class="h-full bg-emerald-400 transition-all duration-300" style="width: 0%"></div>
          </div>
          <div class="flex justify-between text-[10px] mono mt-1 text-slate-400">
            <span id="rr-sl" class="text-rose-400">SL: -</span>
            <span id="rr-ent" class="text-slate-200">ENT: -</span>
            <span id="rr-tgt" class="text-emerald-400">TGT: -</span>
          </div>
        </div>
        <div class="grid grid-cols-2 gap-2 pt-1 border-t border-[#1e2a22]">
          <button onclick="quickBuy('CE')" class="py-1.5 px-2 rounded-lg bg-emerald-500/15 hover:bg-emerald-500/25 border border-emerald-500/30 text-emerald-300 text-xs font-bold transition min-h-[36px]">⚡ Quick Buy CE</button>
          <button onclick="quickBuy('PE')" class="py-1.5 px-2 rounded-lg bg-rose-500/15 hover:bg-rose-500/25 border border-rose-500/30 text-rose-300 text-xs font-bold transition min-h-[36px]">⚡ Quick Buy PE</button>
        </div>
      </div>

      <!-- Card 3: Fixed Entry Zone & Reference Grid -->
      <div class="obs-card p-4 flex flex-col justify-between">
        <div class="flex justify-between items-center">
          <span class="text-[11px] font-semibold uppercase tracking-wider text-[#8fa395]">Next Entry Zone</span>
          <span id="zone-tag" class="text-[10px] mono text-[#bdf56e]">[H-6 .. H+6]</span>
        </div>
        <div class="my-2 space-y-1.5">
          <div id="next-ce-pill" class="px-2.5 py-1 rounded-lg bg-[#bdf56e] text-[#0b120c] font-extrabold text-xs mono inline-block">CE: Waiting...</div>
          <div id="next-pe-pill" class="text-xs mono text-slate-300 block">PE: Waiting...</div>
        </div>
        <div>
          <div class="text-[10px] text-[#8fa395] mb-1">Reference Levels (CE)</div>
          <div class="grid grid-cols-5 gap-1 text-center mono text-[10px]">
            <div class="bg-[#18221b] p-1 rounded border border-[#233227]"><div class="text-[#8fa395]">H+6</div><div id="g-p6" class="font-bold text-[#bdf56e]">-</div></div>
            <div class="bg-[#18221b] p-1 rounded border border-[#233227]"><div class="text-[#8fa395]">H</div><div id="g-hi" class="font-bold text-sky-400">-</div></div>
            <div class="bg-[#18221b] p-1 rounded border border-[#233227]"><div class="text-[#8fa395]">H-6</div><div id="g-m6" class="font-bold text-slate-200">-</div></div>
            <div class="bg-[#18221b] p-1 rounded border border-[#233227]"><div class="text-[#8fa395]">M</div><div id="g-m12" class="font-bold text-amber-300">-</div></div>
            <div class="bg-[#18221b] p-1 rounded border border-[#233227]"><div class="text-[#8fa395]">L</div><div id="g-m24" class="font-bold text-sky-400">-</div></div>
          </div>
        </div>
      </div>

      <!-- Card 4: Balance-Checked 1-50 Lot Control + Live SL/TGT Adjuster -->
      <div class="obs-card p-4 flex flex-col justify-between">
        <div class="flex justify-between items-center">
          <span class="text-[11px] font-semibold uppercase tracking-wider text-[#8fa395]">Lot & Risk Control</span>
          <span id="max-lot-lbl" class="text-[10px] mono text-[#bdf56e]">Max: 1 Lot</span>
        </div>
        <div class="my-1">
          <div class="text-[10px] text-[#8fa395]">Groww Available Margin</div>
          <div id="cash-val" class="text-xl font-extrabold mono text-white">₹0.00</div>
        </div>
        <div class="flex items-center justify-between gap-1.5 bg-[#0e1310] p-1.5 rounded-xl border border-[#212e25]">
          <span id="lot-qty-lbl" class="text-[11px] mono font-bold text-slate-200 pl-1">1 Lot (65)</span>
          <div class="flex items-center gap-1">
            <button onclick="stepLots(-1)" class="w-7 h-7 rounded-lg bg-[#1a241d] text-white font-bold">-</button>
            <input id="lots-input" type="number" min="1" max="50" value="1" class="w-11 h-7 text-center mono text-xs font-bold bg-[#0b0f0c] border border-[#26352b] rounded-lg text-white" />
            <button onclick="stepLots(1)" class="w-7 h-7 rounded-lg bg-[#1a241d] text-white font-bold">+</button>
            <button onclick="applyLots()" class="lime-btn px-2.5 h-7 rounded-lg text-xs">Set</button>
          </div>
        </div>
        <div class="mt-2 flex items-center justify-between gap-1.5 text-[11px]">
          <div class="flex items-center gap-1">
            <span class="text-emerald-400 font-semibold">TGT</span>
            <input id="tgt-input" type="number" step="0.5" value="16" class="w-12 h-7 text-center mono bg-[#0e1310] border border-[#233227] rounded-lg text-white" />
          </div>
          <div class="flex items-center gap-1">
            <span class="text-rose-400 font-semibold">SL</span>
            <input id="sl-input" type="number" step="0.5" value="15" class="w-12 h-7 text-center mono bg-[#0e1310] border border-[#233227] rounded-lg text-white" />
          </div>
          <button onclick="applyRisk()" class="px-2.5 h-7 rounded-lg bg-[#1f2d23] hover:bg-[#293b2e] text-[#bdf56e] font-bold text-xs">Apply</button>
        </div>
      </div>
    </section>

    <!-- OPTIONAL STRATEGY FILTERS BAR -->
    <section id="sec-filters" class="px-3 sm:px-6 mt-3">
      <div class="obs-card p-3 flex flex-wrap items-center justify-between gap-2">
        <div class="text-xs font-bold text-slate-200 flex items-center gap-2">
          <span>🎛️ Optional Strategy Add-Ons</span>
          <span class="text-[11px] font-normal text-[#8fa395]">(Fixed [H-6..H+6] reversal core stays active)</span>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <button onclick="toggleFilter('trail_be')" id="flt-trail_be" class="px-3 py-1.5 rounded-xl text-xs font-semibold border border-[#243328] bg-[#151e18] text-slate-300 min-h-[36px]">🛡️ Trail BE (+10 pts): OFF</button>
          <button onclick="toggleFilter('vwap_filter')" id="flt-vwap_filter" class="px-3 py-1.5 rounded-xl text-xs font-semibold border border-[#243328] bg-[#151e18] text-slate-300 min-h-[36px]">📊 Spot Filter: OFF</button>
          <button onclick="toggleFilter('sl_cooldown')" id="flt-sl_cooldown" class="px-3 py-1.5 rounded-xl text-xs font-semibold border border-[#243328] bg-[#151e18] text-slate-300 min-h-[36px]">⏸️ 2-SL Cooldown: OFF</button>
          <button onclick="toggleFilter('expiry_cutoff')" id="flt-expiry_cutoff" class="px-3 py-1.5 rounded-xl text-xs font-semibold border border-[#243328] bg-[#151e18] text-slate-300 min-h-[36px]">⏰ Expiry 2PM Cutoff: OFF</button>
        </div>
      </div>
    </section>

    <!-- MOBILE CHART SWITCHER TABS -->
    <div class="px-3 mt-3 flex lg:hidden gap-2">
      <button onclick="setMobileChart('CE')" id="mob-tab-CE" class="flex-1 py-2.5 rounded-xl font-bold text-xs bg-[#bdf56e] text-[#0b120c]">📈 CALL (CE) Chart</button>
      <button onclick="setMobileChart('PE')" id="mob-tab-PE" class="flex-1 py-2.5 rounded-xl font-bold text-xs bg-[#151e18] text-slate-300 border border-[#233227]">📉 PUT (PE) Chart</button>
    </div>

    <!-- DUAL TRADINGVIEW CANDLESTICK CHARTS -->
    <section id="sec-charts" class="px-3 sm:px-6 mt-3 grid grid-cols-1 lg:grid-cols-2 gap-3">
      <div id="card-chart-CE" class="obs-card p-3 flex flex-col">
        <div class="flex flex-wrap items-center justify-between gap-2 pb-2 border-b border-[#1e2a22]">
          <div>
            <div class="flex items-center gap-2">
              <span class="text-emerald-400 font-extrabold text-sm">📈 CALL (CE)</span>
              <span id="ce-sym" class="mono text-xs text-slate-300">-</span>
              <span id="ce-ltp-badge" class="mono text-xs font-bold px-2 py-0.5 rounded bg-emerald-500/15 text-emerald-300">LTP: -</span>
            </div>
            <div class="flex flex-wrap items-center gap-2 mt-1">
              <span id="ce-sent-badge" class="text-[11px] px-2 py-0.5 rounded bg-[#1a261e] text-[#bdf56e] font-semibold">CE: Waiting for Grid</span>
              <span id="ce-greeks" class="text-[10px] mono text-[#8fa395]">Δ - | IV - | OI -</span>
            </div>
          </div>
          <button onclick="toggleExpandChart('CE')" class="px-2 py-1 rounded-lg bg-[#18221b] text-xs text-slate-300 hover:text-white border border-[#25352a]" title="Expand/Restore">⛶</button>
        </div>
        <div id="tv-ce" class="w-full h-[320px] sm:h-[360px] mt-2"></div>
      </div>

      <div id="card-chart-PE" class="obs-card p-3 hidden lg:flex flex-col">
        <div class="flex flex-wrap items-center justify-between gap-2 pb-2 border-b border-[#1e2a22]">
          <div>
            <div class="flex items-center gap-2">
              <span class="text-rose-400 font-extrabold text-sm">📉 PUT (PE)</span>
              <span id="pe-sym" class="mono text-xs text-slate-300">-</span>
              <span id="pe-ltp-badge" class="mono text-xs font-bold px-2 py-0.5 rounded bg-rose-500/15 text-rose-300">LTP: -</span>
            </div>
            <div class="flex flex-wrap items-center gap-2 mt-1">
              <span id="pe-sent-badge" class="text-[11px] px-2 py-0.5 rounded bg-[#1a261e] text-[#bdf56e] font-semibold">PE: Waiting for Grid</span>
              <span id="pe-greeks" class="text-[10px] mono text-[#8fa395]">Δ - | IV - | OI -</span>
            </div>
          </div>
          <button onclick="toggleExpandChart('PE')" class="px-2 py-1 rounded-lg bg-[#18221b] text-xs text-slate-300 hover:text-white border border-[#25352a]" title="Expand/Restore">⛶</button>
        </div>
        <div id="tv-pe" class="w-full h-[320px] sm:h-[360px] mt-2"></div>
      </div>
    </section>

    <!-- BOTTOM TABBED PANEL: ALGO TRADES & LIVE SYSTEM LOGS -->
    <section id="sec-bottom" class="px-3 sm:px-6 my-4">
      <div class="obs-card overflow-hidden">
        <div class="flex items-center gap-6 px-4 pt-3 border-b border-[#1e2a22] text-xs sm:text-sm font-bold">
          <button onclick="switchBottomTab('trades')" id="tab-btn-trades" class="pb-2.5 border-b-2 border-[#bdf56e] text-[#bdf56e]">Algo Trades Today</button>
          <button onclick="switchBottomTab('logs')" id="tab-btn-logs" class="pb-2.5 border-b-2 border-transparent text-slate-400 hover:text-white">Live System Logs</button>
        </div>

        <div id="tab-trades" class="p-3 overflow-x-auto">
          <table class="w-full text-left text-xs">
            <thead class="text-[#8fa395] border-b border-[#1e2a22]">
              <tr>
                <th class="py-2 px-2">Trade #</th>
                <th class="py-2 px-2">Option</th>
                <th class="py-2 px-2">Lots</th>
                <th class="py-2 px-2">Entry</th>
                <th class="py-2 px-2">Exit</th>
                <th class="py-2 px-2">Status</th>
                <th class="py-2 px-2 text-right">Result</th>
              </tr>
            </thead>
            <tbody id="trades-tbody" class="divide-y divide-[#1a241d] mono">
              <tr><td colspan="7" class="py-6 text-center text-slate-500">No completed algo trades yet today.</td></tr>
            </tbody>
          </table>
        </div>

        <div id="tab-logs" class="hidden p-3">
          <div id="logs-box" class="bg-[#090d0a] border border-[#1d2820] rounded-xl p-3 h-64 overflow-y-auto mono text-[11px] space-y-1 text-slate-300"></div>
        </div>
      </div>
    </section>
  </div>

  <!-- MOBILE 5-TAB BOTTOM NAVIGATION BAR -->
  <nav class="lg:hidden fixed bottom-0 inset-x-0 z-40 bg-[#0e1310]/95 backdrop-blur border-t border-[#212e25] grid grid-cols-5 text-[10px] font-semibold text-slate-400 py-1.5">
    <button onclick="scrollToSection('sec-top')" class="flex flex-col items-center py-1 text-[#bdf56e]"><span class="text-base">⊞</span><span>Terminal</span></button>
    <button onclick="scrollToSection('sec-charts')" class="flex flex-col items-center py-1"><span class="text-base">📈</span><span>Charts</span></button>
    <button onclick="scrollToSection('sec-filters')" class="flex flex-col items-center py-1"><span class="text-base">🎛️</span><span>Filters</span></button>
    <button onclick="togglePortfolio(true)" class="flex flex-col items-center py-1"><span class="text-base">💼</span><span>Portfolio</span></button>
    <button onclick="openLogsTab()" class="flex flex-col items-center py-1"><span class="text-base">📟</span><span>Logs</span></button>
  </nav>

  <!-- SLIDE-OVER PORTFOLIO & HOLDINGS DRAWER -->
  <div id="port-backdrop" onclick="togglePortfolio(false)" class="fixed inset-0 bg-black/70 z-40 hidden"></div>
  <aside id="port-drawer" class="fixed top-0 right-0 h-full w-full max-w-md bg-[#0e1310] border-l border-[#223026] z-50 transform translate-x-full transition-transform duration-200 flex flex-col">
    <div class="p-4 border-b border-[#1f2c23] flex items-center justify-between">
      <div>
        <h2 class="font-extrabold text-white text-base">💼 Groww Portfolio & Margin</h2>
        <p class="text-[11px] text-[#8fa395]">Updated: <span id="drawer-updated">-</span></p>
      </div>
      <div class="flex items-center gap-2">
        <button onclick="sendControl({action:'refresh_portfolio'})" class="px-2.5 py-1 rounded-lg bg-[#1a261e] text-xs text-[#bdf56e] font-bold">↻ Sync</button>
        <button onclick="togglePortfolio(false)" class="w-8 h-8 rounded-lg bg-[#1a241d] text-slate-300 font-bold">✕</button>
      </div>
    </div>
    <div class="p-4 overflow-y-auto flex-1 space-y-4">
      <div class="obs-card p-3.5">
        <div class="text-xs text-[#8fa395]">Available F&O / Clear Cash</div>
        <div id="drawer-cash" class="text-2xl font-extrabold mono text-[#bdf56e] mt-1">₹0.00</div>
      </div>
      <div>
        <h3 class="text-xs font-bold uppercase tracking-wider text-[#8fa395] mb-2">Open Intraday Positions</h3>
        <div id="drawer-pos" class="space-y-2 text-xs"></div>
      </div>
      <div>
        <h3 class="text-xs font-bold uppercase tracking-wider text-[#8fa395] mb-2">Demat Holdings</h3>
        <div id="drawer-hold" class="space-y-2 text-xs"></div>
      </div>
    </div>
  </aside>

  <!-- PAPER -> LIVE CONFIRMATION MODAL -->
  <div id="live-modal" class="fixed inset-0 bg-black/75 z-50 hidden items-center justify-center p-4">
    <div class="obs-card max-w-md w-full p-5 border-amber-500/40">
      <h3 class="text-base font-extrabold text-white">⚠️ Switch to LIVE Real Money Trading?</h3>
      <p class="text-xs text-slate-300 mt-2 leading-relaxed">
        Orders will execute directly in your connected <b>Groww</b> account using your selected Lot Size. Ensure your Groww Static IP and F&O margin are ready.
      </p>
      <div class="flex justify-end gap-2 mt-5">
        <button onclick="closeLiveModal()" class="px-4 py-2 rounded-xl bg-[#1a241d] text-xs font-bold text-slate-300">Cancel</button>
        <button onclick="confirmLiveSwitch()" class="px-4 py-2 rounded-xl bg-rose-500 hover:bg-rose-600 text-xs font-extrabold text-white">Yes, Go LIVE</button>
      </div>
    </div>
  </div>

  <!-- LIVE TOAST CONTAINER -->
  <div id="toast-box" class="fixed top-16 right-4 z-50 space-y-2 max-w-xs w-full pointer-events-none"></div>

  <script>
    let soundEnabled = true;
    let currentPaperMode = true;
    let lastEventId = 0;
    let expandedChart = null;
    let userEditingInputs = false;

    function playChime(type) {
      if (!soundEnabled) return;
      try {
        const ctx = new (window.AudioContext || window.webkitAudioContext)();
        const notes = type === 'target' ? [587, 784, 987] : (type === 'sl' ? [330, 247] : [523, 659]);
        notes.forEach((freq, idx) => {
          const osc = ctx.createOscillator();
          const gain = ctx.createGain();
          osc.type = type === 'sl' ? 'sawtooth' : 'sine';
          osc.frequency.value = freq;
          gain.gain.setValueAtTime(0.08, ctx.currentTime + idx * 0.11);
          gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + idx * 0.11 + 0.22);
          osc.connect(gain);
          gain.connect(ctx.destination);
          osc.start(ctx.currentTime + idx * 0.11);
          osc.stop(ctx.currentTime + idx * 0.11 + 0.24);
        });
      } catch (e) {}
    }

    function showToast(msg, type = 'info') {
      const box = document.getElementById('toast-box');
      const el = document.createElement('div');
      const colors = {
        target: 'border-emerald-400 bg-[#11261a] text-emerald-200',
        sl: 'border-rose-500 bg-[#291316] text-rose-200',
        entry: 'border-[#bdf56e] bg-[#172412] text-lime-200',
        trail: 'border-sky-400 bg-[#10202b] text-sky-200',
        info: 'border-[#2c3e32] bg-[#141d17] text-slate-200'
      };
      el.className = `pointer-events-auto p-3 rounded-xl border text-xs font-semibold shadow-xl transition-all ${colors[type] || colors.info}`;
      el.textContent = msg;
      box.appendChild(el);
      setTimeout(() => el.remove(), 5000);
    }

    function toggleSound() {
      soundEnabled = !soundEnabled;
      document.getElementById('btn-sound').textContent = soundEnabled ? '🔔' : '🔕';
      showToast(soundEnabled ? 'Audio Alerts Enabled' : 'Audio Alerts Muted');
    }

    setInterval(() => {
      const ist = new Date().toLocaleTimeString('en-IN', { timeZone: 'Asia/Kolkata', hour12: true });
      document.getElementById('top-clock').textContent = ist;
      document.getElementById('sidebar-clock').textContent = '🕒 ' + ist + ' IST';
    }, 1000);

    function createObsidianChart(containerId) {
      const el = document.getElementById(containerId);
      const chart = LightweightCharts.createChart(el, {
        layout: { background: { type: 'solid', color: '#0f1511' }, textColor: '#8fa395', fontSize: 11 },
        grid: { vertLines: { color: '#18221c' }, horzLines: { color: '#18221c' } },
        crosshair: { mode: LightweightCharts.CrosshairMode.Normal },
        rightPriceScale: { borderColor: '#212e25' },
        timeScale: { borderColor: '#212e25', timeVisible: true, secondsVisible: false }
      });
      const series = chart.addCandlestickSeries({
        upColor: '#22c55e', downColor: '#ef4444',
        borderUpColor: '#22c55e', borderDownColor: '#ef4444',
        wickUpColor: '#22c55e', wickDownColor: '#ef4444'
      });
      new ResizeObserver(() => {
        if (el.clientWidth > 0 && el.clientHeight > 0) {
          chart.applyOptions({ width: el.clientWidth, height: el.clientHeight });
        }
      }).observe(el);
      return { chart, series, lines: [] };
    }

    const ceTV = createObsidianChart('tv-ce');
    const peTV = createObsidianChart('tv-pe');

    function syncPriceLines(tvObj, grid, nextEntry, nextLabel, isActive, ent, sl, tgt) {
      tvObj.lines.forEach(l => tvObj.series.removePriceLine(l));
      tvObj.lines = [];
      const addL = (price, title, color, style = LightweightCharts.LineStyle.Solid, width = 1) => {
        if (!price || price <= 0) return;
        tvObj.lines.push(tvObj.series.createPriceLine({ price, color, lineWidth: width, lineStyle: style, axisLabelVisible: true, title }));
      };
      if (grid && grid.hi > 0) {
        addL(grid.p6, 'H+6', '#bdf56e', LightweightCharts.LineStyle.Dotted, 1);
        addL(grid.hi, 'H', '#38bdf8', LightweightCharts.LineStyle.Solid, 2);
        addL(grid.m6, 'H-6', '#bdf56e', LightweightCharts.LineStyle.Dotted, 1);
        addL(grid.m12, 'M (H-12)', '#eab308', LightweightCharts.LineStyle.Solid, 1);
        addL(grid.m24, 'L (H-24)', '#38bdf8', LightweightCharts.LineStyle.Dotted, 1);
      }
      if (nextEntry > 0 && !isActive) {
        addL(nextEntry, `NEXT ENTRY: ${nextEntry} [${nextLabel}]`, '#bdf56e', LightweightCharts.LineStyle.Dashed, 2);
      }
      if (isActive) {
        addL(ent, 'ENTRY', '#ffffff', LightweightCharts.LineStyle.Solid, 2);
        addL(tgt, 'TGT', '#22c55e', LightweightCharts.LineStyle.Dashed, 2);
        addL(sl, 'SL', '#ef4444', LightweightCharts.LineStyle.Dashed, 2);
      }
    }

    async function sendControl(payload) {
      try {
        const r = await fetch('/api/control', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload)
        });
        const res = await r.json();
        if (!res.ok) { showToast(res.msg || 'Action rejected', 'sl'); playChime('sl'); }
        else pollState();
      } catch (e) { showToast('Network error contacting bot', 'sl'); }
    }

    function setDirection(mode) { sendControl({ action: 'set_direction', mode }); }
    function toggleFilter(key) { sendControl({ action: 'toggle_filter', key }); }
    function quickBuy(leg) { sendControl({ action: 'quick_buy', leg }); }
    function confirmSquareOff() {
      if (confirm('Emergency Square-Off active position at Market immediately?')) sendControl({ action: 'square_off' });
    }
    function requestPaperSwitch(toPaper) {
      if (toPaper === currentPaperMode) return;
      if (!toPaper) {
        const m = document.getElementById('live-modal');
        m.classList.remove('hidden'); m.classList.add('flex');
      } else sendControl({ action: 'toggle_paper', paper_mode: true });
    }
    function closeLiveModal() {
      const m = document.getElementById('live-modal');
      m.classList.add('hidden'); m.classList.remove('flex');
    }
    function confirmLiveSwitch() {
      closeLiveModal();
      sendControl({ action: 'toggle_paper', paper_mode: false });
    }
    function stepLots(delta) {
      const inp = document.getElementById('lots-input');
      let v = parseInt(inp.value || '1', 10) + delta;
      inp.value = Math.max(1, Math.min(50, v));
    }
    function applyLots() {
      const v = parseInt(document.getElementById('lots-input').value || '1', 10);
      sendControl({ action: 'set_lots', lots: v });
      showToast(`Requested ${v} Lot(s)`);
    }
    function applyRisk() {
      const t = parseFloat(document.getElementById('tgt-input').value || '16');
      const s = parseFloat(document.getElementById('sl-input').value || '15');
      sendControl({ action: 'set_risk', tgt_pts: t, sl_pts: s });
      showToast(`Updated TGT +${t} / SL -${s}`);
    }

    ['lots-input', 'tgt-input', 'sl-input'].forEach(id => {
      const el = document.getElementById(id);
      el.addEventListener('focus', () => userEditingInputs = true);
      el.addEventListener('blur', () => setTimeout(() => userEditingInputs = false, 1200));
    });

    function setMobileChart(leg) {
      const cCard = document.getElementById('card-chart-CE');
      const pCard = document.getElementById('card-chart-PE');
      const bCE = document.getElementById('mob-tab-CE');
      const bPE = document.getElementById('mob-tab-PE');
      if (leg === 'CE') {
        cCard.classList.remove('hidden'); pCard.classList.add('hidden');
        bCE.className = 'flex-1 py-2.5 rounded-xl font-bold text-xs bg-[#bdf56e] text-[#0b120c]';
        bPE.className = 'flex-1 py-2.5 rounded-xl font-bold text-xs bg-[#151e18] text-slate-300 border border-[#233227]';
      } else {
        pCard.classList.remove('hidden'); cCard.classList.add('hidden');
        bPE.className = 'flex-1 py-2.5 rounded-xl font-bold text-xs bg-[#bdf56e] text-[#0b120c]';
        bCE.className = 'flex-1 py-2.5 rounded-xl font-bold text-xs bg-[#151e18] text-slate-300 border border-[#233227]';
      }
      setTimeout(() => window.dispatchEvent(new Event('resize')), 60);
    }

    function toggleExpandChart(leg) {
      const sec = document.getElementById('sec-charts');
      const cCard = document.getElementById('card-chart-CE');
      const pCard = document.getElementById('card-chart-PE');
      if (expandedChart === leg) {
        expandedChart = null;
        sec.classList.add('lg:grid-cols-2');
        cCard.classList.remove('lg:hidden'); pCard.classList.remove('lg:hidden');
      } else {
        expandedChart = leg;
        sec.classList.remove('lg:grid-cols-2');
        if (leg === 'CE') pCard.classList.add('lg:hidden');
        else cCard.classList.add('lg:hidden');
      }
      setTimeout(() => window.dispatchEvent(new Event('resize')), 60);
    }

    function switchBottomTab(tab) {
      const isTrades = tab === 'trades';
      document.getElementById('tab-trades').classList.toggle('hidden', !isTrades);
      document.getElementById('tab-logs').classList.toggle('hidden', isTrades);
      document.getElementById('tab-btn-trades').className = isTrades
        ? 'pb-2.5 border-b-2 border-[#bdf56e] text-[#bdf56e]'
        : 'pb-2.5 border-b-2 border-transparent text-slate-400 hover:text-white';
      document.getElementById('tab-btn-logs').className = !isTrades
        ? 'pb-2.5 border-b-2 border-[#bdf56e] text-[#bdf56e]'
        : 'pb-2.5 border-b-2 border-transparent text-slate-400 hover:text-white';
    }
    function openLogsTab() { switchBottomTab('logs'); scrollToSection('sec-bottom'); }
    function scrollToSection(id) {
      const el = document.getElementById(id);
      if (el) el.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }
    function togglePortfolio(open) {
      document.getElementById('port-backdrop').classList.toggle('hidden', !open);
      document.getElementById('port-drawer').classList.toggle('translate-x-full', !open);
    }

    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') { togglePortfolio(false); closeLiveModal(); }
      if (e.code === 'Space' && !['INPUT', 'TEXTAREA'].includes(document.activeElement.tagName)) {
        e.preventDefault();
        sendControl({ action: 'toggle_pause' });
      }
    });

    async function pollState() {
      try {
        const res = await fetch('/api/state');
        if (!res.ok) return;
        const d = await res.json();

        if (d.last_event && d.last_event.id && d.last_event.id !== lastEventId) {
          if (lastEventId !== 0 && d.last_event.msg) {
            showToast(d.last_event.msg, d.last_event.type);
            playChime(d.last_event.type);
          }
          lastEventId = d.last_event.id;
        }

        currentPaperMode = d.paper_mode;
        document.getElementById('conn-dot').className = d.connected ? 'w-2.5 h-2.5 rounded-full bg-emerald-400 animate-pulse' : 'w-2.5 h-2.5 rounded-full bg-rose-500';
        document.getElementById('conn-txt').textContent = d.connected ? 'Groww API Connected' : 'Groww Disconnected';
        document.getElementById('hdr-substatus').textContent = d.status;

        const mBadge = document.getElementById('hdr-mode-badge');
        if (d.paper_mode) {
          mBadge.textContent = 'PAPER MODE';
          mBadge.className = 'text-[10px] font-bold px-2 py-0.5 rounded uppercase tracking-wider bg-amber-500/20 text-amber-300 border border-amber-500/30';
          document.getElementById('tile-mode-lbl').textContent = 'Paper Mode';
          document.getElementById('mode-dot').className = 'w-3 h-3 rounded-full bg-amber-400';
          document.getElementById('pill-paper').className = 'px-3 py-1 rounded-lg bg-[#bdf56e] text-[#0b120c] transition';
          document.getElementById('pill-live').className = 'px-3 py-1 rounded-lg text-slate-400 hover:text-white transition';
        } else {
          mBadge.textContent = 'LIVE REAL MONEY';
          mBadge.className = 'text-[10px] font-bold px-2 py-0.5 rounded uppercase tracking-wider bg-rose-500/25 text-rose-300 border border-rose-500/40 animate-pulse';
          document.getElementById('tile-mode-lbl').textContent = 'LIVE REAL';
          document.getElementById('mode-dot').className = 'w-3 h-3 rounded-full bg-rose-500 animate-ping';
          document.getElementById('pill-live').className = 'px-3 py-1 rounded-lg bg-rose-500 text-white transition';
          document.getElementById('pill-paper').className = 'px-3 py-1 rounded-lg text-slate-400 hover:text-white transition';
        }

        const banner = document.getElementById('alert-banner');
        const bStyles = {
          success: 'bg-emerald-950/60 border-emerald-500/50 text-emerald-200',
          danger: 'bg-rose-950/60 border-rose-500/50 text-rose-200',
          closed: 'bg-amber-950/40 border-amber-500/40 text-amber-200',
          info: 'bg-[#131d16] border-[#25392b] text-slate-200'
        };
        banner.className = `mx-3 sm:mx-6 mt-3 px-4 py-2.5 rounded-xl border text-xs sm:text-sm font-medium flex items-center justify-between gap-2 ${bStyles[d.banner_type] || bStyles.info}`;
        document.getElementById('banner-msg').textContent = d.banner_text || d.status;
        document.getElementById('expiry-badge').textContent = d.preview_mode ? `PREVIEW: ${d.preview_date}` : `EXP: ${d.expiry} (${d.itm_offset} ITM)`;

        document.getElementById('nifty-val').textContent = d.nifty_spot > 0 ? d.nifty_spot.toLocaleString('en-IN') : '--';
        const nChg = document.getElementById('nifty-chg');
        nChg.textContent = d.nifty_spot > 0 ? `${d.nifty_change >= 0 ? '+' : ''}${d.nifty_change} (${d.nifty_change_pct}%)` : '';
        nChg.className = `text-[11px] ${d.nifty_change >= 0 ? 'text-emerald-400' : 'text-rose-400'}`;
        document.getElementById('vix-val').textContent = d.vix_spot > 0 ? d.vix_spot.toFixed(2) : '--';

        ['AUTO', 'CE', 'PE'].forEach(m => {
          const t = document.getElementById('tile-' + m);
          if (d.direction_mode === m) t.classList.add('active-lime');
          else t.classList.remove('active-lime');
        });
        document.getElementById('pause-lbl').textContent = d.paused ? 'Resume' : 'Pause';
        document.getElementById('pause-icon').textContent = d.paused ? '▶' : '⏸';

        const pPts = document.getElementById('pnl-pts');
        pPts.textContent = `${d.day_pnl_pts >= 0 ? '+' : ''}${d.day_pnl_pts.toFixed(2)} pts`;
        pPts.className = `text-2xl sm:text-3xl font-extrabold mono ${d.day_pnl_pts >= 0 ? 'text-emerald-400' : 'text-rose-400'}`;
        document.getElementById('pnl-rs').textContent = `(₹${d.day_pnl_rs.toLocaleString('en-IN')})`;
        document.getElementById('trades-badge').textContent = `Trades: ${d.trades_count}`;
        document.getElementById('pnl-bar').style.width = `${Math.max(0, Math.min(100, ((d.day_pnl_pts + 60) / 120) * 100))}%`;

        document.getElementById('trail-badge').classList.toggle('hidden', !d.trailed_be);
        if (d.active_trade) {
          document.getElementById('active-title').textContent = `${d.active_leg} @ ${d.active_ltp} (${d.active_pts >= 0 ? '+' : ''}${d.active_pts} pts)`;
          document.getElementById('active-sub').textContent = `${d.active_symbol} • ${d.active_zone}`;
          document.getElementById('rr-sl').textContent = `SL: ${d.sl_price}`;
          document.getElementById('rr-ent').textContent = `ENT: ${d.entry_price}`;
          document.getElementById('rr-tgt').textContent = `TGT: ${d.tgt_price}`;
          const span = Math.max(1, d.tgt_price - d.sl_price);
          document.getElementById('rr-bar').style.width = `${Math.max(0, Math.min(100, ((d.active_ltp - d.sl_price) / span) * 100))}%`;
        } else {
          document.getElementById('active-title').textContent = `IDLE (${d.direction_mode})`;
          document.getElementById('active-sub').textContent = 'Watching [H-6..H+6] Reversal Zone...';
          document.getElementById('rr-sl').textContent = `SL: -${d.sl_pts}`;
          document.getElementById('rr-ent').textContent = 'ENT: -';
          document.getElementById('rr-tgt').textContent = `TGT: +${d.tgt_pts}`;
          document.getElementById('rr-bar').style.width = '0%';
        }

        document.getElementById('next-ce-pill').textContent = d.ce_next_entry > 0
          ? `CE: ${d.ce_next_entry} (${d.ce_dist_text || d.ce_dist + ' pts'}) [${d.ce_next_label}]`
          : 'CE: Waiting for 9:30 Grid';
        document.getElementById('next-pe-pill').textContent = d.pe_next_entry > 0
          ? `PE: ${d.pe_next_entry} (${d.pe_dist_text || d.pe_dist + ' pts'}) [${d.pe_next_label}]`
          : 'PE: Waiting for 9:30 Grid';
        const g = d.ce_grid || {};
        ['p6', 'hi', 'm6', 'm12', 'm24'].forEach(k => {
          document.getElementById('g-' + k).textContent = g[k] > 0 ? g[k] : '-';
        });

        document.getElementById('cash-val').textContent = `₹${(d.available_cash || 0).toLocaleString('en-IN', { minimumFractionDigits: 2 })}`;
        document.getElementById('max-lot-lbl').textContent = `Max Affordable: ${d.max_affordable_lots} Lot(s)`;
        document.getElementById('lot-qty-lbl').textContent = `${d.lots} Lot (${d.lots * d.lot_size})`;
        if (!userEditingInputs) {
          document.getElementById('lots-input').value = d.lots;
          document.getElementById('tgt-input').value = d.tgt_pts;
          document.getElementById('sl-input').value = d.sl_pts;
        }

        const fLabels = {
          trail_be: '🛡️ Trail BE (+10 pts)',
          vwap_filter: '📊 Spot Filter',
          sl_cooldown: '⏸️ 2-SL Cooldown',
          expiry_cutoff: '⏰ Expiry 2PM Cutoff'
        };
        Object.keys(fLabels).forEach(k => {
          const on = d.filters && d.filters[k];
          const btn = document.getElementById('flt-' + k);
          btn.textContent = `${fLabels[k]}: ${on ? 'ON' : 'OFF'}`;
          btn.className = on
            ? 'px-3 py-1.5 rounded-xl text-xs font-extrabold border border-[#bdf56e] bg-[#bdf56e] text-[#0b120c] min-h-[36px]'
            : 'px-3 py-1.5 rounded-xl text-xs font-semibold border border-[#243328] bg-[#151e18] text-slate-300 min-h-[36px]';
        });

        document.getElementById('ce-sym').textContent = d.ce_symbol;
        document.getElementById('pe-sym').textContent = d.pe_symbol;
        document.getElementById('ce-ltp-badge').textContent = `LTP: ${d.ce_ltp || '-'}`;
        document.getElementById('pe-ltp-badge').textContent = `LTP: ${d.pe_ltp || '-'}`;
        document.getElementById('ce-sent-badge').textContent = d.ce_sentiment;
        document.getElementById('pe-sent-badge').textContent = d.pe_sentiment;
        document.getElementById('ce-greeks').textContent = `Δ ${d.ce_greeks.delta} | IV ${d.ce_greeks.iv} | OI ${d.ce_greeks.oi}`;
        document.getElementById('pe-greeks').textContent = `Δ ${d.pe_greeks.delta} | IV ${d.pe_greeks.iv} | OI ${d.pe_greeks.oi}`;

        if (d.ce_candles && d.ce_candles.length) {
          ceTV.series.setData(d.ce_candles);
          if (typeof ceTV.series.setMarkers === 'function') ceTV.series.setMarkers(d.ce_markers || []);
          syncPriceLines(ceTV, d.ce_grid, d.ce_next_entry, d.ce_next_label, d.active_trade && d.active_leg === 'CE', d.entry_price, d.sl_price, d.tgt_price);
        }
        if (d.pe_candles && d.pe_candles.length) {
          peTV.series.setData(d.pe_candles);
          if (typeof peTV.series.setMarkers === 'function') peTV.series.setMarkers(d.pe_markers || []);
          syncPriceLines(peTV, d.pe_grid, d.pe_next_entry, d.pe_next_label, d.active_trade && d.active_leg === 'PE', d.entry_price, d.sl_price, d.tgt_price);
        }

        const tbody = document.getElementById('trades-tbody');
        if (d.trade_history && d.trade_history.length) {
          tbody.innerHTML = d.trade_history.map(t => `
            <tr>
              <td class="py-2 px-2 font-bold text-white">#${t.no}</td>
              <td class="py-2 px-2">${t.symbol}</td>
              <td class="py-2 px-2">${t.lots} (${t.qty})</td>
              <td class="py-2 px-2">${t.entry} <span class="text-[10px] text-slate-500">${t.entry_time}</span></td>
              <td class="py-2 px-2">${t.exit} <span class="text-[10px] text-slate-500">${t.exit_time}</span></td>
              <td class="py-2 px-2">${t.reason}</td>
              <td class="py-2 px-2 text-right font-bold ${t.pts >= 0 ? 'text-emerald-400' : 'text-rose-400'}">${t.pts >= 0 ? '+' : ''}${t.pts.toFixed(2)} pts (₹${t.rs})</td>
            </tr>
          `).join('');
        }

        if (d.logs) {
          document.getElementById('logs-box').innerHTML = d.logs.slice().reverse().map(l => `<div>${l}</div>`).join('');
        }

        const hCnt = (d.holdings || []).length;
        document.getElementById('hdr-hold-cnt').textContent = hCnt;
        document.getElementById('side-hold-cnt').textContent = hCnt;
        document.getElementById('drawer-updated').textContent = d.portfolio_updated;
        document.getElementById('drawer-cash').textContent = `₹${(d.available_cash || 0).toLocaleString('en-IN', { minimumFractionDigits: 2 })}`;

        document.getElementById('drawer-pos').innerHTML = (d.positions && d.positions.length)
          ? d.positions.map(p => `<div class="obs-card p-2.5 flex justify-between"><span><b>${p.symbol}</b> (${p.qty})</span><span class="mono">LTP ₹${p.ltp}</span></div>`).join('')
          : '<div class="text-slate-500">No open intraday positions.</div>';

        document.getElementById('drawer-hold').innerHTML = hCnt
          ? d.holdings.map(h => `<div class="obs-card p-2.5 flex justify-between items-center"><div><div class="font-bold text-white">${h.symbol}</div><div class="text-[10px] text-slate-400">Qty: ${h.qty} • Avg: ₹${h.avg}</div></div><div class="text-right mono"><div class="text-white">₹${h.ltp}</div><div class="${h.pnl >= 0 ? 'text-emerald-400' : 'text-rose-400'} text-[11px]">${h.pnl >= 0 ? '+' : ''}₹${h.pnl}</div></div></div>`).join('')
          : '<div class="text-slate-500">No demat holdings found.</div>';
      } catch (err) {}
    }

    pollState();
    setInterval(pollState, 2000);
  </script>
</body>
</html>
"""


@app.route("/")
@requires_auth
def index():
    return render_template_string(HTML_TEMPLATE)


def start_web_server():
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False, use_reloader=False)


# ==============================================================================
# 7. MAIN ENTRYPOINT (FIXED [H-6, H+6] REVERSAL ENGINE)
# ==============================================================================
def _accumulate_pnl(pts):
    lots_used = BOT_STATE["lots"]
    BOT_STATE["day_pnl_pts"] = round(BOT_STATE["day_pnl_pts"] + pts, 2)
    BOT_STATE["day_pnl_rs"] = round(BOT_STATE["day_pnl_rs"] + (pts * lots_used * LOT_SIZE), 2)


def main():
    threading.Thread(target=start_web_server, daemon=True).start()
    try:
        login()
        refresh_market_telemetry()
        refresh_portfolio()
        BOT_STATE["status"] = "Waiting for 9:30 AM"
        BOT_STATE["banner_type"] = "info"
        BOT_STATE["banner_text"] = "Connected to Groww API — Waiting for 9:30 AM [H-6..H+6] Strategy Activation."
    except Exception as e:
        BOT_STATE["status"] = f"Login Error: {e}"
        BOT_STATE["banner_type"] = "danger"
        BOT_STATE["banner_text"] = f"Groww Login Failed: {e}"
        log(f"❌ Groww Connection Failed!\nError: {e}", alert=True)
        while True:
            time.sleep(60)

    today = dt.date.today()
    now_time = dt.datetime.now().time()

    if today.weekday() >= 5:
        keep_alive_off_hours(f"Market Closed ({today.strftime('%A')})", f"Weekend Market Closed ({today.strftime('%A')}). Showing last session preview.", "closed")

    if now_time >= HARD_EXIT_TIME:
        keep_alive_off_hours("Market Hours Completed (3:18 PM Closed)", "Market hours completed for today. Showing last session preview.", "closed")

    master = get_scrip_master()
    while dt.datetime.now().time() < dt.time(9, 30, 5):
        refresh_market_telemetry()
        time.sleep(5)

    nifty = {"symbol": "NIFTY", "groww_symbol": "NSE-NIFTY", "exch": "NSE", "segment": "CASH"}
    t0 = dt.datetime.combine(today, STRIKE_TIME)
    idx = candles(nifty, t0, t0 + dt.timedelta(minutes=1))
    if not idx:
        keep_alive_off_hours("Market Holiday (NSE Closed)", "No live Nifty candles today; showing last session preview.", "closed")

    close_928 = idx[0][4]
    atm = round(close_928 / 50) * 50
    ce_strike, pe_strike = atm - ITM_OFFSET, atm + ITM_OFFSET
    expiry, is_expiry_day = pick_expiry(master, today)
    legs = {"CE": get_opt(master, expiry, ce_strike, "CE"), "PE": get_opt(master, expiry, pe_strike, "PE")}
    ACTIVE_INSTRUMENTS["CE"] = legs["CE"]
    ACTIVE_INSTRUMENTS["PE"] = legs["PE"]

    BOT_STATE["expiry"] = expiry.strftime("%Y-%m-%d")
    BOT_STATE["is_expiry_day"] = is_expiry_day
    BOT_STATE["ce_strike"] = ce_strike
    BOT_STATE["pe_strike"] = pe_strike
    BOT_STATE["ce_symbol"] = legs["CE"]["symbol"]
    BOT_STATE["pe_symbol"] = legs["PE"]["symbol"]
    BOT_STATE["preview_mode"] = False

    trackers = {}
    for k, leg in legs.items():
        c = candles(leg, dt.datetime.combine(today, START_RANGE), dt.datetime.combine(today, END_RANGE) + dt.timedelta(minutes=1))
        h_val = round(max(x[2] for x in c), 2) if c else 0.0
        tr = make_leg_tracker(h_val)
        replayed = replay_today_candles(tr, leg, today)
        trackers[k] = tr
        lk = k.lower()
        BOT_STATE[f"{lk}_grid"] = tracker_to_grid(tr)
        BOT_STATE[f"{lk}_zone_bounds"] = f"{tr['zone_low']}..{tr['zone_high']}"
        if replayed:
            update_leg_display_hints(k, tr, replayed[-1])
        elif c:
            update_leg_display_hints(k, tr, c[-1])
        send_chart_snapshot(
            leg["symbol"],
            c,
            tr["H"],
            caption=f"📸 {leg['symbol']} 9:16-9:29 Levels\n🔵 H: {tr['H']} | 🟡 M: {tr['M']} | 🔵 L: {tr['L']}\n🟢 Zone [H-6..H+6]: {tr['zone_low']}..{tr['zone_high']}",
        )

    update_dashboard_candles(legs, today)
    refresh_market_telemetry()
    BOT_STATE["banner_type"] = "info"
    BOT_STATE["banner_text"] = "Fixed [H-6..H+6] Reversal Zone Active — Checking CE then PE."

    pnl = 0.0
    trades = 0
    sl_streak = 0
    cooldown_until = None
    last_checked_min = dt.datetime.combine(today, TRADE_START_TIME)
    stop_type = "closed"
    stop_msg = "Market Closed (3:18 PM Session Complete)"

    while dt.datetime.now().time() < HARD_EXIT_TIME:
        if pnl >= float(BOT_STATE["day_max_profit"]):
            stop_type = "success"
            stop_msg = f"🎯 Daily Profit Target Achieved (+{pnl:.2f} pts / ₹{BOT_STATE['day_pnl_rs']:+,.0f}) — Stopped for Today."
            break

        if pnl <= float(BOT_STATE["day_max_loss"]):
            stop_type = "danger"
            stop_msg = f"🛑 Daily Max Loss Reached ({pnl:+.2f} pts / ₹{BOT_STATE['day_pnl_rs']:+,.0f}) — Stopped for Today."
            break

        if trades >= MAX_TRADES and pnl >= SIDEWAYS_PROFIT:
            stop_type = "success"
            stop_msg = f"✅ Sideways Profit Locked (+{pnl:.2f} pts across {trades} trades) — Stopped Safely."
            break

        if BOT_STATE["filters"].get("expiry_cutoff") and is_expiry_day and dt.datetime.now().time() >= EXPIRY_NOON_CUTOFF:
            stop_type = "closed"
            stop_msg = "⏰ Expiry Day 2:00 PM Cutoff Reached — No New Entries."
            break

        if BOT_STATE.get("manual_buy_leg") in ("CE", "PE") and not BOT_STATE["paused"]:
            m_leg = BOT_STATE["manual_buy_leg"]
            BOT_STATE["manual_buy_leg"] = None
            ltp_now = BOT_STATE[f"{m_leg.lower()}_ltp"]
            if ltp_now > 0:
                trades += 1
                BOT_STATE["trades_count"] = trades
                res, outcome = execute_triggered_trade(m_leg, "⚡ QUICK BUY", legs[m_leg], ltp_now, trackers[m_leg], trades, legs, today)
                pnl = round(pnl + res, 2)
                _accumulate_pnl(res)
                continue

        if BOT_STATE["paused"]:
            BOT_STATE["status"] = "Paused by User"
            time.sleep(2)
            continue

        if dt.datetime.now().time() >= ENTRY_CUTOFF_TIME:
            BOT_STATE["status"] = "Entry Cutoff (After 3:00 PM)"
            update_dashboard_candles(legs, today)
            time.sleep(10)
            continue

        if cooldown_until and dt.datetime.now() < cooldown_until:
            BOT_STATE["status"] = f"2-SL Cooldown until {cooldown_until:%H:%M:%S}"
            time.sleep(5)
            continue

        BOT_STATE["status"] = f"Watching [H-6..H+6] ({BOT_STATE['direction_mode']})"
        now = dt.datetime.now().replace(second=0, microsecond=0)
        if now == last_checked_min or dt.datetime.now().second < 4:
            time.sleep(1)
            continue
        last_checked_min = now

        update_dashboard_candles(legs, today)
        refresh_market_telemetry()
        refresh_portfolio()

        leg_order = ["CE", "PE"] if BOT_STATE["direction_mode"] == "AUTO" else [BOT_STATE["direction_mode"]]

        for k in leg_order:
            leg = legs[k]
            tr = trackers[k]
            c = candles(leg, dt.datetime.combine(today, dt.time(9, 15)), now)
            if len(c) < 2:
                continue

            closed_c = c[-2] if c[-1][0] >= now else c[-1]
            prev_c = c[-3] if (c[-1][0] >= now and len(c) >= 3) else c[-2]
            update_leg_display_hints(k, tr, closed_c)

            if BOT_STATE["filters"].get("vwap_filter") and BOT_STATE["nifty_spot"] > 0:
                if BOT_STATE["nifty_spot"] < BOT_STATE["nifty_low"]:
                    continue

            zone_name, entry_lvl = evaluate_reversal_entry(tr, prev_c, closed_c)
            if entry_lvl is not None and in_fixed_zone(entry_lvl, tr):
                trades += 1
                BOT_STATE["trades_count"] = trades
                res, outcome = execute_triggered_trade(k, zone_name, leg, entry_lvl, tr, trades, legs, today)
                pnl = round(pnl + res, 2)
                _accumulate_pnl(res)

                if outcome == "TGT":
                    tr["post_target_lock"] = True
                    sl_streak = 0
                elif outcome == "SL":
                    sl_streak += 1
                    if entry_lvl <= tr["H"]:
                        tr["reentry_armed_price"] = entry_lvl
                        tr["reentry_used"] = False
                        tr["entry_taken"] = False
                    if BOT_STATE["filters"].get("sl_cooldown") and sl_streak >= 2:
                        cooldown_until = dt.datetime.now() + dt.timedelta(minutes=30)
                        sl_streak = 0
                        log(f"⏸️ 2 consecutive SLs hit — Cooldown until {cooldown_until:%H:%M:%S}.", alert=True)
                break

    csv_file = os.path.join(BASE_DIR, f"trades_{today}.csv")
    summary = f"📊 Day Summary ({today}) | Trades: {trades} | Net PnL: {pnl:+.2f} pts (₹{BOT_STATE['day_pnl_rs']:+,.0f})"
    log(summary, alert=True)
    if os.path.exists(csv_file):
        send_tg_doc(csv_file, caption=summary)

    keep_alive_off_hours("Market Closed", f"{stop_msg} | {summary}", stop_type)


if __name__ == "__main__":
    main()
