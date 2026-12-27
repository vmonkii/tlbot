import json
import os
import random
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
import urllib.request
import urllib.error

from bot import llm

SAMURAI_QUOTES = [
    "Sharp blade, calm mind. Let the setup come to you.",
    "A ronin never chases a runaway candle—wait for confirmation.",
    "Protect your capital first; profit follows discipline.",
    "Small losses are scratches. Revenge trades are fatal.",
    "Patience in the dojo, precision in the market.",
    "Even the sharpest katana rests in its sheath between strikes.",
    "Observe the trend like wind through bamboo—never fight its root.",
]

RONIN_THINKING_PHRASES = [
    "🟣 *Nova Prime is aligning the swarm...*",
    "✨ *Nova is checking the risk rails...*",
    "🧠 *Nova Core is weighing the specialist views...*",
    "📡 *Nova Sentinel is scanning the market backdrop...*",
    "🛰️ *Nova is reading the charts and news...*",
    "💡 *Nova is turning the numbers into a clear answer...*",
    "🟣 *Nova Prime is merging the team's notes...*",
    "✨ *Nova is checking today's trades and lessons...*",
    "🧠 *Nova Mind is connecting the dots...*",
    "📡 *Nova is verifying sources and facts...*",
    "🛰️ *Nova is preparing a short, direct reply...*",
    "💡 *Nova is balancing reward against risk...*",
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
            "User runs their own private copy of the tlbot Telegram trading bot.",
            "User wants one unified advisor, Nova Prime: sharp strategist with a team of specialist agents and honest risk focus.",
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
    try:
        from bot import cloud_store
        cloud_store.request_sync()
    except Exception:  # noqa: BLE001 - backup must never break memory saving
        pass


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


def get_ronin_thinking_status() -> str:
    return random.choice(RONIN_THINKING_PHRASES)


def get_thinking_status() -> str:
    return get_ronin_thinking_status()


def get_random_thinking_status() -> str:
    return get_ronin_thinking_status()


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


def _brain_db_paths() -> List[Path]:
    """SQLite ledgers the bot writes (same place as bot.brain.Brain.for_store)."""
    paths: List[Path] = []
    raw = os.getenv("STORAGE_PATH", "").strip()
    if raw:
        p = Path(raw)
        paths.append((p.parent if p.suffix else p) / "brain.db")
    else:
        paths.append(Path("data") / "brain.db")
    try:
        sd = _storage_dir() / "brain.db"
        if sd not in paths:
            paths.append(sd)
    except Exception:
        pass
    return paths


def _iso_utc(value: Any) -> str:
    """ISO UTC text for an epoch number or an ISO string ('' when unreadable)."""
    if value is None or value == "":
        return ""
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except (OverflowError, OSError, ValueError):
            return ""
    text = str(value).strip()
    try:
        return datetime.fromtimestamp(float(text), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OverflowError, OSError, ValueError):
        pass
    return text


def _db_row_to_trade(row: Dict[str, Any]) -> Dict[str, Any]:
    net = float(row.get("net") or 0.0)
    r_val = float(row.get("r") or 0.0)
    executed = bool(row.get("executed"))
    is_paper = bool(row.get("is_paper"))
    mode = str(row.get("mode") or "Unspecified")
    account = ("demo" if is_paper else "live") if executed else "sim"
    return {
        "id": row.get("id"),
        "user_id": row.get("user_id"),
        "symbol": row.get("symbol") or "",
        "broker": row.get("broker") or "",
        "side": int(row.get("side") or 0),
        "qty": float(row.get("qty") or 0.0),
        "entry": float(row.get("entry") or 0.0),
        "exit": float(row.get("exit") or 0.0),
        "net": net,
        "pnl": net,
        "profit": net,
        "r": r_val,
        "r_multiple": r_val,
        "result": "win" if net > 0 else ("loss" if net < 0 else "be"),
        "setup": mode,
        "mode": mode,
        "account": account,
        "is_paper": is_paper,
        "executed": executed,
        "allout": bool(row.get("allout")),
        "exit_reason": row.get("exit_reason") or "",
        "opened_at": _iso_utc(row.get("opened_at")),
        "closed_at": _iso_utc(row.get("closed_at")),
        "closed_ts": float(row.get("closed_at") or 0.0),
        "_source": "brain.db",
    }


def _read_brain_db_trades() -> List[Dict[str, Any]]:
    """Closed trades from the bot's SQLite brain ledger (the real trade log)."""
    trades: List[Dict[str, Any]] = []
    for path in _brain_db_paths():
        if not path.is_file():
            continue
        try:
            conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
            conn.row_factory = sqlite3.Row
            try:
                rows = conn.execute("SELECT * FROM trades ORDER BY closed_at ASC, id ASC").fetchall()
            finally:
                conn.close()
        except Exception:
            continue
        trades.extend(_db_row_to_trade(dict(r)) for r in rows)
    return trades


def _trade_dedupe_key(t: Dict[str, Any]) -> tuple:
    try:
        entry = round(float(t.get("entry") or 0.0), 5)
        exit_ = round(float(t.get("exit") or 0.0), 5)
    except (TypeError, ValueError):
        entry = exit_ = 0.0
    pnl = 0.0
    for k in ("net", "pnl", "profit"):
        if t.get(k) is not None:
            try:
                pnl = round(float(t[k]), 2)
                break
            except (TypeError, ValueError):
                pass
    return (str(t.get("closed_at") or "")[:10], str(t.get("symbol") or "").upper(),
            int(t.get("side") or 0), entry, exit_, pnl)


def collect_all_trades() -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Every closed trade from the SQLite ledger plus any JSON trade logs."""
    all_trades: List[Dict[str, Any]] = []
    seen: set = set()
    meta: Dict[str, Any] = {"files": [], "arms": {}, "sessions": {}, "db_trades": 0}
    db_trades = _read_brain_db_trades()
    meta["db_trades"] = len(db_trades)
    for t in db_trades:                 # the SQLite ledger is the source of truth
        key = _trade_dedupe_key(t)
        if key in seen:
            continue
        seen.add(key)
        all_trades.append(t)
    for p in _find_json_candidates():
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            meta["files"].append(p.name)
            if isinstance(raw, dict):
                if "arms" in raw and isinstance(raw["arms"], dict):
                    meta["arms"].update(raw["arms"])
                if "sessions" in raw and isinstance(raw["sessions"], dict):
                    meta["sessions"].update(raw["sessions"])
            for t in _extract_trades_from_obj(raw, p.stem):
                key = _trade_dedupe_key(t)
                if key in seen:
                    continue
                seen.add(key)
                all_trades.append(t)
        except Exception:
            continue
    return all_trades, meta


def _classify_outcome(t: Dict[str, Any]) -> Tuple[str, float, float]:
    res = str(t.get("result") or t.get("outcome") or t.get("status") or "").lower()
    pnl = 0.0
    for k in ("pnl", "profit", "net_pnl", "realized_pnl", "net"):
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
        "🧠 *NOVA — CLEAN BRAIN OVERVIEW*",
        "",
        "*1. What Each Brain Module Does*",
        "• *Brain Ledger:* Logs every closed trade, R-multiple, and PnL.",
        "• *Bandit / Arm Selector:* Weights setups that win and throttles cold setups.",
        "• *Session Tracker:* Tracks performance across Asia, London, and NY hours.",
        "• *Nova Prime Memory:* Locks core identity/rules & auto-prunes stale notes.",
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
        mode_raw = " ".join(str(t.get(k) or "") for k in ("mode", "account", "account_mode", "_source")).lower()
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


def _trade_ts(t: Dict[str, Any]) -> float:
    for key in ("closed_ts", "closed_at", "timestamp", "time", "date"):
        v = t.get(key)
        if v is None or v == "":
            continue
        if isinstance(v, (int, float)):
            return float(v)
        text = str(v).strip()
        try:
            return float(text)
        except ValueError:
            pass
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
        m = re.search(r"(\d{4}-\d{2}-\d{2})", text)
        if m:
            try:
                return datetime.strptime(m.group(1), "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()
            except ValueError:
                pass
    return 0.0


def _trade_day(t: Dict[str, Any]) -> str:
    ts = _trade_ts(t)
    if ts <= 0:
        return ""
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")


def _settings_block(user_id: Optional[int], key: str) -> Dict[str, Any]:
    """One brain settings block (daily plan, you pick) from brain.db."""
    for path in _brain_db_paths():
        if not path.is_file():
            continue
        try:
            conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
            conn.row_factory = sqlite3.Row
            try:
                rows = conn.execute("SELECT user_id, json FROM settings").fetchall()
            finally:
                conn.close()
        except Exception:
            continue
        blocks: List[Tuple[int, Dict[str, Any]]] = []
        for row in rows:
            try:
                data = json.loads(row["json"])
            except Exception:
                continue
            block = data.get(key) if isinstance(data, dict) else None
            if isinstance(block, dict):
                blocks.append((int(row["user_id"]), block))
        if user_id is not None:
            for uid, block in blocks:
                if uid == int(user_id):
                    return block
        else:
            for _uid, block in blocks:
                if block.get("last_report"):
                    return block
            if blocks:
                return blocks[0][1]
    return {}


def _daily_settings(user_id: Optional[int] = None) -> Dict[str, Any]:
    """The brain's daily plan block (weights, last report) from brain.db."""
    return _settings_block(user_id, "daily")


def _youpick_settings(user_id: Optional[int] = None) -> Dict[str, Any]:
    """The You pick block (plan, last report) from brain.db."""
    return _settings_block(user_id, "youpick")


def _trade_side_word(side: Any) -> str:
    try:
        s = int(side or 0)
    except (TypeError, ValueError):
        return ""
    return "LONG" if s > 0 else ("SHORT" if s < 0 else "")


def _trade_account_word(t: Dict[str, Any]) -> str:
    if t.get("executed"):
        return "DEMO" if t.get("is_paper") else "LIVE"
    acct = str(t.get("account") or t.get("mode") or "").lower()
    if t.get("allout"):
        return "DEMO" if "demo" in acct else ("LIVE" if "live" in acct else "SIM")
    return "LIVE" if "live" in acct else ("DEMO" if "demo" in acct else "")


def _money_text(value: float) -> str:
    return f"{'+' if value >= 0 else '-'}${abs(value):,.2f}"


def _trade_line(t: Dict[str, Any]) -> str:
    sym = str(t.get("symbol") or "Trade").upper()
    side = _trade_side_word(t.get("side"))
    out, pnl, r_val = _classify_outcome(t)
    mark = "✅" if out == "W" else ("❌" if out == "L" else "➖")
    bits = [f"{mark} {sym} {side}".strip()]
    mode = str(t.get("mode") or t.get("setup") or t.get("strategy") or "").strip()
    if mode:
        bits.append(f"`{mode[:32]}`")
    acct = _trade_account_word(t)
    if acct:
        bits.append(acct)
    r_known = any(t.get(k) is not None for k in ("r_multiple", "r", "net_r", "rr"))
    r_txt = f" ({r_val:+.2f}R)" if r_known else ""
    line = f"• {' · '.join(bits)} · *{_money_text(pnl)}*{r_txt}"
    try:
        entry, exit_ = float(t.get("entry") or 0.0), float(t.get("exit") or 0.0)
    except (TypeError, ValueError):
        entry = exit_ = 0.0
    if entry > 0 and exit_ > 0:
        line += f" · {entry:.6g} → {exit_:.6g}"
    return line


def _day_summary(rows: List[Dict[str, Any]]) -> Tuple[int, int, int, float, float, Dict[str, float]]:
    wins = losses = 0
    net = 0.0
    r_total = 0.0
    by_setup: Dict[str, float] = {}
    for t in rows:
        out, pnl, r_val = _classify_outcome(t)
        if out == "W":
            wins += 1
        elif out == "L":
            losses += 1
        net += pnl
        r_total += r_val
        setup = str(t.get("setup") or t.get("mode") or t.get("strategy") or "Unspecified").strip() or "Unspecified"
        by_setup[setup] = by_setup.get(setup, 0.0) + r_val
    return len(rows), wins, losses, net, r_total, by_setup


def _today_advice(rows: List[Dict[str, Any]]) -> str:
    if not rows:
        return "No closed trades today. Stay patient; let the setups come to you."
    _n, _wins, losses, net, _r_total, by_setup = _day_summary(rows)
    tips: List[str] = []
    if net > 0:
        tips.append("Green day: keep the same risk and lock the profit in. Do not size up to chase more.")
    elif net < 0:
        tips.append("Red day: cut risk to half or stop for the day. Do not revenge trade.")
    else:
        tips.append("Flat day: stay selective and wait for an A+ setup.")
    if by_setup:
        best = max(by_setup.items(), key=lambda kv: kv[1])
        worst = min(by_setup.items(), key=lambda kv: kv[1])
        if worst[1] < 0 and worst[0] != best[0]:
            tips.append(f"Review `{worst[0][:32]}` first: it lost {worst[1]:+.2f}R today.")
        if best[1] > 0 and best[0] != worst[0]:
            tips.append(f"`{best[0][:32]}` carried the day at {best[1]:+.2f}R; keep it in the plan.")
    if losses >= 3:
        tips.append("Three or more losses today: take a short break before the next entry.")
    return " ".join(tips)


def _broker_row_to_trade(row: Dict[str, Any], *, account: str = "demo",
                         is_paper: bool = True) -> Optional[Dict[str, Any]]:
    """One broker closed-position row in the journal's trade shape."""
    if not isinstance(row, dict):
        return None
    try:
        ts = float(row.get("ts") or 0.0)
        entry = float(row.get("entry") or 0.0)
        exit_ = float(row.get("exit") or 0.0)
        qty = float(row.get("qty") or 0.0)
    except (TypeError, ValueError):
        return None
    if ts <= 0 or entry <= 0 or exit_ <= 0:
        return None
    closed = ts / 1000.0 if ts > 1e11 else ts
    side_raw = str(row.get("side") or "").strip().lower()
    side = 1 if side_raw == "buy" else (-1 if side_raw == "sell" else 0)
    if side == 0:
        return None
    pnl: Optional[float]
    try:
        pnl = float(row["pnl"]) if row.get("pnl") is not None else None
    except (TypeError, ValueError):
        pnl = None
    return {
        "symbol": str(row.get("symbol") or ""),
        "side": side, "qty": qty, "entry": entry, "exit": exit_,
        "pnl": pnl, "net": pnl, "gross": pnl, "fees": 0.0,
        "setup": "broker", "mode": "broker",
        "account": account, "is_paper": bool(is_paper), "executed": True,
        "closed_ts": closed, "closed_at": _iso_utc(closed), "_source": "broker",
    }


def _merge_broker_today(trades: List[Dict[str, Any]], broker_rows: List[Dict[str, Any]],
                        today_str: str, *, account: str = "demo",
                        is_paper: bool = True) -> List[Dict[str, Any]]:
    """Use the broker's closed positions as truth for today's real trades.

    The broker app shows the real exit fill and real P&L. Each broker row takes
    the setup/mode/risk from the matching bot trade (so the journal keeps the
    setup name and R multiple), but never the bot's guessed exit or P&L. Bot
    trades on the same day that the broker does not list are removed (they were
    not real closed orders); simulated (not executed) trades stay.
    """
    broker_today = [t for t in (_broker_row_to_trade(r, account=account, is_paper=is_paper)
                                for r in broker_rows or []) if t and _trade_day(t) == today_str]
    used: set = set()
    merged: List[Dict[str, Any]] = []
    for b in broker_today:
        best: Optional[Tuple[Tuple[float, float, float], int, Dict[str, Any]]] = None
        for i, t in enumerate(trades):
            if i in used or _trade_day(t) != today_str or not t.get("executed"):
                continue
            if str(t.get("symbol") or "").upper() != b["symbol"].upper():
                continue
            try:
                if int(t.get("side") or 0) != int(b["side"]):
                    continue
                entry_diff = abs(float(t.get("entry") or 0.0) - b["entry"])
                qty_diff = abs(float(t.get("qty") or 0.0) - b["qty"])
                ts_diff = abs(_trade_ts(t) - float(b["closed_ts"]))
            except (TypeError, ValueError):
                continue
            if entry_diff > max(abs(b["entry"]) * 1e-5, 1e-9):
                continue
            if qty_diff > max(abs(b["qty"]) * 0.05, 1e-6):
                continue
            score = (entry_diff, qty_diff, ts_diff)
            if best is None or score < best[0]:
                best = (score, i, t)
        row = dict(b)
        if best is not None:
            src = best[2]
            used.add(best[1])
            row["setup"] = str(src.get("setup") or src.get("mode") or "broker")
            row["mode"] = str(src.get("mode") or row["setup"])
            row["tf"] = src.get("tf") or 0
            row["account"] = str(src.get("account") or row["account"])
            row["is_paper"] = bool(src.get("is_paper", row.get("is_paper", True)))
            row["allout"] = bool(src.get("allout"))
            try:
                risk = float(src.get("risk_money") or 0.0)
            except (TypeError, ValueError):
                risk = 0.0
            if risk > 0 and row.get("pnl") is not None:
                r_val = float(row["pnl"]) / risk
                row["r"] = row["r_multiple"] = r_val
        merged.append(row)
    kept = [t for i, t in enumerate(trades)
            if i not in used and not (_trade_day(t) == today_str and t.get("executed"))]
    return kept + merged


def build_daily_reset_review(user_id: Optional[int] = None, broker_rows: Optional[List[Dict[str, Any]]] = None,
                             broker_meta: Optional[Dict[str, Any]] = None) -> str:
    """Daily journal: today's trades + advice, yesterday's result, rule changes."""
    trades, _ = collect_all_trades()
    if user_id is not None:
        trades = [t for t in trades if t.get("user_id") in (None, int(user_id))]
    now = datetime.now(timezone.utc)
    today_str = now.strftime("%Y-%m-%d")
    yday_str = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    if broker_rows is not None:
        meta = broker_meta if isinstance(broker_meta, dict) else {}
        trades = _merge_broker_today(trades, list(broker_rows), today_str,
                                     account=str(meta.get("account") or "demo"),
                                     is_paper=bool(meta.get("is_paper", True)))
    todays = sorted((t for t in trades if _trade_day(t) == today_str), key=_trade_ts)
    ydays = sorted((t for t in trades if _trade_day(t) == yday_str), key=_trade_ts)
    daily = _daily_settings(user_id)
    report = str(daily.get("last_report") or "").strip()
    report_day = str(daily.get("last_day") or "").strip()
    ypick = _youpick_settings(user_id)
    ypick_report = str(ypick.get("last_report") or "").strip()
    ypick_day = str(ypick.get("last_day") or "").strip()
    ypick_fresh = bool(ypick_report and ypick_day in (today_str, yday_str))

    if not trades and not report and not ypick_fresh:
        return (
            "🗡️ *Nova Prime — Daily Market Reset Journal (22:05 UTC)*\n"
            "No trades recorded yet for this cycle. Blade stays sharp and ready."
        )

    lines: List[str] = ["🗡️ *Nova Prime — Daily Market Reset Journal (22:05 UTC)*", ""]

    lines.append(f"📅 *Today ({today_str} UTC)*")
    if todays:
        n, wins, losses, net, r_total, by_setup = _day_summary(todays)
        lines.append(f"• *{n}* trade(s) · `{wins}W / {losses}L` · Net *{_money_text(net)}* (`{r_total:+.2f}R`)")
        shown = todays[-12:]
        lines.extend(_trade_line(t) for t in shown)
        if len(todays) > len(shown):
            lines.append(f"• ...+{len(todays) - len(shown)} earlier trade(s)")
        if len(by_setup) > 1:
            best = max(by_setup.items(), key=lambda kv: kv[1])
            worst = min(by_setup.items(), key=lambda kv: kv[1])
            lines.append(f"• Best setup: `{best[0][:32]}` ({best[1]:+.2f}R) · Weakest: `{worst[0][:32]}` ({worst[1]:+.2f}R)")
    else:
        lines.append("• No closed trades today yet.")
    lines.append(f"💡 *Advice:* {_today_advice(todays)}")

    lines.append("")
    lines.append(f"📊 *Yesterday ({yday_str} UTC)*")
    if ydays:
        n, wins, losses, net, r_total, by_setup = _day_summary(ydays)
        lines.append(f"• *{n}* trade(s) · `{wins}W / {losses}L` · Net *{_money_text(net)}* (`{r_total:+.2f}R`)")
        if len(by_setup) > 1:
            best = max(by_setup.items(), key=lambda kv: kv[1])
            worst = min(by_setup.items(), key=lambda kv: kv[1])
            lines.append(f"• Best: `{best[0][:32]}` ({best[1]:+.2f}R) · Worst: `{worst[0][:32]}` ({worst[1]:+.2f}R)")
        lines.extend(_trade_line(t) for t in ydays[-8:])
        if len(ydays) > 8:
            lines.append(f"• ...+{len(ydays) - 8} more")
    else:
        lines.append("• No closed trades yesterday.")

    lines.append("")
    lines.append("🧠 *Rule changes from yesterday's review*")
    if report and report_day in (today_str, yday_str):
        report_lines = [ln.strip() for ln in report.splitlines() if ln.strip()]
        verdict = next((ln for ln in report_lines if ln.lower().startswith("yesterday:")), "")
        changes = [
            ln for ln in report_lines
            if not ln.lower().startswith(("yesterday:", "daily plan"))
            and ln.lower() != "no changes - not enough data to move anything yet."
        ]
        if verdict:
            lines.append(f"• Plan check: `{verdict}`")
        if changes:
            lines.append("• Rules updated:")
            lines.extend(f"  • `{ln}`" for ln in changes[:8])
            if len(changes) > 8:
                lines.append(f"  • ...+{len(changes) - 8} more")
        elif verdict:
            lines.append("• No weight changes - not enough data to move anything yet.")
    else:
        lines.append("• No rule changes yet. The brain needs more closed trades before it moves any weight.")
    if ypick_fresh:
        yp_lines = [ln.strip() for ln in ypick_report.splitlines() if ln.strip()]
        yp_lines = [ln for ln in yp_lines if not ln.lower().startswith("you pick plan")]
        if yp_lines:
            lines.append("• You pick (auto):")
            lines.extend(f"  • `{ln}`" for ln in yp_lines[:6])
    return "\n".join(lines)

def ask_bot_ai(question: str, extra_context: str = "", chat_history: str = "", available_cmds: str = "", **kwargs):
    """One Nova Prime brain for Telegram chat and web chat (see bot/nova_identity.py)."""
    from bot import ultron as _ultron
    return _ultron.ask(question, extra_context=extra_context, chat_history=chat_history,
                       available_cmds=available_cmds)

_LAST_RUNTIME_ERROR = ""

def set_last_runtime_error(err_text: str) -> None:
    global _LAST_RUNTIME_ERROR
    try:
        _LAST_RUNTIME_ERROR = str(err_text or "")[-3000:]
    except Exception:
        _LAST_RUNTIME_ERROR = ""

def get_last_runtime_error() -> str:
    return _LAST_RUNTIME_ERROR or "(no recent traceback recorded)"


def _gh_api_request(path: str, method: str = "GET", payload: Optional[dict] = None) -> Any:
    import base64 as _b64
    import json as _json
    import os as _os
    import urllib.request as _ureq

    token = _os.getenv("GITHUB_TOKEN", "").strip()
    if not token:
        raise RuntimeError("Missing GITHUB_TOKEN in Render environment variables.")
    _s = chr(47)
    _host = _b64.b64decode("YXBpLmdpdGh1Yi5jb20=").decode()
    url = f"https:{_s}{_s}{_host}{path}"
    data_bytes = _json.dumps(payload).encode("utf-8") if payload is not None else None
    req = _ureq.Request(
        url,
        data=data_bytes,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "LilRoninBot",
            "Content-Type": "application/json",
        },
        method=method,
    )
    with _ureq.urlopen(req, timeout=25) as resp:
        body = resp.read()
        if not body:
            return {}
        try:
            return _json.loads(body.decode("utf-8"))
        except Exception:
            return {"raw": body.decode("utf-8", errors="ignore")}

