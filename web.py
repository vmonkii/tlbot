"""
Web dashboard for the trading bot.

Single-file Flask app. Reuses the existing UserConfigStore + EngineManager.
Auth: single shared password (env: WEB_ADMIN_PASSWORD, default "admin").
Each "user" in the web UI maps to a Telegram user id (numeric). The
dashboard lets you create / select a user id, configure broker
credentials, pick a strategy / symbol / risk, start & stop the engine,
and watch live status (price, position, SL/TP, P/L).

Run:
    pip install flask
    python web.py                       # http://localhost:8080
    WEB_PORT=5000 python web.py         # custom port
    WEB_ADMIN_PASSWORD=secret python web.py
"""
from __future__ import annotations

import asyncio
import logging
import os
import secrets
import threading
from dataclasses import asdict
from pathlib import Path
from typing import Any

import hashlib
import json

from flask import Flask, jsonify, request, send_from_directory, session

from bot.brokers import BrokerApiError, create_broker_client, normalize_broker_name
from bot.config import load_config
from bot.engine import EngineManager
from bot.instruments import (
    ALL_INSTRUMENTS,
    CATEGORIES,
    CATEGORY_LABEL,
    instruments_by_category,
)
from bot.models import SUPPORTED_BROKERS, SUPPORTED_STRATEGY_MODES, StrategySettings, UserConfig
from bot.security import CredentialCipher
from bot.storage import UserConfigStore


log = logging.getLogger("web")


# ---------------------------------------------------------------- Engine loop


class EngineLoop:
    """Runs an asyncio event loop in a background thread so the Flask
    request handlers (sync) can submit start/stop coroutines to the
    EngineManager and wait for the result."""

    def __init__(self, manager: EngineManager) -> None:
        self.manager = manager
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=self._run_loop, name="engine-loop", daemon=True
        )
        self._thread.start()

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def submit(self, coro: Any, timeout: float = 30.0) -> Any:
        fut = asyncio.run_coroutine_threadsafe(coro, self.loop)
        return fut.result(timeout=timeout)


# ---------------------------------------------------------------- App factory


