from __future__ import annotations

import hashlib
import json
from typing import Any

import numpy as np
import pandas as pd


STRATEGY_E = "E: VOLATILITY-ADJUSTED TREND"
STRATEGY_F = "F: BTC/ETH PAIRS"
STRATEGY_G = "G: SHORT-TERM MEAN REVERSION"
RESEARCH_STRATEGIES = (STRATEGY_E, STRATEGY_F, STRATEGY_G)

E_CONFIG = {
    "version": 1,
    "markets": ["BTC/USDT:USDT", "ETH/USDT:USDT"],
    "source_timeframe": "15m",
    "trend_timeframes": ["4h", "6h"],
    "ema_fast": 20,
    "ema_slow": 50,
    "momentum_lookback": 3,
    "atr_period": 14,
    "minimum_trend_strength_atr": 0.25,
    "stop_atr_multiple": 2.0,
    "risk_fraction_per_trade": 0.005,
    "maximum_notional_fraction": 0.25,
    "maximum_spread_bps": 10.0,
    "minimum_24h_quote_volume_usdt": 5_000_000.0,
    "primary_exit": "ATR_STOP_OR_HIGHER_TIMEFRAME_TREND_REVERSAL",
    "comparison_exit": "ATR_TRAILING_SHADOW",
    "trailing_atr_multiple": 2.0,
    "maximum_holding_bars_15m": 672,
}

F_CONFIG = {
    "version": 1,
    "symbols": ["BTC/USDT:USDT", "ETH/USDT:USDT"],
    "timeframe": "15m",
    "hedge_window_bars": 240,
    "minimum_observations": 200,
    "entry_z": 2.0,
    "exit_z": 0.5,
    "stop_z": 3.5,
    "maximum_holding_bars": 96,
    "maximum_hedge_ratio_change": 0.20,
    "engle_granger_adf_t_threshold": -3.34,
    "risk_fraction_per_pair": 0.005,
    "maximum_total_notional_fraction": 0.50,
    "maximum_spread_bps": 10.0,
    "partial_execution_stress_bps_per_leg": 25.0,
}

G_CONFIG = {
    "version": 1,
    "universe": [
        "BTC/USDT:USDT",
        "ETH/USDT:USDT",
        "SOL/USDT:USDT",
        "XRP/USDT:USDT",
        "SUI/USDT:USDT",
    ],
    "signal_timeframe": "5m",
    "context_timeframe": "15m",
    "move_lookback_bars": 3,
    "move_z_window": 96,
    "entry_abs_z": 2.5,
    "maximum_abs_z": 4.0,
    "exit_abs_z": 0.5,
    "atr_period": 14,
    "stop_atr_multiple": 1.5,
    "minimum_relative_volume": 1.2,
    "maximum_relative_volume": 3.0,
    "strong_trend_abs_z_override": 3.5,
    "maximum_spread_bps": 10.0,
    "minimum_24h_quote_volume_usdt": 5_000_000.0,
    "risk_fraction_per_trade": 0.005,
    "maximum_notional_fraction": 0.25,
    "maximum_holding_bars_5m": 36,
}

STRATEGY_CONFIGS = {
    STRATEGY_E: E_CONFIG,
    STRATEGY_F: F_CONFIG,
    STRATEGY_G: G_CONFIG,
}


def canonical_config(config: dict[str, Any]) -> str:
    return json.dumps(config, sort_keys=True, separators=(",", ":"), allow_nan=False)


def config_hash(config: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_config(config).encode("utf-8")).hexdigest()


def candles_frame(
    candles: list[list] | pd.DataFrame,
    *,
    timeframe_minutes: int,
    now_ms: int | None = None,
) -> pd.DataFrame:
    columns = ["timestamp", "open", "high", "low", "close", "volume"]
    if isinstance(candles, pd.DataFrame):
        frame = candles.loc[:, columns].copy()
    else:
        frame = pd.DataFrame(candles, columns=columns)
    if frame.empty:
        return frame
    for column in columns:
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    frame = frame.dropna().drop_duplicates("timestamp").sort_values("timestamp")
    interval_ms = timeframe_minutes * 60_000
    frame = frame[
        (frame["timestamp"] >= 0)
        & (frame["timestamp"] % interval_ms == 0)
        & (frame[["open", "high", "low", "close"]] > 0).all(axis=1)
        & (frame["volume"] >= 0)
    ]
    if now_ms is not None:
        frame = frame[
            frame["timestamp"] + timeframe_minutes * 60_000 <= int(now_ms)
        ]
    return frame.reset_index(drop=True)


