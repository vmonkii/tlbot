import pathlib

def run():
    files = ["bot/advisor.py", "bot/vision_handler.py", "bot/diagnose.py", "bot/ultron.py"]
    replacements = {
        "gemini-3.5-flash-lite": "gemini-2.0-flash",
        "gemini-2.5-flash-lite": "gemini-1.5-flash",
        "gemini-3.5-pro": "gemini-1.5-pro",
        "gemini-2.5-pro": "gemini-1.5-pro",
    }
    for fpath in files:
        p = pathlib.Path(fpath)
        if p.exists():
            content = p.read_text(encoding="utf-8")
            changed = False
            for old, new in replacements.items():
                if old in content:
                    content = content.replace(old, new)
                    changed = True
            if changed:
                p.write_text(content, encoding="utf-8")
                print(f"Updated models in {fpath}")

if __name__ == "__main__":
    run()
