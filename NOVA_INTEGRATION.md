# Nova Prime in tlbot

Nova Prime is now tlbot's main AI assistant. She is tried FIRST for every AI call
(Telegram chat, `/think`, `/debate`, `/code`, Quant Desk, mainframe chat, Nova
council, news ideas, trade review). If Nova is offline, tlbot falls back in order:

```
Nova bridge (your PC) → Free Claude Code (FCC) → cloud model keys → Freebuff coding agent (saved login)
```

Nothing breaks when Nova is not configured: the old providers work as before.

## What was added (additive, no heavy dependencies, fits Render 512 MB)

| Piece | Files | What it does |
| --- | --- | --- |
| One Nova identity + prompt | `bot/nova_identity.py` | Single owner for Nova's name, voice, rules and prompts. Telegram chat/operator, web chat, Nova council, ideas, review, Quant Desk, media answers, vision, coding and self-patch all use this one prompt. Every prompt gets the deep-thinking protocol and matched specialist lenses merged into one answer. |
| Nova bridge provider | `bot/nova_bridge.py`, `bot/llm.py` | OpenAI-compatible PC bridge as first provider with a built-in Nova AI URL: `http://127.0.0.1:8790`. Smart/deep calls use `nova-deep` (deep thinking) first, then other Nova models. Env: `NOVA_AI_URL` / `NOVA_BRIDGE_URL` (set `off` to disable), `NOVA_BRIDGE_TOKEN` (or `NOVA_API_KEY` / `NOVA_AI_KEY`), `NOVA_MODEL`, `NOVA_MODELS`. |
| Nova assistant | `bot/nova.py`, `bot/ultron.py`, `bot/advisor.py` | Main identity is Nova Prime. `/nova` menu, `/swarm <task>` (parallel council), `/ideas [topic]` (world-news research watchlist), `/agents`. Plain Telegram chat and web chat both use the same Nova core; the old duplicate advisor prompt is gone. |
| 91-agent swarm | `bot/nova_roster.py` | 91 lightweight agents in 9 teams: Command, Market Structure, News & Macro, Risk, Strategy, Review, Engineering, Nova Ops (all of Nova's general specialists), Life & Business. Pure data, tiny RAM. |
| Today's trade breakdown | `bot/nova.py`, `bot/mainframe.py` | Closed trades today (UTC): wins/losses, net, fees, profit factor, by setup/market, **What worked**, **What to improve**, verdict + optional AI review. |
| News + investment ideas | `bot/nova.py` | Free RSS feeds (Yahoo Finance, MarketWatch, CNBC, CoinDesk) cached 10 minutes, web search when available. Always labelled "Research only, not financial advice." |
| Nova Mainframe | `webui/mainframe.html`, `webui/desk.html` | Nova theme (violet/cyan), Nova Command Deck, ask/swarm buttons, Today's Trade Breakdown, neuron map canvas, Agent Roster with team tabs, world-news list, provider/fallback stack. Both chat boxes use the same Nova core. Static roster/neuron load once; polls use the light endpoint. |
| API | `bot/mainframe.py` | `GET /mf/api/nova` (add `?light=1` to skip the static roster/neuron graph on polls), `GET /mf/api/nova/roster`, `POST /mf/api/nova/ask`, `POST /mf/api/chat` (same Nova core; login required). `/mf/api/state` also has `nova` and `today_breakdown`. |
| Telegram menu | `bot/telegram_app.py` | Main menu row: `🟣 Nova — AI, ideas & review` and `🌐 Mainframe`. Nova callbacks use the `nova:` prefix. |
| Freebuff login persistence | `bot/cloud_store.py` | The saved Freebuff login backup (`data/freebuff/login-backup`) is now encrypted and stored in MongoDB with the other state (when `MONGODB_URI` + `CREDENTIAL_ENCRYPTION_KEY` are set), then restored after a redeploy. |
| PC bridge server | Nova repo: `nova/openai_bridge.py` | OpenAI-compatible bridge on your PC (`/v1/chat/completions`, `/v1/models`, `/health`). Uses only Nova's cloud model hub (`nova.providers.ask`) — never tools, shell or local files. |

## Telegram commands

- `/nova` — Nova status card + buttons (Today, Ideas, News, Agents, Open Mainframe).
- `/nova today` — today's trade breakdown and what worked / what to improve.
- `/nova ideas [topic]` or `/ideas [topic]` — research watchlist from fresh world news.
- `/nova news` — latest market headlines.
- `/swarm <task>` — Nova picks up to 12 matching agents, runs 3 lenses in parallel, then merges one answer.
- `/nova <question>` — normal Nova chat (same single Nova prompt as plain text chat, with matched agent lenses and deep thinking).
- `/agents` — show the 91-agent roster.
- `/web` — open the Nova Mainframe (also the last row button on the main menu).

## Turn Nova on (PC side)

On the PC, in the Nova folder:

```bat
cd "C:\Users\Gaming PC\Nova"
.\venv\Scripts\python.exe -m nova.openai_bridge
```

- It listens on `http://127.0.0.1:8790` (this is the built-in Nova AI URL in tlbot) and saves the bridge token in `data\openai_bridge.json` (never commit this file; do not share it).
- A bot running on the same PC uses the built-in `http://127.0.0.1:8790` URL. Put the bridge token in tlbot's local `.env` as `NOVA_BRIDGE_TOKEN` (or set `NOVA_BRIDGE_TOKEN` in the environment).
- The bridge uses Nova's existing cloud provider keys in Nova's `.env` (Groq/Gemini/NVIDIA/OpenRouter/Poe). Check with `-m nova.openai_bridge --status`.
- To reach it from Render, open a tunnel to port 8790, for example:
  `cloudflared tunnel --url http://127.0.0.1:8790`
  and copy the public `https://...` URL. Keep the PC awake while you want Nova as the first provider.
- You can also run the bridge on Windows startup via Task Scheduler if you want it always available.

## What to set on Render

In Render → your service → Environment, add:

| Variable | Value | Needed? |
| --- | --- | --- |
| `NOVA_BRIDGE_URL` (or `NOVA_AI_URL`) | `https://<your-tunnel-host>` | For a cloud bot (Render/Fly): use the public tunnel URL so it can reach Nova on your PC. Set `off` to disable Nova. |
| `NOVA_BRIDGE_TOKEN` | token from `Nova/data/openai_bridge.json` | If the bridge is on (same token as the bridge). |
| `NOVA_MODEL` | `nova-prime` (default) or `nova-deep` | Optional. Smart/deep calls use `nova-deep` first automatically; the PC bridge treats both `nova-prime` and `nova-deep` as deep thinking. |
| `TELEGRAM_BOT_TOKEN` | your bot token | Yes (already set). |
| `CREDENTIAL_ENCRYPTION_KEY` | Fernet key | Yes (already set). |
| `GEMINI_API_KEY` / `GROQ_API_KEY` / etc. | at least one cloud key | Fallback when the PC is off. |
| `MAINFRAME_PASSWORD` | password for the web mainframe | Yes, for web login. |
| `PUBLIC_URL` | `https://<your-app>.onrender.com` | For `/web` links and keepalive. |
| `MONGODB_URI` | Atlas URI | To save state **and Freebuff login** across redeploys. |
| `STORAGE_PATH` | `/app/data/bot.db` | Default in the Dockerfile; needed for the data folder. |
| `FREE_CLAUDE_CODE_URL` / `FCC_BASE_URL` | optional | Existing fallback, unchanged. |

Do **not** put any key or token in the GitHub repo. Set them only in Render's Environment panel.

### Memory (512 MB Render limit)

- Every user-facing prompt (Telegram chat, web chat, ideas, review, desk, vision, media, coding) uses the same `nova_identity` deep-thinking protocol and all specialist skills; matched agent lenses merge into one answer.
- Smart/deep calls make one `nova-deep` attempt on the Nova bridge (capped at 75 s) so FCC/cloud fallbacks still get time inside the 150 s answer budget.
- Nova adds only Python stdlib code: no new packages, no new processes, no model loaded on Render.
- The 3-lens swarm uses at most 3 threads; news uses 4 short threads and a 10-minute cache; all caches are tiny.
- The 91 agents are plain text data (about 30 KB) and are not LLM calls by themselves.
- Freebuff still uses `NODE_OPTIONS=--max-old-space-size=192` from the Dockerfile.

### Freebuff login without logging in again

The bot already saves Freebuff's login to `data/freebuff/login-backup` after `/freebuff login`.
This change also encrypts that folder into MongoDB with your other state when `MONGODB_URI` and
`CREDENTIAL_ENCRYPTION_KEY` are set, and restores it after a redeploy.

- After you log in once on Render (`/freebuff login`), the next backup sync (within ~30 s) saves it.
- If you do not use MongoDB, mount a persistent disk at `/app/data` (or set `FREEBUFF_HOME=/app/data/freebuff-home`)
  so the login folder survives redeploys.
- Freebuff is the fallback for **coding tasks** (`/freebuff`, `/code`). Normal chat fallback uses FCC and cloud model keys.
- Check status with `/freebuff` or `/nova` ("Freebuff coding fallback login: saved ✓").

## First run checklist

1. Push to GitHub `main` — Render auto-deploys if Auto-Deploy is on.
2. Open Telegram, send `/nova`. Check the status card.
3. Tap **Open Mainframe** (or `/web`) to open the Nova Mainframe.
4. The built-in Nova AI URL is `http://127.0.0.1:8790`. If the bridge is reachable, the top pill shows `NOVA ONLINE`; otherwise it shows `FALLBACK MODE`. Check the URL with `/nova` ("Nova AI URL: ...").
5. Send `/nova today` to see today's trade breakdown.
6. Send `/ideas` to get a research watchlist from fresh world news (not financial advice).
7. Send `/swarm review my risk, strategy and today's trades` to run the parallel swarm.

## Security notes

- The Nova bridge requires `Authorization: Bearer <token>` for `/v1/*`. `/health` returns only `ok`.
- The bridge calls only Nova's model hub. It exposes no Brain, shell, desktop, file or tool endpoints. The bridge treats `nova-prime` and `nova-deep` as deep thinking and `nova-fast` as fast.
- Never commit `data/openai_bridge.json`, `.env`, or tunnel logs that show tokens.
- Research ideas are research only, not financial advice. No returns are guaranteed.
