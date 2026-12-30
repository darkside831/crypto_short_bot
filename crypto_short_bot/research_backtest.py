from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from .research_strategies import (
    E_CONFIG,
    F_CONFIG,
    G_CONFIG,
    STRATEGY_E,
    STRATEGY_F,
    STRATEGY_G,
    _adf_residual_t,
    _atr,
    _ema,
    _ols_hedge_ratio,
    analyze_mean_reversion,
    candles_frame,
    config_hash,
    resample_ohlcv,
)
from .storage import data_path


_BAR_MS = 15 * 60_000
_DEFAULT_SPREAD_BPS = 2.0
_DEFAULT_FEE_RATE = 0.0005
_DEFAULT_SLIPPAGE_BPS = 5.0


def _performance(trades: list[dict], starting_capital: float) -> dict[str, Any]:
    ordered = sorted(trades, key=lambda trade: trade["exit_at_ms"])
    net_values = [float(trade["net_pnl"]) for trade in ordered]
    wins = [value for value in net_values if value > 0]
    losses = [value for value in net_values if value < 0]
    gross_profit = sum(wins)
    gross_loss = abs(sum(losses))
    equity = float(starting_capital)
    peak = equity
    drawdown = 0.0
    consecutive = maximum_consecutive = 0
    for pnl in net_values:
        equity += pnl
        peak = max(peak, equity)
        drawdown = max(drawdown, (peak - equity) / peak if peak > 0 else 0.0)
        if pnl < 0:
            consecutive += 1
            maximum_consecutive = max(maximum_consecutive, consecutive)
        else:
            consecutive = 0
    day_values: dict[str, float] = {}
    for trade in ordered:
        day = datetime.fromtimestamp(
            trade["exit_at_ms"] / 1000, timezone.utc
        ).date().isoformat()
        day_values[day] = day_values.get(day, 0.0) + float(trade["net_pnl"])
    daily_returns = np.array(
        [value / starting_capital for value in day_values.values()],
        dtype="float64",
    )
    sharpe = None
    if daily_returns.size > 1 and float(np.std(daily_returns, ddof=1)) > 0:
        sharpe = float(
            np.mean(daily_returns)
            / np.std(daily_returns, ddof=1)
            * np.sqrt(365)
        )
    regimes: dict[str, list[dict]] = {}
    for trade in ordered:
        regimes.setdefault(trade.get("btc_regime", "UNKNOWN"), []).append(trade)
    regime_metrics = {
        regime: {
            "trades": len(rows),
            "net_pnl": sum(float(row["net_pnl"]) for row in rows),
            "win_rate_pct": (
                100 * sum(float(row["net_pnl"]) > 0 for row in rows) / len(rows)
            ),
        }
        for regime, rows in regimes.items()
    }
    return {
        "completed_trades": len(ordered),
        "win_rate_pct": 100 * len(wins) / len(ordered) if ordered else 0.0,
        "gross_pnl": sum(float(row["gross_pnl"]) for row in ordered),
        "estimated_expenses": sum(
            float(row["fees"]) + float(row["spread"]) + float(row["slippage"])
            + float(row.get("funding") or 0.0)
            for row in ordered
        ),
        "fees": sum(float(row["fees"]) for row in ordered),
        "spread_cost_estimate": sum(float(row["spread"]) for row in ordered),
        "slippage_estimate": sum(float(row["slippage"]) for row in ordered),
        "funding_paid_received_estimate": (
            sum(float(row["funding"]) for row in ordered)
            if ordered and all(row.get("funding") is not None for row in ordered)
            else None
        ),
        "net_pnl": sum(net_values),
        "net_return_pct_of_starting_capital": (
            100 * sum(net_values) / starting_capital
            if starting_capital > 0
            else None
        ),
        "average_winning_trade": float(np.mean(wins)) if wins else None,
        "average_losing_trade": float(np.mean(losses)) if losses else None,
        "profit_factor": gross_profit / gross_loss if gross_loss else None,
        "maximum_drawdown_pct": drawdown * 100,
        "risk_adjusted_sharpe_daily": sharpe,
        "maximum_consecutive_losses": maximum_consecutive,
        "average_holding_hours": (
            float(np.mean([row["holding_hours"] for row in ordered]))
            if ordered
            else None
        ),
        "results_by_btc_regime": regime_metrics,
        "trades": ordered,
    }