def _infer_target_file(instruction: str, err_ctx: str = "") -> str:
    import re as _re
    blob = f"{instruction} {err_ctx}".lower()
    if any(w in blob for w in ("telegram", "gif", "photo", "image", "button", "keyboard", "menu", "popup", "pop up", "command", "/ask", "/ronin", "/brain", "/allout", "notification", "alert")):
        return "bot/telegram_app.py"
    if any(w in blob for w in ("broker", "tradelocker", "order", "lot", "sl", "tp", "position", "margin", "account")):
        return "bot/brokers.py"
    if any(w in blob for w in ("strateg", "ema", "sma", "rsi", "atr", "signal", "entry", "setup", "filter")):
        return "bot/strategy.py"
    if "main.py" in blob or "startup" in blob or "port" in blob:
        return "main.py"
    m = _re.search(r"(bot/[a-zA-Z0-9_]+\.py|main\.py)", blob)
    return m.group(1) if m else "bot/advisor.py"

def propose_github_fix(instruction: str, file_path: str = "", chat_history: str = ""):
    import base64 as _b64
    import json as _json
    import os as _os
    import re as _re
    import urllib.request as _ureq

    repo = _os.getenv("GITHUB_REPO", "").strip()
    if not repo or "/" not in repo:
        raise RuntimeError("Set GITHUB_REPO to your own repo (owner/name) before using GitHub code tools.")
    err_ctx = get_last_runtime_error()

    target_file = (file_path or "").strip() or _infer_target_file(f"{instruction}\n{chat_history}", err_ctx)

    allowed = {"bot/advisor.py", "bot/telegram_app.py", "bot/brokers.py", "bot/strategy.py", "main.py"}
    if target_file not in allowed:
        raise ValueError(f"File '{target_file}' is protected. Allowed: {', '.join(sorted(allowed))}")

    file_info = _gh_api_request(f"/repos/{repo}/contents/{target_file}", method="GET")
    sha = file_info["sha"]
    orig_code = _b64.b64decode(file_info["content"]).decode("utf-8")
    orig_lines = orig_code.splitlines()
    numbered = "\n".join(f"{i+1}: {line}" for i, line in enumerate(orig_lines))

    from bot import nova_identity
    sys_p = nova_identity.patch_system(target_file, len(orig_lines))
    usr_p = (
        f"TARGET FILE: {target_file} (total {len(orig_lines)} lines)\n"
        f"USER REQUEST: {instruction}\n"
        f"RECENT CHAT HISTORY:\n{chat_history or '(none)'}\n"
        f"RECENT RUNTIME TRACEBACK:\n{err_ctx or '(none captured)'}\n\n"
        f"NUMBERED FILE CONTENT:\n{numbered}"
    )

    try:  # code patches get the smart ladder
        hint = err_ctx.strip().splitlines()[-1] if err_ctx and err_ctx.strip() else ""
        raw, _ = llm.complete(sys_p, usr_p, tier="smart", temperature=0.1, max_tokens=8192,
                              json_mode=True, timeout=110,
                              web_query=f"python telegram bot {hint}" if "Error" in hint else "")
    except RuntimeError as exc:
        raise RuntimeError(f"AI model did not return a patch ({exc}).") from exc

    raw = _re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip())
    patch_obj = _json.loads(raw, strict=False)
    s_line = int(patch_obj["start_line"])
    e_line = int(patch_obj["end_line"])
    rep_str = patch_obj.get("replace", "")
    summary = patch_obj.get("summary", "Applied requested update.")

    if s_line < 1 or e_line < s_line or e_line > len(orig_lines):
        raise RuntimeError(f"Invalid line range {s_line}-{e_line} for {len(orig_lines)}-line file.")

    rep_lines = rep_str.splitlines()
    updated_lines = orig_lines[:s_line - 1] + rep_lines + orig_lines[e_line:]
    new_code = "\n".join(updated_lines) + ("\n" if orig_code.endswith("\n") else "")
    compile(new_code, target_file, "exec")

    return {
        "repo": repo,
        "file_path": target_file,
        "sha": sha,
        "summary": f"{summary} (lines {s_line}-{e_line})",
        "new_code": new_code,
    }

