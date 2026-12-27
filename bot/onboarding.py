"""First-run onboarding, risk disclosure and setup guide for a new bot.

This is shown ONLY to a brand-new user of a fresh installation. Existing
installations are marked as already onboarded once by
UserConfigStore.migrate_legacy_access(), so an upgrade never resets or nags
the owner, their accounts, their saved rules or their Nova memory.
"""
from __future__ import annotations

SETUP_VERSION = 1
GUIDE_TITLE = "tlbot first-time setup"


def disclosure_text() -> str:
    """Short, plain-language risk disclosure shown before setup."""
    return (
        "👋 <b>Welcome to your own tlbot trading bot</b>\n\n"
        "⚠️ <b>USE AT YOUR OWN RISK</b>\n"
        "• This bot is software only. It is not a broker or an advisor. It is not financial advice.\n"
        "• Trading can lose money fast. No profit is guaranteed. Past results do not promise future results.\n"
        "• You control your account, settings, risk and every order. The bot can place real orders once you start it.\n"
        "• Test with paper or a demo account first. Only risk money you can afford to lose.\n"
        "• Never share your Telegram bot token, encryption key, broker passwords, MongoDB link or GitHub token.\n"
        "• AI answers can be wrong. Check facts, prices and orders before you act.\n"
        "• Third-party services (brokers, AI providers, Freebuff, GitHub, Telegram) have their own terms and may charge fees.\n\n"
        "Tap below to accept and see the full setup guide. If you do not agree, stop the bot now."
    )


def accepted_text() -> str:
    return (
        "✅ <b>Accepted. Use at your own risk.</b>\n"
        "Your first-time setup guide is below. Keep it handy while you set up your account."
    )


def pending_accept_text() -> str:
    return (
        "📖 Read the guide above. When you agree, tap <b>I accept</b>.\n"
        "<b>/run</b> stays locked until you accept. Nothing is connected or running yet."
    )


def ready_text() -> str:
    return (
        "✅ <b>Setup guide complete.</b>\n"
        "Start with the You pick survey or connect a paper/demo account. "
        "Use at your own risk. Not financial advice. No guarantees."
    )


