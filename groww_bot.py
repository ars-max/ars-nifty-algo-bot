import os, json, time, requests, pyotp, threading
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
SL_PTS = 15
TGT_PTS = 15.5
DAY_MAX_LOSS = -45
DAY_MAX_PROFIT = 45
SIDEWAYS_PROFIT = 15

START_RANGE = dt.time(9, 16)
END_RANGE = dt.time(9, 29)
STRIKE_TIME = dt.time(9, 28)
END_TIME = dt.time(15, 0)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# --- Load Credentials from Environment Variables (GitHub Secrets / .env) ---
def load_config():
    config_file = os.path.join(BASE_DIR, 'config.json')
    file_cfg = json.load(open(config_file)) if os.path.exists(config_file) else {}
    return {
        "groww_api_key": os.environ.get("GROWW_API_KEY") or file_cfg.get("groww_api_key"),
        "groww_totp_secret": os.environ.get("GROWW_TOTP_SECRET") or file_cfg.get("groww_totp_secret"),
        "tg_token": os.environ.get("TG_TOKEN") or file_cfg.get("tg_token"),
        "tg_chat_id": os.environ.get("TG_CHAT_ID") or file_cfg.get("tg_chat_id"),
        "web_user": os.environ.get("WEB_USER") or file_cfg.get("web_user", "admin"),
        "web_pass": os.environ.get("WEB_PASS") or file_cfg.get("web_pass", "admin123")
    }

cfg = load_config()
groww = None

BOT_STATE = {
    "status": "Starting...",
    "nifty_close": 0,
    "atm": 0,
    "ce_symbol": "-",
    "pe_symbol": "-",
    "ce_high": 0,
    "pe_high": 0,
    "pnl": 0.0,
    "trades_count": 0,
    "active_trade": "None",
    "active_leg": None,
    "entry_price": None,
    "sl_price": None,
    "tgt_price": None,
    "trade_history": [],
    "ce_candles": [],
    "pe_candles": []
}

# --- Password-Protected Flask Web Dashboard ---
app = Flask(__name__)

@app.before_request
def require_login():
    auth = request.authorization
    valid_user = cfg.get("web_user", "admin")
    valid_pass = cfg.get("web_pass", "admin123")
    if not auth or auth.username != valid_user or auth.password != valid_pass:
        return Response(
            'Access Denied! Please enter valid Username and Password.',
            401,
            {'WWW-Authenticate': 'Basic realm="Nifty Algo Dashboard Login"'}
        )

