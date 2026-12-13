"""Run on your PC. Bridges the Render mainframe to ANY local OpenAI-compatible server
(Ollama :11434, LM Studio :1234, llama.cpp/koboldcpp :8080 -> GGUF, abliterated models included).

  set MAINFRAME_URL=https://your-app.onrender.com
  set MAINFRAME_RELAY_TOKEN=<same token as on Render>
  set LOCAL_LLM_URL=http://localhost:11434/v1     (default)
  python local_agent.py
"""
import json, os, time, urllib.request

BASE = os.environ["MAINFRAME_URL"].rstrip("/")
TOK = os.environ["MAINFRAME_RELAY_TOKEN"]
LLM = os.getenv("LOCAL_LLM_URL", "http://localhost:11434/v1").rstrip("/")


def call(url, body=None, hdr=None, t=60):
    h = {"Content-Type": "application/json", **(hdr or {})}
    req = urllib.request.Request(url, json.dumps(body).encode() if body is not None else None, h,
                                 method="POST" if body is not None else "GET")
    with urllib.request.urlopen(req, timeout=t) as r:
        return json.loads(r.read() or b"{}")


def models():
    try:
        return [m["id"] for m in call(LLM + "/models", t=5).get("data", [])]
    except Exception:
        return []


print("agent up ->", BASE, "| local:", LLM)
while True:
    try:
        job = call(BASE + "/mf/relay/pull", {"models": models()}, {"X-Relay-Token": TOK}, t=40)
        if not job.get("id"):
            continue
        p = job["payload"]
        if not p.get("model"):
            ms = models()
            p["model"] = ms[0] if ms else "local"
        try:
            text = call(LLM + "/chat/completions", p, t=300)["choices"][0]["message"]["content"]
        except Exception as e:
            text = ""
            print("llm err", e)
        call(BASE + "/mf/relay/push", {"id": job["id"], "text": text}, {"X-Relay-Token": TOK})
    except Exception as e:
        print("relay err", type(e).__name__)
        time.sleep(3)
