import json
import os
import random
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
import urllib.request
import urllib.error

DEFAULT_MODELS = [
    os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite",
    "gemini-2.5-flash-lite",
    "gemini-2.0-flash",
]

SAMURAI_QUOTES = [
    "Sharp blade, calm mind. Let the setup come to you.",
    "A ronin never chases a runaway candle—wait for confirmation.",
    "Protect your capital first; profit follows discipline.",
    "Small losses are scratches. Revenge trades are fatal.",
    "Patience in the dojo, precision in the market.",
    "Even the sharpest katana rests in its sheath between strikes.",
    "Observe the trend like wind through bamboo—never fight its root.",
]

MAX_CORE_PROFILE = 15
MAX_WORKING_NOTES = 25


def _storage_dir() -> Path:
    raw = os.getenv("STORAGE_PATH", "").strip()
    if raw:
        p = Path(raw)
        if p.suffix:
            p = p.parent
    else:
        p = Path("storage")
    p.mkdir(parents=True, exist_ok=True)
    return p


def _memory_file() -> Path:
    return _storage_dir() / "ronin_memory.json"


def _default_memory() -> Dict[str, Any]:
    return {
        "core_profile": [
            "User runs the vmonkii/tlbot Telegram trading bot deployed on Render.",
            "User prefers a concise, loyal cartoon samurai advisor persona named Lil Ronin.",
            "User timezone is America/Phoenix (MST, UTC-7).",
            "Never trigger /live or /allout automatically; /run activates trading.",
        ],
        "notes": [],
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }


