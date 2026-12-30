from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from .research_backtest import _trend_signals
from .research_strategies import (
    E_CONFIG,
    STRATEGY_E,
    candles_frame,
    config_hash,
)
from .storage import data_path


HYPOTHESIS_ID = "e_higher_timeframe_trend_continuation_v1"
SOURCE_DATABASE = data_path("crypto_short_bot.db")
HYPOTHESIS_DATABASE = data_path("strategy_e_forward.db")
_BAR_MS = 15 * 60_000
_PRIOR_E_TEST_END_MS = 1_797_951_600_000
_DATA_SNAPSHOT_END_MS = 1_798_202_700_000

FROZEN_CONFIG = {
    "hypothesis_id": HYPOTHESIS_ID,
    "hypothesis": (
        "When BTC or ETH has the existing Strategy E aligned 4h/6h trend signal, "
        "its trend direction predicts subsequent movement over 4, 8, and 12 hours."
    ),
    "markets": ["BTC/USDT:USDT", "ETH/USDT:USDT"],
    "source": "Existing BingX public 15m OHLCV cache; no synthetic candles.",
    "source_e_config_sha256": config_hash(E_CONFIG),
    "signal_definition": {
        "implementation": "crypto_short_bot.research_backtest._trend_signals",
        "completed_timeframes": ["4h", "6h"],
        "higher_timeframe_candle_rule": (
            "UTC epoch-aligned resampling; every constituent 15m candle must exist; "
            "higher-timeframe close must be at or before decision time."
        ),
        "ema_fast": 20,
        "ema_slow": 50,
        "price_alignment": (
            "LONG only when close > EMA20 > EMA50 on both 4h and 6h; "
            "SHORT only when close < EMA20 < EMA50 on both."
        ),
        "momentum": (
            "Three completed higher-timeframe bars; both 4h and 6h momentum "
            "must have the same sign as the aligned trend."
        ),
        "atr_period": 14,
        "minimum_trend_strength_atr": 0.25,
        "liquidity_filter": {
            "minimum_usdt": 5_000_000,
            "proxy": "rolling 96 completed 15m bars: sum(volume * close)",
            "limitation": "OHLCV volume is a proxy, not historical quote turnover.",
        },
        "all_thresholds": "Existing E parameters; no parameter search or refitting.",
    },
    "observation_schedule": {
        "utc_anchors": ["00:00", "12:00"],
        "maximum_horizon_hours": 12,
        "same_market_overlap_policy": (
            "One signal observation per market per 12h anchor; the 12h maximum "
            "forward window ends before the next anchor."
        ),
        "cross_market_dependence": (
            "BTC and ETH observations sharing a UTC date are one inference cluster."
        ),
    },
    "forward_horizons_hours": [4, 8, 12],
    "outcome_definition": {
        "price_return": "future completed 15m close / signal completed close - 1",
        "favorable_adverse": (
            "Direction-adjusted maximum high and minimum low over future bars."
        ),
    },
    "baselines": {
        "opposite_direction": "Negate the frozen trend direction on the same event.",
        "no_skill": "50% directional accuracy and 0% expected underlying return.",
        "matched_buy_and_hold": (
            "Long underlying return over the same signal and horizon, regardless "
            "of trend direction."
        ),
        "time_matched_market": (
            "Long underlying return over every eligible 12h anchor, including "
            "anchors without a Strategy E signal."
        ),
    },
    "chronology": {
        "train_validation_split": "70% / 30% of eligible anchors before prior E test.",
        "prior_e_test_end_exclusive_ms": _PRIOR_E_TEST_END_MS,
        "untouched_test_start_inclusive_ms": _PRIOR_E_TEST_END_MS,
        "data_snapshot_end_inclusive_ms": _DATA_SNAPSHOT_END_MS,
        "test_boundary_rule": (
            "Do not include a forward outcome that crosses its period end or the "
            "frozen data snapshot end."
        ),
    },
    "confidence": {
        "method": "Bootstrap whole UTC-date clusters with replacement.",
        "replicates": 4000,
        "seed": 20261225,
        "minimum_clusters_for_interval": 10,
    },
    "execution_assumptions": {
        "entry": "Next 15m candle open after signal decision time.",
        "exit": "Fixed 4h, 8h, or 12h horizon, unless the frozen 2x 4h ATR stop hits.",
        "position_sizing": {
            "risk_fraction": E_CONFIG["risk_fraction_per_trade"],
            "stop_distance": "2.0 * signal 4h ATR",
            "maximum_notional_fraction": E_CONFIG["maximum_notional_fraction"],
            "starting_capital_usdt": 8.0,
            "one_open_position": True,
            "daily_loss_limit_pct": 10.0,
            "consecutive_loss_pause_count": 3,
            "consecutive_loss_pause_seconds": 1800,
        },
        "taker_fee_per_side": 0.0005,
        "spread_round_trip_bps": 2.0,
        "slippage_bps_per_side": 5.0,
        "funding": (
            "Use genuine BingX historical funding-rate settlements if the public "
            "endpoint returns complete data; otherwise report net before funding "
            "and funding status as unknown."
        ),
        "execution_scope": (
            "Simulation only; no exchange order creation or Mainnet execution."
        ),
    },
    "not_permitted": [
        "No threshold optimization using validation or test results.",
        "No parameter changes after inspecting test outcomes.",
        "No claims of profitability from a small or dependent sample.",
    ],
}


