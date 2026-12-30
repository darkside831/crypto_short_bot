from concurrent.futures import ThreadPoolExecutor

from crypto_short_bot.history import TradeHistory


def test_statistics_can_be_read_from_dashboard_fragment_thread(tmp_path):
    history = TradeHistory(tmp_path / "history.db")
    with ThreadPoolExecutor(max_workers=1) as executor:
        stats = executor.submit(history.statistics).result()

    assert stats["total_trades"] == 0


def test_known_fees_are_counted_when_funding_is_unknown(tmp_path):
    history = TradeHistory(tmp_path / "incomplete-expenses.db")
    history.record(
        "BTC/USDT:USDT",
        -0.2,
        100,
        101,
        estimated_entry_fee=0.04,
        estimated_exit_fee=0.0404,
        estimated_slippage=0.0505,
        estimated_funding=None,
        estimated_expenses=None,
        expense_source="fee and slippage estimates",
        funding_source="unavailable",
    )

    stats = history.statistics()
    assert stats["total_fees"] == 0.0804
    assert stats["fee_estimate_trades"] == 1
    assert stats["expense_complete_trades"] == 0
    assert stats["expense_unknown_trades"] == 1


def test_missing_legacy_gross_pnl_is_not_inferred_from_net(tmp_path):
    history = TradeHistory(tmp_path / "legacy-gross.db")
    history.record("BTC/USDT:USDT", -0.5, 100, 101)

    stats = history.statistics()
    assert stats["gross_pnl"] == 0
    assert stats["gross_complete_trades"] == 0
    assert stats["gross_unknown_trades"] == 1
    assert stats["profit_factor"] == 0
    assert stats["gross_profit_factor"] is None


def test_profit_factor_uses_net_pnl_and_keeps_gross_factor_separate(tmp_path):
    history = TradeHistory(tmp_path / "net-profit-factor.db")
    history.record(
        "BTC/USDT:USDT",
        0.2,
        100,
        99,
        gross_pnl=0.5,
    )
    history.record(
        "ETH/USDT:USDT",
        -0.5,
        100,
        101,
        gross_pnl=-0.1,
    )

    stats = history.statistics()

    assert stats["net_profit"] == 0.2
    assert stats["net_loss"] == 0.5
    assert stats["profit_factor"] == 0.4
    assert stats["gross_profit_factor"] == 5.0


def test_unknown_funding_trade_preserves_unknown_net_pnl(tmp_path):
    history = TradeHistory(tmp_path / "unknown-funding.db")
    history.record(
        "BTC/USDT:USDT",
        None,
        100,
        99,
        gross_pnl=0.4,
        estimated_entry_fee=0.04,
        estimated_exit_fee=0.0396,
        estimated_slippage=0.0398,
        estimated_funding=None,
        estimated_expenses=None,
        funding_status="INCOMPLETE",
        funding_missing_settlement_count=2,
    )

    trade = history.recent()[0]
    stats = history.statistics()

    assert trade["net_pnl"] is None
    assert trade["funding_status"] == "INCOMPLETE"
    assert trade["funding_missing_settlement_count"] == 2
    assert stats["total_trades"] == 1
    assert stats["net_pnl"] == 0
