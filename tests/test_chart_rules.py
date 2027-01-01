"""Tests for the active rule plan (bot.chart_rules) and its wiring (2026-12-31)."""
import collections
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from bot import chart_rules as CR
from bot import profit_gate

NY = ZoneInfo("America/New_York")


# ------------------------------------------------------------------ helpers ---
def _chart_bars(end_ny: datetime, n: int = 260, step: int = 300):
    """5m bars ending at end_ny (open time of the last bar).

    The market rises slowly, then the last bar drops hard (RSI(2) < 10) while
    price is still above EMA50, so the RSI2 long rule fires on the last bar.
    """
    t0 = end_ny - timedelta(seconds=step * (n - 1))
    bars, px = [], 100.0
    for i in range(n):
        t = t0 + timedelta(seconds=step * i)
        o = px
        if i == n - 1:
            c = px - 0.5
        elif i == n - 2:
            c = px - 0.05
        else:
            c = px + 0.05
        bars.append({"t": int(t.timestamp() * 1000), "o": o, "h": max(o, c) + 0.02,
                     "l": min(o, c) - 0.02, "c": c})
        px = c
    return bars


class _Sc:
    def __init__(self):
        self.running = True
        self.positions = {}
        self.chart_queue = collections.deque()
        self.calls = []

    def request_chart_entry(self, market, side, risk, rr, label="", tf=0, *, ref_price=None,
                            stop_level=None, zone_bounds=None, target_level=None):
        self.calls.append({"market": market, "side": side, "risk": risk, "rr": rr,
                           "label": label, "tf": tf, "ref_price": ref_price,
                           "stop_level": stop_level, "target_level": target_level})
        return ""


class _Mgr:
    def __init__(self, sc):
        self.sc = sc

    def allout_scanner(self, uid):
        return self.sc


class _Bot:
    def __init__(self, sc):
        self._manager = _Mgr(sc)


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_PATH", str(tmp_path / "bot.db"))
    CR.reset_memory()
    yield
    CR.reset_memory()


# ------------------------------------------------------------- active plan ---
def test_eighteen_active_rules_and_gate_pairs():
    assert len(CR.RULES) == 18 and len(CR.active_ids()) == 18
    assert {r["prefix"] for r in CR.RULES} == {"chart", "atm"}
    chart = [r for r in CR.RULES if r["prefix"] == "chart"]
    atm = [r for r in CR.RULES if r["prefix"] == "atm"]
    flow = [r for r in CR.RULES if str(r.get("kind") or "").startswith("of_")]
    base_chart = [r for r in chart if r not in flow]
    assert len(chart) == 15 and len(base_chart) == 6 and len(flow) == 9 and len(atm) == 3
    # 6 chart rules on 22 validated market legs, 9 flow rules (10 market pairs), 3 ATM pairs.
    assert len(CR.CHART_PAIRS) == 22 and len(CR.FLOW_PAIRS) == 10 and len(CR.ATM_PAIRS) == 3
    assert len(CR.PAIRS) == 35
    assert CR.MARKETS == ("NAS100", "SPX500", "US30", "XAUUSD", "EURUSD", "GBPUSD", "USDJPY")
    for r in base_chart:
        allowed = tuple(r.get("markets") or ())
        assert allowed and set(allowed) <= set(CR.MARKETS)
        for m in allowed:
            label = CR.label_for(r, m)
            assert profit_gate.chart_strategy_reason(m, label, r["tf"]) == ""
            assert CR.rule_for_label(label)["id"] == r["id"]
        for m in [x for x in CR.MARKETS if x not in allowed]:
            label = CR.label_for(r, m)
            assert profit_gate.chart_strategy_reason(m, label, r["tf"]) != ""
            assert CR.rule_for_label(label) is None
    for m in CR.MARKETS:
        # same setup on a wrong timeframe is blocked
        assert profit_gate.chart_strategy_reason(m, f"chart {m} rsi2_5m_22_24 15m", 900) != ""
    assert profit_gate.chart_strategy_reason("US100", "chart US100 rsi2_5m_22_24 5m", 300) == ""
    assert profit_gate.chart_strategy_reason("BTCUSD", "chart BTCUSD rsi2_5m_22_24 5m", 300) != ""
    for r in flow:
        allowed = tuple(r["markets"])
        assert allowed and set(allowed) <= set(CR.MARKETS)
        for m in allowed:
            label = CR.label_for(r, m)
            assert profit_gate.chart_strategy_reason(m, label, r["tf"]) == ""
            assert CR.rule_for_label(label)["id"] == r["id"]
        for m in [x for x in CR.MARKETS if x not in allowed]:
            label = CR.label_for(r, m)
            assert profit_gate.chart_strategy_reason(m, label, r["tf"]) != ""
            assert CR.rule_for_label(label) is None
    assert profit_gate.chart_strategy_reason("US100", "chart US100 of_vwap_5m_18_20 5m", 300) == ""
    for r in atm:
        label = CR.label_for(r, r["market"])
        assert profit_gate.chart_strategy_reason(r["market"], label, 60) == ""
    # an ATM rule on the wrong market is blocked
    assert profit_gate.chart_strategy_reason("NAS100", "atm NAS100 xauusd_am 1m", 60) != ""
    assert profit_gate.chart_strategy_reason("NAS100", "chart NAS100 made_up_setup 5m", 300) != ""


