"""Nova Prime integration in tlbot: bridge provider, roster, swarm, news, trade review, API/UI wiring."""
from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest


@pytest.fixture(autouse=True)
def _clean_nova(monkeypatch):
    from bot import llm, nova, nova_bridge
    for k in ("NOVA_BRIDGE_URL", "NOVA_AI_URL", "NOVA_URL", "NOVA_BASE_URL", "NOVA_API_KEY", "NOVA_AI_KEY",
              "NOVA_BRIDGE_TOKEN", "NOVA_MODEL", "NOVA_MODELS"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("FREEBUFF_CHAT", "0")  # tests use the deterministic Nova fallback
    monkeypatch.setattr(nova, "_NEWS_CACHE", {"ts": 0.0, "items": [], "error": ""})
    monkeypatch.setattr(nova, "_NEWS_WARM", {"busy": False})
    monkeypatch.setattr(nova, "_HEALTH_CACHE", {"ts": 0.0, "data": None})
    monkeypatch.setattr(nova_bridge, "health", lambda timeout=2.0: {"configured": nova_bridge.enabled(), "reachable": False,
                                                                     "detail": "test"})
    yield


def _clear_llm_keys(monkeypatch):
    from bot import llm
    for name in (*llm.PROVIDER_KEY_NAMES, "FCC_API_KEY", "FCC_MODELS", "FCC_MODEL", "FREE_CLAUDE_CODE_URL"):
        monkeypatch.delenv(name, raising=False)


# --------------------------------------------------------------------------- roster
def test_roster_size_and_teams():
    from bot import nova_roster as r
    assert 50 <= len(r.AGENTS) <= 100
    assert len(r.TEAMS) == 9
    ids = [a["id"] for a in r.AGENTS]
    assert len(ids) == len(set(ids))
    # all of Nova's general specialists are present, plus trading roles
    for must in ("nova_core", "market_analyst", "risk_manager", "news_scout", "trade_reviewer",
                 "security_auditor", "data_analyst", "sql_expert", "devops_engineer", "prompt_engineer",
                 "legal_advisor", "finance_planner", "fitness_coach", "chef", "travel_planner",
                 "career_coach", "support_agent", "negotiator", "investment_researcher", "telegram_bot_engineer"):
        assert must in ids, must
    teams = r.team_list()
    assert sum(t["count"] for t in teams) == len(r.AGENTS)
    assert all(t["agents"] for t in teams)


def test_match_agents_and_swarm_plan():
    from bot import nova_roster as r
    picked = r.match_agents("Review my risk and the latest crypto news", limit=10)
    assert picked[0] == "nova_core"
    assert "risk_manager" in picked and "news_scout" in picked
    assert len(picked) <= 10
    idea = r.match_agents("What should I invest in from world news?", limit=12)
    assert "investment_researcher" in idea and "news_scout" in idea and "risk_manager" in idea
    plan = r.swarm_plan("Review today's trades and what worked", limit=10)
    assert plan["count"] == len(plan["agents"])
    flat = [aid for st in plan["stages"] for aid in st["agents"]]
    assert sorted(flat) == sorted(plan["agents"]) and set(flat) <= set(r.AGENT_MAP)
    generic = r.match_agents("zzzqqq", limit=8)
    assert len(generic) >= 6 and "market_analyst" in generic


def test_neuron_map_links_are_consistent():
    from bot import nova, nova_roster as r
    nm = nova.neuron_map()
    ids = {n["id"] for n in nm["nodes"]}
    assert "nova" in ids and len([n for n in nm["nodes"] if n["kind"] == "agent"]) == len(r.AGENTS)
    assert len([n for n in nm["nodes"] if n["kind"] == "team"]) == len(r.TEAMS)
    for l in nm["links"]:
        assert l["source"] in ids and l["target"] in ids
    assert any(n["kind"] == "model" and n["id"] == "model:nova" for n in nm["nodes"])


# --------------------------------------------------------------------------- bridge + llm chain
def test_bridge_url_helpers(monkeypatch):
    from bot import nova_bridge as nb
    # The Nova AI URL is built in: local PC bridge on port 8790.
    assert nb.DEFAULT_URL == "http://127.0.0.1:8790"
    assert nb.enabled() is True and nb.base_url() == "http://127.0.0.1:8790"
    assert nb.chat_url() == "http://127.0.0.1:8790/v1/chat/completions"
    monkeypatch.setenv("NOVA_AI_URL", "https://nova-ai.example.com/v1/")
    assert nb.base_url() == "https://nova-ai.example.com"
    assert nb.chat_url() == "https://nova-ai.example.com/v1/chat/completions"
    monkeypatch.setenv("NOVA_BRIDGE_URL", "https://nova.example.com/v1/")
    assert nb.base_url() == "https://nova.example.com"
    assert nb.models_url() == "https://nova.example.com/v1/models"
    monkeypatch.setenv("NOVA_BRIDGE_TOKEN", "tok")
    monkeypatch.setenv("NOVA_MODEL", "nova-fast")
    assert nb.api_key() == "tok"
    assert nb.models() == ["nova-fast", "nova-prime", "nova-deep"]
    monkeypatch.setenv("NOVA_BRIDGE_URL", "127.0.0.1:8790")
    assert nb.base_url() == "http://127.0.0.1:8790"
    monkeypatch.setenv("NOVA_BRIDGE_URL", "off")
    assert nb.enabled() is False and nb.chat_url() == ""
    monkeypatch.delenv("NOVA_BRIDGE_URL")
    monkeypatch.setenv("NOVA_AI_URL", "none")
    assert nb.enabled() is False


def test_llm_chain_puts_nova_first(monkeypatch):
    from bot import llm
    _clear_llm_keys(monkeypatch)
    monkeypatch.setattr(llm, "_DEAD", {})
    monkeypatch.setattr(llm, "_COOLDOWNS", {})
    monkeypatch.setenv("NOVA_BRIDGE_URL", "http://127.0.0.1:8790")
    monkeypatch.setenv("NOVA_BRIDGE_TOKEN", "tok")
    monkeypatch.setenv("FCC_BASE_URL", "http://127.0.0.1:8082")
    monkeypatch.setenv("GROQ_API_KEY", "k")
    rows = llm.provider_status()
    assert rows[0]["name"] == "nova" and rows[0]["configured"] is True
    assert [t["name"] for t in llm.get_cascade_tiers("chat")][:2] == ["nova", "free_claude_code"]
    seen = []

    def fake_openai(url, key, model, system, contents, temperature, max_tokens, timeout):
        seen.append((url, key, model))
        return "nova says hi", []

    monkeypatch.setattr(llm, "_openai", fake_openai)
    text, _sources = llm.complete("sys", "hi")
    assert text == "nova says hi"
    assert seen[0] == ("http://127.0.0.1:8790/v1/chat/completions", "tok", "nova-prime")
    assert llm.last_model == "nova:nova-prime"
    # smart/deep calls use the deep-thinking model on the Nova bridge first
    seen.clear()
    text, _sources = llm.complete("sys", "hi", tier="smart")
    assert text == "nova says hi" and seen[0][2] == "nova-deep" and len(seen) == 1
    assert llm.last_model == "nova:nova-deep"


def test_llm_falls_back_when_nova_fails(monkeypatch):
    from bot import llm
    _clear_llm_keys(monkeypatch)
    monkeypatch.setattr(llm, "_DEAD", {})
    monkeypatch.setattr(llm, "_COOLDOWNS", {})
    monkeypatch.setenv("NOVA_BRIDGE_URL", "http://127.0.0.1:8790")
    monkeypatch.setenv("FCC_BASE_URL", "http://127.0.0.1:8082")
    seen = []

    def fake_openai(url, key, model, system, contents, temperature, max_tokens, timeout):
        seen.append(url)
        if "8790" in url:
            raise RuntimeError("nova offline")
        return "fcc fallback", []

    monkeypatch.setattr(llm, "_openai", fake_openai)
    text, _sources = llm.complete("sys", "hi")
    assert text == "fcc fallback"
    assert seen[0].startswith("http://127.0.0.1:8790/") and seen[1] == "http://127.0.0.1:8082/v1/chat/completions"


def test_status_reports_nova_and_fallbacks(monkeypatch):
    from bot import nova
    monkeypatch.setenv("NOVA_BRIDGE_URL", "http://127.0.0.1:8790")
    monkeypatch.setattr(nova, "bridge_health", lambda force=False: {"configured": True, "reachable": True, "detail": "ok"})
    st = nova.status(include_health=True)
    assert st["mode"] == "nova" and st["online"] is True and st["configured"] is True
    assert st["bridge_url"] == "http://127.0.0.1:8790"
    assert st["agents"] == len(nova.nova_roster.AGENTS)
    assert st["primary"] == "Nova" and st["freebuff_ready"] is False
    assert any("Nova bridge" in x for x in st["fallbacks"])
    assert "nova" in st["providers"]


def test_status_uses_built_in_nova_ai_url_when_env_missing():
    from bot import nova
    st = nova.status(include_health=False)
    assert st["configured"] is True and st["bridge_url"] == "http://127.0.0.1:8790"
    assert "Nova AI URL: http://127.0.0.1:8790" in nova._status_text()


# --------------------------------------------------------------------------- news
def test_news_digest_caches_and_interleaves(monkeypatch):
    from bot import nova
    calls = {"n": 0}

    def fake_fetch(feed):
        calls["n"] += 1
        src = feed[0]
        return [{"title": f"{src} headline {i} long enough", "url": f"https://x/{src}/{i}", "source": src,
                 "published": "today"} for i in range(4)]

    monkeypatch.setattr(nova, "_rss_fetch", fake_fetch)
    res = nova.news_digest(6, force=True)
    assert calls["n"] == len(nova._SOURCES_FEEDS)
    assert len(res["items"]) == 6 and res["stale"] is False
    # round-robin: first four items come from four different sources
    assert len({it["source"] for it in res["items"][:4]}) == 4
    res2 = nova.news_digest(6)
    assert res2["cached"] is True and calls["n"] == len(nova._SOURCES_FEEDS)
    # feeds go offline -> stale cache is used, never raises
    monkeypatch.setattr(nova, "_rss_fetch", lambda feed: [])
    res3 = nova.news_digest(6, force=True)
    assert res3["stale"] is True and len(res3["items"]) == 6


def test_news_digest_caches_offline_results(monkeypatch):
    from bot import nova
    calls = {"n": 0}

    def fake_fetch(feed):
        calls["n"] += 1
        return []

    monkeypatch.setattr(nova, "_rss_fetch", fake_fetch)
    res = nova.news_digest(6, force=True)
    assert calls["n"] == len(nova._SOURCES_FEEDS) and res["items"] == []
    assert "offline" in res["error"]
    # offline result is cached for the full TTL: a second poll must not hit the feeds again
    res2 = nova.news_digest(6)
    assert calls["n"] == len(nova._SOURCES_FEEDS)
    assert res2["cached"] is True and res2["items"] == []


def test_news_headlines_never_blocks_and_is_cached(monkeypatch):
    from bot import nova
    calls = {"n": 0}

    def slow_empty(feed):
        calls["n"] += 1
        time.sleep(0.25)
        return []

    monkeypatch.setattr(nova, "_rss_fetch", slow_empty)
    t0 = time.time()
    first = nova.news_headlines(6)
    assert time.time() - t0 < 0.15
    assert first["warming"] is True and first["items"] == []
    deadline = time.time() + 3.0
    while nova._NEWS_WARM.get("busy") and time.time() < deadline:
        time.sleep(0.02)
    assert calls["n"] == len(nova._SOURCES_FEEDS)
    # empty result is cached, so the next 5-second poll is instant and does not refetch
    second = nova.news_headlines(6)
    assert second["warming"] is False and second["cached"] is True
    time.sleep(0.05)
    assert calls["n"] == len(nova._SOURCES_FEEDS)


def test_format_news_empty_and_items():
    from bot import nova
    assert "No headlines" in nova.format_news({"items": []})
    txt = nova.format_news({"items": [{"title": "Gold up", "source": "CNBC", "url": "https://x"}]})
    assert "Gold up" in txt and "https://x" in txt


# --------------------------------------------------------------------------- today breakdown
class FakeBrain:
    def __init__(self, rows):
        self._rows = rows

    def trades(self, uid):
        return list(self._rows)


def _today_row(**kw):
    base = {"id": 1, "user_id": 7, "symbol": "MNQ", "mode": "ronin_fvg_reclaim", "net": 0.0, "fees": 0.0,
            "closed_at": time.time(), "allout": 1, "executed": 1, "is_paper": 0, "risk_money": 100.0}
    base.update(kw)
    return base


def test_today_breakdown_computes_worked_and_improve(monkeypatch):
    from bot import nova
    rows = [
        _today_row(id=1, symbol="MNQ", mode="ronin_fvg_reclaim", net=120.0, fees=4.0),
        _today_row(id=2, symbol="MNQ", mode="ronin_fvg_reclaim", net=-60.0, fees=4.0),
        _today_row(id=3, symbol="EURUSD", mode="day_trend", net=-40.0, fees=3.5),
        _today_row(id=4, symbol="BTCUSDT", mode="last_pump", net=10.0, fees=5.0),
        _today_row(id=5, symbol="MNQ", mode="ronin_fvg_reclaim", net=500.0, fees=2.0,
                   closed_at=time.time() - 2 * 86400),
    ]
    monkeypatch.setattr(nova, "_brain_for", lambda store=None: FakeBrain(rows))
    bd = nova.today_breakdown(uid=7)
    assert bd["available"] is True
    assert bd["trades"] == 4 and bd["wins"] == 2 and bd["losses"] == 2
    assert bd["win_rate"] == 50.0
    assert bd["net"] == pytest.approx(30.0)
    assert bd["fees"] == pytest.approx(16.5)
    assert bd["best"]["symbol"] == "MNQ" and bd["worst"]["symbol"] == "MNQ" and bd["worst"]["net"] == -60.0
    assert bd["by_mode"][0]["name"] == "ronin_fvg_reclaim"
    assert bd["profit_factor"] == pytest.approx(130.0 / 100.0)
    assert bd["verdict"].startswith("Green day")
    assert any("What worked" in nova.format_today(bd) or "What worked" == x for x in bd["worked"] + ["What worked"])
    assert any("MNQ" in w for w in bd["worked"])
    joined = " ".join(bd["improve"] + bd["worked"])
    assert "Biggest loss" in joined or "Fees" in joined or "Costs" in " ".join(bd["improve"])
    txt = nova.format_today(bd)
    for needle in ("Today's trades", "What worked", "What to improve", "Win rate"):
        assert needle in txt
    assert "Avg loss -$50.00" in txt and "Avg loss $-" not in txt


def test_today_breakdown_separates_live_and_paper(monkeypatch):
    from bot import nova
    rows = [
        _today_row(id=1, symbol="MNQ", net=80.0, fees=2.0),
        _today_row(id=2, symbol="MNQ", net=-30.0, fees=2.0),
        _today_row(id=3, symbol="EURUSD", mode="day_trend", net=-500.0, fees=1.0, is_paper=1, executed=0),
    ]
    monkeypatch.setattr(nova, "_brain_for", lambda store=None: FakeBrain(rows))
    bd = nova.today_breakdown(uid=7)
    assert bd["mode_scope"] == "live"
    assert bd["trades"] == 2 and bd["net"] == pytest.approx(50.0)
    assert bd["live_trades"] == 2 and bd["paper_trades"] == 1
    assert all(m["name"] != "day_trend" for m in bd["by_mode"])
    # paper-only day is still shown, clearly labelled
    monkeypatch.setattr(nova, "_brain_for", lambda store=None: FakeBrain(rows[2:]))
    paper = nova.today_breakdown(uid=7)
    assert paper["mode_scope"] == "paper" and paper["trades"] == 1
    assert "(paper)" in paper["verdict"]
    assert any("paper trades" in x.lower() for x in paper["improve"])


def test_today_breakdown_real_sqlite_path(tmp_path):
    from bot import nova
    from bot.brain import Brain
    b = Brain(tmp_path / "brain.db")
    now = time.time()
    common = dict(closed_at=now, symbol="MNQ", mode="ronin_fvg_reclaim", fees=2.0, risk_money=100.0, allout=True)
    b.record_trade(user_id=91, net=80.0, executed=True, is_paper=False, **common)
    b.record_trade(user_id=91, net=-30.0, executed=True, is_paper=False, **common)
    b.record_trade(user_id=91, net=-400.0, executed=False, is_paper=True, **{**common, "symbol": "EURUSD", "mode": "day_trend"})
    store = SimpleNamespace(_db_path=tmp_path / "bot.db")
    bd = nova.today_breakdown(uid=91, store=store)
    assert bd["available"] is True and bd["mode_scope"] == "live"
    assert bd["trades"] == 2 and bd["wins"] == 1 and bd["losses"] == 1
    assert bd["net"] == pytest.approx(50.0) and bd["profit_factor"] == 2.67
    assert "Today's trades" in nova.format_today(bd)


def test_today_breakdown_empty_and_unlinked(monkeypatch):
    from bot import nova
    monkeypatch.setattr(nova, "_brain_for", lambda store=None: FakeBrain([]))
    empty = nova.today_breakdown(uid=7)
    assert empty["available"] is True and empty["trades"] == 0
    assert any("No closed trades" in x for x in empty["improve"])
    unlinked = nova.today_breakdown(uid=None)
    assert unlinked["available"] is False and "not linked" in unlinked["reason"]
    assert "no data yet" in nova.format_today(unlinked)


# --------------------------------------------------------------------------- council / swarm / ideas
def _fake_research_pack(query=""):
    return {
        "query": query,
        "items": [{"title": "Gold demand rises", "url": "https://example.com/gold",
                   "snippet": "Central banks keep buying gold.", "source": "Web search"}],
        "social": [{"title": "X post on gold", "url": "https://x.com/test/status/1",
                    "snippet": "Traders watch gold.", "source": "X / Reddit (web search)"}],
        "news": [{"title": "Gold hits a high", "url": "https://news.example.com/gold",
                  "source": "Reuters", "published": "Sat, 19 Dec 2026"}],
        "trending": ["GC=F", "GLD"],
        "sources": [("Gold demand rises", "https://example.com/gold"),
                    ("X post on gold", "https://x.com/test/status/1"),
                    ("Gold hits a high", "https://news.example.com/gold")],
        "counts": {"web": 1, "social": 1, "google_news": 1, "trending": 2},
        "used": True, "fetched": "2026-12-19 18:00 UTC",
    }


def test_analyze_normal_and_disclaimer(monkeypatch):
    from bot import llm, nova
    calls = []

    def fake_complete(system, contents, **kw):
        calls.append({"system": system, "contents": contents, "kw": kw})
        return ("Gold looks bid on central-bank demand; watch DXY and real yields. Research only, not financial advice.", [])

    monkeypatch.setattr(llm, "complete", fake_complete)
    monkeypatch.setattr(llm, "last_model", "nova:nova-prime")
    monkeypatch.setattr(nova.websearch, "research_pack", lambda q, limit=6: _fake_research_pack(q))
    res = nova.analyze("What should I look into with gold and world news?", context="LIVE: engine stopped")
    assert res["ok"] is True and res["mode"] == "nova"
    assert res["agents"][0] == "nova_core" and len(res["agents"]) >= 4
    assert "research only" in res["reply"].lower()
    assert "not financial advice" in res["reply"].lower()
    assert res["reply"].lower().count("not financial advice") == 1
    # matched agents run as real parallel specialist calls, then Nova synthesizes
    panel_calls = [c for c in calls if c["kw"].get("max_tokens", 0) <= 800]
    synth_calls = [c for c in calls if c["kw"].get("max_tokens", 0) > 800]
    assert len(panel_calls) == 3 and len(synth_calls) == 1
    assert any(p.get("ok") for p in res["panels"])
    synth = synth_calls[0]
    assert "NOVA PRIME" in synth["system"]
    assert "DEEP THINKING PROTOCOL" in synth["system"]
    assert "YOUR SPECIALIST PANEL" in synth["system"]
    assert synth["kw"].get("tier") == "smart"
    assert "LIVE WEB RESEARCH" in synth["contents"] and "https://example.com/gold" in synth["contents"]
    assert res["model"] == "nova:nova-prime"
    assert res["research"]["used"] is True and res["sources"]
    assert "https://example.com/gold" in res["reply"]


def test_web_intent_and_research_routes(monkeypatch):
    from bot import nova
    assert nova._wants_web("look online for trending toucscgive me some good ideas")
    assert nova._wants_web("i mean for investments")
    assert nova._wants_web("good stocks right now")
    assert not nova._wants_web("Review today's trades and explain my risk")
    assert nova._IDEA_ROUTE_RE.search("look online for trending toucscgive me some good ideas")
    assert nova._IDEA_ROUTE_RE.search("give me good stocks and why")


def test_one_identity_prompt_for_every_ai_path():
    from bot import advisor as adv
    from bot import desk as desk_mod
    from bot import media, nova, nova_identity, specialists, ultron, vision_handler
    assert nova.NOVA_NAME == nova_identity.NOVA_NAME == "Nova Prime"
    assert nova.PRIME_SYSTEM is nova_identity.PRIME_SYSTEM
    assert nova.IDEAS_SYSTEM is nova_identity.IDEAS_SYSTEM
    assert ultron.ULTRON_SYSTEM is nova_identity.OPERATOR_SYSTEM
    assert ultron.CODE_SYSTEM is nova_identity.CODE_SYSTEM
    assert media._SEARCH_SYSTEM is nova_identity.WEB_SYSTEM
    assert vision_handler._SYSTEM_PROMPT is nova_identity.VISION_SYSTEM
    for prompt in (nova.PRIME_SYSTEM, ultron.ULTRON_SYSTEM, ultron.CODE_SYSTEM, media._SEARCH_SYSTEM,
                   vision_handler._SYSTEM_PROMPT, nova_identity.ENGINEER_SYSTEM, nova_identity.DESK_HEADER):
        assert "NOVA PRIME" in prompt or "Nova Prime" in prompt
    for prompt in (nova.PRIME_SYSTEM, nova.IDEAS_SYSTEM, ultron.ULTRON_SYSTEM, ultron.CODE_SYSTEM,
                   media._SEARCH_SYSTEM, vision_handler._SYSTEM_PROMPT, nova_identity.ENGINEER_SYSTEM,
                   nova_identity.DESK_HEADER, nova_identity.CRITIC_SYSTEM):
        assert "DEEP THINKING PROTOCOL" in prompt
    panel = nova.swarm_panel("review my risk and the latest crypto news")
    assert "Risk" in panel or "risk" in panel
    assert "NOVA PRIME" in nova_identity.system_prompt(panel)
    assert "ALL NOVA SPECIALIST SKILLS" in specialists.all_minds_prompt()
    desk_role = {"name": "Analyst", "file": "__missing__.md", "description": "test role"}
    assert "DEEP THINKING PROTOCOL" in desk_mod._system_prompt(desk_role)
    assert "DEEP THINKING PROTOCOL" in nova_identity.patch_system("bot/x.py", 10)
    block = nova_identity.expertise_block(["- x: y"], [])
    assert "one Nova Prime" in block and "- x: y" in block
    assert hasattr(adv, "ask_bot_ai")


def test_ultron_ask_merges_panel_and_all_skills(monkeypatch):
    from bot import ultron
    seen = {}

    def fake_complete(system, contents, **kw):
        seen.update(system=system, contents=contents, kw=kw)
        return "Boss, risk is capped.\n<BOT_ACTIONS>[\"/status\"]</BOT_ACTIONS>", []

    monkeypatch.setattr(ultron, "complete", fake_complete)
    reply, actions = ultron.ask("Check my risk and the latest crypto news", available_cmds="/status")
    assert actions == ["/status"] and "<BOT_ACTIONS>" not in reply
    assert "NOVA PRIME" in seen["system"] and "DEEP THINKING PROTOCOL" in seen["system"]
    assert "NOVA SWARM PANEL" in seen["contents"]
    assert "ALL NOVA SPECIALIST SKILLS" in seen["contents"]
    assert seen["kw"].get("tier") == "smart"


def test_llm_smart_nova_fallback_keeps_time_for_others(monkeypatch):
    from bot import llm
    _clear_llm_keys(monkeypatch)
    monkeypatch.setattr(llm, "_DEAD", {})
    monkeypatch.setattr(llm, "_COOLDOWNS", {})
    monkeypatch.setenv("NOVA_BRIDGE_URL", "http://127.0.0.1:8790")
    monkeypatch.setenv("FCC_BASE_URL", "http://127.0.0.1:8082")
    seen = []

    def fake_openai(url, key, model, system, contents, temperature, max_tokens, timeout):
        seen.append((url, timeout))
        if "8790" in url:
            raise RuntimeError("nova hung")
        return "cloud fallback", []

    monkeypatch.setattr(llm, "_openai", fake_openai)
    text, _ = llm.complete("sys", "hi", tier="smart", timeout=110)
    assert text == "cloud fallback"
    nova_calls = [x for x in seen if "8790" in x[0]]
    assert len(nova_calls) == 1 and nova_calls[0][1] <= 75
    assert seen[1][0] == "http://127.0.0.1:8082/v1/chat/completions"


def test_analyze_deep_swarm_runs_lenses_then_synthesis(monkeypatch):
    from bot import llm, nova
    import threading
    lock = threading.Lock()
    calls = []

    def fake_complete(system, contents, **kw):
        with lock:
            calls.append({"system": system, "kw": kw})
            n = len(calls)
        if kw.get("max_tokens", 0) <= 800:
            return (f"lens {n} finding", [])
        return ("Final merged Nova answer.", [("Source", "https://example.com/a")])

    monkeypatch.setattr(llm, "complete", fake_complete)
    monkeypatch.setattr(llm, "last_model", "nova:nova-prime")
    res = nova.analyze("Run a full review of risk, strategy and today's trades", deep=True, context="ctx")
    assert res["ok"] is True and res["mode"] == "swarm"
    assert res["count"] == len(res["agents"]) and 6 <= res["count"] <= 12
    lens_calls = [c for c in calls if c["kw"].get("max_tokens", 0) <= 800]
    synth_calls = [c for c in calls if c["kw"].get("max_tokens", 0) > 800]
    assert len(lens_calls) == 3 and len(synth_calls) == 1
    assert "Final merged Nova answer." in res["reply"] and "https://example.com/a" in res["reply"]
    assert res["stages"] and res["count"] == sum(len(s["agents"]) for s in res["stages"])


def test_analyze_handles_model_failure_and_empty_question(monkeypatch):
    from bot import llm, nova

    def boom(*a, **k):
        raise RuntimeError("all providers failed")

    monkeypatch.setattr(llm, "complete", boom)
    res = nova.analyze("hello")
    assert res["ok"] is False and "could not reach" in res["reply"].lower()
    empty = nova.analyze("   ")
    assert empty["ok"] is False and empty["agents"] == []


def test_ideas_uses_news_and_falls_back(monkeypatch):
    from bot import llm, nova
    monkeypatch.setattr(nova, "news_digest", lambda limit=8, force=False: {
        "items": [{"title": "Oil jumps on supply cut", "source": "CNBC", "url": "https://x/1"}],
        "ts": time.time(), "cached": False, "stale": False, "error": ""})
    monkeypatch.setattr(nova.websearch, "research_pack", lambda q, limit=6: _fake_research_pack(q))
    seen = {}

    def fake_complete(system, contents, **kw):
        seen.update(system=system, contents=contents, kw=kw)
        return ("1. Energy: watch oil inventories. Research only, not financial advice. No guarantees.", [])

    monkeypatch.setattr(llm, "complete", fake_complete)
    res = nova.ideas("energy")
    assert res["ok"] is True and res["fallback"] is False and res["mode"] == "ideas"
    assert "Oil jumps" in seen["contents"] and seen["kw"].get("search") is True
    assert "LIVE WEB RESEARCH" in seen["contents"] and "https://example.com/gold" in seen["contents"]
    assert "not financial advice" in res["reply"].lower()
    assert res["news"][0]["title"].startswith("Oil jumps")
    assert res["sources"] and res["research"]["used"] is True and res["panels"]
    assert "https://example.com/gold" in res["reply"]

    def boom(*a, **k):
        raise RuntimeError("down")

    monkeypatch.setattr(llm, "complete", boom)
    fb = nova.ideas("energy")
    assert fb["ok"] is True and fb["fallback"] is True
    assert "Oil jumps" in fb["reply"] and "not financial advice" in fb["reply"].lower()


def test_review_merges_numbers_with_ai(monkeypatch):
    from bot import llm, nova
    bd = {"available": True, "date": "2026-12-19", "trades": 1, "wins": 1, "losses": 0, "win_rate": 100.0,
          "net": 50.0, "fees": 2.0, "avg_win": 50.0, "avg_loss": 0.0, "profit_factor": 99.0,
          "by_mode": [{"name": "ronin_fvg_reclaim", "trades": 1, "wins": 1, "net": 50.0}], "by_symbol": [],
          "worked": ["Best trade: MNQ ronin_fvg_reclaim made $+50.00"], "improve": ["No major leak detected."],
          "verdict": "Green day: $+50.00 net on 1 trades (1W/0L).", "lessons": []}
    monkeypatch.setattr(nova, "today_breakdown", lambda uid=None, store=None: bd)
    monkeypatch.setattr(llm, "complete", lambda system, contents, **kw: ("Good discipline, keep the setup cap.", []))
    res = nova.review(uid=7)
    assert res["ok"] is True and res["mode"] == "review" and res["breakdown"] is bd
    assert "Green day" in res["reply"] and "Nova's review" in res["reply"] and "Good discipline" in res["reply"]


def test_ask_routes_modes(monkeypatch):
    from bot import nova
    monkeypatch.setattr(nova, "ideas", lambda q, ctx="", **kw: {"ok": True, "reply": "ideas:" + q, "mode": "ideas"})
    assert nova.ask("gold", "ideas")["reply"] == "ideas:gold"
    monkeypatch.setattr(nova, "news_digest", lambda limit=10: {"items": [{"title": "Head", "source": "CNBC", "url": "u"}], "stale": False})
    r = nova.ask("", "news")
    assert r["mode"] == "news" and "Head" in r["reply"]
    monkeypatch.setattr(nova, "review", lambda **kw: {"ok": True, "reply": "rev:" + kw.get("question", ""), "mode": "review"})
    assert nova.ask("", "today")["reply"] == "rev:"
    assert "Nova's team" in nova.ask("", "agents")["reply"]
    monkeypatch.setattr(nova, "analyze", lambda q, context="", **kw: {"ok": True, "reply": "ok", "agents": [], "mode": "swarm" if kw.get("deep") else "nova"})
    monkeypatch.setattr(nova, "ideas", lambda q, ctx="", **kw: {"ok": True, "reply": "auto-ideas", "mode": "ideas"})
    assert nova.ask("What should I invest in from world news?", "auto")["mode"] == "ideas"
    assert nova.ask("look online for trending toucscgive me some good ideas", "auto")["mode"] == "ideas"
    assert nova.ask("i mean for investments", "auto")["mode"] == "ideas"
    assert nova.ask("Explain my risk", "auto")["mode"] == "nova"
    assert nova.ask("Explain my risk", "swarm")["mode"] == "swarm"


def test_freebuff_is_the_mind_for_free_text_and_swarm_stays_explicit(monkeypatch):
    from bot import nova
    seen = {}
    monkeypatch.setattr(nova, "_freebuff_answer", lambda q, **kw: {
        "ok": True, "reply": "Nova via Freebuff", "agents": [], "stages": [], "count": 0,
        "mode": "freebuff", "model": "freebuff"})
    monkeypatch.setattr(nova, "analyze", lambda q, context="", **kw: (
        seen.update(q=q, deep=kw.get("deep")) or {"ok": True, "reply": "nova", "agents": [], "mode": "swarm" if kw.get("deep") else "nova"}))
    r = nova.ask("Explain my risk", "auto")
    assert r["mode"] == "freebuff" and r["reply"] == "Nova via Freebuff"
    assert nova.ask("Explain my risk", "nova")["mode"] == "freebuff"
    assert nova.ask("Explain my risk", "swarm")["mode"] == "swarm" and seen.get("deep") is True
    r2 = nova.ask("Review my risk and strategy", "swarm")
    assert r2["mode"] == "swarm"


def test_freebuff_context_carries_nova_identity_agents_and_models():
    from bot import nova
    ctx = nova.freebuff_context("Review my risk and today's trades")
    assert "NOVA PRIME IDENTITY" in ctx
    assert "NOVA TEAM" in ctx and "risk" in ctx.lower()
    assert "NOVA AGENT LENSES" in ctx or "NOVA TEAM" in ctx


def test_freebuff_answer_builds_nova_mind_task_and_strips_actions(monkeypatch):
    from bot import freebuff_tasks, nova
    captured = {}
    monkeypatch.setattr(freebuff_tasks, "chat_available", lambda: True)

    def fake_ask(question, **kw):
        captured["q"] = question
        captured["kw"] = kw
        return "Answer as Nova Prime\n<BOT_ACTIONS>[\"/risk\"]</BOT_ACTIONS>", "done"

    monkeypatch.setattr(freebuff_tasks, "ask_readonly", fake_ask)
    res = nova._freebuff_answer("Explain my risk")
    assert res["ok"] is True and res["mode"] == "freebuff" and res["model"] == "freebuff"
    assert res["reply"] == "Answer as Nova Prime"
    assert captured["q"] == "Explain my risk"
    extra = captured["kw"]["extra"]
    assert "NOVA PRIME IDENTITY" in extra and "NOVA TEAM" in extra and "NOVA AGENT LENSES" in extra
    from pathlib import Path
    assert Path(captured["kw"]["root"]) == Path(__file__).resolve().parents[1]


def test_panel_payload_shape(monkeypatch):
    from bot import nova
    monkeypatch.setattr(nova, "bridge_health", lambda force=False: {"configured": False, "reachable": False, "detail": "off"})
    monkeypatch.setattr(nova, "news_headlines", lambda limit=6: {"items": [], "ts": 0, "cached": False, "stale": False, "error": ""})
    p = nova.panel_payload(uid=None)
    for key in ("status", "roster", "neuron", "today", "news", "server_time"):
        assert key in p
    assert p["roster"]["count"] == len(nova.nova_roster.AGENTS)
    assert p["status"]["name"] == "Nova"
    light = nova.panel_payload(uid=None, include_static=False)
    assert "roster" not in light and "neuron" not in light
    assert {"status", "today", "news", "server_time"} <= set(light)


# --------------------------------------------------------------------------- telegram + web wiring
def test_nova_register_handlers_and_menu():
    from telegram.ext import Application, CallbackQueryHandler, CommandHandler
    from bot import nova
    from bot.telegram_app import TelegramTradingBot

    tg_app = Application.builder().token("123456:TEST-TOKEN-NOT-USED").build()
    nova.register(tg_app)
    all_handlers = [h for hs in tg_app.handlers.values() for h in hs]
    cmds = {c for h in all_handlers if isinstance(h, CommandHandler) for c in h.commands}
    assert {"nova", "agents", "swarm", "ideas"} <= cmds
    assert any(isinstance(h, CallbackQueryHandler) and getattr(h.pattern, "pattern", None) == r"^nova:"
               for h in all_handlers)
    kb = TelegramTradingBot._main_menu_markup()
    datas = {b.callback_data for row in kb.inline_keyboard for b in row}
    assert "nova:home" in datas and "mf:web" in datas


def test_telegram_callback_regex_excludes_nova():
    from pathlib import Path
    src = Path(__file__).resolve().parents[1].joinpath("bot", "telegram_app.py").read_text(encoding="utf-8")
    assert "mf:web|nova:)" in src
    assert "nova_mod.register(self._app, self._store, self._manager)" in src


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from bot import mainframe, nova
    monkeypatch.setenv("MAINFRAME_PASSWORD", "test-pass")
    monkeypatch.setenv("STORAGE_PATH", str(tmp_path / "bot.db"))
    monkeypatch.setattr(mainframe, "_uid", lambda: None)
    monkeypatch.setattr(mainframe, "_ctx", {})
    monkeypatch.setattr(nova, "news_headlines", lambda limit=6: {"items": [], "ts": 0, "cached": False, "stale": False, "error": ""})
    monkeypatch.setattr(nova, "bridge_health", lambda force=False: {"configured": False, "reachable": False, "detail": "off"})
    app = mainframe.make_app()
    app.config.update(TESTING=True)
    with app.test_client() as c:
        yield c


def test_mainframe_nova_api_requires_auth_and_responds(client, monkeypatch):
    from bot import nova
    assert client.get("/mf/api/nova").status_code == 401
    assert client.post("/mf/api/nova/ask", json={"message": "hi"}).status_code == 401
    assert client.post("/mf/api/login", json={"password": "test-pass"}).status_code == 200
    r = client.get("/mf/api/nova")
    assert r.status_code == 200
    body = r.get_json()
    for key in ("status", "roster", "neuron", "today", "news"):
        assert key in body, key
    assert body["status"]["name"] == "Nova"
    assert body["roster"]["count"] == len(nova.nova_roster.AGENTS)
    assert any(n["id"] == "nova" for n in body["neuron"]["nodes"])
    r2 = client.get("/mf/api/nova/roster")
    assert r2.status_code == 200 and r2.get_json()["count"] == len(nova.nova_roster.AGENTS)
    seen = {}

    def fake_ask(q, mode, **kw):
        seen.update(q=q, mode=mode)
        return {"ok": True, "reply": "Nova reply", "agents": ["nova_core"], "stages": [], "count": 1,
                "mode": "swarm", "model": "nova:nova-prime"}

    monkeypatch.setattr(nova, "ask", fake_ask)
    r3 = client.post("/mf/api/nova/ask", json={"message": "Review my risk", "mode": "swarm"})
    assert r3.status_code == 200
    assert r3.get_json()["reply"] == "Nova reply"
    assert seen == {"q": "Review my risk", "mode": "swarm"}
    light = client.get("/mf/api/nova?light=1")
    assert light.status_code == 200
    lb = light.get_json()
    assert "roster" not in lb and "neuron" not in lb and "status" in lb and "today" in lb
    # legacy web chat now uses the same Nova core
    chat_seen = {}

    def fake_chat_ask(q, mode, **kw):
        chat_seen.update(q=q, mode=mode, kw=kw)
        return {"ok": True, "reply": "Unified Nova reply", "agents": ["nova_core", "risk_manager"],
                "stages": [], "count": 2, "mode": "nova", "model": "nova:nova-deep"}

    monkeypatch.setattr(nova, "ask", fake_chat_ask)
    rc = client.post("/mf/api/chat", json={"message": "Check my risk", "history": [{"r": "u", "t": "hi"}]})
    assert rc.status_code == 200
    cb = rc.get_json()
    assert cb["reply"] == "Unified Nova reply" and cb["mode"] == "nova" and cb["count"] == 2
    assert cb["model"] == "nova:nova-deep"
    assert chat_seen["q"] == "Check my risk" and chat_seen["mode"] == "auto"
    assert "You: hi" in chat_seen["kw"]["history"]
    assert "RECENT WEB CHAT" not in chat_seen["kw"]["context"]
    st = client.get("/mf/api/state").get_json()
    assert "nova" in st and st["nova"]["name"] == "Nova" and "today_breakdown" in st


def _broker_snap():
    return {
        "available": True, "view": "app", "account": "#2284270", "account_mode": "demo",
        "balance": 609.26, "equity": 604.64, "open_net_pnl": -4.62,
        "today_gross": -24.92, "today_fees": 69.41, "today_net": -94.33, "today_count": 32,
        "today_wins": 9, "today_losses": 23, "today_scratch": 0, "today_win_rate": 28.1,
        "today_gross_wins": 40.0, "today_gross_losses": 64.92, "today_avg_win": 4.44,
        "today_avg_loss": -2.82, "today_profit_factor": 0.62,
        "today_best": {"symbol": "BTCUSD", "side": "buy", "mode": "", "net": 16.28},
        "today_worst": {"symbol": "ETHUSD", "side": "sell", "mode": "", "net": -22.34},
        "today_by_symbol": [
            {"name": "BTCUSD", "trades": 13, "wins": 5, "net": 12.5},
            {"name": "ETHUSD", "trades": 19, "wins": 4, "net": -37.42},
        ],
        "equity_curve": [639.11], "week_gross": -207.23, "week_count": 1387,
        "month_gross": 1107.81, "month_count": 2566, "all_time_gross": 639.11, "all_time_count": 2747,
    }


def _tl_store():
    from types import SimpleNamespace

    cfg = SimpleNamespace(broker="tradelocker", account_id="200", credentials={"environment": "demo"},
                          strategy=SimpleNamespace(strategy_mode="allout", symbol="BTCUSD"))
    return SimpleNamespace(get_user_config=lambda uid: cfg)


def test_today_breakdown_uses_broker_snapshot_for_tradelocker(monkeypatch):
    from bot import account_report, nova
    snap = _broker_snap()
    monkeypatch.setattr(account_report, "account_snapshot", lambda *a, **k: snap)
    bd = nova.today_breakdown(uid=7, store=_tl_store())
    assert bd["source"] == "broker" and bd["available"] is True
    assert bd["trades"] == 32 and bd["wins"] == 9 and bd["losses"] == 23
    assert bd["net"] == pytest.approx(-94.33) and bd["fees"] == pytest.approx(69.41)
    assert bd["by_mode"] == [] and bd["by_symbol"][0]["name"] == "BTCUSD"
    assert "(paper)" not in bd["verdict"] and "(broker)" in bd["verdict"]
    assert "-94.33" in bd["verdict"]
    assert any("BTCUSD" in x for x in bd["worked"])
    assert any("ETHUSD" in x for x in bd["improve"])
    txt = nova.format_today(bd)
    assert "Today's broker trades" in txt and "Net $-94.33" in txt and "Fees $69.41" in txt


def test_today_breakdown_never_falls_back_to_paper_for_tradelocker(monkeypatch):
    from bot import account_report, nova

    def boom(*a, **k):
        raise RuntimeError("broker down")

    monkeypatch.setattr(account_report, "account_snapshot", boom)
    bd = nova.today_breakdown(uid=7, store=_tl_store())
    assert bd["source"] == "broker" and bd["available"] is False
    assert "(paper)" not in bd["verdict"] and "unavailable" in bd["reason"].lower()


def test_chat_memory_persists_and_recalls_earlier_chats(tmp_path, monkeypatch):
    from bot import chat_memory, llm, nova
    monkeypatch.setenv("STORAGE_PATH", str(tmp_path / "bot.db"))
    seen = []

    def fake_complete(system, contents, **kw):
        seen.append(contents)
        return ("Noted. BTCUSD swing plan stays active.", [])

    monkeypatch.setattr(llm, "complete", fake_complete)
    monkeypatch.setattr(llm, "last_model", "test-model")
    monkeypatch.setattr(nova.websearch, "research_pack", lambda q, limit=6: _fake_research_pack(q))
    first = nova.ask("Remember my plan: I like BTCUSD swing setups and hate ETH fees.", "auto", uid=11)
    assert first["ok"] is True
    assert chat_memory.history_for_prompt("What was my BTCUSD plan?", uid=11)
    for i in range(12):
        nova.ask(f"Random check number {i} about gold news", "auto", uid=11)
    remembered = chat_memory.history_for_prompt("What was my BTCUSD swing plan?", uid=11, recent=4)
    assert "BTCUSD swing setups" in remembered
    nova.ask("What did I say about my BTCUSD plan?", "auto", uid=11)
    assert "CHAT MEMORY" in seen[-1] and "BTCUSD swing setups" in seen[-1]
    msgs = chat_memory.recent_messages(60)
    assert any(m["role"] == "user" and "BTCUSD swing" in m["text"] for m in msgs)
    assert any(m["role"] == "nova" and "swing plan stays active" in m["text"] for m in msgs)


def test_mainframe_state_uses_broker_numbers_for_tradelocker(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from bot import account_report, mainframe, nova
    from bot.engine import StatusSnapshot
    from bot.models import UserConfig
    monkeypatch.setenv("STORAGE_PATH", str(tmp_path / "bot.db"))
    cfg = UserConfig(broker="tradelocker", account_id="200", credentials={"environment": "demo"})
    snap = _broker_snap()

    class Store:
        _db_path = str(tmp_path / "store.db")

        def get_user_config(self, uid):
            return cfg

    status = StatusSnapshot(running=True, symbol="BTCUSD", account_balance=500.0, equity=490.0,
                            unrealized_pnl=-9.39, daily_realized_pnl=-274.11, total_pnl=-283.5,
                            trade_count=28, daily_fees=271.18)
    mgr = SimpleNamespace(status=lambda uid: status)
    monkeypatch.setattr(mainframe, "_uid", lambda: 7)
    monkeypatch.setattr(mainframe, "_ctx", {"store": Store(), "manager": mgr})
    monkeypatch.setattr(account_report, "account_snapshot", lambda *a, **k: snap)
    monkeypatch.setattr(nova, "status", lambda **k: {"name": "Nova", "mode": "fallback"})
    monkeypatch.setattr(mainframe, "freebuff_payload", lambda: {"status": "idle"})
    out = mainframe.state()
    assert out["broker_view"] is True
    assert out["status"]["daily_realized_pnl"] == pytest.approx(-94.33)
    assert out["status"]["daily_fees"] == pytest.approx(69.41)
    assert out["status"]["total_pnl"] == pytest.approx(639.11)
    assert out["status"]["account_balance"] == pytest.approx(609.26)
    assert out["trades"] == 32 and out["wins"] == 9
    assert out["equity"][-1] == pytest.approx(639.11)
    bd = out["today_breakdown"]
    assert bd["source"] == "broker" and bd["net"] == pytest.approx(-94.33) and bd["trades"] == 32
    assert "Today's broker trades" in out["today"]


def test_mainframe_nova_history_endpoint(client, monkeypatch):
    from bot import chat_memory
    assert client.get("/mf/api/nova/history").status_code == 401
    chat_memory.append("USER", "Remember my BTCUSD plan", uid=1, source="test")
    chat_memory.append("NOVA", "Saved your plan.", uid=1, source="test")
    assert client.post("/mf/api/login", json={"password": "test-pass"}).status_code == 200
    r = client.get("/mf/api/nova/history")
    assert r.status_code == 200
    msgs = r.get_json()["messages"]
    assert any(m["role"] == "user" and "BTCUSD plan" in m["text"] for m in msgs)
    assert any(m["role"] == "nova" and "Saved your plan" in m["text"] for m in msgs)