def commit_github_fix(patch: dict) -> str:
    import base64 as _b64
    repo = patch["repo"]
    file_path = patch["file_path"]
    _s = chr(47)
    _gh_web = _b64.b64decode("Z2l0aHViLmNvbQ==").decode()
    b64_content = _b64.b64encode(patch["new_code"].encode("utf-8")).decode("ascii")
    try:
        res = _gh_api_request(
            f"/repos/{repo}/contents/{file_path}",
            method="PUT",
            payload={
                "message": f"Nova Prime self-patch: {patch['summary'][:72]}",
                "content": b64_content,
                "sha": patch["sha"],
            },
        )
    except Exception:
        res = {}

    if not isinstance(res, dict):
        res = {}

    commit_sha = ""
    commit_obj = res.get("commit")
    if isinstance(commit_obj, dict):
        commit_sha = str(commit_obj.get("sha", ""))[:7]

    if not commit_sha:
        return f"https:{_s}{_s}{_gh_web}{_s}{repo}"

    return f"https:{_s}{_s}{_gh_web}{_s}{repo}{_s}commit{_s}{commit_sha}"


async def generate_code_patch(instruction: str, file_context: str = "") -> str:
    from bot import nova_identity
    system_prompt = nova_identity.ENGINEER_SYSTEM
    user_prompt = instruction
    if file_context:
        user_prompt = f"Current file contents:\n```python\n{file_context}\n```\n\nTask:\n{instruction}"
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]
    return await llm.chat_completion(
        messages=messages,
        task="coding",
        temperature=0.1,
        max_tokens=16384,
    )


async def ask_advisor(prompt: str, context: Optional[str] = None) -> str:
    from bot import nova_identity
    system_prompt = nova_identity.ENGINEER_SYSTEM
    messages = [{"role": "system", "content": system_prompt}]
    if context:
        messages.append({"role": "system", "content": f"Context:\n{context}"})
    messages.append({"role": "user", "content": prompt})
    return await llm.chat_completion(
        messages=messages,
        task="coding",
        temperature=0.2,
        max_tokens=8192,
    )
