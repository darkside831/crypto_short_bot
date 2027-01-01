from crypto_short_bot.exchange import ExchangeClient


def test_funding_normalizer_empty_history_is_incomplete_not_zero():
    from crypto_short_bot.exchange import normalize_funding_history

    result = normalize_funding_history(
        "BTC/USDT:USDT",
        [],
        0,
        28_800_000,
        interval_ms=28_800_000,
    )

    assert result["status"] == "INCOMPLETE"
    assert result["amount"] is None
    assert result["coverage"]["rows"] == 0
    assert result["coverage"]["missing_count"] == 1


def test_funding_normalizer_marks_interval_without_settlement_not_applicable():
    from crypto_short_bot.exchange import normalize_funding_history

    result = normalize_funding_history(
        "BTC/USDT:USDT",
        [],
        1,
        28_799_999,
        interval_ms=28_800_000,
    )

    assert result["status"] == "NOT_APPLICABLE"
    assert result["amount"] == 0.0
    assert result["coverage"]["expected_timestamps_ms"] == []
    assert result["coverage"]["missing_count"] == 0


def test_funding_normalizer_deduplicates_records_and_reports_missing_interval():
    from crypto_short_bot.exchange import normalize_funding_history

    result = normalize_funding_history(
        "BTC/USDT:USDT",
        [
            {"timestamp": 28_800_000, "fundingRate": 0.0001},
            {"timestamp": 28_800_000, "fundingRate": 0.0001},
            {"timestamp": 57_600_000, "fundingRate": -0.0001},
        ],
        0,
        86_400_000,
        interval_ms=28_800_000,
    )

    assert result["status"] == "INCOMPLETE"
    assert result["amount"] is None
    assert result["coverage"]["settlement_count"] == 2
    assert result["coverage"]["missing_count"] == 1


class ReadOnlyExchange:
    apiKey = "api-key-value"
    secret = "api-secret-value"
    markets = {
        "BTC/USDT:USDT": {
            "symbol": "BTC/USDT:USDT",
            "swap": True,
            "linear": True,
            "quote": "USDT",
        }
    }

    def fetch_balance(self, _params):
        return {"free": {"USDT": 1.5}, "total": {"USDT": 2.0}}

    def fetch_positions(self):
        return []

    def fetch_position_mode(self, _symbol):
        return {"hedged": False}

    def fetch_margin_mode(self, _symbol):
        return {"marginMode": "isolated"}

    def fetch_leverage(self, _symbol):
        return {"shortLeverage": 5}

    def fetch_trading_fee(self, _symbol):
        return {"taker": 0.0005}

    def accountV1PrivateGetAccountApiPermissions(self):
        return {
            "data": {
                "contractTrade": True,
                "withdraw": False,
                "apiKey": "must-not-be-surfaced",
            }
        }


def test_read_only_verification_reports_account_facts_without_exposing_permission_payload():
    client = ExchangeClient.__new__(ExchangeClient)
    client.exchange = ReadOnlyExchange()

    result = client.read_only_verification("BTC/USDT:USDT")

    assert result["authenticated"]
    assert result["balance"]["free"]["USDT"] == 1.5
    assert result["positions_count"] == 0
    assert result["position_sync_verified"]
    assert result["position_mode"]["hedged"] is False
    assert result["margin_supported"] is True
    assert result["leverage_supported"] is True
    assert result["futures_permissions"] is True
    assert result["withdrawal_disabled"] is True
    assert result["taker_fee"] == 0.0005
    assert "must-not-be-surfaced" not in repr(result)


def test_read_only_verification_leaves_unrecognized_permissions_unverified():
    class UnknownPermissionExchange(ReadOnlyExchange):
        def accountV1PrivateGetAccountApiPermissions(self):
            return {"data": {"other": True}}

    client = ExchangeClient.__new__(ExchangeClient)
    client.exchange = UnknownPermissionExchange()

    result = client.read_only_verification("BTC/USDT:USDT")

    assert result["futures_permissions"] is None
    assert result["withdrawal_disabled"] is None


