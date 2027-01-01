from __future__ import annotations

import numpy as np
import pandas as pd

from .indicators import ema, macd, rsi
from .models import Candidate
from .scanner import candles_to_frame


def rsi_in_range(
    candles: list[list],
    minimum: float,
    maximum: float,
) -> bool:
    frame = candles_to_frame(candles)
    if len(frame) < 15:
        return False
    current_rsi = float(rsi(frame["close"], 14).iloc[-1])
    return bool(np.isfinite(current_rsi) and minimum <= current_rsi <= maximum)


def btc_bearish_hourly_context(candles: list[list]) -> bool:
    """Use only complete UTC hours built from four contiguous 15-minute candles."""
    frame = candles_to_frame(candles)
    if frame.empty:
        return False

    hourly_rows: dict[int, list[tuple[int, float]]] = {}
    for timestamp, close in frame[["timestamp", "close"]].itertuples(
        index=False,
        name=None,
    ):
        candle_timestamp = int(timestamp)
        hour_start = candle_timestamp // 3_600_000 * 3_600_000
        hourly_rows.setdefault(hour_start, []).append(
            (candle_timestamp, float(close))
        )

    hourly_closes = []
    for hour_start, rows in sorted(hourly_rows.items()):
        rows.sort()
        if (
            len(rows) == 4
            and [timestamp for timestamp, _ in rows]
            == [hour_start + offset * 900_000 for offset in range(4)]
        ):
            hourly_closes.append(rows[-1][1])

    if len(hourly_closes) < 21:
        return False
    hourly_close = hourly_closes[-1]
    hourly_ema21 = float(ema(pd.Series(hourly_closes), 21).iloc[-1])
    return bool(
        np.isfinite(hourly_ema21)
        and hourly_close < hourly_ema21
    )


def btc_bearish_context(candles: list[list]) -> bool:
    frame = candles_to_frame(candles)
    if len(frame) < 60:
        return False
    close = frame["close"]
    ema21 = ema(close, 21).iloc[-1]
    ema50 = ema(close, 50).iloc[-1]
    _, _, histogram = macd(close)
    return bool(close.iloc[-1] < ema21 < ema50 and histogram.iloc[-1] < 0)


def score_bearish_continuation(
    symbol: str,
    change_24h_pct: float,
    candles: list[list],
    weights: dict,
    *,
    bitcoin_bearish: bool,
    spread_bps: float | None = None,
    max_spread_bps: float = 20.0,
) -> Candidate:
    """Score only completed candles for a bearish continuation setup."""
    frame = candles_to_frame(candles)
    candidate = Candidate(
        symbol,
        float(change_24h_pct),
        float(frame["close"].iloc[-1]) if len(frame) else 0.0,
    )
    if len(frame) < 60:
        candidate.rejection_reasons = ("insufficient completed candle history",)
        return candidate

    close = frame["close"]
    high = frame["high"]
    low = frame["low"]
    volume = frame["volume"]
    ema9, ema21, ema50 = ema(close, 9), ema(close, 21), ema(close, 50)
    macd_line, signal_line, histogram = macd(close)
    rsi_series = rsi(close, 14)

    recent_highs = high.iloc[-8:]
    recent_lows = low.iloc[-8:]
    lower_highs = bool(
        recent_highs.iloc[-1] < recent_highs.iloc[:4].max()
        and recent_highs.iloc[-4:].mean() < recent_highs.iloc[:4].mean()
    )
    lower_lows = bool(
        recent_lows.iloc[-1] < recent_lows.iloc[:4].min()
        and recent_lows.iloc[-4:].mean() < recent_lows.iloc[:4].mean()
    )
    structure = lower_highs and lower_lows
    ema_aligned = bool(
        ema9.iloc[-1] < ema21.iloc[-1] < ema50.iloc[-1]
        and close.iloc[-1] < ema21.iloc[-1]
    )
    macd_negative = bool(
        macd_line.iloc[-1] < signal_line.iloc[-1]
        and histogram.iloc[-1] < 0
        and histogram.iloc[-1] <= histogram.iloc[-2]
    )

    prior = frame.iloc[-6:-1]
    recent_pullback = bool(
        (prior["close"] > prior["open"]).any()
        and prior["high"].max() >= ema9.iloc[-6:-1].min() * 0.995
    )
    failed_recovery = bool(
        recent_pullback
        and close.iloc[-1] < frame["open"].iloc[-1]
        and close.iloc[-1] < low.iloc[-2]
        and close.iloc[-1] < ema9.iloc[-1]
    )
    recent_close = close.iloc[-5:].to_numpy()
    recent_open = frame["open"].iloc[-5:].to_numpy()
    recent_volume = volume.iloc[-5:].to_numpy()
    selling_volume = float(recent_volume[recent_close < recent_open].sum())
    buying_volume = float(recent_volume[recent_close >= recent_open].sum())
    selling_pressure = selling_volume > buying_volume
    prior_volume = float(volume.iloc[-21:-1].median())
    relative_volume = (
        float(volume.iloc[-1] / prior_volume)
        if prior_volume > 0
        else 0.0
    )
    volume_confirmed = relative_volume >= 1.1 and selling_pressure
    current_rsi = float(rsi_series.iloc[-1])
    rsi_confirmed = bool(
        32 <= current_rsi <= 65
        and current_rsi < float(rsi_series.iloc[-2])
    )
    breakdown = bool(close.iloc[-1] < low.iloc[-6:-1].min())

    candidate.trend_score = weights["trend"] * float(ema_aligned and structure)
    candidate.pullback_score = weights["pullback"] * float(failed_recovery)
    candidate.price_action_score = weights["price_action"] * float(breakdown)
    candidate.macd_score = weights["macd"] * float(macd_negative)
    candidate.rsi_score = weights["rsi"] * float(rsi_confirmed)
    candidate.volume_score = weights["volume"] * float(volume_confirmed)

    reasons = []
    if not ema_aligned:
        reasons.append("bearish EMA alignment not confirmed")
    if not structure:
        reasons.append("lower-high/lower-low structure not confirmed")
    if not macd_negative:
        reasons.append("negative MACD momentum not confirmed")
    if not failed_recovery:
        reasons.append("failed bullish pullback not confirmed")
    if not breakdown:
        reasons.append("breakdown confirmation missing")
    if not volume_confirmed:
        reasons.append("selling pressure or relative volume too weak")
    if not rsi_confirmed:
        reasons.append("RSI is contradictory or exhausted")
    if not bitcoin_bearish:
        reasons.append("Bitcoin market context is not bearish")
    if spread_bps is None:
        reasons.append("spread unavailable")
    elif not np.isfinite(spread_bps) or spread_bps > max_spread_bps:
        reasons.append("spread exceeds liquidity limit")
    candidate.rejection_reasons = tuple(reasons)
    return candidate