def _trend_signals(frame: pd.DataFrame) -> pd.DataFrame:
    base = candles_frame(frame, timeframe_minutes=15)
    if base.empty:
        return pd.DataFrame()
    source = base.copy()
    source["close_time"] = source["timestamp"] + _BAR_MS
    enriched = {"close_time": source[["close_time"]].copy()}
    for minutes, name in ((240, "4h"), (360, "6h")):
        higher = resample_ohlcv(
            base, source_minutes=15, target_minutes=minutes
        )
        if higher.empty:
            return pd.DataFrame()
        close = higher["close"].to_numpy(dtype="float64")
        higher["ema_fast"] = _ema(close, 20)
        higher["ema_slow"] = _ema(close, 50)
        higher["atr"] = _atr(higher, 14)
        higher["momentum"] = higher["close"].pct_change(3)
        higher["strength"] = (
            (higher["ema_fast"] - higher["ema_slow"]).abs() / higher["atr"]
        )
        higher["direction"] = np.select(
            [
                (higher["close"] > higher["ema_fast"])
                & (higher["ema_fast"] > higher["ema_slow"]),
                (higher["close"] < higher["ema_fast"])
                & (higher["ema_fast"] < higher["ema_slow"]),
            ],
            [1, -1],
            default=0,
        )
        higher["close_time"] = higher["timestamp"] + minutes * 60_000
        right = higher[
            [
                "close_time", "direction", "momentum", "strength", "atr",
                "ema_fast", "ema_slow", "close",
            ]
        ].rename(
            columns={
                column: f"{name}_{column}"
                for column in (
                    "direction", "momentum", "strength", "atr",
                    "ema_fast", "ema_slow", "close",
                )
            }
        )
        enriched[name] = pd.merge_asof(
            source[["close_time"]].sort_values("close_time"),
            right.sort_values("close_time"),
            on="close_time",
            direction="backward",
            allow_exact_matches=True,
        ).drop(columns="close_time")
    result = pd.concat(
        [base.reset_index(drop=True), enriched["4h"], enriched["6h"]],
        axis=1,
    )
    direction = result["4h_direction"].where(
        result["4h_direction"] == result["6h_direction"], 0
    )
    aligned_momentum = (
        result["4h_momentum"] * direction > 0
    ) & (result["6h_momentum"] * direction > 0)
    strong_enough = np.minimum(
        result["4h_strength"], result["6h_strength"]
    ) >= E_CONFIG["minimum_trend_strength_atr"]
    proxy_turnover = (
        (base["volume"] * base["close"]).rolling(96, min_periods=96).sum()
    )
    result["turnover_24h_proxy"] = proxy_turnover
    result["trend_direction"] = direction
    result["signal_direction"] = np.where(
        (direction != 0)
        & aligned_momentum
        & strong_enough
        & (
            proxy_turnover
            >= E_CONFIG["minimum_24h_quote_volume_usdt"]
        ),
        direction,
        0,
    )
    return result


def _combined_trend_signals(
    histories: dict[str, pd.DataFrame],
) -> pd.DataFrame:
    btc = _trend_signals(histories.get("BTC/USDT:USDT", pd.DataFrame()))
    eth = _trend_signals(histories.get("ETH/USDT:USDT", pd.DataFrame()))
    if btc.empty or eth.empty:
        return pd.DataFrame()
    btc = btc.rename(
        columns={
            name: f"btc_{name}"
            for name in btc.columns
            if name != "timestamp"
        }
    )
    eth = eth.rename(
        columns={
            name: f"eth_{name}"
            for name in eth.columns
            if name != "timestamp"
        }
    )
    combined = btc.merge(
        eth,
        on="timestamp",
        how="inner",
        validate="one_to_one",
    ).sort_values("timestamp").reset_index(drop=True)
    btc_strength = np.minimum(
        combined["btc_4h_strength"], combined["btc_6h_strength"]
    )
    eth_strength = np.minimum(
        combined["eth_4h_strength"], combined["eth_6h_strength"]
    )
    choose_btc = (
        (combined["btc_signal_direction"] != 0)
        & (
            (combined["eth_signal_direction"] == 0)
            | (btc_strength >= eth_strength)
        )
    )
    choose_eth = (
        (combined["eth_signal_direction"] != 0) & ~choose_btc
    )
    combined["candidate_symbol"] = np.where(
        choose_btc,
        "BTC/USDT:USDT",
        np.where(choose_eth, "ETH/USDT:USDT", ""),
    )
    combined["signal_direction"] = np.where(
        choose_btc,
        combined["btc_signal_direction"],
        np.where(choose_eth, combined["eth_signal_direction"], 0),
    )
    combined["candidate_atr"] = np.where(
        choose_btc,
        combined["btc_4h_atr"],
        np.where(choose_eth, combined["eth_4h_atr"], np.nan),
    )
    return combined


def _btc_regime(frame: pd.DataFrame, timestamp_ms: int) -> str:
    at_or_before = frame[frame["timestamp"] + _BAR_MS <= timestamp_ms]
    if at_or_before.empty:
        return "UNKNOWN"
    latest = _trend_signals(at_or_before)
    if latest.empty:
        return "UNKNOWN"
    row = latest.iloc[-1]
    if row["4h_direction"] == row["6h_direction"] == 1:
        return "BULL"
    if row["4h_direction"] == row["6h_direction"] == -1:
        return "BEAR"
    return "RANGE_OR_MIXED"


