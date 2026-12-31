# Telegram Trading Bot (Tradovate / TradeLocker / NinjaTrader / Crypto)

> **Run your own copy.** This repo has no personal tokens, private chats or Nova
> memory. Each copy has its own Telegram token, keys, database, Nova memory,
> strategies and code edits. Read **[SETUP.md](SETUP.md)** first for the full
> setup, cloud hosting, optional MongoDB backup and first-start guide.
> **Use at your own risk. Not financial advice. No guarantees.**

A Telegram-controlled automated trading bot. Each Telegram user has their own
encrypted credentials, broker selection, account, strategy, and risk profile.

Supported brokers:
- **Tradovate** (futures)
- **TradeLocker** (also covers HeroFX, Hankotrade, Hankox, MT5-style)
- **NinjaTrader OIF**
- **Crypto Paper** (24/7 trading via Binance public price feed, simulated fills)

**41 tradeable instruments** across Crypto / FX / Indices / Metals / Energy / CME Futures.
**12 strategy modes** including SMC Liquidity Sweep, Order Block, Bollinger, MACD, Donchian, VWAP, Engulfing.

**Nova Prime is built in:** one main AI assistant with one unified prompt and deep thinking for every AI path (Telegram chat, web chat, desk, ideas, review, coding), 91-agent swarm council (`/swarm`), today's trade breakdown, world-news research ideas (`/ideas`) and the Nova Mainframe. Built-in Nova AI URL: `http://127.0.0.1:8790` (override with `NOVA_BRIDGE_URL` or `NOVA_AI_URL`; set `off` to disable). Setup and Render variables: [NOVA_INTEGRATION.md](NOVA_INTEGRATION.md). Research only, not financial advice.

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

Never commit `.env`. Keep it private — anyone
with the token can control the bot, and anyone with the encryption key can
decrypt stored broker credentials.

---

## 4. Using the Bot (Telegram commands)

Open your bot in Telegram and use these commands:

| Command                   | Purpose                                                          |
| ------------------------- | ---------------------------------------------------------------- |
| `/start`, `/menu`         | First-run disclosure/setup guide, then the main menu             |
| `/help`                   | Help text                                                        |
| `/youpick`                | 5-question survey: the bot picks setups, symbols, risk and stops |
| `/setbroker <name>`       | Choose broker (`tradovate`, `tradelocker`, `ninjatrader`)        |
| `/setcreds ...`           | Save broker credentials (encrypted)                              |
| `/accounts`               | List broker accounts                                             |
| `/setaccount <id>`        | Pick an account                                                  |
| `/setmode <mode>`         | Choose strategy mode                                             |
| `/setstrategy ...`        | Tune strategy parameters                                         |
| `/risk`                   | Risk per trade, `daily` loss stop, `trades` cap, `cooldown`       |
| `/settargets ...`         | Stop-loss / take-profit settings                                 |
| `/settrailing ...`        | Trailing stop settings                                           |
| `/settrailpreset <name>`  | Apply a trailing preset                                          |
| `/run`                    | **Start auto trading**                                           |
| `/stop`                   | Stop auto trading                                                |
| `/status`                 | Engine status                                                    |
| `/dashboard`              | Dashboard view                                                   |
| `/showconfig`             | Show saved config                                                |
| `/clearcreds`             | Wipe stored credentials                                          |
| `/redeploy`               | Save state, stop cleanly and start the latest GitHub version     |
| `/permission on|off|status` | Deep changes: ask first (default) or let the bot act by itself |
| `/changes`                | List recent bot changes: disabled setups and rule changes        |
| `/revert [number]`        | Undo a change, or `/revert` for the newest active change         |
| `/resetchanges`           | Undo all active changes and go back to how it was before them    |
| `/web`                    | Open the Web Mainframe (free tunnel on GitHub Actions)            |

> Before `/run` works you must have: broker set, credentials saved, account
> selected. The bot will tell you exactly what is missing if any step is skipped.

---

## 5. Lil Ronin assistant (`/ask`, `/fix`, `/sh`)

| Command                      | What it does                                                   |
| ---------------------------- | -------------------------------------------------------------- |
| `/ask <question>`            | Ask Lil Ronin (plain messages work too). It can use the tools below |
| `/ask` as a file caption     | Read a PDF or text file (or reply to a sent file with `/ask`)  |
| `/fix <problem>`             | It picks diagnose, shell or a code patch                       |
| send a file or zip           | It's staged for upload and `/ask` can see it; tap **Push**     |
| `/fix`                       | Show staged files, or wait for new ones                        |
| `/diagnose [what broke]`     | Check the repo, recent commits and last error; stage a fix     |
| `/sh <command>`              | Run a Linux command in a copy of the repo                      |
| `/sh off` / `/sh on`         | Turn the terminal off / on                                     |

