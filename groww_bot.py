import os, json, time, requests, pyotp, threading, urllib.parse, atexit
import datetime as dt
import pandas as pd
import mplfinance as mpf
from flask import Flask, render_template_string, jsonify, request, Response
from growwapi import GrowwAPI

# --- Strategy & Risk Settings ---
PAPER_MODE = True          # Set to False for live real-money orders after testing
LOTS = 1                   # Default 1 Lot (Adjustable 1-100 from Web Dashboard)
LOT_SIZE = 65              # Current Nifty lot size
SL_PTS = 15.0              # 15-point Stop Loss
TGT_PTS = 16.0             # 16-point Target
MAX_DAILY_LOSS = -60.0     # Stop trading for day at -60 pts
MAX_DAILY_PROFIT = 60.0    # Stop trading for day at +60 pts
SIDEWAYS_PROFIT = 16.0

START_RANGE = dt.time(9, 16)
END_RANGE = dt.time(9, 29)
STRIKE_TIME = dt.time(9, 28)
TRADE_START_TIME = dt.time(9, 30)
CANCEL_UNFILLED_TIME = dt.time(15, 0)   # 3:00 PM: Cancel any unfilled entry order
HARD_EXIT_TIME = dt.time(15, 18)        # 3:18 PM: Force square-off any open position

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

def extract_base32_secret(raw_secret):
    if not raw_secret:
        return ""
    val = raw_secret.strip()
    if val.startswith("otpauth://"):
        parsed = urllib.parse.urlparse(val)
        params = urllib.parse.parse_qs(parsed.query)
        val = params.get("secret", [""])[0]
    return val.replace(" ", "").upper()

def load_config():
    config_file = os.path.join(BASE_DIR, 'config.json')
    file_cfg = json.load(open(config_file)) if os.path.exists(config_file) else {}
    raw_totp = os.environ.get("GROWW_TOTP_SECRET") or file_cfg.get("groww_totp_secret", "")
    return {
        "groww_totp_token": (os.environ.get("GROWW_API_KEY") or file_cfg.get("groww_api_key", "")).strip(),
        "groww_totp_secret": extract_base32_secret(raw_totp),
        "tg_token": (os.environ.get("TG_TOKEN") or file_cfg.get("tg_token", "")).strip(),
        "tg_chat_id": (os.environ.get("TG_CHAT_ID") or file_cfg.get("tg_chat_id", "")).strip(),
        "web_user": (os.environ.get("WEB_USER") or file_cfg.get("web_user", "admin")).strip(),
        "web_pass": (os.environ.get("WEB_PASS") or file_cfg.get("web_pass", "admin123")).strip(),
        "gsheet_url": (os.environ.get("GSHEET_URL") or file_cfg.get("gsheet_url", "")).strip()
    }

cfg = load_config()
groww = None

OPEN_POSITION = {
    "active": False,
    "inst": None,
    "qty": 0,
    "sl_order_id": None,
    "tgt_order_id": None
}

BOT_STATE = {
    "status": "Starting...",
    "paper_mode": PAPER_MODE,
    "paused": False,
    "force_exit": False,
    "side_mode": "AUTO",     # "AUTO" (Smart Switch), "CE" (Only Call), "PE" (Only Put)
    "market_closed": False,
    "market_notice": "",
    "preview_date": "",
    "nifty_spot": 0.0,
    "nifty_change": 0.0,
    "nifty_change_pct": 0.0,
    "nifty_high": 0.0,
    "nifty_low": 0.0,
    "vix_spot": 0.0,
    "vix_change_pct": 0.0,
    "nifty_close_928": 0.0,
    "atm": 0,
    "itm_offset": 150,
    "expiry": "-",
    "ce_symbol": "-",
    "pe_symbol": "-",
    "ce_strike": 0,
    "pe_strike": 0,
    "ce_levels": {"p6": 0.0, "hi": 0.0, "m6": 0.0, "m12": 0.0, "m24": 0.0},
    "pe_levels": {"p6": 0.0, "hi": 0.0, "m6": 0.0, "m12": 0.0, "m24": 0.0},
    "ce_ltp": 0.0,
    "pe_ltp": 0.0,
    "ce_next_trigger": 0.0,
    "pe_next_trigger": 0.0,
    "ce_greeks": {"delta": "-", "iv": "-", "oi": "-"},
    "pe_greeks": {"delta": "-", "iv": "-", "oi": "-"},
    "pnl": 0.0,
    "trades_count": 0,
    "lots": LOTS,
    "lot_size": LOT_SIZE,
    "lot_feedback": "",
    "max_affordable_lots": 1,
    "active_trade": "None",
    "active_zone": None,
    "active_leg": None,
    "active_ltp": None,
    "entry_price": None,
    "sl_price": None,
    "tgt_price": None,
    "trade_history": [],
    "ce_candles": [],
    "pe_candles": [],
    "recent_logs": [],
    "portfolio": {
        "available_cash": "₹0.00",
        "raw_cash": 0.0,
        "holdings": [],
        "positions": [],
        "last_updated": "-"
    }
}

# --- Password-Protected Flask Web Dashboard ---
app = Flask(__name__)

@app.before_request
def require_login():
    auth = request.authorization
    if not auth or auth.username != cfg["web_user"] or auth.password != cfg["web_pass"]:
        return Response(
            'Access Denied! Please enter valid Username and Password.',
            401,
            {'WWW-Authenticate': 'Basic realm="A-R-S Nifty 50 Algo Terminal Login"'}
        )

HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="en" class="dark">
<head>
    <title>A-R-S NIFTY 50 ALGO TERMINAL</title>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <script src="https://cdn.tailwindcss.com"></script>
    <script src="https://unpkg.com/lightweight-charts@5.0.0/dist/lightweight-charts.standalone.production.js"></script>
    <style>
        @import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;600;700&display=swap');
        body { font-family: 'Inter', sans-serif; background-color: #090d16; color: #e2e8f0; }
        .mono { font-family: 'JetBrains Mono', monospace; }
        .glass { background: rgba(17, 24, 39, 0.85); border: 1px solid rgba(51, 65, 85, 0.7); backdrop-filter: blur(8px); }
    </style>
</head>
<body class="min-h-screen p-3 md:p-5">

    <!-- Top Navigation & Market Telemetry Bar -->
    <header class="glass rounded-xl p-4 flex flex-wrap items-center justify-between gap-4 shadow-lg">
        <div class="flex flex-wrap items-center gap-3">
            <div class="flex items-center gap-2.5">
                <span class="h-3 w-3 rounded-full bg-emerald-400 animate-pulse" id="status-dot"></span>
                <h1 class="text-lg font-bold tracking-tight text-white">A-R-S NIFTY 50 ALGO TERMINAL</h1>
            </div>
            <span id="mode-badge" class="px-2.5 py-0.5 text-xs font-bold rounded-full bg-amber-500/20 text-amber-300 border border-amber-500/40">PAPER MODE</span>
            <span id="status-text" class="text-xs font-medium px-2.5 py-1 rounded-md bg-slate-800 text-slate-300 border border-slate-700">Initializing...</span>
        </div>

        <!-- Live Nifty, VIX & Live Clock with Seconds -->
        <div class="flex flex-wrap items-center gap-4 bg-slate-900/90 px-4 py-2 rounded-lg border border-slate-800">
            <div>
                <div class="text-[11px] uppercase tracking-wider text-slate-400">NIFTY 50 SPOT</div>
                <div class="flex items-baseline gap-2 mono">
                    <span id="nifty-spot" class="text-base font-bold text-white">--</span>
                    <span id="nifty-chg" class="text-xs font-semibold text-slate-400">--</span>
                </div>
            </div>
            <div class="h-7 w-px bg-slate-800"></div>
            <div>
                <div class="text-[11px] uppercase tracking-wider text-slate-400">INDIA VIX</div>
                <div class="flex items-baseline gap-1.5 mono">
                    <span id="vix-spot" class="text-base font-bold text-amber-300">--</span>
                    <span id="vix-chg" class="text-xs text-slate-400">--</span>
                </div>
            </div>
            <div class="h-7 w-px bg-slate-800"></div>
            <div>
                <div class="text-[11px] uppercase tracking-wider text-slate-400">LIVE TIME (IST)</div>
                <div id="live-clock" class="text-base font-bold mono text-sky-300 tracking-wide">--:--:--</div>
            </div>
        </div>

        <!-- Action Controls, CE/PE Mode Selector & Portfolio Drawer Trigger -->
        <div class="flex flex-wrap items-center gap-2">
            <div class="flex items-center bg-slate-900 p-1 rounded-lg border border-slate-700">
                <button onclick="setSideMode('AUTO')" id="btn-side-AUTO" class="px-2.5 py-1 text-xs font-bold rounded-md bg-sky-600 text-white transition">
                    ⚡ AUTO (Smart Switch)
                </button>
                <button onclick="setSideMode('CE')" id="btn-side-CE" class="px-2.5 py-1 text-xs font-bold rounded-md text-slate-400 hover:text-emerald-300 transition">
                    📈 CALL (CE)
                </button>
                <button onclick="setSideMode('PE')" id="btn-side-PE" class="px-2.5 py-1 text-xs font-bold rounded-md text-slate-400 hover:text-rose-300 transition">
                    📉 PUT (PE)
                </button>
            </div>

            <button onclick="openPortfolioDrawer()" class="px-3.5 py-1.5 text-xs font-semibold rounded-lg bg-sky-600/25 hover:bg-sky-600/40 text-sky-300 border border-sky-500/50 transition flex items-center gap-1.5">
                💼 Portfolio <span id="holdings-count-badge" class="px-1.5 py-0.2 rounded-full bg-sky-500/30 text-[11px] mono">0</span>
            </button>
            <button onclick="toggleAudio()" id="audio-btn" class="px-3 py-1.5 text-xs font-semibold rounded-lg bg-slate-800 hover:bg-slate-700 text-slate-300 border border-slate-700 transition">
                🔇 Sound Off
            </button>
            <button onclick="sendControl('toggle_pause')" id="pause-btn" class="px-3 py-1.5 text-xs font-semibold rounded-lg bg-amber-600/20 hover:bg-amber-600/30 text-amber-300 border border-amber-500/40 transition">
                ⏸ Pause
            </button>
            <button onclick="squareOffConfirm()" id="sqoff-btn" class="px-3 py-1.5 text-xs font-semibold rounded-lg bg-rose-600/20 hover:bg-rose-600/40 text-rose-300 border border-rose-500/40 transition">
                🛑 Square Off
            </button>
        </div>
    </header>

    <!-- Market Closure / Daily Target Banner -->
    <div id="market-banner" class="hidden mt-4 rounded-xl bg-rose-950/80 border border-rose-500/50 px-4 py-3 text-sm font-medium text-rose-200 flex flex-wrap items-center justify-between gap-3">
        <div class="flex items-center gap-3">
            <span class="text-lg" id="banner-icon">⚠️</span>
            <div>
                <span id="market-notice-text"></span>
                <span id="preview-date-badge" class="hidden ml-2 px-2 py-0.5 text-xs font-semibold rounded bg-amber-500/20 text-amber-300 border border-amber-500/40"></span>
            </div>
        </div>
        <button onclick="openPortfolioDrawer()" class="shrink-0 px-3 py-1 text-xs font-semibold rounded-lg bg-white/10 hover:bg-white/20 text-white border border-white/20 transition">
            View Portfolio →
        </button>
    </div>

    <!-- Hero KPI Cards (4 Columns) -->
    <section class="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-4 gap-4 mt-4">
        <div class="glass rounded-xl p-4">
            <div class="flex justify-between items-center">
                <span class="text-xs font-semibold uppercase tracking-wider text-slate-400">Net Day PnL</span>
                <span class="text-xs mono text-slate-400">Filled Trades: <b id="trades-count" class="text-white">0</b></span>
            </div>
            <div id="pnl-val" class="text-2xl font-bold mono mt-2 text-emerald-400">0.00 pts (₹0)</div>
            <div class="text-xs text-slate-400 mt-1">Daily Limits: <span class="mono text-emerald-400">+60 pts</span> / <span class="mono text-rose-400">-60 pts</span></div>
        </div>

        <div class="glass rounded-xl p-4">
            <div class="flex justify-between items-center">
                <span class="text-xs font-semibold uppercase tracking-wider text-slate-400">Active Trade Risk / Reward</span>
                <span id="active-leg-badge" class="text-xs font-bold mono text-slate-400">IDLE</span>
            </div>
            <div id="rr-levels" class="text-xs mono mt-1.5 text-slate-300">Watching Candle Body Triggers...</div>
            <div class="mt-3">
                <div class="flex justify-between text-[11px] mono mb-1">
                    <span class="text-rose-400" id="rr-sl-lbl">SL: --</span>
                    <span class="text-blue-400" id="rr-ent-lbl">ENTRY: --</span>
                    <span class="text-emerald-400" id="rr-tgt-lbl">TGT: --</span>
                </div>
                <div class="w-full h-2.5 bg-slate-800 rounded-full overflow-hidden relative border border-slate-700">
                    <div class="absolute left-1/2 top-0 bottom-0 w-0.5 bg-blue-400 z-10"></div>
                    <div id="rr-bar" class="h-full bg-slate-600 transition-all duration-500" style="width: 50%;"></div>
                </div>
            </div>
        </div>

        <div class="glass rounded-xl p-4">
            <div class="flex justify-between items-center">
                <span class="text-xs font-semibold uppercase tracking-wider text-slate-400">5-Level Grid (Body Trigger)</span>
                <span class="text-xs mono text-sky-400">ATM: <b id="atm-val">-</b> (<span id="itm-val">-</span> ITM)</span>
            </div>
            <div class="mt-2 space-y-1 text-[11px] mono">
                <div class="flex justify-between">
                    <span class="text-emerald-300 font-semibold" id="ce-sym-short">CE: -</span>
                    <span id="ce-hml" class="text-slate-300">H:- M12:- M24:-</span>
                </div>
                <div class="flex justify-between">
                    <span class="text-rose-300 font-semibold" id="pe-sym-short">PE: -</span>
                    <span id="pe-hml" class="text-slate-300">H:- M12:- M24:-</span>
                </div>
            </div>
        </div>

        <!-- Card 4: Groww Margin & Balance-Checked 1-100 Lot Selector -->
        <div class="glass rounded-xl p-4">
            <div class="flex justify-between items-center">
                <span class="text-xs font-semibold uppercase tracking-wider text-slate-400">Groww Margin & Lot Control</span>
                <span class="text-[11px] text-slate-500" id="port-updated">-</span>
            </div>
            <div class="flex items-baseline justify-between mt-1">
                <div id="cash-val" class="text-xl font-bold mono text-sky-400">₹0.00</div>
                <span class="text-[11px] mono text-emerald-300" id="max-lots-badge">Max Possible: -- Lots</span>
            </div>
            
            <div class="mt-2 pt-2 border-t border-slate-800 flex items-center justify-between gap-2">
                <span class="text-xs text-slate-400">Active: <b class="mono text-slate-200" id="lot-info">1 Lot (65)</b></span>
                <div class="flex items-center gap-1">
                    <button onclick="stepLots(-1)" class="w-6 h-6 rounded bg-slate-800 hover:bg-slate-700 text-slate-200 font-bold text-xs border border-slate-700">-</button>
                    <input type="number" id="lots-input" min="1" max="100" value="1" class="w-12 h-6 text-center text-xs mono font-bold bg-slate-950 text-white border border-slate-700 rounded focus:outline-none focus:border-sky-500">
                    <button onclick="stepLots(1)" class="w-6 h-6 rounded bg-slate-800 hover:bg-slate-700 text-slate-200 font-bold text-xs border border-slate-700">+</button>
                    <button onclick="applyLots(false)" class="px-2 h-6 rounded bg-sky-600 hover:bg-sky-500 text-white text-[11px] font-bold transition">Set</button>
                </div>
            </div>
            <div id="lot-feedback" class="hidden mt-1.5 text-[11px] mono text-amber-300 bg-amber-950/60 border border-amber-500/40 rounded px-2 py-1"></div>
        </div>
    </section>

    <!-- Dual TradingView Lightweight Candlestick Charts -->
    <section class="grid grid-cols-1 lg:grid-cols-2 gap-4 mt-4">
        <div class="glass rounded-xl p-4">
            <div class="flex flex-wrap justify-between items-center gap-2 mb-3">
                <div>
                    <span class="text-xs font-bold px-2 py-0.5 rounded bg-emerald-500/20 text-emerald-300 mr-2">CALL (CE)</span>
                    <span id="ce-title" class="text-sm font-bold mono text-white">-</span>
                </div>
                <div class="flex flex-wrap gap-2 text-xs mono text-slate-300">
                    <span>LTP: <b id="ce-ltp" class="text-white">-</b></span>
                    <span>P6: <b id="ce-p6" class="text-cyan-400">-</b></span>
                    <span>H: <b id="ce-high" class="text-sky-400">-</b></span>
                    <span>M6: <b id="ce-m6" class="text-teal-300">-</b></span>
                    <span>M12: <b id="ce-med" class="text-amber-400">-</b></span>
                    <span>M24: <b id="ce-low" class="text-sky-400">-</b></span>
                </div>
            </div>
            <div id="ce-tv-chart" class="w-full h-[320px] rounded-lg overflow-hidden border border-slate-800"></div>
        </div>

        <div class="glass rounded-xl p-4">
            <div class="flex flex-wrap justify-between items-center gap-2 mb-3">
                <div>
                    <span class="text-xs font-bold px-2 py-0.5 rounded bg-rose-500/20 text-rose-300 mr-2">PUT (PE)</span>
                    <span id="pe-title" class="text-sm font-bold mono text-white">-</span>
                </div>
                <div class="flex flex-wrap gap-2 text-xs mono text-slate-300">
                    <span>LTP: <b id="pe-ltp" class="text-white">-</b></span>
                    <span>P6: <b id="pe-p6" class="text-cyan-400">-</b></span>
                    <span>H: <b id="pe-high" class="text-sky-400">-</b></span>
                    <span>M6: <b id="pe-m6" class="text-teal-300">-</b></span>
                    <span>M12: <b id="pe-med" class="text-amber-400">-</b></span>
                    <span>M24: <b id="pe-low" class="text-sky-400">-</b></span>
                </div>
            </div>
            <div id="pe-tv-chart" class="w-full h-[320px] rounded-lg overflow-hidden border border-slate-800"></div>
        </div>
    </section>

    <!-- Bottom Tabbed Section: Algo Trades & Live System Logs -->
    <section class="glass rounded-xl p-4 mt-4">
        <div class="flex flex-wrap gap-2 border-b border-slate-800 pb-3 mb-3">
            <button onclick="switchTab('trades')" id="tab-trades" class="px-3.5 py-1.5 text-xs font-semibold rounded-lg bg-sky-600 text-white">
                🤖 Algo Trades Today (CSV + Optional GSheet)
            </button>
            <button onclick="switchTab('logs')" id="tab-logs" class="px-3.5 py-1.5 text-xs font-semibold rounded-lg bg-slate-800 text-slate-300 hover:bg-slate-700">
                📟 Live System Logs
            </button>
        </div>

        <div id="panel-trades" class="overflow-x-auto">
            <table class="w-full text-left border-collapse">
                <thead>
                    <tr class="text-xs uppercase text-slate-400 border-b border-slate-800">
                        <th class="py-2.5 px-3">#</th>
                        <th class="py-2.5 px-3">Contract</th>
                        <th class="py-2.5 px-3">Entry</th>
                        <th class="py-2.5 px-3">Exit</th>
                        <th class="py-2.5 px-3">Exit Reason</th>
                        <th class="py-2.5 px-3">Points</th>
                    </tr>
                </thead>
                <tbody id="trade-table" class="text-sm mono divide-y divide-slate-800/70">
                    <tr><td colspan="6" class="py-6 text-center text-slate-500">No completed algo trades yet today</td></tr>
                </tbody>
            </table>
        </div>

        <div id="panel-logs" class="hidden">
            <pre id="log-box" class="bg-slate-950 text-emerald-300 mono text-xs p-3.5 rounded-lg border border-slate-800 max-h-64 overflow-y-auto leading-relaxed">Waiting for logs...</pre>
        </div>
    </section>

    <!-- Slide-Over Portfolio & Holdings Drawer -->
    <div id="portfolio-backdrop" onclick="closePortfolioDrawer()" class="fixed inset-0 bg-black/70 backdrop-blur-sm z-40 hidden transition-opacity"></div>
    <aside id="portfolio-drawer" class="fixed top-0 right-0 h-full w-full max-w-2xl bg-[#0d1320] border-l border-slate-800 shadow-2xl z-50 transform translate-x-full transition-transform duration-300 flex flex-col">
        <div class="p-4 border-b border-slate-800 flex items-center justify-between bg-slate-900/80">
            <div class="flex items-center gap-2.5">
                <span class="text-lg">💼</span>
                <div>
                    <h2 class="text-base font-bold text-white">Groww Portfolio & Holdings</h2>
                    <p class="text-xs text-slate-400">Last Synced: <span id="drawer-port-updated" class="mono">-</span></p>
                </div>
            </div>
            <button onclick="closePortfolioDrawer()" class="h-8 w-8 rounded-lg bg-slate-800 hover:bg-slate-700 text-slate-300 flex items-center justify-center text-lg font-bold transition">
                ×
            </button>
        </div>

        <div class="p-5 overflow-y-auto space-y-6 flex-1">
            <div class="grid grid-cols-2 gap-3">
                <div class="bg-slate-900/90 border border-slate-800 rounded-xl p-3.5">
                    <div class="text-[11px] uppercase tracking-wider text-slate-400">Available Margin / Cash</div>
                    <div id="drawer-cash-val" class="text-lg font-bold mono text-sky-400 mt-1">₹0.00</div>
                </div>
                <div class="bg-slate-900/90 border border-slate-800 rounded-xl p-3.5">
                    <div class="text-[11px] uppercase tracking-wider text-slate-400">Total Holdings PnL</div>
                    <div id="drawer-holdings-pnl" class="text-lg font-bold mono text-slate-300 mt-1">₹0.00</div>
                </div>
            </div>

            <div class="overflow-x-auto">
                <h3 class="text-xs font-bold uppercase tracking-wider text-slate-400 mb-2">Demat Holdings</h3>
                <table class="w-full text-left border-collapse bg-slate-900/50 rounded-lg overflow-hidden">
                    <thead>
                        <tr class="text-[11px] uppercase text-slate-400 border-b border-slate-800 bg-slate-800/60">
                            <th class="py-2.5 px-3">Symbol</th>
                            <th class="py-2.5 px-3">Qty</th>
                            <th class="py-2.5 px-3">Avg</th>
                            <th class="py-2.5 px-3">LTP</th>
                            <th class="py-2.5 px-3">Invested</th>
                            <th class="py-2.5 px-3">Current</th>
                            <th class="py-2.5 px-3">PnL</th>
                        </tr>
                    </thead>
                    <tbody id="holdings-table" class="text-xs mono divide-y divide-slate-800/70">
                        <tr><td colspan="7" class="py-6 text-center text-slate-500">No holdings found in Groww account</td></tr>
                    </tbody>
                </table>
            </div>

            <div class="overflow-x-auto">
                <h3 class="text-xs font-bold uppercase tracking-wider text-slate-400 mb-2">Open / Day Positions</h3>
                <table class="w-full text-left border-collapse bg-slate-900/50 rounded-lg overflow-hidden">
                    <thead>
                        <tr class="text-[11px] uppercase text-slate-400 border-b border-slate-800 bg-slate-800/60">
                            <th class="py-2.5 px-3">Symbol</th>
                            <th class="py-2.5 px-3">Product</th>
                            <th class="py-2.5 px-3">Net Qty</th>
                            <th class="py-2.5 px-3">Buy Avg</th>
                            <th class="py-2.5 px-3">Sell Avg</th>
                            <th class="py-2.5 px-3">PnL</th>
                        </tr>
                    </thead>
                    <tbody id="positions-table" class="text-xs mono divide-y divide-slate-800/70">
                        <tr><td colspan="6" class="py-6 text-center text-slate-500">No open positions</td></tr>
                    </tbody>
                </table>
            </div>
        </div>
    </aside>

    <script>
        // Live Digital Clock with Seconds (IST) in top bar
        function tickLiveClock() {
            const now = new Date();
            const istStr = now.toLocaleTimeString('en-IN', {
                timeZone: 'Asia/Kolkata',
                hour12: true,
                hour: '2-digit',
                minute: '2-digit',
                second: '2-digit'
            });
            const el = document.getElementById('live-clock');
            if (el) el.innerText = istStr.toUpperCase();
        }
        setInterval(tickLiveClock, 1000);
        tickLiveClock();

        function openPortfolioDrawer() {
            document.getElementById('portfolio-backdrop').classList.remove('hidden');
            document.getElementById('portfolio-drawer').classList.remove('translate-x-full');
        }

        function closePortfolioDrawer() {
            document.getElementById('portfolio-drawer').classList.add('translate-x-full');
            setTimeout(() => {
                document.getElementById('portfolio-backdrop').classList.add('hidden');
            }, 250);
        }

        document.addEventListener('keydown', (e) => {
            if (e.key === 'Escape') closePortfolioDrawer();
        });

        let audioEnabled = false;
        let lastTradeCount = 0;
        let lastActiveState = "None";

        function toggleAudio() {
            audioEnabled = !audioEnabled;
            const btn = document.getElementById('audio-btn');
            btn.innerText = audioEnabled ? '🔊 Sound On' : '🔇 Sound Off';
            btn.className = audioEnabled
                ? 'px-3 py-1.5 text-xs font-semibold rounded-lg bg-emerald-600/20 text-emerald-300 border border-emerald-500/40'
                : 'px-3 py-1.5 text-xs font-semibold rounded-lg bg-slate-800 text-slate-300 border border-slate-700';
            if (audioEnabled) playChime(520, 0.15);
        }

        function playChime(freq = 660, duration = 0.25) {
            if (!audioEnabled) return;
            try {
                const ctx = new (window.AudioContext || window.webkitAudioContext)();
                const osc = ctx.createOscillator();
                const gain = ctx.createGain();
                osc.type = 'sine';
                osc.frequency.value = freq;
                gain.gain.setValueAtTime(0.15, ctx.currentTime);
                gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + duration);
                osc.connect(gain);
                gain.connect(ctx.destination);
                osc.start();
                osc.stop(ctx.currentTime + duration);
            } catch (e) {}
        }

        function switchTab(tab) {
            ['trades', 'logs'].forEach(t => {
                document.getElementById('panel-' + t).classList.toggle('hidden', t !== tab);
                const btn = document.getElementById('tab-' + t);
                btn.className = (t === tab)
                    ? 'px-3.5 py-1.5 text-xs font-semibold rounded-lg bg-sky-600 text-white'
                    : 'px-3.5 py-1.5 text-xs font-semibold rounded-lg bg-slate-800 text-slate-300 hover:bg-slate-700';
            });
        }

        async function sendControl(action, payload = {}) {
            const res = await fetch('/api/control', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ action, ...payload })
            });
            const out = await res.json();
            updateDashboard();
            return out;
        }

        function setSideMode(mode) {
            sendControl('set_side_mode', { mode });
        }

        function stepLots(delta) {
            const inp = document.getElementById('lots-input');
            let val = parseInt(inp.value || '1', 10) + delta;
            val = Math.max(1, Math.min(100, val));
            inp.value = val;
        }

        async function applyLots(forceOverride = false) {
            const inp = document.getElementById('lots-input');
            let val = parseInt(inp.value || '1', 10);
            if (isNaN(val) || val < 1) val = 1;
            if (val > 100) val = 100;
            inp.value = val;
            await sendControl('set_lots', { lots: val, force: forceOverride });
        }

        function squareOffConfirm() {
            if (confirm('Are you sure you want to immediately SQUARE OFF / CANCEL the active position?')) {
                sendControl('square_off');
            }
        }

        function createTVChart(containerId) {
            const container = document.getElementById(containerId);
            const chart = LightweightCharts.createChart(container, {
                autoSize: true,
                layout: { background: { color: '#0b1120' }, textColor: '#94a3b8' },
                grid: { vertLines: { color: '#1e293b' }, horzLines: { color: '#1e293b' } },
                timeScale: { timeVisible: true, secondsVisible: false, borderColor: '#334155' },
                rightPriceScale: { borderColor: '#334155' },
                crosshair: { mode: 1 }
            });
            const series = chart.addSeries(LightweightCharts.CandlestickSeries, {
                upColor: '#22c55e', downColor: '#ef4444',
                borderVisible: false, wickUpColor: '#22c55e', wickDownColor: '#ef4444'
            });
            return { chart, series, lines: [] };
        }

        const ceTV = createTVChart('ce-tv-chart');
        const peTV = createTVChart('pe-tv-chart');

        function syncChartLines(tvObj, lvls, isActive, entry, sl, tgt) {
            tvObj.lines.forEach(l => tvObj.series.removePriceLine(l));
            tvObj.lines = [];
            if (!lvls || lvls.hi <= 0) return;

            tvObj.lines.push(tvObj.series.createPriceLine({
                price: lvls.p6, color: '#22d3ee', lineWidth: 1, lineStyle: 2, axisLabelVisible: true, title: 'P6 (H+6)'
            }));
            tvObj.lines.push(tvObj.series.createPriceLine({
                price: lvls.hi, color: '#38bdf8', lineWidth: 2, lineStyle: 0, axisLabelVisible: true, title: 'HI (High)'
            }));
            tvObj.lines.push(tvObj.series.createPriceLine({
                price: lvls.m6, color: '#2dd4bf', lineWidth: 1, lineStyle: 2, axisLabelVisible: true, title: 'M6 (H-6)'
            }));
            tvObj.lines.push(tvObj.series.createPriceLine({
                price: lvls.m12, color: '#facc15', lineWidth: 2, lineStyle: 2, axisLabelVisible: true, title: 'M12 (H-12)'
            }));
            tvObj.lines.push(tvObj.series.createPriceLine({
                price: lvls.m24, color: '#38bdf8', lineWidth: 2, lineStyle: 2, axisLabelVisible: true, title: 'M24 (H-24)'
            }));

            if (isActive && entry) {
                tvObj.lines.push(tvObj.series.createPriceLine({
                    price: entry, color: '#a855f7', lineWidth: 2, lineStyle: 0, axisLabelVisible: true, title: 'ENTRY'
                }));
                tvObj.lines.push(tvObj.series.createPriceLine({
                    price: tgt, color: '#22c55e', lineWidth: 2, lineStyle: 0, axisLabelVisible: true, title: 'TGT (+16)'
                }));
                tvObj.lines.push(tvObj.series.createPriceLine({
                    price: sl, color: '#ef4444', lineWidth: 2, lineStyle: 0, axisLabelVisible: true, title: 'SL (-15)'
                }));
            }
        }

        async function updateDashboard() {
            try {
                const res = await fetch('/api/state');
                const d = await res.json();

                document.getElementById('status-text').innerText = d.status;
                const modeBadge = document.getElementById('mode-badge');
                if (d.paper_mode) {
                    modeBadge.innerText = 'PAPER MODE';
                    modeBadge.className = 'px-2.5 py-0.5 text-xs font-bold rounded-full bg-amber-500/20 text-amber-300 border border-amber-500/40';
                } else {
                    modeBadge.innerText = 'LIVE REAL MONEY';
                    modeBadge.className = 'px-2.5 py-0.5 text-xs font-bold rounded-full bg-emerald-500/20 text-emerald-300 border border-emerald-500/40';
                }

                ['AUTO', 'CE', 'PE'].forEach(m => {
                    const b = document.getElementById('btn-side-' + m);
                    if (!b) return;
                    if (d.side_mode === m) {
                        if (m === 'CE') b.className = 'px-2.5 py-1 text-xs font-bold rounded-md bg-emerald-600 text-white transition';
                        else if (m === 'PE') b.className = 'px-2.5 py-1 text-xs font-bold rounded-md bg-rose-600 text-white transition';
                        else b.className = 'px-2.5 py-1 text-xs font-bold rounded-md bg-sky-600 text-white transition';
                    } else {
                        b.className = 'px-2.5 py-1 text-xs font-bold rounded-md text-slate-400 hover:text-white transition';
                    }
                });

                const pauseBtn = document.getElementById('pause-btn');
                pauseBtn.innerText = d.paused ? '▶ Resume' : '⏸ Pause';

                const banner = document.getElementById('market-banner');
                if (d.market_closed && d.market_notice) {
                    banner.classList.remove('hidden');
                    document.getElementById('market-notice-text').innerText = d.market_notice;
                    if (d.status && (d.status.includes('Achieved') || d.status.includes('Cleared'))) {
                        document.getElementById('banner-icon').innerText = '🎯';
                        banner.className = 'mt-4 rounded-xl bg-emerald-950/85 border border-emerald-500/60 px-4 py-3 text-sm font-medium text-emerald-200 flex flex-wrap items-center justify-between gap-3';
                    } else {
                        document.getElementById('banner-icon').innerText = '⚠️';
                        banner.className = 'mt-4 rounded-xl bg-rose-950/80 border border-rose-500/50 px-4 py-3 text-sm font-medium text-rose-200 flex flex-wrap items-center justify-between gap-3';
                    }
                    const pBadge = document.getElementById('preview-date-badge');
                    if (d.preview_date) {
                        pBadge.classList.remove('hidden');
                        pBadge.innerText = `Showing Last Session: ${d.preview_date}`;
                    } else {
                        pBadge.classList.add('hidden');
                    }
                } else {
                    banner.classList.add('hidden');
                }

                document.getElementById('nifty-spot').innerText = d.nifty_spot > 0 ? d.nifty_spot.toLocaleString('en-IN', {minimumFractionDigits: 2}) : '--';
                const nChgEl = document.getElementById('nifty-chg');
                if (d.nifty_spot > 0) {
                    const sign = d.nifty_change >= 0 ? '+' : '';
                    nChgEl.innerText = `${sign}${d.nifty_change.toFixed(2)} (${sign}${d.nifty_change_pct.toFixed(2)}%)`;
                    nChgEl.className = 'text-xs font-semibold ' + (d.nifty_change >= 0 ? 'text-emerald-400' : 'text-rose-400');
                }

                document.getElementById('vix-spot').innerText = d.vix_spot > 0 ? d.vix_spot.toFixed(2) : '--';
                if (d.vix_spot > 0) {
                    const vs = d.vix_change_pct >= 0 ? '+' : '';
                    document.getElementById('vix-chg').innerText = `(${vs}${d.vix_change_pct.toFixed(2)}%)`;
                }

                if (d.active_trade !== lastActiveState && d.active_trade !== "None") playChime(780, 0.25);
                if (d.trades_count > lastTradeCount) playChime(540, 0.35);
                lastActiveState = d.active_trade;
                lastTradeCount = d.trades_count;

                const activeLots = d.lots || 1;
                const lotSize = d.lot_size || 65;

                document.getElementById('trades-count').innerText = d.trades_count;
                const pnlEl = document.getElementById('pnl-val');
                const rupees = (d.pnl * lotSize * activeLots).toFixed(0);
                pnlEl.innerText = `${d.pnl >= 0 ? '+' : ''}${d.pnl.toFixed(2)} pts (₹${rupees})`;
                pnlEl.className = 'text-2xl font-bold mono mt-2 ' + (d.pnl >= 0 ? 'text-emerald-400' : 'text-rose-400');

                const bar = document.getElementById('rr-bar');
                if (d.entry_price && d.sl_price && d.tgt_price) {
                    document.getElementById('active-leg-badge').innerText = `${d.active_leg} (${d.active_zone || 'ACTIVE'})`;
                    document.getElementById('active-leg-badge').className = 'text-xs font-bold mono ' + (d.active_leg === 'CE' ? 'text-emerald-400' : 'text-rose-400');
                    const cur = d.active_ltp || d.entry_price;
                    const diff = (cur - d.entry_price).toFixed(1);
                    document.getElementById('rr-levels').innerHTML = `${d.active_trade} | LTP: <b class="text-white">${cur}</b> (${diff >= 0 ? '+' : ''}${diff})`;
                    document.getElementById('rr-sl-lbl').innerText = `SL: ${d.sl_price}`;
                    document.getElementById('rr-ent-lbl').innerText = `ENT: ${d.entry_price}`;
                    document.getElementById('rr-tgt-lbl').innerText = `TGT: ${d.tgt_price}`;

                    let pct = ((cur - d.sl_price) / (d.tgt_price - d.sl_price)) * 100;
                    pct = Math.max(4, Math.min(96, pct));
                    bar.style.width = pct + '%';
                    bar.className = 'h-full transition-all duration-500 ' + (cur >= d.entry_price ? 'bg-emerald-500' : 'bg-rose-500');
                } else {
                    document.getElementById('active-leg-badge').innerText = `IDLE (${d.side_mode})`;
                    document.getElementById('active-leg-badge').className = 'text-xs font-bold mono text-slate-400';
                    document.getElementById('rr-levels').innerText = d.market_closed ? 'Session Closed' : `Evaluating Candle Body Triggers (${d.side_mode})...`;
                    document.getElementById('rr-sl-lbl').innerText = 'SL: --';
                    document.getElementById('rr-ent-lbl').innerText = 'ENTRY: --';
                    document.getElementById('rr-tgt-lbl').innerText = 'TGT: --';
                    bar.style.width = '50%';
                    bar.className = 'h-full bg-slate-700';
                }

                document.getElementById('atm-val').innerText = d.atm || '-';
                document.getElementById('itm-val').innerText = d.itm_offset || '150';
                document.getElementById('exp-val').innerText = d.expiry || '-';
                document.getElementById('ce-sym-short').innerText = d.ce_symbol;
                document.getElementById('pe-sym-short').innerText = d.pe_symbol;
                
                const cl = d.ce_levels || {};
                const pl = d.pe_levels || {};
                if (cl.hi > 0) {
                    document.getElementById('ce-hml').innerText = `P6:${cl.p6} H:${cl.hi} M6:${cl.m6} M12:${cl.m12} M24:${cl.m24}`;
                }
                if (pl.hi > 0) {
                    document.getElementById('pe-hml').innerText = `P6:${pl.p6} H:${pl.hi} M6:${pl.m6} M12:${pl.m12} M24:${pl.m24}`;
                }

                const port = d.portfolio || {};
                const holdingsList = port.holdings || [];
                const positionsList = port.positions || [];

                document.getElementById('cash-val').innerText = port.available_cash || '₹0.00';
                document.getElementById('port-updated').innerText = port.last_updated || '-';
                document.getElementById('max-lots-badge').innerText = `Max Possible: ${d.max_affordable_lots || 1} Lots`;
                document.getElementById('lot-info').innerText = `${activeLots} Lot (${activeLots * lotSize} Qty)`;

                const lotsInput = document.getElementById('lots-input');
                if (lotsInput && document.activeElement !== lotsInput) {
                    lotsInput.value = activeLots;
                }

                const fbEl = document.getElementById('lot-feedback');
                if (d.lot_feedback) {
                    fbEl.classList.remove('hidden');
                    fbEl.innerHTML = d.lot_feedback;
                } else {
                    fbEl.classList.add('hidden');
                }

                document.getElementById('holdings-count-badge').innerText = holdingsList.length;
                document.getElementById('drawer-cash-val').innerText = port.available_cash || '₹0.00';
                document.getElementById('drawer-port-updated').innerText = port.last_updated || '-';

                const totalHoldingsPnl = holdingsList.reduce((acc, item) => acc + (parseFloat(item.pnl) || 0), 0);
                const dPnlEl = document.getElementById('drawer-holdings-pnl');
                dPnlEl.innerText = `${totalHoldingsPnl >= 0 ? '+' : ''}₹${totalHoldingsPnl.toLocaleString('en-IN', {minimumFractionDigits: 2})}`;
                dPnlEl.className = 'text-lg font-bold mono mt-1 ' + (totalHoldingsPnl >= 0 ? 'text-emerald-400' : 'text-rose-400');

                document.getElementById('ce-title').innerText = d.ce_symbol;
                document.getElementById('ce-ltp').innerText = d.ce_ltp || '-';
                document.getElementById('ce-p6').innerText = cl.p6 || '-';
                document.getElementById('ce-high').innerText = cl.hi || '-';
                document.getElementById('ce-m6').innerText = cl.m6 || '-';
                document.getElementById('ce-med').innerText = cl.m12 || '-';
                document.getElementById('ce-low').innerText = cl.m24 || '-';

                document.getElementById('pe-title').innerText = d.pe_symbol;
                document.getElementById('pe-ltp').innerText = d.pe_ltp || '-';
                document.getElementById('pe-p6').innerText = pl.p6 || '-';
                document.getElementById('pe-high').innerText = pl.hi || '-';
                document.getElementById('pe-m6').innerText = pl.m6 || '-';
                document.getElementById('pe-med').innerText = pl.m12 || '-';
                document.getElementById('pe-low').innerText = pl.m24 || '-';

                if (d.ce_candles && d.ce_candles.length > 0) {
                    ceTV.series.setData(d.ce_candles);
                    syncChartLines(ceTV, cl, d.active_leg === 'CE', d.entry_price, d.sl_price, d.tgt_price);
                }
                if (d.pe_candles && d.pe_candles.length > 0) {
                    peTV.series.setData(d.pe_candles);
                    syncChartLines(peTV, pl, d.active_leg === 'PE', d.entry_price, d.sl_price, d.tgt_price);
                }

                if (d.trade_history && d.trade_history.length > 0) {
                    document.getElementById('trade-table').innerHTML = d.trade_history.map(t =>
                        `<tr><td class="py-2 px-3">${t.no}</td><td class="py-2 px-3 font-semibold">${t.symbol}</td><td class="py-2 px-3">${t.entry}</td><td class="py-2 px-3">${t.exit}</td><td class="py-2 px-3">${t.reason}</td><td class="py-2 px-3 font-bold ${t.pts>=0?'text-emerald-400':'text-rose-400'}">${t.pts >= 0 ? '+' : ''}${t.pts}</td></tr>`
                    ).join('');
                }

                if (holdingsList.length > 0) {
                    document.getElementById('holdings-table').innerHTML = holdingsList.map(h =>
                        `<tr><td class="py-2 px-3 font-semibold text-white">${h.symbol}</td><td class="py-2 px-3">${h.qty}</td><td class="py-2 px-3">₹${h.avg}</td><td class="py-2 px-3">₹${h.ltp}</td><td class="py-2 px-3">₹${h.invested}</td><td class="py-2 px-3">₹${h.current}</td><td class="py-2 px-3 font-bold ${h.pnl>=0?'text-emerald-400':'text-rose-400'}">₹${h.pnl}</td></tr>`
                    ).join('');
                }

                if (positionsList.length > 0) {
                    document.getElementById('positions-table').innerHTML = positionsList.map(p =>
                        `<tr><td class="py-2 px-3 font-semibold text-white">${p.symbol}</td><td class="py-2 px-3">${p.product}</td><td class="py-2 px-3">${p.qty}</td><td class="py-2 px-3">₹${p.buy_avg}</td><td class="py-2 px-3">₹${p.sell_avg}</td><td class="py-2 px-3 font-bold ${p.pnl>=0?'text-emerald-400':'text-rose-400'}">₹${p.pnl}</td></tr>`
                    ).join('');
                }

                if (d.recent_logs && d.recent_logs.length > 0) {
                    document.getElementById('log-box').innerText = d.recent_logs.join('\\n');
                }
            } catch (e) {}
        }

        setInterval(updateDashboard, 5000);
        updateDashboard();
    </script>
