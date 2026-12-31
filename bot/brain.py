"""The brain: logs every closed trade (net of commissions), learns what works,
and turns that into decisions.

Goal: the best equity curve - grow net profit while keeping drawdowns small.
Every decision is scored against that goal (profit, recent form, drawdown).

What it learns (all from NET results, in R-multiples so symbols/sizes compare):
  * which strategies / markets / timeframes ("arms") have a real edge
  * which UTC sessions (4h blocks) and hours of the day to press or cut
  * how much to risk per strategy / session / hour: more risk where it wins,
    less risk where it loses (0.25x - 3.0x of the base risk, never above the
    user's own max risk %)
  * (optional) which single strategy to run - auto-adapt, paper/demo only

Safety rails: nothing changes until there is enough data (thresholds below);
the user's risk caps, daily-loss limit and quantity are never touched;
exploration of untested strategies happens on paper/demo accounts only.

Everything is persisted in SQLite (brain.db) and compiled into a readable
brain.json next to it.
"""
from __future__ import annotations

import json
import logging
import math
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable

from bot import narrative, neural, trading_day

log = logging.getLogger("brain")


def _cloud_touch() -> None:
    """Wake the MongoDB backup thread after a settings or trade write."""
    try:
        from bot import cloud_store
        cloud_store.request_sync()
    except Exception:  # noqa: BLE001 - backup must never break trading
        pass


def _num(value: Any, default: float = 0.0) -> float:
    try:
        out = float(value)
        return out if math.isfinite(out) else default
    except (TypeError, ValueError):
        return default


def _account_scope(t: dict[str, Any]) -> str:
    raw = str(t.get("account") or t.get("account_scope") or "").strip().lower()
    if raw in ("paper", "simulation", "simulated"):
        raw = "sim"
    if raw in ("sim", "demo", "live"):
        return raw
    broker = str(t.get("broker") or "").strip().lower()
    is_paper = bool(int(t.get("is_paper") or 0)) if t.get("is_paper") is not None else False
    executed = bool(int(t.get("executed") or 0))
    if executed:
        return "demo" if is_paper else "live"
    if is_paper or broker in ("crypto_paper", "paper", "sim", "simulation"):
        return "sim"
    if broker:
        return "live"
    return "unknown"


def _trade_asset_class(symbol: Any) -> str:
    try:
        from bot.engine import _asset_class_for
        return str(_asset_class_for(str(symbol or "")) or "unknown")
    except Exception:  # noqa: BLE001
        return "unknown"


def _fallback_trade_context(t: dict[str, Any]) -> dict[str, Any]:
    """Minimal but complete context for old rows and direct callers."""
    ts = _num(t.get("opened_at") or t.get("closed_at") or time.time(), time.time())
    tm = time.gmtime(ts)
    hour = int(tm.tm_hour)
    block = hour // SESSION_HOURS
    session = f"{block * SESSION_HOURS:02d}-{block * SESSION_HOURS + SESSION_HOURS:02d} UTC"
    setup = str(t.get("setup_label") or t.get("setup") or "")[:64]
    return {
        "version": 1,
        "source": "trade_row",
        "strategy": {
            "mode": str(t.get("mode") or ""), "setup_label": setup,
            "tf": int(t.get("tf") or 0), "side": int(t.get("side") or 0),
            "quality": round(_num(t.get("quality"), 0.0), 4),
            "note": str(t.get("note") or "")[:200],
        },
        "market": {
            "session": session, "hour_utc": hour, "dow": int(tm.tm_wday),
            "asset_class": _trade_asset_class(t.get("symbol")),
            "trend": "unknown", "volatility": "unknown",
        },
        "edge": {
            "account": _account_scope(t), "risk_mult": round(_num(t.get("risk_mult"), 1.0), 3),
            "source": "history",
        },
    }


def _merge_trade_context(raw: Any, t: dict[str, Any]) -> dict[str, Any]:
    """Keep full entry context; fill missing sections for legacy trade rows."""
    base = _fallback_trade_context(t)
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw.strip() else {}
        except ValueError:
            raw = {}
    if isinstance(raw, dict):
        for section in ("strategy", "market", "edge"):
            if isinstance(raw.get(section), dict):
                base[section].update(raw[section])
        for key in ("plan", "narrative", "version", "source"):
            if raw.get(key) not in (None, ""):
                base[key] = raw[key]
    return base

SCHEMA_VERSION = 2
SESSION_HOURS = 4                      # session block length (UTC)
MIN_ARM_TRADES_FOR_SCALE = 20          # n needed before an arm is judged (block / refine)
SCALE_MIN_ARM_TRADES = 12              # n needed before an arm scales risk up or down
MIN_SESSION_TRADES = 25                # n needed before a session is skipped
GATE_MIN_N = 30                        # n needed before the edge gate may block a setup+market
MIN_SESSION_TRADES_SCALE = 10          # n needed before a 4h session scales risk
MIN_HOUR_TRADES_SCALE = 8              # n needed before an hour of day scales risk
RISK_MIN_MULT = 0.25                   # overall learned risk multiplier bounds
RISK_MAX_MULT = 3.0                    # 3.0 = full user max risk % (AllOut mapping)
GOAL_TEXT = ("Best daily equity curve: more up days than down days, win days bigger than loss days, "
             "small loss days, and net profit growing.")

# Daily self-review (see Brain.daily_review)
DAILY_WINDOW_DAYS = 21                 # stats window the daily review looks at
DAILY_MIN_N = {"pair": 15, "sess": 12, "setup": 15, "dow": 12}
DAILY_STEP_UP = 0.5                    # a weight may rise at most this much per day
DAILY_STEP_DOWN = 0.5                  # ...and fall this much (cut fast)
DAILY_EVAL_MIN = 8                     # trades under a plan before it is judged
DAILY_REVERT_MARGIN = 0.10             # goal score worse than before -> revert
DAILY_HOLD_DAYS = 3                    # reverted changes are not retried for this long
DAILY_REVIVE_DAYS = 5                  # a skipped cell gets a 0.5x retest after this long

# Prior win-rate guesses per mode (my estimates - the brain replaces them with
# real data as trades accumulate). Used to rank untested strategies.
PRIOR_WR: dict[str, float] = {
    "rsi2_reversion": 0.60, "cum_rsi2_reversion": 0.60, "double_seven_reversion": 0.58,
    "williams_r_reversion": 0.58, "three_bar_pullback": 0.57,
    "call_wall_rejection": 0.58, "put_wall_bounce": 0.58, "gex_wall_breakout": 0.45,
    "gamma_flip_regime": 0.56, "iv_wall_fade": 0.62, "value_area_reentry": 0.62,
    "poc_magnet": 0.62, "orderflow_delta_divergence": 0.56,
    "orderflow_stacked_imbalance": 0.50, "confluence_master": 0.67,
    "rapid_fire_sar": 0.48, "rapid_fire_pullback": 0.58, "vwap_gamma_fade": 0.62,
    "orb_ma_trend": 0.45,
}

# Default AllOut basket (overhaul 2026-12-31): the seven markets of the nine
# active rules (bot.chart_rules). These are canonical names; AllOut routes each
# one to the active broker's own ticker (SPX500 on TradeLocker, MESM6 on
# Tradovate, and so on).
DEFAULT_ALLOUT_SYMBOLS: list[str] = [
    "NAS100", "SPX500", "US30", "XAUUSD", "EURUSD", "GBPUSD", "USDJPY",
]
# Tested bar sizes: 1m for NY ORB, 5m for all-day/desk/trader setups, 15m for
# the rapid ORB. AllOut also maps every mode to its own bar size internally.
DEFAULT_ALLOUT_TIMEFRAMES: list[int] = [60, 300, 900]
DEFAULT_ALLOUT_SLOTS: int = 7
ALLOUT_DEFAULTS_VERSION: int = 4

DEFAULT_SETTINGS: dict[str, Any] = {
    "adapt": True,                 # risk scaling + session skipping + benching (data-gated)
    "deep_permission": False,      # True = act on deep changes by itself; False = ask the owner first
    "val_blocks": {},              # "SYMBOL|mode|tf" -> {reason, ts} approved live-backtest disable
    "edge_blocks": {},             # "mode|SYMBOL" -> {reason, ts} approved real-trade disable
    "val_reverted": {},            # "SYMBOL|mode|tf" -> ts when the owner reverted a backtest block
    "edge_reverted": {},           # "mode|SYMBOL" -> ts when the owner reverted a real-trade block
    "brain_auto": False,           # auto-switch the single running strategy
    "review_every": 10,
    "min_trades": 30,
    "trial_trades": 25,
    "last_review_count": 0,
    "last_mode_change_id": 0,
    "benched": {},                 # "mode|symbol" -> until ts
    "blocked_sessions": {},        # "block" -> until ts
    "fees": {},                    # cost overrides (see costs.py)
    "point_values": {},            # symbol -> USD per 1.0 price move per lot (/setvalue)
    "fee_gate_x": 1.5,             # skip entries that cannot clear x * round-trip cost (0 = off)
    "auto_levels": False,
    "level_refresh_min": 10,
    "iv_anchor": {},
    "latest_levels": {},
    "last_levels_ts": 0.0,
    "levels_error": "",
    "allout": {
        "min_rr": 1.5,
        "min_pf": 0.0,
        "paper_balance": 10000.0,
        "on": True,                # armed by default: load an account and press Run
        "style": "all",            # all = every setup except always-in flip | rapid = flip + fast setups | classic = every strategy
        "setups": [],              # explicit setup picks (any of the strategy modes); [] = follow style
        "legacy_modes": False,     # False = only the 9 active chart/atm rules trade (legacy wave off)
        "trail": True,             # False = fixed stop at entry (no ratchet), flips still happen
        "slots": DEFAULT_ALLOUT_SLOTS,  # how many markets AllOut may hold at once
        "timezone": "",            # "" = follow the machine the bot runs on; else IANA name or offset
        "exec": "account",         # account = real orders on the ACTIVE account (demo or live) | paper = simulate only
        "scope": "all",            # all | crypto | fx | indices | metals | energy | futures | custom
        "symbols": list(DEFAULT_ALLOUT_SYMBOLS),
        "timeframes": list(DEFAULT_ALLOUT_TIMEFRAMES),
        "timeframes_custom": False,  # True after /allout tf: scan exactly the listed timeframes
        "defaults_version": ALLOUT_DEFAULTS_VERSION,
    },
    "last_advice_hash": "",
    "refinement_seen": "",
    "daily": {
        "on": True,                # daily self-review: re-weights pairs / sessions / setups / weekdays
        "plan": {},                # today's weights {"w": {key: weight}, ...}
        "champion": {},            # last plan that did not make results worse (revert target)
        "last_day": "",
        "last_report": "",
        "history": [],
    },
}


# ------------------------------------------------------------------ maths ---