def resample_ohlcv(
    frame: pd.DataFrame,
    *,
    source_minutes: int,
    target_minutes: int,
) -> pd.DataFrame:
    if frame.empty or target_minutes < source_minutes:
        return pd.DataFrame(
            columns=["timestamp", "open", "high", "low", "close", "volume"]
        )
    ratio = target_minutes // source_minutes
    if ratio * source_minutes != target_minutes:
        raise ValueError("target timeframe must be a whole multiple of source")
    indexed = frame.set_index(
        pd.to_datetime(frame["timestamp"], unit="ms", utc=True)
    )
    sampled = indexed.resample(
        f"{target_minutes}min",
        origin="epoch",
        label="left",
        closed="left",
    ).agg(
        open=("open", "first"),
        high=("high", "max"),
        low=("low", "min"),
        close=("close", "last"),
        volume=("volume", "sum"),
        count=("timestamp", "count"),
    )
    sampled = sampled[sampled["count"] == ratio].drop(columns="count")
    sampled = sampled.reset_index(names="bucket_start")
    sampled.insert(
        0,
        "timestamp",
        sampled["bucket_start"].map(
            lambda value: int(value.timestamp() * 1000)
        ),
    )
    return sampled.loc[:, ["timestamp", "open", "high", "low", "close", "volume"]]


def _ema(values: np.ndarray, period: int) -> np.ndarray:
    return pd.Series(values, dtype="float64").ewm(
        span=period, adjust=False, min_periods=period
    ).mean().to_numpy()


def _atr(frame: pd.DataFrame, period: int) -> np.ndarray:
    if frame.empty:
        return np.array([], dtype="float64")
    high = frame["high"].to_numpy(dtype="float64")
    low = frame["low"].to_numpy(dtype="float64")
    close = frame["close"].to_numpy(dtype="float64")
    previous = np.concatenate(([np.nan], close[:-1]))
    true_range = np.maximum.reduce(
        (high - low, np.abs(high - previous), np.abs(low - previous))
    )
    return pd.Series(true_range).rolling(period, min_periods=period).mean().to_numpy()


def _trend_features(frame: pd.DataFrame) -> pd.DataFrame:
    result = frame.copy()
    close = result["close"].to_numpy(dtype="float64")
    result["ema_fast"] = _ema(close, 20)
    result["ema_slow"] = _ema(close, 50)
    result["atr"] = _atr(result, 14)
    result["momentum"] = result["close"].pct_change(3)
    result["strength_atr"] = (
        (result["ema_fast"] - result["ema_slow"]).abs() / result["atr"]
    )
    result["direction"] = np.select(
        [
            (result["close"] > result["ema_fast"])
            & (result["ema_fast"] > result["ema_slow"]),
            (result["close"] < result["ema_fast"])
            & (result["ema_fast"] < result["ema_slow"]),
        ],
        [1, -1],
        default=0,
    )
    return result


