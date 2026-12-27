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
                 "/mf/api/freebuff", "/mf/api/risk", "/mf/api/nova", "/mf/api/nova/roster"):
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
    for page in ("nova", "overview", "markets", "strategies", "models", "brain", "risk", "agents", "freebuff", "chat"):
        r = client.get("/mf/" + page)
        assert r.status_code == 200, page
    assert client.get("/mf/desk").status_code == 200
    assert client.get("/mf/not-a-page").status_code == 404
    for needle in ('id="popout"', 'id="neural-canvas"', 'id="refinement-body"', 'id="validation-body"',
                   'href="/mf/brain"', 'href="/mf/models"', 'data-pop="agent"'):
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
