"""Mainframe Quant Desk: routes, run/idea hooks, strategy deck merge and page shell."""
from __future__ import annotations

import json

import pytest


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from bot import mainframe

    monkeypatch.setenv("MAINFRAME_PASSWORD", "test-pass")
    monkeypatch.setenv("STORAGE_PATH", str(tmp_path / "bot.db"))
    monkeypatch.setenv("ATH_DESK_PIPELINE", str(tmp_path / "desk" / "pipeline"))
    monkeypatch.setattr(mainframe, "_uid", lambda: None)
    monkeypatch.setattr(mainframe, "_ctx", {})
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


def test_desk_page_shell(client):
    r = client.get("/mf/desk")
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    assert "Quant Desk" in html


def test_mainframe_includes_desk_section(client):
    html = client.get("/mf").get_data(as_text=True)
    for needle in ("Quant Desk", "Open Quant Desk", "/mf/api/desk", "desk-run-btn", "desk-board"):
        assert needle in html
    for needle in ("NOVA", "Neural Net", "Code of Honor", "Risk Desk", "Freebuff", "Market Watch"):
        assert needle in html
    assert "MUSASHI" not in html


def test_desk_requires_login(client):
    for path in ("/mf/api/desk", "/mf/api/desk/doc?key=charter"):
        assert client.get(path).status_code == 401
    assert client.post("/mf/api/desk/run", json={"role": "all"}).status_code == 401
    assert client.post("/mf/api/desk/idea", json={"title": "x"}).status_code == 401


def test_desk_board_and_docs_after_login(client):
    login(client)
    r = client.get("/mf/api/desk")
    assert r.status_code == 200
    body = r.get_json()
    assert body["ok"] is True
    assert isinstance(body["stages"], list) and len(body["stages"]) == 9
    assert len(body["library"]) >= 5
    assert {row["name"] for row in body["library"]} >= {"ronin_fvg_reclaim", "ronin_range_choch"}
    assert body["counts"]["library"] == len(body["library"])
    doc = client.get("/mf/api/desk/doc?key=charter")
    assert doc.status_code == 200
    j = doc.get_json()
    assert "Charter" in j["title"] and "Charter" in j["text"]
    role = client.get("/mf/api/desk/doc?key=analyst")
    assert role.status_code == 200 and "Analyst" in role.get_json()["title"]
    assert client.get("/mf/api/desk/doc?key=does/not/exist").status_code == 404
    assert client.get("/mf/api/desk/doc?key=../../etc/passwd").status_code == 404


def test_desk_run_routes(client, monkeypatch):
    from bot import desk

    monkeypatch.setattr(desk, "run_role",
                        lambda role, topic="", use_ai=True: {"ok": True, "role": role, "actions": [f"ran {role}"],
                                                             "summary": "ok", "error": ""})
    monkeypatch.setattr(desk, "run_swarm",
                        lambda topic="", use_ai=True: {"ok": True, "actions": ["swarm ok"], "roles": {},
                                                       "errors": [], "summary": "swarm done"})
    login(client)
    r = client.post("/mf/api/desk/run", json={"role": "all"})
    assert r.status_code == 200 and r.get_json()["summary"] == "swarm done"
    r2 = client.post("/mf/api/desk/run", json={"role": "analyst"})
    assert r2.status_code == 200 and r2.get_json()["actions"] == ["ran analyst"]
    r3 = client.post("/mf/api/desk/run", json={"role": "scout", "topic": "gold"})
    assert r3.status_code == 200 and r3.get_json()["role"] == "scout"


def test_desk_run_async_job(client, monkeypatch):
    import time

    from bot import desk

    def fake_swarm(topic="", use_ai=True, progress=None):
        if progress:
            progress("analyst", {"ok": True, "actions": ["a"]})
        return {"ok": True, "actions": ["swarm ok"], "roles": {}, "errors": [], "summary": "swarm done"}

    monkeypatch.setattr(desk, "run_swarm", fake_swarm)
    login(client)
    r = client.post("/mf/api/desk/run", json={"role": "all", "async": True})
    assert r.status_code == 200
    body = r.get_json()
    assert body["ok"] and body["job_id"] and body["status"] == "running"
    st = {}
    for _ in range(150):
        st = client.get("/mf/api/desk/job?id=" + body["job_id"]).get_json()
        if st["status"] == "done":
            break
        time.sleep(0.02)
    assert st["status"] == "done" and st["result"]["summary"] == "swarm done"
    assert client.get("/mf/api/desk/job?id=J-9999").get_json()["status"] == "missing"


def test_desk_doc_missing_card_file_is_soft(client):
    from bot import desk

    login(client)
    lead = desk.create_lead("Soft doc", "Test.", "owner")
    r = client.get(f"/mf/api/desk/doc?key=card/{lead['card']}/card")
    assert r.status_code == 200
    j = r.get_json()
    assert j["missing"] is True and j["text"] == ""


def test_desk_board_includes_job_state(client):
    login(client)
    body = client.get("/mf/api/desk").get_json()
    assert body["ok"] is True and isinstance(body.get("job"), dict)


def test_desk_idea_route(client, monkeypatch):
    from bot import desk

    seen = {}

    def fake_lead(title, thesis="", source="", role="owner"):
        seen.update(title=title, thesis=thesis, source=source, role=role)
        return {"ok": True, "card": "Q-0006", "folder": "Q-0006-test"}

    monkeypatch.setattr(desk, "create_lead", fake_lead)
    login(client)
    r = client.post("/mf/api/desk/idea", json={"title": "My idea", "thesis": "Sweep and revert"})
    assert r.status_code == 200 and r.get_json()["card"] == "Q-0006"
    assert seen == {"title": "My idea", "thesis": "Sweep and revert",
                    "source": "owner via Mainframe", "role": "owner"}
    assert client.post("/mf/api/desk/idea", json={}).status_code == 400


def test_backtest_includes_desk_library(client, tmp_path):
    (tmp_path / "research_results.json").write_text(json.dumps({
        "variants_tested": 100, "datasets": 10, "generated_at": "2026-12-17 07:00 UTC",
        "winners": [{"name": "ronin_fvg_sweep", "trades": 850, "win_rate": 0.41, "expectancy": 0.224,
                     "profit_factor": 1.62, "total_r": 190.4, "max_dd": 22.5,
                     "positive_datasets_pct": 0.72, "timeframe": "15m", "params": {"rr": 2.0}}],
    }), encoding="utf-8")
    login(client)
    body = client.get("/mf/api/backtest").get_json()
    assert isinstance(body["desk"], list) and len(body["desk"]) >= 5
    assert body["winners"][0]["name"] == "ronin_fvg_sweep"
    assert body["winners"][0]["code_of_honor"] is True
