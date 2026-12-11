from __future__ import annotations

import glob
import json
import os
import random
import re
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from bot.brain import Brain
from bot.engine import EngineManager

PRIMARY_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
FALLBACK_MODEL = "gemini-3.5-flash-lite"
MEMORY_DIR = Path(os.getenv("STORAGE_PATH", "/app/data"))

SAMURAI_QUOTES = [
    "\u2694\ufe0f *Lil Ronin:* \"The sword stays sheathed until the setup is clean. Don't force a trade out of boredom.\"",
    "\u2694\ufe0f *Lil Ronin:* \"A small cut on a stop-loss heals in a day; moving your stop loses the whole war.\"",
    "\u2694\ufe0f *Lil Ronin:* \"Patience is the sharpest blade on the chart. Let price come to your level, homie.\"",
    "\u2694\ufe0f *Lil Ronin:* \"Protect your capital first - even the greatest samurai cannot fight with a broken sword.\"",
    "\u2694\ufe0f *Lil Ronin:* \"Two clean A+ setups beat ten impulsive clicks. How's your headspace today?\"",
    "\u2694\ufe0f *Lil Ronin:* \"Once the target is hit, walk away from the battlefield with your profits intact.\"",
]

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


def _memory_path(user_id: int) -> Path:
    base = MEMORY_DIR.parent if MEMORY_DIR.suffix else MEMORY_DIR
    base.mkdir(parents=True, exist_ok=True)
    return base / f"samurai_mem_{user_id}.json"


def load_memory(user_id: int) -> dict[str, Any]:
    path = _memory_path(user_id)
    if not path.exists():
        return {"notes": [], "recent_chats": [], "chat_id": user_id}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {"notes": [], "recent_chats": [], "chat_id": user_id}


def save_memory(user_id: int, mem: dict[str, Any]) -> None:
    path = _memory_path(user_id)
    try:
        path.write_text(json.dumps(mem, indent=2), encoding="utf-8")
    except Exception:
        pass


def get_random_samurai_quote() -> str:
    return random.choice(SAMURAI_QUOTES)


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
        block = f"\n=== FILE: {norm} ===\n{text}\n"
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
        "generationConfig": {"temperature": 0.3},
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


def parse_reply_tags(raw_reply: str) -> tuple[str, list[str], list[str]]:
    actions: list[str] = []
    new_notes: list[str] = []

    act_match = re.search(r"<BOT_ACTIONS>\s*(\[.*?\])\s*</BOT_ACTIONS>", raw_reply, re.DOTALL)
    if act_match:
        try:
            cmds = json.loads(act_match.group(1))
            if isinstance(cmds, list):
                for item in cmds:
                    if isinstance(item, str):
                        cmd = item.strip()
                        if cmd.startswith("/") and cmd.lower() not in BLOCKED_EXACT:
                            actions.append(cmd)
        except Exception:
            pass

    mem_match = re.search(r"<LEARN_MEMORY>\s*(\[.*?\])\s*</LEARN_MEMORY>", raw_reply, re.DOTALL)
    if mem_match:
        try:
            notes = json.loads(mem_match.group(1))
            if isinstance(notes, list):
                new_notes = [str(n).strip() for n in notes if str(n).strip()]
        except Exception:
            pass

    clean = re.sub(r"<BOT_ACTIONS>.*?</BOT_ACTIONS>", "", raw_reply, flags=re.DOTALL)
    clean = re.sub(r"<LEARN_MEMORY>.*?</LEARN_MEMORY>", "", clean, flags=re.DOTALL).strip()
    return clean, actions, new_notes


def ask_bot_ai(user_id: int, question: str, manager: EngineManager, chat_id: int | None = None) -> tuple[str, list[str]]:
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        return "GEMINI_API_KEY is not set in Render Environment Variables.", []

    mem = load_memory(user_id)
    if chat_id:
        mem["chat_id"] = chat_id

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
            "\nACTION EXECUTION CAPABILITY:\n"
            "- When the user asks to change settings, symbols, RR, fees, timeframes, setups, or start/stop the bot, "
            "inspect `bot/telegram_app.py` to find the exact slash-command names and argument formats supported by this bot.\n"
            "- Append a single JSON list of exact slash commands wrapped in "
            "<BOT_ACTIONS>[\"/cmd arg1\", \"/cmd2 arg2\"]</BOT_ACTIONS>.\n"
            "- Put /run LAST (not /start) when the user asks to activate/start the trading engine after changing settings.\n"
            "- NEVER include bare /live or /allout in <BOT_ACTIONS>.\n"
        )

    prompt = (
        "You are 'Lil Ronin', a tiny loyal samurai homie and sharp quantitative trading partner inside the user's Telegram bot. "
        "Keep a chill, supportive, disciplined samurai-homie vibe (brief, sharp, loyal, zero fluff) while backing everything with exact numbers.\n\n"
        "MEMORY & LEARNING:\n"
        "- Review your saved memory notes and recent conversation history below so you remember the user's preferences, style, and past choices.\n"
        "- If the user shares a new preference, trading rule, favorite pair, or asks you to remember something, append a short JSON list of facts to save inside "
        "<LEARN_MEMORY>[\"Prefers RR around 2\", \"Likes XAUUSD, SPX500, NAS100\"]</LEARN_MEMORY> (omit if nothing new to learn).\n"
        f"{action_instructions}\n"
        f"--- YOUR SAVED MEMORY ABOUT THE USER ---\n{json.dumps(mem, indent=2)}\n\n"
        f"--- LIVE STATUS & TRADE LEDGER (WINS/LOSSES) ---\n{stats_json}\n"
        f"{code_section}\n"
        f"--- USER MESSAGE ---\n{question}"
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

    clean_reply, actions, new_notes = parse_reply_tags(raw)

    notes_list = mem.setdefault("notes", [])
    for note in new_notes:
        if note not in notes_list:
            notes_list.append(note)
    mem["notes"] = notes_list[-30:]

    history = mem.setdefault("recent_chats", [])
    history.append({
        "ts": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "user": question[:300],
        "ronin": clean_reply[:400],
    })
    mem["recent_chats"] = history[-10:]
    save_memory(user_id, mem)

    return clean_reply, actions