def test_mainnet_client_uses_ccxt_credentials_without_demo_variables(
    monkeypatch,
    tmp_path,
):
    import crypto_short_bot.exchange as exchange_module

    created = {}

    class ClientStub:
        def __init__(self, options):
            created.update(options)
            self.markets = {}

        def load_markets(self):
            return self.markets

    class CCXTStub:
        bingx = ClientStub

    monkeypatch.setattr(exchange_module, "ccxt", CCXTStub)
    monkeypatch.setenv("CCXT_API_KEY", "main-key")
    monkeypatch.setenv("CCXT_API_SECRET", "main-secret")
    monkeypatch.delenv("BINGX_DEMO_API_KEY", raising=False)
    monkeypatch.delenv("BINGX_DEMO_API_SECRET", raising=False)

    ExchangeClient(market_cache_path=tmp_path / "market-cache.db")

    assert created["apiKey"] == "main-key"
    assert created["secret"] == "main-secret"
    assert created["options"]["defaultType"] == "swap"


def test_paper_funding_empty_response_is_unknown(monkeypatch):
    client = ExchangeClient.__new__(ExchangeClient)

    class FundingExchange:
        def fetch_funding_rate_history(self, *_args, **_kwargs):
            return []

        def fetch_funding_rate(self, _symbol):
            return {"interval": "8h"}

    client.exchange = FundingExchange()

    result = client.estimate_paper_funding(
        "BTC/USDT:USDT",
        "2026-01-01T00:00:00+00:00",
        "2026-01-02T00:00:00+00:00",
        100.0,
    )

    assert result["amount"] is None
    assert result["status"] == "INCOMPLETE"
    assert result["coverage"]["rows"] == 0


def test_exchange_retries_transient_failures_with_bounded_jitter(
    monkeypatch,
    tmp_path,
):
    import crypto_short_bot.exchange as exchange_module

    calls = []
    ticker_attempts = []
    sleeps = []
    states = []

    class RequestTimeout(Exception):
        pass

    class ClientStub:
        def __init__(self, _options):
            self.markets = None

        def load_markets(self):
            calls.append("load")
            return {"BTC/USDT:USDT": {"symbol": "BTC/USDT:USDT"}}

        def fetch_ticker(self, _symbol):
            ticker_attempts.append("ticker")
            if len(ticker_attempts) < 3:
                raise RequestTimeout("temporary connect timeout")
            return {"last": 100.0}

    class CCXTStub:
        bingx = ClientStub

    CCXTStub.RequestTimeout = RequestTimeout
    CCXTStub.NetworkError = RequestTimeout

    monkeypatch.setattr(exchange_module, "ccxt", CCXTStub)
    client = ExchangeClient(
        market_cache_path=tmp_path / "retry.db",
        max_retries=3,
        retry_base_seconds=0.1,
        retry_max_seconds=0.2,
        sleep=sleeps.append,
        jitter=lambda _low, _high: 0.01,
        on_connectivity=lambda state, error: states.append((state, error)),
    )
    calls.clear()
    ticker_attempts.clear()
    client.fetch_ticker("BTC/USDT:USDT")

    assert len(sleeps) == 2
    assert len(ticker_attempts) == 3
    assert all(0 < delay <= 0.25 for delay in sleeps)
    assert [state for state, _ in states[-3:]] == [
        "RECONNECTING",
        "RECONNECTING",
        "CONNECTED",
    ]


