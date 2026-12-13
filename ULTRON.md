# 🔴 Ultron — the bot's AI advisor

Ultron and Lil Ronin are now one merged advisor ("Ultron Ronin", rename with `BOT_NAME`).

| Command | What it does |
|---|---|
| *(just type)* | Chat. The brain auto-picks: quick reply, deep reasoning, bull/bear debate, or code — no commands needed. "write/fix/build X" runs the sandboxed coding agent and stages the result (you tap Push). |
| `/think <q>` | Deep reasoning: draft → red-team critique → final answer (smart model, search on). |
| `/debate <idea>` | Bull case, bear case, verdict, plan (entry / invalidation / R:R / risk %). |
| `/code <task>` | Coding agent: reads the repo copy, makes surgical edits / new files, compiles + tests, retries up to 3×, then **stages** the result. You tap Push. |
| `/ultron` | Status card. |

Ultron can also request `/code`, `/think`, `/debate` himself; `/code` always shows a Run/Cancel button first.

## Env (all optional, same GEMINI_API_KEY as before)
- `ULTRON_MODEL` chat model (default `gemini-2.5-flash`), `ULTRON_SMART_MODEL` deep/code model (default `gemini-2.5-pro`).
  Unavailable names fall through the ladder automatically (→ flash → flash-lite → 2.0-flash → OpenRouter).

## Safety
- `/code` never pushes. Test commands are allow-listed (`python3 -m pytest|py_compile|unittest`, `python3 file.py`, `pytest`), no shell operators, and run with all secret env vars stripped.
- Money-moving commands (`/run`, `/live`, `/allout`) only when you ask for them directly in that message.
- Needs `/sh` enabled (shares its GitHub workspace).
