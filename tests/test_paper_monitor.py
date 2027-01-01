import sqlite3

import pytest

from crypto_short_bot.history import TradeHistory
from crypto_short_bot.paper_broker import PaperBroker
from crypto_short_bot.paper_monitor import PaperPositionMonitor, estimate_paper_costs
from crypto_short_bot.exchange import MarketSymbolUnavailable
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
    def __init__(self, prices, funding_amount=0.01):
        self.prices = iter(prices)
        self.exchange = self
        self.funding_amount = funding_amount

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
        return {
            "amount": self.funding_amount,
            "status": (
                "UNAVAILABLE"
                if self.funding_amount is None
                else "NOT_APPLICABLE"
                if self.funding_amount == 0
                else "ESTIMATED"
            ),
            "source": "mock funding response",
            "coverage": {"settlement_count": 1, "missing_count": 0},
        }


def test_monitor_archives_unavailable_symbol_without_blocking_paper_entries(tmp_path):
    database = tmp_path / "unavailable-reconcile.db"
    history = TradeHistory(database)
    risk = RiskManager(CONFIG, database)
    broker = PaperBroker(database)
    runtime = RuntimeState(database)
    position = broker.open_short("DELISTED/USDT:USDT", 100.0, 8.0, 5, 5.0)
    broker.update_with_decision(100.2, 5.0, 0.6)
    monitor = PaperPositionMonitor(
        CONFIG,
        FakeExchange([]),
        broker,
        history,
        risk,
        runtime,
    )

    assert monitor.reconcile_unavailable_position(
        MarketSymbolUnavailable("symbol is absent from fresh market list")
    )

    assert broker.get_position() is None
    assert history.recent() == []
    reconciliation = broker.connection.execute(
        "SELECT position_id,symbol,entry_price,last_observed_price,reason,"
        "accounting_status,position_json "
        "FROM paper_position_reconciliations"
    ).fetchone()
    assert reconciliation[:5] == (
        position["position_id"],
        "DELISTED/USDT:USDT",
        100.0,
        100.2,
        "MarketSymbolUnavailable: symbol is absent from fresh market list",
    )
    assert reconciliation[5] == "UNRESOLVED_MARKET_UNAVAILABLE"
    assert '"entry_price": 100.0' in reconciliation[6]
    assert risk.active_capital == pytest.approx(8.0)
    assert risk.daily_realized_pnl == 0.0
    assert risk.can_enter() == (True, "")


def test_monitor_run_survives_database_error_while_checking_position(tmp_path):
    database = tmp_path / "monitor-retry.db"
    history = TradeHistory(database)
    risk = RiskManager(CONFIG, database)
    runtime = RuntimeState(database)

    class FlakyBroker:
        calls = 0

        def get_position(self):
            self.calls += 1
            if self.calls == 1:
                raise sqlite3.OperationalError("database is locked")
            return None

    class NoWaitEvent:
        def is_set(self):
            return False

        def wait(self, _interval):
            return False

    broker = FlakyBroker()
    monitor = PaperPositionMonitor(
        CONFIG,
        FakeExchange([]),
        broker,
        history,
        risk,
        runtime,
        stop_event=NoWaitEvent(),
    )
    monitor.run()

    assert broker.calls == 2
    assert runtime.recent_execution_errors()


def test_monitor_unavailable_price_preserves_position_and_does_not_mark_bot_error(
    tmp_path,
):
    database = tmp_path / "unavailable-monitor.db"
    history = TradeHistory(database)
    risk = RiskManager(CONFIG, database)
    broker = PaperBroker(database)
    runtime = RuntimeState(database)
    broker.open_short("DELISTED/USDT:USDT", 100.0, 8.0, 5, 5.0)

    class UnavailableExchange:
        exchange = None

        def fetch_ticker(self, _symbol):
            raise RuntimeError("symbol unavailable in BingX ticker response")

    monitor = PaperPositionMonitor(
        CONFIG,
        UnavailableExchange(),
        broker,
        history,
        risk,
        runtime,
        sleep=lambda _seconds: None,
    )

    try:
        monitor.monitor_once()
    except Exception as exc:
        runtime.set_status("running")
        runtime.update_status(
            "running",
            "paper",
            "Fresh protective monitor price unavailable; open paper position preserved",
            f"{type(exc).__name__}: {exc}",
        )

    assert broker.get_position()["symbol"] == "DELISTED/USDT:USDT"
    assert runtime.get_status() == "running"
    assert runtime.dashboard_status()["bot_status"] == "running"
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


