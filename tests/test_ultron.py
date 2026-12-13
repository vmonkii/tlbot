"""Ultron: LLM plumbing, recall, tag parsing, /code allow-list and edit/retry loop (LLM mocked)."""
import json, os, sys, tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
tmp = tempfile.mkdtemp()
os.environ["STORAGE_PATH"] = str(Path(tmp) / "bot.db")
from bot import ultron, advisor, agent

# persona
assert ultron.persona() == "ultron" and ultron.active()
ultron.set_persona("ronin"); assert ultron.active() and ultron.persona() == "ultron"  # merged: no switch
assert ultron.name() == "Ultron Ronin"

# model ladder
os.environ["GEMINI_MODEL"] = "gem-x"
assert ultron.models("fast")[0] == "gemini-3.8-flash" and "gem-x" in ultron.models("fast")
assert ultron.models("smart")[0] == "gemini-3.1-pro-preview" and len(set(ultron.models("smart"))) == len(ultron.models("smart"))
ultron._DEAD["gemini-3.8-flash"] = __import__("time").time() + 60
assert ultron.models("fast")[0] == "gemini-3.7-flash"  # dead models are skipped
ultron._DEAD.clear()

# recall
docs = ["User trades MNQ on the 1m chart", "User likes sushi", "Never trade during CPI release"]
assert ultron.recall("what about CPI release trades", docs)[0].startswith("Never trade")
assert ultron.recall("zzzz", docs) == []

# command allow-list
ws = Path(tmp) / "ws"; (ws / "bot").mkdir(parents=True); (ws / "tests").mkdir()
ok = ultron.test_cmd_ok
assert ok("python3 -m pytest -q tests/test_x.py", ws)
assert ok("pytest -q", ws)
assert ok("python3 -m py_compile bot/x.py", ws)
for bad in ["rm -rf /", "python3 -c 'print(1)'", "python3 -m pip install x", "python3 -m pytest; cat /etc/passwd",
            "python3 ../evil.py", "python3 -m pytest $(id)", "curl http://x", "python3 -m pytest ../../etc", "python3 -m http.server"]:
    assert ok(bad, ws) is None, bad

# secrets never reach test processes
os.environ["MY_SECRET_TOKEN"] = "abcdefghijkl"; os.environ["GEMINI_API_KEY"] = "k" * 20
env = ultron._safe_env()
assert "MY_SECRET_TOKEN" not in env and "GEMINI_API_KEY" not in env and "PATH" in env

# apply_changes: surgical edit, new file, bad matches, protected paths, syntax errors
(ws / "bot" / "a.py").write_text("def f():\n    return 1\n\ndef g():\n    return 1\n")
t, pr = ultron.apply_changes(ws, {"edits": [{"path": "bot/a.py", "old": "def f():\n    return 1", "new": "def f():\n    return 2"}]})
assert t == ["bot/a.py"] and not pr and "return 2" in (ws / "bot/a.py").read_text()
t, pr = ultron.apply_changes(ws, {"edits": [{"path": "bot/a.py", "old": "return 1", "new": "return 3"}]})  # ambiguous? only one left
assert not pr
t, pr = ultron.apply_changes(ws, {"edits": [{"path": "bot/a.py", "old": "nope", "new": "x"}]})
assert pr and "matched 0" in pr[0]
t, pr = ultron.apply_changes(ws, {"files": [{"path": "../evil.py", "content": "x"}, {"path": ".env", "content": "x"},
                                            {"path": ".git/config", "content": "x"}]})
assert not t and len(pr) == 3, pr
t, pr = ultron.apply_changes(ws, {"files": [{"path": "bot/b.py", "content": "def broken(:\n"}]})
assert pr and "SyntaxError" in pr[0]

# whole /code loop with a fake LLM: attempt 1 fails the test, attempt 2 fixes it
(ws / "tests" / "test_a.py").write_text("")
calls = []
def fake_complete(system, contents, **kw):
    calls.append(kw.get("tier"))
    if kw.get("json_mode") and "navigator" in system:
        return json.dumps({"read": ["bot/a.py"], "approach": "edit f"}), []
    n = sum(1 for c in calls if c == "smart")
    if n == 1:
        return json.dumps({"summary": "add h (buggy)", "edits": [],
                           "files": [{"path": "bot/h.py", "content": "def h():\n    return 41\n"},
                                     {"path": "tests/test_h.py", "content": "import sys; sys.path.insert(0,'.')\nfrom bot.h import h\ndef test_h():\n    assert h() == 42\n"}],
                           "test": "python3 -m pytest -q tests/test_h.py"}), []
    assert "TEST FAILED" in json.dumps(contents), "retry must carry the failure"
    return json.dumps({"summary": "add h", "edits": [{"path": "bot/h.py", "old": "return 41", "new": "return 42"}],
                       "files": [], "test": "python3 -m pytest -q tests/test_h.py"}), []
ultron.complete = fake_complete
msgs = []
res = ultron.code_job("add h returning 42", ws, "", msgs.append)
assert res["ok"], res
assert "bot/h.py" in res["touched"] and (ws / "bot/h.py").read_text().strip().endswith("return 42")
assert any("attempt 2" in m for m in msgs), msgs

# ask(): tag parsing, memory write, action extraction (LLM mocked)
def fake_ask(system, contents, **kw):
    return ("Boss, noted. Risk first.\n<MEMORY_LEARN imp=\"5\" core=\"true\">User never trades Fridays</MEMORY_LEARN>\n"
            "<BOT_ACTIONS>[\"/status\"]</BOT_ACTIONS>"), [("Src", "https://example.com/a")]
ultron.complete = fake_ask
reply, actions = ultron.ask("never trade fridays, show status", available_cmds="/status")
assert actions == ["/status"] and "<" not in reply.split("🔎")[0] and "example.com/a" in reply
assert any("Fridays" in str(c) for c in advisor.load_memory()["core_profile"])

# advisor.ask_bot_ai always delegates to the merged Ultron Ronin brain
r, a = advisor.ask_bot_ai("hi", available_cmds="/status")
assert a == ["/status"]
assert agent.needs_approval("/code add thing", False)

# LLMError path returns a friendly string, not an exception
def boom(*a, **k): raise ultron.LLMError("nope")
ultron.complete = boom
r, a = ultron.ask("hi")
assert "API wall" in r and a == []
print("PASS ultron")
