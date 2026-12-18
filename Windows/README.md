read me

A-R-S NIFTY 50 ALGO TERMINAL — Simple Project Summary

1. What It Does

Fully automated Nifty 50 intraday options trading bot built for Groww, with a live web dashboard, Telegram group alerts, local CSV logs, and optional Google Sheet reporting.

Runs safely in Paper Mode (PAPER_MODE = True) for testing and switches to Live Real-Money Mode when set to False.

2. Core Strategy (9:16–9:29 Breakout & Pullback)

Strike Selection: Checks Nifty Spot at 9:28 AM and picks ITM Call (CE) & Put (PE) strikes (150 ITM normal days, 100 ITM Wednesdays, 50 ITM expiry days).

5-Level Grid: Captures the highest price (H) between 9:16–9:29 AM and plots 5 levels: P6 (H+6), HI (H), M6 (H-6), M12 (H-12), and M24 (H-24).

Strict Candle-Body Execution (9:30 AM – 3:18 PM): Enters, targets, and exits strictly when the candle body (Open/Close) touches the level—ignoring wicks.

Risk Management: +16 pts Target, -15 pts Stop Loss, +60 / -60 pts Daily Limit, and one automatic re-entry on the same leg if SL hits.

3. Key Enhancements Built

Smart Order Handling: Adjusts unfilled entries downward on pullbacks and switches to the opposite leg (AUTO mode) if it approaches its trigger faster.

Safety Guardrails: 5-retry login, unprotected position bailout (bail_unprotected), 3-pt slippage force exit, 3:00 PM unfilled order cancel, 3:18 PM hard square-off, and atexit crash recovery.

Balance-Checked 1–100 Lot Selector: Validates requested lots against live Groww available cash and displays the max affordable lots.

Dual Reporting: Saves daily local CSV files (sent to Telegram at market close) plus optional background sync to Google Sheets (All_Trades + monthly tabs).

4. Dashboard Options & Tools

Direction Mode Buttons: AUTO (Smart Switch), CALL (CE), and PUT (PE).

Live Controls: Pause / Resume, Emergency Square Off, Sound Alerts, 1–100 Lot Input, Live IST Clock, and a slide-over Portfolio & Holdings Drawer.

Tech Stack: Python (growwapi, Flask, pandas, mplfinance, pyotp), TradingView Lightweight Charts, Telegram Bot API, Google Apps Script, and one-click Windows PowerShell/Batch runner.
variable required for action Run and original run
  GROWW_API_KEY
  GROWW_TOTP_SECRET
  TG_CHAT_ID
  TG_TOKEN
  WEB_PASS
  WEB_USER
  GSHEET_URL : appscript url


  appscript setup
  in google sheet 
  Google Apps Script അപ്‌ഡേറ്റ് (Monthly Tab + Master Log)
നിങ്ങളുടെ Google Sheet-ലെ Extensions → Apps Script-ൽ താഴെ കാണുന്ന കോഡ് നൽകിയാൽ, രണ്ട് കാര്യങ്ങൾ ഒരേസമയം നടക്കും:

All_Trades (Master Sheet): വർഷത്തിലെ എല്ലാ ദിവസത്തെയും ട്രേഡുകൾ ഒന്നിനു താഴെ ഒന്നായി ഇതിൽ സേവ് ആകും.

2026-12 (Monthly Tab): ഓരോ മാസവും (ഉദാഹരണത്തിന് 2026-12, 2027-01) ആ മാസത്തിന്റെ പേരിൽ ഒരു പുതിയ ടാബ് തനിയെ ക്രിയേറ്റ് ആവുകയും, ആ മാസത്തെ ട്രേഡുകൾ അതിൽ കൃത്യമായി അപ്‌ഡേറ്റ് ആവുകയും ചെയ്യും (കൂടാതെ മുകളിൽ Total Points, Total Rupees, Win Count എന്നിവ കാണിക്കുന്ന ഒരു Monthly Summary കൂടി തനിയെ വരും).

