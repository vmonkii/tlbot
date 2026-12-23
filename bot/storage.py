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
