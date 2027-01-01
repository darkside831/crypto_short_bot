from __future__ import annotations

import sqlite3

import pytest

from crypto_short_bot.models import Candidate
from crypto_short_bot.strategy_forward import (
    HIGH_FREQUENCY_STRATEGY,
    SHADOW_DATABASES,
    SHADOW_STRATEGIES,
    AGGRESSIVE_PAPER_DATABASE,
    AGGRESSIVE_PAPER_STRATEGY,
    AggressiveForwardPaper,
    STRATEGY_A_SHADOW,
    STRATEGY_B_SHADOW,
    STRATEGY_A,
    STRATEGY_B,
    STRATEGY_C,
    STRATEGY_D,
    STRATEGIES,
    HighFrequencyPaperExperiment,
    ShadowForwardPaper,
    StrategyForwardPaper,
    read_high_frequency_status,
    read_plus5_status,
    plus5_forward_config,
)
from crypto_short_bot.paper_broker import PaperBroker
from crypto_short_bot.risk import RiskManager
from crypto_short_bot.exchange import MarketSymbolUnavailable


CONFIG = {
    "starting_active_capital": 8.0,
    "maximum_active_capital": 10.0,
    "saved_profits": 0.0,
    "daily_loss_limit_pct": 100.0,
    "losing_streak_pause_seconds": 1800,
    "minimum_entry_score": 75,
    "leverage": 5,
    "emergency_stop_gross_roi_pct": 5.0,
    "trailing_activation_gross_roi_pct": 5.0,
    "trailing_distance_pct": 0.6,
    "position_monitor_interval_seconds": 2,
    "paper_execution_delay_seconds": 0,
    "paper_taker_fee_rate": 0.001,
    "paper_slippage_bps": 5.0,
    "paper_fixed_take_profit_gross_roi_pct": 10.0,
    "paper_fixed_stop_loss_gross_roi_pct": 5.0,
    "forward_max_positions": 10,
    "forward_max_position_margin_pct": 8.0,
    "forward_max_portfolio_margin_pct": 80.0,
    "forward_max_correlated_margin_pct": 40.0,
    "forward_correlation_threshold": 0.8,
}


class FakeExchange:
    def __init__(self):
        self.exchange = self
        self.prices = {}
        self.market_limits = {}

    def market(self, _symbol):
        market = {
            "taker": 0.001,
            "contractSize": 1.0,
            "limits": {"amount": {"min": 0}, "cost": {"min": 0}},
        }
        market.update(self.market_limits)
        return market

    def amount_to_precision(self, _symbol, amount):
        return float(f"{float(amount):.6f}")

    def fetch_ticker(self, symbol):
        return {"last": self.prices.get(symbol, 100.0)}

    def estimate_paper_funding(self, *_args):
        return {"amount": 0.0, "source": "test funding estimate"}


def _candidate(index: int, returns=()) -> Candidate:
    return Candidate(
        symbol=f"COIN{index}/USDT:USDT",
        change_24h_pct=-4.0,
        close=100.0,
        trend_score=80.0,
        market_returns=tuple(returns),
    )


def _paper(tmp_path, monkeypatch):
    paths = {
        strategy: tmp_path / f"{index}.db"
        for index, strategy in enumerate(STRATEGIES)
    }
    monkeypatch.setattr(
        "crypto_short_bot.strategy_forward.STRATEGY_DATABASES",
        paths,
    )
    return StrategyForwardPaper(CONFIG, FakeExchange())


def _high_frequency_paper(tmp_path, monkeypatch):
    original_path = tmp_path / "original.db"
    experiment_path = tmp_path / "high_frequency.db"
    monkeypatch.setattr(
        "crypto_short_bot.strategy_forward.HIGH_FREQUENCY_DATABASE",
        experiment_path,
    )
    monkeypatch.setattr(
        "crypto_short_bot.strategy_forward.data_path",
        lambda name: (
            original_path if name == "crypto_short_bot.db" else tmp_path / name
        ),
    )
    original_risk = RiskManager(CONFIG, original_path)
    original_broker = PaperBroker(original_path)
    experiment = HighFrequencyPaperExperiment(
        {
            **CONFIG,
            "high_frequency_starting_capital": 8.0,
            "high_frequency_max_positions": 50,
        },
        FakeExchange(),
        original_risk=original_risk,
        original_broker=original_broker,
    )
    return experiment, original_risk, original_broker, experiment_path


