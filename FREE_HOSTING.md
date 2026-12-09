# 🆓 Run Your Bot 24/7 — Completely Free

No credit card. No monthly bills. Laptop can be closed forever.

This guide shows you **3 free hosting options ranked by ease of use**. Pick one and follow the steps. All of them use the same `Dockerfile` already in this repo.

---

## 🥇 Option 1: Fly.io (RECOMMENDED — easiest, no credit card)

**Why this:** Free tier gives you 3 small always-on VMs. No card needed for the free tier. Stays on 24/7 (doesn't sleep). Perfect for a Telegram bot.

**Cost:** $0 forever (within free tier)

### Steps

**1. Generate your encryption key** (only do this once, save it somewhere safe):
```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

**2. Install flyctl** (Fly's CLI):

macOS / Linux:
```bash
curl -L https://fly.io/install.sh | sh
```

Windows (PowerShell as admin):
```powershell
iwr https://fly.io/install.ps1 -useb | iex
```

**3. Sign up for Fly** (free, no card):
```bash
fly auth signup
```
Follow the browser prompt. Use Google/GitHub OAuth — fastest.

**4. From the bot's folder, launch the app:**
```bash
cd telegram-tradovate-bot
fly launch --no-deploy
```
Answer the prompts:
- **App name:** pick something unique (e.g. `monkii-trade-bot`)
- **Region:** pick closest to you (`iad`=Virginia, `lax`=LA, `lhr`=London, `sin`=Singapore)
- **Postgres?** → No
- **Redis?** → No
- **Deploy now?** → No (we need to set secrets first)

Fly will read the included `fly.toml` and configure everything.

**5. Set your secret env vars:**
```bash
fly secrets set TELEGRAM_BOT_TOKEN="123:abc-your-token"
fly secrets set CREDENTIAL_ENCRYPTION_KEY="your-fernet-key-from-step-1"
```

**6. Create a persistent volume** (so saved broker creds survive restarts):
```bash
fly volumes create bot_data --size 1 --region iad
```
Use the same region you picked in step 4.

**7. Deploy:**
```bash
fly deploy
```

✅ **Done.** The bot is now running 24/7 on Fly.

### Verify it's working
```bash
fly logs            # see live logs (Ctrl+C to exit logs, bot stays running)
fly status          # see machine status
```

Look for `Bot is ONLINE` in the logs. Open Telegram and send `/start` to your bot.

### Common commands
```bash
fly logs              # live logs
fly status            # machine state
fly restart           # restart the bot
fly ssh console       # shell into the running machine
fly deploy            # redeploy after code changes
fly machine stop      # stop the bot (won't auto-restart until fly machine start)
fly machine start     # start it again
```

---

## 🥈 Option 2: Oracle Cloud Always Free (most generous, requires card for ID verification)

**Why this:** Oracle gives you a **forever-free VM** (2 AMD cores or 4 ARM cores, up to 24GB RAM total). It's a real Linux box you SSH into. Much more horsepower than Fly's free tier.

**Cost:** $0 forever. They ask for a card during signup for identity verification but **never charge it** on the Always Free tier.

⚠️ **Catch:** Sign-ups can be slow and they occasionally reject "high-risk" cards. Use a debit card from a major bank for best odds.

### Quick steps

1. Sign up: https://www.oracle.com/cloud/free/
2. Create a "VM.Standard.A1.Flex" instance (ARM, 4 cores, 24GB RAM — all free)
3. Choose **Ubuntu 22.04** as the OS
4. SSH in with the key you downloaded
5. Run:
```bash
# Install Docker
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker $USER
# (log out and back in for the group change)

# Clone your bot
git clone https://github.com/YOUR_USERNAME/telegram-tradovate-bot.git
cd telegram-tradovate-bot

# Build and run with restart policy
docker build -t trading-bot .
docker run -d --name trading-bot --restart unless-stopped \
  -e TELEGRAM_BOT_TOKEN="your-token" \
  -e CREDENTIAL_ENCRYPTION_KEY="your-key" \
  -e STORAGE_PATH="/app/data/bot.db" \
  -v $HOME/bot_data:/app/data \
  trading-bot

# Check it's running
docker logs -f trading-bot
```

The bot will restart automatically if it crashes or the VM reboots. Forever free, forever yours.

---

## 🥉 Option 3: Run on your home computer / Raspberry Pi (zero cloud needed)

**Why this:** If you have an old laptop / desktop / Raspberry Pi sitting around, just run the bot on it. Free electricity if it's already on for other reasons.

**Cost:** $0 + ~$2/month electricity for a low-power device

### Steps (Mac/Linux/Pi)

```bash
# Install Docker Desktop (Mac/Windows) or:
curl -fsSL https://get.docker.com | sudo sh

# Clone or unzip the bot
cd telegram-tradovate-bot

# Build
docker build -t trading-bot .

# Run with auto-restart
docker run -d --name trading-bot --restart unless-stopped \
  -e TELEGRAM_BOT_TOKEN="your-token" \
  -e CREDENTIAL_ENCRYPTION_KEY="your-key" \
  -e STORAGE_PATH="/app/data/bot.db" \
  -v $HOME/bot_data:/app/data \
  trading-bot

docker logs -f trading-bot     # check it's running
```

The bot survives crashes, reboots, and Docker restarts. Just leave the machine on.

### Steps (Windows without Docker)

```cmd
:: Install Python 3.11 from python.org (check "Add to PATH")
cd telegram-tradovate-bot
pip install -r requirements.txt

:: Edit .env with notepad, add your token + key

:: Run it (use NSSM to keep it running like a Windows service)
python main.py
```

For true 24/7 on Windows, use NSSM to make it a service that auto-starts on boot:
```cmd
nssm install TradingBot "C:\Python311\python.exe" "C:\path\to\telegram-tradovate-bot\main.py"
nssm start TradingBot
```

---

## ❌ Options that *sound* free but aren't great

| Service | Why I don't recommend |
|---|---|
| **Heroku free** | Killed in 2022. No more free tier. |
| **Render free worker** | Background workers aren't free anymore. Only web services have a free tier and they sleep after 15min idle — useless for bots. |
| **Railway free** | $5 trial credit only. Runs out in ~3 weeks. Then you have to pay. |
| **Replit free** | Repls go to sleep when nobody's viewing them. Won't run a bot 24/7 without a paid "Always On" upgrade. |
| **AWS / GCP / Azure free tier** | 12 months only, then they bill you. Card required. |
| **PythonAnywhere free** | Restricts outbound HTTP to a whitelist — Telegram + Binance API may not work. |

**Bottom line:** Fly.io free tier or Oracle Cloud Always Free are the only no-bullshit forever-free options for a 24/7 Telegram bot in 2026.

---

## 🎯 My honest recommendation

**Just go with Fly.io.** It takes 5 minutes, no credit card, and it works. Oracle is more powerful but the signup is a pain. Your bot uses 50MB of RAM — you don't need a 24GB VM.

```bash
# The whole thing in 5 commands:
curl -L https://fly.io/install.sh | sh
fly auth signup
fly launch --no-deploy
fly secrets set TELEGRAM_BOT_TOKEN="xxx" CREDENTIAL_ENCRYPTION_KEY="yyy"
fly volumes create bot_data --size 1 --region iad
fly deploy
```

That's it twin. ⚔️
