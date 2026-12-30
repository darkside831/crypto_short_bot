from __future__ import annotations

import json
import math
import sqlite3
import statistics
import threading
import time
import hashlib
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from .storage import data_path

TIMEFRAMES = {
    "5m": 5 * 60_000,
    "15m": 15 * 60_000,
    "1h": 60 * 60_000,
    "4h": 4 * 60 * 60_000,
}
OUTCOME_HORIZONS_MINUTES = (5, 15, 30, 60, 240)
TRADE_WINDOW_MS = 5 * 60_000
TRADE_LIMIT = 1000
MAX_TICKER_AGE_MS = 120_000
MAX_BOOK_AGE_MS = 120_000
MAX_FUTURE_CLOCK_SKEW_MS = 5 * 60_000
MAX_OUTCOME_DELAY_MS = 3 * 60_000
ONE_MINUTE_MS = 60_000
OUTCOME_RECOVERY_RETRY_SECONDS = 15 * 60
FULL_COLLECTION_INTERVAL_SECONDS = 5 * 60
PRICE_COLLECTION_INTERVAL_SECONDS = 60
MAX_RESEARCH_SYMBOLS = 5

HIGH_RVOL_FALLING_5M_DEFINITION = {
    "name": "HIGH_RVOL_FALLING_5M",
    "hypothesis": (
        "Unusually high relative volume during a confirmed 5-minute "
        "price decline predicts further declines over 5 and 15 minutes"
    ),
    "timeframe": "5m",
    "rvol_threshold": 1.5,
    "rvol_comparison": "current completed 5m candle volume divided by "
                       "mean of the prior 20 completed 5m candle volumes",
    "price_confirmation": "current 5m candle close is lower than its open",
    "high_rvol_label": "HIGH VOLUME",
    "falling_price_label": "FALLING PRICE",
    "required_label": "HIGH VOLUME + FALLING PRICE",
    "minimum_completed_candles": 21,
}


