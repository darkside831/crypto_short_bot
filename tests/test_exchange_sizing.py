import pytest

from crypto_short_bot.exchange import ExchangeClient


class ExchangeStub:
    def market(self, _symbol):
        return {
            "taker": 0.0005,
            "precision": {"amount": 1.0, "price": 0.00001},
            "limits": {
                "amount": {"min": 252},
                "cost": {"min": 2},
            },
        }

    def fetch_ticker(self, _symbol):
        return {"last": 0.00796}

    def amount_to_precision(self, _symbol, amount):
        return str(int(amount))


def test_fee_aware_short_size_respects_two_dollar_budget_and_minimums():
    client = ExchangeClient.__new__(ExchangeClient)
    client.exchange = ExchangeStub()

    estimate = client.estimate_short_size("ETCHY/USDT:USDT", 2.0, 5)

    assert estimate["amount"] == 1250
    assert estimate["notional"] == pytest.approx(9.95)
    assert estimate["initial_margin"] == pytest.approx(1.99)
    assert estimate["entry_fee"] == pytest.approx(0.004975)
    assert estimate["closing_fee"] == pytest.approx(0.004975)
    assert estimate["required_budget"] <= 2.0
    assert estimate["meets_minimums"]


def test_fee_aware_short_size_rejects_empty_budget():
    client = ExchangeClient.__new__(ExchangeClient)
    client.exchange = ExchangeStub()

    with pytest.raises(ValueError, match="positive"):
        client.estimate_short_size("ETCHY/USDT:USDT", 0.0, 5)


def test_controlled_size_includes_slippage_reserve_and_margin_cap():
    client = ExchangeClient.__new__(ExchangeClient)
    client.exchange = ExchangeStub()

    estimate = client.estimate_short_size(
        "ETCHY/USDT:USDT",
        2.0,
        5,
        safety_reserve=0.1,
        slippage_bps=5.0,
        max_margin=2.0,
    )

    assert estimate["meets_minimums"]
    assert estimate["within_budget"]
    assert estimate["within_margin_limit"]
    assert estimate["initial_margin"] <= 2.0
    assert estimate["safety_reserve"] == 0.1
    assert estimate["estimated_slippage"] > 0
    assert estimate["required_budget"] <= 2.0


def test_controlled_size_caps_allocated_margin_when_balance_is_higher():
    client = ExchangeClient.__new__(ExchangeClient)
    client.exchange = ExchangeStub()

    estimate = client.estimate_short_size(
        "ETCHY/USDT:USDT",
        50.0,
        5,
        safety_reserve=0.1,
        slippage_bps=5.0,
        max_margin=2.0,
    )

    assert estimate["initial_margin"] <= 2.0
    assert estimate["within_margin_limit"]
    assert estimate["required_budget"] <= 50.0
