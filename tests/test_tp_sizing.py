"""Take-profit sizing by volume and volatility, and its review feedback."""
from __future__ import annotations

import asyncio
import time

import pytest

from bot import discovery, tp_sizing


def _regime_bars(n: int = 90, *, vol: float = 100.0, last_vol: float | None = None,
                 wide_last: int = 0, last_range: float = 1.0) -> list[dict[str, float]]:
    bars = []
    for i in range(n):
        t = 1_700_000_000_000 + i * 300_000
        o = c = 100.0 + 0.01 * i
        rng = last_range if i >= n - wide_last else 1.0
        v = last_vol if (i == n - 1 and last_vol is not None) else vol
        bars.append({"t": t, "o": o, "h": o + rng / 2.0, "l": o - rng / 2.0, "c": c, "v": v})
    return bars


HOT = _regime_bars(wide_last=4, last_range=2.4, last_vol=200.0)
QUIET = _regime_bars(wide_last=6, last_range=0.3, last_vol=40.0)


def test_hot_volume_and_volatility_widen_the_target():
    reg = tp_sizing.read_regime(HOT)
    assert reg["rel_volume"] == pytest.approx(2.0)
    assert reg["atr_ratio"] == pytest.approx(1.4, abs=0.05)
    mult, bucket, reason = tp_sizing.target_multiplier(reg)
    assert mult == pytest.approx(1.30)
    assert bucket == "hot"
    assert "fuel" in reason and "volume 2.0x normal" in reason
    # The full reading returned by regime_for carries the same decision.
    full = tp_sizing.regime_for("XAUUSD", 300, bars=HOT)
    assert full["bucket"] == "hot" and full["tp_bucket"] == "hot"
    assert full["tp_mult"] == pytest.approx(1.30)


def test_thin_volume_or_quiet_volatility_shorten_the_target():
    reg = tp_sizing.read_regime(QUIET)
    assert reg["rel_volume"] == pytest.approx(0.4)
    assert reg["atr_ratio"] == pytest.approx(0.7, abs=0.05)
    mult, bucket, reason = tp_sizing.target_multiplier(reg)
    assert mult == pytest.approx(0.75)
    assert bucket == "quiet"
    assert "nearer" in reason and "volume 0.4x normal" in reason


def test_missing_volume_uses_volatility_only_and_missing_data_is_neutral():
    no_vol = [dict(b, v=0.0) for b in HOT]
    reg = tp_sizing.read_regime(no_vol)
    assert reg["rel_volume"] is None
    mult, bucket, _ = tp_sizing.target_multiplier(reg)
    assert mult == pytest.approx(1.15) and bucket == "hot"

    short = tp_sizing.regime_for("XAUUSD", 300, bars=HOT[:5])
    assert short["tp_mult"] == 1.0 and short["bucket"] == "unknown"
    assert tp_sizing.target_multiplier(short)[2] == ""

    calm = tp_sizing.read_regime(_regime_bars(wide_last=0, last_vol=100.0))
    assert calm["rel_volume"] == pytest.approx(1.0)
    assert calm["atr_ratio"] == pytest.approx(1.0, abs=0.02)
    mult, bucket, _ = tp_sizing.target_multiplier(calm)
    assert mult == 1.0 and bucket == "normal"


def test_apply_target_widens_and_shortens_both_directions():
    hot = tp_sizing.regime_for("XAUUSD", 300, bars=HOT)
    quiet = tp_sizing.regime_for("XAUUSD", 300, bars=QUIET)
    tg, mult, note = tp_sizing.apply_target(110.0, side=1, entry=100.0, stop=95.0, regime=hot)
    assert tg == pytest.approx(113.0) and mult == pytest.approx(1.30) and "fuel" in note
    tg, mult, _ = tp_sizing.apply_target(90.0, side=-1, entry=100.0, stop=105.0, regime=hot)
    assert tg == pytest.approx(87.0) and mult == pytest.approx(1.30)
    tg, mult, note = tp_sizing.apply_target(110.0, side=1, entry=100.0, stop=95.0, regime=quiet)
    assert tg == pytest.approx(107.5) and mult == pytest.approx(0.75) and "nearer" in note
    tg, mult, _ = tp_sizing.apply_target(90.0, side=-1, entry=100.0, stop=105.0, regime=quiet)
    assert tg == pytest.approx(92.5) and mult == pytest.approx(0.75)
    # Learned correction from trade reviews scales the prior, inside safe bounds.
    tg, mult, note = tp_sizing.apply_target(110.0, side=1, entry=100.0, stop=95.0,
                                            regime=hot, learned=0.80)
    assert tg == pytest.approx(110.4) and mult == pytest.approx(1.04)
    assert "trade reviews" in note
    tg, mult, _ = tp_sizing.apply_target(110.0, side=1, entry=100.0, stop=95.0,
                                         regime=hot, learned=5.0)
    assert mult == pytest.approx(1.50) and tg == pytest.approx(115.0)
    # Nothing to size: target stays exactly as it was.
    assert tp_sizing.apply_target(None, side=1, entry=100.0, stop=95.0, regime=hot) == (None, 1.0, "")
    assert tp_sizing.apply_target(110.0, side=1, entry=100.0, stop=95.0, regime=None) == (110.0, 1.0, "")


