#!/usr/bin/env python3
"""Auto-resume runner for the full 49-card Mega Backtest.

Runs the three fixed-parameter backtest scripts in order:
  mega_backtest_desk.py    -> data/mega_backtest_desk.json (28 modes)
  mega_backtest_trader.py  -> data/mega_backtest_trader.json (13 modes)
  mega_backtest_special.py -> data/mega_backtest_special.json (8 modes)

Each script checkpoints finished work (desk: /tmp/mega_desk_state.json,
trader/special: their JSON output). This runner:
  * validates checkpoints before every attempt and moves a corrupt checkpoint
    aside (".corrupt-<timestamp>") so the script can rewind and rebuild it;
  * retries failed/incomplete passes with capped exponential backoff;
  * keeps retrying until all 49 cards are present and valid (default
    --retries 0 = retry forever; pass --retries N for a finite cap);
  * merges the three result files into data/mega_backtest_results.json.

A killed runner loses nothing: run the same command again and the scripts
resume from their checkpoints. Data caches are expected in /tmp/mega_cache,
/tmp/tick_cache and the 1m rally cache; the result files are committed.

Usage:
  .venv/bin/python mega_backtest_all.py                # run/resume everything
  .venv/bin/python mega_backtest_all.py --retries 5    # stop after 5 failed passes
  .venv/bin/python mega_backtest_all.py --merge-only   # merge existing results
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
DESK_OUT = ROOT / "data" / "mega_backtest_desk.json"
TRADER_OUT = ROOT / "data" / "mega_backtest_trader.json"
SPECIAL_OUT = ROOT / "data" / "mega_backtest_special.json"
MERGED_OUT = ROOT / "data" / "mega_backtest_results.json"
# 2026-12-21 tuned search results (1,000 trades, PF >= 2) override the older
# fixed-parameter reruns for the modes they cover. Uncovered modes keep the
# honest older Mega Backtest numbers; nothing is invented.
TUNED_FILES = [
    ROOT / "data" / "tune_desk_a.json",
    ROOT / "data" / "tune_desk_b.json",
    ROOT / "data" / "tune_desk_cd.json",
]
DESK_STATE = Path("/tmp/mega_desk_state.json")

METHOD = (
    "Fixed-parameter reruns of every card on the expanded /tmp/mega_cache universe "
    "(20 futures + 10 FX + 10 crypto, 5m/15m/1h/4h/1d; crypto 5m/15m/1h resampled from "
    "Binance 1m 180d, FX ~84d, futures ~70d). Costs included, next-bar/tick-trigger fills, "
    "same-bar stop-outs are full losses. Trades sorted chronologically and capped to the "
    "most recent 1,000 per strategy; 70/30 chronological train/test. Modes with fewer than "
    "1,000 available trades report their true count and target_met=false."
)

SCRIPTS = [
    ("mega_backtest_desk.py", DESK_OUT, [DESK_STATE, DESK_OUT]),
    ("mega_backtest_trader.py", TRADER_OUT, [TRADER_OUT]),
    ("mega_backtest_special.py", SPECIAL_OUT, [SPECIAL_OUT]),
]


def expected_modes() -> list[str]:
    sys.path.insert(0, str(ROOT))
    from bot.desk_strategies import STRATEGIES  # noqa: PLC0415

    return list(STRATEGIES)


def merge_results() -> tuple[dict[str, Any], list[str]]:
    expected = expected_modes()
    modes: dict[str, Any] = {}
    for _script, path, _checkpoints in SCRIPTS:
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            print(f"merge: skip unreadable {path.name}: {exc}", flush=True)
            continue
        for mode, result in (data.get("modes") or {}).items():
            if mode in expected and isinstance(result, dict) and int(result.get("trades") or 0) > 0:
                modes[mode] = result
    tuned: list[str] = []
    for path in TUNED_FILES:
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            print(f"merge: skip unreadable tuned file {path.name}: {exc}", flush=True)
            continue
        for mode, result in (data.get("modes") or {}).items():
            if mode in expected and isinstance(result, dict) and int(result.get("trades") or 0) > 0:
                tuned_result = dict(result)
                tuned_result["tuned"] = True
                tuned_result["tuned_group"] = data.get("group") or path.stem
                tuned_result["tuned_generated_at"] = data.get("generated_at") or ""
                tuned_result["note"] = (
                    (tuned_result.get("note") or "")
                    + " 2026-12-21 tuned search result (net of fees, 70/30 train/test)."
                ).strip()
                modes[mode] = tuned_result
                tuned.append(mode)
    out = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime()),
        "target_trades": 1000,
        "method": METHOD,
        "tuned_modes": sorted(set(tuned)),
        "modes": {m: modes[m] for m in expected if m in modes},
    }
    tmp = MERGED_OUT.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(out, indent=1), encoding="utf-8")
    tmp.replace(MERGED_OUT)
    missing = [m for m in expected if m not in out["modes"]]
    return out, missing


def _valid_json(path: Path) -> bool:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return isinstance(data, dict)
    except Exception:  # noqa: BLE001
        return False


def rewind_corrupt_checkpoints(checkpoints: list[Path]) -> None:
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    for path in checkpoints:
        if path.exists() and not _valid_json(path):
            bad = path.with_name(f"{path.name}.corrupt-{stamp}")
            try:
                shutil.move(str(path), str(bad))
                print(f"rewind: moved corrupt {path.name} -> {bad.name}", flush=True)
            except Exception as exc:  # noqa: BLE001
                print(f"rewind: could not move {path.name}: {exc}", flush=True)


def run_once(script: str) -> int:
    print(f"\n=== run {script} ===", flush=True)
    started = time.time()
    proc = subprocess.run([sys.executable, str(ROOT / script)], cwd=str(ROOT))
    print(f"=== {script} exit={proc.returncode} in {time.time() - started:.1f}s ===", flush=True)
    return proc.returncode


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--retries", type=int, default=0,
                    help="max failed full passes before giving up (0 = retry forever)")
    ap.add_argument("--merge-only", action="store_true", help="merge existing results and validate")
    ap.add_argument("--sleep", type=float, default=5.0, help="base retry backoff seconds")
    args = ap.parse_args()

    if args.merge_only:
        out, missing = merge_results()
        print(f"merged {len(out['modes'])}/{len(expected_modes())} cards -> {MERGED_OUT}", flush=True)
        if missing:
            print("missing: " + ", ".join(missing), flush=True)
            return 1
        return 0

    failures = 0
    pass_no = 0
    while True:
        pass_no += 1
        for script, _out, checkpoints in SCRIPTS:
            rewind_corrupt_checkpoints(checkpoints)
            code = run_once(script)
            if code != 0:
                print(f"pass {pass_no}: {script} exited {code}; checkpoints kept", flush=True)
        out, missing = merge_results()
        print(f"\npass {pass_no}: {len(out['modes'])}/{len(expected_modes())} cards complete", flush=True)
        if not missing:
            print("ALL 49 CARDS COMPLETE", flush=True)
            return 0
        print("missing: " + ", ".join(missing), flush=True)
        failures += 1
        if args.retries and failures >= args.retries:
            print(f"giving up after {failures} incomplete pass(es)", flush=True)
            return 1
        wait = min(60.0, args.sleep * (2 ** min(failures - 1, 4)))
        print(f"retrying all incomplete work in {wait:.0f}s (checkpoints resume finished modes)...", flush=True)
        time.sleep(wait)


if __name__ == "__main__":
    raise SystemExit(main())
