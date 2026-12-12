import os, json, time, requests, pyotp, threading, urllib.parse
import datetime as dt
import pandas as pd
import mplfinance as mpf
from flask import Flask, render_template_string, jsonify, request, Response
from growwapi import GrowwAPI

# --- Strategy & Risk Settings ---
PAPER_MODE = True       # ലൈവ് ട്രേഡിംഗിന് മാത്രം False ആക്കുക
LOTS = 1
LOT_SIZE = 65           # നിലവിലെ Nifty Lot Size നൽകുക (ഉദാ: 75)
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

def extract_base32_secret(raw_secret):
    """Extracts clean Base32 secret even if full otpauth:// QR URI or spaces are pasted."""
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
    "market_closed": False,
    "market_notice": "",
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
    "pe_candles": [],
    "portfolio": {
        "available_cash": "N/A",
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
            {'WWW-Authenticate': 'Basic realm="Nifty Algo Dashboard Login"'}
        )

HTML_TEMPLATE = """
<!DOCTYPE html>
<html>
<head>
    <title>Nifty Algo & Portfolio Monitor</title>
    <meta charset="utf-8">
    <script src="https://cdn.jsdelivr.net/npm/apexcharts"></script>
    <style>
        body { font-family: Arial, sans-serif; background: #0f172a; color: #f8fafc; margin: 0; padding: 20px; }
        .header { display: flex; justify-content: space-between; align-items: center; border-bottom: 1px solid #334155; padding-bottom: 15px; }
        .banner { background: #7f1d1d; border: 1px solid #ef4444; color: #fecaca; padding: 14px 18px; border-radius: 8px; margin-top: 15px; font-weight: bold; display: none; }
        .cards { display: grid; grid-template-columns: repeat(4, 1fr); gap: 15px; margin-top: 20px; }
        .card { background: #1e293b; padding: 15px; border-radius: 8px; border: 1px solid #334155; }
        .card h3 { margin: 0 0 10px 0; font-size: 14px; color: #94a3b8; }
        .card .val { font-size: 19px; font-weight: bold; }
        .green { color: #22c55e; }
        .red { color: #ef4444; }
        .blue { color: #3b82f6; }
        .amber { color: #f59e0b; }
        .charts { display: grid; grid-template-columns: 1fr 1fr; gap: 20px; margin-top: 20px; }
        .chart-box, .section-box { background: #1e293b; padding: 15px; border-radius: 8px; border: 1px solid #334155; margin-top: 20px; }
        table { width: 100%; border-collapse: collapse; margin-top: 10px; background: #1e293b; }
        th, td { padding: 10px; text-align: left; border-bottom: 1px solid #334155; font-size: 14px; }
        th { background: #334155; color: #e2e8f0; }
        .empty-row { text-align: center; color: #94a3b8; padding: 16px; }
        @media (max-width: 900px) { .cards, .charts { grid-template-columns: 1fr; } }
    </style>
</head>
<body>
    <div class="header">
        <h2>📈 Nifty 50 Algo Monitor (<span id="status">Loading...</span>)</h2>
        <div>Live Auto-Refresh (5s)</div>
    </div>

    <div id="market-banner" class="banner"></div>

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
            <h3>Groww Available Margin</h3>
            <div class="val blue" id="cash">Loading...</div>
        </div>
    </div>

    <div class="charts">
        <div class="chart-box" style="margin-top:0;">
            <h3 id="ce-title">CE Live Chart</h3>
            <div id="ce-chart"></div>
        </div>
        <div class="chart-box" style="margin-top:0;">
            <h3 id="pe-title">PE Live Chart</h3>
            <div id="pe-chart"></div>
        </div>
    </div>

    <div class="section-box">
        <div style="display:flex; justify-content:space-between; align-items:center;">
            <h3 style="margin:0;">💼 Groww Portfolio & Holdings</h3>
            <span style="font-size:12px; color:#94a3b8;">Updated: <span id="port-updated">-</span></span>
        </div>
        <table>
            <thead>
                <tr><th>Symbol</th><th>Qty</th><th>Avg Price</th><th>LTP / Current</th><th>Invested</th><th>Current Val</th><th>PnL</th></tr>
            </thead>
            <tbody id="holdings-table">
                <tr><td colspan="7" class="empty-row">Loading portfolio data...</td></tr>
            </tbody>
        </table>
    </div>

    <div class="section-box">
        <h3 style="margin:0;">📊 Groww Open / Day Positions</h3>
        <table>
            <thead>
                <tr><th>Symbol</th><th>Product</th><th>Net Qty</th><th>Buy Avg</th><th>Sell Avg</th><th>Realized / Net PnL</th></tr>
            </thead>
            <tbody id="positions-table">
                <tr><td colspan="6" class="empty-row">No open positions</td></tr>
            </tbody>
        </table>
    </div>

    <div class="section-box">
        <h3 style="margin:0;">🤖 Completed Algo Trades Today</h3>
        <table>
            <thead>
                <tr><th>#</th><th>Symbol</th><th>Entry</th><th>Exit</th><th>Reason</th><th>Points</th></tr>
            </thead>
            <tbody id="trade-table">
                <tr><td colspan="6" class="empty-row">No completed algo trades yet</td></tr>
            </tbody>
        </table>
    </div>

    <script>
        let ceChart = new ApexCharts(document.querySelector("#ce-chart"), {
            series: [{ data: [] }], chart: { type: 'candlestick', height: 320, foreColor: '#cbd5e1', animations: { enabled: false } },
            xaxis: { type: 'datetime' }, yaxis: { tooltip: { enabled: true } }
        });
        let peChart = new ApexCharts(document.querySelector("#pe-chart"), {
            series: [{ data: [] }], chart: { type: 'candlestick', height: 320, foreColor: '#cbd5e1', animations: { enabled: false } },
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
                lines.push({ y: entry, borderColor: '#3b82f6', label: { text: 'ENTRY: ' + entry, style: { background: '#3b82f6', color: '#fff' } } });
                lines.push({ y: tgt, borderColor: '#22c55e', label: { text: 'TARGET: ' + tgt, style: { background: '#22c55e', color: '#fff' } } });
                lines.push({ y: sl, borderColor: '#ef4444', label: { text: 'STOP LOSS: ' + sl, style: { background: '#ef4444', color: '#fff' } } });
            }
            return { yaxis: lines };
        }

        async function updateDashboard() {
            const res = await fetch('/api/state');
            const data = await res.json();
            
            document.getElementById('status').innerText = data.status;
            document.getElementById('atm').innerText = data.atm;
            document.getElementById('strikes').innerText = `CE: ${data.ce_symbol} | PE: ${data.pe_symbol}`;
            
            const banner = document.getElementById('market-banner');
            if (data.market_closed && data.market_notice) {
                banner.style.display = 'block';
                banner.innerText = data.market_notice;
            } else {
                banner.style.display = 'none';
            }

            if (data.entry_price) {
                document.getElementById('levels').innerHTML = `<span class="blue">E: ${data.entry_price}</span> | <span class="green">T: ${data.tgt_price}</span> | <span class="red">SL: ${data.sl_price}</span>`;
            } else {
                document.getElementById('levels').innerText = data.market_closed ? "Market Closed (Idle)" : "Waiting for Signal...";
            }

            const pnlEl = document.getElementById('pnl');
            const rupees = (data.pnl * (data.lot_size || 65)).toFixed(0);
            pnlEl.innerText = `${data.pnl.toFixed(2)} pts (₹${rupees})`;
            pnlEl.className = 'val ' + (data.pnl >= 0 ? 'green' : 'red');

            document.getElementById('ce-title').innerText = `${data.ce_symbol} (High: ${data.ce_high})`;
            document.getElementById('pe-title').innerText = `${data.pe_symbol} (High: ${data.pe_high})`;

            if(data.ce_candles.length > 0) {
                ceChart.updateSeries([{ data: data.ce_candles }]);
                ceChart.updateOptions({ annotations: buildAnnotations(data.ce_high, data.active_leg === 'CE', data.entry_price, data.sl_price, data.tgt_price) });
            }
            if(data.pe_candles.length > 0) {
                peChart.updateSeries([{ data: data.pe_candles }]);
                peChart.updateOptions({ annotations: buildAnnotations(data.pe_high, data.active_leg === 'PE', data.entry_price, data.sl_price, data.tgt_price) });
            }

            // Portfolio Update
            const port = data.portfolio || {};
            document.getElementById('cash').innerText = port.available_cash || "N/A";
            document.getElementById('port-updated').innerText = port.last_updated || "-";

            const hBody = document.getElementById('holdings-table');
            if (port.holdings && port.holdings.length > 0) {
                hBody.innerHTML = port.holdings.map(h => 
                    `<tr><td><b>${h.symbol}</b></td><td>${h.qty}</td><td>₹${h.avg}</td><td>₹${h.ltp}</td><td>₹${h.invested}</td><td>₹${h.current}</td><td class="${h.pnl>=0?'green':'red'}">₹${h.pnl}</td></tr>`
                ).join('');
            } else {
                hBody.innerHTML = `<tr><td colspan="7" class="empty-row">No holdings found in Groww account</td></tr>`;
            }

            const pBody = document.getElementById('positions-table');
            if (port.positions && port.positions.length > 0) {
                pBody.innerHTML = port.positions.map(p => 
                    `<tr><td><b>${p.symbol}</b></td><td>${p.product}</td><td>${p.qty}</td><td>₹${p.buy_avg}</td><td>₹${p.sell_avg}</td><td class="${p.pnl>=0?'green':'red'}">₹${p.pnl}</td></tr>`
                ).join('');
            } else {
                pBody.innerHTML = `<tr><td colspan="6" class="empty-row">No open positions</td></tr>`;
            }

            const tbody = document.getElementById('trade-table');
            if (data.trade_history && data.trade_history.length > 0) {
                tbody.innerHTML = data.trade_history.map(t => 
                    `<tr><td>${t.no}</td><td>${t.symbol}</td><td>${t.entry}</td><td>${t.exit}</td><td>${t.reason}</td><td class="${t.pts>=0?'green':'red'}">${t.pts}</td></tr>`
                ).join('');
            }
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
    return jsonify(BOT_STATE)

def start_web_server():
    app.run(host='0.0.0.0', port=5000, debug=False, use_reloader=False)

# --- Telegram & Logging Helpers ---
def send_tg(msg):
    try:
        t, cid = cfg.get("tg_token"), cfg.get("tg_chat_id")
        if t and cid:
            requests.post(f"https://api.telegram.org/bot{t}/sendMessage", data={"chat_id": cid, "text": msg}, timeout=5)
    except Exception:
        pass

def send_tg_photo(filepath, caption=""):
    try:
        t, cid = cfg.get("tg_token"), cfg.get("tg_chat_id")
        if t and cid:
            with open(filepath, "rb") as f:
                requests.post(f"https://api.telegram.org/bot{t}/sendPhoto", data={"chat_id": cid, "caption": caption}, files={"photo": f}, timeout=15)
    except Exception as e:
        print("Photo send error:", e)

def send_tg_doc(filepath, caption=""):
    try:
        t, cid = cfg.get("tg_token"), cfg.get("tg_chat_id")
        if t and cid:
            with open(filepath, "rb") as f:
                requests.post(f"https://api.telegram.org/bot{t}/sendDocument", data={"chat_id": cid, "caption": caption}, files={"document": f}, timeout=10)
    except Exception:
        pass

def log(msg, alert=False):
    line = f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
    print(line, flush=True)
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

def send_chart_snapshot(symbol, candle_data, morning_high, entry=None, sl=None, tgt=None, caption=""):
    try:
        if not candle_data:
            return
        df = pd.DataFrame(candle_data, columns=['Date', 'Open', 'High', 'Low', 'Close'])
        df.set_index('Date', inplace=True)
        
        lines = [morning_high]
        colors = ['orange']
        if entry and sl and tgt:
            lines.extend([entry, tgt, sl])
            colors.extend(['blue', 'green', 'red'])
            
        img_path = os.path.join(BASE_DIR, f"{symbol}_snap.png")
        hlines = dict(hlines=lines, colors=colors, linestyle='-.', linewidths=1.5)
        mpf.plot(df, type='candle', style='charles', title=f"{symbol} Chart Snapshot", hlines=hlines, savefig=img_path)
        send_tg_photo(img_path, caption=caption)
    except Exception as e:
        log(f"Chart snapshot error: {e}")

# --- Portfolio & Margin Fetcher (Works Even Off-Hours) ---
def refresh_portfolio():
    if not groww:
        return
    try:
        # 1. Available Margin / Cash
        try:
            margin_res = groww.get_available_margin_details()
            if isinstance(margin_res, dict):
                cash = margin_res.get("clear_cash") or margin_res.get("net_available_margin") or margin_res.get("available_cash")
                if cash is not None:
                    BOT_STATE["portfolio"]["available_cash"] = f"₹{float(cash):,.2f}"
        except Exception:
            pass

        # 2. Holdings List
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
        except Exception as e:
            log(f"Holdings fetch note: {e}")

        # 3. Positions List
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
        except Exception as e:
            log(f"Positions fetch note: {e}")

        BOT_STATE["portfolio"]["holdings"] = holdings_out
        BOT_STATE["portfolio"]["positions"] = positions_out
        BOT_STATE["portfolio"]["last_updated"] = dt.datetime.now().strftime("%H:%M:%S")
    except Exception as e:
        log(f"Portfolio refresh error: {e}")

# --- Groww TOTP Token + TOTP Secret Authentication ---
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
        log(f"✅ Groww Connection Successful! [{mode} MODE]\n🌐 Web Monitor active on Port 5000.", alert=True)
    except Exception as e:
        detail = getattr(getattr(e, 'response', None), 'text', str(e))
        raise RuntimeError(f"{e} | Details: {detail}")

def get_scrip_master():
    df = groww.get_all_instruments()
    return df.to_dict('records')

def pick_expiry(master, today):
    expiries = set()
    for item in master:
        if item.get('exchange') == 'NSE' and item.get('segment') == 'FNO' and item.get('underlying_symbol') == 'NIFTY':
            try:
                exp = dt.datetime.strptime(str(item['expiry_date'])[:10], '%Y-%m-%d').date()
                if exp >= today:
                    expiries.add(exp)
            except Exception:
                pass
    sorted_exp = sorted(list(expiries))
    is_expiry_day = (sorted_exp[0] == today)
    return (sorted_exp[1] if is_expiry_day else sorted_exp[0]), is_expiry_day

def get_opt(master, expiry, strike, opt_type):
    exp_str = expiry.strftime('%Y-%m-%d')
    for item in master:
        if (item.get('segment') == 'FNO' and item.get('underlying_symbol') == 'NIFTY' and
            str(item.get('expiry_date', '')).startswith(exp_str) and item.get('instrument_type') == opt_type):
            if abs(float(item.get('strike_price', 0)) - strike) < 1:
                return {'symbol': item['trading_symbol'], 'exch': 'NSE', 'segment': 'FNO'}
    return None

def candles(inst, start_dt, end_dt):
    try:
        res = groww.get_historical_candles(
            trading_symbol=inst['symbol'], exchange=inst['exch'], segment=inst.get('segment', 'FNO'),
            start_time=start_dt.strftime("%Y-%m-%d %H:%M:%S"), end_time=end_dt.strftime("%Y-%m-%d %H:%M:%S"),
            interval_in_minutes=1
        )
        out = []
        if res and 'candles' in res:
            for r in res['candles']:
                t = dt.datetime.fromtimestamp(r[0]) if isinstance(r[0], (int, float)) else dt.datetime.fromisoformat(str(r[0])[:19])
                out.append((t, float(r[1]), float(r[2]), float(r[3]), float(r[4])))
        return out
    except Exception:
        return []

def update_dashboard_candles(legs, today):
    start_day = dt.datetime.combine(today, dt.time(9, 15))
    now = dt.datetime.now()
    for k, leg in legs.items():
        c_list = candles(leg, start_day, now)
        formatted = [{"x": int(x[0].timestamp() * 1000), "y": [x[1], x[2], x[3], x[4]]} for x in c_list]
        if k == 'CE':
            BOT_STATE["ce_candles"] = formatted
        else:
            BOT_STATE["pe_candles"] = formatted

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
    BOT_STATE["active_leg"] = None
    BOT_STATE["entry_price"] = None
    BOT_STATE["sl_price"] = None
    BOT_STATE["tgt_price"] = None

def run_trade(leg_key, inst, entry, morning_high, trade_no, legs, today):
    sl, tgt = round(entry - SL_PTS, 1), round(entry + TGT_PTS, 1)
    
    BOT_STATE["active_leg"] = leg_key
    BOT_STATE["entry_price"] = entry
    BOT_STATE["sl_price"] = sl
    BOT_STATE["tgt_price"] = tgt
    BOT_STATE["active_trade"] = f"Order Placed: {inst['symbol']} @ {entry}"
    
    c_today = candles(inst, dt.datetime.combine(today, dt.time(9, 15)), dt.datetime.now())
    send_chart_snapshot(inst['symbol'], c_today, morning_high, entry, sl, tgt, caption=f"🟡 Order Placed: {inst['symbol']}\n🔵 Entry: {entry} | 🟢 TGT: {tgt} | 🔴 SL: {sl}")

    place(inst, 'BUY', 'SL', price=entry + 0.5, trigger=entry)
    filled = False
    entry_time = ""
    
    while dt.datetime.now().time() < END_TIME:
        time.sleep(60)
        update_dashboard_candles(legs, today)
        refresh_portfolio()
        now = dt.datetime.now().replace(second=0, microsecond=0)
        c = candles(inst, now - dt.timedelta(minutes=1), now)
        if not c:
            continue
        _, _, hi, lo, _ = c[-1]
        
        if not filled:
            if hi < entry:
                continue
            filled = True
            entry_time = dt.datetime.now().strftime("%H:%M:%S")
            BOT_STATE["active_trade"] = f"ACTIVE BUY: {inst['symbol']} @ {entry}"
            send_tg(f"🟢 Entry Filled: {inst['symbol']} @ {entry} | Target: {tgt} | SL: {sl}")
            
        if lo <= sl:
            place(inst, 'SELL', 'MARKET')
            c_now = candles(inst, dt.datetime.combine(today, dt.time(9, 15)), dt.datetime.now())
            send_chart_snapshot(inst['symbol'], c_now, morning_high, entry, sl, tgt, caption=f"🔴 SL HIT: {inst['symbol']} (-{SL_PTS} pts)")
            record_csv(trade_no, inst['symbol'], 'BUY', entry_time, entry, dt.datetime.now().strftime("%H:%M:%S"), sl, 'SL HIT', -SL_PTS)
            clear_active_levels()
            return -SL_PTS
            
        if hi >= tgt:
            place(inst, 'SELL', 'LIMIT', price=tgt)
            c_now = candles(inst, dt.datetime.combine(today, dt.time(9, 15)), dt.datetime.now())
            send_chart_snapshot(inst['symbol'], c_now, morning_high, entry, sl, tgt, caption=f"✅ TARGET HIT: {inst['symbol']} (+{TGT_PTS} pts)")
            record_csv(trade_no, inst['symbol'], 'BUY', entry_time, entry, dt.datetime.now().strftime("%H:%M:%S"), tgt, 'TARGET HIT', TGT_PTS)
            clear_active_levels()
            return TGT_PTS
            
    if filled:
        place(inst, 'SELL', 'MARKET')
        record_csv(trade_no, inst['symbol'], 'BUY', entry_time, entry, dt.datetime.now().strftime("%H:%M:%S"), entry, 'TIME EXIT', 0.0)
    clear_active_levels()
    return 0.0

def keep_alive_off_hours(status_label, notice_text):
    BOT_STATE["status"] = status_label
    BOT_STATE["market_closed"] = True
    BOT_STATE["market_notice"] = notice_text
    log(f"ℹ️ {notice_text}", alert=True)
    while True:
        refresh_portfolio()
        time.sleep(60)

def main():
    threading.Thread(target=start_web_server, daemon=True).start()
    try:
        login()
        refresh_portfolio()
        BOT_STATE["status"] = "Waiting for 9:30 AM"
    except Exception as e:
        BOT_STATE["status"] = f"Login Error: {e}"
        log(f"❌ Groww Connection Failed!\nError: {e}\n(Web Dashboard is still active for monitoring)", alert=True)
        while True:
            time.sleep(60)

    today = dt.date.today()
    now_time = dt.datetime.now().time()

    # Check Weekend (Saturday=5, Sunday=6)
    if today.weekday() >= 5:
        day_name = today.strftime("%A")
        keep_alive_off_hours(
            f"Market Closed ({day_name})",
            f"ഇന്ന് മാർക്കറ്റ് ക്ലോസ്ഡ് ആണ് ({day_name} - Weekend). ട്രേഡിംഗ് സ്ക്രിപ്റ്റ് റൺ ചെയ്യുന്നതല്ല; പോർട്ട്‌ഫോളിയോ വിവരങ്ങൾ താഴെ കാണാവുന്നതാണ്."
        )

    # Check After Market Hours (> 3:00 PM)
    if now_time >= END_TIME:
        keep_alive_off_hours(
            "Market Hours Completed (Closed)",
            "ഇന്നത്തെ മാർക്കറ്റ് സമയം (3:00 PM) കഴിഞ്ഞിരിക്കുന്നു. ട്രേഡിംഗ് സ്ക്രിപ്റ്റ് റൺ ചെയ്യുന്നതല്ല; പോർട്ട്‌ഫോളിയോ വിവരങ്ങൾ താഴെ കാണാവുന്നതാണ്."
        )

    master = get_scrip_master()
    
    while dt.datetime.now().time() < dt.time(9, 30, 5):
        time.sleep(1)

    nifty = {'symbol': 'NIFTY', 'exch': 'NSE', 'segment': 'CASH'}
    t0 = dt.datetime.combine(today, STRIKE_TIME)
    idx = candles(nifty, t0, t0 + dt.timedelta(minutes=1))
    
    # Check NSE Trading Holiday (No 9:28 AM candle on a weekday)
    if not idx:
        keep_alive_off_hours(
            "Market Holiday (NSE Closed)",
            "ഇന്ന് മാർക്കറ്റ് അവധിയാണ് (NSE Trading Holiday). ട്രേഡിംഗ് സ്ക്രിപ്റ്റ് റൺ ചെയ്യുന്നതല്ല; പോർട്ട്‌ഫോളിയോ വിവരങ്ങൾ താഴെ കാണാവുന്നതാണ്."
        )

    close = idx[0][4]
    atm = round(close / 50) * 50
    ce_strike, pe_strike = atm - ITM_OFFSET, atm + ITM_OFFSET

    expiry, _ = pick_expiry(master, today)
    legs = {'CE': get_opt(master, expiry, ce_strike, 'CE'), 'PE': get_opt(master, expiry, pe_strike, 'PE')}
    
    BOT_STATE["nifty_close"] = close
    BOT_STATE["atm"] = atm
    BOT_STATE["ce_symbol"] = legs['CE']['symbol']
    BOT_STATE["pe_symbol"] = legs['PE']['symbol']

    highs = {}
    for k, leg in legs.items():
        c = candles(leg, dt.datetime.combine(today, START_RANGE), dt.datetime.combine(today, END_RANGE) + dt.timedelta(minutes=1))
        hi_val = max(x[2] for x in c)
        highs[k] = hi_val
        if k == 'CE': BOT_STATE["ce_high"] = hi_val
        else: BOT_STATE["pe_high"] = hi_val
        send_chart_snapshot(leg['symbol'], c, hi_val, caption=f"📸 {leg['symbol']} 9:16-9:29 Range | Morning High: {hi_val}")

    update_dashboard_candles(legs, today)
    BOT_STATE["status"] = "Live Trading Active"

    pnl, trades, last_min = 0.0, 0, dt.datetime.combine(today, dt.time(9, 30))
    reentry_leg, reentry_price = None, None
    
    while dt.datetime.now().time() < END_TIME:
        if pnl <= DAY_MAX_LOSS or pnl >= DAY_MAX_PROFIT or (trades >= 5 and pnl >= SIDEWAYS_PROFIT):
            BOT_STATE["status"] = "Stopped (Daily Limit)"
            break
            
        if reentry_leg is not None:
            k, leg, entry = reentry_leg, legs[reentry_leg], reentry_price
            trades += 1
            BOT_STATE["trades_count"] = trades
            res = run_trade(k, leg, entry, highs[k], trades, legs, today)
            pnl += res
            BOT_STATE["pnl"] = pnl
            if res < 0 and entry <= highs[k]:
                reentry_leg, reentry_price = k, entry
            else:
                reentry_leg, reentry_price = None, None
            continue

        now = dt.datetime.now().replace(second=0, microsecond=0)
        if now == last_min or dt.datetime.now().second < 4:
            time.sleep(1)
            continue
        last_min = now
        update_dashboard_candles(legs, today)
        refresh_portfolio()
        
        for k, leg in legs.items():
            c = candles(leg, now - dt.timedelta(minutes=1), now)
            if not c: continue
            cl, hi = c[-1][4], highs[k]
            dist = hi - cl
            entry = None
            if trades == 0:
                if cl > hi or 0 <= dist <= 12: entry = hi + 6
                elif dist >= 24: entry = hi - 6
            else:
                if cl > hi: entry = hi + 6
                    
            if entry is not None:
                trades += 1
                BOT_STATE["trades_count"] = trades
                res = run_trade(k, leg, entry, highs[k], trades, legs, today)
                pnl += res
                BOT_STATE["pnl"] = pnl
                if res < 0 and entry <= highs[k]:
                    reentry_leg, reentry_price = k, entry
                break

    csv_file = os.path.join(BASE_DIR, f"trades_{today}.csv")
    if os.path.exists(csv_file):
        send_tg_doc(csv_file, caption=f"📊 Trading Report ({today}) | Net PnL: {pnl:+.2f} pts")

    keep_alive_off_hours(
        "Market Closed (3:00 PM)",
        "ഇന്നത്തെ മാർക്കറ്റ് സമയം പൂർത്തിയായിരിക്കുന്നു (3:00 PM). ട്രേഡിംഗ് അവസാനിച്ചു; പോർട്ട്‌ഫോളിയോ വിവരങ്ങൾ താഴെ കാണാവുന്നതാണ്."
    )

if __name__ == "__main__":
    main()
