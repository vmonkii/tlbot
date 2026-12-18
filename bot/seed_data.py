"""Startup: make the data folder ready and seed it from the image.

A Railway/Fly volume mounted at /app/data hides whatever the repo shipped in data/ (brain.db). The Dockerfile keeps a
copy at /app/seed_data; on every start this copies any file the data folder is missing (never overwrites), so the
first boot on an empty volume gets the committed brain.db and later boots keep whatever the bot has learned since.
It also checks the folder is writable (freebuff's login, task log and the bot's databases all live there).
"""
from __future__ import annotations

import logging
import os
import shutil
from pathlib import Path
from typing import List

log = logging.getLogger(__name__)
REPORT: dict = {"data_dir": "", "writable": False, "seeded": [], "error": ""}
SKIP_TOP = {"freebuff", "__pycache__", ".cloud_restore_marker"}  # never seeded: login/home and restore marker are machine-local


def data_dir_from(storage_path: str) -> Path:
    p = Path(storage_path or "./data/bot.db")
    return p.parent if p.suffix else p


def prepare(storage_path: str) -> dict:
    data = data_dir_from(storage_path)
    REPORT.update(data_dir=str(data), writable=False, seeded=[], error="")
    try:
        data.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        REPORT["error"] = f"can't create {data}: {exc}"
        log.error("data dir: %s", REPORT["error"])
        return REPORT

    # writable? (volumes are often root-owned; the container runs as root unless RAILWAY_RUN_UID is set)
    probe = data / ".write_test"
    try:
        probe.write_text("ok")
        probe.unlink()
        REPORT["writable"] = True
    except OSError as exc:
        try:
            os.chmod(data, 0o777)
            probe.write_text("ok")
            probe.unlink()
            REPORT["writable"] = True
        except OSError:
            REPORT["error"] = (f"{data} is not writable ({exc}). On Railway set the variable RAILWAY_RUN_UID=0 "
                               "so the app can write to the volume.")
            log.error("data dir: %s", REPORT["error"])
            return REPORT

    seed = Path(os.getenv("SEED_DATA_DIR", "/app/seed_data"))
    done: List[str] = []
    try:
        if seed.is_dir() and seed.resolve() != data.resolve():
            for src in seed.rglob("*"):
                rel = src.relative_to(seed)
                if rel.parts[0] in SKIP_TOP or not src.is_file():
                    continue
                dest = data / rel
                if dest.exists():
                    continue  # never overwrite what the bot already has
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dest)
                done.append(rel.as_posix())
    except OSError as exc:
        REPORT["error"] = f"seeding failed: {exc}"
        log.error("data dir: %s", REPORT["error"])
    REPORT["seeded"] = done

    # freebuff keeps its login here: owner-only
    try:
        fb = data / "freebuff"
        fb.mkdir(parents=True, exist_ok=True)
        os.chmod(fb, 0o700)
    except OSError:
        pass
    if done:
        log.info("data dir seeded from image: %s", ", ".join(done))
    log.info("data dir ready: %s (writable=%s)", data, REPORT["writable"])
    return REPORT


def status_line() -> str:
    if not REPORT["data_dir"]:
        return ""
    if REPORT["error"]:
        return f"⚠️ data folder problem: {REPORT['error']}"
    seeded = f", seeded {', '.join(REPORT['seeded'])} from the image" if REPORT["seeded"] else ""
    return f"📁 data folder {REPORT['data_dir']} writable{seeded}"
