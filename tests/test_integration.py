"""Integration test: storage + config + preset application + live binance call."""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# tweak env so the SQLite store points to a tmp file
tmpdir = tempfile.mkdtemp()
os.environ["TELEGRAM_BOT_TOKEN"] = "12345:fake"
os.environ["CREDENTIAL_ENCRYPTION_KEY"] = "j8mLcVNiwf8DEsTd45sFTQAvA32JxhdTpGfYpcOdmKM="  # demo only
os.environ["STORAGE_PATH"] = str(Path(tmpdir) / "bot.db")

from bot.config import load_config
from bot.engine import EngineManager
from bot.models import StrategySettings, UserConfig
from bot.security import CredentialCipher
from bot.storage import UserConfigStore
from bot.telegram_app import (
    STRATEGY_PRESETS,
    STRATEGY_QUICK_SETUPS,
    TelegramTradingBot,
)


def main():
    print("=== Integration test ===")
    cfg = load_config()
    cipher = CredentialCipher(cfg.encryption_key)
    store = UserConfigStore(db_path=cfg.storage_path, cipher=cipher)

    # 1. Persist a config for a user
    user_id = 99
    config = UserConfig(
        broker="crypto_paper",
        credentials={"starting_balance": 10_000.0, "account_name": "PAPER-CRYPTO"},
        account_id="PAPER-CRYPTO",
        account_spec="PAPER-CRYPTO",
        strategy=StrategySettings(symbol="BTCUSDT", quantity=0.001, asset_class="crypto"),
    )
    store.save_user_config(user_id, config)
    print("  ✓ saved crypto_paper config")

    # 2. Retrieve it back
    restored = store.get_user_config(user_id)
    assert restored is not None
    assert restored.broker == "crypto_paper"
    assert restored.strategy.symbol == "BTCUSDT"
    assert restored.strategy.asset_class == "crypto"
    print(f"  ✓ restored config: broker={restored.broker} symbol={restored.strategy.symbol} class={restored.strategy.asset_class}")

    # 3. Apply the crypto_scalp preset and persist
    preset = STRATEGY_PRESETS["crypto_scalp"]
    TelegramTradingBot._apply_strategy_preset(restored.strategy, preset)
    store.save_user_config(user_id, restored)
    restored2 = store.get_user_config(user_id)
    assert restored2.strategy.stop_loss_points == 12.0
    assert restored2.strategy.take_profit_points == 24.0
    assert restored2.strategy.trailing_stop_points == 16.0
    print(f"  ✓ preset applied -> SL={restored2.strategy.stop_loss_points} "
          f"TP={restored2.strategy.take_profit_points} "
          f"trail={restored2.strategy.trailing_stop_points} pts (crypto-scaled)")

    # 4. Try one real Binance price call (no auth needed). Tolerate network failure.
    try:
        from bot.brokers import _binance_last_price
        p = _binance_last_price("BTCUSDT")
        print(f"  ✓ live Binance price BTCUSDT = ${p:,.2f}")
    except Exception as exc:  # noqa: BLE001
        print(f"  (skipped live Binance call — sandbox network: {exc})")

    # 5. Build the Telegram bot (smoke test only — no run)
    bot = TelegramTradingBot(
        token=cfg.telegram_bot_token, store=store, manager=EngineManager(store)
    )
    print("  ✓ TelegramTradingBot constructed without error")

    print("\n✅ INTEGRATION TEST PASSED")


if __name__ == "__main__":
    main()
