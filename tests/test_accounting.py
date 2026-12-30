import sqlite3

import pytest

from crypto_short_bot.accounting import reconcile_paper_account
from crypto_short_bot.history import TradeHistory


def _account_db(path, trades, *, active, saved):
    history = TradeHistory(path)
    for trade in trades:
        history.record(**trade)
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE capital_state "
            "(id INTEGER PRIMARY KEY, active_capital REAL, saved_profits REAL)"
        )
        connection.execute(
            "INSERT INTO capital_state VALUES (1, ?, ?)",
            (active, saved),
        )
        connection.execute(
            "CREATE TABLE risk_events "
            "(event_id TEXT, history_rowid INTEGER, capital_applied INTEGER)"
        )
        for rowid, trade in enumerate(trades, start=1):
            connection.execute(
                "INSERT INTO risk_events VALUES (?, ?, 1)",
                (trade.get("trade_id"), rowid),
            )
    return history


def _trade(trade_id, net, gross, expense=0.0):
    return {
        "symbol": "BTC/USDT:USDT",
        "net_pnl": net,
        "entry": 100.0,
        "exit_price": 99.0,
        "trade_id": trade_id,
        "closed_at": f"2026-01-01T00:00:0{trade_id[-1]}+00:00",
        "gross_pnl": gross,
        "estimated_entry_fee": expense / 2,
        "estimated_exit_fee": expense / 2,
        "estimated_slippage": 0.0,
        "estimated_funding": 0.0,
        "estimated_expenses": expense,
    }


def test_reconstructs_allocations_position_equity_read_only(tmp_path):
    path = tmp_path / "paper.db"
    trades = [
        _trade("trade-1", 10.0, 10.0),
        _trade("trade-2", -2.0, -2.0),
    ]
    _account_db(path, trades, active=103.0, saved=5.0)
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE paper_position "
            "(symbol TEXT, entry_price REAL, current_price REAL, size REAL, "
            "margin REAL, leverage INTEGER, entry_at TEXT)"
        )
        connection.execute(
            "INSERT INTO paper_position VALUES ('BTC/USDT:USDT', 100, 98, 1, 10, 5, 'now')"
        )

    before = path.read_bytes()
    result = reconcile_paper_account(
        path,
        starting_capital=100.0,
        maximum_active_capital=200.0,
        dashboard_balance=103.0,
    )
    summary = result["summary"]

    assert result["status"] == "INCOMPLETE DATA"
    assert summary["expected_active_capital_before_margin"] == 103.0
    assert summary["reinvested_profits_reconstructed"] == 5.0
    assert summary["saved_profits_reconstructed"] == 5.0
    assert summary["profit_allocation_matches_database"] is True
    assert summary["reserved_margin_open_positions"] == 10.0
    assert summary["expected_available_paper_balance"] == 93.0
    assert summary["unrealized_gross_pnl"] == 2.0
    assert summary["expected_total_paper_equity_including_saved_profits"] == 110.0
    assert summary["expected_active_balance_discrepancy_recorded_minus_expected"] == 0.0
    assert path.read_bytes() == before


def test_reports_legacy_cost_gaps_without_inventing_them(tmp_path):
    path = tmp_path / "legacy.db"
    legacy = {
        "symbol": "ETH/USDT:USDT",
        "net_pnl": -1.0,
        "entry": 100.0,
        "exit_price": 101.0,
        "closed_at": "2026-01-01T00:00:00+00:00",
    }
    _account_db(path, [legacy], active=99.0, saved=0.0)

    result = reconcile_paper_account(
        path,
        starting_capital=100.0,
        maximum_active_capital=200.0,
    )

    assert result["status"] == "INCOMPLETE DATA"
    assert result["per_trade"][0]["gross_realized_pnl"] is None
    assert result["per_trade"][0]["estimated_entry_fee"] is None
    assert result["summary"]["incomplete_cost_breakdown_trade_count"] == 1
    assert result["summary"]["starting_capital_persisted_in_ledger"] is False


def test_marks_recorded_balance_mismatch_red(tmp_path):
    path = tmp_path / "mismatch.db"
    trades = [_trade("trade-1", -1.0, -1.0)]
    _account_db(path, trades, active=101.0, saved=0.0)

    result = reconcile_paper_account(
        path,
        starting_capital=100.0,
        maximum_active_capital=200.0,
    )

    assert result["status"] == "ACCOUNTING MISMATCH"
    assert (
        result["summary"][
            "expected_active_balance_discrepancy_recorded_minus_expected"
        ]
        == 2.0
    )


def test_provisional_trade_applies_known_losses_but_not_wins_or_profit_allocation(tmp_path):
    path = tmp_path / "provisional-account.db"
    trades = [
        {
            "symbol": "BTC/USDT:USDT",
            "net_pnl": None,
            "entry": 100.0,
            "exit_price": 101.0,
            "trade_id": "unresolved-loss",
            "closed_at": "2026-01-01T00:00:01+00:00",
            "gross_pnl": -0.5,
            "estimated_entry_fee": 0.02,
            "estimated_exit_fee": 0.02,
            "estimated_slippage": 0.01,
            "estimated_funding": None,
            "estimated_expenses": None,
            "known_trading_pnl": -0.55,
            "funding_adjustment": None,
            "funding_status": "UNAVAILABLE",
            "accounting_status": "PROVISIONAL_FUNDING_UNKNOWN",
        },
        {
            "symbol": "ETH/USDT:USDT",
            "net_pnl": None,
            "entry": 100.0,
            "exit_price": 99.0,
            "trade_id": "unresolved-win",
            "closed_at": "2026-01-01T00:00:02+00:00",
            "gross_pnl": 0.5,
            "estimated_entry_fee": 0.02,
            "estimated_exit_fee": 0.02,
            "estimated_slippage": 0.01,
            "estimated_funding": None,
            "estimated_expenses": None,
            "known_trading_pnl": 0.45,
            "funding_adjustment": None,
            "funding_status": "INCOMPLETE",
            "accounting_status": "PROVISIONAL_FUNDING_UNKNOWN",
        },
    ]
    _account_db(path, trades, active=99.45, saved=0.0)

    report = reconcile_paper_account(
        path,
        starting_capital=100.0,
        maximum_active_capital=200.0,
    )

    assert report["status"] == "INCOMPLETE DATA"
    assert report["summary"]["provisional_accounting_trade_count"] == 2
    assert report["summary"]["provisional_known_trading_pnl_total"] == pytest.approx(-0.1)
    assert report["summary"]["provisional_losses_applied_to_active_capital"] == pytest.approx(-0.55)
    assert report["summary"]["expected_active_capital_before_margin"] == pytest.approx(99.45)
    assert report["summary"]["final_net_pnl_complete"] is False
    assert report["summary"]["profit_allocation_matches_database"] is True
