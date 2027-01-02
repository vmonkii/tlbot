"""You pick: the bot vets the user, picks the best settings and updates them daily.

The survey (Telegram buttons or typed answers) collects five answers:
  style           conservative | balanced | aggressive
  goal_pct        monthly profit goal, % of account balance
  max_loss_pct    total loss budget, % of account balance
  trades_per_day  daily cap on new trades
  balance         account balance in USD (for the dollar math)

The bot then ranks EVERY supported setup (research stats + the user's own
closed trades), picks the best fits for that style, and sets:
  setups, symbols, timeframes, risk % per trade, daily loss stop, daily
  profit stop, max trades a day, open slots and minimum R:R.

Once a day it reads recent high-impact news and the results since the plan
started, then cuts risk/trades or replaces losing setups when needed. Every
settings change is applied by the caller through
EngineManager.apply_settings_change, so the bot is off while settings change
and back on after.
"""
from __future__ import annotations

import json
import math
import os
import re
import time
from pathlib import Path
from typing import Any, Callable

from bot.brain import DEFAULT_ALLOUT_SYMBOLS, group_stats

STYLES = ("conservative", "balanced", "aggressive")
STYLE_LABEL = {"conservative": "Conservative", "balanced": "Balanced", "aggressive": "Aggressive"}
# Setups picked per style.
STYLE_PICKS = {"conservative": 2, "balanced": 3, "aggressive": 4}
# Minimum risk per trade for each style (% of equity). There is no ceiling: the
# plan sizes risk to reach the monthly goal and stops only at the loss budget
# (two full losses inside it) or the whole account (100%).
STYLE_RISK_FLOOR = {"conservative": 0.25, "balanced": 0.5, "aggressive": 1.0}
# Concurrent open markets.
STYLE_SLOTS = {"conservative": 2, "balanced": 3, "aggressive": 4}
STYLE_MIN_RR = {"conservative": 1.5, "balanced": 1.5, "aggressive": 1.3}

MIN_RISK = 0.1                 # absolute floor for risk per trade (%)
LOSS_BUDGET_MAX = 100.0        # you cannot lose more than the whole account (%)
LOSSES_IN_BUDGET = 2.0         # risk per trade may use up to half of the daily stop
TRADING_DAYS_PER_MONTH = 21.0

# Prop pass gate. The plan must hold at least a 95% modelled chance of hitting
# the target before the loss limit (fresh backtest outcomes), under Tradeify
# Select style rules so it also fits other futures/FX prop firms.
PASS_MIN = 95.0                # absolute minimum modelled pass chance (%)
PASS_COARSE = 95.5             # coarse-search bar so simulation noise stays above 95%
# Style goals for the survey fit. Actual rates are always reported, never forced.
STYLE_PASS_TARGET = {"conservative": 98.0, "balanced": 95.0, "aggressive": 95.0}
STYLE_DAYS_TARGET = {"conservative": 15.0, "balanced": 15.0, "aggressive": 5.0}
STYLE_DAYS_DIRECTION = {"conservative": "min", "balanced": "max", "aggressive": "max"}
FRESH_WINDOW_DAYS = 14         # live validation cells older than this are ignored
FRESH_MIN_TRADES = 20          # fresh replay sample needed before it replaces old stats
PASS_CONSISTENCY = 0.40        # best trading day <= 40% of the total profit (Tradeify Select eval)
PASS_MIN_DAYS = 3              # at least 3 trading days (Tradeify Select eval)
PASS_HORIZON_DAYS = 63         # trading days allowed to pass (Tradeify has no time limit)
PASS_LOCK_PCT = 0.2            # end-of-day trailing floor locks at start + 0.2% (Tradeify: +$100 on 50k)
PASS_MAX_PICKS = 8             # setups the pass fit may add if that makes the 95% pass faster
DAILY_LOSS_MAX = 10.0          # daily loss stop = half the loss budget, never more than 10%
# The goal the planner and the daily update always keep in view.
GOAL_TEXT = (
    "Maximise daily profit with a smooth equity curve: more up days than down days, "
    "win days bigger than loss days, and small loss days. No result is guaranteed."
)
DAILY_WIN_DAY_GOAL = 55.0      # at least this share of active trading days should be up days
DAILY_PAYOFF_GOAL = 1.2        # average up day should be larger than average loss day
DAILY_EVIDENCE_MIN_DAYS = 5    # live days needed before acting on the daily curve
DAILY_METRIC_KEYS = (
    "daily_score", "win_day_pct", "avg_win_day_pct", "avg_loss_day_pct",
    "payoff_ratio", "day_pf", "worst_day_pct", "p05_day_pct",
)
PROP_MIN_TRADES = 300          # fresh backtest sample a setup needs for the pass gate
PROP_WILD_WIN = 100.0          # R outliers above this make a setup unusable for prop sizing
PROP_WILD_LOSS = -50.0

FIELDS = ("style", "goal_pct", "max_loss_pct", "trades_per_day", "balance")
SURVEY: tuple[dict[str, Any], ...] = (
    {
        "key": "style",
        "text": "How do you want me to trade your account?",
        "hint": "Conservative = protect capital first, smaller risk. Balanced = steady growth. Aggressive = more trades and higher risk for a bigger target.",
        "choices": (("conservative", "🛡 Conservative"), ("balanced", "⚖️ Balanced"), ("aggressive", "🔥 Aggressive")),
    },
    {
        "key": "goal_pct",
        "text": "What % gain do you want per month?",
        "hint": "Type any number from 0.5 up — no upper limit (for example 12 or 200).",
        "choices": (("5", "+5% a month"), ("10", "+10% a month"), ("20", "+20% a month"), ("200", "🚀 +200% a month")),
    },
    {
        "key": "max_loss_pct",
        "text": "How much of your balance are you willing to lose in total?",
        "hint": "Type any number from 1 up — 100 = your whole account. If losses reach this, I stop trading.",
        "choices": (("5", "5%"), ("10", "10%"), ("20", "20%"), ("50", "50%")),
    },
    {
        "key": "trades_per_day",
        "text": "How many trades a day should I fire at most?",
        "hint": "Type a whole number from 1 to 50.",
        "choices": (("2", "1–2 a day"), ("5", "3–5 a day"), ("10", "6–10 a day")),
    },
    {
        "key": "balance",
        "text": "What is your account balance in USD?",
        "hint": "Type a number from 100 to 100000000 (for example 5000).",
        "choices": (("1000", "$1,000"), ("5000", "$5,000"), ("10000", "$10,000"), ("25000", "$25,000")),
    },
)

# goal_pct and max_loss_pct have no upper limit. The planner treats any loss
# budget above 100% as the whole account (you cannot lose more than that).
LIMITS: dict[str, tuple[float, float]] = {
    "goal_pct": (0.5, math.inf),
    "max_loss_pct": (1.0, math.inf),
    "trades_per_day": (1.0, 50.0),
    "balance": (100.0, 100_000_000.0),
}


# ------------------------------------------------------------------ survey ---

def question(field: str) -> dict[str, Any]:
    for q in SURVEY:
        if q["key"] == field:
            return q
    raise KeyError(field)


def next_field(answers: dict[str, Any]) -> str | None:
    for field in FIELDS:
        if answers.get(field) in (None, ""):
            return field
    return None


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(float(value)) else None
    text = str(value or "").strip().lower()
    for junk in ("$", ",", "%", "usd", " "):
        text = text.replace(junk, "")
    if not text:
        return None
    try:
        num = float(text)
    except ValueError:
        return None
    return num if math.isfinite(num) else None


def parse_answer(field: str, raw: Any) -> float | None:
    """Turn a button value or typed text into a clean answer. None = not valid."""
    if field not in FIELDS:
        return None
    text = str(raw or "").strip()
    if not text:
        return None
    if field == "style":
        low = text.lower()
        hits = [s for s in STYLES if s in low]
        return hits[0] if len(hits) == 1 else None
    cleaned = text.lower().replace("$", "").replace(",", "").replace("%", "").replace("usd", "").strip()
    parts = cleaned.split()
    token = parts[0] if parts else ""
    try:
        num = float(token)
    except ValueError:
        return None
    if not math.isfinite(num):
        return None
    lo, hi = LIMITS[field]
    if not lo <= num <= hi:
        return None
    if field == "trades_per_day":
        num = float(int(round(num)))
        if not lo <= num <= hi:
            return None
    return num


