from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np

from .engine_process import _pid_is_running
from .research_portfolio import RESEARCH_DATABASES, ResearchPortfolio
from .research_strategies import (
    E_CONFIG,
    F_CONFIG,
    G_CONFIG,
    RESEARCH_STRATEGIES,
    STRATEGY_E,
    STRATEGY_F,
    STRATEGY_G,
    analyze_mean_reversion,
    analyze_pairs,
    analyze_trend,
    candles_frame,
    resample_ohlcv,
)
from .storage import DATA_DIR, data_path


_LOCK_PATH = DATA_DIR / ".research-strategy-engine.lock"
_DATA_PATH = data_path("crypto_short_bot.db")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _as_json_safe(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _as_json_safe(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_as_json_safe(item) for item in value]
    if isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, float) and not np.isfinite(value):
        return None
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _process_is_running(pid: int) -> bool:
    return _pid_is_running(pid)


def _claim_research_lock() -> bool:
    try:
        fd = os.open(_LOCK_PATH, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        with os.fdopen(fd, "w", encoding="ascii") as handle:
            handle.write(str(os.getpid()))
        return True
    except FileExistsError:
        try:
            owner = int(_LOCK_PATH.read_text(encoding="ascii").strip())
        except (OSError, ValueError):
            return False
        if _process_is_running(owner):
            return False
        _LOCK_PATH.unlink(missing_ok=True)
        return _claim_research_lock()


def _release_research_lock() -> None:
    try:
        if int(_LOCK_PATH.read_text(encoding="ascii").strip()) == os.getpid():
            _LOCK_PATH.unlink(missing_ok=True)
    except (OSError, ValueError):
        return


class ResearchStrategySuite:
    """Runs E/F/G as independent simulated portfolios using public market data only."""

    def __init__(
        self,
        config: dict,
        exchange,
        *,
        runtime=None,
        acquire_singleton: bool = True,
        data_path: str | Path = _DATA_PATH,
        database_paths: dict[str, Path] | None = None,
    ):
        self.config = {
            **config,
            "paper_trading": True,
            "live_trading_enabled": False,
        }
        self.exchange = exchange
        self.market_exchange = getattr(exchange, "exchange", exchange)
        self.runtime = runtime
        self.data_path = Path(data_path)
        self.database_paths = database_paths or RESEARCH_DATABASES
        self.lock_acquired = (
            _claim_research_lock() if acquire_singleton else False
        )
        if acquire_singleton and not self.lock_acquired:
            raise RuntimeError("another research strategy engine is running")
        self.portfolios: dict[str, ResearchPortfolio] = {}
        try:
            for strategy in RESEARCH_STRATEGIES:
                self.portfolios[strategy] = ResearchPortfolio(
                    strategy,
                    self.database_paths[strategy],
                    self.config,
                )
        except Exception:
            for portfolio in self.portfolios.values():
                portfolio.close()
            if self.lock_acquired:
                _release_research_lock()
                self.lock_acquired = False
            raise
        self.stop_event = threading.Event()
        self.shutdown_when_flat = threading.Event()
        self.worker_thread: threading.Thread | None = None
        self.started = False

    def start(self) -> None:
        if self.started:
            return
        if not self.lock_acquired and _LOCK_PATH.exists():
            raise RuntimeError("another research strategy engine owns the lock")
        if not self.lock_acquired:
            self.lock_acquired = _claim_research_lock()
            if not self.lock_acquired:
                raise RuntimeError("another research strategy engine is running")
        self.stop_event.clear()
        self.worker_thread = threading.Thread(
            target=self._worker_loop,
            name="independent-efg-paper-strategies",
            daemon=False,
        )
        self.worker_thread.start()
        self.started = True

    def _fetch_ohlcv(self, symbol: str, timeframe: str, limit: int) -> list[list]:
        method = getattr(self.exchange, "fetch_ohlcv", None)
        if callable(method):
            return method(symbol, timeframe=timeframe, limit=limit)
        return self.market_exchange.fetch_ohlcv(
            symbol, timeframe=timeframe, limit=limit
        )

    def _fetch_tickers(self) -> dict:
        method = getattr(self.exchange, "fetch_tickers", None)
        if callable(method):
            return method()
        return self.market_exchange.fetch_tickers()

    @staticmethod
    def _quote(tickers: dict, symbol: str) -> dict:
        ticker = tickers.get(symbol) or {}
        bid, ask = ticker.get("bid"), ticker.get("ask")
        last = ticker.get("last")
        timestamp = ticker.get("timestamp")
        volume = ticker.get("quoteVolume")
        if bid is None or ask is None or last is None:
            return {"available": False, "reason": "bid/ask/last quote unavailable"}
        try:
            bid, ask, last = float(bid), float(ask), float(last)
        except (TypeError, ValueError):
            return {"available": False, "reason": "invalid market quote"}
        if (
            not all(np.isfinite(value) for value in (bid, ask, last))
            or min(bid, ask, last) <= 0
            or ask < bid
        ):
            return {"available": False, "reason": "market quote is invalid or crossed"}
        try:
            timestamp_ms = int(timestamp)
        except (TypeError, ValueError):
            return {"available": False, "reason": "quote timestamp unavailable"}
        now_ms = int(time.time() * 1000)
        if now_ms - timestamp_ms > 180_000 or timestamp_ms > now_ms + 30_000:
            return {"available": False, "reason": "market quote is stale"}
        mid = (bid + ask) / 2.0
        try:
            quote_volume = float(volume) if volume is not None else None
        except (TypeError, ValueError):
            quote_volume = None
        if quote_volume is not None and (
            not np.isfinite(quote_volume) or quote_volume <= 0
        ):
            quote_volume = None
        return {
            "available": True,
            "bid": bid,
            "ask": ask,
            "mid": mid,
            "last": last,
            "timestamp_ms": timestamp_ms,
            "spread_bps": (ask - bid) / mid * 10_000.0,
            "quote_volume_24h": quote_volume,
        }

    def _market_fee_rate(self, symbol: str) -> float:
        fallback = float(self.config.get("paper_taker_fee_rate", 0.0005))
        try:
            market = self.market_exchange.market(symbol)
            rate = market.get("taker") if market else None
            if rate is not None and np.isfinite(float(rate)) and float(rate) >= 0:
                return float(rate)
        except (AttributeError, KeyError, TypeError, ValueError):
            pass
        return fallback

    def _stored_15m(self, symbol: str) -> list[list]:
        import sqlite3

        if not self.data_path.exists():
            return []
        connection = sqlite3.connect(
            f"{self.data_path.resolve().as_uri()}?mode=ro",
            uri=True,
            timeout=30,
        )
        connection.execute("PRAGMA busy_timeout=30000")
        try:
            return [
                [int(row[0]), *[float(value) for value in row[1:]]]
                for row in connection.execute(
                    "SELECT timestamp,open,high,low,close,volume "
                    "FROM historical_ohlcv "
                    "WHERE symbol=? AND timeframe='15m' ORDER BY timestamp",
                    (symbol,),
                )
            ]
        finally:
            connection.close()

    def _merge_candles(
        self,
        old: list[list],
        fresh: list[list],
        *,
        timeframe_minutes: int,
        now_ms: int,
    ) -> list[list]:
        merged = candles_frame(
            [*old, *fresh],
            timeframe_minutes=timeframe_minutes,
            now_ms=now_ms,
        )
        return [
            [int(row[0]), *map(float, row[1:])]
            for row in merged.itertuples(index=False)
        ]

    def _save_main_15m(self, symbol: str, candles: list[list]) -> None:
        import sqlite3

        if not self.data_path.exists() or not candles:
            return
        with sqlite3.connect(str(self.data_path), timeout=30) as connection:
            connection.execute("PRAGMA busy_timeout=30000")
            connection.executemany(
                "INSERT OR IGNORE INTO historical_ohlcv "
                "(symbol,timeframe,timestamp,open,high,low,close,volume) "
                "VALUES (?,'15m',?,?,?,?,?,?)",
                [
                    (symbol, int(row[0]), *map(float, row[1:6]))
                    for row in candles
                ],
            )

    def _build_scan_inputs(self, now_ms: int) -> tuple[dict, dict, dict, dict]:
        tickers = self._fetch_tickers()
        prices15: dict[str, list[list]] = {}
        errors: dict[str, str] = {}
        for symbol in E_CONFIG["markets"]:
            try:
                fresh = self._fetch_ohlcv(symbol, "15m", 1000)
                stored = self._stored_15m(symbol)
                candles = self._merge_candles(
                    stored, fresh, timeframe_minutes=15, now_ms=now_ms
                )
                if not candles:
                    errors[symbol] = "no complete 15m candles available"
                    continue
                prices15[symbol] = candles
                self.portfolios[STRATEGY_E].save_market_candles(
                    symbol, "15m", candles
                )
                self.portfolios[STRATEGY_F].save_market_candles(
                    symbol, "15m", candles
                )
            except Exception as exc:
                errors[symbol] = f"{type(exc).__name__}: {exc}"

        candles5: dict[str, list[list]] = {}
        for symbol in G_CONFIG["universe"]:
            try:
                fresh = self._fetch_ohlcv(symbol, "5m", 1000)
                completed = candles_frame(
                    fresh, timeframe_minutes=5, now_ms=now_ms
                )
                if completed.empty:
                    errors[symbol] = "no complete 5m candles available"
                    continue
                candles = [
                    [int(row[0]), *map(float, row[1:])]
                    for row in completed.itertuples(index=False)
                ]
                candles5[symbol] = candles
                self.portfolios[STRATEGY_G].save_market_candles(
                    symbol, "5m", candles
                )
            except Exception as exc:
                errors[symbol] = f"{type(exc).__name__}: {exc}"

        contexts15: dict[str, list[list]] = {}
        for symbol, candles in candles5.items():
            frame5 = candles_frame(
                candles, timeframe_minutes=5, now_ms=now_ms
            )
            frame15 = resample_ohlcv(
                frame5, source_minutes=5, target_minutes=15
            )
            contexts15[symbol] = [
                [int(row[0]), *map(float, row[1:])]
                for row in frame15.itertuples(index=False)
            ]
        return tickers, prices15, candles5, contexts15 | {"_errors": errors}

    @staticmethod
    def _btc_regime(e_conditions: dict | None) -> str:
        if not e_conditions:
            return "UNKNOWN"
        four = int(e_conditions.get("4h_direction") or 0)
        six = int(e_conditions.get("6h_direction") or 0)
        if four == six == 1:
            return "BULL"
        if four == six == -1:
            return "BEAR"
        return "RANGE_OR_MIXED"

    def _risk_enabled(self) -> bool:
        if self.runtime is None:
            return True
        dashboard = self.runtime.dashboard_status()
        if "scanning stopped" in str(
            dashboard.get("current_opportunity", "")
        ).lower():
            return False
        if (
            self.runtime.get_status() != "running"
            or self.runtime.get_mode() != "paper"
        ):
            return False
        heartbeat_age = self.runtime.heartbeat_age_seconds()
        maximum_age = max(
            180,
            3 * int(self.config.get("scan_interval_seconds", 60)),
        )
        return heartbeat_age is not None and heartbeat_age <= maximum_age

    def _evaluate(
        self,
        tickers: dict,
        prices15: dict[str, list[list]],
        candles5: dict[str, list[list]],
        contexts15: dict[str, list[list]],
        now_ms: int,
    ) -> dict[str, list[dict]]:
        decisions = {strategy: [] for strategy in RESEARCH_STRATEGIES}
        for symbol in E_CONFIG["markets"]:
            quote = self._quote(tickers, symbol)
            if not quote["available"]:
                result = {
                    "direction": None,
                    "qualified": False,
                    "reasons": [quote["reason"]],
                    "conditions": {},
                }
            elif symbol not in prices15:
                result = {
                    "direction": None,
                    "qualified": False,
                    "reasons": ["completed 15m history unavailable"],
                    "conditions": {},
                }
            else:
                result = analyze_trend(
                    prices15[symbol],
                    spread_bps=quote["spread_bps"],
                    quote_volume_24h=quote["quote_volume_24h"],
                    now_ms=now_ms,
                )
            decisions[STRATEGY_E].append(
                {
                    "symbols": [symbol],
                    "quote": quote,
                    **result,
                }
            )

        btc_quote = self._quote(tickers, "BTC/USDT:USDT")
        eth_quote = self._quote(tickers, "ETH/USDT:USDT")
        if not btc_quote["available"] or not eth_quote["available"]:
            pair_result = {
                "direction": None,
                "qualified": False,
                "reasons": [
                    "both BTC and ETH synchronized bid/ask/last quotes are required"
                ],
                "conditions": {},
            }
        elif "BTC/USDT:USDT" not in prices15 or "ETH/USDT:USDT" not in prices15:
            pair_result = {
                "direction": None,
                "qualified": False,
                "reasons": ["synchronized completed BTC/ETH 15m candles unavailable"],
                "conditions": {},
            }
        else:
            pair_result = analyze_pairs(
                prices15["BTC/USDT:USDT"],
                prices15["ETH/USDT:USDT"],
                btc_spread_bps=btc_quote["spread_bps"],
                eth_spread_bps=eth_quote["spread_bps"],
                now_ms=now_ms,
            )
        decisions[STRATEGY_F].append(
            {
                "symbols": F_CONFIG["symbols"],
                "quote": {
                    "BTC/USDT:USDT": btc_quote,
                    "ETH/USDT:USDT": eth_quote,
                },
                **pair_result,
            }
        )

        for symbol in G_CONFIG["universe"]:
            quote = self._quote(tickers, symbol)
            if not quote["available"]:
                result = {
                    "direction": None,
                    "qualified": False,
                    "reasons": [quote["reason"]],
                    "conditions": {},
                }
            elif symbol not in candles5 or symbol not in contexts15:
                result = {
                    "direction": None,
                    "qualified": False,
                    "reasons": ["genuine completed 5m/15m candles unavailable"],
                    "conditions": {},
                }
            else:
                result = analyze_mean_reversion(
                    candles5[symbol],
                    contexts15[symbol],
                    spread_bps=quote["spread_bps"],
                    quote_volume_24h=quote["quote_volume_24h"],
                    now_ms=now_ms,
                )
            decisions[STRATEGY_G].append(
                {
                    "symbols": [symbol],
                    "quote": quote,
                    **result,
                }
            )
        return decisions

    def _funding_estimates(
        self,
        position: dict,
        exit_at: str,
    ) -> dict[str, dict | None]:
        estimate = getattr(self.exchange, "estimate_paper_funding", None)
        results = {}
        for leg in position["legs"]:
            if not callable(estimate):
                results[leg["symbol"]] = {
                    "amount": None,
                    "source": "exchange funding history method unavailable",
                }
                continue
            try:
                results[leg["symbol"]] = estimate(
                    leg["symbol"],
                    position["opened_at"],
                    exit_at,
                    float(leg["entry_notional"]),
                )
            except Exception as exc:
                results[leg["symbol"]] = {
                    "amount": None,
                    "source": f"funding estimate unavailable: {type(exc).__name__}",
                }
        return results

    def _manage_positions(
        self,
        tickers: dict,
        decisions: dict[str, list[dict]],
        observed_at: str,
    ) -> set[str]:
        closed = set()
        decision_map = {
            strategy: {
                symbol: decision
                for decision in strategy_decisions
                for symbol in decision["symbols"]
            }
            for strategy, strategy_decisions in decisions.items()
        }
        for strategy, portfolio in self.portfolios.items():
            position = portfolio.position()
            if not position:
                continue
            exit_reason = ""
            exits = {}
            for leg in position["legs"]:
                quote = self._quote(tickers, leg["symbol"])
                if not quote["available"]:
                    portfolio.record_scan(
                        observed_at=observed_at,
                        state="BLOCKED",
                        error=f"open position monitor blocked: {quote['reason']}",
                    )
                    exits = {}
                    break
                price = float(quote["mid"])
                exits[leg["symbol"]] = {
                    "price": price,
                    "spread_bps": float(quote["spread_bps"]),
                    "fee_rate": self._market_fee_rate(leg["symbol"]),
                    "slippage_bps_per_side": float(
                        self.config.get("paper_slippage_bps", 5.0)
                    ),
                }
                portfolio.update_leg_marks(
                    position["position_id"], {leg["symbol"]: price}
                )
                stop = leg["stop_price"]
                if stop is not None:
                    if (
                        leg["side"] == "LONG" and price <= float(stop)
                    ) or (
                        leg["side"] == "SHORT" and price >= float(stop)
                    ):
                        exit_reason = "atr_protective_stop"

            if not exits or len(exits) != len(position["legs"]):
                continue

            elapsed = (
                _utc_now()
                - datetime.fromisoformat(position["opened_at"].replace("Z", "+00:00"))
            ).total_seconds()
            if strategy == STRATEGY_E:
                for symbol in position["symbols"]:
                    signal = decision_map[strategy].get(symbol)
                    if not signal:
                        continue
                    conditions = signal.get("conditions") or {}
                    trend = (
                        int(conditions.get("4h_direction") or 0)
                        if int(conditions.get("4h_direction") or 0)
                        == int(conditions.get("6h_direction") or 0)
                        else 0
                    )
                    side = position["legs"][0]["side"]
                    if trend and (
                        (side == "LONG" and trend < 0)
                        or (side == "SHORT" and trend > 0)
                    ):
                        exit_reason = exit_reason or "higher_timeframe_trend_reversal"
                if elapsed >= E_CONFIG["maximum_holding_bars_15m"] * 15 * 60:
                    exit_reason = exit_reason or "maximum_holding_period"
            elif strategy == STRATEGY_F:
                signal = decisions[strategy][0]
                z_score = (signal.get("conditions") or {}).get("spread_z_score")
                if z_score is not None and abs(float(z_score)) <= F_CONFIG["exit_z"]:
                    exit_reason = exit_reason or "spread_reversion"
                elif z_score is not None and abs(float(z_score)) >= F_CONFIG["stop_z"]:
                    exit_reason = exit_reason or "spread_z_stop"
                if elapsed >= F_CONFIG["maximum_holding_bars"] * 15 * 60:
                    exit_reason = exit_reason or "maximum_holding_period"
            else:
                symbol = position["symbols"][0]
                signal = decision_map[strategy].get(symbol)
                z_score = (
                    (signal.get("conditions") or {}).get("move_z_score")
                    if signal
                    else None
                )
                if z_score is not None and abs(float(z_score)) <= G_CONFIG["exit_abs_z"]:
                    exit_reason = exit_reason or "move_reverted"
                if elapsed >= G_CONFIG["maximum_holding_bars_5m"] * 5 * 60:
                    exit_reason = exit_reason or "maximum_holding_period"

            if exit_reason:
                funding = self._funding_estimates(position, observed_at)
                portfolio.close_position(
                    position["position_id"],
                    exits=exits,
                    exit_reason=exit_reason,
                    funding_estimates=funding,
                )
                closed.add(strategy)
        return closed

    def _make_single_leg(
        self,
        *,
        strategy: str,
        symbol: str,
        direction: str,
        price: float,
        atr: float,
        spread_bps: float,
        stop_multiple: float,
        risk_fraction: float,
        maximum_notional_fraction: float,
    ) -> list[dict] | None:
        portfolio = self.portfolios[strategy]
        status = portfolio.status()
        stop_distance = float(atr) * float(stop_multiple)
        if not np.isfinite(stop_distance) or stop_distance <= 0:
            return None
        risk_budget = float(status["balance"]) * float(risk_fraction)
        quantity = min(
            risk_budget / stop_distance,
            float(status["balance"]) * float(maximum_notional_fraction) / price,
        )
        if quantity <= 0 or not np.isfinite(quantity):
            return None
        sign = 1 if direction == "LONG" else -1
        return [
            {
                "symbol": symbol,
                "side": direction,
                "quantity": quantity,
                "entry_price": price,
                "entry_notional": quantity * price,
                "entry_fee_rate": self._market_fee_rate(symbol),
                "entry_spread_bps": spread_bps,
                "slippage_bps_per_side": float(
                    self.config.get("paper_slippage_bps", 5.0)
                ),
                "stop_price": price - stop_distance if sign > 0 else price + stop_distance,
            }
        ]

    def _open_candidate(
        self,
        strategy: str,
        signal: dict,
        observed_at: str,
        btc_regime: str,
    ) -> tuple[bool, str]:
        conditions = signal.get("conditions") or {}
        if not signal.get("qualified") or not signal.get("direction"):
            return False, "not_qualified"
        quotes = signal["quote"]
        if strategy == STRATEGY_E:
            symbol = signal["symbols"][0]
            quote = quotes
            if not quote.get("available"):
                return False, "required market quote unavailable"
            atr = conditions.get("4h_atr")
            legs = self._make_single_leg(
                strategy=strategy,
                symbol=symbol,
                direction=signal["direction"],
                price=float(quote["mid"]),
                atr=float(atr) if atr is not None else 0.0,
                spread_bps=float(quote["spread_bps"]),
                stop_multiple=E_CONFIG["stop_atr_multiple"],
                risk_fraction=E_CONFIG["risk_fraction_per_trade"],
                maximum_notional_fraction=E_CONFIG[
                    "maximum_notional_fraction"
                ],
            )
            direction = signal["direction"]
        elif strategy == STRATEGY_G:
            symbol = signal["symbols"][0]
            quote = quotes
            atr = conditions.get("atr_5m")
            legs = self._make_single_leg(
                strategy=strategy,
                symbol=symbol,
                direction=signal["direction"],
                price=float(quote["mid"]),
                atr=float(atr) if atr is not None else 0.0,
                spread_bps=float(quote["spread_bps"]),
                stop_multiple=G_CONFIG["stop_atr_multiple"],
                risk_fraction=G_CONFIG["risk_fraction_per_trade"],
                maximum_notional_fraction=G_CONFIG[
                    "maximum_notional_fraction"
                ],
            )
            direction = signal["direction"]
        else:
            btc_quote, eth_quote = quotes["BTC/USDT:USDT"], quotes["ETH/USDT:USDT"]
            if not btc_quote.get("available") or not eth_quote.get("available"):
                return False, "both pair legs must have fresh quotes"
            beta = float(conditions["hedge_ratio_eth_on_btc_log_prices"])
            spread_sd = float(conditions["spread_std_log"])
            status = self.portfolios[strategy].status()
            risk_cash = float(status["balance"]) * F_CONFIG["risk_fraction_per_pair"]
            max_notional = (
                float(status["balance"])
                * F_CONFIG["maximum_total_notional_fraction"]
            )
            eth_notional = min(
                risk_cash / (1.5 * spread_sd),
                max_notional / (1.0 + beta),
            )
            btc_notional = beta * eth_notional
            eth_side, btc_side = (
                ("LONG", "SHORT")
                if signal["direction"] == "LONG_ETH_SHORT_BTC"
                else ("SHORT", "LONG")
            )
            legs = [
                {
                    "symbol": "ETH/USDT:USDT",
                    "side": eth_side,
                    "quantity": eth_notional / float(eth_quote["mid"]),
                    "entry_price": float(eth_quote["mid"]),
                    "entry_notional": eth_notional,
                    "entry_fee_rate": self._market_fee_rate("ETH/USDT:USDT"),
                    "entry_spread_bps": float(eth_quote["spread_bps"]),
                    "slippage_bps_per_side": float(
                        self.config.get("paper_slippage_bps", 5.0)
                    ),
                    "stop_price": None,
                },
                {
                    "symbol": "BTC/USDT:USDT",
                    "side": btc_side,
                    "quantity": btc_notional / float(btc_quote["mid"]),
                    "entry_price": float(btc_quote["mid"]),
                    "entry_notional": btc_notional,
                    "entry_fee_rate": self._market_fee_rate("BTC/USDT:USDT"),
                    "entry_spread_bps": float(btc_quote["spread_bps"]),
                    "slippage_bps_per_side": float(
                        self.config.get("paper_slippage_bps", 5.0)
                    ),
                    "stop_price": None,
                },
            ]
            direction = signal["direction"]
        if not legs:
            return False, "ATR-based position sizing returned no valid size"
        if not self._risk_enabled():
            return False, "paper engine is paused or stopping; research entry suppressed"
        total_notional = sum(float(leg["entry_notional"]) for leg in legs)
        stress = (
            total_notional * F_CONFIG["partial_execution_stress_bps_per_leg"] / 10_000.0
            if strategy == STRATEGY_F
            else None
        )
        return self.portfolios[strategy].open_position(
            direction=direction,
            symbols=signal["symbols"],
            legs=legs,
            entry_reason="; ".join(signal.get("reasons") or []),
            conditions=_as_json_safe(conditions),
            btc_regime=btc_regime,
            partial_execution_stress_estimate=stress,
        )

    def scan_once(self) -> dict:
        now = _utc_now()
        observed_at = now.isoformat()
        now_ms = int(now.timestamp() * 1000)
        try:
            tickers, prices15, candles5, contexts = self._build_scan_inputs(now_ms)
            errors = contexts.pop("_errors", {})
            decisions = self._evaluate(
                tickers, prices15, candles5, contexts, now_ms
            )
        except Exception as exc:
            message = f"{type(exc).__name__}: {exc}"
            for strategy, portfolio in self.portfolios.items():
                portfolio.record_signal(
                    observed_at=observed_at,
                    symbols=[],
                    direction=None,
                    qualified=False,
                    disposition="BLOCKED_DATA_UNAVAILABLE",
                    reasons=[message],
                    conditions={},
                )
                portfolio.record_scan(
                    observed_at=observed_at,
                    state="BLOCKED",
                    error=message,
                )
            return {"scan_at": observed_at, "error": message}

        closed = self._manage_positions(tickers, decisions, observed_at)
        risk_enabled = (
            self._risk_enabled() and not self.shutdown_when_flat.is_set()
        )
        outcomes = {}
        e_regime = self._btc_regime(
            next(
                (
                    item.get("conditions")
                    for item in decisions[STRATEGY_E]
                    if item["symbols"][0] == "BTC/USDT:USDT"
                ),
                None,
            )
        )
        for strategy, portfolio in self.portfolios.items():
            strategy_decisions = decisions[strategy]
            qualified = [item for item in strategy_decisions if item["qualified"]]
            if strategy == STRATEGY_E:
                qualified.sort(
                    key=lambda item: min(
                        float(item["conditions"].get("4h_trend_strength_atr") or 0),
                        float(item["conditions"].get("6h_trend_strength_atr") or 0),
                    ),
                    reverse=True,
                )
            elif strategy == STRATEGY_F:
                qualified.sort(
                    key=lambda item: abs(
                        float(item["conditions"].get("spread_z_score") or 0)
                    ),
                    reverse=True,
                )
            else:
                qualified.sort(
                    key=lambda item: abs(
                        float(item["conditions"].get("move_z_score") or 0)
                    ),
                    reverse=True,
                )

            opened = False
            for item in strategy_decisions:
                disposition = (
                    "OBSERVATION_ONLY"
                    if not item["qualified"]
                    else "QUALIFIED_NOT_OPENED"
                )
                if not risk_enabled and item["qualified"]:
                    disposition = "PAUSED_BY_PAPER_ENGINE"
                portfolio.record_signal(
                    observed_at=observed_at,
                    symbols=item["symbols"],
                    direction=item.get("direction"),
                    qualified=bool(item["qualified"]),
                    disposition=disposition,
                    reasons=list(item.get("reasons") or []),
                    conditions=_as_json_safe(item.get("conditions") or {}),
                )
            if qualified and strategy not in closed and risk_enabled:
                opened, reason = self._open_candidate(
                    strategy, qualified[0], observed_at, e_regime
                )
                if opened:
                    portfolio.record_signal(
                        observed_at=observed_at,
                        symbols=qualified[0]["symbols"],
                        direction=qualified[0]["direction"],
                        qualified=True,
                        disposition="OPENED_PAPER",
                        reasons=list(qualified[0].get("reasons") or []),
                        conditions=_as_json_safe(
                            qualified[0].get("conditions") or {}
                        ),
                    )
                elif reason not in {"not_qualified"}:
                    portfolio.record_signal(
                        observed_at=observed_at,
                        symbols=qualified[0]["symbols"],
                        direction=qualified[0]["direction"],
                        qualified=True,
                        disposition="RISK_OR_EXECUTION_BLOCKED",
                        reasons=[reason],
                        conditions=_as_json_safe(
                            qualified[0].get("conditions") or {}
                        ),
                    )
            status = (
                "PAUSED"
                if not risk_enabled
                else "BLOCKED"
                if errors and not any(item["qualified"] for item in strategy_decisions)
                else "RUNNING"
            )
            risk_allowed, risk_reason = portfolio.can_open()
            if not risk_allowed and not portfolio.position():
                status = "BLOCKED"
                if risk_reason:
                    errors[strategy] = risk_reason
            portfolio.record_scan(
                observed_at=observed_at,
                state=status,
                error="; ".join(
                    dict.fromkeys(str(value) for value in errors.values())
                ),
            )
            outcomes[strategy] = {
                "qualified": len(qualified),
                "opened": opened,
                "closed_this_scan": strategy in closed,
                "status": portfolio.status()["status"],
            }
        return {
            "scan_at": observed_at,
            "outcomes": outcomes,
            "data_errors": errors,
        }

    def has_open_positions(self) -> bool:
        return any(portfolio.position() for portfolio in self.portfolios.values())

    def request_shutdown_when_flat(self) -> None:
        self.shutdown_when_flat.set()
        if not self.has_open_positions():
            self.stop_event.set()

    def _worker_loop(self) -> None:
        interval = max(60.0, float(self.config.get("research_scan_interval_seconds", 300)))
        try:
            while not self.stop_event.is_set():
                if self.runtime and (
                    self.runtime.get_status() == "stopped"
                    or "scanning stopped"
                    in str(
                        self.runtime.dashboard_status().get(
                            "current_opportunity", ""
                        )
                    ).lower()
                ):
                    self.request_shutdown_when_flat()
                try:
                    result = self.scan_once()
                except Exception as exc:
                    observed_at = _utc_now().isoformat()
                    message = f"{type(exc).__name__}: {exc}"
                    print(
                        f"RESEARCH E/F/G SCAN FAILED: {message}",
                        flush=True,
                    )
                    for portfolio in self.portfolios.values():
                        portfolio.record_scan(
                            observed_at=observed_at,
                            state="BLOCKED",
                            error=message,
                        )
                else:
                    if result.get("error"):
                        print(
                            f"RESEARCH E/F/G SCAN BLOCKED: {result['error']}",
                            flush=True,
                        )
                    else:
                        print(
                            f"RESEARCH E/F/G SCAN {result['scan_at']} "
                            f"{result['outcomes']}",
                            flush=True,
                        )
                if (
                    self.shutdown_when_flat.is_set()
                    and not self.has_open_positions()
                ):
                    break
                self.stop_event.wait(interval)
        finally:
            for portfolio in self.portfolios.values():
                try:
                    portfolio.close()
                except Exception as exc:
                    print(
                        "RESEARCH E/F/G DATABASE CLOSE FAILED "
                        f"{type(exc).__name__}: {exc}",
                        flush=True,
                    )
            if self.lock_acquired:
                _release_research_lock()
                self.lock_acquired = False
            self.started = False

    def join(self, timeout: float = 5.0) -> None:
        if self.worker_thread:
            self.worker_thread.join(timeout=timeout)

    def close(self) -> None:
        self.request_shutdown_when_flat()
        self.join(timeout=5.0)
        if not self.started:
            for portfolio in self.portfolios.values():
                portfolio.close()
            if self.lock_acquired:
                _release_research_lock()
                self.lock_acquired = False


def run_research_engine() -> None:
    from .config import load_config
    from .exchange import ExchangeClient
    from .runtime_state import RuntimeState

    config = load_config()
    config["paper_trading"] = True
    config["live_trading_enabled"] = False
    exchange = ExchangeClient(
        config.get("exchange", "bingx"),
        timeout_ms=int(config.get("exchange_request_timeout_ms", 6000)),
        max_retries=int(config.get("exchange_max_retries", 3)),
        retry_base_seconds=float(config.get("exchange_retry_base_seconds", 0.5)),
        retry_max_seconds=float(config.get("exchange_retry_max_seconds", 3.0)),
    )
    suite = ResearchStrategySuite(
        config,
        exchange,
        runtime=RuntimeState(),
        acquire_singleton=True,
    )
    suite.start()
    try:
        while suite.started:
            time.sleep(1)
    except KeyboardInterrupt:
        suite.close()


if __name__ == "__main__":
    run_research_engine()