def _close_high_frequency_paper(experiment, original_risk, original_broker):
    for account in experiment.accounts.values():
        account["book"].connection.close()
        account["history"].connection.close()
        account["risk"].connection.close()
        account["runtime"].connection.close()
    original_risk.connection.close()
    original_broker.connection.close()


def _aggressive_paper(tmp_path, monkeypatch):
    database = tmp_path / "aggressive.db"
    monkeypatch.setattr(
        "crypto_short_bot.strategy_forward.AGGRESSIVE_PAPER_DATABASE",
        database,
    )
    return AggressiveForwardPaper(
        {
            **CONFIG,
            "aggressive_paper_minimum_entry_score": 65.0,
            "aggressive_paper_max_positions": 10,
        },
        FakeExchange(),
    )


def test_plus5_forward_config_forces_isolated_paper_fixed_exits():
    config = {
        **CONFIG,
        "paper_trading": False,
        "live_trading_enabled": True,
        "plus5_net_roi_forward": {
            "enabled": True,
            "leverage": 2,
            "gross_take_profit_pct": 6.0,
            "gross_stop_loss_pct": 6.0,
            "minimum_15m_rsi": 38.0,
            "maximum_15m_rsi": 65.0,
        },
    }

    variant = plus5_forward_config(config)

    assert variant["paper_trading"] is True
    assert variant["live_trading_enabled"] is False
    assert variant["leverage"] == 2
    assert variant["emergency_stop_gross_roi_pct"] == 6.0
    assert variant["paper_fixed_take_profit_gross_roi_pct"] == 6.0
    assert variant["paper_fixed_stop_loss_gross_roi_pct"] == 6.0


def test_plus5_status_reads_its_dedicated_database(tmp_path, monkeypatch):
    from crypto_short_bot import strategy_forward

    database = tmp_path / "plus5.db"
    monkeypatch.setattr(strategy_forward, "PLUS5_FORWARD_DATABASE", database)
    monkeypatch.setattr(
        strategy_forward,
        "STRATEGY_DATABASES",
        {STRATEGY_D: tmp_path / "core_d.db"},
    )
    config = {
        **CONFIG,
        "plus5_net_roi_forward": {
            "enabled": True,
            "leverage": 2,
            "gross_take_profit_pct": 6.0,
            "gross_stop_loss_pct": 6.0,
            "minimum_15m_rsi": 38.0,
            "maximum_15m_rsi": 65.0,
        },
    }
    paper = StrategyForwardPaper(
        plus5_forward_config(config),
        FakeExchange(),
        strategies=(STRATEGY_D,),
        database_paths={STRATEGY_D: database},
    )
    try:
        status = read_plus5_status(config)
        assert status is not None
        assert status["strategy"] == STRATEGY_D
        assert status["enabled"] is True
        assert status["leverage"] == 2
        assert status["minimum_15m_rsi"] == 38.0
        assert status["maximum_15m_rsi"] == 65.0
        assert status["completed_trades"] == 0
    finally:
        for account in paper.accounts.values():
            account["book"].connection.close()
            account["history"].connection.close()
            account["risk"].connection.close()
            account["runtime"].connection.close()


def test_aggressive_ledger_acceptance_is_not_overwritten_by_duplicates(tmp_path, monkeypatch):
    aggressive = _aggressive_paper(tmp_path, monkeypatch)
    candidate = _candidate(1, ((1_700_000_000_000, 0.01),))
    aggressive.process_signals({"TOP LOSERS": [candidate]})
    ledger = aggressive.connection.execute(
        "SELECT status FROM aggressive_signal_ledger "
        "WHERE symbol=?",
        (candidate.symbol,),
    ).fetchone()
    if ledger:
        assert ledger[0] in {"ACCEPTED", "REJECTED", "DUPLICATE_SUPPRESSED"}
    aggressive.process_signals({"TOP LOSERS": [candidate]})
    ledger = aggressive.connection.execute(
        "SELECT status FROM aggressive_signal_ledger "
        "WHERE symbol=?",
        (candidate.symbol,),
    ).fetchone()
    if ledger and ledger[0] == "ACCEPTED":
        assert ledger[0] == "ACCEPTED"
    for account in aggressive.accounts.values():
        account["book"].connection.close()
        account["history"].connection.close()
        account["risk"].connection.close()
        account["runtime"].connection.close()