def analyze_trend(
    candles_15m: list[list] | pd.DataFrame,
    *,
    spread_bps: float | None = None,
    quote_volume_24h: float | None = None,
    now_ms: int | None = None,
) -> dict[str, Any]:
    base = candles_frame(candles_15m, timeframe_minutes=15, now_ms=now_ms)
    reasons = []
    if len(base) < 24 * 50:
        return {
            "direction": None,
            "qualified": False,
            "reasons": ["insufficient completed 15m history for 4h/6h EMA warmup"],
            "conditions": {"completed_15m_bars": len(base)},
        }
    htf = {}
    source = base.copy()
    for minutes in (240, 360):
        aggregated = resample_ohlcv(
            source, source_minutes=15, target_minutes=minutes
        )
        features = _trend_features(aggregated)
        features["close_time"] = (
            features["timestamp"] + minutes * 60_000
        )
        htf[minutes] = features
    if htf[240].empty or htf[360].empty:
        return {
            "direction": None,
            "qualified": False,
            "reasons": ["not enough complete 4h and 6h candles"],
            "conditions": {"completed_15m_bars": len(base)},
        }

    decision_at = int(base.iloc[-1]["timestamp"]) + 15 * 60_000
    observations = {}
    for minutes, label in ((240, "4h"), (360, "6h")):
        completed = htf[minutes][htf[minutes]["close_time"] <= decision_at]
        if completed.empty:
            return {
                "direction": None,
                "qualified": False,
                "reasons": [f"no completed {label} candle"],
                "conditions": {"decision_at_ms": decision_at},
            }
        observations[label] = completed.iloc[-1]

    four = observations["4h"]
    six = observations["6h"]
    directions = (int(four["direction"]), int(six["direction"]))
    momenta = (float(four["momentum"]), float(six["momentum"]))
    strengths = (float(four["strength_atr"]), float(six["strength_atr"]))
    direction = directions[0] if directions[0] == directions[1] else 0
    if direction == 0:
        reasons.append("4h and 6h EMA alignment disagrees or is neutral")
    if not all(np.isfinite(value) for value in (*momenta, *strengths)):
        reasons.append("4h/6h momentum or ATR is unavailable")
        direction = 0
    elif any(value * direction <= 0 for value in momenta):
        reasons.append("4h and 6h momentum do not confirm trend direction")
        direction = 0
    elif min(strengths) < E_CONFIG["minimum_trend_strength_atr"]:
        reasons.append("trend strength is below the frozen ATR-normalized threshold")
        direction = 0
    if spread_bps is None:
        reasons.append("current bid-ask spread is unavailable")
    elif spread_bps > E_CONFIG["maximum_spread_bps"]:
        reasons.append("bid-ask spread exceeds the frozen maximum")
    if quote_volume_24h is None:
        reasons.append("current 24h quote volume is unavailable")
    elif quote_volume_24h < E_CONFIG["minimum_24h_quote_volume_usdt"]:
        reasons.append("24h quote volume is below the frozen liquidity minimum")
    qualified = direction != 0 and not reasons
    return {
        "direction": ("LONG" if direction > 0 else "SHORT") if direction else None,
        "qualified": qualified,
        "reasons": reasons or ["4h and 6h trends align with momentum and strength filters"],
        "conditions": {
            "decision_at_ms": decision_at,
            "4h_close_time_ms": int(four["close_time"]),
            "6h_close_time_ms": int(six["close_time"]),
            "4h_direction": int(four["direction"]),
            "6h_direction": int(six["direction"]),
            "4h_momentum_pct": float(four["momentum"] * 100),
            "6h_momentum_pct": float(six["momentum"] * 100),
            "4h_atr": float(four["atr"]),
            "6h_atr": float(six["atr"]),
            "4h_trend_strength_atr": float(four["strength_atr"]),
            "6h_trend_strength_atr": float(six["strength_atr"]),
            "spread_bps": spread_bps,
            "quote_volume_24h_usdt": quote_volume_24h,
            "historical_liquidity_is_volume_proxy": quote_volume_24h is None,
        },
    }


def _ols_hedge_ratio(
    btc_log: np.ndarray, eth_log: np.ndarray
) -> tuple[float, float, np.ndarray]:
    x_mean = float(np.mean(btc_log))
    y_mean = float(np.mean(eth_log))
    centered_x = btc_log - x_mean
    variance = float(np.dot(centered_x, centered_x))
    if variance <= 0:
        raise ValueError("BTC prices have no variance in hedge window")
    beta = float(np.dot(centered_x, eth_log - y_mean) / variance)
    alpha = y_mean - beta * x_mean
    return alpha, beta, eth_log - (alpha + beta * btc_log)