def guide_parts() -> list[str]:
    """The first-run setup guide, split into Telegram-sized messages (HTML)."""
    return [
        (
            "🚀 <b>STEP 1 — CONNECT AN ACCOUNT (START WITH PAPER OR DEMO)</b>\n\n"
            "<b>Paper trading (no real money):</b>\n"
            "1. <code>/setbroker crypto_paper</code>\n"
            "2. <code>/setcreds crypto_paper</code>\n"
            "3. <code>/accounts</code>\n"
            "4. <code>/setaccount &lt;id&gt;</code>\n\n"
            "<b>Broker demo or live:</b>\n"
            "1. <code>/setbroker tradelocker</code> (or <code>tradovate</code>, <code>ninjatrader</code>, <code>vest</code>)\n"
            "2. <code>/setcreds</code> with the login format on your broker's help line (see <code>/help</code>). "
            "Example: <code>/setcreds tradelocker email pass server demo</code>\n"
            "3. <code>/accounts</code>\n"
            "4. <code>/setaccount &lt;id&gt;</code>\n\n"
            "Pick a <b>demo</b> account first. Credentials are stored encrypted with your "
            "<code>CREDENTIAL_ENCRYPTION_KEY</code>. Keep that key safe: if it changes, saved logins cannot be read.\n"
            "The menu button <b>📂 Accounts</b> does the same steps with buttons."
        ),
        (
            "🎯 <b>STEP 2 — PICK A STRATEGY AND RISK</b>\n\n"
            "<b>The easy way: the survey</b>\n"
            "Run <code>/youpick</code> (or tap <b>⚡ AllOut · best setups</b>). It asks 5 questions: "
            "style, monthly goal, loss budget, trades per day and balance. "
            "It then picks setups, symbols, timeframes, risk per trade, daily stops and slots for you, "
            "and reviews the plan once a day.\n\n"
            "<b>Manual controls</b>\n"
            "• <code>/allout</code> — AllOut menu (many setups and markets)\n"
            "• <code>/risk</code> — risk per trade, daily loss stop, max trades, cooldown\n"
            "• <code>/setmode</code>, <code>/settargets</code>, <code>/settrailing</code>, <code>/settrailpreset</code>\n"
            "• <code>/timezone &lt;area&gt;</code> — your local day reset (for example <code>/timezone Europe/London</code>)\n\n"
            "<b>Controls</b>\n"
            "• <code>/run</code> starts auto trading. A LIVE account asks you to confirm first.\n"
            "• <code>/stop</code> stops new trades. Check open positions after a stop.\n"
            "• <code>/dashboard</code>, <code>/status</code>, <code>/today</code>, <code>/pnl</code> show what happened.\n\n"
            "Start with paper or demo. Never start with money you cannot afford to lose."
        ),
        (
            "🧠 <b>STEP 3 — NOVA, MEMORY AND FEATURES</b>\n\n"
            "• <b>Nova</b> — just type a message or use <code>/ask</code>. Nova chats, reasons and uses tools. "
            "<code>/memory</code> shows the facts and rules Nova saved for you.\n"
            "• <b>Your memory is your own</b> — it is saved in this copy's data folder, not in the code repo. "
            "Only your own optional encrypted MongoDB backup can read it with your key.\n"
            "• <b>Quant Desk</b> — <code>/desk</code> runs research roles on strategies and keeps strategy cards.\n"
            "• <b>Charts</b> — <code>/chart</code>, <code>/setups</code>, <code>/alerts</code>. TradingView login is optional.\n"
            "• <b>Copy trading</b> — <code>/copy</code> mirrors orders to other accounts YOU link.\n"
            "• <b>Stocks and options</b> — <code>/invest</code>, <code>/portfolio</code>. Dry-run first with <code>dry</code>.\n"
            "• <b>Web Mainframe</b> — set <code>MAINFRAME_PASSWORD</code>, start the bot, then open your host's web address.\n"
            "• <b>Code tools</b> — <code>/fix</code>, <code>/code</code>, <code>/sh</code>, <code>/freebuff</code>. "
            "They need your own <code>GITHUB_TOKEN</code>, <code>GITHUB_REPO</code>, <code>TELEGRAM_CHAT_ID</code> and an AI key. "
            "Changes are staged and wait for your tap. Freebuff is optional and needs your own login.\n"
            "• <code>/help</code> lists every command."
        ),
        (
            "🔐 <b>YOUR COPY IS ISOLATED</b>\n\n"
            "• Each copy has its own bot token, encryption key, database, Nova memory, saved strategies and code edits.\n"
            "• This bot only answers Telegram IDs that are allowed. On a fresh copy the first user claims it. "
            "Set <code>TELEGRAM_CHAT_ID</code> to your own ID to lock it to you.\n"
            "• Never share your bot token, encryption key, broker logins, MongoDB link or GitHub token. "
            "Anyone with your bot token controls your bot.\n"
            "• A friend who wants their own bot and their own Nova memory needs their own copy "
            "(their own bot token, keys and database). Do not give them your bot token.\n"
            "• If you add a helper to <code>ALLOWED_USER_IDS</code>, that helper uses THIS bot and shares "
            "this copy's memory, settings and code. Use separate copies for separate memory.\n"
            "• Code pushes go only to the repo set in your own <code>GITHUB_REPO</code> with your own token. "
            "Nothing is sent to the original author.\n"
            "• Changes you make (or pull from the original repo) only change your own copy."
        ),
        (
            "💾 <b>OPTIONAL — YOUR OWN MONGODB BACKUP</b>\n\n"
            "The bot works on a computer without MongoDB. Files stay in <code>./data</code> on that machine.\n"
            "GitHub Actions, Render and Fly free instances have no permanent disk. On GitHub Actions a run ends "
            "every 5h40m and the next run starts on a fresh disk, so <b>MONGODB_URI is required there</b> to keep "
            "your settings, trades and memory. It is optional on your own computer.\n\n"
            "<b>Setup (about 5 minutes, free):</b>\n"
            "1. Make a free MongoDB Atlas account and cluster (use your own account).\n"
            "2. Add a database user with a strong password.\n"
            "3. In Network Access allow your host (for GitHub Actions, allow <code>0.0.0.0/0</code> is simplest; "
            "the database is still password-protected).\n"
            "4. Copy your connection string (<code>mongodb+srv://...</code>).\n"
            "5. Save it as <code>MONGODB_URI</code> in <code>.env</code> or as a GitHub Actions secret.\n\n"
            "Use the same <code>CREDENTIAL_ENCRYPTION_KEY</code> everywhere. Backups are encrypted with your key "
            "before upload. If you lose the key, old backups cannot be restored. Never use someone else's MongoDB link. "
            "Full steps are in <code>SETUP.md</code> in your repo."
        ),
        (
            "✅ <b>YOU ARE READY — RULES TO REMEMBER</b>\n\n"
            "• <b>Use at your own risk.</b> Not financial advice. No profit is guaranteed.\n"
            "• Start on paper or demo. Keep size small while you test.\n"
            "• Keep keys, tokens and database links private. Rotate them at once if they ever leak.\n"
            "• Read a code or shell action before you approve it. It runs in your copy or on your host.\n"
            "• Want your own memory, strategies and code? Run your own copy with your own bot token and database.\n"
            "• Your Telegram ID is the lock on this bot. Do not add people you do not trust.\n\n"
            "More help: <code>/help</code>, <code>SETUP.md</code> and <code>README.md</code> in the repo.\n"
            "Now run <code>/youpick</code> or open the menu and connect a demo or paper account."
        ),
    ]


def guide_text() -> str:
    """All guide parts joined (used by docs and tests)."""
    return "\n\n".join(guide_parts())