def canonical_json(value: dict) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def configuration_hash(config: dict = FROZEN_CONFIG) -> str:
    return hashlib.sha256(canonical_json(config).encode("utf-8")).hexdigest()


def freeze_configuration(
    database_path: str | Path = HYPOTHESIS_DATABASE,
    *,
    config: dict = FROZEN_CONFIG,
    frozen_at: str | None = None,
) -> dict:
    """Persist the immutable protocol before reading forward outcomes."""
    digest = configuration_hash(config)
    frozen_at = frozen_at or datetime.now(timezone.utc).isoformat()
    connection = sqlite3.connect(str(database_path), timeout=30)
    try:
        connection.execute("PRAGMA busy_timeout=30000")
        connection.execute(
            "CREATE TABLE IF NOT EXISTS research_hypothesis_freezes ("
            "hypothesis_id TEXT PRIMARY KEY, config_json TEXT NOT NULL, "
            "config_sha256 TEXT NOT NULL, frozen_at TEXT NOT NULL)"
        )
        connection.execute(
            "CREATE TABLE IF NOT EXISTS research_hypothesis_runs ("
            "run_id TEXT PRIMARY KEY, hypothesis_id TEXT NOT NULL, "
            "run_at TEXT NOT NULL, config_sha256 TEXT NOT NULL, "
            "report_json TEXT NOT NULL, "
            "FOREIGN KEY(hypothesis_id) "
            "REFERENCES research_hypothesis_freezes(hypothesis_id))"
        )
        existing = connection.execute(
            "SELECT config_json,config_sha256,frozen_at "
            "FROM research_hypothesis_freezes WHERE hypothesis_id=?",
            (str(config["hypothesis_id"]),),
        ).fetchone()
        encoded = canonical_json(config)
        if existing:
            if existing[0] != encoded or existing[1] != digest:
                raise RuntimeError(
                    "frozen hypothesis configuration differs from the stored freeze"
                )
            connection.commit()
            return {
                "hypothesis_id": config["hypothesis_id"],
                "config_sha256": digest,
                "frozen_at": existing[2],
                "created_now": False,
            }
        connection.execute(
            "INSERT INTO research_hypothesis_freezes "
            "(hypothesis_id,config_json,config_sha256,frozen_at) "
            "VALUES (?,?,?,?)",
            (config["hypothesis_id"], encoded, digest, frozen_at),
        )
        connection.commit()
        return {
            "hypothesis_id": config["hypothesis_id"],
            "config_sha256": digest,
            "frozen_at": frozen_at,
            "created_now": True,
        }
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def _read_market_data() -> tuple[dict[str, pd.DataFrame], str, dict]:
    uri = f"{SOURCE_DATABASE.resolve().as_uri()}?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=30)
    try:
        connection.execute("BEGIN")
        rows = connection.execute(
            "SELECT symbol,timestamp,open,high,low,close,volume "
            "FROM historical_ohlcv WHERE timeframe='15m' "
            "AND symbol IN (?,?) AND timestamp+?<=? "
            "ORDER BY symbol,timestamp",
            (
                "BTC/USDT:USDT",
                "ETH/USDT:USDT",
                _BAR_MS,
                _DATA_SNAPSHOT_END_MS,
            ),
        ).fetchall()
    finally:
        connection.close()
    grouped: dict[str, list[list]] = {}
    data_digest = hashlib.sha256()
    for symbol, timestamp, open_, high, low, close, volume in rows:
        values = [
            str(symbol),
            int(timestamp),
            float(open_),
            float(high),
            float(low),
            float(close),
            float(volume),
        ]
        data_digest.update(canonical_json({"row": values}).encode("utf-8"))
        grouped.setdefault(str(symbol), []).append(list(values[1:]))
    frames = {
        symbol: candles_frame(candles, timeframe_minutes=15)
        for symbol, candles in grouped.items()
    }
    coverage = {}
    for symbol, frame in frames.items():
        timestamps = frame["timestamp"].astype("int64").to_numpy()
        gaps = np.diff(timestamps) != _BAR_MS if len(timestamps) > 1 else np.array([])
        coverage[symbol] = {
            "bars": int(len(frame)),
            "first_open_ms": int(timestamps[0]) if len(timestamps) else None,
            "last_open_ms": int(timestamps[-1]) if len(timestamps) else None,
            "gap_count": int(gaps.sum()),
            "source_schema_has_row_level_source": False,
        }
    if set(frames) != set(FROZEN_CONFIG["markets"]):
        raise RuntimeError("genuine BTC and ETH 15m histories are both required")
    if not frames["BTC/USDT:USDT"]["timestamp"].equals(
        frames["ETH/USDT:USDT"]["timestamp"]
    ):
        raise RuntimeError("BTC and ETH 15m timestamps are not synchronized")
    return frames, data_digest.hexdigest(), coverage