def create_app() -> Flask:
    cfg = load_config()
    cipher = CredentialCipher(cfg.encryption_key)
    store = UserConfigStore(cfg.storage_path, cipher)
    manager = EngineManager(store)
    engine_loop = EngineLoop(manager)

    static_dir = Path(__file__).parent / "webui"
    static_dir.mkdir(parents=True, exist_ok=True)

    app = Flask(__name__, static_folder=str(static_dir), static_url_path="/static")
    app.secret_key = os.environ.get("WEB_SECRET_KEY") or secrets.token_hex(32)
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

    # ---- Password store (default "1234", forces change on first login) ----
    DEFAULT_ADMIN_PASSWORD = "1234"
    pw_file = Path(__file__).parent / "data" / "web_admin.json"
    pw_file.parent.mkdir(parents=True, exist_ok=True)

    def _hash_pw(pw: str) -> str:
        return hashlib.sha256(pw.encode("utf-8")).hexdigest()

    def _load_pw_state() -> dict:
        # env override always wins (e.g. for deployments)
        env_pw = os.environ.get("WEB_ADMIN_PASSWORD")
        if env_pw:
            return {"hash": _hash_pw(env_pw), "must_change": False, "source": "env"}
        if pw_file.exists():
            try:
                data = json.loads(pw_file.read_text())
                if "hash" in data:
                    data.setdefault("must_change", False)
                    data["source"] = "file"
                    return data
            except Exception:
                pass
        # First boot -> default password, must be changed on first login
        state = {
            "hash": _hash_pw(DEFAULT_ADMIN_PASSWORD),
            "must_change": True,
            "source": "default",
        }
        try:
            pw_file.write_text(json.dumps(state))
        except Exception:
            pass
        return state

    def _save_pw(new_pw: str) -> None:
        pw_file.write_text(json.dumps({
            "hash": _hash_pw(new_pw),
            "must_change": False,
            "source": "file",
        }))

    pw_state = _load_pw_state()

    def _verify_pw(pw: str) -> bool:
        return secrets.compare_digest(_hash_pw(pw), pw_state["hash"])

    # ------------------------------------------------------------ helpers

    def require_auth() -> bool:
        return bool(session.get("auth"))

    def auth_required(fn):
        from functools import wraps

        @wraps(fn)
        def wrapper(*args, **kwargs):
            if not require_auth():
                return jsonify({"error": "unauthorized"}), 401
            return fn(*args, **kwargs)

        return wrapper

    def _user_id_from_request() -> int | None:
        raw = request.args.get("user_id")
        if raw is None and request.is_json:
            body = request.get_json(silent=True) or {}
            raw = body.get("user_id")
        if raw is None:
            return None
        try:
            return int(str(raw).strip())
        except (TypeError, ValueError):
            return None

    def _config_payload(uid: int) -> dict[str, Any]:
        cfg = store.get_user_config(uid)
        if not cfg:
            return {"user_id": uid, "exists": False}
        # Mask sensitive credential fields.
        credentials_masked: dict[str, Any] = {}
        if isinstance(cfg.credentials, dict):
            for k, v in cfg.credentials.items():
                if k.lower() in {"password", "sec", "secret", "api_key", "apikey", "token"}:
                    credentials_masked[k] = "********" if v else ""
                else:
                    credentials_masked[k] = v
        return {
            "user_id": uid,
            "exists": True,
            "broker": cfg.broker,
            "enabled": cfg.enabled,
            "account_id": cfg.account_id,
            "account_spec": cfg.account_spec,
            "credentials": credentials_masked,
            "strategy": asdict(cfg.strategy),
        }

    def _status_payload(uid: int) -> dict[str, Any]:
        snap = manager.status(uid)
        return {
            "running": snap.running,
            "symbol": snap.symbol,
            "last_price": snap.last_price,
            "position": snap.position,
            "entry_price": snap.entry_price,
            "account_balance": snap.account_balance,
            "unrealized_pnl": snap.unrealized_pnl,
            "total_pnl": snap.total_pnl,
            "trade_count": snap.trade_count,
            "daily_realized_pnl": snap.daily_realized_pnl,
            "last_signal_quality": snap.last_signal_quality,
            "last_risk_percent": snap.last_risk_percent,
            "last_exit_reason": snap.last_exit_reason,
            "last_error": snap.last_error,
            "stop_loss_price": snap.stop_loss_price,
            "take_profit_price": snap.take_profit_price,
            "trailing_sl_price": snap.trailing_sl_price,
        }

    # ------------------------------------------------------------ routes

    @app.get("/")
    def index():
        return send_from_directory(static_dir, "index.html")

    @app.post("/api/login")
    def api_login():
        data = request.get_json(silent=True) or {}
        password = str(data.get("password", ""))
        if _verify_pw(password):
            session["auth"] = True
            session["must_change_password"] = bool(pw_state.get("must_change"))
            return jsonify({
                "ok": True,
                "must_change_password": bool(pw_state.get("must_change")),
            })
        return jsonify({"ok": False, "error": "invalid_password"}), 401

    @app.post("/api/change_password")
    def api_change_password():
        # Allow change either when authenticated, or when supplying current pw
        data = request.get_json(silent=True) or {}
        current = str(data.get("current_password", ""))
        new_pw = str(data.get("new_password", "")).strip()
        if len(new_pw) < 4:
            return jsonify({"ok": False, "error": "password_too_short"}), 400
        if not require_auth() and not _verify_pw(current):
            return jsonify({"ok": False, "error": "unauthorized"}), 401
        if require_auth() and current and not _verify_pw(current):
            return jsonify({"ok": False, "error": "invalid_current_password"}), 401
        _save_pw(new_pw)
        # refresh in-memory state
        pw_state["hash"] = _hash_pw(new_pw)
        pw_state["must_change"] = False
        pw_state["source"] = "file"
        session["auth"] = True
        session["must_change_password"] = False
        return jsonify({"ok": True})

    @app.post("/api/logout")
    def api_logout():
        session.clear()
        return jsonify({"ok": True})

    @app.get("/api/session")
    def api_session():
        return jsonify({
            "auth": require_auth(),
            "must_change_password": bool(session.get("must_change_password")) and require_auth(),
        })

    @app.get("/api/meta")
    @auth_required
    def api_meta():
        return jsonify({
            "brokers": sorted(SUPPORTED_BROKERS),
            "strategy_modes": sorted(SUPPORTED_STRATEGY_MODES),
            "categories": [
                {"key": c, "label": CATEGORY_LABEL.get(c, c.title())}
                for c in CATEGORIES
            ],
            "instruments": [
                {
                    "key": i.key,
                    "label": i.label,
                    "category": i.category,
                    "default_qty": i.default_qty,
                    "tick_size": i.tick_size,
                    "default_symbol": i.default_symbol,
                    "aliases": i.aliases,
                }
                for i in ALL_INSTRUMENTS
            ],
        })

    @app.get("/api/users")
    @auth_required
    def api_users():
        # Pull all user ids straight from the underlying sqlite table.
        import sqlite3
        with sqlite3.connect(store._db_path) as conn:  # type: ignore[attr-defined]
            rows = conn.execute(
                "SELECT telegram_user_id, updated_at FROM user_configs ORDER BY updated_at DESC"
            ).fetchall()
        users = []
        for uid, updated in rows:
            cfg = store.get_user_config(int(uid))
            users.append({
                "user_id": int(uid),
                "updated_at": updated,
                "broker": cfg.broker if cfg else None,
                "enabled": cfg.enabled if cfg else False,
                "symbol": cfg.strategy.symbol if cfg else None,
            })
        return jsonify({"users": users})

    @app.get("/api/config")
    @auth_required
    def api_get_config():
        uid = _user_id_from_request()
        if uid is None:
            return jsonify({"error": "user_id required"}), 400
        return jsonify(_config_payload(uid))

    @app.post("/api/config")
    @auth_required
    def api_save_config():
        data = request.get_json(force=True, silent=True) or {}
        uid_raw = data.get("user_id")
        if uid_raw is None:
            return jsonify({"error": "user_id required"}), 400
        try:
            uid = int(uid_raw)
        except (TypeError, ValueError):
            return jsonify({"error": "user_id must be integer"}), 400

        existing = store.get_user_config(uid)
        broker = str(data.get("broker") or (existing.broker if existing else "tradelocker")).lower()

        # Merge credentials -- never overwrite a masked field ("********")
        # so we don't accidentally wipe the user's saved password when they
        # only edit the symbol or risk.
        existing_credentials: dict[str, Any] = (
            dict(existing.credentials) if existing and isinstance(existing.credentials, dict) else {}
        )
        incoming_credentials = data.get("credentials") or {}
        merged_credentials = dict(existing_credentials)
        if isinstance(incoming_credentials, dict):
            for k, v in incoming_credentials.items():
                if isinstance(v, str) and v.strip() == "********":
                    continue  # preserve original
                merged_credentials[k] = v

        strategy_raw = data.get("strategy") or {}
        if not isinstance(strategy_raw, dict):
            return jsonify({"error": "strategy must be object"}), 400

        # Preserve existing strategy fields not explicitly overwritten.
        base_strategy = (
            asdict(existing.strategy) if existing else asdict(StrategySettings())
        )
        base_strategy.update({k: v for k, v in strategy_raw.items() if v is not None})

        cfg = UserConfig(
            broker=broker,
            credentials=merged_credentials or None,
            account_id=str(data.get("account_id")) if data.get("account_id") not in (None, "") else (existing.account_id if existing else None),
            account_spec=str(data.get("account_spec")) if data.get("account_spec") not in (None, "") else (existing.account_spec if existing else None),
            strategy=StrategySettings.from_dict(base_strategy),
            enabled=bool(data.get("enabled", existing.enabled if existing else False)),
        )
        store.save_user_config(uid, cfg)
        return jsonify(_config_payload(uid))

    @app.delete("/api/config")
    @auth_required
    def api_delete_config():
        uid = _user_id_from_request()
        if uid is None:
            return jsonify({"error": "user_id required"}), 400
        # Stop engine first if running.
        try:
            engine_loop.submit(manager.stop(uid), timeout=15.0)
        except Exception:  # noqa: BLE001
            pass
        store.delete_user_config(uid)
        return jsonify({"ok": True})

    @app.post("/api/accounts")
    @auth_required
    def api_accounts():
        """Connect to broker with saved (or just-saved) creds and list accounts."""
        data = request.get_json(force=True, silent=True) or {}
        uid_raw = data.get("user_id")
        if uid_raw is None:
            return jsonify({"error": "user_id required"}), 400
        try:
            uid = int(uid_raw)
        except (TypeError, ValueError):
            return jsonify({"error": "user_id must be integer"}), 400
        cfg = store.get_user_config(uid)
        if not cfg or not cfg.credentials:
            return jsonify({"error": "no credentials saved for this user"}), 400
        try:
            broker_name = normalize_broker_name(cfg.broker)
            client = create_broker_client(broker_name, cfg.credentials)
        except BrokerApiError as exc:
            return jsonify({"error": str(exc)}), 400
        try:
            accounts = client.list_accounts()
        except BrokerApiError as exc:
            return jsonify({"error": str(exc)}), 400
        except Exception as exc:  # noqa: BLE001
            return jsonify({"error": f"broker error: {exc}"}), 500
        finally:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass
        return jsonify({"accounts": accounts})

    @app.get("/api/status")
    @auth_required
    def api_status():
        uid = _user_id_from_request()
        if uid is None:
            return jsonify({"error": "user_id required"}), 400
        return jsonify(_status_payload(uid))

    @app.post("/api/start")
    @auth_required
    def api_start():
        data = request.get_json(force=True, silent=True) or {}
        try:
            uid = int(data.get("user_id"))
        except (TypeError, ValueError):
            return jsonify({"error": "user_id required"}), 400
        try:
            result = engine_loop.submit(manager.start(uid), timeout=30.0)
            return jsonify({"ok": True, "result": result})
        except RuntimeError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        except Exception as exc:  # noqa: BLE001
            return jsonify({"ok": False, "error": str(exc)}), 500

    @app.post("/api/stop")
    @auth_required
    def api_stop():
        data = request.get_json(force=True, silent=True) or {}
        try:
            uid = int(data.get("user_id"))
        except (TypeError, ValueError):
            return jsonify({"error": "user_id required"}), 400
        try:
            result = engine_loop.submit(manager.stop(uid), timeout=30.0)
            return jsonify({"ok": True, "result": result})
        except Exception as exc:  # noqa: BLE001
            return jsonify({"ok": False, "error": str(exc)}), 500

    # ------------------------------------------------------------ done

    log.info("Web dashboard ready.")
    return app


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    app = create_app()
    host = os.environ.get("WEB_HOST", "0.0.0.0")
    port = int(os.environ.get("WEB_PORT", "8080"))
    log.info("Starting web dashboard on http://%s:%s", host, port)
    # debug=False so threads aren't double-spawned.
    app.run(host=host, port=port, debug=False, threaded=True)


if __name__ == "__main__":
    main()
