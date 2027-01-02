"""Mainframe: web UI + local-LLM relay + learning digest. Additive; trading code untouched.

Runs inside main.py (shares store/manager). Every entry point is try/except-guarded.
"""
from __future__ import annotations

import atexit, hashlib, json, logging, math, os, random, re, secrets, shutil, subprocess, tempfile, threading, time, urllib.parse, urllib.request, uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

log = logging.getLogger("mainframe")
_ROOT = Path(__file__).resolve().parent.parent
_lock = threading.Lock()
_jobs: dict[str, dict] = {}
_queue: deque = deque()
_agent = {"seen": 0.0, "models": []}
_ctx: dict[str, Any] = {}
_mkt_lock = threading.Lock()
_mkt_cache: dict[str, Any] = {"ts": 0.0, "rows": []}
_brain_cache: dict[int, tuple[float, Any]] = {}
_tunnel_lock = threading.Lock()
_tunnel_proc: subprocess.Popen | None = None
_tunnel_url = ""
_tunnel_status = "off"
_tunnel_error = ""
_tunnel_thread_started = False
_TUNNEL_URL_RE = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com")
_CLOUDFLARED_URL = "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64"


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


def _cloud_touch() -> None:
    try:
        from bot import cloud_store
        cloud_store.request_sync()
    except Exception:  # noqa: BLE001 - backup must never break saving settings
        pass


