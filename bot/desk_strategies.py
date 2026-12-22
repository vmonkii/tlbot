"""Public strategies added to the tlbot Quant Desk (2026-12-17).

Each entry records the public source, the exact rules that were tested, the
tuned parameters chosen by the desk research sweeps, and the honest result on
tlbot's cached 5m/15m/1h/1d data (net of fees, 70/30 chronological train/test).

Sweeps:
  research_desk_a.py  -> data/desk_research_a.json (8 families, 296,960 backtests)
  research_desk_b.py  -> data/desk_research_b.json (7 families, 222,208 backtests)
  research_desk_c.py  -> data/desk_research_c.json (5 families, reel + time-of-day)
  merged              -> data/desk_research_results.json
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parent.parent
_RESULTS_PATH = _ROOT / "data" / "desk_research_results.json"
_MEGA_PATH = _ROOT / "data" / "mega_backtest_results.json"


def _load_results() -> dict[str, Any]:
    try:
        data = json.loads(_RESULTS_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _load_mega() -> dict[str, Any]:
    try:
        data = json.loads(_MEGA_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


_RESULTS = _load_results()
_FAMILIES: dict[str, Any] = _RESULTS.get("families") or {}
_MEGA = _load_mega()
_MEGA_MODES: dict[str, Any] = _MEGA.get("modes") or {}


def _s(mode: str, title: str, family: str, timeframe: str, source: str, rules: list[str],
       why: list[str], warnings: list[str], *, status: str = "library",
       default_params: dict[str, Any] | None = None,
       metrics: dict[str, Any] | None = None, train: dict[str, Any] | None = None,
       test: dict[str, Any] | None = None,
       positive_datasets_pct: float | None = None) -> dict[str, Any]:
    return {
        "mode": mode,
        "title": title,
        "family": family,
        "timeframe": timeframe,
        "source": source,
        "source_type": "public strategy + tlbot backtest",
        "rules": rules,
        "why": why,
        "warnings": warnings,
        "status": status,
        "default_params": default_params or {},
        "default_metrics": metrics or {},
        "default_train": train or {},
        "default_test": test or {},
        "default_positive_datasets_pct": positive_datasets_pct,
    }


STRATEGIES: dict[str, dict[str, Any]] = {}


def _add(entry: dict[str, Any]) -> None:
    STRATEGIES[entry["mode"]] = entry


# --------------------------------------------------------------------- library
_add(_s(
    "orb15_breakout", "Opening Range Breakout 15m (NY Open)", "opening range breakout", "15m",
    "https://www.northtape.com/learn/orb-15-vs-30-minute-opening-range-breakout ; "
    "https://cemarketsolutions.com/research/strategies/opening-range-breakout-15-minutes",
    [
        "Opening range: high/low of the first 10 minutes of the NY regular session (09:30-09:40 ET).",
        "Entry: first close outside the range after it forms, before 15:00 ET. One trade per day. Skip Mondays.",
        "Trend filter: long only above EMA200, short only below EMA200. Stop: opposite side of the range. Target: 3R.",
        "Trailing: none (3R fixed won the sweep; trailing variants were worse).",
    ],
    [
        "Who is on the other side: stop runners and late breakout traders on the opening imbalance.",
        "Why it should persist: the first hour often prices the overnight imbalance and keeps moving.",
        "What would kill it: chop days that pierce both sides, wide spreads, and news gaps.",
    ],
    ["Sweep: 1,462 trades, train +0.116R, test +0.058R. Monte Carlo, walk-forward and deflated Sharpe were not run."],
    default_params={"range_min": 10, "stop_mode": "range", "rr": 3.0, "cutoff": 900,
                    "trend": "ema200", "day": "skip_mon"},
))
_add(_s(
    "orb5_first_candle", "First 5-Minute Candle Breakout", "opening range breakout", "5m",
    "https://papers.ssrn.com/abstract=4416622 ; "
    "https://concretumgroup.com/wp-content/uploads/2026/02/A-Profitable-Day-Trading-Strategy-For-The-U.S.-Equity-Market.pdf",
    [
        "Opening candle: first 5 minutes of the NY regular session (09:30-09:35 ET).",
        "Entry: only if the candle closes up (long) or down (short); buy/sell stop at that candle's high/low.",
        "Stop: 1.0 ATR(14) from entry. Target: 10R or the session close. One trade per day. Skip Mondays.",
        "Filters: EMA200 trend filter; no entries after 11:00 ET.",
    ],
    [
        "Who is on the other side: traders fading the opening drive and stop orders above/below the first candle.",
        "Why it should persist: the first candle carries overnight order flow and institutional open interest.",
        "What would kill it: quiet open with no follow-through, and slippage on the stop entry.",
    ],
    ["Sweep: 814 trades, win rate 18.9%, expectancy +0.318R, PF 1.31, train +0.378R, test +0.210R. "
     "Low win rate needs strict 10R targets; size small."],
    default_params={"first_min": 5, "entry_mode": "stop_break", "stop_mode": "atr1.0", "rr": 10.0,
                    "trend": "ema200", "day": "skip_mon", "cutoff": 660},
))
_add(_s(
    "ema_stack_atr_trail", "EMA Stack Pullback + ATR Stop", "trend pullback", "15m",
    "https://www.tradingview.com/script/q5fdznIi-Trend-Pullback-ATR-Strategy",
    [
        "Trend stack: close > EMA200, EMA100 > EMA200, EMA200 rising; mirror for shorts.",
        "Entry: price touches EMA10 within the last 5 bars, then a candle closes back above EMA10 and the prior high.",
        "Stop: 1.5 ATR(14). Exit: opposite signal or max hold 96 bars. Session: 13:00-16:00 UTC.",
        "Trailing: ATR-trailing variants were tested and scored worse than the fixed stop in the sweep.",
    ],
    [
        "Who is on the other side: trend traders shaken out by the pullback to the fast EMA.",
        "Why it should persist: pullbacks in a stacked EMA trend often resume in the trend direction.",
        "What would kill it: range markets where EMA200 keeps flattening and stops get clipped.",
    ],
    ["Sweep: 3,294 trades, expectancy +0.076R, PF 1.09, train +0.021R, test +0.200R. Thin overall edge."],
    default_params={"ema_fast": 10, "ema_mid": 100, "stop_atr": 1.5, "trail_atr": 0.0,
                    "target": "none", "session": "ny_am", "max_hold": 96},
))
_add(_s(
    "bollinger_5m_reversion", "Bollinger Lower-Band Reversion 5m", "mean reversion (high win rate)", "5m",
    "https://www.coinquant.ai/blog/crypto-scalping-with-bollinger-bands-3-months-of-5-minute-backtests-on-eth",
    [
        "Bands: Bollinger 50-period, 2.5 standard deviations on 5m closes.",
        "Entry: long when price closes below the lower band, only above EMA200; 13:00-16:00 UTC; skip Mondays.",
        "Stop: none in the tested rule (live uses a 1.5 ATR safety stop). Target: 2R or max hold 48 bars.",
    ],
    [
        "Who is on the other side: late sellers chasing a stretched move below the band.",
        "Why it should persist: short-term overreaction reverts toward the mean in liquid markets.",
        "What would kill it: a strong downtrend where price rides the lower band, and fee drag on small moves.",
    ],
    ["Near-pass: 76 trades, win rate 71.1%, expectancy +0.583R, PF 2.08, train +0.529R, test +0.694R, "
     "but only 33.3% of datasets positive (small sample). Watch closely."],
    status="near_pass",
    default_params={"bb_p": 50, "bb_std": 2.5, "confirm": "close", "stop_atr": 0.0,
                    "exit": "rr2", "trend": "ema200", "session": "ny_am", "max_hold": 48, "day": "skip_mon"},
))
_add(_s(
    "asia_range_sweep", "Asian Range Sweep + CHoCH (London KZ)", "liquidity sweep", "5m",
    "https://s4u.pro/en/kill-zones-strategy ; https://crtlab.pro/tools/asian-range-statistics",
    [
        "Asian range: high/low of 20:00-00:00 ET. London killzone: 02:00-05:00 ET.",
        "Entry: London sweeps one side of the range, then a close breaks the last 8-bar swing high/low against the sweep.",
        "Stop: beyond the sweep extreme + 0.25 ATR. Target: 4R. Max hold 60 bars. One trade per day. Skip Mondays.",
        "Filter: long only above EMA200, short only below EMA200.",
    ],
    [
        "Who is on the other side: breakout traders and stops sitting just outside the Asian range.",
        "Why it should persist: London often runs the Asian liquidity then reverses toward the opposite side.",
        "What would kill it: trend days that break out of the range and keep going.",
    ],
    ["Sweep: 81 trades, win rate 40.7%, expectancy +0.213R, PF 1.32, train +0.177R, test +0.282R. Small sample."],
    default_params={"asia_start": 20, "asia_end": 0, "kz_start": 2, "kz_end": 5, "choch_n": 8,
                    "sweep_n": 20, "buffer": 0.25, "rr": 4.0, "trend": "ema200", "day": "skip_mon",
                    "entry_mode": "close", "max_hold": 60},
))
_add(_s(
    "silver_bullet_fvg", "NY Open FVG Retest (10:00-11:00 ET)", "liquidity sweep", "5m",
    "tlbot 5m sweep + FVG research (public concepts re-tested); 78-trade sweep, 2026-12-17",
    [
        "Window: 10:00-11:00 ET. Sweep a prior 20-bar swing high/low, then a 3-bar fair value gap forms against the sweep.",
        "Entry: on the retrace into the FVG edge. Stop: beyond the sweep extreme. Target: 1.5R. Max hold 48 bars. One trade per day.",
        "Filters: EMA200 trend direction; skip Mondays.",
    ],
    [
        "Who is on the other side: traders entering late after the sweep and the FVG gap fill.",
        "Why it should persist: the 10-11 ET window often shows a liquidity grab then a displacement move.",
        "What would kill it: choppy sessions with no displacement and repeated sweeps of both sides.",
    ],
    ["Sweep: 78 trades, win rate 47.4%, expectancy +0.074R, PF 1.25, train +0.076R, test +0.068R. Small sample; "
     "public tests of the same setup also lost money after costs."],
    default_params={"win_start": "10:00", "win_end": "11:00", "sweep_n": 20, "fvg_mode": "retrace",
                    "fvg_life": 20, "buffer": 0.0, "rr": 1.5, "trend": "ema200", "day": "skip_mon",
                    "stop_mode": "sweep", "max_hold": 48},
))
_add(_s(
    "turtle_soup_15m", "Failed Breakout Reclaim 15m", "failed breakout / liquidity sweep", "15m",
    "tlbot public-concept review: failed-breakout / liquidity-sweep research",
    [
        "Breakout: price makes a new 20-bar low/high, then closes back inside the old range (failed break).",
        "Entry: long on the close back above the prior low (short mirror). Stop: false-break extreme + 0.25 ATR. Target: 3R.",
        "Session: 13:00-16:00 UTC. Trend filter: EMA200. Skip Mondays. Max hold 64 bars.",
    ],
    [
        "Who is on the other side: breakout sellers/buyers trapped by the failed break.",
        "Why it should persist: stop hunts beyond obvious 20-bar extremes often reverse quickly.",
        "What would kill it: real breakouts that keep running, and thin liquidity around the extreme.",
    ],
    ["Sweep: 174 trades, win rate 35.6%, expectancy +0.161R, PF 1.22, train +0.148R, test +0.197R."],
    default_params={"n": 20, "age": 4, "buffer": 0.25, "rr": 3.0, "trend": "ema200",
                    "kz": "ny_am", "day": "skip_mon", "side": "both", "max_hold": 64},
))
_add(_s(
    "volume_breakout_15m", "Price + Volume Breakout 15m", "momentum breakout", "15m",
    "https://moonthetrain.com/lab/tradingview-price-volume-breakout-strategy-backtest",
    [
        "Entry: close above the prior 60-bar high or below the prior 60-bar low, with volume above the prior 60-bar maximum.",
        "Trend filter: close above SMA200 for longs, below for shorts. Stop: 1.5 ATR(14).",
        "Exit: close back through SMA200 for 10 bars, or max hold 200 bars. No fixed target; fat-tail winners pay for many small losses.",
    ],
    [
        "Who is on the other side: range traders fading a breakout that comes with record volume.",
        "Why it should persist: volume expansion marks new information entering the market.",
        "What would kill it: false breakouts on volume spikes and bar-boundary sensitivity.",
    ],
    ["Sweep: 850 trades, win rate 14.9%, expectancy +0.440R, PF 1.45, train +0.437R, test +0.449R, "
     "78.6% of datasets positive. Low win rate; live mode uses price + SMA200 only (no volume feed)."],
    default_params={"n": 60, "vol_mode": "max", "sma": 200, "exit_k": 10,
                    "stop_mode": "atr1.5", "trail": "off", "side": "both", "max_hold": 200},
))
_add(_s(
    "macd_ema200", "MACD Pullback + EMA Trend (1h)", "trend momentum", "1h",
    "https://fxabsolute.com/research/strategy-ranking ; https://fxabsolute.com/lessons",
    [
        "Indicator: MACD (8, 34, 9). Entry: MACD line crosses above its signal while below zero, and close > EMA100 (short mirror).",
        "Stop: 2.0 ATR(14). Target: 3R. Max hold 96 bars. Session: any.",
        "Trailing: tested and off (fixed 3R won).",
    ],
    [
        "Who is on the other side: trend traders waiting for a confirmed momentum turn.",
        "Why it should persist: momentum shifts in the direction of the larger EMA trend tend to continue.",
        "What would kill it: whipsaw crosses in sideways markets.",
    ],
    ["Sweep: 1,028 trades, win rate 30.0%, expectancy +0.098R, PF 1.14, train +0.083R, test +0.131R, "
     "68.8% of datasets positive."],
    default_params={"fast": 8, "slow": 34, "sig": 9, "trend": "ema100", "stop_mode": "atr2.0",
                    "rr": 3.0, "trail": "off", "kz": "any", "max_hold": 96},
))
_add(_s(
    "turn_of_month", "Turn-of-the-Month (Daily)", "calendar seasonality", "1d",
    "https://ripbacktest.com/posts/turn-of-the-month-effect-spy ; "
    "https://quantpedia.com/strategies/turn-of-the-month-in-equity-indexes/",
    [
        "Entry: buy at the close of the last trading day of the month when close > SMA50.",
        "Season: only November through April. Exit: close of the 2nd trading day of the next month.",
        "Stop: 2.0 ATR(14). Max hold 80 bars.",
    ],
    [
        "Who is on the other side: month-end rebalancing and dividend/401k flows into equities.",
        "Why it should persist: systematic month-end buying pressure around the turn of the month.",
        "What would kill it: the effect has weakened since 2005 and costs eat much of the edge.",
    ],
    ["Sweep: 302 trades, win rate 59.9%, expectancy +0.115R, PF 1.62, train +0.119R, test +0.103R, "
     "81.2% of datasets positive. Daily data, not intraday."],
    default_params={"entry_day": -1, "exit_day": 2, "trend": "sma50", "stop": "atr2.0",
                    "season": "nov_apr", "max_hold": 80},
))
# ------------------------------------------- promoted research-only setups
# These cards were originally research leads. They are now live library
# strategies (experimental) so every researched setup is selectable; the
# honest weak/failed backtest numbers stay on each card.
_add(_s(
    "pre_ny_range_fade", "Pre-NY Range Fade (US100 5m)", "session range fade", "5m",
    "https://anas1412.github.io/orb-mt5/nqfade.html",
    [
        "Range: high/low of 00:00-13:00 UTC. Entry: after 13:30 UTC, sweep of the range then close back inside.",
        "Stop: 0.25 range beyond the level. Target: 0.5 range. Exit by 20:00 UTC. Skip Wednesdays.",
    ],
    [
        "Who is on the other side: breakout traders buying/selling the pre-NY range edge.",
        "Why it should persist: pre-NY liquidity sweeps often reverse when NY opens.",
        "What would kill it: trend days that break the range and keep going.",
    ],
    ["FAILED tlbot 2026 test: 1,327 trades, expectancy -0.055R, PF 0.80, train -0.061R, test -0.039R. "
     "Now a live library strategy (experimental; weak or failed backtest - use small size)."],
    status="library",
    default_params={"range_end": 780, "win_end": 1080, "stop_fib": 0.25, "target_fib": 0.5,
                    "day": "skip_wed", "trend": "ema200", "entry_start": 870},
))
_add(_s(
    "rsi2_15m_pullback", "RSI(2) 15m Pullback", "mean reversion (high win rate)", "15m",
    "https://www.loomiai.io/learn/best-rsi-settings-for-day-trading",
    [
        "Long only when RSI(4) < 10 and close > EMA100; exit when RSI > 70 or at the session close.",
        "No stop in the published test; max hold 32 bars. One position at a time.",
    ],
    [
        "Who is on the other side: short-term sellers exhausting into a longer uptrend.",
        "Why it should persist: RSI(2) oversold dips in an uptrend often bounce.",
        "What would kill it: trending down days where oversold stays oversold.",
    ],
    ["FAILED tlbot 2026 test: 133 trades, expectancy -0.036R, PF 0.91, train +0.053R, test -0.249R. "
     "Now a live library strategy (experimental; weak or failed backtest - use small size)."],
    status="library",
    default_params={"rsi_p": 4, "entry_th": 10, "exit_th": 70, "trend": "ema100",
                    "stop_atr": 0.0, "max_hold": 32, "day": "all"},
))
_add(_s(
    "vwap_sd2_reversion", "VWAP SD2 Reversion (Long)", "mean reversion", "5m",
    "https://www.tradingview.com/script/oSV81CXs-VWAP-SD2-Reversion-Long",
    [
        "Bands: rolling typical-price mean and standard deviation (100 bars, 2.5 sigma).",
        "Entry: close below the lower band, then a close back up; long only. Stop 1.5 ATR; target 2R; max hold 24 bars.",
    ],
    [
        "Who is on the other side: sellers pushing price far from fair value.",
        "Why it should persist: price stretched far from VWAP tends to revert.",
        "What would kill it: trend days that stay below the lower band.",
    ],
    ["FAILED tlbot 2026 test: 300 trades, expectancy -0.061R, PF 0.91, train -0.078R, test -0.029R. "
     "Now a live library strategy (experimental; weak or failed backtest - use small size)."],
    status="library",
    default_params={"vp": 100, "dev": 2.5, "confirm": "close_up", "stop_atr": 1.5,
                    "target": "rr2.0", "session": "london", "max_hold": 24, "side": "long"},
))
_add(_s(
    "donchian20_trail", "Donchian 55 Breakout + 20-Bar Channel Exit", "breakout / trailing channel", "15m",
    "https://cemarketsolutions.com/research/strategies/donchian-20-breakout-turtle-system-1",
    [
        "Entry: close above the prior 55-bar high or below the prior 55-bar low, with a 0.25 ATR buffer.",
        "Stop: 1.0 ATR. Exit: opposite 20-bar channel or max hold 96 bars. Session: 13:00-16:00 UTC.",
    ],
    [
        "Who is on the other side: range traders fading new highs/lows.",
        "Why it should persist: channel breakouts can start sustained trends.",
        "What would kill it: range-bound markets and whipsaw breakouts.",
    ],
    ["FAILED out-of-sample: 2,100 trades, expectancy +0.233R overall, PF 1.26, positive datasets 57.4%, "
     "but train +0.372R vs test -0.126R. Now a live library strategy (experimental; weak or failed backtest - use small size)."],
    status="library",
    default_params={"n": 55, "exit_n": 20, "stop_mode": "atr1.0", "trend": "off",
                    "session": "ny_am", "eod": False, "buffer": 0.25, "max_hold": 96},
))
_add(_s(
    "supertrend_ema200", "Supertrend + EMA200 (1h)", "trend following + trail", "1h",
    "https://fxabsolute.com/research/strategy-ranking ; https://fxabsolute.com/lessons",
    [
        "Supertrend (ATR 21, multiplier 3.5) flip with close above EMA200 for longs (mirror for shorts).",
        "Stop/trail: Supertrend line or 2.0 ATR trail. Target: none. Max hold 96 bars.",
    ],
    [
        "Who is on the other side: counter-trend traders fading a confirmed Supertrend flip.",
        "Why it should persist: trend filters keep trades aligned with the dominant move.",
        "What would kill it: choppy markets that flip Supertrend repeatedly.",
    ],
    ["FAILED tlbot 2026 sweep: 6,249 trades, win rate 50.9%, expectancy -0.017R, PF 0.95, pos 31.2%. "
     "Now a live library strategy (experimental; weak or failed backtest - use small size)."],
    status="library",
    default_params={"atr_p": 21, "mult": 3.5, "trend": "ema200", "target": "none", "trail": "atr2.0"},
))

# ------------------------------------------------- reel + extra (research_desk_c/d)
_add(_s(
    "ath_internal_bar_strength", "Internal Bar Strength: Buy the Weak Close", "weak close / mean reversion", "5m",
    "https://www.instagram.com/reel/DhDSD6URMuc/ ; https://algotradinghub.io/docs/templates",
    [
        "At 15:55 ET, measure where the last 5m close sits in the session range: IBS = (close - low) / (high - low).",
        "Entry: buy at the close when IBS < 0.10 (US100) / 0.20 (US30, US500). No stop, no target.",
        "Exit: at a later session's 15:55 ET check when IBS > 0.50. One position per index.",
    ],
    [
        "Who is on the other side: sellers dumping into the close at the low of the day.",
        "Why it should persist: weak closes often mean-revert over the next sessions.",
        "What would kill it: strong downtrends where weak closes keep getting weaker.",
    ],
    ["Near-pass: only 8 trades on NQ/ES 5m (Oct-Dec 2026), win rate 75%, expectancy +4.65R, PF 10.8, "
     "100% of datasets positive. Tiny sample; treat as a watchlist card, not proven."],
    status="near_pass",
    default_params={"threshold": 0.05, "exit_threshold": 0.5, "max_sessions": 5},
))
_add(_s(
    "ath_turnaround_tuesday", "Turnaround Tuesday (Day-of-Week)", "day of the week", "1h",
    "https://www.instagram.com/reel/DhDSD6URMuc/ ; https://algotradinghub.io/docs/templates",
    [
        "Day filter: Monday only. From 09:05 ET, buy the first time price is below the 40-day SMA.",
        "Exit: Tuesday 23:00 ET. No stop in the published template (sweep tested 0 and 2 ATR; 0 won).",
        "One trade per week.",
    ],
    [
        "Who is on the other side: Monday sellers pushing price below a medium-term average.",
        "Why it should persist: the Monday sell-off often reverses by Tuesday (day-of-week effect).",
        "What would kill it: a real bear trend where Monday weakness continues all week.",
    ],
    ["Sweep: 135 trades, win rate 57.8%, expectancy +0.823R, PF 1.78, train/test both positive, "
     "100% of datasets positive. R is normalised by ATR(14) because the rule has no stop."],
    default_params={"sma_n": 40, "entry_min": 545, "exit_min": 1380, "stop_atr": 0.0},
))
_add(_s(
    "ath_morning_range_breakout", "Morning Range Breakout (Short Bias)", "morning range", "1h",
    "https://www.instagram.com/reel/DhDSD6URMuc/ ; https://algotradinghub.io/docs/templates",
    [
        "Range: high/low of the 6 hourly bars from 00:00 to 06:00 Bucharest time.",
        "Entry: sell stop at the range low (short only in the winning variant), only below EMA200.",
        "Stop: opposite side of the range. Exit: 21:00 Bucharest. No fixed target. One trade per day.",
    ],
    [
        "Who is on the other side: traders buying the morning range low in a downtrend.",
        "Why it should persist: a clean break of the pre-London range can start the day's trend.",
        "What would kill it: range days that sweep both sides of the morning range.",
    ],
    ["Sweep: 555 trades, win rate 43.2%, expectancy +0.151R, PF 1.31, train/test both positive, "
     "100% of datasets positive. Short-only variant; long side failed in the sweep."],
    default_params={"range_hours": 6, "exit_hour": 21, "buffer_atr": 0.0, "side": "short", "trend": "ema200"},
))
_add(_s(
    "ath_morning_range_both", "Morning Range Breakout (Both Sides)", "morning range", "1h",
    "https://www.instagram.com/reel/DhDSD6URMuc/ ; https://algotradinghub.io/docs/templates",
    [
        "Range: high/low of the 4 hourly bars from 00:00 to 04:00 Bucharest time.",
        "Entry: buy stop at range high or sell stop at range low, with a 0.1 ATR buffer; first fill cancels the other.",
        "Stop: opposite side of the range. Exit: 21:00 Bucharest. Trend filter: EMA200. One trade per day.",
    ],
    [
        "Who is on the other side: traders fading the first clean break of the morning range.",
        "Why it should persist: the morning range brackets early liquidity; a break can run.",
        "What would kill it: choppy mornings that break both sides and stop out both orders.",
    ],
    ["Sweep: 1,031 trades, win rate 40.6%, expectancy +0.145R, PF 1.26, train/test both positive, "
     "100% of datasets positive."],
    default_params={"range_hours": 4, "exit_hour": 21, "buffer_atr": 0.1, "side": "both", "trend": "ema200"},
))
_add(_s(
    "chandelier_trend", "EMA Cross + Chandelier ATR Trail", "trend following + trail", "1h/4h",
    "https://ideas.finetiqsystems.com/en/ideas/chandelier-exit ; https://quantarenas.com/strategy/trend-17-chandelier-exit",
    [
        "Entry: EMA20 crosses above EMA100 (long) or below (short), only with price above/below EMA200.",
        "Stop: 4.0 ATR(14) from entry. Trail: highest high since entry minus 4.0 ATR(14), ratcheting only in the trade's favour.",
        "Exit: trailing stop hit or max hold 200 bars. No fixed target.",
    ],
    [
        "Who is on the other side: counter-trend traders fading a fresh EMA cross.",
        "Why it should persist: trends run further than pullback traders expect; the ATR trail keeps winners open.",
        "What would kill it: choppy markets that whipsaw the EMA cross and hit the wide trail.",
    ],
    ["Sweep: 642 trades, win rate 39.3%, expectancy +0.065R, PF 1.21, 70% of datasets positive. "
     "Tested on 1h and 4h futures/crypto data."],
    default_params={"fast": 20, "slow": 100, "atr_p": 14, "mult": 4.0, "trend": "ema200"},
))
_add(_s(
    "ath_friday_range_monday_short", "Friday Range Monday Short", "day of the week", "5m",
    "https://www.instagram.com/reel/DhDSD6URMuc/ ; https://algotradinghub.io/docs/templates",
    [
        "Setup: Friday RTH high did not exceed Thursday RTH high, and Monday's first RTH bar opens inside Friday's range.",
        "Entry: short at the close of Monday's first RTH bar. Stop: 0.05 daily ATR above entry. Target: 0.75 daily ATR.",
        "Exit: 16:00 ET. One trade per week.",
    ],
    [
        "Who is on the other side: Monday buyers assuming the Friday range holds.",
        "Why it should persist: a lower Friday high plus a weak Monday open can start a down day.",
        "What would kill it: Monday strength that reclaims Friday's high.",
    ],
    ["FAILED tlbot test: only 10 trades on NQ/ES 5m, 0% win rate, expectancy -0.052R. "
     "Now a live library strategy (experimental; weak or failed backtest - use small size)."],
    status="library",
    default_params={"stop_atr": 0.05, "target_atr": 0.75},
))
_add(_s(
    "crypto_evening_drift", "Crypto Evening Drift (21:00-23:00 UTC)", "time of day", "1h",
    "https://quantpedia.com/are-there-seasonal-intraday-or-overnight-anomalies-in-bitcoin ; "
    "https://janorium.com/articles/bitcoin-weekend-time-of-day-returns",
    [
        "Entry: long BTC/ETH at 21:00 UTC (tested 20:00-22:00). Exit: 2 hours later (tested 1-3 hours).",
        "No stop, no target in the published study; sweep tested 0 and 2 ATR stops.",
    ],
    [
        "Who is on the other side: US afternoon sellers leaving the market before Asia opens.",
        "Why it should persist: a documented evening UTC drift in crypto prices.",
        "What would kill it: fees and slippage; the published edge was gross of costs.",
    ],
    ["FAILED tlbot test: 1,250 trades, win rate 47.1%, expectancy -0.058R, PF 0.81, 20% of datasets positive. "
     "Now a live library strategy (experimental; weak or failed backtest - use small size)."],
    status="library",
    default_params={"start_hour": 22, "hold_hours": 2, "stop_atr": 0.0, "trend": "off"},
))
_add(_s(
    "last_half_hour", "Last-Half-Hour Momentum", "intraday seasonality", "5m",
    "https://www.sciencedirect.com/science/article/pii/S0304405X18301351 ; "
    "https://firmtape.com/research/is-intraday-momentum-still-alive",
    [
        "Signal: direction of the first half-hour return (RTH open to 10:00 ET).",
        "Entry: at 15:30 ET in that direction. Exit: 16:00 ET. No stop in the base rule.",
    ],
    [
        "Who is on the other side: late-day traders fading the morning move.",
        "Why it should persist: intraday momentum can carry from the morning into the close.",
        "What would kill it: the effect has weakened in liquid index products since 2022.",
    ],
    ["FAILED tlbot test: 96 trades, win rate 47.9%, expectancy +0.010R, PF 1.01, 50% of datasets positive. "
     "Now a live library strategy (experimental; weak or failed backtest - use small size)."],
    status="library",
    default_params={"side": "both", "stop_atr": 0.0},
))
# ------------------------------------------- desk setup models (public-source sweeps)
_add(_s(
    "open_ten_sweep_reclaim", "10:00 ET Open Sweep & Reclaim (NY Open)", "10:00 open sweep reclaim", "5m",
    "tlbot public-source review + 5m bar-close sweep (2026-12-17); generic rules re-tested in tlbot",
    [
        "Instrument: NQ (ES for SMT check). Mark the 10:00 ET open (the 4H candle open).",
        "Setup: let the first move after 10:00 ET be the manipulation (Judas swing). It should sweep a nearby high/low or key level.",
        "Entry: wait for candle close(s) back through the 10:00 ET open on 1m/3m/5m. Enter at the 10:00 open retest or on the close back through it.",
        "Stop: just beyond the manipulation wick (the high/low of the sweep).",
        "Target: the draw on liquidity (nearest equal highs/lows, prior 4H high/low). Minimum target 1:5 R:R; exit by 15:55 ET.",
        "Filters: skip Mondays in the tested rule; skip before red-folder news and FOMC; two losses in a day ends trading.",
        "Risk amount is set in the bot; this card defines only setup, entry, stop and target.",
    ],
    [
        "Who is on the other side: breakout traders and stop runners caught by the 10:00 manipulation.",
        "Why it should persist: the 10:00 open is a 4H open; a failed sweep and close back through it often starts the NY distribution leg.",
        "What would kill it: choppy days that close back and forth through the open, wide spreads, and news spikes.",
    ],
    ["No exact public performance stats found; the numbers shown are tlbot's own sweep. "
     "Sweep: 78 trades, 34.6% win rate, +0.421R, PF 1.66, positive on 100% of datasets (train +0.463R, test +0.327R). "
     "5m cached data covers about 46 days. Bar-close approximation of the 10:00 open-sweep model; Monte Carlo, walk-forward and deflated Sharpe were not run."],
    default_params={"rr": 5.0, "skip_monday": True},
))
_add(_s(
    "ny_nr7_orb", "NY NR7 Opening Range Breakout (15m)", "opening range breakout", "5m/15m",
    "Toby Crabel (1990), Day Trading with Short Term Price Patterns and Opening Range Breakout (NR7 + ORB concept; not yet backtested in tlbot)",
    [
        "Instruments: NQ/MNQ, ES/MES (liquid equity index futures during NY regular trading hours).",
        "Contraction filter: trade only after an NR7 day (prior regular session range is narrower than each of the prior 6 sessions) or when the 15m opening range width is <= 0.35x 14-day daily ATR.",
        "Opening range: mark the high and low of the first 15 minutes of the NY cash session (09:30-09:45 ET).",
        "Entry: between 09:45 and 11:30 ET, enter on the first 5m close outside the opening range (0.05 ATR buffer) aligned with the 200 EMA trend filter. Max 1 trade per day.",
        "Stop: midpoint of the opening range (or opposite range extreme when risk <= 1.25x 15m ATR); skip the day if the 15m opening range exceeds 0.5x daily ATR.",
        "Target: 3R fixed, or exit flat by 15:55 ET (no overnight hold). Optional break-even move after +1.5R once verified in backtest.",
        "Filters: skip major red-folder news opens (CPI/NFP/FOMC) and avoid Mondays until verified separately. Risk amount is set in the bot.",
    ],
    [
        "Who is on the other side: mean-reversion traders fading the first break out of a coiled range and resting stops just outside the opening range.",
        "Why it should persist: volatility compression (NR7) clusters before expansion; restricting ORB entries to coiled days avoids already-exhausted, wide-range opens that erode plain ORB expectancy.",
        "What would kill it: fakeout breakouts that sweep both sides of the opening range, low-volume holiday sessions, news-gap opens, and slippage on stop entries.",
    ],
    ["Not yet backtested on tlbot cached data: no win rate, expectancy, PF, or train/test figures are claimed. "
     "NR7 filtering substantially lowers trade frequency; run a chronological train/test sweep net of costs before risking live capital."],
    default_params={"nr_lookback": 7, "range_min": 15, "max_or_daily_atr": 0.5, "buffer_atr": 0.05,
                    "entry_start_min": 585, "cutoff_min": 690, "exit_min": 955,
                    "stop_mode": "range_mid", "rr": 3.0, "trend": "ema200", "max_per_day": 1},
))
_add(_s(
    "ny_rejection_wick_block", "NY Morning Rejection Wick Block (5m)", "rejection block", "5m",
    "tlbot public-source review + 5m bar-close sweep (2026-12-17); generic rules re-tested in tlbot",
    [
        "Instrument: NQ/ES, NY AM session. Key opens: midnight, 9:30, 10:00 ET.",
        "Setup: a wick sweeps a prior swing high/low or key open, then the candle closes back in the opposite direction (rejection block).",
        "Entry: enter on the close back inside, or on the retest of the wick's consequent encroachment (50% of the wick).",
        "Stop: just beyond the wick that swept the level.",
        "Target: the next draw on liquidity; tested 5R target. Exit by 12:00 ET in the tested rule.",
        "Tested live proxy (bar close): sweep of the 10-bar swing high/low, rejection close, 5R target; NY AM 9:30-12:00 ET.",
        "Risk amount is set in the bot; this card defines only setup, entry, stop and target.",
    ],
    [
        "Who is on the other side: stop runners and late breakout traders at the swept swing.",
        "Why it should persist: a failed sweep that closes back inside traps breakout orders and can fuel a reversal.",
        "What would kill it: strong trend days where every wick gets extended, and choppy ranges with no clean sweep.",
    ],
    ["No exact public performance stats found; the numbers shown are tlbot's own sweep. "
     "FAILED tlbot test: 98 trades, 23.5% win rate, +0.080R, PF 1.10, train -0.033R, test +0.336R. "
     "Now a live library strategy (experimental; weak or failed backtest - use small size). Bar-close approximation; 5m data covers about 46 days."],
    status="library",
    default_params={"lookback": 10, "rr": 5.0, "level_mode": "swing", "end_min": 720},
))
_add(_s(
    "zone_supply_demand_tap", "Supply & Demand Zone Tap (5m)", "supply and demand zone", "5m",
    "tlbot public-source review + 5m bar-close sweep (2026-12-17); generic rules re-tested in tlbot",
    [
        "Instrument: GBPJPY on 5m in London; public notes also test NAS100, XAUUSD, ETHUSD, EURUSD in London/NY.",
        "Bias: long only above the 200 EMA, short only below the 200 EMA.",
        "Zone: demand = last red candle before an impulsive move up; supply = last green candle before an impulsive move down (single candle including wicks).",
        "Setup: price wicks into the zone in line with the trend, and no candle closes inside the zone.",
        "Entry: buy stop above the wick high of the candle that tapped demand; sell stop below the wick low of the candle that tapped supply.",
        "Stop: local low for longs, local high for shorts.",
        "Target: 3R or more (FVG fill or local high/low). Move stop to break-even at +1R.",
        "Tested live proxy (bar close): sweep of the 20-bar low/high in the EMA200 trend, close back inside, 3R target.",
        "Risk amount is set in the bot; this card defines only setup, entry, stop and target.",
    ],
    [
        "Who is on the other side: late traders chasing the impulse after the zone is tapped.",
        "Why it should persist: unfilled institutional orders at the last opposing candle can defend the zone.",
        "What would kill it: zones that are already tapped, strong momentum through the zone, and chop around the 200 EMA.",
    ],
    ["No exact public performance stats found; the numbers shown are tlbot's own sweep. "
     "FAILED tlbot test: 319 trades, 21.0% win rate, -0.159R, PF 0.77, train -0.166R, test -0.144R. "
     "Now a live library strategy (experimental; weak or failed backtest - use small size). Bar-close approximation; 5m data covers about 46 days. "
     "Public sources disagree (1R vs 3R+ target); the 3R+ rule was tested."],
    status="library",
    default_params={"impulse_atr": 2.0, "rr": 3.0, "be_at_r": 1.0},
))
_add(_s(
    "trend_ema_retest_2r", "Trend EMA Retest Continuation (5m)", "trend pullback continuation", "5m",
    "tlbot public-source review + 5m bar-close sweep (2026-12-17); generic rules re-tested in tlbot",
    [
        "Instrument: MES/MNQ. 1H for bias and points of interest, 5m for entries. Entries 9:30-15:00 ET.",
        "Bias: 1H 200 EMA. HTF POI: 1H FVG, BPR, or order block.",
        "Setup: pullback continuation near the HTF zone; wait for a lower-timeframe sweep and structure shift with a breaker + FVG.",
        "Entry: retest of the breaker/FVG. Stop: local low/high.",
        "Target: first opposing liquidity level giving 2R+ (continuation stages use 3R+).",
        "Management: no breakeven stops in the source rules; no entry near major news.",
        "Tested live proxy (bar close): EMA200 trend + 20 EMA retest and close back, 2R target; 2 trades per day.",
        "Risk amount is set in the bot; this card defines only setup, entry, stop and target.",
    ],
    [
        "Who is on the other side: traders fading the manipulation leg before distribution.",
        "Why it should persist: liquidity sweeps at HTF POIs often precede the next expansion leg.",
        "What would kill it: news spikes, missing HTF POI confluence, and choppy structure with no clear shift.",
    ],
    ["No exact public performance stats found; the numbers shown are tlbot's own sweep. "
     "FAILED tlbot test: 196 trades, 42.9% win rate, +0.116R, PF 1.23, train +0.326R, test -0.362R. "
     "Now a live library strategy (experimental; weak or failed backtest - use small size). Bar-close approximation; 5m data covers about 46 days. "
     "Combines a trend pullback with a supply/demand continuation entry."],
    status="library",
    default_params={"lookback": 20, "rr": 2.0, "max_per_day": 2},
))
_add(_s(
    "premarket_sweep_reclaim", "Premarket Sweep & Reclaim (NQ)", "premarket sweep reclaim", "5m",
    "tlbot public-source review + 5m bar-close sweep (2026-12-17); generic rules re-tested in tlbot",
    [
        "Instrument: NQ, ES for confirmation. NY morning around the 9:30 ET open; one trade a day.",
        "Setup: pre-market accumulation in the 30 minutes before 9:30, then a 9:30 manipulation toward a key level (prior high/low, unfilled 5m/15m gap), then an inversion in the opposite direction.",
        "Entry: inversion (displacement/close through) of a 30s or 1m FVG inside the manipulation leg; ideal is one FVG in the leg.",
        "Stop: the full manipulation leg (beyond the manipulation extreme).",
        "Target: the draw on liquidity (unfilled 1H/4H gap, obvious high/low). Move stop to break-even at the nearest 5m/15m gap or intermediate level.",
        "Filter: clean manipulation leg with structure and displacement; no trade on chop days or days with many FVGs in the leg.",
        "Tested live proxy (bar close): sweep of the premarket high/low between 9:30-10:30 ET, close back inside, 1.5R target.",
        "Risk amount is set in the bot; this card defines only setup, entry, stop and target.",
    ],
    [
        "Who is on the other side: breakout traders at the 9:30 open and stop runners at the key level.",
        "Why it should persist: the open often sweeps pre-market liquidity before the real NY move.",
        "What would kill it: one-way trend days with no inversion, and choppy opens with many gaps.",
    ],
    ["No exact public performance stats found; the numbers shown are tlbot's own sweep. "
     "FAILED tlbot test: 82 trades, 37.8% win rate, -0.086R, PF 0.86, positive on 0% of datasets. "
     "Now a live library strategy (experimental; weak or failed backtest - use small size). Bar-close approximation; 5m data covers about 46 days."],
    status="library",
    default_params={"rr": 1.5, "target_mode": "rr", "end_min": 630},
))
_add(_s(
    "range40_sweep_reclaim", "40-Bar Range Sweep & Reclaim (NQ)", "range sweep reclaim", "5m",
    "tlbot public-source review + 5m bar-close sweep (2026-12-17); generic rules re-tested in tlbot",
    [
        "Instrument: NQ, ES for SMT. Session 9:30-11:00 ET; max 1-2 trades a day.",
        "Bias: daily/4H/1H FVG respect and the draw on liquidity; 1H 200 EMA as a simple trend filter.",
        "Key level: unmitigated 5m+ FVG, intermediate high/low inside a gap, change-in-state close, or rejection block.",
        "Entry: wait for the highest-timeframe inversion (IFVG) inside the manipulation leg; enter on the body close through the IFVG.",
        "Stop: swing low/high (or body/FVG/order block).",
        "Target: 1R to 1.5R at the nearest liquidity; break-even at filled gaps or once 1R is hit.",
        "Tested live proxy (bar close): sweep of the 40-bar high/low with the EMA200 trend, close back inside, 2R target.",
        "Risk amount is set in the bot; this card defines only setup, entry, stop and target.",
    ],
    [
        "Who is on the other side: traders entering on the first break of the key level.",
        "Why it should persist: inversion of a key level traps early breakout orders and can start distribution.",
        "What would kill it: slow grind days with no displacement, and entries after 11:00 ET.",
    ],
    ["No exact public performance stats found; the numbers shown are tlbot's own sweep. "
     "FAILED tlbot test: 162 trades, 34.0% win rate, -0.021R, PF 0.97, train -0.085R, test +0.117R. "
     "Now a live library strategy (experimental; weak or failed backtest - use small size). Bar-close approximation; 5m data covers about 46 days."],
    status="library",
    default_params={"lookback": 40, "rr": 2.0, "max_per_day": 2, "bias": "off"},
))
_add(_s(
    "ote_session_retrace", "Session OTE Retracement (NQ/ES)", "0.705-0.79 retracement", "15m",
    "tlbot public-source review + 15m bar-close sweep (2026-12-17); generic rules re-tested in tlbot",
    [
        "Instrument: NQ (ES substitute), 15m range and 5m/1m execution. Asia and NY sessions.",
        "Setup: mark the prior session/overnight range; wait for price to retrace into the 0.705-0.79 OTE zone.",
        "Entry: limit order at the 0.705 OTE line (or manual entry on an inversion FVG at equilibrium).",
        "Stop: just beyond the 0.79 OTE line, or beyond the 5m FVG/swing framing the entry.",
        "Target: unfilled higher-timeframe FVG, prior session liquidity, or candle bodies; tested 3R. Trail the stop and move to break-even once the 5m FVG inverts.",
        "Filter: trade with the draw on liquidity; skip if price lingers through 0.79; best when liquidity was already swept at the reversal.",
        "Risk amount is set in the bot; this card defines only setup, entry, stop and target.",
        "Tested live proxy: bar-close sweep PF 1.98 was optimistic; the honest intrabar retest with same-bar stop-outs failed at PF 0.63. Now a live library strategy (experimental; failed honest retest - use small size).",
    ],
    [
        "Who is on the other side: traders entering late at equilibrium or chasing the first break.",
        "Why it should persist: deep OTE entries give a tight invalidation and target the next liquidity pool.",
        "What would kill it: shallow pullbacks that never reach 0.705, and strong trends that run without retracing.",
    ],
    ["No exact public performance stats found; the numbers shown are tlbot's own sweep. "
     "Bar-close approximation: 1,109 trades, 48.2% win rate, +0.644R, PF 1.98, positive on 71.4% of datasets. "
     "Honest retest with intrabar H/L and same-bar stop-outs FAILED: PF 0.63. Now a live library strategy (experimental; failed honest retest - use small size)."],
    status="library",
    default_params={"lookback": 12, "entry_frac": 0.705, "stop_frac": 0.79, "rr": 3.0, "session": "any", "trend": "ema200"},
))
_add(_s(
    "high_pullback_continuation", "High Pullback Continuation (NQ/ES)", "high pullback continuation", "15m",
    "tlbot public-source review + 15m bar-close sweep (2026-12-17); generic rules re-tested in tlbot",
    [
        "Instrument: NQ and ES. Long only at all-time highs.",
        "Setup: price is near the rolling high (within 2% in the tested rule); wait for a pullback into a 1m FVG or the 20 EMA.",
        "Entry: long on the pullback into the FVG/EMA, with a confident draw above.",
        "Stop: the swing low below the pullback.",
        "Target: prior high / standard-deviation projection of the manipulation leg; tested 2R.",
        "Filter: do not fade longs at ATH; if a trade is taken in Asia, skip New York.",
        "Tested live proxy (bar close): within 2% of the 50-bar high, above EMA20, close up, 2R target.",
        "Risk amount is set in the bot; this card defines only setup, entry, stop and target.",
    ],
    [
        "Who is on the other side: short sellers fading the all-time-high breakout.",
        "Why it should persist: at all-time highs there is no overhead supply, and dips tend to get bought.",
        "What would kill it: failed breakouts that reverse below the prior high, and low-volume drift.",
    ],
    ["No exact public performance stats found; the numbers shown are tlbot's own sweep. "
     "FAILED tlbot test: 649 trades, 30.2% win rate, -0.159R, PF 0.78, positive on 0% of datasets. "
     "Now a live library strategy (experimental; weak or failed backtest - use small size). Bar-close approximation; 15m data covers about 46 days."],
    status="library",
    default_params={"lookback": 50, "ema_n": 20, "rr": 2.0, "near_pct": 0.02},
))
_add(_s(
    "impulse_correction_breakout", "Impulse-Correction-Impulse Continuation", "impulse-correction continuation", "15m",
    "tlbot public-source review + 15m bar-close sweep (2026-12-17); generic rules re-tested in tlbot",
    [
        "Instrument: any liquid market; tested on indices and FX. Timeframes: 15m/1H.",
        "Bias: structure/body-close trend and 200 EMA; trade with the higher-timeframe context.",
        "Setup: impulse leg, then a correction (30-60% retracement), then a second impulse in the trend direction.",
        "Entry: buy stop above the correction high (long) or sell stop below the correction low (short).",
        "Stop: below the correction low (long) or above the correction high (short).",
        "Target: 3R. Move stop to break-even at +1R.",
        "Tested live proxy (bar close): 10-bar high/low break after a 30-60% correction in the EMA200 trend, 3R target.",
        "Risk amount is set in the bot; this card defines only setup, entry, stop and target.",
    ],
    [
        "Who is on the other side: traders selling the first pullback in an uptrend (or buying the first bounce in a downtrend).",
        "Why it should persist: the correction resets the move and the second impulse continues the order flow.",
        "What would kill it: deep corrections that break the origin, and range-bound markets with no impulse.",
    ],
    ["No exact public performance stats found; the numbers shown are tlbot's own sweep. "
     "FAILED tlbot test: 636 trades, 18.1% win rate, -0.003R, PF 0.99, train +0.007R, test -0.028R. "
     "Now a live library strategy (experimental; weak or failed backtest - use small size). Bar-close approximation; 15m data covers about 46 days. "
     "Proprietary 50% and three-phase rules are not public and were not tested."],
    status="library",
    default_params={"imp_n": 10, "ret_min": 0.3, "ret_max": 0.6, "rr": 3.0, "be_at": 1.0, "trend": "ema200"},
))
_add(_s(
    "three_touch_trendline_break", "3-Touch Trendline Breakout", "trendline breakout", "15m",
    "tlbot public-source review + 15m bar-close sweep (2026-12-17); generic rules re-tested in tlbot",
    [
        "Instrument: XAUUSD (gold) and NAS100; 15m pattern with 1H trendline check.",
        "Setup: range/trendline with at least three touches; wait for a close and breakout beyond the level, clearing any fake-out zone.",
        "Entry: breakout close, or retest of the trendline/fake-out zone with a candlestick confirmation.",
        "Stop: recent swing or ATR stop; 50 EMA trend filter.",
        "Target: 2R (structure/next zone).",
        "Risk amount is set in the bot; this card defines only setup, entry, stop and target.",
    ],
    [
        "Who is on the other side: traders fading the third touch of the trendline.",
        "Why it should persist: a level tested three times and then broken often triggers stops behind the pattern.",
        "What would kill it: false breaks that close back inside the range, and low-volume chop.",
    ],
    ["No exact public performance stats found; the numbers shown are tlbot's own sweep. "
     "Sweep: 337 trades, 37.7% win rate, +0.114R, PF 1.18, positive on 50% of datasets (train +0.134R, test +0.073R). "
     "Bar-close approximation; 15m data covers about 46 days. Paid-only model variants are not public and were not tested."],
    default_params={"lookback": 20, "touches": 3, "buffer": 0.1, "trend": "ema50", "stop_mode": "atr", "rr": 2.0},
))
_add(_s(
    "ema50_cross_trend", "50 EMA Trend Scalp", "50 EMA trend", "5m",
    "tlbot public-source review + 5m bar-close sweep (2026-12-17); generic rules re-tested in tlbot",
    [
        "Instrument: XAUUSD (gold) on 5m/1m; NAS100 also used.",
        "Bias: trade with the higher-timeframe structure and the 50 EMA.",
        "Setup: price breaks the 50 EMA with a trendline/triangle break, or pulls back to the 50 EMA and holds.",
        "Entry: breakout close or pullback candle in the trend direction.",
        "Stop: ATR stop (tested 1.5 ATR) or recent swing.",
        "Target: 2R; optional exit on a close back through the 50 EMA.",
        "Tested live proxy (bar close): close crosses the 50 EMA, 1.5 ATR stop, 2R target.",
        "Risk amount is set in the bot; this card defines only setup, entry, stop and target.",
    ],
    [
        "Who is on the other side: counter-trend scalpers fading the first EMA break.",
        "Why it should persist: the 50 EMA is a common trend filter; pullbacks in a trend often resume.",
        "What would kill it: range-bound gold sessions and whipsaws around the EMA.",
    ],
    ["No exact public performance stats found; the numbers shown are tlbot's own sweep. "
     "FAILED tlbot test: 1,465 trades, 34.5% win rate, +0.010R, PF 1.015, train -0.021R, test +0.084R. "
     "Now a live library strategy (experimental; weak or failed backtest - use small size). Bar-close approximation; 5m data covers about 46 days."],
    status="library",
    default_params={"mode": "cross", "stop_atr": 1.5, "rr": 2.0, "exit_ema": False},
))
_add(_s(
    "ny_range_failed_break", "NY Range Reversion (Order-Flow Proxy)", "range reversion", "5m",
    "tlbot public-source review + 5m bar-close sweep (2026-12-17); generic rules re-tested in tlbot",
    [
        "Instrument: NQ (GC variant uses rejection/order blocks). NY AM session.",
        "Setup: mark the higher-timeframe range and its value-area high/low; wait for price to tap the range edge.",
        "Entry: at the range edge, wait for failed buying/selling or absorption on the footprint/DOM; enter the reversion back inside the range.",
        "Stop: ATR-based stop (tested 1.0 ATR) or fixed point stop beyond the edge.",
        "Target: range midpoint (POC proxy) or opposite range edge; tested 2R.",
        "Filter: only trade when the higher timeframe is ranging; skip Asia, focus on NY AM.",
        "Risk amount is set in the bot; this card defines only setup, entry, stop and target.",
    ],
    [
        "Who is on the other side: breakout traders buying the range high or selling the range low.",
        "Why it should persist: in a range, failed breaks at value-area edges often revert to the middle.",
        "What would kill it: strong trend days that break the range and keep going; footprint absorption is approximated by the bar close.",
    ],
    ["No exact public performance stats found; the numbers shown are tlbot's own sweep. "
     "Sweep: 351 trades, 36.5% win rate, +0.062R, PF 1.10, positive on 50% of datasets (train +0.074R, test +0.036R). "
     "Bar-close approximation of footprint absorption; 5m data covers about 46 days. Monte Carlo, walk-forward and deflated Sharpe were not run."],
    default_params={"lookback": 40, "stop_atr": 1.0, "target": "2r", "session": "ny_am"},
))
_add(_s(
    "imbalance_retracement", "1H/4H Imbalance Retracement", "imbalance retracement", "15m",
    "tlbot public-source review + 15m bar-close sweep (2026-12-17); generic rules re-tested in tlbot",
    [
        "Instrument: NAS100/NQ and US30; NY session only, entries 9:30-11:00 ET, one trade a day.",
        "Bias: trade with the prior day direction plus London session direction (short-term trend).",
        "Setup: mark 1H/4H imbalances/FVGs left by a volume/imbalance candle; wait for price to retrace into the gap.",
        "Entry: enter at the 1H/4H imbalance on the retracement, with the trend.",
        "Stop: beyond the local low/high; tested 1.5 ATR (public examples use 30-50 NQ points).",
        "Target: TP1 about 1R, TP2 about 2R (tested 3R); move stop to break-even at +1R. Flat by about 11:00 ET.",
        "Risk amount is set in the bot; this card defines only setup, entry, stop and target.",
    ],
    [
        "Who is on the other side: traders chasing the first move after the open before the gap is retested.",
        "Why it should persist: unfilled 1H/4H imbalances often get retested before the trend continues.",
        "What would kill it: trend days that never retrace, and news spikes through the gap.",
    ],
    ["No exact public performance stats found; the numbers shown are tlbot's own sweep. "
     "Sweep: 143 trades, 41.3% win rate, +0.402R, PF 1.95, positive on 87.5% of datasets (train +0.396R, test +0.419R). "
     "Bar-close approximation; 15m/5m data covers about 46 days. Monte Carlo, walk-forward and deflated Sharpe were not run. "
     "Exact order type at the gap is not public; the tested rule enters on the retracement close."],
    default_params={"bias": "prev", "stop_atr": 1.5, "rr": 3.0, "exit_min": 720, "entries_end": 660, "be_at": 1.0, "fvg_life_hours": 12},
))


# ------------------------------------------------------------- rapid setups
# research_rapid.py swept 11 families on real 1s, 1m, 3m, 5m and 15m bars
# (Binance crypto + Yahoo ES/NQ/GC/CL/FX), net of tlbot fees, 70/30
# chronological train/test. Result: 0 combos reached PF >= 2.5 over 500+
# trades with train AND test PF >= 2.0.
# Only setups with PF >= 1.0 on the bar size the live preset runs are kept:
# 5m for ES/NQ/GC/CL and EURUSD/GBPUSD, 15m for the NY Open ORB. Setups with
# PF < 1.0 were removed (sweep_reclaim 0.95, donchian_momo 0.91, macd_momo
# 0.86, rsi_trend 0.86, 5s/15s vwap_fade 0.19). Every card shows its real
# live-timeframe numbers (data/rapid_research_results.json, per_timeframe) and
# is marked below the PF 2.5 gate.
_RAPID_RISK_LINE = "Risk amount is set in the bot; this card defines only setup, entry, stop and target."
_RAPID_SOURCE = ("research_rapid.py + data/rapid_research_results.json ; "
                 "https://www.tradingview.com/script/q5fdznIi-Trend-Pullback-ATR-Strategy")

_add(_s(
    "rapid_orb_ny", "Rapid NY Open 30m ORB (ES/NQ/GC/CL 15m)", "opening range breakout", "15m",
    "research_rapid.py (orb) ; https://papers.ssrn.com/abstract=4416622",
    [
        "Opening range: high/low of the first 30 minutes of the NY regular session (09:30-10:00 ET).",
        "Entry: first close outside the 30m range before 11:00 ET, long only above EMA200 and short only below EMA200.",
        "Stop: opposite side of the opening range. Target: 2R. Exit: flat by the session close (about 15:55 ET).",
        "One trade per day per market; no new entry after the first breakout of the day.",
        "Live preset runs 15m bars, the same bar size as the result below.",
        _RAPID_RISK_LINE,
    ],
    ["The first 30 minutes carry the overnight imbalance; a range break with the EMA200 trend often follows through.",
     "Fails on chop days that break both sides of the range."],
    ["Rapid setup in live library (experimental): below the PF 2.5 gate. Live preset uses 15m bars. Sweep on ES/NQ/GC/CL 15m: "
     "109 trades, 61.5% win rate, +0.278R, PF 2.00, positive on 100% of datasets (train PF 2.00, "
     "81 trades; test PF 1.97, 28 trades). Only 109 trades (below 500) and PF below 2.5. "
     "Now a live library strategy (experimental; weak backtest - use small size)."],
    status="library",
    default_params={"xmin": 30, "cutoff": 660, "trend": 200, "stop": "range", "rr": 2.0, "hold_min": 390},
    metrics={"trades": 109, "win_rate": 61.5, "expectancy": 0.278, "profit_factor": 1.995, "total_r": 30.3, "trades_per_day": 0.39},
    train={"trades": 81, "profit_factor": 2.0},
    test={"trades": 28, "profit_factor": 1.966},
    positive_datasets_pct=100.0,
))
_add(_s(
    "rapid_vwap_reversion", "Rapid VWAP Z-Fade (ES/NQ/GC/CL 5m)", "mean reversion", "5m",
    "research_rapid.py (vwap_fade) ; https://quantreplay.ai/research/vwap-reversion",
    [
        "Baseline: 50-bar rolling VWAP proxy (mean of closes) and its standard deviation.",
        "Entry long: z-score below -1.5, close turns up, and price is above EMA200. Short: mirror below EMA200.",
        "Stop: 2.0 ATR(14). Target: 2R. Max hold: 10 bars.",
        "Live preset runs 5m bars, the same bar size as the result below.",
        _RAPID_RISK_LINE,
    ],
    ["Stretched moves away from the mean often snap back in liquid index futures.",
     "Trend days can keep price pinned away from the mean; the EMA200 filter and ATR stop limit damage."],
    ["Rapid setup in live library (experimental): below the PF 2.5 gate. Live preset uses 5m bars. Sweep on ES/NQ/GC/CL 5m: 368 trades, "
     "43.8% win rate, +0.120R, PF 1.21, positive on 75% of datasets (train PF 1.31, 264 trades; "
     "test PF 0.96, 104 trades — test below 1). PF below 2.5 and the test split lost money; "
     "experimental live strategy - use small size."],
    status="library",
    default_params={"n": 50, "z": 1.5, "trend": 200, "k": 2.0, "rr": 2.0, "hold": 10},
    metrics={"trades": 368, "win_rate": 43.8, "expectancy": 0.120, "profit_factor": 1.207, "total_r": 44.1, "trades_per_day": 1.31},
    train={"trades": 264, "profit_factor": 1.314},
    test={"trades": 104, "profit_factor": 0.958},
    positive_datasets_pct=75.0,
))
_add(_s(
    "rapid_fx_vwap_fade", "Rapid FX VWAP Z-Fade (EURUSD/GBPUSD)", "mean reversion", "5m",
    "research_rapid.py (vwap_fade on FX) ; https://quantreplay.ai/research/vwap-reversion",
    [
        "Baseline: 100-bar rolling VWAP proxy (mean of closes) and its standard deviation.",
        "Entry long: z-score below -2.5 and close turns up. Short: z-score above +2.5 and close turns down.",
        "Stop: 1.0 ATR(14). Target: the 100-bar mean at the signal (can be much more than 2R). Max hold: 20 bars.",
        "Live preset runs 5m bars, the same bar size as the result below. Risk per trade still comes from /risk.",
        _RAPID_RISK_LINE,
    ],
    ["FX ranges around its mean in quiet sessions; a 2.5-sigma stretch with a turn often reverts to the mean.",
     "Tiny stops make R large and noisy; a single wide winner moves the result. Use small size."],
    ["Rapid setup in live library (experimental): below the PF 2.5 and 500-trade gates. Live preset uses 5m bars. Sweep on EURUSD/GBPUSD 5m: "
     "348 trades, 19.5% win rate, +3.253R, PF 2.23, positive on 100% of datasets (train PF 2.33, 228 trades; "
     "test PF 1.85, 120 trades). Only 348 trades and PF below 2.5. Mean target with tiny ATR stop creates "
     "large R outliers. Now a live library strategy (experimental; weak backtest - use small size)."],
    status="library",
    default_params={"n": 100, "z": 2.5, "trend": 0, "k": 1.0, "target": "mean", "hold": 20},
    metrics={"trades": 348, "win_rate": 19.5, "expectancy": 3.253, "profit_factor": 2.231, "total_r": 1131.9, "trades_per_day": 2.14},
    train={"trades": 228, "profit_factor": 2.335},
    test={"trades": 120, "profit_factor": 1.851},
    positive_datasets_pct=100.0,
))
_add(_s(
    "rapid_rsi2_scalp", "Rapid RSI(2) Scalp (ES/NQ/GC/CL 5m)", "mean reversion scalp", "5m",
    "research_rapid.py (rsi_scalp) ; https://www.loomiai.io/learn/best-rsi-settings-for-day-trading",
    [
        "Signal: RSI(2) below 10 and close turns up (long); RSI(2) above 90 and close turns down (short).",
        "Stop: 3.0 ATR(14). Target: 0.5R. Max hold: 10 bars.",
        "Live preset runs 5m bars, the same bar size as the result below.",
        _RAPID_RISK_LINE,
    ],
    ["Short-term exhaustion snaps back; a wide stop and small target aim for a high win rate.",
     "One big adverse move erases several small wins; needs a hard stop and discipline."],
    ["Rapid setup in live library (experimental): below the PF 2.5 gate. Live preset uses 5m bars. Sweep on ES/NQ/GC/CL 5m: "
     "164 trades, 68.9% win rate, +0.034R, PF 1.11, positive on 75% of datasets (train PF 1.13, "
     "116 trades; test PF 1.07, 48 trades). Below 500 trades and PF below 2.5. "
     "Now a live library strategy (experimental; weak backtest - use small size)."],
    status="library",
    default_params={"rsip": 2, "thr": 10, "k": 3.0, "rr": 0.5, "hold": 10},
    metrics={"trades": 164, "win_rate": 68.9, "expectancy": 0.034, "profit_factor": 1.112, "total_r": 5.5, "trades_per_day": 0.58},
    train={"trades": 116, "profit_factor": 1.132},
    test={"trades": 48, "profit_factor": 1.065},
    positive_datasets_pct=75.0,
))
_add(_s(
    "rapid_zscore_scalp", "Rapid Z-Score Scalp (ES/NQ/GC/CL 5m)", "mean reversion scalp", "5m",
    "research_rapid.py (zscalp) ; https://www.coinquant.ai/blog/crypto-scalping-with-bollinger-bands-3-months-of-5-minute-backtests-on-eth",
    [
        "Signal: 50-bar z-score below -2.5 and close turns up (long); above +2.5 and close turns down (short).",
        "Stop: 3.0 ATR(14). Target: 0.5R. Max hold: 20 bars.",
        "Live preset runs 5m bars, the same bar size as the result below.",
        _RAPID_RISK_LINE,
    ],
    ["A 2.5-sigma stretch with a turn often mean-reverts; small target aims for a high win rate.",
     "Low reward-to-risk; a few large losses can outweigh many small wins."],
    ["Rapid setup in live library (experimental): below the PF 2.5 gate. Live preset uses 5m bars. Sweep on ES/NQ/GC/CL 5m: "
     "341 trades, 71.3% win rate, +0.049R, PF 1.17, positive on 50% of datasets (train PF 1.11, "
     "242 trades; test PF 1.32, 99 trades). Below 500 trades and PF below 2.5. "
     "Now a live library strategy (experimental; weak backtest - use small size)."],
    status="library",
    default_params={"n": 50, "z": 2.5, "k": 3.0, "rr": 0.5, "hold": 20},
    metrics={"trades": 341, "win_rate": 71.3, "expectancy": 0.049, "profit_factor": 1.165, "total_r": 16.6, "trades_per_day": 1.22},
    train={"trades": 242, "profit_factor": 1.111},
    test={"trades": 99, "profit_factor": 1.318},
    positive_datasets_pct=50.0,
))


# ---- all-day low-timeframe winners (2026-12-18 research) -------------------
_TREND_TAIL_LINE = ("Trailing exit: 0.8R behind the best price after +1R, no fixed target. "
                    "Max hold is in the rules below. All-day, no session window and no skipped weekdays.")
_add(_s(
    "false_sweep_reversal", "All-Day False Sweep Reversal (5m)", "liquidity sweep reversal", "5m",
    "Liquidity-sweep false-breakout concept; tlbot close-only 5m sweep on 33 symbols, 60 days (2026-12-18)",
    [
        "Range: prior 20 completed closes (not counting the sweep bar).",
        "Long: previous close sweeps at or below the range low, current close reclaims it, closes up by 0.2 ATR and sits above EMA200.",
        "Short: mirror image at the range high, down 0.2 ATR and below EMA200.",
        "Stop: extreme of the last 4 closes minus/plus 0.5 ATR. " + _TREND_TAIL_LINE + " Max hold 36 bars.",
        "Runs all day on 5m bars. Live preset uses 5m bars, the same bar size as the result below.",
    ],
    ["Stop runs and failed breakouts are everywhere; the reclaim traps late breakout traders and the trend filter keeps only the side with the larger flow.",
     "Fast reversals can stop out often; the trailing exit lets the few runners pay for several small losses."],
    ["All-day, no skipped days: 7,518 trades on 33 symbols, 45% win rate, PF 1.36 (train PF 1.46 / 5,156 trades, test PF 1.16 / 2,362 trades), positive on 33/33 symbols, 88% of symbol-days had a signal. " +
     "Backtest enters next bar open with intrabar H/L and fees; live bot sees closes only. PF above 1, not a guarantee."],
    status="library",
    default_params={"lookback": 20, "reclaim_atr": 0.2, "stop_atr": 0.5, "trend": "ema200",
                    "trail_r": 0.8, "trail_after_r": 1.0, "max_hold": 36},
    metrics={"trades": 7518, "win_rate": 45.0, "profit_factor": 1.36, "trades_per_day": 4.9},
    train={"trades": 5156, "profit_factor": 1.46},
    test={"trades": 2362, "profit_factor": 1.16},
    positive_datasets_pct=100.0,
))
_add(_s(
    "ifvg_inversion", "All-Day Inverse FVG Retest (5m)", "inverse fair value gap", "5m",
    "Inverse fair value gap concept; tlbot close-only 5m sweep on 33 symbols, 60 days (2026-12-18)",
    [
        "Zone: a 3-bar close-only gap of at least 0.8 ATR where closes move in steps (proxy for an FVG).",
        "Inversion: a close through the far side of the zone flips it (bullish gap broken = supply, bearish gap broken = demand).",
        "Entry: first close back inside the inverted zone that rejects by 0.15 ATR and agrees with EMA200 (short below, long above).",
        "Stop: far side of the zone plus/minus 0.3 ATR. " + _TREND_TAIL_LINE + " Max hold 48 bars.",
        "Runs all day on 5m bars. Live preset uses 5m bars, the same bar size as the result below.",
    ],
    ["When a gap fails, trapped traders defend it and the retest often continues in the new direction.",
     "The zone width and stop vary with volatility; a sudden gap through the stop costs more than 1R."],
    ["All-day, no skipped days: 19,407 trades on 33 symbols, 46% win rate, PF 1.32 (train PF 1.34 / 13,529 trades, test PF 1.28 / 5,878 trades), positive on 33/33 symbols, 95% of symbol-days had a signal. " +
     "Backtest enters next bar open with intrabar H/L and fees; live close-only signal rebuilds zones from recent closes. PF above 1, not a guarantee."],
    status="library",
    default_params={"gap_atr": 0.8, "reject_atr": 0.15, "stop_atr": 0.3, "trend": "ema200",
                    "trail_r": 0.8, "trail_after_r": 1.0, "max_hold": 48},
    metrics={"trades": 19407, "win_rate": 46.0, "profit_factor": 1.32, "trades_per_day": 12.7},
    train={"trades": 13529, "profit_factor": 1.34},
    test={"trades": 5878, "profit_factor": 1.28},
    positive_datasets_pct=100.0,
))
_add(_s(
    "iob_inversion", "All-Day Inverse Order Block Retest (5m)", "inverse order block", "5m",
    "Inverse order block concept; tlbot close-only 5m sweep on 33 symbols, 60 days (2026-12-18)",
    [
        "Impulse: 3-bar close move of at least 1.0 ATR. Order block = body of the last opposite close before the impulse.",
        "Inversion: a close through the far side of the block flips it (bullish block broken = supply, bearish block broken = demand).",
        "Entry: first close back inside the inverted block that rejects by 0.15 ATR and agrees with EMA200.",
        "Stop: far side of the block plus/minus 0.3 ATR. " + _TREND_TAIL_LINE + " Max hold 48 bars.",
        "Runs all day on 5m bars. Live preset uses 5m bars, the same bar size as the result below.",
    ],
    ["A failed order block traps the traders who defended it; the retest gives a defined invalidation and a fast move.",
     "Close-only blocks are approximations; wicks through the block can shake the position out before the move."],
    ["All-day, no skipped days: 16,427 trades on 33 symbols, 45% win rate, PF 1.17 (train PF 1.17 / 11,409 trades, test PF 1.17 / 5,018 trades), positive on 33/33 symbols, 92% of symbol-days had a signal. " +
     "Backtest enters next bar open with intrabar H/L and fees; live close-only signal rebuilds blocks from recent closes. PF above 1, not a guarantee."],
    status="library",
    default_params={"impulse_atr": 1.0, "reject_atr": 0.15, "stop_atr": 0.3, "trend": "ema200",
                    "trail_r": 0.8, "trail_after_r": 1.0, "max_hold": 48},
    metrics={"trades": 16427, "win_rate": 45.0, "profit_factor": 1.17, "trades_per_day": 10.8},
    train={"trades": 11409, "profit_factor": 1.17},
    test={"trades": 5018, "profit_factor": 1.17},
    positive_datasets_pct=100.0,
))
_add(_s(
    "ny_orb_1m_trail", "NY Opening Range Breakout 1m + R Trail", "opening range breakout", "1m",
    "tlbot 1m NY ORB research on ES,NQ,GC,CL,EURUSD,GBPUSD (Yahoo 1m, 7 days, 2026-12-10..18)",
    [
        "Opening range: highest and lowest completed 1m closes from 09:30 to 10:15 ET (45 minutes).",
        "Trend filter: 5m EMA8 above EMA21 for longs, below for shorts (completed 5m closes).",
        "Entry: first 1m close outside the range between 10:15 and 13:30 ET. One trade per symbol per day. No Monday skip.",
        "Stop: opposite side of the range. Trail: 0.8R behind the best price after +1R, no fixed target. Max hold 120 minutes.",
        "Live preset uses 1m bars, the same bar size as the result below.",
    ],
    ["The first hour sets the opening imbalance; a break with the 5m trend often runs through the session.",
     "Only 7 days and 32 close-only trades on the 6 core markets. On 30 symbols the close-only PF dropped to 1.58 (test 0.95), so keep size small and prefer ES/NQ/GC/CL/EURUSD/GBPUSD."],
    ["Small sample: 7 days, 6 core symbols. Close-only 32 trades, win rate 72%, PF 3.40 (train PF 3.82 / 20 trades, test PF 3.02 / 12 trades), positive on 5/6 symbols; full OHLC version 31 trades PF 5.18. " +
     "On 30 symbols close-only PF 1.58 (test 0.95). Not a guarantee."],
    status="library",
    default_params={"range_min": 45, "trend": "5m_ema8_21", "trail_r": 0.8, "trail_after_r": 1.0,
                    "max_hold_min": 120, "entry_start_et": "10:15", "entry_cutoff_et": "13:30"},
    metrics={"trades": 32, "win_rate": 72.0, "profit_factor": 3.40, "trades_per_day": 0.70},
    train={"trades": 20, "profit_factor": 3.82},
    test={"trades": 12, "profit_factor": 3.02},
    positive_datasets_pct=83.3,
))
_add(_s(
    "hvn_absorption", "HVN Absorption Reversal (Order-Flow Proxy)", "order-flow absorption / volume profile", "15m",
    "tlbot order-flow research (`research_orderflow.py`, `data/orderflow_research_results.json`, 2026-12-20); "
    "HVN volume-profile + absorption specification from the user",
    [
        "HVN profile: prior 48 completed bars, bar volume/activity spread across each bar's high-low, 24 bins, "
        "3-bin smoothing; local peaks at or above 1.0x average node activity, top 3 nodes; zone widened through "
        "adjacent bins above half the peak. Rebuilt on every bar.",
        "Session: weekdays 08:00-12:00 ET only. Trend filter: longs only above EMA200, shorts only below EMA200.",
        "Absorption: down bar with volume/activity at least 1.0x the prior 20-bar average and close in the top 40% "
        "of its range (CLV >= 0.60) whose low tests/holds an HVN zone -> buy next bar open. Mirror for shorts: "
        "up bar, CLV <= 0.40, high tests the zone -> sell next bar open.",
        "Stop: beyond the zone edge and signal-bar extreme by 2.0 ATR(14). Target: fixed 3R. Max hold: 48 bars. "
        "One trade per HVN level per day. Live preset uses 15m bars (5m also works but was weaker in the range-proxy test).",
        "Live bot has no true footprint or DOM feed: completed bar OHLC is built from ticks, bar range is the "
        "volume/activity proxy, and footprint delta/DOM persistence are not used. See warnings.",
    ],
    ["Who is on the other side: aggressive sellers hit passive bids at a high-volume node; when the bar closes back "
     "near its high the sellers are trapped and the node tends to hold. Mirror for shorts at resistance.",
     "Why it should persist: high-volume nodes mark prior two-sided trade and resting interest; absorption there "
     "often leads to a reversion in the direction of the EMA200 trend.",
     "What kills it: trend days that slice through the node, weak bounces in a downtrend, spread/fees on 5m, and "
     "news. Without true delta/DOM confirmation a bar-close proxy can misread absorption."],
    ["No tick aggressor or Level 2/DOM feed in tlbot: per-price bid/ask footprint, stacked imbalance, resting-size "
     "persistence and spoof checks from the original idea are NOT available and were not tested. Research is "
     "OHLCV bar-approximate; live uses tick-built bar OHLC, range activity as the volume proxy and true-range ATR.",
     "Research sweep (30 datasets: 16 symbols 5m + 14 symbols 15m, ~45 days, net of fees): 412 trades, win rate "
     "45.6%, expectancy +0.184R, PF 1.39, 0.26 trades/symbol-day; positive on 22/30 datasets (73%). "
     "Train PF 1.44 (280 trades), test PF 1.29 (132). 15m subset PF 1.66 (140 trades), 5m subset PF 1.28 (272).",
     "Live-function replay on 15m range-activity proxy bars (`bot.strategy._desk_close_signal`, next-bar-open "
     "fills, fees): 126 trades, win rate 50.0%, +0.196R, PF 1.44, 0.17 trades/symbol-day; train PF 1.36 (84), "
     "test PF 1.61 (42), positive on 9/14 datasets (64%). Live fills can differ from the signal bar close.",
     "Sample is mostly falling markets: short side PF 1.65 vs long side PF 1.08 in the main sweep; FX PF 0.90. "
     "A 2-year 1h futures/FX check gave PF 1.19 (313 trades; ES/NQ below 1.0, gold/oil positive). "
     "One-trade-per-level did not change the tested sweep results. Monte Carlo, walk-forward and deflated "
     "Sharpe were not run. Not financial advice."],
    status="library",
    default_params={"N": 48, "bins": 24, "k": 1.0, "top_n": 3, "widen": 1, "touch": 0.15, "eff": 1.0,
                    "clv": 0.60, "pattern": "single", "trend": "ema200", "session": "lon_ny_0800_1200_et",
                    "D": 20, "stop_buf_atr": 2.0, "rr": 3.0, "max_hold_bars": 48, "one_per_level": True,
                    "volume_proxy": "bar_range"},
    metrics={"trades": 412, "win_rate": 45.63, "expectancy": 0.1841, "profit_factor": 1.388,
             "total_r": 75.86, "max_dd": 16.41, "trades_per_day": 0.26},
    train={"trades": 280, "win_rate": 46.79, "profit_factor": 1.437},
    test={"trades": 132, "win_rate": 43.18, "profit_factor": 1.288},
    positive_datasets_pct=73.3,
))

# ---- validated top/bottom-tick setups from the 2026-12-21 honest research ----
_add(_s(
    "orb_retest_5m", "NY Opening-Range Retest (5m, tick-trigger)", "opening range retest", "5m",
    "tlbot honest 5m US-futures research (15 markets, 60 days, 2026-12-21): tick-triggered market variant (1-tick trade-through, 0.5-tick extra slippage, range width cap 6 ATR)",
    [
        "Mark the 09:30-10:30 ET range high/low. Skip the day if the range is wider than 6 x ATR(14).",
        "First 5m close outside the range between 10:30 and 11:00 ET arms the setup only if EMA50 is above EMA200 for a long (below for a short).",
        "Pending entry is valid for the next 5m bar only. Trigger a market order after price trades 1 tick through the broken range edge back toward the range. One trade per market per day.",
        "Stop: opposite range edge minus/plus 0.6 x ATR(14) of the breakout bar. Target: 0.5R full exit. Flat by the 16:00 ET close.",
        "Markets: index, metal, energy and futures proxies where it was tested. FX and crypto did not pass the research tests and are skipped.",
        "Live bot needs tick-triggered entries and ATR/range data from 5m bars; the AllOut scanner checks the pending retest on every tick.",
    ],
    [
        "Who is on the other side: breakout chasers who buy the first close outside the range; the retest gives a better entry with a tight invalidation.",
        "Why it should persist: the opening range marks the session auction; a trend-aligned break and retest often resumes after trapping late entries.",
        "What kills it: wide choppy ranges, failed retests that slice through the range, and markets with different session structure (FX/crypto were not robust).",
    ],
    [
        "Honest backtest net of fees (60 days, 15 US futures, tick-triggered market fills): 69 trades, win rate 76.8%, PF 3.13, train PF 2.77, test PF 3.73, positive on 11/15 markets, 69% of active RTH days. Limit-order version with the same filter: 82 trades, win rate 81.7%, PF 3.99, cost x3 PF 3.15.",
        "Small 60-day sample with in-sample selection; results are not a multi-year track record. A 1h multi-year analogue failed, and FX tests failed (PF 1.22). Market-order fills with ticks/slippage can differ from the backtest. Full 0.5R exit only; no partial exits (futures whole contracts cannot split one contract).",
    ],
    status="library",
    default_params={"range_start_et": 570, "range_end_et": 630, "breakout_cutoff_et": 660, "max_width_atr": 6.0,
                    "stop_buffer_atr": 0.6, "rr": 0.5, "ema_fast": 50, "ema_slow": 200, "penetration_ticks": 1,
                    "one_per_day": True, "eod_flat": True},
    metrics={"trades": 69, "win_rate": 76.8, "profit_factor": 3.13, "trades_per_day": 1.38},
    train={"trades": 34, "profit_factor": 2.77},
    test={"trades": 16, "profit_factor": 3.73},
    positive_datasets_pct=73.3,
))
_add(_s(
    "orb_retest_momentum_5m", "Opening-Range Retest Momentum Filter (5m)", "opening range retest momentum", "5m",
    "tlbot honest 5m US-futures research filter tester (15 markets, 60 days, 2026-12-21): selective opening-range retest with first-hour direction + ATR expansion filter",
    [
        "Same 09:30-10:30 ET opening range and tick-triggered retest as the base ORB retest, with two extra filters.",
        "First-hour direction must match the breakout side (close of the 10:30 ET hour above/below the 09:30 ET open), and ATR(14) of the breakout bar must be at least 1.063 x ATR(14) 20 bars earlier.",
        "Entry: market order after 1 tick through the range edge back toward the range; pending setup valid for the next 5m bar only. One trade per market per day.",
        "Exit: take 33% at +0.5R, target 1.25R on the rest, and trail 0.5R after +0.5R. Stop: opposite range edge minus/plus 0.6 x ATR(14). Flat before the 16:00 ET close.",
        "Markets: index, metal, energy and futures proxies where it was tested. FX and crypto are skipped.",
    ],
    [
        "Who is on the other side: late breakout chasers trapped on the retest, now with a directional first hour and expanding volatility behind the move.",
        "Why it should persist: opening auction ranges plus volatility expansion can produce short-term continuation on index futures; filtering for first-hour direction and ATR expansion removes many weak retests.",
        "What kills it: choosing the best filter from a small sample can overfit; quiet or reversing sessions, and markets with different session structure (FX/crypto).",
    ],
    [
        "Honest filter-tester result net of fees (60 days, 15 US futures): 63 trades, win rate 81.0%, PF 6.95, test PF 6.75. Without the ATR-expansion filter: 81 trades, win rate 79.0%, PF 4.47. The first-hour filter and ATR threshold were selected from a filter sweep on the same 60-day sample.",
        "Small 60-day sample with in-sample filter selection; PF 6.95 is not a multi-year track record and can decay sharply. Partial exit and trailing fills on live ticks can differ from the backtest. Full-size trades on futures cannot split one contract; paper/CFD sizing can.",
    ],
    status="library",
    default_params={"range_start_et": 570, "range_end_et": 630, "breakout_cutoff_et": 660, "max_width_atr": 6.0,
                    "stop_buffer_atr": 0.6, "rr": 1.25, "partial_at_r": 0.5, "partial_fraction": 0.33,
                    "trail_at_r": 0.5, "trail_distance_r": 0.5, "first_hour_align": True,
                    "atr_expansion_min": 1.063, "ema_fast": 50, "ema_slow": 200, "penetration_ticks": 1,
                    "one_per_day": True, "eod_flat": True},
    metrics={"trades": 63, "win_rate": 81.0, "profit_factor": 6.95, "trades_per_day": 1.26},
    test={"trades": 16, "profit_factor": 6.75},
))
_add(_s(
    "expansion_thrust_15m", "Opening Expansion Thrust + Pattern Filter (15m)", "momentum expansion / pattern analog", "15m",
    "tlbot honest 15m US-futures research (15 markets, 60 days, 2026-12-21); same-market causal analog filter + partial/scale-in exit model",
    [
        "Signal: weekdays 09:30-12:00 ET on completed 15m bars. Long: EMA20 > EMA50 > EMA200, 8-bar ROC > 0. Short: mirror.",
        "Thrust bar: body at least 1.4 x ATR(14), range at least 1.5 x ATR(14), close in the top 30% of the bar for longs (bottom 30% for shorts), RSI(14) <= 80 long / >= 20 short.",
        "Avoid-loss filter: (EMA50 - EMA200) / ATR(14) <= 0.642 at the signal close, so the bot does not chase over-extended trends.",
        "Pattern familiarity: compare the 28-feature causal pattern vector with past bars in the same 09:30-12:00 ET window on the same market. Take 10 nearest analogs whose 16-bar outcome closed at least 1 day earlier; require mean similarity >= 0.30 and similarity-weighted win rate >= 0.45. Fewer than 10 past analogs = unfiltered warm-up.",
        "Entry: next 15m bar open. Stop: signal bar low minus 0.15 ATR long (high plus 0.15 ATR short). Target: 4R or 16 bars. One trade per market per day.",
        "Smart exit: close 33% at +0.5R, add 25% of base size at the next bar open after +1R, keep the rest to 4R or the 16-bar time exit. Flat by the EOD/time exit.",
        "Markets: index, metal, energy and futures proxies where it was tested. FX and crypto are skipped. Positions need partial-close and same-side add support for the full exit model.",
    ],
    [
        "Who is on the other side: late momentum chasers after a wide thrust bar; the analog filter skips thrusts that historically failed.",
        "Why it should persist: volatility expansion with trend alignment can continue; scaling in only after +1R keeps added risk on winners.",
        "What kills it: one-bar exhaustion, over-extended trends, and regimes unlike the analog history.",
    ],
    [
        "Honest backtest net of fees (60 days, 15 US futures, same-market analog pool): 78 trades, win rate 73.1%, PF 3.92, train PF 4.64, test PF 3.58, positive on 14/15 markets, 74.5% of active days. Cross-market analog pool: 89 trades, win rate 70.8%, PF 3.70. Base rule without pattern filter: 166 trades, win rate 60.2%, PF 2.27.",
        "Small 60-day sample with in-sample selection; not a multi-year track record. A 1h 2.4-year analogue failed (PF ~0.90-1.03; best filtered 1.9). Live familiarity uses the same-market pool only and approximates volume ratio with a neutral value; <10 past labeled analogs pass unfiltered during warm-up. Partial/scale-in fills on live ticks can differ from next-bar-open backtest fills.",
    ],
    status="library",
    default_params={"session_start_et": 570, "session_end_et": 720, "body_atr": 1.4, "range_atr": 1.5,
                    "close_frac": 0.70, "rsi_max": 80, "trend_spread_max": 0.642, "roc_bars": 8,
                    "stop_buffer_atr": 0.15, "rr": 4.0, "max_hold_bars": 16,
                    "partial_at_r": 0.5, "partial_fraction": 0.33, "scale_in_at_r": 1.0, "scale_in_fraction": 0.25,
                    "analog_k": 10, "analog_fam_min": 0.30, "analog_wr_min": 0.45, "one_per_day": True},
    metrics={"trades": 78, "win_rate": 73.1, "profit_factor": 3.92, "trades_per_day": 1.30},
    train={"trades": 39, "profit_factor": 4.64},
    test={"trades": 18, "profit_factor": 3.58},
    positive_datasets_pct=93.3,
))


def _mega_summary(mega: dict[str, Any]) -> str:
    """One honest card warning line built from the fresh Mega Backtest result."""
    def num(d: Any, key: str, default: float = 0.0) -> float:
        try:
            return float((d or {}).get(key, default))
        except Exception:  # noqa: BLE001
            return default

    n = int(num(mega, "trades"))
    tr = mega.get("train") or {}
    te = mega.get("test") or {}
    line = (
        ("MEGA BACKTEST (tuned search, net of fees, expanded cache, 2026-12-21): " if mega.get("tuned")
         else "MEGA BACKTEST (fresh, net of fees, expanded 35-market cache, 2026-12-21): ")
        + f"{n:,} trades, win rate {num(mega, 'win_rate'):.1f}%, "
        f"expectancy {num(mega, 'expectancy'):+.3f}R, profit factor {num(mega, 'profit_factor'):.2f}, "
        f"train PF {num(tr, 'profit_factor'):.2f} ({int(num(tr, 'trades')):,} trades), "
        f"test PF {num(te, 'profit_factor'):.2f} ({int(num(te, 'trades')):,} trades), "
        f"positive on {num(mega, 'positive_datasets_pct'):.1f}% of {int(num(mega, 'datasets'))} datasets."
    )
    if mega.get("tuned"):
        line += (" Tuned parameters were selected on this data; train/test split is chronological 70/30. "
                 "A live signal is a close-only approximation and may differ from the bar-based test.")
        if mega.get("timeframe"):
            line += f" Tested bar size: {mega['timeframe']}."
    if mega.get("target_met"):
        line += " Reached the 1,000-trade target."
    else:
        line += (f" Did NOT reach the 1,000-trade target: only {n:,} trades exist on the available data "
                 "(true sample, not a 1,000-trade result).")
    fo = mega.get("futures_only")
    if isinstance(fo, dict) and fo:
        ftr = fo.get("train") or {}
        fte = fo.get("test") or {}
        line += (
            f" Futures-only subset (~70 days, live-gated universe): {int(num(fo, 'trades')):,} trades, "
            f"WR {num(fo, 'win_rate'):.1f}%, PF {num(fo, 'profit_factor'):.2f}, "
            f"train PF {num(ftr, 'profit_factor'):.2f}, test PF {num(fte, 'profit_factor'):.2f} "
            "(also below 1,000 trades)."
        )
    return line


# Apply the fresh Mega Backtest to every card without removing any card. The
# old research notes are kept below the fresh line but marked as superseded, so
# stale optimistic numbers cannot read as current results.
for _mode, _mega in _MEGA_MODES.items():
    _base = STRATEGIES.get(_mode)
    if not _base or not isinstance(_mega, dict):
        continue
    _base["default_params"] = _mega.get("params") or _base.get("default_params") or {}
    _base["default_metrics"] = dict(_mega)
    _base["default_train"] = _mega.get("train") or {}
    _base["default_test"] = _mega.get("test") or {}
    _base["default_positive_datasets_pct"] = _mega.get("positive_datasets_pct")
    _base["default_target_met"] = bool(_mega.get("target_met"))
    _old_warnings = list(_base.get("warnings") or [])
    _base["warnings"] = [_mega_summary(_mega)] + [
        "Earlier research note (superseded by the fresh Mega Backtest above): " + str(w)
        for w in _old_warnings
    ]


def get_strategy(mode: str) -> dict[str, Any] | None:
    base = STRATEGIES.get(mode)
    if base is None:
        return None
    out = dict(base)
    fam = _FAMILIES.get(mode) or {}
    mega = _MEGA_MODES.get(mode) or {}
    if mega:
        out["params"] = mega.get("params") or fam.get("params") or base.get("default_params") or {}
        out["metrics"] = {k: v for k, v in mega.items() if k not in ("train", "test", "futures_only", "params")}
        out["train"] = mega.get("train") or {}
        out["test"] = mega.get("test") or {}
        out["positive_datasets_pct"] = mega.get("positive_datasets_pct")
        out["target_met"] = bool(mega.get("target_met"))
        out["mega_backtest"] = mega
        out["tuned"] = bool(mega.get("tuned"))
        if mega.get("timeframe"):
            out["timeframe"] = str(mega["timeframe"])
        if isinstance(mega.get("futures_only"), dict):
            out["futures_only"] = mega["futures_only"]
    else:
        out["params"] = fam.get("params") or base.get("default_params") or {}
        out["metrics"] = fam.get("all") or base.get("default_metrics") or {}
        out["train"] = fam.get("train") or base.get("default_train") or {}
        out["test"] = fam.get("test") or base.get("default_test") or {}
        out["positive_datasets_pct"] = (fam.get("positive_datasets_pct")
                                        if fam.get("positive_datasets_pct") is not None
                                        else base.get("default_positive_datasets_pct"))
    out["passed"] = fam.get("passed")
    out["sweep"] = {k: fam.get(k) for k in ("params", "train", "test", "positive_datasets_pct", "passed") if k in fam}
    return out


def all_strategies() -> list[dict[str, Any]]:
    return [get_strategy(m) for m in STRATEGIES if get_strategy(m) is not None]


def modes_with_status(status: str) -> tuple[str, ...]:
    return tuple(m for m, e in STRATEGIES.items() if e.get("status") == status)


LIBRARY_MODES: tuple[str, ...] = modes_with_status("library") + modes_with_status("near_pass")
LEAD_MODES: tuple[str, ...] = modes_with_status("lead")
DESK_STRATEGY_MODES: tuple[str, ...] = LIBRARY_MODES
DESK_STRATEGIES = STRATEGIES

# The 13 desk setup models (public-source sweeps, 2026-12-17). All are shown
# under generic setup names with presets; no external trader names are shown.
TRADER_MODES: tuple[str, ...] = (
    "open_ten_sweep_reclaim",
    "ny_rejection_wick_block",
    "zone_supply_demand_tap",
    "trend_ema_retest_2r",
    "premarket_sweep_reclaim",
    "range40_sweep_reclaim",
    "ote_session_retrace",
    "high_pullback_continuation",
    "impulse_correction_breakout",
    "three_touch_trendline_break",
    "ema50_cross_trend",
    "ny_range_failed_break",
    "imbalance_retracement",
)
# Old saved configs keep working internally; these slugs are never shown.
LEGACY_MODE_ALIASES: dict[str, str] = {
    "powell_10am_po3": "open_ten_sweep_reclaim",
    "powell_rejection_block": "ny_rejection_wick_block",
    "doyle_supply_demand": "zone_supply_demand_tap",
    "doyle_mmxm": "trend_ema_retest_2r",
    "pb_patty_swing": "premarket_sweep_reclaim",
    "blake_mechanical_model": "range40_sweep_reclaim",
    "aval_ote_session": "ote_session_retrace",
    "aval_ath_pullback": "high_pullback_continuation",
    "mentfx_ici": "impulse_correction_breakout",
    "ntg_trendline_breakout": "three_touch_trendline_break",
    "ntg_50ema_trend": "ema50_cross_trend",
    "jakeryann_range_reversion": "ny_range_failed_break",
    "andre_diaz_imbalance": "imbalance_retracement",
}
# Keep the honest research metrics attached to the renamed generic setups.
for _old_mode, _new_mode in LEGACY_MODE_ALIASES.items():
    if _old_mode in _FAMILIES and _new_mode not in _FAMILIES:
        _FAMILIES[_new_mode] = _FAMILIES[_old_mode]
TRADER_PASSED_MODES: tuple[str, ...] = tuple(m for m in TRADER_MODES if m in LIBRARY_MODES)
TRADER_LEAD_MODES: tuple[str, ...] = tuple(m for m in TRADER_MODES if m in LEAD_MODES)

# Smart exits / position management used by AllOut and the single engine.
SMART_EXIT_RULES: dict[str, dict[str, float | bool]] = {
    "orb_retest_5m": {"eod_flat": True},
    "orb_retest_momentum_5m": {"eod_flat": True, "partial_at_r": 0.5, "partial_fraction": 0.33},
    "expansion_thrust_15m": {
        "partial_at_r": 0.5, "partial_fraction": 0.33,
        "scale_in_at_r": 1.0, "scale_in_fraction": 0.25,
        "max_hold_bars": 16, "eod_flat": False,
    },
}

# Rapid setups (research_rapid.py): kept as live library strategies after the
# 2026-12-21 fresh Mega Backtest (expanded universe, net of fees). 4 of 5 now
# show PF below 1.0 and none met the PF >= 2.5 / 500+ trade gate in train AND
# test; cards stay selectable with honest warnings. RAPID_MODES stays an explicit
# tuple for the rapid submenu/all-out style; RAPID_TIMEFRAMES is the tested/live bar
# size in seconds so a mode never runs on untested bars.
RAPID_MODES: tuple[str, ...] = (
    "rapid_orb_ny",
    "rapid_vwap_reversion",
    "rapid_fx_vwap_fade",
    "rapid_rsi2_scalp",
    "rapid_zscore_scalp",
)
RAPID_TIMEFRAMES: dict[str, int] = {
    "rapid_orb_ny": 900,
    "rapid_vwap_reversion": 300,
    "rapid_fx_vwap_fade": 300,
    "rapid_rsi2_scalp": 300,
    "rapid_zscore_scalp": 300,
}
RAPID_PASSED_MODES: tuple[str, ...] = tuple(
    m for m in RAPID_MODES
    if (get_strategy(m) or {}).get("metrics", {}).get("profit_factor", 0) >= 2.5
    and (get_strategy(m) or {}).get("metrics", {}).get("trades", 0) >= 500
)
RAPID_LEAD_MODES: tuple[str, ...] = tuple(m for m in RAPID_MODES if m not in RAPID_PASSED_MODES)

# Live bar size for every supported mode. AllOut and the single engine use
# this so a mode only runs on bars it was tested on and can be seeded from
# public candles. Desk/trader/COH winners run on 5m (300s); rapid 5m/15m;
# the 1m NY ORB runs on 1m (60s); the new all-day setups run on 5m (300s).
MODE_TIMEFRAMES: dict[str, int] = {m: 300 for m in STRATEGIES}
MODE_TIMEFRAMES.update(RAPID_TIMEFRAMES)
MODE_TIMEFRAMES["ny_orb_1m_trail"] = 60
MODE_TIMEFRAMES["hvn_absorption"] = 900
MODE_TIMEFRAMES["orb_retest_5m"] = 300
MODE_TIMEFRAMES["orb_retest_momentum_5m"] = 300
MODE_TIMEFRAMES["expansion_thrust_15m"] = 900
# Promoted research-only setups now run on the bar size their card tested.
MODE_TIMEFRAMES["pre_ny_range_fade"] = 300
MODE_TIMEFRAMES["rsi2_15m_pullback"] = 900
MODE_TIMEFRAMES["vwap_sd2_reversion"] = 300
MODE_TIMEFRAMES["donchian20_trail"] = 900
MODE_TIMEFRAMES["supertrend_ema200"] = 3600
MODE_TIMEFRAMES["ath_friday_range_monday_short"] = 300
MODE_TIMEFRAMES["crypto_evening_drift"] = 3600
MODE_TIMEFRAMES["last_half_hour"] = 300
# 2026-12-21 tuned cards run on the bar size used in the tuned search.
_TF_SECONDS = {"1m": 60, "5m": 300, "15m": 900, "1h": 3600, "4h": 14400, "1d": 86400}
TUNED_MODES: tuple[str, ...] = tuple(
    m for m, r in _MEGA_MODES.items()
    if isinstance(r, dict) and r.get("tuned") and int(r.get("trades") or 0) >= 1000
    and float(r.get("profit_factor") or 0.0) >= 2.0
)
for _m in TUNED_MODES:
    _tf = str((_MEGA_MODES.get(_m) or {}).get("timeframe") or "").lower()
    if _tf in _TF_SECONDS:
        MODE_TIMEFRAMES[_m] = _TF_SECONDS[_tf]
# The default auto mode: highest profit factor among tuned modes that reached
# 1,000 trades and passed PF >= 2.0 in BOTH train and test. If none pass, fall
# back to the highest tuned PF; never fake a winner.
def _best_pf_rows(strict: bool = True) -> list[tuple[str, dict[str, Any]]]:
    rows: list[tuple[str, dict[str, Any]]] = []
    for _m in TUNED_MODES:
        _r = _MEGA_MODES.get(_m) or {}
        _tr = _r.get("train") or {}
        _te = _r.get("test") or {}
        if strict and (float(_tr.get("profit_factor") or 0.0) < 2.0
                       or float(_te.get("profit_factor") or 0.0) < 2.0):
            continue
        rows.append((_m, _r))
    rows.sort(key=lambda item: float(item[1].get("profit_factor") or 0.0), reverse=True)
    return rows

BEST_PF_MODES: tuple[str, ...] = tuple(m for m, _r in _best_pf_rows(True)) or tuple(
    m for m, _r in _best_pf_rows(False)
)
BEST_PF_MODE: str = BEST_PF_MODES[0] if BEST_PF_MODES else "asia_range_sweep"
# Every bar size AllOut can watch. 1s..30s are live-tick timeframes; 1m..1d
# cover the tested bar sizes of every mode. The scanner caps custom lists at 10.
ALL_TIMEFRAMES: tuple[int, ...] = (1, 5, 15, 30, 60, 300, 900, 3600, 14400, 86400)
# The three setups that passed the 2026-12-21 honest futures research gate.
TOP_VALIDATED_MODES: tuple[str, ...] = (
    "orb_retest_5m",
    "orb_retest_momentum_5m",
    "expansion_thrust_15m",
)
for _m in ("false_sweep_reversal", "ifvg_inversion", "iob_inversion"):
    MODE_TIMEFRAMES[_m] = 300
for _m in ("ronin_fvg_reclaim", "ronin_range_choch", "ronin_range_choch_fast",
           "ronin_range_choch_slow", "ronin_range_choch_tight"):
    MODE_TIMEFRAMES[_m] = 300
