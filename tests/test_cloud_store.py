"""Encrypted MongoDB state backup and restore."""
from __future__ import annotations

import sqlite3

from cryptography.fernet import Fernet

from bot import cloud_store


class FakeCollection:
    def __init__(self) -> None:
        self.docs: dict[str, dict] = {}

    def find(self, filt):
        wanted = (filt.get("_id") or {}).get("$in")
        return [dict(v) for k, v in self.docs.items() if wanted is None or k in wanted]

    def replace_one(self, filt, doc, upsert=False):
        self.docs[doc["_id"]] = dict(doc)

    def delete_one(self, filt):
        self.docs.pop(filt.get("_id"), None)


def _setup(monkeypatch, tmp_path):
    key = Fernet.generate_key().decode()
    monkeypatch.setenv("CREDENTIAL_ENCRYPTION_KEY", key)
    monkeypatch.setenv("MONGODB_URI", "mongodb+srv://user:pass@cluster.example.net//tlbot?retryWrites=true")
    monkeypatch.delenv("CLOUD_BACKUP", raising=False)
    fake = FakeCollection()
    monkeypatch.setattr(cloud_store, "_collection", lambda: fake)
    monkeypatch.setattr(cloud_store, "_last_hashes", {})
    monkeypatch.setattr(cloud_store, "_client_obj", None)
    monkeypatch.setattr(cloud_store, "_last_warn", 0.0)
    return fake


def test_normalize_uri_collapses_double_slash() -> None:
    uri = "mongodb+srv://u:p@cluster.example.net//tlbot?retryWrites=true"
    assert cloud_store.normalize_uri(uri) == "mongodb+srv://u:p@cluster.example.net/tlbot?retryWrites=true"


def test_sync_encrypts_and_restore_roundtrips(monkeypatch, tmp_path) -> None:
    fake = _setup(monkeypatch, tmp_path)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    db_path = data_dir / "bot.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE t (v TEXT)")
        conn.execute("INSERT INTO t VALUES ('account-123')")
    (data_dir / "neural_weights.json").write_text('{"uid": "model"}', encoding="utf-8")
    (data_dir / "ronin_memory.json").write_text('{"notes": ["keep"]}', encoding="utf-8")

    res = cloud_store.sync_now(str(db_path))
    assert res["error"] == ""
    assert set(res["uploaded"]) == {"bot.db", "neural_weights.json", "ronin_memory.json"}
    assert "account-123" not in bytes(fake.docs["bot.db"]["blob"]).decode("latin1")
    assert "keep" not in bytes(fake.docs["ronin_memory.json"]["blob"]).decode("latin1")

    db_path.unlink()
    (data_dir / "neural_weights.json").unlink()
    (data_dir / "ronin_memory.json").unlink()
    monkeypatch.setattr(cloud_store, "_last_hashes", {})

    restored = cloud_store.restore(str(db_path))
    assert restored["error"] == ""
    assert set(restored["restored"]) == {"bot.db", "neural_weights.json", "ronin_memory.json"}
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT v FROM t").fetchone()[0] == "account-123"
    assert (data_dir / "ronin_memory.json").read_text(encoding="utf-8") == '{"notes": ["keep"]}'


def test_restore_keeps_newer_local_file(monkeypatch, tmp_path) -> None:
    _setup(monkeypatch, tmp_path)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    db_path = data_dir / "bot.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE t (v TEXT)")
        conn.execute("INSERT INTO t VALUES ('old-remote')")
    assert cloud_store.sync_now(str(db_path))["uploaded"] == ["bot.db"]

    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE t SET v='newer-local'")
    import os, time
    future = time.time() + 5
    os.utime(db_path, (future, future))
    (data_dir / "neural_weights.json").unlink(missing_ok=True)
    monkeypatch.setattr(cloud_store, "_last_hashes", {})
    res = cloud_store.restore(str(db_path))
    assert "bot.db" in res["skipped"]
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT v FROM t").fetchone()[0] == "newer-local"


def test_disabled_without_uri(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("MONGODB_URI", raising=False)
    res = cloud_store.sync_now(str(tmp_path / "data" / "bot.db"))
    assert res["enabled"] is False and res["uploaded"] == []


def test_user_config_save_requests_backup(monkeypatch, tmp_path) -> None:
    from bot.models import UserConfig
    from bot.security import CredentialCipher
    from bot.storage import UserConfigStore

    key = Fernet.generate_key().decode()
    store = UserConfigStore(str(tmp_path / "data" / "bot.db"), CredentialCipher(key))
    calls = []
    monkeypatch.setattr(cloud_store, "request_sync", lambda: calls.append(1))
    store.save_user_config(42, UserConfig())
    assert calls == [1]
    store.delete_user_config(42)
    assert calls == [1, 1]
