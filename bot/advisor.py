from __future__ import annotations

import glob
import json
import os
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from bot.brain import Brain
from bot.engine import EngineManager

PRIMARY_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
FALLBACK_MODEL = "gemini-2.5-flash-lite"

CODE_KEYWORDS = (
    "code", "file", "bug", "error", "fix", "logic", "threshold", "gate",
    "indicator", "strategy", "broker", "tradovate", "tradelocker", "function",
    "py", "skip", "parameter", "setting", "config", "why didn't", "why did it skip",
)


def _needs_code(question: str) -> bool:
    q = question.lower()
    return any(word in q for word in CODE_KEYWORDS)


def _collect_repo_files(repo_root: str = ".", max_chars: int = 90_000) -> str:
    """Read deployed Python files only when the question asks about code or strategy logic."""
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
    """Pull live status, recent trades (wins/losses), and Brain stats fresh on every call."""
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
    url = f"https://googleapis.com{model}:generateContent?key={api_key}"
    body = json.dumps({
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.25},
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


def ask_bot_ai(user_id: int, question: str, manager: EngineManager) -> str:
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        return "GEMINI_API_KEY is not set in Render Environment Variables."

    stats_json = _build_trading_context(user_id, manager)
    include_code = _needs_code(question)
    code_section = (
        f"\n--- DEPLOYED GITHUB CODEBASE ---\n{_collect_repo_files('.')}\n"
        if include_code
        else "\n(Source code omitted to save tokens; include words like 'code', 'strategy', or 'skip' to inspect .py files.)\n"
    )

    prompt = (
        "You are an expert quantitative trading assistant embedded inside a live Telegram trading bot. "
        "Analyze the user's live SQLite trade ledger (wins, losses, net R-multiples, fees, skip reasons, and strategy stats) "
        "and deployed source code when provided.\n\n"
        "Rules:\n"
        "- Answer directly, concisely, and honestly using exact numbers from the trade data.\n"
        "- Distinguish between simulated/paper trades (is_paper=1, executed=0) and real demo/live broker fills (executed=1).\n"
        "- Keep replies crisp and scannable for Telegram.\n\n"
        f"--- LIVE STATUS & TRADE LEDGER (WINS/LOSSES) ---\n{stats_json}\n"
        f"{code_section}\n"
        f"--- USER QUESTION ---\n{question}"
    )

    try:
        return _call_gemini(PRIMARY_MODEL, api_key, prompt)
    except urllib.error.HTTPError as exc:
        if exc.code == 429 and PRIMARY_MODEL != FALLBACK_MODEL:
            try:
                return _call_gemini(FALLBACK_MODEL, api_key, prompt)
            except Exception as fb_exc:
                return f"Gemini rate-limited on both models: {fb_exc}"
        detail = exc.read().decode("utf-8", errors="ignore")[:300]
        return f"Gemini API error ({exc.code}): {detail}"
    except Exception as exc:
        return f"AI request failed: {exc}"

