# 🚀 Deploy to Railway (24/7)

Get your bot running 24/7 in the cloud. No laptop required. ~5 minutes start to finish.

---

## 🎯 What you'll need

| Thing | Where to get it | Why |
|---|---|---|
| GitHub account | https://github.com | To host the code |
| Railway account | https://railway.app | To run the bot 24/7 |
| Telegram bot token | @BotFather on Telegram | Bot identity |
| Encryption key | `python generate_key.py` (or one-liner below) | Encrypts saved creds |

Railway gives you **$5 of free monthly credit** (~500 hours). This bot uses tiny resources (~50MB RAM), so it runs the entire month on the free tier.

---

## ⚡ Quick Deploy (5 steps)

### 1. Push the code to GitHub

```bash
cd telegram-tradovate-bot
git init
git add .
git commit -m "Initial deploy"
git branch -M main

# Create an empty repo on GitHub, then:
git remote add origin https://github.com/YOUR_USERNAME/telegram-tradovate-bot.git
git push -u origin main
```

> ⚠️ **NEVER commit your `.env` file.** It's already in `.gitignore` — verify with `git status` before pushing.

### 2. Generate your encryption key

```bash
python generate_key.py
```
Or one-liner:
```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```
Copy the output. Save it somewhere safe (1Password / Bitwarden). **You can't recover saved broker credentials if you lose this key.**

### 3. Create Railway project

1. Go to https://railway.app
2. **New Project** → **Deploy from GitHub repo** → pick your repo
3. Railway auto-detects the `Dockerfile` and starts building

### 4. Add environment variables

In Railway dashboard → your service → **Variables** tab → add these:

| Name | Value |
|---|---|
| `TELEGRAM_BOT_TOKEN` | Token from @BotFather |
| `CREDENTIAL_ENCRYPTION_KEY` | The key you generated in step 2 |
| `STORAGE_PATH` | `/app/data/bot.db` |

Click **Deploy** after adding.

### 5. Attach a persistent Volume (so your configs survive restarts)

1. Railway dashboard → your service → **Settings** → **Volumes**
2. **New Volume** → Mount path: `/app/data` → 1 GB is plenty
3. Click **Add** → Railway will redeploy with the volume attached

✅ **Done.** Open Telegram, message your bot, send `/start`. It's live 24/7.

---

## 🛡️ Verify it's running

In the Railway dashboard, open your service → **Deployments** → **View Logs**.
You should see:

```
============================================================
Starting Telegram Trading Bot
============================================================
Telegram token verified. Bot identity: YourBotName
Bot is ONLINE. Open Telegram and send /start to your bot.
============================================================
```

If you see `Conflict: terminated by other getUpdates`, you have the bot running somewhere else (your laptop maybe). Stop the other instance — only one process can poll a given token.

---

## 💸 Cost on Railway

Railway charges by RAM × time + egress. This bot's footprint:

| Metric | Usage |
|---|---|
| RAM | ~50 MB |
| CPU | ~0.5% (mostly idle) |
| Network | < 100 MB/month |

**Estimated cost: ~$1-2/month**, well under the $5 free tier. You can run 24/7 indefinitely without ever paying.

---

## 🔄 Updating the bot

```bash
git add .
git commit -m "your change"
git push
```
Railway auto-redeploys on every push to `main`. Your config DB on the volume survives.

---

## 🆘 Troubleshooting

**Build fails with "no Dockerfile"** → make sure `Dockerfile` is in repo root and committed.

**Bot starts but doesn't respond** → check `TELEGRAM_BOT_TOKEN` is correct (no quotes, no spaces).

**`Conflict` error in logs** → another instance is polling. Stop it (local laptop, second Railway service, etc.).

**Config disappears after redeploy** → you didn't attach a Volume at `/app/data`. Re-do step 5.

**Want to use a different host?** The same `Dockerfile` runs on Fly.io, Render, Heroku-style platforms, your own VPS via `docker run`, etc. Just set the same env vars and mount a persistent volume at `/app/data`.

---

## 🐳 Run it locally with Docker (optional)

```bash
docker build -t trading-bot .
docker run -d --name trading-bot \
  -e TELEGRAM_BOT_TOKEN="123:abc" \
  -e CREDENTIAL_ENCRYPTION_KEY="your-key" \
  -e STORAGE_PATH="/app/data/bot.db" \
  -v $(pwd)/data:/app/data \
  trading-bot
docker logs -f trading-bot
```

---

## 🌊 Alternative hosts

If Railway isn't your vibe:

| Host | Free tier | Notes |
|---|---|---|
| **Fly.io** | 3 small VMs free | Use `fly launch` — picks up the Dockerfile automatically |
| **Render** | 750 hr/mo free for background workers | Pick "Background Worker" → connect repo → uses Dockerfile |
| **Hetzner / DigitalOcean / Vultr** | $4-6/mo VPS | `docker run` with restart policy — most control |
| **Your own server / Raspberry Pi** | Free if you own it | Same Docker command as above |

All of them use the same `Dockerfile` and env vars. Pick whichever feels right, soldier. ⚔️
