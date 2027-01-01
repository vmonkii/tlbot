"""Encrypted off-site backup of the bot's small state files in MongoDB Atlas.

Render's free web service has no persistent disk. This module saves the bot's
SQLite databases and small JSON state files to a MongoDB collection and
restores them on startup. Files are encrypted with CREDENTIAL_ENCRYPTION_KEY
before upload, so the database only holds ciphertext.

Set MONGODB_URI to enable it. If it is missing or unreachable, the bot keeps
working with local files only.
"""
from __future__ import annotations

import hashlib
import io
import logging
import os
import re
import sqlite3
import tarfile
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

log = logging.getLogger("cloud_store")

# Files that hold user state. Caches and research data are deliberately excluded.
# The Freebuff login backup folder is stored separately as one encrypted archive
# (LOGIN_ARCHIVE) so the login survives a redeploy without a persistent disk.
BACKUP_FILES: tuple[str, ...] = (
    "bot.db",
    "brain.db",
    "brain.json",
    "neural_weights.json",
    "live_backtest.json",
    "nova_activity.json",
    "mainframe.json",
    "ronin_memory.json",
    "ronin_chat_log.json",
    "tradingview_auth.json",
    "persona.txt",
    "copy_state.json",
    "vest_selectors.json",
    "broker_day_baseline.json",
    "learned_strategies.json",
    "shadow_ledger.json",
    "trade_reflections.json",
    # Active-rule learning guard state (must survive GitHub Actions handoffs).
    "chart_rules_state.json",
    "chart_rules_seen.json",
    "footprint_state.json",
)

# Freebuff's saved login lives in a nested folder, so it is archived as ONE encrypted doc.
LOGIN_ARCHIVE = "freebuff-login.tar.gz"
LOGIN_MAX_BYTES = 4 * 1024 * 1024
LOGIN_MAX_FILES = 120
EXTRA_BACKUP_IDS: tuple[str, ...] = (LOGIN_ARCHIVE,)

MAX_BYTES = 25 * 1024 * 1024
DEFAULT_INTERVAL = 30.0
DEFAULT_DB = "tlbot"
DEFAULT_COLLECTION = "bot_files"
MARKER_NAME = ".cloud_restore_marker"

_lock = threading.RLock()
_wake = threading.Event()
_started = False
_storage_path = ""
_client_obj: Any = None
_last_hashes: dict[str, str] = {}
_last_warn = 0.0
_restore_failed = False


def normalize_uri(uri: str) -> str:
    """Collapse accidental double slashes after the host (e.g. net//tlbot)."""
    text = str(uri or "").strip()
    return re.sub(r"^(mongodb(?:\+srv)?://[^/]+)/{2,}", r"\1/", text)


def _uri() -> str:
    return normalize_uri(os.getenv("MONGODB_URI", ""))


def enabled() -> bool:
    if os.getenv("CLOUD_BACKUP", "").strip().lower() in {"0", "off", "false", "no"}:
        return False
    return bool(_uri())


def _interval() -> float:
    raw = os.getenv("CLOUD_SYNC_SECONDS", "").strip()
    try:
        value = float(raw) if raw else DEFAULT_INTERVAL
    except ValueError:
        value = DEFAULT_INTERVAL
    return max(5.0, min(value, 600.0))


def _base_dir(storage_path: str) -> Path:
    p = Path(storage_path or "./data/bot.db")
    return p.parent if p.suffix else p


def _marker(base: Path) -> Path:
    return base / MARKER_NAME


def _write_marker(base: Path) -> None:
    """Remember that this filesystem finished one restore, so newer local edits win."""
    try:
        base.mkdir(parents=True, exist_ok=True)
        _marker(base).write_text(f"{time.time():.0f}\n", encoding="utf-8")
    except OSError:
        pass


def _safe_err(exc: BaseException) -> str:
    text = re.sub(r"mongodb(?:\+srv)?://[^\s'\"<>]+", "mongodb://***", str(exc))
    return f"{type(exc).__name__}: {text[:180]}"


def _warn(message: str, *args: Any) -> None:
    global _last_warn
    now = time.time()
    if now - _last_warn >= 300:
        _last_warn = now
        log.warning(message, *args)