def _finite_number(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def completed_candles(
    candles: list[list],
    timeframe: str,
    now_ms: int,
) -> list[list]:
    duration = TIMEFRAMES[timeframe]
    result_by_timestamp = defaultdict(list)
    for row in candles or []:
        if len(row) < 6:
            continue
        values = [_finite_number(value) for value in row[:6]]
        if any(value is None for value in values):
            continue
        timestamp_value = values[0]
        timestamp = int(timestamp_value)
        if timestamp + duration > now_ms:
            continue
        open_price, high, low, close, volume = values[1:]
        if (
            timestamp_value != timestamp
            or timestamp % duration
            or min(open_price, high, low, close) <= 0
            or high < max(open_price, close)
            or low > min(open_price, close)
            or low > high
            or volume < 0
        ):
            continue
        result_by_timestamp[timestamp].append(
            [timestamp, open_price, high, low, close, volume]
        )
    return [
        rows[0]
        for timestamp, rows in sorted(result_by_timestamp.items())
        if len(rows) == 1
    ]


def analyze_timeframe(candles: list[list], timeframe: str) -> dict:
    rows = completed_candles(candles, timeframe, 2**63 - 1)
    if len(rows) < 21:
        return {
            "available": False,
            "candle_count": len(rows),
            "reason": "fewer than 21 completed candles",
        }
    lookback = rows[-min(50, len(rows)):]
    if any(
        current[0] - previous[0] != TIMEFRAMES[timeframe]
        for previous, current in zip(lookback, lookback[1:])
    ):
        return {
            "available": False,
            "candle_count": len(rows),
            "reason": "non-contiguous completed candles in analysis lookback",
        }
    opens = [float(row[1]) for row in rows]
    highs = [float(row[2]) for row in rows]
    lows = [float(row[3]) for row in rows]
    closes = [float(row[4]) for row in rows]
    volumes = [float(row[5]) for row in rows]
    current_open, current_close, current_volume = opens[-1], closes[-1], volumes[-1]
    baseline_volume = statistics.fmean(volumes[-21:-1])
    rvol = current_volume / baseline_volume if baseline_volume > 0 else None
    if rvol is None:
        volume_class = "UNKNOWN VOLUME"
    elif rvol >= 1.5:
        volume_class = "HIGH VOLUME"
    elif rvol <= 0.75:
        volume_class = "LOW VOLUME"
    else:
        volume_class = "NORMAL VOLUME"

    price_direction = (
        "FALLING PRICE"
        if current_close < current_open
        else "RISING PRICE"
        if current_close > current_open
        else "UNCHANGED PRICE"
    )
    prior_highs = highs[-10:-5]
    recent_highs = highs[-5:]
    prior_lows = lows[-10:-5]
    recent_lows = lows[-5:]
    lower_highs = max(recent_highs) < max(prior_highs)
    lower_lows = min(recent_lows) < min(prior_lows)
    higher_highs = max(recent_highs) > max(prior_highs)
    higher_lows = min(recent_lows) > min(prior_lows)

    prior_support = min(lows[-21:-1])
    prior_resistance = max(highs[-21:-1])
    support_breakdown = current_close < prior_support
    failed_support_recovery = (
        closes[-2] < prior_support
        and highs[-1] >= prior_support
        and current_close < prior_support
    )
    recent_three_bar_return = closes[-1] / closes[-4] - 1.0
    prior_three_bar_return = closes[-4] / closes[-7] - 1.0
    bearish_acceleration = (
        recent_three_bar_return < 0
        and prior_three_bar_return < 0
        and recent_three_bar_return < prior_three_bar_return
    )
    bullish_breakout = closes[-1] > max(highs[-4:-1])
    potential_bullish_reversal = bullish_breakout or (
        higher_highs and higher_lows and closes[-1] > closes[-4]
    )

    direction = "UNKNOWN"
    if len(closes) >= 50:
        mean20 = statistics.fmean(closes[-20:])
        mean50 = statistics.fmean(closes[-50:])
        if closes[-1] < mean20 < mean50 and lower_highs and lower_lows:
            direction = "BEARISH"
        elif closes[-1] > mean20 > mean50 and higher_highs and higher_lows:
            direction = "BULLISH"
        else:
            direction = "MIXED"

    return {
        "available": True,
        "candle_count": len(rows),
        "last_candle_at_ms": int(rows[-1][0]),
        "open": current_open,
        "close": current_close,
        "volume": current_volume,
        "rvol": rvol,
        "volume_behavior": f"{volume_class} + {price_direction}",
        "direction": direction,
        "lower_highs": lower_highs,
        "lower_lows": lower_lows,
        "higher_highs": higher_highs,
        "higher_lows": higher_lows,
        "support_breakdown": support_breakdown,
        "failed_support_recovery": failed_support_recovery,
        "bearish_momentum_accelerating": bearish_acceleration,
        "potential_bullish_reversal": potential_bullish_reversal,
        "support": prior_support,
        "resistance": prior_resistance,
    }


def analyze_order_book(
    order_book: dict,
    *,
    now_ms: int,
    reference_price: float | None,
    max_age_ms: int = MAX_BOOK_AGE_MS,
) -> dict:
    timestamp = order_book.get("timestamp")
    bids = order_book.get("bids") or []
    asks = order_book.get("asks") or []
    bid = _finite_number(bids[0][0]) if bids and len(bids[0]) >= 2 else None
    ask = _finite_number(asks[0][0]) if asks and len(asks[0]) >= 2 else None
    if timestamp is None or bid is None or ask is None or bid <= 0 or ask < bid:
        return {"available": False, "reason": "timestamp or valid top of book unavailable"}
    timestamp = int(timestamp)
    age = now_ms - timestamp
    if age < -MAX_FUTURE_CLOCK_SKEW_MS or age > max_age_ms:
        return {
            "available": False,
            "timestamp_ms": timestamp,
            "age_ms": age,
            "reason": "order book is stale or has an invalid future timestamp",
        }
    mid = (bid + ask) / 2.0
    spread_bps = (ask - bid) / mid * 10_000.0
    reference = reference_price if reference_price and reference_price > 0 else mid
    bid_depth = 0.0
    ask_depth = 0.0
    for row in bids:
        if len(row) >= 2:
            price, amount = _finite_number(row[0]), _finite_number(row[1])
            if price and amount and price >= reference * 0.995:
                bid_depth += price * amount
    for row in asks:
        if len(row) >= 2:
            price, amount = _finite_number(row[0]), _finite_number(row[1])
            if price and amount and price <= reference * 1.005:
                ask_depth += price * amount
    total_depth = bid_depth + ask_depth
    return {
        "available": True,
        "timestamp_ms": timestamp,
        "age_ms": age,
        "bid": bid,
        "ask": ask,
        "spread_bps": spread_bps,
        "bid_depth_quote_0_5pct": bid_depth,
        "ask_depth_quote_0_5pct": ask_depth,
        "book_imbalance": (
            (bid_depth - ask_depth) / total_depth if total_depth > 0 else None
        ),
    }


def calculate_taker_pressure(
    trades: list[dict],
    *,
    window_start_ms: int,
    window_end_ms: int,
    limit: int = TRADE_LIMIT,
) -> dict:
    normalized = []
    side_unknown = False
    for trade in trades or []:
        timestamp = trade.get("timestamp")
        price = _finite_number(trade.get("price"))
        amount = _finite_number(trade.get("amount"))
        if timestamp is None or price is None or amount is None:
            continue
        timestamp = int(timestamp)
        if not window_start_ms <= timestamp < window_end_ms:
            continue
        info = trade.get("info") if isinstance(trade.get("info"), dict) else {}
        buyer_maker = info.get("isBuyerMaker")
        if not isinstance(buyer_maker, bool):
            buyer_maker = info.get("buyerMaker")
        if not isinstance(buyer_maker, bool):
            side_unknown = True
            continue
        quote_cost = _finite_number(trade.get("cost"))
        if quote_cost is None or quote_cost < 0:
            quote_cost = price * amount
        aggressor = "sell" if buyer_maker else "buy"
        normalized.append((timestamp, aggressor, quote_cost))

    timestamps = [
        int(item["timestamp"])
        for item in trades or []
        if item.get("timestamp") is not None
    ]
    covers_window = bool(
        timestamps
        and min(timestamps) <= window_start_ms + 5_000
        and max(timestamps) >= window_end_ms
    )
    if not covers_window:
        return {
            "status": "UNKNOWN",
            "reason": "recent trade sample does not establish full 5-minute coverage",
            "buying_quote_volume": None,
            "selling_quote_volume": None,
            "imbalance": None,
            "window_start_ms": window_start_ms,
            "window_end_ms": window_end_ms,
            "sample_count": len(trades or []),
        }
    if side_unknown:
        return {
            "status": "UNKNOWN",
            "reason": "BingX aggressor-side field missing on one or more sampled trades",
            "buying_quote_volume": None,
            "selling_quote_volume": None,
            "imbalance": None,
            "window_start_ms": window_start_ms,
            "window_end_ms": window_end_ms,
            "sample_count": len(trades or []),
        }
    buying = sum(cost for _, side, cost in normalized if side == "buy")
    selling = sum(cost for _, side, cost in normalized if side == "sell")
    total = buying + selling
    if total <= 0:
        return {
            "status": "UNKNOWN",
            "reason": "no quote volume was observed in the complete window",
            "buying_quote_volume": 0.0,
            "selling_quote_volume": 0.0,
            "imbalance": None,
            "window_start_ms": window_start_ms,
            "window_end_ms": window_end_ms,
            "sample_count": len(trades or []),
        }
    return {
        "status": "KNOWN",
        "reason": "complete recent-trades sample; BingX isBuyerMaker aggressor mapping",
        "buying_quote_volume": buying,
        "selling_quote_volume": selling,
        "imbalance": (selling - buying) / total,
        "window_start_ms": window_start_ms,
        "window_end_ms": window_end_ms,
        "sample_count": len(trades or []),
    }


def assess_market(
    *,
    ticker: dict,
    ticker_timestamp_ms: int | None,
    timeframe_data: dict[str, dict],
    order_book: dict,
    pressure: dict,
    btc_direction: str,
    required_data_errors: list[str] | None = None,
) -> dict:
    errors = list(required_data_errors or [])
    if not ticker_timestamp_ms:
        errors.append("ticker timestamp unavailable")
    if not order_book.get("available"):
        errors.append("fresh order book unavailable")
    for timeframe in TIMEFRAMES:
        details = timeframe_data.get(timeframe, {})
        if not details.get("available"):
            errors.append(f"{timeframe} completed-candle history unavailable")
        elif details.get("direction") == "UNKNOWN":
            errors.append(f"{timeframe} history is too short to establish structure")
    if btc_direction == "UNKNOWN":
        errors.append("Bitcoin market direction unavailable")
    if errors:
        assessment = "INSUFFICIENT DATA"
        eligible = False
        eligibility_reason = "; ".join(dict.fromkeys(errors))
    else:
        spread = order_book.get("spread_bps")
        depth = (
            float(order_book.get("bid_depth_quote_0_5pct") or 0)
            + float(order_book.get("ask_depth_quote_0_5pct") or 0)
        )
        eligible = bool(spread is not None and spread <= 20.0 and depth > 0)
        eligibility_reason = (
            ""
            if eligible
            else "spread exceeds 20 bps or displayed 0.5% depth is unavailable"
        )
        five = timeframe_data["5m"]
        fifteen = timeframe_data["15m"]
        one_hour = timeframe_data["1h"]
        four_hour = timeframe_data["4h"]
        reversal = (
            one_hour["direction"] == "BULLISH"
            or four_hour["direction"] == "BULLISH"
            or (
                five["potential_bullish_reversal"]
                and fifteen["potential_bullish_reversal"]
            )
            or (btc_direction == "BULLISH" and five["volume_behavior"] == "HIGH VOLUME + RISING PRICE")
        )
        structure_confirmation = any(
            item["lower_highs"] and item["lower_lows"]
            or item["support_breakdown"]
            or item["failed_support_recovery"]
            for item in (fifteen, one_hour)
        )
        pressure_confirmed = (
            pressure.get("status") == "KNOWN"
            and pressure.get("imbalance") is not None
            and pressure["imbalance"] >= 0.10
        )
        bearish_evidence = (
            one_hour["direction"] == "BEARISH"
            and four_hour["direction"] == "BEARISH"
            and structure_confirmation
            and five["volume_behavior"] == "HIGH VOLUME + FALLING PRICE"
            and pressure_confirmed
            and btc_direction != "BULLISH"
        )
        if reversal:
            assessment = "POSSIBLE REVERSAL"
        elif eligible and bearish_evidence:
            assessment = "BEARISH PRESSURE OBSERVED"
        else:
            assessment = "MIXED CONDITIONS"
    market_direction = (
        "BEARISH"
        if timeframe_data.get("1h", {}).get("direction") == "BEARISH"
        and timeframe_data.get("4h", {}).get("direction") == "BEARISH"
        else "BULLISH"
        if timeframe_data.get("1h", {}).get("direction") == "BULLISH"
        and timeframe_data.get("4h", {}).get("direction") == "BULLISH"
        else "MIXED"
        if timeframe_data.get("1h", {}).get("available")
        and timeframe_data.get("4h", {}).get("available")
        else "UNKNOWN"
    )
    return {
        "assessment": assessment,
        "research_eligible": eligible,
        "eligibility_reason": eligibility_reason,
        "market_direction": market_direction,
        "btc_direction": btc_direction,
        "quality_reasons": list(dict.fromkeys(errors)),
    }


def _non_overlapping(rows: list[dict], horizon_minutes: int) -> list[dict]:
    selected = []
    next_allowed: dict[str, int] = {}
    horizon_ms = int(horizon_minutes) * 60_000
    for row in sorted(rows, key=lambda item: (item["symbol"], item["observed_at_ms"])):
        symbol = row["symbol"]
        timestamp = int(row["observed_at_ms"])
        if timestamp < next_allowed.get(symbol, -1):
            continue
        selected.append(row)
        next_allowed[symbol] = timestamp + horizon_ms
    return selected


def summarize_outcomes(rows: list[dict], *, horizon_minutes: int) -> dict:
    complete = [row for row in rows if row.get("status") == "COMPLETE"]
    independent = _non_overlapping(complete, horizon_minutes)

    def metrics(values: list[dict]) -> dict:
        if not values:
            return {
                "count": 0,
                "downward_frequency_pct": None,
                "average_forward_return_pct": None,
                "median_forward_return_pct": None,
                "average_max_favorable_pct": None,
                "average_max_adverse_pct": None,
                "average_estimated_short_net_pct": None,
                "average_expense_bps": None,
            }
        returns = [float(row["asset_return"]) * 100.0 for row in values]
        expenses = [
            float(row["estimated_cost_bps"])
            for row in values
            if row.get("estimated_cost_bps") is not None
        ]
        short_net = [
            -float(row["asset_return"]) * 100.0
            - float(row["estimated_cost_bps"]) / 100.0
            for row in values
            if row.get("estimated_cost_bps") is not None
        ]
        favorable = [
            float(row["max_favorable_pct"])
            for row in values
            if row.get("max_favorable_pct") is not None
        ]
        adverse = [
            float(row["max_adverse_pct"])
            for row in values
            if row.get("max_adverse_pct") is not None
        ]
        return {
            "count": len(values),
            "downward_frequency_pct": sum(value < 0 for value in returns) / len(values) * 100.0,
            "average_forward_return_pct": statistics.fmean(returns),
            "median_forward_return_pct": statistics.median(returns),
            "average_max_favorable_pct": statistics.fmean(favorable) if favorable else None,
            "average_max_adverse_pct": statistics.fmean(adverse) if adverse else None,
            "average_estimated_short_net_pct": statistics.fmean(short_net) if short_net else None,
            "average_expense_bps": statistics.fmean(expenses) if expenses else None,
        }

    return {
        **metrics(complete),
        "non_overlapping_count": len(independent),
        "non_overlapping": metrics(independent),
    }


def _chronological_holdout(rows: list[dict], horizon_minutes: int) -> dict:
    complete = [row for row in rows if row.get("status") == "COMPLETE"]
    independent = _non_overlapping(complete, horizon_minutes)
    timestamps = sorted({int(row["observed_at_ms"]) for row in independent})
    if len(timestamps) < 2:
        return {
            "cutoff_at_ms": None,
            "training": summarize_outcomes(independent, horizon_minutes=horizon_minutes)[
                "non_overlapping"
            ],
            "holdout": summarize_outcomes([], horizon_minutes=horizon_minutes)[
                "non_overlapping"
            ],
            "holdout_non_overlapping_count": 0,
        }
    split_index = min(
        len(timestamps) - 1,
        max(1, int(len(timestamps) * 0.7)),
    )
    cutoff = timestamps[split_index]
    training = [row for row in independent if int(row["observed_at_ms"]) < cutoff]
    holdout = [row for row in independent if int(row["observed_at_ms"]) >= cutoff]
    training_summary = summarize_outcomes(
        training, horizon_minutes=horizon_minutes
    )
    holdout_summary = summarize_outcomes(
        holdout, horizon_minutes=horizon_minutes
    )
    return {
        "cutoff_at_ms": cutoff,
        "training": training_summary["non_overlapping"],
        "holdout": holdout_summary["non_overlapping"],
        "holdout_non_overlapping_count": holdout_summary[
            "non_overlapping_count"
        ],
    }


class MarketPressureStore:
    def __init__(
        self,
        path: str | Path | None = None,
        *,
        readonly: bool = False,
    ):
        path = path or data_path("market_pressure.db")
        self.path = Path(path)
        if not readonly:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        if readonly:
            self.connection = sqlite3.connect(
                f"{self.path.resolve().as_uri()}?mode=ro",
                uri=True,
                check_same_thread=False,
                timeout=30,
            )
        else:
            self.connection = sqlite3.connect(
                str(self.path), check_same_thread=False, timeout=30
            )
        self.connection.execute("PRAGMA busy_timeout=30000")
        if readonly:
            required_tables = {
                "market_observations",
                "pressure_signals",
                "market_price_samples",
                "market_outcomes",
                "pressure_worker_state",
                "research_hypothesis_freezes",
            }
            existing_tables = {
                row[0]
                for row in self.connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            missing_tables = required_tables - existing_tables
            if missing_tables:
                self.connection.close()
                raise sqlite3.DatabaseError(
                    "read-only research database is missing required tables"
                )
            self.connection.execute("PRAGMA query_only=ON")
            return
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS market_observations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                cycle_at_ms INTEGER NOT NULL,
                observed_at TEXT NOT NULL,
                observed_at_ms INTEGER NOT NULL,
                symbol TEXT NOT NULL,
                price REAL,
                assessment TEXT NOT NULL,
                research_eligible INTEGER NOT NULL,
                btc_regime TEXT NOT NULL,
                top_loser_score REAL,
                estimated_cost_bps REAL,
                data_json TEXT NOT NULL,
                UNIQUE(symbol, cycle_at_ms)
            );
            CREATE TABLE IF NOT EXISTS pressure_signals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                observation_id INTEGER NOT NULL REFERENCES market_observations(id),
                source TEXT NOT NULL,
                label TEXT NOT NULL,
                score REAL,
                created_at TEXT NOT NULL,
                UNIQUE(observation_id, source)
            );
            CREATE TABLE IF NOT EXISTS market_price_samples (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT NOT NULL,
                observed_at_ms INTEGER NOT NULL,
                price REAL NOT NULL,
                bid REAL,
                ask REAL,
                UNIQUE(symbol, observed_at_ms)
            );
            CREATE TABLE IF NOT EXISTS market_outcomes (
                observation_id INTEGER NOT NULL REFERENCES market_observations(id),
                horizon_minutes INTEGER NOT NULL,
                target_at_ms INTEGER NOT NULL,
                status TEXT NOT NULL,
                measured_at_ms INTEGER,
                measured_price REAL,
                asset_return REAL,
                max_favorable_pct REAL,
                max_adverse_pct REAL,
                estimated_cost_bps REAL,
                measurement_source TEXT,
                outcome_quality TEXT,
                miss_cause TEXT,
                miss_reason TEXT,
                recovery_cause TEXT,
                recovery_error TEXT,
                recovery_attempted_at TEXT,
                recovery_attempts INTEGER NOT NULL DEFAULT 0,
                recovered_at TEXT,
                PRIMARY KEY(observation_id, horizon_minutes)
            );
            CREATE TABLE IF NOT EXISTS pressure_worker_state (
                id INTEGER PRIMARY KEY CHECK(id=1),
                state TEXT NOT NULL,
                last_attempt TEXT,
                last_success TEXT,
                last_full_snapshot TEXT,
                last_price_refresh TEXT,
                last_full_state TEXT NOT NULL DEFAULT 'NOT STARTED',
                last_full_error TEXT NOT NULL DEFAULT '',
                last_error TEXT NOT NULL DEFAULT '',
                symbols_observed INTEGER NOT NULL DEFAULT 0,
                observation_count INTEGER NOT NULL DEFAULT 0,
                thread_running INTEGER NOT NULL DEFAULT 0,
                endpoint_status_json TEXT NOT NULL DEFAULT '{}'
            );
            CREATE TABLE IF NOT EXISTS research_hypothesis_freezes (
                name TEXT PRIMARY KEY,
                hypothesis TEXT NOT NULL,
                definition_json TEXT NOT NULL,
                config_hash TEXT NOT NULL,
                frozen_at TEXT NOT NULL,
                frozen_at_ms INTEGER NOT NULL
            );
            INSERT OR IGNORE INTO pressure_worker_state(id,state)
                VALUES(1,'STARTING');
            """
        )
        columns = {
            row[1]
            for row in self.connection.execute(
                "PRAGMA table_info(pressure_worker_state)"
            ).fetchall()
        }
        if "thread_running" not in columns:
            self.connection.execute(
                "ALTER TABLE pressure_worker_state "
                "ADD COLUMN thread_running INTEGER NOT NULL DEFAULT 0"
            )
        for column, definition in (
            ("last_price_refresh", "TEXT"),
            ("last_full_state", "TEXT NOT NULL DEFAULT 'NOT STARTED'"),
            ("last_full_error", "TEXT NOT NULL DEFAULT ''"),
        ):
            if column not in columns:
                self.connection.execute(
                    f"ALTER TABLE pressure_worker_state "
                    f"ADD COLUMN {column} {definition}"
                )
        outcome_columns = {
            row[1]
            for row in self.connection.execute(
                "PRAGMA table_info(market_outcomes)"
            ).fetchall()
        }
        for column, definition in (
            ("measurement_source", "TEXT"),
            ("outcome_quality", "TEXT"),
            ("miss_cause", "TEXT"),
            ("miss_reason", "TEXT"),
            ("recovery_cause", "TEXT"),
            ("recovery_error", "TEXT"),
            ("recovery_attempted_at", "TEXT"),
            ("recovery_attempts", "INTEGER NOT NULL DEFAULT 0"),
            ("recovered_at", "TEXT"),
        ):
            if column not in outcome_columns:
                self.connection.execute(
                    f"ALTER TABLE market_outcomes "
                    f"ADD COLUMN {column} {definition}"
                )
        self.connection.execute(
            "UPDATE market_outcomes SET measurement_source='BingX ticker sample',"
            "outcome_quality='LEGACY OBSERVED' "
            "WHERE status='COMPLETE' AND measurement_source IS NULL"
        )
        self.connection.commit()

    def freeze_research_hypothesis(self, config: dict) -> dict:
        relevant_config = {
            "exchange": config.get("exchange"),
            "paper_taker_fee_rate": config.get("paper_taker_fee_rate"),
            "paper_slippage_bps": config.get("paper_slippage_bps"),
            "minimum_entry_score": config.get("minimum_entry_score"),
            "high_rvol": HIGH_RVOL_FALLING_5M_DEFINITION,
        }
        definition_json = json.dumps(
            HIGH_RVOL_FALLING_5M_DEFINITION,
            sort_keys=True,
            allow_nan=False,
        )
        config_json = json.dumps(relevant_config, sort_keys=True, allow_nan=False)
        config_hash = hashlib.sha256(config_json.encode("utf-8")).hexdigest()
        with self.lock, self.connection:
            row = self.connection.execute(
                "SELECT name,hypothesis,definition_json,config_hash,"
                "frozen_at,frozen_at_ms "
                "FROM research_hypothesis_freezes "
                "WHERE name='HIGH_RVOL_FALLING_5M'"
            ).fetchone()
            if row:
                return {
                    "name": row[0],
                    "hypothesis": row[1],
                    "definition": json.loads(row[2]),
                    "config_hash": row[3],
                    "frozen_at": row[4],
                    "frozen_at_ms": int(row[5]),
                }
            frozen_at_ms = int(time.time() * 1000)
            frozen_at = datetime.fromtimestamp(
                frozen_at_ms / 1000.0, tz=timezone.utc
            ).isoformat()
            self.connection.execute(
                "INSERT INTO research_hypothesis_freezes "
                "(name,hypothesis,definition_json,config_hash,frozen_at,frozen_at_ms) "
                "VALUES(?,?,?,?,?,?)",
                (
                    "HIGH_RVOL_FALLING_5M",
                    HIGH_RVOL_FALLING_5M_DEFINITION["hypothesis"],
                    definition_json,
                    config_hash,
                    frozen_at,
                    frozen_at_ms,
                ),
            )
        return {
            "name": "HIGH_RVOL_FALLING_5M",
            "hypothesis": HIGH_RVOL_FALLING_5M_DEFINITION["hypothesis"],
            "definition": dict(HIGH_RVOL_FALLING_5M_DEFINITION),
            "config_hash": config_hash,
            "frozen_at": frozen_at,
            "frozen_at_ms": frozen_at_ms,
        }

    def hypothesis_freeze(self) -> dict | None:
        with self.lock:
            row = self.connection.execute(
                "SELECT name,hypothesis,definition_json,config_hash,"
                "frozen_at,frozen_at_ms "
                "FROM research_hypothesis_freezes "
                "WHERE name='HIGH_RVOL_FALLING_5M'"
            ).fetchone()
        if not row:
            return None
        return {
            "name": row[0],
            "hypothesis": row[1],
            "definition": json.loads(row[2]),
            "config_hash": row[3],
            "frozen_at": row[4],
            "frozen_at_ms": int(row[5]),
        }

    def update_worker_state(
        self,
        *,
        state: str,
        error: str | None = None,
        symbols_observed: int | None = None,
        observation_count: int | None = None,
        thread_running: bool | None = None,
        full_snapshot: bool = False,
        full_state: str | None = None,
        full_error: str | None = None,
        price_refresh: bool = False,
        endpoint_status: dict | None = None,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self.lock, self.connection:
            self.connection.execute(
                "UPDATE pressure_worker_state SET state=?,last_attempt=?,"
                "last_success=CASE WHEN ? THEN ? ELSE last_success END,"
                "last_full_snapshot=CASE WHEN ? THEN ? ELSE last_full_snapshot END,"
                "last_price_refresh=CASE WHEN ? THEN ? ELSE last_price_refresh END,"
                "last_full_state=COALESCE(?,last_full_state),"
                "last_full_error=COALESCE(?,last_full_error),"
                "last_error=CASE WHEN ? THEN ? ELSE last_error END,"
                "symbols_observed=COALESCE(?,symbols_observed),"
                "observation_count=observation_count+COALESCE(?,0),"
                "thread_running=COALESCE(?,thread_running),"
                "endpoint_status_json=COALESCE(?,endpoint_status_json) WHERE id=1",
                (
                    state,
                    now,
                    int(state == "CONNECTED"),
                    now,
                    int(full_snapshot),
                    now,
                    int(price_refresh),
                    now,
                    full_state,
                    str(full_error)[:500] if full_error is not None else None,
                    int(error is not None),
                    str(error)[:500] if error is not None else None,
                    symbols_observed,
                    observation_count,
                    int(thread_running) if thread_running is not None else None,
                    json.dumps(endpoint_status, sort_keys=True) if endpoint_status is not None else None,
                ),
            )

    def worker_state(self) -> dict:
        with self.lock:
            row = self.connection.execute(
                "SELECT state,last_attempt,last_success,last_full_snapshot,last_error,"
                "symbols_observed,observation_count,thread_running,endpoint_status_json,"
                "last_price_refresh,last_full_state,last_full_error "
                "FROM pressure_worker_state WHERE id=1"
            ).fetchone()
        if not row:
            return {}
        try:
            endpoint_status = json.loads(row[8] or "{}")
        except json.JSONDecodeError:
            endpoint_status = {}
        return {
            "state": row[0],
            "last_attempt": row[1],
            "last_success": row[2],
            "last_full_snapshot": row[3],
            "last_error": row[4],
            "symbols_observed": row[5],
            "observation_count": row[6],
            "thread_running": bool(row[7]),
            "endpoint_status": endpoint_status,
            "last_price_refresh": row[9],
            "last_full_state": row[10],
            "last_full_error": row[11],
        }

    def record_price_sample(
        self,
        symbol: str,
        timestamp_ms: int,
        price: float,
        bid: float | None,
        ask: float | None,
    ) -> None:
        with self.lock, self.connection:
            self.connection.execute(
                "INSERT OR IGNORE INTO market_price_samples"
                "(symbol,observed_at_ms,price,bid,ask) VALUES(?,?,?,?,?)",
                (symbol, int(timestamp_ms), float(price), bid, ask),
            )

    def record_observation(
        self,
        *,
        cycle_at_ms: int,
        observed_at_ms: int,
        symbol: str,
        price: float | None,
        assessment: str,
        research_eligible: bool,
        btc_regime: str,
        top_loser_score: float | None,
        estimated_cost_bps: float | None,
        payload: dict,
        top_loser_signal: bool,
    ) -> int:
        observed_at = datetime.fromtimestamp(
            observed_at_ms / 1000.0, tz=timezone.utc
        ).isoformat()
        with self.lock, self.connection:
            self.connection.execute(
                "INSERT OR IGNORE INTO market_observations"
                "(cycle_at_ms,observed_at,observed_at_ms,symbol,price,assessment,"
                "research_eligible,btc_regime,top_loser_score,estimated_cost_bps,data_json) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    cycle_at_ms,
                    observed_at,
                    observed_at_ms,
                    symbol,
                    price,
                    assessment,
                    int(research_eligible),
                    btc_regime,
                    top_loser_score,
                    estimated_cost_bps,
                    json.dumps(payload, sort_keys=True, allow_nan=False),
                ),
            )
            row = self.connection.execute(
                "SELECT id FROM market_observations WHERE symbol=? AND cycle_at_ms=?",
                (symbol, cycle_at_ms),
            ).fetchone()
            if not row:
                raise RuntimeError("market observation could not be persisted")
            observation_id = int(row[0])
            if price is not None and price > 0:
                for horizon in OUTCOME_HORIZONS_MINUTES:
                    self.connection.execute(
                        "INSERT OR IGNORE INTO market_outcomes"
                        "(observation_id,horizon_minutes,target_at_ms,status,"
                        "estimated_cost_bps) VALUES(?,?,?,'PENDING',?)",
                        (
                            observation_id,
                            horizon,
                            observed_at_ms + horizon * 60_000,
                            estimated_cost_bps,
                        ),
                    )
            if research_eligible and assessment != "INSUFFICIENT DATA":
                self.connection.execute(
                    "INSERT OR IGNORE INTO pressure_signals"
                    "(observation_id,source,label,score,created_at) "
                    "VALUES(?, 'PRESSURE', ?, NULL, ?)",
                    (observation_id, assessment, observed_at),
                )
            if top_loser_signal:
                self.connection.execute(
                    "INSERT OR IGNORE INTO pressure_signals"
                    "(observation_id,source,label,score,created_at) "
                    "VALUES(?, 'TOP LOSERS', 'TOP LOSERS SIGNAL', ?, ?)",
                    (observation_id, top_loser_score, observed_at),
                )
            freeze = self.connection.execute(
                "SELECT frozen_at_ms FROM research_hypothesis_freezes "
                "WHERE name='HIGH_RVOL_FALLING_5M'"
            ).fetchone()
            five_minute = (payload.get("timeframes") or {}).get("5m") or {}
            qualifies = (
                five_minute.get("volume_behavior")
                == "HIGH VOLUME + FALLING PRICE"
            )
            if (
                freeze
                and int(observed_at_ms) >= int(freeze[0])
                and qualifies
            ):
                rvol = _finite_number(five_minute.get("rvol"))
                self.connection.execute(
                    "INSERT OR IGNORE INTO pressure_signals "
                    "(observation_id,source,label,score,created_at) "
                    "VALUES(?, 'HIGH_RVOL_FALLING_5M', "
                    "'HIGH-RVOL + FALLING 5M PRICE', ?, ?)",
                    (observation_id, rvol, observed_at),
                )
            return observation_id

    def latest_observations(self, limit: int = 20) -> list[dict]:
        with self.lock:
            rows = self.connection.execute(
                "SELECT id,observed_at,observed_at_ms,symbol,price,assessment,"
                "research_eligible,btc_regime,top_loser_score,estimated_cost_bps,data_json "
                "FROM market_observations ORDER BY observed_at_ms DESC,id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        result = []
        for row in rows:
            try:
                data = json.loads(row[10])
            except json.JSONDecodeError:
                data = {}
            result.append(
                {
                    "id": row[0],
                    "observed_at": row[1],
                    "observed_at_ms": row[2],
                    "symbol": row[3],
                    "price": row[4],
                    "assessment": row[5],
                    "research_eligible": bool(row[6]),
                    "btc_regime": row[7],
                    "top_loser_score": row[8],
                    "estimated_cost_bps": row[9],
                    **data,
                }
            )
        return result

    def pending_outcomes(self, now_ms: int) -> list[dict]:
        with self.lock:
            rows = self.connection.execute(
                "SELECT o.observation_id,o.horizon_minutes,o.target_at_ms,"
                "m.symbol,m.observed_at_ms,m.price,m.estimated_cost_bps "
                "FROM market_outcomes o JOIN market_observations m "
                "ON m.id=o.observation_id WHERE o.status='PENDING' "
                "AND o.target_at_ms<=? ORDER BY o.target_at_ms",
                (int(now_ms),),
            ).fetchall()
        return [
            {
                "observation_id": row[0],
                "horizon_minutes": row[1],
                "target_at_ms": row[2],
                "symbol": row[3],
                "observed_at_ms": row[4],
                "entry_price": row[5],
                "estimated_cost_bps": row[6],
            }
            for row in rows
        ]

    def pending_outcome_symbols(
        self,
        now_ms: int,
        due_within_ms: int = 2 * PRICE_COLLECTION_INTERVAL_SECONDS * 1000,
    ) -> list[str]:
        with self.lock:
            rows = self.connection.execute(
                "SELECT DISTINCT m.symbol FROM market_outcomes o "
                "JOIN market_observations m ON m.id=o.observation_id "
                "WHERE o.status='PENDING' AND "
                "o.target_at_ms+? >= ? AND o.target_at_ms<=? "
                "ORDER BY m.symbol",
                (
                    MAX_OUTCOME_DELAY_MS,
                    int(now_ms),
                    int(now_ms) + max(0, int(due_within_ms)),
                ),
            ).fetchall()
        return [str(row[0]) for row in rows]

    def missed_outcomes_for_recovery(self, now_ms: int) -> list[dict]:
        retry_before = datetime.fromtimestamp(
            (int(now_ms) - OUTCOME_RECOVERY_RETRY_SECONDS * 1000) / 1000.0,
            tz=timezone.utc,
        ).isoformat()
        with self.lock:
            rows = self.connection.execute(
                "SELECT o.observation_id,o.horizon_minutes,o.target_at_ms,"
                "m.symbol,m.observed_at_ms,m.price,o.estimated_cost_bps,"
                "(SELECT COUNT(*) FROM market_price_samples p "
                " WHERE p.symbol=m.symbol AND p.observed_at_ms>=o.target_at_ms "
                " AND p.observed_at_ms<=o.target_at_ms+?),"
                "(SELECT COUNT(*) FROM market_price_samples p "
                " WHERE p.observed_at_ms>=o.target_at_ms "
                " AND p.observed_at_ms<=o.target_at_ms+?),"
                "o.miss_cause,o.miss_reason "
                "FROM market_outcomes o JOIN market_observations m "
                "ON m.id=o.observation_id "
                "WHERE o.status='MISSED' AND o.target_at_ms+?<=? AND "
                "(o.recovery_attempted_at IS NULL OR "
                "(o.recovery_cause='MARKET DATA OUTAGE' "
                "AND o.recovery_attempted_at<=?)) "
                "ORDER BY m.symbol,m.observed_at_ms,o.horizon_minutes",
                (
                    MAX_OUTCOME_DELAY_MS,
                    MAX_OUTCOME_DELAY_MS,
                    MAX_OUTCOME_DELAY_MS,
                    int(now_ms),
                    retry_before,
                ),
            ).fetchall()
        return [
            {
                "observation_id": int(row[0]),
                "horizon_minutes": int(row[1]),
                "target_at_ms": int(row[2]),
                "symbol": str(row[3]),
                "observed_at_ms": int(row[4]),
                "entry_price": float(row[5]),
                "estimated_cost_bps": row[6],
                "same_symbol_samples_in_window": int(row[7]),
                "any_symbol_samples_in_window": int(row[8]),
                "miss_cause": row[9],
                "miss_reason": row[10],
            }
            for row in rows
        ]

    def first_price_after(
        self,
        symbol: str,
        target_ms: int,
        max_delay_ms: int = MAX_OUTCOME_DELAY_MS,
    ) -> dict | None:
        with self.lock:
            row = self.connection.execute(
                "SELECT observed_at_ms,price FROM market_price_samples "
                "WHERE symbol=? AND observed_at_ms>=? AND observed_at_ms<=? "
                "ORDER BY observed_at_ms LIMIT 1",
                (symbol, int(target_ms), int(target_ms) + int(max_delay_ms)),
            ).fetchone()
        return {"timestamp_ms": int(row[0]), "price": float(row[1])} if row else None

    def price_samples_between(
        self, symbol: str, start_ms: int, end_ms: int
    ) -> list[tuple[int, float]]:
        with self.lock:
            return [
                (int(row[0]), float(row[1]))
                for row in self.connection.execute(
                    "SELECT observed_at_ms,price FROM market_price_samples "
                    "WHERE symbol=? AND observed_at_ms>? AND observed_at_ms<=? "
                    "ORDER BY observed_at_ms",
                    (symbol, int(start_ms), int(end_ms)),
                ).fetchall()
            ]

    def sample_coverage(
        self, symbol: str, start_ms: int, end_ms: int
    ) -> tuple[int, int]:
        with self.lock:
            same_symbol = self.connection.execute(
                "SELECT COUNT(*) FROM market_price_samples "
                "WHERE symbol=? AND observed_at_ms>=? AND observed_at_ms<=?",
                (symbol, int(start_ms), int(end_ms)),
            ).fetchone()[0]
            any_symbol = self.connection.execute(
                "SELECT COUNT(*) FROM market_price_samples "
                "WHERE observed_at_ms>=? AND observed_at_ms<=?",
                (int(start_ms), int(end_ms)),
            ).fetchone()[0]
        return int(same_symbol), int(any_symbol)

    def complete_outcome(
        self,
        *,
        observation_id: int,
        horizon_minutes: int,
        measured_at_ms: int,
        measured_price: float,
        asset_return: float,
        max_favorable_pct: float,
        max_adverse_pct: float,
        measurement_source: str = "BingX ticker sample",
        outcome_quality: str = "OBSERVED",
        miss_cause: str | None = None,
        miss_reason: str | None = None,
        recovered: bool = False,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self.lock, self.connection:
            self.connection.execute(
                "UPDATE market_outcomes SET status='COMPLETE',measured_at_ms=?,"
                "measured_price=?,asset_return=?,max_favorable_pct=?,"
                "max_adverse_pct=?,measurement_source=?,outcome_quality=?,"
                "miss_cause=COALESCE(?,miss_cause),"
                "miss_reason=COALESCE(?,miss_reason),"
                "recovery_error=NULL,recovery_cause=NULL,"
                "recovered_at=CASE WHEN ? THEN ? ELSE recovered_at END,"
                "recovery_attempted_at=CASE WHEN ? THEN ? "
                "ELSE recovery_attempted_at END,"
                "recovery_attempts=recovery_attempts+? "
                "WHERE observation_id=? AND horizon_minutes=? "
                "AND status IN ('PENDING','MISSED')",
                (
                    measured_at_ms,
                    measured_price,
                    asset_return,
                    max_favorable_pct,
                    max_adverse_pct,
                    measurement_source,
                    outcome_quality,
                    miss_cause,
                    miss_reason,
                    int(recovered),
                    now,
                    int(recovered),
                    now,
                    int(recovered),
                    observation_id,
                    horizon_minutes,
                ),
            )

    def missed_outcome_count(self) -> int:
        with self.lock:
            return int(
                self.connection.execute(
                    "SELECT COUNT(*) FROM market_outcomes WHERE status='MISSED'"
                ).fetchone()[0]
            )

    def mark_outcome_missed(
        self,
        observation_id: int,
        horizon_minutes: int,
        *,
        miss_cause: str | None = None,
        miss_reason: str | None = None,
    ) -> None:
        with self.lock, self.connection:
            self.connection.execute(
                "UPDATE market_outcomes SET status='MISSED',"
                "miss_cause=COALESCE(?,miss_cause),"
                "miss_reason=COALESCE(?,miss_reason) "
                "WHERE observation_id=? "
                "AND horizon_minutes=? AND status='PENDING'",
                (miss_cause, miss_reason, observation_id, horizon_minutes),
            )

    def record_recovery_failure(
        self,
        *,
        observation_id: int,
        horizon_minutes: int,
        miss_cause: str,
        miss_reason: str,
        recovery_cause: str,
        recovery_error: str,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self.lock, self.connection:
            self.connection.execute(
                "UPDATE market_outcomes SET miss_cause=COALESCE(miss_cause,?),"
                "miss_reason=COALESCE(miss_reason,?),recovery_cause=?,"
                "recovery_error=?,recovery_attempted_at=?,"
                "recovery_attempts=recovery_attempts+1 "
                "WHERE observation_id=? AND horizon_minutes=? AND status='MISSED'",
                (
                    miss_cause,
                    miss_reason,
                    recovery_cause,
                    str(recovery_error)[:500],
                    now,
                    observation_id,
                    horizon_minutes,
                ),
            )

    def outcome_report(self) -> dict:
        with self.lock:
            signals = self.connection.execute(
                "SELECT s.source,s.label,m.symbol,m.observed_at_ms,"
                "o.horizon_minutes,o.status,o.asset_return,o.max_favorable_pct,"
                "o.max_adverse_pct,o.estimated_cost_bps,m.btc_regime "
                "FROM pressure_signals s JOIN market_observations m "
                "ON m.id=s.observation_id JOIN market_outcomes o "
                "ON o.observation_id=m.id"
            ).fetchall()
            baseline = self.connection.execute(
                "SELECT m.symbol,m.observed_at_ms,o.horizon_minutes,o.status,"
                "o.asset_return,o.max_favorable_pct,o.max_adverse_pct,"
                "o.estimated_cost_bps,m.btc_regime FROM market_observations m "
                "JOIN market_outcomes o ON o.observation_id=m.id"
            ).fetchall()
            span = self.connection.execute(
                "SELECT MIN(observed_at_ms),MAX(observed_at_ms),COUNT(*) "
                "FROM market_observations"
            ).fetchone()

        grouped: dict[tuple[str, str, int], list[dict]] = defaultdict(list)
        regimes: dict[tuple[str, str, int, str], list[dict]] = defaultdict(list)
        for row in signals:
            item = {
                "symbol": row[2],
                "observed_at_ms": int(row[3]),
                "horizon_minutes": int(row[4]),
                "status": row[5],
                "asset_return": row[6],
                "max_favorable_pct": row[7],
                "max_adverse_pct": row[8],
                "estimated_cost_bps": row[9],
            }
            grouped[(row[0], row[1], int(row[4]))].append(item)
            regimes[(row[0], row[1], int(row[4]), row[10])].append(item)
        baseline_groups: dict[int, list[dict]] = defaultdict(list)
        for row in baseline:
            baseline_groups[int(row[2])].append(
                {
                    "symbol": row[0],
                    "observed_at_ms": int(row[1]),
                    "horizon_minutes": int(row[2]),
                    "status": row[3],
                    "asset_return": row[4],
                    "max_favorable_pct": row[5],
                    "max_adverse_pct": row[6],
                    "estimated_cost_bps": row[7],
                }
            )
        metrics = []
        for (source, label, horizon), rows in sorted(grouped.items()):
            holdout = _chronological_holdout(rows, horizon)
            metrics.append(
                {
                    "source": source,
                    "label": label,
                    "horizon_minutes": horizon,
                    **summarize_outcomes(rows, horizon_minutes=horizon),
                    "chronological_validation": holdout,
                }
            )
        regime_metrics = []
        for (source, label, horizon, regime), rows in sorted(regimes.items()):
            regime_metrics.append(
                {
                    "source": source,
                    "label": label,
                    "horizon_minutes": horizon,
                    "btc_regime": regime,
                    **summarize_outcomes(rows, horizon_minutes=horizon),
                }
            )
        market_baseline = [
            {
                "horizon_minutes": horizon,
                **summarize_outcomes(rows, horizon_minutes=horizon),
                "chronological_validation": _chronological_holdout(
                    rows, horizon
                ),
            }
            for horizon, rows in sorted(baseline_groups.items())
        ]
        first_at, last_at, observations = span or (None, None, 0)
        latest_rows = self.latest_observations(20)
        latest_by_symbol = {}
        for row in latest_rows:
            latest_by_symbol.setdefault(row["symbol"], row)
        with self.lock:
            outcomes = self.connection.execute(
                "SELECT status,COUNT(*) FROM market_outcomes GROUP BY status"
            ).fetchall()
            signal_counts = self.connection.execute(
                "SELECT source,label,COUNT(*) FROM pressure_signals "
                "GROUP BY source,label ORDER BY source,label"
            ).fetchall()
            completeness = self.connection.execute(
                "SELECT horizon_minutes,COUNT(*),"
                "SUM(CASE WHEN status='COMPLETE' THEN 1 ELSE 0 END),"
                "SUM(CASE WHEN status='PENDING' THEN 1 ELSE 0 END),"
                "SUM(CASE WHEN status='MISSED' THEN 1 ELSE 0 END),"
                "SUM(CASE WHEN recovered_at IS NOT NULL THEN 1 ELSE 0 END),"
                "SUM(CASE WHEN measurement_source='BingX 1m OHLCV close' "
                "THEN 1 ELSE 0 END) "
                "FROM market_outcomes GROUP BY horizon_minutes "
                "ORDER BY horizon_minutes"
            ).fetchall()
            missed_causes = self.connection.execute(
                "SELECT horizon_minutes,COALESCE(miss_cause,'UNCLASSIFIED'),"
                "COUNT(*),SUM(CASE WHEN recovered_at IS NOT NULL THEN 1 ELSE 0 END),"
                "SUM(CASE WHEN status='MISSED' THEN 1 ELSE 0 END) "
                "FROM market_outcomes WHERE miss_cause IS NOT NULL "
                "GROUP BY horizon_minutes,miss_cause "
                "ORDER BY horizon_minutes,miss_cause"
            ).fetchall()
            recovery_causes = self.connection.execute(
                "SELECT horizon_minutes,COALESCE(recovery_cause,'UNCLASSIFIED'),"
                "COUNT(*) FROM market_outcomes WHERE status='MISSED' "
                "GROUP BY horizon_minutes,recovery_cause "
                "ORDER BY horizon_minutes,recovery_cause"
            ).fetchall()
            qualifying_signals = self.connection.execute(
                "SELECT COUNT(*) FROM pressure_signals "
                "WHERE source='HIGH_RVOL_FALLING_5M'"
            ).fetchone()[0]
        return {
            "observations": int(observations or 0),
            "first_observation_ms": first_at,
            "last_observation_ms": last_at,
            "hypothesis_freeze": self.hypothesis_freeze(),
            "qualifying_signal_count": int(qualifying_signals or 0),
            "latest": list(latest_by_symbol.values()),
            "metrics": metrics,
            "by_btc_regime": regime_metrics,
            "market_baseline": market_baseline,
            "outcome_status_counts": {
                str(status): int(count) for status, count in outcomes
            },
            "signal_counts": [
                {"source": source, "label": label, "count": int(count)}
                for source, label, count in signal_counts
            ],
            "outcome_completeness": [
                {
                    "horizon_minutes": int(row[0]),
                    "total": int(row[1]),
                    "complete": int(row[2] or 0),
                    "pending": int(row[3] or 0),
                    "missed": int(row[4] or 0),
                    "recovered": int(row[5] or 0),
                    "historical_candle_measurements": int(row[6] or 0),
                }
                for row in completeness
            ],
            "missed_outcome_causes": [
                {
                    "horizon_minutes": int(row[0]),
                    "cause": str(row[1]),
                    "count": int(row[2]),
                    "recovered": int(row[3] or 0),
                    "remaining": int(row[4] or 0),
                }
                for row in missed_causes
            ],
            "recovery_causes": [
                {
                    "horizon_minutes": int(row[0]),
                    "cause": str(row[1]),
                    "count": int(row[2]),
                }
                for row in recovery_causes
            ],
        }


class MarketPressureResearch:
    """Public-data-only collector; it never creates or manages exchange orders."""

    def __init__(
        self,
        config: dict,
        exchange,
        *,
        store: MarketPressureStore | None = None,
        store_path: str | Path | None = None,
        runtime_db_path: str | Path | None = None,
    ):
        self.config = config
        self.exchange = exchange
        self.store = store or MarketPressureStore(
            store_path or data_path("market_pressure.db")
        )
        self.hypothesis_freeze = self.store.freeze_research_hypothesis(config)
        self.runtime_db_path = Path(
            runtime_db_path or data_path("crypto_short_bot.db")
        )
        self._stop = threading.Event()
        self._cycle_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._symbols: list[str] = []
        self._last_full_collection = 0.0
        self._last_outcome_recovery = 0.0
        self._endpoint_status = {
            name: bool(exchange.exchange.has.get(capability))
            for name, capability in (
                ("recent_trades", "fetchTrades"),
                ("candles", "fetchOHLCV"),
                ("order_book", "fetchOrderBook"),
                ("open_interest", "fetchOpenInterest"),
                ("funding_rate", "fetchFundingRate"),
            )
        }

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self.store.update_worker_state(
            state="STARTING",
            thread_running=True,
            endpoint_status=self._endpoint_status,
        )
        self._thread = threading.Thread(
            target=self._run,
            name="market-pressure-research",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def status(self) -> dict:
        state = self.store.worker_state()
        running = bool(
            self._thread and self._thread.is_alive()
        )
        state["thread_running"] = running
        if not running:
            state["state"] = "STOPPED"
        elif state.get("state") == "RECONNECTING":
            state["state"] = "RECONNECTING"
        else:
            last_price_refresh = state.get("last_price_refresh")
            try:
                refresh_at = datetime.fromisoformat(
                    str(last_price_refresh).replace("Z", "+00:00")
                )
                if refresh_at.tzinfo is None:
                    refresh_at = refresh_at.replace(tzinfo=timezone.utc)
                price_age = (
                    datetime.now(timezone.utc) - refresh_at.astimezone(timezone.utc)
                ).total_seconds()
            except (TypeError, ValueError):
                price_age = float("inf")
            try:
                full_at = datetime.fromisoformat(
                    str(state.get("last_full_snapshot") or "").replace(
                        "Z", "+00:00"
                    )
                )
                if full_at.tzinfo is None:
                    full_at = full_at.replace(tzinfo=timezone.utc)
                full_age = (
                    datetime.now(timezone.utc) - full_at.astimezone(timezone.utc)
                ).total_seconds()
            except (TypeError, ValueError):
                full_age = float("inf")
            if price_age > 2 * PRICE_COLLECTION_INTERVAL_SECONDS:
                state["state"] = "OFFLINE" if price_age == float("inf") else "STALE DATA"
            elif state.get("state") == "OFFLINE" and state.get(
                "last_attempt"
            ) and last_price_refresh and state["last_attempt"] > last_price_refresh:
                state["state"] = "OFFLINE"
            elif (
                state.get("last_full_state") != "CONNECTED"
                or full_age > 2 * FULL_COLLECTION_INTERVAL_SECONDS
            ):
                state["state"] = "STALE DATA"
            else:
                state["state"] = "CONNECTED"
        return state

    def _run(self) -> None:
        try:
            while not self._stop.is_set():
                try:
                    now = time.monotonic()
                    if (
                        not self._symbols
                        or now - self._last_full_collection
                        >= FULL_COLLECTION_INTERVAL_SECONDS
                    ):
                        self.collect_full_snapshot()
                    else:
                        self.collect_price_samples()
                except Exception as exc:
                    self.store.update_worker_state(
                        state="OFFLINE",
                        error=f"Research collection failed: {type(exc).__name__}",
                        endpoint_status=self._endpoint_status,
                    )
                    if not self._symbols:
                        try:
                            self.collect_price_samples()
                        except Exception as sample_exc:
                            self.store.update_worker_state(
                                state="OFFLINE",
                                error=(
                                    "Pending-outcome sampling failed: "
                                    f"{type(sample_exc).__name__}"
                                ),
                                endpoint_status=self._endpoint_status,
                            )
                now = time.monotonic()
                if (
                    not self._last_outcome_recovery
                    or now - self._last_outcome_recovery
                    >= OUTCOME_RECOVERY_RETRY_SECONDS
                ):
                    try:
                        self.recover_missed_outcomes(int(time.time() * 1000))
                    except Exception as exc:
                        current_state = self.store.worker_state().get(
                            "state", "STALE DATA"
                        )
                        self.store.update_worker_state(
                            state=current_state,
                            error=(
                                "Historical outcome recovery failed: "
                                f"{type(exc).__name__}"
                            ),
                            endpoint_status=self._endpoint_status,
                        )
                    self._last_outcome_recovery = time.monotonic()
                self._stop.wait(PRICE_COLLECTION_INTERVAL_SECONDS)
        finally:
            self.store.update_worker_state(
                state="STOPPED",
                thread_running=False,
                endpoint_status=self._endpoint_status,
            )

    def _read_recent_top_losers(self) -> list[dict]:
        try:
            connection = sqlite3.connect(
                f"file:{self.runtime_db_path.resolve().as_posix()}?mode=ro",
                uri=True,
                timeout=5,
            )
            try:
                row = connection.execute(
                    "SELECT last_scan,top_losers FROM scan_snapshot WHERE id=1"
                ).fetchone()
            finally:
                connection.close()
            if not row or not row[0]:
                return []
            scanned = datetime.fromisoformat(str(row[0]).replace("Z", "+00:00"))
            if scanned.tzinfo is None:
                scanned = scanned.replace(tzinfo=timezone.utc)
            age_seconds = (
                datetime.now(timezone.utc) - scanned.astimezone(timezone.utc)
            ).total_seconds()
            if age_seconds > 10 * 60:
                return []
            items = json.loads(row[1] or "[]")
            return items if isinstance(items, list) else []
        except (OSError, sqlite3.Error, TypeError, ValueError, json.JSONDecodeError):
            return []

    def _select_symbols(self, markets: dict) -> tuple[list[dict], dict]:
        candidates = self._read_recent_top_losers()
        ticker_map = {}
        if not candidates:
            tickers = self.exchange.fetch_tickers()
            eligible = []
            for symbol, ticker in tickers.items():
                market = markets.get(symbol)
                change = _finite_number(ticker.get("percentage"))
                if (
                    market
                    and market.get("swap")
                    and market.get("active")
                    and market.get("linear")
                    and market.get("quote") == "USDT"
                    and change is not None
                    and change < 0
                ):
                    eligible.append(
                        {
                            "symbol": symbol,
                            "change_24h_pct": change,
                            "score": None,
                            "reasons": [],
                        }
                    )
            eligible.sort(key=lambda item: item["change_24h_pct"])
            candidates = eligible
            ticker_map = tickers
        minimum_score = float(self.config.get("minimum_entry_score", 75))
        qualified_candidates = [
            item
            for item in candidates
            if _finite_number(item.get("score")) is not None
            and float(item["score"]) >= minimum_score
            and not item.get("reasons")
        ]
        candidates = qualified_candidates + [
            item for item in candidates if item not in qualified_candidates
        ]
        selected = []
        seen = set()
        for item in candidates:
            symbol = str(item.get("symbol") or "")
            market = markets.get(symbol)
            if (
                symbol
                and symbol not in seen
                and market
                and market.get("swap")
                and market.get("linear")
                and market.get("quote") == "USDT"
                and market.get("active")
            ):
                selected.append(item)
                seen.add(symbol)
            if len(selected) >= MAX_RESEARCH_SYMBOLS:
                break
        btc = "BTC/USDT:USDT"
        if btc in markets and btc not in seen:
            selected.append(
                {
                    "symbol": btc,
                    "change_24h_pct": None,
                    "score": None,
                    "reasons": [],
                }
            )
        return selected, ticker_map

    @staticmethod
    def _endpoint_error(name: str, exc: Exception) -> str:
        return f"{name}: {type(exc).__name__}"

    def _fetch_ticker(self, symbol: str) -> tuple[dict | None, str | None]:
        try:
            ticker = self.exchange.fetch_ticker(symbol)
            timestamp = ticker.get("timestamp")
            last = _finite_number(ticker.get("last"))
            if timestamp is None or last is None or last <= 0:
                return None, "ticker timestamp or last price unavailable"
            age = int(time.time() * 1000) - int(timestamp)
            if age > MAX_TICKER_AGE_MS or age < -MAX_FUTURE_CLOCK_SKEW_MS:
                return None, "ticker is stale or has an invalid future timestamp"
            return ticker, None
        except Exception as exc:
            return None, self._endpoint_error("ticker", exc)

    def _fetch_candles(
        self, symbol: str, timeframe: str, now_ms: int
    ) -> tuple[list[list], dict, str | None]:
        try:
            candles = self.exchange.fetch_ohlcv(symbol, timeframe, 80)
            completed = completed_candles(candles, timeframe, now_ms)
            details = analyze_timeframe(completed, timeframe)
            if details.get("available"):
                age = now_ms - int(details["last_candle_at_ms"]) - TIMEFRAMES[timeframe]
                details["age_after_close_ms"] = max(0, age)
                if age < -MAX_FUTURE_CLOCK_SKEW_MS or age > 2 * TIMEFRAMES[timeframe]:
                    details["available"] = False
                    details["reason"] = "latest completed candle is stale"
            if not details.get("available"):
                return completed, details, str(details.get("reason") or "invalid candle data")
            return completed, details, None
        except Exception as exc:
            return [], {"available": False, "reason": type(exc).__name__}, self._endpoint_error(
                f"OHLCV {timeframe}", exc
            )

    def _fetch_public_endpoint(self, method_name: str, symbol: str, *args, **kwargs):
        method = getattr(self.exchange.exchange, method_name, None)
        if not callable(method):
            return None, "endpoint unsupported by installed CCXT BingX adapter"
        try:
            return self.exchange._request(method, symbol, *args, **kwargs), None
        except Exception as exc:
            return None, self._endpoint_error(method_name, exc)

    def _collect_market(
        self,
        item: dict,
        *,
        now_ms: int,
        cycle_at_ms: int,
        btc_direction: str,
    ) -> tuple[dict, list[str], dict | None]:
        symbol = item["symbol"]
        minimum_score = float(self.config.get("minimum_entry_score", 75))
        errors = []
        ticker, ticker_error = self._fetch_ticker(symbol)
        if ticker_error:
            errors.append(ticker_error)
        price = _finite_number(ticker.get("last")) if ticker else None
        ticker_timestamp = (
            int(ticker["timestamp"])
            if ticker and ticker.get("timestamp") is not None
            else None
        )
        if ticker and price:
            self.store.record_price_sample(
                symbol,
                ticker_timestamp,
                price,
                _finite_number(ticker.get("bid")),
                _finite_number(ticker.get("ask")),
            )

        candles_by_timeframe = {}
        timeframe_data = {}
        for timeframe in TIMEFRAMES:
            candles, details, error = self._fetch_candles(symbol, timeframe, now_ms)
            candles_by_timeframe[timeframe] = candles
            timeframe_data[timeframe] = details
            if error:
                errors.append(error)

        book, book_error = self._fetch_public_endpoint(
            "fetch_order_book", symbol, 50
        )
        if book_error:
            errors.append(book_error)
        order_book = analyze_order_book(
            book or {},
            now_ms=now_ms,
            reference_price=price,
        )
        if not order_book.get("available"):
            errors.append("order book timestamp or depth unavailable")

        end_ms = (now_ms // TRADE_WINDOW_MS) * TRADE_WINDOW_MS
        start_ms = end_ms - TRADE_WINDOW_MS
        trades, trades_error = self._fetch_public_endpoint(
            "fetch_trades", symbol, limit=TRADE_LIMIT
        )
        pressure = calculate_taker_pressure(
            trades or [],
            window_start_ms=start_ms,
            window_end_ms=end_ms,
        )
        if trades_error:
            errors.append(trades_error)

        open_interest, open_interest_error = self._fetch_public_endpoint(
            "fetch_open_interest", symbol
        )
        funding, funding_error = self._fetch_public_endpoint(
            "fetch_funding_rate", symbol
        )
        if open_interest_error:
            errors.append(open_interest_error)
        if funding_error:
            errors.append(funding_error)

        direction_1h = timeframe_data.get("1h", {}).get("direction", "UNKNOWN")
        direction_4h = timeframe_data.get("4h", {}).get("direction", "UNKNOWN")
        btc_direction_for_assessment = btc_direction
        if symbol == "BTC/USDT:USDT":
            btc_direction_for_assessment = (
                direction_1h
                if direction_1h == direction_4h
                else "MIXED"
                if direction_1h != "UNKNOWN" and direction_4h != "UNKNOWN"
                else "UNKNOWN"
            )
        required_errors = []
        if not ticker:
            required_errors.append(ticker_error or "ticker unavailable")
        if not order_book.get("available"):
            required_errors.append("fresh order book unavailable")
        for timeframe, details in timeframe_data.items():
            if not details.get("available"):
                required_errors.append(
                    f"{timeframe}: {details.get('reason') or 'unavailable'}"
                )
        if symbol != "BTC/USDT:USDT" and btc_direction == "UNKNOWN":
            required_errors.append("Bitcoin direction unavailable")
        assessment = assess_market(
            ticker=ticker or {},
            ticker_timestamp_ms=ticker_timestamp,
            timeframe_data=timeframe_data,
            order_book=order_book,
            pressure=pressure,
            btc_direction=btc_direction_for_assessment,
            required_data_errors=required_errors,
        )
        market = self.exchange.exchange.markets.get(symbol) or {}
        market_fee = _finite_number(market.get("taker"))
        fee_source = "BingX public market metadata"
        if market_fee is None or market_fee < 0:
            market_fee = float(self.config.get("paper_taker_fee_rate", 0.0005))
            fee_source = "configured fee assumption"
        spread_bps = order_book.get("spread_bps")
        cost_bps = None
        if spread_bps is not None:
            cost_bps = (
                2.0 * market_fee * 10_000.0
                + float(spread_bps)
                + 2.0 * float(self.config.get("paper_slippage_bps", 5.0))
            )
        oi_value = _finite_number(
            (open_interest or {}).get("openInterestValue")
        )
        oi_amount = _finite_number(
            (open_interest or {}).get("openInterestAmount")
        )
        funding_rate = _finite_number((funding or {}).get("fundingRate"))
        payload = {
            "price_timestamp_ms": ticker_timestamp,
            "price_timestamp_source": "BingX ticker timestamp" if ticker else "unavailable",
            "change_24h_pct": _finite_number(
                ticker.get("percentage") if ticker else None
            ),
            "quote_volume_24h": _finite_number(
                ticker.get("quoteVolume") if ticker else None
            ),
            "timeframes": timeframe_data,
            "order_book": order_book,
            "taker_pressure": pressure,
            "open_interest": {
                "value": oi_value,
                "amount": oi_amount,
                "timestamp_ms": (open_interest or {}).get("timestamp"),
                "source": "BingX current open-interest endpoint",
                "error": open_interest_error,
            },
            "funding": {
                "rate": funding_rate,
                "timestamp_ms": (funding or {}).get("timestamp"),
                "next_funding_timestamp_ms": (funding or {}).get(
                    "nextFundingTimestamp"
                ),
                "source": "BingX current funding-rate endpoint",
                "error": funding_error,
            },
            "market_structure": {
                timeframe: {
                    key: details.get(key)
                    for key in (
                        "direction",
                        "lower_highs",
                        "lower_lows",
                        "higher_highs",
                        "higher_lows",
                        "support_breakdown",
                        "failed_support_recovery",
                        "bearish_momentum_accelerating",
                        "potential_bullish_reversal",
                        "support",
                        "resistance",
                    )
                }
                for timeframe, details in timeframe_data.items()
            },
            "market_direction": assessment["market_direction"],
            "btc_direction": assessment["btc_direction"],
            "assessment": assessment["assessment"],
            "research_eligible": assessment["research_eligible"],
            "eligibility_reason": assessment["eligibility_reason"],
            "quality_reasons": assessment["quality_reasons"],
            "estimated_round_trip_cost_bps": cost_bps,
            "fee_rate": market_fee,
            "fee_source": fee_source,
            "slippage_bps_per_side": float(
                self.config.get("paper_slippage_bps", 5.0)
            ),
            "collection_cycle_at_ms": cycle_at_ms,
            "endpoint_errors": errors,
            "data_sources": {
                "recent_trades": (
                    "BingX swap recent-trades endpoint"
                    if trades is not None else "unavailable"
                ),
                "candles": "BingX swap OHLCV; unfinished candles excluded",
                "order_book": "BingX current swap order book",
                "open_interest": "BingX current open interest",
                "funding": "BingX current funding rate",
            },
        }
        top_score = _finite_number(item.get("score"))
        top_loser_signal = bool(
            top_score is not None
            and top_score >= minimum_score
            and not item.get("reasons")
            and price is not None
        )
        payload["top_loser_score"] = top_score
        payload["top_loser_reasons"] = list(item.get("reasons") or [])
        payload["top_loser_signal"] = top_loser_signal
        observed_at_ms = ticker_timestamp or now_ms
        self.store.record_observation(
            cycle_at_ms=cycle_at_ms,
            observed_at_ms=observed_at_ms,
            symbol=symbol,
            price=price,
            assessment=assessment["assessment"],
            research_eligible=assessment["research_eligible"],
            btc_regime=assessment["btc_direction"],
            top_loser_score=top_score,
            estimated_cost_bps=cost_bps,
            payload=payload,
            top_loser_signal=top_loser_signal,
        )
        return payload, errors, ticker

    def collect_full_snapshot(self) -> dict:
        if not self._cycle_lock.acquire(blocking=False):
            return {"state": "BUSY"}
        try:
            self.store.update_worker_state(
                state="RECONNECTING",
                endpoint_status=self._endpoint_status,
            )
            markets = self.exchange.load_markets()
            selected, _ = self._select_symbols(markets)
            if not selected:
                raise RuntimeError("no eligible USDT perpetual markets selected")
            now_ms = int(time.time() * 1000)
            cycle_at_ms = (now_ms // TRADE_WINDOW_MS) * TRADE_WINDOW_MS
            self._symbols = [item["symbol"] for item in selected]

            btc_item = next(
                (item for item in selected if item["symbol"] == "BTC/USDT:USDT"),
                None,
            )
            if btc_item is None:
                btc_direction = "UNKNOWN"
            else:
                btc_payload, btc_errors, btc_ticker = self._collect_market(
                    btc_item,
                    now_ms=now_ms,
                    cycle_at_ms=cycle_at_ms,
                    btc_direction="UNKNOWN",
                )
                btc_direction = btc_payload["market_direction"]
            observations = 1 if btc_item else 0
            successful_tickers = int(btc_ticker is not None) if btc_item else 0
            errors = list(btc_errors) if btc_item else []
            self.store.update_worker_state(
                state="RECONNECTING",
                symbols_observed=observations,
                endpoint_status=self._endpoint_status,
            )
            for item in selected:
                if item is btc_item:
                    continue
                _, symbol_errors, ticker = self._collect_market(
                    item,
                    now_ms=now_ms,
                    cycle_at_ms=cycle_at_ms,
                    btc_direction=btc_direction,
                )
                successful_tickers += int(ticker is not None)
                errors.extend(f"{item['symbol']} {error}" for error in symbol_errors)
                observations += 1
                self.store.update_worker_state(
                    state="RECONNECTING",
                    symbols_observed=observations,
                    endpoint_status=self._endpoint_status,
                )
            if not btc_item:
                btc_direction = "UNKNOWN"
            self._last_full_collection = time.monotonic()
            self._process_due_outcomes(int(time.time() * 1000))
            state = "STALE DATA" if errors else "CONNECTED"
            self.store.update_worker_state(
                state=state,
                error="; ".join(errors[:8]),
                symbols_observed=len(selected),
                observation_count=observations,
                full_snapshot=True,
                full_state=state,
                full_error="; ".join(errors[:8]),
                price_refresh=successful_tickers > 0,
                endpoint_status=self._endpoint_status,
            )
            return {
                "state": state,
                "symbols": len(selected),
                "observations": observations,
                "errors": errors,
            }
        except Exception as exc:
            error = f"Full snapshot failed: {type(exc).__name__}"
            self.store.update_worker_state(
                state="OFFLINE",
                error=error,
                full_snapshot=True,
                full_state="OFFLINE",
                full_error=error,
                endpoint_status=self._endpoint_status,
            )
            raise
        finally:
            self._cycle_lock.release()

    def collect_price_samples(self) -> dict:
        if not self._cycle_lock.acquire(blocking=False):
            return {"state": "BUSY"}
        try:
            errors = []
            saved = 0
            now_ms = int(time.time() * 1000)
            symbols = list(
                dict.fromkeys(
                    self._symbols
                    + self.store.pending_outcome_symbols(now_ms)
                )
            )
            if not symbols:
                return {"state": "WAITING"}
            for symbol in symbols:
                ticker, error = self._fetch_ticker(symbol)
                if error:
                    errors.append(f"{symbol} {error}")
                    continue
                timestamp = int(ticker["timestamp"])
                price = float(ticker["last"])
                self.store.record_price_sample(
                    symbol,
                    timestamp,
                    price,
                    _finite_number(ticker.get("bid")),
                    _finite_number(ticker.get("ask")),
                )
                saved += 1
            self._process_due_outcomes(int(time.time() * 1000))
            last_full_state = self.store.worker_state().get(
                "last_full_state"
            )
            state = (
                "STALE DATA"
                if errors or saved == 0 or last_full_state != "CONNECTED"
                else "CONNECTED"
            )
            self.store.update_worker_state(
                state=state,
                error="; ".join(errors[:8]) if errors else None,
                symbols_observed=len(self._symbols),
                price_refresh=saved > 0,
                endpoint_status=self._endpoint_status,
            )
            return {"state": state, "price_samples": saved, "errors": errors}
        finally:
            self._cycle_lock.release()

    def _process_due_outcomes(self, now_ms: int) -> None:
        pending = self.store.pending_outcomes(now_ms)
        by_symbol: dict[str, list[dict]] = defaultdict(list)
        for outcome in pending:
            by_symbol[outcome["symbol"]].append(outcome)
        for symbol, outcomes in by_symbol.items():
            candle_rows = []
            try:
                candle_rows = self.exchange.fetch_ohlcv(symbol, "5m", 100)
                candle_rows = completed_candles(candle_rows, "5m", now_ms)
            except Exception:
                candle_rows = []
            for outcome in outcomes:
                due_sample = self.store.first_price_after(
                    symbol, outcome["target_at_ms"]
                )
                if due_sample:
                    entry_price = float(outcome["entry_price"])
                    measured_price = float(due_sample["price"])
                    measured_at_ms = int(due_sample["timestamp_ms"])
                    samples = self.store.price_samples_between(
                        symbol,
                        int(outcome["observed_at_ms"]),
                        measured_at_ms,
                    )
                    lows = [price for _, price in samples]
                    highs = [price for _, price in samples]
                    signal_ms = int(outcome["observed_at_ms"])
                    first_full_bar = (
                        (signal_ms // TIMEFRAMES["5m"]) + 1
                    ) * TIMEFRAMES["5m"]
                    for candle in candle_rows:
                        candle_start = int(candle[0])
                        candle_end = candle_start + TIMEFRAMES["5m"]
                        if (
                            candle_start >= first_full_bar
                            and candle_end <= measured_at_ms
                        ):
                            lows.append(float(candle[3]))
                            highs.append(float(candle[2]))
                    if not lows:
                        lows = [entry_price, measured_price]
                        highs = [entry_price, measured_price]
                    asset_return = measured_price / entry_price - 1.0
                    self.store.complete_outcome(
                        observation_id=int(outcome["observation_id"]),
                        horizon_minutes=int(outcome["horizon_minutes"]),
                        measured_at_ms=measured_at_ms,
                        measured_price=measured_price,
                        asset_return=asset_return,
                        max_favorable_pct=max(
                            0.0,
                            (entry_price - min(lows)) / entry_price * 100.0,
                        ),
                        max_adverse_pct=max(
                            0.0,
                            (max(highs) - entry_price) / entry_price * 100.0,
                        ),
                        measurement_source="BingX ticker sample",
                        outcome_quality="LIVE TICKER SAMPLE",
                    )
                elif now_ms > int(outcome["target_at_ms"]) + MAX_OUTCOME_DELAY_MS:
                    same_samples, any_samples = self.store.sample_coverage(
                        symbol,
                        int(outcome["target_at_ms"]),
                        int(outcome["target_at_ms"]) + MAX_OUTCOME_DELAY_MS,
                    )
                    if same_samples:
                        cause = "TIMESTAMP MISMATCH"
                        reason = (
                            "A same-symbol sample existed in the target window "
                            "but was not accepted by the outcome matcher."
                        )
                    elif any_samples:
                        cause = "OTHER VERIFIED CAUSE"
                        reason = (
                            "No same-symbol ticker sample was stored within the "
                            "three-minute deadline, while other-symbol samples were "
                            "stored; rotation and symbol-specific fetch failure "
                            "cannot be distinguished in the historical log."
                        )
                    else:
                        cause = "COLLECTOR INTERRUPTION"
                        reason = (
                            "No price samples for any symbol were stored within "
                            "the target's three-minute deadline."
                        )
                    self.store.mark_outcome_missed(
                        int(outcome["observation_id"]),
                        int(outcome["horizon_minutes"]),
                        miss_cause=cause,
                        miss_reason=reason,
                    )

    @staticmethod
    def _miss_cause(outcome: dict) -> tuple[str, str]:
        if outcome.get("miss_cause"):
            return str(outcome["miss_cause"]), str(
                outcome.get("miss_reason") or "Existing miss classification."
            )
        if outcome.get("same_symbol_samples_in_window", 0):
            return (
                "TIMESTAMP MISMATCH",
                "A same-symbol price sample existed in the target window but "
                "was not accepted by the outcome matcher.",
            )
        if outcome.get("any_symbol_samples_in_window", 0):
            return (
                "OTHER VERIFIED CAUSE",
                "No same-symbol ticker sample was stored within the three-minute "
                "deadline while other-symbol samples were stored; symbol rotation "
                "and a symbol-specific fetch failure cannot be distinguished from "
                "the historical log.",
            )
        return (
            "COLLECTOR INTERRUPTION",
            "No price samples for any symbol were stored within the target's "
            "three-minute deadline.",
        )

    @staticmethod
    def _recovery_cause_for_error(error: str) -> str:
        lowered = error.lower()
        if any(term in lowered for term in ("badsymbol", "unknown symbol", "symbol not found")):
            return "SYMBOL UNAVAILABLE"
        if any(
            term in lowered
            for term in (
                "network",
                "timeout",
                "exchangeunavailable",
                "ratelimit",
                "ddos",
                "temporarily",
            )
        ):
            return "MARKET DATA OUTAGE"
        if "timestamp" in lowered:
            return "TIMESTAMP MISMATCH"
        return "OTHER VERIFIED CAUSE"

    def _fetch_historical_1m_candles(
        self,
        symbol: str,
        start_ms: int,
        end_ms: int,
        now_ms: int,
    ) -> tuple[list[list[float]], str | None, bool]:
        cursor = (int(start_ms) // ONE_MINUTE_MS) * ONE_MINUTE_MS
        end_ms = min(int(end_ms), int(now_ms))
        candles: dict[int, list[float]] = {}
        invalid_timestamps = False
        page_count = 0
        while cursor <= end_ms and page_count < 20:
            rows, error = self._fetch_public_endpoint(
                "fetch_ohlcv",
                symbol,
                "1m",
                since=cursor,
                limit=1000,
            )
            if error:
                return list(candles.values()), error, invalid_timestamps
            if not rows:
                break
            page_count += 1
            valid_page_timestamps = []
            for row in rows:
                if len(row) < 6:
                    invalid_timestamps = True
                    continue
                values = [_finite_number(value) for value in row[:6]]
                if any(value is None for value in values):
                    invalid_timestamps = True
                    continue
                timestamp = int(values[0])
                if timestamp % ONE_MINUTE_MS:
                    invalid_timestamps = True
                    continue
                valid_page_timestamps.append(timestamp)
                if (
                    timestamp >= cursor
                    and timestamp <= end_ms
                    and timestamp + ONE_MINUTE_MS <= now_ms
                    and values[1] > 0
                    and values[2] > 0
                    and values[3] > 0
                    and values[4] > 0
                ):
                    candles[timestamp] = [float(value) for value in values]
            if not valid_page_timestamps:
                if invalid_timestamps:
                    return list(candles.values()), "invalid candle timestamps", True
                break
            next_cursor = max(valid_page_timestamps) + ONE_MINUTE_MS
            if next_cursor <= cursor:
                return list(candles.values()), "candle timestamps did not advance", True
            cursor = next_cursor
        if cursor <= end_ms and page_count >= 20:
            return (
                list(candles.values()),
                "historical recovery exceeded its 20-page bound",
                invalid_timestamps,
            )
        return [candles[key] for key in sorted(candles)], None, invalid_timestamps

    def recover_missed_outcomes(self, now_ms: int | None = None) -> dict:
        now_ms = int(now_ms or time.time() * 1000)
        outcomes = self.store.missed_outcomes_for_recovery(now_ms)
        by_symbol: dict[str, list[dict]] = defaultdict(list)
        for outcome in outcomes:
            by_symbol[outcome["symbol"]].append(outcome)
        recovered = 0
        failed = 0
        markets = getattr(self.exchange.exchange, "markets", {}) or {}
        for symbol, symbol_outcomes in by_symbol.items():
            try:
                if not markets:
                    markets = self.exchange.load_markets() or {}
            except Exception as exc:
                fetch_error = f"market metadata fetch failed: {type(exc).__name__}"
                for outcome in symbol_outcomes:
                    cause, reason = self._miss_cause(outcome)
                    self.store.record_recovery_failure(
                        observation_id=outcome["observation_id"],
                        horizon_minutes=outcome["horizon_minutes"],
                        miss_cause=cause,
                        miss_reason=reason,
                        recovery_cause="MARKET DATA OUTAGE",
                        recovery_error=fetch_error,
                    )
                    failed += 1
                continue
            if not markets:
                for outcome in symbol_outcomes:
                    cause, reason = self._miss_cause(outcome)
                    self.store.record_recovery_failure(
                        observation_id=outcome["observation_id"],
                        horizon_minutes=outcome["horizon_minutes"],
                        miss_cause=cause,
                        miss_reason=reason,
                        recovery_cause="MARKET DATA OUTAGE",
                        recovery_error=(
                            "BingX returned no market metadata; historical "
                            "symbol availability cannot be verified."
                        ),
                    )
                    failed += 1
                continue
            if symbol not in markets:
                for outcome in symbol_outcomes:
                    cause, reason = self._miss_cause(outcome)
                    self.store.record_recovery_failure(
                        observation_id=outcome["observation_id"],
                        horizon_minutes=outcome["horizon_minutes"],
                        miss_cause=cause,
                        miss_reason=reason,
                        recovery_cause="SYMBOL UNAVAILABLE",
                        recovery_error=(
                            "Symbol is absent from current BingX market metadata; "
                            "historical retrieval was not attempted."
                        ),
                    )
                    failed += 1
                continue

            start_ms = min(row["observed_at_ms"] for row in symbol_outcomes)
            end_ms = max(
                row["target_at_ms"] + MAX_OUTCOME_DELAY_MS
                for row in symbol_outcomes
            )
            candles, fetch_error, invalid_timestamps = (
                self._fetch_historical_1m_candles(
                    symbol,
                    start_ms,
                    end_ms,
                    now_ms,
                )
            )
            if fetch_error:
                recovery_cause = self._recovery_cause_for_error(fetch_error)
                for outcome in symbol_outcomes:
                    cause, reason = self._miss_cause(outcome)
                    self.store.record_recovery_failure(
                        observation_id=outcome["observation_id"],
                        horizon_minutes=outcome["horizon_minutes"],
                        miss_cause=cause,
                        miss_reason=reason,
                        recovery_cause=recovery_cause,
                        recovery_error=fetch_error,
                    )
                    failed += 1
                continue

            for outcome in symbol_outcomes:
                cause, reason = self._miss_cause(outcome)
                target_ms = outcome["target_at_ms"]
                candidate = next(
                    (
                        candle
                        for candle in candles
                        if target_ms
                        <= int(candle[0]) + ONE_MINUTE_MS
                        <= target_ms + MAX_OUTCOME_DELAY_MS
                    ),
                    None,
                )
                if candidate is None:
                    recovery_cause = (
                        "TIMESTAMP MISMATCH"
                        if invalid_timestamps
                        else "MISSING CANDLE"
                    )
                    detail = (
                        "BingX returned unusable or non-minute-aligned candle "
                        "timestamps."
                        if invalid_timestamps
                        else (
                            "No completed BingX 1m candle close was available "
                            "from the target through the three-minute measurement "
                            "deadline."
                        )
                    )
                    self.store.record_recovery_failure(
                        observation_id=outcome["observation_id"],
                        horizon_minutes=outcome["horizon_minutes"],
                        miss_cause=cause,
                        miss_reason=reason,
                        recovery_cause=recovery_cause,
                        recovery_error=detail,
                    )
                    failed += 1
                    continue

                measured_at_ms = int(candidate[0]) + ONE_MINUTE_MS
                measured_price = float(candidate[4])
                entry_price = float(outcome["entry_price"])
                first_full_bar = (
                    (outcome["observed_at_ms"] + ONE_MINUTE_MS - 1)
                    // ONE_MINUTE_MS
                    * ONE_MINUTE_MS
                )
                excursion_bars = [
                    candle
                    for candle in candles
                    if int(candle[0]) >= first_full_bar
                    and int(candle[0]) + ONE_MINUTE_MS <= measured_at_ms
                ]
                expected_bars = max(
                    0,
                    (measured_at_ms - first_full_bar) // ONE_MINUTE_MS,
                )
                observed_bar_count = len(
                    {int(candle[0]) for candle in excursion_bars}
                )
                quality = (
                    "COMPLETE 1M OHLCV COVERAGE"
                    if observed_bar_count == expected_bars
                    else "GAPPED 1M OHLCV COVERAGE"
                )
                lows = [float(candle[3]) for candle in excursion_bars]
                highs = [float(candle[2]) for candle in excursion_bars]
                if not lows:
                    lows = [entry_price, measured_price]
                    highs = [entry_price, measured_price]
                self.store.complete_outcome(
                    observation_id=outcome["observation_id"],
                    horizon_minutes=outcome["horizon_minutes"],
                    measured_at_ms=measured_at_ms,
                    measured_price=measured_price,
                    asset_return=measured_price / entry_price - 1.0,
                    max_favorable_pct=max(
                        0.0,
                        (entry_price - min(lows)) / entry_price * 100.0,
                    ),
                    max_adverse_pct=max(
                        0.0,
                        (max(highs) - entry_price) / entry_price * 100.0,
                    ),
                    measurement_source="BingX 1m OHLCV close",
                    outcome_quality=quality,
                    miss_cause=cause,
                    miss_reason=reason,
                    recovered=True,
                )
                recovered += 1
        return {
            "attempted": len(outcomes),
            "recovered": recovered,
            "failed": failed,
            "remaining": self.store.missed_outcome_count(),
        }


def market_pressure_report(
    store: MarketPressureStore,
    *,
    fee_rate_fallback: float,
) -> dict:
    report = store.outcome_report()
    report["worker"] = store.worker_state()
    report["endpoint_contracts"] = {
        "recent_trades": (
            "BingX swap fetchTrades exposes isBuyerMaker; true means seller "
            "aggressor and false means buyer aggressor. Imbalance stays UNKNOWN "
            "unless the returned sample covers the entire completed 5-minute window."
        ),
        "candles": (
            "Completed 5m, 15m, 1h, and 4h OHLCV candles. Candle volume is not "
            "substituted for taker buying/selling volume."
        ),
        "order_book": "Current bids/asks; historical order-book snapshots are unavailable.",
        "open_interest": "Current snapshot only; history is not fabricated.",
        "funding": "Current funding rate; realized future funding is not included in forward return estimates.",
        "short_costs": (
            "Short net estimates deduct two taker fees, one observed spread, and "
            "configured slippage on both sides; funding and impact beyond displayed "
            f"depth are excluded. Fallback fee assumption: {fee_rate_fallback:g}."
        ),
    }
    report["validation_note"] = (
        "Prospective research only. Historical pressure/order-book snapshots are "
        "not available for backtesting. Outcomes are first fresh ticker observations "
        "at or after each horizon, with a bounded delay; missed horizons are excluded. "
        "Primary counts greedily remove overlapping observations per market. No "
        "probability of profit or strategy winner is inferred."
    )
    return report
