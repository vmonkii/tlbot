"""Live POC hit watcher: enter only when the broker price reaches the POC.

A footprint bar's POC is the price with the most traded volume in that bar.
POC-retest rules (bot.chart_rules -> of_fp_poc) do not enter at market when
their signal bar closes. chart_rules.poll arms the POC level here, with the
side, risk, reward, rule label and a touch window. The AllOut scanner passes
every live broker quote for the market to check(). When the quote reaches the
armed POC level, check() returns a hit with the real quote price and the
scanner queues the entry at once. Unhit levels expire when the touch window
closes.

Armed levels and recent hits are kept in <storage>/poc_watch.json so a
restart does not forget a live watch. One hit fires one entry; a hit or an
expired level is never armed again for the same signal bar.
"""
from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

HIT_KEEP = 100


def _mkt(name: Any) -> str:
    raw = str(name or "").strip().upper()
    try:
        from bot import profit_gate
        return profit_gate.canonical_symbol(raw)
    except Exception:  # noqa: BLE001 - keep the raw ticker if the gate is missing
        return raw


def _base_dir() -> Path:
    raw = os.getenv("STORAGE_PATH", "data/bot.db").strip() or "data/bot.db"
    p = Path(raw)
    return p.parent if p.suffix else p


def _state_path() -> Path:
    return _base_dir() / "poc_watch.json"


_LOCK = threading.RLock()
_WATCHES: dict[str, dict[str, Any]] | None = None
_HITS: list[dict[str, Any]] = []
_EXPIRED: list[dict[str, Any]] = []


def reset_memory() -> None:
    """Tests only: forget cached watches, hits and expired levels."""
    global _WATCHES
    with _LOCK:
        _WATCHES = None
        _HITS.clear()
        _EXPIRED.clear()


def _load() -> None:
    global _WATCHES
    if _WATCHES is not None:
        return
    try:
        raw = json.loads(_state_path().read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - missing/bad state must not stop trading
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    w = raw.get("watches")
    _WATCHES = ({str(k): dict(v) for k, v in w.items() if isinstance(v, dict)}
                if isinstance(w, dict) else {})
    hits = raw.get("hits")
    _HITS[:] = [dict(x) for x in (hits or []) if isinstance(x, dict)][-HIT_KEEP:]
    exp = raw.get("expired")
    _EXPIRED[:] = [dict(x) for x in (exp or []) if isinstance(x, dict)][-HIT_KEEP:]


def _save() -> None:
    if _WATCHES is None:
        return
    try:
        path = _state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"updated": time.time(), "watches": _WATCHES,
                   "hits": _HITS[-HIT_KEEP:], "expired": _EXPIRED[-HIT_KEEP:]}
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, separators=(",", ":"), default=str),
                       encoding="utf-8")
        tmp.replace(path)
    except Exception:  # noqa: BLE001 - state save must never stop a scan
        log.debug("poc watch state save failed", exc_info=True)


def _done_key(key: str) -> bool:
    for row in _HITS[-HIT_KEEP:]:
        if row.get("key") == key:
            return True
    for row in _EXPIRED[-HIT_KEEP:]:
        if row.get("key") == key:
            return True
    return False


