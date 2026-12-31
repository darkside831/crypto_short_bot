from pathlib import Path

from crypto_short_bot.exchange import ExchangeClient
from crypto_short_bot.funding_reconciliation import reconcile_pending_funding
from crypto_short_bot.history import TradeHistory
from crypto_short_bot.risk import RiskManager


CONFIG = {
    "starting_active_capital": 8.0,
    "maximum_active_capital": 10.0,
    "saved_profits": 0.0,
    "daily_loss_limit_pct": 10.0,
    "losing_streak_pause_seconds": 1800,
    "paper_trading": True,
    "live_trading_enabled": False,
}


def _provisional_trade(path: Path, trade_id: str, known_pnl: float) -> TradeHistory:
    history = TradeHistory(path)
    history.record(
        "CORE/USDT:USDT",
        None,
        100.0,
        99.0,
        fees=0.04,
        slippage=0.01,
        trade_id=trade_id,
        entry_at="2026-01-01T00:00:00+00:00",
        closed_at="2026-01-01T01:00:00+00:00",
        position_size=0.4,
        leverage=5.0,
        gross_pnl=known_pnl,
        estimated_entry_fee=0.02,
        estimated_exit_fee=0.02,
        estimated_slippage=0.01,
        estimated_funding=None,
        estimated_expenses=None,
        known_trading_pnl=known_pnl,
        funding_status="INCOMPLETE",
        accounting_status="PROVISIONAL_FUNDING_UNKNOWN",
    )
    risk = RiskManager(CONFIG, path)
    rowid = history.connection.execute(
        "SELECT rowid FROM trades WHERE trade_id=?",
        (trade_id,),
    ).fetchone()[0]
    risk.record_provisional_closed_trade(
        known_pnl,
        event_id=trade_id,
        history_rowid=rowid,
        closed_at="2026-01-01T01:00:00+00:00",
    )
    risk.connection.close()
    return history


class FundingExchange:
    def __init__(self, amount):
        self.amount = amount
        self.calls = 0

    def estimate_paper_funding(self, *_args):
        self.calls += 1
        if self.amount is None:
            return {
                "amount": None,
                "status": "INCOMPLETE",
                "source": "incomplete public funding-rate history",
                "coverage": {},
            }
        return {
            "amount": self.amount,
            "status": "ESTIMATED",
            "source": "complete public funding-rate history",
            "coverage": {"settlement_count": 1, "missing_count": 0},
        }


def test_missing_funding_stays_provisional_and_is_retry_recorded(tmp_path):
    path = tmp_path / "missing.db"
    history = _provisional_trade(path, "missing-trade", 0.45)
    history.connection.close()
    exchange = FundingExchange(None)

    result = reconcile_pending_funding([path], exchange, config=CONFIG)

    assert result[0]["status"] == "INCOMPLETE"
    restored = TradeHistory(path)
    row = restored.recent(limit=1)[0]
    state = restored.funding_reconciliation_state("missing-trade")
    assert row["net_pnl"] is None
    assert row["accounting_status"] == "PROVISIONAL_FUNDING_UNKNOWN"
    assert state["attempt_count"] == 1
    assert state["status"] == "INCOMPLETE"
    restored.connection.close()


def test_recovered_funding_finalizes_once_and_is_idempotent(tmp_path):
    path = tmp_path / "recover.db"
    history = _provisional_trade(path, "recover-trade", 0.45)
    history.connection.close()
    exchange = FundingExchange(-0.01)

    first = reconcile_pending_funding([path], exchange, config=CONFIG)
    second = reconcile_pending_funding([path], exchange, config=CONFIG)

    assert first[0]["status"] == "VERIFIED"
    assert exchange.calls == 1
    restored = TradeHistory(path)
    row = restored.recent(limit=1)[0]
    risk = RiskManager(CONFIG, path)
    state = restored.funding_reconciliation_state("recover-trade")
    assert row["net_pnl"] == 0.46
    assert row["funding_adjustment"] == -0.01
    assert row["accounting_status"] == "FINAL_NET"
    assert state["status"] == "VERIFIED"
    assert risk.active_capital == 8.23
    risk.connection.close()
    restored.connection.close()
    assert second == []
    assert exchange.calls == 1