def _anchors(
    signals: dict[str, pd.DataFrame],
) -> tuple[list[int], dict[int, list[dict]], dict[int, list[dict]]]:
    rows_by_anchor: dict[int, list[dict]] = {}
    market_rows: dict[int, list[dict]] = {}
    close_indices: dict[str, dict[int, int]] = {}
    for symbol, frame in signals.items():
        if frame.empty:
            continue
        closes_at = frame["timestamp"].astype("int64").to_numpy() + _BAR_MS
        indices = {}
        for index, anchor in enumerate(closes_at):
            anchor = int(anchor)
            if anchor % (12 * 3_600_000):
                continue
            indices[anchor] = int(index)
        close_indices[symbol] = indices
    schedule = sorted(
        set.intersection(
            *(set(indices) for indices in close_indices.values())
        )
    )
    btc_frame = signals["BTC/USDT:USDT"]
    for anchor in schedule.copy():
        candidates = []
        market_events = []
        complete_anchor = True
        for symbol in FROZEN_CONFIG["markets"]:
            index = close_indices[symbol][anchor]
            row = signals[symbol].iloc[index]
            required = (
                row["4h_strength"],
                row["6h_strength"],
                row["4h_atr"],
                row["turnover_24h_proxy"],
                row["4h_direction"],
                row["6h_direction"],
            )
            if not all(np.isfinite(float(value)) for value in required):
                complete_anchor = False
                break
            event = {
                "anchor_ms": anchor,
                "symbol": symbol,
                "index": index,
                "direction": int(row["signal_direction"]),
                "btc_regime": "UNKNOWN",
                "strength": float(min(row["4h_strength"], row["6h_strength"])),
                "atr_4h": float(row["4h_atr"]),
                "signal_close": float(row["close"]),
            }
            market_events.append(event)
            if event["direction"] != 0:
                candidates.append(event)
        if not complete_anchor:
            schedule.remove(anchor)
            continue
        btc_event = next(
            event for event in market_events
            if event["symbol"] == "BTC/USDT:USDT"
        )
        btc_row = btc_frame.iloc[btc_event["index"]]
        btc_four = int(btc_row["4h_direction"])
        btc_six = int(btc_row["6h_direction"])
        regime = (
            "BULL"
            if btc_four == btc_six == 1
            else "BEAR"
            if btc_four == btc_six == -1
            else "RANGE_OR_MIXED"
        )
        for event in market_events:
            event["btc_regime"] = regime
        market_rows[anchor] = market_events
        if candidates:
            rows_by_anchor[anchor] = candidates
    return schedule, rows_by_anchor, market_rows


def _forward_outcome(
    frame: pd.DataFrame,
    event: dict,
    horizon_hours: int,
) -> dict | None:
    horizon_bars = int(horizon_hours * 60 / 15)
    index = int(event["index"])
    if index < 0:
        return None
    end_index = index + horizon_bars
    if end_index >= len(frame):
        return None
    signal_close = float(frame.iloc[index]["close"])
    future = frame.iloc[index + 1:end_index + 1]
    if len(future) != horizon_bars or signal_close <= 0:
        return None
    timestamps = frame.iloc[index:end_index + 1]["timestamp"].to_numpy(
        dtype="float64"
    )
    if (
        not np.isfinite(timestamps).all()
        or not np.all(np.diff(timestamps) == _BAR_MS)
    ):
        return None
    end_close = float(frame.iloc[end_index]["close"])
    raw_return = end_close / signal_close - 1.0
    direction = int(event["direction"])
    if direction > 0:
        favorable = float(future["high"].max()) / signal_close - 1.0
        adverse = float(future["low"].min()) / signal_close - 1.0
    else:
        favorable = signal_close / float(future["low"].min()) - 1.0
        adverse = signal_close / float(future["high"].max()) - 1.0
    return {
        **event,
        "horizon_hours": int(horizon_hours),
        "end_ms": int(frame.iloc[end_index]["timestamp"]) + _BAR_MS,
        "raw_return": float(raw_return),
        "directional_return": float(direction * raw_return),
        "favorable_excursion": favorable,
        "adverse_excursion": adverse,
        "buy_hold_return": float(raw_return),
        "opposite_direction_return": float(-direction * raw_return),
    }


def _bootstrap_ci(
    observations: list[dict],
    value_key: str,
    *,
    seed: int,
    replicates: int,
    minimum_clusters: int,
) -> dict:
    by_day: dict[str, list[float]] = {}
    for item in observations:
        day = datetime.fromtimestamp(
            item["anchor_ms"] / 1000, timezone.utc
        ).date().isoformat()
        by_day.setdefault(day, []).append(float(item[value_key]))
    clusters = list(by_day.values())
    if len(clusters) < minimum_clusters:
        return {
            "lower_95": None,
            "upper_95": None,
            "clusters": len(clusters),
            "status": "INSUFFICIENT_INDEPENDENT_UTC_DAYS",
        }
    rng = np.random.default_rng(seed)
    estimates = np.empty(replicates, dtype="float64")
    for index in range(replicates):
        sample = rng.integers(0, len(clusters), size=len(clusters))
        values = [value for cluster_index in sample for value in clusters[cluster_index]]
        estimates[index] = float(np.mean(values))
    low, high = np.quantile(estimates, [0.025, 0.975])
    return {
        "lower_95": float(low),
        "upper_95": float(high),
        "clusters": len(clusters),
        "status": "UTC_DATE_CLUSTER_BOOTSTRAP",
    }