JavaScript
function doPost(e) {
  var ss = SpreadsheetApp.getActiveSpreadsheet();
  var data = JSON.parse(e.postData.contents);
  
  // 1. Master Sheet ("All_Trades") - എല്ലാ ദിവസത്തെയും ട്രേഡുകൾ ഒന്നിച്ച് കാണാൻ
  var masterSheet = ss.getSheetByName("All_Trades") || ss.insertSheet("All_Trades");
  appendTradeRow(masterSheet, data);
  
  // 2. Monthly Sheet (ഉദാ: "2026-12") - ഓരോ മാസത്തെയും റിപ്പോർട്ട് വെവ്വേറെ ടാബിൽ കാണാൻ
  var monthName = data.date.substring(0, 7); // "2026-12-16" -> "2026-12"
  var monthSheet = ss.getSheetByName(monthName);
  if (!monthSheet) {
    monthSheet = ss.insertSheet(monthName);
    // മുകളിൽ Monthly Summary Formulas ആഡ് ചെയ്യുന്നു
    monthSheet.getRange("A1:F1").setValues([["MONTHLY SUMMARY", "Total Trades:", "=COUNTA(B4:B)", "Net Points:", "=SUM(K4:K)", "Net Rupees:"]]);
    monthSheet.getRange("G1").setFormula("=SUM(L4:L)");
    monthSheet.getRange("A1:G1").setFontWeight("bold").setBackground("#e0f2fe");
    monthSheet.appendRow([" "]); // ഒരു ഒഴിഞ്ഞ വരി
    monthSheet.appendRow(["Date", "Trade No", "Symbol", "Lots", "Qty", "Entry Time", "Entry Price", "Exit Time", "Exit Price", "Reason", "Points", "Rupees"]);
    monthSheet.getRange("A3:L3").setFontWeight("bold").setBackground("#f1f5f9");
  }
  
  monthSheet.appendRow([
    data.date, data.trade_no, data.symbol, data.lots, data.qty,
    data.entry_time, data.entry_price, data.exit_time, data.exit_price,
    data.reason, data.points, data.rupees
  ]);
  
  return ContentService.createTextOutput("OK");
}

function appendTradeRow(sheet, data) {
  if (sheet.getLastRow() === 0) {
    sheet.appendRow(["Date", "Trade No", "Symbol", "Lots", "Qty", "Entry Time", "Entry Price", "Exit Time", "Exit Price", "Reason", "Points", "Rupees"]);
    sheet.getRange("A1:L1").setFontWeight("bold").setBackground("#f1f5f9");
  }
  sheet.appendRow([
    data.date, data.trade_no, data.symbol, data.lots, data.qty,
    data.entry_time, data.entry_price, data.exit_time, data.exit_price,
    data.reason, data.points, data.rupees
  ]);
}
ഇതിന്റെ ഗുണങ്ങൾ:
ദിവസേനയുള്ള ട്രേഡുകൾ: ഓരോ ദിവസത്തെയും ട്രേഡുകൾ append ചെയ്ത് താഴേക്ക് വന്നുകൊണ്ടിരിക്കും (പഴയ ഡാറ്റ ഒന്നും മാഞ്ഞുപോകില്ല).

Monthly Review: ഓരോ മാസം മാറുമ്പോഴും (ഉദാഹരണത്തിന് ജനുവരി 1 ആകുമ്പോൾ 2027-01 എന്ന പേരിൽ) പുതിയ ടാബ് തനിയെ ഉണ്ടാകും. ആ ടാബിന്റെ ഏറ്റവും മുകളിലത്തെ വരിയിൽ തന്നെ ആ മാസത്തെ Total Trades, Net Points, Net Rupees എന്നിവ തനിയെ കണക്കുകൂട്ടി കാണിക്കുകയും ചെയ്യും.