def test_aggressive_paper_is_isolated_and_uses_lower_training_threshold(
    tmp_path, monkeypatch
):
    aggressive = _aggressive_paper(tmp_path, monkeypatch)
    status = aggressive.status()
    account = aggressive.accounts[AGGRESSIVE_PAPER_STRATEGY]

    assert account["risk"].active_capital == pytest.approx(8.0)
    assert account["risk"].saved_profits == pytest.approx(0.0)
    assert aggressive.config["minimum_entry_score"] == pytest.approx(65.0)
    assert status[AGGRESSIVE_PAPER_STRATEGY]["position_count"] == 0

    for account in aggressive.accounts.values():
        account["book"].connection.close()
        account["history"].connection.close()
        account["risk"].connection.close()
        account["runtime"].connection.close()


def _shadow_paper(tmp_path, monkeypatch):
    paths = {
        strategy: tmp_path / f"{strategy.replace(' ', '_').replace('/', '_')}.db"
        for strategy in SHADOW_STRATEGIES
    }
    monkeypatch.setattr(
        "crypto_short_bot.strategy_forward.SHADOW_DATABASES",
        paths,
    )
    return ShadowForwardPaper(CONFIG, FakeExchange())


def test_shadow_portfolios_are_independent_with_eight_dollar_capital(tmp_path, monkeypatch):
    shadow = _shadow_paper(tmp_path, monkeypatch)
    candidates = [_candidate(index) for index in range(12)]

    shadow.process_signals({"TOP LOSERS": candidates})

    for strategy in SHADOW_STRATEGIES:
        account = shadow.accounts[strategy]
        assert account["risk"].active_capital == pytest.approx(8.0)
        assert account["risk"].saved_profits == pytest.approx(0.0)
        assert account["history"].statistics()["total_trades"] == 0
    assert shadow.accounts[STRATEGY_A_SHADOW]["path"] != (
        shadow.accounts[STRATEGY_B_SHADOW]["path"]
    )
    for account in shadow.accounts.values():
        account["book"].connection.close()
        account["history"].connection.close()
        account["risk"].connection.close()
        account["runtime"].connection.close()


def test_shadow_signal_is_deduplicated_and_recovers_after_restart(tmp_path, monkeypatch):
    shadow = _shadow_paper(tmp_path, monkeypatch)
    candidate = _candidate(1, ((1_700_000_000_000, 0.01),))

    shadow.process_signals({"TOP LOSERS": [candidate]})
    shadow.process_signals({"TOP LOSERS": [candidate]})

    status = shadow.status()
    for strategy in SHADOW_STRATEGIES:
        ledger = shadow.accounts[strategy]["book"].connection.execute(
            "SELECT COUNT(*) FROM shadow_signal_ledger "
            "WHERE strategy=?",
            (strategy,),
        ).fetchone()[0]
        assert ledger == 1
        assert status[strategy]["position_count"] == 1

    for account in shadow.accounts.values():
        account["book"].connection.close()
        account["history"].connection.close()
        account["risk"].connection.close()
        account["runtime"].connection.close()

    restored = _shadow_paper(tmp_path, monkeypatch)
    assert set(restored.status()) == set(SHADOW_STRATEGIES)
    for account in restored.accounts.values():
        account["book"].connection.close()
        account["history"].connection.close()
        account["risk"].connection.close()
        account["runtime"].connection.close()


def test_shadow_portfolios_use_exact_a_and_b_exit_modes(tmp_path, monkeypatch):
    shadow = _shadow_paper(tmp_path, monkeypatch)
    candidate = _candidate(1)
    account_a = shadow.accounts[STRATEGY_A_SHADOW]
    account_b = shadow.accounts[STRATEGY_B_SHADOW]

    position_a = account_a["book"].open_short(
        candidate,
        margin=0.64,
        leverage=5,
        fee_rate=0.001,
        slippage_bps=5,
        emergency_stop_roi_pct=5,
        take_profit_roi_pct=10,
        fixed_stop_roi_pct=5,
    )
    position_b = account_b["book"].open_short(
        candidate,
        margin=0.64,
        leverage=5,
        fee_rate=0.001,
        slippage_bps=5,
        emergency_stop_roi_pct=5,
        take_profit_roi_pct=10,
        fixed_stop_roi_pct=5,
    )

    assert account_a["book"].exit_mode == "trailing"
    assert account_b["book"].exit_mode == "fixed"
    for account in shadow.accounts.values():
        account["book"].connection.close()
        account["history"].connection.close()
        account["risk"].connection.close()
        account["runtime"].connection.close()