def _summarize_events(
    observations: list[dict],
    *,
    config: dict = FROZEN_CONFIG,
) -> dict:
    if not observations:
        return {
            "raw_asset_observations": 0,
            "independent_12h_blocks": 0,
            "independent_utc_days": 0,
            "directional_accuracy_pct": None,
            "average_directional_return_pct": None,
            "median_directional_return_pct": None,
            "average_favorable_excursion_pct": None,
            "average_adverse_excursion_pct": None,
            "confidence_intervals": {},
        }
    accuracy_values = [
        1.0 if row["directional_return"] > 0 else
        0.5 if row["directional_return"] == 0 else 0.0
        for row in observations
    ]
    directional = np.array(
        [row["directional_return"] for row in observations], dtype="float64"
    )
    returns = np.array([row["raw_return"] for row in observations], dtype="float64")
    dates = {
        datetime.fromtimestamp(row["anchor_ms"] / 1000, timezone.utc)
        .date()
        .isoformat()
        for row in observations
    }
    return {
        "raw_asset_observations": len(observations),
        "independent_12h_blocks": len(
            {int(row["anchor_ms"]) for row in observations}
        ),
        "independent_utc_days": len(dates),
        "directional_accuracy_pct": 100.0 * float(np.mean(accuracy_values)),
        "average_forward_underlying_return_pct": 100.0 * float(np.mean(returns)),
        "median_forward_underlying_return_pct": 100.0 * float(np.median(returns)),
        "average_directional_return_pct": 100.0 * float(np.mean(directional)),
        "median_directional_return_pct": 100.0 * float(np.median(directional)),
        "average_buy_hold_return_pct": 100.0 * float(
            np.mean([row["buy_hold_return"] for row in observations])
        ),
        "average_opposite_direction_return_pct": 100.0 * float(
            np.mean([row["opposite_direction_return"] for row in observations])
        ),
        "average_favorable_excursion_pct": 100.0 * float(
            np.mean([row["favorable_excursion"] for row in observations])
        ),
        "average_adverse_excursion_pct": 100.0 * float(
            np.mean([row["adverse_excursion"] for row in observations])
        ),
        "no_skill_directional_accuracy_pct": 50.0,
        "no_skill_expected_return_pct": 0.0,
        "confidence_intervals": {
            "directional_accuracy_pct": _bootstrap_ci(
                [
                    {**row, "accuracy": accuracy_values[index]}
                    for index, row in enumerate(observations)
                ],
                "accuracy",
                seed=int(config["confidence"]["seed"]),
                replicates=int(config["confidence"]["replicates"]),
                minimum_clusters=int(
                    config["confidence"]["minimum_clusters_for_interval"]
                ),
            ),
            "average_directional_return_pct": _bootstrap_ci(
                observations,
                "directional_return",
                seed=int(config["confidence"]["seed"]) + 1,
                replicates=int(config["confidence"]["replicates"]),
                minimum_clusters=int(
                    config["confidence"]["minimum_clusters_for_interval"]
                ),
            ),
        },
    }


def _time_matched_market_baseline(
    *,
    period: tuple[int, int],
    horizon_hours: int,
    schedule: list[int],
    market_rows: dict[int, list[dict]],
    signals: dict[str, pd.DataFrame],
) -> dict:
    observations = []
    horizon_bars = int(horizon_hours * 60 / 15)
    for anchor in schedule:
        if not period[0] <= anchor < period[1]:
            continue
        for event in market_rows.get(anchor, []):
            frame = signals[event["symbol"]]
            index = int(event["index"])
            end_index = index + horizon_bars
            if end_index >= len(frame):
                continue
            end_ms = int(frame.iloc[end_index]["timestamp"]) + _BAR_MS
            if end_ms > period[1] or end_ms > _DATA_SNAPSHOT_END_MS:
                continue
            start_price = float(frame.iloc[index]["close"])
            future_price = float(frame.iloc[end_index]["close"])
            if start_price <= 0:
                continue
            observations.append(
                {
                    "anchor_ms": anchor,
                    "raw_return": future_price / start_price - 1.0,
                }
            )
    if not observations:
        return {
            "observations": 0,
            "independent_12h_blocks": 0,
            "independent_utc_days": 0,
            "buy_hold_directional_accuracy_pct": None,
            "average_buy_hold_return_pct": None,
            "median_buy_hold_return_pct": None,
            "average_return_ci_95": {
                "lower_95": None,
                "upper_95": None,
                "clusters": 0,
                "status": "NO_OBSERVATIONS",
            },
        }
    values = np.array([row["raw_return"] for row in observations], dtype="float64")
    days = {
        datetime.fromtimestamp(row["anchor_ms"] / 1000, timezone.utc)
        .date()
        .isoformat()
        for row in observations
    }
    return {
        "observations": len(observations),
        "independent_12h_blocks": len(
            {row["anchor_ms"] for row in observations}
        ),
        "independent_utc_days": len(days),
        "buy_hold_directional_accuracy_pct": 100.0 * float(
            np.mean(
                [
                    1.0 if value > 0 else 0.5 if value == 0 else 0.0
                    for value in values
                ]
            )
        ),
        "average_buy_hold_return_pct": 100.0 * float(np.mean(values)),
        "median_buy_hold_return_pct": 100.0 * float(np.median(values)),
        "no_skill_directional_accuracy_pct": 50.0,
        "no_skill_expected_return_pct": 0.0,
        "average_return_ci_95": _bootstrap_ci(
            observations,
            "raw_return",
            seed=int(FROZEN_CONFIG["confidence"]["seed"]) + 2,
            replicates=int(FROZEN_CONFIG["confidence"]["replicates"]),
            minimum_clusters=int(
                FROZEN_CONFIG["confidence"]["minimum_clusters_for_interval"]
            ),
        ),
    }