**Approvals**
- A shell command the assistant suggests shows **Run / Cancel** first. A `/sh` you type yourself runs right away.
- Code changes reach GitHub only after you tap the push / approve button.
- While a file is loaded (30 minutes), or while it is acting on command output or a diagnosis, every action it suggests needs a tap. Otherwise other bot commands you ask for (such as `/run`) run directly.

**Good to know**
- Needs `TELEGRAM_CHAT_ID` (or `ALLOWED_USER_IDS`), `GITHUB_TOKEN`, `GITHUB_REPO` and `GEMINI_API_KEY`.
- The host is Linux: installs use `pip` or `apt-get` (needs root), not winget. They are lost on redeploy unless added to `requirements.txt` or the `Dockerfile`.
- Only the first 12,000 characters of a file are read. Scanned PDFs with no text layer can't be read.
- The AI patcher edits `bot/advisor.py`, `bot/telegram_app.py`, `bot/brokers.py`, `bot/strategy.py` and `main.py`.
- Set `ENABLE_SHELL=0` to force the terminal off.
- `/sh` commands see your host's env vars, and `git` is logged in with `GITHUB_TOKEN`. Secret values are masked in replies, but a command can still send them elsewhere, so read it before you tap **Run**. `SHELL_SECRETS=0` turns this off.

---

## 6. Strategy Modes

- `ema_cross_sma_filter` — EMA crossover filtered by SMA trend (default)
- `supertrend_flip_sma_filter` — Supertrend flips, SMA trend filter
- `ema_rsi_momentum` — EMA + RSI momentum
- `ema_retest_continuation` — Trend retest continuation
- `breakout_sma_momentum` — Breakout with SMA momentum

---

## 7. Troubleshooting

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

**Docker build fails with `libatomic.so.1`**
The `Dockerfile` must install `libatomic1` in its `apt-get` step.

**Dependency errors on `pip install`**
Make sure you're on Python 3.10 or newer: `python --version`.

---

## 8. File Layout

```
telegram-tradovate-bot/
├── main.py                # Entry point with full startup diagnostics
├── run.sh / run.bat       # One-click launchers (Linux/Mac, Windows)
├── requirements.txt
├── .env                   # Your secrets (do NOT commit)
├── data/bot.db            # SQLite store of encrypted per-user configs
└── bot/
    ├── agent.py           # Links /ask and /fix to the tools, approvals, file reading
    ├── advisor.py         # Lil Ronin AI replies and code patches
    ├── diagnose.py        # /diagnose
    ├── file_push.py       # /fix uploads and pushing to GitHub
    ├── shell.py           # /sh terminal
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

## AI model chain

Order: Free Claude Code gateway (optional) → Gemini (3.5 and up) → Featherless abliterated → NVIDIA → Groq → Cloudflare → OpenRouter free → Hugging Face. Your local model is the last resort. A failing model or key is skipped for a while. Any provider env var can hold comma-separated keys to rotate.

| Env var | Needed for |
| --- | --- |
| `FCC_BASE_URL` (+ optional `FCC_API_KEY`, `FCC_MODELS`) | Free Claude Code gateway. See [FREE_CLAUDE_CODE.md](FREE_CLAUDE_CODE.md) |
| `GEMINI_API_KEY` | Gemini (standard `AIza...` keys and new `AQ.` auth keys) |
| `NVIDIA_API_KEY` (or `NVIDIA_NIM_API_KEY`) | NVIDIA free endpoints (build.nvidia.com) |
| `GROQ_API_KEY` | Groq free tier |
| `CLOUDFLARE_API_TOKEN` and `CLOUDFLARE_ACCOUNT_ID` (also `CLOUDFARE_*`) | Cloudflare Workers AI free daily allowance |
| `OPENROUTER_API_KEY` | OpenRouter free models |
| `TAVILY_API_KEY` | Reliable web search (free plan). Without it DuckDuckGo is tried |
| `FEATHERLESS_API_KEY` | Abliterated models (paid subscription) |
| `HF_TOKEN` | Hugging Face router (needs paid credits or PRO) |
| `GEMINI_PAID=1` | Also use `gemini-4-argon` for patches and diagnosis (billed) |

Model lists can be overridden with `OPENROUTER_MODEL`, `FEATHERLESS_MODELS`, `HF_MODELS` and `FCC_MODELS` (comma separated). Copy [.env.example](.env.example) to `.env` for the full list.
Commands suggested by an abliterated or local model, or by an answer that used the web, always ask before running. GitHub Models was retired in July 2026.
