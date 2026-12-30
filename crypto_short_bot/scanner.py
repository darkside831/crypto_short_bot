import pandas as pd
from .indicators import ema, rsi, macd
from .models import Candidate


def candles_to_frame(candles: list[list]) -> pd.DataFrame:
    if not candles:
        return pd.DataFrame(columns=["timestamp", "open", "high", "low", "close", "volume"])
    frame = pd.DataFrame(candles, columns=["timestamp", "open", "high", "low", "close", "volume"])
    for column in ("open", "high", "low", "close", "volume"):
        frame[column] = pd.to_numeric(frame[column])
    return frame


def score_candidate(symbol: str, change_24h_pct: float, candles: list[list], weights: dict) -> Candidate:
    frame = candles_to_frame(candles)
    candidate = Candidate(symbol, float(change_24h_pct), float(frame["close"].iloc[-1]) if len(frame) else 0.0)
    if len(frame) < 50:
        candidate.rejection_reasons = ("insufficient candle history",)
        return candidate

    close = frame["close"]
    ema9, ema21, ema50 = ema(close, 9), ema(close, 21), ema(close, 50)
    rsi14 = rsi(close, 14)
    macd_line, signal_line, histogram = macd(close)

    bearish_ema = float(ema9.iloc[-1] < ema21.iloc[-1] < ema50.iloc[-1])
    below_emas = close.iloc[-1] < ema21.iloc[-1] and close.iloc[-1] < ema50.iloc[-1]
    candidate.trend_score = weights["trend"] * (0.55 * bearish_ema + 0.45 * below_emas)

    recent = frame.tail(12)
    lower_highs = float(recent["high"].iloc[-1] < recent["high"].max())
    recovering = float(close.iloc[-1] > close.iloc[-3])
    near_pullback_level = float(abs(close.iloc[-1] - ema9.iloc[-1]) / close.iloc[-1] < 0.01)
    candidate.pullback_score = weights["pullback"] * (
        0.45 * recovering + 0.35 * near_pullback_level + 0.20 * lower_highs
    )

    bearish_candle = close.iloc[-1] < frame["open"].iloc[-1]
    lower_low = frame["low"].iloc[-1] < frame["low"].iloc[-6:-1].min()
    candidate.price_action_score = weights["price_action"] * (
        0.55 * bearish_candle + 0.45 * lower_low
    )

    macd_bearish = macd_line.iloc[-1] < signal_line.iloc[-1]
    histogram_falling = histogram.iloc[-1] < histogram.iloc[-2]
    candidate.macd_score = weights["macd"] * (0.65 * macd_bearish + 0.35 * histogram_falling)

    current_rsi = float(rsi14.iloc[-1])
    rsi_confirmed = 35 <= current_rsi <= 55 or (rsi14.iloc[-1] < rsi14.iloc[-2] and current_rsi < 65)
    candidate.rsi_score = weights["rsi"] * float(rsi_confirmed)

    recent_volume = float(frame["volume"].tail(5).mean())
    prior_volume = float(frame["volume"].iloc[-20:-5].mean())
    candidate.volume_score = weights["volume"] * float(recent_volume > prior_volume)

    if change_24h_pct >= 0:
        candidate.rejection_reasons += ("positive 24-hour change",)
    if current_rsi < 25:
        candidate.rejection_reasons += ("extremely oversold without valid pullback",)
    return candidate
