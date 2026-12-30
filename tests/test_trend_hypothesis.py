import copy

import numpy as np
import pandas as pd
import pytest

from crypto_short_bot.trend_hypothesis import (
    FROZEN_CONFIG,
    _BAR_MS,
    _anchors,
    _candidate_events,
    _forward_outcome,
    _funding_cash,
    _simulate_trades,
    freeze_configuration,
)


def test_hypothesis_freeze_is_immutable_and_idempotent(tmp_path):
    database = tmp_path / "hypothesis.db"
    first = freeze_configuration(database, frozen_at="2026-12-25T00:00:00+00:00")
    second = freeze_configuration(database, frozen_at="2026-12-26T00:00:00+00:00")

    assert first["created_now"]
    assert not second["created_now"]
    assert second["frozen_at"] == first["frozen_at"]
    assert second["config_sha256"] == first["config_sha256"]

    changed = copy.deepcopy(FROZEN_CONFIG)
    changed["forward_horizons_hours"].append(24)
    with pytest.raises(RuntimeError, match="differs from the stored freeze"):
        freeze_configuration(database, config=changed)


def test_forward_outcome_uses_exact_completed_candle_horizon():
    closes = np.array([100.0 + index * 0.5 for index in range(17)])
    frame = pd.DataFrame(
        {
            "timestamp": np.arange(17, dtype="int64") * _BAR_MS,
            "open": closes,
            "high": closes + 1,
            "low": closes - 1,
            "close": closes,
            "volume": np.ones(17),
        }
    )

    outcome = _forward_outcome(
        frame,
        {"index": 0, "direction": 1, "anchor_ms": _BAR_MS},
        4,
    )

    assert outcome["end_ms"] == 17 * _BAR_MS
    assert outcome["raw_return"] == pytest.approx(0.08)
    assert outcome["directional_return"] == pytest.approx(0.08)


def test_forward_outcome_rejects_a_gap_inside_the_fixed_horizon():
    closes = np.array([100.0 + index * 0.5 for index in range(17)])
    timestamps = np.arange(17, dtype="int64") * _BAR_MS
    timestamps[5:] += _BAR_MS
    frame = pd.DataFrame(
        {
            "timestamp": timestamps,
            "open": closes,
            "high": closes + 1,
            "low": closes - 1,
            "close": closes,
            "volume": np.ones(17),
        }
    )

    outcome = _forward_outcome(
        frame,
        {"index": 0, "direction": 1, "anchor_ms": _BAR_MS},
        4,
    )

    assert outcome is None


def test_forward_outcomes_cannot_cross_chronological_period_boundary():
    closes = np.array([100.0 + index * 0.1 for index in range(49)])
    frame = pd.DataFrame(
        {
            "timestamp": np.arange(49, dtype="int64") * _BAR_MS,
            "open": closes,
            "high": closes + 1,
            "low": closes - 1,
            "close": closes,
            "volume": np.ones(49),
        }
    )
    anchor = _BAR_MS
    event = {
        "anchor_ms": anchor,
        "symbol": "BTC/USDT:USDT",
        "index": 0,
        "direction": 1,
    }

    observations = _candidate_events(
        {"BTC/USDT:USDT": frame},
        {anchor: [event]},
        {
            "training": (0, 17 * _BAR_MS),
            "validation": (17 * _BAR_MS, 100 * _BAR_MS),
            "untouched_test": (100 * _BAR_MS, 200 * _BAR_MS),
        },
    )

    assert [row["horizon_hours"] for row in observations["training"]] == [4]
    assert observations["validation"] == []
    assert observations["untouched_test"] == []


def test_anchor_schedule_requires_complete_synchronized_market_features():
    first_anchor = 1_767_225_600_000
    anchors = [first_anchor, first_anchor + 12 * 3_600_000,
               first_anchor + 24 * 3_600_000]

    def frame_for(symbol):
        incomplete = symbol.startswith("ETH")
        return pd.DataFrame(
            {
                "timestamp": [anchor - _BAR_MS for anchor in anchors],
                "open": [100.0] * len(anchors),
                "high": [101.0] * len(anchors),
                "low": [99.0] * len(anchors),
                "close": [100.0] * len(anchors),
                "volume": [1.0] * len(anchors),
                "signal_direction": [1, 0, 0],
                "4h_strength": [1.0, np.nan if incomplete else 1.0, 1.0],
                "6h_strength": [1.0, 1.0, 1.0],
                "4h_atr": [2.0] * len(anchors),
                "turnover_24h_proxy": [10_000_000.0] * len(anchors),
                "4h_direction": [1] * len(anchors),
                "6h_direction": [1] * len(anchors),
            }
        )

    schedule, candidates, market_rows = _anchors(
        {
            "BTC/USDT:USDT": frame_for("BTC"),
            "ETH/USDT:USDT": frame_for("ETH"),
        }
    )

    assert schedule == [anchors[0], anchors[2]]
    assert candidates[anchors[0]][0]["symbol"] == "BTC/USDT:USDT"
    assert len(market_rows[anchors[0]]) == 2
    assert anchors[1] not in market_rows


def test_missing_funding_history_is_unknown_not_zero():
    frame = pd.DataFrame(
        {"timestamp": [0], "close": [100.0]}
    )

    funding, matched = _funding_cash(
        "BTC/USDT:USDT",
        1,
        0.1,
        frame,
        _BAR_MS,
        2 * _BAR_MS,
        {},
    )

    assert funding is None
    assert matched == 0


def test_costed_simulation_keeps_after_funding_metrics_unknown_without_rates():
    closes = np.array([100.0 + index * 0.5 for index in range(17)])
    frame = pd.DataFrame(
        {
            "timestamp": np.arange(17, dtype="int64") * _BAR_MS,
            "open": closes,
            "high": closes + 1,
            "low": closes - 1,
            "close": closes,
            "volume": np.ones(17),
        }
    )
    anchor = _BAR_MS
    event = {
        "anchor_ms": anchor,
        "symbol": "BTC/USDT:USDT",
        "index": 0,
        "direction": 1,
        "atr_4h": 2.0,
        "btc_regime": "BULL",
    }

    metrics = _simulate_trades(
        period_name="test",
        period=(0, 40 * _BAR_MS),
        horizon_hours=4,
        selected_events={anchor: event},
        signals={"BTC/USDT:USDT": frame},
        funding_rates={},
        variant="trend",
    )

    assert metrics["completed_trades"] == 1
    assert metrics["net_pnl_after_funding"] is None
    assert metrics["net_return_pct_of_starting_capital_after_funding"] is None
    assert metrics["maximum_drawdown_pct_after_funding"] is None
    assert metrics["net_pnl_before_funding"] > 0
    assert metrics["maximum_drawdown_pct_before_funding"] == 0
