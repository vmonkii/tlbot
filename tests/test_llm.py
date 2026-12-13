"""Model chain fallback, without network."""
import os, sys, urllib.error
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
for k in ("GEMINI_API_KEY", "OPENROUTER_API_KEY", "FEATHERLESS_API_KEY", "HF_TOKEN"):
    os.environ[k] = "x"
os.environ["GEMINI_MODEL"] = "gemini-2.0-flash"
os.environ["NVIDIA_API_KEY"] = os.environ["GROQ_API_KEY"] = "x"
from bot import llm, websearch

assert llm.gemini_models()[0] == "gemini-3.8-flash" and "gemini-2.0-flash" not in llm.gemini_models()
assert all(llm._new_enough(m) for m in llm.gemini_models("smart"))
seen = []
def fake(url, headers, body, timeout):
    seen.append(body.get("model") or url.split("/")[-1])
    if "googleapis" in url:
        raise urllib.error.HTTPError(url, 404, "no", {}, None)
    return {"choices": [{"message": {"content": "<think>x</think>hi"}}]}
llm._post = fake
assert llm.complete("s", "q")[0] == "hi" and "abliterated" in llm.last_model
assert len(seen) == len(llm.GEMINI) + 1
def down(*a):
    raise TimeoutError
llm._post, llm.time.sleep, llm._DEAD = down, lambda s: None, {}
try:
    llm.complete("s", "q"); raise SystemExit("should fail")
except RuntimeError as e:
    assert "huggingface" in str(e)
# web access: fallback models get results, and their commands then need a tap
os.environ.pop("FEATHERLESS_API_KEY")
prompts = []
def web(url, headers, body, timeout):
    if "googleapis" in url:
        raise urllib.error.HTTPError(url, 404, "no", {}, None)
    prompts.append(body["messages"][-1]["content"])
    return {"choices": [{"message": {"content": "ok"}}]}
llm._post, llm._DEAD = web, {}
websearch.search = lambda q, limit=5: [("T", "http://u", "fresh " + q)]
text, src = llm.complete("s", "USER MESSAGE:\nlatest ptb version", search=True)
assert "fresh latest ptb version" in prompts[-1] and src == [("T", "http://u")] and llm.needs_tap()
assert llm.last_model.startswith("nvidia:")
llm.complete("s", "hi")
assert "WEB SEARCH" not in prompts[-1] and not llm.needs_tap()
os.environ["CLOUDFLARE_API_TOKEN"] = "x"
assert not [n for n, _ in llm._chain("s", [], 0, 1, False, False, "fast", 1, list) if n.startswith("cloudflare")]
os.environ["CLOUDFLARE_ACCOUNT_ID"] = "abc"
assert len([n for n, _ in llm._chain("s", [], 0, 1, False, False, "fast", 1, list) if n.startswith("cloudflare")]) == 2
print("PASS llm")
