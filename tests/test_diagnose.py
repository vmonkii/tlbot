"""Diagnosis scenario: commit B removed helper used by engine.py → crash. Fake GitHub history + fake AI."""
import asyncio, base64, os, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["TELEGRAM_CHAT_ID"] = "111"
from bot import diagnose, file_push

V1 = {"bot/utils.py": b"def calc_size(x):\n    return x * 2\n", "bot/engine.py": b"from bot.utils import calc_size\n\ndef run():\n    return calc_size(3)\n",
      "requirements.txt": b"requests\n"}
V2 = dict(V1); V2["bot/utils.py"] = b"def calc_qty(x):\n    return x * 2\n"      # rename broke engine's import
V3 = dict(V2); V3["bot/other.py"] = b"import pypdf\nimport requests\ntry:\n    import fitz\nexcept ImportError:\n    fitz=None\n"
H = {"c1111111": V1, "c2222222": V2, "c3333333": V3}
PARENT = {"c2222222": "c1111111", "c3333333": "c2222222"}

class G:
    repo, branch = "o/r", "main"
    def tree(self): return {p: (file_push.git_blob_sha(d), "100644") for p, d in V3.items()}, False
    def blob(self, sha):
        for d in V3.values():
            if file_push.git_blob_sha(d) == sha: return d
    def req(self, path, *a, **k):
        if "/commits?" in path:
            return [{"sha": s + "0"*32, "commit": {"message": m, "author": {"date": "2026-12-12T10:00:00Z"}}}
                    for s, m in [("c3333333", "add pdf"), ("c2222222", "rename calc_size"), ("c1111111", "init")]]
        if "/commits/" in path:
            sha = path.split("/commits/")[1][:8]
            files = [{"filename": "bot/utils.py", "patch": "-def calc_size\n+def calc_qty"}] if sha == "c2222222" else []
            return {"files": files, "parents": [{"sha": PARENT.get(sha, "") + "x"}] if sha in PARENT else []}
        if "/contents/" in path:
            p, ref = path.split("/contents/")[1].split("?ref=")
            return {"content": base64.b64encode(H[ref[:8]][p]).decode()}
        raise KeyError(path)

# static checks alone
f = diagnose.static_checks(V3, V3["requirements.txt"].decode())
kinds = {(x["file"], x["kind"]) for x in f}
assert ("bot/engine.py", "import") in kinds, f
assert ("bot/other.py", "dep") in kinds and not any("fitz" in x["msg"] for x in f), f
print("PASS static: finds broken import + missing dep, ignores try/except ImportError")

tb = 'Traceback (most recent call last):\n  File "/app/bot/engine.py", line 1, in <module>\n    from bot.utils import calc_size\nImportError: cannot import name \'calc_size\''
diagnose._ai_json = lambda s, u: (print("PASS AI prompt includes diff + traceback:", "calc_qty" in u and "ImportError" in u) or
    {"root_cause": "calc_size renamed to calc_qty", "culprit_commit": "c222222", "what_went_wrong": "rename broke import",
     "action": "revert", "revert_files": ["bot/utils.py"], "patch": None})
st = file_push._stage({})
import time
rep = diagnose.diagnose(G(), st, "bot crashes on start", tb)
assert rep["frames"][-1][0] == "bot/engine.py"
assert ("c2222222"[:7], "bot/utils.py") in rep["culprit_hits"], rep["culprit_hits"]
assert st["files"]["bot/utils.py"] == V1["bot/utils.py"], "revert should restore calc_size version"
print("PASS revert staged to pre-culprit version")
txt = diagnose.format_report(rep)
assert "Root cause" in txt and "Culprit" in txt and "bot/engine.py:1" in txt
print("PASS report renders\n" + txt[:600])

# patch action
st2 = file_push._stage({})
diagnose._ai_json = lambda s, u: {"root_cause": "x", "action": "patch",
    "patch": {"file": "bot/engine.py", "start_line": 1, "end_line": 1, "replace": "from bot.utils import calc_qty as calc_size"}}
rep = diagnose.diagnose(G(), st2, "", tb)
assert b"calc_qty as calc_size" in st2["files"]["bot/engine.py"]
print("PASS patch staged + compile-checked")
# bad patch rejected
st3 = file_push._stage({})
diagnose._ai_json = lambda s, u: {"root_cause": "x", "action": "patch", "patch": {"file": "bot/engine.py", "start_line": 1, "end_line": 1, "replace": "def (:"}}
rep = diagnose.diagnose(G(), st3, "", tb)
assert not st3["files"] and "rejected" in rep["staged"][0]
print("PASS broken AI patch rejected, nothing staged")
# no AI key → still useful
def boom(s, u): raise RuntimeError("no GEMINI_API_KEY")
diagnose._ai_json = boom
rep = diagnose.diagnose(G(), file_push._stage({}), "", tb)
assert "AI step skipped" in diagnose.format_report(rep) and "doesn't define" in diagnose.format_report(rep)
print("PASS works without AI (static + history)")
