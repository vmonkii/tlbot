"""Intent router: plain English picks chat / deep / debate / think / code (no LLM call to decide)."""
import os, sys, tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["STORAGE_PATH"] = str(Path(tempfile.mkdtemp()) / "bot.db")
from bot import ultron

CASES = {
    "hey": "chat", "how's my day looking": "chat", "make a trade on mnq": "chat", "stop the bot": "chat",
    "fix my stop loss": "chat", "what does the strategy do": "chat", "how do I write a function in python": "chat",
    "write a script that exports my trades to csv": "code", "add a /pnl command to the bot": "code",
    "fix the bug in telegram_app.py": "code", "build me a pine script indicator for session highs": "code",
    "my webhook is not working": "code", "should i take this long on MNQ after the sweep": "debate",
    "why did my win rate drop this week": "deep", "analyze my mnq results and compare to es": "deep",
    "think hard about whether orb works in chop": "think",
}
for q, want in CASES.items():
    assert ultron.route(q) == want, (q, ultron.route(q), want)

# ask() uses the right tier per route (LLM mocked). Restore the module
# globals afterwards so this script-style test cannot leak into pytest.
seen = []
def fake(system, contents, **k):
    seen.append(k.get("tier")); return "ok", []
_orig = (ultron.complete, ultron.debate, ultron.think)
try:
    ultron.complete = fake
    ultron.debate = lambda idea, context="": "DEBATE"
    ultron.think = lambda q, context="": "THINK"
    assert ultron.ask("hey there")[0] == "ok" and seen[-1] == "smart"
    assert ultron.ask("why did my win rate drop this week")[0] == "ok" and seen[-1] == "smart"
    assert ultron.ask("write a function that computes atr")[0] == "ok" and seen[-1] == "smart"
    assert ultron.ask("should i take this long on MNQ after the sweep")[0] == "DEBATE"
    assert ultron.ask("think hard about whether orb works in chop")[0] == "THINK"
finally:
    ultron.complete, ultron.debate, ultron.think = _orig
print("PASS router")