def normalize_profile(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("Survey answers are missing.")
    style_raw = str(raw.get("style") or "").strip().lower()
    style = next((s for s in STYLES if s in style_raw), "")
    if not style:
        raise ValueError("Style must be conservative, balanced or aggressive.")
    out: dict[str, Any] = {"style": style, "goal_period": "month"}
    for key in ("goal_pct", "max_loss_pct", "balance"):
        val = _number(raw.get(key))
        if val is None:
            raise ValueError(f"{key} is missing.")
        lo, hi = LIMITS[key]
        if not lo <= val <= hi:
            if math.isinf(hi):
                raise ValueError(f"{key} must be at least {lo:g}.")
            raise ValueError(f"{key} must be between {lo:g} and {hi:g}.")
        out[key] = round(val, 2)
    tpd = _number(raw.get("trades_per_day"))
    if tpd is None:
        raise ValueError("trades_per_day is missing.")
    tpd_i = int(round(tpd))
    if not 1 <= tpd_i <= 50:
        raise ValueError("trades_per_day must be between 1 and 50.")
    out["trades_per_day"] = tpd_i
    return out


def answers_line(answers: dict[str, Any]) -> str:
    bits: list[str] = []
    if answers.get("style"):
        bits.append(f"Style: {STYLE_LABEL.get(str(answers['style']), str(answers['style']))}")
    if answers.get("goal_pct") not in (None, ""):
        bits.append(f"Goal +{float(answers['goal_pct']):g}%/month")
    if answers.get("max_loss_pct") not in (None, ""):
        bits.append(f"Loss budget {float(answers['max_loss_pct']):g}%")
    if answers.get("trades_per_day") not in (None, ""):
        bits.append(f"Max {int(round(float(answers['trades_per_day'])))} trades/day")
    if answers.get("balance") not in (None, ""):
        bits.append(f"Balance ${float(answers['balance']):,.0f}")
    return " · ".join(bits) or "nothing yet"


# --------------------------------------------------------------- news check ---

WORLD_NEWS_QUERY = (
    '(FOMC OR "Fed decision" OR "rate decision" OR "CPI report" OR '
    '"jobs report" OR "market selloff") when:1d'
)
# Events that usually move price when they land.
WORLD_HIGH = (
    "fomc", "fed decision", "fed rate", "rate decision", "rate hike", "rate cut",
    "interest rate decision", "interest-rate decision", "holds rates", "rate pause",
    "cuts rates", "raises rates", "cpi", "inflation data", "jobs report", "nonfarm",
    "payrolls", "powell", "ecb decision", "boj decision", "central bank decision",
    "pce", "emergency rate", "market crash", "plunge", "selloff", "tumbles",
    "recession", "default",
)
# Wording that shows the event is here now or already moving price.
WORLD_ALERT = (
    "today", "tomorrow", "now", "just", "minutes", "hike", "hikes",
    "cuts rates", "raises rates", "holds rates", "rate cut", "rate hike",
    "plunge", "plunges", "crash", "crashes", "tumble", "tumbles", "deepens",
    "slides", "slumps", "surges", "soars", "emergency", "default", "beat",
    "beats", "miss", "misses", "released", "prints", "printed", "rises", "rises",
    "hits",
)
# Preview, forecast or opinion talk is not a trade trigger by itself.
WORLD_PREVIEW = (
    "ahead of", "preview", "forecast", "outlook", "what to expect", "expects",
    "week ahead", "next week", "filing deadline", "interview", "says", "opinion",
    "could", "might", "may", "warning", "watch", "poll", "estimate",
)
WORLD_NOW = (
    "today", "tomorrow", "now", "just", "minutes", "live now", "out now",
    "this morning", "this afternoon", "this evening",
)
_WORLD_CACHE: dict[str, Any] = {}


def day_key(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(time.time() if ts is None else ts))


def _has_word(low: str, words: tuple[str, ...]) -> bool:
    """Whole-word match so small words like 'may' do not match inside other words."""
    return any(re.search(r"\b" + re.escape(w) + r"\b", low) for w in words)


def _world_hot(title: str) -> bool:
    """True only for a market-moving event that is due today or already moving price.

    A forecast, preview, interview or opinion piece about an event is not a trigger.
    """
    low = title.lower()
    if not _has_word(low, WORLD_HIGH):
        return False
    if _has_word(low, WORLD_PREVIEW) and not _has_word(low, WORLD_NOW):
        return False
    return _has_word(low, WORLD_ALERT)


def classify_world(titles: list[str]) -> dict[str, Any]:
    """Turn recent headlines into a simple news-risk level."""
    clean = [str(t or "").strip() for t in titles if str(t or "").strip()]
    hits: list[str] = []
    for title in clean:
        if _world_hot(title):
            hits.append(title[:140])
    if not clean:
        return {"level": "unknown", "headlines": [], "note": "news check unavailable"}
    if hits:
        return {"level": "high", "headlines": hits[:3], "note": "high-impact news in the last day"}
    return {"level": "calm", "headlines": clean[:2], "note": "no high-impact news found"}


def world_risk(now: float | None = None, fetch: Callable[..., Any] | None = None,
               *, use_cache: bool = True) -> dict[str, Any]:
    """Recent high-impact news level: calm / high / unknown. Never raises."""
    day = day_key(now)
    if fetch is None and use_cache and _WORLD_CACHE.get("day") == day:
        cached = _WORLD_CACHE.get("risk")
        if isinstance(cached, dict):
            return dict(cached)
    titles: list[str] = []
    default_fetch = fetch is None
    try:
        if default_fetch:
            from bot import websearch
            fetch = websearch.google_news_rss
        items = fetch(WORLD_NEWS_QUERY, limit=8) or []
        titles = [str(it.get("title") or "") for it in items if isinstance(it, dict)]
    except Exception:  # noqa: BLE001 - a news check must never stop the plan
        titles = []
    risk = classify_world(titles)
    if default_fetch and use_cache:
        _WORLD_CACHE.update({"day": day, "risk": dict(risk)})
    return risk


# --------------------------------------------------------------- strategies ---

def _live_rows(brain: Any, user_id: int) -> list[dict[str, Any]]:
    """AllOut closed trades: real account fills when present, else simulated."""
    rows = [r for r in brain.trades(user_id) if r.get("allout")]
    real = [r for r in rows if r.get("executed")]
    return real if real else [r for r in rows if not r.get("executed")]


def _mode_stats(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    by: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        by.setdefault(str(r.get("mode") or ""), []).append(r)
    return {m: group_stats(v) for m, v in by.items() if m}


def _live_bad(st: dict[str, Any] | None) -> bool:
    """A setup that lost money on enough real closed trades is dropped."""
    return bool(st and st.get("n", 0) >= 15 and float(st.get("exp_r") or 0.0) < -0.1)


def _load_prop_data() -> dict[str, Any]:
    """Fresh prop backtest per setup (data/prop_backtest.json). Empty dict if missing."""
    try:
        raw = json.loads((Path(__file__).resolve().parent.parent / "data" / "prop_backtest.json").read_text(encoding="utf-8"))
        modes = raw.get("modes") if isinstance(raw, dict) else None
        return modes if isinstance(modes, dict) else {}
    except Exception:  # noqa: BLE001 - a missing file just disables the fresh prop data
        return {}


PROP_DATA: dict[str, Any] = _load_prop_data()


def _live_backtest_path() -> Path:
    base = Path(os.getenv("STORAGE_PATH", "./data/bot.db")).parent
    return base / "live_backtest.json"


def fresh_prop_modes(now: float | None = None) -> dict[str, dict[str, Any]]:
    """Latest real-bar replay outcomes per setup, combined across markets."""
    now_ts = float(time.time() if now is None else now)
    try:
        raw = json.loads(_live_backtest_path().read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}
    users = raw.get("users") if isinstance(raw, dict) else None
    if not isinstance(users, dict):
        return {}
    latest: dict[tuple[str, str, int], dict[str, Any]] = {}
    cutoff = now_ts - FRESH_WINDOW_DAYS * 86400.0
    for user in users.values():
        if not isinstance(user, dict):
            continue
        cells = user.get("cells") if isinstance(user.get("cells"), dict) else {}
        for cell in cells.values():
            if not isinstance(cell, dict):
                continue
            mode = str(cell.get("mode") or "")
            n = int(cell.get("n") or 0)
            checked = float(cell.get("checked_at") or 0.0)
            qs = [float(x) for x in (cell.get("qs") or []) if isinstance(x, (int, float))]
            if not mode or n <= 0 or checked < cutoff or not qs:
                continue
            key = (mode, str(cell.get("symbol") or "").upper(), int(cell.get("tf") or 0))
            if key not in latest or checked > float(latest[key].get("checked_at") or 0.0):
                latest[key] = cell
    grouped: dict[str, list[dict[str, Any]]] = {}
    for (mode, _symbol, _tf), cell in latest.items():
        grouped.setdefault(mode, []).append(cell)
    out: dict[str, dict[str, Any]] = {}
    for mode, cells in grouped.items():
        n_sum = sum(int(c.get("n") or 0) for c in cells)
        if n_sum <= 0:
            continue
        qs: list[float] = []
        path: list[dict[str, float]] = []
        for c in cells:
            qs.extend(round(float(x), 4) for x in (c.get("qs") or []) if isinstance(x, (int, float)))
            for p in c.get("trade_path") or []:
                if isinstance(p, dict) and isinstance(p.get("r"), (int, float)):
                    path.append({"t": float(p.get("t") or 0.0), "r": float(p["r"])})
        if not qs:
            continue
        def wavg(key: str) -> float:
            total = 0.0
            for c in cells:
                try:
                    total += float(c.get(key) or 0.0) * int(c.get("n") or 0)
                except (TypeError, ValueError):
                    pass
            return total / n_sum
        win_rates = []
        for c in cells:
            try:
                wr = float(c.get("win_rate") or 0.0)
                if wr <= 1.0:
                    wr *= 100.0
                win_rates.append(wr * int(c.get("n") or 0))
            except (TypeError, ValueError):
                pass
        path.sort(key=lambda x: x["t"])
        cell_sources = {str(c.get("data_source") or "") for c in cells}
        cell_sources.discard("")
        if cell_sources and all(s.startswith("broker candles") for s in cell_sources):
            source_label = "broker candles + live broker spread"
        elif cell_sources:
            source_label = "live real-bar replay (broker + public)"
        else:
            source_label = "live real-bar replay"
        out[mode] = {
            "trades": n_sum,
            "win_rate": round(sum(win_rates) / n_sum, 2) if win_rates else 0.0,
            "expectancy": round(wavg("exp_r"), 4),
            "profit_factor": round(wavg("profit_factor"), 3),
            "avg_win": round(wavg("avg_win_r"), 4),
            "avg_loss": round(wavg("avg_loss_r"), 4),
            "max_win_r": round(max((float(c.get("max_win_r") or 0.0) for c in cells), default=0.0), 3),
            "min_loss_r": round(min((float(c.get("min_loss_r") or 0.0) for c in cells), default=0.0), 3),
            "qs": qs,
            "path": path[-180:],
            "first_t": min((float(c.get("window_start") or 0.0) for c in cells), default=0.0),
            "last_t": max((float(c.get("window_end") or 0.0) for c in cells), default=0.0),
            "updated_at": max((float(c.get("checked_at") or 0.0) for c in cells), default=0.0),
            "markets": len(cells),
            "fresh": True,
            "source": source_label,
            "data_sources": sorted(cell_sources),
        }
    return out


def current_prop_data(now: float | None = None) -> dict[str, dict[str, Any]]:
    """Historical backtest rows with newer live replay data replacing stale rows."""
    base = PROP_DATA if PROP_DATA else _load_prop_data()
    out: dict[str, dict[str, Any]] = {m: dict(v) for m, v in base.items() if isinstance(v, dict)}
    for mode, info in fresh_prop_modes(now).items():
        if int(info.get("trades") or 0) < FRESH_MIN_TRADES or not info.get("qs"):
            continue
        merged = dict(out.get(mode) or {})
        merged.update(info)
        out[mode] = merged
    return out


def _load_daily_evidence() -> dict[str, Any]:
    """Old-price daily-curve evidence (data/daily_consistency.json)."""
    try:
        raw = json.loads((Path(__file__).resolve().parent.parent / "data" / "daily_consistency.json")
                         .read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:  # noqa: BLE001 - missing file just disables the evidence display
        return {}


DAILY_EVIDENCE: dict[str, Any] = _load_daily_evidence()


def _candidates(live_stats: dict[str, dict[str, Any]], prev_setups: list[str],
                prop_data: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Every supported setup that has honest research or proven live results."""
    from bot import desk_strategies as ds
    from bot.models import SUPPORTED_STRATEGY_MODES

    if prop_data is None:
        if not PROP_DATA:
            PROP_DATA.update(_load_prop_data())
        prop_data = PROP_DATA
    out: list[dict[str, Any]] = []
    for mode in sorted(SUPPORTED_STRATEGY_MODES):
        info = ds.get_strategy(mode) or {}
        m = info.get("metrics") or {}
        try:
            pf = float(m.get("profit_factor") or 0.0)
            exp_r = float(m.get("expectancy") or 0.0)
            n = int(float(m.get("trades") or 0))
            train_pf = float((info.get("train") or {}).get("profit_factor") or 0.0)
            test_pf = float((info.get("test") or {}).get("profit_factor") or 0.0)
            pos = float(info.get("positive_datasets_pct") or 0.0)
        except (TypeError, ValueError):
            pf = exp_r = train_pf = test_pf = pos = 0.0
            n = 0
        st = live_stats.get(mode)
        live_n = int(st["n"]) if st else 0
        live_exp = float(st["exp_r"]) if st else 0.0
        researched = n >= 50 and pf > 1.0 and exp_r > 0.0
        live_proven = live_n >= 20 and live_exp > 0.10
        prop = prop_data.get(mode) if isinstance(prop_data, dict) else None
        fresh_ok = (isinstance(prop, dict) and bool(prop.get("fresh"))
                    and int(prop.get("trades") or 0) >= FRESH_MIN_TRADES
                    and float(prop.get("expectancy") or 0.0) > 0.0)
        if not (researched or live_proven or fresh_ok):
            continue
        mode_daily = (DAILY_EVIDENCE.get("mode_daily") or {}).get(mode) if isinstance(DAILY_EVIDENCE, dict) else None
        out.append({
            "mode": mode,
            "title": str(info.get("title") or mode),
            "status": str(info.get("status") or ""),
            "tf": int(ds.MODE_TIMEFRAMES.get(mode) or 300),
            "pf": pf, "exp_r": exp_r, "n": n,
            "train_pf": train_pf, "test_pf": test_pf, "pos": pos,
            "wr": float(m.get("win_rate") or 0.0) / 100.0,
            "avg_win": float(m.get("avg_win") or 0.0),
            "avg_loss": float(m.get("avg_loss") or 0.0),
            "prop": prop if isinstance(prop, dict) else None,
            "daily_evidence": mode_daily if isinstance(mode_daily, dict) else None,
            "tuned": bool(info.get("tuned")),
            "prev": mode in prev_setups,
        })
    return out


def _score(c: dict[str, Any], style: str, live: dict[str, Any] | None) -> float:
    """Higher = better fit for the style. Robustness matters more than one big number."""
    n = int(c.get("n") or 0)
    pf = float(c.get("pf") or 0.0)
    train_pf = float(c.get("train_pf") or 0.0)
    test_pf = float(c.get("test_pf") or 0.0)
    exp_r = float(c.get("exp_r") or 0.0)
    pos = float(c.get("pos") or 0.0)
    tf = int(c.get("tf") or 300)
    score = 0.0
    robust = 0.0
    if n >= 50 and pf > 0.0:
        pf_c = min(pf, 4.0)
        robust = min(pf, train_pf if train_pf > 0 else pf, test_pf if test_pf > 0 else pf, 4.0)
        exp_c = min(max(exp_r, -0.5), 0.8)
        sample = min(1.0, (n / 600.0) ** 0.5)
        pos_frac = (pos / 100.0) if pos > 0 else 0.5
        score = (0.45 * pf_c + 0.35 * robust + 0.9 * max(exp_c, 0.0)) * sample * (0.7 + 0.3 * pos_frac)
        if exp_c <= 0.0:
            score -= 0.4
    # Out-of-sample weak spots (train or test PF under 1.0) lower the score.
    if train_pf > 0.0 and test_pf > 0.0 and min(train_pf, test_pf) < 1.0:
        score *= 0.55
    # Tuned modes were selected on the same data that produced their headline
    # PF, so they get no bonus here. Fresh prop data and train/test balance
    # carry the ranking instead.
    if style == "conservative":
        score += 0.15 * robust
        if tf >= 900:
            score += 0.08
    elif style == "aggressive":
        if tf <= 300:
            score += 0.10
        elif tf >= 3600:
            score -= 0.08
    if live and int(live.get("n") or 0) >= 8:
        be = max(-0.6, min(0.6, float(live.get("exp_r") or 0.0)))
        weight = min(1.0, float(live.get("n") or 0) / 25.0)
        score += 0.6 * be * weight
        if int(live.get("n") or 0) >= 15 and float(live.get("exp_r") or 0.0) < -0.1:
            score -= 1.2
    ev = c.get("daily_evidence") if isinstance(c.get("daily_evidence"), dict) else {}
    if ev:
        try:
            wd = max(0.0, min(100.0, float(ev.get("win_day_pct") or 0.0)))
            dpf = max(0.0, float(ev.get("day_pf") or 0.0))
            score += 0.12 * (wd / 100.0) + 0.06 * min(1.0, dpf / 2.0)
        except (TypeError, ValueError):
            pass
    if c.get("prev"):
        score += 0.10
    return round(score, 4)


# ------------------------------------------------------------------- maths ---

def _trade_rate(n_picks: int, trades_per_day: int) -> float:
    """Trades a day the plan can realistically fire: the cap, or 1.2 per picked setup."""
    return min(float(max(1, int(trades_per_day))), max(1.0, 1.2 * max(1, n_picks)))


def _monthly_estimate(risk_pct: float, avg_exp_r: float, n_picks: int, trades_per_day: int) -> float:
    """Compounded monthly % estimate, discounted 40% for missed fills and slippage. Not a promise."""
    exp_r = min(max(float(avg_exp_r), 0.0), 0.5)
    n = _trade_rate(n_picks, trades_per_day) * TRADING_DAYS_PER_MONTH * 0.6
    try:
        growth = (1.0 + exp_r * float(risk_pct) / 100.0) ** n - 1.0
    except OverflowError:
        growth = 1000.0
    return round(max(0.0, min(growth * 100.0, 100_000.0)), 1)


# Dataset prefixes from the real-price backtest mapped to the broker symbols the
# scanner can trade. Used so the survey selects markets that the picked setups
# were actually tested on.
_DATASET_MARKETS: dict[str, str] = {
    "ES_F": "SPX500", "NQ_F": "NAS100", "YM_F": "US30", "RTY_F": "US30",
    "GC_F": "XAUUSD",
    "EURUSD_X": "EURUSD", "6E_F": "EURUSD",
    "GBPUSD_X": "GBPUSD", "6B_F": "GBPUSD",
    "USDJPY_X": "USDJPY", "6J_F": "USDJPY",
    "BTCUSDT": "BTCUSD", "ETHUSDT": "ETHUSD", "SOLUSDT": "SOLUSD",
}
_SYMBOL_CAP = {"conservative": 6, "balanced": 8, "aggressive": 10}


def _best_symbols(picks: list[dict[str, Any]], current: Any, style: str) -> list[str]:
    """Markets tested for the picked setups, capped by style (max 10)."""
    from bot import desk_strategies as ds
    scores: dict[str, float] = {s: 0.0 for s in DEFAULT_ALLOUT_SYMBOLS}
    any_map = False
    for c in picks:
        info = ds.get_strategy(str(c.get("mode") or "")) or {}
        mega = info.get("mega_backtest") or {}
        mapped: set[str] = set()
        for name in mega.get("datasets_used") or []:
            base = str(name).rsplit("_", 1)[0]
            sym = _DATASET_MARKETS.get(base)
            if sym in scores:
                mapped.add(sym)
        if mapped:
            any_map = True
            for sym in mapped:
                scores[sym] += 1.0
    cap = max(1, min(len(DEFAULT_ALLOUT_SYMBOLS), int(_SYMBOL_CAP.get(style, len(DEFAULT_ALLOUT_SYMBOLS)))))
    if not any_map:
        chosen = [s for s in (current or []) if s in scores]
        return (chosen or list(DEFAULT_ALLOUT_SYMBOLS))[:cap]
    ranked = sorted((s for s in scores if scores[s] > 0),
                    key=lambda s: (-scores[s], DEFAULT_ALLOUT_SYMBOLS.index(s)))
    return (ranked or list(DEFAULT_ALLOUT_SYMBOLS))[:cap]


def _risk_for_goal(goal_pct: float, avg_exp_r: float, n_picks: int, trades_per_day: int) -> float:
    """Risk per trade (% of equity) that compounds to the monthly goal after the same discount."""
    exp_r = min(max(float(avg_exp_r), 0.0), 0.5)
    n = _trade_rate(n_picks, trades_per_day) * TRADING_DAYS_PER_MONTH * 0.6
    if exp_r <= 0 or n <= 0:
        return MIN_RISK
    f = ((1.0 + max(float(goal_pct), 0.0) / 100.0) ** (1.0 / n) - 1.0) / exp_r
    return 100.0 * f


# ------------------------------------------------------------ prop pass gate ---

def _prop_ok(c: dict[str, Any]) -> bool:
    """True when the fresh prop backtest shows a positive, non-wild edge for this setup."""
    p = c.get("prop")
    if not isinstance(p, dict):
        return False
    try:
        min_trades = FRESH_MIN_TRADES if p.get("fresh") else PROP_MIN_TRADES
        return (int(p.get("trades") or 0) >= min_trades
                and float(p.get("expectancy") or 0.0) > 0.0
                and float(p.get("max_win_r") or 0.0) <= PROP_WILD_WIN
                and float(p.get("min_loss_r") or 0.0) >= PROP_WILD_LOSS
                and bool(p.get("qs")))
    except (TypeError, ValueError):
        return False


def _synth_qs(c: dict[str, Any]) -> list[float]:
    """Two-point R sample from research stats, used only when prop_backtest.json is missing."""
    try:
        wr = min(max(float(c.get("wr") or 0.0), 0.0), 1.0)
        aw = float(c.get("avg_win") or 0.0)
        al = float(c.get("avg_loss") or 0.0)
    except (TypeError, ValueError):
        return []
    if wr <= 0 or aw <= 0 or al >= 0:
        return []
    wins = min(7, max(1, int(round(wr * 10))))
    return [aw] * wins + [al] * (10 - wins)


def _prop_pool(picks: list[dict[str, Any]]) -> list[float]:
    """Equal-weight R outcomes for the picked setups (16 quantiles each)."""
    vals: list[float] = []
    for c in picks:
        p = c.get("prop") if isinstance(c.get("prop"), dict) else {}
        src = p.get("qs") or _synth_qs(c)
        for x in src:
            try:
                v = float(x)
            except (TypeError, ValueError):
                continue
            if math.isfinite(v):
                vals.append(v)
    return vals


def _day_trades(n_picks: int, trades_per_day: int) -> int:
    """Whole trades a day the pass simulation uses: the realistic plan pace."""
    return max(1, int(math.floor(_trade_rate(n_picks, trades_per_day) + 0.5)))


def _pass_sim(pool: list[float], risk_pct: float, goal_pct: float, max_loss_pct: float,
              daily_loss_pct: float, n_day: int, *, trials: int = 2000, seed: int = 11,
              horizon: int = PASS_HORIZON_DAYS) -> dict[str, Any]:
    """Prop-account simulation from the backtest trade outcomes.

    Rules modelled: target +goal_pct on the account; max loss = trailing end-of-day
    drawdown of max_loss_pct from the peak, never below start - max_loss_pct, locked
    at +PASS_LOCK_PCT (Tradeify Select style); a day stops when its loss reaches
    daily_loss_pct; the pass needs PASS_MIN_DAYS trading days and the best day at
    most PASS_CONSISTENCY of the total profit; horizon trading days max.
    """
    vals: list[float] = []
    for x in pool:
        try:
            v = float(x)
        except (TypeError, ValueError):
            continue
        if math.isfinite(v):
            vals.append(v)
    if not vals or risk_pct <= 0 or goal_pct <= 0 or max_loss_pct <= 0 or n_day <= 0:
        out = {"pass": 0.0, "fail": 0.0, "timeout": 100.0, "days": None,
               **{k: 0.0 for k in DAILY_METRIC_KEYS}}
        return out
    import numpy as np
    p = np.asarray(vals, dtype=float)
    rng = np.random.default_rng(seed)
    eq = np.full(trials, 100.0)
    peak = eq.copy()
    passed = np.zeros(trials, dtype=bool)
    failed = np.zeros(trials, dtype=bool)
    pday = np.full(trials, -1, dtype=int)
    horizon_i = int(horizon)
    daily_ret = np.zeros((trials, horizon_i), dtype=float)
    active_day = np.zeros((trials, horizon_i), dtype=bool)
    tgt = 100.0 * (1.0 + goal_pct / 100.0)
    floor0 = 100.0 * (1.0 - max_loss_pct / 100.0)
    locklvl = 100.0 + PASS_LOCK_PCT
    step = risk_pct / 100.0
    for d in range(1, horizon_i + 1):
        act = ~(passed | failed)
        if not act.any():
            break
        active_day[act, d - 1] = True
        dstart = eq.copy()
        best_day = np.zeros(trials)
        paused = np.zeros(trials, dtype=bool)
        for _ in range(int(n_day)):
            act2 = act & ~paused
            if not act2.any():
                break
            rr = p[rng.integers(0, len(p), trials)]
            eq = np.where(act2, eq * (1.0 + step * rr), eq)
            best_day = np.where(act2, np.maximum(best_day, eq - dstart), best_day)
            win = act2 & (eq >= tgt) & (d >= PASS_MIN_DAYS)
            if PASS_CONSISTENCY is not None:
                win &= best_day <= PASS_CONSISTENCY * (eq - 100.0) + 1e-9
            pday[win & (pday < 0)] = d
            passed |= win
            fl = np.clip(peak - max_loss_pct, floor0, locklvl)
            failed |= act2 & ~passed & (eq <= fl + 1e-12)
            paused |= act2 & ~passed & ~failed & (eq <= dstart * (1.0 - daily_loss_pct / 100.0) + 1e-12)
        peak = np.where(~(passed | failed), np.maximum(peak, eq), peak)
        if d - 1 < horizon_i:
            daily_ret[act, d - 1] = eq[act] / dstart[act] - 1.0
    succ = float(passed.mean() * 100.0)
    fail = float(failed.mean() * 100.0)
    metrics = _daily_stats(daily_ret[active_day], float(daily_loss_pct))
    return {
        "pass": round(succ, 1),
        "fail": round(fail, 1),
        "timeout": round(max(0.0, 100.0 - succ - fail), 1),
        "days": (float(np.median(pday[passed])) if passed.any() else None),
        **metrics,
    }


def _daily_stats(day_returns: Any, daily_loss_pct: float) -> dict[str, Any]:
    """Summary of daily equity changes from a list/array of trading-day returns (fractions)."""
    import numpy as np
    vals = np.asarray(day_returns, dtype=float)
    vals = vals[np.isfinite(vals)]
    if vals.size == 0:
        return {k: 0.0 for k in DAILY_METRIC_KEYS}
    wins = vals > 1e-12
    losses = vals < -1e-12
    flats = ~(wins | losses)
    n = float(vals.size)
    win_day_pct = 100.0 * float(wins.sum()) / n
    flat_day_pct = 100.0 * float(flats.sum()) / n
    avg_win = float(vals[wins].mean()) * 100.0 if wins.any() else 0.0
    avg_loss = float(vals[losses].mean()) * 100.0 if losses.any() else 0.0
    payoff = (avg_win / abs(avg_loss)) if avg_win > 0 and avg_loss < 0 else (3.0 if avg_win > 0 else 0.0)
    gross_win = float(vals[wins].sum())
    gross_loss = float(-vals[losses].sum())
    day_pf = (gross_win / gross_loss) if gross_loss > 0 else (9.0 if gross_win > 0 else 0.0)
    worst_day = float(vals.min()) * 100.0
    p05_day = float(np.percentile(vals, 5)) * 100.0
    # Score 0..1: reward up-day frequency, win/loss day payoff, day profit
    # factor and keeping the worst days small against the daily loss stop.
    loss_room = max(float(daily_loss_pct), 1e-9)
    score = (
        0.40 * min(1.0, win_day_pct / 100.0)
        + 0.30 * min(1.0, payoff / max(DAILY_PAYOFF_GOAL * 1.5, 1e-9))
        + 0.20 * min(1.0, day_pf / 2.0)
        + 0.10 * (1.0 - min(1.0, abs(p05_day) / loss_room))
    )
    return {
        "daily_score": round(float(score), 4),
        "win_day_pct": round(win_day_pct, 1),
        "avg_win_day_pct": round(avg_win, 3),
        "avg_loss_day_pct": round(avg_loss, 3),
        "payoff_ratio": round(float(payoff), 3),
        "day_pf": round(float(day_pf), 3),
        "worst_day_pct": round(worst_day, 3),
        "p05_day_pct": round(p05_day, 3),
        "flat_day_pct": round(flat_day_pct, 1),
    }


def _risk_grid(cap: float, coarse: bool = False) -> list[float]:
    """Risk per trade values to try, from MIN_RISK up to the cap."""
    if coarse:
        vals = [0.1, 0.15, 0.2, 0.25, 0.3, 0.35, 0.4, 0.45, 0.5, 0.6, 0.75, 1.0, 1.25, 1.5, 2.0, 2.5]
        return [v for v in vals if v <= cap + 1e-9] or [round(max(MIN_RISK, cap), 2)]
    out: list[float] = []
    r = MIN_RISK
    while r <= cap + 1e-9 and len(out) < 80:
        out.append(round(r, 2))
        r = round(r + (0.05 if r < 0.999 else 0.25), 2)
    return out or [round(max(MIN_RISK, cap), 2)]


def _greedy_pass_picks(eligible: list[dict[str, Any]], k: int, n_day: int, goal: float,
                       max_loss: float, daily_loss: float, risk: float, *,
                       trials: int = 200, seed: int = 11) -> list[dict[str, Any]]:
    """Greedy: add the setup that lifts the modelled pass chance the most."""
    scored: list[tuple[float, float, str, dict[str, Any]]] = []
    for c in eligible:
        s = _pass_sim(_prop_pool([c]), risk, goal, max_loss, daily_loss, n_day, trials=trials, seed=seed)
        try:
            exp = float((c.get("prop") or {}).get("expectancy") or 0.0)
        except (TypeError, ValueError):
            exp = 0.0
        scored.append((float(s["pass"]), float(s.get("daily_score") or 0.0), exp, str(c.get("mode")), c))
    scored.sort(key=lambda x: (-x[0], -x[1], -x[2], x[3]))
    shortlist = [x[4] for x in scored[: min(len(scored), k + 2)]]
    chosen: list[dict[str, Any]] = []
    for _ in range(min(k, len(shortlist))):
        best: tuple[tuple[float, float, float, str], dict[str, Any]] | None = None
        for c in shortlist:
            if c in chosen:
                continue
            s = _pass_sim(_prop_pool(chosen + [c]), risk, goal, max_loss, daily_loss, n_day, trials=trials, seed=seed)
            try:
                exp = float((c.get("prop") or {}).get("expectancy") or 0.0)
            except (TypeError, ValueError):
                exp = 0.0
            key = (float(s["pass"]), float(s.get("daily_score") or 0.0), exp, str(c.get("mode")))
            if best is None or key > best[0]:
                best = (key, c)
        if best is None:
            break
        chosen.append(best[1])
    return chosen


def _pass_risk_scan(picks: list[dict[str, Any]], n_day: int, goal: float, max_loss: float,
                    daily_loss: float, cap: float, *, trials: int = 600, seed: int = 11,
                    coarse: bool = False) -> list[tuple[float, dict[str, Any]]]:
    pool = _prop_pool(picks)
    return [(r, _pass_sim(pool, r, goal, max_loss, daily_loss, n_day, trials=trials, seed=seed))
            for r in _risk_grid(cap, coarse=coarse)]


_PASS_FIT_CACHE: dict[Any, dict[str, Any]] = {}


def _fit_pass_k(eligible: list[dict[str, Any]], k: int, tpd: int, goal: float,
                max_loss: float, daily_loss: float, *, style: str = "balanced") -> dict[str, Any]:
    """Fit one setup count k: greedy picks, highest safe risk, goal bisection."""
    pass_target = max(PASS_MIN, float(STYLE_PASS_TARGET.get(style, PASS_MIN)))
    pass_bar = min(99.5, pass_target + 0.5)
    n_day = _day_trades(k, tpd)
    cap = max(MIN_RISK, min(max_loss / LOSSES_IN_BUDGET, daily_loss / LOSSES_IN_BUDGET))
    risk_ref = min(cap, 0.3)
    picks: list[dict[str, Any]] = []
    scan: list[tuple[float, dict[str, Any]]] = []
    best_fit: tuple[list[dict[str, Any]], float, dict[str, Any]] | None = None
    for round_ in range(2):
        picks = _greedy_pass_picks(eligible, k, n_day, goal, max_loss, daily_loss, risk_ref)
        if not picks:
            break
        pool = _prop_pool(picks)
        scan = _pass_risk_scan(picks, n_day, goal, max_loss, daily_loss, cap, trials=400, coarse=True)
        good = sorted([r for r, s in scan if s["pass"] >= pass_bar], reverse=True)
        verified: tuple[float, dict[str, Any]] | None = None
        for r in good:
            f = _pass_sim(pool, r, goal, max_loss, daily_loss, n_day, trials=3000)
            if f["pass"] >= pass_bar:
                verified = (r, f)
                break
        if verified is not None:
            best_fit = (picks, verified[0], verified[1])
            if round_ == 1 or abs(verified[0] - risk_ref) < 1e-9:
                break
            risk_ref = verified[0]          # re-fit the setups at the chosen risk
        else:
            if round_ == 1:
                break
            risk_ref = max(scan, key=lambda x: (x[1]["pass"], x[0]))[0]
    safe_goal = float(goal)
    if best_fit is not None:
        picks, risk_ref, final = best_fit
    elif not picks:
        return {"picks": [], "risk": MIN_RISK, "pass": 0.0, "fail": 0.0, "days": None,
                "goal": round(float(goal), 2), "goal_requested": float(goal), "pick_modes": [],
                "style": style, "pass_target": pass_target,
                "days_target": float(STYLE_DAYS_TARGET.get(style, 15.0)),
                "days_direction": STYLE_DAYS_DIRECTION.get(style, "max"),
                **{k: 0.0 for k in DAILY_METRIC_KEYS}}
    else:
        # The requested goal cannot hold 95%: lower the target to the highest
        # goal that does, with these setups.
        pool = _prop_pool(picks)
        best: tuple[float, float, dict[str, Any]] | None = None
        lo, hi = 0.5, float(goal)
        for _ in range(8):
            mid = round((lo + hi) / 2.0, 2)
            sc = _pass_risk_scan(picks, n_day, mid, max_loss, daily_loss, cap, trials=400, coarse=True)
            good = sorted([r for r, s in sc if s["pass"] >= pass_bar], reverse=True)
            got: tuple[float, dict[str, Any]] | None = None
            for r in good[:3]:
                ff = _pass_sim(pool, r, mid, max_loss, daily_loss, n_day, trials=2000)
                if ff["pass"] >= pass_bar:
                    got = (r, ff)
                    break
            if got is not None:
                best = (mid, got[0], got[1])
                lo = mid
            else:
                hi = mid
        if best is not None:
            safe_goal, risk_ref, final = best
        else:
            risk_ref = max(scan, key=lambda x: (x[1]["pass"], x[0]))[0]
            final = _pass_sim(pool, risk_ref, 0.5, max_loss, daily_loss, n_day, trials=3000)
            safe_goal = 0.5
    return {"picks": picks, "risk": float(risk_ref), "pass": float(final["pass"]),
            "fail": float(final.get("fail") or 0.0), "days": final.get("days"),
            "goal": round(float(safe_goal), 2), "goal_requested": float(goal),
            "pick_modes": [str(c.get("mode")) for c in picks],
            "style": style, "pass_target": pass_target,
            "days_target": float(STYLE_DAYS_TARGET.get(style, 15.0)),
            "days_direction": STYLE_DAYS_DIRECTION.get(style, "max"),
            **{k: final.get(k, 0.0) for k in DAILY_METRIC_KEYS}}


def _fit_pass(eligible: list[dict[str, Any]], k: int, tpd: int, goal: float,
              max_loss: float, daily_loss: float, *, style: str = "balanced") -> dict[str, Any]:
    """Pick setups and risk so the modelled pass chance meets the style target.

    Conservative aims for the highest pass chance with a slower median. Balanced
    aims for a high pass chance in under 15 trading days. Aggressive keeps the
    high pass floor and prefers the fastest path, aiming for under 5 days.
    Actual simulated rates are always returned; no result is guaranteed.
    """
    prop_sig = tuple(sorted(
        (str(c.get("mode")),
         int((c.get("prop") or {}).get("trades") or 0),
         round(float((c.get("prop") or {}).get("expectancy") or 0.0), 4),
         round(float((c.get("prop") or {}).get("updated_at") or 0.0), 0))
        for c in eligible))
    key = (prop_sig, int(k), int(tpd), round(float(goal), 4),
           round(float(max_loss), 4), round(float(daily_loss), 4), str(style))
    cached = _PASS_FIT_CACHE.get(key)
    if cached is not None:
        order = {m: i for i, m in enumerate(cached["pick_modes"])}
        picks = sorted([c for c in eligible if str(c.get("mode")) in order],
                       key=lambda c: order[str(c.get("mode"))])
        return {**cached, "picks": picks}
    kmax = min(len(eligible), max(int(k), PASS_MAX_PICKS))
    ks = sorted({int(k), min(int(k) + 2, kmax), min(int(k) + 4, kmax)})
    fits: list[dict[str, Any]] = []
    for kk in ks:
        f = _fit_pass_k(eligible, kk, tpd, goal, max_loss, daily_loss, style=style)
        if f.get("picks"):
            fits.append(f)
    if not fits:
        fit = _fit_pass_k(eligible, k, tpd, goal, max_loss, daily_loss, style=style)
    else:
        req = float(goal)
        target = max(PASS_MIN, float(STYLE_PASS_TARGET.get(style, PASS_MIN)))
        dgoal = float(STYLE_DAYS_TARGET.get(style, 15.0))
        direction = STYLE_DAYS_DIRECTION.get(style, "max")

        def rank(f: dict[str, Any]) -> tuple[float, ...]:
            days = f.get("days")
            pass_ok = 1.0 if float(f.get("pass") or 0.0) >= target - 0.05 else 0.0
            goal_ok = 1.0 if float(f.get("goal") or 0.0) >= req - 0.01 else 0.0
            if direction == "min":
                days_ok = 1.0 if days is not None and float(days) >= dgoal - 0.05 else 0.0
                days_pref = -abs(float(days) - dgoal) if days is not None else -999.0
            else:
                days_ok = 1.0 if days is not None and float(days) <= dgoal + 0.05 else 0.0
                days_pref = -float(days) if days is not None else -999.0
            daily_ok = 1.0 if float(f.get("win_day_pct") or 0.0) >= DAILY_WIN_DAY_GOAL else 0.0
            return (pass_ok, goal_ok, daily_ok, days_ok, days_pref,
                    float(f.get("pass") or 0.0), float(f.get("daily_score") or 0.0))

        fits.sort(key=rank, reverse=True)
        fit = fits[0]
    fit = {**fit, "pass_target": max(PASS_MIN, float(STYLE_PASS_TARGET.get(style, PASS_MIN))),
           "days_target": float(STYLE_DAYS_TARGET.get(style, 15.0)),
           "days_direction": STYLE_DAYS_DIRECTION.get(style, "max"),
           "style": style}
    fit["target_met"] = bool(float(fit.get("pass") or 0.0) >= float(fit["pass_target"]) - 0.05)
    fit["days_met"] = bool(
        fit.get("days") is not None
        and ((float(fit["days"]) >= float(fit["days_target"]) - 0.05) if fit["days_direction"] == "min"
             else (float(fit["days"]) <= float(fit["days_target"]) + 0.05)))
    _PASS_FIT_CACHE[key] = fit
    return fit


def _ensure_pass(pool: list[float], risk: float, n_day: int, goal: float, max_loss: float,
                 daily_loss: float, *, trials: int = 3000,
                 style: str = "balanced") -> tuple[float, dict[str, Any]]:
    """Re-check the pass chance after later cuts; lower the goal if it fell below the style target."""
    target = max(PASS_MIN, float(STYLE_PASS_TARGET.get(style, PASS_MIN)))
    s = _pass_sim(pool, risk, goal, max_loss, daily_loss, n_day, trials=trials)
    if s["pass"] >= target or goal <= 0.5:
        return float(goal), s
    lo, hi = 0.5, float(goal)
    best: tuple[float, dict[str, Any]] | None = None
    for _ in range(8):
        mid = round((lo + hi) / 2.0, 2)
        f = _pass_sim(pool, risk, mid, max_loss, daily_loss, n_day, trials=trials)
        if f["pass"] >= target:
            best = (mid, f)
            lo = mid
        else:
            hi = mid
    if best is None:
        return 0.5, _pass_sim(pool, risk, 0.5, max_loss, daily_loss, n_day, trials=trials)
    return best


def _fmt_tfs(tfs: list[int] | tuple[int, ...]) -> str:
    labels = {1: "1s", 5: "5s", 15: "15s", 30: "30s", 60: "1m", 120: "2m", 300: "5m",
              600: "10m", 900: "15m", 1800: "30m", 3600: "1h", 14400: "4h", 86400: "1d"}
    return ", ".join(labels.get(int(t), f"{int(t)}s") for t in tfs) or "-"


def _changes(prev: dict[str, Any], new: dict[str, Any]) -> list[str]:
    if not prev:
        return []
    ch: list[str] = []

    def add(label: str, old: Any, val: Any, fmt: Callable[[Any], str]) -> None:
        if old != val:
            ch.append(f"{label}: {fmt(old)} -> {fmt(val)}")

    add("Goal", prev.get("goal_pct"), new.get("goal_pct"), lambda v: f"+{float(v or 0):g}%/month")
    add("Risk per trade", prev.get("risk_pct"), new.get("risk_pct"), lambda v: f"{float(v or 0):g}%")
    add("Daily loss stop", prev.get("daily_loss_pct"), new.get("daily_loss_pct"), lambda v: f"{float(v or 0):g}%")
    add("Daily profit stop", prev.get("daily_target_pct"), new.get("daily_target_pct"), lambda v: f"+{float(v or 0):g}%")
    add("Max trades a day", prev.get("trades_per_day"), new.get("trades_per_day"), lambda v: str(int(v or 0)))
    add("Open slots", prev.get("slots"), new.get("slots"), lambda v: str(int(v or 0)))
    add("Min R:R", prev.get("min_rr"), new.get("min_rr"), lambda v: f"{float(v or 0):g}")
    old_s, new_s = list(prev.get("setups") or []), list(new.get("setups") or [])
    if old_s != new_s:
        added = [m for m in new_s if m not in old_s]
        removed = [m for m in old_s if m not in new_s]
        bits = []
        if added:
            bits.append("added " + ", ".join(added))
        if removed:
            bits.append("removed " + ", ".join(removed))
        ch.append("Setups: " + ("; ".join(bits) if bits else "order changed"))
    if list(prev.get("timeframes") or []) != list(new.get("timeframes") or []):
        ch.append(f"Timeframes: {_fmt_tfs(prev.get('timeframes') or [])} -> {_fmt_tfs(new.get('timeframes') or [])}")
    if list(prev.get("symbols") or []) != list(new.get("symbols") or []):
        ch.append("Symbols updated")
    return ch


# ------------------------------------------------------------------ planner ---

def _live_daily_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Actual daily net P&L from closed live/paper trades, in USD."""
    by_day: dict[str, float] = {}
    for r in rows or []:
        try:
            ts = float(r.get("closed_at") or 0.0)
            net = float(r.get("net") or 0.0)
        except (TypeError, ValueError):
            continue
        if ts <= 0:
            continue
        day = day_key(ts)
        by_day[day] = by_day.get(day, 0.0) + net
    vals = [v for v in by_day.values()]
    if not vals:
        return {"days": 0, "win_day_pct": 0.0, "avg_win_day": 0.0, "avg_loss_day": 0.0,
                "payoff_ratio": 0.0, "day_pf": 0.0, "net": 0.0}
    import numpy as np
    a = np.asarray(vals, dtype=float)
    wins = a > 0; losses = a < 0
    win_day_pct = 100.0 * float(wins.mean())
    avg_win = float(a[wins].mean()) if wins.any() else 0.0
    avg_loss = float(a[losses].mean()) if losses.any() else 0.0
    payoff = (avg_win / abs(avg_loss)) if avg_win > 0 and avg_loss < 0 else 0.0
    gw = float(a[wins].sum()); gl = float(-a[losses].sum())
    day_pf = gw / gl if gl > 0 else (9.0 if gw > 0 else 0.0)
    return {"days": int(len(vals)), "win_day_pct": round(win_day_pct, 1),
            "avg_win_day": round(avg_win, 2), "avg_loss_day": round(avg_loss, 2),
            "payoff_ratio": round(float(payoff), 3), "day_pf": round(float(day_pf), 3),
            "net": round(float(a.sum()), 2)}


def build_update(brain: Any, user_id: int, config: Any = None, *,
                 profile: dict[str, Any] | None = None,
                 world: dict[str, Any] | None = None,
                 now: float | None = None) -> dict[str, Any]:
    """Score every setup, fit the settings to the vetted profile. Returns the plan."""
    from bot import desk_strategies as ds

    now = float(time.time() if now is None else now)
    settings = brain.settings(user_id) or {}
    yp = dict(settings.get("youpick") or {})
    reset = profile is not None
    prof = normalize_profile(profile if reset else yp.get("profile"))
    world = world if isinstance(world, dict) else {"level": "unknown", "headlines": []}
    ao = settings.get("allout") or {}
    prev = yp.get("plan") or {}

    rows = _live_rows(brain, user_id)
    live_stats = _mode_stats(rows)
    prev_setups = list(prev.get("setups") or [])
    prop_data = current_prop_data(now)
    cands = _candidates(live_stats, prev_setups, prop_data=prop_data)

    style = prof["style"]
    k = STYLE_PICKS[style]
    tpd = int(prof["trades_per_day"])
    if tpd <= 2:
        k = min(k, 3)
    ranked = sorted(cands, key=lambda c: -_score(c, style, live_stats.get(c["mode"])))
    usable = [c for c in ranked if not _live_bad(live_stats.get(c["mode"]))]
    if len(usable) >= k:
        ranked = usable

    goal_requested = float(prof["goal_pct"])
    raw_loss = float(prof["max_loss_pct"])
    max_loss = min(raw_loss, LOSS_BUDGET_MAX)      # you cannot lose more than the account
    balance = float(prof["balance"])
    reasons: list[str] = []
    if raw_loss > LOSS_BUDGET_MAX:
        reasons.append("You cannot lose more than 100% of the account, so the loss budget is set to 100%.")

    # Daily loss stop: half the loss budget, never above 5%. That is the prop-firm
    # shape: $1,000 on a $50k account with a $2,000 loss limit; 5% on a 10% budget.
    daily_loss = round(max(0.5, min(DAILY_LOSS_MAX, max_loss / 2.0)), 2)

    # 1) Setups + risk. Only setups with a positive edge in fresh real-bar
    #    replay (or the historical backtest when no fresh replay exists) are
    #    used. Fit them to the style's pass and median-days target.
    pass_target = max(PASS_MIN, float(STYLE_PASS_TARGET.get(style, PASS_MIN)))
    days_target = float(STYLE_DAYS_TARGET.get(style, 15.0))
    days_direction = STYLE_DAYS_DIRECTION.get(style, "max")
    prop_eligible = [c for c in ranked if _prop_ok(c)]
    if not prop_eligible and not prop_data:
        prop_eligible = [c for c in ranked if _synth_qs(c)]      # no data file: research stats only
    use_pass = bool(prop_eligible)
    pass_sim: dict[str, Any] = {"pass": None, "fail": None, "days": None,
                                "pass_target": pass_target,
                                **{k: 0.0 for k in DAILY_METRIC_KEYS}}
    if use_pass:
        fit = _fit_pass(prop_eligible, k, tpd, goal_requested, max_loss, daily_loss, style=style)
        picks = list(fit["picks"])
        risk = float(fit["risk"])
        goal = float(fit["goal"])
        pass_sim = {"pass": float(fit["pass"]), "fail": fit.get("fail"), "days": fit.get("days"),
                    "pass_target": pass_target,
                    **{k: fit.get(k, 0.0) for k in DAILY_METRIC_KEYS}}
        if goal < goal_requested - 1e-9:
            reasons.append(
                f"A +{goal_requested:g}% goal cannot keep a {pass_target:g}% pass chance with a {max_loss:g}% loss budget, "
                f"so the target is the largest safe goal: +{goal:g}% ({pass_sim['pass']:g}% pass chance, "
                f"about {float(pass_sim['days'] or 0):g} trading days). Raise the loss budget to aim higher."
            )
    else:
        if not ranked:   # research files missing: use the best-PF list rather than nothing
            for mode in tuple(ds.BEST_PF_MODES)[:k]:
                ranked.append({"mode": mode, "title": mode, "tf": int(ds.MODE_TIMEFRAMES.get(mode) or 300),
                               "pf": 0.0, "exp_r": 0.15, "n": 0, "train_pf": 0.0, "test_pf": 0.0,
                               "pos": 0.0, "tuned": False, "prev": mode in prev_setups, "prop": None,
                               "wr": 0.5, "avg_win": 0.2, "avg_loss": -0.2})
        picks = ranked[:k]
        goal = goal_requested
        exps0 = [min(max(float(c.get("exp_r") or 0.0), 0.0), 0.5) for c in picks if float(c.get("exp_r") or 0.0) > 0]
        avg0 = (sum(exps0) / len(exps0)) if exps0 else 0.15
        cap = max(MIN_RISK, min(max_loss / LOSSES_IN_BUDGET, daily_loss / LOSSES_IN_BUDGET,
                                 _risk_for_goal(goal, avg0, len(picks), tpd)))
        risk = max(MIN_RISK, round(cap, 2))

    picked = [c["mode"] for c in picks]
    tfs = sorted({int(c["tf"]) for c in picks})
    # Average R edge for the monthly estimate: fresh prop backtest when present.
    exps: list[float] = []
    for c in picks:
        p = c.get("prop") if isinstance(c.get("prop"), dict) else {}
        try:
            ev: float | None = float(p.get("expectancy")) if p.get("trades") else None
        except (TypeError, ValueError):
            ev = None
        if ev is None:
            ev = float(c.get("exp_r") or 0.0)
        if ev > 0:
            exps.append(min(max(ev, 0.0), 0.5))
    avg_exp = (sum(exps) / len(exps)) if exps else 0.15

    # 3) World news: only a real market-moving event cuts risk, and only for
    #    this plan. The goal and the daily trade cap stay, so one news day does
    #    not shrink the target for the whole month.
    world_level = str(world.get("level") or "unknown")
    if world_level == "high":
        before = risk
        risk = max(MIN_RISK, round(risk * 0.5, 2))
        reasons.append(
            f"High-impact news today, so I cut risk from {before:g}% to {risk:g}% for this plan. "
            "The goal and the daily trade cap stay the same."
        )

    # 4) Progress since this plan started: protect the loss budget.
    start_ts = now if reset else float(yp.get("start_ts") or now)
    since = [r for r in rows if float(r.get("closed_at") or 0.0) >= start_ts]
    pnl = sum(float(r.get("net") or 0.0) for r in since)
    r_sum = sum(float(r.get("r") or 0.0) for r in since)
    loss_budget = balance * max_loss / 100.0
    halted = False
    if since and loss_budget > 0 and pnl <= -loss_budget:
        halted = True
        risk = MIN_RISK
        tpd = 1
        reasons.append(
            f"Loss budget reached (${-pnl:,.2f} lost of ${loss_budget:,.2f} allowed), so trading stops until you run /youpick again."
        )
    elif since and pnl < 0 and loss_budget > 0:
        frac = -pnl / loss_budget
        mult = 0.5 if frac >= 0.75 else (0.75 if frac >= 0.4 else 1.0)
        if mult < 1.0:
            before = risk
            risk = max(MIN_RISK, round(risk * mult, 2))
            reasons.append(
                f"Loss budget is {frac * 100:.0f}% used, so I cut risk from {before:g}% to {risk:g}%."
            )

    # 4b) Actual daily curve against the goal. With enough live days, cut risk
    #     when up days are too few or loss days are bigger than win days.
    live_daily = _live_daily_stats(since)
    if (not halted and live_daily["days"] >= DAILY_EVIDENCE_MIN_DAYS
            and (live_daily["win_day_pct"] < 50.0
                 or (live_daily["avg_loss_day"] < 0 and live_daily["payoff_ratio"] < 1.0))):
        before = risk
        risk = max(MIN_RISK, round(risk * 0.8, 2))
        if risk < before:
            reasons.append(
                f"Recent daily curve is below the goal ({live_daily['win_day_pct']:g}% up days, "
                f"win day ${live_daily['avg_win_day']:+,.2f} vs loss day ${live_daily['avg_loss_day']:+,.2f}), "
                f"so I cut risk from {before:g}% to {risk:g}%."
            )

    # 5) After the news / drawdown cuts, re-check the pass chance. If it fell
    #    below the style target, lower the goal to the highest one that still holds it.
    if use_pass and picks and not halted:
        pool = _prop_pool(picks)
        n_day = _day_trades(len(picks), tpd)
        chk = _pass_sim(pool, risk, goal, max_loss, daily_loss, n_day, trials=3000)
        if chk["pass"] < pass_target and goal > 0.5:
            safe, chk2 = _ensure_pass(pool, risk, n_day, goal, max_loss, daily_loss, style=style)
            if safe < goal - 1e-9:
                reasons.append(
                    f"With the risk/trade cuts, the target is lowered to +{safe:g}% to keep a {pass_target:g}% pass chance "
                    f"({chk2['pass']:g}% now, about {chk2['days'] or 0:g} trading days)."
                )
            goal, chk = safe, chk2
        pass_sim = {"pass": float(chk["pass"]), "fail": chk.get("fail"), "days": chk.get("days"),
                    "pass_target": pass_target,
                    **{k: chk.get(k, 0.0) for k in DAILY_METRIC_KEYS}}

    # 6) Daily stops, slots and R:R. The daily profit stop is a third of the goal,
    #    so one day never makes more than 40% of the total (Tradeify consistency).
    daily_target = round(max(0.05, goal / 3.0), 2)
    slots = 1 if halted else max(1, min(STYLE_SLOTS[style], tpd))
    min_rr = STYLE_MIN_RR[style]
    symbols = _best_symbols(picks, ao.get("symbols"), style)
    est = _monthly_estimate(risk, avg_exp, len(picks), tpd)
    fresh_used = any(bool((c.get("prop") or {}).get("fresh")) for c in picks)
    pass_target_met = (pass_sim.get("pass") is not None
                       and float(pass_sim["pass"]) >= pass_target - 0.05)
    pass_days_met = bool(
        pass_sim.get("days") is not None
        and ((float(pass_sim["days"]) >= days_target - 0.05) if days_direction == "min"
             else (float(pass_sim["days"]) <= days_target + 0.05)))
    if not halted and pass_sim.get("pass") is not None and not pass_target_met:
        reasons.append(
            f"The best plan I can build for +{goal:g}% holds a {float(pass_sim['pass']):g}% pass chance "
            f"(below the {pass_target:g}% {STYLE_LABEL.get(style, style)} target); raise the loss budget or trades/day to improve it."
        )

    plan: dict[str, Any] = {
        "day": day_key(now), "ts": now, "start_ts": start_ts,
        "profile": prof,
        "style": style, "goal_pct": goal, "goal_requested": goal_requested,
        "max_loss_pct": max_loss,
        "trades_per_day": int(tpd), "balance": balance,
        "risk_pct": float(risk), "daily_loss_pct": daily_loss, "daily_target_pct": daily_target,
        "slots": int(slots), "min_rr": min_rr,
        "setups": picked, "timeframes": tfs, "symbols": symbols,
        "avg_exp_r": round(avg_exp, 3), "est_monthly_pct": est,
        "pass_pct": pass_sim.get("pass"), "pass_fail_pct": pass_sim.get("fail"),
        "pass_days": pass_sim.get("days"), "pass_target_pct": pass_target,
        "pass_target_met": bool(pass_target_met), "pass_days_target": days_target,
        "pass_days_direction": days_direction, "pass_days_met": pass_days_met,
        "pass_source": "fresh real-bar replay + historical backtest" if fresh_used else "historical backtest distribution",
        "pass_rules": {"goal_pct": goal, "loss_pct": max_loss, "daily_loss_pct": daily_loss,
                       "consistency_pct": round(PASS_CONSISTENCY * 100), "min_days": PASS_MIN_DAYS,
                       "horizon_days": PASS_HORIZON_DAYS, "lock_pct": PASS_LOCK_PCT,
                       "pass_target_pct": pass_target, "days_target": days_target,
                       "source": "fresh real-bar replay simulation" if fresh_used else "historical backtest simulation"},
        "world": {"level": world_level, "headlines": list((world.get("headlines") or [])[:3]),
                  "note": str(world.get("note") or "")},
        "progress": {"n": len(since), "net": round(pnl, 2), "r": round(r_sum, 2),
                     "loss_budget": round(loss_budget, 2), "daily": live_daily},
        "halted": halted, "reasons": reasons,
        "goal_statement": GOAL_TEXT,
        "backtest_evidence": {},
        "daily_goal": {
            "text": GOAL_TEXT,
            "win_day_goal_pct": DAILY_WIN_DAY_GOAL,
            "payoff_goal": DAILY_PAYOFF_GOAL,
            "evidence": "fresh backtest outcomes grouped into trading days; not a promise",
        },
        "win_day_pct": pass_sim.get("win_day_pct"),
        "avg_win_day_pct": pass_sim.get("avg_win_day_pct"),
        "avg_loss_day_pct": pass_sim.get("avg_loss_day_pct"),
        "payoff_ratio": pass_sim.get("payoff_ratio"),
        "day_pf": pass_sim.get("day_pf"),
        "worst_day_pct": pass_sim.get("worst_day_pct"),
        "p05_day_pct": pass_sim.get("p05_day_pct"),
        "daily_score": pass_sim.get("daily_score"),
    }
    plan["changes"] = [] if reset else _changes(prev, plan)
    ev = DAILY_EVIDENCE if isinstance(DAILY_EVIDENCE, dict) else {}
    ev_sets = ev.get("sets") if isinstance(ev.get("sets"), dict) else {}
    ev_l15 = (ev_sets.get("live15") or {}).get("pa_btc_sol") or {}
    ev_b15 = (ev_sets.get("broker15") or {}).get("pa_btc_sol") or {}
    ev_modes = {m: (ev.get("mode_daily") or {}).get(m) for m in picked
                if isinstance((ev.get("mode_daily") or {}).get(m), dict)}
    scan = ev.get("lifecycle_scan") if isinstance(ev.get("lifecycle_scan"), list) else []
    plan["backtest_evidence"] = {
        "source": "data/daily_consistency.json - old cached price bars; not live results",
        "pa_btc_sol_live15": ev_l15, "pa_btc_sol_broker15": ev_b15,
        "picked_mode_daily": ev_modes,
        "robust_pairs_found": sum(1 for x in scan if isinstance(x, dict) and x.get("robust")),
        "pairs_tested": len(scan),
        "poi_limit": ev.get("poi_limit") or {},
        "note": "Short samples; no edge or daily result is guaranteed.",
    }
    plan["daily_goal"]["historical_evidence"] = {
        "validated_pa": ev_l15 or ev_b15,
        "source": "old cached 15m bars; spread-only cost; stop before target",
    }

    report: list[str] = [f"You pick plan {plan['day']} UTC"]
    if reset:
        report.append(
            f"Vetted: {STYLE_LABEL[style]} · Goal +{goal:g}%/month · Loss budget {max_loss:g}% · "
            f"Max {tpd} trades/day · Balance ${balance:,.2f}"
        )
        report.append(
            "Backtest edge is not a guarantee: independent multi-year tests found no PF 2+ "
            "setup that held across all markets and periods. Risk limits still apply."
        )
    else:
        report.append(f"Since the plan started: {len(since)} trades, net ${pnl:+,.2f} ({r_sum:+.2f}R)")
    if pass_sim.get("pass") is not None and not halted:
        days_txt = f", median {float(pass_sim['days']):g} trading days" if pass_sim.get("days") else ""
        fail_txt = f", {float(pass_sim.get('fail') or 0):g}% fail" if pass_sim.get("fail") is not None else ""
        target_txt = f" (target {pass_target:g}%" + (f"; median days goal {'over' if days_direction == 'min' else 'under'} {days_target:g}" if days_target else "") + ")"
        report.append(
            f"Pass check: {float(pass_sim['pass']):g}% chance to hit +{goal:g}% before losing {max_loss:g}%{days_txt}{fail_txt}{target_txt}."
        )
    if pass_sim.get("win_day_pct") is not None and not halted:
        report.append(
            f"Daily curve check: {float(pass_sim.get('win_day_pct') or 0):g}% up days, "
            f"avg win day +{float(pass_sim.get('avg_win_day_pct') or 0):g}%, "
            f"avg loss day {float(pass_sim.get('avg_loss_day_pct') or 0):g}%, "
            f"day PF {float(pass_sim.get('day_pf') or 0):g} (simulation, not a promise)."
        )
    if ev_l15 and not halted:
        report.append(
            f"Old-price PA check: {float(ev_l15.get('win_day_pct') or 0):g}% up days, "
            f"avg win day +{float(ev_l15.get('avg_win_day_r') or 0):g}R, "
            f"avg loss day {float(ev_l15.get('avg_loss_day_r') or 0):g}R, "
            f"day PF {float(ev_l15.get('day_pf') or 0):g} ({int(ev_l15.get('n_days') or 0)} days; cached bars, not a promise)."
        )
    if world_level == "high":
        head = "; ".join((plan["world"]["headlines"] or [])[:1])
        report.append("News: HIGH risk" + (f" - {head}" if head else ""))
    report.extend(plan["changes"] or ["No setting changes today."])
    if halted:
        report.append("Trading halted: loss budget reached.")
    plan["report"] = "\n".join(report[:14])
    return plan


def apply_update(store: Any, brain: Any, user_id: int, plan: dict[str, Any],
                 *, config: Any = None) -> dict[str, Any]:
    """Write the plan into AllOut settings, the strategy risk fields and youpick."""
    settings = brain.settings(user_id) or {}
    yp = dict(settings.get("youpick") or {})
    old_allout = json.loads(json.dumps(settings.get("allout") or {}))
    old_yp = json.loads(json.dumps(yp))
    if config is None and store is not None:
        try:
            config = store.get_user_config(user_id)
        except Exception:  # noqa: BLE001
            config = None
    strat_fields = ("risk_mode", "risk_value", "min_risk_percent", "max_risk_percent",
                    "daily_loss_mode", "daily_loss_value", "daily_target_mode", "daily_target_value",
                    "max_trades_per_day", "max_trades_per_session")
    strat_before: dict[str, Any] = {}
    if config is not None:
        for field in strat_fields:
            strat_before[field] = getattr(config.strategy, field, None)
    allout_patch = {
        "on": True,
        "scope": "all",
        "style": "all",
        "setups": list(plan.get("setups") or []),
        "symbols": list(plan.get("symbols") or []),
        "timeframes": list(plan.get("timeframes") or []),
        "timeframes_custom": True,
        "slots": int(plan.get("slots") or 1),
        "min_rr": float(plan.get("min_rr") or 1.5),
        "min_pf": 0.0,      # the pick list is already filtered by research quality
        "trail": True,
    }
    hist = list(yp.get("history") or [])[-29:]
    hist.append({
        "day": plan.get("day"), "risk_pct": plan.get("risk_pct"),
        "setups": len(plan.get("setups") or []), "halted": bool(plan.get("halted")),
        "world": (plan.get("world") or {}).get("level", ""),
        "changes": list(plan.get("changes") or [])[:6],
    })
    yp_new = {
        **yp,
        "on": True,
        "profile": plan.get("profile") or yp.get("profile") or {},
        "goal": plan.get("daily_goal") or yp.get("goal") or {"text": GOAL_TEXT},
        "plan": plan,
        "start_ts": plan.get("start_ts"),
        "last_day": plan.get("day"),
        "last_report": plan.get("report") or "",
        "halted": bool(plan.get("halted")),
        "history": hist,
    }
    brain.update_settings(user_id, {"allout": allout_patch, "youpick": yp_new})
    if config is not None:
        try:
            st = config.strategy
            st.risk_mode = "pct"
            base_risk = float(plan.get("risk_pct") or 1.0)
            st.risk_value = base_risk
            # The plan risk is the base (1.0x). Weak or untested setups risk
            # less, proven winners can climb to 2x (the cap stays within 5%).
            st.min_risk_percent = round(base_risk * 0.25, 2)
            st.max_risk_percent = min(5.0, round(base_risk * 2.0, 2))
            st.daily_loss_mode = "pct"
            st.daily_loss_value = float(plan.get("daily_loss_pct") or 2.0)
            st.daily_target_mode = "pct"
            st.daily_target_value = float(plan.get("daily_target_pct") or 0.5)
            st.max_trades_per_day = int(plan.get("trades_per_day") or 0)
            st.max_trades_per_session = int(plan.get("trades_per_day") or 0)
            store.save_user_config(user_id, config)
        except Exception:  # noqa: BLE001 - settings still apply without the config row
            pass
    change_id = None
    if hasattr(brain, "record_change"):
        try:
            changes = list(plan.get("changes") or [])
            summary = "; ".join(changes[:8]) or (
                f"Risk {plan.get('risk_pct')}% · {len(plan.get('setups') or [])} setups · "
                f"{len(plan.get('symbols') or [])} markets · {plan.get('trades_per_day')} trades/day"
            )
            change_id = brain.record_change(
                user_id, "youpick_update", "You pick update", summary[:900],
                key=str(plan.get("day") or ""),
                before={"allout": old_allout, "youpick": old_yp, "strategy": strat_before},
                after={"risk_pct": plan.get("risk_pct"), "setups": list(plan.get("setups") or []),
                       "symbols": list(plan.get("symbols") or []),
                       "timeframes": list(plan.get("timeframes") or []),
                       "halted": bool(plan.get("halted"))},
            )
        except Exception:  # noqa: BLE001 - the change log must not stop the update
            change_id = None
    try:
        brain.log_decision(user_id, "youpick", str(plan.get("report") or "")[:900])
        brain._cache.clear()
    except Exception:  # noqa: BLE001
        pass
    if change_id:
        yp_new = {**yp_new, "change_id": int(change_id)}
    return yp_new


def run_profile_update(store: Any, brain: Any, user_id: int, answers: dict[str, Any],
                       *, config: Any = None, world: dict[str, Any] | None = None,
                       now: float | None = None) -> dict[str, Any]:
    """Survey finished: vet the answers, build the best plan, apply it."""
    profile = normalize_profile(answers)
    if config is None and store is not None:
        config = store.get_user_config(user_id)
    plan = build_update(brain, user_id, config, profile=profile, world=world, now=now)
    apply_update(store, brain, user_id, plan, config=config)
    return plan


def run_daily_update(store: Any, brain: Any, user_id: int, *,
                      world: dict[str, Any] | None = None,
                      now: float | None = None,
                      auto: bool = False) -> dict[str, Any]:
    """Daily update: study the news and results, then re-fit the settings.

    With auto=True (the background daily tick) and deep permission off, a plan
    with real changes is only proposed to the owner with a reason. Manual runs
    and deep-permission-on runs apply the plan right away.
    """
    config = None
    if store is not None:
        try:
            config = store.get_user_config(user_id)
        except Exception:  # noqa: BLE001
            config = None
    plan = build_update(brain, user_id, config, world=world, now=now)
    changes = list(plan.get("changes") or [])
    deep = bool(changes) or bool(plan.get("halted"))
    if auto and deep and not brain.deep_permission(user_id):
        day = str(plan.get("day") or day_key(now))
        yp = dict((brain.settings(user_id) or {}).get("youpick") or {})
        ask_report = (f"You pick update for {day} is waiting for your approval.\n"
                      + "\n".join(changes[:8] or ["Loss budget reached: trading would halt."]))
        yp["last_day"] = day
        yp["last_report"] = ask_report
        brain.update_settings(user_id, {"youpick": yp})
        why = ("You pick daily update would change: " + "; ".join(changes[:6])
               + (f" (+{len(changes) - 6} more)" if len(changes) > 6 else ""))
        if plan.get("halted"):
            why += " Trading will be halted (loss budget reached)."
        brain.request_approval(
            user_id, "youpick_update", f"daily:{day}", why,
            title="Apply the You pick daily update?",
            payload={"plan": plan, "summary": why, "day": day, "changes": changes[:12]},
            signature=f"youpick:{day}:{len(changes)}:{bool(plan.get('halted'))}",
        )
        plan["pending_approval"] = True
        return plan
    apply_update(store, brain, user_id, plan, config=config)
    return plan


def due(brain: Any, user_id: int, now: float | None = None) -> bool:
    """True when You pick is on, vetted, not halted, and has not updated today."""
    try:
        yp = (brain.settings(user_id) or {}).get("youpick") or {}
        if not yp.get("on") or not yp.get("profile"):
            return False
        plan = yp.get("plan") or {}
        if yp.get("halted") or plan.get("halted"):
            return False
        return str(yp.get("last_day") or "") != day_key(now)
    except Exception:  # noqa: BLE001
        return False


def set_auto(brain: Any, user_id: int, on: bool) -> dict[str, Any]:
    yp = dict((brain.settings(user_id) or {}).get("youpick") or {})
    yp["on"] = bool(on)
    brain.update_settings(user_id, {"youpick": yp})
    return yp


# ------------------------------------------------------------------ reports ---

def format_plan(plan: dict[str, Any], *, auto_on: bool = True) -> str:
    style = STYLE_LABEL.get(str(plan.get("style") or ""), str(plan.get("style") or ""))
    bal = float(plan.get("balance") or 0.0)
    risk = float(plan.get("risk_pct") or 0.0)
    dloss = float(plan.get("daily_loss_pct") or 0.0)
    dtgt = float(plan.get("daily_target_pct") or 0.0)

    def usd(pct: float) -> str:
        return f" (${bal * pct / 100.0:,.2f})" if bal > 0 else ""

    goal_txt = f"+{float(plan.get('goal_pct') or 0):g}%/month"
    if float(plan.get("goal_requested") or 0) > float(plan.get("goal_pct") or 0) + 1e-9:
        goal_txt += f" (you asked +{float(plan.get('goal_requested')):g}%)"
    lines = [
        "⚡ AllOut / You pick — best equity curve",
        f"Style: {style} · Goal {goal_txt} · "
        f"Loss budget {float(plan.get('max_loss_pct') or 0):g}% · Max {int(plan.get('trades_per_day') or 0)} trades/day",
        "",
        "Settings now:",
        "• Setups: " + (", ".join(plan.get("setups") or []) or "-"),
        "• Symbols: " + (", ".join(plan.get("symbols") or []) or "-"),
        "• Timeframes: " + _fmt_tfs(plan.get("timeframes") or []),
        f"• Risk per trade: {risk:g}%{usd(risk)}",
        f"• Daily loss stop: {dloss:g}%{usd(dloss)}",
        f"• Daily profit stop: +{dtgt:g}%{usd(dtgt)}",
        f"• Max trades a day: {int(plan.get('trades_per_day') or 0)} · Open slots: {int(plan.get('slots') or 1)} · "
        f"Min R:R {float(plan.get('min_rr') or 1.5):g}",
        f"• Rough estimate: about +{float(plan.get('est_monthly_pct') or 0):g}% a month (not a promise)",
    ]
    if plan.get("pass_pct") is not None:
        tgt_pct = float(plan.get("goal_pct") or 0)
        loss_pct = float(plan.get("max_loss_pct") or 0)
        goal_txt = f"+{tgt_pct:g}%" + (f" (${bal * tgt_pct / 100.0:,.0f})" if bal > 0 else "")
        loss_txt = f"-{loss_pct:g}%" + (f" (${bal * loss_pct / 100.0:,.0f})" if bal > 0 else "")
        days = plan.get("pass_days")
        days_txt = f" · median {float(days):g} trading days" if days else ""
        fail = plan.get("pass_fail_pct")
        fail_txt = f" · {float(fail):g}% fail" if fail is not None else ""
        target = plan.get("pass_target_pct")
        target_txt = f" · target {float(target):g}%" if target is not None else ""
        lines.append(
            f"• Prop pass check: {float(plan['pass_pct']):g}% chance to hit {goal_txt} before losing {loss_txt}{days_txt}{fail_txt}{target_txt} "
            "(backtest simulation, not a promise)"
        )
    if plan.get("win_day_pct") is not None:
        lines.append(
            f"• Daily curve check: {float(plan.get('win_day_pct') or 0):g}% up days · "
            f"avg win day +{float(plan.get('avg_win_day_pct') or 0):g}% · "
            f"avg loss day {float(plan.get('avg_loss_day_pct') or 0):g}% · "
            f"day PF {float(plan.get('day_pf') or 0):g} (backtest simulation, not a promise)"
        )
    ev = plan.get("backtest_evidence") if isinstance(plan.get("backtest_evidence"), dict) else {}
    pa_ev = ev.get("pa_btc_sol_live15") or ev.get("pa_btc_sol_broker15") or {}
    if pa_ev:
        lines.append(
            f"• Old-price PA check: {float(pa_ev.get('win_day_pct') or 0):g}% up days · "
            f"avg win day +{float(pa_ev.get('avg_win_day_r') or 0):g}R vs "
            f"avg loss day {float(pa_ev.get('avg_loss_day_r') or 0):g}R · "
            f"day PF {float(pa_ev.get('day_pf') or 0):g} (cached bars, not a promise)"
        )
    poi_ev = (ev.get("poi_limit") or {}).get("daily") or {}
    if poi_ev:
        lines.append(
            f"• Old-price POI limit check: {float(poi_ev.get('win_day_pct') or 0):g}% up days · "
            f"avg win day +{float(poi_ev.get('avg_win_day_r') or 0):g}R vs "
            f"avg loss day {float(poi_ev.get('avg_loss_day_r') or 0):g}R · "
            f"day PF {float(poi_ev.get('day_pf') or 0):g} (cached bars, not a promise)"
        )
    lines.append("• Goal: " + str(plan.get("goal_statement") or GOAL_TEXT))
    w = plan.get("world") or {}
    if w.get("level") == "high":
        lines.append("• News check: HIGH risk — " + "; ".join((w.get("headlines") or [])[:2]))
    elif w.get("level") == "calm":
        lines.append("• News check: calm")
    else:
        lines.append("• News check: unavailable today (no change from news)")
    changes = plan.get("changes") or []
    if changes:
        lines.append("")
        lines.append("Changed: " + "; ".join(changes[:6]))
    reasons = plan.get("reasons") or []
    if reasons:
        lines.append("Why: " + " ".join(reasons[:4]))
    lines.append("")
    if plan.get("halted"):
        lines.append("⏹ Loss budget reached. Trading is stopped. Run /youpick to set a new plan.")
    elif auto_on:
        lines.append("Auto-update: ON. I study the news and your results each day and update these settings.")
    else:
        lines.append("Auto-update: OFF. These settings stay as they are.")
    lines.append("/youpick off stops auto-updates · /youpick now re-runs it · /youpick show")
    return "\n".join(lines)


def status_text(brain: Any, user_id: int) -> str:
    yp = dict((brain.settings(user_id) or {}).get("youpick") or {})
    if not yp.get("profile"):
        return (
            "🎯 You pick is not set up yet.\n"
            "Run /youpick to answer 5 quick questions. I then pick the setups, markets, "
            "timeframes and risk that fit your goal, and I update them every day."
        )
    plan = yp.get("plan") or {}
    head = f"Auto-update: {'ON' if yp.get('on') else 'OFF'} · Last update: {yp.get('last_day') or 'never'} UTC"
    if yp.get("halted") or plan.get("halted"):
        head += " · HALTED (loss budget reached)"
    if not plan:
        return head
    return format_plan(plan, auto_on=bool(yp.get("on"))) + "\n\n" + head
