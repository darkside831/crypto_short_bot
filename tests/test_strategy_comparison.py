import math

import pytest

import crypto_short_bot.strategy_comparison as strategy_comparison
from crypto_short_bot.bearish_continuation import (
    btc_bearish_context,
    score_bearish_continuation,
)
from crypto_short_bot.scanner import score_candidate
from crypto_short_bot.strategy_comparison import (
    BingXHistoryStore,
    STRATEGY_A,
    STRATEGY_B,
    VARIANT_B,
    VARIANT_D,
    _validate_funding_interval,
    _simulate_signal_replay,
    _prepare_backtest_signals,
    _bootstrap_daily_difference,
    _entry_filter_rejection,
    _forward_outcomes,
    _metrics,
    _paired_block_bootstrap,
    RISK_REWARD_CONFIGS,
    _simulate,
    _select_non_overlapping_events,
    _training_liquidity_thresholds,
)

WEIGHTS = {
    "trend": 25,
    "pullback": 20,
    "price_action": 20,
    "macd": 15,
    "rsi": 10,
    "volume": 10,
}


def test_historical_funding_rejects_missing_settlement_interval():
    validated, missing = _validate_funding_interval(
        [
            {"timestamp": 28_800_000, "fundingRate": 0.0001},
            {"timestamp": 86_400_000, "fundingRate": -0.0001},
        ],
        0,
        86_400_000,
    )

    assert validated is None
    assert missing


def _candles(count=100):
    rows = []
    for index in range(count):
        close = 140.0 - 0.2 * index + math.sin(index * 0.4)
        opening = close + (0.1 if index % 2 else -0.1)
        rows.append(
            [
                index * 900_000,
                opening,
                max(opening, close) + 0.2,
                min(opening, close) - 0.2,
                close,
                1000 + (index % 7) * 50,
            ]
        )
    return rows


def test_historical_candles_are_persisted_without_synthetic_fill(tmp_path):
    store = BingXHistoryStore(tmp_path / "market.db")
    candles = [
        [900_000, 10.0, 10.5, 9.5, 10.2, 100.0],
        [1_800_000, 10.2, 10.4, 9.8, 10.0, 120.0],
    ]

    store.save_candles("BTC/USDT:USDT", candles)

    assert store.candles("BTC/USDT:USDT", 0, 2_000_000) == candles
    store.connection.close()


def test_strategy_metrics_keep_missing_gross_or_expenses_unknown():
    metrics = _metrics(
        [
            {
                "net_pnl": -0.2,
                "gross_pnl": -0.1,
                "net_return_pct": -2.5,
                "holding_hours": 3.0,
                "estimated_expenses": None,
                "funding_paid": None,
            }
        ],
        8.0,
        0.1,
        1,
        {"2026-01-01": -0.2},
        funding_complete=False,
    )

    assert metrics["completed_trades"] == 1
    assert metrics["net_pnl"] == -0.2
    assert metrics["estimated_expenses"] is None
    assert not metrics["funding_data_complete"]


def test_bootstrap_does_not_claim_significance_from_too_few_days():
    result = _bootstrap_daily_difference(
        {"daily_net_pnl": [("2026-01-01", 0.0), ("2026-01-02", 1.0)]},
        {"daily_net_pnl": [("2026-01-01", 1.0), ("2026-01-02", 0.0)]},
    )

    assert result["ci_95"] is None
    assert result["probability_b_better"] is None
    assert result["days"] == 2


def test_precomputed_strategy_a_score_matches_original_scanner():
    candles = _candles()
    prepared = _prepare_backtest_signals(
        {"BTC/USDT:USDT": candles},
        WEIGHTS,
    )[STRATEGY_A]["BTC/USDT:USDT"]
    index = 99
    change = (candles[index][4] / candles[index - 96][4] - 1) * 100
    expected = score_candidate(
        "BTC/USDT:USDT",
        change,
        candles[max(0, index - 99):index + 1],
        WEIGHTS,
    )

    assert prepared[index]["score"] == pytest.approx(expected.score)
    assert prepared[index]["reasons"] == list(expected.rejection_reasons)