def test_market_and_ticker_snapshot_timeouts_retry_with_backoff(
    monkeypatch,
    tmp_path,
):
    import crypto_short_bot.exchange as exchange_module

    class RequestTimeout(Exception):
        pass

    class ClientStub:
        def __init__(self, _options):
            self.markets = {}
            self.market_calls = 0
            self.ticker_calls = 0

        def load_markets(self):
            self.market_calls += 1
            if self.market_calls == 1:
                raise RequestTimeout("market list timeout")
            self.markets = {
                "BTC/USDT:USDT": {
                    "symbol": "BTC/USDT:USDT",
                    "swap": True,
                    "active": True,
                }
            }
            return self.markets

        def fetch_tickers(self):
            self.ticker_calls += 1
            if self.ticker_calls == 1:
                raise RequestTimeout("ticker snapshot timeout")
            return {"BTC/USDT:USDT": {"last": 100.0}}

    class CCXTStub:
        bingx = ClientStub

    CCXTStub.RequestTimeout = RequestTimeout
    CCXTStub.NetworkError = RequestTimeout
    monkeypatch.setattr(exchange_module, "ccxt", CCXTStub)
    sleeps = []

    client = ExchangeClient(
        market_cache_path=tmp_path / "retry-market-list.db",
        max_retries=3,
        retry_base_seconds=0.01,
        retry_max_seconds=0.02,
        sleep=sleeps.append,
        jitter=lambda _low, _high: 0.0,
    )
    tickers = client.fetch_tickers()

    assert client.exchange.market_calls == 2
    assert client.exchange.ticker_calls == 2
    assert tickers["BTC/USDT:USDT"]["last"] == 100.0
    assert len(sleeps) == 2
    assert all(0 < delay <= 0.02 for delay in sleeps)
    assert client._connectivity_state == "CONNECTED"


def test_symbol_lookup_failure_falls_back_to_fresh_ticker_snapshot(
    monkeypatch,
    tmp_path,
):
    import crypto_short_bot.exchange as exchange_module

    class BadSymbol(Exception):
        pass

    class ClientStub:
        def __init__(self, _options):
            self.markets = {}

        def load_markets(self):
            self.markets = {
                "BTC/USDT:USDT": {"symbol": "BTC/USDT:USDT"},
            }
            return self.markets

        def fetch_ticker(self, symbol):
            raise BadSymbol(f"bingx does not have market symbol {symbol}")

        def fetch_tickers(self):
            return {"BTC/USDT:USDT": {"last": 48813.9}}

    class CCXTStub:
        bingx = ClientStub
    CCXTStub.BadSymbol = BadSymbol

    monkeypatch.setattr(exchange_module, "ccxt", CCXTStub)
    states = []
    client = ExchangeClient(
        market_cache_path=tmp_path / "symbol-fallback.db",
        max_retries=1,
        on_connectivity=lambda state, error: states.append((state, error)),
    )

    ticker = client.fetch_ticker("BTC/USDT:USDT")

    assert ticker["last"] == 48813.9
    assert states[-1][0] == "CONNECTED"


def test_missing_symbol_in_fresh_market_list_is_classified_as_unavailable(
    monkeypatch,
    tmp_path,
):
    import crypto_short_bot.exchange as exchange_module

    class BadSymbol(Exception):
        pass

    class ClientStub:
        def __init__(self, _options):
            self.markets = {}

        def load_markets(self):
            self.markets = {
                "BTC/USDT:USDT": {
                    "symbol": "BTC/USDT:USDT",
                    "active": True,
                }
            }
            return self.markets

        def fetch_ticker(self, _symbol):
            raise BadSymbol("unknown market symbol")

        def fetch_tickers(self):
            return {"BTC/USDT:USDT": {"last": 100.0}}

    class CCXTStub:
        bingx = ClientStub
    CCXTStub.BadSymbol = BadSymbol

    monkeypatch.setattr(exchange_module, "ccxt", CCXTStub)
    client = ExchangeClient(
        market_cache_path=tmp_path / "fresh-markets.db",
        max_retries=1,
    )

    try:
        client.fetch_ticker("DELISTED/USDT:USDT")
    except exchange_module.MarketSymbolUnavailable:
        pass
    else:
        raise AssertionError("a symbol absent from fresh markets was not rejected")