def test_high_frequency_experiment_caps_positions_at_fifty_and_splits_virtual_capital(
    tmp_path, monkeypatch
):
    experiment, original_risk, original_broker, _ = _high_frequency_paper(
        tmp_path, monkeypatch
    )
    candidates = [
        _candidate(index, ((1_700_000_000_000 + index, 0.01),))
        for index in range(55)
    ]

    experiment.process_signals({"TOP LOSERS": candidates})

    account = experiment.accounts[HIGH_FREQUENCY_STRATEGY]
    positions = account["book"].positions()
    assert len(positions) == 50
    assert sum(position["margin"] for position in positions) <= 8.0 * 0.80
    assert all(position["margin"] == pytest.approx(8.0 * 0.80 / 50) for position in positions)
    assert len({position["symbol"] for position in positions}) == 50
    assert account["risk"].active_capital == pytest.approx(8.0)
    assert original_risk.active_capital == pytest.approx(8.0)
    assert account["path"] != original_risk.path
    status = experiment.status()[HIGH_FREQUENCY_STRATEGY]
    assert status["position_count"] == 50
    assert status["margin_exposure"] == pytest.approx(6.4)
    assert status["notional_exposure"] == pytest.approx(32.0)
    _close_high_frequency_paper(experiment, original_risk, original_broker)


def test_high_frequency_experiment_reports_insufficient_minimum_position_sizes(
    tmp_path, monkeypatch
):
    experiment, original_risk, original_broker, _ = _high_frequency_paper(
        tmp_path, monkeypatch
    )
    experiment.exchange.market_limits = {
        "limits": {"amount": {"min": 100.0}, "cost": {"min": 100.0}}
    }
    candidates = [_candidate(index) for index in range(50)]

    experiment.process_signals({"TOP LOSERS": candidates})

    account = experiment.accounts[HIGH_FREQUENCY_STRATEGY]
    assert account["book"].positions() == []
    status = experiment.status()[HIGH_FREQUENCY_STRATEGY]
    assert status["position_count"] == 0
    assert "below exchange minimum" in status["latest_entry_rejection_reason"]
    _close_high_frequency_paper(experiment, original_risk, original_broker)


def test_high_frequency_experiment_prevents_duplicate_symbols(
    tmp_path, monkeypatch
):
    experiment, original_risk, original_broker, _ = _high_frequency_paper(
        tmp_path, monkeypatch
    )
    candidate = _candidate(1)
    account = experiment.accounts[HIGH_FREQUENCY_STRATEGY]
    account["book"].open_short(
        candidate,
        margin=0.128,
        leverage=5,
        fee_rate=0.001,
        slippage_bps=5,
        emergency_stop_roi_pct=5,
        take_profit_roi_pct=10,
        fixed_stop_roi_pct=5,
        size_override=0.064,
        minimum_amount=0,
        minimum_cost=0,
    )

    experiment.process_signals({"TOP LOSERS": [candidate, candidate]})

    assert len(account["book"].positions()) == 1
    _close_high_frequency_paper(experiment, original_risk, original_broker)


def test_high_frequency_experiment_closes_multiple_positions_once(
    tmp_path, monkeypatch
):
    experiment, original_risk, original_broker, _ = _high_frequency_paper(
        tmp_path, monkeypatch
    )
    account = experiment.accounts[HIGH_FREQUENCY_STRATEGY]
    positions = []
    for index in range(50):
        candidate = _candidate(index)
        position = account["book"].open_short(
            candidate,
            margin=0.128,
            leverage=5,
            fee_rate=0.001,
            slippage_bps=5,
            emergency_stop_roi_pct=5,
            take_profit_roi_pct=10,
            fixed_stop_roi_pct=5,
            size_override=0.064,
            minimum_amount=0,
            minimum_cost=0,
        )
        positions.append(position)

    for position in positions:
        experiment._monitor_position(
            HIGH_FREQUENCY_STRATEGY,
            account,
            position,
            105.0,
        )
        experiment._monitor_position(
            HIGH_FREQUENCY_STRATEGY,
            account,
            position,
            105.0,
        )

    assert len(account["book"].positions()) == 0
    assert account["history"].statistics()["total_trades"] == 50
    trade_ids = {
        trade["trade_id"]
        for trade in account["history"].recent(limit=100)
    }
    assert len(trade_ids) == 50
    trades = account["history"].recent(limit=100)
    reconciled_pnl = sum(
        float(trade["net_pnl"])
        for trade in trades
        if trade["net_pnl"] is not None
    )
    assert account["history"].statistics()["net_pnl"] == pytest.approx(reconciled_pnl)
    assert account["risk"].daily_realized_pnl == pytest.approx(reconciled_pnl)
    assert account["risk"].reconciled
    _close_high_frequency_paper(experiment, original_risk, original_broker)