def arm(market: str, *, rule_id: str, label: str, side: int, level: float, risk: float,
        rr: float, tf: int, bar_t: int, touch_bars: int = 2, uid: Any = None,
        now: float | None = None) -> bool:
    """Arm one POC level for the next touch_bars bars. True when it was armed."""
    now = time.time() if now is None else float(now)
    mkt = _mkt(market)
    try:
        side_i = 1 if int(side) > 0 else -1
        lvl = float(level)
        rk = float(risk)
        rew = float(rr)
        tf_ms = int(tf) * 1000
        bt = int(bar_t)
        tb = max(1, int(touch_bars))
    except (TypeError, ValueError):
        return False
    if not (math.isfinite(lvl) and lvl > 0 and math.isfinite(rk) and rk > 0
            and math.isfinite(rew) and rew > 0 and tf_ms > 0 and bt > 0):
        return False
    close_ts = (bt + tf_ms) / 1000.0
    expire_ts = (bt + (1 + tb) * tf_ms) / 1000.0
    if now >= expire_ts:
        return False
    key = f"{rule_id}|{mkt}|{bt}"
    watch = {
        "key": key, "market": mkt, "rule_id": str(rule_id or ""),
        "label": str(label or ""), "symbol": mkt, "side": side_i,
        "level": lvl, "risk": rk, "rr": rew, "tf": int(tf_ms // 1000),
        "bar_t": bt, "touch_bars": tb, "uid": "" if uid is None else str(uid),
        "armed_at": now, "start": close_ts, "expire": expire_ts,
    }
    with _LOCK:
        _load()
        assert _WATCHES is not None
        if key in _WATCHES or _done_key(key):
            return False
        _WATCHES[key] = watch
        _save()
    log.info("poc armed: %s side=%+d level=%.6g risk=%.6g until=%.0f",
             watch["label"] or rule_id, side_i, lvl, rk, expire_ts)
    return True


def check(symbol: str, price: float, now: float | None = None) -> list[dict[str, Any]]:
    """Record hits for this live quote. Returns the hit watches (one entry each)."""
    try:
        px = float(price)
    except (TypeError, ValueError):
        return []
    if not (math.isfinite(px) and px > 0):
        return []
    now = time.time() if now is None else float(now)
    mkt = _mkt(symbol)
    hits: list[dict[str, Any]] = []
    with _LOCK:
        _load()
        assert _WATCHES is not None
        changed = False
        for key, w in list(_WATCHES.items()):
            if _mkt(w.get("market")) != mkt:
                continue
            try:
                expire = float(w.get("expire") or 0.0)
                start = float(w.get("start") or 0.0)
                side_i = int(w.get("side") or 0)
                lvl = float(w.get("level") or 0.0)
            except (TypeError, ValueError):
                _WATCHES.pop(key, None)
                changed = True
                continue
            if now > expire:
                _WATCHES.pop(key, None)
                _EXPIRED.append({**w, "expired_at": now})
                del _EXPIRED[:-HIT_KEEP]
                changed = True
                continue
            if now < start or side_i == 0 or not (lvl > 0):
                continue
            # Armed only on the far side of POC: long waits below, short above.
            if (px - lvl) * side_i <= 0:
                _WATCHES.pop(key, None)
                hit = dict(w)
                hit.update({"price": px, "level": lvl, "hit_at": now})
                _HITS.append(hit)
                del _HITS[:-HIT_KEEP]
                hits.append(hit)
                changed = True
        if changed:
            _save()
    for hit in hits:
        log.info("poc hit: %s side=%+d level=%.6g quote=%.6g",
                 hit.get("label") or hit.get("rule_id"), int(hit.get("side") or 0),
                 float(hit.get("level") or 0.0), px)
    return hits


def status(now: float | None = None) -> dict[str, Any]:
    """Current armed levels and recent hits (for chart_rules_state.json)."""
    now = time.time() if now is None else float(now)
    with _LOCK:
        _load()
        assert _WATCHES is not None
        active = []
        for w in _WATCHES.values():
            try:
                if float(w.get("expire") or 0.0) <= now:
                    continue
            except (TypeError, ValueError):
                continue
            active.append({k: w.get(k) for k in
                           ("key", "market", "rule_id", "label", "side", "level",
                            "risk", "rr", "tf", "bar_t", "touch_bars", "armed_at",
                            "start", "expire")})
        return {"armed_count": len(active), "armed": active,
                "hits_total": len(_HITS), "expired_total": len(_EXPIRED),
                "recent_hits": [dict(x) for x in _HITS[-10:]],
                "recent_expired": [dict(x) for x in _EXPIRED[-5:]]}