def test_exit_times_and_break_even_match_the_rules():
    t0 = datetime(2026, 12, 29, 12, 0, tzinfo=NY).timestamp()
    assert CR.exit_ts("chart NAS100 rsi2_5m_22_24 5m", t0) == pytest.approx(t0 + 4 * 3600)
    assert CR.exit_ts("chart XAUUSD ema_pb_5m_00_02 5m", t0) == pytest.approx(t0 + 4 * 3600)
    assert CR.exit_ts("chart XAUUSD rsi2_15m_08_10 15m", t0) == pytest.approx(t0 + 18 * 3600)
    assert CR.exit_ts("chart XAUUSD rsi2_15m_09_11 15m", t0) == pytest.approx(t0 + 18 * 3600)
    assert CR.exit_ts("chart XAUUSD rsi2_15m_22_24 15m", t0) == pytest.approx(t0 + 12 * 3600)
    nxt = datetime(2026, 12, 30, 0, 0, tzinfo=NY).timestamp()
    assert CR.exit_ts("atm SPX500 spx500_am 1m", t0) == pytest.approx(nxt)
    assert CR.exit_ts("manual setup", t0) == 0.0
    assert CR.exit_ts("chart NAS100 of_vwap_5m_18_20 5m", t0) == pytest.approx(t0 + 3600)
    assert CR.exit_ts("chart NAS100 of_va_fade_15m_18_20 15m", t0) == pytest.approx(t0 + 12 * 3600)
    assert CR.exit_ts("chart NAS100 of_va_fade_15m_08_10 15m", t0) == pytest.approx(t0 + 24 * 3600)
    assert CR.exit_ts("chart NAS100 of_ema_pb_5m_22_24 5m", t0) == pytest.approx(t0 + 8 * 3600)
    assert CR.exit_ts("chart NAS100 of_fp_imb_15m_00_24 15m", t0) == pytest.approx(t0 + 18 * 3600)
    assert CR.exit_ts("chart US30 of_fp_imb_15m_09_11 15m", t0) == pytest.approx(t0 + 24 * 3600)
    assert CR.exit_ts("chart EURUSD of_fp_imb_15m_fx 15m", t0) == pytest.approx(t0 + 24 * 3600)
    assert CR.exit_ts("chart GBPUSD of_fp_imb_15m_fx 15m", t0) == pytest.approx(t0 + 24 * 3600)
    assert CR.exit_ts("chart NAS100 of_fp_poc_5m_nas100 5m", t0) == pytest.approx(t0 + 8 * 3600)
    assert CR.exit_ts("chart EURUSD of_fp_poc_15m_fx 15m", t0) == pytest.approx(t0 + 24 * 3600)
    assert CR.be_for_label("chart NAS100 of_fp_poc_5m_nas100 5m") == 0.0
    assert CR.be_for_label("atm XAUUSD xauusd_am 1m") == 0.5
    assert CR.be_for_label("atm NAS100 nas100_all 1m") == 0.0
    assert CR.be_for_label("chart NAS100 rsi2_5m_22_24 5m") == 0.0