(ശ്രദ്ധിക്കുക: Apps Script-ൽ ഈ മാറ്റം വരുത്തിയ ശേഷം മുകളിൽ Deploy → Manage deployments → Edit (Pencil icon) → Version: New version → Deploy കൊടുക്കാൻ മറക്കരുത്, എങ്കിലേ പുതിയ മാറ്റം ആക്ടീവ് ആകൂ).


  -R-S NIFTY 50 ALGO TERMINAL — Updated Master Plan
1. Modern UI & Custom Branding (Desktop + Mobile App View)

Matte Obsidian & Lime-Mint Theme: കണ്ണിന് ആയാസമില്ലാത്ത ഡാർക്ക്-ഒബ്സിഡിയൻ തീമും, ഇടതുവശത്ത് നിങ്ങളുടെ ARS വെക്റ്റർ ലോഗോയും (ആവശ്യമെങ്കിൽ logo.png ഉപയോഗിക്കാനുള്ള സൗകര്യത്തോടെ).

Mobile-First Responsive Design: ഫോണിൽ തുറക്കുമ്പോൾ താഴെ Bottom Navigation Bar (Terminal, Charts, Portfolio, Logs), വലിയ ടച്ച് ബട്ടണുകൾ, മുകളിൽ പിൻ ചെയ്ത Sticky PnL & Live IST Clock, കൂടാതെ CE / PE Full-Width Chart Tabs എന്നിവ ലഭിക്കും.

2. Pre-Market & Early Open Mode (9:00 AM – 9:30 AM Live Preview) (പുതുതായി ഉൾപ്പെടുത്തിയത്)

രാവിലെ 9:00 AM-നോ 9:15 AM-നോ സ്ക്രിപ്റ്റ് റൺ ചെയ്താലുടൻ ഡാഷ്‌ബോർഡ് ആക്ടീവ് ആകും.

9:30 AM ആകുന്നത് വരെ ചാർട്ട് ഏരിയ ശൂന്യമായി കിടക്കുന്നതിന് പകരം അവസാന സെഷനിലെ പ്രിവ്യൂ ചാർട്ടുകൾ കാണിക്കുകയും, ഒപ്പം ലൈവ് Nifty Spot, India VIX, Groww Margin, Live IST Clock (HH:MM:SS) എന്നിവ അപ്‌ഡേറ്റ് ആയിക്കൊണ്ടിരിക്കുകയും ചെയ്യും.

കൃത്യം 9:30:05 AM ആകുമ്പോൾ തനിയെ ഇന്നത്തെ ATM/ITM സ്ട്രൈക്കുകളിലേക്കും 5-Level Grid-ലേക്കും സ്വിച്ച് ചെയ്ത് ലൈവ് ട്രേഡിംഗ് ആരംഭിക്കും.

3. Core Strategy & Smart Candle Logic

5-Level Grid & Strike Selection: 9:28 AM Nifty Spot അനുസരിച്ച് ITM സ്ട്രൈക്കുകളും (150 / 100 / 50 ITM), 9:16–9:29 AM ഹൈയിൽ നിന്ന് P6, HI, M6, M12, M24 ലെവലുകളും മാർക്ക് ചെയ്യുന്നു.

Asymmetric Candle Trigger:

Target (+16 pts): ക്യാൻഡിലിന്റെ Wick (High) ടാർഗെറ്റ് തൊട്ടാൽ തന്നെ ഉടൻ പ്രോഫിറ്റ് ബുക്ക് ചെയ്യും.

Entry & Stop Loss (-15 pts): ക്യാൻഡിലിന്റെ Body (Open/Close) ആ ലെവൽ തൊട്ടാൽ മാത്രമേ ട്രിഗർ ആകൂ (വാലുകളിലെ സ്പൈക്കുകളിൽ SL അടിക്കില്ല).