def _simulate_trend(
    signals: pd.DataFrame,
    *,
    start_ms: int,
    end_ms: int,
    starting_capital: float,
    fee_rate: float,
    slippage_bps: float,
    spread_bps: float,
    exit_mode: str,
    btc_frame: pd.DataFrame,
) -> dict[str, Any]:
    if signals.empty or len(signals) < 2:
        return _performance([], starting_capital)
    equity = float(starting_capital)
    position = None
    trades = []
    for index in range(1, len(signals)):
        row = signals.iloc[index]
        previous = signals.iloc[index - 1]
        timestamp = int(row["timestamp"])
        if timestamp < start_ms or timestamp >= end_ms:
            continue
        if position:
            exit_price = None
            exit_reason = ""
            prefix = "btc" if position["symbol"].startswith("BTC/") else "eth"
            current_low = float(row[f"{prefix}_low"])
            current_high = float(row[f"{prefix}_high"])
            current_open = float(row[f"{prefix}_open"])
            if position["direction"] > 0 and current_low <= position["stop"]:
                exit_price = min(current_open, position["stop"])
                exit_reason = "atr_protective_stop"
            elif position["direction"] < 0 and current_high >= position["stop"]:
                exit_price = max(current_open, position["stop"])
                exit_reason = "atr_protective_stop"
            elif (
                exit_mode == "trend_reversal"
                and int(previous[f"{prefix}_trend_direction"])
                == -position["direction"]
            ):
                exit_price = current_open
                exit_reason = "higher_timeframe_trend_reversal"
            elif index - position["entry_index"] >= E_CONFIG[
                "maximum_holding_bars_15m"
            ]:
                exit_price = current_open
                exit_reason = "maximum_holding_period"
            if exit_price is not None:
                trade = _close_directional(
                    position,
                    exit_price,
                    timestamp,
                    equity,
                    fee_rate,
                    slippage_bps,
                    spread_bps,
                    exit_reason,
                    _btc_regime(btc_frame, position["entry_at_ms"]),
                )
                trades.append(trade)
                equity += trade["net_pnl"]
                position = None
            elif exit_mode == "atr_trailing":
                if position["direction"] > 0:
                    position["best_price"] = max(
                        position["best_price"], current_high
                    )
                    position["stop"] = max(
                        position["stop"],
                        position["best_price"]
                        - E_CONFIG["trailing_atr_multiple"] * position["atr"],
                    )
                else:
                    position["best_price"] = min(
                        position["best_price"], current_low
                    )
                    position["stop"] = min(
                        position["stop"],
                        position["best_price"]
                        + E_CONFIG["trailing_atr_multiple"] * position["atr"],
                    )
        if position is None and int(previous["signal_direction"]) != 0:
            direction = int(previous["signal_direction"])
            symbol = str(previous["candidate_symbol"])
            prefix = "btc" if symbol.startswith("BTC/") else "eth"
            entry = float(row[f"{prefix}_open"])
            atr = float(previous["candidate_atr"])
            stop_distance = E_CONFIG["stop_atr_multiple"] * atr
            if not np.isfinite(stop_distance) or stop_distance <= 0:
                continue
            risk_budget = equity * E_CONFIG["risk_fraction_per_trade"]
            quantity = min(
                risk_budget / stop_distance,
                equity * E_CONFIG["maximum_notional_fraction"] / entry,
            )
            if quantity <= 0:
                continue
            position = {
                "direction": direction,
                "entry": entry,
                "entry_index": index,
                "entry_at_ms": timestamp,
                "quantity": quantity,
                "notional": quantity * entry,
                "atr": atr,
                "best_price": entry,
                "stop": (
                    entry - stop_distance
                    if direction > 0
                    else entry + stop_distance
                ),
                "symbol": symbol,
            }
    if position:
        last = signals.iloc[-1]
        exit_at = int(last["timestamp"]) + _BAR_MS
        if position["entry_at_ms"] < end_ms and exit_at > start_ms:
            prefix = "btc" if position["symbol"].startswith("BTC/") else "eth"
            trade = _close_directional(
                position,
                float(last[f"{prefix}_close"]),
                min(exit_at, end_ms),
                equity,
                fee_rate,
                slippage_bps,
                spread_bps,
                "test_period_end",
                _btc_regime(btc_frame, position["entry_at_ms"]),
            )
            trades.append(trade)
    return _performance(trades, starting_capital)


def _close_directional(
    position: dict,
    exit_price: float,
    exit_at_ms: int,
    equity: float,
    fee_rate: float,
    slippage_bps: float,
    spread_bps: float,
    reason: str,
    regime: str,
) -> dict:
    notional = float(position["notional"])
    gross = (
        (float(exit_price) - float(position["entry"]))
        * float(position["quantity"])
        * int(position["direction"])
    )
    fees = 2 * notional * fee_rate
    spread = notional * spread_bps / 10_000.0
    slippage = 2 * notional * slippage_bps / 10_000.0
    net = gross - fees - spread - slippage
    return {
        "symbol": position["symbol"],
        "direction": "LONG" if position["direction"] > 0 else "SHORT",
        "entry_at_ms": position["entry_at_ms"],
        "exit_at_ms": int(exit_at_ms),
        "entry_price": position["entry"],
        "exit_price": float(exit_price),
        "notional": notional,
        "gross_pnl": gross,
        "fees": fees,
        "spread": spread,
        "slippage": slippage,
        "funding": None,
        "net_pnl": net,
        "exit_reason": reason,
        "holding_hours": max(0.0, (exit_at_ms - position["entry_at_ms"]) / 3_600_000),
        "btc_regime": regime,
    }


def _pair_signals(btc_frame: pd.DataFrame, eth_frame: pd.DataFrame) -> pd.DataFrame:
    btc = candles_frame(btc_frame, timeframe_minutes=15)
    eth = candles_frame(eth_frame, timeframe_minutes=15)
    paired = btc.merge(
        eth,
        on="timestamp",
        how="inner",
        suffixes=("_btc", "_eth"),
        validate="one_to_one",
    ).sort_values("timestamp").reset_index(drop=True)
    window = int(F_CONFIG["hedge_window_bars"])
    rows = []
    for index, row in paired.iterrows():
        signal = 0
        beta = residual_sd = z_score = float("nan")
        adf_t = float("nan")
        stability = float("nan")
        if index + 1 >= window:
            sample = paired.iloc[index - window + 1:index + 1]
            btc_log = np.log(sample["close_btc"].to_numpy(dtype="float64"))
            eth_log = np.log(sample["close_eth"].to_numpy(dtype="float64"))
            try:
                _, beta, residual = _ols_hedge_ratio(btc_log, eth_log)
                half = window // 2
                _, first, _ = _ols_hedge_ratio(btc_log[:half], eth_log[:half])
                _, second, _ = _ols_hedge_ratio(btc_log[half:], eth_log[half:])
                stability = abs(first - second) / max(abs(beta), 1e-12)
                residual_sd = float(np.std(residual, ddof=1))
                z_score = (
                    float((residual[-1] - np.mean(residual)) / residual_sd)
                    if residual_sd > 0
                    else float("nan")
                )
                adf_t = _adf_residual_t(residual)
                if (
                    beta > 0
                    and stability <= F_CONFIG["maximum_hedge_ratio_change"]
                    and adf_t is not None
                    and adf_t <= F_CONFIG["engle_granger_adf_t_threshold"]
                ):
                    if z_score >= F_CONFIG["entry_z"]:
                        signal = -1
                    elif z_score <= -F_CONFIG["entry_z"]:
                        signal = 1
            except (ValueError, FloatingPointError):
                pass
        rows.append(
            {
                **row.to_dict(),
                "signal_direction": signal,
                "hedge_ratio": beta,
                "residual_sd": residual_sd,
                "spread_z": z_score,
                "adf_t": adf_t,
                "hedge_stability": stability,
            }
        )
    return pd.DataFrame(rows)


