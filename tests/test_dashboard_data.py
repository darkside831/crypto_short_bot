import sqlite3

import pandas as pd

from crypto_short_bot.dashboard_data import (
    available_candles,
    candle_data,
    portfolio_signal_counts,
    realized_pnl_curve,
    rejection_reasons,
)


def test_realized_pnl_curve_preserves_finalized_only(tmp_path):
    path = tmp_path / "trades.db"
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE trades "
            "(closed_at TEXT, net_pnl REAL)"
        )
        connection.execute(
            "INSERT INTO trades VALUES "
            "('2026-01-01T00:00:00+00:00', 1.25),"
            "('2026-01-02T00:00:00+00:00', NULL),"
            "('2026-01-03T00:00:00+00:00', -0.25)"
        )

    curve = realized_pnl_curve(path)

    assert curve["cumulative_pnl"].tolist() == [0.0, 1.25, 1.0]
    assert curve["closed_at"].notna().sum() == 2


def test_candle_data_filters_symbol_and_timeframe(tmp_path):
    path = tmp_path / "candles.db"
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE historical_ohlcv "
            "(symbol TEXT,timeframe TEXT,timestamp INTEGER,"
            "open REAL,high REAL,low REAL,close REAL,volume REAL)"
        )
        connection.executemany(
            "INSERT INTO historical_ohlcv VALUES (?,?,?,?,?,?,?,?)",
            [
                ("BTC/USDT:USDT", "15m", 1_700_000_000_000,
                 100, 105, 95, 102, 10),
                ("ETH/USDT:USDT", "15m", 1_700_000_000_000,
                 200, 205, 195, 202, 20),
                ("BTC/USDT:USDT", "5m", 1_700_000_000_000,
                 100, 101, 99, 100.5, 5),
            ],
        )

    frame = candle_data(path, "BTC/USDT:USDT", "15m")
    symbols = available_candles(path, "15m")

    assert frame["close"].tolist() == [102.0]
    assert frame["volume"].tolist() == [10.0]
    assert symbols == ["BTC/USDT:USDT", "ETH/USDT:USDT"]


def test_signal_counts_and_rejection_reasons_are_from_database(tmp_path):
    path = tmp_path / "signals.db"
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE forward_observations "
            "(qualified INTEGER,reasons TEXT)"
        )
        connection.executemany(
            "INSERT INTO forward_observations VALUES (?,?)",
            [
                (1, '["candidate qualified"]'),
                (0, '["candidate score below entry threshold"]'),
                (0, '["candidate score below entry threshold"]'),
            ],
        )
        connection.execute(
            "CREATE TABLE forward_scan_decisions "
            "(entries_approved INTEGER)"
        )
        connection.execute(
            "INSERT INTO forward_scan_decisions VALUES (1)"
        )

    counts = portfolio_signal_counts(path)
    reasons = rejection_reasons(path, "forward_observations")

    assert counts == {
        "detected": 3,
        "qualified": 1,
        "accepted": 1,
        "rejected": 2,
    }
    assert reasons.to_dict("records") == [{
        "reason": "candidate score below entry threshold",
        "count": 2,
    }]
