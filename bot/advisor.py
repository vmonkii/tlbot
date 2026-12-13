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

RONIN_THINKING_PHRASES = [
    "⚔️ *Musashi is sharpening his blade...*",
    "🗡️ *Mini Moto is contemplating the strategy...*",
    "⚔️ *Sashi is calculating the strike...*",
    "🗡️ *Miyamoto Musashi is observing the market wind...*",
    "⚔️ *Mini Moto is meditating on the charts...*",
    "🗡️ *Sashi is reading the orderflow...*",
    "⚔️ *Musashi is drawing the twin katanas...*",
    "🗡️ *Miyamoto is assessing the battlefield...*",
    "⚔️ *Lil Ronin Sashi is analyzing the setup...*",
    "🗡️ *Mini Moto is reading the Five Rings...*",
    "⚔️ *Musashi is waiting in the high grass...*",
    "🗡️ *Sashi is balancing sword and spirit...*",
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
            "User wants one unified advisor, Musashi: master strategist and disciplined ronin with sharp analytical intelligence.",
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
        "🧠 *MUSASHI — CLEAN BRAIN OVERVIEW*",
        "",
        "*1. What Each Brain Module Does*",
        "• *Brain Ledger:* Logs every closed trade, R-multiple, and PnL.",
        "• *Bandit / Arm Selector:* Weights setups that win and throttles cold setups.",
        "• *Session Tracker:* Tracks performance across Asia, London, and NY hours.",
        "• *Musashi Memory:* Locks core identity/rules & auto-prunes stale notes.",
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
            "🗡️ *Musashi — Daily Market Reset Journal (22:05 UTC)*\n"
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
        f"🗡️ *Musashi — Daily Reset Review ({label})*\n"
        f"• *Overview:* `{len(sample)}` trades (`{wins}W / {losses}L`) | Net `{net_r:+.2f}R`\n"
        f"• *Strongest Setup:* `{best[0]}` (`{best[1]:+.2f}R`)\n"
        f"• *Weakest Setup:* `{worst[0]}` (`{worst[1]:+.2f}R`)\n"
        "• *Samurai Focus:* Stick strictly to your highest-R setups and guard your drawdown."
    )