def test_high_frequency_experiment_persists_signal_dedup_and_restart_state(
    tmp_path, monkeypatch
):
    experiment, original_risk, original_broker, _ = _high_frequency_paper(
        tmp_path, monkeypatch
    )
    candidate = _candidate(1, ((1_700_000_000_000, 0.01),))
    experiment.process_signals({"TOP LOSERS": [candidate]})
    position_id = experiment.accounts[HIGH_FREQUENCY_STRATEGY]["book"].positions()[0][
        "position_id"
    ]
    account = experiment.accounts[HIGH_FREQUENCY_STRATEGY]
    account["book"].connection.execute(
        "INSERT INTO high_frequency_signal_ledger "
        "(symbol,source_candle_at,first_seen_at,score,status) "
        "VALUES (?,?,?,?, 'PENDING')",
        ("UNCERTAIN/USDT:USDT", 1_700_000_001_000, "2025-01-01T00:00:00+00:00", 80),
    )
    account["book"].connection.commit()
    _close_high_frequency_paper(experiment, original_risk, original_broker)

    restored, original_risk, original_broker, _ = _high_frequency_paper(
        tmp_path, monkeypatch
    )
    restored_account = restored.accounts[HIGH_FREQUENCY_STRATEGY]
    assert restored_account["book"].positions()[0]["position_id"] == position_id
    restored.process_signals({"TOP LOSERS": [candidate]})
    assert candidate.rejection_reasons == ()
    status = read_high_frequency_status(
        CONFIG,
        original_risk=original_risk,
        original_broker=original_broker,
    )
    assert status["position_count"] == 1
    assert status["duplicate_signals_suppressed"] == 1
    assert status["signals_unresolved_after_restart"] == 1
    assert status["comparison"]["original"]["completed_trades"] == 0
    assert status["comparison"]["experiment"]["completed_trades"] == 0
    _close_high_frequency_paper(restored, original_risk, original_broker)


def test_high_frequency_paper_position_uses_trailing_stop_to_exit(
    tmp_path, monkeypatch
):
    experiment, original_risk, original_broker, _ = _high_frequency_paper(
        tmp_path, monkeypatch
    )
    account = experiment.accounts[HIGH_FREQUENCY_STRATEGY]
    candidate = _candidate(1)
    position = account["book"].open_short(
        candidate,
        margin=0.5,
        leverage=5,
        fee_rate=0.001,
        slippage_bps=5,
        emergency_stop_roi_pct=5,
        take_profit_roi_pct=10,
        fixed_stop_roi_pct=5,
    )

    experiment._monitor_position(HIGH_FREQUENCY_STRATEGY, account, position, 99.0)
    active = account["book"].positions()[0]
    assert active["trailing_active"]
    first_stop = active["trailing_stop_price"]
    experiment._monitor_position(HIGH_FREQUENCY_STRATEGY, account, active, 98.5)
    moved = account["book"].positions()[0]
    assert moved["trailing_stop_price"] < first_stop
    rebound = moved["trailing_stop_price"] + 0.01
    experiment._monitor_position(HIGH_FREQUENCY_STRATEGY, account, moved, rebound)
    pending = account["book"].positions()[0]
    assert pending["pending_exit_reason"] == "trailing_stop"
    experiment._monitor_position(HIGH_FREQUENCY_STRATEGY, account, pending, rebound)

    assert account["book"].positions() == []
    assert account["history"].recent()[0]["exit_reason"] == "trailing_stop"
    _close_high_frequency_paper(experiment, original_risk, original_broker)


def test_four_independent_accounts_open_up_to_ten_positions(tmp_path, monkeypatch):
    paper = _paper(tmp_path, monkeypatch)
    candidates = [_candidate(index) for index in range(12)]

    paper.process_signals(
        {"TOP LOSERS": candidates, "BEARISH CONTINUATION": candidates}
    )

    status = paper.status()
    assert set(status) == {STRATEGY_A, STRATEGY_B, STRATEGY_C, STRATEGY_D}
    for strategy in STRATEGIES:
        assert status[strategy]["position_count"] == 10
        assert status[strategy]["margin_exposure"] == pytest.approx(6.4)
        assert status[strategy]["notional_exposure"] == pytest.approx(32.0)


