from __future__ import annotations

import glob
import json
import os
import re
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from bot.brain import Brain
from bot.engine import EngineManager

PRIMARY_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
FALLBACK_MODEL = "gemini-3.5-flash-lite"

CODE_KEYWORDS = (
    "code", "file", "bug", "error", "fix", "logic", "threshold", "gate",
    "indicator", "strategy", "broker", "tradovate", "tradelocker", "function",
    "py", "skip", "parameter", "setting", "config", "command", "help",
    "change", "set", "switch", "turn", "enable", "disable", "start", "stop",
    "add", "remove", "symbol", "rr", "fee", "tf", "timeframe", "setup", "activate",
)

ACTION_KEYWORDS = (
    "change", "set", "switch", "update", "turn on", "turn off", "enable",
    "disable", "start", "stop", "pause", "resume", "put", "make", "use",
    "add", "remove", "allow", "activate", "symbol", "pair", "risk", "lot",
    "lots", "size", "timeframe", "tf", "rr", "fee", "setup", "demo",
)

BLOCKED_EXACT = ("/live", "/allout", "/delete", "/logout", "/reset")


def _needs_code(question: str) -> bool:
    q = question.lower()
    return any(word in q for word in CODE_KEYWORDS)


def _wants_action(question: str) -> bool:
    q = question.lower()
    return any(word in q for word in ACTION_KEYWORDS)


def _collect_repo_files(repo_root: str = ".", max_chars: int = 90_000) -> str:
    chunks: list[str] = []
    total = 0
    seen: set[str] = set()

    for raw_path in sorted(glob.glob(os.path.join(repo_root, "**", "*.py"), recursive=True)):
        norm = os.path.normpath(raw_path)
        if norm in seen:
            continue
        seen.add(norm)
        if any(part in norm.split(os.sep) for part in (".git", "__pycache__", "venv", ".venv", "data")):
            continue
        try:
            text = Path(norm).read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        block = f"\n\t=== FILE: {norm} ===\n{text}\n"
        if total + len(block) > max_chars:
            break
        chunks.append(block)
        total += len(block)
    return "".join(chunks)


def _build_trading_context(user_id: int, manager: EngineManager) -> str:
    snap = manager.status(user_id)
    brain = Brain.for_store(manager._store)

    exported = brain.export_user(user_id)
    recent_trades = brain.trades(user_id, since_id=0)[-25:]
    leaderboard = brain.leaderboard(user_id, limit=10)
    sessions = brain.session_report(user_id)

    payload: dict[str, Any] = {
        "live_snapshot": snap.__dict__,
        "summary_and_arms": exported,
        "top_arms_leaderboard": leaderboard,
        "utc_session_report": sessions,
        "last_25_closed_trades": recent_trades,
    }
    return json.dumps(payload, indent=2, default=str)


def _call_gemini(model: str, api_key: str, prompt: str) -> str:
    host = "generativelanguage.googleapis.com"
    url = f"https://{host}/v1beta/models/{model}:generateContent?key={api_key}"
    body = json.dumps({
	"contents": [{"parts": [{"text": prompt}]}],
	"generationConfig": {"temperature": 0.2},
    }).encode("utf-8")

    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=45) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    candidates = data.get("candidates") or []
    if not candidates:
        return "Gemini returned an empty response."
    parts = candidates[0].get("content", {}).get("parts") or []
    return "".join(p.get("text", "") for p in parts).strip() or "No answer text returned."


def parse_actions(raw_reply: str) -> tuple[str, list[str]]:
    match = re.search(r"<BOT_ACTIONS>\s*(\[.*?\])\s*</BOT_ACTIONS>", raw_reply, re.DOTALL)
    if not match:
        return raw_reply.strip(), []

    clean_text = re.sub(r"<BOT_ACTIONS>.*?</BOT_ACTIONS>", "", raw_reply, flags=re.DOTALL).strip()
    try:
        cmds = json.loads(match.group(1))
    except Exception:
        return clean_text, []

    safe_cmds: list[str] = []
    if isinstance(cmds, list):
        for item in cmds:
            if not isinstance(item, str):
                continue
            cmd = item.strip()
            if not cmd.startswith("/"):
                continue
            first_word = cmd.split()[0].lower()
            if first_word in BLOCKED_EXACT:
                continue
            safe_cmds.append(cmd)
    return clean_text, safe_cmds


def ask_bot_ai(user_id: int, question: str, manager: EngineManager) -> tuple[str, list[str]]:
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        return "GEMINI_API_KEY is not set in Render Environment Variables.", []

    stats_json = _build_trading_context(user_id, manager)
    include_code = _needs_code(question) or _wants_action(question)
    code_section = (
        f"\n--- DEPLOYED GITHUB CODEBASE ---\n{_collect_repo_files('.')}\n"
        if include_code
        else "\n(Source code omitted to save tokens; mention 'code', 'strategy', or a setting to inspect .py files.)\n"
    )

    action_instructions = ""
    if _wants_action(question):
        action_instructions = (
            "\nACTION EXECUTION CAPABB�ITY:\n"
            "- When the user asks to change settings, symbols, RR, fees, timeframes, setups, or start/stop the bot, "
            "inspect `bot/telegram_app.py` to find the exact slash-command names and argument formats supported by this bot.\n"
            "- Append a single JSON list of exact slash commands at the very end of your response wrapped in "
            "<BOT_ACTIONS>[\"/cmd arg1\", \"/cmd2 arg2\"]</BOT_ACTIONS>.\n"
            "- Put /start or /run LAST if the user asks to activate/start the bot after changing settings.\n"
            "- NEVER include /live or /allout in <BOT_ACTIONS>.\n"
            "- If the user is only asking a question and NOT requesting changes, do NOT output <BOT_ACTIONS>.\n"
        )

    prompt = (
        "You are an expert quantitative trading assistant embedded inside a live Telegram trading bot. "
        "Analyze the user's live SQLITE trade ledger (wins, losses, net R-multiples, fees, skip reasons, and strategy stats) "
        "and deployed source code when provided.\n\n"
        "Rules:\n"
        "- Answer directly, concisely, and honestly using exact numbers from the trade data.\n"
        "- Distinguish between simulated/paper trades (is_paper=1, executed=0) and real demo/live broker fills (executed=1).\n"
        "- Keep replies crisp and scannable for Telegram.\n"
        f"{action_instructions}\n"
        f"--- LIVE STATUS & TRADE LEDGER (WINS/LOSSES) ---\n{stats_json}\n"
        f"{code_section}\n"
        f"--- USER QUESTION ---\n{question}"
    )

    try:
        raw = _call_gemini(PRIMARY_MODEL, api_key, prompt)
    except urllib.error.HTTPError as exc:
        if exc.code == 429 and PRIMARY_MODEL != FALLBACK_MODEL:
            try:
                raw = _call_gemini(FALLBACK_MODEL, api_key, prompt)
            except Exception as fb_exc:
                return f"Gemini rate-limited on both models: {fb_exc}", []
        else:
            detail = exc.read().decode("utf-8", errors="ignore")[:300]
            return f"Gemini API error ({exc.code}): {detail}", []
    except Exception as exc:
        return f"AI request failed: {exc}", []

    return parse_actions(raw)