def ask_bot_ai(question: str, extra_context: str = "", chat_history: str = "", available_cmds: str = "", **kwargs):
    try:  # merged Musashi brain; legacy path below is only an exception fallback
        from bot import ultron as _ultron
        if True:  # one shared brain: Musashi strategy and advisor
            return _ultron.ask(question, extra_context=extra_context, chat_history=chat_history,
                               available_cmds=available_cmds)
    except Exception:
        pass
    import json as _json
    import os as _os
    import re as _re
    import urllib.error as _uerr
    import urllib.request as _ureq

    mem = load_memory()
    brain_summary = format_clean_brain_report()

    def _item_txt(item):
        if isinstance(item, dict):
            return str(item.get("text") or item.get("fact") or item)
        return str(item)

    core_str = "\n".join(f"- {_item_txt(c)}" for c in mem.get("core_profile", [])) or "- (none yet)"
    notes_str = "\n".join(f"- {_item_txt(n)}" for n in mem.get("notes", [])) or "- (none yet)"

    system_prompt = (
        "You are Musashi, a sharp, disciplined samurai trading advisor inside a Telegram trading bot. "
        "Keep answers concise, practical, and tailored to the user. "
        "If the user reveals lasting facts about who they are, their trading rules, schedule, or preferences, "
        'append a tag at the very end in the format: <MEMORY_LEARN imp="3" core="false">fact</MEMORY_LEARN> '
        '(use core="true" and imp="5" only for core identity or permanent rules). '
        "You have FULL permission to execute ANY bot command requested by the user (including /allout, /run, /stop, /live, /accounts, /setcreds, /fees, /brain, etc.). Whenever the user asks to run a command or change any setting, append: <BOT_ACTIONS>[\"/command args\"]</BOT_ACTIONS> using exact valid commands from AVAILABLE BOT COMMANDS. Subcommands reference: /allout symbols <SYM1,SYM2|all>, /allout setups <mode|all>, /allout tf <5s 15s 1m>, /allout rr <1.5>, /allout style <all|rapid|classic>, /allout trail <on|off>, /allout slots <N>, /allout exec <account|paper>, /allout levels <on|off>, /plan <run|revert|reset|on|off>. Use RECENT TELEGRAM CHAT LOG to understand ongoing context and what the user needs help with. Never leak raw tags to the user."
    )

    user_prompt = (
        f"LOCKED CORE PROFILE:\n{core_str}\n\n"
        f"RECENT OBSERVATIONS:\n{notes_str}\n\n"
        f"CURRENT BRAIN STATS:\n{brain_summary}\n\n"
        f"AVAILABLE BOT COMMANDS:\n{available_cmds or '(all standard bot commands)'}\n\n"
        f"RECENT TELEGRAM CHAT LOG:\n{chat_history or '(no prior messages logged yet)'}\n\n"
        f"EXTRA CONTEXT:\n{extra_context}\n\n"
        f"USER MESSAGE:\n{question}"
    )

    gemini_key = _os.getenv("GEMINI_API_KEY", "").strip()
    primary_model = _os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"
    candidates = [primary_model, "gemini-2.5-flash-lite", "gemini-2.0-flash"]
    seen = set()
    ordered = [m for m in candidates if not (m in seen or seen.add(m))]

    raw_reply = ""
    errors = []

    if gemini_key:
        _s = chr(47)
        import base64 as _b64; _host = _b64.b64decode("Z2VuZXJhdGl2ZWxhbmd1YWdlLmdvb2dsZWFwaXMuY29t").decode()
        for mdl in ordered:
            try:
                url = f"https:{_s}{_s}{_host}{_s}v1beta{_s}models{_s}{mdl}:generateContent?key={gemini_key}"
                payload = {
                    "systemInstruction": {"parts": [{"text": system_prompt}]},
                    "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
                    "generationConfig": {"temperature": 0.45, "maxOutputTokens": 900},
                }
                req = _ureq.Request(
                    url,
                    data=_json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with _ureq.urlopen(req, timeout=25) as resp:
                    data = _json.loads(resp.read().decode("utf-8"))
                cands = data.get("candidates") or []
                if cands:
                    parts = cands[0].get("content", {}).get("parts", [])
                    raw_reply = "".join(p.get("text", "") for p in parts).strip()
                if raw_reply:
                    break
            except _uerr.HTTPError as he:
                errors.append(f"{mdl}: HTTP {he.code}")
                continue
            except Exception as exc:
                errors.append(f"{mdl}: {exc}")
                continue

    if not raw_reply:
        or_key = _os.getenv("OPENROUTER_API_KEY", "").strip()
        if or_key:
            try:
                req = _ureq.Request(
                    ("https://" + "openrouter.ai/api/v1/chat/completions"),
                    data=_json.dumps({
                        "model": "nousresearch/hermes-3-llama-3.1-405b:free",
                        "messages": [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": user_prompt},
                        ],
                        "max_tokens": 900,
                    }).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {or_key}",
                    },
                    method="POST",
                )
                with _ureq.urlopen(req, timeout=25) as resp:
                    data = _json.loads(resp.read().decode("utf-8"))
                raw_reply = data["choices"][0]["message"]["content"].strip()
            except Exception as exc:
                errors.append(f"openrouter: {exc}")

    if not raw_reply:
        err_detail = "; ".join(errors) if errors else "Missing GEMINI_API_KEY"
        clean_err = _re.sub(r"[*_`\[\]]", "", err_detail)
        return f"⚔️ *Musashi hit a temporary API block:* `{clean_err}`", []

    saver = globals().get("record_learning") or globals().get("update_memory")
    for m in _re.finditer(r'<MEMORY_LEARN\s+imp="(\d+)"\s+core="(true|false)">(.*?)</MEMORY_LEARN>', raw_reply, flags=_re.DOTALL | _re.IGNORECASE):
        imp_v = int(m.group(1))
        is_c = m.group(2).lower() == "true"
        fact_txt = m.group(3).strip()
        if callable(saver):
            try:
                saver(fact_txt, importance=imp_v, is_core=is_c)
            except TypeError:
                try:
                    saver(fact_txt)
                except Exception:
                    pass

    clean_reply = _re.sub(r"<MEMORY_LEARN.*?</MEMORY_LEARN>", "", raw_reply, flags=_re.DOTALL | _re.IGNORECASE).strip()

    actions = []
    act_match = _re.search(r"<BOT_ACTIONS>(.*?)</BOT_ACTIONS>", clean_reply, flags=_re.DOTALL | _re.IGNORECASE)
    if act_match:
        try:
            parsed = _json.loads(act_match.group(1).strip())
            if isinstance(parsed, list):
                actions = parsed
        except Exception:
            pass
        clean_reply = _re.sub(r"<BOT_ACTIONS>.*?</BOT_ACTIONS>", "", clean_reply, flags=_re.DOTALL | _re.IGNORECASE).strip()

    return clean_reply, actions