def test_chart_signal_fires_on_last_completed_bar_in_window():
    end = datetime(2026, 12, 29, 21, 55, tzinfo=NY)   # closes at 22:00 NY
    bars = _chart_bars(end)
    now = end.timestamp() + 300 + 1.0
    r = CR.RULE_BY_ID["CHART_RSI2_5m_22_24"]
    sig = CR.evaluate_chart(r, "NAS100", bars, now=now)
    assert sig is not None
    assert sig["side"] == 1 and sig["label"] == "chart NAS100 rsi2_5m_22_24 5m"
    assert sig["tf"] == 300 and sig["rr"] == 5.0
    assert sig["bar_t"] == int(end.timestamp() * 1000)
    assert sig["close"] == pytest.approx(bars[-1]["c"])
    assert sig["risk"] > 0 and sig["stop_level"] is None and sig["target_level"] is None
    # too late for a fresh entry (bar closed more than 20 seconds ago)
    assert CR.evaluate_chart(r, "NAS100", bars, now=now + 60) is None
    # a rule whose entry window is not open at 22:00 NY does not fire
    r2 = CR.RULE_BY_ID["CHART_EMA_PB_5m_00_02"]
    assert CR.evaluate_chart(r2, "NAS100", bars, now=now) is None


def test_atm_levels_range_target_and_risk_target():
    # NAS100: range target, stop at sweep extreme - 0.05 ATR, min 0.5R reward
    r = CR.RULE_BY_ID["ATM_NAS100_all"]
    st = {"side": 1, "ext": 100.0, "swing": 99.0, "atr": 2.0, "atm_high": 106.0, "atm_low": 98.0}
    stop, risk, tgt, min_rr = CR._atm_levels(r, st, 101.0)
    assert stop == pytest.approx(99.9) and risk == pytest.approx(1.1)
    assert tgt == pytest.approx(106.0) and min_rr == 0.5
    assert CR._atm_levels(r, st, 105.6) is None      # reward 0.4R < 0.5R minimum
    # SPX500: 2R target, stop at the swing + 0.05 ATR
    r = CR.RULE_BY_ID["ATM_SPX500_am"]
    st = {"side": -1, "ext": 104.0, "swing": 105.0, "atr": 2.0, "atm_high": 106.0, "atm_low": 98.0}
    stop, risk, tgt, _ = CR._atm_levels(r, st, 103.0)
    assert stop == pytest.approx(105.1) and risk == pytest.approx(2.1)
    assert tgt == pytest.approx(103.0 - 2.0 * 2.1)
    # XAUUSD: 1.5R target, stop at the sweep extreme - 0.10 ATR
    r = CR.RULE_BY_ID["ATM_XAUUSD_am"]
    st = {"side": 1, "ext": 2000.0, "swing": 1999.0, "atr": 5.0, "atm_high": 2010.0, "atm_low": 1990.0}
    stop, risk, tgt, _ = CR._atm_levels(r, st, 2001.0)
    assert stop == pytest.approx(1999.5) and risk == pytest.approx(1.5)
    assert tgt == pytest.approx(2001.0 + 1.5 * 1.5)


# ----------------------------------------------------------- poll / guard ---
def test_poll_queues_active_chart_rule_once_per_bar():
    end = datetime(2026, 12, 29, 21, 55, tzinfo=NY)
    bars = _chart_bars(end)
    now = end.timestamp() + 300 + 1.0
    sc = _Sc()
    bot = _Bot(sc)
    fetch = lambda market, interval, limit: bars
    queued = CR.poll(bot, 1, fetch=fetch, now=now)
    # One signal per market, never two rules on one market; only markets with
    # a chart rule for the 22:00-24:00 window can fire here.
    assert len(queued) == len(sc.calls) == len({c["market"] for c in sc.calls})
    assert 0 < len(sc.calls) <= 4
    labels = {c["label"] for c in sc.calls}
    assert "chart NAS100 rsi2_5m_22_24 5m" in labels
    for c in sc.calls:
        assert c["tf"] == 300 and c["rr"] == 5.0
        assert c["stop_level"] is None and c["target_level"] is None
        assert c["side"] == 1 and c["ref_price"] > 0 and c["risk"] > 0
    # second poll on the same bar does nothing
    n_first = len(sc.calls)
    assert CR.poll(bot, 1, fetch=fetch, now=now) == []
    assert len(sc.calls) == n_first