def _periods(schedule: list[int]) -> dict[str, tuple[int, int]]:
    pretest = [
        anchor for anchor in schedule if anchor < _PRIOR_E_TEST_END_MS
    ]
    if len(pretest) < 20:
        raise RuntimeError("insufficient pre-test anchors for chronological split")
    validation_index = max(1, int(len(pretest) * 0.70))
    validation_start = pretest[validation_index]
    return {
        "training": (pretest[0], validation_start),
        "validation": (validation_start, _PRIOR_E_TEST_END_MS),
        "untouched_test": (
            _PRIOR_E_TEST_END_MS,
            _DATA_SNAPSHOT_END_MS,
        ),
    }


def _assign_period(anchor_ms: int, periods: dict) -> str | None:
    for name, (start, end) in periods.items():
        if start <= anchor_ms < end:
            return name
    return None


def _candidate_events(
    signals: dict[str, pd.DataFrame],
    rows_by_anchor: dict[int, list[dict]],
    periods: dict[str, tuple[int, int]],
) -> dict[str, list[dict]]:
    result = {name: [] for name in periods}
    for anchor, candidates in rows_by_anchor.items():
        period_name = _assign_period(anchor, periods)
        if period_name is None:
            continue
        for event in candidates:
            frame = signals[event["symbol"]]
            for horizon in FROZEN_CONFIG["forward_horizons_hours"]:
                outcome = _forward_outcome(frame, event, int(horizon))
                if outcome is None:
                    continue
                if outcome["end_ms"] > periods[period_name][1]:
                    continue
                if outcome["end_ms"] > _DATA_SNAPSHOT_END_MS:
                    continue
                outcome["period"] = period_name
                outcome["anchor_at"] = datetime.fromtimestamp(
                    anchor / 1000, timezone.utc
                ).isoformat()
                result[period_name].append(outcome)
    return result


def _trade_event_candidates(
    rows_by_anchor: dict[int, list[dict]],
) -> dict[int, dict]:
    selected = {}
    for anchor, candidates in rows_by_anchor.items():
        if not candidates:
            continue
        selected[anchor] = max(
            candidates,
            key=lambda row: (
                float(row["strength"]),
                row["symbol"] == "BTC/USDT:USDT",
            ),
        )
    return selected


def _funding_cash(
    symbol: str,
    direction: int,
    quantity: float,
    frame: pd.DataFrame,
    entry_ms: int,
    exit_ms: int,
    rates: dict[str, list[dict]],
) -> tuple[float | None, int]:
    items = rates.get(symbol)
    if items is None:
        return None, 0
    timestamps = frame["timestamp"].astype("int64").to_numpy() + _BAR_MS
    cash, matched = 0.0, 0
    for row in items:
        rate_ms = int(row["timestamp"])
        if not entry_ms < rate_ms <= exit_ms:
            continue
        bar_index = int(np.searchsorted(timestamps, rate_ms, side="right") - 1)
        if bar_index < 0:
            return None, matched
        settlement_price = float(frame.iloc[bar_index]["close"])
        cash += -direction * quantity * settlement_price * float(row["fundingRate"])
        matched += 1
    return cash, matched


def _fetch_funding_rates(start_ms: int, end_ms: int) -> dict:
    """Public CCXT funding-rate history only; absence is reported, never imputed."""
    try:
        import ccxt

        exchange = ccxt.bingx(
            {
                "enableRateLimit": True,
                "timeout": 8000,
                "options": {"defaultType": "swap"},
            }
        )
        exchange.load_markets()
    except Exception as exc:
        return {
            "rates": {},
            "coverage": {},
            "error": f"public market metadata unavailable: {type(exc).__name__}",
        }
    rates: dict[str, list[dict]] = {}
    coverage = {}
    for symbol in FROZEN_CONFIG["markets"]:
        try:
            fetched = exchange.fetch_funding_rate_history(
                symbol,
                since=int(start_ms),
                limit=1000,
            )
            normalized = [
                {
                    "timestamp": int(row["timestamp"]),
                    "fundingRate": float(row["fundingRate"]),
                }
                for row in fetched
                if row.get("timestamp") is not None
                and row.get("fundingRate") is not None
                and int(row["timestamp"]) <= end_ms
            ]
            normalized.sort(key=lambda row: row["timestamp"])
            coverage[symbol] = {
                "rows": len(normalized),
                "first_timestamp_ms": (
                    normalized[0]["timestamp"] if normalized else None
                ),
                "last_timestamp_ms": (
                    normalized[-1]["timestamp"] if normalized else None
                ),
                "covers_requested_interval": bool(
                    normalized
                    and normalized[0]["timestamp"] <= start_ms + 24 * 3_600_000
                    and normalized[-1]["timestamp"] >= end_ms - 24 * 3_600_000
                ),
            }
            if coverage[symbol]["covers_requested_interval"]:
                rates[symbol] = normalized
        except Exception as exc:
            coverage[symbol] = {
                "rows": 0,
                "covers_requested_interval": False,
                "error": type(exc).__name__,
            }
    return {"rates": rates, "coverage": coverage, "error": None}