</body>
</html>
"""

def calculate_max_affordable_lots():
    """Calculates maximum affordable lots based on Groww available cash and current CE/PE option price."""
    raw_cash = float(BOT_STATE["portfolio"].get("raw_cash", 0.0))
    prices = [p for p in (BOT_STATE["ce_ltp"], BOT_STATE["pe_ltp"], BOT_STATE["ce_levels"]["hi"], BOT_STATE["pe_levels"]["hi"]) if p and p > 0]
    ref_price = max(prices) if prices else 250.0
    cost_per_lot = ref_price * LOT_SIZE
    if cost_per_lot <= 0:
        return 1, cost_per_lot
    max_lots = int(raw_cash // cost_per_lot)
    return max(0, max_lots), round(cost_per_lot, 2)

@app.route('/')
def index():
    return render_template_string(HTML_TEMPLATE)

@app.route('/api/state')
def get_state():
    BOT_STATE["lot_size"] = LOT_SIZE
    BOT_STATE["lots"] = LOTS
    BOT_STATE["paper_mode"] = PAPER_MODE
    max_lots, _ = calculate_max_affordable_lots()
    BOT_STATE["max_affordable_lots"] = max_lots
    return jsonify(BOT_STATE)

@app.route('/api/control', methods=['POST'])
def control_bot():
    global LOTS
    data = request.get_json(silent=True) or {}
    action = data.get("action")
    if action == "toggle_pause":
        BOT_STATE["paused"] = not BOT_STATE["paused"]
        state_str = "PAUSED" if BOT_STATE["paused"] else "RESUMED"
        log(f"⏯️ New entries {state_str} from Web Dashboard.", alert=True)
    elif action == "square_off":
        BOT_STATE["force_exit"] = True
        log("🛑 Emergency Square Off triggered from Web Dashboard!", alert=True)
    elif action == "set_side_mode":
        mode = data.get("mode", "AUTO")
        if mode in ("AUTO", "CE", "PE"):
            BOT_STATE["side_mode"] = mode
            log(f"🎯 Trade Direction Mode switched to: {mode}", alert=True)
    elif action == "set_lots":
        try:
            req_lots = max(1, min(100, int(data.get("lots", 1))))
            force_override = bool(data.get("force", False))
            refresh_portfolio()
            raw_cash = float(BOT_STATE["portfolio"].get("raw_cash", 0.0))
            max_lots, cost_per_lot = calculate_max_affordable_lots()
            BOT_STATE["max_affordable_lots"] = max_lots
            needed = round(req_lots * cost_per_lot, 2)

            if not force_override and req_lots > max_lots:
                safe_lots = max(1, min(100, max_lots)) if max_lots >= 1 else 1
                LOTS = safe_lots
                BOT_STATE["lots"] = LOTS
                BOT_STATE["lot_feedback"] = (
                    f"⚠️ Need ₹{needed:,.0f} for {req_lots} Lots, but Groww Cash is ₹{raw_cash:,.0f}. "
                    f"Max possible: <b>{max_lots} Lot(s)</b> (Set to {safe_lots}). "
                    f"<button onclick='applyLots(true)' class='underline font-bold text-sky-300 ml-1'>Force {req_lots} (Paper)</button>"
                )
                log(f"⚠️ Lot request ({req_lots}) exceeded Groww balance (₹{raw_cash:,.0f}). Max possible: {max_lots} Lot(s).")
            else:
                LOTS = req_lots
                BOT_STATE["lots"] = LOTS
                BOT_STATE["lot_feedback"] = ""
                log(f"📦 Order Quantity updated: {LOTS} Lot(s) ({LOTS * LOT_SIZE} Qty) | Est. Margin: ₹{needed:,.0f}", alert=True)
        except Exception as e:
            log(f"Lot update error: {e}")
    return jsonify({"ok": True, "paused": BOT_STATE["paused"], "side_mode": BOT_STATE["side_mode"], "lots": LOTS})

def start_web_server():
    app.run(host='0.0.0.0', port=5000, debug=False, use_reloader=False)

# --- Telegram, Local CSV & Optional Google Sheet Helpers ---
def send_tg(msg):
    t, cids = cfg.get("tg_token"), cfg.get("tg_chat_id", "")
    if not t or not cids:
        return
    for cid in [x.strip() for x in cids.split(",") if x.strip()]:
        try:
            requests.post(f"https://api.telegram.org/bot{t}/sendMessage", data={"chat_id": cid, "text": msg}, timeout=5)
        except Exception:
            pass

def send_tg_photo(filepath, caption=""):
    t, cids = cfg.get("tg_token"), cfg.get("tg_chat_id", "")
    if not t or not cids:
        return
    for cid in [x.strip() for x in cids.split(",") if x.strip()]:
        try:
            with open(filepath, "rb") as f:
                requests.post(f"https://api.telegram.org/bot{t}/sendPhoto", data={"chat_id": cid, "caption": caption}, files={"photo": f}, timeout=15)
        except Exception as e:
            print("Photo send error:", e)

def send_tg_doc(filepath, caption=""):
    t, cids = cfg.get("tg_token"), cfg.get("tg_chat_id", "")
    if not t or not cids:
        return
    for cid in [x.strip() for x in cids.split(",") if x.strip()]:
        try:
            with open(filepath, "rb") as f:
                requests.post(f"https://api.telegram.org/bot{t}/sendDocument", data={"chat_id": cid, "caption": caption}, files={"document": f}, timeout=10)
        except Exception:
            pass

def log(msg, alert=False):
    line = f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
    print(line, flush=True)
    BOT_STATE["recent_logs"].append(line)
    if len(BOT_STATE["recent_logs"]) > 30:
        BOT_STATE["recent_logs"] = BOT_STATE["recent_logs"][-30:]
    with open(os.path.join(BASE_DIR, 'bot_log.txt'), 'a') as f:
        f.write(line + '\n')
    if alert:
        send_tg(msg)

def push_to_gsheet(row_dict):
    """Optional extra sync to Google Sheet if GSHEET_URL is configured."""
    gs_url = cfg.get("gsheet_url", "")
    if not gs_url:
        return
    try:
        if "script.google.com" in gs_url:
            requests.post(gs_url, json=row_dict, timeout=10)
            log(f"📊 Trade #{row_dict['trade_no']} synced to Google Sheet (Extra Option)!")
    except Exception as e:
        log(f"⚠️ Google Sheet sync note: {e}")

def record_csv(trade_no, symbol, side, entry_t, entry_p, exit_t, exit_p, reason, pts):
    """Always saves locally to trades_YYYY-MM-DD.csv (sent to Telegram at end of session) + optional Google Sheet."""
    today_str = str(dt.date.today())
    qty = LOTS * LOT_SIZE
    rupees = round(pts * qty, 2)
    fname = os.path.join(BASE_DIR, f"trades_{today_str}.csv")
    exists = os.path.exists(fname)
    with open(fname, "a") as f:
        if not exists:
            f.write("Date,Trade No,Symbol,Lots,Qty,Entry Time,Entry Price,Exit Time,Exit Price,Reason,Points,Rupees\n")
        f.write(f"{today_str},{trade_no},{symbol},{LOTS},{qty},{entry_t},{entry_p},{exit_t},{exit_p},{reason},{pts:+.2f},{rupees:+.2f}\n")

    BOT_STATE["trade_history"].append({
        "no": trade_no, "symbol": symbol, "entry": entry_p,
        "exit": exit_p, "reason": reason, "pts": pts
    })

    if cfg.get("gsheet_url"):
        row_payload = {
            "date": today_str,
            "trade_no": trade_no,
            "symbol": symbol,
            "lots": LOTS,
            "qty": qty,
            "entry_time": entry_t,
            "entry_price": entry_p,
            "exit_time": exit_t,
            "exit_price": exit_p,
            "reason": reason,
            "points": round(pts, 2),
            "rupees": rupees
        }
        threading.Thread(target=push_to_gsheet, args=(row_payload,), daemon=True).start()
    return fname

def send_chart_snapshot(symbol, candle_data, lvls, entry=None, sl=None, tgt=None, caption=""):
    try:
        if not candle_data:
            return
        df = pd.DataFrame(candle_data, columns=['Date', 'Open', 'High', 'Low', 'Close'])
        df.set_index('Date', inplace=True)
        
        lines = [lvls["p6"], lvls["hi"], lvls["m6"], lvls["m12"], lvls["m24"]]
        colors = ['cyan', 'dodgerblue', 'teal', 'gold', 'deepskyblue']
        if entry and sl and tgt:
            lines.extend([entry, tgt, sl])
            colors.extend(['purple', 'green', 'red'])
            
        img_path = os.path.join(BASE_DIR, f"{symbol}_snap.png")
        hlines = dict(hlines=lines, colors=colors, linestyle='-.', linewidths=1.3)
        mpf.plot(df, type='candle', style='charles', title=f"{symbol} (H:{lvls['hi']} | M12:{lvls['m12']} | M24:{lvls['m24']})", hlines=hlines, savefig=img_path)
        send_tg_photo(img_path, caption=caption)
    except Exception as e:
        log(f"Chart snapshot error: {e}")

# --- 5-Level Grid & Strategy Entry Calculator ---
def build_levels(high_val):
    hi = round(float(high_val), 1)
    return {
        "p6": round(hi + 6.0, 1),
        "hi": hi,
        "m6": round(hi - 6.0, 1),
        "m12": round(hi - 12.0, 1),
        "m24": round(hi - 24.0, 1)
    }

def evaluate_entry(close_price, lvls, is_first_trade):
    if is_first_trade:
        if close_price >= lvls["m12"]:
            return "1ST TRADE (P6 = H+6)", lvls["p6"]
        elif close_price <= lvls["m24"]:
            return "1ST TRADE (M6 = H-6)", lvls["m6"]
        else:
            return "1ST TRADE (HI = H)", lvls["hi"]
    else:
        if close_price > lvls["m12"]:
            return None, None
        elif close_price <= lvls["m24"]:
            return "NEXT TRADE (M6 = H-6)", lvls["m6"]
        else:
            return "NEXT TRADE (HI = H)", lvls["hi"]

# --- Live Market Telemetry ---
def refresh_market_telemetry():
    if not groww:
        return
    try:
        q_nifty = groww.get_quote(exchange=groww.EXCHANGE_NSE, segment=groww.SEGMENT_CASH, trading_symbol="NIFTY")
        if isinstance(q_nifty, dict):
            ohlc = q_nifty.get("ohlc", {})
            ltp = q_nifty.get("last_price") or ohlc.get("close", 0)
            if ltp:
                BOT_STATE["nifty_spot"] = float(ltp)
                BOT_STATE["nifty_change"] = float(q_nifty.get("day_change", 0))
                BOT_STATE["nifty_change_pct"] = float(q_nifty.get("day_change_perc", 0))
                BOT_STATE["nifty_high"] = float(ohlc.get("high", ltp))
                BOT_STATE["nifty_low"] = float(ohlc.get("low", ltp))
    except Exception:
        pass

    try:
        q_vix = groww.get_quote(exchange=groww.EXCHANGE_NSE, segment=groww.SEGMENT_CASH, trading_symbol="INDIAVIX")
        if isinstance(q_vix, dict):
            v_ltp = q_vix.get("last_price") or q_vix.get("ohlc", {}).get("close", 0)
            if v_ltp:
                BOT_STATE["vix_spot"] = float(v_ltp)
                BOT_STATE["vix_change_pct"] = float(q_vix.get("day_change_perc", 0))
    except Exception:
        pass

    if BOT_STATE["expiry"] != "-" and (BOT_STATE["ce_strike"] or BOT_STATE["pe_strike"]):
        try:
            oc = groww.get_option_chain(exchange=groww.EXCHANGE_NSE, underlying="NIFTY", expiry_date=BOT_STATE["expiry"])
            strikes = oc.get("strikes", {}) if isinstance(oc, dict) else {}
            
            ce_node = strikes.get(str(int(BOT_STATE["ce_strike"])), {}).get("CE", {})
            if ce_node:
                g = ce_node.get("greeks", {})
                BOT_STATE["ce_ltp"] = float(ce_node.get("ltp") or BOT_STATE["ce_ltp"])
                BOT_STATE["ce_greeks"] = {
                    "delta": round(float(g.get("delta", 0)), 2),
                    "iv": f"{round(float(g.get('iv', 0)), 1)}%",
                    "oi": f"{int(ce_node.get('open_interest', 0)):,}"
                }

            pe_node = strikes.get(str(int(BOT_STATE["pe_strike"])), {}).get("PE", {})
            if pe_node:
                g = pe_node.get("greeks", {})
                BOT_STATE["pe_ltp"] = float(pe_node.get("ltp") or BOT_STATE["pe_ltp"])
                BOT_STATE["pe_greeks"] = {
                    "delta": round(float(g.get("delta", 0)), 2),
                    "iv": f"{round(float(g.get('iv', 0)), 1)}%",
                    "oi": f"{int(pe_node.get('open_interest', 0)):,}"
                }
        except Exception:
            pass

# --- Portfolio & Margin Fetcher ---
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
                    raw_val = float(cash)
                    BOT_STATE["portfolio"]["raw_cash"] = raw_val
                    BOT_STATE["portfolio"]["available_cash"] = f"₹{raw_val:,.2f}"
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
                invested = round(qty * avg, 2)
                current = round(qty * ltp, 2)
                pnl = round(current - invested, 2)
                holdings_out.append({
                    "symbol": item.get("trading_symbol") or item.get("isin", "UNKNOWN"),
                    "qty": int(qty) if qty.is_integer() else qty,
                    "avg": f"{avg:.2f}",
                    "ltp": f"{ltp:.2f}",
                    "invested": f"{invested:,.2f}",
                    "current": f"{current:,.2f}",
                    "pnl": pnl
                })
        except Exception:
            pass

        positions_out = []
        try:
            p_res = groww.get_positions_for_user()
            raw_pos = p_res.get("positions", []) if isinstance(p_res, dict) else (p_res if isinstance(p_res, list) else [])
            for item in raw_pos:
                qty = float(item.get("net_quantity", item.get("quantity", 0)))
                buy_avg = float(item.get("net_buy_avg_price", item.get("buy_avg_price", 0)))
                sell_avg = float(item.get("net_sell_avg_price", item.get("sell_avg_price", 0)))
                pnl = round(float(item.get("realised_pnl", 0)) + float(item.get("unrealised_pnl", 0)), 2)
                positions_out.append({
                    "symbol": item.get("trading_symbol", "UNKNOWN"),
                    "product": item.get("product", "-"),
                    "qty": int(qty) if qty.is_integer() else qty,
                    "buy_avg": f"{buy_avg:.2f}",
                    "sell_avg": f"{sell_avg:.2f}",
                    "pnl": pnl
                })
        except Exception:
            pass

        BOT_STATE["portfolio"]["holdings"] = holdings_out
        BOT_STATE["portfolio"]["positions"] = positions_out
        BOT_STATE["portfolio"]["last_updated"] = dt.datetime.now().strftime("%H:%M:%S")
    except Exception as e:
        log(f"Portfolio refresh error: {e}")

# --- Groww TOTP Authentication (Up to 5 Retries) ---
def login():
    global groww
    if not cfg["groww_totp_token"] or not cfg["groww_totp_secret"]:
        raise RuntimeError("GROWW_API_KEY (TOTP Token) or GROWW_TOTP_SECRET is empty!")
    last_err = ""
    for attempt in range(1, 6):
        try:
            totp_gen = pyotp.TOTP(cfg["groww_totp_secret"])
            totp_code = totp_gen.now()
            access_token = GrowwAPI.get_access_token(
                api_key=cfg["groww_totp_token"],
                totp=totp_code
            )
            groww = GrowwAPI(access_token)
            mode = "PAPER" if PAPER_MODE else "LIVE"
            log(f"✅ Groww Connection Successful! [{mode} MODE] (Attempt {attempt}/5)\n🌐 A-R-S NIFTY 50 ALGO TERMINAL active (09:30 AM – 03:18 PM).", alert=True)
            return
        except Exception as e:
            detail = getattr(getattr(e, 'response', None), 'text', str(e))
            last_err = f"{e} | Details: {detail}"
            log(f"⚠️ Login attempt {attempt}/5 failed: {last_err}")
            if attempt < 5:
                time.sleep(3)
    raise RuntimeError(f"All 5 login attempts failed: {last_err}")

def get_scrip_master():
    df = groww.get_all_instruments()
    return df.to_dict('records')

def pick_expiry(master, ref_date):
    expiries = set()
    for item in master:
        if item.get('exchange') == 'NSE' and item.get('segment') == 'FNO' and item.get('underlying_symbol') == 'NIFTY':
            try:
                exp = dt.datetime.strptime(str(item['expiry_date'])[:10], '%Y-%m-%d').date()
                if exp >= ref_date:
                    expiries.add(exp)
            except Exception:
                pass
    sorted_exp = sorted(list(expiries))
    is_expiry_day = (sorted_exp[0] == ref_date)
    return (sorted_exp[1] if is_expiry_day else sorted_exp[0]), is_expiry_day

def get_itm_offset(ref_date, is_expiry_day):
    """
    - Expiry Day: 50 pt ITM
    - Wednesday (weekday == 2): 100 pt ITM
    - Normal Day: 150 pt ITM
    """
    if is_expiry_day:
        return 50
    if ref_date.weekday() == 2:
        return 100
    return 150

def get_opt(master, expiry, strike, opt_type):
    exp_str = expiry.strftime('%Y-%m-%d')
    for item in master:
        if (item.get('segment') == 'FNO' and item.get('underlying_symbol') == 'NIFTY' and
            str(item.get('expiry_date', '')).startswith(exp_str) and item.get('instrument_type') == opt_type):
            if abs(float(item.get('strike_price', 0)) - strike) < 1:
                return {
                    'symbol': item['trading_symbol'],
                    'groww_symbol': item.get('groww_symbol', ''),
                    'exch': 'NSE',
                    'segment': 'FNO'
                }
    return None

def candles(inst, start_dt, end_dt, retries=4):
    s_str = start_dt.strftime("%Y-%m-%d %H:%M:%S")
    e_str = end_dt.strftime("%Y-%m-%d %H:%M:%S")
    last_err = ""
    for attempt in range(retries):
        res = None
        try:
            if hasattr(groww, "get_historical_candles") and inst.get("groww_symbol"):
                res = groww.get_historical_candles(
                    exchange=inst['exch'],
                    segment=inst.get('segment', 'FNO'),
                    groww_symbol=inst['groww_symbol'],
                    start_time=s_str,
                    end_time=e_str,
                    candle_interval="1minute"
                )
            else:
                res = groww.get_historical_candle_data(
                    trading_symbol=inst['symbol'],
                    exchange=inst['exch'],
                    segment=inst.get('segment', 'FNO'),
                    start_time=s_str,
                    end_time=e_str,
                    interval_in_minutes=1
                )
        except Exception as e1:
            try:
                res = groww.get_historical_candle_data(
                    trading_symbol=inst['symbol'],
                    exchange=inst['exch'],
                    segment=inst.get('segment', 'FNO'),
                    start_time=s_str,
                    end_time=e_str,
                    interval_in_minutes=1
                )
            except Exception as e2:
                last_err = f"{e1} | {e2}"
                if "Access forbidden" in last_err or "403" in last_err:
                    log(f"Candle fetch error ({inst['symbol']}): {last_err}")
                    return []
                time.sleep(0.8)
                continue

        raw_list = []
        if isinstance(res, dict):
            raw_list = res.get('candles') or res.get('payload', {}).get('candles') or []

        if raw_list:
            out = []
            for r in raw_list:
                t = dt.datetime.fromtimestamp(r[0]) if isinstance(r[0], (int, float)) else dt.datetime.fromisoformat(str(r[0])[:19])
                out.append((t, float(r[1]), float(r[2]), float(r[3]), float(r[4])))
            return out
        time.sleep(0.5)

    if last_err:
        log(f"Candle fetch error ({inst['symbol']}): {last_err}")
    return []

def update_dashboard_candles(legs, session_date, end_dt=None):
    start_day = dt.datetime.combine(session_date, dt.time(9, 15))
    end_day = end_dt or dt.datetime.now()
    ist_offset = 19800
    for k, leg in legs.items():
        if not leg:
            continue
        c_list = candles(leg, start_day, end_day, retries=2)
        formatted = [
            {"time": int(x[0].timestamp()) + ist_offset, "open": x[1], "high": x[2], "low": x[3], "close": x[4]}
            for x in c_list
        ]
        if k == 'CE':
            BOT_STATE["ce_candles"] = formatted
            if c_list: BOT_STATE["ce_ltp"] = c_list[-1][4]
        else:
            BOT_STATE["pe_candles"] = formatted
            if c_list: BOT_STATE["pe_ltp"] = c_list[-1][4]

# --- Off-Hours / Weekend Fallback ---
def load_last_session_preview():
    try:
        log("🔄 Loading last trading session candles & 5-Level Grid for preview...")
        nifty = {'symbol': 'NIFTY', 'groww_symbol': 'NSE-NIFTY', 'exch': 'NSE', 'segment': 'CASH'}
        last_session = None
        close_928 = 0.0

        for days_back in range(0, 7):
            candidate = dt.date.today() - dt.timedelta(days=days_back)
            if candidate.weekday() >= 5:
                continue
            if days_back == 0 and dt.datetime.now().time() < TRADE_START_TIME:
                continue

            day_candles = candles(
                nifty,
                dt.datetime.combine(candidate, dt.time(9, 15)),
                dt.datetime.combine(candidate, dt.time(15, 30)),
                retries=2
            )
            if day_candles:
                last_session = candidate
                match_928 = [x for x in day_candles if x[0].hour == 9 and x[0].minute == 28]
                close_928 = match_928[0][4] if match_928 else day_candles[min(13, len(day_candles)-1)][4]
                break

        if not last_session:
            log("⚠️ No recent session candles returned by Groww API for preview.")
            return

        master = get_scrip_master()
        atm = round(close_928 / 50) * 50
        expiry, is_exp = pick_expiry(master, last_session)
        itm_off = get_itm_offset(last_session, is_exp)
        ce_strike, pe_strike = atm - itm_off, atm + itm_off
        legs = {'CE': get_opt(master, expiry, ce_strike, 'CE'), 'PE': get_opt(master, expiry, pe_strike, 'PE')}

        BOT_STATE["preview_date"] = last_session.strftime('%Y-%m-%d (%a)')
        BOT_STATE["nifty_close_928"] = close_928
        BOT_STATE["atm"] = atm
        BOT_STATE["itm_offset"] = itm_off
        BOT_STATE["expiry"] = expiry.strftime('%Y-%m-%d')
        BOT_STATE["ce_strike"] = ce_strike
        BOT_STATE["pe_strike"] = pe_strike
        if legs['CE']: BOT_STATE["ce_symbol"] = legs['CE']['symbol']
        if legs['PE']: BOT_STATE["pe_symbol"] = legs['PE']['symbol']

        session_end = dt.datetime.combine(last_session, dt.time(15, 30))
        update_dashboard_candles(legs, last_session, end_dt=session_end)

        for k, leg in legs.items():
            if not leg:
                continue
            c = candles(leg, dt.datetime.combine(last_session, START_RANGE), dt.datetime.combine(last_session, END_RANGE) + dt.timedelta(minutes=1), retries=2)
            if c:
                lvls = build_levels(max(x[2] for x in c))
                if k == 'CE':
                    BOT_STATE["ce_levels"] = lvls
                else:
                    BOT_STATE["pe_levels"] = lvls

        refresh_market_telemetry()
        log(f"✅ Loaded preview charts from {BOT_STATE['preview_date']} | ATM: {atm} ({itm_off} ITM)")
    except Exception as e:
        log(f"Last session preview note: {e}")

# --- Order Execution, Safety Bailout & Crash Handler ---
def place(inst, side, otype, price=0.0, trigger=None):
    qty = LOTS * LOT_SIZE
    if PAPER_MODE:
        log(f"PAPER {side} {inst['symbol']} {otype} lots={LOTS} qty={qty} price={price} trigger={trigger}")
        return f"PAPER-{int(time.time()*1000)}"
    order_type = (
        groww.ORDER_TYPE_STOP_LOSS if otype == 'SL' else
        (groww.ORDER_TYPE_LIMIT if otype == 'LIMIT' else groww.ORDER_TYPE_MARKET)
    )
    txn_type = groww.TRANSACTION_TYPE_BUY if side == 'BUY' else groww.TRANSACTION_TYPE_SELL
    params = {
        "trading_symbol": inst['symbol'],
        "quantity": qty,
        "validity": groww.VALIDITY_DAY,
        "exchange": groww.EXCHANGE_NSE,
        "segment": groww.SEGMENT_FNO,
        "product": groww.PRODUCT_MIS,
        "order_type": order_type,
        "transaction_type": txn_type,
        "price": round(price, 1) if otype != 'MARKET' else 0.0
    }
    if trigger:
        params["trigger_price"] = round(trigger, 1)
    res = groww.place_order(**params)
    return res.get('groww_order_id', 'UNKNOWN')

def cancel_order_safe(order_id):
    if PAPER_MODE or not order_id or str(order_id).startswith("PAPER"):
        return
    try:
        groww.cancel_order(groww_order_id=order_id, segment=groww.SEGMENT_FNO)
    except Exception as e:
        log(f"⚠️ Cancel order note ({order_id}): {e}")

def get_order_status(order_id):
    if PAPER_MODE or not order_id or str(order_id).startswith("PAPER"):
        return "PAPER"
    try:
        res = groww.get_order_status(groww_order_id=order_id, segment=groww.SEGMENT_FNO)
        if isinstance(res, dict):
            return str(res.get("order_status") or res.get("status", "")).upper()
    except Exception:
        pass
    return ""

def bail_unprotected(inst, reason="SL placement failed"):
    log(f"🚨 SAFETY BAILOUT ({reason}): Immediately exiting {inst['symbol']} at MARKET!", alert=True)
    try:
        place(inst, 'SELL', 'MARKET')
    except Exception as e:
        log(f"❌ CRITICAL: Bailout market sell failed for {inst['symbol']}: {e}", alert=True)
    OPEN_POSITION["active"] = False

def square_off_open():
    if OPEN_POSITION["active"] and OPEN_POSITION["inst"]:
        inst = OPEN_POSITION["inst"]
        try:
            cancel_order_safe(OPEN_POSITION.get("sl_order_id"))
            cancel_order_safe(OPEN_POSITION.get("tgt_order_id"))
            if not PAPER_MODE and groww:
                groww.place_order(
                    trading_symbol=inst['symbol'],
                    quantity=OPEN_POSITION["qty"],
                    validity=groww.VALIDITY_DAY,
                    exchange=groww.EXCHANGE_NSE,
                    segment=groww.SEGMENT_FNO,
                    product=groww.PRODUCT_MIS,
                    order_type=groww.ORDER_TYPE_MARKET,
                    transaction_type=groww.TRANSACTION_TYPE_SELL,
                    price=0.0
                )
            log(f"🛡️ CRASH RECOVERY (atexit): Closed open position {inst['symbol']}", alert=True)
        except Exception as e:
            print("atexit square_off_open error:", e)
        OPEN_POSITION["active"] = False

atexit.register(square_off_open)

def clear_active_levels():
    BOT_STATE["active_trade"] = "None"
    BOT_STATE["active_zone"] = None
    BOT_STATE["active_leg"] = None
    BOT_STATE["active_ltp"] = None
    BOT_STATE["entry_price"] = None
    BOT_STATE["sl_price"] = None
    BOT_STATE["tgt_price"] = None
    BOT_STATE["force_exit"] = False
    OPEN_POSITION["active"] = False
    OPEN_POSITION["inst"] = None
    OPEN_POSITION["sl_order_id"] = None
    OPEN_POSITION["tgt_order_id"] = None

def get_candle_body_bounds(leg_key, inst):
    """
    STRICT CANDLE BODY LOGIC (Ignores wicks/shadows completely):
    Returns (body_top, body_bottom, open_price, close_price) from the latest 1-min candle.
    """
    ltp = BOT_STATE["ce_ltp"] if leg_key == 'CE' else BOT_STATE["pe_ltp"]
    now = dt.datetime.now().replace(second=0, microsecond=0)
    c = candles(inst, now - dt.timedelta(minutes=2), now + dt.timedelta(minutes=1), retries=2)
    if c:
        _, op, _, _, cl = c[-1]
        body_top = max(op, cl)
        body_bottom = min(op, cl)
        return body_top, body_bottom, op, cl
    return ltp, ltp, ltp, ltp

def run_trade(leg_key, zone_name, inst, entry, levels_map, legs, trade_no, today):
    """
    Strict Candle Body Trigger Execution:
    - Entry, Target (+16), and SL (-15) checks strictly evaluate the CANDLE BODY (Open/Close), ignoring wicks.
    - Supports downward entry adjustment, opposite leg switch in AUTO mode, 3:00 PM unfilled cancel, and 3:18 PM square-off.
    """
    sl = round(entry - SL_PTS, 1)
    tgt = round(entry + TGT_PTS, 1)
    lvls = levels_map[leg_key]

    BOT_STATE["active_leg"] = leg_key
    BOT_STATE["active_zone"] = zone_name
    BOT_STATE["entry_price"] = entry
    BOT_STATE["sl_price"] = sl
    BOT_STATE["tgt_price"] = tgt
    BOT_STATE["active_ltp"] = entry
    BOT_STATE["active_trade"] = f"PENDING SL-BUY [{zone_name}]: {inst['symbol']} @ {entry} ({LOTS}L)"
    BOT_STATE["force_exit"] = False

    c_today = candles(inst, dt.datetime.combine(today, dt.time(9, 15)), dt.datetime.now(), retries=2)
    send_chart_snapshot(
        inst['symbol'], c_today, lvls, entry, sl, tgt,
        caption=f"🟡 [{leg_key}] SL-Buy Placed [{zone_name}]: {inst['symbol']} ({LOTS} Lots)\n🔵 Body Trigger: {entry} | 🟢 TGT (+16): {tgt} | 🔴 SL (-15): {sl}"
    )

    buy_order_id = place(inst, 'BUY', 'SL', price=round(entry + 1.0, 1), trigger=entry)
    filled = False
    entry_time = ""
    sl_order_id = None
    tgt_order_id = None
    last_adj_min = dt.datetime.now().replace(second=0, microsecond=0)

    while dt.datetime.now().time() < HARD_EXIT_TIME:
        now_dt = dt.datetime.now()
        now_t = now_dt.time()

        if BOT_STATE["force_exit"]:
            if not filled:
                cancel_order_safe(buy_order_id)
                log(f"🛑 [{leg_key}] Pending Buy Cancelled Manually: {inst['symbol']}", alert=True)
                clear_active_levels()
                return 0.0, False, False
            else:
                cancel_order_safe(sl_order_id)
                cancel_order_safe(tgt_order_id)
                place(inst, 'SELL', 'MARKET')
                exit_p = BOT_STATE["active_ltp"] or entry
                pts = round(exit_p - entry, 2)
                log(f"🛑 [{leg_key}] MANUAL SQUARE OFF: {inst['symbol']} @ {exit_p} ({pts:+.2f} pts)", alert=True)
                record_csv(trade_no, inst['symbol'], 'BUY', entry_time, entry, now_dt.strftime("%H:%M:%S"), exit_p, 'MANUAL EXIT', pts)
                clear_active_levels()
                return pts, True, False

        time.sleep(8)
        update_dashboard_candles(legs, today)
        refresh_market_telemetry()
        refresh_portfolio()

        body_top, body_bottom, op, cl = get_candle_body_bounds(leg_key, inst)
        BOT_STATE["active_ltp"] = cl

        # --- PHASE 1: ORDER NOT YET FILLED (Strictly check Candle Body touching Entry) ---
        if not filled:
            if now_t >= CANCEL_UNFILLED_TIME:
                cancel_order_safe(buy_order_id)
                log(f"⏰ [{leg_key}] 3:00 PM Cutoff: Unfilled entry cancelled for {inst['symbol']}", alert=True)
                clear_active_levels()
                return 0.0, False, False

            is_triggered = False
            if PAPER_MODE:
                # Strict Candle Body check: body_top (max of Open, Close) touches or crosses entry
                if body_top >= entry:
                    is_triggered = True
            else:
                st = get_order_status(buy_order_id)
                if st in ("COMPLETE", "EXECUTED", "FILLED"):
                    is_triggered = True
                elif st in ("REJECTED", "CANCELLED"):
                    log(f"⚠️ [{leg_key}] Buy order {st} by broker: {inst['symbol']}", alert=True)
                    clear_active_levels()
                    return 0.0, False, False

            if not is_triggered:
                cur_min = now_dt.replace(second=0, microsecond=0)
                if cur_min > last_adj_min:
                    last_adj_min = cur_min

                    # A) Downward Entry Adjustment if candle body closes lower into a better entry level
                    new_zone, new_entry = evaluate_entry(cl, lvls, is_first_trade=(trade_no == 1))
                    if new_entry is not None and new_entry < entry and body_top < new_entry:
                        cancel_order_safe(buy_order_id)
                        entry = new_entry
                        zone_name = new_zone
                        sl = round(entry - SL_PTS, 1)
                        tgt = round(entry + TGT_PTS, 1)
                        BOT_STATE["entry_price"] = entry
                        BOT_STATE["sl_price"] = sl
                        BOT_STATE["tgt_price"] = tgt
                        BOT_STATE["active_zone"] = zone_name
                        BOT_STATE["active_trade"] = f"ADJUSTED SL-BUY [{zone_name}]: {inst['symbol']} @ {entry} ({LOTS}L)"
                        buy_order_id = place(inst, 'BUY', 'SL', price=round(entry + 1.0, 1), trigger=entry)
                        log(f"🔽 [{leg_key}] Entry Adjusted Lower to {entry} ({zone_name}) based on candle body", alert=True)
                        continue

                    # B) Opposite Leg Switch in AUTO mode if opposite leg's candle body is closer to its trigger
                    if BOT_STATE["side_mode"] == "AUTO":
                        opp_key = 'PE' if leg_key == 'CE' else 'CE'
                        opp_inst = legs[opp_key]
                        opp_lvls = levels_map[opp_key]
                        opp_body_top, _, _, opp_cl = get_candle_body_bounds(opp_key, opp_inst)
                        _, opp_entry = evaluate_entry(opp_cl, opp_lvls, is_first_trade=(trade_no == 1))
                        if opp_entry is not None and opp_body_top > 0 and body_top > 0:
                            cur_dist = max(0.0, entry - body_top)
                            opp_dist = max(0.0, opp_entry - opp_body_top)
                            if opp_dist + 2.0 < cur_dist:
                                cancel_order_safe(buy_order_id)
                                log(f"🔄 Opposite Leg Switch: Cancelling {leg_key} (body dist {cur_dist:.1f}) -> Switching to {opp_key} (body dist {opp_dist:.1f})", alert=True)
                                clear_active_levels()
                                return 0.0, False, False
                continue

            # Order Filled!
            filled = True
            entry_time = now_dt.strftime("%H:%M:%S")
            OPEN_POSITION["active"] = True
            OPEN_POSITION["inst"] = inst
            OPEN_POSITION["qty"] = LOTS * LOT_SIZE
            BOT_STATE["active_trade"] = f"ACTIVE BUY [{zone_name}]: {inst['symbol']} @ {entry} ({LOTS}L)"
            log(f"🟢 [{leg_key}] Entry Filled (Candle Body Touch) [{zone_name}]: {inst['symbol']} @ {entry} | Lots: {LOTS} | TGT: {tgt} | SL: {sl}", alert=True)

            try:
                sl_order_id = place(inst, 'SELL', 'SL', price=round(sl - 1.0, 1), trigger=sl)
                OPEN_POSITION["sl_order_id"] = sl_order_id
            except Exception as e:
                bail_unprotected(inst, f"SL order failed: {e}")
                record_csv(trade_no, inst['symbol'], 'BUY', entry_time, entry, dt.datetime.now().strftime("%H:%M:%S"), cl, 'BAILOUT EXIT', round(cl - entry, 2))
                clear_active_levels()
                return round(cl - entry, 2), True, False

            try:
                tgt_order_id = place(inst, 'SELL', 'LIMIT', price=tgt)
                OPEN_POSITION["tgt_order_id"] = tgt_order_id
            except Exception as e:
                log(f"⚠️ Target limit order note: {e}")

        # --- PHASE 2: POSITION FILLED — MONITOR SL & TARGET VIA CANDLE BODY ---
        if not PAPER_MODE:
            sl_st = get_order_status(sl_order_id)
            tgt_st = get_order_status(tgt_order_id)
            if sl_st in ("COMPLETE", "EXECUTED", "FILLED"):
                cancel_order_safe(tgt_order_id)
                c_now = candles(inst, dt.datetime.combine(today, dt.time(9, 15)), dt.datetime.now(), retries=2)
                log(f"🔴 [{leg_key}] SL HIT [{zone_name}]: {inst['symbol']} (-{SL_PTS} pts)", alert=True)
                send_chart_snapshot(inst['symbol'], c_now, lvls, entry, sl, tgt, caption=f"🔴 [{leg_key}] SL HIT [{zone_name}]: {inst['symbol']} (-{SL_PTS} pts)")
                record_csv(trade_no, inst['symbol'], 'BUY', entry_time, entry, now_dt.strftime("%H:%M:%S"), sl, 'SL HIT', -SL_PTS)
                clear_active_levels()
                return -SL_PTS, True, True
            if tgt_st in ("COMPLETE", "EXECUTED", "FILLED"):
                cancel_order_safe(sl_order_id)
                c_now = candles(inst, dt.datetime.combine(today, dt.time(9, 15)), dt.datetime.now(), retries=2)
                log(f"✅ [{leg_key}] TARGET HIT [{zone_name}]: {inst['symbol']} (+{TGT_PTS} pts)", alert=True)
                send_chart_snapshot(inst['symbol'], c_now, lvls, entry, sl, tgt, caption=f"✅ [{leg_key}] TARGET HIT [{zone_name}]: {inst['symbol']} (+{TGT_PTS} pts)")
                record_csv(trade_no, inst['symbol'], 'BUY', entry_time, entry, now_dt.strftime("%H:%M:%S"), tgt, 'TARGET HIT', TGT_PTS)
                clear_active_levels()
                return TGT_PTS, True, False

        # Emergency Slippage Protection: Force Market Exit if Candle Body drops 3 pts below SL
        if body_bottom > 0 and body_bottom <= (sl - 3.0):
            cancel_order_safe(sl_order_id)
            cancel_order_safe(tgt_order_id)
            place(inst, 'SELL', 'MARKET')
            pts = round(cl - entry, 2)
            c_now = candles(inst, dt.datetime.combine(today, dt.time(9, 15)), dt.datetime.now(), retries=2)
            log(f"🚨 [{leg_key}] FORCE SL EXIT (Body > 3pts below SL): {inst['symbol']} @ {cl} ({pts:+.2f} pts)", alert=True)
            send_chart_snapshot(inst['symbol'], c_now, lvls, entry, sl, tgt, caption=f"🚨 [{leg_key}] FORCE SL EXIT: {inst['symbol']} ({pts:+.2f} pts)")
            record_csv(trade_no, inst['symbol'], 'BUY', entry_time, entry, now_dt.strftime("%H:%M:%S"), cl, 'FORCE SL EXIT', pts)
            clear_active_levels()
            return pts, True, True

        # Strict Candle Body SL Check (body_bottom = min(Open, Close) <= sl; ignores wicks)
        if body_bottom > 0 and body_bottom <= sl:
            cancel_order_safe(sl_order_id)
            cancel_order_safe(tgt_order_id)
            if PAPER_MODE:
                place(inst, 'SELL', 'MARKET')
            c_now = candles(inst, dt.datetime.combine(today, dt.time(9, 15)), dt.datetime.now(), retries=2)
            log(f"🔴 [{leg_key}] SL HIT (Candle Body) [{zone_name}]: {inst['symbol']} @ {sl} (-{SL_PTS} pts)", alert=True)
            send_chart_snapshot(inst['symbol'], c_now, lvls, entry, sl, tgt, caption=f"🔴 [{leg_key}] SL HIT (Candle Body) [{zone_name}]: {inst['symbol']} (-{SL_PTS} pts)")
            record_csv(trade_no, inst['symbol'], 'BUY', entry_time, entry, now_dt.strftime("%H:%M:%S"), sl, 'SL HIT', -SL_PTS)
            clear_active_levels()
            return -SL_PTS, True, True

        # Strict Candle Body Target Check (body_top = max(Open, Close) >= tgt; ignores wicks)
        if body_top >= tgt:
            cancel_order_safe(sl_order_id)
            cancel_order_safe(tgt_order_id)
            if PAPER_MODE:
                place(inst, 'SELL', 'LIMIT', price=tgt)
            c_now = candles(inst, dt.datetime.combine(today, dt.time(9, 15)), dt.datetime.now(), retries=2)
            log(f"✅ [{leg_key}] TARGET HIT (Candle Body) [{zone_name}]: {inst['symbol']} @ {tgt} (+{TGT_PTS} pts)", alert=True)
            send_chart_snapshot(inst['symbol'], c_now, lvls, entry, sl, tgt, caption=f"✅ [{leg_key}] TARGET HIT (Candle Body) [{zone_name}]: {inst['symbol']} (+{TGT_PTS} pts)")
            record_csv(trade_no, inst['symbol'], 'BUY', entry_time, entry, now_dt.strftime("%H:%M:%S"), tgt, 'TARGET HIT', TGT_PTS)
            clear_active_levels()
            return TGT_PTS, True, False

    # 3:18 PM Hard Square-Off
    if filled:
        cancel_order_safe(sl_order_id)
        cancel_order_safe(tgt_order_id)
        place(inst, 'SELL', 'MARKET')
        exit_p = BOT_STATE["active_ltp"] or entry
        pts = round(exit_p - entry, 2)
        log(f"⏰ [{leg_key}] 3:18 PM HARD SQUARE-OFF: {inst['symbol']} @ {exit_p} ({pts:+.2f} pts)", alert=True)
        record_csv(trade_no, inst['symbol'], 'BUY', entry_time, entry, dt.datetime.now().strftime("%H:%M:%S"), exit_p, 'TIME EXIT (3:18 PM)', pts)
    clear_active_levels()
    return (pts if filled else 0.0), filled, False

def keep_alive_off_hours(status_label, notice_text, load_preview=True):
    BOT_STATE["status"] = status_label
    BOT_STATE["market_closed"] = True
    BOT_STATE["market_notice"] = notice_text
    log(f"ℹ️ {notice_text}", alert=True)
    if load_preview:
        load_last_session_preview()
    while True:
        refresh_market_telemetry()
        refresh_portfolio()
        time.sleep(60)

def main():
    threading.Thread(target=start_web_server, daemon=True).start()
    try:
        login()
        refresh_market_telemetry()
        refresh_portfolio()
        BOT_STATE["status"] = "Waiting for 9:30 AM"
    except Exception as e:
        BOT_STATE["status"] = f"Login Error: {e}"
        log(f"❌ Groww Connection Failed!\nError: {e}\n(Web Terminal is still active for monitoring)", alert=True)
        while True:
            time.sleep(60)

    today = dt.date.today()
    now_time = dt.datetime.now().time()

    if today.weekday() >= 5:
        day_name = today.strftime("%A")
        keep_alive_off_hours(
            f"Market Closed ({day_name})",
            f"ഇന്ന് മാർക്കറ്റ് ക്ലോസ്ഡ് ആണ് ({day_name} - Weekend). ട്രേഡിംഗ് സ്ക്രിപ്റ്റ് റൺ ചെയ്യുന്നതല്ല; അവസാന സെഷൻ ചാർട്ടുകളും പോർട്ട്‌ഫോളിയോയും കാണാവുന്നതാണ്."
        )

    if now_time >= HARD_EXIT_TIME:
        keep_alive_off_hours(
            "Market Hours Completed (3:18 PM Closed)",
            "ഇന്നത്തെ മാർക്കറ്റ് സമയം (3:18 PM) കഴിഞ്ഞിരിക്കുന്നു. ട്രേഡിംഗ് സ്ക്രിപ്റ്റ് റൺ ചെയ്യുന്നതല്ല; പോർട്ട്‌ഫോളിയോ കാണാൻ മുകളിലുള്ള 'Portfolio' ബട്ടൺ ക്ലിക്ക് ചെയ്യുക."
        )

    master = get_scrip_master()
    
    while dt.datetime.now().time() < dt.time(9, 30, 5):
        refresh_market_telemetry()
        time.sleep(5)

    nifty = {'symbol': 'NIFTY', 'groww_symbol': 'NSE-NIFTY', 'exch': 'NSE', 'segment': 'CASH'}
    t0 = dt.datetime.combine(today, STRIKE_TIME)
    idx = candles(nifty, t0, t0 + dt.timedelta(minutes=1))
    
    if not idx:
        last_err = BOT_STATE["recent_logs"][-1] if BOT_STATE["recent_logs"] else ""
        if "Access forbidden" in last_err or "403" in last_err:
            keep_alive_off_hours(
                "API Permission Error (403 Forbidden)",
                "⚠️ Groww Market Data API returned 'Access forbidden'. Please enable/subscribe to the Market Data API plan in Groww Trading APIs settings."
            )
        keep_alive_off_hours(
            "Market Holiday (NSE Closed)",
            "ഇന്ന് മാർക്കറ്റ് അവധിയാണ് (NSE Trading Holiday). ട്രേഡിംഗ് സ്ക്രിപ്റ്റ് റൺ ചെയ്യുന്നതല്ല; അവസാന സെഷൻ ചാർട്ടുകളും പോർട്ട്‌ഫോളിയോയും കാണാവുന്നതാണ്."
        )

    close = idx[0][4]
    atm = round(close / 50) * 50
    expiry, is_expiry_day = pick_expiry(master, today)
    itm_offset = get_itm_offset(today, is_expiry_day)
    ce_strike, pe_strike = atm - itm_offset, atm + itm_offset

    legs = {'CE': get_opt(master, expiry, ce_strike, 'CE'), 'PE': get_opt(master, expiry, pe_strike, 'PE')}
    
    BOT_STATE["nifty_close_928"] = close
    BOT_STATE["atm"] = atm
    BOT_STATE["itm_offset"] = itm_offset
    BOT_STATE["expiry"] = expiry.strftime('%Y-%m-%d')
    BOT_STATE["ce_strike"] = ce_strike
    BOT_STATE["pe_strike"] = pe_strike
    BOT_STATE["ce_symbol"] = legs['CE']['symbol']
    BOT_STATE["pe_symbol"] = legs['PE']['symbol']

    levels_map = {}
    for k, leg in legs.items():
        c = candles(leg, dt.datetime.combine(today, START_RANGE), dt.datetime.combine(today, END_RANGE) + dt.timedelta(minutes=1))
        lvls = build_levels(max(x[2] for x in c))
        levels_map[k] = lvls
        if k == 'CE':
            BOT_STATE["ce_levels"] = lvls
        else:
            BOT_STATE["pe_levels"] = lvls
        send_chart_snapshot(
            leg['symbol'], c, lvls,
            caption=f"📸 {leg['symbol']} 9:16-9:29 5-Level Grid ({itm_offset} ITM)\nP6:{lvls['p6']} | H:{lvls['hi']} | M6:{lvls['m6']} | M12:{lvls['m12']} | M24:{lvls['m24']}"
        )

    update_dashboard_candles(legs, today)
    refresh_market_telemetry()
    refresh_portfolio()
    BOT_STATE["status"] = "Live Trading Active (09:30–15:18)"

    pnl, filled_trades = 0.0, 0
    stop_reason = None
    last_checked_min = dt.datetime.combine(today, TRADE_START_TIME)
    reentry_leg, reentry_zone, reentry_price, reentry_used = None, None, None, False
    
    while dt.datetime.now().time() < HARD_EXIT_TIME:
        if pnl <= MAX_DAILY_LOSS:
            stop_reason = ("Daily Max Loss Reached (-60 pts)", f"🛑 ഇന്നത്തെ മാക്സിമം സ്റ്റോപ്പ് ലോസ് ({pnl:+.2f} pts) എത്തിയിരിക്കുന്നു. ഇന്നത്തെ ട്രേഡിംഗ് നിർത്തിവെച്ചിരിക്കുന്നു.")
            break
        if pnl >= MAX_DAILY_PROFIT:
            stop_reason = ("Daily Target Cleared! 🎯", f"🎯 ഇന്നത്തെ ടാർഗറ്റ് ക്ലിയർ ആയി! ({pnl:+.2f} pts / ₹{pnl*LOT_SIZE*LOTS:,.0f}). ഇന്നത്തെ ട്രേഡിംഗ് അവസാനിപ്പിച്ചിരിക്കുന്നു.")
            break
        if filled_trades >= 5 and pnl >= SIDEWAYS_PROFIT:
            stop_reason = ("Sideways Target Cleared! 🎯", f"✅ 5 ട്രേഡുകളിൽ +{pnl:.2f} pts ലാഭം നേടി. ഇന്നത്തെ ട്രേഡിംഗ് നിർത്തിവെച്ചിരിക്കുന്നു.")
            break

        if BOT_STATE["paused"]:
            BOT_STATE["status"] = "Paused by User"
            refresh_market_telemetry()
            time.sleep(5)
            continue
        else:
            BOT_STATE["status"] = f"Live Watching [{BOT_STATE['side_mode']} | {LOTS}L] (Till 3:18 PM)"

        if reentry_leg is not None and not reentry_used:
            k = reentry_leg
            reentry_used = True
            res, was_filled, hit_sl = run_trade(k, f"RE-ENTRY ({reentry_zone})", legs[k], reentry_price, levels_map, legs, filled_trades + 1, today)
            if was_filled:
                filled_trades += 1
                BOT_STATE["trades_count"] = filled_trades
                pnl = round(pnl + res, 2)
                BOT_STATE["pnl"] = pnl
            reentry_leg, reentry_zone, reentry_price = None, None, None
            continue

        now = dt.datetime.now().replace(second=0, microsecond=0)
        if now == last_checked_min or dt.datetime.now().second < 4:
            time.sleep(1)
            continue
        last_checked_min = now

        if now.time() >= CANCEL_UNFILLED_TIME:
            BOT_STATE["status"] = "No New Entries After 3:00 PM"
            update_dashboard_candles(legs, today)
            refresh_market_telemetry()
            continue

        update_dashboard_candles(legs, today)
        refresh_market_telemetry()
        refresh_portfolio()

        watch_keys = ['CE', 'PE'] if BOT_STATE["side_mode"] == "AUTO" else [BOT_STATE["side_mode"]]

        # Evaluate candidates strictly using Candle Body (Open / Close)
        candidates = []
        for k in watch_keys:
            leg = legs[k]
            c = candles(leg, now - dt.timedelta(minutes=1), now, retries=2)
            if not c:
                continue
            _, op, _, _, cl = c[-1]
            body_top = max(op, cl)

            zone_name, entry = evaluate_entry(cl, levels_map[k], is_first_trade=(filled_trades == 0))
            if k == 'CE':
                BOT_STATE["ce_next_trigger"] = entry or 0.0
            else:
                BOT_STATE["pe_next_trigger"] = entry or 0.0

            if entry is not None:
                dist = abs(entry - body_top)
                candidates.append((dist, k, zone_name, entry))

        candidates.sort(key=lambda x: x[0])

        if candidates:
            _, k, zone_name, entry = candidates[0]
            res, was_filled, hit_sl = run_trade(k, zone_name, legs[k], entry, levels_map, legs, filled_trades + 1, today)
            if was_filled:
                filled_trades += 1
                BOT_STATE["trades_count"] = filled_trades
                pnl = round(pnl + res, 2)
                BOT_STATE["pnl"] = pnl
                if hit_sl:
                    reentry_leg, reentry_zone, reentry_price, reentry_used = k, zone_name, entry, False
                else:
                    reentry_leg, reentry_zone, reentry_price, reentry_used = None, None, None, False

    # Always send local CSV report to Telegram at end of day
    csv_file = os.path.join(BASE_DIR, f"trades_{today}.csv")
    if os.path.exists(csv_file):
        send_tg_doc(csv_file, caption=f"📊 Trading Report ({today}) | Net PnL: {pnl:+.2f} pts (₹{pnl*LOT_SIZE*LOTS:,.0f})")

    if stop_reason:
        keep_alive_off_hours(stop_reason[0], stop_reason[1], load_preview=False)
    else:
        keep_alive_off_hours(
            "Market Closed (3:18 PM)",
            "ഇന്നത്തെ മാർക്കറ്റ് സമയം പൂർത്തിയായിരിക്കുന്നു (3:18 PM). ട്രേഡിംഗ് അവസാനിച്ചു; പോർട്ട്‌ഫോളിയോ കാണാൻ മുകളിലുള്ള 'Portfolio' ബട്ടൺ ക്ലിക്ക് ചെയ്യുക.",
            load_preview=False
        )

if __name__ == "__main__":
    main()
