"""Shared honest metrics/reporting helpers for the Mega Tune runs.

All tuners must use real bar data and real fills/costs.  The summary keeps the
most recent ``target`` trades chronologically and reports the full sample plus
70/30 chronological train/test.  Nothing here edits a result or hides losses.
"""
from __future__ import annotations

import json
import math
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Iterable

import numpy as np

ROOT = Path(__file__).resolve().parent
TARGET_TRADES = 1000
TARGET_PF = 2.0


def quick_metric(rs: Iterable[float]) -> dict[str, Any]:
    arr = np.asarray(list(rs), dtype=float)
    if len(arr) == 0:
        return {"trades": 0, "win_rate": 0.0, "expectancy": 0.0, "profit_factor": 0.0,
                "total_r": 0.0, "max_dd": 0.0, "avg_win": 0.0, "avg_loss": 0.0}
    wins = arr[arr > 0]
    losses = arr[arr <= 0]
    gw = float(wins.sum())
    gl = abs(float(losses.sum()))
    eq = np.cumsum(arr)
    peak = np.maximum.accumulate(np.concatenate([[0.0], eq]))
    dd = float(np.max(peak[1:] - eq))
    return {
        "trades": int(len(arr)),
        "win_rate": round(100.0 * len(wins) / len(arr), 2),
        "expectancy": round(float(arr.mean()), 4),
        "profit_factor": round(gw / gl, 3) if gl > 0 else (999.0 if gw > 0 else 0.0),
        "total_r": round(float(arr.sum()), 2),
        "max_dd": round(dd, 2),
        "avg_win": round(float(wins.mean()), 3) if len(wins) else 0.0,
        "avg_loss": round(float(losses.mean()), 3) if len(losses) else 0.0,
    }


def _trade_ds(t: dict[str, Any]) -> str:
    return str(t.get("ds") or t.get("dataset") or t.get("symbol") or "?")


def _trade_time(t: dict[str, Any], entry: bool = True) -> int:
    for k in (("entry_t", "entry_time", "signal_t") if entry else ("exit_t", "exit_time")):
        v = t.get(k)
        if v is not None:
            try:
                return int(v)
            except Exception:  # noqa: BLE001
                pass
    return 0


def summarize(trades: list[dict[str, Any]], params: dict[str, Any],
              target: int = TARGET_TRADES, *, cap: str = "recent",
              universe: str = "", note: str = "", extra: dict[str, Any] | None = None) -> dict[str, Any]:
    """Chronologically sort real trades, keep ``target`` trades, report all splits."""
    ordered = sorted(trades, key=lambda t: (_trade_time(t, True), _trade_time(t, False), _trade_ds(t)))
    total_available = len(ordered)
    if cap == "recent" and len(ordered) > target:
        ordered = ordered[-target:]
    elif cap == "first" and len(ordered) > target:
        ordered = ordered[:target]
    split = int(len(ordered) * 0.7)
    tr, te = ordered[:split], ordered[split:]
    allm = quick_metric([float(t["r"]) for t in ordered])
    trm = quick_metric([float(t["r"]) for t in tr])
    tem = quick_metric([float(t["r"]) for t in te])
    per_ds: dict[str, list[float]] = defaultdict(list)
    for t in ordered:
        per_ds[_trade_ds(t)].append(float(t["r"]))
    counted = [v for v in per_ds.values() if len(v) >= 2]
    pos = sum(1 for v in counted if sum(v) > 0)
    pos_pct = round(100.0 * pos / len(counted), 1) if counted else 0.0
    res: dict[str, Any] = {
        **allm,
        "positive_datasets_pct": pos_pct,
        "datasets": len(counted),
        "datasets_used": sorted(per_ds),
        "target_met": bool(len(ordered) >= target),
        "trades_collected": int(total_available),
        "total_available": int(total_available),
        "train": trm,
        "test": tem,
        "params": params,
        "note": note,
        "universe": universe,
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()),
    }
    if extra:
        res.update(extra)
    return res


def meets_target(res: dict[str, Any], *, strict_split: bool = False) -> bool:
    if int(res.get("trades") or 0) < TARGET_TRADES or float(res.get("profit_factor") or 0) < TARGET_PF:
        return False
    if strict_split:
        if float((res.get("train") or {}).get("profit_factor") or 0) < TARGET_PF:
            return False
        if float((res.get("test") or {}).get("profit_factor") or 0) < TARGET_PF:
            return False
    return True


def rank_key(res: dict[str, Any]) -> tuple:
    """Higher is better: target hit, robust split PF, all PF, positive datasets."""
    n = int(res.get("trades") or 0)
    all_pf = float(res.get("profit_factor") or 0)
    tr_pf = float((res.get("train") or {}).get("profit_factor") or 0)
    te_pf = float((res.get("test") or {}).get("profit_factor") or 0)
    pos = float(res.get("positive_datasets_pct") or 0)
    target_hit = int(n >= TARGET_TRADES and all_pf >= TARGET_PF)
    strict_hit = int(n >= TARGET_TRADES and min(all_pf, tr_pf, te_pf) >= TARGET_PF)
    robust = min(all_pf, tr_pf * 0.85, te_pf * 0.85)
    return (target_hit, strict_hit, round(robust, 3), round(all_pf, 3), round(pos, 1), min(n, TARGET_TRADES))


def save_group(path: Path, group: str, modes: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    out = {
        "group": group,
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()),
        "target_trades": TARGET_TRADES,
        "target_pf": TARGET_PF,
        "modes": modes,
    }
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(out, indent=1), encoding="utf-8")
    tmp.replace(path)


def load_group(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def print_best(name: str, res: dict[str, Any]) -> None:
    tr = res.get("train") or {}
    te = res.get("test") or {}
    print(
        f"{name:36} n={int(res.get('trades') or 0):5} pf={float(res.get('profit_factor') or 0):6.3f} "
        f"tr={float(tr.get('profit_factor') or 0):6.3f}/{int(tr.get('trades') or 0):4} "
        f"te={float(te.get('profit_factor') or 0):6.3f}/{int(te.get('trades') or 0):4} "
        f"pos={float(res.get('positive_datasets_pct') or 0):5.1f}% params={res.get('params')}",
        flush=True,
    )
