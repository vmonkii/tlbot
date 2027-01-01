# Start Here — Run Your Own tlbot

> **Use at your own risk.** This bot is software only. It is not a broker or financial advice.
> Trading can lose money fast and no profit is guaranteed. Test on paper or demo first.
> Only trade money you can afford to lose. You are responsible for your keys, accounts,
> settings and every order.

This guide is for a friend or anyone who gets a copy of this repo. Each copy is
independent. Your bot token, encryption key, database, Nova memory, strategies and
code edits belong only to your copy. Nothing here is shared with the original author
or with other people's copies.

The bot also shows a first-run disclosure and setup guide in Telegram when a new
person starts a fresh copy. This file is the longer version, including the parts
you must set up **before** the bot can start.

---

## 1. Make your own copy

- Click **Fork** on GitHub, or create a new empty repo and push this code into it.
- Keep your copy **public** if you want free GitHub Actions minutes. Secrets are
  stored separately and are never shown in a public repo. Never put a key or token
  in a file that gets committed.
- Keep your copy **private** only if you accept that GitHub Actions is not free for
  24/7 use on private repos.
- Do not ask for or use someone else's token, encryption key, `GITHUB_REPO` or
  MongoDB link. Do not point `GITHUB_REPO` at someone else's repo.

Your edits, strategies and settings stay in your copy. Pulling updates from the
original repo is optional and only changes your copy. The original author's changes
do not reach your copy unless you pull them.

---

## 2. Make your Telegram bot

1. Open **@BotFather** in Telegram, send `/newbot`, pick a name and username, and
   copy the token it gives you. Keep it private.
2. Get your own Telegram numeric ID from **@userinfobot** (or another ID bot).
3. You will put the token in `TELEGRAM_BOT_TOKEN` and your ID in
   `TELEGRAM_CHAT_ID`. This locks the bot to you. The first person who starts a
   fresh bot without that setting claims it, so set it when you can.

Only one running bot may poll a given bot token. Stop your PC copy before starting a
cloud copy with the same token, or Telegram will log `Conflict` errors.

---

## 3. Make your encryption key

Run this once on any machine with Python and the `cryptography` package installed:

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Save the output as `CREDENTIAL_ENCRYPTION_KEY`.

- It encrypts broker logins and your MongoDB backups.
- Keep it secret and keep it the same everywhere (PC and cloud).
- If you lose or change it, saved broker credentials and old MongoDB backups cannot
  be decrypted.

---

## 4. Choose where it runs

### Option A — your own computer (simplest, no MongoDB needed)

Requirements: Python 3.10+ (3.11 recommended).

```bash
pip install -r requirements.txt
# optional extras for the Vest browser broker and Playwright charts:
pip install -r requirements-vest.txt
playwright install chromium
```

Make a `.env` file next to `main.py` (copy `.env.example`):

```
TELEGRAM_BOT_TOKEN=your-token-from-BotFather
TELEGRAM_CHAT_ID=your-telegram-numeric-id
CREDENTIAL_ENCRYPTION_KEY=your-fernet-key
STORAGE_PATH=./data/bot.db
```

Optional AI keys go in the same file: `GEMINI_API_KEY`, `GROQ_API_KEY`,
`OPENROUTER_API_KEY`, `NVIDIA_API_KEY`, `TAVILY_API_KEY`, and so on. You can add
any subset. More keys give Nova more fallbacks.

Footprint data (buy/sell volume at each price) is free for all seven markets:

- **Dukascopy (default, no key):** finished hourly bid/ask ticks for NAS100,
  SPX500, US30, XAUUSD, EURUSD, GBPUSD and USDJPY. This is a CFD/spot proxy,
  not CME futures. Each hour is available after it closes.
