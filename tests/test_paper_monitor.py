import pytest

from crypto_short_bot.history import TradeHistory
from crypto_short_bot.paper_broker import PaperBroker
from crypto_short_bot.paper_monitor import PaperPositionMonitor, estimate_paper_costs
from crypto_short_bot.risk import RiskManager
from crypto_short_bot.runtime_state import RuntimeState


CONFIG = {
    "starting_active_capital": 8.0,
    "maximum_active_capital": 10.0,
    "saved_profits": 0.0,
    "daily_loss_limit_pct": 10.0,
    "losing_streak_pause_seconds": 1800,
    "trailing_activation_gross_roi_pct": 5.0,
    "trailing_distance_pct": 0.6,
    "position_monitor_interval_seconds": 2,
    "paper_execution_delay_seconds": 1.0,
    "paper_taker_fee_rate": 0.0005,
    "paper_slippage_bps": 5.0,
}


class FakeExchange:
    def __init__(self, prices):
        self.prices = iter(prices)
        self.exchange = self

    def fetch_ticker(self, symbol):
        return {"last": next(self.prices)}

    def market(self, symbol):
        return {"taker": 0.001}

    def estimate_paper_funding(
        self,
        symbol,
        entry_at,
        exit_at,
        notional,
    ):
        return {"amount": 0.01, "source": "mock estimate"}


def test_monitor_uses_delayed_observed_price_and_records_costs(tmp_path):
    database = tmp_path / "monitor.db"
    history = TradeHistory(database)
    risk = RiskManager(CONFIG, database)
    broker = PaperBroker(database)
    runtime = RuntimeState(database)
    broker.open_short(
        "BTC/USDT:USDT",
        100.0,
        8.0,
        5,
        5.0,
        entry_score=82.0,
        entry_signals={"trend": "bearish"},
        entry_fee_rate=0.001,
        entry_slippage_bps=5.0,
    )
    monitor = PaperPositionMonitor(
        CONFIG,
        FakeExchange([99.0, 99.7, 100.2]),
        broker,
        history,
        risk,
        runtime,
        sleep=lambda _seconds: None,
    )

    assert not monitor.monitor_once()
    assert monitor.monitor_once()

    assert broker.get_position() is None
    trade = history.recent()[0]
    assert trade["exit_reason"] == "trailing_stop"
    assert trade["stop_triggered_at"]
    assert trade["stop_trigger_price"] == 99.594
    assert trade["observed_exit_price"] == 100.2
    assert trade["entry_score"] == 82.0
    assert trade["entry_signals"] == {"trend": "bearish"}
    assert trade["max_favorable_excursion"] == 0.4
    assert trade["max_adverse_excursion"] == pytest.approx(-0.08)
    assert round(trade["estimated_entry_fee"], 6) == 0.04
    assert round(trade["estimated_exit_fee"], 6) == 0.04008
    assert round(trade["estimated_slippage"], 6) == 0.04004
    assert round(trade["estimated_funding"], 6) == 0.01
    assert round(trade["net_pnl"], 6) == -0.21012
    assert risk.daily_realized_pnl == trade["net_pnl"]


def test_pending_stop_and_history_recover_without_duplicate_close(tmp_path):
    database = tmp_path / "monitor-recovery.db"
    history = TradeHistory(database)
    risk = RiskManager(CONFIG, database)
    broker = PaperBroker(database)
    runtime = RuntimeState(database)
    position = broker.open_short("BTC/USDT:USDT", 100, 8, 5, 5)
    broker.update_with_decision(99.0, 5, 0.6)
    pending, reason, trigger = broker.update_with_decision(99.7, 5, 0.6)
    assert reason == "trailing_stop"

    restored = PaperBroker(database)
    assert restored.get_position()["pending_exit_reason"] == "trailing_stop"
    history.record(
        "BTC/USDT:USDT",
        -0.1,
        100,
        100.1,
        trade_id=position["position_id"],
    )
    monitor = PaperPositionMonitor(
        CONFIG,
        FakeExchange([100.1]),
        restored,
        history,
        risk,
        runtime,
        sleep=lambda _seconds: None,
    )

    assert monitor.monitor_once()
    assert restored.get_position() is None
    assert history.statistics()["total_trades"] == 1
    assert risk.daily_realized_pnl == -0.1


def test_unknown_funding_is_not_reported_as_complete_expenses():
    costs = estimate_paper_costs(
        size=0.4,
        entry_price=100,
        exit_price=99,
        margin=8,
        leverage=5,
        fee_rate=0.001,
        slippage_bps=5,
        funding_paid=None,
    )

    assert costs["gross_pnl"] == 0.4
    assert costs["estimated_expenses"] is None
    assert costs["funding_complete"] is False


def test_price_disconnect_preserves_active_position_and_does_not_record_fill(tmp_path):
    class OfflineExchange(FakeExchange):
        def fetch_ticker(self, _symbol):
            raise TimeoutError("BingX endpoint offline")

    database = tmp_path / "offline-position.db"
    history = TradeHistory(database)
    risk = RiskManager(CONFIG, database)
    broker = PaperBroker(database)
    runtime = RuntimeState(database)
    broker.open_short("BTC/USDT:USDT", 100.0, 8.0, 5, 5.0)
    monitor = PaperPositionMonitor(
        CONFIG,
        OfflineExchange([]),
        broker,
        history,
        risk,
        runtime,
    )

    with pytest.raises(TimeoutError):
        monitor.monitor_once()

    assert broker.get_position()["symbol"] == "BTC/USDT:USDT"
    assert history.statistics()["total_trades"] == 0
