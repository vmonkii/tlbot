import os, tempfile, types
from bot import partner, specialists, ultron
from bot.engine import StatusSnapshot


class _Store:
    _db_path = os.path.join(tempfile.mkdtemp(), "x.db")

    def get_user_config(self, uid):
        return None


def test_live_state_has_engine_and_allout():
    mgr = types.SimpleNamespace(status=lambda uid: StatusSnapshot(running=True, symbol="NAS100", equity=10120, skip_reason="fee gate"))
    out = partner.live_state(_Store(), mgr, 1)
    assert "RUNNING" in out and "fee gate" in out and "AllOut" in out


def test_broker_symbols_map_to_data():
    assert specialists.yahoo_symbol("NAS100.PRO") == "NQ=F"
    assert specialists.yahoo_symbol("US30") == "YM=F"


def test_chatter_vs_real_question():
    assert ultron._is_chatter("yo")
    assert not ultron._is_chatter("should i short nas100 here")
