#!/usr/bin/env python3
"""
A-R-S NIFTY 50 ALGO TERMINAL — Final Master Upgrade
Matte Obsidian & Lime-Mint UI (Desktop + Mobile PWA) | Groww Trading API (TOTP)
Strategy: 9:16-9:29 AM 5-Level Grid (P6, HI, M6, M12, M24)
Asymmetric Trigger: Entry & SL = Strict Candle Body | Target = Candle Wick / LTP
"""

import os
import re
import sys
import csv
import json
import time
import math
import atexit
import base64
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

SL_PTS = 15.0
TGT_PTS = 16.0
DAY_MAX_LOSS = -60.0
DAY_MAX_PROFIT = 60.0
SIDEWAYS_PROFIT = 16.0
TRAIL_TRIGGER_PTS = 10.0
TRAIL_LOCK_PTS = 1.0
SLIPPAGE_FORCE_PTS = 3.0

START_RANGE = dt.time(9, 16)
END_RANGE = dt.time(9, 29)
STRIKE_TIME = dt.time(9, 28)
ENTRY_CUTOFF_TIME = dt.time(15, 0)
HARD_EXIT_TIME = dt.time(15, 18)
EXPIRY_NOON_CUTOFF = dt.time(14, 0)
DAILY_TOKEN_REFRESH_TIME = dt.time(8, 55)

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

    token = (os.environ.get("GROWW_API_KEY") or file_cfg.get("groww_api_key") or file_cfg.get("groww_totp_token") or "").strip()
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
# 2. GLOBAL BOT STATE (SHARED WITH OBISIDIAN WEB UI)
# ==============================================================================
def make_empty_grid():
    return {"p6": 0.0, "hi": 0.0, "m6": 0.0, "m12": 0.0, "m24": 0.0}