def test_losing_live_trades_never_pause_or_block_a_rule():
    label = "chart NAS100 rsi2_5m_22_24 5m"
    for i in range(20):
        CR.note_trade(1, label, symbol="US100", net=-50.0, risk_money=100.0, mode="demo", now=1000.0 + i)
    assert CR.paused_reason(1, label) == ""
    rs = CR._rule_state(1, "CHART_RSI2_5m_22_24")
    assert rs["paused"] is False and len(rs["live"]) == 20 and rs["stats"]["sum_r"] == -10.0
    CR.note_trade(1, "manual setup", symbol="US100", net=-500.0, risk_money=100.0)
    rows = {r["id"]: r for r in CR.rule_report(1)}
    assert rows["CHART_RSI2_5m_22_24"]["paused"] is False
    # The losing rule still trades: poll queues its 22:00 ET signal.
    end = datetime(2026, 12, 29, 21, 55, tzinfo=NY)
    bars = _chart_bars(end)
    now = end.timestamp() + 300 + 1.0
    sc = _Sc()
    queued = CR.poll(_Bot(sc), 1, fetch=lambda m, i, l: bars, now=now)
    assert set(queued) == {"chart NAS100 rsi2_5m_22_24 5m", "chart XAUUSD rsi2_5m_22_24 5m"}
    assert len(sc.calls) == 2
    # weak fresh replay only updates the stats; it never pauses either
    rs["replay"] = {f"NAS100|{i}": -0.5 for i in range(12)}
    CR._apply_replay_guard(1, CR.RULE_BY_ID["CHART_RSI2_5m_22_24"], rs, now + 5)
    assert rs["replay_stats"]["n"] == 12 and rs["replay_stats"]["sum_r"] == -6.0
    assert CR.paused_reason(1, label) == ""


def test_replay_guard_never_pauses_on_weak_fresh_replay():
    rule = CR.RULE_BY_ID["ATM_XAUUSD_am"]
    rs = CR._rule_state(1, "ATM_XAUUSD_am")
    rs["replay"] = {f"XAUUSD|{i}": -0.5 for i in range(12)}
    CR._apply_replay_guard(1, rule, rs, 5000.0)
    assert rs.get("paused") is False
    assert rs["replay_stats"]["n"] == 12 and rs["replay_stats"]["sum_r"] == -6.0
    assert CR.paused_reason(1, "atm XAUUSD xauusd_am 1m") == ""


# ------------------------------------------------------ settings migration ---
def test_strategy_settings_move_once_to_active_plan_and_keep_later_edits():
    from bot.models import PORTFOLIO_PLAN_VERSION, StrategySettings

    old = {"risk_mode": "usd", "risk_value": 2.0, "min_risk_percent": 1.0,
           "max_risk_percent": 5.0, "max_daily_loss": 300.0, "daily_loss_mode": "usd",
           "daily_loss_value": 150.0, "daily_target_mode": "pct", "daily_target_value": 2.0,
           "max_trades_per_day": 3, "loss_streak_pause": 2}
    st = StrategySettings.from_dict(old)
    assert st.portfolio_version == PORTFOLIO_PLAN_VERSION == CR.PORTFOLIO["plan_version"]
    assert st.risk_mode == "pct" and st.risk_value == 0.5
    assert st.min_risk_percent == 0.25 and st.max_risk_percent == 1.5
    assert st.max_daily_loss == 0.0 and st.daily_loss_mode == "off"
    assert st.daily_target_mode == "off" and st.daily_target_value == 0.0
    assert st.max_trades_per_day == 0 and st.loss_streak_pause == 0
    # a saved config carries the version, so a user change after the migration stays
    st.risk_value = 0.75
    again = StrategySettings.from_dict(st.to_dict())
    assert again.risk_value == 0.75 and again.portfolio_version == PORTFOLIO_PLAN_VERSION
    limits = {"mode": "off", "value": 0.0, "max_daily_loss": 0.0}
    assert limits["max_daily_loss"] == st.max_daily_loss