def _mean_reversion_signals(
    candles_5m: pd.DataFrame,
    candles_15m: pd.DataFrame,
) -> pd.DataFrame:
    bars5 = candles_frame(candles_5m, timeframe_minutes=5)
    bars15 = candles_frame(candles_15m, timeframe_minutes=15)
    if bars5.empty or bars15.empty:
        return pd.DataFrame()
    move_bars = int(G_CONFIG["move_lookback_bars"])
    moves = np.log(bars5["close"] / bars5["close"].shift(move_bars))
    prior_sd = moves.rolling(
        int(G_CONFIG["move_z_window"]), min_periods=int(G_CONFIG["move_z_window"])
    ).std(ddof=1).shift(1)
    move_z = moves / prior_sd
    rvol_base = bars5["volume"].rolling(20, min_periods=20).mean().shift(1)
    rvol = bars5["volume"] / rvol_base.replace(0, np.nan)
    context = _trend_features(bars15)
    context["close_time"] = context["timestamp"] + 15 * 60_000
    context = context[
        ["close_time", "direction", "ema_fast", "ema_slow"]
    ].rename(
        columns={
            "direction": "context_direction",
            "ema_fast": "context_ema_fast",
            "ema_slow": "context_ema_slow",
        }
    )
    bars5["decision_at"] = bars5["timestamp"] + 5 * 60_000
    aligned = pd.merge_asof(
        bars5.sort_values("decision_at"),
        context.sort_values("close_time"),
        left_on="decision_at",
        right_on="close_time",
        direction="backward",
    )
    aligned["move_z"] = move_z.to_numpy()
    aligned["relative_volume"] = rvol.to_numpy()
    aligned["atr_5m"] = _atr(bars5, int(G_CONFIG["atr_period"]))
    aligned["turnover_24h_proxy"] = (
        (bars5["volume"] * bars5["close"])
        .rolling(288, min_periods=288)
        .sum()
        .to_numpy()
    )
    aligned["signal_direction"] = 0
    qualifies = (
        (aligned["move_z"].abs() >= G_CONFIG["entry_abs_z"])
        & (aligned["move_z"].abs() <= G_CONFIG["maximum_abs_z"])
        & (aligned["relative_volume"] >= G_CONFIG["minimum_relative_volume"])
        & (aligned["relative_volume"] <= G_CONFIG["maximum_relative_volume"])
        & (
            (aligned["context_direction"] * np.sign(aligned["move_z"]) <= 0)
            | (
                aligned["move_z"].abs()
                >= G_CONFIG["strong_trend_abs_z_override"]
            )
        )
        & (
            aligned["turnover_24h_proxy"]
            >= G_CONFIG["minimum_24h_quote_volume_usdt"]
        )
    )
    aligned.loc[qualifies, "signal_direction"] = np.where(
        aligned.loc[qualifies, "move_z"] < 0, 1, -1
    )
    return aligned


def _combined_mean_reversion_signals(
    histories_5m: dict[str, pd.DataFrame],
    histories_15m: dict[str, pd.DataFrame],
) -> pd.DataFrame:
    aligned_histories = {}
    for symbol in G_CONFIG["universe"]:
        frame5 = histories_5m.get(symbol, pd.DataFrame())
        frame15 = histories_15m.get(symbol, pd.DataFrame())
        if frame5.empty or frame15.empty:
            continue
        prepared = _mean_reversion_signals(frame5, frame15)
        if prepared.empty:
            continue
        aligned_histories[symbol] = prepared.set_index("timestamp")
    if not aligned_histories:
        return pd.DataFrame()

    def prefix_for(symbol: str) -> str:
        return symbol.split("/", 1)[0].lower()

    rows = []
    all_times = sorted(
        set().union(*(set(frame.index.astype(int)) for frame in aligned_histories.values()))
    )
    for timestamp in all_times:
        available = {
            symbol: frame.loc[timestamp]
            for symbol, frame in aligned_histories.items()
            if timestamp in frame.index
        }
        eligible = [
            (symbol, row)
            for symbol, row in available.items()
            if int(row["signal_direction"]) != 0
        ]
        result = {"timestamp": int(timestamp), "signal_direction": 0}
        for symbol, candle in available.items():
            prefix = prefix_for(symbol)
            for column in (
                "open", "high", "low", "close", "atr_5m", "move_z",
                "relative_volume", "context_direction",
            ):
                result[f"{prefix}_{column}"] = candle[column]
        if not eligible:
            result["candidate_symbol"] = ""
            result["candidate_atr"] = None
            result["candidate_move_z"] = None
        else:
            symbol, chosen = max(
                eligible,
                key=lambda item: abs(float(item[1]["move_z"])),
            )
            result["candidate_symbol"] = symbol
            result["signal_direction"] = int(chosen["signal_direction"])
            result["candidate_atr"] = float(chosen["atr_5m"])
            result["candidate_move_z"] = float(chosen["move_z"])
        rows.append(result)
    return pd.DataFrame(rows).sort_values("timestamp").reset_index(drop=True)


