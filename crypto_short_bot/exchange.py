import os
import re
import json
import random
import sqlite3
import threading
import time
import math
from datetime import datetime, timezone
from pathlib import Path

from .storage import connect_database, connect_read_only_database, data_path
from .credentials import redact_sensitive_text
try:
    import ccxt
except ImportError:
    ccxt = None


class MarketSymbolUnavailable(RuntimeError):
    """Raised only when a fresh BingX market list confirms a symbol is absent."""


def normalize_funding_history(
    symbol: str,
    rows: list[dict],
    entry_ms: int,
    exit_ms: int,
    *,
    interval_ms: int | None = None,
) -> dict:
    """Validate public funding-rate rows for an exposure interval."""
    if exit_ms <= entry_ms:
        return {
            "amount": 0.0,
            "status": "NOT_APPLICABLE",
            "source": "confirmed no funding exposure",
            "coverage": {
                "rows": 0,
                "settlement_count": 0,
                "missing_count": 0,
                "missing_timestamps_ms": [],
                "first_timestamp_ms": None,
                "last_timestamp_ms": None,
                "expected_timestamps_ms": [],
            },
        }

    normalized: dict[int, float] = {}
    malformed = False
    duplicates = False
    for row in rows or []:
        timestamp = row.get("timestamp") if isinstance(row, dict) else None
        rate = row.get("fundingRate") if isinstance(row, dict) else None
        if timestamp is None or rate is None:
            malformed = True
            continue
        try:
            timestamp_ms = int(timestamp)
            rate_value = float(rate)
        except (TypeError, ValueError, OverflowError):
            malformed = True
            continue
        if not math.isfinite(rate_value):
            malformed = True
            continue
        if timestamp_ms in normalized and normalized[timestamp_ms] != rate_value:
            duplicates = True
        normalized[timestamp_ms] = rate_value

    timestamps = sorted(normalized)
    in_range = [timestamp for timestamp in timestamps if entry_ms < timestamp <= exit_ms]

    if interval_ms is None and len(in_range) >= 2:
        gaps = sorted(set(
            b - a for a, b in zip(in_range, in_range[1:])
        ))
        if len(gaps) == 1 and gaps[0] > 0:
            interval_ms = gaps[0]

    expected: list[int] = []
    if interval_ms is not None and interval_ms > 0:
        first = ((entry_ms // interval_ms) + 1) * interval_ms
        expected = list(range(first, exit_ms + 1, interval_ms))

    missing = [timestamp for timestamp in expected if timestamp not in normalized]
    coverage = {
        "rows": len(in_range),
        "settlement_count": len(in_range),
        "missing_count": len(missing),
        "missing_timestamps_ms": missing,
        "first_timestamp_ms": in_range[0] if in_range else None,
        "last_timestamp_ms": in_range[-1] if in_range else None,
        "expected_timestamps_ms": expected,
    }
    if interval_ms is not None and not expected and not in_range:
        return {
            "amount": 0.0,
            "status": "NOT_APPLICABLE",
            "source": "no scheduled funding settlement crossed the exposure interval",
            "coverage": coverage,
        }
    complete = (
        bool(in_range)
        and not malformed
        and not duplicates
        and interval_ms is not None
        and not missing
    )

    if not complete:
        return {
            "amount": None,
            "status": "INCOMPLETE",
            "source": "incomplete public funding-rate history",
            "coverage": coverage,
        }

    return {
        "amount": None,
        "status": "ESTIMATED",
        "source": "complete public funding-rate history; payment estimated from notional",
        "coverage": coverage,
        "rates": {
            timestamp: normalized[timestamp]
            for timestamp in in_range
        },
    }


def _permission_flag(payload: object, accepted_names: set[str]) -> bool | None:
    if isinstance(payload, dict):
        for key, value in payload.items():
            normalized = re.sub(r"[^a-z0-9]", "", str(key).lower())
            if normalized in accepted_names:
                if isinstance(value, bool):
                    return value
                if isinstance(value, (int, float)) and value in (0, 1):
                    return bool(value)
                if isinstance(value, str):
                    value = value.strip().lower()
                    if value in {"true", "1", "enabled", "enable", "yes"}:
                        return True
                    if value in {"false", "0", "disabled", "disable", "no"}:
                        return False
        for value in payload.values():
            found = _permission_flag(value, accepted_names)
            if found is not None:
                return found
    elif isinstance(payload, list):
        for value in payload:
            found = _permission_flag(value, accepted_names)
            if found is not None:
                return found
    return None


class ExchangeClient:
    def __init__(
        self,
        exchange_id: str = "bingx",
        testnet: bool = False,
        *,
        on_connectivity=None,
        market_cache_path: str | Path | None = None,
        timeout_ms: int = 6000,
        max_retries: int = 3,
        retry_base_seconds: float = 0.5,
        retry_max_seconds: float = 3.0,
        sleep=time.sleep,
        jitter=random.uniform,
    ):
        if ccxt is None:
            raise RuntimeError("ccxt is not installed")
        exchange_class = getattr(ccxt, exchange_id, None)
        if exchange_class is None:
            raise RuntimeError(f"CCXT exchange '{exchange_id}' is unavailable")
        api_key = (
            os.getenv("BINGX_DEMO_API_KEY")
            if testnet
            else os.getenv("CCXT_API_KEY")
        )
        api_secret = (
            os.getenv("BINGX_DEMO_API_SECRET")
            if testnet
            else os.getenv("CCXT_API_SECRET")
        )
        self.exchange = exchange_class({
            "apiKey": api_key,
            "secret": api_secret,
            "password": os.getenv("CCXT_API_PASSPHRASE"),
            "enableRateLimit": True,
            "timeout": max(1000, int(timeout_ms)),
            "options": {"defaultType": "swap"},
        })
        if testnet and hasattr(self.exchange, "set_sandbox_mode"):
            self.exchange.set_sandbox_mode(True)
        self.exchange_id = exchange_id
        self.market_cache_path = Path(
            market_cache_path or data_path("crypto_short_bot.db")
        )
        self.market_cache_max_age_seconds = 7 * 24 * 60 * 60
        self.market_cache_refresh_seconds = 60 * 60
        self.max_retries = max(1, int(max_retries))
        self.retry_base_seconds = max(0.0, float(retry_base_seconds))
        self.retry_max_seconds = max(
            self.retry_base_seconds,
            float(retry_max_seconds),
        )
        self.sleep = sleep
        self.jitter = jitter
        self.on_connectivity = on_connectivity
        self._request_lock = threading.RLock()
        self._market_loaded_at = 0.0
        self._connectivity_state = "OFFLINE"
        self.last_connectivity_error = ""
        self.market_metadata_stale = False
        try:
            self.load_markets()
        except Exception as exc:
            # Public market-data outages must not prevent paper monitoring from starting.
            self._set_connectivity("OFFLINE", exc)

    def _set_connectivity(self, state: str, error: Exception | None = None) -> None:
        self._connectivity_state = state
        self.last_connectivity_error = (
            f"{type(error).__name__}: {redact_sensitive_text(error)}" if error else ""
        )
        callback = getattr(self, "on_connectivity", None)
        if callable(callback):
            try:
                callback(state, self.last_connectivity_error)
            except Exception as exc:
                print(
                    "Unable to persist exchange connectivity state: "
                    f"{type(exc).__name__}: {redact_sensitive_text(exc)}",
                    flush=True,
                )
        if state != "CONNECTED":
            detail = self.last_connectivity_error or "market data request failed"
            print(f"BingX market data {state.lower()}: {detail}", flush=True)

    @staticmethod
    def _is_retryable(error: Exception) -> bool:
        if ccxt is not None:
            retryable = tuple(
                error_type
                for name in (
                    "NetworkError",
                    "RequestTimeout",
                    "ExchangeNotAvailable",
                    "RateLimitExceeded",
                    "DDoSProtection",
                )
                if isinstance((error_type := getattr(ccxt, name, None)), type)
            )
            if retryable and isinstance(error, retryable):
                return True
        error_name = type(error).__name__.lower()
        return any(
            marker in error_name
            for marker in (
                "timeout",
                "connectionerror",
                "connectionreset",
                "temporarilyunavailable",
            )
        )

    def _request(self, method, *args, **kwargs):
        max_retries = max(1, int(getattr(self, "max_retries", 1)))
        retry_base_seconds = max(
            0.0, float(getattr(self, "retry_base_seconds", 0.5))
        )
        retry_max_seconds = max(
            retry_base_seconds,
            float(getattr(self, "retry_max_seconds", 3.0)),
        )
        sleep = getattr(self, "sleep", time.sleep)
        jitter = getattr(self, "jitter", random.uniform)
        for attempt in range(max_retries):
            try:
                result = method(*args, **kwargs)
                self._set_connectivity("CONNECTED")
                return result
            except Exception as exc:
                error_text = f"{type(exc).__name__}: {exc}".lower()
                symbol_lookup_error = (
                    "badsymbol" in error_text
                    or "does not have market symbol" in error_text
                    or "market symbol" in error_text
                    and "does not have" in error_text
                )
                if symbol_lookup_error:
                    raise
                if not self._is_retryable(exc) or attempt + 1 >= max_retries:
                    self._set_connectivity("OFFLINE", exc)
                    raise
                self._set_connectivity("RECONNECTING", exc)
                delay = min(
                    retry_max_seconds,
                    retry_base_seconds * (2 ** attempt),
                )
                delay += max(0.0, float(jitter(0.0, delay * 0.25)))
                sleep(delay)
        raise RuntimeError("bounded exchange retry loop exhausted")

    @classmethod
    def is_retryable_error(cls, error: Exception) -> bool:
        return cls._is_retryable(error)

    def _load_cached_markets(self) -> tuple[dict, float] | None:
        if not self.market_cache_path.exists():
            return None
        try:
            connection = connect_read_only_database(self.market_cache_path)
            try:
                row = connection.execute(
                    "SELECT fetched_at, markets_json FROM market_metadata_cache "
                    "WHERE exchange_id=?",
                    (self.exchange_id,),
                ).fetchone()
            finally:
                connection.close()
            if not row:
                return None
            fetched_at = float(row[0])
            if time.time() - fetched_at > self.market_cache_max_age_seconds:
                return None
            markets = json.loads(row[1])
            if not isinstance(markets, dict) or not markets:
                return None
            return markets, fetched_at
        except (OSError, sqlite3.Error, TypeError, ValueError, json.JSONDecodeError):
            return None

    def _save_cached_markets(self, markets: dict) -> None:
        safe_markets = json.loads(json.dumps(markets, default=str))
        self.market_cache_path.parent.mkdir(parents=True, exist_ok=True)
        connection = connect_database(self.market_cache_path)
        try:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS market_metadata_cache "
                "(exchange_id TEXT PRIMARY KEY, fetched_at REAL NOT NULL, "
                "markets_json TEXT NOT NULL)"
            )
            connection.execute(
                "INSERT INTO market_metadata_cache(exchange_id,fetched_at,markets_json) "
                "VALUES(?,?,?) ON CONFLICT(exchange_id) DO UPDATE SET "
                "fetched_at=excluded.fetched_at,markets_json=excluded.markets_json",
                (self.exchange_id, time.time(), json.dumps(safe_markets)),
            )
            connection.commit()
        finally:
            connection.close()

    def _install_cached_markets(self, markets: dict) -> None:
        self.exchange.set_markets(markets)
        self.market_metadata_stale = True
        self._market_loaded_at = time.monotonic()

    def load_markets(self, reload: bool = False):
        with self._request_lock:
            if (
                not reload
                and self.exchange.markets
                and time.monotonic() - self._market_loaded_at
                < self.market_cache_refresh_seconds
            ):
                return self.exchange.markets
            if not reload and not self.exchange.markets:
                cached = self._load_cached_markets()
                if (
                    cached
                    and time.time() - cached[1]
                    <= self.market_cache_refresh_seconds
                ):
                    self._install_cached_markets(cached[0])
                    return self.exchange.markets
            try:
                load_markets = (
                    lambda: self.exchange.load_markets(reload=True)
                    if reload
                    else self.exchange.load_markets()
                )
                markets = self._request(
                    load_markets,
                )
                if not markets:
                    markets = self.exchange.markets
                if not markets:
                    raise RuntimeError("Exchange returned an empty market list")
                self._save_cached_markets(markets)
                self.market_metadata_stale = False
                self._market_loaded_at = time.monotonic()
                return markets
            except Exception:
                cached = self._load_cached_markets()
                if cached:
                    self._install_cached_markets(cached[0])
                    return self.exchange.markets
                raise

    def fetch_ticker(self, symbol: str) -> dict:
        try:
            return self._request(self.exchange.fetch_ticker, symbol)
        except Exception as exc:
            error_text = f"{type(exc).__name__}: {exc}".lower()
            if "badsymbol" not in error_text and "symbol" not in error_text:
                raise
            try:
                tickers = self.fetch_tickers()
            except Exception:
                raise exc
            ticker = tickers.get(symbol)
            if ticker is None:
                if self.market_metadata_stale:
                    try:
                        self.load_markets(reload=True)
                    except Exception:
                        raise exc
                market = (self.exchange.markets or {}).get(symbol)
                if (
                    not self.market_metadata_stale
                    and (market is None or market.get("active") is False)
                ):
                    raise MarketSymbolUnavailable(
                        f"symbol is absent from the current BingX market list: {symbol}"
                    ) from exc
                raise RuntimeError(
                    f"symbol unavailable in BingX ticker response: {symbol}"
                ) from exc
            return ticker

    def authenticate(self) -> dict:
        if not self.exchange.apiKey or not self.exchange.secret:
            raise RuntimeError("CCXT_API_KEY and CCXT_API_SECRET are required")
        return self.exchange.fetch_balance({"type": "swap"})

    def usdt_balance(self) -> float:
        balance = self.authenticate()
        total_usdt = (balance.get("total") or {}).get("USDT")
        if total_usdt is None:
            total_usdt = (balance.get("USDT") or {}).get("total")
        if total_usdt is not None:
            return float(total_usdt)
        return self.usdt_free_from_balance(balance)

    def usdt_free_balance(self) -> float:
        balance = self.authenticate()
        return self.usdt_free_from_balance(balance)

    @staticmethod
    def usdt_free_from_balance(balance: dict) -> float:
        free_usdt = (balance.get("free") or {}).get("USDT")
        if free_usdt is None:
            free_usdt = (balance.get("USDT") or {}).get("free")
        return float(free_usdt or 0)

    def connection_status(self) -> dict:
        balance = self.authenticate()
        return {
            "connected": True,
            "perpetuals_supported": self.perpetuals_supported(),
            "balance": balance,
        }

    def read_only_verification(self, symbol: str | None = None) -> dict:
        credentials_present = bool(self.exchange.apiKey and self.exchange.secret)
        if not credentials_present:
            raise RuntimeError("Read-only verification requires CCXT_API_KEY and CCXT_API_SECRET")
        balance = self.authenticate()
        verification = {
            "authenticated": True,
            "balance": balance,
            "positions": [],
            "positions_count": None,
            "position_sync_verified": False,
            "position_mode": None,
            "margin_mode": None,
            "margin_supported": None,
            "short_leverage": None,
            "leverage_supported": None,
            "futures_permissions": None,
            "withdrawal_disabled": None,
            "taker_fee": None,
            "verification_errors": [],
            "perpetuals_supported": self.perpetuals_supported(),
            "capability_trailing": callable(
                getattr(self.exchange, "create_trailing_percent_order", None)
            ),
        }
        try:
            if not callable(getattr(self.exchange, "fetch_positions", None)):
                raise RuntimeError("positions endpoint unavailable")
            positions = self.fetch_positions()
            verification["positions"] = positions
            verification["positions_count"] = len(positions)
            verification["position_sync_verified"] = True
        except Exception as exc:
            verification["verification_errors"].append(
                f"Position synchronization: {type(exc).__name__}"
            )

        markets = [
            market
            for market in self.exchange.markets.values()
            if market.get("swap") and market.get("linear") and market.get("quote") == "USDT"
        ]
        selected_market = self.exchange.markets.get(symbol) if symbol else None
        if not (
            selected_market
            and selected_market.get("swap")
            and selected_market.get("linear")
            and selected_market.get("quote") == "USDT"
        ):
            symbol = markets[0]["symbol"] if markets else None
        if symbol:
            for field, method_name in (
                ("position_mode", "fetch_position_mode"),
                ("margin_mode", "fetch_margin_mode"),
                ("short_leverage", "fetch_leverage"),
                ("taker_fee", "fetch_trading_fee"),
            ):
                method = getattr(self.exchange, method_name, None)
                if not callable(method):
                    continue
                try:
                    result = method(symbol)
                    if field == "position_mode":
                        verification[field] = result
                    elif field == "margin_mode":
                        mode = str(
                            result.get("marginMode")
                            or result.get("marginModeEnum")
                            or ""
                        ).lower()
                        verification[field] = mode or None
                        verification["margin_supported"] = (
                            mode in {"isolated", "isolatedmargin"}
                            if mode
                            else None
                        )
                    elif field == "short_leverage":
                        leverage = result.get("shortLeverage")
                        verification[field] = (
                            float(leverage) if leverage is not None else None
                        )
                        verification["leverage_supported"] = (
                            float(leverage) == 5 if leverage is not None else None
                        )
                    elif result.get("taker") is not None:
                        verification[field] = float(result["taker"])
                except Exception as exc:
                    verification["verification_errors"].append(
                        f"{field.replace('_', ' ').title()}: {type(exc).__name__}"
                    )

        permission_method = getattr(
            self.exchange,
            "accountV1PrivateGetAccountApiPermissions",
            None,
        )
        if not callable(permission_method):
            permission_method = getattr(
                self.exchange,
                "account_v1_private_get_account_apipermissions",
                None,
            )
        if callable(permission_method):
            try:
                permissions = permission_method()
                verification["futures_permissions"] = _permission_flag(
                    permissions,
                    {
                        "futurestrade",
                        "futurestrading",
                        "enablefuturestrade",
                        "enablefuturestrading",
                        "contracttrade",
                        "contracttrading",
                        "enablecontracttrade",
                        "enablecontracttrading",
                        "swaptrade",
                        "swaptrading",
                    },
                )
                withdrawal_enabled = _permission_flag(
                    permissions,
                    {
                        "withdraw",
                        "withdrawal",
                        "withdrawenabled",
                        "withdrawalenabled",
                        "enablewithdraw",
                        "enablewithdrawal",
                        "withdrawpermission",
                        "withdrawalpermission",
                    },
                )
                verification["withdrawal_disabled"] = (
                    not withdrawal_enabled
                    if withdrawal_enabled is not None
                    else None
                )
            except Exception as exc:
                verification["verification_errors"].append(
                    f"API permissions: {type(exc).__name__}"
                )
        else:
            verification["verification_errors"].append(
                "API permissions: endpoint unavailable"
            )
        return verification

    def fetch_recent_fees_and_funding(
        self,
        symbol: str | None = None,
        limit: int = 100,
    ) -> dict:
        fees = 0.0
        method = getattr(self.exchange, "fetch_my_trades", None)
        if callable(method):
            trades = method(symbol, limit=limit) if symbol else method(limit=limit)
            fees = sum(
                float(trade.get("fee", {}).get("cost") or 0)
                for trade in trades
            )
        return {
            "fees": fees,
            "funding": None,
            "funding_status": "UNAVAILABLE",
            "funding_source": (
                "account funding history requires an authenticated, position-bounded "
                "request; no payment was inferred from recent history"
            ),
        }

    def estimate_paper_funding(
        self,
        symbol: str,
        entry_at: str | None,
        exit_at: str,
        notional: float,
    ) -> dict:
        method = getattr(self.exchange, "fetch_funding_rate_history", None)
        if not callable(method):
            return {
                "amount": None,
                "status": "UNAVAILABLE",
                "source": "unavailable: exchange has no funding-rate history method",
                "coverage": {},
            }
        if not entry_at:
            return {
                "amount": None,
                "status": "UNAVAILABLE",
                "source": "unavailable: legacy position has no entry timestamp",
                "coverage": {},
            }
        try:
            entry = datetime.fromisoformat(entry_at.replace("Z", "+00:00"))
            exit_time = datetime.fromisoformat(exit_at.replace("Z", "+00:00"))
            if entry.tzinfo is None:
                entry = entry.replace(tzinfo=timezone.utc)
            if exit_time.tzinfo is None:
                exit_time = exit_time.replace(tzinfo=timezone.utc)
            since = int(entry.timestamp() * 1000)
            until = int(exit_time.timestamp() * 1000)
            if notional <= 0 or until <= since:
                return {
                    "amount": 0.0,
                    "status": "NOT_APPLICABLE",
                    "source": "confirmed no funding exposure",
                    "coverage": {
                        "rows": 0,
                        "settlement_count": 0,
                        "missing_count": 0,
                        "missing_timestamps_ms": [],
                        "first_timestamp_ms": None,
                        "last_timestamp_ms": None,
                        "expected_timestamps_ms": [],
                    },
                }

            interval_ms = None
            fetch_current = getattr(self.exchange, "fetch_funding_rate", None)
            if callable(fetch_current):
                try:
                    current = fetch_current(symbol)
                    interval = current.get("interval")
                    if isinstance(interval, str) and interval.endswith("h"):
                        interval_ms = int(float(interval[:-1]) * 3_600_000)
                except Exception:
                    interval_ms = None

            rows = []
            cursor = since
            for _ in range(100):
                page = method(
                    symbol,
                    since=cursor,
                    limit=1000,
                    params={"until": until},
                )
                if not page:
                    break
                rows.extend(page)
                page_timestamps = [
                    int(row["timestamp"])
                    for row in page
                    if row.get("timestamp") is not None
                ]
                if not page_timestamps:
                    break
                next_cursor = max(page_timestamps) + 1
                if next_cursor <= cursor or next_cursor > until:
                    break
                cursor = next_cursor
                if len(page) < 1000:
                    break

            normalized = normalize_funding_history(
                symbol,
                rows,
                since,
                until,
                interval_ms=interval_ms,
            )
            if normalized["status"] == "INCOMPLETE":
                return normalized

            rates = normalized.get("rates", {})
            matched = len(rates)
            funding = sum(
                -float(notional) * float(rate)
                for rate in rates.values()
            )
            if matched == 0:
                return {
                    "amount": None,
                    "status": "INCOMPLETE",
                    "source": "incomplete public funding-rate history",
                    "coverage": normalized["coverage"],
                }
            return {
                "amount": funding,
                "status": "ESTIMATED",
                "rate_result": (
                    "ZERO_RATE"
                    if all(abs(float(rate)) <= 1e-12 for rate in rates.values())
                    else "NONZERO_RATE"
                ),
                "source": f"public funding-rate history estimate ({matched} settlement events)",
                "coverage": normalized["coverage"],
            }
        except Exception as exc:
            return {
                "amount": None,
                "status": "UNAVAILABLE",
                "source": f"unavailable: {type(exc).__name__}",
                "coverage": {},
            }

    def perpetuals_supported(self) -> bool:
        for market in self.exchange.markets.values():
            if market.get("swap") and market.get("active"):
                return True
        return False

    def fetch_positions(self) -> list[dict]:
        method = getattr(self.exchange, "fetch_positions", None)
        if callable(method):
            return method()
        return []

    def fetch_open_orders(self, symbol: str | None = None) -> list[dict]:
        return self.exchange.fetch_open_orders(symbol)

    def set_isolated_leverage(self, symbol: str, leverage: int) -> None:
        market = self.exchange.market(symbol)
        if market.get("linear") is False:
            raise RuntimeError("Only linear perpetual futures are supported")
        if leverage != 5:
            raise RuntimeError("This bot is fixed at 5x leverage")
        set_margin_mode = getattr(self.exchange, "set_margin_mode", None)
        set_leverage = getattr(self.exchange, "set_leverage", None)
        if not callable(set_margin_mode) or not callable(set_leverage):
            raise RuntimeError(
                "Exchange cannot explicitly set isolated margin and 5x leverage"
            )
        set_margin_mode("isolated", symbol)
        set_leverage(leverage, symbol, {"side": "SHORT"})

    def amount_for_margin(
        self,
        symbol: str,
        margin: float,
        **sizing_options,
    ) -> float:
        estimate = self.estimate_short_size(symbol, margin, 5, **sizing_options)
        if not estimate["meets_minimums"]:
            raise RuntimeError(
                "Fee-aware quantity is below exchange minimum quantity or notional"
            )
        if not estimate["within_budget"]:
            raise RuntimeError("Fee-aware quantity exceeds the available margin budget")
        if not estimate["within_margin_limit"]:
            raise RuntimeError("Fee-aware quantity exceeds the configured margin cap")
        return float(estimate["amount"])

    def estimate_short_size(
        self,
        symbol: str,
        budget: float,
        leverage: int = 5,
        taker_fee: float | None = None,
        *,
        safety_reserve: float = 0.0,
        slippage_bps: float = 0.0,
        max_margin: float | None = None,
    ) -> dict:
        if budget <= 0:
            raise ValueError("Trading budget must be positive")
        if leverage != 5:
            raise ValueError("This bot is fixed at 5x leverage")
        if safety_reserve < 0 or slippage_bps < 0:
            raise ValueError("Safety reserve and slippage cannot be negative")
        if max_margin is not None and max_margin <= 0:
            raise ValueError("Maximum margin must be positive")

        market = self.exchange.market(symbol)
        ticker = self.fetch_ticker(symbol)
        price = float(ticker["last"])
        contract_size = float(market.get("contractSize") or 1)
        market_fee = market.get("taker")
        fee_rate = float(
            (market_fee if market_fee is not None else 0.0005)
            if taker_fee is None
            else taker_fee
        )
        if price <= 0 or contract_size <= 0 or fee_rate < 0:
            raise RuntimeError("Exchange returned invalid price or taker fee")
        if budget <= safety_reserve:
            raise ValueError("Budget does not cover the configured safety reserve")

        slippage_rate = slippage_bps / 10_000.0
        max_notional = (budget - safety_reserve) / (
            1.0 / leverage + 2.0 * fee_rate + 2.0 * slippage_rate
        )
        if max_margin is not None:
            max_notional = min(max_notional, max_margin * leverage)
        amount = float(
            self.exchange.amount_to_precision(
                symbol,
                max_notional / (price * contract_size),
            )
        )
        notional = amount * price * contract_size
        minimum_amount = float(
            (market.get("limits", {}).get("amount") or {}).get("min") or 0
        )
        minimum_cost = float(
            (market.get("limits", {}).get("cost") or {}).get("min") or 0
        )
        entry_fee = notional * fee_rate
        closing_fee = notional * fee_rate
        initial_margin = notional / leverage
        estimated_slippage = 2.0 * notional * slippage_rate
        required_budget = (
            initial_margin + entry_fee + closing_fee
            + estimated_slippage + safety_reserve
        )
        return {
            "symbol": symbol,
            "price": price,
            "amount": amount,
            "notional": notional,
            "contract_size": contract_size,
            "leverage": leverage,
            "fee_rate": fee_rate,
            "initial_margin": initial_margin,
            "entry_fee": entry_fee,
            "closing_fee": closing_fee,
            "estimated_slippage": estimated_slippage,
            "safety_reserve": safety_reserve,
            "required_budget": required_budget,
            "remaining_budget": budget - required_budget,
            "minimum_amount": minimum_amount,
            "minimum_cost": minimum_cost,
            "amount_precision": market.get("precision", {}).get("amount"),
            "price_precision": market.get("precision", {}).get("price"),
            "meets_minimums": amount >= minimum_amount and notional >= minimum_cost,
            "within_budget": required_budget <= budget,
            "within_margin_limit": (
                max_margin is None or initial_margin <= max_margin
            ),
        }

    def fetch_tickers(self):
        return self._request(self.exchange.fetch_tickers)

    def fetch_ohlcv(self, symbol: str, timeframe: str = "5m", limit: int = 100):
        return self._request(
            self.exchange.fetch_ohlcv,
            symbol,
            timeframe=timeframe,
            limit=limit,
        )
