import io
import json
import time
import urllib.request
from pathlib import Path

from PIL import Image

manifest = json.loads(Path(".sync_anime.json").read_text())
out = Path("bot/anime_cards")
out.mkdir(parents=True, exist_ok=True)
for name, url in manifest.items():
    raw = None
    for attempt in range(4):
        try:
            with urllib.request.urlopen(url, timeout=120) as resp:
                raw = resp.read()
            break
        except Exception as exc:
            print("retry", name, type(exc).__name__)
            time.sleep(3 + attempt * 3)
    if not raw:
        raise SystemExit(f"download failed: {name}")
    im = Image.open(io.BytesIO(raw)).convert("RGB")
    if im.size != (1024, 1024):
        im = im.resize((1024, 1024), Image.LANCZOS)
    dst = out / name
    im.save(dst, "JPEG", quality=85, optimize=True, progressive=True)
    print(name, dst.stat().st_size)
