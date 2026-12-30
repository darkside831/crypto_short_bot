from crypto_short_bot.paper_broker import PaperBroker


def test_paper_short_activation_and_close(tmp_path):
    broker = PaperBroker(tmp_path / "paper.db")
    position = broker.open_short(
        "TEST/USDT:USDT",
        100.0,
        8.0,
        5,
        5.0,
    )
    assert position["size"] == 0.4

    position, should_close = broker.update(99.0, 5.0, 0.6)
    assert position["trailing_active"] == 1
    assert position["trailing_stop_price"] == 99.594
    assert not should_close

    position, should_close = broker.update(99.594, 5.0, 0.6)
    assert should_close


def test_only_one_paper_position(tmp_path):
    broker = PaperBroker(tmp_path / "paper.db")
    broker.open_short("A/USDT:USDT", 100.0, 8.0, 5, 5.0)
    try:
        broker.open_short("B/USDT:USDT", 100.0, 8.0, 5, 5.0)
    except RuntimeError as exc:
        assert "already open" in str(exc)
    else:
        raise AssertionError("duplicate paper position was allowed")