def test_allout_scanner_offers_no_old_modes_without_legacy_flag(tmp_path):
    from bot.allout import AllOutScanner
    from bot.brain import Brain
    from bot.models import UserConfig

    cfg = UserConfig(broker="tradelocker")
    sc = AllOutScanner(1, cfg, Brain(tmp_path / "a.db"),
                       {"exec": "paper", "scope": "all", "style": "all"})
    assert sc.modes == () and sc.flip_enabled is False
    # The market study cannot add an old setup back while the active plan runs.
    from bot import discovery
    orig = discovery.refresh_registries
    discovery.refresh_registries = lambda: (["some_new_setup"], [])
    try:
        sc._refresh_learned_modes()
    finally:
        discovery.refresh_registries = orig
    assert sc.modes == ()
    old = AllOutScanner(1, cfg, Brain(tmp_path / "b.db"),
                        {"exec": "paper", "scope": "all", "style": "rapid", "legacy_modes": True})
    assert old.modes and old.modes != ()


# ------------------------------------------ background watch / auto-return ---
def _fake_sig(rule: dict, market: str) -> dict:
    return {"market": market, "side": 1, "risk": 1.0, "rr": float(rule.get("rr") or 3.0),
            "label": CR.label_for(rule, market), "tf": int(rule["tf"]),
            "bar_t": 1700000000000, "close": 100.0, "stop_level": None,
            "target_level": None, "rule_id": rule["id"]}


def _fake_eval(ids: set[str]):
    def fake_eval(rule, market, bars, now=None):
        rid = rule["id"] if isinstance(rule, dict) else rule
        if rid not in ids:
            return None
        obj = rule if isinstance(rule, dict) else CR.RULE_BY_ID[rid]
        return _fake_sig(obj, market)
    return fake_eval


def test_replay_guard_uses_newest_trades_and_never_pauses():
    rule = CR.RULE_BY_ID["CHART_RSI2_5m_22_24"]
    rs = CR._rule_state(1, rule["id"])
    replay = {f"NAS100|{i}": 5.0 for i in range(12)}           # old winners
    replay.update({f"NAS100|{12 + i}": -0.5 for i in range(20)})  # recent losers
    rs["replay"] = replay
    rows = CR._replay_rows(replay)
    assert [x["k"] for x in rows[-2:]] == ["NAS100|30", "NAS100|31"]
    CR._apply_replay_guard(1, rule, rs, 5000.0)
    assert rs.get("paused") is False
    assert rs["replay_stats"]["n"] == 20 and rs["replay_stats"]["sum_r"] == -10.0
    assert CR.paused_reason(1, CR.label_for(rule, "NAS100")) == ""


def test_legacy_paused_flag_never_blocks_or_shows_as_paused():
    rule = CR.RULE_BY_ID["ATM_NAS100_all"]
    rs = CR._rule_state(1, rule["id"])
    rs["paused"] = True
    rs["paused_by"] = "replay"
    rs["replay"] = {f"NAS100|{i}": -0.4 for i in range(5)}
    CR._apply_replay_guard(1, rule, rs, 5000.0)
    assert CR.paused_reason(1, CR.label_for(rule, "NAS100")) == ""
    rows = {r["id"]: r for r in CR.rule_report(1)}
    assert rows[rule["id"]]["paused"] is False and rows[rule["id"]]["pause_reason"] == ""


def test_live_log_keeps_going_and_positive_replay_updates_stats_only():
    rule = CR.RULE_BY_ID["CHART_EMA_PB_5m_00_02"]
    label = CR.label_for(rule, "XAUUSD")
    for _ in range(15):
        CR.note_trade(1, label, symbol="XAUUSD", net=-50.0, risk_money=100.0, mode="demo", now=1000.0)
    rs = CR._rule_state(1, rule["id"])
    assert rs["paused"] is False and len(rs["live"]) == 15
    rs["replay"] = {f"XAUUSD|{i}": 0.3 for i in range(5)}
    CR._apply_replay_guard(1, rule, rs, 5000.0)
    assert rs["replay_stats"]["n"] == 5 and rs["replay_stats"]["sum_r"] == 1.5
    assert len(rs["live"]) == 15          # no guard reset of live results
    assert CR.paused_reason(1, label) == ""