def test_confirmed_zero_funding_is_finalized_not_left_unresolved(tmp_path):
    database = tmp_path / "confirmed-zero-funding.db"
    history = TradeHistory(database)
    risk = RiskManager(CONFIG, database)
    broker = PaperBroker(database)
    runtime = RuntimeState(database)
    broker.open_short("BTC/USDT:USDT", 100.0, 8.0, 5, 5.0)
    monitor = PaperPositionMonitor(
        CONFIG,
        FakeExchange([99.0, 99.7, 100.2], funding_amount=0.0),
        broker,
        history,
        risk,
        runtime,
        sleep=lambda _seconds: None,
    )

    assert not monitor.monitor_once()
    assert monitor.monitor_once()
    trade = history.recent()[0]

    assert trade["estimated_funding"] == 0.0
    assert trade["funding_status"] == "NOT_APPLICABLE"
    assert trade["net_pnl"] is not None
    assert trade["accounting_status"] == "FINAL_NET"
    assert risk.daily_realized_pnl == pytest.approx(trade["net_pnl"])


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
    assert costs["net_pnl"] is None
    assert costs["net_roi_pct"] is None


@pytest.mark.parametrize(
    ("funding_paid", "expected_net_pnl"),
    [(0.01, 0.2706), (-0.01, 0.2906)],
)
def test_funding_payment_sign_changes_net_pnl(funding_paid, expected_net_pnl):
    costs = estimate_paper_costs(
        size=0.4,
        entry_price=100,
        exit_price=99,
        margin=8,
        leverage=5,
        fee_rate=0.001,
        slippage_bps=5,
        funding_paid=funding_paid,
    )

    assert costs["net_pnl"] == pytest.approx(expected_net_pnl)


def test_closed_losing_trade_with_unknown_funding_applies_known_loss_and_blocks_entries(tmp_path):
    database = tmp_path / "provisional-loss.db"
    history = TradeHistory(database)
    risk = RiskManager(CONFIG, database)
    broker = PaperBroker(database)
    runtime = RuntimeState(database)
    broker.open_short("BTC/USDT:USDT", 100.0, 8.0, 5, 5.0)
    monitor = PaperPositionMonitor(
        CONFIG,
        FakeExchange([99.0, 99.7, 100.2], funding_amount=None),
        broker,
        history,
        risk,
        runtime,
        sleep=lambda _seconds: None,
    )

    assert not monitor.monitor_once()
    assert monitor.monitor_once()
    trade = history.recent()[0]
    known_pnl = (
        trade["gross_pnl"]
        - trade["estimated_entry_fee"]
        - trade["estimated_exit_fee"]
        - trade["estimated_slippage"]
    )

    assert trade["net_pnl"] is None
    assert trade["known_trading_pnl"] == pytest.approx(known_pnl)
    assert known_pnl < 0
    assert trade["funding_adjustment"] is None
    assert trade["accounting_status"] == "PROVISIONAL_FUNDING_UNKNOWN"
    assert risk.active_capital == pytest.approx(8.0 + known_pnl)
    assert risk.saved_profits == 0
    assert risk.consecutive_losses == 1
    allowed, reason = risk.can_enter()
    assert not allowed
    assert "provisional P&L" in reason


def test_closed_winning_trade_with_unknown_funding_is_not_allocated_or_loss_reset(tmp_path):
    database = tmp_path / "provisional-win.db"
    history = TradeHistory(database)
    risk = RiskManager({**CONFIG, "daily_loss_limit_pct": 100}, database)
    risk.record_closed_trade(-0.2)
    broker = PaperBroker(database)
    runtime = RuntimeState(database)
    broker.open_short("BTC/USDT:USDT", 100.0, 8.0, 5, 5.0)
    monitor = PaperPositionMonitor(
        CONFIG,
        FakeExchange([95.0, 95.58, 95.58], funding_amount=None),
        broker,
        history,
        risk,
        runtime,
        sleep=lambda _seconds: None,
    )

    assert not monitor.monitor_once()
    assert monitor.monitor_once()
    trade = history.recent()[0]

    assert trade["net_pnl"] is None
    assert trade["known_trading_pnl"] > 0
    assert risk.active_capital == pytest.approx(7.8)
    assert risk.saved_profits == 0
    assert risk.consecutive_losses == 1
    assert not risk.can_enter()[0]


def test_provisional_accounting_survives_restart_without_duplicate_debit(tmp_path):
    database = tmp_path / "provisional-restart.db"
    history = TradeHistory(database)
    risk = RiskManager(CONFIG, database)
    history_rowid = history.record(
        "BTC/USDT:USDT",
        None,
        100,
        101,
        gross_pnl=-0.4,
        estimated_entry_fee=0.02,
        estimated_exit_fee=0.02,
        estimated_slippage=0.01,
        known_trading_pnl=-0.45,
        funding_adjustment=None,
        funding_status="UNAVAILABLE",
        accounting_status="PROVISIONAL_FUNDING_UNKNOWN",
        closed_at="2026-12-30T12:00:00+00:00",
    )
    risk.record_provisional_closed_trade(
        -0.45,
        event_id="unresolved-trade",
        history_rowid=history_rowid,
        closed_at="2026-12-30T12:00:00+00:00",
    )
    balance_after_first_apply = risk.active_capital
    risk.connection.close()

    restored = RiskManager(CONFIG, database)

    assert restored.active_capital == pytest.approx(balance_after_first_apply)
    assert restored.consecutive_losses == 1
    assert restored.status()["unresolved_accounting_trades"] == 1
    assert not restored.can_enter()[0]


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