Next Possible Entry & Sentiment Meter: CE, PE ചാർട്ടുകളിൽ അടുത്ത എൻട്രി ലെവലിൽ ഒരു തിളങ്ങുന്ന ഡാഷ്ഡ് ലൈനും, എത്ര പോയിന്റ് അകലെയാണ് (e.g., 2.5 pts away) എന്ന ലൈവ് ബാഡ്ജും കാണിക്കും.

4. Optional Strategy Filters (Dashboard ON/OFF Switches)

നിലവിലെ സ്ട്രാറ്റജിയിൽ മാറ്റം വരുത്താതെ, ഭാവിയിൽ മൾട്ടിപ്പിൾ ലോട്ടുകൾ ഉപയോഗിക്കുമ്പോൾ ആവശ്യമെങ്കിൽ മാത്രം ഓൺ ചെയ്യാവുന്ന സ്വിച്ചുകൾ:

Break-Even Trailing SL: +10 pts ലാഭത്തിൽ എത്തിയാൽ SL തനിയെ Entry പ്രൈസിലേക്ക് മാറ്റുന്നു.

Nifty VWAP Trend Filter: VWAP-ന് മുകളിൽ CE-യ്ക്കും താഴെ PE-യ്ക്കും മുൻഗണന നൽകുന്നു.

2-SL Cooldown: തുടർച്ചയായി 2 SL അടിച്ചാൽ 30 മിനിറ്റ് വിശ്രമം എടുക്കുന്നു.

Expiry 2:00 PM Cutoff: Expiry ദിവസങ്ങളിൽ ഉച്ചയ്ക്ക് 2:00 PM-ന് ശേഷം പുതിയ എൻട്രികൾ ഒഴിവാക്കുന്നു.

5. Interactive Trading Controls & Safety

1–50 Balance-Checked Lot Selector: നിങ്ങളുടെ Groww Available Margin പരിശോധിച്ച് എത്ര ലോട്ട് വരെ എടുക്കാൻ പറ്റുമെന്ന് കാണിക്കുകയും 1 മുതൽ 50 ലോട്ടുകൾ വരെ സെറ്റ് ചെയ്യാൻ അനുവദിക്കുകയും ചെയ്യുന്നു.

Paper Trade ↔ Live Market Toggle: Confirmation Popup-ഓടുകൂടി ബോട്ട് റീസ്റ്റാർട്ട് ചെയ്യാതെ തന്നെ Paper-ൽ നിന്ന് Live-ലേക്ക് മാറാം.

Manual & Visual Controls: 1-Click Quick Buy (CE / PE), ഡാഷ്‌ബോർഡിൽ നിന്ന് നേരിട്ട് Target / SL Points മാറ്റാനുള്ള ഇൻപുട്ടുകൾ, ചാർട്ടിൽ Buy / Exit Arrows, കൂടാതെ AUTO / CE / PE, Pause, Emergency Square Off ബട്ടണുകൾ.

6. Alerts & Triple Reporting

Color-Coded Banners & Audio Chimes: ഡെയ്‌ലി ടാർഗറ്റ് പൂർത്തിയാകുമ്പോൾ Lime-Green Banner, മാർക്കറ്റ് ക്ലോസ് ആകുമ്പോൾ സ്റ്റാറ്റസ് ബാനർ, ട്രേഡ് ഇവന്റുകൾക്ക് ശബ്ദ അലേർട്ടുകൾ.

CSV + Telegram + Google Sheet: ലോക്കൽ CSV ഫയൽ അപ്‌ഡേറ്റും, Telegram ഗ്രൂപ്പ് ചാർട്ട്/CSV റിപ്പോർട്ടുകളും തുടരുന്നതോടൊപ്പം, GSHEET_URL വഴി Google Sheet-ലേക്കും ഓട്ടോ-സിങ്ക് ആകും.


version 7 changes 
പുതിയ **`groww_bot-v7.py`** കോഡിലും **`start.py`** ലോഞ്ചറിലും ഉൾപ്പെടുത്തിയിട്ടുള്ള എല്ലാ ഫീച്ചറുകളുടെയും സംഗ്രഹം താഴെ നൽകുന്നു:

### 1. സ്ട്രാറ്റജി & പുതിയ റിസ്ക്-റിവാർഡ്

* **ലോക്ക് ചെയ്ത അടിസ്ഥാന നിയമങ്ങൾ:** `9:16–9:29` ക്യാൻഡിൽ ലെവലുകൾ (`H+6, H, H-6, H-12, H-24`), `1st/2nd+ Trade` നിയമങ്ങൾ, Expiry Day `H-6` ലോക്ക്, Downward Adjust, Closer Switch, SL Re-entry (`<= H`) എന്നിവയിൽ ഒരു മാറ്റവും വരുത്തിയിട്ടില്ല.
* **പുതിയ Target & Stop Loss:** **Target `+16.0 pts`** (`TGT_PTS = 16.0`), **Stop Loss `-15.0 pts`** (`SL_PTS = 15.0`).
* **സമയ & PnL പരിധികൾ:** `3:00 PM` എൻട്രി കട്ട്ഓഫ്, `3:18 PM` ഹാർഡ് എക്സിറ്റ്, `+60 / -60 pts` ദൈനംദിന പരിധി, `5 trades & +15 pts` സൈഡ്‌വേയ്സ് ലോക്ക്.

### 2. ബഗ് ഫിക്സുകളും എൻജിൻ കൃത്യതയും

* **Live Fill Detection:** `wait_and_adjust_entry()`-ൽ ബ്രോക്കർ API വഴി ഓർഡർ യഥാർത്ഥത്തിൽ ഫിൽ ആയോ (`EXECUTED` / `COMPLETE` / `FILLED`) എന്ന് പരിശോധിക്കും.
* **`safe_cancel()`:** Downward Adjust, `CE ↔ PE` സ്വിച്ച്, `3:00 PM` കട്ട്ഓഫ്, മാനുവൽ എക്സിറ്റ് സമയങ്ങളിൽ പഴയ പെൻഡിംഗ് ഓർഡർ സുരക്ഷിതമായി ക്യാൻസൽ ചെയ്യും.
* **SL Auto-Cancel:** ടാർഗറ്റ് ഹിറ്റ്, മാനുവൽ സ്ക്വയർ ഓഫ്, അല്ലെങ്കിൽ `3:18 PM` എക്സിറ്റ് നടക്കുമ്പോൾ മറുവശത്തെ SL ഓർഡർ തനിയെ ക്യാൻസൽ ചെയ്യും.
* **`lots_used` കൃത്യത:** ട്രേഡിനിടെ ലോട്ട് മാറ്റിയാലും, ആ ട്രേഡിൽ എടുത്ത യഥാർത്ഥ `lots_used` വെച്ച് തന്നെയായിരിക്കും PnL, CSV, Google Sheet സിങ്ക് എന്നിവ കണക്കാക്കുക.
* **`evaluate_leg_entry_and_switch()` (Single Source of Truth):** ബോട്ടിന്റെ ട്രേഡിംഗ് തീരുമാനങ്ങൾക്കും Web UI-ക്കും ഒരൊറ്റ ഫംഗ്ഷൻ. `CE ↔ PE` സ്വിച്ചിൽ രണ്ട് ലെഗിനും ഒരേ `get_angel_entry_level()` ഉപയോഗിക്കും; `WAIT_PULLBACK` (`cl > H-12`) ലോക്കും ദിശാനുസൃത ദൂരവും കൃത്യമായി വേർതിരിക്കും.

### 3. 4-ലെവൽ ക്രാഷ് / കറന്റ് പോക്ക് & റീസ്റ്റാർട്ട് റിക്കവറി