def test_precomputed_strategy_b_score_matches_signal_rules():
    candles = _candles()
    histories = {
        "BTC/USDT:USDT": candles,
        "ALT/USDT:USDT": candles,
    }
    prepared = _prepare_backtest_signals(histories, WEIGHTS)[STRATEGY_B][
        "ALT/USDT:USDT"
    ]
    index = 99
    change = (candles[index][4] / candles[index - 96][4] - 1) * 100
    expected = score_bearish_continuation(
        "ALT/USDT:USDT",
        change,
        candles[max(0, index - 99):index + 1],
        WEIGHTS,
        bitcoin_bearish=btc_bearish_context(candles[: index + 1]),
        spread_bps=0.0,
    )

    assert prepared[index]["score"] == pytest.approx(expected.score)
    assert prepared[index]["reasons"] == list(expected.rejection_reasons)


def test_fixed_risk_reward_overrides_are_honored_without_changing_baseline():
    timestamps = [900_000, 1_800_000, 2_700_000]
    histories = {
        "ALT/USDT:USDT": [
            [900_000, 100, 100, 100, 100, 1],
            [1_800_000, 100, 100.2, 99.0, 99.5, 1],
            [2_700_000, 99.5, 99.6, 98.9, 99.0, 1],
        ]
    }
    prepared = {
        STRATEGY_A: {
            "ALT/USDT:USDT": [
                {"score": 100.0, "change": -1.0, "reasons": []},
                {"score": 100.0, "change": -1.0, "reasons": []},
                {"score": 100.0, "change": -1.0, "reasons": []},
            ]
        },
        STRATEGY_B: {
            "ALT/USDT:USDT": [
                {"score": 100.0, "change": -1.0, "reasons": []},
                {"score": 100.0, "change": -1.0, "reasons": []},
                {"score": 100.0, "change": -1.0, "reasons": []},
            ]
        },
    }
    config = {
        "starting_active_capital": 8.0,
        "maximum_active_capital": 10.0,
        "saved_profits": 0.0,
        "leverage": 5,
        "daily_loss_limit_pct": 100,
        "losing_streak_pause_seconds": 1800,
        "minimum_entry_score": 75,
        "trailing_activation_gross_roi_pct": 5,
        "trailing_distance_pct": 0.6,
        "emergency_stop_gross_roi_pct": 5,
        "paper_fixed_take_profit_gross_roi_pct": 10,
        "paper_fixed_stop_loss_gross_roi_pct": 5,
        "forward_max_positions": 10,
        "forward_max_position_margin_pct": 8,
        "forward_max_portfolio_margin_pct": 80,
        "forward_max_correlated_margin_pct": 40,
        "forward_correlation_threshold": 0.8,
    }

    metrics = _simulate(
        VARIANT_B,
        histories,
        timestamps,
        0,
        len(timestamps),
        config,
        {"ALT/USDT:USDT": []},
        prepared,
        fee_rate=0.0,
        slippage_bps=0.0,
        exit_mode_override="fixed",
        fixed_tp_fraction_override=5.0,
        fixed_sl_fraction_override=2.5,
    )

    assert metrics["completed_trades"] >= 1
    trade = metrics["trades"][0]
    assert trade["exit_mode"] == "fixed"
    assert trade["exit_reason"] in {"fixed_take_profit", "fixed_stop_loss", "period_end"}
    assert trade["exit_price"] != pytest.approx(100.0)


def test_risk_reward_configurations_are_distinct_and_share_protective_limits():
    names = [item[0] for item in RISK_REWARD_CONFIGS]
    labels = [item[1] for item in RISK_REWARD_CONFIGS]

    assert names == [
        "fixed_5_2.5",
        "fixed_8_4",
        "fixed_10_5",
        "existing_fixed",
        "existing_trailing",
    ]
    assert labels[0] == "Fixed TP +5% / SL -2.5%"
    assert RISK_REWARD_CONFIGS[0][3] == 5.0
    assert RISK_REWARD_CONFIGS[0][4] == 2.5
    assert RISK_REWARD_CONFIGS[-1][2:] == ("trailing", None, None)


