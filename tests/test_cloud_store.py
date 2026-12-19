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
    monkeypatch.setattr(cloud_store, "_restore_failed", False)
    monkeypatch.delenv("RENDER", raising=False)
    monkeypatch.delenv("RENDER_SERVICE_ID", raising=False)
    monkeypatch.delenv("RENDER_EXTERNAL_URL", raising=False)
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

    # The first start on this host restored once and wrote the host marker.
    assert cloud_store.restore(str(db_path))["restored"] == ["bot.db"]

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


def test_fresh_host_restore_replaces_newer_seed_file(monkeypatch, tmp_path) -> None:
    _setup(monkeypatch, tmp_path)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    db_path = data_dir / "bot.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE t (v TEXT)")
        conn.execute("INSERT INTO t VALUES ('cloud-state')")
    assert cloud_store.sync_now(str(db_path))["uploaded"] == ["bot.db"]

    # Simulate a fresh deploy: repo/seed file with a newer mtime, no host marker.
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE t SET v='seed-state'")
    import os, time
    future = time.time() + 30
    os.utime(db_path, (future, future))
    assert not (data_dir / cloud_store.MARKER_NAME).exists()
    monkeypatch.setattr(cloud_store, "_last_hashes", {})

    res = cloud_store.restore(str(db_path))
    assert res["error"] == ""
    assert "bot.db" in res["restored"]
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT v FROM t").fetchone()[0] == "cloud-state"
    assert (data_dir / cloud_store.MARKER_NAME).exists()


def test_failed_restore_pauses_uploads(monkeypatch, tmp_path) -> None:
    fake = _setup(monkeypatch, tmp_path)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    db_path = data_dir / "bot.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE t (v TEXT)")
        conn.execute("INSERT INTO t VALUES ('local-state')")

    def boom():
        raise RuntimeError("mongo down")

    monkeypatch.setattr(cloud_store, "_collection", boom)
    res = cloud_store.restore(str(db_path))
    assert "mongo down" in res["error"]
    assert not (data_dir / cloud_store.MARKER_NAME).exists()

    blocked = cloud_store.sync_now(str(db_path))
    assert "paused" in blocked["error"]
    assert fake.docs == {}

    # After MongoDB is back, a successful restore unlocks syncing again.
    monkeypatch.setattr(cloud_store, "_collection", lambda: fake)
    ok = cloud_store.restore(str(db_path))
    assert ok["error"] == ""
    assert (data_dir / cloud_store.MARKER_NAME).exists()
    assert cloud_store.sync_now(str(db_path))["uploaded"] == ["bot.db"]


def test_freebuff_login_backup_roundtrips_encrypted(monkeypatch, tmp_path) -> None:
    fake = _setup(monkeypatch, tmp_path)
    data_dir = tmp_path / "data"
    login_dir = data_dir / "freebuff" / "login-backup" / ".config" / "manicode"
    login_dir.mkdir(parents=True)
    cred = login_dir / "credentials.json"
    cred.write_text('{"token": "freebuff-secret-login"}', encoding="utf-8")
    monkeypatch.setenv("STORAGE_PATH", str(data_dir / "bot.db"))
    res = cloud_store.sync_now(str(data_dir / "bot.db"))
    assert res["error"] == ""
    assert res["uploaded"] == [cloud_store.LOGIN_ARCHIVE]
    assert "freebuff-secret-login" not in bytes(fake.docs[cloud_store.LOGIN_ARCHIVE]["blob"]).decode("latin1")

    cred.unlink()
    cred.parent.rmdir()
    monkeypatch.setattr(cloud_store, "_last_hashes", {})
    called = []
    from bot import freebuff_tasks
    monkeypatch.setattr(freebuff_tasks, "restore_login", lambda home="": called.append(1) or 0)
    restored = cloud_store.restore(str(data_dir / "bot.db"))
    assert restored["error"] == ""
    assert cloud_store.LOGIN_ARCHIVE in restored["restored"]
    assert cred.read_text(encoding="utf-8") == '{"token": "freebuff-secret-login"}'
    assert called == [1]
    # Second restore on the same host keeps the local login backup.
    monkeypatch.setattr(cloud_store, "_last_hashes", {})
    again = cloud_store.restore(str(data_dir / "bot.db"))
    assert cloud_store.LOGIN_ARCHIVE in again["skipped"]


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


def test_list_user_configs_returns_every_saved_user(monkeypatch, tmp_path) -> None:
    from bot.models import UserConfig
    from bot.security import CredentialCipher
    from bot.storage import UserConfigStore

    key = Fernet.generate_key().decode()
    store = UserConfigStore(str(tmp_path / "data" / "bot.db"), CredentialCipher(key))
    store.save_user_config(7, UserConfig(broker="crypto_paper", enabled=True))
    store.save_user_config(8, UserConfig(broker="tradovate", enabled=False))
    rows = dict(store.list_user_configs())
    assert rows[7].enabled is True and rows[7].broker == "crypto_paper"
    assert rows[8].enabled is False and rows[8].broker == "tradovate"


