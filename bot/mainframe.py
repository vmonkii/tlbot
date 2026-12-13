"""Mainframe: web UI + local-LLM relay + learning digest. Additive; trading code untouched.

Runs inside main.py (shares store/manager). Every entry point is try/except-guarded."""
from __future__ import annotations

import hashlib, json, logging, os, secrets, threading, time, urllib.request, uuid
from collections import deque
from pathlib import Path
from typing import Any

log = logging.getLogger("mainframe")
_ROOT = Path(__file__).resolve().parent.parent
_lock = threading.Lock()
_jobs: dict[str, dict] = {}
_queue: deque = deque()
_agent = {"seen": 0.0, "models": []}
_ctx: dict[str, Any] = {}


# ---------- settings (data/mainframe.json) ----------
def _path() -> Path:
    base = Path(os.getenv("STORAGE_PATH", "./data/bot.db")).parent
    base.mkdir(parents=True, exist_ok=True)
    return base / "mainframe.json"


def cfg() -> dict:
    try:
        d = json.loads(_path().read_text())
    except Exception:
        d = {}
    d.setdefault("mode", "auto")  # auto | gemini | local
    d.setdefault("local_url", os.getenv("LOCAL_LLM_URL", ""))  # direct OpenAI-compatible URL (tunnel)
    d.setdefault("local_model", os.getenv("LOCAL_LLM_MODEL", ""))
    d.setdefault("lessons", [])
    d.setdefault("learn_seen", 0)
    return d


def save(d: dict) -> None:
    _path().write_text(json.dumps(d, indent=1))


# ---------- local LLM (direct URL or PC relay) ----------
def relay_online() -> bool:
    return time.time() - _agent["seen"] < 40


def local_available() -> bool:
    c = cfg()
    return bool(c["local_url"]) or relay_online()


def local_complete(system: str, contents: list, max_tokens: int = 1024, temperature: float = 0.5, timeout: int = 90) -> str | None:
    c = cfg()
    msgs = [{"role": "system", "content": system}]
    for t in contents:
        msgs.append({"role": "assistant" if t.get("role") == "model" else "user",
                     "content": "".join(p.get("text", "") for p in t.get("parts", []))})
    payload = {"model": c["local_model"] or None, "messages": msgs, "max_tokens": max_tokens,
               "temperature": temperature, "stream": False}
    payload = {k: v for k, v in payload.items() if v is not None}
    try:
        if relay_online():
            jid = uuid.uuid4().hex
            ev = threading.Event()
            with _lock:
                _jobs[jid] = {"ev": ev, "res": None}
                _queue.append({"id": jid, "payload": payload})
            ev.wait(timeout)
            with _lock:
                res = _jobs.pop(jid, {}).get("res")
            return res or None
        if c["local_url"]:
            url = c["local_url"].rstrip("/") + "/chat/completions"
            hdr = {"Content-Type": "application/json"}
            if os.getenv("LOCAL_LLM_KEY"):
                hdr["Authorization"] = "Bearer " + os.environ["LOCAL_LLM_KEY"]
            req = urllib.request.Request(url, json.dumps(payload).encode(), hdr, method="POST")
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read())["choices"][0]["message"]["content"].strip() or None
    except Exception as exc:  # noqa: BLE001
        log.warning("local llm failed: %s", type(exc).__name__)
    return None


# ---------- auth ----------
def _secret() -> bytes:
    s = os.getenv("WEB_SECRET_KEY") or os.getenv("CREDENTIAL_ENCRYPTION_KEY", "") or "mf"
    return hashlib.sha256(("mf:" + s).encode()).digest()


def _signer():
    from itsdangerous import URLSafeTimedSerializer
    return URLSafeTimedSerializer(_secret(), salt="mf-login")