def _simulate_trades(
    *,
    period_name: str,
    period: tuple[int, int],
    horizon_hours: int,
    selected_events: dict[int, dict],
    signals: dict[str, pd.DataFrame],
    funding_rates: dict[str, list[dict]],
    variant: str,
) -> dict:
    equity = 8.0
    equity_before_funding = equity
    peak_before_funding = equity
    max_drawdown_before_funding = 0.0
    equity_after_funding = equity
    peak_after_funding = equity
    max_drawdown_after_funding = 0.0
    funding_complete = True
    trades = []
    daily_pnl: dict[str, float] = {}
    consecutive_losses = 0
    paused_until = 0
    position_open_until = 0
    for anchor in sorted(selected_events):
        if not period[0] <= anchor < period[1]:
            continue
        event = selected_events[anchor]
        frame = signals[event["symbol"]]
        index = int(event["index"])
        entry_index = index + 1
        horizon_bars = int(horizon_hours * 60 / 15)
        target_index = entry_index + horizon_bars - 1
        if target_index >= len(frame):
            continue
        entry_at = int(frame.iloc[entry_index]["timestamp"])
        exit_at_limit = int(frame.iloc[target_index]["timestamp"]) + _BAR_MS
        if exit_at_limit > period[1] or exit_at_limit > _DATA_SNAPSHOT_END_MS:
            continue
        day = datetime.fromtimestamp(anchor / 1000, timezone.utc).date().isoformat()
        if entry_at < max(paused_until, position_open_until):
            continue
        if daily_pnl.get(day, 0.0) <= -8.0 * 0.10:
            continue
        base_direction = int(event["direction"])
        direction = (
            base_direction
            if variant == "trend"
            else -base_direction
            if variant == "opposite"
            else 1
        )
        entry_price = float(frame.iloc[entry_index]["open"])
        atr = float(event["atr_4h"])
        stop_distance = 2.0 * atr
        if not np.isfinite(entry_price) or not np.isfinite(stop_distance) or min(
            entry_price, stop_distance
        ) <= 0:
            continue
        risk_budget = equity * 0.005
        quantity = min(
            risk_budget / stop_distance,
            equity * 0.25 / entry_price,
        )
        if quantity <= 0 or not np.isfinite(quantity):
            continue
        entry_notional = entry_price * quantity
        stop_price = (
            entry_price - stop_distance
            if direction > 0
            else entry_price + stop_distance
        )
        exit_price = float(frame.iloc[target_index]["close"])
        exit_at = exit_at_limit
        exit_reason = "fixed_horizon"
        for bar_index in range(entry_index, target_index + 1):
            bar = frame.iloc[bar_index]
            bar_open = float(bar["open"])
            stop_hit = (
                float(bar["low"]) <= stop_price
                if direction > 0
                else float(bar["high"]) >= stop_price
            )
            if stop_hit:
                exit_price = (
                    min(bar_open, stop_price)
                    if direction > 0
                    else max(bar_open, stop_price)
                )
                exit_at = int(bar["timestamp"]) + _BAR_MS
                exit_reason = "2x_4h_atr_protective_stop"
                break
        exit_notional = exit_price * quantity
        gross = (exit_price - entry_price) * quantity * direction
        fees = (
            entry_notional + exit_notional
        ) * float(FROZEN_CONFIG["execution_assumptions"]["taker_fee_per_side"])
        spread = (
            (entry_notional + exit_notional)
            / 2.0
            * float(FROZEN_CONFIG["execution_assumptions"]["spread_round_trip_bps"])
            / 10_000.0
        )
        slip = (
            entry_notional + exit_notional
        ) * float(
            FROZEN_CONFIG["execution_assumptions"]["slippage_bps_per_side"]
        ) / 10_000.0
        funding, settlements = _funding_cash(
            event["symbol"],
            direction,
            quantity,
            frame,
            entry_at,
            exit_at,
            funding_rates,
        )
        known_cost_net = gross - fees - spread - slip
        net = known_cost_net + funding if funding is not None else None
        pnl_for_state = net if net is not None else known_cost_net
        equity = max(0.0, equity + pnl_for_state)
        equity_before_funding = max(
            0.0, equity_before_funding + known_cost_net
        )
        peak_before_funding = max(peak_before_funding, equity_before_funding)
        max_drawdown_before_funding = max(
            max_drawdown_before_funding,
            (peak_before_funding - equity_before_funding) / peak_before_funding
            if peak_before_funding > 0
            else 0.0,
        )
        if net is None:
            funding_complete = False
        elif funding_complete:
            equity_after_funding = max(0.0, equity_after_funding + net)
            peak_after_funding = max(peak_after_funding, equity_after_funding)
            max_drawdown_after_funding = max(
                max_drawdown_after_funding,
                (peak_after_funding - equity_after_funding) / peak_after_funding
                if peak_after_funding > 0
                else 0.0,
            )
        daily_pnl[day] = daily_pnl.get(day, 0.0) + pnl_for_state
        consecutive_losses = consecutive_losses + 1 if pnl_for_state < 0 else 0
        if consecutive_losses >= 3:
            paused_until = exit_at + 1800_000
            consecutive_losses = 0
        position_open_until = exit_at
        trades.append(
            {
                "anchor_ms": anchor,
                "symbol": event["symbol"],
                "direction": "LONG" if direction > 0 else "SHORT",
                "entry_ms": entry_at,
                "exit_ms": exit_at,
                "entry_price": entry_price,
                "exit_price": exit_price,
                "notional": entry_notional,
                "gross_pnl": gross,
                "fees": fees,
                "spread_estimate": spread,
                "slippage_estimate": slip,
                "funding_cash": funding,
                "funding_settlements": settlements,
                "net_pnl": net,
                "net_pnl_before_funding": known_cost_net,
                "exit_reason": exit_reason,
                "btc_regime": event["btc_regime"],
            }
        )
    known = [trade for trade in trades if trade["net_pnl"] is not None]
    before_funding = [trade["net_pnl_before_funding"] for trade in trades]
    return {
        "completed_trades": len(trades),
        "wins_before_funding": sum(
            trade["net_pnl_before_funding"] > 0 for trade in trades
        ),
        "gross_pnl": float(sum(trade["gross_pnl"] for trade in trades)),
        "fees": float(sum(trade["fees"] for trade in trades)),
        "estimated_spread": float(
            sum(trade["spread_estimate"] for trade in trades)
        ),
        "estimated_slippage": float(
            sum(trade["slippage_estimate"] for trade in trades)
        ),
        "funding_cash": (
            float(sum(trade["funding_cash"] for trade in known))
            if len(known) == len(trades) and trades
            else None
        ),
        "funding_complete_trades": len(known),
        "net_pnl_after_funding": (
            float(sum(trade["net_pnl"] for trade in trades))
            if len(known) == len(trades)
            else None
        ),
        "net_pnl_before_funding": float(sum(before_funding)),
        "net_return_pct_of_starting_capital_before_funding": (
            100.0 * float(sum(before_funding)) / 8.0
        ),
        "net_return_pct_of_starting_capital_after_funding": (
            100.0 * float(sum(trade["net_pnl"] for trade in trades)) / 8.0
            if funding_complete
            else None
        ),
        "average_net_pnl_before_funding_per_trade": (
            float(np.mean(before_funding)) if before_funding else None
        ),
        "profit_factor_before_funding": (
            float(sum(x for x in before_funding if x > 0))
            / abs(float(sum(x for x in before_funding if x < 0)))
            if any(x < 0 for x in before_funding)
            else None
        ),
        "maximum_drawdown_pct_before_funding": (
            max_drawdown_before_funding * 100.0
        ),
        "maximum_drawdown_pct_after_funding": (
            max_drawdown_after_funding * 100.0
            if funding_complete
            else None
        ),
        "equity_at_period_end_before_funding": equity_before_funding,
        "equity_at_period_end_after_funding": (
            equity_after_funding if funding_complete else None
        ),
        "trades": trades,
        "period": {
            "start_ms": int(period[0]),
            "end_ms": int(period[1]),
            "label": period_name,
        },
        "funding_limitation": (
            "Net before funding is shown when any trade lacks genuine funding data."
        ),
    }


