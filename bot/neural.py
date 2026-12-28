"""Tiny online neural network for trade-quality learning (pure Python, no deps).

It learns from every closed trade (net PnL > 0 = win) and predicts the win
probability of a setup from trade context: strategy mode, setup label, symbol,
timeframe, hour-of-day block, weekday, side, quality bucket, market trend,
volatility bucket and account type.

The model is a small one-hidden-layer MLP trained with online SGD on binary
cross-entropy. Weights live in ``neural_weights.json`` next to the brain DB so
learning survives restarts. Every public method is failure-safe: a broken
weights file or bad input never stops a trade from being recorded.

Accuracy is scored honestly: the prediction is recorded BEFORE any weight
update on that trade. The network stays neutral until it has enough samples
(30) and its recent out-of-sample predictions beat the base-rate guess; the
Brain only uses the output for ranking/risk once the recent predictions show
real skill. The last prediction trace (real feature values, hidden-neuron
activations and weights) is exposed for the Mainframe 3D neural view, so the
display is driven by the actual model, not decoration.
"""
from __future__ import annotations

import json
import math
import os
import random
import threading
import time
import zlib
from pathlib import Path
from typing import Any, Dict, List

INPUT_DIM = 48          # index 0 is the bias, 1..47 are feature slots
HIDDEN_DIM = 16
MIN_SAMPLES_FOR_SCORE = 30   # below this the brain returns neutral 0.5
MIN_SAMPLES_FOR_STATE = 12   # legacy "warmed up" marker for display/tests
EVAL_WINDOW = 40             # recent predictions used to judge real skill
LR = 0.08
STEPS_PER_SAMPLE = 3
MAX_RECENT = EVAL_WINDOW
SCORE_CONFIDENCE_FLOOR = 0.35  # blend toward 0.5 at sample 30
SCORE_CONFIDENCE_RAMP = 60.0   # samples needed to reach full confidence
FEATURE_VERSION = 2
EVAL_VERSION = 2
MIN_EVAL_FOR_ACTIVE = 10

# Deterministic feature slots. Keeping the slots fixed (instead of hashing every
# key into one 47-slot pool) stops unrelated context tags from colliding.
_SLOTS = {
    "mode": (1, 6),
    "symbol": (7, 7),
    "tf": (14, 4),
    "hour": (18, 6),
    "dow": (24, 7),
    "side": (31, 2),
    "quality": (33, 3),
    "setup": (36, 3),
    "trend": (39, 3),
    "volatility": (42, 3),
    "account": (45, 3),
}

# Rough ATR% bands by market type: low, high. Unknown types use the default.
_VOL_BANDS = {
    "fx": (0.03, 0.10),
    "metals": (0.08, 0.25),
    "indices": (0.06, 0.20),
    "crypto": (0.25, 0.80),
    "energy": (0.10, 0.30),
    "futures": (0.08, 0.25),
    "stocks": (0.08, 0.25),
}


def _sigmoid(z: float) -> float:
    if z >= 0:
        e = math.exp(-min(z, 60.0))
        return 1.0 / (1.0 + e)
    e = math.exp(max(z, -60.0))
    return e / (1.0 + e)


def _hash_index(text: str) -> int:
    """Legacy hash helper (kept for old callers/tests)."""
    return 1 + (zlib.crc32(text.encode("utf-8", "replace")) % (INPUT_DIM - 1))


def _slot_hash(text: str, size: int) -> int:
    return int(zlib.crc32(text.encode("utf-8", "replace")) % max(1, int(size)))


def _fin(value: Any, default: float = 0.0) -> float:
    try:
        out = float(value)
        return out if math.isfinite(out) else default
    except (TypeError, ValueError):
        return default


def _norm_text(value: Any) -> str:
    return " ".join(str(value or "").strip().lower().replace("|", " ").split())[:40]


def vol_bucket(asset_class: Any, atr_pct: Any) -> str:
    """Turn ATR as a percent of price into low/normal/high for this market type."""
    pct = _fin(atr_pct, -1.0)
    if pct < 0:
        return "unknown"
    low, high = _VOL_BANDS.get(_norm_text(asset_class), (0.10, 0.35))
    if pct < low:
        return "low"
    if pct > high:
        return "high"
    return "normal"


