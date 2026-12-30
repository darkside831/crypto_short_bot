from crypto_short_bot.paper_broker import PaperBroker
from crypto_short_bot.risk import RiskManager
from crypto_short_bot.trailing_stop import calculate_realized_net_pnl


CONFIG = {
    "starting_active_capital": 8.0,
    "maximum_active_capital": 10.0,
    "saved_profits": 0.0,
    "daily_loss_limit_pct": 10.0,
    "losing_streak_pause_seconds": 1800,
}


def test_complete_paper_short_lifecycle(tmp_path):
    broker = PaperBroker(tmp_path / "paper-lifecycle.db")
    risk = RiskManager(CONFIG, tmp_path / "capital.db")

    position = broker.open_short(
        "BTC/USDT:USDT",
        100.0,
        8.0,
        5,
        5.0,
    )
    assert position["size"] == 0.4
    assert position["emergency_stop_price"] == 101.0

    position, should_close = broker.update(99.0, 5.0, 0.6)
    assert position["trailing_active"] == 1
    assert position["trailing_stop_price"] == 99.594
    assert not should_close

    position, should_close = broker.update(98.0, 5.0, 0.6)
    assert position["lowest_price"] == 98.0
    assert position["trailing_stop_price"] == 98.588
    assert not should_close

    position, should_close = broker.update(98.588, 5.0, 0.6)
    assert should_close

    closed = broker.close_position()
    pnl = calculate_realized_net_pnl(
        margin=closed["margin"],
        entry_price=closed["entry_price"],
        exit_price=closed["current_price"],
        leverage=closed["leverage"],
        entry_fee=0.02,
        exit_fee=0.02,
        funding_paid=0.01,
        slippage=0.01,
    )
    risk.record_closed_trade(pnl)

    assert broker.get_position() is None
    assert round(pnl, 4) == 0.5048
    assert round(risk.active_capital, 4) == 8.2524
    assert round(risk.saved_profits, 4) == 0.2524


def test_paper_restart_recovers_position(tmp_path):
    database = tmp_path / "restart.db"
    first = PaperBroker(database)
    first.open_short("BTC/USDT:USDT", 100.0, 8.0, 5, 5.0)
    first.update(99.0, 5.0, 0.6)

    restored = PaperBroker(database)
    position = restored.get_position()
    assert position["symbol"] == "BTC/USDT:USDT"
    assert position["trailing_active"] == 1
    assert position["trailing_stop_price"] == 99.594


def test_emergency_stop_closes_before_trailing_recovery(tmp_path):
    broker = PaperBroker(tmp_path / "emergency.db")
    broker.open_short("BTC/USDT:USDT", 100.0, 8.0, 5, 5.0)
    position, should_close = broker.update(101.0, 5.0, 0.6)
    assert should_close
    assert position["current_price"] == 101.0