def test_all_rules_keep_replaying_without_pausing_after_losses(monkeypatch):
    rule = CR.RULE_BY_ID["CHART_RSI2_5m_22_24"]
    label = CR.label_for(rule, "NAS100")
    for _ in range(15):
        CR.note_trade(1, label, symbol="NAS100", net=-50.0, risk_money=100.0, mode="demo", now=1000.0)
    trades = [{"rule_id": rule["id"], "market": "NAS100", "bar_t": 500 + i, "side": 1,
               "r": 0.4, "reason": "target", "exit_t": 500 + i + 1} for i in range(6)]
    monkeypatch.setattr(CR, "replay_chart",
                        lambda r, m, b: trades if r["id"] == rule["id"] and m == "NAS100" else [])
    bars = [{"t": 10_000 + i * 300_000, "o": 1.0, "h": 1.1, "l": 0.9, "c": 1.0} for i in range(3)]
    out = CR.revalidate(1, fetch=lambda m, i, l: bars, now=5000.0)
    rs = CR._rule_state(1, rule["id"])
    assert len(rs["replay"]) == 6          # every rule keeps replaying
    assert rs["paused"] is False
    assert out["paused"] == [] and out["resumed"] == []
    assert CR.paused_reason(1, label) == ""


def test_rule_report_ranks_rules_by_recent_replay_profitability():
    best = CR.RULE_BY_ID["CHART_EMA_PB_5m_00_02"]
    worst = CR.RULE_BY_ID["ATM_NAS100_all"]
    CR._rule_state(1, best["id"])["replay"] = {f"NAS100|{i}": 0.5 for i in range(8)}
    CR._rule_state(1, worst["id"])["replay"] = {f"NAS100|{i}": -0.5 for i in range(8)}
    rows = {r["id"]: r for r in CR.rule_report(1)}
    assert rows[best["id"]]["rank"] == 1
    assert rows[best["id"]]["replay"]["n"] == 8
    assert rows[best["id"]]["replay"]["exp_r"] == 0.5
    assert rows[worst["id"]]["rank"] == 18
    assert rows[worst["id"]]["replay"]["sum_r"] == -4.0


def test_losing_rule_never_blocks_a_better_ranked_rule_on_the_same_market(monkeypatch):
    stale = "chart NAS100 rsi2_5m_22_24 5m"
    for _ in range(15):
        CR.note_trade(1, stale, symbol="NAS100", net=-50.0, risk_money=100.0, mode="demo", now=1000.0)
    assert CR.paused_reason(1, stale) == ""
    good = CR.RULE_BY_ID["CHART_EMA_PB_5m_22_24"]
    CR._rule_state(1, good["id"])["replay"] = {f"NAS100|{i}": 0.5 for i in range(10)}
    monkeypatch.setattr(CR, "evaluate_chart", _fake_eval({"CHART_RSI2_5m_22_24", "CHART_EMA_PB_5m_22_24"}))
    monkeypatch.setenv("CHART_RULES_ONLY", "RSI2_5M_22_24,EMA_PB_5M_22_24")
    end = datetime(2026, 12, 29, 21, 55, tzinfo=NY)
    bars = _chart_bars(end)
    now = end.timestamp() + 300 + 1.0
    sc = _Sc()
    queued = CR.poll(_Bot(sc), 1, fetch=lambda m, i, l: bars, now=now)
    assert len(queued) == 3
    assert all("ema_pb_5m_22_24" in q for q in queued)
    assert len(sc.calls) == 3 and all("ema_pb_5m_22_24" in c["label"] for c in sc.calls)


def test_more_profitable_recent_rule_wins_the_same_market_signal(monkeypatch):
    good = CR.RULE_BY_ID["CHART_EMA_PB_5m_22_24"]
    CR._rule_state(1, good["id"])["replay"] = {f"NAS100|{i}": 0.5 for i in range(10)}
    assert CR.recent_expectancy(1, good["id"]) == pytest.approx(0.5)
    monkeypatch.setattr(CR, "evaluate_chart", _fake_eval({"CHART_RSI2_5m_22_24", "CHART_EMA_PB_5m_22_24"}))
    monkeypatch.setenv("CHART_RULES_ONLY", "RSI2_5M_22_24,EMA_PB_5M_22_24")
    end = datetime(2026, 12, 29, 21, 55, tzinfo=NY)
    bars = _chart_bars(end)
    now = end.timestamp() + 300 + 1.0
    sc = _Sc()
    queued = CR.poll(_Bot(sc), 1, fetch=lambda m, i, l: bars, now=now)
    assert len(queued) == 3
    assert all("ema_pb_5m_22_24" in q for q in queued)
    assert len(sc.calls) == 3 and all("ema_pb_5m_22_24" in c["label"] for c in sc.calls)


