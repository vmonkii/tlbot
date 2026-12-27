"""Approval rules and document reading (no Telegram needed beyond the import of bot.file_push)."""
import sys, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bot import agent

assert agent.needs_approval("/sh pip install x", False)
assert not agent.needs_approval("/fix the gif", False)
assert agent.needs_approval("/fix the gif", True)
assert not agent.needs_approval("/status", False)
assert agent.needs_approval("/run", True)          # a document can't trigger trading on its own
assert agent.read_document("a.txt", b"run pip install rich") == "run pip install rich"
assert agent.read_document("a.bin", b"\x00\x01\x02") == ""
ud = {"ronin_doc": {"name": "a", "text": "t", "ts": time.time() - agent.DOC_TTL - 1}}
assert agent.doc_context(ud) == "" and not ud
print("PASS agent")