* **പൂർണ്ണമായ CSV → UI Sync:** റീസ്റ്റാർട്ട് ചെയ്യുമ്പോൾ `trades_{date}.csv`-ൽ നിന്ന് ആകെ PnL മാത്രമല്ല, `trade_history`, `Slippage`, `Est_Charges`, `Real Net PnL` എന്നിവ മുഴുവൻ UI-യിലേക്ക് തിരികെ ലോഡ് ചെയ്യും.
* **Atomic State File (`state_YYYY-MM-DD.json`):** temp ഫയലിൽ എഴുതി `os.replace()` വഴി സേവ് ചെയ്യുന്നതിനാൽ കറന്റ് പോയാലും ഫയൽ കറപ്റ്റ് ആകില്ല (`reentry_leg`, `sl_streak`, `cooldown_until`, ചാർട്ട് മാർക്കറുകൾ എന്നിവ സുരക്ഷിതം).
* **Live Broker Reconciliation:** റീസ്റ്റാർട്ടിൽ അനാഥമായ പെൻഡിംഗ് ഓർഡറുകൾ `safe_cancel()` വഴി ക്യാൻസൽ ചെയ്യുകയും, ഓപ്പൺ പൊസിഷൻ ഉണ്ടെങ്കിൽ **`RECOVERED ACTIVE`** ആയി ഏറ്റെടുക്കുകയും ചെയ്യും.
* **ചാർട്ട് റീപ്ലേ:** `9:15 → Now` വരെയുള്ള എല്ലാ 1-മിനിറ്റ് ക്യാൻഡിലുകളും ചാർട്ടിലേക്കും UI-യിലേക്കും റീലോഡ് ചെയ്യും.

### 4. Late-Start Safety (ഉച്ചയ്ക്ക് ഓൺ ചെയ്താലും)

* ഉച്ചയ്ക്കോ ഏത് സമയത്തോ ബോട്ട് ഓൺ ചെയ്താലും, Historical API വഴി രാവിലെ `9:28`-ലെ Nifty ക്ലോസ് വിലയും `9:16–9:29` ക്യാൻഡിലുകളും എടുത്ത് അതേ `CE`/`PE` സ്ട്രൈക്കുകളും `H+6..H-24` ലെവലുകളും സെറ്റ് ചെയ്യും.
* അന്ന് ട്രേഡുകൾ ഒന്നും നടന്നിട്ടില്ലെങ്കിൽ (`trades == 0`) സ്ട്രിക്റ്റായി **`1ST TRADE MODE`**-ൽ തന്നെ തുടരും.

### 5. Web UI മാറ്റങ്ങൾ (Obsidian & Lime-Mint)

* **ടോപ്പ് ഹെഡർ:** **`v7.0`** ടാഗ്, **Static IP** ബാഡ്ജ് (`OK` / `MISMATCH` / `INFO`), **`Logout`** ബട്ടൺ.
* **`Net Day PnL`:** ബ്രോക്കറേജും ടാക്സും കുറച്ചുള്ള **Real Net PnL** (`Net (after charges)`) സബ്-ലൈൻ.
* **`Active Trade`:** **`PENDING SL-LIMIT`** vs **`FILLED`** സ്റ്റാറ്റസ് ബാഡ്ജ്, കൂടാതെ **`Lots Used`**.
* **`Next Entry Zone` (റീഡിസൈൻ):** മോഡ് ബാഡ്ജ് (`1ST TRADE MODE` / `2ND+ TRADE MODE` / `RE-ENTRY ACTIVE` / `EXPIRY: NO H-6`), 3-സോൺ ക്യാൻഡിൽ ബാൻഡ് (`<= H-24` | `H-24..H-12` | `>= H-12`), CE/PE സൈഡ്-ബൈ-സൈഡ് ട്രിഗർ കാർഡുകൾ (`🔒 WAIT PULLBACK`, `✅ READY`, `⚡ CLOSER`), `CE | PE` ടോഗിൾ ഉള്ള 5-ബോക്സ് ഗ്രിഡ് (`H+6..H-24`).
* **Option A Live Strategy Thinking Monitor:** `32px` Breaking News ടിക്കറും inline SVG **Kingfisher/Hawk** ഐക്കണും (5 GPU-only CSS ആനിമേഷനുകൾ: `wait`, `scan`, `dive`, `lock`, `idle`). Extra API കോളുകൾ ഇല്ല, മാറ്റമുണ്ടെങ്കിൽ മാത്രമേ DOM അപ്‌ഡേറ്റ് ചെയ്യൂ. ക്ലിക്ക് ചെയ്താൽ **`Live System Logs → Bot Thinking`** ഫിൽറ്റർ തുറക്കും (`deque(maxlen=100)` ring buffer).
* **`Lot & Risk Control`:** ഡിഫോൾട്ട് `TGT 16 / SL 15`, Live മോഡിൽ മാർജിൻ തികയില്ലെങ്കിൽ `Set` ബട്ടൺ ബ്ലോക്ക് ചെയ്യുന്ന ഗാർഡ്, *"Applies from next trade"* നോട്ട്.
* **`Algo Trades Today` & ചാർട്ടുകൾ:** ടേബിളിൽ പുതിയ **`Slippage`**, **`Net Result`** കോളങ്ങൾ; രണ്ട് ചാർട്ടിലും **`H+6, H, H-6, H-12, H-24`** എന്ന ഏകീകൃത ലേബലുകൾ.

