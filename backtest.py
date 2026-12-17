"""Backtest every strategy mode on real market data.

Stages (run from the repo root):
    python backtest.py fetch      # download + cache OHLC data
    python backtest.py signals    # run ScalpStrategy over every dataset, cache signals
    python backtest.py baseline   # simulate baseline exits for every mode
    python backtest.py tune       # grid-search stop / target / trailing per mode
    python backtest.py all        # fetch + signals + baseline + tune

Data: Binance public mirror (crypto 5m/15m/1h) and Yahoo Finance (futures/FX).
Signals come from the real bot.strategy.ScalpStrategy code. Exits are simulated
on the OHLC bars after the signal (entry at next bar open, stop checked before
target, fees from bot.costs). Results are saved to data/backtest_report.json.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import pickle
import statistics
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import requests

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from bot.costs import round_trip_cost_price  # noqa: E402
from bot.engine import _asset_class_for  # noqa: E402
from bot.models import SUPPORTED_STRATEGY_MODES, StrategySettings  # noqa: E402
from bot.strategy import ScalpStrategy  # noqa: E402

CACHE = ROOT / "data" / "backtest_cache"
CACHE.mkdir(parents=True, exist_ok=True)
REPORT = ROOT / "data" / "backtest_report.json"

ALL_MODES = sorted(SUPPORTED_STRATEGY_MODES)
LEVEL_MODES = {
    "call_wall_rejection", "put_wall_bounce", "gex_wall_breakout", "gamma_flip_regime",
    "iv_wall_fade", "confluence_master", "ronin_trinity", "vwap_gamma_fade",
}

CRYPTO = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "DOGEUSDT",
          "ADAUSDT", "AVAXUSDT", "LINKUSDT", "LTCUSDT"]
YAHOO = [("ES=F", "MESM6"), ("NQ=F", "MNQM6"), ("GC=F", "MGCM6"),
         ("EURUSD=X", "EURUSD"), ("GBPUSD=X", "GBPUSD"), ("CL=F", "MCLM6")]
INTERVALS = {"5m": 300, "15m": 900, "1h": 3600}
YAHOO_RANGE = {"5m": "30d", "15m": "60d", "1h": "6mo"}
CRYPTO_BARS = 3000


# ----------------------------------------------------------------- data fetch
def _get(url: str, params: dict | None = None, tries: int = 4) -> Any:
    last: Exception | None = None
    for attempt in range(tries):
        try:
            r = requests.get(url, params=params, timeout=25, headers={"User-Agent": "Mozilla/5.0"})
            r.raise_for_status()
            return r.json()
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(1.0 + attempt)
    raise RuntimeError(f"GET failed {url}: {last}")


def fetch_binance(symbol: str, interval: str, want: int = CRYPTO_BARS) -> list[dict]:
    out: list[dict] = []
    end_time: int | None = None
    while len(out) < want:
        params = {"symbol": symbol, "interval": interval, "limit": 1000}
        if end_time is not None:
            params["endTime"] = end_time
        rows = _get("https://data-api.binance.vision/api/v3/klines", params)
        if not rows:
            break
        chunk = [{"t": int(r[0]), "o": float(r[1]), "h": float(r[2]), "l": float(r[3]),
                  "c": float(r[4]), "v": float(r[5])} for r in rows]
        out = chunk + out
        end_time = int(rows[0][0]) - 1
        if len(rows) < 1000:
            break
    # de-dupe by timestamp, sort, keep last `want`
    seen: dict[int, dict] = {b["t"]: b for b in out}
    bars = [seen[k] for k in sorted(seen)]
    return bars[-want:]


def fetch_yahoo(ticker: str, interval: str) -> list[dict]:
    data = _get(f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}",
                {"range": YAHOO_RANGE[interval], "interval": interval})
    res = data["chart"]["result"][0]
    ts = res.get("timestamp") or []
    q = res["indicators"]["quote"][0]
    vols = q.get("volume") or [0] * len(ts)
    bars = []
    for t, o, h, l, c, v in zip(ts, q["open"], q["high"], q["low"], q["close"], vols):
        if None in (o, h, l, c):
            continue
        bars.append({"t": int(t) * 1000, "o": float(o), "h": float(h), "l": float(l),
                     "c": float(c), "v": float(v or 0)})
    return bars


def dataset_specs() -> list[dict]:
    specs = []
    for sym in CRYPTO:
        for interval in INTERVALS:
            specs.append({"name": f"{sym}_{interval}", "symbol": sym, "cost_symbol": sym,
                          "interval": interval, "source": "binance"})
    for ticker, cost_symbol in YAHOO:
        for interval in INTERVALS:
            specs.append({"name": f"{ticker.replace('=', '_')}_{interval}", "symbol": ticker,
                          "cost_symbol": cost_symbol, "interval": interval, "source": "yahoo"})
    return specs


def cmd_fetch() -> None:
    for spec in dataset_specs():
        path = CACHE / f"{spec['name']}.json"
        if path.exists():
            continue
        try:
            if spec["source"] == "binance":
                bars = fetch_binance(spec["symbol"], spec["interval"])
            else:
                bars = fetch_yahoo(spec["symbol"], spec["interval"])
            path.write_text(json.dumps(bars))
            print(f"fetched {spec['name']}: {len(bars)} bars")
        except Exception as exc:  # noqa: BLE001
            print(f"FAILED {spec['name']}: {exc}")
        time.sleep(0.15)


def load_bars(spec: dict) -> list[dict]:
    path = CACHE / f"{spec['name']}.json"
    if not path.exists():
        return []
    return json.loads(path.read_text())


# ------------------------------------------------------------- signal capture
def base_settings(spec: dict) -> StrategySettings:
    tf = INTERVALS[spec["interval"]]
    return StrategySettings(
        symbol=spec["cost_symbol"], strategy_mode="ema_cross_sma_filter",
        timeframe_seconds=tf, sma_period=100, ema_fast_period=5, ema_slow_period=10,
        supertrend_atr_period=10, supertrend_multiplier=1.5, supertrend_use_wilder=True,
        swing_lookback=20, bollinger_period=20, bollinger_std=2.0,
        macd_fast=12, macd_slow=26, macd_signal=9, donchian_period=20, vwap_period=30,
        profile_lookback=300, delta_lookback=20, rapid_bars=4, orb_range_min=15,
        vwap_dev_sigma=2.5, flip_trail_atr=1.0, flip_min_trail_ticks=6.0,
        flip_max_trail_ticks=40.0, asset_class=_asset_class_for(spec["cost_symbol"]),
    )


def rolling_levels(closes: list[float], i: int) -> dict[str, float]:
    """Levels a trader could know before bar i (no lookahead)."""
    prior = closes[max(0, i - 100):i]
    if len(prior) < 30:
        return {}
    call_wall = max(prior)
    put_wall = min(prior)
    sma50 = sum(closes[i - 50:i]) / 50
    recent = closes[i - 20:i]
    std = statistics.pstdev(recent) if len(recent) > 1 else 0.0
    return {
        "gex_call_wall": call_wall, "gex_put_wall": put_wall,
        "gex_flip": sma50, "iv_upper": sma50 + 2.0 * std, "iv_lower": sma50 - 2.0 * std,
    }


def _signals_one(spec: dict) -> tuple[str, dict[str, list[dict]], str]:
    bars = load_bars(spec)
    if len(bars) < 250:
        return spec["name"], {}, f"skip {spec['name']} ({len(bars)} bars)"
    bars = bars[-3000:]
    t0 = time.time()
    settings = base_settings(spec)
    strat = ScalpStrategy(settings)
    closes = [b["c"] for b in bars]
    per_mode: dict[str, list[dict]] = {m: [] for m in ALL_MODES}
    for i, bar in enumerate(bars):
        if i >= 120:
            lv = rolling_levels(closes, i)
            if lv:
                strat.update_settings(replace(settings, **lv))
        ts = bar["t"] / 1000.0
        signals = strat.update_modes(bar["c"], tuple(ALL_MODES), event_timestamp=ts, once_per_bucket=True)
        for mode, sig in signals.items():
            if sig.entry_signal:
                per_mode[mode].append({
                    "i": i, "side": int(sig.entry_signal),
                    "stop": sig.estimated_stop_price, "target": sig.target_price,
                    "atr": sig.atr, "quality": sig.quality_score, "note": sig.note,
                    "price": bar["c"],
                })
    counts = sum(len(v) for v in per_mode.values())
    return spec["name"], per_mode, f"signals {spec['name']}: {len(bars)} bars, {counts} signals, {time.time() - t0:.1f}s"


def cmd_signals() -> None:
    from concurrent.futures import ProcessPoolExecutor, as_completed
    out_path = CACHE / "signals.pkl"
    all_signals: dict[str, dict[str, list[dict]]] = {}
    specs = dataset_specs()
    workers = max(1, min(len(specs), (os.cpu_count() or 2)))
    with ProcessPoolExecutor(max_workers=workers) as ex:
        futs = [ex.submit(_signals_one, spec) for spec in specs]
        for fut in as_completed(futs):
            name, per_mode, msg = fut.result()
            print(msg, flush=True)
            if per_mode:
                all_signals[name] = per_mode
    out_path.write_bytes(pickle.dumps(all_signals))
    print(f"saved {out_path}", flush=True)


# ----------------------------------------------------------------- simulation
def _cost_price(cost_symbol: str, price: float) -> float:
    try:
        return float(round_trip_cost_price(cost_symbol, price))
    except Exception:  # noqa: BLE001
        return 0.0


def simulate(bars: list[dict], signals: list[dict], cost_symbol: str, *,
             stop_mode: str = "signal", rr: float | None = 2.0,
             trail_atr: float = 0.0, trail_after_r: float = 1.0,
             always_in: bool = False, max_hold: int = 400) -> list[dict]:
    """Simulate one mode on one dataset. Returns closed trades with net R."""
    if not signals:
        return []
    by_bar: dict[int, dict] = {}
    for s in signals:
        by_bar.setdefault(s["i"], s)
    trades: list[dict] = []
    pos: dict | None = None
    pending: dict | None = None
    n = len(bars)

    def close_pos(exit_price: float, j: int, reason: str) -> None:
        nonlocal pos
        if pos is None:
            return
        side = pos["side"]
        risk = pos["risk"]
        gross_r = side * (exit_price - pos["entry"]) / risk
        net_r = gross_r - pos["cost"] / risk
        trades.append({
            "side": side, "entry_i": pos["entry_i"], "exit_i": j,
            "entry": pos["entry"], "exit": exit_price, "risk": risk,
            "gross_r": gross_r, "net_r": net_r, "reason": reason,
            "bars": j - pos["entry_i"], "entry_t": bars[pos["entry_i"]]["t"],
            "exit_t": bars[j]["t"],
        })
        pos = None

    for i in range(n):
        bar = bars[i]
        # 1) enter at this bar's open from a signal on the previous close
        if pending is not None and pos is None:
            sig = pending
            pending = None
            side = sig["side"]
            entry = float(bar["o"])
            atr = sig.get("atr") or entry * 0.005
            stop = None
            if stop_mode == "signal" and sig.get("stop"):
                cand = float(sig["stop"])
                if side * (entry - cand) > 0:
                    stop = cand
            if stop is None:
                mult = 1.0 if stop_mode == "signal" else float(stop_mode.replace("atr", "") or 1.5)
                stop = entry - side * atr * mult
            risk = abs(entry - stop)
            if risk > 0 and risk < entry * 0.25:
                target = None
                if always_in:
                    target = None
                elif rr is None:
                    tgt = sig.get("target")
                    if tgt and side * (float(tgt) - entry) > 0:
                        target = float(tgt)
                    else:
                        target = entry + side * risk * 2.0
                else:
                    target = entry + side * risk * float(rr)
                pos = {
                    "side": side, "entry": entry, "stop": stop, "target": target,
                    "risk": risk, "atr": atr, "cost": _cost_price(cost_symbol, entry),
                    "entry_i": i, "best": entry,
                }
        # 2) manage open position on this bar (stop first = conservative)
        if pos is not None:
            side = pos["side"]
            stop = pos["stop"]
            target = pos["target"]
            hit_stop = (bar["l"] <= stop) if side > 0 else (bar["h"] >= stop)
            hit_tgt = target is not None and ((bar["h"] >= target) if side > 0 else (bar["l"] <= target))
            if hit_stop:
                fill = stop
                if side > 0 and bar["o"] < stop:
                    fill = bar["o"]
                elif side < 0 and bar["o"] > stop:
                    fill = bar["o"]
                close_pos(fill, i, "stop")
            elif hit_tgt:
                close_pos(target, i, "target")
            elif i - pos["entry_i"] >= max_hold:
                close_pos(bar["c"], i, "time")
            else:
                # trailing stop ratchet (uses this bar's extreme for next bar)
                if trail_atr > 0:
                    if side > 0:
                        pos["best"] = max(pos["best"], bar["h"])
                        if pos["best"] >= pos["entry"] + trail_after_r * pos["risk"]:
                            cand = pos["best"] - trail_atr * pos["atr"]
                            if cand > pos["stop"]:
                                pos["stop"] = cand
                    else:
                        pos["best"] = min(pos["best"], bar["l"])
                        if pos["best"] <= pos["entry"] - trail_after_r * pos["risk"]:
                            cand = pos["best"] + trail_atr * pos["atr"]
                            if cand < pos["stop"]:
                                pos["stop"] = cand
        # 3) signal on this bar's close
        sig = by_bar.get(i)
        if sig is not None:
            if pos is None:
                pending = sig
            elif sig["side"] != pos["side"]:
                close_pos(bar["c"], i, "flip")
                pending = sig
    if pos is not None:
        close_pos(bars[-1]["c"], n - 1, "end")
    return trades


# ------------------------------------------------------------------- metrics
def metrics(trades: list[dict]) -> dict:
    if not trades:
        return {"trades": 0, "win_rate": 0.0, "expectancy": 0.0, "total_r": 0.0,
                "profit_factor": 0.0, "avg_win": 0.0, "avg_loss": 0.0,
                "max_dd": 0.0, "max_loss_streak": 0, "avg_bars": 0.0}
    rs = [t["net_r"] for t in trades]
    wins = [r for r in rs if r > 0]
    losses = [r for r in rs if r <= 0]
    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    ordered = sorted(trades, key=lambda t: (t["exit_t"], t["exit_i"]))
    cum = peak = dd = 0.0
    streak = worst = 0
    for t in ordered:
        cum += t["net_r"]
        peak = max(peak, cum)
        dd = max(dd, peak - cum)
        if t["net_r"] <= 0:
            streak += 1
            worst = max(worst, streak)
        else:
            streak = 0
    return {
        "trades": len(rs),
        "win_rate": len(wins) / len(rs),
        "expectancy": sum(rs) / len(rs),
        "total_r": sum(rs),
        "profit_factor": (gross_win / gross_loss) if gross_loss > 0 else (99.0 if gross_win > 0 else 0.0),
        "avg_win": (sum(wins) / len(wins)) if wins else 0.0,
        "avg_loss": (sum(losses) / len(losses)) if losses else 0.0,
        "max_dd": dd,
        "max_loss_streak": worst,
        "avg_bars": sum(t["bars"] for t in trades) / len(trades),
    }


def aggregate(per_dataset: dict[str, list[dict]]) -> dict:
    all_trades = [t for ts in per_dataset.values() for t in ts]
    m = metrics(all_trades)
    ds_with = [ts for ts in per_dataset.values() if len(ts) >= 3]
    if ds_with:
        pos = sum(1 for ts in ds_with if sum(t["net_r"] for t in ts) > 0)
        m["positive_datasets_pct"] = pos / len(ds_with)
        m["datasets"] = len(ds_with)
    else:
        m["positive_datasets_pct"] = 0.0
        m["datasets"] = 0
    return m


def load_signals() -> dict[str, dict[str, list[dict]]]:
    p = CACHE / "signals.pkl"
    if not p.exists():
        raise SystemExit("run `python backtest.py signals` first")
    return pickle.loads(p.read_bytes())


def load_datasets() -> dict[str, list[dict]]:
    out = {}
    for spec in dataset_specs():
        bars = load_bars(spec)
        if len(bars) >= 250:
            out[spec["name"]] = bars
    return out


def spec_by_name() -> dict[str, dict]:
    return {s["name"]: s for s in dataset_specs()}


def run_combo(signals: dict, datasets: dict, specs: dict, mode: str, **kw) -> dict:
    per_ds: dict[str, list[dict]] = {}
    for name, bars in datasets.items():
        sigs = signals.get(name, {}).get(mode, [])
        if not sigs:
            continue
        per_ds[name] = simulate(bars, sigs, specs[name]["cost_symbol"],
                                always_in=(mode == "rapid_trend_flip"), **kw)
    return aggregate(per_ds)


def cmd_baseline() -> None:
    signals = load_signals()
    datasets = load_datasets()
    specs = spec_by_name()
    report: dict[str, Any] = {"baseline": {}, "tuned": {}, "verdict": {}}
    print(f"{'mode':32s} {'trades':>7s} {'win%':>6s} {'expR':>7s} {'PF':>6s} {'totR':>8s} {'DD':>7s} {'posDS':>6s}")
    for mode in ALL_MODES:
        m = run_combo(signals, datasets, specs, mode, stop_mode="signal", rr=2.0)
        report["baseline"][mode] = m
        print(f"{mode:32s} {m['trades']:7d} {m['win_rate']*100:6.1f} {m['expectancy']:7.3f} "
              f"{m['profit_factor']:6.2f} {m['total_r']:8.1f} {m['max_dd']:7.1f} "
              f"{m.get('positive_datasets_pct', 0)*100:5.0f}%")
    REPORT.write_text(json.dumps(report, indent=1))
    print(f"saved {REPORT}")


def cmd_tune() -> None:
    signals = load_signals()
    datasets = load_datasets()
    specs = spec_by_name()
    report = json.loads(REPORT.read_text()) if REPORT.exists() else {}
    report.setdefault("baseline", {})
    report.setdefault("tuned", {})
    report.setdefault("verdict", {})
    grid = []
    for stop_mode in ("signal", "atr1.5"):
        for rr in (None, 1.0, 1.5, 2.0, 3.0):
            for trail in ((0.0, 1.0), (1.5, 1.0)):
                grid.append({"stop_mode": stop_mode, "rr": rr,
                             "trail_atr": trail[0], "trail_after_r": trail[1]})
    print(f"tuning {len(ALL_MODES)} modes x {len(grid)} combos ...")
    for mode in ALL_MODES:
        if mode == "rapid_trend_flip":
            m = run_combo(signals, datasets, specs, mode, stop_mode="atr1.0", rr=None,
                          trail_atr=1.0, trail_after_r=0.0)
            report["tuned"][mode] = {"params": {"stop_mode": "atr1.0", "rr": None,
                                                "trail_atr": 1.0, "trail_after_r": 0.0}, **m}
            continue
        best = None
        for combo in grid:
            m = run_combo(signals, datasets, specs, mode, **combo)
            if m["trades"] < 20:
                continue
            # rank: expectancy with a robustness bonus, require enough trades
            score = m["expectancy"] + 0.15 * m.get("positive_datasets_pct", 0.0) \
                - 0.002 * m["max_dd"] / max(1, m["trades"]) * 10
            if best is None or score > best[0]:
                best = (score, combo, m)
        if best is None:
            # too few trades in every combo: keep baseline-style best by trades
            m = run_combo(signals, datasets, specs, mode, stop_mode="signal", rr=2.0)
            report["tuned"][mode] = {"params": {"stop_mode": "signal", "rr": 2.0,
                                                "trail_atr": 0.0, "trail_after_r": 1.0}, **m}
        else:
            _, combo, m = best
            report["tuned"][mode] = {"params": combo, **m}
        t = report["tuned"][mode]
        print(f"{mode:32s} trades={t['trades']:5d} expR={t['expectancy']:+.3f} "
              f"PF={t['profit_factor']:.2f} totR={t['total_r']:+.1f} "
              f"params={t['params']}")
    REPORT.write_text(json.dumps(report, indent=1))
    print(f"saved {REPORT}")


def tune_modes(modes: list[str]) -> dict[str, Any]:
    signals = load_signals()
    datasets = load_datasets()
    specs = spec_by_name()
    grid = []
    for stop_mode in ("signal", "atr1.5"):
        for rr in (None, 1.0, 1.5, 2.0, 3.0):
            for trail in ((0.0, 1.0), (1.5, 1.0)):
                grid.append({"stop_mode": stop_mode, "rr": rr,
                             "trail_atr": trail[0], "trail_after_r": trail[1]})
    out: dict[str, Any] = {}
    for mode in modes:
        if mode not in ALL_MODES:
            continue
        if mode == "rapid_trend_flip":
            m = run_combo(signals, datasets, specs, mode, stop_mode="atr1.0", rr=None,
                          trail_atr=1.0, trail_after_r=0.0)
            out[mode] = {"params": {"stop_mode": "atr1.0", "rr": None,
                                     "trail_atr": 1.0, "trail_after_r": 0.0}, **m}
            continue
        best = None
        for combo in grid:
            m = run_combo(signals, datasets, specs, mode, **combo)
            if m["trades"] < 20:
                continue
            score = m["expectancy"] + 0.15 * m.get("positive_datasets_pct", 0.0) \
                - 0.002 * m["max_dd"] / max(1, m["trades"]) * 10
            if best is None or score > best[0]:
                best = (score, combo, m)
        if best is None:
            m = run_combo(signals, datasets, specs, mode, stop_mode="signal", rr=2.0)
            out[mode] = {"params": {"stop_mode": "signal", "rr": 2.0,
                                     "trail_atr": 0.0, "trail_after_r": 1.0}, **m}
        else:
            _, combo, m = best
            out[mode] = {"params": combo, **m}
        t = out[mode]
        print(f"{mode:32s} trades={t['trades']:5d} expR={t['expectancy']:+.3f} "
              f"PF={t['profit_factor']:.2f} totR={t['total_r']:+.1f} params={t['params']}", flush=True)
    return out


def cmd_tune_modes(outfile: str, modes_csv: str) -> None:
    modes = [m.strip() for m in modes_csv.split(",") if m.strip()]
    result = tune_modes(modes)
    path = Path(outfile)
    if not path.is_absolute():
        path = ROOT / path
    path.write_text(json.dumps(result, indent=1))
    print(f"saved {path}", flush=True)


def cmd_report() -> None:
    if REPORT.exists():
        report = json.loads(REPORT.read_text())
        tuned = report.get("tuned", {})
    else:
        tuned = {}
        for tag in ("a", "b", "c"):
            p = ROOT / "data" / f"backtest_tune_{tag}.json"
            if p.exists():
                try:
                    tuned.update(json.loads(p.read_text()))
                except Exception:
                    pass
    for t in tuned.values():
        wr = float(t.get("win_rate", 0) or 0)
        if 0 < wr <= 1.0:
            wr *= 100.0
        t["win_rate"] = round(wr, 2)
        pos = float(t.get("positive_datasets_pct", 0) or 0)
        if 0 < pos <= 1.0:
            pos *= 100.0
        t["positive_datasets_pct"] = round(pos, 1)
    total_trades = sum(t.get("trades", 0) for t in tuned.values())
    kept, removed = [], []
    print(f"TOTAL TRADES (tuned, all modes): {total_trades} across {len(tuned)} modes")
    print(f"{'mode':32s} {'trades':>6s} {'win%':>5s} {'expR':>7s} {'PF':>5s} {'avgW':>6s} {'avgL':>6s} {'totR':>8s} {'DD':>6s} {'posDS':>5s} verdict")
    for mode, t in sorted(tuned.items(), key=lambda kv: kv[1].get("expectancy", 0), reverse=True):
        keep = (t.get("trades", 0) >= 30 and t.get("expectancy", 0) > 0.03
                and t.get("profit_factor", 0) >= 1.1 and t.get("total_r", 0) > 0)
        verdict = "KEEP" if keep else "REMOVE"
        (kept if keep else removed).append(mode)
        print(f"{mode:32s} {t.get('trades',0):6d} {t.get('win_rate',0):5.1f} "
              f"{t.get('expectancy',0):+7.3f} {t.get('profit_factor',0):5.2f} "
              f"{t.get('avg_win',0):+6.2f} {t.get('avg_loss',0):+6.2f} "
              f"{t.get('total_r',0):+8.1f} {t.get('max_dd',0):6.1f} "
              f"{t.get('positive_datasets_pct',0):4.0f}% {verdict}")
    report = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime()),
        "total_trades": total_trades,
        "verdict_rule": "KEEP if trades>=30, expectancy>0.03R, profit_factor>=1.1, total_r>0",
        "kept": kept, "removed": removed, "tuned": tuned,
    }
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(json.dumps(report, indent=1))
    print(f"\nlegacy modes kept: {len(kept)}  removed: {len(removed)}  -> {REPORT}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("stage", choices=["fetch", "signals", "baseline", "tune", "tune-modes", "report", "all"])
    ap.add_argument("extra", nargs="*")
    args = ap.parse_args()
    if args.stage == "tune-modes":
        cmd_tune_modes(args.extra[0], args.extra[1])
        return
    if args.stage in ("fetch", "all"):
        cmd_fetch()
    if args.stage in ("signals", "all"):
        cmd_signals()
    if args.stage in ("baseline", "all"):
        cmd_baseline()
    if args.stage in ("tune", "all"):
        cmd_tune()
    if args.stage in ("report", "all"):
        cmd_report()


if __name__ == "__main__":
    main()