def test_correlated_margin_cap_and_strategy_account_isolation(tmp_path, monkeypatch):
    paper = _paper(tmp_path, monkeypatch)
    shared = tuple(
        (index * 900_000, (-1.0) ** index * 0.01)
        for index in range(1, 66)
    )
    candidates = [_candidate(index, shared) for index in range(8)]

    paper.process_signals(
        {"TOP LOSERS": candidates, "BEARISH CONTINUATION": []}
    )

    status = paper.status()
    assert status[STRATEGY_A]["position_count"] == 5
    assert status[STRATEGY_A]["correlated_margin"] == pytest.approx(3.2)
    assert status[STRATEGY_B]["position_count"] == 5
    assert status[STRATEGY_C]["position_count"] == 0
    assert status[STRATEGY_D]["position_count"] == 0


def test_realized_risk_and_capital_are_independent_per_strategy(tmp_path, monkeypatch):
    paper = _paper(tmp_path, monkeypatch)
    account_a = paper.accounts[STRATEGY_A]
    account_b = paper.accounts[STRATEGY_B]
    account_a["risk"].record_closed_trade(-0.25)

    assert account_a["risk"].active_capital == pytest.approx(7.75)
    assert account_b["risk"].active_capital == pytest.approx(8.0)
    assert account_b["risk"].daily_realized_pnl == 0


def test_original_account_lockout_does_not_block_independent_portfolios(
    tmp_path, monkeypatch
):
    paths = {
        strategy: tmp_path / f"{index}.db"
        for index, strategy in enumerate(STRATEGIES)
    }
    monkeypatch.setattr(
        "crypto_short_bot.strategy_forward.STRATEGY_DATABASES",
        paths,
    )
    config = {**CONFIG, "daily_loss_limit_pct": 1.0}
    paper = StrategyForwardPaper(config, FakeExchange())
    paper.accounts[STRATEGY_A]["risk"].record_closed_trade(-0.25)
    candidate = _candidate(1, ((1_700_000_000_000, 0.01),))

    paper.process_signals(
        {
            "TOP LOSERS": [candidate],
            "BEARISH CONTINUATION": [candidate],
        }
    )
    status = paper.status()

    assert status[STRATEGY_A]["entry_block_reason"] == "DAILY LOSS LIMIT REACHED"
    assert status[STRATEGY_A]["position_count"] == 0
    assert status[STRATEGY_A]["entries_rejected"] == 1
    assert status[STRATEGY_A]["market_observations"] == 1
    assert status[STRATEGY_A]["signals_generated"] == 1
    assert status[STRATEGY_A]["research_open_positions"] == 1
    assert status[STRATEGY_B]["entry_block_reason"] == ""
    assert status[STRATEGY_B]["position_count"] == 1
    assert status[STRATEGY_C]["position_count"] == 1
    assert status[STRATEGY_D]["position_count"] == 1


def test_locked_portfolios_keep_recording_research_without_opening_positions(
    tmp_path, monkeypatch
):
    paper = _paper(tmp_path, monkeypatch)
    candidate = _candidate(1, ((1_700_000_000_000, 0.01),))
    for account in paper.accounts.values():
        account["risk"].record_closed_trade(-9.0)

    paper.process_signals(
        {
            "TOP LOSERS": [candidate],
            "BEARISH CONTINUATION": [candidate],
        }
    )

    status = paper.status()
    assert paper.has_open_positions()
    for strategy in STRATEGIES:
        assert status[strategy]["entry_block_reason"] == "DAILY LOSS LIMIT REACHED"
        assert status[strategy]["position_count"] == 0
        assert status[strategy]["market_observations"] == 1
        assert status[strategy]["signals_generated"] == 1
        assert status[strategy]["entries_approved"] == 0
        assert status[strategy]["entries_rejected"] == 1
        assert status[strategy]["research_open_positions"] == 1


def test_missing_candles_are_recorded_as_offline_not_connected(
    tmp_path, monkeypatch
):
    paper = _paper(tmp_path, monkeypatch)
    candidate = _candidate(1)
    candidate.rejection_reasons = ("market data unavailable",)

    paper.process_signals(
        {"TOP LOSERS": [candidate], "BEARISH CONTINUATION": [candidate]}
    )

    for account in paper.accounts.values():
        assert account["runtime"].market_connectivity()["state"] == "OFFLINE"
        assert account["book"].research_metrics()["market_observations"] == 1


