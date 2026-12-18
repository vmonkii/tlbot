"""Tiny online neural network for trade-quality learning (pure Python, no deps).

It learns from every closed trade (net PnL > 0 = win) and predicts the win
probability of a setup from hashed features: strategy mode, symbol, timeframe,
hour-of-day block, weekday, side and setup-quality bucket.

The model is a small one-hidden-layer MLP trained with online SGD on binary
cross-entropy. Weights live in ``neural_weights.json`` next to the brain DB so
learning survives restarts. Every public method is failure-safe: a broken
weights file or bad input never stops a trade from being recorded.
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
MIN_SAMPLES_FOR_SCORE = 5   # below this the brain returns neutral 0.5
LR = 0.08
STEPS_PER_SAMPLE = 3
MAX_RECENT = 20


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


def _active_indices(features: Dict[str, Any]) -> List[int]:
    idx = [0]  # bias
    for key, value in sorted((str(k), str(v)) for k, v in (features or {}).items()):
        idx.append(_hash_index(f"{key}={value}"))
    return sorted(set(idx))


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

    def predict(self, uid: Any, features: Dict[str, Any]) -> float:
        with self._lock:
            m = self._model(uid)
            if int(m.get("n", 0)) < MIN_SAMPLES_FOR_SCORE:
                return 0.5
            _h, p = self._forward(m, _active_indices(features))
            return float(max(0.0, min(1.0, p)))

    def learn(self, uid: Any, features: Dict[str, Any], label: float, lr: float = LR) -> float:
        with self._lock:
            m = self._model(uid)
            idx = _active_indices(features)
            y = 1.0 if float(label) > 0 else 0.0
            p = 0.5
            for _ in range(STEPS_PER_SAMPLE):
                h, p = self._forward(m, idx)
                dz = p - y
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
            loss = -(y * math.log(max(p, 1e-9)) + (1.0 - y) * math.log(max(1.0 - p, 1e-9)))
            n = int(m.get("n", 0)) + 1
            m["n"] = n
            m["correct"] = int(m.get("correct", 0)) + (1 if (p >= 0.5) == (y >= 0.5) else 0)
            prev = float(m.get("loss", 0.0))
            m["loss"] = loss if n == 1 else (prev * 0.95 + loss * 0.05)
            m["updated"] = time.time()
            recent = list(m.get("recent") or [])
            recent.append({"p": round(p, 4), "y": int(y), "ts": int(time.time())})
            m["recent"] = recent[-MAX_RECENT:]
            self._save()
            return float(p)

    def state(self, uid: Any) -> Dict[str, Any]:
        with self._lock:
            m = self._model(uid)
            n = int(m.get("n", 0))
            w2 = [float(x) for x in m.get("w2", [])]
            norm = math.sqrt(sum(x * x for x in w2) + sum(
                float(w) ** 2 for row in m.get("w1", []) for w in row
            ))
            return {
                "enabled": True,
                "samples": n,
                "accuracy": (float(m.get("correct", 0)) / n) if n else 0.0,
                "loss": round(float(m.get("loss", 0.0)), 4),
                "input_dim": INPUT_DIM,
                "hidden_dim": HIDDEN_DIM,
                "weights_norm": round(norm, 3),
                "updated": float(m.get("updated", 0.0)),
                "ready": n >= MIN_SAMPLES_FOR_SCORE,
                "recent": list(m.get("recent") or [])[-8:],
            }

    def reset(self, uid: Any) -> None:
        with self._lock:
            self._load()
            self._data.pop(str(uid), None)
            self._save()
