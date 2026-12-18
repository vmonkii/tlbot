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


def _load_results() -> dict[str, Any]:
    try:
        data = json.loads(_RESULTS_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


_RESULTS = _load_results()
_FAMILIES: dict[str, Any] = _RESULTS.get("families") or {}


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
    "asia_range_sweep", "Asian Range Sweep + CHoCH (London KZ)", "liquidity sweep / ICT", "5m",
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
    "silver_bullet_fvg", "Silver Bullet FVG (10:00-11:00 ET)", "liquidity sweep / ICT", "5m",
    "https://greaterwaves.com/trading-strategies-tested/ict-silver-bullet ; "
    "https://tradingedgejournal.com/blog/ict-silver-bullet-backtest",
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
     "the creator's own test of a published Silver Bullet version lost money."],
    default_params={"win_start": "10:00", "win_end": "11:00", "sweep_n": 20, "fvg_mode": "retrace",
                    "fvg_life": 20, "buffer": 0.0, "rr": 1.5, "trend": "ema200", "day": "skip_mon",
                    "stop_mode": "sweep", "max_hold": 48},
))
_add(_s(
    "turtle_soup_15m", "Turtle Soup Failed Breakout 15m", "failed breakout / liquidity sweep", "15m",
    "https://ainoratrading.com/learn/ict/turtle-soup ; https://wicko.ai/strategies/turtle-soup/",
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
# --------------------------------------------------------------------- leads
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
     "Kept as a research lead, not in the library."],
    status="lead",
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
     "Kept as a research lead, not in the library."],
    status="lead",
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
     "Kept as a research lead, not in the library."],
    status="lead",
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
     "but train +0.372R vs test -0.126R. Kept as a research lead, not in the library."],
    status="lead",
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
     "Kept as a research lead, not in the library."],
    status="lead",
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
     "Kept as a research lead, not in the library."],
    status="lead",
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
     "Kept as a research lead, not in the library."],
    status="lead",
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
     "Kept as a research lead, not in the library."],
    status="lead",
    default_params={"side": "both", "stop_atr": 0.0},
))
# ------------------------------------------------- public trader models (sweeps e/f/g)
_add(_s(
    "powell_10am_po3", "Powell Trades 10AM PO3 (NY Open)", "10AM Power of Three", "5m",
    "https://www.marketframework.com/traders/powell-trades ; https://www.youtube.com/@Powelltrades ; "
    "https://prepublish.ai/youtube-transcript/ZUXMPV_4bVY ; "
    "https://agenticks.ca/community/powell-s-10-00-am-strategy-nq-futures-power-of-3-po3-d88fae1e",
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
     "5m cached data covers about 46 days. Bar-close approximation of Powell's discretionary model; Monte Carlo, walk-forward and deflated Sharpe were not run."],
    default_params={"rr": 5.0, "skip_monday": True},
))
_add(_s(
    "powell_rejection_block", "Powell Trades Rejection Block (NY AM)", "rejection block", "5m",
    "https://www.marketframework.com/traders/powell-trades ; https://www.youtube.com/@Powelltrades ; "
    "https://prepublish.ai/youtube-transcript/ZUXMPV_4bVY",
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
     "Kept as a research lead, not in the library. Bar-close approximation; 5m data covers about 46 days."],
    status="lead",
    default_params={"lookback": 10, "rr": 5.0, "level_mode": "swing", "end_min": 720},
))
_add(_s(
    "doyle_supply_demand", "Doyle Exchange Supply & Demand (5m)", "supply and demand zone", "5m",
    "https://cdn.prod.website-files.com/668852f921e36c3365b91d03/68519e7cca0e589ab5c4b06b_Doyle%20Exchange_s%20Supply%20%26%20Demand%20model.pdf ; "
    "https://www.fxreplay.com/strategies/doyle-exchange-strategy ; https://www.youtube.com/watch?v=aD7tyzcr7Fs",
    [
        "Instrument: GBPJPY on 5m in London; PDF says also test NAS100, XAUUSD, ETHUSD, EURUSD in London/NY.",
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
     "Kept as a research lead, not in the library. Bar-close approximation; 5m data covers about 46 days. "
     "FX Replay page says 1R target while the PDF says 3R+; the PDF rule was tested."],
    status="lead",
    default_params={"impulse_atr": 2.0, "rr": 3.0, "be_at_r": 1.0},
))
_add(_s(
    "doyle_mmxm", "Doyle Exchange ICT MMXM Model (5m)", "market maker model", "5m",
    "https://cdn.prod.website-files.com/668852f921e36c3365b91d03/68519f0b0da1f12828e1f43c_ICT%20MMXM%20Model.pdf ; "
    "https://www.fxreplay.com/strategies/ict-mmxm-strategy",
    [
        "Instrument: MES/MNQ. 1H for bias and points of interest, 5m for entries. Entries 9:30-15:00 ET.",
        "Bias: 1H 200 EMA. HTF POI: 1H FVG, BPR, or order block.",
        "Setup: market-maker model near the HTF POI; wait for a lower-timeframe sweep and market-structure shift with a breaker + FVG.",
        "Entry: retest of the breaker/FVG. Stop: local low/high.",
        "Target: first opposing liquidity level giving 2R+ (continuation stages use 3R+).",
        "Management: no breakeven stops in the MMXM PDF; no entry near red-folder news.",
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
     "Kept as a research lead, not in the library. Bar-close approximation; 5m data covers about 46 days. "
     "MMXM is an ICT model; Doyle's S&D model is used inside it for continuation entries."],
    status="lead",
    default_params={"lookback": 20, "rr": 2.0, "max_per_day": 2},
))
_add(_s(
    "pb_patty_swing", "PB Trading 9:30 Patty Swing (NQ)", "9:30 Patty Swing", "5m",
    "https://www.marketframework.com/traders/pb-trading ; https://www.youtube.com/watch?v=4ft3bah5B4A ; "
    "https://www.youtube.com/watch?v=_JZpdl4A92w",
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
     "Kept as a research lead, not in the library. Bar-close approximation; 5m data covers about 46 days."],
    status="lead",
    default_params={"rr": 1.5, "target_mode": "rr", "end_min": 630},
))
_add(_s(
    "blake_mechanical_model", "PB Blake Mechanical Model (NQ)", "mechanical ICT model", "5m",
    "https://www.youtube.com/watch?v=n8FqECMb-9o ; https://www.youtube.com/watch?v=9O6JU5_xTd8 ; "
    "https://www.marketframework.com/traders/pb-trading",
    [
        "Instrument: NQ, ES for SMT. Session 9:30-11:00 ET; max 1-2 trades a day.",
        "Bias: daily/4H/1H FVG respect and the draw on liquidity; 1H 200 EMA as a simple trend filter.",
        "Key level: unmitigated 5m+ FVG, intermediate high/low inside a gap, CISD, or rejection block.",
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
     "Kept as a research lead, not in the library. Bar-close approximation; 5m data covers about 46 days."],
    status="lead",
    default_params={"lookback": 40, "rr": 2.0, "max_per_day": 2, "bias": "off"},
))
_add(_s(
    "aval_ote_session", "AvalTrades OTE Session Model (NQ/ES)", "OTE 0.705-0.79", "15m",
    "https://www.youtube.com/watch?v=xCgOd6hn6kQ ; https://www.youtube.com/watch?v=LxN5lRj-Els ; "
    "https://www.youtube.com/watch?v=titMR4fUOQE ; https://www.youtube.com/@AvalTrading",
    [
        "Instrument: NQ (ES substitute), 15m range and 5m/1m execution. Asia and NY sessions.",
        "Setup: mark the prior session/overnight range; wait for price to retrace into the 0.705-0.79 OTE zone.",
        "Entry: limit order at the 0.705 OTE line (or manual entry on an inversion FVG at equilibrium).",
        "Stop: just beyond the 0.79 OTE line, or beyond the 5m FVG/swing framing the entry.",
        "Target: unfilled higher-timeframe FVG, prior session liquidity, or candle bodies; tested 3R. Trail the stop and move to break-even once the 5m FVG inverts.",
        "Filter: trade with the draw on liquidity; skip if price lingers through 0.79; best when liquidity was already swept at the reversal.",
        "Risk amount is set in the bot; this card defines only setup, entry, stop and target.",
    ],
    [
        "Who is on the other side: traders entering late at equilibrium or chasing the first break.",
        "Why it should persist: deep OTE entries give a tight invalidation and target the next liquidity pool.",
        "What would kill it: shallow pullbacks that never reach 0.705, and strong trends that run without retracing.",
    ],
    ["No exact public performance stats found; the numbers shown are tlbot's own sweep. "
     "Sweep: 1,109 trades, 48.2% win rate, +0.644R, PF 1.98, positive on 71.4% of datasets (train +0.640R, test +0.655R). "
     "Bar-close approximation; 15m data covers about 46 days. Monte Carlo, walk-forward and deflated Sharpe were not run."],
    default_params={"lookback": 12, "entry_frac": 0.705, "stop_frac": 0.79, "rr": 3.0, "session": "any", "trend": "ema200"},
))
_add(_s(
    "aval_ath_pullback", "AvalTrades All-Time-High Pullback (NQ/ES)", "ATH continuation", "15m",
    "https://www.youtube.com/watch?v=BSW_xktA6k4 ; https://www.youtube.com/watch?v=CCfaVqu-HbU ; "
    "https://www.youtube.com/@AvalTrading",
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
     "Kept as a research lead, not in the library. Bar-close approximation; 15m data covers about 46 days."],
    status="lead",
    default_params={"lookback": 50, "ema_n": 20, "rr": 2.0, "near_pct": 0.02},
))
_add(_s(
    "mentfx_ici", "MentFX ICI (Impulse-Correction-Impulse)", "ICI continuation", "15m",
    "https://mentfx.com/workbook.pdf ; https://mentfx.com/wp-content/uploads/2025/07/cheatsheet.pdf ; "
    "https://mentfx.com/wp-content/uploads/2023/12/Insider-Training-Workbook-2.pdf",
    [
        "Instrument: any liquid market; tested on indices and FX. Timeframes: 15m/1H (EVC: entry x6 validation, x10 context).",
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
     "Kept as a research lead, not in the library. Bar-close approximation; 15m data covers about 46 days. "
     "MentFX 50% rule and PO3 are not public rules and were not tested."],
    status="lead",
    default_params={"imp_n": 10, "ret_min": 0.3, "ret_max": 0.6, "rr": 3.0, "be_at": 1.0, "trend": "ema200"},
))
_add(_s(
    "ntg_trendline_breakout", "NTG Academy 3-Touch Trendline Breakout", "trendline breakout", "15m",
    "https://www.youtube.com/@ntgacademy ; https://www.youtube.com/watch?v=UPpyoh4SMpc ; "
    "https://www.youtube.com/watch?v=atQOuU1nwBE ; https://www.patreon.com/NTGacademy",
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
     "Bar-close approximation; 15m data covers about 46 days. Patreon-only PBO/TT models are not public and were not tested."],
    default_params={"lookback": 20, "touches": 3, "buffer": 0.1, "trend": "ema50", "stop_mode": "atr", "rr": 2.0},
))
_add(_s(
    "ntg_50ema_trend", "NTG Academy 50 EMA Trend Scalp", "50 EMA trend", "5m",
    "https://www.youtube.com/watch?v=41LJ2w-QMu8 ; https://www.youtube.com/watch?v=fKmuD3fN49k ; "
    "https://www.youtube.com/@ntgacademy",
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
     "Kept as a research lead, not in the library. Bar-close approximation; 5m data covers about 46 days."],
    status="lead",
    default_params={"mode": "cross", "stop_atr": 1.5, "rr": 2.0, "exit_ema": False},
))
_add(_s(
    "jakeryann_range_reversion", "Jake Ryan Range Reversion (Order Flow Proxy)", "range reversion", "5m",
    "https://www.youtube.com/watch?v=HUC069xkH34 ; https://www.youtube.com/watch?v=gXZ2EDu7c24 ; "
    "https://www.youtube.com/watch?v=IKbcAVWFh9w ; https://www.youtube.com/@jakeryannn",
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
    "andre_diaz_imbalance", "Andre Diaz 1H/4H Imbalance Retracement", "imbalance retracement", "15m",
    "https://www.youtube.com/@FBACAPITAL ; https://www.youtube.com/watch?v=mZlWxBgrBfY ; "
    "https://www.youtube.com/watch?v=6cRT8SyIzWs ; https://www.youtube.com/watch?v=Ey5QT43uziI ; "
    "https://tradingnut.com/andre-diaz ; https://www.instagram.com/iamandrediaz",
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
# research_rapid.py swept 9 families x ~3,000 parameter sets on real 1s, 1m, 3m,
# 5m and 15m bars (Binance crypto + Yahoo ES/NQ/GC/CL/FX), net of tlbot fees,
# 70/30 chronological train/test. Result: 0 combos reached PF >= 2.5 over 500+
# trades with train AND test PF >= 2.0. The best setups are kept here as rapid
# research leads so the bot fires frequent intraday setups; every card shows its
# true sweep numbers and a warning because it is below the PF 2.5 gate.
_RAPID_RISK_LINE = "Risk amount is set in the bot; this card defines only setup, entry, stop and target."
_RAPID_SOURCE = ("research_rapid.py + data/rapid_research_results.json ; "
                 "https://www.tradingview.com/script/q5fdznIi-Trend-Pullback-ATR-Strategy")

_add(_s(
    "rapid_orb_ny", "Rapid NY Open 30m ORB (ES/NQ/GC/CL)", "opening range breakout", "5m/15m",
    "research_rapid.py (orb) ; https://papers.ssrn.com/abstract=4416622",
    [
        "Opening range: high/low of the first 30 minutes of the NY regular session (09:30-10:00 ET).",
        "Entry: first close outside the 30m range before 11:00 ET, long only above EMA200 and short only below EMA200.",
        "Stop: opposite side of the opening range. Target: 2R. Exit: flat by the session close (about 15:55 ET).",
        "One trade per day per market; no new entry after the first breakout of the day.",
        _RAPID_RISK_LINE,
    ],
    ["The first 30 minutes carry the overnight imbalance; a range break with the EMA200 trend often follows through.",
     "Fails on chop days that break both sides of the range."],
    ["Rapid lead: below the PF 2.5 gate. Sweep on ES/NQ/GC/CL 5m/15m/1m: 261 trades, 59.4% win rate, "
     "+0.255R, PF 1.79, positive on 83.3% of datasets (train PF 1.95, test PF 1.35, 71 test trades). "
     "Only 261 trades (below 500) and test PF is below 2.5. Use small size."],
    status="rapid",
    default_params={"xmin": 30, "cutoff": 660, "trend": 200, "stop": "range", "rr": 2.0, "hold_min": 390},
    metrics={"trades": 261, "win_rate": 59.4, "expectancy": 0.255, "profit_factor": 1.79, "total_r": 66.6, "trades_per_day": 0.4},
    train={"trades": 190, "profit_factor": 1.95},
    test={"trades": 71, "profit_factor": 1.35},
    positive_datasets_pct=83.3,
))
_add(_s(
    "rapid_vwap_reversion", "Rapid VWAP Z-Fade (ES/NQ/GC/CL)", "mean reversion", "5m/15m",
    "research_rapid.py (vwap_fade) ; https://quantreplay.ai/research/vwap-reversion",
    [
        "Baseline: 50-bar rolling VWAP proxy (mean of closes) and its standard deviation.",
        "Entry long: z-score below -1.5, close turns up, and price is above EMA200. Short: mirror below EMA200.",
        "Stop: 2.0 ATR(14). Target: 2R. Max hold: 10 bars.",
        _RAPID_RISK_LINE,
    ],
    ["Stretched moves away from the mean often snap back in liquid index futures.",
     "Trend days can keep price pinned away from the mean; the EMA200 filter and ATR stop limit damage."],
    ["Rapid lead: below the PF 2.5 gate. Sweep on ES/NQ/GC/CL/FX 5m/15m/1m: 725 trades, 40.7% win rate, "
     "+0.033R, PF 1.05, positive on 41.7% of datasets (train PF 1.06, test PF 1.04, 254 test trades). "
     "Use small size."],
    status="rapid",
    default_params={"n": 50, "z": 1.5, "trend": 200, "k": 2.0, "rr": 2.0, "hold": 10},
    metrics={"trades": 725, "win_rate": 40.7, "expectancy": 0.033, "profit_factor": 1.05, "total_r": 23.9, "trades_per_day": 1.2},
    train={"trades": 471, "profit_factor": 1.06},
    test={"trades": 254, "profit_factor": 1.04},
    positive_datasets_pct=41.7,
))
_add(_s(
    "rapid_fx_vwap_fade", "Rapid FX VWAP Z-Fade (EURUSD/GBPUSD)", "mean reversion", "5m",
    "research_rapid.py (vwap_fade on FX) ; https://quantreplay.ai/research/vwap-reversion",
    [
        "Baseline: 100-bar rolling VWAP proxy (mean of closes) and its standard deviation.",
        "Entry long: z-score below -2.5 and close turns up. Short: z-score above +2.5 and close turns down.",
        "Stop: 1.0 ATR(14). Target: the 100-bar mean at the signal (can be much more than 2R). Max hold: 20 bars.",
        "Tested on EURUSD and GBPUSD 5m bars; risk per trade still comes from /risk.",
        _RAPID_RISK_LINE,
    ],
    ["FX ranges around its mean in quiet sessions; a 2.5-sigma stretch with a turn often reverts to the mean.",
     "Tiny stops make R large and noisy; a single wide winner moves the result. Use small size."],
    ["Rapid lead: below the PF 2.5 and 500-trade gates. Sweep on EURUSD/GBPUSD 5m: 348 trades, 19.5% win rate, "
     "+3.253R, PF 2.23, positive on 100% of datasets (train PF 2.33, test PF 1.85, 120 test trades). "
     "Only 348 trades and test PF is below 2.5. Mean target with tiny ATR stop creates large R outliers."],
    status="rapid",
    default_params={"n": 100, "z": 2.5, "trend": 0, "k": 1.0, "target": "mean", "hold": 20},
    metrics={"trades": 348, "win_rate": 19.5, "expectancy": 3.253, "profit_factor": 2.23, "total_r": 1132.0, "trades_per_day": 2.1},
    train={"trades": 228, "profit_factor": 2.33},
    test={"trades": 120, "profit_factor": 1.85},
    positive_datasets_pct=100.0,
))
_add(_s(
    "rapid_rsi2_scalp", "Rapid RSI(2) Scalp (high win rate)", "mean reversion scalp", "5m",
    "research_rapid.py (rsi_scalp) ; https://www.loomiai.io/learn/best-rsi-settings-for-day-trading",
    [
        "Signal: RSI(2) below 10 and close turns up (long); RSI(2) above 90 and close turns down (short).",
        "Stop: 3.0 ATR(14). Target: 0.5R. Max hold: 10 bars.",
        _RAPID_RISK_LINE,
    ],
    ["Short-term exhaustion snaps back; a wide stop and small target aim for a high win rate.",
     "One big adverse move erases several small wins; needs a hard stop and discipline."],
    ["Rapid lead: below the PF 2.5 gate. Sweep on futures 5m/15m/1m: 297 trades, 66.7% win rate, +0.028R, "
     "PF 1.09, positive on 54.5% of datasets (train PF 1.17, test PF 0.90, 87 test trades). Use small size."],
    status="rapid",
    default_params={"rsip": 2, "thr": 10, "k": 3.0, "rr": 0.5, "hold": 10},
    metrics={"trades": 297, "win_rate": 66.7, "expectancy": 0.028, "profit_factor": 1.09, "total_r": 8.3, "trades_per_day": 0.5},
    train={"trades": 210, "profit_factor": 1.17},
    test={"trades": 87, "profit_factor": 0.90},
    positive_datasets_pct=54.5,
))
_add(_s(
    "rapid_zscore_scalp", "Rapid Z-Score Scalp (high win rate)", "mean reversion scalp", "5m",
    "research_rapid.py (zscalp) ; https://www.coinquant.ai/blog/crypto-scalping-with-bollinger-bands-3-months-of-5-minute-backtests-on-eth",
    [
        "Signal: 50-bar z-score below -2.5 and close turns up (long); above +2.5 and close turns down (short).",
        "Stop: 3.0 ATR(14). Target: 0.5R. Max hold: 20 bars.",
        _RAPID_RISK_LINE,
    ],
    ["A 2.5-sigma stretch with a turn often mean-reverts; small target aims for a high win rate.",
     "Low reward-to-risk; a few large losses can outweigh many small wins."],
    ["Rapid lead: below the PF 2.5 gate. Sweep on futures 5m/15m/1m: 628 trades, 69.0% win rate, +0.021R, "
     "PF 1.07, positive on 33.3% of datasets (train PF 1.04, test PF 1.13, 204 test trades). Use small size."],
    status="rapid",
    default_params={"n": 50, "z": 2.5, "k": 3.0, "rr": 0.5, "hold": 20},
    metrics={"trades": 628, "win_rate": 69.0, "expectancy": 0.021, "profit_factor": 1.07, "total_r": 13.2, "trades_per_day": 1.1},
    train={"trades": 424, "profit_factor": 1.04},
    test={"trades": 204, "profit_factor": 1.13},
    positive_datasets_pct=33.3,
))
_add(_s(
    "rapid_sweep_reclaim", "Rapid Sweep Reclaim (failed breakout)", "liquidity sweep", "5m",
    "research_rapid.py (sweep_reclaim) ; https://www.tradingview.com/script/oSV81CXs-VWAP-SD2-Reversion-Long",
    [
        "Setup: prior bar sweeps the 5-bar high/low and the current close is back inside it.",
        "Filter: long only above EMA200, short only below EMA200.",
        "Stop: 1.5 ATR(14). Target: 3R. Max hold: 40 bars.",
        _RAPID_RISK_LINE,
    ],
    ["Stop runs beyond a short-term extreme often fail and reverse back into the range.",
     "Strong trends keep breaking new extremes; the EMA200 filter blocks counter-trend trades."],
    ["Rapid lead: below the PF 2.5 gate. Sweep on futures 5m/15m/1m: 8,582 trades, 27.4% win rate, -0.041R, "
     "PF 0.95, positive on 50.0% of datasets (train PF 0.97, test PF 0.90). Use small size."],
    status="rapid",
    default_params={"n": 5, "trend": 200, "k": 1.5, "rr": 3.0, "hold": 40},
    metrics={"trades": 8582, "win_rate": 27.4, "expectancy": -0.041, "profit_factor": 0.95, "total_r": -351.9, "trades_per_day": 14.6},
    train={"trades": 5797, "profit_factor": 0.97},
    test={"trades": 2785, "profit_factor": 0.90},
    positive_datasets_pct=50.0,
))
_add(_s(
    "rapid_donchian_breakout", "Rapid Donchian 10 Breakout + EMA200", "momentum breakout", "5m",
    "research_rapid.py (donchian_momo) ; https://www.tradingview.com/script/q5fdznIi-Trend-Pullback-ATR-Strategy",
    [
        "Setup: close breaks the prior 10-bar high (long) in an uptrend above EMA200, or the prior 10-bar low (short) below EMA200.",
        "Stop: 2.0 ATR(14). Target: 3R. Max hold: 40 bars.",
        _RAPID_RISK_LINE,
    ],
    ["Short-term momentum continues after a fresh 10-bar breakout in the EMA200 direction.",
     "False breakouts in chop lose 1R each; the 3R target needs a few runners."],
    ["Rapid lead: below the PF 2.5 gate. Sweep on futures 5m/15m/1m: 6,855 trades, 26.6% win rate, -0.073R, "
     "PF 0.91, positive on 25.0% of datasets (train PF 0.91, test PF 0.91). Use small size."],
    status="rapid",
    default_params={"n": 10, "trend": 200, "k": 2.0, "rr": 3.0, "hold": 40},
    metrics={"trades": 6855, "win_rate": 26.6, "expectancy": -0.073, "profit_factor": 0.91, "total_r": -500.4, "trades_per_day": 11.6},
    train={"trades": 4620, "profit_factor": 0.91},
    test={"trades": 2235, "profit_factor": 0.91},
    positive_datasets_pct=25.0,
))
_add(_s(
    "rapid_macd_momentum", "Rapid MACD Momentum + EMA200", "momentum", "5m",
    "research_rapid.py (macd_momo) ; https://www.tradingview.com/script/q5fdznIi-Trend-Pullback-ATR-Strategy",
    [
        "Signal: MACD(12,26,9) histogram turns positive and close is above EMA200 (long); mirror for shorts.",
        "Stop: 1.5 ATR(14). Target: 2R. Max hold: 20 bars.",
        _RAPID_RISK_LINE,
    ],
    ["A fresh momentum shift with the EMA200 trend can continue for a few bars.",
     "Whipsaws around zero cost 1R; sideways markets hurt."],
    ["Rapid lead: below the PF 2.5 gate. Sweep on futures 5m/15m/1m: 3,856 trades, 34.5% win rate, -0.102R, "
     "PF 0.86, positive on 33.3% of datasets (train PF 0.86, test PF 0.87). Use small size."],
    status="rapid",
    default_params={"fast": 12, "slow": 26, "sig": 9, "trend": 200, "k": 1.5, "rr": 2.0, "hold": 20},
    metrics={"trades": 3856, "win_rate": 34.5, "expectancy": -0.102, "profit_factor": 0.86, "total_r": -393.3, "trades_per_day": 6.5},
    train={"trades": 2626, "profit_factor": 0.86},
    test={"trades": 1230, "profit_factor": 0.87},
    positive_datasets_pct=33.3,
))
_add(_s(
    "rapid_rsi_trend", "Rapid RSI(2) Trend Cross + EMA200", "momentum", "5m",
    "research_rapid.py (rsi_trend) ; https://www.tradingview.com/script/q5fdznIi-Trend-Pullback-ATR-Strategy",
    [
        "Signal: RSI(2) crosses above 50 with close above EMA200 (long); crosses below 50 with close below EMA200 (short).",
        "Stop: 1.5 ATR(14). Target: 2R. Max hold: 40 bars.",
        _RAPID_RISK_LINE,
    ],
    ["RSI momentum crossing 50 in the EMA200 direction can mark the start of a short burst.",
     "Frequent signals in chop; fees and false starts add up."],
    ["Rapid lead: below the PF 2.5 gate. Sweep on futures 5m/15m/1m: 11,629 trades, 34.3% win rate, -0.101R, "
     "PF 0.86, positive on 16.7% of datasets (train PF 0.86, test PF 0.87). Use small size."],
    status="rapid",
    default_params={"rsip": 2, "thr": 50, "trend": 200, "k": 1.5, "rr": 2.0, "hold": 40},
    metrics={"trades": 11629, "win_rate": 34.3, "expectancy": -0.101, "profit_factor": 0.86, "total_r": -1174.5, "trades_per_day": 19.7},
    train={"trades": 7784, "profit_factor": 0.86},
    test={"trades": 3845, "profit_factor": 0.87},
    positive_datasets_pct=16.7,
))
_add(_s(
    "rapid_s15_vwap_fade", "Rapid 15s VWAP Z-Fade (seconds test)", "seconds mean reversion", "5s/15s",
    "research_rapid.py (vwap_fade on 5s/15s) ; https://www.alirezamohseni.dev/blog/one-second-scalping-and-the-fees",
    [
        "Baseline: 100-bar rolling VWAP proxy (mean of closes) and its standard deviation on 5s/15s bars.",
        "Entry long: z-score below -3.0 and close turns up; short: z-score above +3.0 and close turns down.",
        "Stop: 2.0 ATR(14). Target: the 100-bar mean at the signal. Max hold: 20 bars.",
        "Uses the 15-second live preset. Fees on seconds bars usually exceed the edge; this is a research lead.",
        _RAPID_RISK_LINE,
    ],
    ["Short-term overreactions on seconds bars can revert to the local mean.",
     "Round-trip fees and spread dominate on 5s/15s bars: every realistic sweep lost after fees."],
    ["Rapid lead: far below the PF 2.5 gate. Sweep on BTC/ETH 5s/15s crypto bars after maker fees: 1,649 trades, "
     "22.8% win rate, -1.784R, PF 0.19 (train PF 0.20, test PF 0.17). Do not use real size."],
    status="rapid",
    default_params={"n": 100, "z": 3.0, "k": 2.0, "hold": 20},
    metrics={"trades": 1649, "win_rate": 22.8, "expectancy": -1.784, "profit_factor": 0.19, "total_r": -2941.8, "trades_per_day": 91.6},
    train={"trades": 1146, "profit_factor": 0.2},
    test={"trades": 503, "profit_factor": 0.17},
    positive_datasets_pct=0.0,
))


def get_strategy(mode: str) -> dict[str, Any] | None:
    base = STRATEGIES.get(mode)
    if base is None:
        return None
    out = dict(base)
    fam = _FAMILIES.get(mode) or {}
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

# The 13 public trader models (sweeps e/f/g, 2026-12-17). All 13 are selectable
# in Telegram with a preset. The five that passed the sweep are library modes;
# the eight that failed stay "lead" (warnings shown) but can be run by hand.
TRADER_MODES: tuple[str, ...] = (
    "powell_10am_po3",
    "powell_rejection_block",
    "doyle_supply_demand",
    "doyle_mmxm",
    "pb_patty_swing",
    "blake_mechanical_model",
    "aval_ote_session",
    "aval_ath_pullback",
    "mentfx_ici",
    "ntg_trendline_breakout",
    "ntg_50ema_trend",
    "jakeryann_range_reversion",
    "andre_diaz_imbalance",
)
TRADER_PASSED_MODES: tuple[str, ...] = tuple(m for m in TRADER_MODES if m in LIBRARY_MODES)
TRADER_LEAD_MODES: tuple[str, ...] = tuple(m for m in TRADER_MODES if m in LEAD_MODES)

# Rapid setups (research_rapid.py): all are research leads because none met the
# PF >= 2.5 / 500+ trade gate after real fees in train AND test.
RAPID_MODES: tuple[str, ...] = modes_with_status("rapid")
RAPID_PASSED_MODES: tuple[str, ...] = tuple(
    m for m in RAPID_MODES
    if (get_strategy(m) or {}).get("metrics", {}).get("profit_factor", 0) >= 2.5
    and (get_strategy(m) or {}).get("metrics", {}).get("trades", 0) >= 500
)
RAPID_LEAD_MODES: tuple[str, ...] = tuple(m for m in RAPID_MODES if m not in RAPID_PASSED_MODES)