def test_market_load_timeout_does_not_abort_paper_client_startup(
    monkeypatch,
    tmp_path,
):
    import crypto_short_bot.exchange as exchange_module

    class RequestTimeout(Exception):
        pass

    class ClientStub:
        def __init__(self, _options):
            self.markets = {}

        def load_markets(self):
            raise RequestTimeout("market endpoint timeout")

    class CCXTStub:
        bingx = ClientStub
    CCXTStub.RequestTimeout = RequestTimeout
    CCXTStub.NetworkError = RequestTimeout

    monkeypatch.setattr(exchange_module, "ccxt", CCXTStub)
    client = ExchangeClient(
        market_cache_path=tmp_path / "offline-markets.db",
        max_retries=1,
        sleep=lambda _delay: None,
    )

    assert client._connectivity_state == "OFFLINE"


def test_market_metadata_cache_fallback_does_not_cache_prices(
    monkeypatch,
    tmp_path,
):
    import json
    import sqlite3
    import time
    import crypto_short_bot.exchange as exchange_module

    cache_path = tmp_path / "metadata.db"
    market_data = {
        "BTC/USDT:USDT": {
            "symbol": "BTC/USDT:USDT",
            "swap": True,
            "linear": True,
            "quote": "USDT",
            "precision": {"amount": 0.001, "price": 0.1},
            "limits": {"amount": {"min": 0.001}, "cost": {"min": 5}},
        }
    }
    connection = sqlite3.connect(cache_path)
    connection.execute(
        "CREATE TABLE market_metadata_cache "
        "(exchange_id TEXT PRIMARY KEY, fetched_at REAL NOT NULL, markets_json TEXT NOT NULL)"
    )
    connection.execute(
        "INSERT INTO market_metadata_cache VALUES ('bingx', ?, ?)",
        (time.time() - 2 * 60 * 60, json.dumps(market_data)),
    )
    connection.commit()
    connection.close()

    class RequestTimeout(Exception):
        pass

    class ClientStub:
        def __init__(self, _options):
            self.markets = None

        def load_markets(self):
            raise RequestTimeout("endpoint timed out")

        def set_markets(self, markets):
            self.markets = markets

        def fetch_ticker(self, _symbol):
            raise RequestTimeout("fresh ticker unavailable")

    class CCXTStub:
        bingx = ClientStub

    CCXTStub.RequestTimeout = RequestTimeout
    CCXTStub.NetworkError = RequestTimeout

    monkeypatch.setattr(exchange_module, "ccxt", CCXTStub)
    client = ExchangeClient(
        market_cache_path=cache_path,
        max_retries=1,
        sleep=lambda _delay: None,
    )

    assert client.exchange.markets["BTC/USDT:USDT"]["swap"]
    assert client.market_metadata_stale
    try:
        client.fetch_ticker("BTC/USDT:USDT")
    except RequestTimeout:
        pass
    else:
        raise AssertionError("fresh ticker failure must not use a cached price")


def test_recent_cached_markets_are_not_treated_as_live_confirmation(
    monkeypatch,
    tmp_path,
):
    import json
    import sqlite3
    import time
    import crypto_short_bot.exchange as exchange_module

    cache_path = tmp_path / "recent-metadata.db"
    connection = sqlite3.connect(cache_path)
    connection.execute(
        "CREATE TABLE market_metadata_cache "
        "(exchange_id TEXT PRIMARY KEY, fetched_at REAL NOT NULL, markets_json TEXT NOT NULL)"
    )
    connection.execute(
        "INSERT INTO market_metadata_cache VALUES ('bingx', ?, ?)",
        (
            time.time() - 10 * 60,
            json.dumps({"BTC/USDT:USDT": {"symbol": "BTC/USDT:USDT"}}),
        ),
    )
    connection.commit()
    connection.close()

    class ClientStub:
        def __init__(self, _options):
            self.markets = None

        def set_markets(self, markets):
            self.markets = markets

        def load_markets(self):
            raise TimeoutError("BingX unavailable")

    class CCXTStub:
        bingx = ClientStub

    monkeypatch.setattr(exchange_module, "ccxt", CCXTStub)
    client = ExchangeClient(
        market_cache_path=cache_path,
        max_retries=1,
        sleep=lambda _delay: None,
    )

    assert client.market_metadata_stale
