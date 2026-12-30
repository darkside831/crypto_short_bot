import math

from crypto_short_bot.bearish_continuation import (
    btc_bearish_context,
    score_bearish_continuation,
)


WEIGHTS = {
    "trend": 25,
    "pullback": 20,
    "price_action": 20,
    "macd": 15,
    "rsi": 10,
    "volume": 10,
}


def make_bearish_pullback_candles(count=100):
    candles = []
    for index in range(count):
        price = 150 - 0.28 * index + math.sin(index * 0.72) * 0.75
        if index == 93:
            price += 0.8
        elif index == 94:
            price += 1.1
        elif index == 95:
            price += 1.4
        elif index == 96:
            price += 1.0
        elif index == 97:
            price += 0.6
        elif index == 98:
            price += 0.25
        elif index == 99:
            price -= 0.6
        opening = price - 0.04 if index in (93, 94, 95) else price + 0.08
        volume = 1800 if index >= 96 else 1000
        candles.append(
            [
                index * 900_000,
                opening,
                max(opening, price) + 0.16,
                min(opening, price) - 0.16,
                price,
                volume,
            ]
        )
    return candles


def test_bearish_continuation_rejects_insufficient_history():
    candidate = score_bearish_continuation(
        "TEST/USDT:USDT",
        -20.0,
        make_bearish_pullback_candles(40),
        WEIGHTS,
        bitcoin_bearish=True,
        spread_bps=2.0,
    )

    assert candidate.score == 0
    assert "insufficient completed candle history" in candidate.rejection_reasons


def test_large_decline_alone_is_not_a_strategy_b_entry():
    candidate = score_bearish_continuation(
        "TEST/USDT:USDT",
        -20.0,
        make_bearish_pullback_candles(),
        WEIGHTS,
        bitcoin_bearish=False,
        spread_bps=2.0,
    )

    assert candidate.score > 0
    assert "Bitcoin market context is not bearish" in candidate.rejection_reasons
    assert "negative MACD momentum not confirmed" in candidate.rejection_reasons
    assert "RSI is contradictory or exhausted" in candidate.rejection_reasons


def test_bearish_continuation_rejects_wide_spread():
    candidate = score_bearish_continuation(
        "TEST/USDT:USDT",
        -1.0,
        make_bearish_pullback_candles(),
        WEIGHTS,
        bitcoin_bearish=True,
        spread_bps=25.0,
    )

    assert "spread exceeds liquidity limit" in candidate.rejection_reasons


def test_bitcoin_context_requires_bearish_ema_alignment():
    bullish = []
    bearish = []
    for index in range(100):
        rising = 100 + index * 0.2
        falling = 150 - index * 0.2
        bullish.append([index, rising, rising + 0.1, rising - 0.1, rising, 1000])
        bearish.append([index, falling, falling + 0.1, falling - 0.1, falling, 1000])

    assert not btc_bearish_context(bullish)
    assert btc_bearish_context(bearish)
