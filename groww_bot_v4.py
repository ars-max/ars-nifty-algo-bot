import os, json, time, requests, pyotp, threading, urllib.parse
import datetime as dt
import pandas as pd
import mplfinance as mpf
from flask import Flask, render_template_string, jsonify, request, Response
from growwapi import GrowwAPI

# --- Strategy & Risk Settings ---
PAPER_MODE = True       # Set to False for live orders after testing
LOTS = 1
LOT_SIZE = 65           # Update to current Nifty lot size (e.g., 75)
ITM_OFFSET = 150
SL_PTS = 15.0           # 15-point Stop Loss for every entry
TGT_PTS = 16.0          # 16-point Target for every entry
DAY_MAX_LOSS = -45.0
DAY_MAX_PROFIT = 45.0
SIDEWAYS_PROFIT = 16.0

START_RANGE = dt.time(9, 16)
END_RANGE = dt.time(9, 29)
STRIKE_TIME = dt.time(9, 28)
TRADE_START_TIME = dt.time(9, 30)
END_TIME = dt.time(15, 15)  # Active trading window until 3:15 PM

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
        "web_pass": (os.environ.get("WEB_PASS") or file_cfg.get("web_pass", "admin123")).strip()
    }

cfg = load_config()
groww = None

BOT_STATE = {
    "status": "Starting...",
    "paper_mode": PAPER_MODE,
    "paused": False,
    "force_exit": False,
    "side_mode": "AUTO",     # "AUTO" (1st breakout CE or PE), "CE" (Only Call), "PE" (Only Put)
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
    "expiry": "-",
    "ce_symbol": "-",
    "pe_symbol": "-",
    "ce_strike": 0,
    "pe_strike": 0,
    "ce_high": 0.0,      # H (Blue)
    "ce_med": 0.0,       # M = H - 12 (Yellow)
    "ce_low": 0.0,       # L = H - 24 (Blue)
    "pe_high": 0.0,      # H (Blue)
    "pe_med": 0.0,       # M = H - 12 (Yellow)
    "pe_low": 0.0,       # L = H - 24 (Blue)
    "ce_ltp": 0.0,
    "pe_ltp": 0.0,
    "ce_next_trigger": 0.0,
    "pe_next_trigger": 0.0,
    "ce_greeks": {"delta": "-", "iv": "-", "oi": "-"},
    "pe_greeks": {"delta": "-", "iv": "-", "oi": "-"},
    "pnl": 0.0,
    "trades_count": 0,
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

        <!-- Live Nifty & VIX Ticker -->
        <div class="flex flex-wrap items-center gap-5 bg-slate-900/90 px-4 py-2 rounded-lg border border-slate-800">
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
            <div class="h-7 w-px bg-slate-800 hidden sm:block"></div>
            <div class="hidden sm:block">
                <div class="text-[11px] uppercase tracking-wider text-slate-400">SESSION WINDOW</div>
                <div class="text-xs mono text-emerald-300">09:30 AM – 03:15 PM</div>
            </div>
        </div>

        <!-- Action Controls, CE/PE Mode Selector & Portfolio Drawer Trigger -->
        <div class="flex flex-wrap items-center gap-2">
            <div class="flex items-center bg-slate-900 p-1 rounded-lg border border-slate-700">
                <button onclick="setSideMode('AUTO')" id="btn-side-AUTO" class="px-2.5 py-1 text-xs font-bold rounded-md bg-sky-600 text-white transition">
                    ⚡ AUTO (1st Hit)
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

    <!-- Market Closure / API Alert Banner -->
    <div id="market-banner" class="hidden mt-4 rounded-xl bg-rose-950/80 border border-rose-500/50 px-4 py-3 text-sm font-medium text-rose-200 flex flex-wrap items-center justify-between gap-3">
        <div class="flex items-center gap-3">
            <span class="text-lg">⚠️</span>
            <div>
                <span id="market-notice-text"></span>
                <span id="preview-date-badge" class="hidden ml-2 px-2 py-0.5 text-xs font-semibold rounded bg-amber-500/20 text-amber-300 border border-amber-500/40"></span>
            </div>
        </div>
        <button onclick="openPortfolioDrawer()" class="shrink-0 px-3 py-1 text-xs font-semibold rounded-lg bg-rose-500/20 hover:bg-rose-500/30 text-rose-100 border border-rose-400/40 transition">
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
            <div class="text-xs text-slate-400 mt-1">Target: <span class="mono text-emerald-400">+16 pts</span> | SL: <span class="mono text-rose-400">-15 pts</span></div>
        </div>

        <div class="glass rounded-xl p-4">
            <div class="flex justify-between items-center">
                <span class="text-xs font-semibold uppercase tracking-wider text-slate-400">Active Trade Risk / Reward</span>
                <span id="active-leg-badge" class="text-xs font-bold mono text-slate-400">IDLE</span>
            </div>
            <div id="rr-levels" class="text-xs mono mt-1.5 text-slate-300">Watching CE & PE breakout triggers...</div>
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
                <span class="text-xs font-semibold uppercase tracking-wider text-slate-400">H / M / L & Breakout Triggers</span>
                <span class="text-xs mono text-sky-400">ATM: <b id="atm-val">-</b> (<span id="exp-val">-</span>)</span>
            </div>
            <div class="mt-2 space-y-1 text-xs mono">
                <div class="flex justify-between">
                    <span class="text-emerald-300 font-semibold" id="ce-sym-short">CE: -</span>
                    <span id="ce-hml" class="text-slate-300">H:- M:- L:-</span>
                </div>
                <div class="flex justify-between">
                    <span class="text-rose-300 font-semibold" id="pe-sym-short">PE: -</span>
                    <span id="pe-hml" class="text-slate-300">H:- M:- L:-</span>
                </div>
            </div>
        </div>

        <div class="glass rounded-xl p-4">
            <div class="flex justify-between items-center">
                <span class="text-xs font-semibold uppercase tracking-wider text-slate-400">Groww Available Margin</span>
                <span class="text-[11px] text-slate-500" id="port-updated">-</span>
            </div>
            <div id="cash-val" class="text-2xl font-bold mono mt-2 text-sky-400">₹0.00</div>
            <div class="text-xs text-slate-400 mt-1">Lot Config: <span class="mono text-slate-200" id="lot-info">1 Lot (65 Qty)</span></div>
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
                    <span>Trig: <b id="ce-trig" class="text-purple-400">-</b></span>
                    <span>H: <b id="ce-high" class="text-sky-400">-</b></span>
                    <span>M: <b id="ce-med" class="text-amber-400">-</b></span>
                    <span>L: <b id="ce-low" class="text-sky-400">-</b></span>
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
                    <span>Trig: <b id="pe-trig" class="text-purple-400">-</b></span>
                    <span>H: <b id="pe-high" class="text-sky-400">-</b></span>
                    <span>M: <b id="pe-med" class="text-amber-400">-</b></span>
                    <span>L: <b id="pe-low" class="text-sky-400">-</b></span>
                </div>
            </div>
            <div id="pe-tv-chart" class="w-full h-[320px] rounded-lg overflow-hidden border border-slate-800"></div>
        </div>
    </section>

    <!-- Bottom Tabbed Section: Algo Trades & Live System Logs -->
    <section class="glass rounded-xl p-4 mt-4">
        <div class="flex flex-wrap gap-2 border-b border-slate-800 pb-3 mb-3">
            <button onclick="switchTab('trades')" id="tab-trades" class="px-3.5 py-1.5 text-xs font-semibold rounded-lg bg-sky-600 text-white">
                🤖 Algo Trades Today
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
            await fetch('/api/control', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ action, ...payload })
            });
            updateDashboard();
        }

        function setSideMode(mode) {
            sendControl('set_side_mode', { mode });
        }

        function squareOffConfirm() {
            if (confirm('Are you sure you want to immediately SQUARE OFF the active position?')) {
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

        function syncChartLines(tvObj, hVal, mVal, lVal, nextTrig, isActive, entry, sl, tgt) {
            tvObj.lines.forEach(l => tvObj.series.removePriceLine(l));
            tvObj.lines = [];
            if (hVal > 0) {
                tvObj.lines.push(tvObj.series.createPriceLine({
                    price: hVal, color: '#38bdf8', lineWidth: 2, lineStyle: 0, axisLabelVisible: true, title: 'H (High)'
                }));
            }
            if (mVal > 0) {
                tvObj.lines.push(tvObj.series.createPriceLine({
                    price: mVal, color: '#facc15', lineWidth: 2, lineStyle: 2, axisLabelVisible: true, title: 'M (H-12)'
                }));
            }
            if (lVal > 0) {
                tvObj.lines.push(tvObj.series.createPriceLine({
                    price: lVal, color: '#38bdf8', lineWidth: 2, lineStyle: 2, axisLabelVisible: true, title: 'L (H-24)'
                }));
            }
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
            } else if (nextTrig > 0) {
                tvObj.lines.push(tvObj.series.createPriceLine({
                    price: nextTrig, color: '#c084fc', lineWidth: 1, lineStyle: 3, axisLabelVisible: true, title: 'NEXT TRIG'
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

                document.getElementById('trades-count').innerText = d.trades_count;
                const pnlEl = document.getElementById('pnl-val');
                const rupees = (d.pnl * (d.lot_size || 65)).toFixed(0);
                pnlEl.innerText = `${d.pnl >= 0 ? '+' : ''}${d.pnl.toFixed(2)} pts (₹${rupees})`;
                pnlEl.className = 'text-2xl font-bold mono mt-2 ' + (d.pnl >= 0 ? 'text-emerald-400' : 'text-rose-400');

                const bar = document.getElementById('rr-bar');
                if (d.entry_price && d.sl_price && d.tgt_price) {
                    document.getElementById('active-leg-badge').innerText = `${d.active_leg} (${d.active_zone || 'ACTIVE'})`;
                    document.getElementById('active-leg-badge').className = 'text-xs font-bold mono ' + (d.active_leg === 'CE' ? 'text-emerald-400' : 'text-rose-400');
                    const cur = d.active_ltp || d.entry_price;
                    const diff = (cur - d.entry_price).toFixed(1);
                    document.getElementById('rr-levels').innerHTML = `LTP: <b class="text-white">${cur}</b> (${diff >= 0 ? '+' : ''}${diff} pts)`;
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
                    document.getElementById('rr-levels').innerText = d.market_closed ? 'Session Closed' : `Waiting for ${d.side_mode} breakout trigger...`;
                    document.getElementById('rr-sl-lbl').innerText = 'SL: --';
                    document.getElementById('rr-ent-lbl').innerText = 'ENTRY: --';
                    document.getElementById('rr-tgt-lbl').innerText = 'TGT: --';
                    bar.style.width = '50%';
                    bar.className = 'h-full bg-slate-700';
                }

                document.getElementById('atm-val').innerText = d.atm || '-';
                document.getElementById('exp-val').innerText = d.expiry || '-';
                document.getElementById('ce-sym-short').innerText = d.ce_symbol;
                document.getElementById('pe-sym-short').innerText = d.pe_symbol;
                if (d.ce_high > 0) {
                    document.getElementById('ce-hml').innerText = `H:${d.ce_high} M:${d.ce_med} L:${d.ce_low} (T:${d.ce_next_trigger || '-'})`;
                }
                if (d.pe_high > 0) {
                    document.getElementById('pe-hml').innerText = `H:${d.pe_high} M:${d.pe_med} L:${d.pe_low} (T:${d.pe_next_trigger || '-'})`;
                }

                const port = d.portfolio || {};
                const holdingsList = port.holdings || [];
                const positionsList = port.positions || [];

                document.getElementById('cash-val').innerText = port.available_cash || '₹0.00';
                document.getElementById('port-updated').innerText = port.last_updated || '-';
                document.getElementById('lot-info').innerText = `${d.lots} Lot (${d.lots * d.lot_size} Qty)`;

                document.getElementById('holdings-count-badge').innerText = holdingsList.length;
                document.getElementById('drawer-cash-val').innerText = port.available_cash || '₹0.00';
                document.getElementById('drawer-port-updated').innerText = port.last_updated || '-';

                const totalHoldingsPnl = holdingsList.reduce((acc, item) => acc + (parseFloat(item.pnl) || 0), 0);
                const dPnlEl = document.getElementById('drawer-holdings-pnl');
                dPnlEl.innerText = `${totalHoldingsPnl >= 0 ? '+' : ''}₹${totalHoldingsPnl.toLocaleString('en-IN', {minimumFractionDigits: 2})}`;
                dPnlEl.className = 'text-lg font-bold mono mt-1 ' + (totalHoldingsPnl >= 0 ? 'text-emerald-400' : 'text-rose-400');

                document.getElementById('ce-title').innerText = d.ce_symbol;
                document.getElementById('ce-ltp').innerText = d.ce_ltp || '-';
                document.getElementById('ce-trig').innerText = d.ce_next_trigger || '-';
                document.getElementById('ce-high').innerText = d.ce_high || '-';
                document.getElementById('ce-med').innerText = d.ce_med || '-';
                document.getElementById('ce-low').innerText = d.ce_low || '-';

                document.getElementById('pe-title').innerText = d.pe_symbol;
                document.getElementById('pe-ltp').innerText = d.pe_ltp || '-';
                document.getElementById('pe-trig').innerText = d.pe_next_trigger || '-';
                document.getElementById('pe-high').innerText = d.pe_high || '-';
                document.getElementById('pe-med').innerText = d.pe_med || '-';
                document.getElementById('pe-low').innerText = d.pe_low || '-';

                if (d.ce_candles && d.ce_candles.length > 0) {
                    ceTV.series.setData(d.ce_candles);
                    syncChartLines(ceTV, d.ce_high, d.ce_med, d.ce_low, d.ce_next_trigger, d.active_leg === 'CE', d.entry_price, d.sl_price, d.tgt_price);
                }
                if (d.pe_candles && d.pe_candles.length > 0) {
                    peTV.series.setData(d.pe_candles);
                    syncChartLines(peTV, d.pe_high, d.pe_med, d.pe_low, d.pe_next_trigger, d.active_leg === 'PE', d.entry_price, d.sl_price, d.tgt_price);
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

@app.route('/')
def index():
    return render_template_string(HTML_TEMPLATE)

@app.route('/api/state')
def get_state():
    BOT_STATE["lot_size"] = LOT_SIZE
    BOT_STATE["lots"] = LOTS
    BOT_STATE["paper_mode"] = PAPER_MODE
    return jsonify(BOT_STATE)

@app.route('/api/control', methods=['POST'])
def control_bot():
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
    return jsonify({"ok": True, "paused": BOT_STATE["paused"], "side_mode": BOT_STATE["side_mode"]})

def start_web_server():
    app.run(host='0.0.0.0', port=5000, debug=False, use_reloader=False)

# --- Telegram & Logging Helpers ---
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

def record_csv(trade_no, symbol, side, entry_t, entry_p, exit_t, exit_p, reason, pts):
    fname = os.path.join(BASE_DIR, f"trades_{dt.date.today()}.csv")
    exists = os.path.exists(fname)
    with open(fname, "a") as f:
        if not exists:
            f.write("Trade No,Symbol,Entry Time,Entry Price,Exit Time,Exit Price,Reason,Points,Rupees\n")
        f.write(f"{trade_no},{symbol},{entry_t},{entry_p},{exit_t},{exit_p},{reason},{pts:+.2f},{pts*LOT_SIZE:+.2f}\n")
    BOT_STATE["trade_history"].append({"no": trade_no, "symbol": symbol, "entry": entry_p, "exit": exit_p, "reason": reason, "pts": pts})
    return fname

def send_chart_snapshot(symbol, candle_data, h_val, entry=None, sl=None, tgt=None, caption=""):
    try:
        if not candle_data:
            return
        df = pd.DataFrame(candle_data, columns=['Date', 'Open', 'High', 'Low', 'Close'])
        df.set_index('Date', inplace=True)
        
        m_val = round(h_val - 12.0, 1)
        l_val = round(h_val - 24.0, 1)
        lines = [h_val, m_val, l_val]
        colors = ['dodgerblue', 'gold', 'deepskyblue']
        if entry and sl and tgt:
            lines.extend([entry, tgt, sl])
            colors.extend(['purple', 'green', 'red'])
            
        img_path = os.path.join(BASE_DIR, f"{symbol}_snap.png")
        hlines = dict(hlines=lines, colors=colors, linestyle='-.', linewidths=1.5)
        mpf.plot(df, type='candle', style='charles', title=f"{symbol} (H:{h_val} | M:{m_val} | L:{l_val})", hlines=hlines, savefig=img_path)
        send_tg_photo(img_path, caption=caption)
    except Exception as e:
        log(f"Chart snapshot error: {e}")

# --- Strategy Zone & Entry Calculator (H, M = H-12, L = H-24) ---
def determine_zone_entry(close_price, h_val, m_val, l_val):
    if close_price > h_val:
        return "HIGH ZONE (H+6)", round(h_val + 6.0, 1)
    elif close_price > m_val:
        return "MEDIUM ZONE (M+12)", round(m_val + 12.0, 1)
    else:
        return "LOW ZONE (L+18)", round(l_val + 18.0, 1)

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
                    BOT_STATE["portfolio"]["available_cash"] = f"₹{float(cash):,.2f}"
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

# --- Groww TOTP Authentication ---
def login():
    global groww
    if not cfg["groww_totp_token"] or not cfg["groww_totp_secret"]:
        raise RuntimeError("GROWW_API_KEY (TOTP Token) or GROWW_TOTP_SECRET is empty!")
    try:
        totp_gen = pyotp.TOTP(cfg["groww_totp_secret"])
        totp_code = totp_gen.now()
        access_token = GrowwAPI.get_access_token(
            api_key=cfg["groww_totp_token"],
            totp=totp_code
        )
        groww = GrowwAPI(access_token)
        mode = "PAPER" if PAPER_MODE else "LIVE"
        log(f"✅ Groww Connection Successful! [{mode} MODE]\n🌐 A-R-S NIFTY 50 ALGO TERMINAL active (09:30 AM – 03:15 PM).", alert=True)
    except Exception as e:
        detail = getattr(getattr(e, 'response', None), 'text', str(e))
        raise RuntimeError(f"{e} | Details: {detail}")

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

def candles(inst, start_dt, end_dt):
    s_str = start_dt.strftime("%Y-%m-%d %H:%M:%S")
    e_str = end_dt.strftime("%Y-%m-%d %H:%M:%S")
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
            log(f"Candle fetch error ({inst['symbol']}): {e1} | {e2}")
            return []

    raw_list = []
    if isinstance(res, dict):
        raw_list = res.get('candles') or res.get('payload', {}).get('candles') or []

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
        log("🔄 Loading last trading session candles & H/M/L levels for preview...")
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
                dt.datetime.combine(candidate, dt.time(15, 30))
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
        ce_strike, pe_strike = atm - ITM_OFFSET, atm + ITM_OFFSET
        expiry, _ = pick_expiry(master, last_session)
        legs = {'CE': get_opt(master, expiry, ce_strike, 'CE'), 'PE': get_opt(master, expiry, pe_strike, 'PE')}

        BOT_STATE["preview_date"] = last_session.strftime('%Y-%m-%d (%a)')
        BOT_STATE["nifty_close_928"] = close_928
        BOT_STATE["atm"] = atm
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
            c = candles(leg, dt.datetime.combine(last_session, START_RANGE), dt.datetime.combine(last_session, END_RANGE) + dt.timedelta(minutes=1))
            if c:
                h_val = round(max(x[2] for x in c), 1)
                m_val = round(h_val - 12.0, 1)
                l_val = round(h_val - 24.0, 1)
                if k == 'CE':
                    BOT_STATE["ce_high"], BOT_STATE["ce_med"], BOT_STATE["ce_low"] = h_val, m_val, l_val
                else:
                    BOT_STATE["pe_high"], BOT_STATE["pe_med"], BOT_STATE["pe_low"] = h_val, m_val, l_val

        refresh_market_telemetry()
        log(f"✅ Loaded preview charts from {BOT_STATE['preview_date']} | ATM: {atm}")
    except Exception as e:
        log(f"Last session preview note: {e}")

def place(inst, side, otype, price=0.0, trigger=None):
    if PAPER_MODE:
        log(f"PAPER {side} {inst['symbol']} {otype} price={price} trigger={trigger}")
        return 'PAPER'
    order_type = groww.ORDER_TYPE_STOP_LOSS if otype == 'SL' else (groww.ORDER_TYPE_LIMIT if otype == 'LIMIT' else groww.ORDER_TYPE_MARKET)
    txn_type = groww.TRANSACTION_TYPE_BUY if side == 'BUY' else groww.TRANSACTION_TYPE_SELL
    params = {
        "trading_symbol": inst['symbol'], "quantity": LOTS * LOT_SIZE, "validity": groww.VALIDITY_DAY,
        "exchange": groww.EXCHANGE_NSE, "segment": groww.SEGMENT_FNO, "product": groww.PRODUCT_MIS,
        "order_type": order_type, "transaction_type": txn_type,
        "price": round(price, 1) if otype != 'MARKET' else 0.0
    }
    if trigger:
        params["trigger_price"] = round(trigger, 1)
    res = groww.place_order(**params)
    return res.get('groww_order_id', 'UNKNOWN')

def clear_active_levels():
    BOT_STATE["active_trade"] = "None"
    BOT_STATE["active_zone"] = None
    BOT_STATE["active_leg"] = None
    BOT_STATE["active_ltp"] = None
    BOT_STATE["entry_price"] = None
    BOT_STATE["sl_price"] = None
    BOT_STATE["tgt_price"] = None
    BOT_STATE["force_exit"] = False

def execute_triggered_trade(leg_key, zone_name, inst, entry_price, h_val, trade_no, legs, today):
    """Executes an immediate BUY once price breaks the trigger level after 9:30 AM, then manages +16 TGT / -15 SL."""
    sl = round(entry_price - SL_PTS, 1)
    tgt = round(entry_price + TGT_PTS, 1)
    entry_time = dt.datetime.now().strftime("%H:%M:%S")

    BOT_STATE["active_leg"] = leg_key
    BOT_STATE["active_zone"] = zone_name
    BOT_STATE["entry_price"] = entry_price
    BOT_STATE["sl_price"] = sl
    BOT_STATE["tgt_price"] = tgt
    BOT_STATE["active_ltp"] = entry_price
    BOT_STATE["active_trade"] = f"ACTIVE BUY [{zone_name}]: {inst['symbol']} @ {entry_price}"
    BOT_STATE["force_exit"] = False

    place(inst, 'BUY', 'LIMIT', price=round(entry_price + 0.5, 1))
    log(f"🟢 [{leg_key}] ENTRY TRIGGERED [{zone_name}]: {inst['symbol']} @ {entry_price} | TGT (+16): {tgt} | SL (-15): {sl}", alert=True)
    
    c_today = candles(inst, dt.datetime.combine(today, dt.time(9, 15)), dt.datetime.now())
    send_chart_snapshot(
        inst['symbol'], c_today, h_val, entry_price, sl, tgt,
        caption=f"🟢 [{leg_key}] BUY TRIGGERED [{zone_name}]: {inst['symbol']}\n🔵 Entry: {entry_price} | 🟢 TGT (+16): {tgt} | 🔴 SL (-15): {sl}"
    )

    while dt.datetime.now().time() < END_TIME:
        if BOT_STATE["force_exit"]:
            place(inst, 'SELL', 'MARKET')
            exit_p = BOT_STATE["active_ltp"] or entry_price
            pts = round(exit_p - entry_price, 2)
            log(f"🛑 [{leg_key}] MANUAL SQUARE OFF: {inst['symbol']} @ {exit_p} ({pts:+.2f} pts)", alert=True)
            record_csv(trade_no, inst['symbol'], 'BUY', entry_time, entry_price, dt.datetime.now().strftime("%H:%M:%S"), exit_p, 'MANUAL EXIT', pts)
            clear_active_levels()
            return pts

        time.sleep(10)
        update_dashboard_candles(legs, today)
        refresh_market_telemetry()
        refresh_portfolio()

        cur_ltp = BOT_STATE["ce_ltp"] if leg_key == 'CE' else BOT_STATE["pe_ltp"]
        now = dt.datetime.now().replace(second=0, microsecond=0)
        c = candles(inst, now - dt.timedelta(minutes=1), now)
        
        hi = max(c[-1][2], cur_ltp) if c else cur_ltp
        lo = min(c[-1][3], cur_ltp) if c and cur_ltp > 0 else (c[-1][3] if c else cur_ltp)
        cl = cur_ltp if cur_ltp > 0 else (c[-1][4] if c else entry_price)
        BOT_STATE["active_ltp"] = cl

        # Always notify on SL HIT
        if lo > 0 and lo <= sl:
            place(inst, 'SELL', 'MARKET')
            c_now = candles(inst, dt.datetime.combine(today, dt.time(9, 15)), dt.datetime.now())
            log(f"🔴 [{leg_key}] SL HIT [{zone_name}]: {inst['symbol']} @ {sl} (-{SL_PTS} pts)", alert=True)
            send_chart_snapshot(inst['symbol'], c_now, h_val, entry_price, sl, tgt, caption=f"🔴 [{leg_key}] SL HIT [{zone_name}]: {inst['symbol']} (-{SL_PTS} pts)")
            record_csv(trade_no, inst['symbol'], 'BUY', entry_time, entry_price, dt.datetime.now().strftime("%H:%M:%S"), sl, 'SL HIT', -SL_PTS)
            clear_active_levels()
            return -SL_PTS

        # Always notify on TARGET HIT
        if hi >= tgt:
            place(inst, 'SELL', 'LIMIT', price=tgt)
            c_now = candles(inst, dt.datetime.combine(today, dt.time(9, 15)), dt.datetime.now())
            log(f"✅ [{leg_key}] TARGET HIT [{zone_name}]: {inst['symbol']} @ {tgt} (+{TGT_PTS} pts)", alert=True)
            send_chart_snapshot(inst['symbol'], c_now, h_val, entry_price, sl, tgt, caption=f"✅ [{leg_key}] TARGET HIT [{zone_name}]: {inst['symbol']} (+{TGT_PTS} pts)")
            record_csv(trade_no, inst['symbol'], 'BUY', entry_time, entry_price, dt.datetime.now().strftime("%H:%M:%S"), tgt, 'TARGET HIT', TGT_PTS)
            clear_active_levels()
            return TGT_PTS

    # Auto square-off at 3:15 PM (END_TIME)
    exit_p = BOT_STATE["active_ltp"] or entry_price
    pts = round(exit_p - entry_price, 2)
    place(inst, 'SELL', 'MARKET')
    log(f"⏰ [{leg_key}] 3:15 PM TIME EXIT: {inst['symbol']} @ {exit_p} ({pts:+.2f} pts)", alert=True)
    record_csv(trade_no, inst['symbol'], 'BUY', entry_time, entry_price, dt.datetime.now().strftime("%H:%M:%S"), exit_p, 'TIME EXIT (3:15 PM)', pts)
    clear_active_levels()
    return pts

def keep_alive_off_hours(status_label, notice_text):
    BOT_STATE["status"] = status_label
    BOT_STATE["market_closed"] = True
    BOT_STATE["market_notice"] = notice_text
    log(f"ℹ️ {notice_text}", alert=True)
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
            f"ഇന്ന് മാർക്കറ്റ് ക്ലോസ്ഡ് ആണ് ({day_name} - Weekend). ട്രേഡിംഗ് സ്ക്രിപ്റ്റ് റൺ ചെയ്യുന്നതല്ല; അവസാന സെഷൻ H/M/L ചാർട്ടുകളും പോർട്ട്‌ഫോളിയോയും കാണാവുന്നതാണ്."
        )

    if now_time >= END_TIME:
        keep_alive_off_hours(
            "Market Hours Completed (3:15 PM Closed)",
            "ഇന്നത്തെ മാർക്കറ്റ് സമയം (3:15 PM) കഴിഞ്ഞിരിക്കുന്നു. ട്രേഡിംഗ് സ്ക്രിപ്റ്റ് റൺ ചെയ്യുന്നതല്ല; പോർട്ട്‌ഫോളിയോ കാണാൻ മുകളിലുള്ള 'Portfolio' ബട്ടൺ ക്ലിക്ക് ചെയ്യുക."
        )

    master = get_scrip_master()
    
    # Wait strictly until 9:30:05 AM before taking any trade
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
    ce_strike, pe_strike = atm - ITM_OFFSET, atm + ITM_OFFSET

    expiry, _ = pick_expiry(master, today)
    legs = {'CE': get_opt(master, expiry, ce_strike, 'CE'), 'PE': get_opt(master, expiry, pe_strike, 'PE')}
    
    BOT_STATE["nifty_close_928"] = close
    BOT_STATE["atm"] = atm
    BOT_STATE["expiry"] = expiry.strftime('%Y-%m-%d')
    BOT_STATE["ce_strike"] = ce_strike
    BOT_STATE["pe_strike"] = pe_strike
    BOT_STATE["ce_symbol"] = legs['CE']['symbol']
    BOT_STATE["pe_symbol"] = legs['PE']['symbol']

    levels = {}
    for k, leg in legs.items():
        c = candles(leg, dt.datetime.combine(today, START_RANGE), dt.datetime.combine(today, END_RANGE) + dt.timedelta(minutes=1))
        h_val = round(max(x[2] for x in c), 1)
        m_val = round(h_val - 12.0, 1)
        l_val = round(h_val - 24.0, 1)
        levels[k] = {"H": h_val, "M": m_val, "L": l_val}
        if k == 'CE':
            BOT_STATE["ce_high"], BOT_STATE["ce_med"], BOT_STATE["ce_low"] = h_val, m_val, l_val
        else:
            BOT_STATE["pe_high"], BOT_STATE["pe_med"], BOT_STATE["pe_low"] = h_val, m_val, l_val
        send_chart_snapshot(leg['symbol'], c, h_val, caption=f"📸 {leg['symbol']} 9:16-9:29 Levels\n🔵 H: {h_val} | 🟡 M: {m_val} | 🔵 L: {l_val}")

    update_dashboard_candles(legs, today)
    refresh_market_telemetry()
    BOT_STATE["status"] = "Live Trading Active (09:30–15:15)"

    pnl, trades = 0.0, 0
    last_checked_min = dt.datetime.combine(today, TRADE_START_TIME)
    
    # Active monitoring loop until 3:15 PM (END_TIME)
    while dt.datetime.now().time() < END_TIME:
        if pnl <= DAY_MAX_LOSS or pnl >= DAY_MAX_PROFIT or (trades >= 5 and pnl >= SIDEWAYS_PROFIT):
            BOT_STATE["status"] = "Stopped (Daily Limit)"
            break

        if BOT_STATE["paused"]:
            BOT_STATE["status"] = "Paused by User"
            refresh_market_telemetry()
            time.sleep(5)
            continue
        else:
            BOT_STATE["status"] = f"Live Watching [{BOT_STATE['side_mode']}] (Till 3:15 PM)"

        now = dt.datetime.now().replace(second=0, microsecond=0)
        if now == last_checked_min or dt.datetime.now().second < 4:
            time.sleep(1)
            continue
        last_checked_min = now

        update_dashboard_candles(legs, today)
        refresh_market_telemetry()
        refresh_portfolio()

        # Filter which legs to watch based on Dashboard Button (AUTO = both CE & PE, CE = only CE, PE = only PE)
        active_watch_keys = ['CE', 'PE'] if BOT_STATE["side_mode"] == "AUTO" else [BOT_STATE["side_mode"]]

        for k in active_watch_keys:
            leg = legs[k]
            c = candles(leg, now - dt.timedelta(minutes=1), now)
            if not c:
                continue
            _, _, hi, _, cl = c[-1]
            live_ltp = BOT_STATE["ce_ltp"] if k == 'CE' else BOT_STATE["pe_ltp"]
            cur_price = max(hi, live_ltp) if live_ltp > 0 else hi

            h_val, m_val, l_val = levels[k]["H"], levels[k]["M"], levels[k]["L"]
            zone_name, trigger_lvl = determine_zone_entry(cl, h_val, m_val, l_val)

            if k == 'CE':
                BOT_STATE["ce_next_trigger"] = trigger_lvl
            else:
                BOT_STATE["pe_next_trigger"] = trigger_lvl

            # After 1st trade, only re-enter if price is above High (H)
            if trades > 0 and cl <= h_val:
                continue

            # Trigger BUY only when price actually crosses/meets the breakout trigger level
            if cur_price >= trigger_lvl:
                trades += 1
                BOT_STATE["trades_count"] = trades
                entry_exec = round(max(trigger_lvl, live_ltp if live_ltp > 0 else trigger_lvl), 1)
                res = execute_triggered_trade(k, zone_name, leg, entry_exec, h_val, trades, legs, today)
                pnl = round(pnl + res, 2)
                BOT_STATE["pnl"] = pnl
                break

    csv_file = os.path.join(BASE_DIR, f"trades_{today}.csv")
    if os.path.exists(csv_file):
        send_tg_doc(csv_file, caption=f"📊 Trading Report ({today}) | Net PnL: {pnl:+.2f} pts")

    keep_alive_off_hours(
        "Market Closed (3:15 PM)",
        "ഇന്നത്തെ മാർക്കറ്റ് സമയം പൂർത്തിയായിരിക്കുന്നു (3:15 PM). ട്രേഡിംഗ് അവസാനിച്ചു; പോർട്ട്‌ഫോളിയോ കാണാൻ മുകളിലുള്ള 'Portfolio' ബട്ടൺ ക്ലിക്ക് ചെയ്യുക."
    )

if __name__ == "__main__":
    main()