def test_research_filters_use_fixed_confirmation_and_cost_cutoffs():
    assert _entry_filter_rejection(
        "relaxed_confirmation",
        {"score": 64.99, "minimum_score": 75},
        "ALT/USDT:USDT",
        {},
        fee_rate=0.0005,
        slippage_bps=5,
    ) == "score_below_training_selected_65"
    assert _entry_filter_rejection(
        "relaxed_confirmation",
        {"score": 65.0, "minimum_score": 75},
        "ALT/USDT:USDT",
        {},
        fee_rate=0.0005,
        slippage_bps=5,
    ) is None
    assert _entry_filter_rejection(
        "stronger_confirmation",
        {"score": 84.99, "minimum_score": 75},
        "ALT/USDT:USDT",
        {},
        fee_rate=0.0005,
        slippage_bps=5,
    ) == "score_below_original_threshold_plus_10"
    assert _entry_filter_rejection(
        "stronger_confirmation",
        {"score": 85, "minimum_score": 75},
        "ALT/USDT:USDT",
        {},
        fee_rate=0.0005,
        slippage_bps=5,
    ) is None
    assert _entry_filter_rejection(
        "cost_to_volatility",
        {"realized_volatility_3h_pct": 0.5},
        "ALT/USDT:USDT",
        {},
        fee_rate=0.0005,
        slippage_bps=5,
    ) == "estimated_cost_exceeds_25_percent_of_3h_volatility"
    assert _entry_filter_rejection(
        "cost_to_volatility",
        {"realized_volatility_3h_pct": 1.0},
        "ALT/USDT:USDT",
        {},
        fee_rate=0.0005,
        slippage_bps=5,
    ) is None


def test_liquidity_filter_uses_training_candidates_only():
    timestamps = [index * 900_000 for index in range(100)]
    rows = _candles(100)
    details = [
        {
            "change": -1.0,
            "score": 80.0,
            "reasons": ["not qualified"],
            "rolling_median_volume": 1.0,
        }
        for _ in timestamps
    ]
    for index, volume in ((65, 10.0), (66, 30.0), (95, 10_000.0)):
        details[index] = {
            "change": -1.0,
            "score": 80.0,
            "reasons": [],
            "rolling_median_volume": volume,
        }
    thresholds, counts = _training_liquidity_thresholds(
        {"ALT/USDT:USDT": rows},
        timestamps,
        {STRATEGY_A: {"ALT/USDT:USDT": details}},
        {"minimum_entry_score": 75},
        70,
    )

    assert thresholds["ALT/USDT:USDT"] == pytest.approx(15.0)
    assert counts["ALT/USDT:USDT"] == 2
    assert thresholds["ALT/USDT:USDT"] != 10_000.0


def test_forward_signal_outcomes_enter_at_next_bar_open():
    candles = []
    for index in range(17):
        opening = 100.0
        high, low, close = 101.0, 99.0, 100.0
        if index == 1:
            high, low, close = 102.0, 98.0, 99.0
        candles.append(
            [index * 900_000, opening, high, low, close, 1000.0]
        )

    outcomes = _forward_outcomes(candles, 1)

    assert outcomes is not None
    assert outcomes["15m"]["forward_return_pct"] == pytest.approx(-1.0)
    assert outcomes["15m"]["short_favorable_move_pct"] == pytest.approx(2.0)
    assert outcomes["15m"]["short_adverse_move_pct"] == pytest.approx(2.0)
    assert outcomes["4h"]["forward_return_pct"] == pytest.approx(0.0)
    assert _forward_outcomes(candles[:-1], 1) is None


def test_predictive_sample_deduplicates_overlapping_horizons_per_symbol():
    def event(symbol, minutes):
        return {
            "symbol": symbol,
            "entry_at_ms": minutes * 60_000,
        }

    selected = _select_non_overlapping_events(
        [
            event("ALT/USDT:USDT", 0),
            event("ALT/USDT:USDT", 15),
            event("ALT/USDT:USDT", 240),
            event("BTC/USDT:USDT", 15),
        ]
    )

    assert [(row["symbol"], row["entry_at_ms"]) for row in selected] == [
        ("ALT/USDT:USDT", 0),
        ("BTC/USDT:USDT", 900_000),
        ("ALT/USDT:USDT", 14_400_000),
    ]