def _simulate_mean_reversion(
    signals: pd.DataFrame,
    *,
    start_ms: int,
    end_ms: int,
    starting_capital: float,
    fee_rate: float,
    slippage_bps: float,
    spread_bps: float,
    btc_frame: pd.DataFrame,
) -> dict[str, Any]:
    if signals.empty or len(signals) < 2:
        return _performance([], starting_capital)
    equity = float(starting_capital)
    position = None
    trades = []
    for index in range(1, len(signals)):
        row, previous = signals.iloc[index], signals.iloc[index - 1]
        timestamp = int(row["timestamp"])
        if timestamp < start_ms or timestamp >= end_ms:
            continue
        if position:
            prefix = position["symbol"].split("/", 1)[0].lower()
            if f"{prefix}_open" not in row:
                continue
            exit_price = None
            reason = ""
            if (
                position["direction"] > 0
                and float(row[f"{prefix}_low"]) <= position["stop"]
            ):
                exit_price = min(float(row[f"{prefix}_open"]), position["stop"])
                reason = "atr_protective_stop"
            elif (
                position["direction"] < 0
                and float(row[f"{prefix}_high"]) >= position["stop"]
            ):
                exit_price = max(float(row[f"{prefix}_open"]), position["stop"])
                reason = "atr_protective_stop"
            elif abs(float(previous[f"{prefix}_move_z"])) <= G_CONFIG["exit_abs_z"]:
                exit_price = float(row[f"{prefix}_open"])
                reason = "move_reverted"
            elif index - position["entry_index"] >= G_CONFIG[
                "maximum_holding_bars_5m"
            ]:
                exit_price = float(row[f"{prefix}_open"])
                reason = "maximum_holding_period"
            if exit_price is not None:
                trade = _close_directional(
                    position,
                    exit_price,
                    timestamp,
                    equity,
                    fee_rate,
                    slippage_bps,
                    spread_bps,
                    reason,
                    _btc_regime(btc_frame, position["entry_at_ms"]),
                )
                trades.append(trade)
                equity += trade["net_pnl"]
                position = None
        if position is None and int(previous["signal_direction"]) != 0:
            symbol = str(previous["candidate_symbol"])
            prefix = symbol.split("/", 1)[0].lower()
            if f"{prefix}_open" not in row:
                continue
            direction = int(previous["signal_direction"])
            entry = float(row[f"{prefix}_open"])
            atr = float(previous["candidate_atr"])
            stop_distance = G_CONFIG["stop_atr_multiple"] * atr
            if not np.isfinite(stop_distance) or stop_distance <= 0:
                continue
            risk_budget = equity * G_CONFIG["risk_fraction_per_trade"]
            quantity = min(
                risk_budget / stop_distance,
                equity * G_CONFIG["maximum_notional_fraction"] / entry,
            )
            if quantity <= 0:
                continue
            position = {
                "direction": direction,
                "entry": entry,
                "entry_index": index,
                "entry_at_ms": timestamp,
                "quantity": quantity,
                "notional": quantity * entry,
                "atr": atr,
                "best_price": entry,
                "stop": (
                    entry - stop_distance
                    if direction > 0
                    else entry + stop_distance
                ),
                "symbol": symbol,
            }
    if position:
        last = signals[signals["timestamp"] < end_ms]
        if not last.empty:
            final = last.iloc[-1]
            prefix = position["symbol"].split("/", 1)[0].lower()
            close_at = min(int(final["timestamp"]) + 5 * 60_000, end_ms)
            trades.append(
                _close_directional(
                    position,
                    float(final[f"{prefix}_close"]),
                    close_at,
                    equity,
                    fee_rate,
                    slippage_bps,
                    spread_bps,
                    "test_period_end",
                    _btc_regime(btc_frame, position["entry_at_ms"]),
                )
            )
    return _performance(trades, starting_capital)


def _simulate_pairs(
    signals: pd.DataFrame,
    *,
    start_ms: int,
    end_ms: int,
    starting_capital: float,
    fee_rate: float,
    slippage_bps: float,
    spread_bps: float,
    btc_frame: pd.DataFrame,
) -> dict[str, Any]:
    if signals.empty or len(signals) < 2:
        return _performance([], starting_capital)
    equity = float(starting_capital)
    position = None
    trades = []
    for index in range(1, len(signals)):
        row, previous = signals.iloc[index], signals.iloc[index - 1]
        timestamp = int(row["timestamp"])
        if timestamp < start_ms or timestamp >= end_ms:
            continue
        if position:
            z_value = float(previous["spread_z"])
            exit_reason = ""
            if np.isfinite(z_value) and abs(z_value) >= F_CONFIG["stop_z"]:
                exit_reason = "spread_z_stop"
            elif np.isfinite(z_value) and abs(z_value) <= F_CONFIG["exit_z"]:
                exit_reason = "spread_reversion"
            elif index - position["entry_index"] >= F_CONFIG[
                "maximum_holding_bars"
            ]:
                exit_reason = "maximum_holding_period"
            if exit_reason:
                btc_exit, eth_exit = float(row["open_btc"]), float(row["open_eth"])
                trade = _close_pair(
                    position,
                    btc_exit,
                    eth_exit,
                    timestamp,
                    fee_rate,
                    slippage_bps,
                    spread_bps,
                    exit_reason,
                    _btc_regime(btc_frame, position["entry_at_ms"]),
                )
                trades.append(trade)
                equity += trade["net_pnl"]
                position = None
        if (
            position is None
            and int(previous["signal_direction"]) != 0
            and start_ms <= timestamp < end_ms
        ):
            beta = float(previous["hedge_ratio"])
            residual_sd = float(previous["residual_sd"])
            if beta <= 0 or residual_sd <= 0 or not np.isfinite(residual_sd):
                continue
            max_total = equity * F_CONFIG["maximum_total_notional_fraction"]
            risk_cash = equity * F_CONFIG["risk_fraction_per_pair"]
            eth_notional = min(
                risk_cash / (1.5 * residual_sd),
                max_total / (1.0 + beta),
            )
            btc_notional = beta * eth_notional
            if eth_notional <= 0 or btc_notional <= 0:
                continue
            eth_price, btc_price = float(row["open_eth"]), float(row["open_btc"])
            direction = int(previous["signal_direction"])
            position = {
                "entry_index": index,
                "entry_at_ms": timestamp,
                "direction": direction,
                "beta": beta,
                "eth_entry": eth_price,
                "btc_entry": btc_price,
                "eth_qty": eth_notional / eth_price,
                "btc_qty": btc_notional / btc_price,
                "eth_notional": eth_notional,
                "btc_notional": btc_notional,
                "entry_z": float(previous["spread_z"]),
            }
    if position:
        last = signals.iloc[-1]
        end_at = min(int(last["timestamp"]) + _BAR_MS, end_ms)
        trade = _close_pair(
            position,
            float(last["close_btc"]),
            float(last["close_eth"]),
            end_at,
            fee_rate,
            slippage_bps,
            spread_bps,
            "test_period_end",
            _btc_regime(btc_frame, position["entry_at_ms"]),
        )
        trades.append(trade)
    return _performance(trades, starting_capital)