- **Tickstream free plan (real CME futures, needs a free key):** NQ, ES, YM,
  GC, 6E, 6B and 6J ticks with aggressor side, 15-minute delay and 7-day
  history. Sign up at https://tick-stream.xyz/signup and save the key as
  `TICKSTREAM_API_KEY`. The bot picks it before Dukascopy when the key is set.
- **Databento (optional paid real-time):** set `DATABENTO_API_KEY`; historical
  pulls use credits and live streaming needs a Standard plan.

`FOOTPRINT_SOURCE=dukascopy|tickstream|databento` forces one source.
`FOOTPRINT_LIVE=0` turns the live feed off. `FOOTPRINT_BACKFILL_HOURS`
(default 12) sets the startup backfill depth.

Footprint bars also give the POC (price with the most volume). Two rules
(`CHART_OF_FP_POC_5M_NAS100` on NAS100 and `CHART_OF_FP_POC_15M_FX` on EURUSD)
wait for a close below POC with strong sell flow, then watch every live broker
quote. They read a footprint bar delayed by 3 bars (15 minutes on 5m, 45
minutes on 15m) so a free delayed feed is safe. The bot sells short only when
price touches the POC level inside the next 8 bars. If price does not touch
the level, the level expires and there is no trade.
Armed levels are saved in `poc_watch.json` next to the bot database.
`chart_rules.revalidate()` reports `poc_watch.hits_total`, `expired_total`
and `armed_count`.

Start the bot:

```bash
python main.py
```

Then open your bot in Telegram and send `/start`. Data stays in `./data` on your
computer. Back it up yourself, or set `MONGODB_URI` (section 5).

### Option B — GitHub Actions (free 24/7 in the cloud, no PC needed)

This is how the hosted copy runs. Each job lasts up to 6 hours. The supervisor stops
the bot cleanly after 5h40m, uploads state to MongoDB, and queues the next run. A
6-hour schedule is a fallback if the chain ever breaks.

1. Use **your own** fork/copy of the repo.
2. Add secrets in **Settings → Secrets and variables → Actions → New repository
   secret**:

   | Secret | Required? | What it is |
   | --- | --- | --- |
   | `TELEGRAM_BOT_TOKEN` | Yes | Your bot token from @BotFather |
   | `CREDENTIAL_ENCRYPTION_KEY` | Yes | Your Fernet key |
   | `TELEGRAM_CHAT_ID` | Yes (strongly recommended) | Your Telegram numeric ID; locks the bot to you |
   | `MONGODB_URI` | Yes on Actions | Your own MongoDB Atlas link (section 5). Without it every run starts from zero. |
   | `MAINFRAME_PASSWORD` | Optional | Password for the web dashboard |
   | `GEMINI_API_KEY`, `GROQ_API_KEY`, `OPENROUTER_API_KEY`, `NVIDIA_API_KEY`, `TAVILY_API_KEY`, `CLOUDFARE_*` | Optional AI/search | Your own AI and web-search keys |
   | `TICKSTREAM_API_KEY` | Optional footprint data | Free tickstream.xyz Delayed plan: real CME futures ticks (NQ, ES, YM, GC, 6E, 6B, 6J) with 15-minute delay. Without it the bot uses free Dukascopy ticks for all 7 markets. |
   | `DATABENTO_API_KEY` | Optional footprint data | Real CME futures trades with buy/sell aggressor side from databento.com. Historical uses free signup credits; live streaming needs a Standard plan. Overrides the free sources when set. |
   | `TLBOT_GITHUB_TOKEN` | Optional code push | Your own fine-grained GitHub token for **your** repo with Contents read/write (and Workflows read/write only if you want the bot to edit workflow files) |

   The workflow already sets `GITHUB_REPO` to your own `owner/repo` automatically.
   Never set it to someone else's repo.

3. Open the **Actions** tab, enable workflows if GitHub asks, choose **Live bot**,
   and click **Run workflow**. Leave `run_seconds` empty for a normal 5h40m run.