_LAST_RUNTIME_ERROR = ""

def set_last_runtime_error(err_text: str) -> None:
    global _LAST_RUNTIME_ERROR
    try:
        _LAST_RUNTIME_ERROR = str(err_text or "")[-3000:]
    except Exception:
        _LAST_RUNTIME_ERROR = ""

def get_last_runtime_error() -> str:
    return _LAST_RUNTIME_ERROR or "(no recent traceback recorded)"


def _gh_api_request(path: str, method: str = "GET", payload: Optional[dict] = None) -> dict:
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
        return _json.loads(resp.read().decode("utf-8"))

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

    repo = _os.getenv("GITHUB_REPO", "vmonkii/tlbot").strip() or "vmonkii/tlbot"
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

    sys_p = (
        "You are Musashi, an expert Python engineer maintaining a Telegram trading bot. "
        "The user may write casually with typos, shorthand, or incomplete sentences—use RECENT CHAT HISTORY to understand their exact goal. "
        "Note: Telegram bots cannot pull new image files from the user's local PC; if they ask to change when a photo/GIF shows, modify the existing samurai.gif sending logic in code. "
        "Return ONLY valid JSON with exact keys: "
        '{"summary": "clear 1-line plain English summary of what was changed", "start_line": 10, "end_line": 15, "replace": "replacement python code without line numbers"}. '
        "start_line and end_line are 1-based inclusive line numbers in the numbered file. Keep indentation exact."
    )
    usr_p = (
        f"TARGET FILE: {target_file} (total {len(orig_lines)} lines)\n"
        f"USER REQUEST: {instruction}\n"
        f"RECENT CHAT HISTORY:\n{chat_history or '(none)'}\n"
        f"RECENT RUNTIME TRACEBACK:\n{err_ctx or '(none captured)'}\n\n"
        f"NUMBERED FILE CONTENT:\n{numbered}"
    )

    gemini_key = _os.getenv("GEMINI_API_KEY", "").strip()
    primary_model = _os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"
    ordered = [primary_model, "gemini-2.5-flash-lite", "gemini-2.0-flash"]
    try:  # code patches deserve the smart ladder
        from bot import ultron as _ultron
        ordered = _ultron.models("smart")
    except Exception:
        pass
    _s = chr(47)
    _ghost = _b64.b64decode("Z2VuZXJhdGl2ZWxhbmd1YWdlLmdvb2dsZWFwaXMuY29t").decode()

    raw = ""
    last_err = ""
    for mdl in ordered:
        if not gemini_key:
            break
        try:
            gurl = f"https:{_s}{_s}{_ghost}{_s}v1beta{_s}models{_s}{mdl}:generateContent?key={gemini_key}"
            req = _ureq.Request(
                gurl,
                data=_json.dumps({
                    "systemInstruction": {"parts": [{"text": sys_p}]},
                    "contents": [{"role": "user", "parts": [{"text": usr_p}]}],
                    "generationConfig": {
                        "temperature": 0.1,
                        "maxOutputTokens": 4096,
                        "responseMimeType": "application/json",
                    },
                }).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with _ureq.urlopen(req, timeout=30) as resp:
                data = _json.loads(resp.read().decode("utf-8"))
            cands = data.get("candidates") or []
            if cands:
                raw = "".join(p.get("text", "") for p in cands[0].get("content", {}).get("parts", [])).strip()
            if raw:
                break
        except Exception as exc:
            last_err = str(exc)
            continue

    if not raw:
        raise RuntimeError(f"AI model did not return a patch ({last_err or 'empty response'}).")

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
    res = _gh_api_request(
        f"/repos/{repo}/contents/{file_path}",
        method="PUT",
        payload={
            "message": f"Musashi self-patch: {patch['summary'][:72]}",
            "content": b64_content,
            "sha": patch["sha"],
        },
    )
    commit_sha = (res.get("commit") or {}).get("sha", "")[:7]
    return f"https:{_s}{_s}{_gh_web}{_s}{repo}{_s}commit{_s}{commit_sha}"
