# Telegram Trading Bot (Tradovate / TradeLocker / NinjaTrader / Crypto)

A Telegram-controlled automated trading bot. Each Telegram user has their own
encrypted credentials, broker selection, account, strategy, and risk profile.

Supported brokers:
- **Tradovate** (futures)
- **TradeLocker** (also covers HeroFX, Hankotrade, Hankox, MT5-style)
- **NinjaTrader OIF**
- **Crypto Paper** (24/7 trading via Binance public price feed, simulated fills)

**41 tradeable instruments** across Crypto / FX / Indices / Metals / Energy / CME Futures.
**12 strategy modes** including SMC Liquidity Sweep, Order Block, Bollinger, MACD, Donchian, VWAP, Engulfing.

---

## 🆓 Want to run it 24/7 for free?

**See [FREE_HOSTING.md](FREE_HOSTING.md)** for a complete guide to hosting the bot for $0/month on Fly.io (no credit card needed), Oracle Cloud Always Free, or your own machine.

TL;DR with Fly.io:
```bash
curl -L https://fly.io/install.sh | sh    # install flyctl
fly auth signup                            # free, no card
export TELEGRAM_BOT_TOKEN="your-token"
export CREDENTIAL_ENCRYPTION_KEY="$(python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')"
./deploy_fly.sh                            # one shot deploy
```

---

## 1. Quick Start

### Linux / macOS

```bash
chmod +x run.sh
./run.sh
```

### Windows

Double-click **`run.bat`** (or run it from `cmd`).

The launcher will:
1. Create a Python virtual environment (`.venv`).
2. Install all dependencies from `requirements.txt`.
3. Verify your `.env` file exists.
4. Start the bot and verify the Telegram token works.

You will see something like:

```
============================================================
Starting Telegram Trading Bot
============================================================
Config loaded. Storage path: ./data/bot.db
Telegram token verified. Bot identity: @your_bot (BotName)
Bot is ONLINE. Open Telegram and send /start to your bot.
Press Ctrl+C to stop.
============================================================
```

If you see that final block, the bot is live. Open Telegram and message your bot.

---

## 2. Manual Start (if you don't want to use the launcher)

Requirements: Python 3.10+

```bash
pip install -r requirements.txt
python main.py
```

---

## 3. Configuration (.env)

The `.env` file must contain:

```
TELEGRAM_BOT_TOKEN=<your bot token from @BotFather>
CREDENTIAL_ENCRYPTION_KEY=<a Fernet key — see below>
STORAGE_PATH=./data/bot.db
```

To generate a new Fernet encryption key:

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

The repo ships with a working `.env` already filled in. Keep it private — anyone
with the token can control the bot, and anyone with the encryption key can
decrypt stored broker credentials.

---

## 4. Using the Bot (Telegram commands)

Open your bot in Telegram and use these commands:

| Command                   | Purpose                                                          |
| ------------------------- | ---------------------------------------------------------------- |
| `/start`, `/menu`         | Show the main menu                                               |
| `/help`                   | Help text                                                        |
| `/setbroker <name>`       | Choose broker (`tradovate`, `tradelocker`, `ninjatrader`)        |
| `/setcreds ...`           | Save broker credentials (encrypted)                              |
| `/accounts`               | List broker accounts                                             |
| `/setaccount <id>`        | Pick an account                                                  |
| `/setmode <mode>`         | Choose strategy mode                                             |
| `/setstrategy ...`        | Tune strategy parameters                                         |
| `/setrisk ...`            | Tune risk profile                                                |
| `/settargets ...`         | Stop-loss / take-profit settings                                 |
| `/settrailing ...`        | Trailing stop settings                                           |
| `/settrailpreset <name>`  | Apply a trailing preset                                          |
| `/run`                    | **Start auto trading**                                           |
| `/stop`                   | Stop auto trading                                                |
| `/status`                 | Engine status                                                    |
| `/dashboard`              | Dashboard view                                                   |
| `/showconfig`             | Show saved config                                                |
| `/clearcreds`             | Wipe stored credentials                                          |

> Before `/run` works you must have: broker set, credentials saved, account
> selected. The bot will tell you exactly what is missing if any step is skipped.

---

## 5. Strategy Modes

- `ema_cross_sma_filter` — EMA crossover filtered by SMA trend (default)
- `supertrend_flip_sma_filter` — Supertrend flips, SMA trend filter
- `ema_rsi_momentum` — EMA + RSI momentum
- `ema_retest_continuation` — Trend retest continuation
- `breakout_sma_momentum` — Breakout with SMA momentum

---

## 6. Troubleshooting

**“The bot won't turn on / nothing happens”**
Run `python main.py` (or `run.sh` / `run.bat`) from a terminal. You will see an
explicit error message if anything is wrong — missing dependencies, bad token,
bad encryption key, network issue, etc. Each error path exits with a distinct
exit code (1–10) so you can tell exactly where it failed.

**“Telegram token check failed”**
Your token is wrong, revoked, or your machine cannot reach api.telegram.org.
Test the token at `https://api.telegram.org/bot<TOKEN>/getMe` in a browser.

**“Invalid CREDENTIAL_ENCRYPTION_KEY”**
The key must be a 44-character base64 Fernet key. Generate a new one (see
section 3) — but if you do, previously saved user data will no longer decrypt.

**“No configuration saved. Use /setcreds first.”**
That's the bot telling you to finish setup in Telegram before `/run` works.
Use `/setbroker`, `/setcreds`, `/accounts`, `/setaccount` first.

**Dependency errors on `pip install`**
Make sure you're on Python 3.10 or newer: `python --version`.

---

## 7. File Layout

```
telegram-tradovate-bot/
├── main.py                # Entry point with full startup diagnostics
├── run.sh / run.bat       # One-click launchers (Linux/Mac, Windows)
├── requirements.txt
├── .env                   # Your secrets (do NOT commit)
├── .env.example
├── data/bot.db            # SQLite store of encrypted per-user configs
└── bot/
    ├── brokers.py         # Broker abstractions (Tradovate / TradeLocker / NT)
    ├── config.py          # Loads .env
    ├── engine.py          # Async per-user trading engine + manager
    ├── indicators.py      # EMA / SMA / RSI / Supertrend / ATR
    ├── models.py          # Dataclasses (UserConfig, StrategySettings, ...)
    ├── security.py        # Fernet-based credential encryption
    ├── storage.py         # SQLite store wrapper
    ├── strategy.py        # ScalpStrategy signal generation
    ├── telegram_app.py    # Telegram command + callback handlers
    └── tradovate.py       # Direct Tradovate REST client
```