4. Send `/start` to your bot in Telegram and accept the first-run guide.
5. Later, send `/redeploy` to save state, stop the current run cleanly and make
   GitHub Actions start a fresh run on the latest `main`. No extra setup is needed.
   On Render, Railway, Fly or another host, set `REDEPLOY_HOOK_URL` to that host's
   deploy hook; `/redeploy` calls it and stops the old copy.

6. Deep changes (disabling a setup after backtest or real trades, daily plan
   changes, You pick updates) ask you in Telegram with a reason and Allow/Deny
   buttons by default. Send `/permission on` or say "you got permission" to let
   the bot do them by itself. Send `/permission off` or say "ask me first" to
   make it ask again. `/changes` lists what changed and why; `/revert` (or the
   Revert button on each change note) undoes it.

To stop the cloud bot: cancel the running workflow and disable the workflow (or
delete your secrets). To pause without deleting data, disable the workflow; your
state stays in your MongoDB.

MongoDB is required here because GitHub-hosted runners keep no disk between runs.
The bot refuses to start a cloud run when `MONGODB_URI` is missing, so it cannot
silently lose your settings.

### Option C — Render, Fly.io, Railway, a VPS or a Raspberry Pi

Any always-on host works. Use `render.yaml` or `Dockerfile` as a starting point,
set the environment variables on that host, and mount a persistent disk or set
`MONGODB_URI`. Free plans change often and may need billing now. Do not run two
hosts with the same bot token.

### Host rule: one bot at a time

Use **GitHub Actions as the primary host** and keep a second host only as a
standby fallback. The primary host runs the bot; the fallback stays off.

- Primary: GitHub Actions. It is free for public copies, starts a fresh run on
  the same state, and queues the next run before the 6-hour limit.
- Fallback: a second host (for example Render). Keep it **suspended** and set
  **Auto-Deploy = Off** so a push cannot start it by accident.
- To switch to the fallback: stop or disable the GitHub Actions workflow first,
  then resume the fallback host and deploy the latest `main` by hand.
- To switch back: suspend the fallback host first, then start GitHub Actions.
- Never run both at once. Two copies with the same bot token fight over Telegram
  polling and can place duplicate trades.

---

## 5. MongoDB (optional locally, required for GitHub Actions)

The bot saves its state in MongoDB Atlas through `MONGODB_URI`. If it is not set,
the bot still works on a computer with local files only.

1. Create a free **MongoDB Atlas** account and cluster under your own account.
2. Database Access: add a database user with a strong password.
3. Network Access: allow your host. For GitHub Actions, `0.0.0.0/0` is the simplest
   (the database is still password-protected); restrict it if you know your host's
   IPs.
4. Copy the connection string (`mongodb+srv://user:pass@cluster.../`).
5. Set it as `MONGODB_URI` in `.env` (local) or as a GitHub secret (Actions).
   If the link has no database name, the bot uses `tlbot` (or set `MONGODB_DB`).

What is backed up: `bot.db`, `brain.db`, brain/neural data, Mainframe settings,
Nova memory and chat log, TradingView login, copy-trade and Vest state, and the
Freebuff login backup. Everything is encrypted with `CREDENTIAL_ENCRYPTION_KEY`
before upload. Never use someone else's MongoDB link. Anyone with your link and key
can restore your data.

---

## 6. Secrets and settings reference

