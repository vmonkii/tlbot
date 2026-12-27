"""
Entry point for the Telegram trading bot.

Run with: python main.py
"""
from __future__ import annotations

import logging
import os
import sys
import time
import traceback


def _setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )
    # Quiet down chatty libraries
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("telegram.ext.Application").setLevel(logging.WARNING)
    logging.getLogger("apscheduler").setLevel(logging.WARNING)


def main() -> None:
    _setup_logging()
    log = logging.getLogger("startup")
    try:
        from bot import memory
        memory.log_status("startup")
    except Exception:  # noqa: BLE001 - logging must never stop the bot
        pass

    log.info("=" * 60)
    log.info("Starting Telegram Trading Bot")
    log.info("=" * 60)

    try:
        from bot.config import load_config
        from bot.engine import EngineManager
        from bot.security import CredentialCipher
        from bot.storage import UserConfigStore
        from bot.telegram_app import TelegramTradingBot
    except ImportError as exc:
        log.error("Failed to import bot modules: %s", exc)
        log.error("Did you run: pip install -r requirements.txt ?")
        sys.exit(1)

    try:
        cfg = load_config()
    except ValueError as exc:
        log.error("Configuration error: %s", exc)
        log.error("Please check your .env file (TELEGRAM_BOT_TOKEN and CREDENTIAL_ENCRYPTION_KEY).")
        sys.exit(2)
    except Exception as exc:  # noqa: BLE001
        log.error("Unexpected error loading config: %s", exc)
        traceback.print_exc()
        sys.exit(2)

    log.info("Config loaded. Storage path: %s", cfg.storage_path)

    try:  # make /app/data writable and seed it (brain.db) from the image if the volume is empty
        from bot import seed_data
        seed_data.prepare(cfg.storage_path)
    except Exception as exc:  # noqa: BLE001
        log.warning("data dir prepare failed: %s", exc)

    try:
        cipher = CredentialCipher(cfg.encryption_key)
    except Exception as exc:  # noqa: BLE001
        log.error("Invalid CREDENTIAL_ENCRYPTION_KEY: %s", exc)
        log.error("It must be a valid Fernet key (44-char base64). "
                  "Generate one with: python -c \"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\"")
        sys.exit(3)

    try:  # restore saved state from MongoDB before the bot opens its local files
        from bot import cloud_store
        for attempt in range(1, 4):
            res = cloud_store.restore(cfg.storage_path)
            if not res.get("error"):
                break
            if attempt < 3:
                log.warning("Cloud restore failed (attempt %d/3): %s; retrying in 4s", attempt, res.get("error"))
                time.sleep(4)
            else:
                log.error("Cloud restore failed: %s. Uploads are paused to protect the cloud backup.", res.get("error"))
    except Exception as exc:  # noqa: BLE001 - cloud restore must never stop startup
        log.warning("Cloud restore skipped: %s", exc)

    try:
        store = UserConfigStore(cfg.storage_path, cipher)
        manager = EngineManager(store)
        app = TelegramTradingBot(cfg.telegram_bot_token, store, manager)
    except Exception as exc:  # noqa: BLE001
        log.error("Failed to initialize bot: %s", exc)
        traceback.print_exc()
        sys.exit(4)

    try:  # keep the MongoDB backup in step with local state
        from bot import cloud_store
        cloud_store.start_autosync(cfg.storage_path)
    except Exception as exc:  # noqa: BLE001
        log.warning("Cloud backup not started: %s", exc)

    # Start the web mainframe FIRST so hosting platforms (Render) see an open
    # port right away, even if Telegram is slow or another instance is polling.
    try:  # additive web mainframe; never allowed to stop the trading bot
        from bot import mainframe
        mainframe.start(store, manager, app._app)
    except Exception as exc:  # noqa: BLE001
        log.warning("Mainframe not started: %s", exc)

    # Quick connectivity check so the user sees confirmation that the token works.
    # IMPORTANT: We run the probe in a dedicated event loop and then install a
    # fresh one as the thread's default, because python-telegram-bot's
    # Application.run_polling() calls asyncio.get_event_loop() on Python 3.10+
    # and will crash with "There is no current event loop" if the default loop
    # was closed by asyncio.run().
    import asyncio
    try:
        from telegram import Bot

        async def _verify() -> str:
            probe = Bot(cfg.telegram_bot_token)
            async with probe:
                me = await probe.get_me()
                return f"@{me.username} ({me.first_name})"

        bot_identity = ""
        last_exc: Exception | None = None
        for attempt in range(1, 6):
            probe_loop = asyncio.new_event_loop()
            try:
                bot_identity = probe_loop.run_until_complete(_verify())
                last_exc = None
                break
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                if attempt < 5:
                    log.warning("Telegram token check failed (attempt %d/5): %s; retrying in 6s", attempt, exc)
                    time.sleep(6)
            finally:
                probe_loop.close()
        if last_exc is not None:
            raise last_exc
        log.info("Telegram token verified.")
    except Exception as exc:  # noqa: BLE001
        log.error("Telegram token check failed: %s", exc)
        log.error("Verify TELEGRAM_BOT_TOKEN in .env is correct and your network can reach api.telegram.org.")
        sys.exit(5)

    # Install a fresh event loop for run_polling() to pick up.
    asyncio.set_event_loop(asyncio.new_event_loop())

    # Register a global error handler so Conflict / network errors are reported
    # cleanly instead of dumping raw tracebacks at the user.
    last_conflict_log = 0.0
    try:
        from telegram.error import Conflict, NetworkError, TimedOut
        from telegram.ext import ContextTypes
        from telegram import Update

        async def _on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
            nonlocal last_conflict_log
            err = context.error
            if isinstance(err, Conflict):
                now = time.time()
                if now - last_conflict_log >= 300:
                    last_conflict_log = now
                    log.error(
                        "Telegram Conflict: another instance is polling with this token. "
                        "Stop the other instance (your PC, an old deploy, or another Render "
                        "service). This instance keeps retrying and the Mainframe web UI "
                        "stays online."
                    )
            elif isinstance(err, (NetworkError, TimedOut)):
                log.warning("Transient network error: %s", err)
            else:
                log.error("Telegram handler error: %s", err)
        app._app.add_error_handler(_on_error)
    except Exception:  # noqa: BLE001
        pass

    log.info("Bot is ONLINE. Open Telegram and send /start to your bot.")
    log.info("Press Ctrl+C to stop.")
    log.info("=" * 60)

    clean_shutdown = False
    try:
        app.run()
        clean_shutdown = True
    except KeyboardInterrupt:
        log.info("Shutdown requested. Goodbye.")
        clean_shutdown = True
    except Exception as exc:  # noqa: BLE001
        # Detect the most common runtime issue and explain it.
        msg = str(exc)
        if "Conflict" in msg or "terminated by other getUpdates" in msg:
            log.error(
                "Cannot start polling: another instance of this bot is already "
                "running with the same TELEGRAM_BOT_TOKEN. Stop the other "
                "instance (or revoke + regenerate the token in @BotFather and "
                "update .env), then try again."
            )
            sys.exit(11)
        log.error("Bot crashed: %s", exc)
        traceback.print_exc()
        sys.exit(10)
    finally:
        try:  # save the last config/trade changes before this runner goes away
            from bot import cloud_store
            res = cloud_store.sync_now(cfg.storage_path, only_changed=False)
            if res.get("error"):
                log.warning("Final cloud sync failed: %s", res["error"])
            else:
                log.info("Final cloud sync complete (%d uploaded).", len(res.get("uploaded") or []))
        except Exception as exc:  # noqa: BLE001
            log.warning("Final cloud sync failed: %s", exc)
        if clean_shutdown and os.getenv("BOT_SELF_STOP_SECONDS", "").strip():
            # Hosted runners can keep non-daemon worker threads alive after the
            # bot loop stops. State is already backed up, so exit now.
            try:
                sys.stdout.flush()
                sys.stderr.flush()
            finally:
                os._exit(0)


if __name__ == "__main__":
    main()