def _adf_residual_t(residual: np.ndarray) -> float | None:
    if residual.size < 30:
        return None
    lagged = residual[:-1]
    delta = np.diff(residual)
    denominator = float(np.dot(lagged, lagged))
    if denominator <= 0:
        return None
    rho = float(np.dot(lagged, delta) / denominator)
    errors = delta - rho * lagged
    dof = len(errors) - 1
    if dof <= 0:
        return None
    standard_error = float(np.sqrt(np.dot(errors, errors) / dof / denominator))
    return rho / standard_error if standard_error > 0 else None


def analyze_pairs(
    btc_candles: list[list] | pd.DataFrame,
    eth_candles: list[list] | pd.DataFrame,
    *,
    btc_spread_bps: float | None = None,
    eth_spread_bps: float | None = None,
    now_ms: int | None = None,
) -> dict[str, Any]:
    btc = candles_frame(btc_candles, timeframe_minutes=15, now_ms=now_ms)
    eth = candles_frame(eth_candles, timeframe_minutes=15, now_ms=now_ms)
    paired = btc.merge(
        eth,
        on="timestamp",
        suffixes=("_btc", "_eth"),
        how="inner",
        validate="one_to_one",
    ).sort_values("timestamp")
    window = int(F_CONFIG["hedge_window_bars"])
    reasons = []
    if len(paired) < window:
        return {
            "direction": None,
            "qualified": False,
            "reasons": [f"need {window} synchronized completed 15m price pairs"],
            "conditions": {"synchronized_pairs": len(paired)},
        }
    values = paired.tail(window)
    btc_log = np.log(values["close_btc"].to_numpy(dtype="float64"))
    eth_log = np.log(values["close_eth"].to_numpy(dtype="float64"))
    alpha, beta, residual = _ols_hedge_ratio(btc_log, eth_log)
    half = len(values) // 2
    _, beta_first, _ = _ols_hedge_ratio(btc_log[:half], eth_log[:half])
    _, beta_second, _ = _ols_hedge_ratio(btc_log[half:], eth_log[half:])
    stability = (
        abs(beta_first - beta_second) / max(abs(beta), 1e-12)
    )
    residual_sd = float(np.std(residual, ddof=1))
    z_score = (
        float((residual[-1] - np.mean(residual)) / residual_sd)
        if residual_sd > 0
        else 0.0
    )
    adf_t = _adf_residual_t(residual)
    cointegrated_diagnostic = (
        adf_t is not None
        and adf_t <= F_CONFIG["engle_granger_adf_t_threshold"]
    )
    if beta <= 0:
        reasons.append("estimated hedge ratio is not positive")
    if stability > F_CONFIG["maximum_hedge_ratio_change"]:
        reasons.append("rolling hedge-ratio stability check failed")
    if not cointegrated_diagnostic:
        reasons.append("Engle-Granger residual ADF diagnostic did not pass")
    if btc_spread_bps is None or eth_spread_bps is None:
        reasons.append("spread is unavailable for one or both legs")
    elif max(btc_spread_bps, eth_spread_bps) > F_CONFIG["maximum_spread_bps"]:
        reasons.append("one or both leg spreads exceed the frozen maximum")
    direction = None
    if not reasons:
        if z_score <= -F_CONFIG["entry_z"]:
            direction = "LONG_ETH_SHORT_BTC"
        elif z_score >= F_CONFIG["entry_z"]:
            direction = "SHORT_ETH_LONG_BTC"
        else:
            reasons.append("spread z-score is inside the frozen entry band")
    return {
        "direction": direction,
        "qualified": direction is not None,
        "reasons": reasons or ["stable pair relationship and entry z-score confirmed"],
        "conditions": {
            "timestamp_ms": int(values.iloc[-1]["timestamp"]),
            "synchronized_pairs": len(paired),
            "hedge_ratio_eth_on_btc_log_prices": beta,
            "hedge_ratio_first_half": beta_first,
            "hedge_ratio_second_half": beta_second,
            "hedge_ratio_relative_change": stability,
            "spread_residual": float(residual[-1]),
            "spread_z_score": z_score,
            "residual_adf_t_statistic": adf_t,
            "adf_critical_value_approximation": F_CONFIG[
                "engle_granger_adf_t_threshold"
            ],
            "cointegration_is_diagnostic_not_proof": True,
            "btc_spread_bps": btc_spread_bps,
            "eth_spread_bps": eth_spread_bps,
            "spread_std_log": residual_sd,
            "intercept": alpha,
        },
    }