def test_short_bootstrap_treats_lower_underlying_return_as_better():
    def observations(daily_return):
        return [
            {
                "entry_at_ms": 1_798_000_000_000 + index * 86_400_000,
                "outcomes": {"4h": {"forward_return_pct": daily_return}},
            }
            for index in range(20)
        ]

    result = _paired_block_bootstrap(
        observations(-1.0),
        observations(1.0),
        "4h",
    )

    assert result["ci_95_mean_return_difference_pct"] == pytest.approx(
        [-2.0, -2.0]
    )
    assert result["probability_signal_short_better"] == 1.0
    assert result["paired_days"] == 20


def test_predictive_holdout_excludes_signals_outside_its_time_bounds(
    monkeypatch,
):
    rows = _candles(130)
    histories = {
        "BTC/USDT:USDT": rows,
        "ALT/USDT:USDT": rows,
    }

    def details(change, score):
        return [
            {"change": change, "score": score, "reasons": []}
            for _ in rows
        ]

    prepared = {
        STRATEGY_A: {
            "BTC/USDT:USDT": details(1.0, 10.0),
            "ALT/USDT:USDT": details(-2.0, 80.0),
        },
        STRATEGY_B: {
            "BTC/USDT:USDT": details(1.0, 10.0),
            "ALT/USDT:USDT": details(-2.0, 80.0),
        },
    }
    monkeypatch.setattr(
        strategy_comparison,
        "_prepare_backtest_signals",
        lambda *_args, **_kwargs: prepared,
    )

    result = strategy_comparison._evaluate_predictive_holdout(
        histories,
        event_start_exclusive=96 * 900_000,
        outcome_end_exclusive=110 * 900_000,
        config={"minimum_entry_score": 75, "weights": WEIGHTS},
    )

    for family in (STRATEGY_A, STRATEGY_B):
        assert result["family_results"][family]["qualified_signals"] == 12
        assert (
            result["family_results"][family]["signals_without_complete_followup"]
            == 12
        )


def test_fixed_exit_variant_uses_take_profit_and_shared_position_limits():
    timestamps = [index * 900_000 for index in range(80)]
    histories = {}
    for symbol in ("ALT/USDT:USDT", "BTC/USDT:USDT"):
        rows = []
        for index, timestamp in enumerate(timestamps):
            opening = 100.0 - index * 0.01
            high = opening + 0.3
            low = opening - 0.3
            close = opening - 0.05
            if symbol.startswith("ALT") and index == 61:
                opening, high, low, close = 100.0, 100.05, 97.5, 98.0
            rows.append([timestamp, opening, high, low, close, 1000.0])
        histories[symbol] = rows

    prepared = {
        STRATEGY_A: {
            symbol: [
                {"score": 0.0, "change": -1.0, "reasons": ["not used"]}
                for _ in timestamps
            ]
            for symbol in histories
        },
        STRATEGY_B: {
            symbol: [
                {"score": 0.0, "change": -1.0, "reasons": ["not qualified"]}
                for _ in timestamps
            ]
            for symbol in histories
        },
    }
    prepared[STRATEGY_B]["ALT/USDT:USDT"][60] = {
        "score": 100.0,
        "change": -1.0,
        "reasons": [],
    }
    config = {
        "starting_active_capital": 8.0,
        "maximum_active_capital": 10.0,
        "saved_profits": 0.0,
        "leverage": 5,
        "daily_loss_limit_pct": 100,
        "losing_streak_pause_seconds": 1800,
        "minimum_entry_score": 75,
        "trailing_activation_gross_roi_pct": 5,
        "trailing_distance_pct": 0.6,
        "emergency_stop_gross_roi_pct": 5,
        "paper_fixed_take_profit_gross_roi_pct": 10,
        "paper_fixed_stop_loss_gross_roi_pct": 5,
        "forward_max_positions": 10,
        "forward_max_position_margin_pct": 8,
        "forward_max_portfolio_margin_pct": 80,
        "forward_max_correlated_margin_pct": 40,
        "forward_correlation_threshold": 0.8,
    }

    metrics = _simulate(
        VARIANT_D,
        histories,
        timestamps,
        60,
        70,
        config,
        {"ALT/USDT:USDT": []},
        prepared,
        fee_rate=0.0,
        slippage_bps=0.0,
    )

    assert metrics["completed_trades"] == 1
    assert metrics["trades"][0]["exit_reason"] == "fixed_take_profit"
    assert metrics["trades"][0]["exit_price"] == pytest.approx(98.0)