def run_hypothesis() -> dict:
    freeze = freeze_configuration()
    frames, dataset_hash, coverage = _read_market_data()
    signals = {
        symbol: _trend_signals(frame)
        for symbol, frame in frames.items()
    }
    schedule, rows_by_anchor, market_rows = _anchors(signals)
    periods = _periods(schedule)
    observations_by_period = _candidate_events(
        signals,
        rows_by_anchor,
        periods,
    )
    funding = _fetch_funding_rates(
        min(
            frame["timestamp"].astype("int64").min()
            for frame in frames.values()
        ),
        _DATA_SNAPSHOT_END_MS,
    )
    report: dict[str, Any] = {
        "hypothesis_id": HYPOTHESIS_ID,
        "config": FROZEN_CONFIG,
        "config_sha256": freeze["config_sha256"],
        "frozen_at": freeze["frozen_at"],
        "freeze_created_this_run": freeze["created_now"],
        "created_at": datetime.now(timezone.utc).isoformat(),
        "data_source": (
            "Existing BingX public OHLCV cache. The SQLite schema has no "
            "row-level source field; provenance follows the project's recorded "
            "BingX collector workflow."
        ),
        "data_snapshot_sha256": dataset_hash,
        "data_coverage": coverage,
        "periods": {
            name: {"start_ms": start, "end_ms": end}
            for name, (start, end) in periods.items()
        },
        "scheduled_12h_anchors": len(schedule),
        "qualifying_anchors": len(rows_by_anchor),
        "funding_history": {
            "source": "public BingX CCXT fetch_funding_rate_history",
            "coverage": funding["coverage"],
            "complete_for_all_markets": (
                len(funding["coverage"]) == len(FROZEN_CONFIG["markets"])
                and all(
                    row.get("covers_requested_interval", False)
                    for row in funding["coverage"].values()
                )
            ),
            "error": funding["error"],
        },
        "event_study": {},
        "time_matched_market_baseline": {},
        "trading_simulation": {},
        "conclusions": [],
    }
    for period_name, observations in observations_by_period.items():
        report["event_study"][period_name] = {}
        for horizon in FROZEN_CONFIG["forward_horizons_hours"]:
            group = [
                row for row in observations
                if row["horizon_hours"] == int(horizon)
            ]
            report["event_study"][period_name][str(horizon)] = {
                "pooled": _summarize_events(group),
                "by_btc_regime": {
                    regime: _summarize_events(
                        [row for row in group if row["btc_regime"] == regime]
                    )
                    for regime in ("BULL", "BEAR", "RANGE_OR_MIXED", "UNKNOWN")
                },
                "observations": group,
            }
            report["time_matched_market_baseline"].setdefault(
                period_name, {}
            )[str(horizon)] = _time_matched_market_baseline(
                period=periods[period_name],
                horizon_hours=int(horizon),
                schedule=schedule,
                market_rows=market_rows,
                signals=signals,
            )

    selected_events = _trade_event_candidates(rows_by_anchor)
    report["trading_simulation"] = {
        period_name: {
            str(horizon): {
                variant: _simulate_trades(
                    period_name=period_name,
                    period=period,
                    horizon_hours=int(horizon),
                    selected_events=selected_events,
                    signals=signals,
                    funding_rates=funding["rates"],
                    variant=variant,
                )
                for variant in ("trend", "opposite", "matched_long")
            }
            for horizon in FROZEN_CONFIG["forward_horizons_hours"]
        }
        for period_name, period in periods.items()
    }
    for horizons in report["trading_simulation"].values():
        for result in horizons.values():
            result["no_trade_baseline"] = {
                "completed_trades": 0,
                "gross_pnl": 0.0,
                "estimated_expenses": 0.0,
                "net_pnl_before_funding": 0.0,
                "net_pnl_after_funding": 0.0,
                "maximum_drawdown_pct": 0.0,
            }

    test_metrics = {
        horizon: report["event_study"]["untouched_test"][str(horizon)]["pooled"]
        for horizon in FROZEN_CONFIG["forward_horizons_hours"]
    }
    report["conclusions"] = [
        (
            "The untouched test contains too few independent UTC-day clusters "
            "for a statistically meaningful inference."
        )
        if any(
            metric["independent_utc_days"]
            < FROZEN_CONFIG["confidence"]["minimum_clusters_for_interval"]
            for metric in test_metrics.values()
        )
        else "Read confidence intervals together with the frozen sample design.",
        (
            "Historical funding is incomplete or unavailable; any net result "
            "reported before funding is not a complete after-cost estimate."
        )
        if not report["funding_history"]["complete_for_all_markets"]
        else "Historical funding data coverage passed the frozen interval check.",
    ]
    _append_report(report)
    return report