def load_memory() -> Dict[str, Any]:
    mf = _memory_file()
    if not mf.exists():
        data = _default_memory()
        save_memory(data)
        return data
    try:
        data = json.loads(mf.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return _default_memory()
        data.setdefault("core_profile", _default_memory()["core_profile"])
        data.setdefault("notes", [])
        return data
    except Exception:
        return _default_memory()


def save_memory(mem: Dict[str, Any]) -> None:
    mem["updated_at"] = datetime.now(timezone.utc).isoformat()
    _memory_file().write_text(json.dumps(mem, indent=2, ensure_ascii=False), encoding="utf-8")


def _normalize_text(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def record_learning(
    fact: str,
    category: str = "general",
    importance: int = 2,
    pin_core: bool = False,
) -> Dict[str, Any]:
    fact = (fact or "").strip()
    if not fact:
        return load_memory()

    mem = load_memory()
    core: List[str] = list(mem.get("core_profile", []))
    notes: List[Dict[str, Any]] = list(mem.get("notes", []))
    norm = _normalize_text(fact)
    now_ts = time.time()
    now_iso = datetime.now(timezone.utc).isoformat()

    for idx, c in enumerate(core):
        if _normalize_text(c) == norm or norm in _normalize_text(c):
            core[idx] = fact
            mem["core_profile"] = core[:MAX_CORE_PROFILE]
            save_memory(mem)
            return mem

    if pin_core or importance >= 5:
        if len(core) >= MAX_CORE_PROFILE:
            core.pop(4 if len(core) > 4 else 0)
        core.append(fact)
        mem["core_profile"] = core
        save_memory(mem)
        return mem

    matched = False
    for n in notes:
        n_norm = _normalize_text(str(n.get("text", "")))
        if n_norm == norm or (len(norm) > 12 and (norm in n_norm or n_norm in norm)):
            n["text"] = fact
            n["hits"] = int(n.get("hits", 1)) + 1
            n["importance"] = max(int(n.get("importance", 1)), int(importance))
            n["last_seen"] = now_ts
            n["updated_at"] = now_iso
            if category and category != "general":
                n["category"] = category
            matched = True
            if n["hits"] >= 3 or n["importance"] >= 4:
                notes.remove(n)
                if len(core) >= MAX_CORE_PROFILE:
                    core.pop(4 if len(core) > 4 else 0)
                core.append(fact)
            break

    if not matched:
        notes.append({
            "text": fact,
            "category": category or "general",
            "importance": max(1, min(4, int(importance))),
            "hits": 1,
            "last_seen": now_ts,
            "updated_at": now_iso,
        })

    if len(notes) > MAX_WORKING_NOTES:
        def _retention_score(item: Dict[str, Any]) -> float:
            imp = float(item.get("importance", 1))
            hits = float(item.get("hits", 1))
            age_days = max(0.0, (now_ts - float(item.get("last_seen", now_ts))) / 86400.0)
            return (imp * 3.0) + (hits * 2.5) - (age_days * 0.35)

        notes.sort(key=_retention_score, reverse=True)
        notes = notes[:MAX_WORKING_NOTES]

    mem["core_profile"] = core
    mem["notes"] = notes
    save_memory(mem)
    return mem


def get_random_samurai_quote() -> str:
    return random.choice(SAMURAI_QUOTES)


def _find_json_candidates() -> List[Path]:
    sdir = _storage_dir()
    files: List[Path] = []
    for base in [sdir, Path("storage"), Path("data"), Path(".")]:
        if base.exists() and base.is_dir():
            for p in base.glob("*.json"):
                if p.name != "ronin_memory.json" and p not in files:
                    files.append(p)
    return files


def _extract_trades_from_obj(obj: Any, source_hint: str = "") -> List[Dict[str, Any]]:
    trades: List[Dict[str, Any]] = []
    if isinstance(obj, list):
        for item in obj:
            if isinstance(item, dict) and any(
                k in item for k in ("pnl", "profit", "r_multiple", "result", "outcome", "setup", "strategy", "side", "symbol", "pair")
            ):
                row = dict(item)
                if source_hint and "_source" not in row:
                    row["_source"] = source_hint
                trades.append(row)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if k in ("trades", "history", "closed_trades", "ledger", "records", "outcomes") and isinstance(v, list):
                trades.extend(_extract_trades_from_obj(v, source_hint or k))
            elif isinstance(v, (dict, list)) and k not in ("core_profile", "notes"):
                trades.extend(_extract_trades_from_obj(v, source_hint or str(k)))
    return trades


def collect_all_trades() -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    all_trades: List[Dict[str, Any]] = []
    meta: Dict[str, Any] = {"files": [], "arms": {}, "sessions": {}}
    for p in _find_json_candidates():
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            meta["files"].append(p.name)
            if isinstance(raw, dict):
                if "arms" in raw and isinstance(raw["arms"], dict):
                    meta["arms"].update(raw["arms"])
                if "sessions" in raw and isinstance(raw["sessions"], dict):
                    meta["sessions"].update(raw["sessions"])
            all_trades.extend(_extract_trades_from_obj(raw, p.stem))
        except Exception:
            continue
    return all_trades, meta


def _classify_outcome(t: Dict[str, Any]) -> Tuple[str, float, float]:
    res = str(t.get("result") or t.get("outcome") or t.get("status") or "").lower()
    pnl = 0.0
    for k in ("pnl", "profit", "net_pnl", "realized_pnl"):
        if t.get(k) is not None:
            try:
                pnl = float(t[k])
                break
            except Exception:
                pass
    r_val = 0.0
    for k in ("r_multiple", "r", "net_r", "rr"):
        if t.get(k) is not None:
            try:
                r_val = float(t[k])
                break
            except Exception:
                pass

    if "win" in res or pnl > 0 or r_val > 0:
        return "W", pnl, r_val
    if "loss" in res or "lose" in res or pnl < 0 or r_val < 0:
        return "L", pnl, r_val
    return "BE", pnl, r_val


def format_clean_brain_report() -> str:
    trades, meta = collect_all_trades()
    mem = load_memory()

    lines: List[str] = [
        "🧠 *LIL RONIN — CLEAN BRAIN OVERVIEW*",
        "",
        "*1. What Each Brain Module Does*",
        "• *Brain Ledger:* Logs every closed trade, R-multiple, and PnL.",
        "• *Bandit / Arm Selector:* Weights setups that win and throttles cold setups.",
        "• *Session Tracker:* Tracks performance across Asia, London, and NY hours.",
        "• *Lil Ronin Memory:* Locks core identity/rules & auto-prunes stale notes.",
        "",
    ]

    total = len(trades)
    wins = losses = be = 0
    total_r = 0.0
    total_pnl = 0.0
    by_setup: Dict[str, Dict[str, Any]] = {}
    by_session: Dict[str, Dict[str, Any]] = {}

    for t in trades:
        outcome, pnl, r_val = _classify_outcome(t)
        total_r += r_val
        total_pnl += pnl
        if outcome == "W":
            wins += 1
        elif outcome == "L":
            losses += 1
        else:
            be += 1

        setup = str(
            t.get("setup")
            or t.get("strategy")
            or t.get("arm")
            or t.get("signal_type")
            or t.get("pattern")
            or "Unspecified"
        ).strip()
        mode_raw = str(t.get("mode") or t.get("account") or t.get("_source") or "").lower()
        is_live = "live" in mode_raw or t.get("is_live") is True

        s_rec = by_setup.setdefault(
            setup,
            {"count": 0, "W": 0, "L": 0, "BE": 0, "r": 0.0, "pnl": 0.0, "live": 0, "paper": 0},
        )
        s_rec["count"] += 1
        s_rec[outcome] += 1
        s_rec["r"] += r_val
        s_rec["pnl"] += pnl
        if is_live:
            s_rec["live"] += 1
        else:
            s_rec["paper"] += 1

        sess = str(t.get("session") or t.get("market_session") or "").strip()
        if not sess:
            ts_raw = str(t.get("closed_at") or t.get("timestamp") or t.get("time") or "")
            m = re.search(r"T(\d{2}):", ts_raw)
            if m:
                hr = int(m.group(1))
                if 0 <= hr < 7:
                    sess = "Asia (00-07 UTC)"
                elif 7 <= hr < 13:
                    sess = "London (07-13 UTC)"
                elif 13 <= hr < 22:
                    sess = "NY (13-22 UTC)"
                else:
                    sess = "Reset/Roll (22-24 UTC)"
            else:
                sess = "General"

        sec = by_session.setdefault(sess, {"count": 0, "W": 0, "L": 0, "r": 0.0})
        sec["count"] += 1
        if outcome in ("W", "L"):
            sec[outcome] += 1
        sec["r"] += r_val

    decided = wins + losses
    wr = (wins / decided * 100.0) if decided > 0 else 0.0

    lines.extend([
        "*2. Overall Scoreboard*",
        f"• *Total Trades:* `{total}` ({wins}W / {losses}L / {be}BE)",
        f"• *Win Rate:* `{wr:.1f}%` | *Net R:* `{total_r:+.2f}R` | *Net PnL:* `${total_pnl:+.2f}`",
        "",
        "*3. Trades Per Setup Type*",
    ])

    if not by_setup:
        lines.append("• _No closed setup trades logged yet._")
    else:
        sorted_setups = sorted(by_setup.items(), key=lambda kv: (-kv[1]["count"], -kv[1]["r"]))
        for name, st in sorted_setups:
            d = st["W"] + st["L"]
            swr = (st["W"] / d * 100.0) if d > 0 else 0.0
            lines.append(
                f"• *{name}*: `{st['count']}` trades (`{st['W']}W/{st['L']}L`, `{swr:.0f}%`) | "
                f"`{st['r']:+.2f}R` | Live `{st['live']}` / Paper `{st['paper']}`"
            )

    if meta.get("arms"):
        lines.extend(["", "*4. Active Bandit Arms*"])
        for arm_name, arm_data in list(meta["arms"].items())[:10]:
            if isinstance(arm_data, dict):
                aw = arm_data.get("wins", arm_data.get("alpha", 0))
                al = arm_data.get("losses", arm_data.get("beta", 0))
                lines.append(f"• `{arm_name}` — W/α: `{aw}` | L/β: `{al}`")
            else:
                lines.append(f"• `{arm_name}`: `{arm_data}`")

    if by_session:
        lines.extend(["", "*5. Session Breakdown*"])
        for sname, sc in sorted(by_session.items(), key=lambda kv: -kv[1]["count"]):
            sd = sc["W"] + sc["L"]
            swr = (sc["W"] / sd * 100.0) if sd > 0 else 0.0
            lines.append(f"• *{sname}*: `{sc['count']}` trades (`{sc['W']}W/{sc['L']}L`, `{swr:.0f}%`) | `{sc['r']:+.2f}R`")

    core_cnt = len(mem.get("core_profile", []))
    note_cnt = len(mem.get("notes", []))
    lines.extend([
        "",
        f"🗡️ *Memory Slots:* `{core_cnt}/{MAX_CORE_PROFILE}` Core Locked | `{note_cnt}/{MAX_WORKING_NOTES}` Active Notes",
    ])
    return chr(10).join(lines)


def build_daily_reset_review() -> str:
    trades, _ = collect_all_trades()
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    todays = [
        t for t in trades
        if today_str in str(t.get("closed_at") or t.get("timestamp") or t.get("date") or "")
    ]
    sample = todays if todays else trades[-15:]
    label = f"Today ({today_str} UTC)" if todays else "Recent Trades"

    if not sample:
        return (
            "🗡️ *Lil Ronin — Daily Market Reset Journal (22:05 UTC)*\n"
            "No trades recorded yet for this cycle. Blade stays sharp and ready."
        )

    wins = losses = 0
    net_r = 0.0
    setup_r: Dict[str, float] = {}
    for t in sample:
        out, _, rv = _classify_outcome(t)
        net_r += rv
        if out == "W":
            wins += 1
        elif out == "L":
            losses += 1
        sp = str(t.get("setup") or t.get("strategy") or "Unspecified")
        setup_r[sp] = setup_r.get(sp, 0.0) + rv

    best = max(setup_r.items(), key=lambda x: x[1]) if setup_r else ("None", 0.0)
    worst = min(setup_r.items(), key=lambda x: x[1]) if setup_r else ("None", 0.0)
    return (
        f"🗡️ *Lil Ronin — Daily Reset Review ({label})*\n"
        f"• *Overview:* `{len(sample)}` trades (`{wins}W / {losses}L`) | Net `{net_r:+.2f}R`\n"
        f"• *Strongest Setup:* `{best[0]}` (`{best[1]:+.2f}R`)\n"
        f"• *Weakest Setup:* `{worst[0]}` (`{worst[1]:+.2f}R`)\n"
        "• *Samurai Focus:* Stick strictly to your highest-R setups and guard your drawdown."
    )

def ask_bot_ai(question: str, extra_context: str = "", **kwargs):
    import inspect as _insp
    _skip = {
        "ask_bot_ai", "load_memory", "save_memory", "record_learning",
        "update_memory", "format_clean_brain_report", "build_daily_reset_review",
        "get_random_samurai_quote", "collect_all_trades",
    }
    _target = None
    for _name, _fn in globals().items():
        if _name.startswith("_") or _name in _skip or not callable(_fn):
            continue
        if getattr(_fn, "__module__", "") == __name__:
            _params = list(_insp.signature(_fn).parameters.keys())
            if _params and any(k in _params[0].lower() for k in ("q", "prompt", "msg", "message", "text", "user")):
                _target = _fn
                break
    if _target is None:
        return "⚔️ *Lil Ronin error:* AI chat handler not found in advisor.py.", []

    _sig = _insp.signature(_target)
    _pnames = list(_sig.parameters.keys())
    _call_kwargs = {}
    if len(_pnames) >= 2:
        _call_kwargs[_pnames[1]] = extra_context
    for _k, _v in kwargs.items():
        if _k in _sig.parameters:
            _call_kwargs[_k] = _v
    return _target(question, **_call_kwargs)

def ask_bot_ai(question: str, extra_context: str = "", **kwargs):
    import inspect as _insp
    _skip = {
        "ask_bot_ai", "load_memory", "save_memory", "record_learning",
        "update_memory", "format_clean_brain_report", "build_daily_reset_review",
        "get_random_samurai_quote", "collect_all_trades",
    }
    _target = None
    for _name, _fn in list(globals().items()):
        if _name.startswith("_") or _name in _skip or not callable(_fn):
            continue
        if getattr(_fn, "__module__", "") == __name__:
            _params = list(_insp.signature(_fn).parameters.keys())
            if _params and any(k in _params[0].lower() for k in ("q", "prompt", "msg", "message", "text", "user")):
                _target = _fn
                break
    if _target is None:
        return "⚔️ *Lil Ronin error:* AI chat handler not found in advisor.py.", []

    _sig = _insp.signature(_target)
    _pnames = list(_sig.parameters.keys())
    _call_kwargs = {}
    if len(_pnames) >= 2:
        _call_kwargs[_pnames[1]] = extra_context
    for _k, _v in kwargs.items():
        if _k in _sig.parameters:
            _call_kwargs[_k] = _v
    return _target(question, **_call_kwargs)
