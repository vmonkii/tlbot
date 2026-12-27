import io
import threading

from PIL import Image

from bot import setup_cards as sc
from bot import tradingview


def test_tf_text_and_interval():
    assert sc.tf_text(60) == "1m"
    assert sc.tf_text(300) == "5m"
    assert sc.tf_text(900) == "15m"
    assert sc.tf_text(3600) == "1h"
    assert sc.tf_text(14400) == "4h"
    assert sc.tf_text(86400) == "1d"
    assert sc.tf_text(30) == "30s"
    assert sc.tf_interval(60) == "1"
    assert sc.tf_interval(300) == "5"
    assert sc.tf_interval(900) == "15"
    assert sc.tf_interval(3600) == "60"
    assert sc.tf_interval(7200) == "60"
    assert sc.tf_interval(14400) == "240"
    assert sc.tf_interval(86400) == "D"


def test_setup_names_use_friendly_labels():
    assert "NY Opening Range Breakout" in sc.setup_name("ny_orb_1m_trail")
    short = sc.setup_short("ny_orb_1m_trail")
    assert "NY Opening Range Breakout" in short
    assert "(" not in short and "📐" not in short
    assert sc.setup_name("some_new_setup") == "Some New Setup"
    assert sc.setup_short("orb_retest_5m") == "NY Opening-Range Retest"


def test_caption_caught_and_seen_show_name_and_timeframe():
    caught = sc.build_caption(symbol="US100", side=1, tf=60, setup_mode="ny_orb_1m_trail",
                              entry=21000.0, stop=20980.0, target=21040.0, qty=0.14,
                              caught=True, note="higher-timeframe flip", account_mode="demo")
    assert "Trade taken" in caught
    assert "NY Opening Range Breakout" in caught
    assert "Seen on 1m · taken on 1m" in caught
    assert "US100 LONG" in caught and "Entry 21000" in caught and "Stop 20980" in caught
    assert "Target 21040" in caught and "Qty 0.14" in caught and "DEMO" in caught
    chart = sc.build_caption(symbol="US100", side=1, tf=900, setup_mode="chart_setup",
                             entry=27986.5, stop=27925.5, target=28100.5, qty=0.14,
                             label="MNQ", caught=True, account_mode="demo")
    assert "Trade taken: Chart Setup (MNQ)" in chart
    assert "US100 LONG · Entry 27986.5 · Stop 27925.5 · Target 28100.5 · Qty 0.14" in chart
    seen = sc.build_caption(symbol="XAUUSD", side=-1, tf=900, setup_mode="ath_turnaround_tuesday",
                            entry=2350.5, stop=2362.0, target=None, caught=False,
                            note="stronger setup picked: ORB on 5m")
    assert "Setup seen" in seen and "Turnaround Tuesday" in seen
    assert "Seen on 15m · not taken" in seen
    assert "XAUUSD SHORT" in seen and "Why: stronger setup picked" in seen
    assert "Target" not in seen


def test_render_chart_with_setup_title():
    bars = []
    base = 1700000000
    for i in range(60):
        p = 100.0 + (i % 7) * 0.3
        bars.append({"t": (base + i * 300) * 1000, "o": p, "h": p + 0.5,
                     "l": p - 0.5, "c": p + 0.1, "v": 10})
    png = tradingview.render_chart("XAUUSD", "5", bars, signal={
        "entry": 100.0, "stop": 98.0, "target": 104.0, "setup": "Test Setup · 5m"})
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    im = Image.open(io.BytesIO(png))
    assert im.size[0] > 500


def test_resample_1h_to_4h():
    base = (1700000000 // 14400) * 14400
    bars = [{"t": (base + i * 3600) * 1000, "o": 1.0 + i, "h": 2.0 + i,
             "l": 0.5 + i, "c": 1.5 + i, "v": 1.0} for i in range(8)]
    out = tradingview._resample_bars(bars, 4 * 3600)
    assert len(out) == 2
    assert out[0]["o"] == 1.0 and out[0]["c"] == 4.5
    assert out[0]["h"] == 5.0 and out[0]["l"] == 0.5 and out[0]["v"] == 4.0


def test_spawn_setup_photo_queues_job(monkeypatch):
    seen = []
    done = threading.Event()
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "x")
    monkeypatch.setattr(sc, "_send_job", lambda job: (seen.append(job), done.set()))
    ok = sc.spawn_setup_photo(chat_id=123, symbol="XAUUSD", side=1, tf=300,
                              setup_mode="orb_retest_5m", entry=2000, stop=1990,
                              target=2020, qty=0.25, label="MGC", caught=True,
                              note="", account_mode="demo")
    assert ok is True
    assert done.wait(3)
    assert seen and seen[-1]["setup_mode"] == "orb_retest_5m" and seen[-1]["tf"] == 300
    assert seen[-1]["qty"] == 0.25 and seen[-1]["label"] == "MGC"


def test_spawn_setup_photo_needs_mode_and_telegram(monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123")
    assert sc.spawn_setup_photo(chat_id=123, symbol="XAUUSD", side=1, tf=60,
                                setup_mode="orb_retest_5m", entry=1, stop=0.5) is False
