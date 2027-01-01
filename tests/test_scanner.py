import time

from crypto_short_bot.bearish_continuation import (
    btc_bearish_hourly_context,
    rsi_in_range,
)
from crypto_short_bot.scanner import score_candidate
from crypto_short_bot.main import (
    scan_once,
    scan_strategies_and_experiment_once,
    scan_strategies_once,
)


def make_candles(start=100.0, count=100):
    candles = []
    price = start
    first_timestamp = (
        int(time.time() * 1000) // 900_000 * 900_000
        - count * 900_000
    )
    for i in range(count):
        price -= 0.05
        candles.append(
            [
                first_timestamp + i * 900_000,
                price + 0.02,
                price + 0.10,
                price - 0.10,
                price,
                1000 + i,
            ]
        )
    return candles


weights = {
    "trend": 25,
    "pullback": 20,
    "price_action": 20,
    "macd": 15,
    "rsi": 10,
    "volume": 10,
}


def test_bearish_candidate_scores():
    candidate = score_candidate("TEST/USDT:USDT", -5.0, make_candles(), weights)
    assert 0 <= candidate.score <= 100
    assert candidate.close > 0


def test_scan_honors_pause_before_fetching_candidate_candles():
    class ExchangeStub:
        def load_markets(self):
            return {"TEST/USDT:USDT": {"swap": True, "active": True}}

        def fetch_tickers(self):
            return {"TEST/USDT:USDT": {"percentage": -2.0}}

        def fetch_ohlcv(self, *_args, **_kwargs):
            raise AssertionError("scanner should stop before fetching candles")

    candidates = scan_once(
        {"weights": weights},
        ExchangeStub(),
        should_abort=lambda: True,
    )
    assert candidates == []


def test_both_strategies_share_one_completed_candle_scan():
    class ExchangeStub:
        markets = {
            "BTC/USDT:USDT": {
                "swap": True,
                "active": True,
                "linear": True,
                "quote": "USDT",
                "base": "BTC",
            },
            "BTC/USDT": {"spot": True, "active": True},
            "TEST/USDT:USDT": {
                "swap": True,
                "active": True,
                "linear": True,
                "quote": "USDT",
                "base": "TEST",
            },
            "TEST/USDT": {"spot": True, "active": True},
        }

        def __init__(self):
            self.fetches = []

        def load_markets(self):
            return self.markets

        def fetch_tickers(self):
            return {
                symbol: {
                    "percentage": -2.0,
                    "quoteVolume": 1_000_000,
                    "bid": 99.99,
                    "ask": 100.01,
                }
                for symbol in ("BTC/USDT:USDT", "TEST/USDT:USDT")
            }

        def fetch_ohlcv(self, symbol, timeframe, limit):
            self.fetches.append(symbol)
            return make_candles()

    exchange = ExchangeStub()
    candidates_a, candidates_b = scan_strategies_once(
        {"weights": weights},
        exchange,
    )

    assert {candidate.symbol for candidate in candidates_a} == {
        "BTC/USDT:USDT",
        "TEST/USDT:USDT",
    }
    assert {candidate.symbol for candidate in candidates_b} == {
        "BTC/USDT:USDT",
        "TEST/USDT:USDT",
    }
    assert len(exchange.fetches) == len(set(exchange.fetches))


def test_plus5_scan_adds_filters_without_changing_bearish_candidate():
    class ExchangeStub:
        markets = {
            "BTC/USDT:USDT": {
                "swap": True,
                "active": True,
                "linear": True,
                "quote": "USDT",
                "base": "BTC",
            },
            "BTC/USDT": {"spot": True, "active": True},
            "TEST/USDT:USDT": {
                "swap": True,
                "active": True,
                "linear": True,
                "quote": "USDT",
                "base": "TEST",
            },
            "TEST/USDT": {"spot": True, "active": True},
        }

        def load_markets(self):
            return self.markets

        def fetch_tickers(self):
            return {
                symbol: {
                    "percentage": -2.0,
                    "quoteVolume": 1_000_000,
                    "bid": 99.99,
                    "ask": 100.01,
                }
                for symbol in ("BTC/USDT:USDT", "TEST/USDT:USDT")
            }

        def fetch_ohlcv(self, *_args, **_kwargs):
            return make_candles()

    config = {
        "weights": weights,
        "top_losers_enabled": False,
        "plus5_net_roi_forward": {
            "enabled": True,
            "minimum_15m_rsi": 38,
            "maximum_15m_rsi": 65,
            "require_btc_1h_bearish": True,
        },
    }
    top_losers_candidates, bearish_candidates, _, plus5_candidates = (
        scan_strategies_and_experiment_once(config, ExchangeStub())
    )
    base_candidate = next(
        candidate for candidate in bearish_candidates
        if candidate.symbol == "TEST/USDT:USDT"
    )
    plus5_candidate = next(
        candidate for candidate in plus5_candidates
        if candidate.symbol == "TEST/USDT:USDT"
    )

    assert any(
        "outside the 38-65 strategy band" in reason
        for reason in plus5_candidate.rejection_reasons
    )
    assert top_losers_candidates == []
    assert not any(
        "outside the 38-65 strategy band" in reason
        for reason in base_candidate.rejection_reasons
    )


def test_experiment_universe_expands_without_changing_primary_scanner():
    class ExchangeStub:
        def __init__(self):
            self.markets = {
                f"COIN{index}/USDT:USDT": {"swap": True, "active": True}
                for index in range(50)
            }
            self.fetches = []

        def load_markets(self):
            return self.markets

        def fetch_tickers(self):
            return {
                symbol: {"percentage": -float(index + 1)}
                for index, symbol in enumerate(self.markets)
            }

        def fetch_ohlcv(self, symbol, timeframe, limit):
            self.fetches.append(symbol)
            return make_candles()

    exchange = ExchangeStub()
    primary, continuation, experiment, plus5 = scan_strategies_and_experiment_once(
        {"weights": weights},
        exchange,
        high_frequency_universe_size=50,
    )

    assert len(primary) == 10
    assert len(continuation) == 0
    assert len(experiment) == 50
    assert plus5 == []
    assert {candidate.symbol for candidate in primary} <= {
        candidate.symbol for candidate in experiment
    }
    assert len(exchange.fetches) == len(set(exchange.fetches))


def test_plus5_entry_helpers_require_pullback_rsi_and_complete_btc_hours():
    descending = make_candles()
    assert btc_bearish_hourly_context(descending)
    assert not rsi_in_range(descending, 38, 65)

    oscillating = []
    first_timestamp = descending[0][0]
    for index in range(100):
        close = 100.0 + (0.2 if index % 2 else -0.2)
        oscillating.append(
            [
                first_timestamp + index * 900_000,
                close - 0.05,
                close + 0.10,
                close - 0.10,
                close,
                1000,
            ]
        )
    assert rsi_in_range(oscillating, 38, 65)