### 6. സിസ്റ്റം സുരക്ഷ, MFA & Telegram

* **Web Security (MFA):** 6-അക്ക **Telegram OTP** ലോഗിൻ, IP അലേർട്ടുകൾ, 5 തെറ്റായ ശ്രമങ്ങൾക്ക് **10 മിനിറ്റ് Brute-Force ബ്ലോക്ക്**.
* **സിസ്റ്റം പ്രൊട്ടക്ഷൻ:** Single-Instance Lock (`.ars_bot_v7.lock`), സ്ലീപ്പ് തടയൽ (Windows/macOS), IST ക്ലോക്ക് ഡ്രിഫ്റ്റ് ചെക്ക്, Static IP ചെക്ക് (`Live` മോഡിൽ `EXPECTED_STATIC_IP`-യുമായി മാച്ചില്ലെങ്കിൽ ട്രേഡിംഗ് ബ്ലോക്ക് ചെയ്യും).
* **Telegram & സ്നാപ്പ്ഷോട്ടുകൾ:** `9:16–9:29`, Entry, TGT, SL സ്നാപ്പ്ഷോട്ടുകൾ അയച്ചാലുടൻ `os.remove()` വഴി ഡിസ്കിൽ നിന്ന് ഡിലീറ്റ് ചെയ്യും, `plt.close("all")` വഴി RAM ക്ലീൻ ചെയ്യും.
* **Remote Commands:** `/status`, `/pnl`, `/pause`, `/resume`, `/exit`, `/lots`, `/ip`.
* **Cross-Platform `start.py` ലോഞ്ചർ:** Windows, Ubuntu, macOS എന്നിവയിൽ Python 3.9+, `.env`, പാക്കേജുകൾ എന്നിവ ചെക്ക് ചെയ്ത് ബോട്ട് റൺ ചെയ്യും.

### 7. ഡാറ്റ & പെർഫോമൻസ്

* **CSV Slippage Tracker:** `Planned Entry`, `Actual Fill`, `Slippage_Pts`, `Est_Charges`, `Net_Rupees` എന്നിവ സേവ് ചെയ്യും; Google Sheet സിങ്ക് ബാക്ക്ഗ്രൗണ്ടിൽ നടക്കും.
* **Non-Blocking പെർഫോമൻസ്:** Trading, Flask Web Server, Telegram Commands, Google Sheet Sync, ചാർട്ട് സ്നാപ്പ്ഷോട്ടുകൾ എന്നിവയെല്ലാം വെവ്വേറെ `daemon` ത്രെഡുകളിലായതിനാൽ Web UI അടച്ചിട്ടാലും ബോട്ട് തടസ്സമില്ലാതെ പ്രവർത്തിക്കും.