# ---------------------------------------------- broker-native entry candles ---
class _FakeBrokerClient:
    def __init__(self, bars=None, fail=False):
        self.bars = bars or []
        self.fail = fail
        self.calls = []

    def get_candles(self, symbol, interval, limit):
        self.calls.append((symbol, interval, limit))
        if self.fail:
            raise RuntimeError("broker history rate limited")
        return self.bars


class _BrokerSc(_Sc):
    def __init__(self, bars=None, fail=False):
        super().__init__()
        self._client = _FakeBrokerClient(bars, fail)

    def resolve_market(self, market):
        return "US100" if market == "NAS100" else market


def test_poll_entries_use_broker_candles_and_never_public_bars(monkeypatch):
    end = datetime(2026, 12, 29, 21, 55, tzinfo=NY)
    bars = _chart_bars(end)
    now = end.timestamp() + 300 + 1.0
    sc = _BrokerSc(bars)
    monkeypatch.setattr(CR.tradingview, "history_bars",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("public feed used")))
    queued = CR.poll(_Bot(sc), 1, now=now)
    assert set(queued) == {"chart NAS100 rsi2_5m_22_24 5m", "chart XAUUSD rsi2_5m_22_24 5m"}
    assert len(sc._client.calls) >= 1
    assert all(interval in ("5", "15") and limit == 1200 for _sym, interval, limit in sc._client.calls)
    # NAS100 is fetched under the broker's own symbol name.
    assert "US100" in {sym for sym, _i, _l in sc._client.calls}


def test_poll_sends_no_entry_when_broker_candles_fail(monkeypatch):
    end = datetime(2026, 12, 29, 21, 55, tzinfo=NY)
    now = end.timestamp() + 300 + 1.0
    CR._SEEN = {}
    CR._CHECKED.clear()

    class _DownClient(_FakeBrokerClient):
        def get_candles(self, symbol, interval, limit):
            self.calls.append((symbol, interval, limit))
            raise RuntimeError("broker history unavailable")

    sc = _BrokerSc()
    sc._client = _DownClient()
    monkeypatch.setattr(CR.tradingview, "history_bars",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("public feed used")))
    assert CR.poll(_Bot(sc), 2, now=now) == []
    assert sc.calls == [] and sc._client.calls


def test_poll_falls_back_to_public_bars_during_broker_rate_limit(monkeypatch):
    end = datetime(2026, 12, 29, 21, 55, tzinfo=NY)
    bars = _chart_bars(end)
    now = end.timestamp() + 300 + 1.0
    CR._SEEN = {}
    CR._CHECKED.clear()
    sc = _BrokerSc(fail=True)
    public_calls = []

    def _public(market, interval, limit):
        public_calls.append((market, interval, limit))
        return bars

    monkeypatch.setattr(CR.tradingview, "history_bars", _public)
    queued = CR.poll(_Bot(sc), 3, now=now)
    assert set(queued) == {"chart NAS100 rsi2_5m_22_24 5m", "chart XAUUSD rsi2_5m_22_24 5m"}
    assert public_calls, "public feed must be used when broker bars are rate-limited"
    assert sc._client.calls, "broker feed is tried first"