HTML_TEMPLATE = """
<!DOCTYPE html>
<html>
<head>
    <title>Nifty Algo Live Monitor</title>
    <meta charset="utf-8">
    <script src="https://cdn.jsdelivr.net/npm/apexcharts"></script>
    <style>
        body { font-family: Arial, sans-serif; background: #0f172a; color: #f8fafc; margin: 0; padding: 20px; }
        .header { display: flex; justify-content: space-between; align-items: center; border-bottom: 1px solid #334155; padding-bottom: 15px; }
        .cards { display: grid; grid-template-columns: repeat(4, 1fr); gap: 15px; margin-top: 20px; }
        .card { background: #1e293b; padding: 15px; border-radius: 8px; border: 1px solid #334155; }
        .card h3 { margin: 0 0 10px 0; font-size: 14px; color: #94a3b8; }
        .card .val { font-size: 20px; font-weight: bold; }
        .green { color: #22c55e; }
        .red { color: #ef4444; }
        .blue { color: #3b82f6; }
        .charts { display: grid; grid-template-columns: 1fr 1fr; gap: 20px; margin-top: 20px; }
        .chart-box { background: #1e293b; padding: 15px; border-radius: 8px; border: 1px solid #334155; }
        table { width: 100%; border-collapse: collapse; margin-top: 20px; background: #1e293b; }
        th, td { padding: 10px; text-align: left; border-bottom: 1px solid #334155; }
        th { background: #334155; }
        @media (max-width: 900px) { .cards, .charts { grid-template-columns: 1fr; } }
    </style>
</head>
<body>
    <div class="header">
        <h2>📈 Nifty 50 Algo Monitor (<span id="status">Loading...</span>)</h2>
        <div>Live Auto-Refresh (5s)</div>
    </div>

    <div class="cards">
        <div class="card">
            <h3>Day Net PnL</h3>
            <div class="val" id="pnl">0.00 pts (₹0)</div>
        </div>
        <div class="card">
            <h3>Strikes (ATM: <span id="atm">-</span>)</h3>
            <div class="val" style="font-size:15px;" id="strikes">CE: - | PE: -</div>
        </div>
        <div class="card">
            <h3>Active Levels (Entry / TGT / SL)</h3>
            <div class="val" style="font-size:15px;" id="levels">No Active Trade</div>
        </div>
        <div class="card">
            <h3>Position Status</h3>
            <div class="val" style="font-size:15px;" id="active">None (Trades: 0)</div>
        </div>
    </div>

    <div class="charts">
        <div class="chart-box">
            <h3 id="ce-title">CE Live Chart</h3>
            <div id="ce-chart"></div>
        </div>
        <div class="chart-box">
            <h3 id="pe-title">PE Live Chart</h3>
            <div id="pe-chart"></div>
        </div>
    </div>

    <h3>Completed Trades Today</h3>
    <table>
        <thead>
            <tr><th>#</th><th>Symbol</th><th>Entry</th><th>Exit</th><th>Reason</th><th>Points</th></tr>
        </thead>
        <tbody id="trade-table"></tbody>
    </table>

    <script>
        let ceChart = new ApexCharts(document.querySelector("#ce-chart"), {
            series: [{ data: [] }], chart: { type: 'candlestick', height: 350, foreColor: '#cbd5e1', animations: { enabled: false } },
            xaxis: { type: 'datetime' }, yaxis: { tooltip: { enabled: true } }
        });
        let peChart = new ApexCharts(document.querySelector("#pe-chart"), {
            series: [{ data: [] }], chart: { type: 'candlestick', height: 350, foreColor: '#cbd5e1', animations: { enabled: false } },
            xaxis: { type: 'datetime' }, yaxis: { tooltip: { enabled: true } }
        });
        ceChart.render(); peChart.render();

        function buildAnnotations(morningHigh, isActiveLeg, entry, sl, tgt) {
            let lines = [];
            if (morningHigh > 0) {
                lines.push({
                    y: morningHigh, borderColor: '#f59e0b', strokeDashArray: 4,
                    label: { text: 'Morning High: ' + morningHigh, style: { background: '#f59e0b', color: '#000' } }
                });
            }
            if (isActiveLeg && entry) {
                lines.push({
                    y: entry, borderColor: '#3b82f6', strokeDashArray: 0,
                    label: { text: 'ENTRY: ' + entry, style: { background: '#3b82f6', color: '#fff' } }
                });
                lines.push({
                    y: tgt, borderColor: '#22c55e', strokeDashArray: 0,
                    label: { text: 'TARGET: ' + tgt, style: { background: '#22c55e', color: '#fff' } }
                });
                lines.push({
                    y: sl, borderColor: '#ef4444', strokeDashArray: 0,
                    label: { text: 'STOP LOSS: ' + sl, style: { background: '#ef4444', color: '#fff' } }
                });
            }
            return { yaxis: lines };
        }

        async function updateDashboard() {
            const res = await fetch('/api/state');
            const data = await res.json();
            
            document.getElementById('status').innerText = data.status;
            document.getElementById('atm').innerText = data.atm;
            document.getElementById('strikes').innerText = `CE: ${data.ce_symbol} | PE: ${data.pe_symbol}`;
            document.getElementById('active').innerText = `${data.active_trade} (Total: ${data.trades_count})`;
            
            if (data.entry_price) {
                document.getElementById('levels').innerHTML = `<span class="blue">E: ${data.entry_price}</span> | <span class="green">T: ${data.tgt_price}</span> | <span class="red">SL: ${data.sl_price}</span>`;
            } else {
                document.getElementById('levels').innerText = "Waiting for Signal...";
            }

            const pnlEl = document.getElementById('pnl');
            const rupees = (data.pnl * data.lot_size || data.pnl * 65).toFixed(0);
            pnlEl.innerText = `${data.pnl.toFixed(2)} pts (₹${rupees})`;
            pnlEl.className = 'val ' + (data.pnl >= 0 ? 'green' : 'red');

            document.getElementById('ce-title').innerText = `${data.ce_symbol} (High: ${data.ce_high})`;
            document.getElementById('pe-title').innerText = `${data.pe_symbol} (High: ${data.pe_high})`;

            if(data.ce_candles.length > 0) {
                ceChart.updateSeries([{ data: data.ce_candles }]);
                ceChart.updateOptions({
                    annotations: buildAnnotations(data.ce_high, data.active_leg === 'CE', data.entry_price, data.sl_price, data.tgt_price)
                });
            }
            if(data.pe_candles.length > 0) {
                peChart.updateSeries([{ data: data.pe_candles }]);
                peChart.updateOptions({
                    annotations: buildAnnotations(data.pe_high, data.active_leg === 'PE', data.entry_price, data.sl_price, data.tgt_price)
                });
            }

            const tbody = document.getElementById('trade-