def _append_report(report: dict) -> str:
    run_id = str(uuid.uuid4())
    connection = sqlite3.connect(str(HYPOTHESIS_DATABASE), timeout=30)
    try:
        connection.execute("PRAGMA busy_timeout=30000")
        row = connection.execute(
            "SELECT config_sha256 FROM research_hypothesis_freezes "
            "WHERE hypothesis_id=?",
            (HYPOTHESIS_ID,),
        ).fetchone()
        if not row or row[0] != report["config_sha256"]:
            raise RuntimeError("hypothesis freeze is missing or has changed")
        connection.execute(
            "INSERT INTO research_hypothesis_runs "
            "(run_id,hypothesis_id,run_at,config_sha256,report_json) "
            "VALUES (?,?,?,?,?)",
            (
                run_id,
                HYPOTHESIS_ID,
                report["created_at"],
                report["config_sha256"],
                json.dumps(report, sort_keys=True, allow_nan=False),
            ),
        )
        connection.commit()
        return run_id
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def main() -> None:
    result = run_hypothesis()
    print(
        f"Hypothesis: {result['hypothesis_id']} "
        f"config_sha256={result['config_sha256']}"
    )
    print(
        f"Frozen: {result['frozen_at']} | "
        f"dataset sha256={result['data_snapshot_sha256']}"
    )
    for period, horizons in result["event_study"].items():
        for horizon, metrics in horizons.items():
            pooled = metrics["pooled"]
            print(
                f"{period} {horizon}h: n={pooled['raw_asset_observations']} "
                f"blocks={pooled['independent_12h_blocks']} "
                f"days={pooled['independent_utc_days']} "
                f"accuracy={pooled['directional_accuracy_pct']}% "
                f"mean_directional_return="
                f"{pooled['average_directional_return_pct']}%"
            )
    print("Report appended to strategy_e_forward.db")


if __name__ == "__main__":
    main()