def test_revalidate_caches_each_market_series_once():
    calls = []
    bars = [{"t": 10_000 + i * 300_000, "o": 1.0, "h": 1.1, "l": 0.9, "c": 1.0} for i in range(3)]

    def fetch(market, interval, limit):
        calls.append((market, interval, limit))
        return bars

    out = CR.revalidate(1, fetch=fetch, now=5000.0)
    # Every active rule's allowed markets and timeframe, fetched once per series;
    # chart and flow rules share the same 5m / 15m series, ATM rules add 1m.
    active = set(CR.active_ids())
    want = set()
    for r in CR.RULES:
        if r["id"] not in active:
            continue
        markets = (r["market"],) if r.get("market") else (r.get("markets") or CR.MARKETS)
        for m in markets:
            want.add((m, str(int(r["tf"]) // 60)))
    assert len(calls) == len(want) == len({(m, i) for m, i, _ in calls})
    assert {(m, i) for m, i, _ in calls} == want
    assert calls.count(("NAS100", "5", 1200)) == 1
    assert calls.count(("NAS100", "15", 1200)) == 1
    assert out["errors"] == 0
    state = CR._load_state()
    assert state["last_revalidate_errors"] == 0 and state["last_revalidate_trades"] == 0


def test_revalidate_retries_rate_limit_once_and_counts_the_error(monkeypatch):
    monkeypatch.setattr(CR.time, "sleep", lambda _s: None)
    calls = []
    bars = [{"t": 10_000 + i *300_000, "o": 1.0, "h": 1.1, "l": 0.9, "c": 1.0} for i in range(3)]

    def fetch(market, interval, limit):
        calls.append((market, interval, limit))
        if market == "NAS100" and interval == "15":
            raise RuntimeError("TradeLocker Cloudflare 1015; broker-side rate limit")
        return bars

    out = CR.revalidate(1, fetch=fetch, now=5000.0)
    # One retry for the blocked NAS100 15m series, then the cached failure stops
    # the three 15m chart rules and two 15m flow rules from hammering again.
    assert calls.count(("NAS100", "15", 1200)) == 2
    assert out["errors"] == 1
    assert CR._load_state()["last_revalidate_errors"] == 1


def test_broker_fetch_binds_scanner_and_symbol_for_replay():
    end = datetime(2026, 12, 29, 21, 55, tzinfo=NY)
    bars = _chart_bars(end)
    sc = _BrokerSc(bars)
    fetch = CR.broker_fetch(_Bot(sc), 1)
    assert fetch("NAS100", "5", 400) == bars
    assert sc._client.calls == [("US100", "5", 400)]


def test_poll_only_runs_rules_matching_active_allout_selections(monkeypatch):
    monkeypatch.delenv("CHART_RULES_ONLY", raising=False)
    monkeypatch.setattr(CR, "evaluate_chart", _fake_eval({"CHART_RSI2_5m_22_24", "CHART_EMA_PB_5m_22_24"}))
    end = datetime(2026, 12, 29, 21, 55, tzinfo=NY)
    bars = _chart_bars(end)
    now = end.timestamp() + 300 + 1.0

    class Picked(_Sc):
        def __init__(self):
            super().__init__()
            self.markets = {"NAS100": "indices"}
            self.tfs = [300]
            self._picks = True
            self.modes = ("ema_pb_5m_22_24",)

    sc = Picked()
    queued = CR.poll(_Bot(sc), 1, fetch=lambda m, i, l: bars, now=now)
    assert len(queued) == 1 and "ema_pb_5m_22_24" in queued[0]
    assert sc.calls and all(c["market"] == "NAS100" and c["tf"] == 300
                           and "ema_pb_5m_22_24" in c["label"] for c in sc.calls)


def test_poll_honors_active_timeframes_and_markets(monkeypatch):
    monkeypatch.delenv("CHART_RULES_ONLY", raising=False)
    monkeypatch.setattr(CR, "evaluate_chart", _fake_eval({"CHART_RSI2_5m_22_24", "CHART_EMA_PB_5m_22_24"}))
    end = datetime(2026, 12, 29, 21, 55, tzinfo=NY)
    bars = _chart_bars(end)
    now = end.timestamp() + 300 + 1.0

    class OtherTf(_Sc):
        def __init__(self):
            super().__init__()
            self.markets = {"NAS100": "indices"}
            self.tfs = [900]

    sc = OtherTf()
    assert CR.poll(_Bot(sc), 1, fetch=lambda m, i, l: bars, now=now) == []
    assert sc.calls == []

    class OtherMarket(_Sc):
        def __init__(self):
            super().__init__()
            self.markets = {"XAUUSD": "metals"}
            self.tfs = [300]

    sc2 = OtherMarket()
    queued = CR.poll(_Bot(sc2), 1, fetch=lambda m, i, l: bars, now=now)
    assert queued and all(c["market"] == "XAUUSD" for c in sc2.calls)