def _fernet():
    key = os.getenv("CREDENTIAL_ENCRYPTION_KEY", "").strip()
    if not key:
        return None
    try:
        from cryptography.fernet import Fernet
        return Fernet(key.encode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        _warn("Cloud backup encryption key is not valid: %s", type(exc).__name__)
        return None


def _client():
    global _client_obj
    if _client_obj is not None:
        return _client_obj
    uri = _uri()
    if not uri:
        return None
    from pymongo import MongoClient
    _client_obj = MongoClient(
        uri,
        serverSelectionTimeoutMS=6000,
        connectTimeoutMS=6000,
        socketTimeoutMS=15000,
    )
    return _client_obj


def _collection():
    client = _client()
    if client is None:
        return None
    name = os.getenv("MONGODB_DB", "").strip()
    if name:
        db = client[name]
    else:
        try:
            db = client.get_default_database(default=DEFAULT_DB)
        except Exception:  # noqa: BLE001
            db = client[DEFAULT_DB]
    return db[os.getenv("MONGODB_COLLECTION", DEFAULT_COLLECTION).strip() or DEFAULT_COLLECTION]


def _snapshot_bytes(path: Path) -> bytes:
    """Consistent bytes for a file. SQLite files use the online backup API."""
    if path.suffix.lower() == ".db":
        fd, tmp_name = tempfile.mkstemp(prefix="tlbot-snap-", suffix=".db")
        os.close(fd)
        try:
            src = sqlite3.connect(str(path), timeout=5)
            dst = sqlite3.connect(tmp_name)
            try:
                src.backup(dst)
            finally:
                dst.close()
                src.close()
            return Path(tmp_name).read_bytes()
        except Exception:  # noqa: BLE001 - fall back to a plain read
            pass
        finally:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
    return path.read_bytes()


def _login_backup_dir(base: Path) -> Path:
    return base / "freebuff" / "login-backup"


def _login_backup_has_files(base: Path) -> bool:
    d = _login_backup_dir(base)
    try:
        return d.is_dir() and any(p.is_file() for p in d.rglob("*"))
    except OSError:
        return False


def _pack_login_backup(base: Path) -> bytes | None:
    """Pack the Freebuff login backup folder into a small tar.gz, or None when absent."""
    src = _login_backup_dir(base)
    if not src.is_dir():
        return None
    try:
        buf = io.BytesIO()
        total = 0
        count = 0
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for f in sorted(src.rglob("*")):
                if not f.is_file() or f.is_symlink():
                    continue
                size = f.stat().st_size
                if size > 1024 * 1024 or count >= LOGIN_MAX_FILES or total + size > LOGIN_MAX_BYTES:
                    continue
                rel = f.relative_to(src)
                arc = "freebuff/login-backup/" + rel.as_posix()
                info = tarfile.TarInfo(arc)
                info.size = size
                info.mtime = int(f.stat().st_mtime)
                info.mode = 0o600
                with f.open("rb") as fh:
                    tar.addfile(info, fh)
                total += size
                count += 1
        return buf.getvalue() if count else None
    except Exception as exc:  # noqa: BLE001
        _warn("Freebuff login backup packing failed: %s", type(exc).__name__)
        return None


def _unpack_login_backup(base: Path, raw: bytes) -> int:
    """Restore the Freebuff login backup folder from an archive. Safe paths only."""
    prefix = "freebuff/login-backup/"
    dest_root = (base / "freebuff" / "login-backup").resolve()
    restored = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tar:
            for member in tar.getmembers():
                if not member.isfile() or member.size <= 0 or member.size > 1024 * 1024:
                    continue
                name = member.name.replace("\\", "/")
                if not name.startswith(prefix) or ".." in name.split("/"):
                    continue
                rel = name[len(prefix):]
                if not rel:
                    continue
                dest = (dest_root / rel).resolve()
                if dest_root not in dest.parents:
                    continue
                fh = tar.extractfile(member)
                if fh is None:
                    continue
                data = fh.read(1024 * 1024 + 1)
                if len(data) > 1024 * 1024:
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(data)
                try:
                    os.chmod(dest, 0o600)
                except OSError:
                    pass
                restored += 1
    except Exception as exc:  # noqa: BLE001
        _warn("Freebuff login backup unpack failed: %s", type(exc).__name__)
        return 0
    return restored


def _write_atomic(dest: Path, data: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.{os.getpid()}.restore.tmp")
    try:
        tmp.write_bytes(data)
        if dest.suffix.lower() == ".db":
            for suffix in ("-wal", "-shm"):
                try:
                    Path(str(dest) + suffix).unlink()
                except FileNotFoundError:
                    pass
        os.replace(tmp, dest)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def restore(storage_path: str) -> dict[str, Any]:
    """Download the latest encrypted files from MongoDB before the bot opens them."""
    global _restore_failed
    result: dict[str, Any] = {"enabled": enabled(), "restored": [], "skipped": [], "error": ""}
    if not result["enabled"]:
        log.info("Cloud restore off: MONGODB_URI is not set")
        return result
    fernet = _fernet()
    if fernet is None:
        result["error"] = "CREDENTIAL_ENCRYPTION_KEY is missing or invalid"
        _restore_failed = True
        log.warning("Cloud restore skipped: %s", result["error"])
        return result
    try:
        col = _collection()
        if col is None:
            return result
        docs = list(col.find({"_id": {"$in": list(BACKUP_FILES) + list(EXTRA_BACKUP_IDS)}}))
    except Exception as exc:  # noqa: BLE001 - never stop startup on cloud errors
        _restore_failed = True
        result["error"] = _safe_err(exc)
        _warn("Cloud restore failed: %s", result["error"])
        return result
    base = _base_dir(storage_path)
    # A fresh container (new deploy) has no marker. Its repo seed files can look
    # newer than the cloud copy, so on a fresh filesystem the cloud copy wins.
    fresh_host = not _marker(base).exists()
    if not docs:
        _restore_failed = False
        _write_marker(base)
        log.info("Cloud restore: no backup found yet")
        return result
    login_restored = False
    for doc in docs:
        rel = str(doc.get("_id") or "")
        if rel not in BACKUP_FILES and rel not in EXTRA_BACKUP_IDS:
            continue
        blob = doc.get("blob")
        if not blob:
            continue
        try:
            raw = fernet.decrypt(bytes(blob))
        except Exception as exc:  # noqa: BLE001
            log.warning("Cloud restore: could not decrypt %s (%s)", rel, type(exc).__name__)
            continue
        sha = hashlib.sha256(raw).hexdigest()
        if doc.get("sha256") and str(doc["sha256"]) != sha:
            log.warning("Cloud restore: checksum mismatch for %s; skipped", rel)
            continue
        if rel == LOGIN_ARCHIVE:
            try:
                if not fresh_host and _login_backup_has_files(base):
                    result["skipped"].append(rel)
                    continue
                if _unpack_login_backup(base, raw):
                    with _lock:
                        _last_hashes[rel] = sha
                    result["restored"].append(rel)
                    login_restored = True
            except Exception as exc:  # noqa: BLE001
                log.warning("Cloud restore: could not unpack Freebuff login (%s)", type(exc).__name__)
            continue
        dest = base / rel
        try:
            if (not fresh_host and dest.is_file()
                    and dest.stat().st_mtime > float(doc.get("updated_at") or 0.0)):
                result["skipped"].append(rel)
                continue
            _write_atomic(dest, raw)
            with _lock:
                _last_hashes[rel] = sha
            result["restored"].append(rel)
        except Exception as exc:  # noqa: BLE001
            log.warning("Cloud restore: could not write %s (%s)", rel, type(exc).__name__)
    _restore_failed = False
    _write_marker(base)
    if result["restored"]:
        log.info("Cloud restore: restored %d file(s) from MongoDB: %s",
                 len(result["restored"]), ", ".join(result["restored"]))
    if result["skipped"]:
        log.info("Cloud restore: kept newer local file(s): %s", ", ".join(result["skipped"]))
    if login_restored:
        try:  # put the saved Freebuff login back into HOME right away
            from bot import freebuff_tasks
            freebuff_tasks.restore_login()
        except Exception:  # noqa: BLE001
            pass
    return result


def sync_now(storage_path: str, *, only_changed: bool = True) -> dict[str, Any]:
    """Upload changed state files to MongoDB. Safe to call from any thread."""
    result: dict[str, Any] = {"enabled": enabled(), "uploaded": [], "deleted": [], "skipped": [], "error": ""}
    if not result["enabled"]:
        return result
    if _restore_failed:
        result["error"] = "cloud restore failed at startup; upload paused until restart"
        _warn("Cloud backup paused: %s", result["error"])
        return result
    fernet = _fernet()
    if fernet is None:
        result["error"] = "CREDENTIAL_ENCRYPTION_KEY is missing or invalid"
        return result
    try:
        from bson.binary import Binary
        col = _collection()
        if col is None:
            return result
        base = _base_dir(storage_path)
        for rel in BACKUP_FILES:
            dest = base / rel
            if not dest.is_file():
                with _lock:
                    known = rel in _last_hashes
                if known:
                    try:
                        col.delete_one({"_id": rel})
                        with _lock:
                            _last_hashes.pop(rel, None)
                        result["deleted"].append(rel)
                    except Exception as exc:  # noqa: BLE001
                        result["error"] = _safe_err(exc)
                continue
            try:
                raw = _snapshot_bytes(dest)
            except Exception as exc:  # noqa: BLE001
                result["error"] = _safe_err(exc)
                continue
            if len(raw) > MAX_BYTES:
                _warn("Cloud backup skipped %s: file is too large (%d bytes)", rel, len(raw))
                continue
            sha = hashlib.sha256(raw).hexdigest()
            with _lock:
                if only_changed and _last_hashes.get(rel) == sha:
                    result["skipped"].append(rel)
                    continue
            token = fernet.encrypt(raw)
            doc = {
                "_id": rel,
                "blob": Binary(token),
                "sha256": sha,
                "size": len(raw),
                "updated_at": time.time(),
                "schema": 1,
            }
            try:
                col.replace_one({"_id": rel}, doc, upsert=True)
            except Exception as exc:  # noqa: BLE001
                result["error"] = _safe_err(exc)
                continue
            with _lock:
                _last_hashes[rel] = sha
            result["uploaded"].append(rel)
        # Freebuff login backup folder -> one encrypted archive doc.
        try:
            login_raw = _pack_login_backup(base)
            if login_raw is None:
                with _lock:
                    known = LOGIN_ARCHIVE in _last_hashes
                if known:
                    col.delete_one({"_id": LOGIN_ARCHIVE})
                    with _lock:
                        _last_hashes.pop(LOGIN_ARCHIVE, None)
                    result["deleted"].append(LOGIN_ARCHIVE)
            else:
                sha = hashlib.sha256(login_raw).hexdigest()
                with _lock:
                    same = only_changed and _last_hashes.get(LOGIN_ARCHIVE) == sha
                if same:
                    result["skipped"].append(LOGIN_ARCHIVE)
                else:
                    token = fernet.encrypt(login_raw)
                    col.replace_one({"_id": LOGIN_ARCHIVE}, {
                        "_id": LOGIN_ARCHIVE, "blob": Binary(token), "sha256": sha,
                        "size": len(login_raw), "updated_at": time.time(), "schema": 1,
                    }, upsert=True)
                    with _lock:
                        _last_hashes[LOGIN_ARCHIVE] = sha
                    result["uploaded"].append(LOGIN_ARCHIVE)
        except Exception as exc:  # noqa: BLE001
            result["error"] = _safe_err(exc)
    except Exception as exc:  # noqa: BLE001
        result["error"] = _safe_err(exc)
    if result["uploaded"] or result["deleted"]:
        parts = []
        if result["uploaded"]:
            parts.append("saved " + ", ".join(result["uploaded"]))
        if result["deleted"]:
            parts.append("removed " + ", ".join(result["deleted"]))
        log.info("Cloud backup: %s", "; ".join(parts))
    if result["error"]:
        _warn("Cloud backup failed: %s", result["error"])
    return result


def request_sync() -> None:
    """Ask the background thread to back up soon (after a config or trade write)."""
    _wake.set()


def _sync_loop() -> None:
    interval = _interval()
    first = True
    while True:
        if first:
            time.sleep(2.0)
            first = False
        else:
            woken = _wake.wait(timeout=interval)
            _wake.clear()
            if woken:
                time.sleep(0.5)
        try:
            sync_now(_storage_path, only_changed=True)
        except Exception as exc:  # noqa: BLE001
            _warn("Cloud backup loop failed: %s", _safe_err(exc))


def start_autosync(storage_path: str) -> None:
    """Start the daemon thread that keeps MongoDB in step with local files."""
    global _started, _storage_path
    if _started:
        return
    if not enabled():
        log.info("Cloud backup off: MONGODB_URI is not set")
        return
    _storage_path = storage_path
    _started = True
    threading.Thread(target=_sync_loop, name="mongo-autosync", daemon=True).start()
    log.info("Cloud backup on: MongoDB Atlas (every %.0fs)", _interval())
