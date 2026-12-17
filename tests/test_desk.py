"""Quant Desk runtime: layout, seeding, card protocol, role runners and swarm."""
from __future__ import annotations

import json
import shutil

import pytest

from bot import desk


@pytest.fixture()
def pipe(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_PATH", str(tmp_path / "bot.db"))
    monkeypatch.setenv("ATH_DESK_PIPELINE", str(tmp_path / "desk" / "pipeline"))
    monkeypatch.setenv("ATH_DESK_SEED_LEADS", "0")
    path = tmp_path / "desk" / "pipeline"
    desk.ensure_layout()
    return path


def _card_md(card_id: str, title: str, rules: str = "Buy the reclaim.") -> str:
    return (
        f"---\nid: {card_id}\ntitle: {title}\nmode: \ninstrument: EURUSD\ntimeframe: 15m\n---\n\n"
        f"# {card_id} {title}\n\n## Warnings\n\nNone.\n\n## Hypothesis\n\nSweep and reclaim.\n\n"
        f"## Rules\n\n{rules}\n"
    )


def _move_out_of_library(pipe, card_id: str, dest: str) -> None:
    src = next((pipe / "7-library").glob(f"{card_id}-*"))
    shutil.move(str(src), str(pipe / dest / src.name))


def test_layout_seeds_active_strategies_once(pipe):
    b = desk.board()
    assert b["ok"]
    assert b["counts"]["library"] == 25
    assert {r["name"] for r in b["library"]} == set(desk._active_modes()[0])
    assert (pipe / "4-validate" / "waiting").is_dir()
    assert (pipe / "parked").is_dir() and (pipe / "retired").is_dir()
    assert desk.seed_strategies() == []
    assert all(r["trades"] > 0 for r in b["library"])
    assert len(b["stages"]) == 9
    assert len(b["seats"]) == 9
    assert any("seeded" in l["text"] for l in b["activity"])


def test_seed_leads_creates_research_cards(pipe, monkeypatch):
    from bot.desk_strategies import LEAD_MODES
    monkeypatch.setenv("ATH_DESK_SEED_LEADS", "1")
    created = desk.seed_strategies()
    assert len(created) == len(LEAD_MODES)
    for cid in created:
        card = desk.get_card(cid)
        assert card and card["location"] == "1-research/ready"
        assert card["mode"] in LEAD_MODES
    assert desk.seed_strategies() == []


def test_lead_docs_and_board(pipe):
    lead = desk.create_lead("Turn of month", "Buy the last day and sell the first.", "owner")
    cid = lead["card"]
    assert lead["ok"] and cid
    assert list((pipe / "1-research" / "ready").glob(f"{cid}-*"))
    card = desk.get_card(cid)
    assert card and "Turn of month" in card["lead"] and card["location"] == "1-research/ready"
    assert desk.read_doc("charter")["title"] == "Charter: the rules"
    assert desk.read_doc("role/analyst")["title"].startswith("Playbook")
    assert desk.read_doc(f"card/{cid}/lead")["text"]
    assert desk.read_doc("../../etc/passwd") is None
    assert desk.resolve_doc_key("quant") == "role/quant"
    assert desk.resolve_doc_key("head of desk") == "role/head-of-desk"
    text = desk.status_text()
    assert "Quant Desk" in text and "ronin_fvg_reclaim" in text
    brief = desk.brief()
    assert "QUANT DESK" in brief and "ronin_fvg_reclaim" in brief


def test_analyst_pass_moves_card_and_writes_it(pipe, monkeypatch):
    cid = desk.create_lead("Turn of month", "Buy the last day and sell the first.", "owner")["card"]
    reply = {
        "verdict": "pass", "move": "next", "log": "gate R passed; rules fixed before tests",
        "warning": "2026-12-17 · R · costs not yet checked on live spreads · gate R", "card_md": _card_md(cid, "Turn of month"),
    }
    monkeypatch.setattr(desk, "_ai", lambda system, prompt, **kw: json.dumps(reply))
    res = desk.run_role("analyst")
    assert res["ok"] and res["verdict"] == "pass"
    assert any("→ 2-build/ready" in a for a in res["actions"])
    moved = list((pipe / "2-build" / "ready").glob(f"{cid}-*"))
    assert moved, "card did not move to 2-build/ready"
    card = (moved[0] / "card.md").read_text(encoding="utf-8")
    assert "## Rules" in card and "costs not yet checked" in card
    assert "None." not in card.split("## Warnings")[1].split("##")[0]
    log = (moved[0] / "log.md").read_text(encoding="utf-8")
    assert "analyst · claimed" in log and "gate R passed" in log and "→ 2-build/ready" in log
    assert not list((pipe / "1-research" / "working").iterdir())


def test_bad_ai_reply_leaves_card_ready(pipe, monkeypatch):
    cid = desk.create_lead("Bad reply idea", "Test.", "owner")["card"]
    monkeypatch.setattr(desk, "_ai", lambda system, prompt, **kw: "sorry, I cannot reply in JSON")
    res = desk.run_role("analyst")
    assert not res["ok"] and "JSON" in res["error"]
    assert list((pipe / "1-research" / "ready").glob(f"{cid}-*"))
    assert not list((pipe / "1-research" / "working").iterdir())


def test_ai_failure_does_not_move(pipe, monkeypatch):
    cid = desk.create_lead("No AI idea", "Test.", "owner")["card"]
    def boom(*a, **k):
        raise RuntimeError("no provider key")
    monkeypatch.setattr(desk, "_ai", boom)
    res = desk.run_role("analyst")
    assert not res["ok"] and "AI unavailable" in res["error"]
    assert list((pipe / "1-research" / "ready").glob(f"{cid}-*"))


def test_desk_ai_retries_once_after_provider_failure(monkeypatch):
    from bot import llm
    calls: list[int] = []

    def flaky(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("gemini:gemini-3.8-flash: HTTP 503")
        return "answer", []

    monkeypatch.setattr(llm, "complete", flaky)
    monkeypatch.setattr(desk.time, "sleep", lambda *_: None)
    assert desk._ai("system", "prompt") == "answer"
    assert len(calls) == 2


def test_head_of_desk_log_drops_model_timestamp(pipe, monkeypatch):
    monkeypatch.setattr(desk, "_ai", lambda system, prompt, **kw: json.dumps({
        "summary": "Census complete: 25 library, 16 research ready.",
        "log": "2026-03-30 00:00 · head-of-desk · Census complete",
        "focus": None}))
    res = desk.run_role("head-of-desk")
    assert res["ok"] and "2026-03-30" not in res["actions"][0]
    line = (pipe / "reports" / "head-of-desk.log.md").read_text(encoding="utf-8").splitlines()[-1]
    assert "2026-03-30" not in line and line.count("head of desk") == 1 and "head-of-desk" not in line


def test_quant_wait_parks_in_waiting_with_gap(pipe, monkeypatch):
    _move_out_of_library(pipe, "Q-0001", "4-validate/ready")
    reply = {"verdict": "wait", "move": "wait", "log": "tlbot gap: Monte Carlo not implemented"}
    monkeypatch.setattr(desk, "_ai", lambda system, prompt, **kw: json.dumps(reply))
    res = desk.run_role("quant")
    assert res["ok"]
    moved = list((pipe / "4-validate" / "waiting").glob("Q-0001-*"))
    assert moved, "card did not move to waiting"
    assert "→ 4-validate/waiting" in (moved[0] / "log.md").read_text(encoding="utf-8")
    assert "WAITING" in res["actions"][0]


def test_verifier_fail_retires_card(pipe, monkeypatch):
    _move_out_of_library(pipe, "Q-0002", "3-verify/ready")
    reply = {"verdict": "fail", "move": "retire", "log": "defect: stop rule does not match the card"}
    monkeypatch.setattr(desk, "_ai", lambda system, prompt, **kw: json.dumps(reply))
    res = desk.run_role("verifier")
    assert res["ok"] and res["verdict"] == "fail"
    retired = list((pipe / "retired").glob("Q-0002-*"))
    assert retired and "→ retired" in (retired[0] / "log.md").read_text(encoding="utf-8")
    assert desk.board()["counts"]["retired"] == 1


def test_holdout_pass_returns_card_to_library(pipe, monkeypatch):
    _move_out_of_library(pipe, "Q-0003", "5-holdout/ready")
    reply = {"verdict": "pass", "move": "next", "log": "V6 hold-out passed on the sealed window"}
    monkeypatch.setattr(desk, "_ai", lambda system, prompt, **kw: json.dumps(reply))
    res = desk.run_role("quant")
    assert res["ok"]
    moved = list((pipe / "7-library").glob("Q-0003-*"))
    assert moved and "→ 7-library" in (moved[0] / "log.md").read_text(encoding="utf-8")
    assert desk.board()["counts"]["library"] == 25


def test_scout_needs_sources_and_writes_lead(pipe, monkeypatch):
    monkeypatch.setattr(desk, "_web_sources", lambda topic: [])
    res = desk.run_role("scout", "overnight momentum")
    assert not res["ok"] and "no sources" in res["error"]
    monkeypatch.setattr(desk, "_web_sources", lambda topic: [{"title": "Paper", "url": "https://example.com/p", "snippet": "x"}])
    reply = {"title": "Overnight drift", "source": "Paper — https://example.com/p",
             "lead_md": "# Overnight drift\n\n## The idea in two sentences\n\nDrift after close.", "log": "lead drafted"}
    monkeypatch.setattr(desk, "_ai", lambda system, prompt, **kw: json.dumps(reply))
    res = desk.run_role("scout", "overnight momentum")
    cid = res["card"]
    assert res["ok"] and cid
    lead = desk.get_card(cid)
    assert lead["location"] == "1-research/ready" and "Drift after close" in lead["lead"]
    assert f"id: {cid}" in lead["lead"]


def test_advisory_roles_write_notes(pipe, monkeypatch):
    monkeypatch.setattr(desk, "_ai", lambda system, prompt, **kw: json.dumps({
        "title": "Desk note", "report_md": "# Desk note\n\nNo correlation data yet.", "log": "note written"}))
    pm = desk.run_role("portfolio-manager")
    assert pm["ok"] and list((pipe / "portfolios").glob("P-0001-*.md"))
    prop = desk.run_role("prop-strategist")
    assert prop["ok"] and list((pipe / "prop").glob("F-0001-*.md"))
    hod = desk.run_role("head-of-desk")
    assert hod["ok"] and "head of desk" in (pipe / "reports" / "head-of-desk.log.md").read_text(encoding="utf-8")


def test_head_of_desk_updates_focus(pipe, monkeypatch):
    monkeypatch.setattr(desk, "_ai", lambda system, prompt, **kw: json.dumps({
        "summary": "Library has 5 strategies. Nothing waits.", "log": "daily census",
        "focus": "test volatility filters on XAUUSD"}))
    res = desk.run_role("head-of-desk")
    assert res["ok"] and "daily census" in res["summary"] or res["actions"]
    assert "test volatility filters" in (pipe / "focus.md").read_text(encoding="utf-8")
    assert "daily census" in (pipe / "reports" / "head-of-desk.log.md").read_text(encoding="utf-8")


def test_unknown_role(pipe):
    res = desk.run_role("wizard")
    assert not res["ok"] and "Unknown role" in res["error"]


def test_swarm_runs_every_role_and_collects_actions(pipe, monkeypatch):
    called: list[tuple[str, str]] = []

    def fake_run_role(role_key, topic="", use_ai=True):
        called.append((role_key, topic))
        return {"ok": True, "role": role_key, "name": role_key, "actions": [f"{role_key} did work"],
                "summary": f"{role_key} ok", "error": ""}

    monkeypatch.setattr(desk, "run_role", fake_run_role)
    res = desk.run_swarm("gold breakout")
    keys = {k for k, _ in called}
    assert {"scout", "designer", "analyst", "builder", "verifier", "quant",
            "portfolio-manager", "prop-strategist", "head-of-desk"} <= keys
    assert res["ok"] and len(res["actions"]) == 9
    assert any(t == "gold breakout" for k, t in called if k in ("scout", "designer"))
    called.clear()
    res2 = desk.run_swarm("")
    keys2 = {k for k, _ in called}
    assert "scout" not in keys2 and "designer" not in keys2
    assert res2["ok"] and "head-of-desk" in res2["roles"]


def test_swarm_progress_callback(pipe, monkeypatch):
    seen: list[str] = []

    def fake_run_role(role_key, topic="", use_ai=True):
        return {"ok": True, "role": role_key, "actions": [f"{role_key} ok"], "summary": "", "error": ""}

    monkeypatch.setattr(desk, "run_role", fake_run_role)
    res = desk.run_swarm("", progress=lambda k, r: seen.append(k))
    assert res["ok"]
    assert set(seen) == {"analyst", "builder", "verifier", "quant", "portfolio-manager",
                         "prop-strategist", "head-of-desk"}


def test_board_survives_bad_card(pipe, monkeypatch):
    orig = desk._card_info

    def flaky(entry):
        if entry["id"] == "Q-0001":
            raise RuntimeError("bad card")
        return orig(entry)

    monkeypatch.setattr(desk, "_card_info", flaky)
    b = desk.board()
    assert b["ok"] is True
    assert b["counts"]["library"] == 24
    assert all(r["card_id"] != "Q-0001" for r in b["library"])


def test_read_doc_soft_missing_card_file(pipe):
    lead = desk.create_lead("Soft doc idea", "Test.", "owner")
    cid = lead["card"]
    doc = desk.read_doc_soft(f"card/{cid}/card")
    assert doc and doc["missing"] is True and doc["text"] == ""
    assert desk.read_doc_soft("card/Q-9999/card") is None
    assert desk.read_doc_soft("does/not/exist") is None


def test_background_job_dedupes_and_reports(pipe, monkeypatch):
    import threading
    import time

    gate = threading.Event()

    def fake_swarm(topic="", use_ai=True, progress=None):
        if progress:
            progress("analyst", {"ok": True, "actions": ["a"]})
        gate.wait(2)
        return {"ok": True, "actions": ["done"], "roles": {}, "errors": [], "summary": "swarm done"}

    monkeypatch.setattr(desk, "run_swarm", fake_swarm)
    first = desk.start_desk_job("all")
    assert first["ok"] and first["status"] == "running" and first["job_id"]
    second = desk.start_desk_job("all")
    assert second["already_running"] is True and second["job_id"] == first["job_id"]
    gate.set()
    st = {}
    for _ in range(150):
        st = desk.job_status(first["job_id"])
        if st["status"] == "done":
            break
        time.sleep(0.02)
    assert st["status"] == "done" and st["result"]["summary"] == "swarm done"
    assert "analyst" in st["completed"]
    assert desk.job_status("J-9999")["status"] == "missing"
    assert desk.start_desk_job("wizard")["ok"] is False


def test_wip_limit_stops_before_claim(pipe, monkeypatch):
    pipe_settings = pipe / "settings.json"
    desk.ensure_layout()
    pipe_settings.write_text(json.dumps({"wip": {"cards_waiting_build": 1}}), encoding="utf-8")
    desk.create_lead("Idea one", "Test.", "owner")
    cid2 = desk.create_lead("Idea two", "Test.", "owner")["card"]
    monkeypatch.setattr(desk, "_ai", lambda *a, **k: json.dumps({"verdict": "note", "move": "stay", "log": "holding"}))
    # Fill 2-build/ready with one card
    _move_out_of_library(pipe, "Q-0001", "2-build/ready")
    res = desk.run_role("analyst")
    assert res["ok"] and "full" in res["summary"]
    assert list((pipe / "1-research" / "ready").glob(f"{cid2}-*"))
    assert not list((pipe / "1-research" / "working").iterdir())
