from __future__ import annotations

import os
import sqlite3
import time

from crypto_short_bot import research_strategy_engine as engine_module
from crypto_short_bot import research_portfolio as portfolio_module
from crypto_short_bot.research_portfolio import ResearchPortfolio
from crypto_short_bot.research_portfolio import utc_timestamp_display
from crypto_short_bot.research_strategies import (
    STRATEGY_E,
    STRATEGY_F,
    STRATEGY_G,
)


SYMBOLS = (
    "BTC/USDT:USDT",
    "ETH/USDT:USDT",
    "SOL/USDT:USDT",
    "XRP/USDT:USDT",
    "SUI/USDT:USDT",
)


class FakeMarket:
    def __init__(self):
        self.price = 10_000.0
        self.order_submissions = 0

    def fetch_tickers(self):
        stamp = int(time.time() * 1000)
        return {
            symbol: {
                "bid": self.price - 1,
                "ask": self.price + 1,
                "last": self.price,
                "timestamp": stamp,
                "quoteVolume": 20_000_000,
            }
            for symbol in SYMBOLS
        }

    def fetch_ohlcv(self, symbol, timeframe="5m", limit=100):
        interval = 5 * 60_000 if timeframe == "5m" else 15 * 60_000
        current = int(time.time() * 1000) // interval * interval
        return [
            [
                current - (limit - index + 1) * interval,
                self.price,
                self.price + 2,
                self.price - 2,
                self.price,
                100 + index,
            ]
            for index in range(limit)
        ]

    @staticmethod
    def market(_symbol):
        return {"taker": 0.0005}

    @staticmethod
    def estimate_paper_funding(_symbol, _entry, _exit, _notional):
        return {"amount": None, "source": "not available in test fixture"}


def _historical_database(path):
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE historical_ohlcv "
            "(symbol TEXT NOT NULL,timeframe TEXT NOT NULL,timestamp INTEGER NOT NULL,"
            "open REAL NOT NULL,high REAL NOT NULL,low REAL NOT NULL,"
            "close REAL NOT NULL,volume REAL NOT NULL,"
            "PRIMARY KEY(symbol,timeframe,timestamp))"
        )


def _qualified_trend(candles, **_kwargs):
    symbol_price = float(candles[-1][4])
    qualified = symbol_price >= 10_000
    conditions = {
        "4h_direction": 1,
        "6h_direction": 1,
        "4h_atr": 20.0,
        "4h_trend_strength_atr": 1.0,
        "6h_trend_strength_atr": 1.0,
    }
    return {
        "direction": "LONG" if qualified else None,
        "qualified": qualified,
        "reasons": ["test qualified trend"] if qualified else ["no test signal"],
        "conditions": conditions,
    }


def _no_signal(*_args, **_kwargs):
    return {
        "direction": None,
        "qualified": False,
        "reasons": ["no test signal"],
        "conditions": {},
    }


def test_research_timestamp_normalizes_utc_and_does_not_shift_instant():
    display = utc_timestamp_display("2026-12-31T06:04:27.372844+00:00")

    assert display["utc"] == "2026-12-31T06:04:27Z"
    assert display["local"].startswith("2026-12-31")


def test_naive_research_timestamp_is_treated_as_utc():
    display = utc_timestamp_display("2026-12-31 06:04:27")

    assert display["utc"] == "2026-12-31T06:04:27Z"


def test_research_suite_opens_and_closes_paper_position_on_stop(
    tmp_path, monkeypatch
):
    database = tmp_path / "market.db"
    _historical_database(database)
    paths = {
        STRATEGY_E: tmp_path / "e.db",
        STRATEGY_F: tmp_path / "f.db",
        STRATEGY_G: tmp_path / "g.db",
    }
    monkeypatch.setattr(engine_module, "analyze_trend", _qualified_trend)
    monkeypatch.setattr(engine_module, "analyze_pairs", _no_signal)
    monkeypatch.setattr(engine_module, "analyze_mean_reversion", _no_signal)
    market = FakeMarket()
    suite = engine_module.ResearchStrategySuite(
        {"starting_active_capital": 8.0},
        market,
        acquire_singleton=False,
        data_path=database,
        database_paths=paths,
    )
    try:
        first = suite.scan_once()
        assert first["outcomes"][STRATEGY_E]["opened"] is True, (
            first,
            suite.portfolios[STRATEGY_E].status()["latest_signal"],
        )
        position = suite.portfolios[STRATEGY_E].position()
        assert position is not None
        assert position["legs"][0]["side"] == "LONG"
        assert position["legs"][0]["stop_price"] == 9_960.0
        assert suite.portfolios[STRATEGY_F].position() is None
        assert suite.portfolios[STRATEGY_G].position() is None

        market.price = 9_900.0
        second = suite.scan_once()
        assert second["outcomes"][STRATEGY_E]["closed_this_scan"] is True
        assert suite.portfolios[STRATEGY_E].position() is None
        status = suite.portfolios[STRATEGY_E].status()
        assert status["completed_trades"] == 1
        assert status["funding_complete_trades"] == 0
        assert status["net_pnl_known_costs"] < 0
        assert market.order_submissions == 0
        for strategy in (STRATEGY_E, STRATEGY_F, STRATEGY_G):
            assert suite.portfolios[strategy].status()["signal_observations"] > 0
            status = suite.portfolios[strategy].status()
            assert status["signals_detected"] >= status["signals_qualified"]
            assert status["signals_rejected"] >= 0
    finally:
        suite.close()