def public_url() -> str:
    return (os.getenv("PUBLIC_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").rstrip("/")


def login_link(uid: int) -> str:
    base = public_url()
    return f"{base}/mf/login?t={_signer().dumps({'u': int(uid)})}" if base else ""


# ---------- data ----------
def _uid() -> int | None:
    if os.getenv("MAINFRAME_USER_ID"):
        return int(os.environ["MAINFRAME_USER_ID"])
    try:
        import sqlite3
        with sqlite3.connect(_ctx["store"]._db_path) as c:
            r = c.execute("SELECT telegram_user_id FROM user_configs ORDER BY updated_at DESC LIMIT 1").fetchone()
        return int(r[0]) if r else None
    except Exception:
        return None


def state() -> dict:
    out: dict[str, Any] = {"uid": _uid(), "mode": cfg()["mode"], "local": {"relay": relay_online(),
           "url": bool(cfg()["local_url"]), "models": _agent["models"], "model": cfg()["local_model"]},
           "gemini": bool(os.getenv("GEMINI_API_KEY")), "lessons": cfg()["lessons"][-6:]}
    uid = out["uid"]
    if uid is None:
        return out
    try:
        s = _ctx["manager"].status(uid)
        out["status"] = {k: getattr(s, k, None) for k in (
            "running", "symbol", "last_price", "position", "entry_price", "account_balance", "unrealized_pnl",
            "total_pnl", "trade_count", "daily_realized_pnl", "stop_loss_price", "take_profit_price", "last_error")}
    except Exception as exc:  # noqa: BLE001
        out["status_err"] = str(exc)[:120]
    try:
        from bot.brain import Brain
        b = Brain.for_store(_ctx["store"])
        rows = b.trades(uid)
        eq, run = [], 0.0
        for r in rows[-120:]:
            run += float(r.get("net") or 0)
            eq.append(round(run, 2))
        out["equity"] = eq
        out["trades"] = len(rows)
        out["wins"] = sum(1 for r in rows if (r.get("net") or 0) > 0)
        out["today"] = b.today_summary(uid)
        out["leaders"] = [{k: x.get(k) for k in ("mode", "symbol", "tf", "n", "score", "exp_r")} for x in b.leaderboard(uid, limit=6)]
        out["sessions"] = [{k: x.get(k) for k in ("label", "verdict", "n", "exp_r")} for x in b.session_report(uid)]
        out["decisions"] = [{"kind": d.get("kind"), "detail": d.get("detail")} for d in b.decisions(uid, 8)]
    except Exception as exc:  # noqa: BLE001
        out["brain_err"] = str(exc)[:120]
    return out


# ---------- learning (1 cheap LLM call per day max; stats are free) ----------
def learn_once() -> None:
    uid = _uid()
    if uid is None:
        return
    from bot import advisor, ultron
    from bot.brain import Brain
    b = Brain.for_store(_ctx["store"])
    n = b.count_trades(uid)
    c = cfg()
    if n - c["learn_seen"] < 5:
        return
    lead = b.leaderboard(uid, limit=12)
    sess = b.session_report(uid)
    brief = json.dumps({"setups": [{k: x.get(k) for k in ("mode", "symbol", "tf", "n", "exp_r", "score")} for x in lead],
                        "sessions": [{k: x.get(k) for k in ("label", "verdict", "n", "exp_r")} for x in sess]}, default=str)
    try:
        txt, _ = ultron.complete("You are a trading risk analyst. Output 3 short, specific, evidence-based lessons "
                                 "(max 25 words each), one per line, no numbering. Only claim what the numbers support; "
                                 "say 'not enough data' where n is small.", brief, tier="fast", max_tokens=400, timeout=40)
    except Exception as exc:  # noqa: BLE001
        log.info("learn skipped: %s", exc)
        return
    lines = [l.strip("-• ").strip() for l in txt.splitlines() if l.strip()][:3]
    for l in lines:
        advisor.record_learning("EDGE LESSON: " + l, importance=8)
    c["lessons"] = (c["lessons"] + [{"ts": int(time.time()), "t": l} for l in lines])[-30:]
    c["learn_seen"] = n
    save(c)


def _loops(base: str) -> None:
    last_learn = 0.0
    while True:
        time.sleep(300)
        try:
            if base:  # keeps Render free web service awake (Telegram polling lives in this process)
                urllib.request.urlopen(base + "/mf/health", timeout=15).read()
            if time.time() - last_learn > 6 * 3600:
                last_learn = time.time()
                learn_once()
        except Exception:  # noqa: BLE001
            pass


# ---------- flask ----------
def make_app():
    from flask import Flask, jsonify, redirect, request, send_from_directory, session
    app = Flask("mainframe")
    app.secret_key = _secret()
    app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax", PERMANENT_SESSION_LIFETIME=86400 * 30)
    web = _ROOT / "webui"

    def authed() -> bool:
        return bool(session.get("mf"))

    def guard(fn):
        from functools import wraps

        @wraps(fn)
        def w(*a, **k):
            return fn(*a, **k) if authed() else (jsonify({"error": "unauthorized"}), 401)
        return w

    @app.get("/")
    def root():
        return redirect("/mf")

    @app.get("/mf/health")
    def health():
        return "ok"

    @app.get("/mf")
    @app.get("/mf/")
    def page():
        return send_from_directory(web, "mainframe.html")

    @app.get("/mf/login")
    def login():
        try:
            _signer().loads(request.args.get("t", ""), max_age=900)
            session["mf"] = True
            session.permanent = True
        except Exception:
            pass
        return redirect("/mf")

    @app.post("/mf/api/login")
    def plogin():
        pw = os.getenv("MAINFRAME_PASSWORD", "")
        if pw and secrets.compare_digest(str((request.get_json(silent=True) or {}).get("password", "")), pw):
            session["mf"] = True
            session.permanent = True
            return jsonify({"ok": True})
        return jsonify({"ok": False}), 401

    @app.get("/mf/api/state")
    @guard
    def st():
        return jsonify(state())

    @app.post("/mf/api/chat")
    @guard
    def chat():
        from bot import ultron
        d = request.get_json(silent=True) or {}
        q = str(d.get("message", ""))[:4000].strip()
        if not q:
            return jsonify({"reply": ""})
        hist = "\n".join(f"{'You' if h.get('r') == 'u' else 'Musashi'}: {str(h.get('t', ''))[:500]}"
                         for h in (d.get("history") or [])[-10:])
        extra = ""
        try:
            from bot import file_push, partner
            uid = next(iter(sorted(file_push._allowed_ids())), 0)
            extra = partner.live_state(_ctx["store"], _ctx["manager"], uid)
        except Exception:
            pass
        reply, actions = ultron.ask(q, extra_context="Web mainframe chat. Actions are NOT executed from web; "
                                    "suggest commands for Telegram instead.\n" + extra, chat_history=hist)
        return jsonify({"reply": reply, "actions": [a if isinstance(a, str) else json.dumps(a) for a in actions][:4]})

    @app.post("/mf/api/model")
    @guard
    def model():
        d = request.get_json(silent=True) or {}
        c = cfg()
        if d.get("mode") in ("auto", "gemini", "local"):
            c["mode"] = d["mode"]
        for k in ("local_url", "local_model"):
            if k in d:
                c[k] = str(d[k]).strip()
        save(c)
        return jsonify({"ok": True})

    # --- PC relay (token = MAINFRAME_RELAY_TOKEN) ---
    def rtok() -> bool:
        t = os.getenv("MAINFRAME_RELAY_TOKEN", "")
        return bool(t) and secrets.compare_digest(request.headers.get("X-Relay-Token", ""), t)

    @app.post("/mf/relay/pull")
    def pull():
        if not rtok():
            return jsonify({"error": "bad token"}), 401
        _agent["models"] = (request.get_json(silent=True) or {}).get("models", _agent["models"])
        end = time.time() + 20
        while time.time() < end:
            _agent["seen"] = time.time()
            with _lock:
                if _queue:
                    return jsonify(_queue.popleft())
            time.sleep(0.4)
        return jsonify({})

    @app.post("/mf/relay/push")
    def push():
        if not rtok():
            return jsonify({"error": "bad token"}), 401
        d = request.get_json(silent=True) or {}
        with _lock:
            j = _jobs.get(d.get("id"))
            if j:
                j["res"] = d.get("text") or None
                j["ev"].set()
        return jsonify({"ok": True})

    return app


# ---------- telegram ----------
def register(tg_app) -> None:
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    from telegram.ext import CallbackQueryHandler, CommandHandler

    async def _send(update, context):
        uid = update.effective_user.id
        owner = os.getenv("MAINFRAME_USER_ID")
        if owner and str(uid) != owner:
            return
        link = login_link(uid)
        msg = update.effective_message or update.callback_query.message
        if not link or not link.startswith("https://"):
            await msg.reply_text("Set PUBLIC_URL (https) on the server to enable the web mainframe.")
            return
        await msg.reply_text("🔴 Mainframe online. Link is single-use-ish and expires in 15 min.",
                             reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🌐 Open Mainframe", url=link)]]))

    async def _cb(update, context):
        await update.callback_query.answer()
        await _send(update, context)

    tg_app.add_handler(CommandHandler("web", _send))
    tg_app.add_handler(CallbackQueryHandler(_cb, pattern=r"^mf:web$"), group=-1)


def start(store, manager, tg_app=None) -> None:
    _ctx.update(store=store, manager=manager)
    if tg_app is not None:
        register(tg_app)
    port = int(os.getenv("PORT") or os.getenv("WEB_PORT") or 8080)
    app = make_app()
    threading.Thread(target=lambda: app.run(host="0.0.0.0", port=port, debug=False, threaded=True, use_reloader=False),
                     name="mainframe-web", daemon=True).start()
    threading.Thread(target=_loops, args=(public_url(),), name="mainframe-loops", daemon=True).start()
    log.info("Mainframe web on :%s (%s)", port, public_url() or "set PUBLIC_URL")
