import sys
from pathlib import Path

import pytest

root = Path(__file__).parent.resolve()
if str(root) not in sys.path:
    sys.path.insert(0, str(root))


@pytest.fixture(autouse=True)
def _offline_tp_regime(monkeypatch):
    """Unit tests never fetch market bars for take-profit sizing or start live feeds."""
    monkeypatch.setenv("FOOTPRINT_LIVE", "0")
    try:
        from bot import tp_sizing
    except Exception:  # noqa: BLE001
        return
    monkeypatch.setattr(tp_sizing, "_fetch_bars", lambda symbol, tf, limit=140: [])
    tp_sizing.clear_cache()
