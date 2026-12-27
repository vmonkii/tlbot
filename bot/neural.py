"""Tiny online neural network for trade-quality learning (pure Python, no deps).

It learns from every closed trade (net PnL > 0 = win) and predicts the win
probability of a setup from hashed features: strategy mode, symbol, timeframe,
hour-of-day block, weekday, side and setup-quality bucket.

The model is a small one-hidden-layer MLP trained with online SGD on binary
cross-entropy. Weights live in ``neural_weights.json`` next to the brain DB so
learning survives restarts. Every public method is failure-safe: a broken
weights file or bad input never stops a trade from being recorded.

The network stays neutral until it has enough samples (30) and ramps its
confidence slowly. Its recent out-of-sample predictions are scored against a
base-rate guess; the Brain only uses the output for ranking/risk once the
recent predictions show real skill. The last prediction trace (real feature
values, hidden-neuron activations and weights) is exposed for the Mainframe
3D neural view, so the display is driven by the actual model, not decoration.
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

INPUT_DIM = 48          # index 0 is the bias, 1..47 are hashed features
HIDDEN_DIM = 16
MIN_SAMPLES_FOR_SCORE = 30   # below this the brain returns neutral 0.5
MIN_SAMPLES_FOR_STATE = 12   # legacy "warmed up" marker for display/tests
EVAL_WINDOW = 40             # recent predictions used to judge real skill
LR = 0.08
STEPS_PER_SAMPLE = 3
MAX_RECENT = EVAL_WINDOW
SCORE_CONFIDENCE_FLOOR = 0.35  # blend toward 0.5 at sample 30
SCORE_CONFIDENCE_RAMP = 60.0   # samples needed to reach full confidence


def _sigmoid(z: float) -> float:
    if z >= 0:
        e = math.exp(-min(z, 60.0))
        return 1.0 / (1.0 + e)
    e = math.exp(max(z, -60.0))
    return e / (1.0 + e)


def _hash_index(text: str) -> int:
    return 1 + (zlib.crc32(text.encode("utf-8", "replace")) % (INPUT_DIM - 1))


def features_from_trade(t: Dict[str, Any]) -> Dict[str, str]:
    """Turn a trade row into the small set of categorical features the net uses."""
    ts = float(t.get("opened_at") or t.get("closed_at") or time.time())
    tm = time.gmtime(ts)
    quality = float(t.get("quality") or 0.0)
    qb = "low" if quality < 0.5 else ("mid" if quality < 0.7 else "high")
    side = int(t.get("side") or 0)
    return {
        "mode": str(t.get("mode") or "unknown"),
        "symbol": str(t.get("symbol") or "unknown"),
        "tf": str(int(t.get("tf") or 0)),
        "hour": str(tm.tm_hour // 4),
        "dow": str(tm.tm_wday),
        "side": "long" if side > 0 else ("short" if side < 0 else "flat"),
        "quality": qb,
    }


def features_for_setup(*, mode: str, symbol: str, tf: int, hour: int, dow: int | None = None,
                       side: int | None = None, quality: float | None = None) -> Dict[str, str]:
    """Build inference features in the same shape used for training."""
    if dow is None:
        dow = time.gmtime().tm_wday
    if side is None:
        side = 0
    q = float(quality or 0.0)
    qb = "low" if q < 0.5 else ("mid" if q < 0.7 else "high")
    return {
        "mode": str(mode or "unknown"),
        "symbol": str(symbol or "unknown"),
        "tf": str(int(tf or 0)),
        "hour": str(int(hour) // 4),
        "dow": str(int(dow)),
        "side": "long" if side > 0 else ("short" if side < 0 else "flat"),
        "quality": qb,
    }


def _active_indices(features: Dict[str, Any]) -> List[int]:
    idx = [0]  # bias
    for key, value in sorted((str(k), str(v)) for k, v in (features or {}).items()):
        idx.append(_hash_index(f"{key}={value}"))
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
        "enough": n >= 10,
    }


class NeuralStore:
    """Per-user hashed-feature MLP stored in one JSON file."""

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
            "correct": 0,
            "loss": 0.0,
            "updated": 0.0,
            "recent": [],
            "last_trace": {},
        }

    def _model(self, uid: Any) -> Dict[str, Any]:
        key = str(uid)
        self._load()
        m = self._data.get(key)
        if not isinstance(m, dict) or not all(k in m for k in ("w1", "b1", "w2", "b2")):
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
        """Confidence multiplier: 0.35 at sample 30, ramping to 1.0 by sample 90."""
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
               h: List[float], raw_p: float, p: float, y: float | None = None) -> Dict[str, Any]:
        """Real values behind one prediction: inputs, hidden neurons, weights, output."""
        inputs: list[dict[str, Any]] = []
        for key, value in [("bias", "1")] + sorted((str(k), str(v)) for k, v in (features or {}).items()):
            i = 0 if key == "bias" else _hash_index(f"{key}={value}")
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

    def learn(self, uid: Any, features: Dict[str, Any], label: float, lr: float = LR) -> float:
        with self._lock:
            m = self._model(uid)
            idx = _active_indices(features)
            y = 1.0 if float(label) > 0 else 0.0
            p_raw = 0.5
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
            m["n"] = n
            # Score the prediction made BEFORE this update (online/out-of-sample).
            m["correct"] = int(m.get("correct", 0)) + (1 if (p_raw >= 0.5) == (y >= 0.5) else 0)
            prev = float(m.get("loss", 0.0))
            m["loss"] = loss if n == 1 else (prev * 0.95 + loss * 0.05)
            m["updated"] = time.time()
            recent = list(m.get("recent") or [])
            recent.append({"p": round(p_raw, 4), "y": int(y), "ts": int(time.time())})
            m["recent"] = recent[-MAX_RECENT:]
            calibrated = self._calibrated(m, raw_final)
            m["last_trace"] = self._trace(m, features, idx, h_final, raw_final, calibrated, y)
            self._save()
            return float(p_raw)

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
            w2 = [float(x) for x in m.get("w2", [])]
            norm = math.sqrt(sum(x * x for x in w2) + sum(
                float(w) ** 2 for row in m.get("w1", []) for w in row
            ))
            ev = _eval_scores(m)
            active = self._is_active(m)
            return {
                "enabled": True,
                "samples": n,
                "accuracy": (float(m.get("correct", 0)) / n) if n else 0.0,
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
                "eval": ev,
                "recent": list(m.get("recent") or [])[-8:],
                "last_trace": m.get("last_trace") or {},
            }

    def reset(self, uid: Any) -> None:
        with self._lock:
            self._load()
            self._data.pop(str(uid), None)
            self._save()