def test_resume_running_restarts_only_enabled_users(monkeypatch) -> None:
    import asyncio
    from bot.engine import EngineManager
    from bot.models import UserConfig

    class Store:
        def list_user_configs(self):
            return [
                (1, UserConfig(broker="tradelocker", enabled=True)),
                (2, UserConfig(broker="tradelocker", enabled=False)),
                (3, UserConfig(broker="crypto_paper", enabled=True)),
            ]

    manager = EngineManager(Store())
    calls: list[tuple[int, bool]] = []
    tries = {"3": 0}

    async def fake_start(user_id, *, confirm_live=False):
        calls.append((user_id, confirm_live))
        if user_id == 3 and tries["3"] == 0:
            tries["3"] += 1
            raise RuntimeError("broker not ready")
        return "live_started"

    monkeypatch.setattr(manager, "start", fake_start)
    resumed = asyncio.run(manager.resume_running(attempts=3, delay=0))
    assert calls == [(1, True), (3, True), (3, True)]
    assert sorted(resumed) == ["1", "3"]


def test_resume_running_keeps_flag_when_all_attempts_fail(monkeypatch) -> None:
    import asyncio
    from bot.engine import EngineManager
    from bot.models import UserConfig

    class Store:
        def list_user_configs(self):
            return [(5, UserConfig(broker="tradelocker", enabled=True))]

    manager = EngineManager(Store())
    calls: list[int] = []

    async def fake_start(user_id, *, confirm_live=False):
        calls.append(user_id)
        raise RuntimeError("broker down")

    monkeypatch.setattr(manager, "start", fake_start)
    assert asyncio.run(manager.resume_running(attempts=3, delay=0)) == []
    assert calls == [5, 5, 5]


def test_restart_switches_running_engine_to_saved_config(monkeypatch) -> None:
    import asyncio
    from types import SimpleNamespace

    from bot.engine import EngineManager

    class Store:
        def __init__(self):
            self.cfg = SimpleNamespace(enabled=True)
            self.saved = []

        def get_user_config(self, uid):
            return self.cfg

        def save_user_config(self, uid, cfg):
            self.saved.append(cfg.enabled)

    class _Task:
        def done(self):
            return False

        def __await__(self):
            if False:
                yield
            return None

    class _Engine:
        def __init__(self):
            self.snapshot = SimpleNamespace(allout=True)
            self.orphan = None
            self.stopped = False

        def request_stop(self):
            self.stopped = True

    manager = EngineManager(Store())
    engine = _Engine()
    manager._engines[7] = (engine, _Task())
    calls = []

    async def fake_start(user_id, *, confirm_live=False):
        calls.append((user_id, confirm_live))
        return "demo_started"

    monkeypatch.setattr(manager, "start", fake_start)
    assert asyncio.run(manager.restart(7)) == ("demo_started", False)
    assert engine.stopped is True
    assert calls == [(7, True)]
    assert 7 not in manager._engines


def test_restart_reports_unverified_old_position(monkeypatch) -> None:
    import asyncio
    from types import SimpleNamespace

    from bot.engine import EngineManager

    class Store:
        def get_user_config(self, uid):
            return SimpleNamespace(enabled=True)

    class _Task:
        def done(self):
            return False

        def __await__(self):
            if False:
                yield
            return None

    class _Engine:
        snapshot = SimpleNamespace(allout=True)
        orphan = object()

        def request_stop(self):
            pass

    manager = EngineManager(Store())
    manager._engines[7] = (_Engine(), _Task())

    async def fake_start(user_id, *, confirm_live=False):
        return "demo_started"

    monkeypatch.setattr(manager, "start", fake_start)
    assert asyncio.run(manager.restart(7)) == ("demo_started", True)


def test_restart_failure_clears_enabled_flag(monkeypatch) -> None:
    import asyncio
    from types import SimpleNamespace

    from bot.engine import EngineManager

    class Store:
        def __init__(self):
            self.cfg = SimpleNamespace(enabled=True)
            self.saved = []

        def get_user_config(self, uid):
            return self.cfg

        def save_user_config(self, uid, cfg):
            self.saved.append(cfg.enabled)

    class _Task:
        def done(self):
            return False

        def __await__(self):
            if False:
                yield
            return None

    class _Engine:
        snapshot = SimpleNamespace(allout=False)
        orphan = None

        def request_stop(self):
            pass

    manager = EngineManager(Store())
    manager._engines[7] = (_Engine(), _Task())

    async def fake_start(user_id, *, confirm_live=False):
        raise RuntimeError("broker down")

    monkeypatch.setattr(manager, "start", fake_start)
    try:
        asyncio.run(manager.restart(7))
    except RuntimeError:
        pass
    else:
        raise AssertionError("restart should fail when start fails")
    assert manager._store.cfg.enabled is False
    assert manager._store.saved[-1] is False


def test_credentials_and_settings_writers_request_backup(monkeypatch, tmp_path) -> None:
    from bot import advisor, mainframe, tradingview

    monkeypatch.setenv("STORAGE_PATH", str(tmp_path / "data" / "bot.db"))
    monkeypatch.setenv("CREDENTIAL_ENCRYPTION_KEY", Fernet.generate_key().decode())
    calls: list[int] = []
    monkeypatch.setattr(cloud_store, "request_sync", lambda: calls.append(1))

    tradingview.save_auth({"chart_url": "https://www.tradingview.com/chart/"})
    tradingview.logout()
    mainframe.save({"mode": "auto"})
    advisor.save_memory({"core_profile": [], "notes": []})
    assert len(calls) == 4
