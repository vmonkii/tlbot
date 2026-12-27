# 🔥 Boil-the-Ocean Upgrade Notes

## What's new

### 🪙 Instruments (41 total across 6 categories)
- **Crypto (24/7):** BTC, ETH, SOL, BNB, XRP, DOGE, ADA, AVAX, LINK, LTC, MATIC, DOT — priced live via Binance public API (no auth required)
- **FX (Major):** EURUSD, GBPUSD, USDJPY, USDCHF, AUDUSD, USDCAD, NZDUSD, EURJPY, GBPJPY, EURGBP
- **Indices:** NAS100, US30, SPX500, GER40, UK100, JP225
- **Metals:** XAUUSD (Gold), XAGUSD (Silver)
- **Energy:** WTI, Brent, NatGas
- **CME Futures:** MES, ES, MNQ, NQ, MGC, GC, CL, MCL

### ₿ New broker: `crypto_paper`
- 24/7 paper-trading broker using real Binance public prices + simulated fills
- Realized PnL tracked in USDT
- `/setcreds crypto_paper [startingBalance=10000] [accountName=PAPER-CRYPTO]`
- Auto-selected when you pick a crypto instrument from the Instruments menu

### 🧠 7 New Trade Setups
1. **🔪 Liquidity Sweep + Reversal (SMC)** — stop-hunt reclaim trade
2. **🧱 Order Block Continuation (SMC)** — retest of impulse origin
3. **🌊 Bollinger Mean Reversion** — fade extreme back to mean
4. **⚡ MACD Trend Pullback** — trend-aligned MACD cross
5. **🚀 Donchian Breakout** — 20-bar high/low break
6. **📍 VWAP Reversion** — fade stretched extension
7. **🔄 Engulfing Reversal** — reversal candle near key level

Each setup ships with a tuned preset (EMA periods, ATR, SL, TP, trail) — one tap to apply.

### 🎯 Universal SL/TP/Trail Conversion
The bot's "points" unit auto-scales per asset class so the **same preset works on every market**:
- **Futures / Indices:** 1 pt = 1.0 of price (unchanged)
- **Crypto:** 1 pt = 0.05% of price → 12 pts on BTC@60k = $360 SL, 24 pts = $720 TP
- **FX:** 1 pt = 1 pip (auto-detected from tick size)
- **Metals:** 1 pt = 0.1 of price (XAU)
- **Energy:** 1 pt = 0.01 of price (CL)

Trades **actually hit TP/SL** on every asset class now, not just MES.

### 📲 New Telegram Menus
- `/menu` → **🪙 Instruments** → browse Crypto / FX / Indices / Metals / Energy / Futures and pick with one tap (auto-sets symbol, quantity, asset class, and switches to crypto_paper for crypto)
- `/menu` → **🧠 Trade Setups** — direct entry to the 7 new premium setups
- Strategy menu got **7 new mode buttons** (Sweep, OrderBlock, Bollinger, MACD, Donchian, VWAP, Engulfing) plus crypto one-tap quick setups (BTC, ETH, SOL)

### ⌨️ New CLI Options
```
/setmode sweep | order_block | bollinger | macd | donchian | vwap | engulfing
/setbroker crypto_paper
/setcreds crypto_paper [startingBalance] [accountName]
```

## Run it
```bash
pip install -r requirements.txt
# .env needs TELEGRAM_BOT_TOKEN and CREDENTIAL_ENCRYPTION_KEY
python main.py
```

Then in Telegram: `/start` → 🪙 Instruments → ₿ Crypto → BTC/USDT → 🧠 Trade Setups → Liquidity Sweep → /run

✅ All paths tested: catalog wiring, indicator math, every strategy mode firing, crypto broker open→price→close→PnL realized, SL/TP price-conversion across all 6 asset classes, full preset round-trip through SQLite storage, and a live Binance ticker call.

## TradeLocker margin-aware sizing (this build)

The TradeLocker broker client now sizes positions against **free margin**, not
just account balance, so prop-firm accounts stop getting "insufficient
margin / order rejected" loops.

How it works:

1. `quantity_for_risk()` now also pulls `freeMargin` and the account `leverage`
   from TradeLocker (with a fall-back to `equity - usedMargin`, then to 1:20 if
   the broker reports nothing).
2. It computes the maximum lot size that 80% of free margin can collateralise
   using either the instrument's reported `marginRate` (if available) or the
   classical `notional / leverage` formula.
3. The risk-based qty and margin-affordable qty are then combined with
   `min(risk_qty, margin_qty)` and snapped to the broker's `qtyStep` / `minQty`.
4. `place_market_order()` enforces the same cap as a final guard, so manually
   supplied quantities (e.g. from `/buy 10`) are also margin-checked.
5. If even the broker's minimum lot would exceed free margin, the order is
   rejected client-side with a clear message including freeMargin /
   marginPerUnit / leverage — *before* hitting the venue.

The 80% safety buffer absorbs spread, swap, commissions and price drift between
sizing and execution. Adjust `_MARGIN_SAFETY_BUFFER` on `TradeLockerBrokerClient`
if you want a tighter or looser fill rate.
