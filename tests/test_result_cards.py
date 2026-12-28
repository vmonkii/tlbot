import io

from PIL import Image

from bot import result_cards as rc


def test_classify_result_buckets():
    assert rc.classify_result(150.0, 100.0) == "bigwin"
    assert rc.classify_result(100.0, 100.0) == "bigwin"
    assert rc.classify_result(40.0, 100.0) == "win"
    assert rc.classify_result(-80.0, 100.0) == "bigloss"
    assert rc.classify_result(-75.0, 100.0) == "bigloss"
    assert rc.classify_result(-20.0, 100.0) == "loss"
    assert rc.classify_result(0.0, 100.0) is None
    assert rc.classify_result(float("nan"), 100.0) is None
    assert rc.classify_result(1.0, 0.0) == "win"
    assert rc.classify_result(-1.0, 0.0) == "loss"


def test_money_text_signed_with_commas():
    assert rc.money_text(1234.5) == "+$1,234.50"
    assert rc.money_text(-45.2) == "-$45.20"
    assert rc.money_text(0.0) == "+$0.00"


def test_caption_fits_wins_and_losses():
    win = rc.build_caption(net=125.5, risk_money=100.0, symbol="xauusd", side=1, tf=900,
                           setup="ath_turnaround_tuesday", account_mode="demo",
                           exit_reason="target", entry=2000.0, exit=2012.5)
    assert "+$125.50" in win and "BIG WIN" in win and "+1.25R" in win
    assert "XAUUSD" in win and "LONG" in win and "ath_turnaround_tuesday" in win
    assert "15m" in win and "DEMO" in win and "target" in win
    loss = rc.build_caption(net=-90.0, risk_money=100.0, symbol="US100", side=-1, tf=60,
                            setup="orb", account_mode="live")
    assert "-$90.00" in loss and "BIG LOSS" in loss and "-0.90R" in loss
    assert "US100" in loss and "SHORT" in loss and "1m" in loss and "LIVE" in loss
    small = rc.build_caption(net=12.0, risk_money=100.0, symbol="BTCUSD", side=1, tf=30)
    assert "WIN" in small and "BIG WIN" not in small
    assert rc.build_caption(net=0.0, risk_money=100.0) is None
    # Loss cards show the opposite side and any big-loss study lesson.
    assert "Opposite side: LONG from entry would have gained ~0.90R to exit" in loss
    reviewed = rc.build_caption(net=-90.0, risk_money=100.0, symbol="US100", side=-1, tf=60,
                                entry=100.0, exit=101.0,
                                lesson="Opposite-side study: 3/4 big losses reversed")
    assert "Opposite side: LONG" in reviewed and "3/4 big losses reversed" in reviewed
    assert "Opposite side" not in win


def _jpeg(path, color=(30, 60, 90), size=(300, 300)):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path, "JPEG")
    return path


def test_render_card_draws_pnl_jpeg(tmp_path):
    asset = _jpeg(tmp_path / "bigwin_01.jpg")
    data = rc.render_card(asset, net=250.25, bucket="bigwin", symbol="BTCUSD", side=1,
                          tf=300, account_mode="live", risk_money=100.0, size=512)
    assert data[:2] == b"\xff\xd8"
    im = Image.open(io.BytesIO(data))
    assert im.size == (512, 512)
    # The overlay puts bright text on a dark test image.
    assert im.convert("L").getextrema()[1] > 150


def test_render_card_loss_is_redder_than_win(tmp_path):
    asset = _jpeg(tmp_path / "loss_01.jpg")
    kw = dict(symbol="US100", side=-1, tf=60, account_mode="demo", risk_money=100.0, size=512)
    win = Image.open(io.BytesIO(rc.render_card(asset, net=120.0, bucket="bigwin", **kw))).convert("RGB")
    loss = Image.open(io.BytesIO(rc.render_card(asset, net=-90.0, bucket="bigloss", **kw))).convert("RGB")
    # Label/pill pixels near the top: win is greenish, loss is reddish.
    def _avg(im):
        return im.crop((150, 10, 362, 50)).resize((1, 1), Image.BOX).getpixel((0, 0))
    wr, wg, wb = _avg(win)
    lr, lg, lb = _avg(loss)
    assert wg > wr and lr > lg
    assert lb == wb or abs(lb - wb) < 25


def test_pick_asset_avoids_repeats_and_falls_back(tmp_path, monkeypatch):
    for i in range(1, 4):
        _jpeg(tmp_path / f"win_0{i}.jpg")
    _jpeg(tmp_path / "bigloss_01.jpg")
    rc._RECENT.clear()
    monkeypatch.setattr(rc, "ASSET_DIR", tmp_path)
    picks = [rc.pick_asset("win") for _ in range(3)]
    assert len({p.name for p in picks}) == 3
    # No small-loss art yet: the big-loss pool still fits a loss.
    assert rc.pick_asset("loss").name == "bigloss_01.jpg"
    assert rc.assets("bigwin")[0].name == "win_01.jpg"


def test_spawn_and_send_skip_without_telegram(monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    assert rc.spawn_result_card(net=0.0, risk_money=100.0) is False
    assert rc.spawn_result_card(net=25.0, risk_money=100.0) is False
    assert rc.send_result_card(net=25.0, risk_money=100.0) is False


def test_repo_has_anime_art_for_every_result_mood():
    counts = {}
    for bucket in ("bigwin", "win", "bigloss", "loss"):
        found = rc.assets(bucket)
        counts[bucket] = len(found)
        assert len(found) >= 25, f"{bucket} needs a full pool of real characters, got {len(found)}"
        assert all(p.suffix == ".jpg" for p in found)
        assert all(p.name.startswith(f"{bucket}_") for p in found), f"{bucket} uses its own art"
    assert sum(counts.values()) >= 100, f"pool should have about 100 characters: {counts}"


def test_each_character_lives_in_one_mood_bucket_only():
    seen: dict[str, str] = {}
    for bucket in rc.BUCKETS:
        for path in rc.assets(bucket):
            name = path.stem.split("_", 1)[1]
            assert name not in seen, f"{name} is in both {seen[name]} and {bucket}"
            seen[name] = bucket
    assert len(seen) >= 100
    # Known example: Nami smiles, so her card can only appear on a win.
    assert "nami" in {p.stem.split("_", 1)[1] for p in rc.assets("win")}
    assert "nami" not in {p.stem.split("_", 1)[1] for p in rc.assets("loss") + rc.assets("bigloss")}