def test_research_scan_does_not_write_primary_sqlite_database(tmp_path, monkeypatch):
    database = tmp_path / "primary.db"
    _historical_database(database)
    paths = {
        STRATEGY_E: tmp_path / "e.db",
        STRATEGY_F: tmp_path / "f.db",
        STRATEGY_G: tmp_path / "g.db",
    }
    monkeypatch.setattr(engine_module, "analyze_trend", _no_signal)
    monkeypatch.setattr(engine_module, "analyze_pairs", _no_signal)
    monkeypatch.setattr(engine_module, "analyze_mean_reversion", _no_signal)
    suite = engine_module.ResearchStrategySuite(
        {"starting_active_capital": 8.0},
        FakeMarket(),
        acquire_singleton=False,
        data_path=database,
        database_paths=paths,
    )
    try:
        with sqlite3.connect(database, timeout=30) as connection:
            connection.execute("BEGIN IMMEDIATE")
            result = suite.scan_once()
            connection.rollback()
        assert "error" not in result
        for strategy in (STRATEGY_E, STRATEGY_F, STRATEGY_G):
            status = suite.portfolios[strategy].status()
            assert status["signal_observations"] > 0
    finally:
        suite.close()


def test_pair_position_tracks_both_legs_and_survives_reload(tmp_path):
    path = tmp_path / "pairs.db"
    config = {"starting_active_capital": 1_000.0}
    portfolio = ResearchPortfolio(STRATEGY_F, path, config)
    opened, _ = portfolio.open_position(
        direction="LONG_ETH_SHORT_BTC",
        symbols=["ETH/USDT:USDT", "BTC/USDT:USDT"],
        legs=[
            {
                "symbol": "ETH/USDT:USDT",
                "side": "LONG",
                "quantity": 0.1,
                "entry_price": 2_000,
                "entry_notional": 200,
                "entry_fee_rate": 0.0005,
                "entry_spread_bps": 2.0,
                "slippage_bps_per_side": 5.0,
                "stop_price": None,
            },
            {
                "symbol": "BTC/USDT:USDT",
                "side": "SHORT",
                "quantity": 0.01,
                "entry_price": 40_000,
                "entry_notional": 400,
                "entry_fee_rate": 0.0005,
                "entry_spread_bps": 2.0,
                "slippage_bps_per_side": 5.0,
                "stop_price": None,
            },
        ],
        entry_reason="frozen pair test",
        conditions={"hedge_ratio": 2.0},
        btc_regime="RANGE_OR_MIXED",
        partial_execution_stress_estimate=3.0,
    )
    assert opened is True
    position_id = portfolio.position()["position_id"]
    portfolio.close()

    restarted = ResearchPortfolio(STRATEGY_F, path, config)
    try:
        recovered = restarted.position()
        assert recovered is not None
        assert recovered["position_id"] == position_id
        assert [leg["symbol"] for leg in recovered["legs"]] == [
            "ETH/USDT:USDT",
            "BTC/USDT:USDT",
        ]
        assert recovered["partial_execution_stress_estimate"] == 3.0
        trade = restarted.close_position(
            position_id,
            exits={
                "ETH/USDT:USDT": {
                    "price": 2_010,
                    "fee_rate": 0.0005,
                    "spread_bps": 2.0,
                    "slippage_bps_per_side": 5.0,
                },
                "BTC/USDT:USDT": {
                    "price": 39_900,
                    "fee_rate": 0.0005,
                    "spread_bps": 2.0,
                    "slippage_bps_per_side": 5.0,
                },
            },
            exit_reason="test_close",
            funding_estimates={
                "ETH/USDT:USDT": {"amount": 0.0, "source": "test"},
                "BTC/USDT:USDT": {"amount": 0.0, "source": "test"},
            },
        )
        assert trade is not None
        assert trade["funding_complete"] is True
        assert len(trade["legs"]) == 2
        assert trade["net_pnl_known_costs"] == (
            trade["gross_pnl"] - trade["estimated_expenses_known"]
        )
        assert abs(trade["gross_pnl"] - 2.0) < 1e-9
        assert restarted.status()["completed_trades"] == 1
    finally:
        restarted.close()


def test_research_suite_enforces_singleton_process_lock(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_module, "_LOCK_PATH", tmp_path / "engine.lock")
    market = FakeMarket()
    paths = {
        STRATEGY_E: tmp_path / "e.db",
        STRATEGY_F: tmp_path / "f.db",
        STRATEGY_G: tmp_path / "g.db",
    }
    first = engine_module.ResearchStrategySuite(
        {"starting_active_capital": 8.0},
        market,
        acquire_singleton=True,
        database_paths=paths,
    )
    try:
        try:
            engine_module.ResearchStrategySuite(
                {"starting_active_capital": 8.0},
                market,
                acquire_singleton=True,
                database_paths=paths,
            )
        except RuntimeError as exc:
            assert "another research strategy engine" in str(exc)
        else:
            raise AssertionError("a second research engine acquired the lock")
    finally:
        first.close()


def test_research_dashboard_status_uses_live_windows_process_check(
    tmp_path, monkeypatch
):
    paths = {
        STRATEGY_E: tmp_path / "e.db",
        STRATEGY_F: tmp_path / "f.db",
        STRATEGY_G: tmp_path / "g.db",
    }
    monkeypatch.setattr(portfolio_module, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(portfolio_module, "RESEARCH_DATABASES", paths)
    (tmp_path / ".research-strategy-engine.lock").write_text(
        str(os.getpid()),
        encoding="ascii",
    )
    for strategy, path in paths.items():
        portfolio = ResearchPortfolio(strategy, path, {"starting_active_capital": 8})
        try:
            portfolio.record_scan(
                observed_at=portfolio_module._now().isoformat(),
                state="RUNNING",
            )
        finally:
            portfolio.close()

    statuses = portfolio_module.read_research_status(
        {"starting_active_capital": 8}
    )
    assert all(row["engine_process_running"] for row in statuses.values())
    assert all(row["status"] == "RUNNING" for row in statuses.values())