def test_regime_for_caches_and_falls_back_when_bars_fail(monkeypatch):
    tp_sizing.clear_cache()
    calls = []

    def fake_fetch(symbol, tf, limit=140):
        calls.append((symbol, tf))
        return HOT

    monkeypatch.setattr(tp_sizing, "_fetch_bars", fake_fetch)
    first = tp_sizing.regime_for("XAUUSD", 300, now=1000.0)
    second = tp_sizing.regime_for("XAUUSD", 300, now=1010.0)
    assert first["tp_mult"] == pytest.approx(1.30) and second["tp_mult"] == pytest.approx(1.30)
    assert len(calls) == 1
    tp_sizing.regime_for("XAUUSD", 300, now=1200.0)
    assert len(calls) == 2

    def boom(symbol, tf, limit=140):
        raise RuntimeError("feed down")

    tp_sizing.clear_cache()
    monkeypatch.setattr(tp_sizing, "_fetch_bars", boom)
    neutral = tp_sizing.regime_for("XAUUSD", 300, now=2000.0)
    assert neutral["tp_mult"] == 1.0 and neutral["bucket"] == "unknown"


def test_history_bars_keeps_volume_and_history_ohlc_keeps_its_shape(monkeypatch):
    from bot import tradingview

    now = time.time()
    step = 300_000
    raw = [{"t": (now - 3 * 300) * 1000 + i * step, "o": 10.0 + i, "h": 10.5 + i,
            "l": 9.5 + i, "c": 10.2 + i, "v": 50.0 + i} for i in range(3)]
    raw.append({"t": now * 1000, "o": 13.0, "h": 14.0, "l": 12.0, "c": 13.5, "v": 999.0})
    monkeypatch.setattr(tradingview, "_fetch_bars", lambda name, interval, limit: raw)
    bars = tradingview.history_bars("XAUUSD", "5", 10)
    assert len(bars) == 3 and bars[-1]["v"] == 52.0
    assert set(bars[0]) == {"t", "o", "h", "l", "c", "v"}
    tuples = tradingview.history_ohlc("XAUUSD", "5", 10)
    assert tuples[-1] == (pytest.approx((now - 300)), 12.0, 12.5, 11.5, 12.2)


def test_chart_setup_target_follows_volume_and_volatility(tmp_path, monkeypatch):
    from bot.allout import AllOutScanner
    from bot.brain import Brain
    from bot.models import UserConfig

    class Client:
        def get_last_price(self, symbol):
            return 3760.8

    def run(bars):
        tp_sizing.clear_cache()
        monkeypatch.setattr(tp_sizing, "_fetch_bars", lambda symbol, tf, limit=140: bars)
        sc = AllOutScanner(1, UserConfig(broker="tradelocker"),
                           Brain(tmp_path / f"chart_{id(bars)}.db"),
                           {"exec": "paper", "scope": "all"})
        sc.running = True
        assert sc.request_chart_entry("XAUUSD", 1, 10.0, 2.0, "trend breakout", tf=300) == ""
        asyncio.run(sc._drain_chart_queue(Client()))
        return sc.positions["XAUUSD"]

    hot = run(HOT)
    assert hot.target == pytest.approx(3760.8 + 20.0 * 1.30, abs=0.011)
    assert hot.context["market"]["tp_bucket"] == "hot"
    assert hot.context["market"]["rel_volume"] == pytest.approx(2.0)
    assert "target 1.30x" in hot.note
    assert "take profit:" in hot.context["narrative"]["risk"]
    assert "target 1.30x" in hot.context["narrative"]["risk"]
    assert abs(hot.target - hot.entry) / abs(hot.entry - hot.stop) == pytest.approx(2.6, abs=0.02)

    quiet = run(QUIET)
    assert quiet.target == pytest.approx(3760.8 + 20.0 * 0.75, abs=0.011)
    assert quiet.context["market"]["tp_bucket"] == "quiet"
    assert abs(quiet.target - quiet.entry) / abs(quiet.entry - quiet.stop) == pytest.approx(1.5, abs=0.02)
    assert "target 0.75x" in quiet.note