| Variable | Required | Notes |
| --- | --- | --- |
| `TELEGRAM_BOT_TOKEN` | Yes | From @BotFather. Keep private. |
| `CREDENTIAL_ENCRYPTION_KEY` | Yes | Fernet key. Same on every host. Never change after saving logins. |
| `TELEGRAM_CHAT_ID` | Strongly recommended | Your Telegram numeric ID. Locks the bot to you and lets owner-only code tools run. |
| `ALLOWED_USER_IDS` | Optional | Comma list of extra Telegram IDs. They share this bot's memory, settings and code. For separate memory, they need their own copy. |
| `MONGODB_URI` | Cloud only | Your own Atlas link. Required on GitHub Actions. |
| `MONGODB_DB` / `MONGODB_COLLECTION` | Optional | Override the database/collection names (default `tlbot` / `bot_files`). |
| `MAINFRAME_PASSWORD` | Optional | Web dashboard login. Set a strong password before exposing the host. |
| `PUBLIC_URL` | For web Mainframe | Public HTTPS address of the bot's web server. Render web services get `RENDER_EXTERNAL_URL` automatically. GitHub Actions has no public web address. |
| `GITHUB_REPO` | For code push | `your-name/your-repo`. In Actions it is set to your repo automatically. There is no default; it must be your own repo. |
| `GITHUB_TOKEN` / `TLBOT_GITHUB_TOKEN` | Optional | Your own token for your own repo. Local uses `GITHUB_TOKEN`; the Actions workflow reads the secret `TLBOT_GITHUB_TOKEN`. |
| `REDEPLOY_HOOK_URL` | Optional | Deploy hook for `/redeploy` on Render/Railway/Fly and other hosts (Render: Settings → Deploy Hook). GitHub Actions needs no hook. |
| `GEMINI_API_KEY`, `GROQ_API_KEY`, `OPENROUTER_API_KEY`, `NVIDIA_API_KEY` | Optional | Nova's AI providers. Use your own keys. |
| `TAVILY_API_KEY`, `CLOUDFARE_*` | Optional | Web search and Cloudflare Workers AI. Use your own keys. |
| `TICKSTREAM_API_KEY` | Optional footprint data | Free tickstream.xyz Delayed plan: real CME futures ticks for NAS100 (NQ), SPX500 (ES), US30 (YM), XAUUSD (GC), EURUSD (6E), GBPUSD (6B) and USDJPY (6J). 15-minute delay, 7-day history. |
| `DATABENTO_API_KEY` | Optional footprint data | Real CME trade tape for all seven markets. Historical pulls use pay-as-you-go credits; live feed needs a Databento Standard plan. |
| `FOOTPRINT_SOURCE` | Optional | `auto` (default) picks Databento if its key is set, else tickstream if its key is set, else Dukascopy. Set `dukascopy`, `tickstream` or `databento` to force one. Dukascopy needs no key. |
| `FOOTPRINT_BACKFILL_HOURS` | Optional | Hours of footprint history loaded at live-feed start (default 12). |
| `FOOTPRINT_LIVE` | Optional | `1` (default) starts the live footprint feed for the selected source (Dukascopy needs no key). Set `0` to turn it off. |
| `NOVA_BRIDGE_URL`, `NOVA_BRIDGE_TOKEN` | Optional | Connect your own Nova bridge on your PC. Set URL to `off` to disable. |
| `BOT_SELF_STOP_SECONDS` | Cloud only | Set automatically by the Actions supervisor; do not set by hand. |

Never commit `.env` or paste keys into chat, screenshots or strategy text. If a key
leaks, rotate it in the provider's dashboard.

---

## 7. First start in Telegram

To open the **Web Mainframe**, send `/web` in Telegram. On GitHub Actions the bot
starts a free Cloudflare quick tunnel automatically and gives you a fresh HTTPS
link. The link changes when the bot restarts; send `/web` again for the new one.
Wait about 20 seconds after a new run starts if it says the link is starting.
Set `MAINFRAME_TUNNEL=off` to disable the free tunnel. On Render or your own
server, set `PUBLIC_URL` to the public HTTPS address (Render provides
`RENDER_EXTERNAL_URL` automatically). Set `MAINFRAME_PASSWORD` before exposing
the Web Mainframe.