def _close_pair(
    position: dict,
    btc_exit: float,
    eth_exit: float,
    exit_at_ms: int,
    fee_rate: float,
    slippage_bps: float,
    spread_bps: float,
    reason: str,
    regime: str,
) -> dict:
    direction = int(position["direction"])
    eth_side = direction
    btc_side = -direction
    eth_gross = (
        (eth_exit - position["eth_entry"]) * position["eth_qty"] * eth_side
    )
    btc_gross = (
        (btc_exit - position["btc_entry"]) * position["btc_qty"] * btc_side
    )
    gross = eth_gross + btc_gross
    combined_notional = position["eth_notional"] + position["btc_notional"]
    fees = 2 * combined_notional * fee_rate
    spread = combined_notional * spread_bps / 10_000
    slippage = 2 * combined_notional * slippage_bps / 10_000
    legs = [
        {
            "symbol": "ETH/USDT:USDT",
            "side": "LONG" if eth_side > 0 else "SHORT",
            "entry_price": position["eth_entry"],
            "exit_price": eth_exit,
            "quantity": position["eth_qty"],
            "gross_pnl": eth_gross,
            "notional": position["eth_notional"],
        },
        {
            "symbol": "BTC/USDT:USDT",
            "side": "LONG" if btc_side > 0 else "SHORT",
            "entry_price": position["btc_entry"],
            "exit_price": btc_exit,
            "quantity": position["btc_qty"],
            "gross_pnl": btc_gross,
            "notional": position["btc_notional"],
        },
    ]
    return {
        "symbol": "ETH/USDT:USDT + BTC/USDT:USDT",
        "direction": (
            "LONG_ETH_SHORT_BTC" if direction > 0 else "SHORT_ETH_LONG_BTC"
        ),
        "entry_at_ms": position["entry_at_ms"],
        "exit_at_ms": int(exit_at_ms),
        "entry_price": position["eth_entry"],
        "exit_price": eth_exit,
        "notional": combined_notional,
        "gross_pnl": gross,
        "fees": fees,
        "spread": spread,
        "slippage": slippage,
        "funding": None,
        "net_pnl": gross - fees - spread - slippage,
        "exit_reason": reason,
        "holding_hours": max(
            0.0, (exit_at_ms - position["entry_at_ms"]) / 3_600_000
        ),
        "btc_regime": regime,
        "legs": legs,
        "partial_execution_stress_estimate": (
            combined_notional
            * F_CONFIG["partial_execution_stress_bps_per_leg"]
            / 10_000
        ),
    }


def _load_history(database_path: str | Path) -> dict[str, pd.DataFrame]:
    connection = sqlite3.connect(
        f"{Path(database_path).resolve().as_uri()}?mode=ro", uri=True
    )
    try:
        rows = connection.execute(
            "SELECT symbol,timestamp,open,high,low,close,volume "
            "FROM historical_ohlcv WHERE timeframe='15m' "
            "ORDER BY symbol,timestamp"
        ).fetchall()
    finally:
        connection.close()
    by_symbol: dict[str, pd.DataFrame] = {}
    if rows:
        grouped: dict[str, list] = {}
        for row in rows:
            grouped.setdefault(str(row[0]), []).append(list(row[1:]))
        for symbol, candles in grouped.items():
            by_symbol[symbol] = candles_frame(candles, timeframe_minutes=15)
    return by_symbol


def _extract_legacy_test_period(database_path: str | Path) -> dict | None:
    connection = sqlite3.connect(
        f"{Path(database_path).resolve().as_uri()}?mode=ro", uri=True
    )
    try:
        row = connection.execute(
            "SELECT report_json FROM strategy_backtest_runs ORDER BY id DESC LIMIT 1"
        ).fetchone()
    finally:
        connection.close()
    if not row:
        return None
    report = json.loads(row[0])
    period = report.get("period", {})
    if not period.get("start") or not period.get("end"):
        return None
    start = datetime.fromisoformat(period["start"].replace("Z", "+00:00"))
    end = datetime.fromisoformat(period["end"].replace("Z", "+00:00"))
    training_bars = int(period.get("training_bars", 0))
    test_start = int(start.timestamp() * 1000) + training_bars * _BAR_MS
    test_end = int(end.timestamp() * 1000) + _BAR_MS
    return {
        "start_ms": int(start.timestamp() * 1000),
        "validation_start_ms": test_start,
        "test_start_ms": test_start,
        "test_end_ms": test_end,
        "source": "existing A-D frozen out-of-sample comparison window",
        "common_completed_bars": period.get("common_completed_bars"),
    }


