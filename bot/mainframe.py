"""Mainframe: web UI + local-LLM relay + learning digest. Additive; trading code untouched.

Runs inside main.py (shares store/manager). Every entry point is try/except-guarded.
"""
from __future__ import annotations

import atexit, hashlib, json, logging, os, re, secrets, shutil, subprocess, tempfile, threading, time, urllib.parse, urllib.request, uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor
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
              "models", "ai", "freebuff", "chat"}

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
    try:
        from bot import live_validation
        live_validation.start_loop(lambda: _ctx.get("store"))
    except Exception as exc:  # noqa: BLE001 - validation must never stop the server
        log.warning("Live validation loop not started: %s", exc)
    log.info("Mainframe web on :%s (%s)", port, public_url() or (urls[0] if urls else "set PUBLIC_URL"))