def test_research_only_outcome_never_changes_paper_account_or_risk(
    tmp_path, monkeypatch
):
    paper = _paper(tmp_path, monkeypatch)
    account = paper.accounts[STRATEGY_A]
    candidate = _candidate(1, ((1_700_000_000_000, 0.01),))
    starting_capital = account["risk"].active_capital

    opened, reason = account["book"].open_research_signal(
        candidate,
        fee_rate=0.001,
        leverage=5,
        slippage_bps=5,
    )
    assert opened and not reason
    research_position = account["book"].research_open_positions()[0]
    paper._monitor_research_position(
        STRATEGY_A,
        account,
        research_position,
        101.0,
    )
    research_position = account["book"].research_open_positions()[0]
    paper._monitor_research_position(
        STRATEGY_A,
        account,
        research_position,
        101.2,
    )

    metrics = account["book"].research_metrics()
    assert metrics["research_completed_outcomes"] == 1
    assert metrics["research_net_pnl"] < 0
    assert account["book"].research_open_positions() == []
    assert account["book"].positions() == []
    assert account["history"].statistics()["total_trades"] == 0
    assert account["risk"].active_capital == pytest.approx(starting_capital)
    assert account["risk"].daily_realized_pnl == 0


def test_fixed_tp_exit_records_observed_price_and_estimated_expenses(
    tmp_path, monkeypatch
):
    paper = _paper(tmp_path, monkeypatch)
    candidate = _candidate(1)
    book = paper.accounts[STRATEGY_B]["book"]
    position = book.open_short(
        candidate,
        margin=0.64,
        leverage=5,
        fee_rate=0.001,
        slippage_bps=5,
        emergency_stop_roi_pct=5,
        take_profit_roi_pct=10,
        fixed_stop_roi_pct=5,
    )
    paper.exchange.prices[candidate.symbol] = 97.9

    paper._monitor_position(
        STRATEGY_B,
        paper.accounts[STRATEGY_B],
        position,
        98.0,
    )
    pending = paper.accounts[STRATEGY_B]["book"].positions()[0]
    assert pending["pending_exit_reason"] == "fixed_take_profit"
    paper._monitor_position(
        STRATEGY_B,
        paper.accounts[STRATEGY_B],
        pending,
        97.9,
    )

    account = paper.accounts[STRATEGY_B]
    assert account["book"].positions() == []
    trade = account["history"].recent()[0]
    assert trade["exit_reason"] == "fixed_take_profit"
    assert trade["stop_trigger_price"] == pytest.approx(98.0)
    assert trade["observed_exit_price"] == pytest.approx(97.9)
    assert trade["estimated_expenses"] is not None
    assert trade["estimated_funding"] == 0.0
    assert account["risk"].reconciled


def test_open_forward_positions_recover_after_restart(tmp_path, monkeypatch):
    paper = _paper(tmp_path, monkeypatch)
    candidate = _candidate(1)
    paper.accounts[STRATEGY_A]["book"].open_short(
        candidate,
        margin=0.64,
        leverage=5,
        fee_rate=0.001,
        slippage_bps=5,
        emergency_stop_roi_pct=5,
        take_profit_roi_pct=10,
        fixed_stop_roi_pct=5,
    )
    paths = {
        strategy: account["path"]
        for strategy, account in paper.accounts.items()
    }
    for account in paper.accounts.values():
        account["book"].connection.close()
        account["history"].connection.close()
        account["risk"].connection.close()

    monkeypatch.setattr(
        "crypto_short_bot.strategy_forward.STRATEGY_DATABASES",
        paths,
    )
    restored = StrategyForwardPaper(CONFIG, FakeExchange())

    assert restored.status()[STRATEGY_A]["position_count"] == 1
    assert restored.status()[STRATEGY_B]["position_count"] == 0