def _legacy_strategy_metrics(
    report_db: str | Path,
    *,
    starting_capital: float,
    spread_bps: float,
) -> dict:
    connection = sqlite3.connect(
        f"{Path(report_db).resolve().as_uri()}?mode=ro", uri=True
    )
    try:
        row = connection.execute(
            "SELECT report_json FROM strategy_backtest_runs ORDER BY id DESC LIMIT 1"
        ).fetchone()
    finally:
        connection.close()
    if not row:
        return {}
    report = json.loads(row[0])
    results = {}
    for name, strategy in report.get("strategies", {}).items():
        outcome = strategy.get("out_of_sample") or {}
        trades = []
        for trade in outcome.get("trades", []):
            notional = float(trade.get("margin", 0)) * float(
                trade.get("leverage", 1)
            )
            incremental_spread = notional * spread_bps / 10_000.0
            trades.append(
                {
                    "exit_at_ms": int(
                        datetime.fromisoformat(
                            trade["exit_at"].replace("Z", "+00:00")
                        ).timestamp() * 1000
                    ),
                    "net_pnl": float(trade["net_pnl"]) - incremental_spread,
                    "gross_pnl": float(trade["gross_pnl"]),
                    "fees": float(trade.get("entry_fee", 0))
                    + float(trade.get("exit_fee", 0)),
                    "spread": incremental_spread,
                    "slippage": float(trade.get("slippage", 0)),
                    "funding": trade.get("funding_paid"),
                    "holding_hours": float(trade.get("holding_hours", 0)),
                    "btc_regime": "NOT_RECLASSIFIED",
                }
            )
        metrics = _performance(trades, starting_capital)
        metrics["original_report_net_pnl_before_incremental_spread"] = outcome.get(
            "net_pnl"
        )
        metrics["funding_data_complete_in_source"] = outcome.get(
            "funding_data_complete"
        )
        results[name] = metrics
    return results