1. Send `/start` to your bot.
2. Read the **risk disclosure** and tap **I understand — show setup**.
3. Read the short setup guide. Then:
   - Connect a **paper or demo** account: `/setbroker crypto_paper` →
     `/setcreds crypto_paper` → `/accounts` → `/setaccount <id>` (or use the
     📂 Accounts menu).
   - Run the **You pick** survey: `/youpick`. It asks 5 questions and sets up
     setups, symbols, risk, daily stops and slots. It updates once a day.
   - Or set things yourself with `/allout`, `/risk`, `/setmode`, `/settargets`,
     `/settrailing`, `/timezone`.
4. Press `/run` (or ▶️ Run). A LIVE account asks you to confirm first. Watch it
   with `/dashboard` and `/status`. `/stop` stops new trades.
5. Talk to Nova by typing a message or using `/ask`. `/memory` shows what Nova
   remembers; it is private to your copy. `/help` lists every command.

`/run` stays locked until the disclosure is accepted. Existing installations that
upgrade do not see onboarding again and keep their saved accounts, rules and memory.

---

## 8. Your data and privacy

- Each copy stores its data in `./data` on its own host: `bot.db`, `brain.db`,
  `ronin_memory.json`, `ronin_chat_log.json`, `neural_weights.json`,
  `mainframe.json`, `copy_state.json`, `vest_selectors.json`, and the Freebuff
  login folder if you use `/freebuff`.
- These files, `.env`, and your MongoDB data are not in the repo. `SETUP.md` and
  the repo contain no personal memory, tokens or chats.
- Only the allowed Telegram ID(s) can use the bot. A first-run fresh copy is claimed
  by the first person who messages it, so set `TELEGRAM_CHAT_ID` to your own ID.
- A helper added via `ALLOWED_USER_IDS` shares this bot's memory and code. For
  separate memory, the helper must run their own copy with their own bot token,
  encryption key and database.
- To delete your data: stop the bot/cloud workflow, delete the `./data` folder, and
  delete the documents in your MongoDB collection (or delete the cluster).
- Leaked or old keys: rotate the bot token with @BotFather, make a new Fernet key
  (old saved logins and backups then cannot be read), and revoke old GitHub,
  MongoDB, AI and broker credentials.

---

## 9. Making changes safely

- Change strategies, settings or code in **your own copy**. It cannot affect anyone
  else's bot, memory or accounts.
- Ask Nova to change code with `/code`, `/fix` or `/freebuff`. Changes are staged
  and wait for your approval. `/sh` runs shell commands in a copy of the repo on
  your host — read each command before you approve it.
- Code push features need your own `GITHUB_TOKEN` and `GITHUB_REPO`; without them
  they stop with a clear message instead of pushing anywhere.
- To take updates from the original repo later, add it as an `upstream` remote and
  merge only what you want. Your changes stay in your copy unless you push them to
  your own repo.

---

## 10. Quick troubleshooting

- **`Telegram Conflict` / `terminated by other getUpdates`** — two bots are polling
  the same token. Stop the other copy (PC, old deploy or another host).
- **`Missing TELEGRAM_BOT_TOKEN` or `CREDENTIAL_ENCRYPTION_KEY`** — add them to
  `.env` locally or to your host/secrets.
- **`Invalid CREDENTIAL_ENCRYPTION_KEY`** — use the exact 44-character Fernet key.
- **Bot says "This is a private bot"** — your Telegram ID is not allowed. Set
  `TELEGRAM_CHAT_ID` (or `ALLOWED_USER_IDS`) to your ID and restart.
- **`Not authorized` on `/fix`, `/code`, `/sh`, `/freebuff`** — set
  `TELEGRAM_CHAT_ID` to your Telegram ID; those tools are owner-only.
- **Cloud run resets every time** — `MONGODB_URI` is not set or unreachable.
- **GitHub push fails** — check `GITHUB_REPO` is your own repo and your token has
  Contents read/write.
- **No Telegram messages** — check the token in @BotFather is still valid and the
  host can reach `api.telegram.org`.

---

**Use at your own risk. Research only, not financial advice. No guarantees.**
