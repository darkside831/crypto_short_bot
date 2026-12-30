from crypto_short_bot.live_broker import LiveBroker


class MockExchange:
    def __init__(self):
        self.exchange = MockCCXT()

    def fetch_positions(self):
        return []

    def fetch_open_orders(self, symbol=None):
        return []

    def set_isolated_leverage(self, symbol, leverage):
        assert leverage == 5

    def amount_for_margin(self, symbol, margin):
        return 0.4


class MockCCXT:
    def fetch_ticker(self, symbol):
        return {"last": 99.0}


def test_existing_live_position_prevents_duplicate_entry(tmp_path):
    exchange = MockExchange()
    broker = LiveBroker(exchange, tmp_path / "live.db")
    broker.connection.execute(
        "INSERT OR REPLACE INTO live_position "
        "(id, symbol, entry_price, amount, margin, leverage, "
        "emergency_order_id, trailing_order_id, trailing_active, lowest_price) "
        "VALUES (1, 'BTC/USDT:USDT', 100, 0.4, 8, 5, 'stop-1', NULL, 0, 100)"
    )
    broker.connection.commit()
    try:
        broker.open_short("ETH/USDT:USDT", 8.0, 5.0)
    except RuntimeError as exc:
        assert "already exists" in str(exc)
    else:
        raise AssertionError("duplicate live entry was allowed")


class SyncExchange(MockExchange):
    def __init__(self):
        super().__init__()
        self.exchange.positions = [{
            "symbol": "BTC/USDT:USDT",
            "contracts": 0.4,
            "entryPrice": 100,
            "initialMargin": 8,
            "leverage": 5,
            "side": "short",
            "marginMode": "isolated",
        }]

    def fetch_positions(self):
        return self.exchange.positions


def test_synchronize_rejects_wrong_margin_mode(tmp_path):
    exchange = SyncExchange()
    exchange.exchange.positions[0]["marginMode"] = "cross"
    broker = LiveBroker(exchange, tmp_path / "sync.db")
    try:
        broker.synchronize()
    except RuntimeError as exc:
        assert "isolated margin" in str(exc)
    else:
        raise AssertionError("cross-margin position was accepted")


def test_synchronize_blocks_an_open_long_position(tmp_path):
    exchange = SyncExchange()
    exchange.exchange.positions[0]["side"] = "long"
    broker = LiveBroker(exchange, tmp_path / "long-position.db")

    try:
        broker.synchronize()
    except RuntimeError as exc:
        assert "non-SHORT" in str(exc)
    else:
        raise AssertionError("an open LONG position did not block live synchronization")


def test_synchronized_position_requires_isolated_margin(tmp_path):
    exchange = SyncExchange()
    broker = LiveBroker(exchange, tmp_path / "sync2.db")
    position = broker.synchronize()
    assert position["leverage"] == 5
    assert position["amount"] == 0.4


def test_synchronize_clears_local_position_when_exchange_has_none(tmp_path):
    exchange = SyncExchange()
    broker = LiveBroker(exchange, tmp_path / "reconcile.db")
    broker.connection.execute(
        "INSERT OR REPLACE INTO live_position "
        "(id, symbol, entry_price, amount, margin, leverage, "
        "emergency_order_id, trailing_order_id, trailing_active, lowest_price) "
        "VALUES (1, 'BTC/USDT:USDT', 100, 0.4, 8, 5, 'stop-1', NULL, 0, 100)"
    )
    broker.connection.commit()
    exchange.exchange.positions = []
    assert broker.synchronize() is None
    assert broker.get_position() is None


def test_network_timeout_during_entry_blocks_duplicate_and_synchronizes(tmp_path):
    class TimeoutExchange(SyncExchange):
        def __init__(self):
            super().__init__()
            self.exchange.positions = []
            self.timeout = True

        def set_isolated_leverage(self, symbol, leverage):
            assert leverage == 5

        def amount_for_margin(self, symbol, margin):
            return 0.4

        def fetch_open_orders(self, symbol=None):
            return []

    exchange = TimeoutExchange()
    broker = LiveBroker(exchange, tmp_path / "timeout.db")

    class TimeoutOrders:
        def open_short(self, symbol, amount):
            raise TimeoutError("mock network timeout after request")

    broker.orders = TimeoutOrders()
    try:
        broker.open_short("BTC/USDT:USDT", 8.0, 5.0)
    except RuntimeError as exc:
        assert "unknown" in str(exc).lower()
        assert "duplicate" in str(exc).lower()
    else:
        raise AssertionError("unknown entry response was retried")


def test_protective_stop_rejection_prevents_open_position(tmp_path):
    class RejectStopExchange(SyncExchange):
        def __init__(self):
            super().__init__()
            self.exchange.positions = []

        def set_isolated_leverage(self, symbol, leverage):
            assert leverage == 5

        def amount_for_margin(self, symbol, margin):
            return 0.4

        def fetch_open_orders(self, symbol=None):
            return []

    exchange = RejectStopExchange()
    broker = LiveBroker(exchange, tmp_path / "protective.db")

    class EntryThenRejectOrders:
        def open_short(self, symbol, amount):
            return {"id": "entry-1", "status": "closed", "average": 100, "filled": 0.4, "remaining": 0}

        def open_short_with_attached_stop(
            self,
            symbol,
            amount,
            estimated_entry,
            emergency_stop_gross_roi_pct,
            leverage,
        ):
            raise RuntimeError("mock protective stop rejected")

        def place_emergency_buy_stop(self, symbol, amount, stop_price):
            raise RuntimeError("mock protective stop rejected")

        def close_short_reduce_only(self, symbol, amount):
            return {"id": "close-1", "status": "closed"}

    broker.orders = EntryThenRejectOrders()
    try:
        broker.open_short("BTC/USDT:USDT", 8.0, 5.0)
    except RuntimeError as exc:
        assert "protective stop" in str(exc).lower() or "rejected" in str(exc).lower()
    else:
        raise AssertionError("unprotected position was accepted")
