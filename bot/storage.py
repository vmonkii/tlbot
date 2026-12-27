from __future__ import annotations

import sqlite3
from pathlib import Path

from bot.models import UserConfig
from bot.security import CredentialCipher


def _cloud_touch() -> None:
    """Wake the MongoDB backup thread after a config change."""
    try:
        from bot import cloud_store
        cloud_store.request_sync()
    except Exception:  # noqa: BLE001 - backup must never break saving
        pass


class UserConfigStore:
    def __init__(self, db_path: str, cipher: CredentialCipher) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._cipher = cipher
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self._db_path)

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS user_configs (
                    telegram_user_id INTEGER PRIMARY KEY,
                    encrypted_payload TEXT NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS stock_broker_creds (
                    telegram_user_id INTEGER NOT NULL,
                    broker TEXT NOT NULL,
                    encrypted_payload TEXT NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (telegram_user_id, broker)
                )
                """
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS bot_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS onboarding (
                    telegram_user_id INTEGER PRIMARY KEY,
                    accepted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            conn.commit()

    def get_user_config(self, telegram_user_id: int) -> UserConfig | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT encrypted_payload FROM user_configs WHERE telegram_user_id = ?",
                (telegram_user_id,),
            ).fetchone()

        if not row:
            return None

        payload = self._cipher.decrypt_json(row[0])
        return UserConfig.from_dict(payload)

    def list_user_configs(self) -> list[tuple[int, UserConfig]]:
        """All saved user configs, used to resume trading after a restart."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT telegram_user_id, encrypted_payload FROM user_configs"
            ).fetchall()
        out: list[tuple[int, UserConfig]] = []
        for user_id, payload in rows:
            try:
                out.append((int(user_id), UserConfig.from_dict(self._cipher.decrypt_json(payload))))
            except Exception:  # noqa: BLE001 - one bad row must not stop the others
                continue
        return out

    def save_user_config(self, telegram_user_id: int, config: UserConfig) -> None:
        encrypted_payload = self._cipher.encrypt_json(config.to_dict())
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO user_configs(telegram_user_id, encrypted_payload, updated_at)
                VALUES(?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(telegram_user_id)
                DO UPDATE SET encrypted_payload = excluded.encrypted_payload, updated_at = CURRENT_TIMESTAMP
                """,
                (telegram_user_id, encrypted_payload),
            )
            conn.commit()
        _cloud_touch()

    def delete_user_config(self, telegram_user_id: int) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM user_configs WHERE telegram_user_id = ?", (telegram_user_id,))
            conn.commit()
        _cloud_touch()

    # ── stock broker credentials (Robinhood / Webull), separate from the engine broker ──
    def get_stock_creds(self, telegram_user_id: int, broker: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT encrypted_payload FROM stock_broker_creds WHERE telegram_user_id = ? AND broker = ?",
                (telegram_user_id, str(broker).lower()),
            ).fetchone()
        if not row:
            return None
        try:
            data = self._cipher.decrypt_json(row[0])
        except Exception:  # noqa: BLE001 - corrupted row must not crash the bot
            return None
        return data if isinstance(data, dict) else None

    def list_stock_creds(self, telegram_user_id: int) -> dict[str, dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT broker, encrypted_payload FROM stock_broker_creds WHERE telegram_user_id = ?",
                (telegram_user_id,),
            ).fetchall()
        out: dict[str, dict] = {}
        for broker, payload in rows:
            try:
                data = self._cipher.decrypt_json(payload)
            except Exception:  # noqa: BLE001
                continue
            if isinstance(data, dict):
                out[str(broker).lower()] = data
        return out

    def save_stock_creds(self, telegram_user_id: int, broker: str, creds: dict) -> None:
        encrypted_payload = self._cipher.encrypt_json(creds)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO stock_broker_creds(telegram_user_id, broker, encrypted_payload, updated_at)
                VALUES(?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(telegram_user_id, broker)
                DO UPDATE SET encrypted_payload = excluded.encrypted_payload, updated_at = CURRENT_TIMESTAMP
                """,
                (telegram_user_id, str(broker).lower(), encrypted_payload),
            )
            conn.commit()
        _cloud_touch()

    def delete_stock_creds(self, telegram_user_id: int, broker: str | None = None) -> None:
        with self._connect() as conn:
            if broker:
                conn.execute(
                    "DELETE FROM stock_broker_creds WHERE telegram_user_id = ? AND broker = ?",
                    (telegram_user_id, str(broker).lower()),
                )
            else:
                conn.execute("DELETE FROM stock_broker_creds WHERE telegram_user_id = ?", (telegram_user_id,))
            conn.commit()
        _cloud_touch()

    # ── owner lock + first-run onboarding ───────────────────────────────────

    def get_bot_owner(self) -> int | None:
        """Telegram user id that claimed this bot, or None on a fresh copy."""
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM bot_meta WHERE key = 'owner'").fetchone()
        try:
            return int(row[0]) if row and str(row[0]).strip() else None
        except (TypeError, ValueError):
            return None

    def claim_bot_owner(self, telegram_user_id: int) -> int:
        """First user of a fresh bot becomes its owner. Later calls keep the first owner."""
        uid = int(telegram_user_id)
        with self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO bot_meta(key, value) VALUES('owner', ?)", (str(uid),)
            )
            conn.commit()
        _cloud_touch()
        return self.get_bot_owner() or uid

    def is_onboarded(self, telegram_user_id: int) -> bool:
        """True after the disclosure was accepted (or for migrated old installs)."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM onboarding WHERE telegram_user_id = ?", (int(telegram_user_id),)
            ).fetchone()
        return row is not None

    def mark_onboarded(self, telegram_user_id: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO onboarding(telegram_user_id) VALUES(?)", (int(telegram_user_id),)
            )
            conn.commit()
        _cloud_touch()

    def migrate_legacy_access(self) -> bool:
        """One-time upgrade for a bot that already has users (returns True if migrated).

        Existing user ids keep access, the first becomes the owner, and they skip
        the new first-run onboarding so an upgrade never resets their rules,
        accounts or memory. A fresh install has no user configs, so this does
        nothing and the first user still gets the disclosure and claims the bot.
        """
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM bot_meta WHERE key = 'access_v1'").fetchone()
            if row:
                return False
            ids = [int(r[0]) for r in conn.execute(
                "SELECT telegram_user_id FROM user_configs ORDER BY telegram_user_id"
            ).fetchall() if r and r[0] is not None]
            if ids:
                conn.execute(
                    "INSERT OR IGNORE INTO bot_meta(key, value) VALUES('owner', ?)", (str(ids[0]),)
                )
                for uid in ids:
                    conn.execute("INSERT OR IGNORE INTO onboarding(telegram_user_id) VALUES(?)", (uid,))
            conn.execute("INSERT OR REPLACE INTO bot_meta(key, value) VALUES('access_v1', '1')")
            conn.commit()
        if ids:
            _cloud_touch()
        return bool(ids)