def wilson(wins: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n <= 0:
        return 0.0, 1.0
    p = wins / n
    denom = 1.0 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


def prior_r(mode: str) -> float:
    """Prior expectancy in R from the prior win rate (halved: costs + slippage)."""
    return (2.0 * PRIOR_WR.get(mode, 0.5) - 1.0) * 0.5


def group_stats(rows: list[dict[str, Any]], *, prior_wr: float = 0.5, k_prior: int = 20) -> dict[str, Any]:
    n = len(rows)
    if n == 0:
        return {"n": 0, "wins": 0, "wr": 0.0, "wr_lo": 0.0, "wr_hi": 1.0, "proj_wr": prior_wr,
                "exp_r": 0.0, "exp_lcb": None, "avg_win_r": 0.0, "avg_loss_r": 0.0, "payoff": None,
                "pf": None, "net": 0.0, "net_r": 0.0, "fees": 0.0, "max_dd_r": 0.0, "recent_exp": 0.0}
    rs = [float(r.get("r") or 0.0) for r in rows]
    nets = [float(r.get("net") or 0.0) for r in rows]
    wins = sum(1 for x in nets if x > 0)
    mean = sum(rs) / n
    lcb = None
    if n > 1:
        var = sum((x - mean) ** 2 for x in rs) / (n - 1)
        lcb = mean - 1.28 * math.sqrt(var / n)
    win_r = [x for x in rs if x > 0]
    loss_r = [x for x in rs if x < 0]
    avg_win = sum(win_r) / len(win_r) if win_r else 0.0
    avg_loss = sum(loss_r) / len(loss_r) if loss_r else 0.0
    pf = (sum(win_r) / abs(sum(loss_r))) if loss_r else None
    peak = cum = max_dd = 0.0
    for x in rs:
        cum += x
        peak = max(peak, cum)
        max_dd = max(max_dd, peak - cum)
    lo, hi = wilson(wins, n)
    recent = rs[-20:]
    return {
        "n": n, "wins": wins, "wr": wins / n, "wr_lo": lo, "wr_hi": hi,
        "proj_wr": (prior_wr * k_prior + wins) / (k_prior + n),
        "exp_r": mean, "exp_lcb": lcb, "avg_win_r": avg_win, "avg_loss_r": avg_loss,
        "payoff": (avg_win / abs(avg_loss)) if avg_loss else None,
        "pf": pf, "net": sum(nets), "net_r": sum(rs), "fees": sum(float(r.get("fees") or 0.0) for r in rows),
        "max_dd_r": max_dd, "recent_exp": sum(recent) / len(recent),
    }


def shrunk_r(stats: dict[str, Any], mode: str, k: int = 15) -> float:
    """Expectancy (R) shrunk toward the prior for the mode - robust for small n."""
    n = stats["n"]
    return (n * stats["exp_r"] + k * prior_r(mode)) / (n + k)


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def goal_score(st: dict[str, Any]) -> float:
    """Equity-curve goal in R per trade: profit, recent form and drawdown cost.

    A steady small winner keeps full credit (profit factor >= 1.5); a deep
    drawdown costs more, so the brain prefers smooth curves over lucky spikes.
    """
    n = int(st.get("n") or 0)
    if n <= 0:
        return 0.0
    exp_r = float(st.get("exp_r") or 0.0)
    recent = float(st.get("recent_exp") or 0.0)
    dd_cost = 0.35 * float(st.get("max_dd_r") or 0.0) / n
    base = 0.7 * exp_r + 0.3 * recent - dd_cost
    pf = st.get("pf")
    if base > 0 and pf is not None:
        base *= 0.8 + 0.2 * min(1.0, max(0.0, float(pf)) / 1.5)
    return base


def edge_score(st: dict[str, Any], *, k: float = 12.0) -> float:
    """goal_score shrunk toward zero for small samples (risk sizing input)."""
    n = int(st.get("n") or 0)
    if n <= 0:
        return 0.0
    return goal_score(st) * n / (n + k)


def edge_multiplier(st: dict[str, Any], *, slope: float = 5.0, lo: float = 0.4,
                    hi: float = 2.2, k: float = 12.0) -> float:
    """Risk multiplier for one learned factor: above 1 when its curve is good."""
    return _clamp(1.0 + slope * edge_score(st, k=k), lo, hi)


# ------------------------------------------------------------------ brain ---

class Brain:
    _instances: dict[str, "Brain"] = {}
    _inst_lock = threading.Lock()
    # Registered by the Telegram layer: preset table + applier (avoids import cycles).
    _presets: dict[str, dict[str, Any]] = {}
    _apply_preset: Callable[[Any, dict[str, Any]], None] | None = None

    @classmethod
    def for_store(cls, store: Any) -> "Brain":
        base = Path(getattr(store, "_db_path", Path("./data/bot.db"))).parent
        path = base / "brain.db"
        key = str(path.resolve())
        with cls._inst_lock:
            if key not in cls._instances:
                cls._instances[key] = cls(path)
            return cls._instances[key]

    @classmethod
    def configure_presets(cls, presets: dict[str, dict[str, Any]], applier: Callable[[Any, dict[str, Any]], None]) -> None:
        cls._presets = presets
        cls._apply_preset = applier

    def __init__(self, path: Path) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._json_path = self._path.parent / "brain.json"
        self._lock = threading.RLock()
        self._cache: dict[Any, tuple[float, Any]] = {}
        self._neural = neural.NeuralStore(self._path.parent / "neural_weights.json")
        self._init_db()
        self._replay_neural_models()

    def _replay_neural_models(self) -> None:
        """Replay saved trades into the new feature layout after an upgrade.

        Old models scored after training on the same trade and used hashed
        inputs. Rebuilding from closed-trade history keeps the sample count and
        gives honest out-of-sample scores from the first new trade onward.
        """
        try:
            with self._conn() as c:
                trade_uids = {int(r[0]) for r in c.execute("SELECT DISTINCT user_id FROM trades").fetchall()}
            model_uids = set()
            for key in self._neural.model_uids():
                try:
                    model_uids.add(int(key))
                except (TypeError, ValueError):
                    continue
            for uid in sorted(trade_uids | model_uids):
                if not self._neural.needs_rebuild(uid):
                    continue
                rows = self.trades(uid) if uid in trade_uids else []
                samples = [
                    (neural.features_from_trade(r), 1.0 if _num(r.get("net"), 0.0) > 0 else 0.0)
                    for r in rows
                ]
                self._neural.rebuild(uid, samples)
        except Exception:  # noqa: BLE001 - learning migration must never stop the brain
            log.debug("neural replay skipped", exc_info=True)

    # ----- storage ---------------------------------------------------------
    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._path, timeout=15)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._conn() as c:
            c.execute(
                """CREATE TABLE IF NOT EXISTS trades(
                    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
                    opened_at REAL, closed_at REAL NOT NULL, symbol TEXT, broker TEXT,
                    is_paper INTEGER, mode TEXT, tf INTEGER, side INTEGER, qty REAL,
                    entry REAL, exit REAL, gross REAL, fees REAL, net REAL, risk_money REAL,
                    r REAL, exit_reason TEXT, quality REAL, risk_mult REAL, hour INTEGER,
                    block INTEGER, levels_set INTEGER, allout INTEGER, note TEXT,
                    executed INTEGER DEFAULT 0, setup_label TEXT DEFAULT '',
                    flip_from_side INTEGER DEFAULT 0, stop_price REAL DEFAULT 0,
                    context_json TEXT DEFAULT '')"""
            )
            # executed = 1 when orders were really sent to a broker account (demo or live);
            # 0 = simulated fill. Old rows predate real AllOut execution, so 0 is correct.
            columns = {row[1] for row in c.execute("PRAGMA table_info(trades)")}
            for col, decl in (
                ("executed", "INTEGER DEFAULT 0"),
                ("setup_label", "TEXT DEFAULT ''"),
                ("flip_from_side", "INTEGER DEFAULT 0"),
                ("stop_price", "REAL DEFAULT 0"),
                ("context_json", "TEXT DEFAULT ''"),
            ):
                if col not in columns:
                    c.execute(f"ALTER TABLE trades ADD COLUMN {col} {decl}")
            c.execute("CREATE INDEX IF NOT EXISTS ix_trades_user ON trades(user_id, closed_at)")
            c.execute("CREATE TABLE IF NOT EXISTS settings(user_id INTEGER PRIMARY KEY, json TEXT NOT NULL)")
            c.execute(
                """CREATE TABLE IF NOT EXISTS decisions(
                    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, ts REAL, kind TEXT, detail TEXT)"""
            )
            c.execute(
                """CREATE TABLE IF NOT EXISTS approvals(
                    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, ts REAL NOT NULL,
                    kind TEXT NOT NULL, key TEXT NOT NULL, title TEXT NOT NULL DEFAULT '',
                    reason TEXT NOT NULL DEFAULT '', payload TEXT NOT NULL DEFAULT '{}',
                    signature TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'pending',
                    notified INTEGER NOT NULL DEFAULT 0, resolved_at REAL)"""
            )
            c.execute("CREATE INDEX IF NOT EXISTS ix_approvals_pending ON approvals(status, notified)")
            c.execute("CREATE INDEX IF NOT EXISTS ix_approvals_lookup ON approvals(user_id, kind, key)")
            c.execute(
                """CREATE TABLE IF NOT EXISTS changes(
                    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, ts REAL NOT NULL,
                    kind TEXT NOT NULL, key TEXT NOT NULL DEFAULT '', title TEXT NOT NULL DEFAULT '',
                    summary TEXT NOT NULL DEFAULT '', before TEXT NOT NULL DEFAULT '{}',
                    after TEXT NOT NULL DEFAULT '{}', reverted INTEGER NOT NULL DEFAULT 0,
                    notified INTEGER NOT NULL DEFAULT 0)"""
            )
            c.execute("CREATE INDEX IF NOT EXISTS ix_changes_user ON changes(user_id, id)")
            c.execute("CREATE INDEX IF NOT EXISTS ix_changes_pending ON changes(notified, reverted)")

    # ----- settings --------------------------------------------------------
    def settings(self, user_id: int) -> dict[str, Any]:
        with self._lock:
            with self._conn() as c:
                row = c.execute("SELECT json FROM settings WHERE user_id=?", (user_id,)).fetchone()
            stored = json.loads(row["json"]) if row else {}
        merged = json.loads(json.dumps(DEFAULT_SETTINGS))
        for key, value in stored.items():
            if isinstance(value, dict) and isinstance(merged.get(key), dict):
                merged[key].update(value)
            else:
                merged[key] = value
        # One-time AllOut defaults upgrade. Keep every saved setting; only fill
        # the old empty defaults (no symbols, old 5s..60s list, one slot) with
        # the new basket/timeframes/slots when the user never picked their own.
        ao = merged.get("allout")
        raw_ao = stored.get("allout") if isinstance(stored.get("allout"), dict) else {}
        if isinstance(ao, dict):
            raw_ver = int(raw_ao.get("defaults_version", 0) or 0)
            if raw_ver < 4:
                # Overhaul 2026-12-31: one-time move to the active plan. Only
                # the nine validated rules trade, on the seven active markets.
                ao.update({
                    "symbols": list(DEFAULT_ALLOUT_SYMBOLS),
                    "timeframes": list(DEFAULT_ALLOUT_TIMEFRAMES),
                    "timeframes_custom": False,
                    "slots": DEFAULT_ALLOUT_SLOTS,
                    "style": "all",
                    "setups": [],
                    "min_pf": 0.0,
                    "scope": "all",
                    "legacy_modes": False,
                    "on": True,
                })
            if raw_ver < ALLOUT_DEFAULTS_VERSION:
                ao["defaults_version"] = ALLOUT_DEFAULTS_VERSION
        return merged

    def update_settings(self, user_id: int, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            current = self.settings(user_id)
            for key, value in patch.items():
                if isinstance(value, dict) and isinstance(current.get(key), dict) and key not in {
                    "benched", "blocked_sessions", "latest_levels", "iv_anchor", "fees", "daily", "point_values",
                    "val_blocks", "edge_blocks", "val_reverted", "edge_reverted", "youpick"
                }:
                    current[key].update(value)
                else:
                    current[key] = value
            with self._conn() as c:
                c.execute(
                    "INSERT INTO settings(user_id, json) VALUES(?, ?) "
                    "ON CONFLICT(user_id) DO UPDATE SET json=excluded.json",
                    (user_id, json.dumps(current)),
                )
            self._cache.pop(("settings", user_id), None)
        _cloud_touch()
        return current

    def users_with_background_work(self) -> list[int]:
        out: list[int] = []
        with self._conn() as c:
            rows = c.execute("SELECT user_id, json FROM settings").fetchall()
        for row in rows:
            try:
                s = json.loads(row["json"])
            except ValueError:
                continue
            if s.get("auto_levels") or s.get("brain_auto") or (s.get("allout") or {}).get("on") or s.get("adapt", True):
                out.append(int(row["user_id"]))
        return out

    def _settings_cached(self, user_id: int, ttl: float = 3.0) -> dict[str, Any]:
        key = ("settings", user_id)
        hit = self._cache.get(key)
        now = time.time()
        if hit and now - hit[0] < ttl:
            return hit[1]
        value = self.settings(user_id)
        self._cache[key] = (now, value)
        return value

    # ----- deep permission + approvals -------------------------------------
    def deep_permission(self, user_id: int) -> bool:
        """True when the owner told the bot it may make deep changes by itself."""
        try:
            return bool(self._settings_cached(user_id).get("deep_permission"))
        except Exception:  # noqa: BLE001
            return False

    def set_deep_permission(self, user_id: int, on: bool, store: Any = None) -> dict[str, Any]:
        """Turn deep permission on/off. Turning it on also resolves pending asks."""
        on = bool(on)
        self.update_settings(user_id, {"deep_permission": on})
        self.log_decision(
            user_id, "permission",
            "Deep permission ON: I can disable and change by myself" if on
            else "Deep permission OFF: ask me with a reason first",
        )
        applied: list[dict[str, Any]] = []
        if on:
            for row in self.pending_approvals(user_id):
                try:
                    res = self.resolve_approval(user_id, int(row["id"]), True, store=store)
                    if res.get("ok"):
                        applied.append(res)
                except Exception:  # noqa: BLE001 - one failed request must not block the rest
                    log.exception("Could not auto-apply pending approval %s", row.get("id"))
        return {"on": on, "applied": applied}

    @staticmethod
    def _approval_parse(row: Any) -> dict[str, Any]:
        d = dict(row)
        try:
            d["payload"] = json.loads(d.get("payload") or "{}")
        except Exception:  # noqa: BLE001
            d["payload"] = {}
        d["notified"] = bool(d.get("notified"))
        return d

    def request_approval(self, user_id: int, kind: str, key: str, reason: str, *,
                         title: str = "", payload: dict[str, Any] | None = None,
                         signature: str = "", deny_retry_seconds: float = 24 * 3600) -> int | None:
        """Ask the owner before a deep change. Returns the new approval id, or None when deduped."""
        now = time.time()
        with self._lock:
            with self._conn() as c:
                rows = [dict(r) for r in c.execute(
                    "SELECT id, status, signature, resolved_at FROM approvals "
                    "WHERE user_id=? AND kind=? AND key=? ORDER BY id DESC LIMIT 10",
                    (int(user_id), str(kind), str(key)),
                ).fetchall()]
            for r in rows:
                if r["status"] == "pending":
                    return None
            if rows and rows[0]["status"] == "denied":
                last = rows[0]
                if signature and str(last.get("signature") or "") == str(signature):
                    return None
                if now - float(last.get("resolved_at") or 0.0) < float(deny_retry_seconds):
                    return None
            with self._conn() as c:
                cur = c.execute(
                    "INSERT INTO approvals(user_id, ts, kind, key, title, reason, payload, signature, status, notified) "
                    "VALUES(?,?,?,?,?,?,?,?,'pending',0)",
                    (int(user_id), now, str(kind), str(key), str(title or kind), str(reason),
                     json.dumps(payload or {}), str(signature or "")),
                )
                aid = int(cur.lastrowid)
        try:
            self.log_decision(user_id, "approval_asked", f"{title or kind}: {reason}"[:900])
        except Exception:  # noqa: BLE001
            pass
        return aid

    def pending_approvals(self, user_id: int | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM approvals WHERE status='pending'"
        args: list[Any] = []
        if user_id is not None:
            sql += " AND user_id=?"
            args.append(int(user_id))
        sql += " ORDER BY id ASC"
        with self._conn() as c:
            rows = c.execute(sql, args).fetchall()
        return [self._approval_parse(r) for r in rows]

    def unnotified_approvals(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._conn() as c:
            rows = c.execute(
                "SELECT * FROM approvals WHERE status='pending' AND notified=0 ORDER BY id ASC LIMIT ?",
                (max(1, min(int(limit), 100)),),
            ).fetchall()
        return [self._approval_parse(r) for r in rows]

    def mark_approval_notified(self, approval_id: int) -> None:
        with self._conn() as c:
            c.execute("UPDATE approvals SET notified=1 WHERE id=?", (int(approval_id),))

    def approval_latest(self, user_id: int, kind: str, key: str) -> dict[str, Any] | None:
        with self._conn() as c:
            row = c.execute(
                "SELECT * FROM approvals WHERE user_id=? AND kind=? AND key=? ORDER BY id DESC LIMIT 1",
                (int(user_id), str(kind), str(key)),
            ).fetchone()
        return self._approval_parse(row) if row else None

    def resolve_approval(self, user_id: int, approval_id: int, approved: bool, store: Any = None) -> dict[str, Any]:
        """Apply or deny one pending approval. Only the owner's pending request can resolve."""
        with self._lock:
            with self._conn() as c:
                row = c.execute(
                    "SELECT * FROM approvals WHERE id=? AND user_id=?", (int(approval_id), int(user_id))
                ).fetchone()
            if not row:
                return {"ok": False, "error": "Approval request not found."}
            row = self._approval_parse(row)
            if row["status"] != "pending":
                return {"ok": False, "error": f"This request was already {row['status']}.", "already": True}
            kind = str(row["kind"])
            key = str(row["key"])
            payload = row.get("payload") or {}
            title = str(row.get("title") or "Approval")
            now = time.time()
            summary = ""
            extra: dict[str, Any] = {}
            if approved:
                if kind == "disable_validation":
                    s = self.settings(user_id)
                    blocks = dict(s.get("val_blocks") or {})
                    prior = blocks.get(key)
                    reason = str(payload.get("block_reason") or f"live backtest: {payload.get('mode', '')} on {payload.get('symbol', '')} failed recent data")
                    blocks[key] = {"reason": reason, "ts": now, "title": title}
                    reverted = dict(s.get("val_reverted") or {})
                    reverted.pop(key, None)
                    self.update_settings(user_id, {"val_blocks": blocks, "val_reverted": reverted})
                    summary = f"Disabled {payload.get('mode', 'setup')} on {payload.get('symbol', key)} after live backtest."
                    extra["change_id"] = self.record_change(
                        user_id, "val_disable", "Disabled setup after live backtest",
                        f"{payload.get('mode', 'setup')} on {payload.get('symbol', key)}: {reason}",
                        key=key, before={"block": prior}, after={"block": blocks[key]},
                    )
                elif kind == "disable_edge":
                    s = self.settings(user_id)
                    blocks = dict(s.get("edge_blocks") or {})
                    prior = blocks.get(key)
                    reason = str(payload.get("block_reason") or f"edge gate: {payload.get('mode', '')} on {payload.get('symbol', '')} loses on real trades")
                    blocks[key] = {"reason": reason, "ts": now, "title": title}
                    reverted = dict(s.get("edge_reverted") or {})
                    reverted.pop(key, None)
                    self.update_settings(user_id, {"edge_blocks": blocks, "edge_reverted": reverted})
                    summary = f"Disabled {payload.get('mode', 'setup')} on {payload.get('symbol', key)} after real-trade results."
                    extra["change_id"] = self.record_change(
                        user_id, "edge_disable", "Disabled setup after real trades",
                        f"{payload.get('mode', 'setup')} on {payload.get('symbol', key)}: {reason}",
                        key=key, before={"block": prior}, after={"block": blocks[key]},
                    )
                elif kind == "daily_plan":
                    daily = payload.get("daily") or {}
                    if not isinstance(daily, dict) or not daily:
                        return {"ok": False, "error": "Daily plan data is missing."}
                    old_daily = json.loads(json.dumps(self.settings(user_id).get("daily") or {}))
                    self.update_settings(user_id, {"daily": daily})
                    summary = str(payload.get("report") or "Daily plan applied.")
                    change_bits = list(payload.get("changes") or [])
                    extra["change_id"] = self.record_change(
                        user_id, "daily_plan", "Daily plan changed",
                        "; ".join(change_bits[:8]) or "Daily weights updated.",
                        key=str(payload.get("day") or key),
                        before={"daily": old_daily}, after={"plan": daily.get("plan")},
                    )
                    self.log_decision(user_id, "daily_plan", "Approved: " + summary[:800])
                    self._cache.clear()
                elif kind == "youpick_update":
                    plan = payload.get("plan") or {}
                    if not isinstance(plan, dict) or not plan:
                        return {"ok": False, "error": "You pick plan data is missing."}
                    from bot import youpick
                    applied = youpick.apply_update(store, self, user_id, plan)
                    summary = str(payload.get("summary") or plan.get("report") or "You pick plan applied.")
                    extra["halted"] = bool(plan.get("halted"))
                    if isinstance(applied, dict) and applied.get("change_id"):
                        extra["change_id"] = int(applied["change_id"])
                else:
                    return {"ok": False, "error": f"Unknown approval type: {kind}"}
            else:
                if kind == "daily_plan":
                    d = dict(self.settings(user_id).get("daily") or {})
                    day = str(payload.get("day") or key.split(":")[-1])
                    d["last_report"] = f"Daily plan {day} UTC was not applied. You said no. Current plan stays."
                    self.update_settings(user_id, {"daily": d})
                elif kind == "youpick_update":
                    yp = dict(self.settings(user_id).get("youpick") or {})
                    yp["last_report"] = (f"You pick update for {payload.get('day', 'today')} was not applied. "
                                         "You said no. Current settings stay.")
                    self.update_settings(user_id, {"youpick": yp})
                summary = "Kept current settings. Nothing was disabled or changed."
            with self._conn() as c:
                c.execute(
                    "UPDATE approvals SET status=?, notified=1, resolved_at=? WHERE id=?",
                    ("approved" if approved else "denied", now, int(approval_id)),
                )
        try:
            self.log_decision(
                user_id, "approval_approved" if approved else "approval_denied",
                f"{title}: {summary}"[:900],
            )
        except Exception:  # noqa: BLE001
            pass
        return {"ok": True, "id": int(approval_id), "kind": kind, "approved": bool(approved),
                "title": title, "summary": summary, **extra}

    def reconcile_validation_approvals(self, user_id: int) -> dict[str, Any]:
        """Ask before disabling setups that fail live backtest; clear stale approved blocks."""
        try:
            from bot import live_validation
            cells = live_validation.cells_for_user(user_id)
        except Exception:  # noqa: BLE001
            return {"failed": 0, "asked": 0, "cleared": 0}
        failed: dict[str, dict[str, Any]] = {}
        for c in cells:
            n = int(c.get("n") or 0)
            status = str(c.get("status") or "")
            exp_r = float(c.get("exp_r") or 0.0)
            recent = float(c.get("recent_exp_r") or 0.0)
            if n >= 20 and status == "fail" and exp_r < -0.10 and recent < 0.0:
                key = f"{str(c.get('symbol') or '').upper()}|{c.get('mode')}|{int(c.get('tf') or 0)}"
                failed[key] = c
        st = self._settings_cached(user_id)
        blocks = dict(st.get("val_blocks") or {})
        reverted = dict(st.get("val_reverted") or {})
        cleared = 0
        changed = False
        for key in list(blocks):
            if key not in failed:
                blocks.pop(key, None)
                cleared += 1
                changed = True
                self.close_changes(user_id, "val_disable", key)
        for key in list(reverted):
            if key not in failed:
                reverted.pop(key, None)
                changed = True
        asked = 0
        auto = 0
        auto_new: list[tuple[str, dict[str, Any], str]] = []
        if self.deep_permission(user_id):
            for key, c in failed.items():
                if key in blocks or key in reverted:
                    continue
                sym = str(c.get("symbol") or "")
                mode = str(c.get("mode") or "")
                tf = int(c.get("tf") or 0)
                n = int(c.get("n") or 0)
                exp_r = float(c.get("exp_r") or 0.0)
                recent = float(c.get("recent_exp_r") or 0.0)
                reason = (f"live backtest: {mode} on {sym} failed recent data "
                          f"({exp_r:+.2f}R over {n} trades)")
                block = {"reason": reason, "ts": time.time(), "title": "Auto: deep permission ON"}
                blocks[key] = block
                changed = True
                auto += 1
                auto_new.append((
                    key, block,
                    f"{mode} on {sym} ({tf}s): live backtest failed ({exp_r:+.2f}R over {n} trades; recent {recent:+.2f}R).",
                ))
        else:
            for key, c in failed.items():
                if key in blocks or key in reverted:
                    continue
                sym = str(c.get("symbol") or "")
                mode = str(c.get("mode") or "")
                tf = int(c.get("tf") or 0)
                n = int(c.get("n") or 0)
                exp_r = float(c.get("exp_r") or 0.0)
                recent = float(c.get("recent_exp_r") or 0.0)
                ask_reason = (f"Live backtest failed for {mode} on {sym} ({tf}s): {exp_r:+.2f}R over {n} "
                              f"replay trades; recent {recent:+.2f}R.")
                block_reason = f"live backtest: {mode} on {sym} failed recent data ({exp_r:+.2f}R over {n} trades)"
                aid = self.request_approval(
                    user_id, "disable_validation", key, ask_reason,
                    title="Disable a setup after live backtest?",
                    payload={"symbol": sym, "mode": mode, "tf": tf, "n": n, "exp_r": exp_r,
                             "recent_exp_r": recent, "block_reason": block_reason},
                    signature=f"val:{key}:{n}:{status}:{round(exp_r, 2)}:{round(recent, 2)}",
                )
                if aid:
                    asked += 1
        if changed:
            self.update_settings(user_id, {"val_blocks": blocks, "val_reverted": reverted})
        for key, block, detail in auto_new:
            try:
                self.record_change(
                    user_id, "val_disable", "Auto-disabled setup after live backtest", detail,
                    key=key, before={"block": None}, after={"block": block},
                )
            except Exception:  # noqa: BLE001
                log.exception("auto validation change log failed")
        return {"failed": len(failed), "asked": asked, "cleared": cleared, "auto": auto}

    # ----- change log (what changed, and simple revert) --------------------
    @staticmethod
    def _change_parse(row: Any) -> dict[str, Any]:
        d = dict(row)
        for field in ("before", "after"):
            try:
                d[field] = json.loads(d.get(field) or "{}")
            except Exception:  # noqa: BLE001
                d[field] = {}
        d["reverted"] = bool(d.get("reverted"))
        d["notified"] = bool(d.get("notified"))
        return d

    def record_change(self, user_id: int, kind: str, title: str, summary: str, *,
                      key: str = "", before: dict[str, Any] | None = None,
                      after: dict[str, Any] | None = None) -> int:
        """Remember one deep change so the owner can see it and revert it."""
        with self._lock, self._conn() as c:
            cur = c.execute(
                "INSERT INTO changes(user_id, ts, kind, key, title, summary, before, after, reverted, notified) "
                "VALUES(?,?,?,?,?,?,?,?,0,0)",
                (int(user_id), time.time(), str(kind), str(key), str(title), str(summary)[:1200],
                 json.dumps(before or {}), json.dumps(after or {})),
            )
            cid = int(cur.lastrowid)
        try:
            self.log_decision(user_id, "change", f"#{cid} {title}: {summary}"[:900])
        except Exception:  # noqa: BLE001
            pass
        return cid

    def changes(self, user_id: int, limit: int = 15) -> list[dict[str, Any]]:
        with self._conn() as c:
            rows = c.execute(
                "SELECT * FROM changes WHERE user_id=? ORDER BY id DESC LIMIT ?",
                (int(user_id), max(1, min(int(limit), 100))),
            ).fetchall()
        return [self._change_parse(r) for r in rows]

    def unnotified_changes(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._conn() as c:
            rows = c.execute(
                "SELECT * FROM changes WHERE notified=0 AND reverted=0 ORDER BY id ASC LIMIT ?",
                (max(1, min(int(limit), 100)),),
            ).fetchall()
        return [self._change_parse(r) for r in rows]

    def mark_change_notified(self, change_id: int) -> None:
        with self._conn() as c:
            c.execute("UPDATE changes SET notified=1 WHERE id=?", (int(change_id),))

    def close_changes(self, user_id: int, kind: str, key: str) -> None:
        """Mark old block changes as ended when the block clears by itself."""
        with self._conn() as c:
            c.execute(
                "UPDATE changes SET reverted=1, notified=1 WHERE user_id=? AND kind=? AND key=? AND reverted=0",
                (int(user_id), str(kind), str(key)),
            )

    def revert_change(self, user_id: int, change_id: int, store: Any = None) -> dict[str, Any]:
        """Undo one recorded deep change (block, daily plan or You pick update)."""
        with self._lock:
            with self._conn() as c:
                row = c.execute(
                    "SELECT * FROM changes WHERE id=? AND user_id=?", (int(change_id), int(user_id))
                ).fetchone()
            if not row:
                return {"ok": False, "error": "Change not found."}
            ch = self._change_parse(row)
            if ch["reverted"]:
                return {"ok": False, "error": f"Change #{change_id} was already reverted or ended."}
            kind = str(ch["kind"])
            key = str(ch["key"])
            before = ch.get("before") or {}
            after = ch.get("after") or {}
            now = time.time()
            today = self._day(now)
            summary = ""
            if kind == "val_disable":
                s = self.settings(user_id)
                blocks = dict(s.get("val_blocks") or {})
                current = blocks.get(key)
                expected = after.get("block")
                if current is None:
                    return {"ok": False, "error": f"Change #{change_id} is no longer active. Nothing to revert."}
                if expected is not None and current != expected:
                    return {"ok": False, "error": "A newer change replaced this one. Revert the newest change first."}
                old = before.get("block")
                if old is None:
                    blocks.pop(key, None)
                else:
                    blocks[key] = old
                reverted = dict(s.get("val_reverted") or {})
                reverted[key] = now
                self.update_settings(user_id, {"val_blocks": blocks, "val_reverted": reverted})
                summary = f"Enabled {key} again. I will not block it again for the same failing backtest data."
            elif kind == "edge_disable":
                s = self.settings(user_id)
                blocks = dict(s.get("edge_blocks") or {})
                current = blocks.get(key)
                expected = after.get("block")
                if current is None:
                    return {"ok": False, "error": f"Change #{change_id} is no longer active. Nothing to revert."}
                if expected is not None and current != expected:
                    return {"ok": False, "error": "A newer change replaced this one. Revert the newest change first."}
                old = before.get("block")
                if old is None:
                    blocks.pop(key, None)
                else:
                    blocks[key] = old
                reverted = dict(s.get("edge_reverted") or {})
                reverted[key] = now
                self.update_settings(user_id, {"edge_blocks": blocks, "edge_reverted": reverted})
                summary = f"Enabled {key} again. I will not block it again for the same losing trade results."
            elif kind == "daily_plan":
                old_daily = json.loads(json.dumps(before.get("daily") or {}))
                old_daily["last_day"] = today
                old_daily["last_report"] = f"Reverted change #{change_id}. Previous daily plan is back."
                self.update_settings(user_id, {"daily": old_daily})
                self._cache.clear()
                summary = f"Daily plan restored to the version before change #{change_id}."
            elif kind == "youpick_update":
                old_allout = json.loads(json.dumps(before.get("allout") or {}))
                if old_allout:
                    # Keep the restored settings as they were before the change;
                    # the one-time defaults upgrade must not overwrite them.
                    old_allout["defaults_version"] = ALLOUT_DEFAULTS_VERSION
                old_yp = json.loads(json.dumps(before.get("youpick") or {}))
                old_yp["last_day"] = today
                old_yp["last_report"] = f"Reverted change #{change_id}. Previous You pick settings are back."
                self.update_settings(user_id, {"allout": old_allout, "youpick": old_yp})
                strat = before.get("strategy") or {}
                if store is not None and strat:
                    try:
                        cfg = store.get_user_config(user_id)
                        if cfg is not None:
                            st = cfg.strategy
                            for field, value in strat.items():
                                setattr(st, field, value)
                            store.save_user_config(user_id, cfg)
                    except Exception:  # noqa: BLE001
                        log.exception("You pick revert could not restore strategy config")
                self._cache.clear()
                summary = (f"You pick settings restored to the version before change #{change_id}. "
                           "Setups, markets, risk and daily limits are back.")
            else:
                return {"ok": False, "error": f"Change type {kind} cannot be reverted."}
            with self._conn() as c:
                c.execute("UPDATE changes SET reverted=1, notified=1 WHERE id=?", (int(change_id),))
        try:
            self.log_decision(user_id, "change_reverted", f"Reverted #{change_id}: {summary}"[:900])
        except Exception:  # noqa: BLE001
            pass
        return {"ok": True, "id": int(change_id), "kind": kind, "title": ch["title"], "summary": summary}

    def revert_latest_change(self, user_id: int, store: Any = None) -> dict[str, Any]:
        active = [c for c in self.changes(user_id, limit=30) if not c["reverted"]]
        if not active:
            return {"ok": False, "error": "No active changes to revert."}
        return self.revert_change(user_id, int(active[0]["id"]), store)

    def reset_changes(self, user_id: int, store: Any = None) -> dict[str, Any]:
        """Revert every active change, newest first, back to how it was before them."""
        with self._conn() as c:
            rows = c.execute(
                "SELECT * FROM changes WHERE user_id=? AND reverted=0 ORDER BY id DESC",
                (int(user_id),),
            ).fetchall()
        active = [self._change_parse(r) for r in rows]
        if not active:
            return {"ok": False, "error": "No active changes to reset."}
        reverted: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        for ch in active:
            cid = int(ch["id"])
            try:
                res = self.revert_change(user_id, cid, store)
            except Exception as exc:  # noqa: BLE001 - one change must not stop the reset
                res = {"ok": False, "error": str(exc)}
            if res.get("ok"):
                reverted.append({"id": cid, "kind": str(ch.get("kind") or ""),
                                 "title": str(ch.get("title") or ""),
                                 "summary": str(res.get("summary") or "")})
            else:
                failed.append({"id": cid, "title": str(ch.get("title") or ""),
                               "error": str(res.get("error") or "Could not revert.")})
        try:
            self.log_decision(
                user_id, "changes_reset",
                f"Reset {len(reverted)} changes back to before ({len(failed)} could not be reverted)",
            )
        except Exception:  # noqa: BLE001
            pass
        return {"ok": bool(reverted), "reverted": reverted, "failed": failed,
                "count": len(reverted),
                "error": "" if reverted else "No change could be reverted."}

    # ----- trades ----------------------------------------------------------
    def record_trade(self, **t: Any) -> int:
        closed = float(t.get("closed_at") or time.time())
        hour = int(time.gmtime(float(t.get("opened_at") or closed)).tm_hour)
        net = float(t.get("net", float(t.get("gross", 0.0)) - float(t.get("fees", 0.0))))
        risk = float(t.get("risk_money") or 0.0)
        r = float(t["r"]) if t.get("r") is not None else (net / risk if risk > 0 else 0.0)
        trade_for_ctx = {**t, "closed_at": closed, "net": net, "r": r, "hour": hour}
        context = _merge_trade_context(t.get("context"), trade_for_ctx)
        try:
            narrative.ensure(
                context, symbol=str(t.get("symbol") or ""), side=int(t.get("side") or 0),
                entry=t.get("entry"), stop=t.get("stop_price"), qty=t.get("qty"),
                account=_account_scope(t), note=str(t.get("note") or ""),
                source=str(context.get("source") or "entry"),
            )
        except Exception:  # noqa: BLE001
            pass
        context_json = json.dumps(context, separators=(",", ":"), default=str)
        with self._lock, self._conn() as c:
            cur = c.execute(
                """INSERT INTO trades(user_id, opened_at, closed_at, symbol, broker, is_paper, mode, tf,
                    side, qty, entry, exit, gross, fees, net, risk_money, r, exit_reason, quality,
                    risk_mult, hour, block, levels_set, allout, note, executed, setup_label,
                    flip_from_side, stop_price, context_json)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    int(t["user_id"]), t.get("opened_at"), closed, t.get("symbol"), t.get("broker"),
                    1 if t.get("is_paper") else 0, t.get("mode"), int(t.get("tf") or 0),
                    int(t.get("side") or 0), float(t.get("qty") or 0.0), float(t.get("entry") or 0.0),
                    float(t.get("exit") or 0.0), float(t.get("gross") or 0.0), float(t.get("fees") or 0.0),
                    net, risk, r, t.get("exit_reason") or "", float(t.get("quality") or 0.0),
                    float(t.get("risk_mult") or 1.0), hour, hour // SESSION_HOURS,
                    1 if t.get("levels_set") else 0, 1 if t.get("allout") else 0, (t.get("note") or "")[:200],
                    1 if t.get("executed") else 0, (t.get("setup_label") or "")[:64],
                    int(t.get("flip_from_side") or 0), float(t.get("stop_price") or 0.0), context_json,
                ),
            )
            self._cache = {k: v for k, v in self._cache.items() if k[0] == "settings"}
            trade_id = int(cur.lastrowid)
        try:  # online neural learning: never allowed to break trade recording
            self._neural.learn(int(t["user_id"]), neural.features_from_trade({
                **trade_for_ctx, "id": trade_id,
                "opened_at": t.get("opened_at") or closed, "closed_at": closed,
                "context": context, "setup_label": (t.get("setup_label") or ""),
            }), 1.0 if net > 0 else 0.0)
        except Exception:  # noqa: BLE001
            log.debug("neural learn failed", exc_info=True)
        _cloud_touch()
        return trade_id

    # ----- neural network (pure-python MLP, see bot/neural.py) -------------
    def neural_score(self, user_id: int, features: dict[str, Any]) -> float:
        """Predicted win probability (0..1) for a setup's features; 0.5 with little data."""
        try:
            return self._neural.predict(user_id, features or {})
        except Exception:  # noqa: BLE001
            return 0.5

    def neural_learn(self, user_id: int, features: dict[str, Any], win: bool | float) -> float:
        """One manual learning step (used by tests and backfills); returns the prediction before the update."""
        try:
            return self._neural.learn(user_id, features or {}, 1.0 if win else 0.0)
        except Exception:  # noqa: BLE001
            return 0.5

    def neural_state(self, user_id: int) -> dict[str, Any]:
        """Shape for the Mainframe neural panel: samples, accuracy, loss, skill, real trace."""
        try:
            return self._neural.state(user_id)
        except Exception:  # noqa: BLE001
            return {"enabled": False, "samples": 0, "accuracy": 0.0, "loss": 0.0,
                    "input_dim": 0, "hidden_dim": 0, "weights_norm": 0.0, "updated": 0.0,
                    "ready": False, "active": False, "trusted": False, "min_samples": neural.MIN_SAMPLES_FOR_SCORE,
                    "samples_until_active": neural.MIN_SAMPLES_FOR_SCORE, "confidence": 0.0,
                    "score_weight": 0.0, "eval_samples": 0, "eval_correct": 0, "wins": 0, "losses": 0,
                    "eval": {"n": 0, "skill": 0.0, "accuracy": 0.0, "brier": 0.0, "enough": False},
                    "recent": [], "last_trace": {}}

    def neural_explain(self, user_id: int, features: dict[str, Any]) -> dict[str, Any]:
        """Prediction plus real hidden-neuron trace for a setup. Never raises."""
        try:
            return self._neural.explain(user_id, features or {})
        except Exception:  # noqa: BLE001
            return {"p": 0.5, "active": False, "trace": {}}

    def neural_adjustment(self, user_id: int, symbol: str, mode: str, tf: int, hour: int, *,
                          quality: float | None = None, side: int | None = None,
                          opened_at: float | None = None, market: dict[str, Any] | None = None,
                          setup_label: str | None = None,
                          account: str | None = None) -> dict[str, Any]:
        """Real neural output for one setup, gated by samples + recent skill.

        Returns a small score tilt (-0.25..0.25) and risk multiplier (0.85..1.15).
        It is neutral (0 / 1.0) until the net has 30+ samples and its recent
        out-of-sample predictions beat the base-rate guess.
        """
        neutral = {"active": False, "p": 0.5, "edge": 0.0, "score": 0.0, "mult": 1.0,
                   "samples": 0, "skill": 0.0, "reason": "warming up", "trace": {}}
        try:
            if not self._settings_cached(user_id).get("adapt", True):
                return {**neutral, "reason": "adapt off"}
            st = self._neural.state(user_id)
            samples = int(st.get("samples", 0))
            skill = float(((st.get("eval") or {}).get("skill")) or 0.0)
            if not st.get("active"):
                why = (f"warming up {samples}/{neural.MIN_SAMPLES_FOR_SCORE}" if samples < neural.MIN_SAMPLES_FOR_SCORE
                       else "recent predictions have no skill yet")
                return {**neutral, "samples": samples, "skill": skill, "reason": why}
            ts = float(opened_at or time.time())
            mkt = market if isinstance(market, dict) else {}
            feat = neural.features_for_setup(
                mode=mode, symbol=symbol, tf=int(tf or 0), hour=int(hour or 0),
                dow=time.gmtime(ts).tm_wday, side=side, quality=quality,
                setup_label=setup_label, trend=mkt.get("trend"),
                volatility=mkt.get("volatility"), account=account,
            )
            ex = self._neural.explain(user_id, feat)
            if not ex.get("active"):
                return {**neutral, "samples": samples, "skill": skill, "reason": "no recent skill"}
            p = float(ex.get("p", 0.5))
            edge = max(-1.0, min(1.0, (p - 0.5) * 2.0))
            return {
                "active": True, "p": round(p, 4), "edge": round(edge, 4),
                "score": round(0.25 * edge, 4),
                "mult": round(max(0.85, min(1.15, 1.0 + 0.15 * edge)), 4),
                "samples": samples, "skill": round(skill, 4),
                "reason": f"neural {p * 100:.0f}% win prob (n={samples}, skill {skill:+.2f})",
                "trace": ex.get("trace") or {},
            }
        except Exception:  # noqa: BLE001 - learning must never break a trade
            return neutral

    def entry_context(self, user_id: int, symbol: str, mode: str, tf: int, hour: int, *,
                      side: int = 0, quality: float = 0.0, account: str = "",
                      setup_label: str = "", market: dict[str, Any] | None = None,
                      risk_mult: float = 1.0, risk_why: str = "", scan: Any = True,
                      now: float | None = None, planned_rr: float | None = None,
                      note: str = "", source: str = "entry") -> dict[str, Any]:
        """Full context saved with every trade: strategy, market data and edge snapshot."""
        now_ts = float(now if now is not None else time.time())
        h = int(hour) if hour is not None else int(time.gmtime(now_ts).tm_hour)
        block = h // SESSION_HOURS
        session = f"{block * SESSION_HOURS:02d}-{block * SESSION_HOURS + SESSION_HOURS:02d} UTC"
        mkt = dict(market) if isinstance(market, dict) else {}
        mkt.setdefault("session", session)
        mkt.setdefault("hour_utc", h)
        mkt.setdefault("dow", int(time.gmtime(now_ts).tm_wday))
        mkt.setdefault("asset_class", _trade_asset_class(symbol))
        mkt.setdefault("trend", "unknown")
        mkt.setdefault("volatility", "unknown")
        edge: dict[str, Any] = {"account": str(account or "unknown"),
                                "risk_mult": round(_num(risk_mult, 1.0), 3),
                                "reason": str(risk_why or "")[:180], "source": "prior"}
        try:
            g = self._grouped(user_id, paper_scan=scan)
            arm = g["arm"].get((mode, symbol, int(tf or 0)))
            mode_sym = g["mode_sym"].get((mode, symbol))
            st = arm if arm and int(arm.get("n") or 0) > 0 else mode_sym
            if st and int(st.get("n") or 0) > 0:
                edge.update({
                    "n": int(st.get("n") or 0),
                    "exp_r": round(_num(st.get("exp_r")), 3),
                    "win_rate": round(_num(st.get("wr")), 3),
                    "score": round(edge_score(st), 3),
                    "source": "arm" if st is arm else "mode_sym",
                })
        except Exception:  # noqa: BLE001 - context must never block an entry
            pass
        ctx: dict[str, Any] = {
            "version": 1,
            "source": str(source or "entry"),
            "strategy": {
                "mode": str(mode or ""), "setup_label": str(setup_label or "")[:64],
                "tf": int(tf or 0), "side": int(side or 0),
                "quality": round(_num(quality), 4),
                "planned_rr": round(_num(planned_rr), 3) if planned_rr not in (None, "") else None,
                "note": str(note or "")[:200],
            },
            "market": mkt,
            "edge": edge,
        }
        try:
            feat = neural.features_from_trade({
                "mode": mode, "symbol": symbol, "tf": tf, "opened_at": now_ts,
                "side": side, "quality": quality, "setup_label": setup_label,
                "context": ctx,
            })
            ex = self._neural.explain(user_id, feat)
            edge["neural"] = {"p": round(float(ex.get("p") or 0.5), 4),
                              "active": bool(ex.get("active"))}
        except Exception:  # noqa: BLE001
            pass
        try:
            narrative.attach(ctx, symbol=symbol, side=side, entry=mkt.get("price"),
                             qty=0.0, account=account, source=source, note=note)
        except Exception:  # noqa: BLE001 - narrative must never block an entry
            pass
        return ctx

    def _validation_cell(self, user_id: int, symbol: str, mode: str, tf: int) -> dict[str, Any] | None:
        """Latest background backtest cell for this setup+market, if any."""
        try:
            from bot import live_validation
            return live_validation.lookup(user_id, symbol, mode, tf)
        except Exception:  # noqa: BLE001
            return None

    def _validation_adjustment(self, user_id: int, symbol: str, mode: str, tf: int) -> tuple[float, str, bool]:
        """(risk multiplier, reason, block). Conservative: needs real replay trades."""
        cell = self._validation_cell(user_id, symbol, mode, tf)
        if not cell:
            return 1.0, "", False
        n = int(cell.get("n") or 0)
        status = str(cell.get("status") or "")
        exp_r = float(cell.get("exp_r") or 0.0)
        recent = float(cell.get("recent_exp_r") or 0.0)
        key = f"{str(cell.get('symbol') or symbol).upper()}|{cell.get('mode') or mode}|{int(cell.get('tf') or tf or 0)}"
        st = self._settings_cached(user_id)
        blocks = dict(st.get("val_blocks") or {})
        reverted = dict(st.get("val_reverted") or {})
        failing = n >= 20 and status == "fail" and exp_r < -0.10 and recent < 0.0
        if not failing:
            if key in blocks or key in reverted:
                try:
                    if key in blocks:
                        blocks.pop(key, None)
                        self.close_changes(user_id, "val_disable", key)
                    reverted.pop(key, None)
                    self.update_settings(user_id, {"val_blocks": blocks, "val_reverted": reverted})
                except Exception:  # noqa: BLE001
                    pass
            if n < 20:
                return 1.0, "", False
            if status == "weak":
                return 0.8, f"live backtest weak {exp_r:+.2f}R", False
            if status == "strong" and exp_r > 0.05:
                return 1.08, f"live backtest strong {exp_r:+.2f}R", False
            return 1.0, "", False
        if key in reverted:
            return 1.0, "", False
        block_reason = f"live backtest: {mode} on {symbol} failed recent data ({exp_r:+.2f}R over {n} trades)"
        stored = blocks.get(key)
        if stored:
            why = stored.get("reason") if isinstance(stored, dict) else str(stored)
            return 0.0, str(why or block_reason), True
        if self.deep_permission(user_id):
            block = {"reason": block_reason, "ts": time.time(), "title": "Auto: deep permission ON"}
            blocks[key] = block
            reverted.pop(key, None)
            self.update_settings(user_id, {"val_blocks": blocks, "val_reverted": reverted})
            self.record_change(
                user_id, "val_disable", "Auto-disabled setup after live backtest",
                f"{mode} on {symbol}: live backtest failed ({exp_r:+.2f}R over {n} trades; recent {recent:+.2f}R).",
                key=key, before={"block": None}, after={"block": block},
            )
            return 0.0, block_reason, True
        # Deep permission is off: ask first and do not disable anything while pending.
        try:
            ask_reason = (f"Live backtest failed for {mode} on {symbol} ({int(tf or 0)}s): {exp_r:+.2f}R over {n} "
                          f"replay trades; recent {recent:+.2f}R.")
            self.request_approval(
                user_id, "disable_validation", key, ask_reason,
                title="Disable a setup after live backtest?",
                payload={"symbol": symbol, "mode": mode, "tf": int(tf or 0), "n": n, "exp_r": exp_r,
                         "recent_exp_r": recent, "block_reason": block_reason},
                signature=f"val:{key}:{n}:{status}:{round(exp_r, 2)}:{round(recent, 2)}",
            )
        except Exception:  # noqa: BLE001
            log.debug("validation approval ask failed", exc_info=True)
        return 1.0, "", False

    def validation_block(self, user_id: int, symbol: str, mode: str, tf: int) -> tuple[bool, str]:
        """True when recent background replay says this setup is failing on this market."""
        try:
            if not self._settings_cached(user_id).get("adapt", True):
                return False, ""
            _mult, why, block = self._validation_adjustment(user_id, symbol, mode, tf)
            return bool(block), why
        except Exception:  # noqa: BLE001 - learning must never break trading
            return False, ""

    def neural_reset(self, user_id: int) -> None:
        try:
            self._neural.reset(user_id)
        except Exception:  # noqa: BLE001
            pass

    def trades(self, user_id: int, *, symbol: str | None = None, since_id: int = 0) -> list[dict[str, Any]]:
        sql = "SELECT * FROM trades WHERE user_id=? AND id>?"
        args: list[Any] = [user_id, since_id]
        if symbol:
            sql += " AND symbol=?"
            args.append(symbol)
        sql += " ORDER BY closed_at ASC, id ASC"
        out: list[dict[str, Any]] = []
        with self._conn() as c:
            for r in c.execute(sql, args).fetchall():
                row = dict(r)
                row["context"] = _merge_trade_context(row.get("context_json"), row)
                try:
                    narrative.ensure(
                        row["context"], symbol=str(row.get("symbol") or ""),
                        side=int(row.get("side") or 0), entry=row.get("entry"),
                        stop=row.get("stop_price"), qty=row.get("qty"),
                        account=_account_scope(row), note=str(row.get("note") or ""),
                        source=str(row["context"].get("source") or "history"),
                    )
                except Exception:  # noqa: BLE001
                    pass
                out.append(row)
        return out

    def count_trades(self, user_id: int) -> int:
        with self._conn() as c:
            return int(c.execute("SELECT COUNT(*) FROM trades WHERE user_id=?", (user_id,)).fetchone()[0])

    def max_trade_id(self, user_id: int) -> int:
        with self._conn() as c:
            return int(c.execute("SELECT COALESCE(MAX(id),0) FROM trades WHERE user_id=?", (user_id,)).fetchone()[0])

    # ----- analytics -------------------------------------------------------
    def _grouped(self, user_id: int, *, paper_scan: bool | str | None = None) -> dict[str, Any]:
        """Cached grouped stats: arms (mode,symbol,tf), modes, sessions, symbols."""
        key = ("grouped", user_id, paper_scan)
        hit = self._cache.get(key)
        now = time.time()
        if hit and now - hit[0] < 20.0:
            return hit[1]
        rows = self.trades(user_id)
        if paper_scan == "real":      # AllOut orders really sent to a demo/live account
            rows = [r for r in rows if r["allout"] and r.get("executed")]
        elif paper_scan is True:      # AllOut simulated fills
            rows = [r for r in rows if r["allout"] and r["is_paper"] and not r.get("executed")]
        elif paper_scan is False:
            rows = [r for r in rows if not r["allout"]]
        buckets: dict[str, dict[Any, list[dict[str, Any]]]] = {"arm": {}, "mode_sym": {}, "mode": {}, "session": {},
                                                         "sess_sym": {}, "hour_sym": {}, "symbol": {}}
        for r in rows:
            mode, sym, tf, blk = r["mode"], r["symbol"], r["tf"], r["block"]
            buckets["arm"].setdefault((mode, sym, tf), []).append(r)
            buckets["mode_sym"].setdefault((mode, sym), []).append(r)
            buckets["mode"].setdefault(mode, []).append(r)
            buckets["session"].setdefault(blk, []).append(r)
            buckets["sess_sym"].setdefault((sym, blk), []).append(r)
            hr = r.get("hour")
            if hr is None:
                hr = time.gmtime(float(r.get("opened_at") or r["closed_at"])).tm_hour
            buckets["hour_sym"].setdefault((sym, int(hr)), []).append(r)
            buckets["symbol"].setdefault(sym, []).append(r)
        data = {
            kind: {k: group_stats(v, prior_wr=PRIOR_WR.get(k if isinstance(k, str) else (k[0] if kind in {"arm", "mode_sym"} else ""), 0.5))
                   for k, v in groups.items()}
            for kind, groups in buckets.items()
        }
        data["rows"] = len(rows)
        self._cache[key] = (now, data)
        return data

    def paper_totals(self, user_id: int, day_start: float, scope: str = "sim") -> tuple[float, float, int, float]:
        """AllOut ledger for one execution scope: sim (simulated), demo or live (real orders).

        Scopes never mix, so a live daily-loss limit only counts live trades.
        """
        where = {
            "sim": "allout=1 AND COALESCE(executed,0)=0 AND is_paper=1",
            "demo": "allout=1 AND executed=1 AND is_paper=1",
            "live": "allout=1 AND executed=1 AND is_paper=0",
        }[scope]
        with self._conn() as c:
            row = c.execute(
                f"""SELECT COALESCE(SUM(CASE WHEN closed_at >= ? THEN net ELSE 0 END), 0),
                          COALESCE(SUM(CASE WHEN closed_at >= ? THEN fees ELSE 0 END), 0),
                          COUNT(CASE WHEN COALESCE(opened_at, closed_at) >= ? THEN 1 END),
                          COALESCE(SUM(net), 0)
                   FROM trades WHERE user_id=? AND {where}""",
                (day_start, day_start, day_start, user_id),
            ).fetchone()
        return float(row[0]), float(row[1]), int(row[2]), float(row[3])

    def paper_rank(self, user_id: int, symbol: str, mode: str, tf: int,
                   hour: int, scan: bool | str = True, quality: float | None = None,
                   side: int | None = None, account: str | None = None,
                   apply_opposite: bool = True, setup_label: str | None = None,
                   now: float | None = None, market: dict[str, Any] | None = None) -> tuple[float | None, float, str]:
        """Rank only this scanner's net fills (simulated, or "real" account fills), using neutral priors."""
        if not self._settings_cached(user_id).get("adapt", True):
            return 0.0, 1.0, "adapt off"
        # The daily plan is written by the Telegram daily loop, which turns the
        # bot off while settings change and back on after (see EngineManager.
        # apply_settings_change). Scans only read the saved plan here.
        grouped = self._grouped(user_id, paper_scan=scan)
        arm = grouped["arm"].get((mode, symbol, tf))
        market_mode = grouped["mode_sym"].get((mode, symbol))
        session = grouped["sess_sym"].get((symbol, hour // SESSION_HOURS))
        hour_st = grouped.get("hour_sym", {}).get((symbol, int(hour) % 24))
        source = arm if arm and arm["n"] >= SCALE_MIN_ARM_TRADES else market_mode
        # Skipped-move shadows: if this skipped setup kept winning without us,
        # bring it back at half size instead of staying blind to it.
        sh = self._shadow_evidence(user_id, symbol, mode)
        revive = bool(sh and int(sh.get("n") or 0) >= 3
                      and float(sh.get("avg_r") or 0.0) > 0.08
                      and float(sh.get("recent_r") or 0.0) > 0.0)
        revived: list[str] = []
        if session and session["n"] >= MIN_SESSION_TRADES and session["exp_r"] < -0.15 and session["recent_exp"] < -0.10:
            if not revive:
                return None, 0.0, f"{symbol}: weak {hour // SESSION_HOURS * SESSION_HOURS:02d} UTC block."
            revived.append("session")
        if source and source["n"] >= MIN_ARM_TRADES_FOR_SCALE and source["exp_r"] < -0.15 and source["recent_exp"] < -0.10:
            if not revive:
                return None, 0.0, f"{symbol} {mode}: negative net paper expectancy."
            revived.append("setup")
        n = arm["n"] if arm else 0
        mean = edge_score(source) if source else 0.0
        explore = min(0.25, 0.10 * math.sqrt(math.log(grouped["rows"] + 2) / (n + 1)))
        reasons: list[str] = []
        if source and source["n"] >= SCALE_MIN_ARM_TRADES:
            mult = edge_multiplier(source, slope=5.0, lo=0.4, hi=2.2)
            if abs(mult - 1.0) > 0.01:
                reasons.append(f"edge {mult:.2f}x")
        else:
            mult = 0.5              # untested arm: explore at half size
        # Same clock time (4h block and hour of day): more risk where it wins, less where it loses.
        if session and session["n"] >= MIN_SESSION_TRADES_SCALE:
            sm = edge_multiplier(session, slope=5.0, lo=0.4, hi=1.8, k=10.0)
            if abs(sm - 1.0) > 0.01:
                mult *= sm
                reasons.append(f"session {sm:.2f}x")
        if hour_st and hour_st["n"] >= MIN_HOUR_TRADES_SCALE:
            hm = edge_multiplier(hour_st, slope=4.0, lo=0.5, hi=1.6)
            if abs(hm - 1.0) > 0.01:
                mult *= hm
                reasons.append(f"hour {hm:.2f}x")
        dmult, dwhy = self._plan_weight(user_id, symbol, mode, hour, time.time())
        if dmult <= 0:
            if not revive:
                return None, 0.0, dwhy
            dmult = 0.5
            dwhy = "plan skip (missed winners revive)"
            revived.append("plan")
        mult *= dmult
        if abs(dmult - 1.0) > 0.01:
            reasons.append(f"plan {dmult:.2f}x" if not revived else str(dwhy))
        # Live background backtest on current price data: weak edges lose size,
        # failed edges are skipped; strong verified edges get a small boost.
        vmult, vwhy, vblock = self._validation_adjustment(user_id, symbol, mode, tf)
        if vblock:
            if not revive:
                return None, 0.0, vwhy
            vmult, vwhy, vblock = 0.5, "backtest block (missed winners revive)", False
            revived.append("backtest")
        if vmult != 1.0:
            mult *= vmult
            if vwhy:
                reasons.append(vwhy)
        # Big-loss opposite-side study: cut risk on the side that keeps losing
        # while the other side keeps winning. Strong evidence flips in AllOut.
        if apply_opposite:
            try:
                from bot import discovery
                _opp = discovery.opposite_side_plan(
                    user_id, symbol, mode, int(side or 0), tf, now=now,
                    account=account, setup_label=setup_label, hour=hour)
            except Exception:  # noqa: BLE001
                _opp = {}
            if isinstance(_opp, dict) and _opp.get("action") == "trim" and not revive:
                mult *= 0.6
                reasons.append(f"opposite side won {int(_opp.get('hits') or 0)}/"
                               f"{int(_opp.get('n') or 0)} big losses: risk cut")
        # Path review: bigger size only where winners had spare room, smaller
        # size where losses gave back gains or overran the planned risk.
        try:
            from bot import discovery
            _ep = discovery.exit_plan(user_id, symbol, mode, tf, account=account,
                                      setup_label=setup_label, hour=hour)
            _rs = float(_ep.get("risk_scale") or 1.0)
            if abs(_rs - 1.0) > 0.005:
                mult *= _rs
                reasons.append(f"risk fit {_rs:.2f}x")
        except Exception:  # noqa: BLE001
            pass
        # The neural net only acts after 30+ trades and recent real skill.
        n_adj = self.neural_adjustment(user_id, symbol, mode, tf, hour, quality=quality, side=side,
                                       market=market, setup_label=setup_label, account=account)
        score = mean + explore + 0.15 * (dmult - 1.0) + float(n_adj.get("score") or 0.0)
        if n_adj.get("active") and abs(float(n_adj.get("mult") or 1.0) - 1.0) > 0.005:
            mult *= float(n_adj.get("mult") or 1.0)
            if n_adj.get("reason"):
                reasons.append(str(n_adj["reason"]))
        if revive and revived:
            score += 0.15
            mult = max(mult, 0.5)
            reasons.append(
                f"missed winners revive: {int(sh.get('wins') or 0)}/{int(sh.get('n') or 0)} "
                f"shadow wins (+{float(sh.get('avg_r') or 0.0):.2f}R)")
        return score, _clamp(mult, RISK_MIN_MULT, RISK_MAX_MULT), "; ".join(reasons)

    def _shadow_evidence(self, user_id: int, symbol: str, mode: str) -> dict[str, Any] | None:
        try:
            from bot import discovery
            return discovery.shadow_evidence(user_id, symbol, mode)
        except Exception:  # noqa: BLE001
            return None

    def arm_score(self, user_id: int, symbol: str, mode: str, tf: int) -> float:
        """Expected net R for an arm: arm data if present, else mode+symbol, else the prior."""
        g = self._grouped(user_id)
        st = g["arm"].get((mode, symbol, tf))
        if st and st["n"] >= 8:
            return shrunk_r(st, mode)
        st = g["mode_sym"].get((mode, symbol))
        if st and st["n"] >= 8:
            return shrunk_r(st, mode)
        return prior_r(mode)

    def risk_multiplier(self, user_id: int, symbol: str, mode: str, tf: int, hour: int, *,
                        quality: float | None = None, side: int | None = None,
                        opened_at: float | None = None, market: dict[str, Any] | None = None,
                        setup_label: str | None = None,
                        account: str | None = None) -> tuple[float, str]:
        """(multiplier, reason). 1.0 until there is enough data."""
        s = self._settings_cached(user_id)
        if not s.get("adapt", True):
            return 1.0, "adapt off"
        g = self._grouped(user_id, paper_scan=False)
        m_arm, why = 1.0, []
        st = g["arm"].get((mode, symbol, tf))
        if not st or st["n"] < SCALE_MIN_ARM_TRADES:
            alt = g["mode_sym"].get((mode, symbol))
            st = alt if alt and alt["n"] >= SCALE_MIN_ARM_TRADES else None
        if st and st["n"] >= SCALE_MIN_ARM_TRADES:
            m_arm = edge_multiplier(st, slope=5.0, lo=0.4, hi=2.2)
            why.append(f"strategy {m_arm:.2f}x")
        m_sess = 1.0
        ss = g["sess_sym"].get((symbol, hour // SESSION_HOURS))
        if ss and ss["n"] >= MIN_SESSION_TRADES_SCALE:
            m_sess = edge_multiplier(ss, slope=5.0, lo=0.4, hi=1.8, k=10.0)
            why.append(f"session {m_sess:.2f}x")
        m_hour = 1.0
        hs = g.get("hour_sym", {}).get((symbol, int(hour) % 24))
        if hs and hs["n"] >= MIN_HOUR_TRADES_SCALE:
            m_hour = edge_multiplier(hs, slope=4.0, lo=0.5, hi=1.6)
            why.append(f"hour {m_hour:.2f}x")
        vmult, vwhy, _vblock = self._validation_adjustment(user_id, symbol, mode, tf)
        if vmult != 1.0:
            why.append(vwhy)
            if vmult <= 0:
                vmult = 0.5
        m_fit = 1.0
        try:
            from bot import discovery
            _ep = discovery.exit_plan(user_id, symbol, mode, tf, account=account,
                                      setup_label=setup_label, hour=hour, opened_at=opened_at)
            m_fit = float(_ep.get("risk_scale") or 1.0)
            if abs(m_fit - 1.0) > 0.005:
                why.append(f"risk fit {m_fit:.2f}x")
        except Exception:  # noqa: BLE001
            pass
        n_adj = self.neural_adjustment(user_id, symbol, mode, tf, hour, quality=quality,
                                        side=side, opened_at=opened_at, market=market,
                                        setup_label=setup_label, account=account)
        nmult = float(n_adj.get("mult") or 1.0)
        if n_adj.get("active") and nmult != 1.0:
            why.append(f"neural {float(n_adj.get('p', 0.5)) * 100:.0f}%")
        return _clamp(m_arm * m_sess * m_hour * m_fit * max(0.5, vmult) * nmult,
                      RISK_MIN_MULT, RISK_MAX_MULT), ", ".join(why) or "learning"

    def entry_allowed(self, user_id: int, symbol: str, mode: str, hour: int) -> tuple[bool, str]:
        s = self._settings_cached(user_id)
        if not s.get("adapt", True):
            return True, ""
        now = time.time()
        if float(s["benched"].get(f"{mode}|{symbol}", 0)) > now:
            return False, f"{mode} benched on {symbol}"
        if float(s["blocked_sessions"].get(f"{symbol}|{hour // SESSION_HOURS}", 0)) > now:
            return False, f"session {hour // SESSION_HOURS * SESSION_HOURS:02d}-{hour // SESSION_HOURS * SESSION_HOURS + SESSION_HOURS:02d} UTC skipped on {symbol}"
        return self._edge_gate(user_id, symbol, mode, s)

    # ----- edge gate: evidence-only, never LLM text ------------------------
    _gate_seen: dict[str, int] = {}
    _gate_logged: dict[str, float] = {}

    def _edge_gate(self, user_id: int, symbol: str, mode: str, s: dict[str, Any]) -> tuple[bool, str]:
        """Block a setup+market only when the data says it loses (n>=GATE_MIN_N, lower-confidence
        expectancy < 0, expectancy < -0.1R, recent 20 also negative). Every 5th attempt is let through as a
        probe so the stats can recover. Off with MAINFRAME_GATE=off or adapt=off."""
        if os.getenv("MAINFRAME_GATE", "on").strip().lower() == "off":
            return True, ""
        try:
            st = self._grouped(user_id, paper_scan=False)["mode_sym"].get((mode, symbol))
            block_key = f"{mode}|{symbol}"
            blocks = dict(s.get("edge_blocks") or {})
            reverted = dict(s.get("edge_reverted") or {})
            failing = bool(st and st["n"] >= GATE_MIN_N and st["exp_lcb"] is not None
                           and st["exp_lcb"] < 0 and st["exp_r"] < -0.1 and st["recent_exp"] < 0)
            if not failing:
                if block_key in blocks or block_key in reverted:
                    try:
                        if block_key in blocks:
                            blocks.pop(block_key, None)
                            self.close_changes(user_id, "edge_disable", block_key)
                        reverted.pop(block_key, None)
                        self.update_settings(user_id, {"edge_blocks": blocks, "edge_reverted": reverted})
                    except Exception:  # noqa: BLE001
                        pass
                return True, ""
            if block_key in reverted:
                return True, ""
            key = f"{user_id}|{mode}|{symbol}"
            now = time.time()
            why = (f"edge gate: {mode} on {symbol} is {st['exp_r']:+.2f}R over {st['n']} trades "
                   f"(lower bound {st['exp_lcb']:+.2f}R)")
            stored = blocks.get(block_key)
            if stored:
                reason = stored.get("reason") if isinstance(stored, dict) else str(stored)
                why = str(reason or why)
                if now - self._gate_logged.get(key, 0) > 1800:
                    self._gate_logged[key] = now
                    self.log_decision(user_id, "edge_gate", why + " [approved]")
                return False, why
            if self.deep_permission(user_id):
                block = {"reason": why, "ts": now, "title": "Auto: deep permission ON"}
                blocks[block_key] = block
                reverted.pop(block_key, None)
                self.update_settings(user_id, {"edge_blocks": blocks, "edge_reverted": reverted})
                self.record_change(
                    user_id, "edge_disable", "Auto-disabled setup after real trades",
                    f"{mode} on {symbol}: {why}", key=block_key,
                    before={"block": None}, after={"block": block},
                )
                if now - self._gate_logged.get(key, 0) > 1800:
                    self._gate_logged[key] = now
                    self.log_decision(user_id, "edge_gate", why + " [auto: deep permission ON]")
                return False, why
            # Deep permission is off: ask first, keep trading as usual while pending.
            try:
                ask = (f"Real trades show {mode} on {symbol} is losing: {st['exp_r']:+.2f}R over {st['n']} trades; "
                       f"lower bound {st['exp_lcb']:+.2f}R.")
                self.request_approval(
                    user_id, "disable_edge", block_key, ask,
                    title="Disable a setup after real trades?",
                    payload={"symbol": symbol, "mode": mode, "n": st["n"], "exp_r": st["exp_r"],
                             "exp_lcb": st["exp_lcb"], "block_reason": why},
                    signature=f"edge:{block_key}:{st['n']}:{round(st['exp_r'], 2)}:{round(st['exp_lcb'], 2)}:{round(st['recent_exp'], 2)}",
                )
            except Exception:  # noqa: BLE001
                log.debug("edge approval ask failed", exc_info=True)
            return True, ""
        except Exception:  # noqa: BLE001
            log.debug("edge gate error", exc_info=True)
            return True, ""

    # ----- decisions log ---------------------------------------------------
    def log_decision(self, user_id: int, kind: str, detail: str) -> None:
        with self._lock, self._conn() as c:
            c.execute("INSERT INTO decisions(user_id, ts, kind, detail) VALUES(?,?,?,?)", (user_id, time.time(), kind, detail))
        _cloud_touch()

    def decisions(self, user_id: int, limit: int = 8) -> list[dict[str, Any]]:
        with self._conn() as c:
            rows = c.execute("SELECT * FROM decisions WHERE user_id=? ORDER BY id DESC LIMIT ?", (user_id, limit)).fetchall()
        return [dict(r) for r in rows]

    # ----- review (learning -> decisions) -----------------------------------
    def review(self, user_id: int, ctx: dict[str, Any]) -> dict[str, Any]:
        """Evaluate stats and return recommended actions. Does not apply them."""
        s = self.settings(user_id)
        min_t, trial = int(s["min_trades"]), int(s["trial_trades"])
        symbol, cur_mode = ctx["symbol"], ctx["mode"]
        is_paper = bool(ctx.get("is_paper"))
        now = time.time()
        rows = [r for r in self.trades(user_id, symbol=symbol) if not r["allout"]]
        by_mode: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            by_mode.setdefault(r["mode"], []).append(r)
        stats = {m: group_stats(v, prior_wr=PRIOR_WR.get(m, 0.5)) for m, v in by_mode.items()}
        benched = {k for k, v in s["benched"].items() if float(v) > now}
        actions: list[dict[str, Any]] = []

        # 1) bench a clear loser
        cur = stats.get(cur_mode)
        bench_now = False
        if cur:
            if cur["n"] >= min_t and cur["exp_lcb"] is not None and cur["exp_lcb"] < 0 and cur["recent_exp"] < 0:
                bench_now = True
                reason = f"net {cur['exp_r']:+.2f}R/trade (LCB {cur['exp_lcb']:+.2f}) over {cur['n']} trades"
            elif cur["n"] >= 15 and cur["exp_r"] < -0.4:
                bench_now = True
                reason = f"losing {cur['exp_r']:+.2f}R/trade over {cur['n']} trades"
            if bench_now:
                actions.append({"kind": "bench", "mode": cur_mode, "symbol": symbol, "days": 7, "reason": reason})

        # 2) pick the best strategy
        pool = [m for m in ctx.get("available_modes", []) if f"{m}|{symbol}" not in benched and not (bench_now and m == cur_mode)]
        since_change = sum(1 for r in rows if r["id"] > int(s["last_mode_change_id"]) and r["mode"] == cur_mode)
        need_switch = bench_now or f"{cur_mode}|{symbol}" in benched
        best: str | None = None
        why = ""
        if is_paper and pool:
            total_n = sum(st["n"] for st in stats.values())
            def score(m: str) -> float:
                st = stats.get(m) or group_stats([], prior_wr=PRIOR_WR.get(m, 0.5))
                return shrunk_r(st, m) + 0.25 * math.sqrt(math.log(total_n + 2) / (st["n"] + 1))
            best = max(pool, key=score)
            why = "exploring/exploiting by expected net R (paper)"
            if best != cur_mode and not (need_switch or since_change >= trial):
                best = None
        else:
            proven = [m for m in pool if stats.get(m) and stats[m]["n"] >= min_t and (stats[m]["exp_lcb"] or -1) > 0]
            if proven and (need_switch or cur_mode not in proven):
                best = max(proven, key=lambda m: stats[m]["exp_lcb"] or -9)
                why = "best proven net edge (live: no exploration)"
        if best and best != cur_mode:
            st = stats.get(best)
            detail = (f"n={st['n']} E={st['exp_r']:+.2f}R" if st else "untested - ranked by prior")
            actions.append({"kind": "switch_mode", "mode": best, "symbol": symbol, "reason": f"{why}; {detail}"})
        elif need_switch and not best:
            actions.append({"kind": "advice", "reason": f"{cur_mode} is underperforming and no proven alternative exists - keep paper testing."})

        # 3) sessions to skip (per symbol, across modes)
        sess: dict[int, list[dict[str, Any]]] = {}
        for r in rows:
            sess.setdefault(r["block"], []).append(r)
        for blk, v in sess.items():
            st = group_stats(v)
            key = f"{symbol}|{blk}"
            if st["n"] >= MIN_SESSION_TRADES and st["exp_lcb"] is not None and st["exp_lcb"] < 0 and st["exp_r"] < -0.1:
                if float(s["blocked_sessions"].get(key, 0)) < now:
                    actions.append({"kind": "block_session", "symbol": symbol, "block": blk, "days": 14,
                                    "reason": f"{blk * SESSION_HOURS:02d}-{blk * SESSION_HOURS + SESSION_HOURS:02d} UTC: {st['exp_r']:+.2f}R/trade over {st['n']} trades"})
        return {"actions": actions, "stats": stats}

    def apply_actions(self, store: Any, user_id: int, actions: list[dict[str, Any]]) -> list[str]:
        """Apply review actions. Returns human-readable lines of what changed."""
        done: list[str] = []
        for a in actions:
            kind = a["kind"]
            if kind == "bench":
                s = self.settings(user_id)
                s["benched"][f"{a['mode']}|{a['symbol']}"] = time.time() + a["days"] * 86400
                self.update_settings(user_id, {"benched": s["benched"]})
                done.append(f"Benched {a['mode']} on {a['symbol']} for {a['days']}d ({a['reason']})")
            elif kind == "block_session":
                s = self.settings(user_id)
                s["blocked_sessions"][f"{a['symbol']}|{a['block']}"] = time.time() + a["days"] * 86400
                self.update_settings(user_id, {"blocked_sessions": s["blocked_sessions"]})
                done.append(f"Skipping {a['reason']} for {a['days']}d")
            elif kind == "switch_mode":
                if self._switch_mode(store, user_id, a["mode"]):
                    self.update_settings(user_id, {"last_mode_change_id": self.max_trade_id(user_id)})
                    done.append(f"Switched strategy to {a['mode']} ({a['reason']})")
            else:
                continue
            self.log_decision(user_id, kind, done[-1] if done else a.get("reason", ""))
        self._cache.clear()
        return done

    def _switch_mode(self, store: Any, user_id: int, mode: str) -> bool:
        config = store.get_user_config(user_id)
        if config is None:
            return False
        st = config.strategy
        keep = {k: getattr(st, k) for k in (
            "quantity", "min_risk_percent", "max_risk_percent", "max_daily_loss",
            "max_trades_per_session", "max_position_size_multiplier", "symbol",
            "risk_mode", "risk_value", "daily_loss_mode", "daily_loss_value",
            "gex_call_wall", "gex_put_wall", "gex_flip", "iv_upper", "iv_lower")}
        preset = next((p for k, p in self._presets.items() if k == mode), None) or next(
            (p for p in self._presets.values() if p.get("strategy_mode") == mode), None)
        if preset and self._apply_preset:
            self._apply_preset(st, preset)
        st.strategy_mode = mode
        for k, v in keep.items():
            setattr(st, k, v)
        store.save_user_config(user_id, config)
        return True

    # ----- daily self-review -----------------------------------------------
    # Once per UTC day the brain looks at the last 21 days of AllOut trades and
    # writes a plan of weights (1.0 = neutral, 0 = skip) for four things:
    #   pair:SYM        how much to trade a market
    #   sess:SYM|BLOCK  how much in a 4h session of that market
    #   setup:MODE      how much for a setup
    #   dow:SYM|DAY     weekday tilt (small, 0.8-1.2)
    # Weights multiply risk (never above your max risk %) and bias which setup
    # is picked. Cells move slowly up and fast down, need real sample sizes,
    # and every plan is judged the next day against the trades before it.
    # If it made things worse the brain reverts to the last good plan and
    # does not retry the same change for a few days.
    @staticmethod
    def _day(ts: float) -> str:
        return time.strftime("%Y-%m-%d", time.gmtime(ts))

    def _daily_rows(self, user_id: int) -> list[dict[str, Any]]:
        rows = [r for r in self.trades(user_id) if r["allout"]]
        real = [r for r in rows if r.get("executed")]
        return real if len(real) >= 10 else [r for r in rows if not r.get("executed")] or rows

    @staticmethod
    def _target(st: dict[str, Any], kind: str) -> float:
        n_min = DAILY_MIN_N[kind]
        if st["n"] < n_min:
            return 1.0
        e = edge_score(st, k=10.0)
        if st["n"] >= 25 and st["exp_lcb"] is not None and st["exp_lcb"] < 0 and e < -0.05 and st["recent_exp"] < 0:
            return 0.0
        if kind == "dow":
            return max(0.8, min(1.25, 1.0 + 1.5 * e))
        return max(0.3, min(2.0, 1.0 + 3.5 * e))

    def _label(self, key: str) -> str:
        kind, _, rest = key.partition(":")
        if kind == "pair":
            return f"{rest} (market)"
        if kind == "setup":
            return f"{rest} (setup)"
        sym, _, x = rest.partition("|")
        if kind == "sess":
            b = int(x)
            return f"{sym} {b * SESSION_HOURS:02d}-{b * SESSION_HOURS + SESSION_HOURS:02d} UTC"
        return f"{sym} {['Mon','Tue','Wed','Thu','Fri','Sat','Sun'][int(x)]}"

    def daily_review(self, user_id: int, force: bool = False, *, auto: bool = False) -> str | None:
        with self._lock:
            s = self.settings(user_id)
            d = s["daily"]
            now = time.time()
            today = self._day(now)
            if not d.get("on", True) or not s.get("adapt", True):
                return None
            if d.get("last_day") == today and not force:
                return None
            today_ord = int(now // 86400)
            cur = d.get("plan") or {}
            champ = d.get("champion") or {}
            rows_all = self._daily_rows(user_id)
            shadow_rows: list[dict[str, Any]] = []
            try:
                from bot import discovery
                shadow_rows = discovery.shadow_rows(user_id, since=now - max(DAILY_WINDOW_DAYS, 21) * 86400)
            except Exception:  # noqa: BLE001
                shadow_rows = []

            # 1) judge yesterday's plan against the trades before it
            verdict = "no plan yet"
            if cur.get("ts"):
                after = [r for r in rows_all if r["closed_at"] >= cur["ts"]]
                before = [r for r in rows_all if r["closed_at"] < cur["ts"]]
                before = before[-max(20, len(after)):]
                if len(after) >= DAILY_EVAL_MIN and len(before) >= DAILY_EVAL_MIN:
                    a, b0 = group_stats(after), group_stats(before)
                    ga, gb = goal_score(a), goal_score(b0)
                    delta = (f"goal {ga:+.2f}R vs {gb:+.2f}R before "
                             f"(exp {a['exp_r']:+.2f}R, DD {a['max_dd_r']:.2f}R, n={a['n']})")
                    if ga < gb - DAILY_REVERT_MARGIN and a["exp_r"] < 0:
                        verdict = f"WORSE {delta} - reverted"
                    elif ga >= gb:
                        verdict = f"BETTER {delta} - kept"
                    else:
                        verdict = f"FLAT {delta} - kept"
                else:
                    verdict = f"too few trades to judge ({len(after)}/{DAILY_EVAL_MIN}) - kept"

            base_w = dict(cur.get("w") or {})
            hold = {k: v for k, v in (cur.get("hold") or {}).items() if int(v) > today_ord}
            zeroed = dict(cur.get("zeroed") or {})
            champ_new = champ
            if verdict.startswith("WORSE"):
                cw = champ.get("w") or {}
                for k in set(base_w) | set(cw):
                    if abs(base_w.get(k, 1.0) - cw.get(k, 1.0)) >= 0.05:
                        hold[k] = today_ord + DAILY_HOLD_DAYS
                base_w = dict(cw)
                zeroed = dict(champ.get("zeroed") or {})
            elif verdict.startswith(("BETTER", "FLAT")):
                champ_new = {"w": dict(base_w), "zeroed": dict(zeroed), "ts": cur.get("ts"), "day": cur.get("day")}

            # 2) fresh targets from the last 21 days
            since = now - DAILY_WINDOW_DAYS * 86400
            rows = [r for r in rows_all if r["closed_at"] >= since]
            shadow_window = [r for r in shadow_rows if float(r.get("closed_at") or 0.0) >= since]
            buckets: dict[str, list[dict[str, Any]]] = {}
            shadow_buckets: dict[str, list[dict[str, Any]]] = {}
            for r in rows + shadow_window:
                sym, blk, mode = r["symbol"], r["block"], r["mode"]
                dow = time.gmtime(float(r.get("opened_at") or r["closed_at"])).tm_wday
                for k in (f"pair:{sym}", f"sess:{sym}|{blk}", f"setup:{mode}", f"dow:{sym}|{dow}"):
                    buckets.setdefault(k, []).append(r)
                    if r.get("shadow"):
                        shadow_buckets.setdefault(k, []).append(r)

            def _shadow_good(k: str) -> bool:
                if k not in shadow_buckets:
                    return False
                st = group_stats(shadow_buckets[k])
                return bool(st["n"] >= 3 and st["exp_r"] > 0.08 and st["recent_exp"] > 0.0)

            keys = set(buckets) | set(base_w)
            new_w: dict[str, float] = {}
            revived_shadow: list[str] = []
            for k in keys:
                prev = float(base_w.get(k, 1.0))
                if k in hold:
                    new_w[k] = float((champ.get("w") or {}).get(k, 1.0)) if verdict.startswith("WORSE") else prev
                    continue
                if prev <= 0.0:
                    if _shadow_good(k):
                        new_w[k] = 0.5          # missed winners: bring it back at half size
                        zeroed.pop(k, None)
                        revived_shadow.append(k)
                    elif today_ord - int(zeroed.get(k, today_ord)) >= DAILY_REVIVE_DAYS:
                        new_w[k] = 0.5          # retest a skipped cell at half size
                        zeroed.pop(k, None)
                    else:
                        new_w[k] = 0.0
                    continue
                tgt = self._target(group_stats(buckets.get(k, [])), k.split(":")[0]) if k in buckets else 1.0
                if tgt <= 0.0:
                    if _shadow_good(k):
                        tgt = 0.5               # shadow winners override a full skip
                        revived_shadow.append(k)
                    else:
                        new_w[k] = 0.0          # clear loser: skip it at once
                        zeroed[k] = today_ord
                        continue
                step = max(-DAILY_STEP_DOWN, min(DAILY_STEP_UP, tgt - prev))
                nv = round(max(0.0, prev + step), 3)
                if nv <= 0.0:
                    zeroed[k] = today_ord
                new_w[k] = nv
            new_w = {k: v for k, v in new_w.items() if abs(v - 1.0) > 0.01}

            # 3) report what changed versus the plan that was live
            old_w = cur.get("w") or {}
            changes = []
            for k in sorted(set(new_w) | set(old_w), key=lambda x: -abs(new_w.get(x, 1.0) - old_w.get(x, 1.0))):
                o, n_ = old_w.get(k, 1.0), new_w.get(k, 1.0)
                if abs(n_ - o) >= 0.1:
                    changes.append(f"{self._label(k)}: {o:.2f}x -> {'SKIP' if n_ <= 0 else f'{n_:.2f}x'}")
            plan = {"day": today, "ts": now, "w": new_w, "zeroed": zeroed, "hold": hold}
            window = group_stats(rows)
            pf_txt = f"{float(window['pf']):.2f}" if window.get("pf") is not None else "n/a"
            goal_bits = (f"net {window['net_r']:+.2f}R, expectancy {window['exp_r']:+.2f}R, "
                         f"PF {pf_txt}, max DD {window['max_dd_r']:.2f}R")
            lines = [f"Daily plan {today} UTC - goal: {GOAL_TEXT}", f"Yesterday: {verdict}",
                     f"Goal check ({DAILY_WINDOW_DAYS}d): {goal_bits}"]
            lines += changes[:8] or ["No changes - not enough data to move anything yet."]
            if len(changes) > 8:
                lines.append(f"...+{len(changes) - 8} more")
            if revived_shadow:
                lines.append("Missed winners revived: "
                             + ", ".join(self._label(k) for k in dict.fromkeys(revived_shadow)))
            report = "\n".join(lines)
            try:
                from bot import discovery
                for _seg in discovery.reflection_text(user_id).split(". "):
                    if _seg.startswith("Big-loss opposite-side study:"):
                        report += "\n" + _seg.strip().rstrip(".") + "."
                        break
            except Exception:  # noqa: BLE001
                pass
            hist = (d.get("history") or [])[-29:] + [{"day": today, "verdict": verdict.split(" ")[0], "changes": len(changes)}]
            daily_new = {**d, "plan": plan, "champion": champ_new, "last_day": today,
                         "last_report": report, "history": hist}
            if auto and not force and not self.deep_permission(user_id) and changes:
                why = ("Daily plan would change: " + "; ".join(changes[:6])
                       + (f" (+{len(changes) - 6} more)" if len(changes) > 6 else ""))
                ask_report = (f"Daily plan {today} UTC is waiting for your approval.\nYesterday: {verdict}\n"
                              + "\n".join(changes[:8]))
                self.update_settings(user_id, {"daily": {**d, "last_day": today, "last_report": ask_report}})
                self.request_approval(
                    user_id, "daily_plan", f"daily:{today}", why,
                    title="Apply the daily brain plan?",
                    payload={"daily": daily_new, "day": today, "report": report,
                             "changes": changes[:12], "verdict": verdict},
                    signature=f"daily:{today}:{len(changes)}",
                )
                self._cache.clear()
                return ask_report
            old_daily = json.loads(json.dumps(d))
            self.update_settings(user_id, {"daily": daily_new})
            if changes:
                self.record_change(
                    user_id, "daily_plan", "Daily plan changed",
                    "; ".join(changes[:8]), key=today,
                    before={"daily": old_daily}, after={"plan": plan},
                )
            self.log_decision(user_id, "daily_plan" if (force or not auto or self.deep_permission(user_id)) else "daily_plan_auto",
                              report[:900])
            self._cache.clear()
            return report

    def daily_review_due(self, user_id: int) -> bool:
        """True when the once-a-day rule review has not run yet for this UTC day."""
        try:
            s = self.settings(user_id)
            d = s.get("daily") or {}
            return bool(s.get("adapt", True) and d.get("on", True)
                        and d.get("last_day") != self._day(time.time()))
        except Exception:
            return False

    def _maybe_daily_review(self, user_id: int) -> None:
        try:
            if self.daily_review_due(user_id):
                self.daily_review(user_id, auto=True)
        except Exception:
            log.exception("daily review failed")

    def _plan_weight(self, user_id: int, symbol: str, mode: str, hour: int, now: float) -> tuple[float, str]:
        d = self._settings_cached(user_id).get("daily") or {}
        if not d.get("on", True):
            return 1.0, ""
        w = (d.get("plan") or {}).get("w") or {}
        if not w:
            return 1.0, ""
        blk, dow = hour // SESSION_HOURS, time.gmtime(now).tm_wday
        mult = 1.0
        for k in (f"pair:{symbol}", f"sess:{symbol}|{blk}", f"setup:{mode}", f"dow:{symbol}|{dow}"):
            v = w.get(k)
            if v is None:
                continue
            if v <= 0:
                return 0.0, f"daily plan skips {self._label(k)}"
            mult *= float(v)
        return mult, ""

    def today_summary(self, user_id: int) -> str:
        """Every AllOut trade closed since 15:00 MST (22:00 UTC), grouped by setup and market."""
        start = trading_day.day_start_ts()
        rows = [r for r in self.trades(user_id) if r["allout"] and r["closed_at"] >= start]
        if not rows:
            return "No closed AllOut trades yet today (since 15:00 MST)."
        tot_net = sum(r["net"] for r in rows)
        tot_fee = sum(r["fees"] for r in rows)
        wins = sum(1 for r in rows if r["net"] > 0)
        out = [f"Today (since 15:00 MST): {len(rows)} trades, {wins} wins, net ${tot_net:+,.2f} after fees ${tot_fee:,.2f}"]
        for title, keyf in (("By setup", lambda r: r["mode"]), ("By market", lambda r: r["symbol"])):
            groups: dict[str, list[dict[str, Any]]] = {}
            for r in rows:
                groups.setdefault(keyf(r), []).append(r)
            out.append(title + ":")
            for k, v in sorted(groups.items(), key=lambda kv: -len(kv[1])):
                n = sum(x["net"] for x in v)
                risk = sum(x["risk_money"] for x in v) / len(v)
                out.append(f"  {k}: {len(v)} trades, ${n:+,.2f}, avg risk ${risk:,.2f}")
        return "\n".join(out)

    def set_daily(self, user_id: int, on: bool) -> None:
        d = self.settings(user_id)["daily"]
        d["on"] = on
        self.update_settings(user_id, {"daily": d})

    def daily_revert(self, user_id: int) -> str:
        d = self.settings(user_id)["daily"]
        ch = d.get("champion") or {}
        d["plan"] = {"day": self._day(time.time()), "ts": time.time(), "w": dict((ch or {}).get("w") or {}),
                     "zeroed": dict((ch or {}).get("zeroed") or {}), "hold": {}}
        self.update_settings(user_id, {"daily": d})
        self.log_decision(user_id, "daily_revert", "manual revert to last good plan")
        self._cache.clear()
        return "Reverted to the last good plan." if ch else "No good plan saved yet - back to neutral."

    def daily_reset(self, user_id: int) -> None:
        d = self.settings(user_id)["daily"]
        d.update({"plan": {}, "champion": {}, "last_day": "", "last_report": "", "history": []})
        self.update_settings(user_id, {"daily": d})
        self._cache.clear()

    def goal_report(self, user_id: int) -> dict[str, Any]:
        """Progress toward the brain's goal: the best risk-adjusted equity curve."""
        rows = self._daily_rows(user_id)
        since = time.time() - DAILY_WINDOW_DAYS * 86400
        recent = [r for r in rows if float(r.get("closed_at") or 0) >= since]
        st = group_stats(recent or rows)
        pf = st.get("pf")
        return {
            "goal": GOAL_TEXT,
            "window_days": DAILY_WINDOW_DAYS,
            "trades": int(st.get("n") or 0),
            "net_r": round(float(st.get("net_r") or 0.0), 3),
            "exp_r": round(float(st.get("exp_r") or 0.0), 3),
            "recent_exp": round(float(st.get("recent_exp") or 0.0), 3),
            "win_rate": round(float(st.get("wr") or 0.0), 3),
            "profit_factor": round(float(pf), 3) if pf is not None else None,
            "max_dd_r": round(float(st.get("max_dd_r") or 0.0), 3),
            "goal_score": round(goal_score(st), 3),
        }

    @staticmethod
    def _goal_line(gr: dict[str, Any]) -> str:
        head = f"Goal: {GOAL_TEXT}"
        if not gr or not gr.get("trades"):
            return head + " No closed trades yet."
        pf = gr.get("profit_factor")
        pf_txt = f"{float(pf):.2f}" if pf is not None else "n/a"
        return (head + f" Now ({gr.get('window_days', DAILY_WINDOW_DAYS)}d): "
                f"net {gr['net_r']:+.2f}R, expectancy {gr['exp_r']:+.2f}R, "
                f"PF {pf_txt}, max DD {gr['max_dd_r']:.2f}R, goal score {gr['goal_score']:+.3f}R/trade.")

    def daily_report(self, user_id: int) -> str:
        d = self.settings(user_id)["daily"]
        plan = d.get("plan") or {}
        w = plan.get("w") or {}
        head = f"Daily learning: {'on' if d.get('on', True) else 'off'}"
        try:
            goal_line = self._goal_line(self.goal_report(user_id))
        except Exception:  # noqa: BLE001 - report must still show the plan
            goal_line = ""
        try:
            from bot import discovery
            win_line = discovery.reflection_text(user_id)
        except Exception:  # noqa: BLE001
            win_line = ""
        if not plan:
            return "\n".join(x for x in (
                head, goal_line, win_line,
                "No plan yet - first one is written on the first scan of a new UTC day (or /plan run).") if x)
        press = sorted(((k, v) for k, v in w.items() if v > 1.05), key=lambda x: -x[1])[:5]
        cut = sorted(((k, v) for k, v in w.items() if v < 0.95), key=lambda x: x[1])[:5]
        out = [head, goal_line, d.get("last_report") or ""]
        out.append("Pressing: " + (", ".join(f"{self._label(k)} {v:.2f}x" for k, v in press) or "nothing yet"))
        out.append("Cutting: " + (", ".join(f"{self._label(k)} {'SKIP' if v <= 0 else f'{v:.2f}x'}" for k, v in cut) or "nothing yet"))
        if win_line:
            out.append(win_line)
        hist = d.get("history") or []
        if hist:
            out.append("History: " + " ".join(f"{h['day'][5:]}:{h['verdict'][:1]}" for h in hist[-7:]))
        out.append("/plan run | revert | reset | on | off")
        return "\n".join(x for x in out if x)

    # ----- reports ---------------------------------------------------------
    def leaderboard(self, user_id: int, symbol: str | None = None, limit: int = 8) -> list[dict[str, Any]]:
        g = self._grouped(user_id)
        out = []
        for (mode, sym, tf), st in g["arm"].items():
            if symbol and sym != symbol:
                continue
            out.append({"mode": mode, "symbol": sym, "tf": tf, "score": shrunk_r(st, mode), **st})
        out.sort(key=lambda x: x["score"], reverse=True)
        return out[:limit]

    def session_report(self, user_id: int, symbol: str | None = None) -> list[dict[str, Any]]:
        g = self._grouped(user_id)
        out = []
        for blk in range(24 // SESSION_HOURS):
            if symbol:
                st = g["sess_sym"].get((symbol, blk))
            else:
                st = g["session"].get(blk)
            if not st or st["n"] == 0:
                continue
            verdict = "neutral"
            if st["n"] >= MIN_SESSION_TRADES and st["exp_lcb"] is not None and st["exp_lcb"] < 0 and st["exp_r"] < -0.1:
                verdict = "skip"
            elif st["n"] >= MIN_SESSION_TRADES_SCALE and st["exp_r"] > 0.1:
                verdict = "press"
            out.append({"block": blk, "label": f"{blk * SESSION_HOURS:02d}-{blk * SESSION_HOURS + SESSION_HOURS:02d} UTC",
                        "verdict": verdict, **st})
        return out

    def refinement_report(self, user_id: int) -> dict[str, Any]:
        """Plain-language view of what works, what needs help and what is still learning.

        Nothing is judged from a handful of trades: arms need 20 closed trades
        before they can be labelled working/needs help; 8-19 are watched, under
        8 are collecting data. Sessions follow the same sample rules.
        """
        try:
            s = self.settings(user_id)
            g = self._grouped(user_id)
            ns = self.neural_state(user_id)
            rows = []
            for (mode, sym, tf), st in g["arm"].items():
                n = int(st.get("n") or 0)
                if n <= 0:
                    continue
                exp_r = float(st.get("exp_r") or 0.0)
                lcb = st.get("exp_lcb")
                recent = float(st.get("recent_exp") or 0.0)
                if n < 8:
                    status = "collecting"
                elif n < MIN_ARM_TRADES_FOR_SCALE:
                    status = "watching" if exp_r > -0.10 else "refine"
                elif exp_r >= 0.05:
                    status = "working"
                elif exp_r <= -0.15 or (lcb is not None and float(lcb) < 0 and recent < 0):
                    status = "needs_help"
                else:
                    status = "refine"
                rows.append({"mode": mode, "symbol": sym, "tf": int(tf or 0), "n": n,
                             "exp_r": round(exp_r, 3), "recent_exp_r": round(recent, 3),
                             "win_rate": round(float(st.get("wr") or 0.0), 3),
                             "profit_factor": st.get("pf"), "status": status})
            rows.sort(key=lambda x: (x["status"] != "needs_help", -abs(x["exp_r"]), -x["n"]))
            sessions = []
            for x in self.session_report(user_id):
                sessions.append({"label": x.get("label"), "n": int(x.get("n") or 0),
                                 "exp_r": round(float(x.get("exp_r") or 0.0), 3),
                                 "verdict": x.get("verdict")})
            try:
                from bot import live_validation
                val = live_validation.summary(user_id)
            except Exception:  # noqa: BLE001
                val = {"available": False, "cells": 0, "failed": [], "weak": [], "strong": [], "updated": 0.0}
            thinking = []
            if not ns.get("active"):
                if int(ns.get("samples") or 0) < int(ns.get("min_samples") or neural.MIN_SAMPLES_FOR_SCORE):
                    thinking.append(f"Neural net: {int(ns.get('samples') or 0)}/{int(ns.get('min_samples') or neural.MIN_SAMPLES_FOR_SCORE)} closed trades. Still neutral.")
                else:
                    thinking.append("Neural net: enough samples, waiting for recent predictions to beat the base rate.")
            else:
                thinking.append(f"Neural net active: {int(ns.get('samples') or 0)} samples, recent skill {float((ns.get('eval') or {}).get('skill') or 0):+.2f}.")
            if int(g.get("rows") or 0) < 8:
                thinking.append(f"Brain: collecting trades ({int(g.get('rows') or 0)}/8) before changing any setup.")
            try:
                goal = self.goal_report(user_id)
            except Exception:  # noqa: BLE001 - the rest of the report still works
                goal = {}
            try:
                from bot import discovery
                maximizer = discovery.reflection_summary(user_id)
                learned = discovery.learned_summary()
                shadows = discovery.shadow_totals(user_id)
            except Exception:  # noqa: BLE001
                maximizer, learned, shadows = {}, [], {}
            if int(maximizer.get("n") or 0) >= 3:
                thinking.append(
                    f"Win study: {int(maximizer.get('wins') or 0)}/{int(maximizer.get('n') or 0)} wins; "
                    f"left {float(maximizer.get('avg_left_r') or 0.0):+.2f}R after exit; "
                    f"target scale {float(maximizer.get('target_scale') or 1.0):.2f}x; "
                    f"limit fill {float(maximizer.get('limit_fill_share') or 0.0) * 100:.0f}%.")
            if int(maximizer.get("big_losses_reviewed") or 0) > 0:
                thinking.append(
                    f"Loss study: opposite side would hit +1.5R in "
                    f"{int(maximizer.get('opposite_hits') or 0)}/"
                    f"{int(maximizer.get('big_losses_reviewed') or 0)} big losses "
                    f"(avg {float(maximizer.get('opposite_avg_r') or 0.0):+.2f}R).")
            _ep = maximizer.get("exit_plan") if isinstance(maximizer, dict) else None
            if isinstance(_ep, dict) and int(_ep.get("n") or 0) >= 8:
                thinking.append(
                    f"Risk/exit study: risk {float(_ep.get('risk_scale') or 1.0):.2f}x, "
                    f"target {float(_ep.get('target_scale') or 1.0):.2f}x, "
                    f"{'lock gains' if _ep.get('protect') else 'hold winners'}; "
                    f"{str(_ep.get('reason') or '').strip()}")
            if learned:
                thinking.append(f"Market study: {len(learned)} learned setup(s) tracked from price action.")
            return {
                "generated_at": time.time(),
                "goal": goal,
                "trades": int(g.get("rows") or 0),
                "thresholds": {"watch": 8, "judge": MIN_ARM_TRADES_FOR_SCALE, "session_skip": MIN_SESSION_TRADES,
                               "scale_arm": SCALE_MIN_ARM_TRADES, "scale_session": MIN_SESSION_TRADES_SCALE,
                               "scale_hour": MIN_HOUR_TRADES_SCALE},
                "working": [x for x in rows if x["status"] == "working"][:8],
                "needs_help": [x for x in rows if x["status"] == "needs_help"][:8],
                "refine": [x for x in rows if x["status"] == "refine"][:8],
                "watching": [x for x in rows if x["status"] in ("watching", "collecting")][:8],
                "sessions": sessions,
                "neural": {"active": bool(ns.get("active")), "samples": int(ns.get("samples") or 0),
                            "min_samples": int(ns.get("min_samples") or neural.MIN_SAMPLES_FOR_SCORE),
                            "samples_until_active": int(ns.get("samples_until_active") or 0),
                            "eval_samples": int(ns.get("eval_samples") or 0),
                            "accuracy": float(ns.get("accuracy") or 0.0),
                            "score_weight": float(ns.get("score_weight") or 0.0),
                            "skill": float((ns.get("eval") or {}).get("skill") or 0.0)},
                "validation": val,
                "maximizer": maximizer,
                "learned": learned,
                "shadows": shadows,
                "thinking": thinking,
                "daily": (s.get("daily") or {}).get("last_report") or "",
            }
        except Exception as exc:  # noqa: BLE001
            return {"generated_at": time.time(), "goal": {}, "trades": 0, "working": [], "needs_help": [],
                    "refine": [], "watching": [], "sessions": [], "validation": {"available": False},
                    "neural": {}, "thinking": [], "daily": "", "maximizer": {}, "learned": [],
                    "shadows": {}, "error": str(exc)[:120]}

    def log_refinement(self, user_id: int) -> str | None:
        """Write one decision when the refinement picture changes. Returns the logged line."""
        rep = self.refinement_report(user_id)
        def _keys(items: list[dict[str, Any]]) -> list[str]:
            return [f"{x.get('symbol') or ''}|{x.get('mode') or ''}|{x.get('tf') or ''}|{x.get('status') or ''}" for x in items]
        failed = [f"{x.get('symbol')}|{x.get('mode')}|{x.get('tf')}" for x in (rep.get("validation") or {}).get("failed", [])]
        digest = json.dumps({"help": _keys(rep.get("needs_help", [])), "work": _keys(rep.get("working", [])),
                             "refine": _keys(rep.get("refine", [])), "failed": sorted(failed),
                             "neural": bool((rep.get("neural") or {}).get("active"))}, sort_keys=True)
        s = self.settings(user_id)
        if digest == s.get("refinement_seen"):
            return None
        bits = []
        if rep.get("needs_help"):
            x = rep["needs_help"][0]
            bits.append(f"needs help: {x['symbol']} {x['mode']} {x['exp_r']:+.2f}R n={x['n']}")
        if rep.get("working"):
            x = rep["working"][0]
            bits.append(f"working: {x['symbol']} {x['mode']} {x['exp_r']:+.2f}R n={x['n']}")
        if rep.get("refine"):
            x = rep["refine"][0]
            bits.append(f"refine: {x['symbol']} {x['mode']} {x['exp_r']:+.2f}R n={x['n']}")
        if failed:
            bits.append(f"live backtest failed: {', '.join(failed[:3])}")
        line = " | ".join(bits) or "no setup has enough evidence to judge yet"
        self.update_settings(user_id, {"refinement_seen": digest})
        self.log_decision(user_id, "refinement", line)
        return line

    def export_user(self, user_id: int) -> dict[str, Any]:
        s = self.settings(user_id)
        g = self._grouped(user_id)
        arms = [{"mode": m, "symbol": sy, "tf": tf, "score_r": round(shrunk_r(st, m), 4), **_round(st)}
                for (m, sy, tf), st in sorted(g["arm"].items(), key=lambda kv: -shrunk_r(kv[1], kv[0][0]))]
        try:
            goal = self.goal_report(user_id)
        except Exception:  # noqa: BLE001
            goal = {}
        return {
            "schema": SCHEMA_VERSION,
            "goal": goal,
            "generated_at": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()),
            "trades_logged": g["rows"],
            "settings": {k: s[k] for k in ("adapt", "brain_auto", "fee_gate_x", "fees", "allout", "auto_levels")},
            "by_strategy": {m: _round(st) for m, st in g["mode"].items()},
            "by_market": {m: _round(st) for m, st in g["symbol"].items()},
            "by_arm_ranked": arms,
            "by_session_utc": {f"{b * SESSION_HOURS:02d}-{b * SESSION_HOURS + SESSION_HOURS:02d}": _round(st) for b, st in sorted(g["session"].items())},
            "benched": {k: v for k, v in s["benched"].items() if float(v) > time.time()},
            "skipped_sessions": {k: v for k, v in s["blocked_sessions"].items() if float(v) > time.time()},
            "recent_decisions": [{"ts": d["ts"], "kind": d["kind"], "detail": d["detail"]} for d in self.decisions(user_id, 25)],
            "neural": self.neural_state(user_id),
            "note": "All figures are NET of estimated commissions/spread, in R-multiples (profit / planned risk).",
        }

    def compile_to_file(self) -> Path:
        with self._conn() as c:
            users = [int(r[0]) for r in c.execute("SELECT DISTINCT user_id FROM trades").fetchall()]
        payload = {"schema": SCHEMA_VERSION, "users": {str(u): self.export_user(u) for u in users}}
        tmp = self._json_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
        os.replace(tmp, self._json_path)
        return self._json_path

    def reset_user(self, user_id: int) -> None:
        with self._lock, self._conn() as c:
            c.execute("DELETE FROM trades WHERE user_id=?", (user_id,))
            c.execute("DELETE FROM decisions WHERE user_id=?", (user_id,))
        self.update_settings(user_id, {"benched": {}, "blocked_sessions": {}, "last_mode_change_id": 0, "last_review_count": 0, "daily": json.loads(json.dumps(DEFAULT_SETTINGS["daily"]))})
        self.neural_reset(user_id)
        self._cache.clear()


def _round(st: dict[str, Any]) -> dict[str, Any]:
    return {k: (round(v, 4) if isinstance(v, float) else v) for k, v in st.items()}


def is_paper_config(config: Any) -> bool:
    if config is None:
        return False
    if str(getattr(config, "broker", "")).lower() == "crypto_paper":
        return True
    creds = getattr(config, "credentials", None) or {}
    envs = {str(creds.get(k, "")).lower() for k in ("environment", "selected_environment")}
    return "demo" in envs and "live" not in envs