def market_tags(price: Any, atr: Any = None, *, asset_class: Any = "", supertrend_direction: Any = 0,
                sma_value: Any = None, ema_fast: Any = None, ema_slow: Any = None,
                spread: Any = None) -> Dict[str, Any]:
    """Market-data snapshot stored on every trade and used by the net."""
    px = _fin(price)
    atr_v = _fin(atr)
    out: Dict[str, Any] = {"asset_class": _norm_text(asset_class) or "unknown"}
    if px > 0:
        out["price"] = round(px, 8)
    if atr_v > 0 and px > 0:
        pct = atr_v / px * 100.0
        out["atr"] = round(atr_v, 8)
        out["atr_pct"] = round(pct, 4)
        out["volatility"] = vol_bucket(asset_class, pct)
    else:
        out["volatility"] = "unknown"
    try:
        direction = int(supertrend_direction or 0)
    except (TypeError, ValueError):
        direction = 0
    trend = "unknown"
    if direction > 0:
        trend = "up"
    elif direction < 0:
        trend = "down"
    else:
        votes = 0
        seen = 0
        sma_v = _fin(sma_value)
        if sma_v > 0 and px > 0:
            votes += 1 if px > sma_v else -1
            seen += 1
        fast = _fin(ema_fast)
        slow = _fin(ema_slow)
        if fast > 0 and slow > 0:
            votes += 1 if fast > slow else -1
            seen += 1
        if seen and votes > 0:
            trend = "up"
        elif seen and votes < 0:
            trend = "down"
        elif seen:
            trend = "flat"
    out["trend"] = trend
    spread_v = _fin(spread)
    if spread_v > 0 and px > 0:
        out["spread_pct"] = round(spread_v / px * 100.0, 4)
    return out


def feature_context(context: Dict[str, Any] | None) -> Dict[str, str]:
    """Optional context feature values extracted from a stored trade context."""
    ctx = context if isinstance(context, dict) else {}
    strat = ctx.get("strategy") if isinstance(ctx.get("strategy"), dict) else {}
    market = ctx.get("market") if isinstance(ctx.get("market"), dict) else {}
    edge = ctx.get("edge") if isinstance(ctx.get("edge"), dict) else {}
    out: Dict[str, str] = {}
    label = _norm_text(strat.get("setup_label") or ctx.get("setup_label") or "")
    if label:
        out["setup_label"] = label
    trend = _norm_text(market.get("trend") or ctx.get("trend") or "")
    if trend in ("up", "down", "flat"):
        out["trend"] = trend
    vol = _norm_text(market.get("volatility") or ctx.get("volatility") or "")
    if vol in ("low", "normal", "high"):
        out["volatility"] = vol
    acct = _norm_text(edge.get("account") or ctx.get("account") or "")
    if acct in ("sim", "demo", "live"):
        out["account"] = acct
    return out


