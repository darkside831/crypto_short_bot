from crypto_short_bot.order_manager import OrderManager


class MockCCXT:
    def __init__(self):
        self.order = {
            "id": "order-1",
            "status": "closed",
            "filled": 0.4,
            "remaining": 0,
            "average": 100,
        }

    def create_order(self, *args, **kwargs):
        return {"id": "order-1"}

    def fetch_order(self, order_id, symbol):
        return self.order


class MockExchange:
    def __init__(self):
        self.exchange = MockCCXT()


def test_entry_requires_complete_fill():
    manager = OrderManager(MockExchange())
    manager.exchange.order = {
        "id": "order-1",
        "status": "open",
        "filled": 0.2,
        "remaining": 0.2,
        "average": 100,
    }
    try:
        manager.open_short("BTC/USDT:USDT", 0.4)
    except RuntimeError as exc:
        assert "complete" in str(exc) or "fill" in str(exc)
    else:
        raise AssertionError("partial entry fill was accepted")


def test_mock_trailing_uses_buy_reduce_only(tmp_path):
    manager = OrderManager(MockExchange())
    calls = {}

    def create_trailing(symbol, type_name, side, amount, price, trailingPercent,
                        trailingTriggerPrice, params):
        calls.update({
            "symbol": symbol,
            "type": type_name,
            "side": side,
            "amount": amount,
            "trailingPercent": trailingPercent,
            "trailingTriggerPrice": trailingTriggerPrice,
            "reduceOnly": params.get("reduceOnly"),
        })
        return {"id": "trailing-1"}

    manager.exchange.create_trailing_percent_order = create_trailing
    manager.exchange.fetch_order = lambda order_id, symbol: {
        "id": "trailing-1",
        "status": "open",
    }
    result = manager.place_reduce_only_buy_trailing(
        "BTC/USDT:USDT",
        0.4,
        5.0,
        0.6,
        100.0,
        5,
    )
    assert result["id"] == "trailing-1"
    assert calls["side"] == "buy"
    assert calls["trailingPercent"] == 0.6
    assert calls["reduceOnly"] is True


def test_mock_bingx_rejected_entry_is_not_accepted():
    class RejectedCCXT(MockCCXT):
        def create_order(self, *args, **kwargs):
            raise RuntimeError("mock BingX rejected order")

        def fetch_order(self, order_id, symbol):
            return {
                "id": "order-rejected",
                "status": "rejected",
                "filled": 0,
                "remaining": 0.4,
            }

    class RejectedExchange(MockExchange):
        def __init__(self):
            self.exchange = RejectedCCXT()

    manager = OrderManager(RejectedExchange())
    try:
        manager.open_short("BTC/USDT:USDT", 0.4)
    except RuntimeError as exc:
        assert "rejected" in str(exc).lower() or "mock" in str(exc).lower()
    else:
        raise AssertionError("rejected BingX entry was accepted")


def test_mock_reduce_only_close_uses_buy_market_order():
    calls = {}

    class CloseCCXT(MockCCXT):
        def create_order(self, symbol, type_name, side, amount, *args, **kwargs):
            calls.update({
                "symbol": symbol,
                "type": type_name,
                "side": side,
                "amount": amount,
                "reduceOnly": kwargs["params"]["reduceOnly"],
            })
            return {"id": "close-1"}

        def fetch_order(self, order_id, symbol):
            return {
                "id": "close-1",
                "status": "closed",
                "filled": 0.4,
                "remaining": 0,
            }

    class CloseExchange(MockExchange):
        def __init__(self):
            self.exchange = CloseCCXT()

    result = OrderManager(CloseExchange()).close_short_reduce_only(
        "BTC/USDT:USDT",
        0.4,
    )
    assert result["id"] == "close-1"
    assert calls["side"] == "buy"
    assert calls["type"] == "market"
    assert calls["reduceOnly"] is True


def test_mock_partial_fill_blocks_duplicate_entry():
    class PartialCCXT(MockCCXT):
        def fetch_order(self, order_id, symbol):
            return {
                "id": "partial-1",
                "status": "open",
                "filled": 0.2,
                "remaining": 0.2,
                "average": 100,
            }

    class PartialExchange(MockExchange):
        def __init__(self):
            self.exchange = PartialCCXT()

    manager = OrderManager(PartialExchange())
    try:
        manager.open_short("BTC/USDT:USDT", 0.4)
    except RuntimeError as exc:
        assert "fill" in str(exc).lower()
        assert "remaining" in str(exc).lower()
    else:
        raise AssertionError("partial fill was accepted")


def test_mock_attached_stop_is_formatted_on_entry():
    calls = {}

    class AttachedCCXT(MockCCXT):
        def create_order(self, symbol, type_name, side, amount, *args, **kwargs):
            calls.update({
                "symbol": symbol,
                "type": type_name,
                "side": side,
                "amount": amount,
                "params": kwargs["params"],
            })
            return {"id": "protected-entry-1"}

        def fetch_order(self, order_id, symbol):
            return {
                "id": "protected-entry-1",
                "status": "closed",
                "filled": 0.4,
                "remaining": 0,
                "average": 100,
            }

    class AttachedExchange(MockExchange):
        def __init__(self):
            self.exchange = AttachedCCXT()

    result = OrderManager(AttachedExchange()).open_short_with_attached_stop(
        "BTC/USDT:USDT",
        0.4,
        100.0,
        5.0,
        5,
    )
    assert result["id"] == "protected-entry-1"
    assert calls["side"] == "sell"
    assert calls["params"]["reduceOnly"] is False
    stop = calls["params"]["stopLoss"]
    assert stop["triggerPrice"] == 101.0
    assert stop["quantity"] == 0.4
    assert stop["type"] == "STOP_MARKET"
