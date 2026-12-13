from __future__ import annotations
import pathlib

def test_find_timezone_usage():
    bot_dir = pathlib.Path("bot")
    results = []
    for p in bot_dir.glob("*.py"):
        text = p.read_text(encoding="utf-8")
        for i, line in enumerate(text.splitlines(), 1):
            if any(k in line.lower() for k in ["timezone", "utc", "phoenix", "zone", "tz", "fromtimestamp", "strftime"]):
                results.append(f"{p.name}:{i}: {line}")
    print("\n" + "\n".join(results))
    assert True
