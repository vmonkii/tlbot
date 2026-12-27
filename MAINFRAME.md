# Mainframe (web UI + local LLM + learning)

Runs inside `python -u main.py` (same process as the Telegram bot). Render: **Web Service**, start cmd `python -u main.py`.

## Render env (add)
| var | what |
|---|---|
| `GEMINI_API_KEY` | existing. Ladder tries the strongest model first (3.8 → 3.7 → 3.6 → 3.5 Flash; smart tier tries 3.1 Pro first), skips any your key can't use, then 2.5 / OpenRouter. Pin one with `ULTRON_MODEL` / `ULTRON_SMART_MODEL` |
| `PUBLIC_URL` | `https://<app>.onrender.com` (Render sets `RENDER_EXTERNAL_URL` itself, so optional) |
| `MAINFRAME_USER_ID` | your Telegram id (locks `/web` to you) |
| `MAINFRAME_RELAY_TOKEN` | long random string, enables PC relay |
| `MAINFRAME_PASSWORD` | optional password login for the browser |

## Use
- Telegram: `/web` or dashboard **🌐 Open Mainframe** -> opens the browser already logged in (link valid 15 min).
- Home screen = brain cloud + chat + mic + voice. Sidebar: PNL, BRAIN (setups, sessions, self-learned lessons), MODELS.
- Self keep-alive ping to `/mf/health` every 3 min on its own thread (`RENDER_EXTERNAL_URL`, `RENDER_EXTERNAL_HOSTNAME`, `PUBLIC_URL`, or `KEEPALIVE_URL`) so Render free tier doesn't sleep. Set `KEEPALIVE_SECONDS` to change the interval (30–600). Logs show `Keepalive OK via ...` or a failure warning.

## Local / abliterated models from your PC
1. Serve the model with anything OpenAI-compatible: Ollama (`ollama create` from a GGUF), LM Studio, or `llama-server -m model.gguf`.
2. On the PC: set `MAINFRAME_URL`, `MAINFRAME_RELAY_TOKEN`, optional `LOCAL_LLM_URL`, run `python local_agent.py`.
3. Web -> MODELS -> "MY PC FIRST". PC off = automatic fallback to Gemini. (Alternative: tunnel + paste URL there.)

## Learning
Trade stats / setup ranking are free (no LLM). One cheap LLM call per ~6h and only after 5+ new closed trades writes
"EDGE LESSON" notes into the advisor's memory, so Telegram chat and web chat both use them. Trade gating still belongs
to the existing Brain (risk multipliers, session skips); nothing in the engine was modified.

Web chat never executes commands; suggested commands are shown for you to run in Telegram.