BOT_STATE = {
    "status": "Initializing...",
    "banner_type": "info",          # info | success | warning | danger | closed
    "banner_text": "Starting A-R-S Nifty 50 Algo Terminal...",
    "paper_mode": PAPER_MODE,
    "connected": False,
    "last_login_date": "",
    "direction_mode": "AUTO",       # AUTO | CE | PE
    "paused": False,
    "lots": LOTS,
    "lot_size": LOT_SIZE,
    "max_affordable_lots": 1,
    "tgt_pts": TGT_PTS,
    "sl_pts": SL_PTS,
    "day_max_profit": DAY_MAX_PROFIT,
    "day_max_loss": DAY_MAX_LOSS,

    # Optional Strategy Filters (OFF by default to preserve core strategy)
    "filters": {
        "trail_be": False,          # Move SL to Entry+1 when profit >= +10 pts
        "vwap_filter": False,       # Nifty Spot >= VWAP -> CE, <= VWAP -> PE
        "sl_cooldown": False,       # 2 consecutive SLs -> 30-min pause
        "expiry_cutoff": False,     # No new entries after 2:00 PM on expiry day
    },
    "cooldown_until": "",
    "consecutive_sl": 0,

    # Market Telemetry
    "nifty_spot": 0.0,
    "nifty_change": 0.0,
    "nifty_change_pct": 0.0,
    "nifty_vwap": 0.0,
    "vix_spot": 0.0,
    "vix_change_pct": 0.0,
    "expiry": "-",
    "is_expiry_day": False,
    "itm_offset": 150,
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
    "ce_next_entry": 0.0,
    "pe_next_entry": 0.0,
    "ce_next_label": "-",
    "pe_next_label": "-",
    "ce_dist": 0.0,
    "pe_dist": 0.0,
    "ce_sentiment": "Waiting for Grid",
    "pe_sentiment": "Waiting for Grid",
    "ce_greeks": {"delta": "-", "iv": "-", "oi": "-"},
    "pe_greeks": {"delta": "-", "iv": "-", "oi": "-"},
    "ce_candles": [],
    "pe_candles": [],
    "ce_markers": [],
    "pe_markers": [],

    # Active Order / Position State
    "active_trade": False,
    "order_filled": False,
    "active_leg": "-",              # CE | PE | -
    "active_symbol": "-",
    "entry_price": 0.0,
    "sl_price": 0.0,
    "tgt_price": 0.0,
    "active_ltp": 0.0,
    "active_pts": 0.0,
    "trailed_be": False,
    "force_square_off": False,
    "manual_buy_leg": None,         # "CE" | "PE" | None
    "live_entry_oid": None,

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
# 3. LOGGING, NOTIFICATIONS, TELEGRAM & GOOGLE SHEET SYNC
# ==============================================================================
def push_event(ev_type, msg):
    BOT_STATE["last_event"] = {
        "id": int(time.time() * 1000),
        "type": ev_type,            # entry | target | sl | trail | info
        "msg": msg,
    }


def send_tg(msg):
    def _worker():
        try:
            t, cid = cfg.get("tg_token"), cfg.get("tg_chat_id")
            if t and cid:
                requests.post(
                    f"https://api.telegram.org/bot{t}/sendMessage",
                    data={"chat_id": cid, "text": msg},
                    timeout=7,
                )
        except Exception:
            pass
    threading.Thread(target=_worker, daemon=True).start()


def send_tg_photo(filepath, caption=""):
    def _worker():
        try:
            t, cid = cfg.get("tg_token"), cfg.get("tg_chat_id")
            if t and cid and os.path.exists(filepath):
                with open(filepath, "rb") as f:
                    requests.post(
                        f"https://api.telegram.org/bot{t}/sendPhoto",
                        data={"chat_id": cid, "caption": caption},
                        files={"photo": f},
                        timeout=15,
                    )
        except Exception:
            pass
    threading.Thread(target=_worker, daemon=True).start()


def send_tg_doc(filepath, caption=""):
    try:
        t, cid = cfg.get("tg_token"), cfg.get("tg_chat_id")
        if t and cid and os.path.exists(filepath):
            with open(filepath, "rb") as f:
                requests.post(
                    f"https://api.telegram.org/bot{t}/sendDocument",
                    data={"chat_id": cid, "caption": caption},
                    files={"document": f},
                    timeout=15,
                )
    except Exception:
        pass


def log(msg, alert=False):
    ts = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"{ts} {msg}"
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
        if "script.google.com" in gs_url:
            requests.post(gs_url, json=row_dict, timeout=12)
            log(f"📊 Trade #{row_dict['trade_no']} synced to Google Sheet (Extra Option)!")
        elif "docs.google.com/spreadsheets" in gs_url:
            import gspread
            sa_path = os.path.join(BASE_DIR, "service_account.json")
            if os.path.exists(sa_path):
                gc = gspread.service_account(filename=sa_path)
                sh = gc.open_by_url(gs_url)
                ws = sh.sheet1
                if not ws.get_all_values():
                    ws.append_row([
                        "Date", "Trade No", "Symbol", "Lots", "Qty",
                        "Entry Time", "Entry Price", "Exit Time", "Exit Price",
                        "Reason", "Points", "Rupees"
                    ])
                ws.append_row([
                    row_dict["date"], row_dict["trade_no"], row_dict["symbol"],
                    row_dict["lots"], row_dict["qty"], row_dict["entry_time"],
                    row_dict["entry_price"], row_dict["exit_time"], row_dict["exit_price"],
                    row_dict["reason"], row_dict["points"], row_dict["rupees"]
                ])
                log(f"📊 Trade #{row_dict['trade_no']} synced to Google Sheet (Extra Option)!")
    except Exception as e:
        log(f"⚠️ Google Sheet sync warning: {e}")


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


def send_chart_snapshot(leg_key, raw_candles, grid, caption, entry_p=None, sl_p=None, tgt_p=None):
    if not raw_candles or len(raw_candles) < 2:
        return
    try:
        df = pd.DataFrame(raw_candles[-75:], columns=["Date", "Open", "High", "Low", "Close"])
        df["Date"] = pd.to_datetime(df["Date"])
        df.set_index("Date", inplace=True)

        hlines_vals = []
        hlines_cols = []
        if grid and grid.get("hi", 0) > 0:
            for k, col in [("p6", "#a3e635"), ("hi", "#38bdf8"), ("m6", "#94a3b8"), ("m12", "#facc15"), ("m24", "#38bdf8")]:
                if grid.get(k, 0) > 0:
                    hlines_vals.append(grid[k])
                    hlines_cols.append(col)
        if entry_p:
            hlines_vals.append(entry_p)
            hlines_cols.append("#ffffff")
        if tgt_p:
            hlines_vals.append(tgt_p)
            hlines_cols.append("#22c55e")
        if sl_p:
            hlines_vals.append(sl_p)
            hlines_cols.append("#ef4444")

        mc = mpf.make_marketcolors(up="#22c55e", down="#ef4444", edge="inherit", wick="inherit")
        s = mpf.make_mpf_style(base_mpf_style="nightclouds", marketcolors=mc, facecolor="#0e1310", figcolor="#0e1310")
        out_path = os.path.join(BASE_DIR, f"snap_{leg_key}.png")
        kwargs = dict(type="candle", style=s, title=f"A-R-S {leg_key} 1m", savefig=dict(fname=out_path, dpi=110, bbox_inches="tight"))
        if hlines_vals:
            kwargs["hlines"] = dict(hlines=hlines_vals, colors=hlines_cols, linestyle="--", linewidths=1.0)
        mpf.plot(df, **kwargs)
        send_tg_photo(out_path, caption=caption)
    except Exception as e:
        log(f"Snapshot render note: {e}")


# ==============================================================================
# 4. GROWW AUTHENTICATION (5-RETRY + 8:55 AM DAILY AUTO-REFRESH) & DATA API
# ==============================================================================
def login(silent=False):
    global groww
    if GrowwAPI is None:
        raise RuntimeError("growwapi package is not installed.")
    if not cfg["groww_totp_token"] or not cfg["groww_totp_secret"]:
        raise RuntimeError("GROWW_API_KEY (TOTP Token) or GROWW_TOTP_SECRET is missing!")

    last_err = None
    for attempt in range(1, 6):
        try:
            totp_code = pyotp.TOTP(cfg["groww_totp_secret"]).now()
            access_token = GrowwAPI.get_access_token(
                api_key=cfg["groww_totp_token"],
                totp=totp_code,
            )
            groww = GrowwAPI(access_token)
            BOT_STATE["connected"] = True
            BOT_STATE["last_login_date"] = str(dt.date.today())
            mode_lbl = "PAPER MODE" if BOT_STATE["paper_mode"] else "LIVE REAL MONEY"
            if not silent:
                log(f"✅ Groww Connection Successful! [{mode_lbl}] 🌐 A-R-S Terminal active on Port 5000.", alert=True)
            else:
                log(f"🔄 Daily 8:55 AM Groww Access Token refreshed cleanly [{mode_lbl}].", alert=True)
            return True
        except Exception as e:
            detail = getattr(getattr(e, "response", None), "text", str(e))
            last_err = f"{e} | {detail}"
            log(f"⚠️ Groww login attempt {attempt}/5 failed: {last_err}")
            time.sleep(3)

    BOT_STATE["connected"] = False
    raise RuntimeError(f"Login failed after 5 attempts: {last_err}")


def is_403_error(err_str):
    s = str(err_str).lower()
    return "403" in s or "access forbidden" in s or "forbidden" in s


def get_scrip_master():
    log("📥 Downloading Groww Instruments Master...")
    for attempt in range(1, 4):
        try:
            df = groww.get_all_instruments()
            return df.to_dict("records")
        except Exception as e:
            log(f"Instrument master retry {attempt}/3: {e}")
            time.sleep(2)
    raise RuntimeError("Unable to download Groww instrument master.")


def pick_expiry(master, ref_date):
    expiries = set()
    for item in master:
        if item.get("exchange") == "NSE" and item.get("segment") == "FNO" and item.get("underlying_symbol") == "NIFTY":
            try:
                exp_str = str(item.get("expiry_date", ""))[:10]
                exp = dt.datetime.strptime(exp_str, "%Y-%m-%d").date()
                if exp >= ref_date:
                    expiries.add(exp)
            except Exception:
                pass
    sorted_exp = sorted(list(expiries))
    if not sorted_exp:
        raise RuntimeError("No upcoming Nifty expiry found in Groww master.")
    is_expiry_day = (sorted_exp[0] == ref_date)
    # Use current expiry (50 ITM on expiry day per strategy rules; fallback if unavailable)
    chosen = sorted_exp[0]
    return chosen, is_expiry_day


def compute_itm_offset(ref_date, is_expiry_day):
    if is_expiry_day:
        return 50
    if ref_date.weekday() == 2:  # Wednesday
        return 100
    return 150


def get_opt(master, expiry, strike, opt_type):
    exp_str = expiry.strftime("%Y-%m-%d")
    for item in master:
        if (
            item.get("segment") == "FNO"
            and item.get("underlying_symbol") == "NIFTY"
            and str(item.get("expiry_date", "")).startswith(exp_str)
            and item.get("instrument_type") == opt_type
        ):
            try:
                if abs(float(item.get("strike_price", 0)) - strike) < 1:
                    return {
                        "symbol": item["trading_symbol"],
                        "groww_symbol": item.get("groww_symbol", ""),
                        "exch": "NSE",
                        "segment": "FNO",
                        "strike": int(strike),
                        "opt_type": opt_type,
                    }
            except Exception:
                pass
    return None


def candles(inst, start_dt, end_dt, retries=3):
    if not groww or not inst:
        return []
    s_str = start_dt.strftime("%Y-%m-%d %H:%M:%S")
    e_str = end_dt.strftime("%Y-%m-%d %H:%M:%S")
    res = None

    for attempt in range(retries):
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
            break
        except Exception as e1:
            try:
                res = groww.get_historical_candle_data(
                    trading_symbol=inst["symbol"],
                    exchange=inst["exch"],
                    segment=inst.get("segment", "FNO"),
                    start_time=s_str,
                    end_time=e_str,
                    interval_in_minutes=1,
                )
                break
            except Exception as e2:
                if is_403_error(e1) or is_403_error(e2):
                    BOT_STATE["banner_type"] = "danger"
                    BOT_STATE["banner_text"] = "API Permission Error (403 Forbidden) — Enable Groww Market Data API Subscription."
                    log(f"🚫 403 Forbidden on {inst['symbol']}: Check Groww Market Data API subscription.")
                    return []
                if attempt == retries - 1:
                    log(f"Candle fetch note ({inst['symbol']}): {e1}")
                    return []
                time.sleep(1)

    raw_list = []
    if isinstance(res, dict):
        raw_list = res.get("candles") or res.get("payload", {}).get("candles") or []

    out = []
    for r in raw_list:
        try:
            if isinstance(r[0], (int, float)):
                ep = r[0] / 1000.0 if r[0] > 1e11 else r[0]
                t = dt.datetime.fromtimestamp(ep)
            else:
                t = dt.datetime.fromisoformat(str(r[0])[:19])
            vol = float(r[5]) if len(r) > 5 and r[5] is not None else 1.0
            out.append((t, float(r[1]), float(r[2]), float(r[3]), float(r[4]), vol))
        except Exception:
            pass
    return out


def format_tv_candles(c_list):
    # Offset epoch by +19800s (5h30m) so Lightweight Charts renders exact IST timestamps cleanly
    seen = {}
    for item in c_list:
        t, o, h, l, c = item[0], item[1], item[2], item[3], item[4]
        ts = int(t.timestamp()) + 19800
        seen[ts] = {"time": ts, "open": round(o, 2), "high": round(h, 2), "low": round(l, 2), "close": round(c, 2)}
    return [seen[k] for k in sorted(seen.keys())]


# ==============================================================================
# 5. PORTFOLIO, MARGIN & AFFORDABLE LOT CALCULATOR
# ==============================================================================
def extract_margin_cash(m_resp):
    if not isinstance(m_resp, dict):
        return 0.0
    for key in ("clear_cash", "net_available_margin", "available_cash", "net_cash"):
        if m_resp.get(key) is not None:
            try:
                return float(m_resp[key])
            except Exception:
                pass
    for sub in ("fno_margin_details", "equity_margin_details", "payload"):
        node = m_resp.get(sub)
        if isinstance(node, dict):
            for k in ("net_available_margin", "clear_cash", "available_cash", "option_buy_balance"):
                if node.get(k) is not None:
                    try:
                        return float(node[k])
                    except Exception:
                        pass
    return 0.0


def update_affordable_lots():
    cash = BOT_STATE["available_cash"]
    ref_prem = max(BOT_STATE["ce_ltp"], BOT_STATE["pe_ltp"], 200.0)
    cost_per_lot = ref_prem * LOT_SIZE
    if cost_per_lot <= 0 or cash <= 0:
        BOT_STATE["max_affordable_lots"] = 0
    else:
        BOT_STATE["max_affordable_lots"] = min(MAX_LOTS, int(cash // cost_per_lot))


def refresh_portfolio():
    if not groww:
        return
    try:
        if hasattr(groww, "get_available_margin_details"):
            m = groww.get_available_margin_details()
            BOT_STATE["available_cash"] = round(extract_margin_cash(m), 2)
    except Exception:
        pass

    try:
        if hasattr(groww, "get_holdings_for_user"):
            h_res = groww.get_holdings_for_user()
            raw_h = h_res.get("holdings", []) if isinstance(h_res, dict) else (h_res if isinstance(h_res, list) else [])
            parsed_h = []
            for item in raw_h:
                sym = item.get("trading_symbol") or item.get("symbol") or "-"
                qty = float(item.get("quantity", 0))
                avg = float(item.get("average_price", 0))
                ltp = float(item.get("ltp") or item.get("last_price") or avg)
                pnl = round((ltp - avg) * qty, 2)
                parsed_h.append({"symbol": sym, "qty": qty, "avg": round(avg, 2), "ltp": round(ltp, 2), "pnl": pnl})
            BOT_STATE["holdings"] = parsed_h
    except Exception:
        pass

    try:
        if hasattr(groww, "get_positions_for_user"):
            p_res = groww.get_positions_for_user()
            raw_p = p_res.get("positions", []) if isinstance(p_res, dict) else (p_res if isinstance(p_res, list) else [])
            parsed_p = []
            for item in raw_p:
                sym = item.get("trading_symbol") or item.get("symbol") or "-"
                qty = int(float(item.get("quantity") or item.get("net_quantity") or 0))
                avg = float(item.get("average_price") or item.get("net_price") or 0)
                ltp = float(item.get("ltp") or avg)
                parsed_p.append({"symbol": sym, "qty": qty, "avg": round(avg, 2), "ltp": round(ltp, 2)})
            BOT_STATE["positions"] = parsed_p
    except Exception:
        pass

    update_affordable_lots()
    BOT_STATE["portfolio_updated"] = dt.datetime.now().strftime("%H:%M:%S")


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
    except Exception as e:
        if is_403_error(e):
            BOT_STATE["banner_type"] = "danger"
            BOT_STATE["banner_text"] = "API Permission Error (403 Forbidden) — Enable Groww Market Data API Subscription."

    try:
        q_vix = groww.get_quote(exchange=groww.EXCHANGE_NSE, segment=groww.SEGMENT_CASH, trading_symbol="INDIAVIX")
        if isinstance(q_vix, dict):
            v_ltp = q_vix.get("last_price") or q_vix.get("ohlc", {}).get("close", 0)
            if v_ltp:
                BOT_STATE["vix_spot"] = round(float(v_ltp), 2)
                BOT_STATE["vix_change_pct"] = round(float(q_vix.get("day_change_perc", 0)), 2)
    except Exception:
        pass

    # Refresh Nifty intraday VWAP if VWAP filter is enabled or during market hours
    try:
        now = dt.datetime.now()
        if dt.time(9, 16) <= now.time() <= dt.time(15, 30) and now.weekday() < 5:
            nifty_inst = {"symbol": "NIFTY", "groww_symbol": "NSE-NIFTY", "exch": "NSE", "segment": "CASH"}
            nc = candles(nifty_inst, dt.datetime.combine(now.date(), dt.time(9, 15)), now, retries=1)
            if nc:
                tot_pv = sum(((x[2] + x[3] + x[4]) / 3.0) * max(x[5], 1.0) for x in nc)
                tot_v = sum(max(x[5], 1.0) for x in nc)
                if tot_v > 0:
                    BOT_STATE["nifty_vwap"] = round(tot_pv / tot_v, 2)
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


# ==============================================================================
# 6. 5-LEVEL GRID, NEXT POSSIBLE ENTRY & SENTIMENT ENGINE
# ==============================================================================
def build_5_level_grid(opening_high):
    h = round(float(opening_high), 2)
    return {
        "p6": round(h + 6.0, 2),
        "hi": h,
        "m6": round(max(0.5, h - 6.0), 2),
        "m12": round(max(0.5, h - 12.0), 2),
        "m24": round(max(0.5, h - 24.0), 2),
    }


def evaluate_leg_grid(leg_key, candle_tuple, grid, trades_done):
    """
    Computes Next Possible Entry, Label, Distance (pts), and Market Sentiment
    using the 5-Level Grid (P6, HI, M6, M12, M24) and strict candle body values.
    """
    if not candle_tuple or not grid or grid.get("hi", 0) <= 0:
        return None, "-", 0.0, "Waiting for Grid"

    _, o, h, l, cl = candle_tuple[:5]
    body_top = max(o, cl)
    hi = grid["hi"]
    p6 = grid["p6"]
    m6 = grid["m6"]
    m12 = grid["m12"]
    m24 = grid["m24"]

    # Determine target trigger level based on current close position in the 5-Level Grid
    if cl >= hi:
        lvl, lbl = p6, "P6 (H+6)"
        sent = "Bullish Breakout (Above HI)" if cl >= p6 else "Breakout Zone (HI -> P6)"
    elif cl >= m6:
        lvl, lbl = (p6, "P6 (H+6)") if trades_done > 0 else (hi, "HI (H)")
        sent = "Strong Upper Zone (M6 -> HI)"
    elif cl >= m12:
        lvl, lbl = (hi, "HI (H)") if trades_done > 0 else (m6, "M6 (H-6)")
        sent = "Mid Pullback Zone (M12 -> M6)"
    elif cl >= m24:
        lvl, lbl = m6, "M6 (H-6)"
        sent = "Deep Pullback (M24 -> M12)"
    else:
        lvl, lbl = m6 if trades_done == 0 else m12, "M6 (H-6)" if trades_done == 0 else "M12 (H-12)"
        sent = "Weak (Below M24)"

    dist = round(max(0.0, lvl - body_top), 2)
    prefix = leg_key.upper()
    BOT_STATE[f"{leg_key.lower()}_next_entry"] = lvl
    BOT_STATE[f"{leg_key.lower()}_next_label"] = lbl
    BOT_STATE[f"{leg_key.lower()}_dist"] = dist
    BOT_STATE[f"{leg_key.lower()}_sentiment"] = f"{prefix}: {sent}"
    return lvl, lbl, dist, sent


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
    # Keep markers sorted by timestamp as required by TradingView Lightweight Charts
    BOT_STATE[key] = sorted(BOT_STATE[key], key=lambda m: m["time"])


# ==============================================================================
# 7. ORDER EXECUTION & EMERGENCY SAFETY GUARDRAILS (atexit, bail_unprotected)
# ==============================================================================
def place_groww_order(inst, side, otype, qty, price=0.0, trigger=None):
    if BOT_STATE["paper_mode"]:
        oid = f"PAPER-{int(time.time()*1000)}"
        log(f"📝 [PAPER] {side} {inst['symbol']} ({qty} Qty) {otype} price={price} trig={trigger}")
        return oid

    order_type = (
        groww.ORDER_TYPE_STOP_LOSS if otype == "SL"
        else (groww.ORDER_TYPE_LIMIT if otype == "LIMIT" else groww.ORDER_TYPE_MARKET)
    )
    txn_type = groww.TRANSACTION_TYPE_BUY if side == "BUY" else groww.TRANSACTION_TYPE_SELL
    params = {
        "trading_symbol": inst["symbol"],
        "quantity": int(qty),
        "validity": groww.VALIDITY_DAY,
        "exchange": groww.EXCHANGE_NSE,
        "segment": groww.SEGMENT_FNO,
        "product": groww.PRODUCT_MIS,
        "order_type": order_type,
        "transaction_type": txn_type,
        "price": round(float(price), 1) if otype != "MARKET" else 0.0,
    }
    if trigger is not None:
        params["trigger_price"] = round(float(trigger), 1)

    res = groww.place_order(**params)
    oid = res.get("groww_order_id", "UNKNOWN") if isinstance(res, dict) else str(res)
    log(f"🚀 [LIVE ORDER] {side} {inst['symbol']} ({qty} Qty) {otype} ID={oid}")
    return oid


def cancel_groww_order_safe(order_id):
    if not order_id or str(order_id).startswith("PAPER") or BOT_STATE["paper_mode"]:
        return
    try:
        if hasattr(groww, "cancel_order"):
            groww.cancel_order(segment=groww.SEGMENT_FNO, groww_order_id=order_id)
            log(f"⚪ Cancelled pending Groww order ID={order_id}")
    except Exception as e:
        log(f"Cancel order note ({order_id}): {e}")


def bail_unprotected(inst, qty, reason="Emergency Unprotected Bailout"):
    log(f"🚨 BAILOUT: Force Market SELL on {inst['symbol']} ({reason})", alert=True)
    try:
        place_groww_order(inst, "SELL", "MARKET", qty)
    except Exception as e:
        log(f"CRITICAL: Bailout market sell failed for {inst['symbol']}: {e}", alert=True)


def square_off_open():
    """atexit & emergency crash protection: closes any filled open intraday trade."""
    try:
        if BOT_STATE.get("active_trade"):
            leg_k = BOT_STATE.get("active_leg")
            inst = ACTIVE_INSTRUMENTS.get(leg_k)
            qty = BOT_STATE.get("lots", 1) * LOT_SIZE
            if BOT_STATE.get("live_entry_oid") and not BOT_STATE.get("order_filled"):
                cancel_groww_order_safe(BOT_STATE["live_entry_oid"])
            elif BOT_STATE.get("order_filled") and inst:
                log(f"🛑 Emergency atexit square-off triggered for {inst['symbol']}", alert=True)
                place_groww_order(inst, "SELL", "MARKET", qty)
            BOT_STATE["active_trade"] = False
            BOT_STATE["order_filled"] = False
    except Exception:
        pass


atexit.register(square_off_open)


# ==============================================================================
# 8. PRE-MARKET & OFF-HOURS LAST SESSION PREVIEW LOADER
# ==============================================================================
def load_last_session_preview(master=None):
    if not groww:
        return False
    try:
        if master is None:
            master = get_scrip_master()
        nifty = {"symbol": "NIFTY", "groww_symbol": "NSE-NIFTY", "exch": "NSE", "segment": "CASH"}
        today = dt.date.today()

        for back in range(0, 7):
            d = today - dt.timedelta(days=back)
            if d.weekday() >= 5:
                continue
            # Skip today if before 9:30 AM so pre-market (9:00-9:29 AM) displays full previous session preview
            if back == 0 and dt.datetime.now().time() < dt.time(9, 30):
                continue

            day_candles = candles(
                nifty,
                dt.datetime.combine(d, dt.time(9, 15)),
                dt.datetime.combine(d, dt.time(15, 30)),
                retries=2,
            )
            if not day_candles:
                continue

            c_928 = [x for x in day_candles if x[0].time() >= STRIKE_TIME]
            ref_close = c_928[0][4] if c_928 else day_candles[-1][4]
            BOT_STATE["nifty_spot"] = BOT_STATE["nifty_spot"] or round(day_candles[-1][4], 2)

            expiry, is_exp = pick_expiry(master, d)
            offset = compute_itm_offset(d, is_exp)
            atm = round(ref_close / 50) * 50
            ce_st, pe_st = atm - offset, atm + offset

            ce_inst = get_opt(master, expiry, ce_st, "CE")
            pe_inst = get_opt(master, expiry, pe_st, "PE")
            if not ce_inst or not pe_inst:
                continue

            BOT_STATE["expiry"] = expiry.strftime("%Y-%m-%d")
            BOT_STATE["is_expiry_day"] = is_exp
            BOT_STATE["itm_offset"] = offset
            BOT_STATE["ce_strike"] = ce_st
            BOT_STATE["pe_strike"] = pe_st
            BOT_STATE["ce_symbol"] = ce_inst["symbol"]
            BOT_STATE["pe_symbol"] = pe_inst["symbol"]
            BOT_STATE["preview_mode"] = True
            BOT_STATE["preview_date"] = f"{d.strftime('%Y-%m-%d (%a)')}"

            for k, inst in [("CE", ce_inst), ("PE", pe_inst)]:
                oc = candles(
                    inst,
                    dt.datetime.combine(d, dt.time(9, 15)),
                    dt.datetime.combine(d, dt.time(15, 30)),
                    retries=2,
                )
                if oc:
                    rng = [x for x in oc if START_RANGE <= x[0].time() <= END_RANGE]
                    hi_val = max(x[2] for x in (rng if rng else oc[:15]))
                    grid = build_5_level_grid(hi_val)
                    lk = k.lower()
                    BOT_STATE[f"{lk}_grid"] = grid
                    BOT_STATE[f"{lk}_candles"] = format_tv_candles(oc)
                    BOT_STATE[f"{lk}_ltp"] = round(oc[-1][4], 2)
                    evaluate_leg_grid(k, oc[-1], grid, 0)

            log(f"📊 Loaded 5-Level Grid preview session from {BOT_STATE['preview_date']}.")
            update_affordable_lots()
            return True
    except Exception as e:
        log(f"Preview session note: {e}")
    return False


# ==============================================================================
# 9. CORE TRADE MANAGEMENT (STRICT BODY ENTRY/SL + WICK TARGET + OPTIONAL TRAIL)
# ==============================================================================
def check_optional_filters_allow(leg_key):
    f = BOT_STATE["filters"]
    now = dt.datetime.now()

    # 1. Expiry Day 2:00 PM Cutoff
    if f.get("expiry_cutoff") and BOT_STATE.get("is_expiry_day") and now.time() >= EXPIRY_NOON_CUTOFF:
        return False, "Expiry 2:00 PM Cutoff Active"

    # 2. 2-SL Cooldown (30 mins)
    if f.get("sl_cooldown") and BOT_STATE.get("cooldown_until"):
        try:
            cd_dt = dt.datetime.fromisoformat(BOT_STATE["cooldown_until"])
            if now < cd_dt:
                rem = int((cd_dt - now).total_seconds() // 60) + 1
                return False, f"2-SL Cooldown ({rem}m left)"
            else:
                BOT_STATE["cooldown_until"] = ""
                BOT_STATE["consecutive_sl"] = 0
        except Exception:
            BOT_STATE["cooldown_until"] = ""

    # 3. Nifty Spot VWAP Trend Filter
    if f.get("vwap_filter") and BOT_STATE["nifty_spot"] > 0 and BOT_STATE["nifty_vwap"] > 0:
        if leg_key == "CE" and BOT_STATE["nifty_spot"] < BOT_STATE["nifty_vwap"]:
            return False, f"VWAP Filter (Spot {BOT_STATE['nifty_spot']} < VWAP {BOT_STATE['nifty_vwap']})"
        if leg_key == "PE" and BOT_STATE["nifty_spot"] > BOT_STATE["nifty_vwap"]:
            return False, f"VWAP Filter (Spot {BOT_STATE['nifty_spot']} > VWAP {BOT_STATE['nifty_vwap']})"

    return True, "OK"


def refresh_both_charts(today, legs, trades_done):
    now = dt.datetime.now()
    latest = {}
    for k in ("CE", "PE"):
        inst = legs.get(k)
        if not inst:
            continue
        c_list = candles(inst, dt.datetime.combine(today, dt.time(9, 15)), now, retries=2)
        if c_list:
            lk = k.lower()
            BOT_STATE[f"{lk}_candles"] = format_tv_candles(c_list)
            BOT_STATE[f"{lk}_ltp"] = round(c_list[-1][4], 2)
            evaluate_leg_grid(k, c_list[-1], BOT_STATE[f"{lk}_grid"], trades_done)
            latest[k] = c_list
    update_affordable_lots()
    return latest


def execute_filled_trade(leg_key, inst, fill_price, fill_dt, trade_no, today, legs, reason_prefix=""):
    lots_used = BOT_STATE["lots"]
    qty = lots_used * LOT_SIZE
    sl_pts = float(BOT_STATE["sl_pts"])
    tgt_pts = float(BOT_STATE["tgt_pts"])

    entry_p = round(float(fill_price), 2)
    sl_p = round(entry_p - sl_pts, 2)
    tgt_p = round(entry_p + tgt_pts, 2)
    entry_time_str = fill_dt.strftime("%H:%M:%S")
    mode_tag = "PAPER" if BOT_STATE["paper_mode"] else "LIVE"

    try:
        oid = place_groww_order(inst, "BUY", "LIMIT", qty, price=entry_p + 1.0)
        BOT_STATE["live_entry_oid"] = oid
    except Exception as e:
        log(f"❌ Order placement failed on {inst['symbol']}: {e}", alert=True)
        return 0.0, False

    BOT_STATE["active_trade"] = True
    BOT_STATE["order_filled"] = True
    BOT_STATE["active_leg"] = leg_key
    BOT_STATE["active_symbol"] = inst["symbol"]
    BOT_STATE["entry_price"] = entry_p
    BOT_STATE["sl_price"] = sl_p
    BOT_STATE["tgt_price"] = tgt_p
    BOT_STATE["active_ltp"] = entry_p
    BOT_STATE["active_pts"] = 0.0
    BOT_STATE["trailed_be"] = False
    BOT_STATE["force_square_off"] = False

    add_chart_marker(leg_key, fill_dt, "belowBar", "#bdf56e", "arrowUp", f"BUY @ {entry_p}")
    push_event("entry", f"BUY {leg_key} ({inst['symbol']}) @ {entry_p} | TGT {tgt_p} | SL {sl_p}")
    log(
        f"🟢 [{mode_tag}] {reason_prefix}ENTRY #{trade_no} ({leg_key})\n"
        f"Option: {inst['symbol']} | Lots: {lots_used} ({qty} Qty)\n"
        f"Entry: {entry_p} | 🎯 Target: {tgt_p} | 🛑 SL: {sl_p}",
        alert=True,
    )

    lk = leg_key.lower()
    last_checked_min = fill_dt.replace(second=0, microsecond=0)

    while dt.datetime.now().time() < HARD_EXIT_TIME:
        # Dynamic SL/TGT updates from dashboard sliders
        if not BOT_STATE["trailed_be"]:
            sl_p = round(entry_p - float(BOT_STATE["sl_pts"]), 2)
            BOT_STATE["sl_price"] = sl_p
        tgt_p = round(entry_p + float(BOT_STATE["tgt_pts"]), 2)
        BOT_STATE["tgt_price"] = tgt_p

        # Manual Emergency Square-Off check
        if BOT_STATE.get("force_square_off"):
            exit_p = BOT_STATE["active_ltp"] or entry_p
            bail_unprotected(inst, qty, "Dashboard Emergency Square Off")
            pts = round(exit_p - entry_p, 2)
            exit_t = dt.datetime.now().strftime("%H:%M:%S")
            add_chart_marker(leg_key, dt.datetime.now(), "aboveBar", "#f59e0b", "arrowDown", f"SQ-OFF @ {exit_p}")
            push_event("sl", f"Squared Off {leg_key} @ {exit_p} ({pts:+.2f} pts)")
            record_csv(trade_no, inst["symbol"], leg_key, entry_time_str, entry_p, exit_t, exit_p, "MANUAL EXIT", pts, lots_used)
            _clear_active_trade()
            return pts, False

        time.sleep(4)
        refresh_market_telemetry()
        latest_map = refresh_both_charts(today, legs, trade_no)
        c_list = latest_map.get(leg_key, [])
        if not c_list:
            continue

        cur_t, cur_o, cur_h, cur_l, cur_c = c_list[-1][:5]
        ltp = BOT_STATE[f"{lk}_ltp"] or cur_c
        BOT_STATE["active_ltp"] = ltp
        BOT_STATE["active_pts"] = round(ltp - entry_p, 2)

        # Optional Break-Even Trailing SL (+10 pts wick/LTP -> move SL to Entry + 1.0)
        if BOT_STATE["filters"].get("trail_be") and not BOT_STATE["trailed_be"]:
            if max(cur_h, ltp) >= entry_p + TRAIL_TRIGGER_PTS:
                BOT_STATE["trailed_be"] = True
                sl_p = round(entry_p + TRAIL_LOCK_PTS, 2)
                BOT_STATE["sl_price"] = sl_p
                push_event("trail", f"Trailing SL locked at Break-Even+1 ({sl_p})")
                log(f"🛡️ Trailing SL Activated on {inst['symbol']}! Moved SL to {sl_p} (+10 pts reached).", alert=True)

        # 1. TARGET CHECK — ASYMMETRIC WICK / LTP TRIGGER (Fast profit capture on spikes)
        if max(cur_h, ltp) >= tgt_p:
            place_groww_order(inst, "SELL", "MARKET", qty)
            exit_t = dt.datetime.now().strftime("%H:%M:%S")
            pts = round(tgt_p - entry_p, 2)
            add_chart_marker(leg_key, cur_t, "aboveBar", "#34d399", "arrowDown", f"TGT @ {tgt_p}")
            push_event("target", f"TARGET HIT {leg_key} @ {tgt_p} (+{pts:.2f} pts)")
            log(
                f"✅ [{mode_tag}] TARGET HIT #{trade_no} ({leg_key})\n"
                f"Option: {inst['symbol']} | {entry_p} -> {tgt_p}\n"
                f"Profit: +{pts:.2f} pts (₹{pts * qty:+,.0f})",
                alert=True,
            )
            send_chart_snapshot(leg_key, c_list, BOT_STATE[f"{lk}_grid"], f"✅ TARGET HIT {inst['symbol']} (+{pts:.2f} pts)", entry_p, sl_p, tgt_p)
            record_csv(trade_no, inst["symbol"], leg_key, entry_time_str, entry_p, exit_t, tgt_p, "TARGET HIT", pts, lots_used)
            BOT_STATE["consecutive_sl"] = 0
            _clear_active_trade()
            return pts, False

        # 2. EMERGENCY 3-PT SLIPPAGE GUARDRAIL (Flash crash protection)
        if ltp <= (sl_p - SLIPPAGE_FORCE_PTS):
            bail_unprotected(inst, qty, f"3-pt Slippage Guard ({ltp} <= {sl_p - SLIPPAGE_FORCE_PTS})")
            exit_t = dt.datetime.now().strftime("%H:%M:%S")
            pts = round(ltp - entry_p, 2)
            add_chart_marker(leg_key, cur_t, "aboveBar", "#f87171", "arrowDown", f"FORCE SL @ {ltp}")
            push_event("sl", f"Slippage SL Exit {leg_key} @ {ltp} ({pts:+.2f} pts)")
            record_csv(trade_no, inst["symbol"], leg_key, entry_time_str, entry_p, exit_t, ltp, "FORCE SL EXIT", pts, lots_used)
            _handle_sl_streak()
            _clear_active_trade()
            return pts, True

        # 3. STRICT CANDLE-BODY STOP LOSS CHECK (Evaluated on completed 1-min candle body)
        now_min = dt.datetime.now().replace(second=0, microsecond=0)
        if now_min > last_checked_min and len(c_list) >= 2:
            last_checked_min = now_min
            # Closed candle is c_list[-2] if current minute candle already opened, else c_list[-1]
            closed_c = c_list[-2] if c_list[-1][0] >= now_min else c_list[-1]
            c_dt, c_o, c_h, c_l, c_cl = closed_c[:5]
            body_low = min(c_o, c_cl)

            if body_low <= sl_p:
                place_groww_order(inst, "SELL", "MARKET", qty)
                exit_p = round(min(sl_p, c_cl), 2)
                exit_t = dt.datetime.now().strftime("%H:%M:%S")
                pts = round(exit_p - entry_p, 2)
                reason_lbl = "TRAIL SL HIT" if BOT_STATE["trailed_be"] else "SL HIT (BODY)"
                add_chart_marker(leg_key, c_dt, "aboveBar", "#f87171", "arrowDown", f"SL @ {exit_p}")
                push_event("sl", f"{reason_lbl} {leg_key} @ {exit_p} ({pts:+.2f} pts)")
                log(
                    f"🔴 [{mode_tag}] {reason_lbl} #{trade_no} ({leg_key})\n"
                    f"Option: {inst['symbol']} | {entry_p} -> {exit_p}\n"
                    f"Result: {pts:+.2f} pts (₹{pts * qty:+,.0f})",
                    alert=True,
                )
                send_chart_snapshot(leg_key, c_list, BOT_STATE[f"{lk}_grid"], f"🔴 {reason_lbl} {inst['symbol']} ({pts:+.2f} pts)", entry_p, sl_p, tgt_p)
                record_csv(trade_no, inst["symbol"], leg_key, entry_time_str, entry_p, exit_t, exit_p, reason_lbl, pts, lots_used)
                is_loss = pts < 0
                if is_loss:
                    _handle_sl_streak()
                _clear_active_trade()
                return pts, is_loss

    # 3:18 PM HARD SQUARE-OFF
    exit_p = BOT_STATE["active_ltp"] or entry_p
    place_groww_order(inst, "SELL", "MARKET", qty)
    exit_t = dt.datetime.now().strftime("%H:%M:%S")
    pts = round(exit_p - entry_p, 2)
    add_chart_marker(leg_key, dt.datetime.now(), "aboveBar", "#fbbf24", "arrowDown", f"3:18 EXIT @ {exit_p}")
    log(f"⏰ 3:18 PM Hard Square-Off on {inst['symbol']} @ {exit_p} ({pts:+.2f} pts)", alert=True)
    record_csv(trade_no, inst["symbol"], leg_key, entry_time_str, entry_p, exit_t, exit_p, "3:18 PM EXIT", pts, lots_used)
    _clear_active_trade()
    return pts, False


def _handle_sl_streak():
    BOT_STATE["consecutive_sl"] = BOT_STATE.get("consecutive_sl", 0) + 1
    if BOT_STATE["filters"].get("sl_cooldown") and BOT_STATE["consecutive_sl"] >= 2:
        until = dt.datetime.now() + dt.timedelta(minutes=30)
        BOT_STATE["cooldown_until"] = until.isoformat()
        log(f"⏸️ 2 Consecutive SLs hit — Cooldown active until {until.strftime('%H:%M:%S')}.", alert=True)


def _clear_active_trade():
    BOT_STATE["active_trade"] = False
    BOT_STATE["order_filled"] = False
    BOT_STATE["active_leg"] = "-"
    BOT_STATE["active_symbol"] = "-"
    BOT_STATE["entry_price"] = 0.0
    BOT_STATE["sl_price"] = 0.0
    BOT_STATE["tgt_price"] = 0.0
    BOT_STATE["active_ltp"] = 0.0
    BOT_STATE["active_pts"] = 0.0
    BOT_STATE["trailed_be"] = False
    BOT_STATE["force_square_off"] = False
    BOT_STATE["live_entry_oid"] = None


# ==============================================================================
# 10. MAIN 24x7 TRADING ENGINE (PRE-MARKET -> 9:30 GRID -> 3:18 CLOSE -> NEXT DAY)
# ==============================================================================
def reset_daily_session_state():
    BOT_STATE["day_pnl_pts"] = 0.0
    BOT_STATE["day_pnl_rs"] = 0.0
    BOT_STATE["trades_count"] = 0
    BOT_STATE["trade_history"] = []
    BOT_STATE["ce_markers"] = []
    BOT_STATE["pe_markers"] = []
    BOT_STATE["consecutive_sl"] = 0
    BOT_STATE["cooldown_until"] = ""
    BOT_STATE["preview_mode"] = False
    _clear_active_trade()


def run_single_trading_day():
    today = dt.date.today()
    now_t = dt.datetime.now().time()

    # 1. Weekend Check
    if today.weekday() >= 5:
        BOT_STATE["status"] = "Market Closed (Weekend)"
        BOT_STATE["banner_type"] = "closed"
        BOT_STATE["banner_text"] = f"Weekend Market Closed ({today.strftime('%A')}) — Showing Last Session 5-Level Grid & Portfolio."
        log("ℹ️ Weekend detected. Trading engine locked; loading last session preview.", alert=True)
        load_last_session_preview()
        _idle_until_next_morning(today)
        return

    # 2. Started After 3:18 PM Check
    if now_t >= HARD_EXIT_TIME:
        BOT_STATE["status"] = "Market Hours Completed (3:18 PM Closed)"
        BOT_STATE["banner_type"] = "closed"
        BOT_STATE["banner_text"] = "Market Hours Completed (3:18 PM Closed) — Zero Orders Active. Reviewing Session Charts."
        log("ℹ️ ഇന്നത്തെ മാർക്കറ്റ് സമയം കഴിഞ്ഞിരിക്കുന്നു (After 3:18 PM); ട്രേഡിംഗ് സ്ക്രിപ്റ്റ് റൺ ചെയ്യുന്നതല്ല.", alert=True)
        load_last_session_preview()
        _idle_until_next_morning(today)
        return

    master = get_scrip_master()

    # 3. Pre-Market & Range Formation Window (Before 9:30:05 AM) -> Show Live Preview!
    if dt.datetime.now().time() < dt.time(9, 30, 5):
        BOT_STATE["status"] = "Waiting for 9:30 AM"
        BOT_STATE["banner_type"] = "info"
        BOT_STATE["banner_text"] = "Pre-Market / 9:16–9:29 Range Window Active — Showing Previous Session Preview until 9:30:05 AM."
        load_last_session_preview(master)
        last_tel = 0
        while dt.datetime.now().time() < dt.time(9, 30, 5):
            if time.time() - last_tel >= 15:
                refresh_market_telemetry()
                refresh_portfolio()
                last_tel = time.time()
            time.sleep(1)

    # 4. 9:30:05 AM Strategy Activation
    reset_daily_session_state()
    nifty = {"symbol": "NIFTY", "groww_symbol": "NSE-NIFTY", "exch": "NSE", "segment": "CASH"}
    day_idx = candles(nifty, dt.datetime.combine(today, dt.time(9, 15)), dt.datetime.now(), retries=4)
    if not day_idx:
        if BOT_STATE["banner_type"] != "danger":
            BOT_STATE["status"] = "Market Holiday (NSE Closed)"
            BOT_STATE["banner_type"] = "closed"
            BOT_STATE["banner_text"] = "NSE Trading Holiday — No Live Index Candles Today. Showing Last Session Preview."
            log("ℹ️ ഇന്ന് മാർക്കറ്റ് അവധിയാണ് (NSE Holiday). ട്രേഡിംഗ് സ്ക്രിപ്റ്റ് റൺ ചെയ്യുന്നതല്ല.", alert=True)
        load_last_session_preview(master)
        _idle_until_next_morning(today)
        return

    c_928 = [x for x in day_idx if x[0].time() >= STRIKE_TIME]
    spot_928 = c_928[0][4] if c_928 else day_idx[-1][4]
    expiry, is_exp = pick_expiry(master, today)
    offset = compute_itm_offset(today, is_exp)
    atm = round(spot_928 / 50) * 50
    ce_st, pe_st = atm - offset, atm + offset

    legs = {
        "CE": get_opt(master, expiry, ce_st, "CE"),
        "PE": get_opt(master, expiry, pe_st, "PE"),
    }
    if not all(legs.values()):
        raise RuntimeError(f"Could not resolve Nifty CE {ce_st} / PE {pe_st} for {expiry}")

    ACTIVE_INSTRUMENTS["CE"] = legs["CE"]
    ACTIVE_INSTRUMENTS["PE"] = legs["PE"]
    BOT_STATE["expiry"] = expiry.strftime("%Y-%m-%d")
    BOT_STATE["is_expiry_day"] = is_exp
    BOT_STATE["itm_offset"] = offset
    BOT_STATE["ce_strike"] = ce_st
    BOT_STATE["pe_strike"] = pe_st
    BOT_STATE["ce_symbol"] = legs["CE"]["symbol"]
    BOT_STATE["pe_symbol"] = legs["PE"]["symbol"]

    # Build 9:16 - 9:29 AM 5-Level Grid
    for k, inst in legs.items():
        c_open = candles(inst, dt.datetime.combine(today, START_RANGE), dt.datetime.combine(today, END_RANGE) + dt.timedelta(minutes=1), retries=4)
        if not c_open:
            c_open = candles(inst, dt.datetime.combine(today, dt.time(9, 15)), dt.datetime.now(), retries=3)
        hi_val = max(x[2] for x in c_open)
        grid = build_5_level_grid(hi_val)
        lk = k.lower()
        BOT_STATE[f"{lk}_grid"] = grid
        log(f"📐 {k} ({inst['symbol']}) 5-Level Grid | P6:{grid['p6']} HI:{grid['hi']} M6:{grid['m6']} M12:{grid['m12']} M24:{grid['m24']}", alert=True)

    latest_map = refresh_both_charts(today, legs, 0)
    for k in ("CE", "PE"):
        if latest_map.get(k):
            send_chart_snapshot(k, latest_map[k], BOT_STATE[f"{k.lower()}_grid"], f"📊 9:30 AM 5-Level Grid — {legs[k]['symbol']}")

    BOT_STATE["status"] = "Live Monitoring (5-Level Grid)"
    BOT_STATE["banner_type"] = "info"
    BOT_STATE["banner_text"] = f"Active 5-Level Grid ({offset} ITM) | Watching Strict Candle Body Entry Triggers..."

    reentry_leg = None
    reentry_level = None
    reentry_used = False
    last_eval_min = dt.datetime.now().replace(second=0, microsecond=0)
    stop_reason_type = "closed"
    stop_reason_msg = "Market Closed (3:18 PM Session Complete)"

    # 5. Main Intraday Loop (9:30 AM -> 3:18 PM)
    while dt.datetime.now().time() < HARD_EXIT_TIME:
        pnl = BOT_STATE["day_pnl_pts"]
        t_cnt = BOT_STATE["trades_count"]

        if pnl >= float(BOT_STATE["day_max_profit"]):
            stop_reason_type = "success"
            stop_reason_msg = f"🎯 ഇന്നത്തെ ടാർഗറ്റ് ക്ലിയർ ആയി! (+{pnl:.2f} pts / ₹{BOT_STATE['day_pnl_rs']:+,.0f}) — Trading Paused for Today."
            log(stop_reason_msg, alert=True)
            push_event("target", stop_reason_msg)
            break

        if pnl <= float(BOT_STATE["day_max_loss"]):
            stop_reason_type = "danger"
            stop_reason_msg = f"🛑 Daily Max Loss Reached ({pnl:+.2f} pts / ₹{BOT_STATE['day_pnl_rs']:+,.0f}) — Trading Stopped for Today."
            log(stop_reason_msg, alert=True)
            break

        if t_cnt >= 5 and pnl >= SIDEWAYS_PROFIT:
            stop_reason_type = "success"
            stop_reason_msg = f"✅ Sideways Profit Locked (+{pnl:.2f} pts across {t_cnt} trades) — Stopped Safely."
            log(stop_reason_msg, alert=True)
            break

        # 1-Click Manual Quick Buy Override from Dashboard
        if BOT_STATE.get("manual_buy_leg") in ("CE", "PE") and not BOT_STATE["paused"]:
            m_leg = BOT_STATE["manual_buy_leg"]
            BOT_STATE["manual_buy_leg"] = None
            latest_map = refresh_both_charts(today, legs, t_cnt)
            ltp_now = BOT_STATE[f"{m_leg.lower()}_ltp"]
            if ltp_now > 0:
                BOT_STATE["trades_count"] += 1
                pts, _ = execute_filled_trade(m_leg, legs[m_leg], ltp_now, dt.datetime.now(), BOT_STATE["trades_count"], today, legs, reason_prefix="⚡ QUICK BUY ")
                _accumulate_pnl(pts)
                continue

        if BOT_STATE["paused"]:
            BOT_STATE["status"] = "Paused by User"
            time.sleep(2)
            continue

        # No new entries after 3:00 PM (ENTRY_CUTOFF_TIME)
        if dt.datetime.now().time() >= ENTRY_CUTOFF_TIME:
            BOT_STATE["status"] = "Entry Cutoff (After 3:00 PM — No New Entries)"
            refresh_market_telemetry()
            refresh_both_charts(today, legs, t_cnt)
            time.sleep(10)
            continue

        BOT_STATE["status"] = "Watching Candle Body Triggers..."
        refresh_market_telemetry()
        latest_map = refresh_both_charts(today, legs, t_cnt)

        # Automatic 1-Time Re-Entry Check (Strict Candle Body touching reentry_level)
        if reentry_leg and not reentry_used:
            allow_ok, _ = check_optional_filters_allow(reentry_leg)
            c_re = latest_map.get(reentry_leg, [])
            if allow_ok and len(c_re) >= 2:
                now_m = dt.datetime.now().replace(second=0, microsecond=0)
                closed_c = c_re[-2] if c_re[-1][0] >= now_m else c_re[-1]
                body_high = max(closed_c[1], closed_c[4])
                if body_high >= reentry_level:
                    reentry_used = True
                    BOT_STATE["trades_count"] += 1
                    pts, hit_sl = execute_filled_trade(
                        reentry_leg, legs[reentry_leg], reentry_level, closed_c[0],
                        BOT_STATE["trades_count"], today, legs, reason_prefix="♻️ RE-ENTRY "
                    )
                    _accumulate_pnl(pts)
                    reentry_leg, reentry_level = None, None
                    continue

        # Evaluate Completed 1-Minute Candle Body Triggers (with Smart Opposite-Leg Auto Selection)
        now_min = dt.datetime.now().replace(second=0, microsecond=0)
        if now_min == last_eval_min or dt.datetime.now().second < 3:
            time.sleep(2)
            continue
        last_eval_min = now_min

        mode_dir = BOT_STATE["direction_mode"]
        allowed_legs = ["CE", "PE"] if mode_dir == "AUTO" else [mode_dir]

        candidates = []
        for k in allowed_legs:
            ok, block_msg = check_optional_filters_allow(k)
            if not ok:
                BOT_STATE[f"{k.lower()}_sentiment"] = f"{k}: Blocked — {block_msg}"
                continue
            c_list = latest_map.get(k, [])
            if len(c_list) < 2:
                continue
            closed_c = c_list[-2] if c_list[-1][0] >= now_min else c_list[-1]
            prev_c = c_list[-3] if (c_list[-1][0] >= now_min and len(c_list) >= 3) else c_list[-2]

            grid = BOT_STATE[f"{k.lower()}_grid"]
            # Evaluate target grid level from prior candle state, then check if closed candle BODY crossed/touched it!
            trig_lvl, trig_lbl, _, _ = evaluate_leg_grid(k, prev_c, grid, BOT_STATE["trades_count"])
            # Refresh display badge for current candle
            evaluate_leg_grid(k, closed_c, grid, BOT_STATE["trades_count"])

            if trig_lvl:
                body_top = max(closed_c[1], closed_c[4])
                prev_body_top = max(prev_c[1], prev_c[4])
                # Strict Candle Body Breakout / Touch into level
                if body_top >= trig_lvl and (prev_body_top < trig_lvl or closed_c[4] >= trig_lvl):
                    overshoot = body_top - trig_lvl
                    candidates.append((overshoot, k, trig_lvl, closed_c))

        if candidates:
            # In AUTO mode, pick the strongest body confirmation
            candidates.sort(key=lambda x: x[0], reverse=True)
            _, chosen_k, chosen_lvl, trig_candle = candidates[0]
            fill_p = round(max(chosen_lvl, trig_candle[4]), 2)
            BOT_STATE["trades_count"] += 1
            pts, hit_sl = execute_filled_trade(
                chosen_k, legs[chosen_k], fill_p, trig_candle[0],
                BOT_STATE["trades_count"], today, legs
            )
            _accumulate_pnl(pts)
            grid_hi = BOT_STATE[f"{chosen_k.lower()}_grid"]["hi"]
            if hit_sl and fill_p <= grid_hi:
                reentry_leg = chosen_k
                reentry_level = fill_p
                reentry_used = False
                log(f"🔄 Armed 1-time Re-Entry on {chosen_k} @ {fill_p}")
            else:
                reentry_leg, reentry_level, reentry_used = None, None, False

    # 6. End-of-Day Reporting & CSV Telegram Upload
    BOT_STATE["status"] = stop_reason_msg
    BOT_STATE["banner_type"] = stop_reason_type
    BOT_STATE["banner_text"] = stop_reason_msg
    csv_file = os.path.join(BASE_DIR, f"trades_{today}.csv")
    summary = (
        f"📊 A-R-S Day Summary ({today})\n"
        f"Trades: {BOT_STATE['trades_count']} | Net PnL: {BOT_STATE['day_pnl_pts']:+.2f} pts (₹{BOT_STATE['day_pnl_rs']:+,.2f})"
    )
    log(summary, alert=True)
    if os.path.exists(csv_file):
        send_tg_doc(csv_file, caption=summary)

    _idle_until_next_morning(today)


def _accumulate_pnl(pts):
    lots_used = BOT_STATE["lots"]
    BOT_STATE["day_pnl_pts"] = round(BOT_STATE["day_pnl_pts"] + pts, 2)
    BOT_STATE["day_pnl_rs"] = round(BOT_STATE["day_pnl_rs"] + (pts * lots_used * LOT_SIZE), 2)


def _idle_until_next_morning(ref_day):
    """Keeps Web Dashboard & Portfolio sync alive every 60s; wakes at 8:55 AM next day for Auto Token Refresh."""
    while True:
        now = dt.datetime.now()
        if now.date() > ref_day and now.time() >= DAILY_TOKEN_REFRESH_TIME:
            log("🌅 New Day 8:55 AM IST reached — Refreshing Groww TOTP Access Token...")
            try:
                login(silent=True)
            except Exception as e:
                log(f"❌ 8:55 AM Auto Token Refresh error: {e}", alert=True)
            return
        refresh_portfolio()
        refresh_market_telemetry()
        time.sleep(60)


# ==============================================================================
# 11. FLASK WEB SERVER & MATTE OBSIDIAN + LIME-MINT RESPONSIVE UI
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
                    "msg": f"Insufficient Groww Margin (₹{BOT_STATE['available_cash']:,.2f}). Max affordable: {max_aff} Lot(s)."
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
      --lime-dark: #162412;
    }
    body {
      font-family: 'Inter', system-ui, sans-serif;
      background-color: var(--bg-obsidian);
      color: #e2e8f0;
      overflow-x: hidden;
    }
    .mono { font-family: 'JetBrains Mono', monospace; }
    .obs-card {
      background: var(--bg-card);
      border: 1px solid var(--border-obs);
      border-radius: 14px;
    }
    .obs-tile {
      background: var(--bg-tile);
      border: 1px solid var(--border-obs);
      border-radius: 14px;
      transition: all 0.18s ease;
    }
    .obs-tile:hover { border-color: #364d3c; }
    .obs-tile.active-lime {
      background: linear-gradient(145deg, #c6f87e 0%, #a5eb4b 100%);
      color: #0b120c;
      border-color: #d6fb9f;
      box-shadow: 0 0 24px rgba(189, 245, 110, 0.22);
    }
    .lime-btn {
      background: var(--lime-mint);
      color: #0b120c;
      font-weight: 700;
      transition: all 0.15s ease;
    }
    .lime-btn:hover { filter: brightness(1.06); }
    .nav-item.active {
      background: #1a261d;
      color: var(--lime-mint);
      border-left: 3px solid var(--lime-mint);
    }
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
          <div class="text-[10px] tracking-widest text-[#8fa395] uppercase mt-1">ALGO TERMINAL</div>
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

    <!-- STICKY TOP HEADER (MOBILE + DESKTOP) -->
    <header class="sticky top-0 z-30 bg-[#0e1310]/95 backdrop-blur border-b border-[#1e2a22] px-3 sm:px-6 py-2.5">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <!-- Brand & Mode Badge -->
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

        <!-- Telemetry & Quick Header Actions -->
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

          <!-- Paper <-> Live Segmented Pill -->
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

    <!-- TOP ACTION TILES (OBSIDIAN & LIME-MINT) -->
    <section class="px-3 sm:px-6 mt-3 grid grid-cols-2 sm:grid-cols-3 xl:grid-cols-6 gap-2.5">
      <button onclick="setDirection('AUTO')" id="tile-AUTO" class="obs-tile active-lime p-3 text-left min-h-[58px] flex items-center gap-2.5">
        <span class="text-lg">⚡</span>
        <div>
          <div class="text-xs font-extrabold leading-tight">AUTO</div>
          <div class="text-[10px] opacity-80">Smart Switch</div>
        </div>
      </button>

      <button onclick="setDirection('CE')" id="tile-CE" class="obs-tile p-3 text-left min-h-[58px] flex items-center gap-2.5">
        <span class="text-lg text-emerald-400">📈</span>
        <div>
          <div class="text-xs font-bold leading-tight">CALL (CE)</div>
          <div class="text-[10px] text-slate-400">CE Leg Only</div>
        </div>
      </button>

      <button onclick="setDirection('PE')" id="tile-PE" class="obs-tile p-3 text-left min-h-[58px] flex items-center gap-2.5">
        <span class="text-lg text-rose-400">📉</span>
        <div>
          <div class="text-xs font-bold leading-tight">PUT (PE)</div>
          <div class="text-[10px] text-slate-400">PE Leg Only</div>
        </div>
      </button>

      <button onclick="requestPaperSwitch(!currentPaperMode)" id="tile-mode" class="obs-tile p-3 text-left min-h-[58px] flex items-center justify-between">
        <div class="flex items-center gap-2">
          <span class="text-lg">🛡️</span>
          <div>
            <div id="tile-mode-lbl" class="text-xs font-bold">Paper Mode</div>
            <div class="text-[10px] text-slate-400">Tap to switch</div>
          </div>
        </div>
        <div id="mode-dot" class="w-3 h-3 rounded-full bg-amber-400"></div>
      </button>

      <button onclick="sendControl({action:'toggle_pause'})" id="tile-pause" class="obs-tile p-3 text-left min-h-[58px] flex items-center gap-2.5">
        <span id="pause-icon" class="text-lg">⏸</span>
        <div>
          <div id="pause-lbl" class="text-xs font-bold">Pause</div>
          <div class="text-[10px] text-slate-400">Spacebar</div>
        </div>
      </button>

      <button onclick="confirmSquareOff()" class="obs-tile p-3 text-left min-h-[58px] flex items-center gap-2.5 border-rose-900/60 bg-rose-950/20 hover:bg-rose-900/30">
        <span class="text-lg">🛑</span>
        <div>
          <div class="text-xs font-bold text-rose-300">Square Off</div>
          <div class="text-[10px] text-rose-400/80">Emergency Exit</div>
        </div>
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

      <!-- Card 2: Active Trade Risk/Reward + 1-Click Quick Buy -->
      <div class="obs-card p-4 flex flex-col justify-between">
        <div class="flex justify-between items-center">
          <span class="text-[11px] font-semibold uppercase tracking-wider text-[#8fa395]">Active Trade & Quick Scalp</span>
          <span id="trail-badge" class="hidden text-[10px] px-1.5 py-0.5 rounded bg-emerald-500/20 text-emerald-300 font-bold">TRAILED BE</span>
        </div>
        <div class="my-2">
          <div id="active-title" class="text-xl font-extrabold mono text-white">IDLE</div>
          <div id="active-sub" class="text-xs text-[#8fa395] mt-0.5">Body Trigger for Entry/SL • Wick for TGT</div>
        </div>

        <!-- Risk/Reward Gauge -->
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

        <!-- 1-Click Manual Quick Buy Buttons -->
        <div class="grid grid-cols-2 gap-2 pt-1 border-t border-[#1e2a22]">
          <button onclick="quickBuy('CE')" class="py-1.5 px-2 rounded-lg bg-emerald-500/15 hover:bg-emerald-500/25 border border-emerald-500/30 text-emerald-300 text-xs font-bold transition min-h-[36px]">⚡ Quick Buy CE</button>
          <button onclick="quickBuy('PE')" class="py-1.5 px-2 rounded-lg bg-rose-500/15 hover:bg-rose-500/25 border border-rose-500/30 text-rose-300 text-xs font-bold transition min-h-[36px]">⚡ Quick Buy PE</button>
        </div>
      </div>

      <!-- Card 3: Next Possible Entry & 5-Level Grid -->
      <div class="obs-card p-4 flex flex-col justify-between">
        <div class="flex justify-between items-center">
          <span class="text-[11px] font-semibold uppercase tracking-wider text-[#8fa395]">Next Possible Entry</span>
          <span id="vwap-pill" class="text-[10px] mono text-slate-400">VWAP: -</span>
        </div>
        <div class="my-2 space-y-1.5">
          <div id="next-ce-pill" class="px-2.5 py-1 rounded-lg bg-[#bdf56e] text-[#0b120c] font-extrabold text-xs mono inline-block">CE: Waiting...</div>
          <div id="next-pe-pill" class="text-xs mono text-slate-300 block">PE: Waiting...</div>
        </div>
        <div>
          <div class="text-[10px] text-[#8fa395] mb-1">5-Level Grid Preview (CE)</div>
          <div class="grid grid-cols-5 gap-1 text-center mono text-[10px]">
            <div class="bg-[#18221b] p-1 rounded border border-[#233227]"><div class="text-[#8fa395]">P6</div><div id="g-p6" class="font-bold text-[#bdf56e]">-</div></div>
            <div class="bg-[#18221b] p-1 rounded border border-[#233227]"><div class="text-[#8fa395]">HI</div><div id="g-hi" class="font-bold text-sky-400">-</div></div>
            <div class="bg-[#18221b] p-1 rounded border border-[#233227]"><div class="text-[#8fa395]">M6</div><div id="g-m6" class="font-bold text-slate-200">-</div></div>
            <div class="bg-[#18221b] p-1 rounded border border-[#233227]"><div class="text-[#8fa395]">M12</div><div id="g-m12" class="font-bold text-amber-300">-</div></div>
            <div class="bg-[#18221b] p-1 rounded border border-[#233227]"><div class="text-[#8fa395]">M24</div><div id="g-m24" class="font-bold text-sky-400">-</div></div>
          </div>
        </div>
      </div>

      <!-- Card 4: Balance-Checked 1-50 Lot Control + Live SL/Target Adjuster -->
      <div class="obs-card p-4 flex flex-col justify-between">
        <div class="flex justify-between items-center">
          <span class="text-[11px] font-semibold uppercase tracking-wider text-[#8fa395]">Lot & Risk Control</span>
          <span id="max-lot-lbl" class="text-[10px] mono text-[#bdf56e]">Max: 1 Lot</span>
        </div>
        <div class="my-1">
          <div class="text-[10px] text-[#8fa395]">Groww Available Margin</div>
          <div id="cash-val" class="text-xl font-extrabold mono text-white">₹0.00</div>
        </div>

        <!-- 1-50 Lot Selector -->
        <div class="flex items-center justify-between gap-1.5 bg-[#0e1310] p-1.5 rounded-xl border border-[#212e25]">
          <span id="lot-qty-lbl" class="text-[11px] mono font-bold text-slate-200 pl-1">1 Lot (65)</span>
          <div class="flex items-center gap-1">
            <button onclick="stepLots(-1)" class="w-7 h-7 rounded-lg bg-[#1a241d] text-white font-bold">-</button>
            <input id="lots-input" type="number" min="1" max="50" value="1" class="w-11 h-7 text-center mono text-xs font-bold bg-[#0b0f0c] border border-[#26352b] rounded-lg text-white" />
            <button onclick="stepLots(1)" class="w-7 h-7 rounded-lg bg-[#1a241d] text-white font-bold">+</button>
            <button onclick="applyLots()" class="lime-btn px-2.5 h-7 rounded-lg text-xs">Set</button>
          </div>
        </div>

        <!-- Live Target & SL Inputs -->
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

    <!-- OPTIONAL STRATEGY FILTERS BAR (FOR COMPOUNDING & CHOP PROTECTION) -->
    <section id="sec-filters" class="px-3 sm:px-6 mt-3">
      <div class="obs-card p-3 flex flex-wrap items-center justify-between gap-2">
        <div class="text-xs font-bold text-slate-200 flex items-center gap-2">
          <span>🎛️ Optional Strategy Add-Ons</span>
          <span class="text-[11px] font-normal text-[#8fa395]">(Core 5-Level Grid stays active; toggle filters anytime)</span>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <button onclick="toggleFilter('trail_be')" id="flt-trail_be" class="px-3 py-1.5 rounded-xl text-xs font-semibold border border-[#243328] bg-[#151e18] text-slate-300 min-h-[36px]">🛡️ Trail BE (+10 pts): OFF</button>
          <button onclick="toggleFilter('vwap_filter')" id="flt-vwap_filter" class="px-3 py-1.5 rounded-xl text-xs font-semibold border border-[#243328] bg-[#151e18] text-slate-300 min-h-[36px]">📊 Nifty VWAP Filter: OFF</button>
          <button onclick="toggleFilter('sl_cooldown')" id="flt-sl_cooldown" class="px-3 py-1.5 rounded-xl text-xs font-semibold border border-[#243328] bg-[#151e18] text-slate-300 min-h-[36px]">⏸️ 2-SL Cooldown: OFF</button>
          <button onclick="toggleFilter('expiry_cutoff')" id="flt-expiry_cutoff" class="px-3 py-1.5 rounded-xl text-xs font-semibold border border-[#243328] bg-[#151e18] text-slate-300 min-h-[36px]">⏰ Expiry 2PM Cutoff: OFF</button>
        </div>
      </div>
    </section>

    <!-- MOBILE SWIPEABLE / TABBED CHART SWITCHER -->
    <div class="px-3 mt-3 flex lg:hidden gap-2">
      <button onclick="setMobileChart('CE')" id="mob-tab-CE" class="flex-1 py-2.5 rounded-xl font-bold text-xs bg-[#bdf56e] text-[#0b120c]">📈 CALL (CE) Chart</button>
      <button onclick="setMobileChart('PE')" id="mob-tab-PE" class="flex-1 py-2.5 rounded-xl font-bold text-xs bg-[#151e18] text-slate-300 border border-[#233227]">📉 PUT (PE) Chart</button>
    </div>

    <!-- DUAL TRADINGVIEW CANDLESTICK CHARTS -->
    <section id="sec-charts" class="px-3 sm:px-6 mt-3 grid grid-cols-1 lg:grid-cols-2 gap-3">

      <!-- CALL (CE) CHART CARD -->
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

      <!-- PUT (PE) CHART CARD -->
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

        <!-- Trades Table -->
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

        <!-- System Logs Console -->
        <div id="tab-logs" class="hidden p-3">
          <div id="logs-box" class="bg-[#090d0a] border border-[#1d2820] rounded-xl p-3 h-64 overflow-y-auto mono text-[11px] space-y-1 text-slate-300"></div>
        </div>
      </div>
    </section>
  </div>

  <!-- MOBILE BOTTOM NAVIGATION BAR (THUMB-FRIENDLY APP VIEW) -->
  <nav class="lg:hidden fixed bottom-0 inset-x-0 z-40 bg-[#0e1310]/95 backdrop-blur border-t border-[#212e25] grid grid-cols-5 text-[10px] font-semibold text-slate-400 py-1.5">
    <button onclick="scrollToSection('sec-top')" class="flex flex-col items-center py-1 text-[#bdf56e]">
      <span class="text-base">⊞</span><span>Terminal</span>
    </button>
    <button onclick="scrollToSection('sec-charts')" class="flex flex-col items-center py-1">
      <span class="text-base">📈</span><span>Charts</span>
    </button>
    <button onclick="scrollToSection('sec-filters')" class="flex flex-col items-center py-1">
      <span class="text-base">🎛️</span><span>Filters</span>
    </button>
    <button onclick="togglePortfolio(true)" class="flex flex-col items-center py-1">
      <span class="text-base">💼</span><span>Portfolio</span>
    </button>
    <button onclick="openLogsTab()" class="flex flex-col items-center py-1">
      <span class="text-base">📟</span><span>Logs</span>
    </button>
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

  <!-- CONFIRMATION MODAL FOR PAPER -> LIVE REAL MONEY SWITCH -->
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
    let mobileActiveChart = 'CE';
    let expandedChart = null;
    let userEditingInputs = false;

    // Audio Chime Synthesizer (Web Audio API)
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

    // Live IST Clock (1s tick)
    setInterval(() => {
      const ist = new Date().toLocaleTimeString('en-IN', { timeZone: 'Asia/Kolkata', hour12: true });
      document.getElementById('top-clock').textContent = ist;
      document.getElementById('sidebar-clock').textContent = '🕒 ' + ist + ' IST';
    }, 1000);

    // TradingView Lightweight Charts Setup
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
        addL(grid.p6, 'P6', '#64748b', LightweightCharts.LineStyle.Dotted, 1);
        addL(grid.hi, 'HI', '#38bdf8', LightweightCharts.LineStyle.Solid, 1);
        addL(grid.m6, 'M6', '#64748b', LightweightCharts.LineStyle.Dotted, 1);
        addL(grid.m12, 'M12', '#eab308', LightweightCharts.LineStyle.Solid, 1);
        addL(grid.m24, 'M24', '#38bdf8', LightweightCharts.LineStyle.Dotted, 1);
      }
      if (nextEntry > 0 && !isActive) {
        addL(nextEntry, `NEXT ENTRY: ${nextEntry} [${nextLabel}]`, '#bdf56e', LightweightCharts.LineStyle.Dashed, 2);
      }
      if (isActive) {
        addL(ent, 'ENTRY', '#ffffff', LightweightCharts.LineStyle.Solid, 2);
        addL(tgt, 'TGT', '#22c55e', LightweightCharts.LineStyle.Dashed, 2);
        addL(sl, 'SL (BODY)', '#ef4444', LightweightCharts.LineStyle.Dashed, 2);
      }
    }

    // Controls & API Helpers
    async function sendControl(payload) {
      try {
        const r = await fetch('/api/control', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload)
        });
        const res = await r.json();
        if (!res.ok) {
          showToast(res.msg || 'Action rejected', 'sl');
          playChime('sl');
        } else {
          pollState();
        }
      } catch (e) {
        showToast('Network error contacting bot', 'sl');
      }
    }

    function setDirection(mode) { sendControl({ action: 'set_direction', mode }); }
    function toggleFilter(key) { sendControl({ action: 'toggle_filter', key }); }
    function quickBuy(leg) { sendControl({ action: 'quick_buy', leg }); }

    function confirmSquareOff() {
      if (confirm('Emergency Square-Off active position at Market immediately?')) {
        sendControl({ action: 'square_off' });
      }
    }

    function requestPaperSwitch(toPaper) {
      if (toPaper === currentPaperMode) return;
      if (!toPaper) {
        const m = document.getElementById('live-modal');
        m.classList.remove('hidden');
        m.classList.add('flex');
      } else {
        sendControl({ action: 'toggle_paper', paper_mode: true });
      }
    }
    function closeLiveModal() {
      const m = document.getElementById('live-modal');
      m.classList.add('hidden');
      m.classList.remove('flex');
    }
    function confirmLiveSwitch() {
      closeLiveModal();
      sendControl({ action: 'toggle_paper', paper_mode: false });
    }

    function stepLots(delta) {
      const inp = document.getElementById('lots-input');
      let v = parseInt(inp.value || '1', 10) + delta;
      v = Math.max(1, Math.min(50, v));
      inp.value = v;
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

    // Layout & Mobile View Helpers
    function setMobileChart(leg) {
      mobileActiveChart = leg;
      const cCard = document.getElementById('card-chart-CE');
      const pCard = document.getElementById('card-chart-PE');
      const bCE = document.getElementById('mob-tab-CE');
      const bPE = document.getElementById('mob-tab-PE');
      if (leg === 'CE') {
        cCard.classList.remove('hidden');
        pCard.classList.add('hidden');
        bCE.className = 'flex-1 py-2.5 rounded-xl font-bold text-xs bg-[#bdf56e] text-[#0b120c]';
        bPE.className = 'flex-1 py-2.5 rounded-xl font-bold text-xs bg-[#151e18] text-slate-300 border border-[#233227]';
      } else {
        pCard.classList.remove('hidden');
        cCard.classList.add('hidden');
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
        cCard.classList.remove('lg:hidden');
        pCard.classList.remove('lg:hidden');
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

    function openLogsTab() {
      switchBottomTab('logs');
      scrollToSection('sec-bottom');
    }

    function scrollToSection(id) {
      const el = document.getElementById(id);
      if (el) el.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }

    function togglePortfolio(open) {
      const dr = document.getElementById('port-drawer');
      const bd = document.getElementById('port-backdrop');
      if (open) {
        bd.classList.remove('hidden');
        dr.classList.remove('translate-x-full');
      } else {
        bd.classList.add('hidden');
        dr.classList.add('translate-x-full');
      }
    }

    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') { togglePortfolio(false); closeLiveModal(); }
      if (e.code === 'Space' && !['INPUT', 'TEXTAREA'].includes(document.activeElement.tagName)) {
        e.preventDefault();
        sendControl({ action: 'toggle_pause' });
      }
    });

    // Main Polling Loop
    async function pollState() {
      try {
        const res = await fetch('/api/state');
        if (!res.ok) return;
        const d = await res.json();

        // Events & Audio Chimes
        if (d.last_event && d.last_event.id && d.last_event.id !== lastEventId) {
          if (lastEventId !== 0 && d.last_event.msg) {
            showToast(d.last_event.msg, d.last_event.type);
            playChime(d.last_event.type);
          }
          lastEventId = d.last_event.id;
        }

        // Connection & Mode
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

        // Dynamic Color-Coded Alert Banner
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

        // Market Telemetry
        document.getElementById('nifty-val').textContent = d.nifty_spot > 0 ? d.nifty_spot.toLocaleString('en-IN') : '--';
        const nChg = document.getElementById('nifty-chg');
        nChg.textContent = d.nifty_spot > 0 ? `${d.nifty_change >= 0 ? '+' : ''}${d.nifty_change} (${d.nifty_change_pct}%)` : '';
        nChg.className = `text-[11px] ${d.nifty_change >= 0 ? 'text-emerald-400' : 'text-rose-400'}`;
        document.getElementById('vix-val').textContent = d.vix_spot > 0 ? d.vix_spot.toFixed(2) : '--';
        document.getElementById('vwap-pill').textContent = d.nifty_vwap > 0 ? `VWAP: ${d.nifty_vwap}` : 'VWAP: -';

        // Direction & Pause Tiles
        ['AUTO', 'CE', 'PE'].forEach(m => {
          const t = document.getElementById('tile-' + m);
          if (d.direction_mode === m) t.classList.add('active-lime');
          else t.classList.remove('active-lime');
        });
        document.getElementById('pause-lbl').textContent = d.paused ? 'Resume' : 'Pause';
        document.getElementById('pause-icon').textContent = d.paused ? '▶' : '⏸';

        // Net Day PnL Card
        const pPts = document.getElementById('pnl-pts');
        pPts.textContent = `${d.day_pnl_pts >= 0 ? '+' : ''}${d.day_pnl_pts.toFixed(2)} pts`;
        pPts.className = `text-2xl sm:text-3xl font-extrabold mono ${d.day_pnl_pts >= 0 ? 'text-emerald-400' : 'text-rose-400'}`;
        document.getElementById('pnl-rs').textContent = `(₹${d.day_pnl_rs.toLocaleString('en-IN')})`;
        document.getElementById('trades-badge').textContent = `Filled Trades: ${d.trades_count}`;
        const pctPnl = Math.max(0, Math.min(100, ((d.day_pnl_pts + 60) / 120) * 100));
        document.getElementById('pnl-bar').style.width = `${pctPnl}%`;

        // Active Trade Card
        document.getElementById('trail-badge').classList.toggle('hidden', !d.trailed_be);
        if (d.active_trade) {
          document.getElementById('active-title').textContent = `${d.active_leg} @ ${d.active_ltp} (${d.active_pts >= 0 ? '+' : ''}${d.active_pts} pts)`;
          document.getElementById('active-sub').textContent = d.active_symbol;
          document.getElementById('rr-sl').textContent = `SL: ${d.sl_price}`;
          document.getElementById('rr-ent').textContent = `ENT: ${d.entry_price}`;
          document.getElementById('rr-tgt').textContent = `TGT: ${d.tgt_price}`;
          const span = Math.max(1, d.tgt_price - d.sl_price);
          const prog = Math.max(0, Math.min(100, ((d.active_ltp - d.sl_price) / span) * 100));
          document.getElementById('rr-bar').style.width = `${prog}%`;
        } else {
          document.getElementById('active-title').textContent = `IDLE (${d.direction_mode})`;
          document.getElementById('active-sub').textContent = 'Watching Strict Candle Body Triggers...';
          document.getElementById('rr-sl').textContent = `SL: -${d.sl_pts}`;
          document.getElementById('rr-ent').textContent = 'ENT: -';
          document.getElementById('rr-tgt').textContent = `TGT: +${d.tgt_pts}`;
          document.getElementById('rr-bar').style.width = '0%';
        }

        // Next Entry & 5-Level Grid Card
        document.getElementById('next-ce-pill').textContent = d.ce_next_entry > 0
          ? `CE: ${d.ce_next_entry} (${d.ce_dist} pts away) [${d.ce_next_label}]`
          : 'CE: Waiting for 9:30 Grid';
        document.getElementById('next-pe-pill').textContent = d.pe_next_entry > 0
          ? `PE: ${d.pe_next_entry} (${d.pe_dist} pts away) [${d.pe_next_label}]`
          : 'PE: Waiting for 9:30 Grid';
        const g = d.ce_grid || {};
        ['p6', 'hi', 'm6', 'm12', 'm24'].forEach(k => {
          document.getElementById('g-' + k).textContent = g[k] > 0 ? g[k] : '-';
        });

        // Margin, Lots & Risk Inputs
        document.getElementById('cash-val').textContent = `₹${(d.available_cash || 0).toLocaleString('en-IN', { minimumFractionDigits: 2 })}`;
        document.getElementById('max-lot-lbl').textContent = `Max Affordable: ${d.max_affordable_lots} Lot(s)`;
        document.getElementById('lot-qty-lbl').textContent = `${d.lots} Lot (${d.lots * d.lot_size})`;
        if (!userEditingInputs) {
          document.getElementById('lots-input').value = d.lots;
          document.getElementById('tgt-input').value = d.tgt_pts;
          document.getElementById('sl-input').value = d.sl_pts;
        }

        // Optional Filters Bar
        const fLabels = {
          trail_be: '🛡️ Trail BE (+10 pts)',
          vwap_filter: '📊 Nifty VWAP Filter',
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

        // CE & PE Charts + Markers + Sentiment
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

        // Trades Table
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

        // System Logs
        const lbox = document.getElementById('logs-box');
        if (d.logs) {
          lbox.innerHTML = d.logs.slice().reverse().map(l => `<div>${l}</div>`).join('');
        }

        // Portfolio Drawer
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
# 12. ENTRY POINT (24x7 CLOUD VPS & LOCAL WINDOWS READY)
# ==============================================================================
def main():
    threading.Thread(target=start_web_server, daemon=True).start()
    try:
        login(silent=False)
        refresh_portfolio()
        refresh_market_telemetry()
    except Exception as e:
        BOT_STATE["status"] = f"Login Error: {e}"
        BOT_STATE["banner_type"] = "danger"
        BOT_STATE["banner_text"] = f"Groww Login Failed: {e} (Web Terminal stays online on Port 5000)"
        log(f"❌ Groww Connection Failed: {e}", alert=True)
        while True:
            time.sleep(60)
            try:
                if login(silent=True):
                    break
            except Exception:
                pass

    # Continuous 24x7 daily cycle (auto-refreshes token at 8:55 AM every morning)
    while True:
        try:
            run_single_trading_day()
        except Exception as e:
            log(f"⚠️ Runtime recovery guard caught error: {e}", alert=True)
            square_off_open()
            time.sleep(15)


if __name__ == "__main__":
    main()