def test_long_replay_uses_long_pnl_direction_and_matching_costs():
    timestamps = [0, 900_000, 1_800_000]
    histories = {
        "ALT/USDT:USDT": [
            [0, 100, 100, 100, 100, 1],
            [900_000, 100, 103, 99.95, 101, 1],
            [1_800_000, 101, 102, 100.5, 101, 1],
        ]
    }
    reference = [{
        "symbol": "ALT/USDT:USDT",
        "entry_at": "1970-01-01T00:15:00+00:00",
        "entry_price": 100.0,
        "signal_close": 100.0,
        "entry_score": 90.0,
        "margin": 8.0,
        "leverage": 5.0,
        "exit_mode": "fixed",
    }]
    config = {
        "starting_active_capital": 8.0,
        "leverage": 5,
        "trailing_activation_gross_roi_pct": 5,
        "trailing_distance_pct": 0.6,
        "emergency_stop_gross_roi_pct": 5,
        "paper_fixed_take_profit_gross_roi_pct": 10,
        "paper_fixed_stop_loss_gross_roi_pct": 5,
    }

    metrics = _simulate_signal_replay(
        reference,
        histories,
        timestamps,
        len(timestamps),
        config,
        {"ALT/USDT:USDT": []},
        direction="long",
        fee_rate=0.001,
        slippage_bps=5,
    )
    trade = metrics["trades"][0]

    assert trade["exit_reason"] == "fixed_take_profit"
    assert trade["exit_price"] == pytest.approx(102.0)
    assert trade["gross_pnl"] == pytest.approx(0.8)
    assert trade["entry_fee"] == pytest.approx(0.04)
    assert trade["exit_fee"] == pytest.approx(0.0408)
    assert trade["slippage"] == pytest.approx(0.0404)
    assert trade["funding_paid"] == 0.0
    assert trade["net_pnl"] == pytest.approx(0.6788)


def test_long_replay_applies_adverse_stop_and_no_trade_baseline():
    timestamps = [0, 900_000, 1_800_000]
    histories = {
        "ALT/USDT:USDT": [
            [0, 100, 100, 100, 100, 1],
            [900_000, 100, 100.1, 98.8, 99.9, 1],
            [1_800_000, 99.9, 100, 99.9, 100, 1],
        ]
    }
    reference = [{
        "symbol": "ALT/USDT:USDT",
        "entry_at": "1970-01-01T00:15:00+00:00",
        "entry_price": 100.0,
        "signal_close": 100.0,
        "entry_score": 90.0,
        "margin": 8.0,
        "leverage": 5.0,
        "exit_mode": "trailing",
    }]
    config = {
        "starting_active_capital": 8.0,
        "leverage": 5,
        "trailing_activation_gross_roi_pct": 5,
        "trailing_distance_pct": 0.6,
        "emergency_stop_gross_roi_pct": 5,
        "paper_fixed_take_profit_gross_roi_pct": 10,
        "paper_fixed_stop_loss_gross_roi_pct": 5,
    }
    metrics = _simulate_signal_replay(
        reference,
        histories,
        timestamps,
        len(timestamps),
        config,
        {"ALT/USDT:USDT": []},
        direction="long",
        fee_rate=0.0,
        slippage_bps=0.0,
    )
    cash = _simulate_signal_replay(
        reference,
        histories,
        timestamps,
        len(timestamps),
        config,
        {},
        direction="no_trade",
        fee_rate=0.0,
        slippage_bps=0.0,
    )

    assert metrics["trades"][0]["exit_reason"] == "emergency_stop"
    assert metrics["trades"][0]["exit_price"] == pytest.approx(99.0)
    assert metrics["trades"][0]["gross_pnl"] == pytest.approx(-0.4)
    assert metrics["trades"][0]["net_pnl"] == pytest.approx(-0.4)
    assert cash["completed_trades"] == 0
    assert cash["signals_replayed"] == 1
    assert cash["net_pnl"] == 0