def save(d: dict) -> None:
    _path().write_text(json.dumps(d, indent=1))
    _cloud_touch()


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
    base = (os.getenv("PUBLIC_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
    if base:
        return base
    with _tunnel_lock:
        return _tunnel_url.strip().rstrip("/")


def tunnel_enabled() -> bool:
    """Start the free Cloudflare tunnel on GitHub Actions (or if asked), unless a public URL exists."""
    flag = os.getenv("MAINFRAME_TUNNEL", "").strip().lower()
    if flag in ("0", "off", "false", "no", "disable", "disabled"):
        return False
    if (os.getenv("PUBLIC_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").strip():
        return False
    if flag in ("1", "on", "true", "yes", "auto"):
        return True
    return os.getenv("GITHUB_ACTIONS", "").strip().lower() == "true"


def tunnel_state() -> dict[str, Any]:
    with _tunnel_lock:
        return {"enabled": tunnel_enabled(), "status": _tunnel_status,
                "url": _tunnel_url, "error": _tunnel_error}


def _tunnel_url_from_line(line: str) -> str:
    m = _TUNNEL_URL_RE.search(line or "")
    return m.group(0).rstrip("/") if m else ""


def _cloudflared_bin() -> Path:
    """Use cloudflared if installed, else download the free Linux binary once per run."""
    found = shutil.which("cloudflared")
    if found:
        return Path(found)
    path = Path(tempfile.gettempdir()) / "tlbot-cloudflared"
    try:
        if path.exists() and os.access(path, os.X_OK) and path.stat().st_size > 1_000_000:
            return path
    except OSError:
        pass
    tmp = path.with_suffix(".download")
    req = urllib.request.Request(_CLOUDFLARED_URL, headers={"User-Agent": "tlbot-mainframe"})
    with urllib.request.urlopen(req, timeout=180) as r, open(tmp, "wb") as f:
        shutil.copyfileobj(r, f)
    if tmp.stat().st_size < 1_000_000:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise RuntimeError("cloudflared download was too small")
    os.chmod(tmp, 0o755)
    tmp.replace(path)
    return path


def _stop_tunnel() -> None:
    with _tunnel_lock:
        proc = _tunnel_proc
    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except Exception:  # noqa: BLE001
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass


def _run_free_tunnel(port: int) -> None:
    """Keep a Cloudflare quick tunnel open; restart it if it drops."""
    global _tunnel_proc, _tunnel_url, _tunnel_status, _tunnel_error
    delay = 5.0
    while True:
        with _tunnel_lock:
            _tunnel_status = "starting"
            _tunnel_error = ""
            _tunnel_url = ""
        proc = None
        try:
            binary = _cloudflared_bin()
            proc = subprocess.Popen(
                [str(binary), "tunnel", "--url", f"http://127.0.0.1:{int(port)}", "--no-autoupdate"],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
            )
            with _tunnel_lock:
                _tunnel_proc = proc
            saw_url = False
            if proc.stdout is not None:
                for line in proc.stdout:
                    url = _tunnel_url_from_line(line)
                    if url and not saw_url:
                        saw_url = True
                        delay = 5.0
                        with _tunnel_lock:
                            _tunnel_url = url
                            _tunnel_status = "ready"
                            _tunnel_error = ""
                        log.info("Mainframe free tunnel ready: %s", url)
            rc = proc.wait()
            raise RuntimeError(f"cloudflared exited ({rc})")
        except Exception as exc:  # noqa: BLE001 - web UI must never stop the bot
            with _tunnel_lock:
                _tunnel_status = "failed"
                _tunnel_error = f"{type(exc).__name__}: {exc}"[:240]
                _tunnel_url = ""
                _tunnel_proc = None
            log.warning("Mainframe free tunnel failed: %s (retry in %.0fs)", _tunnel_error, delay)
        time.sleep(delay)
        delay = min(60.0, delay * 2)


def start_free_tunnel(port: int) -> bool:
    """Start the free tunnel thread once (GitHub Actions has no public port)."""
    global _tunnel_thread_started, _tunnel_status, _tunnel_error
    if not tunnel_enabled():
        return False
    with _tunnel_lock:
        if _tunnel_thread_started:
            return True
        _tunnel_thread_started = True
        _tunnel_status = "starting"
        _tunnel_error = ""
    atexit.register(_stop_tunnel)
    threading.Thread(target=_run_free_tunnel, args=(int(port),), name="mainframe-tunnel", daemon=True).start()
    log.info("Starting free Mainframe tunnel for port %s", port)
    return True


def keepalive_urls() -> list[str]:
    """Public base URLs to ping. Render's own URL goes first so it is always tried."""
    host = os.getenv("RENDER_EXTERNAL_HOSTNAME", "").strip()
    candidates = [
        os.getenv("KEEPALIVE_URL", ""),
        os.getenv("RENDER_EXTERNAL_URL", ""),
        ("https://" + host) if host else "",
        os.getenv("PUBLIC_URL", ""),
    ]
    out: list[str] = []
    for raw in candidates:
        url = str(raw or "").strip().rstrip("/")
        if url.startswith(("http://", "https://")) and url not in out:
            out.append(url)
    return out


def keepalive_interval() -> float:
    raw = os.getenv("KEEPALIVE_SECONDS", "").strip()
    try:
        value = float(raw) if raw else 180.0
    except ValueError:
        value = 180.0
    return max(30.0, min(value, 600.0))


def ping_keepalive(urls: list[str], timeout: float = 15.0) -> str:
    """GET /mf/health through the public URL. Returns the base URL that answered, or ''."""
    for base in urls:
        try:
            req = urllib.request.Request(base + "/mf/health", headers={"User-Agent": "tlbot-keepalive"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if 200 <= int(getattr(resp, "status", 200)) < 300:
                    return base
        except Exception:  # noqa: BLE001 - try the next URL
            continue
    return ""


def login_link(uid: int) -> str:
    base = public_url()
    return f"{base}/mf/login?t={_signer().dumps({'u': int(uid)})}" if base else ""


# ---------- data ----------
def _uid() -> int | None:
    if os.getenv("MAINFRAME_USER_ID"):
        try:
            return int(os.environ["MAINFRAME_USER_ID"])
        except ValueError:
            return None
    try:
        import sqlite3
        with sqlite3.connect(_ctx["store"]._db_path) as c:
            r = c.execute("SELECT telegram_user_id FROM user_configs ORDER BY updated_at DESC LIMIT 1").fetchone()
        return int(r[0]) if r else None
    except Exception:
        return None


def _user_cfg(uid: Any):
    try:
        if uid is None:
            return None
        store = _ctx.get("store")
        if store is None or not hasattr(store, "get_user_config"):
            return None
        return store.get_user_config(int(uid))
    except Exception:
        return None


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        out = float(value)
        if out != out or out in (float("inf"), float("-inf")):
            return default
        return out
    except (TypeError, ValueError):
        return default


def _data_dirs() -> list[Path]:
    dirs: list[Path] = []
    for d in (_path().parent, Path.cwd() / "data", _ROOT / "data"):
        try:
            if d not in dirs:
                dirs.append(d)
        except Exception:
            pass
    return dirs


def _find_file(name: str) -> Path | None:
    for d in _data_dirs():
        p = d / name
        try:
            if p.is_file():
                return p
        except OSError:
            continue
    return None


def _read_json(name: str) -> Any:
    p = _find_file(name)
    if p is None:
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


# ---------- models / AI panel ----------
def models_payload() -> dict[str, Any]:
    out: dict[str, Any] = {"providers": [], "configured": [], "last_model": "", "mode": cfg().get("mode", "auto"),
                           "local": {"relay": relay_online(), "url": bool(cfg().get("local_url")),
                                     "model": cfg().get("local_model", ""), "models": _agent["models"]},
                           "gemini": bool(os.getenv("GEMINI_API_KEY", "").strip())}
    try:
        from bot import llm
        status = getattr(llm, "provider_status", None)
        if callable(status):
            rows = status() or []
            now = time.time()
            for row in rows:
                if not isinstance(row, dict):
                    continue
                cool = _safe_float(row.get("cooldown_until")) > now
                dead = _safe_float(row.get("dead_until")) > now
                models = [str(m) for m in (row.get("models") or [])][:12]
                out["providers"].append({
                    "name": str(row.get("name", "provider")),
                    "configured": bool(row.get("configured")),
                    "models": models,
                    "cooldown": cool,
                    "dead": dead,
                    "state": "cooling" if (cool or dead) else ("ready" if row.get("configured") else "no key"),
                })
            out["configured"] = [p["name"] for p in out["providers"] if p["configured"]]
        out["last_model"] = str(getattr(llm, "last_model", "") or "")
        out["deadline"] = int(getattr(llm, "DEADLINE", 0) or 0)
    except Exception as exc:  # noqa: BLE001
        out["error"] = str(exc)[:160]
    return out


# ---------- market watch ----------
_MARKET_ROWS = [
    ("BTCUSDT", "BTC/USDT", "binance", "crypto"),
    ("ETHUSDT", "ETH/USDT", "binance", "crypto"),
    ("SOLUSDT", "SOL/USDT", "binance", "crypto"),
    ("ES=F", "S&P 500 (ES)", "tradingview", "indices"),
    ("NQ=F", "Nasdaq 100 (NQ)", "tradingview", "indices"),
    ("GC=F", "Gold (GC)", "tradingview", "metals"),
    ("EURUSD=X", "EUR/USD", "tradingview", "fx"),
]


def _mk_binance(symbol: str) -> dict[str, Any] | None:
    try:
        url = "https://data-api.binance.vision/api/v3/ticker/24hr?symbol=" + urllib.parse.quote(symbol)
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=2.5) as r:
            d = json.loads(r.read().decode())
        price = _safe_float(d.get("lastPrice"))
        if price <= 0:
            return None
        return {"symbol": symbol, "price": price, "change_pct": _safe_float(d.get("priceChangePercent")),
                "source": "binance"}
    except Exception:
        return None


def _mk_tradingview(symbol: str) -> dict[str, Any] | None:
    try:
        from bot import tradingview
        snap = tradingview.snapshot(symbol, None)
        price = _safe_float(snap.get("price"))
        if price <= 0:
            return None
        chg = _safe_float(snap.get("change"))
        return {"symbol": symbol, "price": price, "change_pct": chg,
                "source": "tradingview"}
    except Exception:
        return None


def _mk_fetch(row: tuple[str, str, str, str]) -> dict[str, Any]:
    symbol, label, src, kind = row
    res = _mk_binance(symbol) if src == "binance" else _mk_tradingview(symbol)
    if res:
        res.update(label=label, kind=kind, ok=True)
        return res
    return {"symbol": symbol, "label": label, "kind": kind, "ok": False, "source": src, "price": 0.0, "change_pct": 0.0}


def market_payload() -> dict[str, Any]:
    now = time.time()
    with _mkt_lock:
        if _mkt_cache["rows"] and now - _mkt_cache["ts"] < 20:
            return {"rows": _mkt_cache["rows"], "cached": True, "ts": _mkt_cache["ts"]}
    try:
        with ThreadPoolExecutor(max_workers=7) as ex:
            rows = list(ex.map(_mk_fetch, _MARKET_ROWS))
    except Exception:
        rows = []
    missing = {r["symbol"] for r in rows if not r.get("ok")}
    if missing:
        uid = _uid()
        try:
            s = _ctx["manager"].status(uid) if uid is not None else None
            live_sym = str(getattr(s, "symbol", "") or "")
            live_px = _safe_float(getattr(s, "last_price", 0.0))
            if live_sym and live_px > 0:
                for r in rows:
                    if r["symbol"] == live_sym or (not r["ok"] and r["symbol"].split("=X")[0].split("=F")[0] == live_sym):
                        r["price"], r["ok"], r["source"] = live_px, True, "broker"
                        break
        except Exception:
            pass
    good = [r for r in rows if r.get("ok")]
    if good:
        with _mkt_lock:
            _mkt_cache.update(ts=now, rows=rows)
    else:
        with _mkt_lock:
            if _mkt_cache["rows"]:
                return {"rows": _mkt_cache["rows"], "cached": True, "stale": True, "ts": _mkt_cache["ts"]}
    return {"rows": rows, "cached": False, "ts": now}


# ---------- brain / neural ----------
def brain_payload(uid: Any = None) -> dict[str, Any]:
    uid = _uid() if uid is None else uid
    out: dict[str, Any] = {"uid": uid, "neural": None, "leaders": [], "sessions": [], "decisions": [],
                           "today": None, "lessons": cfg().get("lessons", [])[-10:],
                           "refinement": None, "validation": None, "validation_cycle": {}}
    if uid is None:
        return out
    try:
        from bot.brain import Brain
        b = Brain.for_store(_ctx["store"])
        cached = _brain_cache.get(int(uid))
        if cached and time.time() - cached[0] < 3:
            brain = cached[1]
        else:
            brain = b
            _brain_cache[int(uid)] = (time.time(), brain)
        try:
            ns = getattr(brain, "neural_state", None)
            out["neural"] = ns(uid) if callable(ns) else None
        except Exception as exc:  # noqa: BLE001
            out["neural_error"] = str(exc)[:120]
        try:
            out["leaders"] = [{k: x.get(k) for k in ("mode", "symbol", "tf", "n", "score", "exp_r")}
                              for x in brain.leaderboard(uid, limit=8)]
        except Exception:
            pass
        try:
            out["sessions"] = [{k: x.get(k) for k in ("label", "verdict", "n", "exp_r")}
                               for x in brain.session_report(uid)]
        except Exception:
            pass
        try:
            out["decisions"] = [{"kind": d.get("kind"), "detail": d.get("detail")}
                                for d in brain.decisions(uid, 10)]
        except Exception:
            pass
        try:
            out["today"] = brain.today_summary(uid)
        except Exception:
            pass
        try:
            rr = getattr(brain, "refinement_report", None)
            out["refinement"] = rr(uid) if callable(rr) else None
        except Exception as exc:  # noqa: BLE001
            out["refinement_error"] = str(exc)[:120]
    except Exception as exc:  # noqa: BLE001
        out["error"] = str(exc)[:160]
    try:
        from bot import live_validation
        out["validation"] = live_validation.summary(uid)
        out["validation_cycle"] = live_validation.last_cycle()
    except Exception as exc:  # noqa: BLE001
        out["validation_error"] = str(exc)[:120]
    return out


# ---------- backtest / strategy deck ----------
def _norm_winner(raw: Any, source: str, idx: int = 0) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    name = raw.get("name") or raw.get("mode") or raw.get("strategy") or raw.get("id") or f"strategy_{idx + 1}"
    wr = raw.get("win_rate", raw.get("winrate", raw.get("win_pct", 0.0)))
    wr = _safe_float(wr)
    if 0.0 < wr <= 1.0:
        wr *= 100.0
    pos = raw.get("positive_datasets_pct", raw.get("positive_pct", raw.get("robust_pct", 0.0)))
    pos = _safe_float(pos)
    if 0.0 < pos <= 1.0:
        pos *= 100.0
    params = raw.get("params") or raw.get("params_json") or {}
    if isinstance(params, str):
        try:
            params = json.loads(params)
        except Exception:
            params = {"raw": params[:120]}
    raw_title = raw.get("title") or raw.get("label")
    return {
        "name": str(name),
        "title": str(raw_title) if raw_title else str(name).replace("_", " ").title(),
        "family": str(raw.get("family") or raw.get("kind") or source),
        "source": source,
        "rank": int(_safe_float(raw.get("rank"), idx + 1)),
        "trades": int(_safe_float(raw.get("trades", raw.get("n", 0)))),
        "win_rate": round(wr, 2),
        "expectancy": round(_safe_float(raw.get("expectancy", raw.get("exp_r", raw.get("expectancy_r", 0.0)))), 3),
        "profit_factor": round(_safe_float(raw.get("profit_factor", raw.get("pf", 0.0))), 2),
        "total_r": round(_safe_float(raw.get("total_r", raw.get("net_r", 0.0))), 1),
        "max_dd": round(_safe_float(raw.get("max_dd", raw.get("max_drawdown_r", 0.0))), 1),
        "positive_pct": round(pos, 1),
        "timeframe": str(raw.get("timeframe") or raw.get("tf") or raw.get("best_tf") or ""),
        "params": params if isinstance(params, dict) else {},
        "code_of_honor": bool(raw.get("code_of_honor", raw.get("honor", source == "research"))),
        "verdict": str(raw.get("verdict") or ""),
    }


def backtest_payload() -> dict[str, Any]:
    out: dict[str, Any] = {"winners": [], "legacy": [], "modes": [], "variants_tested": 0,
                           "datasets": 0, "generated_at": "", "strategy_mode": "", "preset": None,
                           "files": [], "desk": []}
    try:
        from bot.models import SUPPORTED_STRATEGY_MODES, StrategySettings
        out["modes"] = sorted(SUPPORTED_STRATEGY_MODES)
    except Exception:
        pass
    uid = _uid()
    ucfg = _user_cfg(uid)
    if ucfg is not None:
        try:
            out["strategy_mode"] = str(ucfg.strategy.strategy_mode)
        except Exception:
            pass
    try:
        from bot.telegram_app import STRATEGY_MODE_NAMES, STRATEGY_PRESETS
        out["mode_names"] = {str(k): str(v) for k, v in dict(STRATEGY_MODE_NAMES).items()}
        out["presets"] = sorted(str(k) for k in dict(STRATEGY_PRESETS).keys())
    except Exception:
        out["mode_names"] = {}
        out["presets"] = []

    research = _read_json("research_results.json")
    if isinstance(research, dict):
        out["variants_tested"] = int(_safe_float(research.get("variants_tested", research.get("tested", 0))))
        out["datasets"] = int(_safe_float(research.get("datasets_count", research.get("datasets", 0) if isinstance(research.get("datasets"), (int, float)) else 0)))
        out["generated_at"] = str(research.get("generated_at", ""))
        rows = research.get("winners") or research.get("top5") or research.get("best") or research.get("strategies") or []
        if isinstance(rows, dict):
            rows = list(rows.values())
        for i, r in enumerate(rows[:12] if isinstance(rows, list) else []):
            w = _norm_winner(r, "research", i)
            if w:
                out["winners"].append(w)
        out["files"].append("research_results.json")
        tf = research.get("by_timeframe")
        if isinstance(tf, dict):
            out["by_timeframe"] = tf
    for tag in ("a", "b", "c"):
        data = _read_json(f"backtest_tune_{tag}.json")
        if isinstance(data, dict):
            for i, (mode, m) in enumerate(data.items()):
                if isinstance(m, dict):
                    w = _norm_winner({"mode": mode, **m, "code_of_honor": mode == "ronin_trinity"}, "legacy", i)
                    if w:
                        out["legacy"].append(w)
            out["files"].append(f"backtest_tune_{tag}.json")
    out["legacy"].sort(key=lambda x: -x["expectancy"])
    if not out["winners"] and out["presets"]:
        out["winners"] = [{"name": p, "title": p.replace("_", " ").title(), "family": "preset", "source": "preset",
                           "rank": i + 1, "trades": 0, "win_rate": 0.0, "expectancy": 0.0, "profit_factor": 0.0,
                           "total_r": 0.0, "max_dd": 0.0, "positive_pct": 0.0, "timeframe": "", "params": {},
                           "code_of_honor": p == "ronin_trinity", "verdict": ""}
                          for i, p in enumerate(out["presets"][:5])]
    try:
        from bot import desk
        out["desk"] = desk.library_cards() or []
    except Exception:  # noqa: BLE001 - the desk must never break the strategy deck
        out["desk"] = []
    try:
        from bot.desk_strategies import BEST_PF_MODE, BEST_PF_MODES, TUNED_MODES, get_strategy
        out["best_pf_mode"] = BEST_PF_MODE
        out["tuned_count"] = len(TUNED_MODES)
        rows = []
        for m in BEST_PF_MODES[:12]:
            s = get_strategy(m) or {}
            met = s.get("metrics") or {}
            tr = s.get("train") or {}
            te = s.get("test") or {}
            rows.append({
                "mode": m, "title": s.get("title") or m, "timeframe": s.get("timeframe") or "",
                "trades": int(met.get("trades") or 0), "profit_factor": float(met.get("profit_factor") or 0.0),
                "train_pf": float(tr.get("profit_factor") or 0.0), "test_pf": float(te.get("profit_factor") or 0.0),
                "win_rate": float(met.get("win_rate") or 0.0),
            })
        out["best_pf"] = rows
    except Exception:  # noqa: BLE001
        out["best_pf"] = []
    try:
        from bot.brain import Brain
        uid_all = _uid()
        if uid_all is not None:
            opts = (Brain.for_store(_ctx["store"]).settings(uid_all).get("allout") or {})
            tfs = list(opts.get("timeframes") or [])
            out["allout"] = {
                "scope": str(opts.get("scope", "all")),
                "style": str(opts.get("style", "all")),
                "setups": list(opts.get("setups") or []),
                "timeframes": tfs,
                "timeframes_custom": bool(opts.get("timeframes_custom")),
                "all_strategies": str(opts.get("scope", "all")) in {"all", "strategies"} and str(opts.get("style", "all")) == "all" and not (opts.get("setups") or []),
                "all_timeframes": bool(opts.get("timeframes_custom")) and len(tfs) >= 10,
            }
    except Exception:  # noqa: BLE001
        out["allout"] = {}
    return out


# ---------- quant desk ----------
def desk_payload() -> dict[str, Any]:
    """Board, seats, activity and library for the Mainframe Quant Desk view."""
    try:
        from bot import desk
        return desk.board()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)[:160], "stages": [], "seats": [], "activity": [],
                "cards": [], "library": [], "counts": {}, "roles": [], "docs": []}


# ---------- risk ----------
def risk_payload(uid: Any = None, status: dict[str, Any] | None = None) -> dict[str, Any]:
    uid = _uid() if uid is None else uid
    out: dict[str, Any] = {"available": False}
    ucfg = _user_cfg(uid)
    if ucfg is None:
        return out
    s = getattr(ucfg, "strategy", None)
    if s is None:
        return out
    equity = 0.0
    if status:
        equity = _safe_float(status.get("account_balance"))
    daily = _safe_float((status or {}).get("daily_realized_pnl"))
    limit = 0.0
    target = 0.0
    try:
        from bot.margin import resolve_daily_limit, resolve_daily_target
        limit = _safe_float(resolve_daily_limit(equity or None, s))
        target = _safe_float(resolve_daily_target(equity or None, s))
    except Exception:
        limit = _safe_float(getattr(s, "max_daily_loss", 0.0))
    out.update({
        "available": True,
        "symbol": str(getattr(s, "symbol", "")),
        "strategy_mode": str(getattr(s, "strategy_mode", "")),
        "risk_mode": str(getattr(s, "risk_mode", "auto")),
        "risk_value": _safe_float(getattr(s, "risk_value", 0.0)),
        "min_risk_percent": _safe_float(getattr(s, "min_risk_percent", 1.0)),
        "max_risk_percent": _safe_float(getattr(s, "max_risk_percent", 5.0)),
        "daily_loss_mode": str(getattr(s, "daily_loss_mode", "legacy")),
        "daily_loss_value": _safe_float(getattr(s, "daily_loss_value", 0.0)),
        "daily_target_mode": str(getattr(s, "daily_target_mode", "off")),
        "daily_target_value": _safe_float(getattr(s, "daily_target_value", 0.0)),
        "daily_loss_limit": round(limit, 2),
        "daily_target": round(target, 2),
        "max_trades_per_session": int(_safe_float(getattr(s, "max_trades_per_session", 0))),
        "max_trades_per_day": int(_safe_float(getattr(s, "max_trades_per_day", 0))),
        "cooldown_seconds": int(_safe_float(getattr(s, "cooldown_seconds", 0))),
        "trailing_stop_points": _safe_float(getattr(s, "trailing_stop_points", 0.0)),
        "trailing_activation_points": _safe_float(getattr(s, "trailing_activation_points", 0.0)),
        "daily_pnl": round(daily, 2),
        "daily_fees": round(_safe_float((status or {}).get("daily_fees")), 2),
        "loss_hit": bool(limit > 0 and daily <= -limit),
        "target_hit": bool(target > 0 and daily >= target),
        "trade_count": int(_safe_float((status or {}).get("trade_count", 0))),
    })
    return out


# ---------- freebuff ----------
def freebuff_payload() -> dict[str, Any]:
    out: dict[str, Any] = {"status": "idle", "task": "", "started": "", "ended": "", "tail": "", "history": [],
                           "volume": ""}
    try:
        from bot import freebuff_tasks
        st = freebuff_tasks.load_state() or {}
        out.update({k: st.get(k, out[k]) for k in ("status", "task", "started", "ended", "tail", "history")})
        try:
            out["volume"] = freebuff_tasks.volume_line()
        except Exception:
            pass
        try:
            # True when logged in OR when a saved login backup exists (restored at startup).
            out["login"] = bool(freebuff_tasks.is_logged_in(freebuff_tasks.freebuff_home()))
        except Exception:
            try:
                out["login"] = bool(freebuff_tasks.login_files(os.path.expanduser("~")))
            except Exception:
                pass
    except Exception as exc:  # noqa: BLE001
        out["error"] = str(exc)[:160]
    return out


def _curve_ts(value: Any) -> float:
    try:
        raw = float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0
    if raw > 1e11:
        raw /= 1000.0
    return raw if raw > 0 else 0.0


def _curve_label(ts: float) -> str:
    try:
        return time.strftime('%m-%d %H:%M', time.gmtime(float(ts))) if ts else ''
    except (TypeError, ValueError, OSError, OverflowError):
        return ''


def _curve_payload(source: str, label: str, points: list[dict[str, Any]],
                   now: float | None = None) -> dict[str, Any]:
    """Normalize a time-based equity/profit curve for the Mainframe chart."""
    clean: list[dict[str, Any]] = []
    for raw in points or []:
        if not isinstance(raw, dict):
            continue
        t = _curve_ts(raw.get('t') if raw.get('t') is not None else raw.get('ts'))
        if not t:
            continue
        equity = _safe_float(raw.get('equity'), _safe_float(raw.get('value'), 0.0))
        profit = _safe_float(raw.get('profit'), equity)
        clean.append({
            'ts': int(round(t)), 't': t,
            'equity': round(equity, 2), 'profit': round(profit, 2),
            'value': round(profit if source == 'profit' else equity, 2),
            'pnl': round(_safe_float(raw.get('pnl'), 0.0), 2),
            'symbol': str(raw.get('symbol') or ''), 'label': str(raw.get('label') or _curve_label(t)),
            **({'current': True} if raw.get('current') else {}),
        })
    clean.sort(key=lambda p: (p['t'], p['ts']))
    profit_pts = [{'ts': p['ts'], 't': p['t'], 'profit': p['profit'], 'value': p['profit'],
                   'label': p['label'], 'current': p.get('current', False)} for p in clean]
    return {
        'source': source, 'label': label, 'points': clean,
        'equity_points': clean, 'profit_points': profit_pts,
        'equity': [p['equity'] for p in clean], 'profit': [p['profit'] for p in clean],
        'timestamps': [p['ts'] for p in clean], 'times': [p['t'] for p in clean],
        'equity_curve': [p['equity'] for p in clean],
        'profit_curve': [p['profit'] for p in clean],
        'n': len(clean), 'count': len(clean),
        'start': clean[0]['t'] if clean else 0.0,
        'end': clean[-1]['t'] if clean else 0.0,
        'last_equity': clean[-1]['equity'] if clean else None,
        'last_profit': clean[-1]['profit'] if clean else None,
        'total_profit': clean[-1]['profit'] if clean else 0.0,
        'updated': float(now if now is not None else time.time()),
    }


def bot_equity_curve(rows: list[dict[str, Any]] | None, now: float | None = None) -> dict[str, Any]:
    """Bot equity curve over time from its own closed Brain trades (net P&L)."""
    points: list[dict[str, Any]] = []
    run = 0.0
    ordered = sorted((r for r in (rows or []) if isinstance(r, dict)),
                     key=lambda r: _curve_ts(r.get('closed_at') or r.get('opened_at')))
    for r in ordered:
        t = _curve_ts(r.get('closed_at') or r.get('opened_at'))
        net = _safe_float(r.get('net'), 0.0)
        run += net
        if t:
            points.append({'ts': int(round(t)), 't': t, 'equity': round(run, 2),
                           'profit': round(run, 2), 'pnl': round(net, 2),
                           'symbol': str(r.get('symbol') or ''), 'label': _curve_label(t)})
    return _curve_payload('bot', 'Bot cumulative net P&L', points, now)


def account_curve_from_snapshot(snap: dict[str, Any] | None, now: float | None = None) -> dict[str, Any]:
    """Account equity curve over time from a TradeLocker snapshot."""
    snap = snap if isinstance(snap, dict) else {}
    fetched = _curve_ts(snap.get('fetched')) or float(now if now is not None else time.time())
    points = snap.get('equity_points') or snap.get('equity_timeline') or []
    if not points and snap.get('equity_curve'):
        # Older cached snapshots hold only cumulative values. Keep them usable
        # on a synthetic time axis that ends at the snapshot time.
        vals = [_safe_float(v, 0.0) for v in snap.get('equity_curve') or []]
        vals = [v for v in vals if v == v]
        step = 3600.0
        start = fetched - max(0, len(vals) - 1) * step
        points = [{'ts': int(start + i * step), 't': start + i * step,
                   'equity': v, 'profit': v, 'pnl': 0.0} for i, v in enumerate(vals)]
    return _curve_payload('account', 'Account equity', list(points), fetched)


def account_curve_from_rows(rows: list[dict[str, Any]] | None, balance: Any = None,
                            now: float | None = None) -> dict[str, Any]:
    """Paper/local account curve over time from bot rows and the account balance."""
    ordered = sorted((r for r in (rows or []) if isinstance(r, dict)),
                     key=lambda r: _curve_ts(r.get('closed_at') or r.get('opened_at')))
    current_ts = float(now if now is not None else time.time())
    if not ordered:
        return _curve_payload('account', 'Account equity', [], current_ts)
    run = 0.0
    nets: list[tuple[float, float]] = []
    for r in ordered:
        t = _curve_ts(r.get('closed_at') or r.get('opened_at'))
        net = _safe_float(r.get('net'), 0.0)
        run += net
        nets.append((t, net))
    try:
        bal = float(balance) if balance is not None else None
    except (TypeError, ValueError):
        bal = None
    base = (bal - run) if bal is not None else 0.0
    points: list[dict[str, Any]] = []
    cum = 0.0
    for r, (t, net) in zip(ordered, nets):
        cum += net
        if not t:
            continue
        points.append({'ts': int(round(t)), 't': t, 'equity': round(base + cum, 2),
                       'profit': round(cum, 2), 'pnl': round(net, 2),
                       'symbol': str(r.get('symbol') or ''), 'label': _curve_label(t)})
    if points and bal is not None:
        last_t = points[-1]['t']
        end_t = current_ts if current_ts > last_t else last_t + 1.0
        points.append({'ts': int(round(end_t)), 't': end_t, 'equity': round(bal, 2),
                       'profit': round(run, 2), 'pnl': 0.0, 'symbol': '',
                       'label': _curve_label(end_t), 'current': True})
    return _curve_payload('account', 'Account equity', points, current_ts)


# ---------- trading terminal: account, journal, calendar, charts, backtest, news ----------
_TF_INTERVALS = {"1": "1", "5": "5", "15": "15", "30": "30", "60": "60", "240": "240", "D": "D",
                 "1m": "1", "5m": "5", "15m": "15", "30m": "30", "1h": "60", "4h": "240", "1d": "D"}
_TF_SECONDS = {"1": 60, "5": 300, "15": 900, "30": 1800, "60": 3600, "240": 14400, "D": 86400}
_TF_LABELS = {"1": "1m", "5": "5m", "15": "15m", "30": "30m", "60": "1h", "240": "4h", "D": "1D"}


def _tf_label(seconds: Any) -> str:
    try:
        t = int(seconds or 0)
    except (TypeError, ValueError):
        return ""
    if t <= 0:
        return ""
    if t % 86400 == 0:
        return f"{t // 86400}d"
    if t % 3600 == 0:
        return f"{t // 3600}h"
    if t % 60 == 0:
        return f"{t // 60}m"
    return f"{t}s"


def _chart_interval(raw: Any) -> str:
    key = str(raw or "").strip()
    if key in _TF_INTERVALS:
        return _TF_INTERVALS[key]
    try:
        sec = int(float(key))
    except (TypeError, ValueError):
        return ""
    if sec in _TF_SECONDS:
        return str(sec) if sec >= 60 else str(sec)
    for interval, seconds in sorted(_TF_SECONDS.items(), key=lambda kv: abs(kv[1] - sec)):
        if seconds <= sec * 1.5:
            return interval
    return "15"


def _active_plan(uid: Any = None) -> dict[str, Any]:
    """What is actively trading now: engine, markets, setups, timeframes and risk."""
    uid = _uid() if uid is None else uid
    out: dict[str, Any] = {"engine": "none", "active": False, "markets": [], "setups": [],
                           "picked_setups": [], "timeframes": [], "timeframe_labels": [],
                           "symbol": "", "risk": {}}
    ucfg = _user_cfg(uid)
    if ucfg is not None:
        try:
            s = ucfg.strategy
            out["risk"] = {
                "risk_mode": str(getattr(s, "risk_mode", "auto")),
                "risk_value": _safe_float(getattr(s, "risk_value", 0.0)),
                "min_risk_percent": _safe_float(getattr(s, "min_risk_percent", 0.0)),
                "max_risk_percent": _safe_float(getattr(s, "max_risk_percent", 0.0)),
                "daily_loss_limit": _safe_float(getattr(s, "max_daily_loss", 0.0)),
                "daily_target": _safe_float(getattr(s, "daily_target_value", 0.0)),
            }
        except Exception:
            out["risk"] = {}
    manager = _ctx.get("manager")
    if uid is None or manager is None:
        return out
    sc = None
    try:
        sc = manager.allout_scanner(int(uid))
    except Exception:
        sc = None
    if sc is not None and getattr(sc, "running", False):
        markets = list(getattr(sc, "markets", {}) or {})
        tfs = sorted({int(t) for t in (getattr(sc, "tfs", []) or []) if _safe_float(t) > 0})
        picks = list(getattr(sc, "modes", ()) or ()) if getattr(sc, "_picks", False) else []
        setups = list(picks)
        if not setups:
            try:
                from bot import chart_rules
                setups = [str(r.get("setup") or "") for r in chart_rules.RULES if r.get("setup")]
            except Exception:
                setups = []
        out.update({"engine": "allout", "active": True, "markets": markets, "setups": setups,
                    "picked_setups": picks, "timeframes": tfs,
                    "timeframe_labels": [_tf_label(t) for t in tfs],
                    "legacy_modes": bool(getattr(sc, "legacy_modes", False))})
        return out
    try:
        status = manager.status(int(uid))
    except Exception:
        status = None
    if status is not None and getattr(status, "running", False) and ucfg is not None:
        try:
            s = ucfg.strategy
            tf = int(getattr(s, "timeframe_seconds", 0) or 0)
            sym = str(getattr(status, "symbol", "") or getattr(s, "symbol", "") or "")
            out.update({"engine": "strategy", "active": True, "markets": [sym] if sym else [],
                        "setups": [str(getattr(s, "strategy_mode", "") or "")],
                        "picked_setups": [str(getattr(s, "strategy_mode", "") or "")],
                        "timeframes": [tf] if tf > 0 else [],
                        "timeframe_labels": [_tf_label(tf)] if tf > 0 else [], "symbol": sym})
        except Exception:
            pass
    return out


def _norm_trade(row: dict[str, Any]) -> dict[str, Any]:
    ctx = row.get("context") if isinstance(row.get("context"), dict) else {}
    side_raw = row.get("side")
    side = int(_safe_float(side_raw, 0.0))
    if not side:
        side = -1 if str(side_raw or "").strip().lower() in ("sell", "short", "s") else 1
    closed = _curve_ts(row.get("closed_at") or row.get("opened_at"))
    opened = _curve_ts(row.get("opened_at") or closed) or closed
    net = _safe_float(row.get("net"), 0.0)
    gross = _safe_float(row.get("gross"), net)
    fees = _safe_float(row.get("fees"), 0.0)
    risk = _safe_float(row.get("risk_money"), 0.0)
    rr = row.get("r")
    r_val = _safe_float(rr, 0.0) if rr not in (None, "") else (net / risk if risk > 0 else 0.0)
    stop = _safe_float(row.get("stop_price"), _safe_float(ctx.get("stop"), _safe_float(ctx.get("stop_price"), 0.0)))
    target = _safe_float(ctx.get("target"), _safe_float(ctx.get("target_price"), 0.0))
    label = str(row.get("setup_label") or "").strip()
    mode = str(row.get("mode") or "").strip()
    return {
        "id": int(_safe_float(row.get("id"), 0)), "symbol": str(row.get("symbol") or "").upper(),
        "side": side, "side_text": "LONG" if side > 0 else "SHORT", "mode": mode,
        "setup": label or mode or "Setup", "setup_label": label, "tf": int(_safe_float(row.get("tf"), 0)),
        "tf_text": _tf_label(row.get("tf")), "qty": _safe_float(row.get("qty"), 0.0),
        "entry": _safe_float(row.get("entry"), 0.0), "exit": _safe_float(row.get("exit"), 0.0),
        "stop": stop, "target": target, "gross": round(gross, 2), "fees": round(fees, 2),
        "net": round(net, 2), "risk_money": round(risk, 2), "r": round(r_val, 3),
        "r_mult": round(_safe_float(row.get("risk_mult"), 1.0), 2),
        "exit_reason": str(row.get("exit_reason") or ""), "note": str(row.get("note") or ""),
        "allout": bool(row.get("allout")), "executed": bool(row.get("executed")),
        "is_paper": bool(row.get("is_paper")), "account": str(row.get("account") or ("sim" if row.get("is_paper") else "")),
        "opened_ts": int(round(opened)) if opened else 0, "closed_ts": int(round(closed)) if closed else 0,
        "opened_at": _curve_label(opened), "closed_at": _curve_label(closed),
        "day": time.strftime("%Y-%m-%d", time.gmtime(closed)) if closed else "",
    }


def _brain_trades(uid: Any = None) -> list[dict[str, Any]]:
    uid = _uid() if uid is None else uid
    if uid is None or _ctx.get("store") is None:
        return []
    try:
        from bot.brain import Brain
        return Brain.for_store(_ctx["store"]).trades(int(uid)) or []
    except Exception:
        return []


def journal_payload(uid: Any = None, month: str | None = None) -> dict[str, Any]:
    """Account trade history, daily P&L calendar and auto-written journal entries."""
    out: dict[str, Any] = {"available": False, "trades": [], "calendar": [], "journal": [],
                           "months": [], "summary": {}, "summary_all": {}, "month": "", "note": ""}
    rows = [_norm_trade(r) for r in _brain_trades(uid) if isinstance(r, dict)]
    rows.sort(key=lambda r: (r["closed_ts"], r["id"]))
    if not rows:
        out["available"] = True
        out["note"] = "No closed trades are stored yet. Journal entries appear here after trades close."
        return out

    def _summary(items: list[dict[str, Any]]) -> dict[str, Any]:
        n = len(items)
        wins = [x for x in items if x["net"] > 0]
        losses = [x for x in items if x["net"] < 0]
        gross_win = sum(x["net"] for x in wins)
        gross_loss = -sum(x["net"] for x in losses)
        net = sum(x["net"] for x in items)
        best = max(items, key=lambda x: x["net"])
        worst = min(items, key=lambda x: x["net"])
        return {
            "trades": n, "wins": len(wins), "losses": len(losses), "scratch": n - len(wins) - len(losses),
            "win_rate": round(100.0 * len(wins) / n, 1) if n else 0.0,
            "net": round(net, 2), "gross": round(sum(x["gross"] for x in items), 2),
            "fees": round(sum(x["fees"] for x in items), 2),
            "avg_win": round(gross_win / len(wins), 2) if wins else 0.0,
            "avg_loss": round(-gross_loss / len(losses), 2) if losses else 0.0,
            "profit_factor": round(gross_win / gross_loss, 2) if gross_loss > 0 else (9.99 if gross_win > 0 else 0.0),
            "total_r": round(sum(x["r"] for x in items), 2),
            "best_trade": {"symbol": best["symbol"], "net": best["net"]},
            "worst_trade": {"symbol": worst["symbol"], "net": worst["net"]},
        }

    all_months = sorted({r["day"][:7] for r in rows if r["day"]})
    mon = str(month or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}", mon):
        mon = all_months[-1] if all_months else ""
    items = [r for r in rows if r["day"].startswith(mon)] if mon else rows
    out["available"] = True
    out["month"] = mon
    out["months"] = all_months
    out["summary"] = _summary(items)
    out["summary_all"] = _summary(rows)
    out["trades"] = list(reversed(items))[:400]

    by_day: dict[str, list[dict[str, Any]]] = {}
    for r in items:
        by_day.setdefault(r["day"], []).append(r)
    cal: list[dict[str, Any]] = []
    journal: list[dict[str, Any]] = []
    for day in sorted(by_day, reverse=True):
        day_rows = by_day[day]
        s = _summary(day_rows)
        cal.append({"date": day, "trades": s["trades"], "wins": s["wins"], "losses": s["losses"],
                    "net": s["net"], "r": s["total_r"],
                    "symbols": sorted({x["symbol"] for x in day_rows if x["symbol"]}),
                    "setups": sorted({x["setup"] for x in day_rows if x["setup"]})})
        result = "up" if s["net"] > 0 else ("down" if s["net"] < 0 else "flat")
        if s["net"] > 0:
            note = "Green day. The plan rules stayed in control."
        elif s["net"] < 0:
            note = "Red day. Review the exits and keep risk inside the plan limits."
        else:
            note = "Flat day. No profit or loss after fees."
        journal.append({
            "date": day, "result": result, "net": s["net"], "trades": s["trades"],
            "wins": s["wins"], "losses": s["losses"], "total_r": s["total_r"],
            "headline": (f"{s['trades']} trade{'s' if s['trades'] != 1 else ''} · "
                         f"{'+' if s['net'] >= 0 else '-'}${abs(s['net']):,.2f} · "
                         f"{s['wins']}W/{s['losses']}L"),
            "note": note,
            "trades": [{k: r[k] for k in ("id", "symbol", "side_text", "setup", "tf_text", "entry", "exit",
                                           "net", "r", "exit_reason", "closed_at")} for r in day_rows],
        })
    out["calendar"] = cal
    out["journal"] = journal[:90]
    out["note"] = "Stored closed-trade history. P&L is net of fees. Not a forecast."
    return out


def _ema_series(values: list[float], span: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    if not values or span <= 0:
        return out
    alpha = 2.0 / (span + 1.0)
    cur = float(values[0])
    out[0] = cur
    for i, value in enumerate(values[1:], 1):
        cur = (float(value) - cur) * alpha + cur
        out[i] = cur
    return out


def _rsi_series(closes: list[float], period: int = 14) -> list[float | None]:
    out: list[float | None] = [None] * len(closes)
    if len(closes) <= period:
        return out
    gains, losses = 0.0, 0.0
    for i in range(1, period + 1):
        diff = closes[i] - closes[i - 1]
        gains += max(diff, 0.0)
        losses += max(-diff, 0.0)
    avg_g = gains / period
    avg_l = losses / period
    out[period] = 100.0 if avg_l == 0 else 100.0 - 100.0 / (1.0 + avg_g / avg_l)
    for i in range(period + 1, len(closes)):
        diff = closes[i] - closes[i - 1]
        avg_g = (avg_g * (period - 1) + max(diff, 0.0)) / period
        avg_l = (avg_l * (period - 1) + max(-diff, 0.0)) / period
        out[i] = 100.0 if avg_l == 0 else 100.0 - 100.0 / (1.0 + avg_g / avg_l)
    return out


def _atr_series(bars: list[dict[str, Any]], period: int = 14) -> list[float | None]:
    out: list[float | None] = [None] * len(bars)
    if len(bars) <= period:
        return out
    trs: list[float] = []
    for i, b in enumerate(bars):
        h, l, c = _safe_float(b.get("h")), _safe_float(b.get("l")), _safe_float(b.get("c"))
        if i == 0:
            trs.append(h - l)
        else:
            prev = _safe_float(bars[i - 1].get("c"))
            trs.append(max(h - l, abs(h - prev), abs(l - prev)))
    cur = sum(trs[1:period + 1]) / period
    out[period] = cur
    for i in range(period + 1, len(bars)):
        cur = (cur * (period - 1) + trs[i]) / period
        out[i] = cur
    return out


def _profile_levels(bars: list[dict[str, Any]], bins: int = 24) -> dict[str, Any]:
    """Volume profile from bars: POC and 70% value area (bar data, not tick data)."""
    rows = [(b, _safe_float(b.get("h")), _safe_float(b.get("l")),
             _safe_float(b.get("c")), max(_safe_float(b.get("v")), 0.0)) for b in bars]
    if not rows:
        return {"poc": None, "vah": None, "val": None, "bins": []}
    lo = min(x[2] for x in rows)
    hi = max(x[1] for x in rows)
    if hi <= lo:
        return {"poc": lo, "vah": hi, "val": lo, "bins": []}
    step = (hi - lo) / bins
    vols = [0.0] * bins
    for b, h, l, c, v in rows:
        vol = v if v > 0 else 1.0
        typ = (h + l + c) / 3.0
        idx = max(0, min(bins - 1, int((typ - lo) / step)))
        vols[idx] += vol
    poc_i = max(range(bins), key=lambda i: vols[i])
    total = sum(vols)
    chosen = {poc_i}
    acc = vols[poc_i]
    while acc < total * 0.70 and len(chosen) < bins:
        left, right = poc_i - 1, poc_i + 1
        while left in chosen and left >= 0:
            left -= 1
        while right in chosen and right < bins:
            right += 1
        lv = vols[left] if left >= 0 else -1.0
        rv = vols[right] if right < bins else -1.0
        if lv < 0 and rv < 0:
            break
        pick = left if lv >= rv else right
        chosen.add(pick)
        acc += vols[pick]
    mid = lambda i: lo + (i + 0.5) * step
    bins_out = [{"lo": round(lo + i * step, 8), "hi": round(lo + (i + 1) * step, 8),
                 "vol": round(vols[i], 2)} for i in range(bins)]
    return {"poc": round(mid(poc_i), 8), "vah": round(mid(max(chosen)), 8),
            "val": round(mid(min(chosen)), 8), "bins": bins_out}


def _broker_chart_bars(sym: str, interval: str, limit: int) -> list[dict[str, float]]:
    """Completed candles from the connected AllOut broker feed, or [] if unavailable."""
    try:
        mgr = _ctx.get("manager")
        scanner = mgr.allout_scanner(_uid()) if mgr is not None else None
        client = getattr(scanner, "_client", None)
        getter = getattr(client, "get_candles", None)
        if not callable(getter):
            return []
        rows = getter(sym, str(interval), int(limit)) or []
    except Exception:  # noqa: BLE001 - chart falls back to the public market feed
        return []
    out: list[dict[str, float]] = []
    for row in rows:
        try:
            if not isinstance(row, dict):
                continue
            t = float(row.get("t", row.get("time", 0)) or 0)
            if 0 < t < 1e11:
                t *= 1000.0
            o = _safe_float(row.get("o", row.get("open")))
            h = _safe_float(row.get("h", row.get("high")))
            l = _safe_float(row.get("l", row.get("low")))
            c = _safe_float(row.get("c", row.get("close")))
            v = max(0.0, _safe_float(row.get("v", row.get("volume")), 0.0))
            if min(t, o, h, l, c) <= 0 or h < max(o, c) or l > min(o, c) or h < l:
                continue
            out.append({"t": int(t), "o": o, "h": h, "l": l, "c": c, "v": v})
        except Exception:  # noqa: BLE001
            continue
    out.sort(key=lambda b: b["t"])
    dedup: list[dict[str, float]] = []
    for b in out:
        if dedup and dedup[-1]["t"] == b["t"]:
            dedup[-1] = b
        else:
            dedup.append(b)
    return dedup[-int(limit):]


def chart_payload(symbol: Any = None, tf: Any = None, trade_id: Any = None,
                  limit: int = 220) -> dict[str, Any]:
    """OHLC bars with indicators, volume profile and optional trade levels for Chart Lab."""
    out: dict[str, Any] = {"ok": False, "symbol": "", "tf": "15", "tf_seconds": 900, "tf_label": "15m",
                           "bars": [], "indicators": {}, "levels": None, "last": None, "note": "",
                           "data_source": "", "synthetic": False, "last_bar_at": 0}
    trade = None
    tid = int(_safe_float(trade_id, 0)) if str(trade_id or "").strip() else 0
    if tid > 0:
        for row in _brain_trades():
            try:
                if int(row.get("id") or 0) == tid:
                    trade = _norm_trade(row)
                    raw_ctx = row.get("context") if isinstance(row.get("context"), dict) else {}
                    if not trade.get("target"):
                        trade["target"] = _safe_float(raw_ctx.get("target"), _safe_float(raw_ctx.get("target_price"), 0.0))
                    if not trade.get("target"):
                        plan_ctx = raw_ctx.get("plan") if isinstance(raw_ctx.get("plan"), dict) else {}
                        trade["target"] = _safe_float(plan_ctx.get("target"), _safe_float(plan_ctx.get("target_price"), 0.0))
                    if not trade.get("target"):
                        narr = raw_ctx.get("narrative")
                        text = str(narr.get("text") or "") if isinstance(narr, dict) else str(narr or "")
                        hit = re.search(r"\btarget\s+([0-9]+(?:\.[0-9]+)?)", text)
                        if hit:
                            trade["target"] = _safe_float(hit.group(1), 0.0)
                    break
            except (TypeError, ValueError):
                continue
    if trade is not None:
        if not symbol:
            symbol = trade.get("symbol") or ""
        if not tf:
            try:
                from bot.setup_cards import tf_interval
                tf = tf_interval(trade.get("tf"))
            except Exception:
                tf = "15"
        out["levels"] = {"trade_id": trade["id"], "side": trade["side"], "side_text": trade["side_text"],
                         "setup": trade["setup"], "tf_label": trade["tf_text"], "entry": trade["entry"],
                         "exit": trade["exit"], "stop": trade["stop"] or None,
                         "target": trade["target"] or None, "net": trade["net"], "r": trade["r"],
                         "closed_at": trade["closed_at"], "exit_reason": trade["exit_reason"],
                         "note": trade["note"]}
    sym = str(symbol or "").strip().upper()
    if not sym:
        try:
            sym = str(_user_cfg(_uid()).strategy.symbol or "").upper()
        except Exception:
            sym = ""
    if not sym:
        out["error"] = "Choose a symbol or a trade."
        return out
    interval = _chart_interval(tf) or "15"
    try:
        lim = max(80, min(int(limit or 220), 400))
    except (TypeError, ValueError):
        lim = 220
    bars = _broker_chart_bars(sym, interval, lim)
    data_source = "broker candles (same feed as live orders)" if len(bars) >= 2 else ""
    if len(bars) < 2:
        try:
            from bot import tradingview
            bars = tradingview.history_bars(sym, interval, lim) or []
            data_source = "Binance / MT5 spot / Yahoo real completed bars"
        except Exception as exc:  # noqa: BLE001
            out.update({"symbol": sym, "tf": interval, "error": f"Chart data failed: {type(exc).__name__}"})
            return out
    bars = [b for b in bars if isinstance(b, dict) and _safe_float(b.get("c")) > 0]
    if len(bars) < 2:
        out.update({"symbol": sym, "tf": interval, "error": "Not enough real bars for this symbol yet."})
        return out
    closes = [_safe_float(b.get("c")) for b in bars]
    vols = [_safe_float(b.get("v")) for b in bars]
    profiles = _profile_levels(bars)
    vwap: list[float | None] = []
    cum_pv = cum_v = 0.0
    for b in bars:
        h, l, c, v = _safe_float(b.get("h")), _safe_float(b.get("l")), _safe_float(b.get("c")), _safe_float(b.get("v"))
        typ = (h + l + c) / 3.0
        if v > 0:
            cum_pv += typ * v
            cum_v += v
        vwap.append(round(cum_pv / cum_v, 8) if cum_v > 0 else None)
    delta: list[float] = []
    for b in bars:
        o, h, l, c, v = (_safe_float(b.get(k)) for k in ("o", "h", "l", "c", "v"))
        rng = h - l
        delta.append(round(v * ((c - o) / rng if rng > 0 else 0.0), 2))
    cum_delta: list[float] = []
    acc = 0.0
    for d in delta:
        acc += d
        cum_delta.append(round(acc, 2))
    ema20 = _ema_series(closes, 20)
    ema50 = _ema_series(closes, 50)
    ema200 = _ema_series(closes, 200)
    rsi = _rsi_series(closes, 14)
    atr = _atr_series(bars, 14)
    clean_bars = [{"t": int(_safe_float(b.get("t"))), "o": _safe_float(b.get("o")), "h": _safe_float(b.get("h")),
                   "l": _safe_float(b.get("l")), "c": _safe_float(b.get("c")), "v": _safe_float(b.get("v"))} for b in bars]
    last = clean_bars[-1]
    open0 = clean_bars[0]["o"]
    out.update({
        "ok": True, "symbol": sym, "tf": interval, "tf_seconds": _TF_SECONDS.get(interval, 900),
        "tf_label": _TF_LABELS.get(interval, interval), "bars": clean_bars,
        "indicators": {
            "ema20": [None if x is None else round(x, 8) for x in ema20],
            "ema50": [None if x is None else round(x, 8) for x in ema50],
            "ema200": [None if x is None else round(x, 8) for x in ema200],
            "vwap": vwap, "rsi14": [None if x is None else round(x, 3) for x in rsi],
            "atr14": [None if x is None else round(x, 8) for x in atr],
            "volume": vols, "delta": delta, "cum_delta": cum_delta,
            "poc": profiles["poc"], "vah": profiles["vah"], "val": profiles["val"],
            "profile": profiles["bins"],
        },
        "last": {"price": last["c"], "open": open0,
                 "change_pct": round((last["c"] / open0 - 1.0) * 100.0, 2) if open0 else 0.0,
                 "rsi": None if rsi[-1] is None else round(rsi[-1], 2),
                 "atr": None if atr[-1] is None else round(atr[-1], 8),
                 "vwap": vwap[-1], "poc": profiles["poc"], "vah": profiles["vah"], "val": profiles["val"],
                 "delta": delta[-1], "cum_delta": cum_delta[-1], "bars": len(clean_bars)},
        "active_scope": _active_plan(),
        "data_source": data_source,
        "synthetic": False,
        "last_bar_at": int(last["t"]),
        "note": (("Completed candles from your connected broker feed, the same feed used for live orders. "
                 if data_source.startswith("broker") else
                 "Real completed market bars from the public feed. Connect and run AllOut on your broker for broker candles. ")
                + "No synthetic or random prices. EMA/VWAP/RSI/ATR use the loaded bars. "
                "Delta and volume profile use bar volume as a proxy, not tick order flow."),
    })
    return out


def _parse_econ_calendar(raw: Any) -> list[dict[str, Any]]:
    """Normalize Forex Factory style JSON events into UTC sorted rows."""
    out: list[dict[str, Any]] = []
    if not isinstance(raw, list):
        return out
    for row in raw:
        if not isinstance(row, dict):
            continue
        title = str(row.get("title") or row.get("event") or "").strip()
        if not title:
            continue
        date_raw = str(row.get("date") or "").strip()
        dt = None
        try:
            dt = datetime.fromisoformat(date_raw.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            dt = dt.astimezone(timezone.utc)
        except Exception:
            dt = None
        out.append({
            "title": title[:180], "country": str(row.get("country") or "").strip().upper()[:8],
            "impact": str(row.get("impact") or "Low").strip().title(),
            "forecast": str(row.get("forecast") or "").strip()[:24],
            "previous": str(row.get("previous") or "").strip()[:24],
            "actual": str(row.get("actual") or "").strip()[:24],
            "date": dt.strftime("%Y-%m-%d %H:%M") if dt else date_raw[:24],
            "day": dt.strftime("%Y-%m-%d") if dt else date_raw[:10],
            "ts": int(dt.timestamp()) if dt else 0,
        })
    out.sort(key=lambda x: (x["ts"] or 9e18, x["country"], x["title"]))
    return out


_ECON_LOCK = threading.Lock()
_ECON_CACHE: dict[str, Any] = {"ts": 0.0, "items": [], "error": "", "warming": False}
_ECON_URLS = ("https://nfs.faireconomy.media/ff_calendar_thisweek.json",
              "https://nfs.faireconomy.media/ff_calendar_nextweek.json")


def _econ_worker() -> None:
    items: list[dict[str, Any]] = []
    err = ""
    for url in _ECON_URLS:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 tlbot-mainframe"})
            with urllib.request.urlopen(req, timeout=8) as resp:
                raw = json.loads(resp.read().decode("utf-8", "replace"))
            items.extend(_parse_econ_calendar(raw))
        except Exception as exc:  # noqa: BLE001
            err = f"Calendar feed unavailable ({type(exc).__name__})."
    seen: set[tuple[Any, ...]] = set()
    deduped: list[dict[str, Any]] = []
    for it in items:
        key = (it.get("ts"), it.get("country"), it.get("title"))
        if key not in seen:
            seen.add(key)
            deduped.append(it)
    with _ECON_LOCK:
        _ECON_CACHE["warming"] = False
        if deduped:
            _ECON_CACHE.update(ts=time.time(), items=deduped[:300], error="")
        else:
            _ECON_CACHE["error"] = err or _ECON_CACHE.get("error") or "Calendar feed unavailable."


def economic_calendar() -> dict[str, Any]:
    now = time.time()
    with _ECON_LOCK:
        if _ECON_CACHE["items"] and now - float(_ECON_CACHE["ts"] or 0) < 1800:
            return dict(_ECON_CACHE)
        if not _ECON_CACHE["warming"]:
            _ECON_CACHE["warming"] = True
            threading.Thread(target=_econ_worker, name="mainframe-econ", daemon=True).start()
        return dict(_ECON_CACHE)


def news_payload(limit: int = 14) -> dict[str, Any]:
    """Top market headlines and the economic calendar (cached, non-blocking)."""
    items: list[dict[str, Any]] = []
    news_ts = 0.0
    news_err = ""
    warming = False
    try:
        from bot import nova
        res = nova.news_headlines(max(1, min(int(limit or 14), 30))) or {}
        items = [{"title": str(x.get("title") or ""), "url": str(x.get("url") or ""),
                  "source": str(x.get("source") or ""), "published": str(x.get("published") or "")}
                 for x in (res.get("items") or []) if isinstance(x, dict) and x.get("title")][:limit]
        news_ts = _safe_float(res.get("ts"))
        news_err = str(res.get("error") or "")
        warming = bool(res.get("warming"))
    except Exception as exc:  # noqa: BLE001
        news_err = f"News unavailable ({type(exc).__name__})."
    cal = economic_calendar()
    return {"headlines": items, "top_stories": items[:5], "news_ts": news_ts, "news_error": news_err,
            "news_warming": warming, "calendar": list(cal.get("items") or []),
            "calendar_ts": _safe_float(cal.get("ts")), "calendar_warming": bool(cal.get("warming")),
            "calendar_error": str(cal.get("error") or ""),
            "note": "Headlines and calendar are research only, not financial advice. Calendar times are UTC."}


def backtest_lab_payload(modes: Any = None, risk_pct: Any = None, goal_pct: Any = None,
                         max_loss_pct: Any = None, daily_loss_pct: Any = None,
                         trades_per_day: Any = None, trials: Any = None, balance: Any = None,
                         style: Any = None) -> dict[str, Any]:
    """Real-bar replay stats, PnL path and eval-pass odds from current R samples."""
    out: dict[str, Any] = {"available": False, "modes": [], "selected": [], "eval": None,
                           "equity_curve": [], "params": {}, "note": "", "data": {},
                           "curve_source": "", "curve_real": False, "style": None,
                           "style_fit": None, "style_target": None}
    try:
        from bot import youpick
        raw_modes = youpick.current_prop_data()
        meta = _read_json("prop_backtest.json") or {}
    except Exception:  # noqa: BLE001 - fall back to the stored file below
        youpick = None
        meta = _read_json("prop_backtest.json") or {}
        raw_modes = meta.get("modes") if isinstance(meta, dict) else {}
    if not isinstance(raw_modes, dict):
        raw_modes = {}
    rows: list[dict[str, Any]] = []
    for mode, info in raw_modes.items():
        if not isinstance(info, dict):
            continue
        qs = []
        for x in info.get("qs") or []:
            v = _safe_float(x, float("nan"))
            if v == v:
                qs.append(round(v, 6))
        path: list[dict[str, float]] = []
        for p in info.get("path") or []:
            if isinstance(p, dict) and isinstance(p.get("r"), (int, float)):
                path.append({"t": float(p.get("t") or 0.0), "r": float(p["r"])})
        updated = _safe_float(info.get("updated_at"), 0.0)
        if not updated:
            lt = _safe_float(info.get("last_t"), 0.0)
            updated = lt / 1000.0 if lt > 1e11 else lt
        fresh = bool(info.get("fresh"))
        rows.append({
            "mode": str(mode), "trades": int(_safe_float(info.get("trades"), 0)),
            "win_rate": round(_safe_float(info.get("win_rate")), 1),
            "expectancy": round(_safe_float(info.get("expectancy")), 4),
            "profit_factor": round(_safe_float(info.get("profit_factor")), 3),
            "avg_win": round(_safe_float(info.get("avg_win")), 4),
            "avg_loss": round(_safe_float(info.get("avg_loss")), 4),
            "max_win_r": round(_safe_float(info.get("max_win_r")), 2),
            "min_loss_r": round(_safe_float(info.get("min_loss_r")), 2),
            "fresh": fresh, "source": str(info.get("source") or "historical backtest"),
            "updated_at": round(updated, 1), "markets": int(_safe_float(info.get("markets"), 0)),
            "has_qs": bool(qs), "qs": qs, "path": path,
        })
    rows.sort(key=lambda r: (-r["expectancy"], -r["profit_factor"], r["mode"]))
    out["modes"] = [{k: v for k, v in r.items() if k not in ("qs", "path")} for r in rows]
    fresh_rows = [r for r in rows if r["fresh"]]
    out["data"] = {
        "static_generated_at": str((meta or {}).get("generated_at") or "") if isinstance(meta, dict) else "",
        "latest_update": max((r["updated_at"] for r in rows), default=0.0),
        "fresh_modes": len(fresh_rows), "total_modes": len(rows),
        "fresh_trades": sum(r["trades"] for r in fresh_rows),
        "method": ("real completed bars, next-bar open entry, stop before target, costs included; "
                   "broker-connected replay uses broker candles and live spread"),
    }
    if not rows:
        out["error"] = "No backtest data is available."
        return out
    rp = max(0.05, min(_safe_float(risk_pct, 0.5), 10.0))
    gp = max(1.0, min(_safe_float(goal_pct, 8.0), 100.0))
    ml = max(1.0, min(_safe_float(max_loss_pct, 5.0), 20.0))
    dl = max(0.5, min(_safe_float(daily_loss_pct, 2.0), 10.0))
    tpd = max(1, min(int(_safe_float(trades_per_day, 4)), 50))
    tr = max(200, min(int(_safe_float(trials, 800)), 3000))
    bal = max(100.0, min(_safe_float(balance, 50000.0), 10_000_000.0))
    requested: list[str] = []
    if isinstance(modes, (list, tuple)):
        requested = [str(x).strip() for x in modes if str(x).strip()]
    elif modes:
        requested = [x.strip() for x in str(modes).split(",") if x.strip()]
    style_norm = str(style or "").strip().lower()
    style_fit = None
    if youpick is not None and style_norm in getattr(youpick, "STYLES", ()):
        elig = [c for c in youpick._candidates({}, [], prop_data=raw_modes) if youpick._prop_ok(c)]
        if not elig:
            elig = [c for c in youpick._candidates({}, [], prop_data=raw_modes)
                    if (c.get("prop") or {}).get("qs")]
        fit = youpick._fit_pass(elig, int(youpick.STYLE_PICKS[style_norm]), tpd, gp, ml, dl,
                                style=style_norm)
        if fit.get("picks"):
            requested = [str(c.get("mode")) for c in fit["picks"]]
            rp = max(0.05, min(float(fit.get("risk") or rp), 10.0))
            gp = max(1.0, min(float(fit.get("goal") or gp), 100.0))
            style_fit = {
                "style": style_norm, "pass_pct": float(fit.get("pass") or 0.0),
                "fail_pct": float(fit.get("fail") or 0.0), "days": fit.get("days"),
                "pass_target": float(fit.get("pass_target") or 95.0),
                "days_target": float(fit.get("days_target") or 15.0),
                "days_direction": str(fit.get("days_direction") or "max"),
                "target_met": bool(fit.get("target_met")), "days_met": bool(fit.get("days_met")),
                "risk_pct": rp, "goal_pct": gp, "goal_requested": float(fit.get("goal_requested") or gp),
            }
            out["style"] = style_norm
            out["style_fit"] = style_fit
            out["style_target"] = {k: style_fit[k] for k in
                                   ("pass_target", "days_target", "days_direction", "target_met", "days_met")}
    by_mode = {r["mode"]: r for r in rows}
    picked = [by_mode[m] for m in requested if m in by_mode and by_mode[m]["has_qs"]][:10]
    if not picked and style_fit is None:
        active = _active_plan()
        active_names = [m for m in (active.get("picked_setups") or []) if m in by_mode and by_mode[m]["has_qs"]]
        picked = [by_mode[m] for m in active_names][:8]
    if not picked:
        picked = [r for r in rows if r["has_qs"]][:3]
    if not picked:
        out["error"] = "No selected mode has R samples for an eval simulation."
        return out
    pool: list[float] = []
    for r in picked:
        pool.extend(r["qs"])
    out.update({"available": True,
                "selected": [{k: v for k, v in r.items() if k not in ("qs", "path")} for r in picked],
                "params": {"modes": [r["mode"] for r in picked], "risk_pct": rp, "goal_pct": gp,
                           "max_loss_pct": ml, "daily_loss_pct": dl, "trades_per_day": tpd,
                           "trials": tr, "balance": bal, "pool_size": len(pool),
                           "style": style_norm or None}})
    try:
        n_day = youpick._day_trades(len(picked), tpd) if youpick is not None else max(1, min(tpd, len(picked) * 2))
        ev = youpick._pass_sim(pool, rp, gp, ml, dl, n_day, trials=tr) if youpick is not None else {"pass": 0.0, "fail": 0.0, "timeout": 100.0, "days": None}
        target = float((style_fit or {}).get("pass_target") or (getattr(youpick, "PASS_MIN", 95.0) if youpick else 95.0))
        out["eval"] = {**ev, "horizon_days": int(getattr(youpick, "PASS_HORIZON_DAYS", 63) if youpick else 63),
                       "min_days": int(getattr(youpick, "PASS_MIN_DAYS", 3) if youpick else 3),
                       "consistency_pct": round(100.0 * float(getattr(youpick, "PASS_CONSISTENCY", 0.4) if youpick else 0.4), 1),
                       "n_day": n_day, "pass_target": target}
        if style_fit is not None:
            days_val = ev.get("days")
            style_fit.update({"pass_pct": float(ev.get("pass") or 0.0),
                              "fail_pct": float(ev.get("fail") or 0.0), "days": days_val})
            style_fit["target_met"] = bool(style_fit["pass_pct"] >= target - 0.05)
            dt = float(style_fit.get("days_target") or 15.0)
            style_fit["days_met"] = bool(
                days_val is not None and ((float(days_val) >= dt - 0.05)
                                          if style_fit.get("days_direction") == "min"
                                          else (float(days_val) <= dt + 0.05)))
            out["style_fit"] = style_fit
            out["style_target"] = {k: style_fit[k] for k in
                                   ("pass_target", "days_target", "days_direction", "target_met", "days_met")}
    except Exception as exc:  # noqa: BLE001
        out["eval"] = {"error": f"Simulation failed: {type(exc).__name__}", "pass": 0.0, "fail": 0.0, "timeout": 100.0}
    eq = bal
    curve = [{"i": 0, "equity": round(eq, 2), "pnl": 0.0, "r": 0.0, "cum_r": 0.0, "label": "Start"}]
    cum_r = 0.0
    real_path: list[dict[str, float]] = []
    if all(r["fresh"] for r in picked):
        for r in picked:
            real_path.extend(r["path"])
        real_path.sort(key=lambda x: x["t"])
        real_path = real_path[-180:]
    if len(real_path) >= 2:
        seq = [(float(p["r"]), float(p["t"])) for p in real_path]
        curve_source = "real-bar replay trades"
    else:
        steps = min(180, max(40, (out.get("eval") or {}).get("n_day", 4) * 22))
        seq = [(float(pool[i % len(pool)]), 0.0) for i in range(steps)]
        curve_source = "stored outcome distribution replay (not chronological)"
    for i, (r_val, t_val) in enumerate(seq, 1):
        pnl = eq * (rp / 100.0) * r_val
        eq = max(0.01, eq + pnl)
        cum_r += r_val
        label = f"Trade {i}"
        if t_val > 0:
            try:
                ts = t_val / 1000.0 if t_val > 1e11 else t_val
                label = datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M")
            except Exception:  # noqa: BLE001
                label = f"Trade {i}"
        curve.append({"i": i, "equity": round(eq, 2), "pnl": round(pnl, 2), "r": round(r_val, 3),
                      "cum_r": round(cum_r, 3), "label": label})
    out["equity_curve"] = curve
    out["curve_source"] = curve_source
    out["curve_real"] = bool(len(real_path) >= 2)
    fresh_selected = sum(1 for r in picked if r["fresh"])
    sources = sorted({str(r.get("source") or "") for r in picked if r.get("source")})
    broker_rows = sum(1 for r in picked if str(r.get("source") or "").startswith("broker candles"))
    feed_note = (f"{broker_rows}/{len(picked)} selected setups replay on your broker's candles with live spread; "
                 if broker_rows else "No selected setup used broker candles yet; run AllOut on your broker to fill them. ")
    out["note"] = (
        f"Real completed bars replayed through the real setup code: next-bar open entry, stop before target, costs included. "
        f"{feed_note}Pass odds are a Monte Carlo simulation. {fresh_selected}/{len(picked)} selected setups use fresh live replay "
        f"({', '.join(sources) if sources else 'stored data'}); the rest use the stored historical backtest. "
        "Simulated replay fills, not logged broker fills, and not a forecast. No result is guaranteed."
    )
    return out


def state() -> dict:
    out: dict[str, Any] = {"uid": _uid(), "mode": cfg()["mode"], "local": {"relay": relay_online(),
           "url": bool(cfg()["local_url"]), "models": _agent["models"], "model": cfg()["local_model"]},
           "gemini": bool(os.getenv("GEMINI_API_KEY")), "lessons": cfg()["lessons"][-6:],
           "server_time": time.time()}
    uid = out["uid"]
    try:
        from bot import nova
        out["nova"] = nova.status()
        out["today_breakdown"] = nova.today_breakdown(uid=uid, store=_ctx.get("store"), wait=False)
    except Exception as exc:  # noqa: BLE001
        out["nova"] = {"name": "Nova", "mode": "offline", "error": str(exc)[:120]}
        out["today_breakdown"] = {"available": False, "reason": "nova unavailable", "worked": [], "improve": []}
    if uid is None:
        out["freebuff"] = freebuff_payload()
        return out
    status_dict: dict[str, Any] | None = None
    try:
        s = _ctx["manager"].status(uid)
        fields = ("running", "symbol", "last_price", "position", "entry_price", "account_balance", "unrealized_pnl",
                  "total_pnl", "trade_count", "daily_realized_pnl", "stop_loss_price", "take_profit_price", "last_error",
                  "daily_fees", "loss_streak")
        status_dict = {k: getattr(s, k, None) for k in fields}
        out["status"] = status_dict
    except Exception as exc:  # noqa: BLE001
        out["status_err"] = str(exc)[:120]
    snap: dict[str, Any] = {}
    brain_rows: list[dict[str, Any]] = []
    ucfg_broker = _user_cfg(uid)
    is_tl = (ucfg_broker is not None and str(getattr(ucfg_broker, "broker", "") or "").lower() == "tradelocker")
    if is_tl:
        out["broker_view"] = True
        if getattr(ucfg_broker, "credentials", None) and getattr(ucfg_broker, "account_id", None):
            try:
                from bot import account_report
                snap = account_report.account_snapshot(ucfg_broker, ttl=30, wait=False)
            except Exception as exc:  # noqa: BLE001
                out["broker_err"] = str(exc)[:160]
                snap = {}
        if snap:
            try:
                from bot import account_report
                if status_dict is not None:
                    account_report.apply_snapshot(status_dict, snap)
                    out["status"] = status_dict
            except Exception:  # noqa: BLE001
                pass
            out["broker"] = {k: snap.get(k) for k in (
                "account", "account_mode", "balance", "equity", "open_net_pnl", "today_gross", "today_fees",
                "today_net", "today_count", "today_wins", "today_losses", "week_gross", "week_count",
                "month_gross", "month_count", "all_time_gross", "all_time_count",
                "equity_points", "profit_points", "fetched")}
        elif status_dict is not None:
            # Never show the bot paper ledger as the broker account view.
            for key in ("daily_realized_pnl", "total_pnl", "unrealized_pnl", "daily_fees"):
                status_dict[key] = None
            status_dict["trade_count"] = 0
            out["status"] = status_dict
        from bot import nova
        bd = out.get("today_breakdown") or {}
        out["trades"] = int(snap.get("today_count") or 0) if snap else 0
        out["wins"] = int(snap.get("today_wins") or 0) if snap else 0
        if snap and bd.get("available"):
            out["today"] = nova.format_today(bd)
        elif snap:
            out["today"] = "Broker closed-position history is unavailable right now. Tap refresh."
        else:
            out["today"] = "Broker data is unavailable right now. Tap refresh."
    try:
        from bot.brain import Brain
        b = Brain.for_store(_ctx["store"])
        rows = b.trades(uid)
        brain_rows = rows
        if not is_tl:
            out["trades"] = len(rows)
            out["wins"] = sum(1 for r in rows if (r.get("net") or 0) > 0)
            out["today"] = b.today_summary(uid)
        out["leaders"] = [{k: x.get(k) for k in ("mode", "symbol", "tf", "n", "score", "exp_r")} for x in b.leaderboard(uid, limit=6)]
        out["sessions"] = [{k: x.get(k) for k in ("label", "verdict", "n", "exp_r")} for x in b.session_report(uid)]
        out["decisions"] = [{"kind": d.get("kind"), "detail": d.get("detail")} for d in b.decisions(uid, 8)]
        try:
            ns = getattr(b, "neural_state", None)
            out["neural"] = ns(uid) if callable(ns) else None
        except Exception:
            out["neural"] = None
        try:
            rr = getattr(b, "refinement_report", None)
            out["refinement"] = rr(uid) if callable(rr) else None
        except Exception:
            out["refinement"] = None
    except Exception as exc:  # noqa: BLE001
        out["brain_err"] = str(exc)[:120]
    try:
        from bot import live_validation
        out["validation"] = live_validation.summary(uid)
        out["validation_cycle"] = live_validation.last_cycle()
    except Exception:
        out["validation"] = None
    # Time-based curves: one for the broker/account, one for the bot itself.
    now_curve = time.time()
    try:
        if is_tl:
            account_curve = account_curve_from_snapshot(snap, now_curve) if snap else _curve_payload(
                "account", "Account equity", [], now_curve)
        else:
            bal = None
            if status_dict is not None and status_dict.get("account_balance") is not None:
                bal = status_dict.get("account_balance")
            account_curve = account_curve_from_rows(brain_rows, bal, now_curve)
        bot_curve = bot_equity_curve(brain_rows, now_curve)
        out["equity_curves"] = {"account": account_curve, "bot": bot_curve}
        out["curves"] = out["equity_curves"]
        out["account_curve"] = account_curve
        out["bot_curve"] = bot_curve
        out["account_equity_curve"] = account_curve["points"]
        out["bot_equity_curve"] = bot_curve["points"]
        out["account_profit_curve"] = account_curve["profit_points"]
        out["bot_profit_curve"] = bot_curve["profit_points"]
        out["account_equity"] = account_curve["equity"]
        out["bot_equity"] = bot_curve["equity"]
        out["account_profit"] = account_curve["profit"]
        out["bot_profit"] = bot_curve["profit"]
        out["equity_curves_points"] = {"account": account_curve["points"], "bot": bot_curve["points"]}
        out["equity_profit_curves"] = out["equity_curves"]
        out["equity_source_default"] = "account" if account_curve["points"] else "bot"
        if is_tl:
            out["equity"] = (snap.get("equity_curve") or []) if snap else []
        else:
            out["equity"] = bot_curve["equity"][-160:]
    except Exception as exc:  # noqa: BLE001
        out["curve_err"] = str(exc)[:120]
        out.setdefault("equity_curves", {"account": _curve_payload("account", "Account equity", [], now_curve),
                                         "bot": _curve_payload("bot", "Bot cumulative net P&L", [], now_curve)})
        out.setdefault("equity", [])
    try:
        out["risk"] = risk_payload(uid, status_dict)
    except Exception as exc:  # noqa: BLE001
        out["risk"] = {"available": False, "error": str(exc)[:120]}
    try:
        out["freebuff"] = freebuff_payload()
    except Exception:
        out["freebuff"] = {"status": "idle"}
    try:
        out["strategy_mode"] = str(_user_cfg(uid).strategy.strategy_mode)
    except Exception:
        out["strategy_mode"] = ""
    try:
        # Active rules: the only setups that may trade, with live/replay stats
        # and the learning guard state (read fresh from disk for the web view).
        from bot import chart_rules
        out["active_rules"] = chart_rules.rule_report(uid, fresh=True)
        out["active_plan"] = dict(chart_rules.PORTFOLIO, ids=chart_rules.active_ids())
    except Exception as exc:  # noqa: BLE001
        out["active_rules"] = []
        out["active_plan"] = {"available": False, "error": str(exc)[:120]}
    try:
        out["active_scope"] = _active_plan(uid)
    except Exception as exc:  # noqa: BLE001
        out["active_scope"] = {"engine": "none", "active": False, "markets": [], "setups": [],
                               "picked_setups": [], "timeframes": [], "timeframe_labels": [], "error": str(exc)[:120]}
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
        from bot import nova_identity
        txt, _ = ultron.complete(nova_identity.PRIME_SYSTEM +
                                 "\n\nTASK — RISK LESSONS: Output 3 short, specific, evidence-based lessons "
                                 "(max 25 words each), one per line, no numbering. Only claim what the numbers support; "
                                 "say 'not enough data' where n is small.", brief, tier="smart", max_tokens=600, timeout=90)
    except Exception as exc:  # noqa: BLE001
        log.info("learn skipped: %s", exc)
        return
    lines = [l.strip("-• ").strip() for l in txt.splitlines() if l.strip()][:3]
    for l in lines:
        advisor.record_learning("EDGE LESSON: " + l, importance=8)
    c["lessons"] = (c["lessons"] + [{"ts": int(time.time()), "t": l} for l in lines])[-30:]
    c["learn_seen"] = n
    save(c)


def _keepalive_loop(urls: list[str], interval: float) -> None:
    """Keep a Render free web service awake. Telegram polling is outbound, so it
    does not count as inbound traffic; Render sleeps after 15 idle minutes."""
    if not urls:
        log.warning("Keepalive off: set PUBLIC_URL or KEEPALIVE_URL to the public https URL.")
        return
    log.info("Keepalive every %.0fs via %s/mf/health", interval, urls[0])
    ok_base = ""
    last_warn = 0.0
    first = True
    while True:
        time.sleep(10.0 if first else interval)
        first = False
        base = ""
        for attempt in range(3):
            base = ping_keepalive(urls)
            if base:
                break
            if attempt < 2:
                time.sleep(4.0)
        if base:
            if base != ok_base:
                log.info("Keepalive OK via %s/mf/health", base)
            ok_base = base
        else:
            ok_base = ""
            if time.time() - last_warn >= 600:
                last_warn = time.time()
                log.warning("Keepalive ping failed. Check PUBLIC_URL / KEEPALIVE_URL: %s", ", ".join(urls))


def _keepalive_forever(urls: list[str], interval: float) -> None:
    """Restart the keepalive loop if it ever stops on an unexpected error."""
    while urls:
        try:
            _keepalive_loop(urls, interval)
        except Exception:  # noqa: BLE001 - keep the pings alive at all costs
            log.exception("Keepalive loop failed; restarting in 5s")
        time.sleep(5.0)


def _learn_loop() -> None:
    time.sleep(300)
    while True:
        try:
            learn_once()
        except Exception as exc:  # noqa: BLE001 - learning must never stop the bot
            log.info("learn skipped: %s", exc)
        time.sleep(6 * 3600)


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

    @app.get("/mf/desk")
    def desk_page():
        return send_from_directory(web, "desk.html")

    _PAGES = {"nova", "overview", "markets", "strategies", "brain", "risk", "agents",
              "models", "ai", "freebuff", "chat", "account", "charts", "backtest", "news"}

    @app.get("/mf/<page_name>")
    def named_page(page_name: str):
        if page_name not in _PAGES:
            return jsonify({"error": "not found"}), 404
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
        try:
            if pw and secrets.compare_digest(str((request.get_json(silent=True) or {}).get("password", "")), pw):
                session["mf"] = True
                session.permanent = True
                return jsonify({"ok": True})
        except Exception:
            pass
        return jsonify({"ok": False}), 401

    @app.post("/mf/api/logout")
    def plogout():
        try:
            session.clear()
        except Exception:
            pass
        return jsonify({"ok": True})

    @app.get("/mf/api/state")
    @guard
    def st():
        return jsonify(state())

    @app.get("/mf/api/nova")
    @guard
    def api_nova():
        try:
            from bot import nova
            light = str(request.args.get("light", "")).strip().lower() in ("1", "true", "yes")
            return jsonify(nova.panel_payload(uid=_uid(), store=_ctx.get("store"), include_static=not light))
        except Exception as exc:  # noqa: BLE001
            return jsonify({"status": {"name": "Nova", "mode": "offline", "error": str(exc)[:160]},
                            "roster": {"count": 0, "teams": []}, "neuron": {"nodes": [], "links": []},
                            "today": {"available": False, "worked": [], "improve": []},
                            "news": {"items": []}, "error": str(exc)[:160]})

    @app.get("/mf/api/nova/history")
    @guard
    def api_nova_history():
        try:
            from bot import nova
            return jsonify(nova.chat_history_payload(20))
        except Exception as exc:  # noqa: BLE001
            return jsonify({"messages": [], "error": str(exc)[:160]})

    @app.get("/mf/api/nova/roster")
    @guard
    def api_nova_roster():
        try:
            from bot import nova
            return jsonify(nova.roster_payload())
        except Exception as exc:  # noqa: BLE001
            return jsonify({"count": 0, "teams": [], "error": str(exc)[:160]})

    @app.post("/mf/api/nova/ask")
    @guard
    def api_nova_ask():
        try:
            from bot import nova
            d = request.get_json(silent=True) or {}
            q = str(d.get("message") or d.get("q") or "")[:4000].strip()
            mode = str(d.get("mode") or "auto").strip().lower()[:20]
            ctx_extra = str(d.get("context") or "")[:2500]
            uid = _uid()
            res = nova.ask(q, mode, uid=uid, store=_ctx.get("store"), manager=_ctx.get("manager"),
                           context=ctx_extra)
            if not isinstance(res, dict):
                res = {"ok": False, "reply": "Nova returned an empty result."}
            return jsonify(res)
        except Exception as exc:  # noqa: BLE001
            return jsonify({"ok": False, "reply": "Nova could not answer right now: " + str(exc)[:180],
                            "agents": [], "stages": [], "count": 0, "model": ""})

    @app.get("/mf/api/models")
    @guard
    def api_models():
        try:
            return jsonify(models_payload())
        except Exception as exc:  # noqa: BLE001
            return jsonify({"providers": [], "configured": [], "error": str(exc)[:160]})

    @app.get("/mf/api/brain")
    @guard
    def api_brain():
        try:
            return jsonify(brain_payload())
        except Exception as exc:  # noqa: BLE001
            return jsonify({"neural": None, "leaders": [], "sessions": [], "decisions": [], "error": str(exc)[:160]})

    @app.get("/mf/api/market")
    @guard
    def api_market():
        try:
            return jsonify(market_payload())
        except Exception as exc:  # noqa: BLE001
            return jsonify({"rows": [], "error": str(exc)[:160]})

    @app.get("/mf/api/backtest")
    @guard
    def api_backtest():
        try:
            return jsonify(backtest_payload())
        except Exception as exc:  # noqa: BLE001
            return jsonify({"winners": [], "legacy": [], "modes": [], "error": str(exc)[:160]})

    @app.get("/mf/api/journal")
    @guard
    def api_journal():
        try:
            return jsonify(journal_payload(month=str(request.args.get("month", "") or "") or None))
        except Exception as exc:  # noqa: BLE001
            return jsonify({"available": False, "trades": [], "calendar": [], "journal": [],
                            "summary": {}, "months": [], "error": str(exc)[:160]})

    @app.get("/mf/api/chart")
    @guard
    def api_chart():
        try:
            return jsonify(chart_payload(symbol=request.args.get("symbol"), tf=request.args.get("tf"),
                                         trade_id=request.args.get("trade"), limit=request.args.get("limit", 220)))
        except Exception as exc:  # noqa: BLE001
            return jsonify({"ok": False, "bars": [], "indicators": {}, "error": str(exc)[:160]})

    @app.get("/mf/api/backtest-lab")
    @guard
    def api_backtest_lab():
        try:
            a = request.args
            return jsonify(backtest_lab_payload(
                modes=a.get("modes"), risk_pct=a.get("risk_pct"), goal_pct=a.get("goal_pct"),
                max_loss_pct=a.get("max_loss_pct"), daily_loss_pct=a.get("daily_loss_pct"),
                trades_per_day=a.get("trades_per_day"), trials=a.get("trials"), balance=a.get("balance"),
                style=a.get("style")))
        except Exception as exc:  # noqa: BLE001
            return jsonify({"available": False, "modes": [], "selected": [], "eval": None,
                            "equity_curve": [], "error": str(exc)[:160]})

    @app.get("/mf/api/news")
    @guard
    def api_news():
        try:
            return jsonify(news_payload(int(request.args.get("limit", 14) or 14)))
        except Exception as exc:  # noqa: BLE001
            return jsonify({"headlines": [], "top_stories": [], "calendar": [], "error": str(exc)[:160]})

    @app.get("/mf/api/desk")
    @guard
    def api_desk():
        return jsonify(desk_payload())

    @app.get("/mf/api/desk/doc")
    @guard
    def api_desk_doc():
        try:
            from bot import desk
            key = str(request.args.get("key", ""))
            doc = desk.read_doc_soft(key) if hasattr(desk, "read_doc_soft") else desk.read_doc(key)
            if not doc:
                return jsonify({"error": "not found"}), 404
            return jsonify(doc)
        except Exception as exc:  # noqa: BLE001
            return jsonify({"error": str(exc)[:160]}), 400

    @app.get("/mf/api/desk/job")
    @guard
    def api_desk_job():
        try:
            from bot import desk
            return jsonify(desk.job_status(str(request.args.get("id", ""))))
        except Exception as exc:  # noqa: BLE001
            return jsonify({"ok": False, "status": "error", "error": str(exc)[:160]})

    @app.post("/mf/api/desk/run")
    @guard
    def api_desk_run():
        try:
            from bot import desk
            d = request.get_json(silent=True) or {}
            role = str(d.get("role", "all")).strip().lower()
            topic = str(d.get("topic", ""))[:240]
            want_async = bool(d.get("async") or d.get("background") or
                              str(request.args.get("async", "")).lower() in ("1", "true", "yes"))
            if want_async and hasattr(desk, "start_desk_job"):
                res = desk.start_desk_job(role, topic)
                return jsonify(res if isinstance(res, dict) else {"ok": False, "error": "bad result"})
            if role in ("", "all", "swarm", "desk"):
                res = desk.run_swarm(topic)
            else:
                res = desk.run_role(role, topic)
            return jsonify(res if isinstance(res, dict) else {"ok": False, "error": "bad result"})
        except Exception as exc:  # noqa: BLE001
            return jsonify({"ok": False, "actions": [], "summary": "", "error": str(exc)[:200]})

    @app.post("/mf/api/desk/idea")
    @guard
    def api_desk_idea():
        try:
            from bot import desk
            d = request.get_json(silent=True) or {}
            title = str(d.get("title", ""))[:120].strip()
            thesis = str(d.get("thesis", ""))[:2000].strip()
            if not title:
                return jsonify({"ok": False, "error": "title is required"}), 400
            return jsonify(desk.create_lead(title, thesis, source="owner via Mainframe", role="owner"))
        except Exception as exc:  # noqa: BLE001
            return jsonify({"ok": False, "error": str(exc)[:200]})

    @app.get("/mf/api/freebuff")
    @guard
    def api_freebuff():
        try:
            return jsonify(freebuff_payload())
        except Exception as exc:  # noqa: BLE001
            return jsonify({"status": "idle", "error": str(exc)[:160]})

    @app.get("/mf/api/risk")
    @guard
    def api_risk():
        try:
            return jsonify(risk_payload())
        except Exception as exc:  # noqa: BLE001
            return jsonify({"available": False, "error": str(exc)[:160]})

    @app.post("/mf/api/chat")
    @guard
    def chat():
        """Legacy chat endpoint, now powered by the same Nova Prime core as /mf/api/nova/ask."""
        try:
            from bot import nova
        except Exception as exc:  # noqa: BLE001
            return jsonify({"reply": "AI module unavailable: " + str(exc)[:120], "actions": []})
        d = request.get_json(silent=True) or {}
        q = str(d.get("message", ""))[:4000].strip()
        if not q:
            return jsonify({"reply": "", "actions": []})
        hist = "\n".join(f"{'You' if h.get('r') == 'u' else 'Nova'}: {str(h.get('t', ''))[:500]}"
                         for h in (d.get("history") or [])[-10:])
        uid = _uid()
        if uid is None:
            try:
                uid = next(iter(sorted(_allowed_ids())), None)
            except Exception:  # noqa: BLE001
                uid = None
        extra = ""
        if uid is not None:
            try:
                from bot import partner
                extra = partner.live_state(_ctx.get("store"), _ctx.get("manager"), int(uid))
            except Exception:  # noqa: BLE001
                extra = ""
        context = "\n\n".join(x for x in (
            "Web mainframe chat. Actions are NOT executed from web; suggest commands for Telegram instead.",
            extra,
        ) if x)
        try:
            res = nova.ask(q, "auto", uid=uid, store=_ctx.get("store"), manager=_ctx.get("manager"),
                           context=context, history=hist)
            if not isinstance(res, dict):
                res = {"ok": False, "reply": "Nova returned an empty result."}
            return jsonify({"reply": res.get("reply") or "(no reply)", "model": res.get("model", ""),
                            "mode": res.get("mode", ""), "count": res.get("count", 0),
                            "agents": res.get("agents", [])[:12], "actions": []})
        except Exception as exc:  # noqa: BLE001
            return jsonify({"reply": "I could not reach an AI model right now: " + str(exc)[:180], "actions": []})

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


def _allowed_ids() -> set[int]:
    try:
        from bot import file_push
        return set(file_push._allowed_ids())
    except Exception:
        return set()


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
            state = tunnel_state()
            if state.get("enabled") and state.get("status") == "starting":
                await msg.reply_text("⏳ The free public link is starting. Wait 20 seconds, then send /web again.")
            elif state.get("enabled") and state.get("status") == "failed":
                await msg.reply_text("⚠️ The free public link could not start yet. I keep trying. Send /web again in a minute.\n"
                                     + str(state.get("error") or "")[:200])
            else:
                await msg.reply_text("Set PUBLIC_URL (https) on the server to enable the web mainframe. "
                                     "On GitHub Actions the free tunnel starts automatically.")
            return
        note = "Link expires in 15 min."
        if not (os.getenv("PUBLIC_URL") or os.getenv("RENDER_EXTERNAL_URL")) and str(link).startswith("https://") \
                and _tunnel_url and link.startswith(_tunnel_url):
            note = "Free tunnel link. It changes when the bot restarts. Link expires in 15 min."
        await msg.reply_text("🟣 Nova Mainframe online. " + note,
                             reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🌐 Open Mainframe", url=link)]]))

    async def _cb(update, context):
        await update.callback_query.answer()
        await _send(update, context)

    tg_app.add_handler(CommandHandler("web", _send))
    tg_app.add_handler(CallbackQueryHandler(_cb, pattern=r"^mf:web$"), group=-1)


def start(store, manager, tg_app=None) -> None:
    _ctx.update(store=store, manager=manager)
    try:
        from bot import nova
        nova.set_context(store, manager)
    except Exception:  # noqa: BLE001
        pass
    if tg_app is not None:
        try:  # Telegram wiring must never stop the web server
            register(tg_app)
        except Exception as exc:  # noqa: BLE001
            log.warning("Mainframe Telegram handlers not registered: %s", exc)
    port = int(os.getenv("PORT") or os.getenv("WEB_PORT") or 8080)
    app = make_app()

    def _serve() -> None:
        while True:
            try:
                app.run(host="0.0.0.0", port=port, debug=False, threaded=True, use_reloader=False)
            except Exception:  # noqa: BLE001
                log.exception("Mainframe web server failed on :%s", port)
            time.sleep(3.0)

    threading.Thread(target=_serve, name="mainframe-web", daemon=True).start()
    try:
        start_free_tunnel(port)
    except Exception as exc:  # noqa: BLE001 - tunnel must never stop the bot or web server
        log.warning("Mainframe free tunnel not started: %s", exc)
    urls = keepalive_urls()
    threading.Thread(target=_keepalive_forever, args=(urls, keepalive_interval()),
                     name="mainframe-keepalive", daemon=True).start()
    threading.Thread(target=_learn_loop, name="mainframe-learn", daemon=True).start()
    def _validation_broker(uid: int) -> Any:
        try:
            mgr = _ctx.get("manager")
            scanner = mgr.allout_scanner(int(uid)) if mgr is not None else None
            return getattr(scanner, "_client", None)
        except Exception:  # noqa: BLE001 - public replay remains the fallback
            return None
    try:
        from bot import live_validation
        live_validation.start_loop(lambda: _ctx.get("store"), broker_getter=_validation_broker)
    except Exception as exc:  # noqa: BLE001 - validation must never stop the server
        log.warning("Live validation loop not started: %s", exc)
    log.info("Mainframe web on :%s (%s)", port, public_url() or (urls[0] if urls else "set PUBLIC_URL"))
