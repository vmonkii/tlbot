# Web Dashboard

A clean, single-page web UI to manage the trading bot. Lives alongside the
Telegram interface — both read/write the same `data/bot.db`, so anything
you set in Telegram shows up in the web UI and vice versa.

![Dashboard](https://placehold.co/800x400/0b0f1a/6ea8ff?text=Bot+Dashboard)

## Run it

```bash
pip install -r requirements.txt   # installs flask
python web.py                     # http://localhost:8080
```

## Configure (env vars, optional)

| variable               | default     | what it does                                  |
| ---------------------- | ----------- | --------------------------------------------- |
| `WEB_PORT`             | `8080`      | HTTP port to bind on                          |
| `WEB_HOST`             | `0.0.0.0`   | Interface to bind on                          |
| `WEB_ADMIN_PASSWORD`   | `admin`     | Sign-in password (single-user)                |
| `WEB_SECRET_KEY`       | random      | Flask session signing key (set for persistence) |

Required (same as `main.py`):

```ini
TELEGRAM_BOT_TOKEN=...          # used by load_config(); web ignores it but it's required
CREDENTIAL_ENCRYPTION_KEY=...   # MUST match what main.py uses, otherwise creds can't be decrypted
STORAGE_PATH=./data/bot.db
```

> 💡 **Same encryption key as the Telegram bot.** The web UI reads from
> the same SQLite database (encrypted with the same Fernet key), so users
> created in Telegram appear in the web UI and the engine they control
> is exactly the same.

## What you can do

* 👤 **User management** — list / create / select / delete users by
  Telegram user id. Each user has independent broker creds + strategy
  + engine state.
* 🏦 **Broker connection** — fill in TradeLocker / Tradovate / NinjaTrader
  credentials, save, then click **Load accounts** to pick the trading
  account. Passwords are saved encrypted (Fernet) and never sent back
  to the browser (masked `********`).
* 🎯 **Strategy & risk** — pick asset class & symbol from a clean grid
  (or type a manual symbol like `SPX500.pro`), set timeframe, risk %,
  SL/TP points, daily loss cap, etc.
* ▶ / ■ **Start / Stop engine** for the selected user.
* 📡 **Live status** — auto-refreshing every 1.5s: engine state, last
  price, position, entry, **SL & TP prices**, account balance,
  unrealized P/L, realized daily P/L, trade count, risk % used,
  and the most recent error string.

## API surface

All endpoints are JSON, session-authenticated.

```
POST /api/login              { password }
POST /api/logout
GET  /api/session            → { auth: bool }
GET  /api/meta               → brokers, strategy modes, categories, instruments
GET  /api/users              → list of all users
GET  /api/config?user_id=N   → user's full config (creds masked)
POST /api/config             → merge-save (preserves masked creds)
DELETE /api/config?user_id=N → wipe user (stops engine first)
POST /api/accounts           { user_id } → list broker accounts
GET  /api/status?user_id=N   → live engine snapshot
POST /api/start              { user_id }
POST /api/stop               { user_id }
```

## Running both Telegram bot AND web UI

They live in the same process model but are independent — easiest is two
terminals (or two processes managed by systemd / supervisord / fly):

```bash
# terminal 1
python main.py     # Telegram bot

# terminal 2
python web.py      # web dashboard
```

Both share `data/bot.db`, so changes propagate instantly.

## Security notes

* Set a **strong** `WEB_ADMIN_PASSWORD` before exposing to the public
  internet.
* Put it behind HTTPS (Caddy / Cloudflare Tunnel / nginx) before
  exposing — credentials traverse the wire on save.
* `WEB_SECRET_KEY` should be set in production so sessions survive
  restarts.
* The Flask dev server is fine for local / single-user use. For
  production, run behind `gunicorn`:
  `gunicorn 'web:create_app()' -b 0.0.0.0:8080`