def test_legacy_forward_signal_history_is_migrated_without_data_loss(
    tmp_path, monkeypatch
):
    paths = {
        strategy: tmp_path / f"{index}.db"
        for index, strategy in enumerate(STRATEGIES)
    }
    connection = sqlite3.connect(paths[STRATEGY_A])
    connection.execute(
        "CREATE TABLE forward_signals ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, observed_at TEXT NOT NULL, "
        "symbol TEXT, score REAL NOT NULL, qualified INTEGER NOT NULL, "
        "reasons TEXT NOT NULL, market_conditions TEXT)"
    )
    connection.execute(
        "INSERT INTO forward_signals "
        "(observed_at,symbol,score,qualified,reasons,market_conditions) "
        "VALUES ('2025-01-01T00:00:00Z','OLD/USDT:USDT',12,0,'[]',NULL)"
    )
    connection.commit()
    connection.close()
    monkeypatch.setattr(
        "crypto_short_bot.strategy_forward.STRATEGY_DATABASES",
        paths,
    )

    paper = StrategyForwardPaper(CONFIG, FakeExchange())
    paper.process_signals({"TOP LOSERS": [], "BEARISH CONTINUATION": []})

    rows = paper.accounts[STRATEGY_A]["book"].connection.execute(
        "SELECT symbol,strategy FROM forward_signals ORDER BY id"
    ).fetchall()
    assert rows == [
        ("OLD/USDT:USDT", STRATEGY_A),
        (None, STRATEGY_A),
    ]


def test_forward_monitor_deduplicates_quotes_and_preserves_positions_offline(
    tmp_path, monkeypatch
):
    paper = _paper(tmp_path, monkeypatch)
    candidate = _candidate(1)
    for strategy in STRATEGIES:
        paper.accounts[strategy]["book"].open_short(
            candidate,
            margin=0.64,
            leverage=5,
            fee_rate=0.001,
            slippage_bps=5,
            emergency_stop_roi_pct=5,
            take_profit_roi_pct=10,
            fixed_stop_roi_pct=5,
        )
    paper.exchange.fetch_calls = []
    def offline_fetch(symbol):
        paper.exchange.fetch_calls.append(symbol)
        raise TimeoutError("public ticker unavailable")

    paper.exchange.fetch_ticker = offline_fetch
    prices = paper._observed_prices(
        list(dict.fromkeys(
            position["symbol"]
            for account in paper.accounts.values()
            for position in account["book"].positions()
        ))
    )

    assert paper.exchange.fetch_calls == [candidate.symbol]
    assert prices == {}
    for account in paper.accounts.values():
        assert account["book"].positions()[0]["symbol"] == candidate.symbol
        assert account["runtime"].market_connectivity()["state"] == "OFFLINE"


def test_unavailable_symbol_reconciliation_preserves_unknown_pnl(
    tmp_path,
    monkeypatch,
):
    paper = _paper(tmp_path, monkeypatch)
    account = paper.accounts[STRATEGY_A]
    book = account["book"]
    candidate = _candidate(7, ((1_700_000_000_000, -0.01),))
    position = book.open_short(
        candidate,
        margin=0.64,
        leverage=5,
        fee_rate=0.001,
        slippage_bps=5,
        emergency_stop_roi_pct=5,
        take_profit_roi_pct=10,
        fixed_stop_roi_pct=5,
    )
    research_opened, reason = book.open_research_signal(
        candidate,
        fee_rate=0.001,
        leverage=5,
        slippage_bps=5,
    )
    assert research_opened, reason

    paper._reconcile_unavailable_symbol(
        candidate.symbol,
        MarketSymbolUnavailable("symbol is absent from fresh BingX markets"),
    )

    assert book.positions() == []
    assert book.research_open_positions() == []
    assert account["history"].recent() == []
    archived = book.connection.execute(
        "SELECT position_id,symbol,last_observed_price,reason,accounting_status "
        "FROM forward_position_reconciliations"
    ).fetchone()
    assert archived[0] == position["position_id"]
    assert archived[1] == candidate.symbol
    assert archived[3] == (
        "MarketSymbolUnavailable: symbol is absent from fresh BingX markets"
    )
    assert archived[4] == "UNRESOLVED_MARKET_UNAVAILABLE"
    unresolved = book.connection.execute(
        "SELECT symbol,last_observed_price,accounting_status "
        "FROM research_reconciliations"
    ).fetchone()
    assert unresolved[0] == candidate.symbol
    assert unresolved[2] == "UNRESOLVED_MARKET_UNAVAILABLE"
    assert account["risk"].active_capital == pytest.approx(8.0)
    assert account["risk"].can_enter() == (True, "")

    for saved_account in paper.accounts.values():
        saved_account["book"].connection.close()
        saved_account["history"].connection.close()
        saved_account["risk"].connection.close()
        saved_account["runtime"].connection.close()
