"""Shared chat memory for Nova on Telegram and the web Mainframe.

The log lives in ronin_chat_log.json (encrypted backup via cloud_store) so
messages survive restarts and both channels see the same conversation.
Older messages that match the current question are recalled by keyword so a
chat from earlier is still available later.
"""
from __future__ import annotations

import json
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_LOCK = threading.RLock()
MAX_ENTRIES = 400
_REDACTIONS = (
    (re.compile(r"(/setcreds\s+\w+\s+\S+\s+)\S+", re.I), r"\1***"),
    (re.compile(r"(/tvlogin\s+\S+\s+).*", re.I), r"\1***"),
    (re.compile(r"(/tvcookie\s+).*", re.I), r"\1***"),
    (re.compile(r"((?:password|passwd|token|api[_-]?key)\s*[=:]\s*)\S+", re.I), r"\1***"),
)


def _storage_dir() -> Path:
    raw = os.getenv("STORAGE_PATH", "").strip()
    base = Path(raw).parent if (raw and Path(raw).suffix) else (Path(raw) if raw else Path("data"))
    base.mkdir(parents=True, exist_ok=True)
    return base


def chat_log_path() -> Path:
    return _storage_dir() / "ronin_chat_log.json"


def _clean(text: Any) -> str:
    clean = str(text or "").strip()
    for pattern, repl in _REDACTIONS:
        clean = pattern.sub(repl, clean)
    return clean[:2500]


def load() -> list[dict[str, Any]]:
    try:
        path = chat_log_path()
        if not path.exists():
            return []
        items = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - memory must never break chat
        return []
    if not isinstance(items, list):
        return []
    return [x for x in items if isinstance(x, dict) and x.get("text")]


def append(role: str, text: Any, *, uid: Any = None, source: str = "") -> None:
    clean = _clean(text)
    if not clean:
        return
    role_key = str(role or "USER").upper()
    if role_key in ("ASSISTANT", "AI", "BOT"):
        role_key = "NOVA"
    elif role_key not in ("USER", "NOVA", "SYSTEM"):
        role_key = "USER"
    with _LOCK:
        items = load()
        if role_key == "USER" and items:
            last = items[-1]
            if str(last.get("role") or "").upper() == "USER" and str(last.get("text") or "").strip() == clean:
                return  # same message logged twice by two Telegram paths
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        items.append({"ts": ts, "role": role_key, "text": clean, "uid": uid, "source": source})
        items = items[-MAX_ENTRIES:]
        try:
            path = chat_log_path()
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(items, indent=2, ensure_ascii=False), encoding="utf-8")
            tmp.replace(path)
        except Exception:  # noqa: BLE001
            return
    try:
        from bot import cloud_store
        cloud_store.request_sync()
    except Exception:  # noqa: BLE001 - backup must never break memory saving
        pass


def _tokens(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]{3,}", (text or "").lower()))


def recall(query: str, docs: list[str], k: int = 6) -> list[str]:
    """Rank older lines by keyword overlap with the question."""
    docs = [d for d in docs if d and d.strip()]
    if not docs:
        return []
    toks = [_tokens(d) for d in docs]
    q = _tokens(query)
    scored: list[tuple[float, int, str]] = []
    for idx, (doc, words) in enumerate(zip(docs, toks)):
        overlap = q & words
        if overlap:
            score = len(overlap) / ((len(words) + 1) ** 0.5)
            scored.append((score, idx, doc))
    scored.sort(key=lambda x: (-x[0], -x[1]))
    picked = sorted(scored[:k], key=lambda x: x[1])
    return [doc for _, _, doc in picked]


def recall_lines(query: str, docs: list[str], k: int = 6) -> list[str]:
    return recall(query, docs, k)


def _entry_line(item: dict[str, Any]) -> str:
    raw_role = str(item.get("role") or "").upper()
    role = "You" if raw_role == "USER" else ("System" if raw_role == "SYSTEM" else "Nova")
    return f"[{item.get('ts', '')}] {role}: {item.get('text', '')}"


def history_text(limit: int = 30) -> str:
    items = load()
    return "\n".join(_entry_line(x) for x in items[-max(1, limit):])


def history_for_prompt(question: str = "", *, uid: Any = None, recent: int = 14,
                       relevant: int = 6, max_chars: int = 4200) -> str:
    """Recent messages plus older messages relevant to the question."""
    items = load()
    if uid is not None:
        items = [x for x in items if x.get("uid") in (None, uid)]
    if not items:
        return ""
    recent_n = max(1, recent)
    cut = max(0, len(items) - recent_n)
    recent_items = list(enumerate(items[cut:], start=cut))
    older = items[:cut]
    chosen: dict[int, dict[str, Any]] = {idx: it for idx, it in recent_items}
    if older and question:
        scored: list[tuple[float, int, dict[str, Any]]] = []
        q = _tokens(question)
        seen_old: set[tuple[str, str]] = set()
        for idx, it in enumerate(older):
            # Repeated stock replies must not crowd out the earlier messages that matter.
            old_key = (str(it.get("role") or "").upper(), str(it.get("text") or "").strip())
            if old_key in seen_old:
                continue
            seen_old.add(old_key)
            words = _tokens(str(it.get("text") or ""))
            overlap = q & words
            if overlap:
                scored.append((len(overlap) / ((len(words) + 1) ** 0.5), idx, it))
        scored.sort(key=lambda x: (-x[0], -x[1]))
        for _score, idx, it in sorted(scored[:max(1, relevant)], key=lambda x: x[1]):
            chosen[idx] = it
    lines = [_entry_line(chosen[idx]) for idx in sorted(chosen)]
    text = "\n".join(lines)
    if len(text) > max_chars:
        text = text[-max_chars:]
    return text


def recent_messages(limit: int = 20) -> list[dict[str, Any]]:
    items = load()[-max(1, limit):]
    out: list[dict[str, Any]] = []
    for it in items:
        role = "user" if str(it.get("role") or "").upper() == "USER" else "nova"
        out.append({"role": role, "text": str(it.get("text") or ""), "ts": str(it.get("ts") or "")})
    return out


def clear() -> None:
    try:
        chat_log_path().unlink()
    except Exception:  # noqa: BLE001
        pass