def run_research_backtests(
    database_path: str | Path,
    *,
    starting_capital: float,
    fee_rate: float = _DEFAULT_FEE_RATE,
    slippage_bps: float = _DEFAULT_SLIPPAGE_BPS,
    spread_bps: float = _DEFAULT_SPREAD_BPS,
    historical_5m: dict[str, list[list]] | None = None,
) -> dict[str, Any]:
    """Run frozen E/F/G configurations on genuine cached candles chronologically."""
    data = _load_history(database_path)
    btc = data.get("BTC/USDT:USDT", pd.DataFrame())
    eth = data.get("ETH/USDT:USDT", pd.DataFrame())
    benchmark = _extract_legacy_test_period(database_path)
    if benchmark is None or btc.empty or eth.empty:
        return {
            "status": "INSUFFICIENT_DATA",
            "reason": "No stored common A-D test window and synchronized BTC/ETH 15m history is required.",
            "configurations": {
                strategy: {
                    "config": config,
                    "sha256": config_hash(config),
                }
                for strategy, config in STRATEGY_CONFIGS.items()
            },
            "data_coverage": {},
        }
    common = btc.merge(eth[["timestamp"]], on="timestamp", how="inner")
    test_start = int(benchmark["test_start_ms"])
    test_end = int(benchmark["test_end_ms"])
    common_start = max(int(common["timestamp"].min()), int(benchmark["start_ms"]))
    validation_start = common_start + int((test_start - common_start) * 0.70)
    periods = {
        "training": (common_start, validation_start),
        "validation": (validation_start, test_start),
        "untouched_test": (test_start, test_end),
    }

    all_results: dict[str, Any] = {}
    trend_reports = {}
    combined_trend = _combined_trend_signals(data)
    for exit_mode, label in (
        ("trend_reversal", "E: ATR STOP + TREND REVERSAL"),
        ("atr_trailing", "E: ATR TRAILING SHADOW"),
    ):
        period_metrics = {}
        for period_name, (period_start, period_end) in periods.items():
            period_metrics[period_name] = _simulate_trend(
                combined_trend,
                start_ms=period_start,
                end_ms=period_end,
                starting_capital=starting_capital,
                fee_rate=fee_rate,
                slippage_bps=slippage_bps,
                spread_bps=spread_bps,
                exit_mode=exit_mode,
                btc_frame=btc,
            )
        trend_reports[label] = {
            **period_metrics,
            "single_shared_e_portfolio": True,
            "exit_mode": exit_mode,
        }

    pairs = _pair_signals(btc, eth)
    pair_periods = {
        period_name: _simulate_pairs(
            pairs,
            start_ms=period_start,
            end_ms=period_end,
            starting_capital=starting_capital,
            fee_rate=fee_rate,
            slippage_bps=slippage_bps,
            spread_bps=spread_bps,
            btc_frame=btc,
        )
        for period_name, (period_start, period_end) in periods.items()
    }
    all_results[STRATEGY_F] = {
        "training": {"period_ms": periods["training"]},
        "validation": {"period_ms": periods["validation"]},
        **pair_periods,
        "data_coverage": {
            "synchronized_15m_bars": len(common),
            "btc_rows": len(btc),
            "eth_rows": len(eth),
        },
    }

    g_histories_5m = {
        symbol: candles_frame(rows, timeframe_minutes=5)
        for symbol, rows in (historical_5m or {}).items()
        if symbol in G_CONFIG["universe"]
    }
    g_coverage = {
        symbol: {
            "bars_5m": len(frame),
            "test_period_bars": int(
                (
                    (frame["timestamp"] >= test_start)
                    & (frame["timestamp"] < test_end)
                ).sum()
            ),
        }
        for symbol, frame in g_histories_5m.items()
    }
    g_test_symbols = [
        symbol
        for symbol, coverage in g_coverage.items()
        if coverage["test_period_bars"] >= 288
        and not data.get(symbol, pd.DataFrame()).empty
    ]
    if g_test_symbols:
        g_signals = _combined_mean_reversion_signals(
            g_histories_5m,
            data,
        )
        g_period_metrics = {
            period_name: _simulate_mean_reversion(
                g_signals,
                start_ms=period_start,
                end_ms=period_end,
                starting_capital=starting_capital,
                fee_rate=fee_rate,
                slippage_bps=slippage_bps,
                spread_bps=spread_bps,
                btc_frame=btc,
            )
            for period_name, (period_start, period_end) in periods.items()
        }
        all_results[STRATEGY_G] = {
            "status": "CALCULATED",
            **g_period_metrics,
            "available_5m_symbols": g_test_symbols,
            "coverage_by_symbol": g_coverage,
            "required_5m_symbols": G_CONFIG["universe"],
        }
    else:
        all_results[STRATEGY_G] = {
            "status": "INSUFFICIENT_DATA",
            "reason": (
                "No genuine 5m BingX OHLCV covers at least one full day of the "
                "frozen A-D untouched test window; 15m data is not substituted "
                "or resampled into synthetic 5m candles."
            ),
            "available_5m_symbols": list(g_histories_5m),
            "coverage_by_symbol": g_coverage,
            "required_5m_symbols": G_CONFIG["universe"],
            "test_period_ms": periods["untouched_test"],
        }
    all_results[STRATEGY_E] = {
        "status": "CALCULATED",
        "training_period_ms": periods["training"],
        "validation_period_ms": periods["validation"],
        "untouched_test_period_ms": periods["untouched_test"],
        "exit_variants": trend_reports,
    }
    legacy = _legacy_strategy_metrics(
        database_path,
        starting_capital=starting_capital,
        spread_bps=spread_bps,
    )
    return {
        "status": "PARTIAL_DATA",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "period": {
            "training_start_ms": periods["training"][0],
            "training_end_ms": periods["training"][1],
            "validation_start_ms": periods["validation"][0],
            "validation_end_ms": periods["validation"][1],
            "untouched_test_start_ms": test_start,
            "untouched_test_end_ms": test_end,
            "comparison_window_source": benchmark["source"],
        },
        "starting_capital_per_strategy": float(starting_capital),
        "cost_assumptions": {
            "taker_fee_per_side": float(fee_rate),
            "slippage_bps_per_side": float(slippage_bps),
            "historical_spread_round_trip_bps_assumption": float(spread_bps),
            "funding": "not available from cached historical OHLCV; excluded and marked unknown",
        },
        "data_coverage": {
            symbol: {
                "bars_15m": len(frame),
                "first_timestamp_ms": (
                    int(frame.iloc[0]["timestamp"]) if not frame.empty else None
                ),
                "last_timestamp_ms": (
                    int(frame.iloc[-1]["timestamp"]) if not frame.empty else None
                ),
            }
            for symbol, frame in data.items()
        },
        "configurations": {
            strategy: {
                "config": config,
                "sha256": config_hash(config),
            }
            for strategy, config in STRATEGY_CONFIGS.items()
        },
        "new_strategies": all_results,
        "existing_a_d_oos_with_incremental_spread_assumption": legacy,
        "no_trade_baseline": {
            "net_pnl": 0.0,
            "net_return_pct_of_starting_capital": 0.0,
            "estimated_expenses": 0.0,
        },
        "limitations": [
            "Historical bid-ask spread and depth are absent; new strategies use a frozen 2 bps round-trip sensitivity assumption.",
            "Cached historical OHLCV contains 15m bars only; G requires genuine 5m candles and is not scored.",
            "Historical funding rates are not stored and are excluded; net results are incomplete cost estimates.",
            "F's residual ADF critical value is an approximate screening diagnostic, not proof of persistent cointegration.",
            "BTC/ETH price series and all indicators use completed synchronized candles; entries are next-bar opens.",
        ],
    }


STRATEGY_CONFIGS = {
    STRATEGY_E: E_CONFIG,
    STRATEGY_F: F_CONFIG,
    STRATEGY_G: G_CONFIG,
}


def main() -> None:
    from .config import load_config
    from .research_portfolio import (
        PROJECT_ROOT,
        RESEARCH_DATABASES,
        ResearchPortfolio,
    )

    config = load_config()
    g_portfolio = ResearchPortfolio(
        STRATEGY_G,
        RESEARCH_DATABASES[STRATEGY_G],
        config,
    )
    try:
        historical_5m = g_portfolio.market_candles("5m")
    finally:
        g_portfolio.close()
    report = run_research_backtests(
        data_path("crypto_short_bot.db"),
        starting_capital=float(config.get("starting_active_capital", 8.0)),
        fee_rate=float(config.get("paper_taker_fee_rate", _DEFAULT_FEE_RATE)),
        slippage_bps=float(
            config.get("paper_slippage_bps", _DEFAULT_SLIPPAGE_BPS)
        ),
        historical_5m=historical_5m,
    )
    for strategy in (STRATEGY_E, STRATEGY_F, STRATEGY_G):
        portfolio = ResearchPortfolio(
            strategy,
            RESEARCH_DATABASES[strategy],
            config,
        )
        try:
            portfolio.save_historical_report(report)
        finally:
            portfolio.close()
    print(f"Research backtest report saved: {report['status']}")
    for strategy, result in report.get("new_strategies", {}).items():
        print(f"{strategy}: {result.get('status', 'CALCULATED')}")


if __name__ == "__main__":
    main()
