"""Mainframe dashboard: auth, guarded JSON endpoints and page shell."""
from __future__ import annotations

import json

import pytest


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from bot import mainframe

    monkeypatch.setenv("MAINFRAME_PASSWORD", "test-pass")
    monkeypatch.setenv("STORAGE_PATH", str(tmp_path / "bot.db"))
    monkeypatch.setattr(mainframe, "_uid", lambda: None)
    monkeypatch.setattr(mainframe, "_ctx", {})
    from bot import nova
    for k in ("NOVA_BRIDGE_URL", "NOVA_URL", "NOVA_BASE_URL", "NOVA_BRIDGE_TOKEN", "NOVA_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(nova, "news_headlines", lambda limit=6: {"items": [], "ts": 0, "cached": False, "stale": False, "error": "test"})
    monkeypatch.setattr(nova, "_NEWS_WARM", {"busy": False})
    monkeypatch.setattr(nova, "_HEALTH_CACHE", {"ts": 0.0, "data": None})
    mainframe._mkt_cache.update(ts=0.0, rows=[])
    monkeypatch.setattr(
        mainframe,
        "_mk_fetch",
        lambda row: {"symbol": row[0], "label": row[1], "kind": row[3], "ok": True,
                     "source": row[2], "price": 100.0, "change_pct": 1.5},
    )
    app = mainframe.make_app()
    app.config.update(TESTING=True)
    with app.test_client() as c:
        yield c


def login(client):
    r = client.post("/mf/api/login", json={"password": "test-pass"})
    assert r.status_code == 200 and r.get_json()["ok"] is True


def test_page_shell(client):
    r = client.get("/mf")
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    for needle in ("NOVA", "Neural Net", "Code of Honor", "Risk Desk", "Freebuff", "Market Watch",
                   "Nova Command Deck", "Agent Roster", "neuron-canvas", "/mf/api/nova", "Today's Trade Breakdown"):
        assert needle in html
    assert "MUSASHI" not in html


def test_health(client):
    r = client.get("/mf/health")
    assert r.status_code == 200 and r.get_data(as_text=True) == "ok"


def test_requires_login(client):
    assert client.get("/mf/api/state").status_code == 401
    for path in ("/mf/api/models", "/mf/api/brain", "/mf/api/market", "/mf/api/backtest",
                 "/mf/api/freebuff", "/mf/api/risk", "/mf/api/nova", "/mf/api/nova/roster",
                 "/mf/api/journal", "/mf/api/chart", "/mf/api/backtest-lab", "/mf/api/news"):
        assert client.get(path).status_code == 401
    assert client.post("/mf/api/nova/ask", json={"message": "hi"}).status_code == 401
    assert client.post("/mf/api/login", json={"password": "nope"}).status_code == 401
    assert client.post("/mf/api/login", json={}).status_code == 401


def test_authed_endpoints_return_json(client):
    login(client)
    state = client.get("/mf/api/state")
    assert state.status_code == 200
    data = state.get_json()
    for key in ("uid", "mode", "local", "gemini", "lessons", "freebuff", "server_time", "nova", "today_breakdown"):
        assert key in data
    assert data["nova"]["name"] == "Nova"

    for path, key in (("/mf/api/models", "providers"), ("/mf/api/brain", "neural"),
                      ("/mf/api/market", "rows"), ("/mf/api/backtest", "winners"),
                      ("/mf/api/freebuff", "status"), ("/mf/api/risk", "available"),
                      ("/mf/api/nova", "roster")):
        r = client.get(path)
        assert r.status_code == 200, path
        body = r.get_json()
        assert isinstance(body, dict) and key in body, (path, body)

    market = client.get("/mf/api/market").get_json()
    assert len(market["rows"]) == 7 and all(row["ok"] for row in market["rows"])


def test_backtest_normalizes_research_and_legacy(client, tmp_path):
    from bot import mainframe

    (tmp_path / "research_results.json").write_text(json.dumps({
        "variants_tested": 12000,
        "datasets": 96,
        "generated_at": "2026-12-17 07:00 UTC",
        "winners": [
            {"name": "ronin_fvg_sweep", "trades": 850, "win_rate": 0.41, "expectancy": 0.224,
             "profit_factor": 1.62, "total_r": 190.4, "max_dd": 22.5,
             "positive_datasets_pct": 0.72, "timeframe": "15m", "params": {"rr": 2.0}},
        ],
    }))
    (tmp_path / "backtest_tune_a.json").write_text(json.dumps({
        "ema_cross_sma_filter": {"trades": 5840, "win_rate": 26.2, "expectancy": -0.307,
                                 "profit_factor": 0.69, "total_r": -1791.9, "max_dd": 1820.3},
    }))
    login(client)
    body = client.get("/mf/api/backtest").get_json()
    assert body["variants_tested"] == 12000 and body["datasets"] == 96
    w = body["winners"][0]
    assert w["name"] == "ronin_fvg_sweep" and w["code_of_honor"] is True
    assert w["win_rate"] == pytest.approx(41.0)
    assert w["positive_pct"] == pytest.approx(72.0)
    assert w["expectancy"] == pytest.approx(0.224)
    legacy = {row["name"]: row for row in body["legacy"]}
    assert legacy["ema_cross_sma_filter"]["expectancy"] == pytest.approx(-0.307)


def test_models_payload_fallback(client, monkeypatch):
    from bot import mainframe

    monkeypatch.setattr(mainframe, "models_payload", lambda: {"providers": [], "configured": [],
                                                               "last_model": "", "mode": "auto"})
    login(client)
    body = client.get("/mf/api/models").get_json()
    assert body["providers"] == [] and body["configured"] == []


def test_logout(client):
    login(client)
    assert client.get("/mf/api/state").status_code == 200
    assert client.post("/mf/api/logout").status_code == 200
    assert client.get("/mf/api/state").status_code == 401


def test_route_pages_and_learning_payloads(client):
    html = client.get("/mf").get_data(as_text=True)
    for page in ("nova", "overview", "markets", "strategies", "models", "brain", "risk", "agents", "freebuff", "chat",
                 "account", "charts", "backtest", "news"):
        r = client.get("/mf/" + page)
        assert r.status_code == 200, page
    assert client.get("/mf/desk").status_code == 200
    assert client.get("/mf/not-a-page").status_code == 404
    for needle in ('id="popout"', 'id="neural-canvas"', 'id="refinement-body"', 'id="validation-body"',
                   'href="/mf/brain"', 'href="/mf/models"', 'data-pop="agent"',
                   'id="account"', 'id="charts"', 'id="backtest"', 'id="news"',
                   'href="/mf/account"', 'href="/mf/charts"', 'href="/mf/backtest"', 'href="/mf/news"',
                   'Trading Calendar', 'Auto Journal', 'Chart Lab', 'Eval Pass Odds', 'Economic Calendar',
                   '/mf/api/journal', '/mf/api/chart', '/mf/api/backtest-lab', '/mf/api/news'):
        assert needle in html, needle
    login(client)
    brain = client.get("/mf/api/brain").get_json()
    assert "refinement" in brain and "validation" in brain and "validation_cycle" in brain
    nova = client.get("/mf/api/nova").get_json()
    assert "activity" in nova and "nodes" in nova.get("neuron", {})


def test_register_handlers_on_real_telegram_app():
    """The /web handlers must register on python-telegram-bot without errors."""
    from telegram.ext import Application, CallbackQueryHandler, CommandHandler

    from bot import mainframe

    tg_app = Application.builder().token("123456:TEST-TOKEN-NOT-USED").build()
    mainframe.register(tg_app)
    groups = tg_app.handlers
    assert any(isinstance(h, CommandHandler) and "web" in h.commands
               for handlers in groups.values() for h in handlers)
    assert any(isinstance(h, CallbackQueryHandler) and getattr(h.pattern, "pattern", None) == r"^mf:web$"
               for h in groups.get(-1, []))


def test_journal_calendar_and_trade_chart(client, tmp_path, monkeypatch):
    from types import SimpleNamespace

    from bot import mainframe, tradingview
    from bot.brain import Brain

    store = SimpleNamespace(_db_path=str(tmp_path / "bot.db"))
    brain = Brain(tmp_path / "brain.db")
    tid = brain.record_trade(
        user_id=42, opened_at=1699999000.0, closed_at=1700000000.0, symbol="XAUUSD",
        broker="tradelocker", is_paper=True, mode="rsi2_15m_pullback", tf=900, side=1,
        qty=0.1, entry=2000.0, exit=2010.0, gross=100.0, fees=2.0, net=98.0,
        risk_money=50.0, exit_reason="take_profit", quality=80.0, risk_mult=1.0,
        allout=False, executed=False, setup_label="", stop_price=1995.0,
        context={"narrative": {"why": "test setup", "text": "Trade: XAUUSD LONG · entry 2000 · stop 1995 · target 2010."}},
    )
    if not tid:
        tid = int(brain.trades(42)[0]["id"])
    monkeypatch.setattr(mainframe, "_ctx", {"store": store})
    monkeypatch.setattr(mainframe, "_uid", lambda: 42)
    bars = []
    for i in range(60):
        o = 100.0 + i * 0.1
        bars.append({"t": 1_700_000_000_000 + i * 900_000, "o": o, "h": o + 0.4,
                     "l": o - 0.3, "c": o + 0.1, "v": 100.0 + i})
    monkeypatch.setattr(tradingview, "history_bars", lambda name, interval, limit=300: bars[:limit])
    login(client)
    j = client.get("/mf/api/journal").get_json()
    assert j["available"] is True
    assert j["summary"]["trades"] == 1 and j["summary"]["net"] == 98.0
    assert j["calendar"][0]["date"] == "2023-11-14"
    assert j["journal"][0]["trades"][0]["id"] == tid
    assert j["trades"][0]["setup"] == "rsi2_15m_pullback"
    chart = client.get("/mf/api/chart?symbol=XAUUSD&tf=15").get_json()
    assert chart["ok"] is True and len(chart["bars"]) == 60
    assert chart["synthetic"] is False and "real completed" in chart["data_source"].lower()
    assert chart["last_bar_at"] == 1_700_000_000_000 + 59 * 900_000
    assert len(chart["indicators"]["ema20"]) == 60
    assert chart["indicators"]["poc"] is not None and chart["last"]["rsi"] is not None
    tchart = client.get(f"/mf/api/chart?trade={tid}").get_json()
    assert tchart["ok"] is True and tchart["tf"] == "15"
    lv = tchart["levels"]
    assert lv["trade_id"] == tid and lv["entry"] == 2000.0 and lv["exit"] == 2010.0
    assert lv["stop"] == 1995.0 and lv["target"] == 2010.0


def test_chart_uses_broker_candles_when_connected(client, monkeypatch):
    from bot import mainframe

    now_ms = 1_800_000_000_000
    rows = [{"t": now_ms - (60 - i) * 900_000, "o": 100.0 + i * 0.05,
             "h": 100.1 + i * 0.05, "l": 99.9 + i * 0.05, "c": 100.02 + i * 0.05,
             "v": 12.0} for i in range(60)]

    class _Client:
        def get_candles(self, symbol, interval="15", limit=400):
            return rows[-limit:]

    class _Scanner:
        _client = _Client()

    class _Manager:
        def allout_scanner(self, uid):
            return _Scanner()

    monkeypatch.setattr(mainframe, "_ctx", {"manager": _Manager()})
    p = mainframe.chart_payload("EURUSD", "15", limit=60)
    assert p["ok"] is True and len(p["bars"]) == 60
    assert p["data_source"] == "broker candles (same feed as live orders)"
    assert "connected broker feed" in p["note"]
    assert p["bars"][0]["c"] == pytest.approx(100.02)


def test_backtest_lab_eval_odds_and_curve(client):
    login(client)
    r = client.get("/mf/api/backtest-lab?modes=asia_range_sweep&trials=200&risk_pct=0.5").get_json()
    assert r["available"] is True
    assert r["params"]["trials"] == 200 and r["params"]["pool_size"] > 0
    assert 0 <= r["eval"]["pass"] <= 100 and 0 <= r["eval"]["fail"] <= 100
    assert len(r["equity_curve"]) > 10
    assert any(m["mode"] == "asia_range_sweep" for m in r["modes"])
    assert r["data"]["method"] and r["curve_source"]
    assert all("fresh" in m and "source" in m for m in r["modes"])


def test_backtest_lab_style_preset_uses_survey_targets(client, monkeypatch):
    from bot import youpick

    calls = {}

    def fake_fit(elig, k, tpd, goal, max_loss, daily_loss, *, style="balanced"):
        calls["style"] = style
        picks = elig[:2]
        return {"picks": picks, "risk": 0.3, "goal": 4.0, "pass": 98.6, "fail": 0.4,
                "days": 18.0, "pass_target": 98.0, "days_target": 15.0,
                "days_direction": "min", "target_met": True, "days_met": True,
                "goal_requested": goal, "win_day_pct": 60.0, "daily_score": 0.7}

    monkeypatch.setattr(youpick, "_fit_pass", fake_fit)
    login(client)
    r = client.get("/mf/api/backtest-lab?style=conservative&goal_pct=8&max_loss_pct=5"
                   "&daily_loss_pct=2&trades_per_day=4&trials=200").get_json()
    assert r["available"] is True and calls["style"] == "conservative"
    assert r["style"] == "conservative" and r["params"]["style"] == "conservative"
    assert len(r["selected"]) == 2 and r["params"]["risk_pct"] == 0.3
    assert r["params"]["goal_pct"] == 4.0
    assert r["style_fit"]["pass_target"] == 98.0 and r["style_fit"]["days_direction"] == "min"
    assert r["eval"]["pass_target"] == 98.0
    assert "real completed bars" in r["note"].lower()


def test_news_payload_and_econ_parser(client, monkeypatch):
    from bot import mainframe

    monkeypatch.setattr(mainframe, "economic_calendar", lambda: {
        "items": [{"title": "CPI", "country": "USD", "impact": "High",
                   "date": "2027-01-01 13:30", "day": "2027-01-01", "ts": 1,
                   "actual": "", "forecast": "2.5%", "previous": "2.6%"}],
        "ts": 1_700_000_000.0, "warming": False, "error": "",
    })
    login(client)
    r = client.get("/mf/api/news").get_json()
    assert "headlines" in r and "top_stories" in r
    assert r["calendar"][0]["title"] == "CPI"
    parsed = mainframe._parse_econ_calendar([{
        "title": "CPI", "country": "USD", "date": "2027-01-01T08:30:00-05:00",
        "impact": "High", "forecast": "2.5%", "previous": "2.6%",
    }])
    assert parsed[0]["day"] == "2027-01-01" and parsed[0]["date"] == "2027-01-01 13:30"