def features_from_trade(t: Dict[str, Any]) -> Dict[str, str]:
    """Turn a trade row (and its saved context) into the categorical features."""
    ts = _fin(t.get("opened_at") or t.get("closed_at") or time.time(), time.time())
    tm = time.gmtime(ts)
    quality = _fin(t.get("quality") or 0.0)
    qb = "low" if quality < 0.5 else ("mid" if quality < 0.7 else "high")
    side = int(t.get("side") or 0)
    feats = {
        "mode": str(t.get("mode") or "unknown"),
        "symbol": str(t.get("symbol") or "unknown").upper(),
        "tf": str(int(t.get("tf") or 0)),
        "hour": str(tm.tm_hour // 4),
        "dow": str(tm.tm_wday),
        "side": "long" if side > 0 else ("short" if side < 0 else "flat"),
        "quality": qb,
    }
    ctx = t.get("context") if isinstance(t.get("context"), dict) else {}
    extra = feature_context(ctx)
    if not extra.get("setup_label") and t.get("setup_label"):
        extra["setup_label"] = _norm_text(t.get("setup_label"))
    if extra.get("setup_label"):
        feats["setup"] = extra["setup_label"]
    for key in ("trend", "volatility", "account"):
        if extra.get(key):
            feats[key] = extra[key]
    return feats


def features_for_setup(*, mode: str, symbol: str, tf: int, hour: int, dow: int | None = None,
                       side: int | None = None, quality: float | None = None,
                       setup_label: str | None = None, trend: str | None = None,
                       volatility: str | None = None, account: str | None = None) -> Dict[str, str]:
    """Build inference features in the same shape used for training."""
    if dow is None:
        dow = time.gmtime().tm_wday
    if side is None:
        side = 0
    q = float(quality or 0.0)
    qb = "low" if q < 0.5 else ("mid" if q < 0.7 else "high")
    feats = {
        "mode": str(mode or "unknown"),
        "symbol": str(symbol or "unknown").upper(),
        "tf": str(int(tf or 0)),
        "hour": str(int(hour) // 4),
        "dow": str(int(dow)),
        "side": "long" if side > 0 else ("short" if side < 0 else "flat"),
        "quality": qb,
    }
    label = _norm_text(setup_label)
    if label:
        feats["setup"] = label
    tr = _norm_text(trend)
    if tr in ("up", "down", "flat"):
        feats["trend"] = tr
    vol = _norm_text(volatility)
    if vol in ("low", "normal", "high"):
        feats["volatility"] = vol
    acct = _norm_text(account)
    if acct in ("sim", "demo", "live"):
        feats["account"] = acct
    return feats


def features_for_context(*, mode: str, symbol: str, tf: int, hour: int, dow: int | None = None,
                         side: int | None = None, quality: float | None = None,
                         context: Dict[str, Any] | None = None) -> Dict[str, str]:
    """Inference features with optional setup/market/account context."""
    extra = feature_context(context)
    return features_for_setup(
        mode=mode, symbol=symbol, tf=tf, hour=hour, dow=dow, side=side, quality=quality,
        setup_label=extra.get("setup_label"), trend=extra.get("trend"),
        volatility=extra.get("volatility"), account=extra.get("account"),
    )


def _active_indices(features: Dict[str, Any]) -> List[int]:
    """Map feature values to their fixed input slots (no cross-key collisions)."""
    idx = [0]  # bias
    for key, value in (features or {}).items():
        k = str(key or "").strip().lower()
        v = str(value if value is not None else "").strip()
        if not v or v.lower() in ("none", "unknown", "na", "n/a"):
            continue
        if k == "mode":
            start, size = _SLOTS["mode"]
            idx.append(start + _slot_hash(v, size))
        elif k == "symbol":
            start, size = _SLOTS["symbol"]
            idx.append(start + _slot_hash(v.upper(), size))
        elif k == "tf":
            start, _size = _SLOTS["tf"]
            bucket = {"60": 0, "300": 1, "900": 2}.get(v, 3)
            idx.append(start + bucket)
        elif k == "hour":
            start, size = _SLOTS["hour"]
            try:
                hb = int(float(v)) % size
            except (TypeError, ValueError):
                hb = 0
            idx.append(start + hb)
        elif k == "dow":
            start, size = _SLOTS["dow"]
            try:
                dw = int(float(v)) % size
            except (TypeError, ValueError):
                dw = 0
            idx.append(start + dw)
        elif k == "side":
            start, _size = _SLOTS["side"]
            idx.append(start + (0 if v.lower() == "long" else 1 if v.lower() == "short" else 0))
        elif k == "quality":
            start, _size = _SLOTS["quality"]
            idx.append(start + {"low": 0, "mid": 1, "high": 2}.get(v.lower(), 1))
        elif k == "setup":
            start, size = _SLOTS["setup"]
            if v.lower() not in ("none", "unknown"):
                idx.append(start + _slot_hash(v.lower(), size))
        elif k == "trend":
            start, _size = _SLOTS["trend"]
            mapped = {"up": 0, "down": 1, "flat": 2}.get(v.lower())
            if mapped is not None:
                idx.append(start + mapped)
        elif k == "volatility":
            start, _size = _SLOTS["volatility"]
            mapped = {"low": 0, "normal": 1, "high": 2}.get(v.lower())
            if mapped is not None:
                idx.append(start + mapped)
        elif k == "account":
            start, _size = _SLOTS["account"]
            mapped = {"sim": 0, "demo": 1, "live": 2}.get(v.lower())
            if mapped is not None:
                idx.append(start + mapped)
    return sorted(set(idx))


def _eval_scores(m: Dict[str, Any]) -> Dict[str, Any]:
    """Score the recent online predictions against a base-rate guess."""
    recent = [r for r in (m.get("recent") or []) if isinstance(r, dict) and "p" in r and "y" in r]
    n = len(recent)
    if n == 0:
        return {"n": 0, "accuracy": 0.0, "brier": 0.0, "baseline_brier": 0.0,
                "skill": 0.0, "wins": 0, "win_rate": 0.0, "enough": False}
    ys = [1.0 if float(r["y"]) > 0 else 0.0 for r in recent]
    ps = [max(0.0, min(1.0, float(r["p"]))) for r in recent]
    base = sum(ys) / n
    brier = sum((p - y) ** 2 for p, y in zip(ps, ys)) / n
    baseline = base * (1.0 - base)
    skill = (1.0 - brier / baseline) if baseline > 1e-6 else 0.0
    acc = sum(1 for p, y in zip(ps, ys) if (p >= 0.5) == (y >= 0.5)) / n
    return {
        "n": n,
        "accuracy": round(acc, 4),
        "brier": round(brier, 4),
        "baseline_brier": round(baseline, 4),
        "skill": round(skill, 4),
        "wins": int(sum(ys)),
        "win_rate": round(base, 4),
        "enough": n >= MIN_EVAL_FOR_ACTIVE,
    }


class NeuralStore:
    """Per-user feature-slot MLP stored in one JSON file."""

    def __init__(self, path: Path) -> None:
        self._path = Path(path)
        self._lock = threading.RLock()
        self._data: Dict[str, Dict[str, Any]] = {}
        self._loaded = False

    # ----- persistence -----------------------------------------------------
    def _load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self._data = {str(k): v for k, v in raw.items() if isinstance(v, dict)}
        except Exception:  # noqa: BLE001 - missing or corrupt file = fresh brain
            self._data = {}

    def _save(self) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._data), encoding="utf-8")
            os.replace(tmp, self._path)
            try:
                from bot import cloud_store
                cloud_store.request_sync()
            except Exception:  # noqa: BLE001
                pass
        except Exception:  # noqa: BLE001 - never break trading on disk errors
            pass

    @staticmethod
    def _fresh() -> Dict[str, Any]:
        rng = random.Random(42)
        return {
            "w1": [[rng.uniform(-0.3, 0.3) for _ in range(HIDDEN_DIM)] for _ in range(INPUT_DIM)],
            "b1": [0.0] * HIDDEN_DIM,
            "w2": [rng.uniform(-0.3, 0.3) for _ in range(HIDDEN_DIM)],
            "b2": 0.0,
            "n": 0,
            "eval_n": 0,
            "correct": 0,
            "wins": 0,
            "losses": 0,
            "loss": 0.0,
            "updated": 0.0,
            "recent": [],
            "last_trace": {},
            "feature_version": FEATURE_VERSION,
            "eval_v": EVAL_VERSION,
        }

    @staticmethod
    def _is_current(m: Dict[str, Any] | None) -> bool:
        return bool(isinstance(m, dict)
                    and int(m.get("feature_version") or 0) == FEATURE_VERSION
                    and int(m.get("eval_v") or 0) == EVAL_VERSION
                    and isinstance(m.get("w1"), list) and len(m.get("w1") or []) == INPUT_DIM)

    def has_model(self, uid: Any) -> bool:
        with self._lock:
            self._load()
            return str(uid) in self._data

    def model_uids(self) -> List[str]:
        with self._lock:
            self._load()
            return list(self._data)

    def needs_rebuild(self, uid: Any) -> bool:
        """True for an old-layout model (or a missing one) that should learn again."""
        with self._lock:
            self._load()
            return not self._is_current(self._data.get(str(uid))) if str(uid) in self._data else True

    def _model(self, uid: Any) -> Dict[str, Any]:
        key = str(uid)
        self._load()
        m = self._data.get(key)
        if not self._is_current(m):
            # Old layout (or corrupt entry): start clean so accuracy is honest.
            m = self._fresh()
            self._data[key] = m
        return m

    # ----- forward / backward ---------------------------------------------
    @staticmethod
    def _forward(m: Dict[str, Any], idx: List[int]) -> tuple[List[float], float]:
        h = [math.tanh(m["b1"][j] + sum(m["w1"][i][j] for i in idx)) for j in range(HIDDEN_DIM)]
        z = m["b2"] + sum(h[j] * m["w2"][j] for j in range(HIDDEN_DIM))
        return h, _sigmoid(z)

    @staticmethod
    def _confidence(n: int) -> float:
        """Score ramp: 0.35 at sample 30, ramping to 1.0 by sample 90."""
        if n < MIN_SAMPLES_FOR_SCORE:
            return 0.0
        ramp = min(1.0, max(0.0, (n - MIN_SAMPLES_FOR_SCORE + 1) / SCORE_CONFIDENCE_RAMP))
        return SCORE_CONFIDENCE_FLOOR + (1.0 - SCORE_CONFIDENCE_FLOOR) * ramp

    def _calibrated(self, m: Dict[str, Any], raw_p: float) -> float:
        n = int(m.get("n", 0))
        conf = self._confidence(n)
        if conf <= 0.0:
            return 0.5
        return float(max(0.0, min(1.0, 0.5 + (raw_p - 0.5) * conf)))

    def _trace(self, m: Dict[str, Any], features: Dict[str, Any], idx: List[int],
               h: List[float], raw_p: float, p: float, y: float | None = None,
               *, online_p: float | None = None) -> Dict[str, Any]:
        """Real values behind one prediction: inputs, hidden neurons, weights, output."""
        inputs: list[dict[str, Any]] = []
        for key, value in [("bias", "1")] + sorted((str(k), str(v)) for k, v in (features or {}).items()):
            i = _active_indices({key: value})[0] if key != "bias" else 0
            # For the bias and optional tags, the active index is the slot above.
            if key != "bias":
                i = next((x for x in _active_indices({key: value}) if x != 0), 0)
            inputs.append({
                "name": key,
                "value": str(value),
                "index": i,
                "weights": [round(float(m["w1"][i][j]), 4) for j in range(HIDDEN_DIM)],
            })
        return {
            "inputs": inputs,
            "hidden": [round(float(x), 4) for x in h],
            "w2": [round(float(x), 4) for x in m["w2"]],
            "bias": round(float(m.get("b2", 0.0)), 4),
            "raw_p": round(float(raw_p), 4),
            "p": round(float(p), 4),
            "online_p": round(float(online_p if online_p is not None else raw_p), 4),
            "y": None if y is None else int(y),
            "samples": int(m.get("n", 0)),
            "ts": int(time.time()),
        }

    def predict(self, uid: Any, features: Dict[str, Any]) -> float:
        with self._lock:
            m = self._model(uid)
            if int(m.get("n", 0)) < MIN_SAMPLES_FOR_SCORE:
                return 0.5
            _h, raw_p = self._forward(m, _active_indices(features))
            return self._calibrated(m, raw_p)

    def explain(self, uid: Any, features: Dict[str, Any]) -> Dict[str, Any]:
        """Explain a prediction with the real hidden-layer activations."""
        with self._lock:
            m = self._model(uid)
            idx = _active_indices(features)
            h, raw_p = self._forward(m, idx)
            p = self._calibrated(m, raw_p)
            trace = self._trace(m, features, idx, h, raw_p, p)
            return {"p": p, "active": self._is_active(m), "trace": trace}

    def _learn_one(self, m: Dict[str, Any], features: Dict[str, Any], label: float,
                   lr: float = LR) -> float:
        """One honest online step. Returns the prediction made BEFORE the update."""
        idx = _active_indices(features)
        y = 1.0 if float(label) > 0 else 0.0
        # True online / out-of-sample score: before any weight update on this sample.
        _h_pre, p_pre = self._forward(m, idx)
        # Evaluate the score the brain would actually use (0.5 during warmup).
        p_eval = self._calibrated(m, p_pre)
        for _ in range(STEPS_PER_SAMPLE):
            h, p_raw = self._forward(m, idx)
            dz = p_raw - y
            old_w2 = list(m["w2"])
            for j in range(HIDDEN_DIM):
                m["w2"][j] -= lr * dz * h[j]
            m["b2"] -= lr * dz
            for j in range(HIDDEN_DIM):
                dh = dz * old_w2[j] * (1.0 - h[j] * h[j])
                if dh == 0.0:
                    continue
                for i in idx:
                    m["w1"][i][j] -= lr * dh
                m["b1"][j] -= lr * dh
        h_final, raw_final = self._forward(m, idx)
        loss = -(y * math.log(max(raw_final, 1e-9)) + (1.0 - y) * math.log(max(1.0 - raw_final, 1e-9)))
        n = int(m.get("n", 0)) + 1
        eval_n = int(m.get("eval_n", 0)) + 1
        m["n"] = n
        m["eval_n"] = eval_n
        m["correct"] = int(m.get("correct", 0)) + (1 if (p_pre >= 0.5) == (y >= 0.5) else 0)
        if y > 0:
            m["wins"] = int(m.get("wins", 0)) + 1
        else:
            m["losses"] = int(m.get("losses", 0)) + 1
        prev = float(m.get("loss", 0.0))
        m["loss"] = loss if n == 1 else (prev * 0.95 + loss * 0.05)
        m["updated"] = time.time()
        m["feature_version"] = FEATURE_VERSION
        m["eval_v"] = EVAL_VERSION
        recent = list(m.get("recent") or [])
        recent.append({"p": round(float(p_eval), 4), "y": int(y), "ts": int(time.time())})
        m["recent"] = recent[-MAX_RECENT:]
        calibrated = self._calibrated(m, raw_final)
        m["last_trace"] = self._trace(m, features, idx, h_final, raw_final, calibrated, y,
                                      online_p=p_eval)
        return float(p_eval)

    def learn(self, uid: Any, features: Dict[str, Any], label: float, lr: float = LR) -> float:
        with self._lock:
            m = self._model(uid)
            out = self._learn_one(m, features, label, lr)
            self._save()
            return out

    def rebuild(self, uid: Any, samples: List[tuple[Dict[str, Any], float]]) -> Dict[str, Any]:
        """Reset one model and replay trade history (used after a feature upgrade)."""
        with self._lock:
            self._load()
            m = self._fresh()
            self._data[str(uid)] = m
            for features, label in samples or []:
                self._learn_one(m, features if isinstance(features, dict) else {}, float(label))
            self._save()
            return m

    def _is_active(self, m: Dict[str, Any]) -> bool:
        """True only after enough samples AND recent out-of-sample skill."""
        n = int(m.get("n", 0))
        if n < MIN_SAMPLES_FOR_SCORE:
            return False
        ev = _eval_scores(m)
        return bool(ev["enough"] and ev["skill"] > 0.0)

    def state(self, uid: Any) -> Dict[str, Any]:
        with self._lock:
            m = self._model(uid)
            n = int(m.get("n", 0))
            eval_n = int(m.get("eval_n", 0))
            w2 = [float(x) for x in m.get("w2", [])]
            norm = math.sqrt(sum(x * x for x in w2) + sum(
                float(w) ** 2 for row in m.get("w1", []) for w in row
            ))
            ev = _eval_scores(m)
            active = self._is_active(m)
            correct = int(m.get("correct", 0))
            return {
                "enabled": True,
                "samples": n,
                "accuracy": (float(correct) / eval_n) if eval_n else 0.0,
                "loss": round(float(m.get("loss", 0.0)), 4),
                "input_dim": INPUT_DIM,
                "hidden_dim": HIDDEN_DIM,
                "weights_norm": round(norm, 3),
                "updated": float(m.get("updated", 0.0)),
                # Legacy ready flag: model has started learning. Trading only
                # uses the output when "active" is true (30+ samples + skill).
                "ready": n >= MIN_SAMPLES_FOR_STATE,
                "active": active,
                "trusted": active,
                "min_samples": MIN_SAMPLES_FOR_SCORE,
                "samples_until_active": max(0, MIN_SAMPLES_FOR_SCORE - n),
                "confidence": round(self._confidence(n), 3),
                "score_weight": round(self._confidence(n), 3),
                "eval_samples": eval_n,
                "eval_correct": correct,
                "wins": int(m.get("wins", 0)),
                "losses": int(m.get("losses", 0)),
                "feature_version": int(m.get("feature_version") or FEATURE_VERSION),
                "eval_version": int(m.get("eval_v") or EVAL_VERSION),
                "eval": ev,
                "recent": list(m.get("recent") or [])[-8:],
                "last_trace": m.get("last_trace") or {},
            }

    def reset(self, uid: Any) -> None:
        with self._lock:
            self._load()
            self._data.pop(str(uid), None)
            self._save()