def analyze_mean_reversion(
    candles_5m: list[list] | pd.DataFrame,
    candles_15m: list[list] | pd.DataFrame,
    *,
    spread_bps: float | None,
    quote_volume_24h: float | None,
    now_ms: int | None = None,
) -> dict[str, Any]:
    bars5 = candles_frame(candles_5m, timeframe_minutes=5, now_ms=now_ms)
    bars15 = candles_frame(candles_15m, timeframe_minutes=15, now_ms=now_ms)
    reasons = []
    required = int(G_CONFIG["move_z_window"]) + int(
        G_CONFIG["move_lookback_bars"]
    ) + 1
    if len(bars5) < required or len(bars15) < 50:
        return {
            "direction": None,
            "qualified": False,
            "reasons": ["insufficient completed 5m/15m history"],
            "conditions": {
                "completed_5m_bars": len(bars5),
                "completed_15m_bars": len(bars15),
            },
        }
    close5 = bars5["close"].to_numpy(dtype="float64")
    move_window = int(G_CONFIG["move_lookback_bars"])
    moves = np.log(close5[move_window:] / close5[:-move_window])
    current_move = float(moves[-1])
    prior_moves = moves[-(int(G_CONFIG["move_z_window"]) + 1):-1]
    move_sd = float(np.std(prior_moves, ddof=1))
    move_z = current_move / move_sd if move_sd > 0 else 0.0
    volumes = bars5["volume"].to_numpy(dtype="float64")
    rvol_base = float(np.mean(volumes[-21:-1]))
    rvol = float(volumes[-1] / rvol_base) if rvol_base > 0 else 0.0
    frame15 = _trend_features(bars15)
    trend15 = int(frame15.iloc[-1]["direction"])
    atr5 = float(_atr(bars5, int(G_CONFIG["atr_period"]))[-1])
    if abs(move_z) < G_CONFIG["entry_abs_z"]:
        reasons.append("3-bar move is below the frozen extreme threshold")
    elif abs(move_z) > G_CONFIG["maximum_abs_z"]:
        reasons.append("move is beyond the frozen maximum; reversal risk is excessive")
    if not (
        G_CONFIG["minimum_relative_volume"]
        <= rvol
        <= G_CONFIG["maximum_relative_volume"]
    ):
        reasons.append("relative volume is outside the frozen research range")
    if trend15 * np.sign(current_move) > 0 and abs(move_z) < G_CONFIG[
        "strong_trend_abs_z_override"
    ]:
        reasons.append("15m trend confirms the impulse; reversal entry rejected")
    if spread_bps is None:
        reasons.append("current bid-ask spread is unavailable")
    elif spread_bps > G_CONFIG["maximum_spread_bps"]:
        reasons.append("bid-ask spread exceeds the frozen maximum")
    if quote_volume_24h is None:
        reasons.append("current 24h quote volume is unavailable")
    elif quote_volume_24h < G_CONFIG["minimum_24h_quote_volume_usdt"]:
        reasons.append("24h quote volume is below the frozen liquidity minimum")
    direction = (
        "LONG" if current_move < 0 else "SHORT"
    ) if abs(move_z) >= G_CONFIG["entry_abs_z"] else None
    qualified = direction is not None and not reasons
    return {
        "direction": direction if qualified else None,
        "qualified": qualified,
        "reasons": reasons or ["extreme move, relative volume, and 15m context qualify"],
        "conditions": {
            "decision_at_ms": int(bars5.iloc[-1]["timestamp"]) + 5 * 60_000,
            "move_z_score": move_z,
            "move_return_pct": float(np.expm1(current_move) * 100),
            "relative_volume": rvol,
            "15m_trend_direction": trend15,
            "atr_5m": atr5,
            "spread_bps": spread_bps,
            "quote_volume_24h_usdt": quote_volume_24h,
        },
    }