def test_scanner_entry_target_follows_volume_and_volatility(monkeypatch):
    from bot import live_validation
    from bot.allout import AllOutScanner
    from bot.brain import Brain
    from bot.models import UserConfig
    from bot.strategy import StrategySignal

    monkeypatch.setattr(live_validation, "fresh_check", lambda *a, **k: None)

    class _FakeEngine:
        def update_settings(self, st):
            pass

        def bars_ready(self):
            return 260

        def update_modes(self, price, modes, event_timestamp=None, once_per_bucket=False, **kw):
            return {"false_sweep_reversal": StrategySignal(
                entry_signal=1, estimated_stop_price=price - 2.0, target_price=None,
                atr=1.0, note="test")}

        def seed(self, closes):
            pass

    def run(bars, name):
        tp_sizing.clear_cache()
        monkeypatch.setattr(tp_sizing, "_fetch_bars", lambda symbol, tf, limit=140: bars)
        cfg = UserConfig(broker="tradelocker")
        cfg.strategy.symbol = "XAUUSD"
        cfg.strategy.strategy_mode = "false_sweep_reversal"
        cfg.strategy.asset_class = "metals"
        cfg.strategy.take_profit_points = 0.0
        settings = {"exec": "paper", "scope": "market",
                    "setups": ["false_sweep_reversal"], "style": "all"}
        sc = AllOutScanner(1, cfg, Brain(f"/tmp/test_tp_sizing_{name}.db"), settings)
        sym = next(iter(sc.markets))
        sc._engines[(sym, 300)] = _FakeEngine()
        sc._client = object()
        asyncio.run(sc._tick(sym, 2000.0, time.time()))
        return sc.positions[sym]

    hot = run(HOT, "hot")
    assert hot.target == pytest.approx(2004.0 + 4.0 * 0.30, abs=0.02)
    assert hot.context["market"]["tp_bucket"] == "hot"
    assert "target 1.30x" in hot.note
    quiet = run(QUIET, "quiet")
    assert quiet.target == pytest.approx(2004.0 - 4.0 * 0.25, abs=0.02)
    assert quiet.context["market"]["tp_bucket"] == "quiet"


def test_review_keeps_regime_fields_and_plan_learns_from_them(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_PATH", str(tmp_path / "bot.db"))
    t0 = 1_700_000_000.0
    bars = [{"t": t0 - 300 * k, "o": 100.0, "h": 100.2, "l": 99.8, "c": 100.0}
            for k in range(1, 21)] + [{"t": t0, "o": 100.0, "h": 100.5, "l": 99.6, "c": 100.1}]
    trade = {"id": 7, "symbol": "XAUUSD", "mode": "chart_setup", "tf": 300, "side": 1,
             "entry": 100.0, "exit": 100.4, "opened_at": t0, "closed_at": t0 + 120,
             "r": 0.4, "net": 4.0, "stop_price": 99.6, "account": "demo",
             "setup_label": "trend breakout", "exit_reason": "broker_exit",
             "context": {"market": {"tp_bucket": "hot", "rel_volume": 1.8, "atr_ratio": 1.3,
                                    "asset_class": "metals"}}}
    ref = discovery.reflect_trade(trade, bars, 300, t0 + 400)
    assert ref is not None
    assert ref["tp_bucket"] == "hot"
    assert ref["rel_volume"] == pytest.approx(1.8) and ref["atr_ratio"] == pytest.approx(1.3)
    assert ref["context"]["market"]["tp_bucket"] == "hot"

    fade = [{"tp_bucket": "hot", "win": False, "r": -0.9, "mfe_r": 0.6, "mae_r": 0.9,
             "gave_back_loss": True, "fade": True}] * 6 + \
           [{"win": False, "r": -1.0, "mfe_r": 0.1, "mae_r": 1.0}] * 4
    plan = discovery.build_exit_plan(fade)
    assert plan["regime_scales"]["hot"] == pytest.approx(0.80)
    assert plan["regime_scales"]["quiet"] == pytest.approx(1.0)
    assert "hot entries fade before target" in plan["reason"]

    runner = [{"tp_bucket": "hot", "win": True, "r": 1.2, "mfe_r": 1.6, "mae_r": 0.2,
               "left_on_table_r": 0.8, "continued_after_exit": True}] * 6 + \
             [{"win": True, "r": 1.0, "mfe_r": 1.2, "mae_r": 0.2}] * 4
    plan2 = discovery.build_exit_plan(runner)
    assert plan2["regime_scales"]["hot"] == pytest.approx(1.15)
    assert "hot entries keep running after exit" in plan2["reason"]

    few = discovery.build_exit_plan(fade[:5] + fade[6:10])
    assert few["regime_scales"]["hot"] == pytest.approx(1.0)
