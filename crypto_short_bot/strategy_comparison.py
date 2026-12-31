from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd


def _validate_funding_interval(
    rows: list[dict],
    since_ms: int,
    until_ms: int,
) -> tuple[list[dict] | None, list[int]]:
    """Dedupe funding rows and reject missing settlement intervals."""
    unique: dict[int, float] = {}
    conflicting_duplicate = False
    for row in rows:
        timestamp = int(row["timestamp"])
        rate = float(row["fundingRate"])
        if timestamp in unique and unique[timestamp] != rate:
            conflicting_duplicate = True
        unique[timestamp] = rate
    timestamps = sorted(
        timestamp
        for timestamp in unique
        if since_ms < timestamp <= until_ms
    )
    if conflicting_duplicate or len(timestamps) < 2:
        return None, timestamps
    gaps = sorted(set(
        b - a for a, b in zip(timestamps, timestamps[1:])
    ))
    if len(gaps) != 1 or gaps[0] <= 0:
        return None, timestamps
    interval_ms = gaps[0]
    expected = list(range(
        ((since_ms // interval_ms) + 1) * interval_ms,
        until_ms + 1,
        interval_ms,
    ))
    missing = [timestamp for timestamp in expected if timestamp not in unique]
    if missing:
        return None, missing
    return [
        {"timestamp": timestamp, "fundingRate": unique[timestamp]}
        for timestamp in timestamps
    ], []
from .indicators import ema, macd, rsi

from .bearish_continuation import btc_bearish_context, score_bearish_continuation
from .scanner import score_candidate
from .storage import data_path


STRATEGY_A = "TOP LOSERS"
STRATEGY_B = "BEARISH CONTINUATION"
VARIANT_A = "A: TOP LOSERS + TRAILING"
VARIANT_B = "B: TOP LOSERS + FIXED TP/SL"
VARIANT_C = "C: BEARISH CONTINUATION + TRAILING"
VARIANT_D = "D: BEARISH CONTINUATION + FIXED TP/SL"
VARIANTS = (VARIANT_A, VARIANT_B, VARIANT_C, VARIANT_D)
ENTRY_FILTERS = (
    "baseline",
    "relaxed_confirmation",
    "stronger_confirmation",
    "relative_liquidity_proxy",
    "cost_to_volatility",
)
RISK_REWARD_CONFIGS = (
    ("fixed_5_2.5", "Fixed TP +5% / SL -2.5%", "fixed", 5.0, 2.5),
    ("fixed_8_4", "Fixed TP +8% / SL -4%", "fixed", 8.0, 4.0),
    ("fixed_10_5", "Fixed TP +10% / SL -5%", "fixed", 10.0, 5.0),
    ("existing_fixed", "Existing fixed TP/SL 10% / 5%", "fixed", 10.0, 5.0),
    ("existing_trailing", "Existing trailing stop", "trailing", None, None),
)
FORWARD_HORIZONS = {"15m": 1, "30m": 2, "1h": 4, "4h": 16}
TIMEFRAME = "15m"
BAR_MS = 15 * 60 * 1000


@dataclass
class OpenTrade:
    symbol: str
    entry_at: int
    entry_price: float
    margin: float
    quantity: float
    entry_fee: float
    entry_slippage: float
    lowest_price: float
    trailing_active: bool = False
    trailing_stop: float | None = None
    exit_mode: str = "trailing"
    take_profit: float | None = None
    fixed_stop: float | None = None
    entry_score: float = 0.0
    signal_close: float = 0.0
    max_favorable_roi_pct: float = 0.0
    max_adverse_roi_pct: float = 0.0


class BingXHistoryStore:
    def __init__(self, path: str | Path | None = None):
        path = path or data_path("crypto_short_bot.db")
        self.connection = sqlite3.connect(str(path), timeout=30)
        self.connection.execute("PRAGMA busy_timeout=30000")
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS historical_ohlcv "
            "(symbol TEXT NOT NULL, timeframe TEXT NOT NULL, timestamp INTEGER NOT NULL, "
            "open REAL NOT NULL, high REAL NOT NULL, low REAL NOT NULL, "
            "close REAL NOT NULL, volume REAL NOT NULL, "
            "PRIMARY KEY(symbol, timeframe, timestamp))"
        )
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS strategy_backtest_runs "
            "(id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL, "
            "report_json TEXT NOT NULL)"
        )
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS direction_research_runs "
            "(id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL, "
            "report_json TEXT NOT NULL)"
        )
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS entry_filter_research_runs "
            "(id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL, "
            "report_json TEXT NOT NULL)"
        )
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS signal_predictive_research_runs "
            "(id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL, "
            "report_json TEXT NOT NULL)"
        )
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS risk_reward_research_runs "
            "(id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL, "
            "report_json TEXT NOT NULL)"
        )
        self.connection.commit()

    def save_candles(self, symbol: str, candles: list[list]) -> None:
        with self.connection:
            self.connection.executemany(
                "INSERT OR REPLACE INTO historical_ohlcv "
                "(symbol,timeframe,timestamp,open,high,low,close,volume) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (symbol, TIMEFRAME, int(row[0]), *map(float, row[1:6]))
                    for row in candles
                ],
            )

    def candles(self, symbol: str, since: int, until: int) -> list[list]:
        return [
            [int(row[0]), *map(float, row[1:])]
            for row in self.connection.execute(
                "SELECT timestamp,open,high,low,close,volume "
                "FROM historical_ohlcv WHERE symbol=? AND timeframe=? "
                "AND timestamp>=? AND timestamp<? ORDER BY timestamp",
                (symbol, TIMEFRAME, since, until),
            )
        ]

    def save_report(self, report: dict) -> None:
        with self.connection:
            self.connection.execute(
                "INSERT INTO strategy_backtest_runs(created_at,report_json) VALUES (?,?)",
                (
                    datetime.now(timezone.utc).isoformat(),
                    json.dumps(report, sort_keys=True),
                ),
            )

    def latest_report(self) -> dict | None:
        row = self.connection.execute(
            "SELECT report_json FROM strategy_backtest_runs ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return json.loads(row[0]) if row else None

    def save_direction_report(self, report: dict) -> None:
        with self.connection:
            self.connection.execute(
                "INSERT INTO direction_research_runs(created_at,report_json) "
                "VALUES (?,?)",
                (
                    datetime.now(timezone.utc).isoformat(),
                    json.dumps(report, sort_keys=True),
                ),
            )

    def latest_direction_report(self) -> dict | None:
        row = self.connection.execute(
            "SELECT report_json FROM direction_research_runs "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return json.loads(row[0]) if row else None

    def save_entry_filter_report(self, report: dict) -> None:
        with self.connection:
            self.connection.execute(
                "INSERT INTO entry_filter_research_runs(created_at,report_json) "
                "VALUES (?,?)",
                (
                    datetime.now(timezone.utc).isoformat(),
                    json.dumps(report, sort_keys=True),
                ),
            )

    def latest_entry_filter_report(self) -> dict | None:
        row = self.connection.execute(
            "SELECT report_json FROM entry_filter_research_runs "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return json.loads(row[0]) if row else None

    def save_risk_reward_report(self, report: dict) -> None:
        with self.connection:
            self.connection.execute(
                "INSERT INTO risk_reward_research_runs(created_at,report_json) "
                "VALUES (?,?)",
                (
                    datetime.now(timezone.utc).isoformat(),
                    json.dumps(report, sort_keys=True),
                ),
            )

    def latest_risk_reward_report(self) -> dict | None:
        row = self.connection.execute(
            "SELECT report_json FROM risk_reward_research_runs "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return json.loads(row[0]) if row else None

    def save_predictive_report(self, report: dict) -> None:
        with self.connection:
            self.connection.execute(
                "INSERT INTO signal_predictive_research_runs(created_at,report_json) "
                "VALUES (?,?)",
                (
                    datetime.now(timezone.utc).isoformat(),
                    json.dumps(report, sort_keys=True),
                ),
            )

    def latest_predictive_report(self) -> dict | None:
        row = self.connection.execute(
            "SELECT report_json FROM signal_predictive_research_runs "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return json.loads(row[0]) if row else None


def _utc_ms(value: datetime) -> int:
    return int(value.timestamp() * 1000)


def _is_complete(candle_timestamp: int, now_ms: int) -> bool:
    return candle_timestamp + BAR_MS <= now_ms


def _market_universe(exchange, tickers: dict, limit: int) -> list[str]:
    markets = exchange.markets
    candidates = []
    for symbol, market in markets.items():
        if not (
            market.get("swap")
            and market.get("active")
            and market.get("linear")
            and market.get("quote") == "USDT"
        ):
            continue
        base = market.get("base")
        spot_symbol = f"{base}/USDT"
        spot_market = markets.get(spot_symbol)
        if not base or not spot_market or not spot_market.get("spot"):
            continue
        ticker = tickers.get(symbol) or {}
        quote_volume = ticker.get("quoteVolume")
        bid, ask = ticker.get("bid"), ticker.get("ask")
        if quote_volume is None or float(quote_volume) <= 0 or not bid or not ask:
            continue
        mid = (float(bid) + float(ask)) / 2.0
        if mid <= 0:
            continue
        spread_bps = (float(ask) - float(bid)) / mid * 10_000.0
        if spread_bps > 20.0:
            continue
        candidates.append((float(quote_volume), symbol))
    candidates.sort(reverse=True)
    return [symbol for _, symbol in candidates[:limit]]


def fetch_bingx_history(
    exchange_client,
    store: BingXHistoryStore,
    *,
    days: int = 45,
    universe_size: int = 12,
) -> dict:
    exchange = exchange_client.exchange
    tickers = exchange_client.fetch_tickers()
    universe = _market_universe(exchange, tickers, universe_size)
    if "BTC/USDT:USDT" not in universe and "BTC/USDT:USDT" in exchange.markets:
        universe.insert(0, "BTC/USDT:USDT")
    now = datetime.now(timezone.utc)
    now_ms = _utc_ms(now)
    since_ms = _utc_ms(now - timedelta(days=days))
    data: dict[str, list[list]] = {}
    errors: dict[str, str] = {}
    max_pages = (days * 24 * 60 // 15 + 999) // 1000 + 2
    for symbol in universe:
        cached = store.candles(symbol, since_ms, now_ms)
        if (
            len(cached) >= 60
            and cached[0][0] <= since_ms + BAR_MS
            and cached[-1][0] + 2 * BAR_MS >= now_ms
        ):
            data[symbol] = cached
            continue
        rows: dict[int, list] = {}
        cursor = since_ms
        try:
            for _ in range(max_pages):
                page = exchange.fetch_ohlcv(
                    symbol,
                    TIMEFRAME,
                    since=cursor,
                    limit=1000,
                )
                if not page:
                    break
                for candle in page:
                    timestamp = int(candle[0])
                    if since_ms <= timestamp < now_ms and _is_complete(timestamp, now_ms):
                        rows[timestamp] = candle
                next_cursor = int(page[-1][0]) + BAR_MS
                if next_cursor <= cursor or next_cursor >= now_ms:
                    break
                cursor = next_cursor
                if len(page) < 1000:
                    break
            candles = [rows[key] for key in sorted(rows)]
            if len(candles) < 60:
                errors[symbol] = f"only {len(candles)} complete candles available"
                continue
            store.save_candles(symbol, candles)
            data[symbol] = candles
        except Exception as exc:
            errors[symbol] = f"{type(exc).__name__}: {exc}"
    return {
        "universe": universe,
        "data": data,
        "errors": errors,
        "requested_since": datetime.fromtimestamp(
            since_ms / 1000, timezone.utc
        ).isoformat(),
        "requested_until": now.isoformat(),
        "timeframe": TIMEFRAME,
    }


def fetch_cached_bingx_history(
    store: BingXHistoryStore,
    *,
    days: int = 45,
) -> dict:
    """Load only previously stored exchange candles; never synthesizes missing bars."""
    now = datetime.now(timezone.utc)
    now_ms = _utc_ms(now)
    since_ms = _utc_ms(now - timedelta(days=days))
    symbols = [
        row[0]
        for row in store.connection.execute(
            "SELECT DISTINCT symbol FROM historical_ohlcv "
            "WHERE timeframe=? ORDER BY symbol",
            (TIMEFRAME,),
        ).fetchall()
    ]
    data = {}
    errors = {}
    for symbol in symbols:
        rows = store.candles(symbol, since_ms, now_ms)
        complete = [
            row for row in rows
            if _is_complete(int(row[0]), now_ms)
        ]
        if len(complete) >= 60:
            data[symbol] = complete
        else:
            errors[symbol] = f"only {len(complete)} cached complete candles available"
    return {
        "universe": symbols,
        "data": data,
        "errors": errors,
        "requested_since": datetime.fromtimestamp(
            since_ms / 1000, timezone.utc
        ).isoformat(),
        "requested_until": now.isoformat(),
        "timeframe": TIMEFRAME,
    }


def _spread_bps(ticker: dict | None) -> float | None:
    if not ticker or not ticker.get("bid") or not ticker.get("ask"):
        return None
    bid, ask = float(ticker["bid"]), float(ticker["ask"])
    mid = (bid + ask) / 2
    return (ask - bid) / mid * 10_000 if mid > 0 else None


def _signals_for_bar(
    strategy: str,
    symbol: str,
    histories: dict[str, list[list]],
    index: dict[str, int],
    weights: dict,
    tickers: dict[str, dict] | None = None,
) -> tuple[float, dict] | None:
    candles = histories[symbol][: index[symbol] + 1]
    if len(candles) < 60:
        return None
    current_time = candles[-1][0]
    change = 0.0
    if len(candles) > 96:
        change = (candles[-1][4] / candles[-97][4] - 1.0) * 100.0
    if strategy == STRATEGY_A:
        candidate = score_candidate(symbol, change, candles[-100:], weights)
    else:
        btc_index = index.get("BTC/USDT:USDT")
        btc_candles = (
            histories["BTC/USDT:USDT"][: btc_index + 1]
            if btc_index is not None
            else []
        )
        bitcoin_bearish = btc_bearish_context(btc_candles)
        spread = _spread_bps((tickers or {}).get(symbol))
        candidate = score_bearish_continuation(
            symbol,
            change,
            candles[-100:],
            weights,
            bitcoin_bearish=bitcoin_bearish,
            spread_bps=0.0 if tickers is None else spread,
        )
    return candidate.score, {
        "timestamp": current_time,
        "signals": {
            "trend": candidate.trend_score,
            "pullback": candidate.pullback_score,
            "price_action": candidate.price_action_score,
            "macd": candidate.macd_score,
            "rsi": candidate.rsi_score,
            "volume": candidate.volume_score,
        },
        "reasons": list(candidate.rejection_reasons),
        "change_24h_pct": change,
    }


def _prepare_backtest_signals(
    histories: dict[str, list[list]],
    weights: dict,
) -> dict[str, dict[str, list[dict]]]:
    """Calculate indicator series once, then build each candle's historical signal."""
    frames = {}
    bitcoin_context = {}
    for symbol, candles in histories.items():
        frame = pd.DataFrame(
            candles,
            columns=["timestamp", "open", "high", "low", "close", "volume"],
        )
        for column in ("open", "high", "low", "close", "volume"):
            frame[column] = frame[column].astype(float)
        close = frame["close"]
        macd_line, macd_signal, macd_histogram = macd(close)
        frames[symbol] = {
            "frame": frame,
            "close": close.to_numpy(),
            "open": frame["open"].to_numpy(),
            "high": frame["high"].to_numpy(),
            "low": frame["low"].to_numpy(),
            "volume": frame["volume"].to_numpy(),
            "ema9": ema(close, 9).to_numpy(),
            "ema21": ema(close, 21).to_numpy(),
            "ema50": ema(close, 50).to_numpy(),
            "rsi": rsi(close, 14).to_numpy(),
            "macd": macd_line.to_numpy(),
            "macd_signal": macd_signal.to_numpy(),
            "macd_histogram": macd_histogram.to_numpy(),
        }
        close_values = frames[symbol]["close"]
        volume_values = frames[symbol]["volume"]
        history_volatility = np.full(len(close_values), np.nan)
        history_volume = np.full(len(close_values), np.nan)
        history_turnover_proxy = np.full(len(close_values), np.nan)
        for idx in range(20, len(close_values)):
            recent_closes = close_values[idx - 12:idx + 1]
            if np.all(recent_closes > 0):
                returns = np.diff(np.log(recent_closes))
                history_volatility[idx] = (
                    float(np.std(returns) * np.sqrt(12) * 100.0)
                )
            prior_volume = volume_values[idx - 20:idx]
            history_volume[idx] = float(np.median(prior_volume))
            history_turnover_proxy[idx] = (
                history_volume[idx] * close_values[idx]
            )
        frames[symbol]["realized_volatility_3h_pct"] = history_volatility
        frames[symbol]["rolling_median_volume"] = history_volume
        frames[symbol]["rolling_median_turnover_proxy"] = history_turnover_proxy
    btc = frames.get("BTC/USDT:USDT")
    if btc:
        for idx in range(len(btc["close"])):
            bitcoin_context[idx] = bool(
                idx >= 59
                and btc["close"][idx] < btc["ema21"][idx] < btc["ema50"][idx]
                and btc["macd_histogram"][idx] < 0
            )

    prepared = {STRATEGY_A: {}, STRATEGY_B: {}}
    for symbol, values in frames.items():
        a_rows = []
        b_rows = []
        count = len(values["close"])
        for idx in range(count):
            change = (
                (values["close"][idx] / values["close"][idx - 96] - 1.0) * 100.0
                if idx >= 96 and values["close"][idx - 96] > 0 else 0.0
            )
            a_score = 0.0
            b_score = 0.0
            a_reasons = []
            b_reasons = []
            if idx < 59:
                a_reasons.append("insufficient candle history")
                b_reasons.append("insufficient completed candle history")
            else:
                close = values["close"]
                opening = values["open"]
                high = values["high"]
                low = values["low"]
                volume = values["volume"]
                ema9 = values["ema9"]
                ema21 = values["ema21"]
                ema50 = values["ema50"]
                rsi_value = values["rsi"][idx]
                hist = values["macd_histogram"]

                bearish_ema = float(ema9[idx] < ema21[idx] < ema50[idx])
                below_emas = close[idx] < ema21[idx] and close[idx] < ema50[idx]
                a_trend = weights["trend"] * (
                    0.55 * bearish_ema + 0.45 * float(below_emas)
                )
                recovering = float(close[idx] > close[idx - 2])
                near_pullback = float(
                    abs(close[idx] - ema9[idx]) / close[idx] < 0.01
                )
                lower_high = float(
                    high[idx] < max(high[idx - 11:idx + 1])
                )
                a_pullback = weights["pullback"] * (
                    0.45 * recovering + 0.35 * near_pullback + 0.20 * lower_high
                )
                bearish_candle = close[idx] < opening[idx]
                lower_low = low[idx] < min(low[idx - 5:idx])
                a_price = weights["price_action"] * (
                    0.55 * float(bearish_candle) + 0.45 * float(lower_low)
                )
                macd_bearish = values["macd"][idx] < values["macd_signal"][idx]
                histogram_falling = hist[idx] < hist[idx - 1]
                a_macd = weights["macd"] * (
                    0.65 * float(macd_bearish) + 0.35 * float(histogram_falling)
                )
                rsi_confirmed = bool(
                    np.isfinite(rsi_value)
                    and (
                        35 <= rsi_value <= 55
                        or (rsi_value < values["rsi"][idx - 1] and rsi_value < 65)
                    )
                )
                a_rsi = weights["rsi"] * float(rsi_confirmed)
                recent_volume = float(np.mean(volume[idx - 4:idx + 1]))
                prior_volume = float(np.mean(volume[idx - 19:idx - 4]))
                a_volume = weights["volume"] * float(recent_volume > prior_volume)
                a_score = (
                    a_trend + a_pullback + a_price + a_macd + a_rsi + a_volume
                )
                if change >= 0:
                    a_reasons.append("positive 24-hour change")
                if np.isfinite(rsi_value) and rsi_value < 25:
                    a_reasons.append("extremely oversold without valid pullback")

                recent_highs = high[idx - 7:idx + 1]
                recent_lows = low[idx - 7:idx + 1]
                structure = bool(
                    recent_highs[-1] < np.max(recent_highs[:4])
                    and np.mean(recent_highs[-4:]) < np.mean(recent_highs[:4])
                    and recent_lows[-1] < np.min(recent_lows[:4])
                    and np.mean(recent_lows[-4:]) < np.mean(recent_lows[:4])
                )
                ema_aligned = bool(
                    ema9[idx] < ema21[idx] < ema50[idx]
                    and close[idx] < ema21[idx]
                )
                macd_negative = bool(
                    values["macd"][idx] < values["macd_signal"][idx]
                    and hist[idx] < 0
                    and hist[idx] <= hist[idx - 1]
                )
                prior_slice = slice(idx - 5, idx)
                recent_pullback = bool(
                    np.any(close[prior_slice] > opening[prior_slice])
                    and np.max(high[prior_slice])
                    >= np.min(ema9[prior_slice]) * 0.995
                )
                failed_recovery = bool(
                    recent_pullback
                    and close[idx] < opening[idx]
                    and close[idx] < low[idx - 1]
                    and close[idx] < ema9[idx]
                )
                bear_candles = close[idx - 4:idx + 1] < opening[idx - 4:idx + 1]
                sell_volume = float(np.sum(volume[idx - 4:idx + 1][bear_candles]))
                buy_volume = float(np.sum(volume[idx - 4:idx + 1][~bear_candles]))
                median_volume = float(np.median(volume[idx - 20:idx]))
                relative_volume = (
                    float(volume[idx] / median_volume) if median_volume > 0 else 0.0
                )
                volume_confirmed = relative_volume >= 1.1 and sell_volume > buy_volume
                rsi_confirmed_b = bool(
                    np.isfinite(rsi_value)
                    and 32 <= rsi_value <= 65
                    and rsi_value < values["rsi"][idx - 1]
                )
                breakdown = close[idx] < np.min(low[idx - 5:idx])
                b_score = (
                    weights["trend"] * float(ema_aligned and structure)
                    + weights["pullback"] * float(failed_recovery)
                    + weights["price_action"] * float(breakdown)
                    + weights["macd"] * float(macd_negative)
                    + weights["rsi"] * float(rsi_confirmed_b)
                    + weights["volume"] * float(volume_confirmed)
                )
                if not ema_aligned:
                    b_reasons.append("bearish EMA alignment not confirmed")
                if not structure:
                    b_reasons.append("lower-high/lower-low structure not confirmed")
                if not macd_negative:
                    b_reasons.append("negative MACD momentum not confirmed")
                if not failed_recovery:
                    b_reasons.append("failed bullish pullback not confirmed")
                if not breakdown:
                    b_reasons.append("breakdown confirmation missing")
                if not volume_confirmed:
                    b_reasons.append("selling pressure or relative volume too weak")
                if not rsi_confirmed_b:
                    b_reasons.append("RSI is contradictory or exhausted")
                if not bitcoin_context.get(idx, False):
                    b_reasons.append("Bitcoin market context is not bearish")

            a_rows.append(
                {
                    "score": float(a_score),
                    "change": float(change),
                    "reasons": a_reasons,
                    "realized_volatility_3h_pct": float(
                        values["realized_volatility_3h_pct"][idx]
                    ),
                    "rolling_median_volume": float(
                        values["rolling_median_volume"][idx]
                    ),
                    "rolling_median_turnover_proxy": float(
                        values["rolling_median_turnover_proxy"][idx]
                    ),
                }
            )
            b_rows.append(
                {
                    "score": float(b_score),
                    "change": float(change),
                    "reasons": b_reasons,
                    "realized_volatility_3h_pct": float(
                        values["realized_volatility_3h_pct"][idx]
                    ),
                    "rolling_median_volume": float(
                        values["rolling_median_volume"][idx]
                    ),
                    "rolling_median_turnover_proxy": float(
                        values["rolling_median_turnover_proxy"][idx]
                    ),
                }
            )
        prepared[STRATEGY_A][symbol] = a_rows
        prepared[STRATEGY_B][symbol] = b_rows
    return prepared


def _entry_filter_rejection(
    entry_filter: str,
    detail: dict,
    symbol: str,
    liquidity_thresholds: dict[str, float],
    *,
    fee_rate: float,
    slippage_bps: float,
) -> str | None:
    if entry_filter == "baseline":
        return None
    if entry_filter == "relaxed_confirmation":
        if float(detail["score"]) < 65.0:
            return "score_below_training_selected_65"
        return None
    if entry_filter == "stronger_confirmation":
        if float(detail["score"]) < float(detail.get("minimum_score", 75.0)) + 10.0:
            return "score_below_original_threshold_plus_10"
        return None
    if entry_filter == "relative_liquidity_proxy":
        threshold = liquidity_thresholds.get(symbol)
        volume = detail.get("rolling_median_volume")
        if threshold is None or volume is None or not np.isfinite(volume):
            return "training_liquidity_baseline_unavailable"
        if float(volume) < threshold:
            return "below_training_25th_percentile_volume"
        return None
    if entry_filter == "cost_to_volatility":
        volatility_pct = detail.get("realized_volatility_3h_pct")
        if volatility_pct is None or not np.isfinite(volatility_pct) or volatility_pct <= 0:
            return "historical_volatility_unavailable"
        round_trip_cost_bps = 2.0 * fee_rate * 10_000.0 + 2.0 * slippage_bps
        volatility_bps = float(volatility_pct) * 100.0
        if round_trip_cost_bps / volatility_bps > 0.25:
            return "estimated_cost_exceeds_25_percent_of_3h_volatility"
        return None
    raise ValueError(f"Unknown historical entry filter: {entry_filter}")


def _training_liquidity_thresholds(
    histories: dict[str, list[list]],
    timestamps: list[int],
    prepared: dict[str, dict[str, list[dict]]],
    config: dict,
    train_end: int,
) -> tuple[dict[str, float], dict[str, int]]:
    timestamp_indices = {int(timestamp): index for index, timestamp in enumerate(timestamps)}
    volumes: dict[str, list[float]] = {}
    minimum_score = float(config["minimum_entry_score"])
    for timestamp in timestamps[60:train_end]:
        idx = timestamp_indices[int(timestamp)]
        candidates = [
            (
                prepared[STRATEGY_A][symbol][idx]["change"],
                prepared[STRATEGY_A][symbol][idx]["score"],
                symbol,
                prepared[STRATEGY_A][symbol][idx],
            )
            for symbol in histories
        ]
        candidates.sort(key=lambda row: row[0])
        for change, score, symbol, detail in candidates[:10]:
            volume = detail.get("rolling_median_volume")
            if (
                change < 0
                and score >= minimum_score
                and not detail["reasons"]
                and volume is not None
                and np.isfinite(volume)
            ):
                volumes.setdefault(symbol, []).append(float(volume))
    thresholds = {
        symbol: float(np.percentile(values, 25))
        for symbol, values in volumes.items()
        if values
    }
    return thresholds, {symbol: len(values) for symbol, values in volumes.items()}


def _trade_cost_analysis(metrics: dict) -> dict:
    trades = metrics["trades"]

    def summarize(rows: list[dict]) -> dict:
        known_costs = [float(row.get("known_expenses_ex_funding", 0.0)) for row in rows]
        gross = [float(row.get("gross_pnl", 0.0)) for row in rows]
        net = [float(row.get("net_pnl", 0.0)) for row in rows]
        return {
            "trades": len(rows),
            "winning_trades": sum(value > 0 for value in net),
            "losing_trades": sum(value < 0 for value in net),
            "average_entry_score": (
                float(np.mean([row.get("entry_score", 0.0) for row in rows]))
                if rows else None
            ),
            "average_gross_pnl": float(np.mean(gross)) if rows else None,
            "average_reported_net_pnl": (
                float(np.mean(net)) if rows else None
            ),
            "known_fees_and_slippage": float(sum(known_costs)),
            "average_known_cost_per_trade": (
                float(np.mean(known_costs)) if rows else None
            ),
            "average_cost_to_absolute_gross_pnl_pct": (
                float(np.mean([
                    cost / abs(float(row["gross_pnl"])) * 100.0
                    for row, cost in zip(rows, known_costs)
                    if float(row.get("gross_pnl", 0.0)) != 0
                ]))
                if any(float(row.get("gross_pnl", 0.0)) != 0 for row in rows)
                else None
            ),
            "average_holding_hours": (
                float(np.mean([row["holding_hours"] for row in rows]))
                if rows else None
            ),
            "average_favorable_excursion_pct": (
                float(np.mean([row.get("max_favorable_roi_pct", 0.0) for row in rows]))
                if rows else None
            ),
            "average_adverse_excursion_pct": (
                float(np.mean([row.get("max_adverse_roi_pct", 0.0) for row in rows]))
                if rows else None
            ),
        }

    score_groups = {
        "75-79.99": [
            row for row in trades if 75 <= float(row.get("entry_score", 0)) < 80
        ],
        "80-84.99": [
            row for row in trades if 80 <= float(row.get("entry_score", 0)) < 85
        ],
        "85_plus": [
            row for row in trades if float(row.get("entry_score", 0)) >= 85
        ],
    }
    exit_reasons = sorted({str(row.get("exit_reason", "unknown")) for row in trades})
    return {
        "outcomes": {
            "profitable_net_trades": summarize([
                row for row in trades if float(row.get("net_pnl", 0.0)) > 0
            ]),
            "losing_net_trades": summarize([
                row for row in trades if float(row.get("net_pnl", 0.0)) < 0
            ]),
            "flat_net_trades": summarize([
                row for row in trades if float(row.get("net_pnl", 0.0)) == 0
            ]),
        },
        "by_entry_score": {
            label: summarize(rows) for label, rows in score_groups.items()
        },
        "by_exit_reason": {
            reason: summarize([
                row for row in trades if row.get("exit_reason") == reason
            ])
            for reason in exit_reasons
        },
        "individual_trades": [
            {
                key: row.get(key)
                for key in (
                    "symbol", "entry_at", "exit_at", "entry_score", "entry_price",
                    "exit_price", "exit_reason", "holding_hours", "gross_pnl",
                    "entry_fee", "exit_fee", "entry_slippage", "exit_slippage",
                    "known_expenses_ex_funding", "funding_paid", "estimated_expenses",
                    "net_pnl", "max_favorable_roi_pct", "max_adverse_roi_pct",
                )
            }
            for row in trades
        ],
    }


def _research_metrics_summary(metrics: dict) -> dict:
    return {
        key: metrics[key]
        for key in (
            "completed_trades", "winning_trades", "losing_trades", "win_rate_pct",
            "gross_pnl", "net_pnl", "profit_factor", "maximum_drawdown_pct",
            "average_trade_return_pct", "average_holding_hours",
            "known_expenses_ex_funding", "estimated_expenses",
            "funding_data_complete", "eligible_signals", "accepted_signals",
            "rejected_signals", "entries_opened",
        )
    }


def _risk_reward_period_summary(metrics: dict) -> dict:
    trades = list(metrics.get("trades", []))
    wins = [float(trade["net_pnl"]) for trade in trades if float(trade["net_pnl"]) > 0]
    losses = [float(trade["net_pnl"]) for trade in trades if float(trade["net_pnl"]) < 0]
    result = _research_metrics_summary(metrics)
    result.update({
        "average_winning_trade": float(sum(wins) / len(wins)) if wins else None,
        "average_losing_trade": float(sum(losses) / len(losses)) if losses else None,
        "largest_winning_trade": float(max(wins)) if wins else None,
        "largest_losing_trade": float(min(losses)) if losses else None,
    })
    return result


def _simulate(
    strategy: str,
    histories: dict[str, list[list]],
    timestamps: list[int],
    start_index: int,
    end_index: int,
    config: dict,
    funding: dict[str, list[dict]],
    prepared: dict[str, dict[str, list[dict]]],
    *,
    fee_rate: float,
    slippage_bps: float,
    entry_filter: str = "baseline",
    liquidity_thresholds: dict[str, float] | None = None,
    exit_mode_override: str | None = None,
    fixed_tp_fraction_override: float | None = None,
    fixed_sl_fraction_override: float | None = None,
) -> dict:
    signal_family = (
        STRATEGY_A if strategy in {VARIANT_A, VARIANT_B} else STRATEGY_B
    )
    exit_mode = (
        exit_mode_override
        if exit_mode_override is not None
        else ("fixed" if strategy in {VARIANT_B, VARIANT_D} else "trailing")
    )
    starting_capital = float(config["starting_active_capital"])
    active_capital = starting_capital
    saved_profits = float(config.get("saved_profits", 0.0))
    max_capital = float(config["maximum_active_capital"])
    leverage = float(config["leverage"])
    daily_limit = starting_capital * float(config["daily_loss_limit_pct"]) / 100.0
    activation_fraction = float(config["trailing_activation_gross_roi_pct"]) / (
        100.0 * leverage
    )
    emergency_fraction = float(config["emergency_stop_gross_roi_pct"]) / (
        100.0 * leverage
    )
    trailing_distance = float(config["trailing_distance_pct"]) / 100.0
    pause_seconds = int(config["losing_streak_pause_seconds"])
    max_positions = max(1, int(config.get("forward_max_positions", 10)))
    per_position_margin_pct = float(
        config.get("forward_max_position_margin_pct", 8.0)
    ) / 100.0
    portfolio_margin_pct = float(
        config.get("forward_max_portfolio_margin_pct", 80.0)
    ) / 100.0
    correlated_margin_pct = float(
        config.get("forward_max_correlated_margin_pct", 40.0)
    ) / 100.0
    correlation_threshold = float(
        config.get("forward_correlation_threshold", 0.80)
    )
    fixed_tp_fraction = (
        float(fixed_tp_fraction_override)
        if fixed_tp_fraction_override is not None
        else float(config.get("paper_fixed_take_profit_gross_roi_pct", 10.0))
    ) / (100.0 * leverage)
    fixed_sl_fraction = (
        float(fixed_sl_fraction_override)
        if fixed_sl_fraction_override is not None
        else float(config.get("paper_fixed_stop_loss_gross_roi_pct", 5.0))
    ) / (100.0 * leverage)
    positions: list[OpenTrade] = []
    trades: list[dict] = []
    daily_pnl: dict[str, float] = {}
    peak_equity = starting_capital
    max_drawdown = 0.0
    consecutive_losses = 0
    max_consecutive_losses = 0
    paused_until = 0
    eligible_signal_count = 0
    accepted_signal_count = 0
    rejected_signal_count = 0
    entries_opened = 0
    rejection_reasons: dict[str, int] = {}
    bars = {
        symbol: {int(row[0]): row for row in rows}
        for symbol, rows in histories.items()
    }
    timestamp_indices = {int(timestamp): index for index, timestamp in enumerate(timestamps)}
    cooldown_days: set[str] = set()

    def close_trade(
        position: OpenTrade,
        exit_price: float,
        exit_time: int,
        reason: str,
    ) -> None:
        nonlocal active_capital, saved_profits
        nonlocal consecutive_losses, max_consecutive_losses, paused_until
        nonlocal peak_equity, max_drawdown
        notional_entry = position.quantity * position.entry_price
        notional_exit = position.quantity * exit_price
        gross = position.quantity * (position.entry_price - exit_price)
        exit_fee = notional_exit * fee_rate
        exit_slippage = notional_exit * slippage_bps / 10_000.0
        funding_paid = 0.0
        funding_complete = True
        rate_rows = funding.get(position.symbol)
        if rate_rows is None:
            funding_complete = False
        else:
            for item in rate_rows:
                if position.entry_at < int(item["timestamp"]) <= exit_time:
                    # Positive exchange funding is received by a short.
                    event_timestamp = int(item["timestamp"])
                    event_bar = bars[position.symbol].get(event_timestamp)
                    funding_notional = (
                        position.quantity * float(event_bar[4])
                        if event_bar
                        else notional_entry
                    )
                    funding_paid -= funding_notional * float(item["fundingRate"])
        net = (
            gross
            - position.entry_fee
            - exit_fee
            - position.entry_slippage
            - exit_slippage
            - funding_paid
        )
        entry_dt = datetime.fromtimestamp(position.entry_at / 1000, timezone.utc)
        exit_dt = datetime.fromtimestamp(exit_time / 1000, timezone.utc)
        hold_hours = max(0.0, (exit_time - position.entry_at) / 3_600_000.0)
        margin = position.margin
        entry_gap_bps = (
            (position.entry_price / position.signal_close - 1.0) * 10_000.0
            if position.signal_close > 0 else None
        )
        trade = {
            "symbol": position.symbol,
            "entry_at": entry_dt.isoformat(),
            "exit_at": exit_dt.isoformat(),
            "entry_price": position.entry_price,
            "signal_close": position.signal_close,
            "entry_gap_bps": entry_gap_bps,
            "entry_score": position.entry_score,
            "exit_price": exit_price,
            "margin": margin,
            "leverage": leverage,
            "gross_pnl": gross,
            "entry_fee": position.entry_fee,
            "exit_fee": exit_fee,
            "entry_slippage": position.entry_slippage,
            "exit_slippage": exit_slippage,
            "slippage": position.entry_slippage + exit_slippage,
            "known_expenses_ex_funding": (
                position.entry_fee + exit_fee + position.entry_slippage
                + exit_slippage
            ),
            "funding_paid": funding_paid if funding_complete else None,
            "estimated_expenses": (
                position.entry_fee + exit_fee + position.entry_slippage
                + exit_slippage + funding_paid
                if funding_complete else None
            ),
            "net_pnl": net,
            "net_return_pct": net / margin * 100.0,
            "exit_reason": reason,
            "exit_mode": position.exit_mode,
            "holding_hours": hold_hours,
            "max_favorable_roi_pct": position.max_favorable_roi_pct,
            "max_adverse_roi_pct": position.max_adverse_roi_pct,
        }
        trades.append(trade)
        day = exit_dt.date().isoformat()
        daily_pnl[day] = daily_pnl.get(day, 0.0) + net
        if net < 0:
            active_capital = max(0.0, active_capital + net)
            consecutive_losses += 1
            max_consecutive_losses = max(max_consecutive_losses, consecutive_losses)
            if consecutive_losses >= 3:
                paused_until = exit_time + pause_seconds * 1000
                consecutive_losses = 0
        else:
            reinvested = net * 0.5
            active_capital = min(max_capital, active_capital + reinvested)
            saved_profits += net - reinvested
            consecutive_losses = 0
        positions.remove(position)

    def returns_until(symbol: str, timestamp: int, window: int = 64) -> dict[int, float]:
        rows = histories.get(symbol, [])
        current_index = timestamp_indices[timestamp]
        closes = [
            (int(row[0]), float(row[4]))
            for row in rows[max(0, current_index - window):current_index + 1]
            if float(row[4]) > 0
        ]
        return {
            current[0]: current[1] / previous[1] - 1.0
            for previous, current in zip(closes, closes[1:])
        }

    def correlation(left: dict[int, float], right: dict[int, float]) -> float | None:
        shared = sorted(set(left) & set(right))[-64:]
        if len(shared) < 20:
            return None
        x = [left[key] for key in shared]
        y = [right[key] for key in shared]
        mean_x, mean_y = sum(x) / len(x), sum(y) / len(y)
        cov = sum((a - mean_x) * (b - mean_y) for a, b in zip(x, y))
        var_x = sum((a - mean_x) ** 2 for a in x)
        var_y = sum((b - mean_y) ** 2 for b in y)
        if var_x <= 0 or var_y <= 0:
            return None
        return cov / np.sqrt(var_x * var_y)

    def update_drawdown(timestamp: int) -> None:
        nonlocal peak_equity, max_drawdown
        equity = active_capital + saved_profits
        for position in positions:
            candle = bars[position.symbol].get(timestamp)
            if not candle:
                continue
            mark = float(candle[4])
            gross = position.quantity * (position.entry_price - mark)
            estimated_close_cost = (
                position.quantity * mark * fee_rate
                + position.quantity * mark * slippage_bps / 10_000.0
            )
            equity += gross - position.entry_fee - position.entry_slippage - estimated_close_cost
        peak_equity = max(peak_equity, equity)
        if peak_equity > 0:
            max_drawdown = max(
                max_drawdown,
                (peak_equity - equity) / peak_equity,
            )

    # Each index represents the last completed candle available for a decision.
    for timestamp in timestamps[start_index:end_index]:
        timestamp = int(timestamp)
        closed_on_bar = False
        for position in list(positions):
            candle = bars[position.symbol].get(timestamp)
            if candle is None:
                continue
            bar_open, bar_high, bar_low = map(float, candle[1:4])
            position.max_favorable_roi_pct = max(
                position.max_favorable_roi_pct,
                (
                    position.quantity * (position.entry_price - bar_low)
                    / position.margin * 100.0
                ),
            )
            position.max_adverse_roi_pct = min(
                position.max_adverse_roi_pct,
                (
                    position.quantity * (position.entry_price - bar_high)
                    / position.margin * 100.0
                ),
            )
            emergency = position.entry_price * (1.0 + emergency_fraction)
            if bar_open >= emergency or bar_high >= emergency:
                reason = (
                    "fixed_stop_loss"
                    if position.exit_mode == "fixed"
                    and position.fixed_stop is not None
                    and position.fixed_stop <= emergency
                    else "emergency_stop"
                )
                close_trade(
                    position,
                    max(bar_open, emergency),
                    timestamp,
                    reason,
                )
                closed_on_bar = True
                continue
            if position.exit_mode == "fixed":
                fixed_stop = float(position.fixed_stop)
                take_profit = float(position.take_profit)
                if bar_open >= fixed_stop or bar_high >= fixed_stop:
                    close_trade(
                        position,
                        max(bar_open, fixed_stop),
                        timestamp,
                        "fixed_stop_loss",
                    )
                    closed_on_bar = True
                elif bar_open <= take_profit or bar_low <= take_profit:
                    close_trade(
                        position,
                        min(bar_open, take_profit),
                        timestamp,
                        "fixed_take_profit",
                    )
                    closed_on_bar = True
                continue
            if position.trailing_active and position.trailing_stop is not None:
                if bar_open >= position.trailing_stop or bar_high >= position.trailing_stop:
                    close_trade(
                        position,
                        max(bar_open, position.trailing_stop),
                        timestamp,
                        "trailing_stop",
                    )
                    closed_on_bar = True
                else:
                    position.lowest_price = min(position.lowest_price, bar_low)
                    candidate_stop = position.lowest_price * (1.0 + trailing_distance)
                    position.trailing_stop = min(position.trailing_stop, candidate_stop)
            elif bar_low <= position.entry_price * (1.0 - activation_fraction):
                # OHLC cannot reveal the order of the high and low. Start the
                # trail at the activation threshold, then evaluate it next bar.
                activation_price = position.entry_price * (1.0 - activation_fraction)
                position.trailing_active = True
                position.lowest_price = activation_price
                position.trailing_stop = activation_price * (1.0 + trailing_distance)
        if closed_on_bar:
            update_drawdown(timestamp)
            continue
        if timestamp == timestamps[end_index - 1]:
            update_drawdown(timestamp)
            continue

        day = datetime.fromtimestamp(timestamp / 1000, timezone.utc).date().isoformat()
        if daily_pnl.get(day, 0.0) <= -daily_limit:
            update_drawdown(timestamp)
            continue
        if timestamp < paused_until or active_capital < 1.0:
            update_drawdown(timestamp)
            continue

        idx = timestamp_indices[timestamp]
        eligible = []
        a_candidates = []
        for symbol in histories:
            detail = prepared[signal_family][symbol][idx]
            score = detail["score"]
            if signal_family == STRATEGY_A:
                a_candidates.append((detail["change"], score, symbol, detail))
            else:
                if detail["reasons"] or score < float(config["minimum_entry_score"]):
                    continue
                eligible.append((score, symbol))
        if signal_family == STRATEGY_A:
            # Match the existing live scanner: only the ten largest 24h losers
            # are scored for entry, with its original threshold and rejections.
            a_candidates.sort(key=lambda row: row[0])
            for change, score, symbol, detail in a_candidates[:10]:
                if change >= 0 or score < float(config["minimum_entry_score"]):
                    continue
                if detail["reasons"]:
                    continue
                eligible.append((score, symbol))
        if not eligible:
            update_drawdown(timestamp)
            continue
        filtered_eligible = []
        for score, symbol in eligible:
            eligible_signal_count += 1
            detail = prepared[signal_family][symbol][idx]
            rejection = _entry_filter_rejection(
                entry_filter,
                {
                    **detail,
                    "minimum_score": float(config["minimum_entry_score"]),
                },
                symbol,
                liquidity_thresholds or {},
                fee_rate=fee_rate,
                slippage_bps=slippage_bps,
            )
            if rejection:
                rejected_signal_count += 1
                rejection_reasons[rejection] = rejection_reasons.get(rejection, 0) + 1
                continue
            accepted_signal_count += 1
            filtered_eligible.append((score, symbol))
        eligible = filtered_eligible
        if not eligible:
            update_drawdown(timestamp)
            continue
        eligible.sort(reverse=True)
        for _, symbol in eligible:
            if len(positions) >= max_positions:
                break
            if any(position.symbol == symbol for position in positions):
                continue
            next_index = idx + 1
            if next_index >= len(histories[symbol]):
                continue
            entry_candle = histories[symbol][next_index]
            entry_price = float(entry_candle[1])
            if entry_price <= 0:
                continue
            per_position_cap = active_capital * per_position_margin_pct
            portfolio_cap = active_capital * portfolio_margin_pct
            current_margin = sum(position.margin for position in positions)
            margin = min(per_position_cap, portfolio_cap - current_margin)
            if margin <= 0:
                break

            candidate_returns = returns_until(symbol, timestamp)
            correlated_margin = 0.0
            for open_position in positions:
                corr = correlation(
                    candidate_returns,
                    returns_until(open_position.symbol, timestamp),
                )
                if corr is not None and corr >= correlation_threshold:
                    correlated_margin += open_position.margin
            if (
                correlated_margin + margin
                > active_capital * correlated_margin_pct
            ):
                continue

            notional = margin * leverage
            quantity = notional / entry_price
            entry_fee = notional * fee_rate
            entry_slippage = notional * slippage_bps / 10_000.0
            positions.append(OpenTrade(
                symbol=symbol,
                entry_at=int(entry_candle[0]),
                entry_price=entry_price,
                margin=margin,
                quantity=quantity,
                entry_fee=entry_fee,
                entry_slippage=entry_slippage,
                lowest_price=entry_price,
                exit_mode=exit_mode,
                take_profit=entry_price * (1.0 - fixed_tp_fraction),
                fixed_stop=entry_price * (1.0 + fixed_sl_fraction),
                entry_score=float(prepared[signal_family][symbol][idx]["score"]),
                signal_close=float(bars[symbol][timestamp][4]),
            ))
            entries_opened += 1
        update_drawdown(timestamp)

    final_timestamp = int(timestamps[end_index - 1])
    for position in list(positions):
        last_candle = bars[position.symbol].get(final_timestamp)
        if last_candle:
            close_trade(
                position,
                float(last_candle[4]),
                final_timestamp,
                "period_end",
            )
    update_drawdown(final_timestamp)
    result = _metrics(
        trades,
        starting_capital,
        max_drawdown,
        max_consecutive_losses,
        daily_pnl,
        funding_complete=all(trade["funding_paid"] is not None for trade in trades),
    )
    result["entry_filter"] = entry_filter
    result["eligible_signals"] = eligible_signal_count
    result["accepted_signals"] = accepted_signal_count
    result["rejected_signals"] = rejected_signal_count
    result["entries_opened"] = entries_opened
    result["filter_rejection_reasons"] = rejection_reasons
    return result


def _simulate_signal_replay(
    reference_trades: list[dict],
    histories: dict[str, list[list]],
    timestamps: list[int],
    end_index: int,
    config: dict,
    funding: dict[str, list[dict]],
    *,
    direction: str,
    fee_rate: float,
    slippage_bps: float,
) -> dict:
    """Replay executed SHORT signals at identical entries as LONG or no-trade."""
    if direction not in {"long", "no_trade"}:
        raise ValueError("direction must be 'long' or 'no_trade'")
    if direction == "no_trade":
        return _direction_metrics(
            [],
            signals_replayed=len(reference_trades),
            starting_capital=float(config["starting_active_capital"]),
            funding_complete=True,
        )

    bars = {
        symbol: {int(row[0]): row for row in rows}
        for symbol, rows in histories.items()
    }
    timestamp_indices = {
        int(timestamp): index for index, timestamp in enumerate(timestamps)
    }
    leverage = float(config["leverage"])
    activation_fraction = float(
        config["trailing_activation_gross_roi_pct"]
    ) / (100.0 * leverage)
    emergency_fraction = float(
        config["emergency_stop_gross_roi_pct"]
    ) / (100.0 * leverage)
    trailing_distance = float(config["trailing_distance_pct"]) / 100.0
    fixed_tp_fraction = float(
        config.get("paper_fixed_take_profit_gross_roi_pct", 10.0)
    ) / (100.0 * leverage)
    fixed_sl_fraction = float(
        config.get("paper_fixed_stop_loss_gross_roi_pct", 5.0)
    ) / (100.0 * leverage)
    output = []

    for reference in reference_trades:
        symbol = str(reference["symbol"])
        entry_at = int(datetime.fromisoformat(
            str(reference["entry_at"]).replace("Z", "+00:00")
        ).timestamp() * 1000)
        entry_index = timestamp_indices.get(entry_at)
        if entry_index is None or symbol not in bars:
            continue
        entry_candle = bars[symbol].get(entry_at)
        if not entry_candle:
            continue
        entry_price = float(reference["entry_price"])
        margin = float(reference["margin"])
        trade_leverage = float(reference.get("leverage", leverage))
        if entry_price <= 0 or margin <= 0 or trade_leverage <= 0:
            continue
        quantity = margin * trade_leverage / entry_price
        exit_mode = str(reference.get("exit_mode", "trailing"))
        emergency = entry_price * (1.0 - emergency_fraction)
        fixed_stop = entry_price * (1.0 - fixed_sl_fraction)
        take_profit = entry_price * (1.0 + fixed_tp_fraction)
        highest_price = entry_price
        trailing_active = False
        trailing_stop = None
        max_favorable_roi = 0.0
        max_adverse_roi = 0.0
        exit_price = None
        exit_timestamp = None
        exit_reason = ""

        for timestamp in timestamps[entry_index:end_index]:
            timestamp = int(timestamp)
            candle = bars[symbol].get(timestamp)
            if not candle:
                continue
            bar_open, bar_high, bar_low = map(float, candle[1:4])
            max_favorable_roi = max(
                max_favorable_roi,
                quantity * (bar_high - entry_price) / margin * 100.0,
            )
            max_adverse_roi = min(
                max_adverse_roi,
                quantity * (bar_low - entry_price) / margin * 100.0,
            )

            if bar_open <= emergency or bar_low <= emergency:
                exit_price = min(bar_open, emergency)
                exit_timestamp = timestamp
                exit_reason = (
                    "fixed_stop_loss"
                    if exit_mode == "fixed" and fixed_stop >= emergency
                    else "emergency_stop"
                )
                break

            if exit_mode == "fixed":
                if bar_open <= fixed_stop or bar_low <= fixed_stop:
                    exit_price = min(bar_open, fixed_stop)
                    exit_timestamp = timestamp
                    exit_reason = (
                        "fixed_stop_loss"
                        if fixed_stop >= emergency
                        else "emergency_stop"
                    )
                    break
                if bar_open >= take_profit or bar_high >= take_profit:
                    exit_price = max(bar_open, take_profit)
                    exit_timestamp = timestamp
                    exit_reason = "fixed_take_profit"
                    break
                continue

            if trailing_active and trailing_stop is not None:
                if bar_open <= trailing_stop or bar_low <= trailing_stop:
                    exit_price = min(bar_open, trailing_stop)
                    exit_timestamp = timestamp
                    exit_reason = "trailing_stop"
                    break
                highest_price = max(highest_price, bar_high)
                trailing_stop = max(
                    trailing_stop,
                    highest_price * (1.0 - trailing_distance),
                )
            elif bar_high >= entry_price * (1.0 + activation_fraction):
                activation_price = entry_price * (1.0 + activation_fraction)
                trailing_active = True
                highest_price = activation_price
                trailing_stop = activation_price * (1.0 - trailing_distance)

        if exit_price is None:
            final_timestamp = int(timestamps[end_index - 1])
            final_candle = bars[symbol].get(final_timestamp)
            if not final_candle:
                continue
            exit_price = float(final_candle[4])
            exit_timestamp = final_timestamp
            exit_reason = "period_end"

        entry_notional = quantity * entry_price
        exit_notional = quantity * float(exit_price)
        gross = quantity * (float(exit_price) - entry_price)
        entry_fee = entry_notional * fee_rate
        exit_fee = exit_notional * fee_rate
        entry_slippage = entry_notional * slippage_bps / 10_000.0
        exit_slippage = exit_notional * slippage_bps / 10_000.0
        funding_paid = 0.0
        funding_complete = symbol in funding
        if funding_complete:
            for item in funding[symbol]:
                event_timestamp = int(item["timestamp"])
                if entry_at < event_timestamp <= int(exit_timestamp):
                    event_bar = bars[symbol].get(event_timestamp)
                    event_notional = (
                        quantity * float(event_bar[4])
                        if event_bar else entry_notional
                    )
                    funding_paid += event_notional * float(item["fundingRate"])

        net = (
            gross - entry_fee - exit_fee - entry_slippage - exit_slippage
            - funding_paid
        )
        entry_close = float(reference.get("signal_close") or entry_price)
        entry_gap_bps = (
            (entry_price / entry_close - 1.0) * 10_000.0
            if entry_close > 0 else None
        )
        output.append(
            {
                "symbol": symbol,
                "entry_at": reference["entry_at"],
                "exit_at": datetime.fromtimestamp(
                    int(exit_timestamp) / 1000, timezone.utc
                ).isoformat(),
                "signal_close": entry_close,
                "entry_price": entry_price,
                "entry_gap_bps": entry_gap_bps,
                "entry_score": float(reference.get("entry_score", 0.0)),
                "exit_price": float(exit_price),
                "margin": margin,
                "leverage": trade_leverage,
                "gross_pnl": gross,
                "entry_fee": entry_fee,
                "exit_fee": exit_fee,
                "slippage": entry_slippage + exit_slippage,
                "funding_paid": funding_paid if funding_complete else None,
                "estimated_expenses": (
                    entry_fee + exit_fee + entry_slippage + exit_slippage
                    + funding_paid
                    if funding_complete else None
                ),
                "known_expenses_ex_funding": (
                    entry_fee + exit_fee + entry_slippage + exit_slippage
                ),
                "net_pnl": net,
                "net_return_pct": net / margin * 100.0,
                "exit_reason": exit_reason,
                "holding_hours": max(
                    0.0, (int(exit_timestamp) - entry_at) / 3_600_000.0
                ),
                "max_favorable_roi_pct": max_favorable_roi,
                "max_adverse_roi_pct": max_adverse_roi,
            }
        )

    return _direction_metrics(
        output,
        signals_replayed=len(reference_trades),
        starting_capital=float(config["starting_active_capital"]),
        funding_complete=(
            all(trade["funding_paid"] is not None for trade in output)
            and len(output) == len(reference_trades)
        ),
    )


def _direction_metrics(
    trades: list[dict],
    *,
    signals_replayed: int,
    starting_capital: float,
    funding_complete: bool,
) -> dict:
    ordered = sorted(trades, key=lambda trade: trade["exit_at"])
    pnls = [float(trade["net_pnl"]) for trade in ordered]
    wins = [value for value in pnls if value > 0]
    losses = [value for value in pnls if value < 0]
    gross_profit = sum(wins)
    gross_loss = abs(sum(losses))
    daily: dict[str, float] = {}
    cumulative = 0.0
    peak = starting_capital
    max_drawdown = 0.0
    for trade in ordered:
        day = str(trade["exit_at"])[:10]
        daily[day] = daily.get(day, 0.0) + float(trade["net_pnl"])
        cumulative += float(trade["net_pnl"])
        peak = max(peak, starting_capital + cumulative)
        if peak > 0:
            max_drawdown = max(
                max_drawdown,
                (peak - starting_capital - cumulative) / peak,
            )
    returns = np.asarray(
        [float(trade["net_return_pct"]) for trade in ordered],
        dtype=float,
    )
    gross_pnl = float(sum(float(trade["gross_pnl"]) for trade in ordered))
    known_expenses = float(sum(
        float(trade.get(
            "known_expenses_ex_funding",
            float(trade.get("entry_fee", 0.0))
            + float(trade.get("exit_fee", 0.0))
            + float(trade.get("slippage", 0.0)),
        ))
        for trade in ordered
    ))
    return {
        "signals_replayed": int(signals_replayed),
        "completed_trades": len(ordered),
        "winning_trades": len(wins),
        "losing_trades": len(losses),
        "win_rate_pct": 100.0 * len(wins) / len(ordered) if ordered else 0.0,
        "net_pnl": float(sum(pnls)),
        "gross_pnl": gross_pnl,
        "profit_factor": (
            gross_profit / gross_loss if gross_loss > 0
            else (float("inf") if gross_profit > 0 else None)
        ),
        "maximum_drawdown_pct": max_drawdown * 100.0,
        "average_trade_return_pct": (
            float(np.mean(returns)) if len(returns) else 0.0
        ),
        "average_profit": float(np.mean(wins)) if wins else 0.0,
        "average_loss": float(np.mean(losses)) if losses else 0.0,
        "average_holding_hours": (
            float(np.mean([trade["holding_hours"] for trade in ordered]))
            if ordered else 0.0
        ),
        "average_favorable_excursion_pct": (
            float(np.mean([
                trade["max_favorable_roi_pct"] for trade in ordered
            ])) if ordered else 0.0
        ),
        "average_adverse_excursion_pct": (
            float(np.mean([
                trade["max_adverse_roi_pct"] for trade in ordered
            ])) if ordered else 0.0
        ),
        "estimated_expenses": (
            float(sum(float(trade["estimated_expenses"]) for trade in ordered))
            if funding_complete else None
        ),
        "known_expenses_ex_funding": known_expenses,
        "funding_data_complete": bool(funding_complete),
        "starting_capital": float(starting_capital),
        "daily_net_pnl": sorted(daily.items()),
        "exit_reasons": {
            reason: sum(1 for trade in ordered if trade["exit_reason"] == reason)
            for reason in sorted({trade["exit_reason"] for trade in ordered})
        },
        "average_entry_score": (
            float(np.mean([trade.get("entry_score", 0.0) for trade in ordered]))
            if ordered else 0.0
        ),
        "average_entry_gap_bps": (
            float(np.mean([
                trade["entry_gap_bps"]
                for trade in ordered
                if trade.get("entry_gap_bps") is not None
            ]))
            if any(trade.get("entry_gap_bps") is not None for trade in ordered)
            else None
        ),
        "trades": ordered,
    }


def _no_trade_metrics(reference_trades: list[dict], starting_capital: float) -> dict:
    signal_days = sorted({
        str(trade["entry_at"])[:10] for trade in reference_trades
    })
    return {
        **_direction_metrics(
            [],
            signals_replayed=len(reference_trades),
            starting_capital=starting_capital,
            funding_complete=True,
        ),
        "daily_net_pnl": [(day, 0.0) for day in signal_days],
        "signals_observed": len(reference_trades),
        "explanation": "No position is opened; cash remains unchanged.",
    }


def _entry_day_pnl(metrics: dict) -> dict:
    by_day: dict[str, float] = {}
    for trade in metrics.get("trades", []):
        day = str(trade["entry_at"])[:10]
        by_day[day] = by_day.get(day, 0.0) + float(trade["net_pnl"])
    return {"daily_net_pnl": sorted(by_day.items())}


def _direction_subperiods(
    short_metrics: dict,
    long_metrics: dict,
) -> list[dict]:
    short_by_entry: dict[str, list[dict]] = {}
    long_by_entry: dict[str, list[dict]] = {}
    for trade in short_metrics["trades"]:
        short_by_entry.setdefault(str(trade["entry_at"])[:7], []).append(trade)
    for trade in long_metrics["trades"]:
        long_by_entry.setdefault(str(trade["entry_at"])[:7], []).append(trade)
    periods = []
    for month in sorted(set(short_by_entry) | set(long_by_entry)):
        short_trades = short_by_entry.get(month, [])
        long_trades = long_by_entry.get(month, [])
        short_pnl = sum(float(trade["net_pnl"]) for trade in short_trades)
        long_pnl = sum(float(trade["net_pnl"]) for trade in long_trades)
        periods.append(
            {
                "entry_month": month,
                "short_signals": len(short_trades),
                "short_net_pnl": short_pnl,
                "long_signals": len(long_trades),
                "long_net_pnl": long_pnl,
                "long_minus_short": long_pnl - short_pnl,
                "direction_with_higher_net_pnl": (
                    "LONG" if long_pnl > short_pnl
                    else "SHORT" if short_pnl > long_pnl else "TIE"
                ),
            }
        )
    return periods


def run_directional_research(
    exchange_client,
    config: dict,
    *,
    database: str | Path | None = None,
    days: int = 45,
    universe_size: int = 12,
    fetch_funding: bool = True,
    cached_only: bool = True,
) -> dict:
    """Compare SHORT entries with matched LONG and cash-only research replays."""
    database = database or data_path("crypto_short_bot.db")
    store = BingXHistoryStore(database)
    try:
        if cached_only:
            fetched = fetch_cached_bingx_history(store, days=days)
        else:
            if exchange_client is None:
                raise ValueError(
                    "an exchange client is required for fresh historical data"
                )
            fetched = fetch_bingx_history(
                exchange_client,
                store,
                days=days,
                universe_size=universe_size,
            )
        histories = fetched["data"]
        if "BTC/USDT:USDT" not in histories:
            raise RuntimeError("BTC benchmark OHLCV history is unavailable")
        common = {int(row[0]) for row in histories["BTC/USDT:USDT"]}
        for rows in histories.values():
            common &= {int(row[0]) for row in rows}
        timestamps = sorted(common)
        if len(timestamps) < 30 * 24 * 4:
            raise RuntimeError(
                f"Only {len(timestamps)} common completed 15-minute bars are "
                "available; at least 30 days are required"
            )
        common_set = set(timestamps)
        histories = {
            symbol: [
                row for row in rows if int(row[0]) in common_set
            ]
            for symbol, rows in histories.items()
        }
        prepared = _prepare_backtest_signals(histories, config["weights"])
        train_end = int(len(timestamps) * 0.70)
        funding: dict[str, list[dict]] = {}
        funding_errors: dict[str, str] = {}
        if fetch_funding and not cached_only:
            since, until = timestamps[0], timestamps[-1]
            for symbol in histories:
                try:
                    method = getattr(
                        exchange_client.exchange, "fetch_funding_rate_history"
                    )
                    rates = []
                    cursor = since
                    for _ in range(10):
                        page = method(symbol, since=cursor, limit=1000)
                        if not page:
                            break
                        rates.extend(
                            row for row in page
                            if row.get("timestamp") is not None
                            and since <= int(row["timestamp"]) <= until
                        )
                        next_cursor = int(page[-1]["timestamp"]) + 1
                        if next_cursor <= cursor or next_cursor > until:
                            break
                        cursor = next_cursor
                        if len(page) < 1000:
                            break
                    validated, missing = _validate_funding_interval(
                        rates, since, until
                    )
                    if validated is None:
                        funding_errors[symbol] = (
                            "EMPTY_OR_INCOMPLETE_FUNDING_HISTORY"
                            if not missing
                            else f"MISSING_FUNDING_SETTLEMENTS:{len(missing)}"
                        )
                    else:
                        funding[symbol] = validated
                except Exception as exc:
                    funding_errors[symbol] = type(exc).__name__
        else:
            funding_errors["all"] = (
                "No historical funding rates are available in the OHLCV cache."
            )

        fee_rate = float(config["paper_taker_fee_rate"])
        slippage_bps = float(config["paper_slippage_bps"])
        periods = {
            "training": (60, train_end),
            "out_of_sample": (train_end, len(timestamps)),
        }
        results = {}
        for variant in VARIANTS:
            results[variant] = {}
            for period_name, (start_index, end_index) in periods.items():
                short = _simulate(
                    variant,
                    histories,
                    timestamps,
                    start_index,
                    end_index,
                    config,
                    funding,
                    prepared,
                    fee_rate=fee_rate,
                    slippage_bps=slippage_bps,
                )
                short["signals_replayed"] = int(short["completed_trades"])
                long = _simulate_signal_replay(
                    short["trades"],
                    histories,
                    timestamps,
                    end_index,
                    config,
                    funding,
                    direction="long",
                    fee_rate=fee_rate,
                    slippage_bps=slippage_bps,
                )
                no_trade = _no_trade_metrics(
                    short["trades"],
                    float(config["starting_active_capital"]),
                )
                significance = _bootstrap_daily_difference(
                    _entry_day_pnl(short),
                    _entry_day_pnl(long),
                )
                long_vs_cash = _bootstrap_daily_difference(
                    _entry_day_pnl(no_trade),
                    _entry_day_pnl(long),
                )
                results[variant][period_name] = {
                    "short": short,
                    "long": long,
                    "no_trade": no_trade,
                    "paired_long_minus_short": significance,
                    "paired_long_minus_no_trade": long_vs_cash,
                }

        out_of_sample_results = {
            variant: results[variant]["out_of_sample"]
            for variant in VARIANTS
        }
        short_positive = all(
            result["short"]["net_pnl"] > 0
            for result in out_of_sample_results.values()
        )
        long_positive = all(
            result["long"]["net_pnl"] > 0
            for result in out_of_sample_results.values()
        )
        long_significant = all(
            result["paired_long_minus_short"]["ci_95"] is not None
            and result["paired_long_minus_short"]["ci_95"][0] > 0
            for result in out_of_sample_results.values()
        )
        short_significant = all(
            result["paired_long_minus_short"]["ci_95"] is not None
            and result["paired_long_minus_short"]["ci_95"][1] < 0
            for result in out_of_sample_results.values()
        )
        if long_positive and long_significant:
            verdict = "LONG DIRECTION IMPROVES ALL TESTED VARIANTS"
        elif short_positive and short_significant:
            verdict = "SHORT DIRECTION IMPROVES ALL TESTED VARIANTS"
        elif all(
            result["short"]["net_pnl"] < 0 and result["long"]["net_pnl"] < 0
            for result in out_of_sample_results.values()
        ):
            verdict = "BOTH DIRECTIONS LOST AFTER KNOWN COSTS"
        else:
            verdict = "INSUFFICIENT EVIDENCE"

        training_results = {
            variant: results[variant]["training"] for variant in VARIANTS
        }
        training_periods = {
            variant: _direction_subperiods(
                training_results[variant]["short"],
                training_results[variant]["long"],
            )
            for variant in VARIANTS
        }
        oos_periods = {
            variant: _direction_subperiods(
                out_of_sample_results[variant]["short"],
                out_of_sample_results[variant]["long"],
            )
            for variant in VARIANTS
        }
        report = {
            "created_at": datetime.now(timezone.utc).isoformat(),
            "verdict": verdict,
            "source": (
                "Previously stored BingX public 15-minute perpetual OHLCV."
                if cached_only
                else "BingX public 15-minute perpetual OHLCV."
            ),
            "signal_cohort": (
                "For each strategy variant, historical entries actually executed "
                "by the SHORT backtest are replayed at exactly the same entry "
                "timestamp, next-bar open, margin, leverage, and cost assumptions. "
                "LONG positions use directionally mirrored stops and funding. "
                "No-trade retains cash. This is a matched event study, not a "
                "deployable portfolio simulation."
            ),
            "period": {
                "start": datetime.fromtimestamp(
                    timestamps[0] / 1000, timezone.utc
                ).isoformat(),
                "end": datetime.fromtimestamp(
                    timestamps[-1] / 1000, timezone.utc
                ).isoformat(),
                "common_completed_bars": len(timestamps),
                "training_bars": train_end,
                "out_of_sample_bars": len(timestamps) - train_end,
                "training_fraction": 0.70,
                "timeframe": TIMEFRAME,
            },
            "universe": {
                "symbols_with_data": sorted(histories),
                "per_symbol_candle_counts": {
                    symbol: len(rows) for symbol, rows in histories.items()
                },
                "download_errors": fetched.get("errors", {}),
                "survivorship_warning": (
                    "Cached universe reflects currently listed markets and may "
                    "omit delisted assets."
                ),
            },
            "assumptions": {
                "starting_active_capital": float(
                    config["starting_active_capital"]
                ),
                "leverage": float(config["leverage"]),
                "daily_loss_limit_pct": float(config["daily_loss_limit_pct"]),
                "three_loss_pause_seconds": int(
                    config["losing_streak_pause_seconds"]
                ),
                "trailing_activation_gross_roi_pct": float(
                    config["trailing_activation_gross_roi_pct"]
                ),
                "trailing_distance_pct": float(config["trailing_distance_pct"]),
                "emergency_stop_gross_roi_pct": float(
                    config["emergency_stop_gross_roi_pct"]
                ),
                "fixed_take_profit_gross_roi_pct": float(
                    config.get("paper_fixed_take_profit_gross_roi_pct", 10.0)
                ),
                "fixed_stop_loss_gross_roi_pct": float(
                    config.get("paper_fixed_stop_loss_gross_roi_pct", 5.0)
                ),
                "fee_rate_per_side": fee_rate,
                "slippage_bps_per_side": slippage_bps,
                "funding_available": bool(funding) and not funding_errors,
                "funding_errors": funding_errors,
                "statistical_test": (
                    "Circular 3-entry-day block bootstrap (3,000 iterations) of "
                    "matched realized P&L differences grouped by entry date; "
                    "95% percentile interval. Few distinct entry dates are "
                    "reported as insufficient, not as significant."
                ),
                "long_pnl_formula": (
                    "quantity * (exit_price - entry_price) - entry fee - exit fee "
                    "- entry slippage - exit slippage - funding paid"
                ),
                "no_trade_baseline": (
                    "Zero positions, zero transaction costs, and zero P&L; same "
                    "historical SHORT signal timestamps are observed."
                ),
            },
            "strategies": {
                variant: {
                    "training": training_results[variant],
                    "training_entry_months": training_periods[variant],
                    "out_of_sample": out_of_sample_results[variant],
                    "out_of_sample_entry_months": oos_periods[variant],
                }
                for variant in VARIANTS
            },
            "limitations": [
                "No historical funding was present in the cached data; displayed "
                "net P&L is after fees and slippage but excludes unknown funding.",
                "OHLCV does not reveal intrabar price ordering. Newly activated "
                "trailing stops are evaluated starting with the next candle.",
                "The matched LONG replay follows entries produced by the SHORT "
                "backtest; direction-specific risk lockouts are not used to change "
                "the signal schedule, to keep entry timestamps identical.",
                "A matched no-trade baseline is cash-only, not an independently "
                "generated strategy.",
                "Entry/exit execution is estimated from OHLCV and is not guaranteed.",
            ],
        }
        store.save_direction_report(report)
        return report
    finally:
        store.connection.close()


def _metrics(
    trades: list[dict],
    starting_capital: float,
    max_drawdown: float,
    max_consecutive_losses: int,
    daily_pnl: dict[str, float],
    *,
    funding_complete: bool,
) -> dict:
    pnls = [float(trade["net_pnl"]) for trade in trades]
    wins = [value for value in pnls if value > 0]
    losses = [value for value in pnls if value < 0]
    gross_profit = sum(wins)
    gross_loss = abs(sum(losses))
    returns = np.asarray([trade["net_return_pct"] for trade in trades], dtype=float)
    sharpe = (
        float(returns.mean() / returns.std(ddof=1) * np.sqrt(len(returns)))
        if len(returns) > 1 and returns.std(ddof=1) > 0
        else None
    )
    daily_rows = sorted(daily_pnl.items())
    return {
        "completed_trades": len(trades),
        "winning_trades": len(wins),
        "losing_trades": len(losses),
        "win_rate_pct": 100.0 * len(wins) / len(trades) if trades else 0.0,
        "average_profit": float(np.mean(wins)) if wins else 0.0,
        "average_loss": float(np.mean(losses)) if losses else 0.0,
        "net_pnl": float(sum(pnls)),
        "gross_pnl": float(sum(
            float(trade.get("gross_pnl", 0.0)) for trade in trades
        )),
        "profit_factor": gross_profit / gross_loss if gross_loss else None,
        "maximum_drawdown_pct": max_drawdown * 100.0,
        "maximum_consecutive_losses": max_consecutive_losses,
        "exit_reasons": {
            reason: sum(1 for trade in trades if trade.get("exit_reason") == reason)
            for reason in sorted({
                trade.get("exit_reason", "unknown") for trade in trades
            })
        },
        "average_holding_hours": (
            float(np.mean([trade["holding_hours"] for trade in trades]))
            if trades else 0.0
        ),
        "average_trade_return_pct": float(returns.mean()) if len(returns) else 0.0,
        "average_favorable_excursion_pct": (
            float(np.mean([
                trade.get("max_favorable_roi_pct", 0.0) for trade in trades
            ])) if trades else 0.0
        ),
        "average_adverse_excursion_pct": (
            float(np.mean([
                trade.get("max_adverse_roi_pct", 0.0) for trade in trades
            ])) if trades else 0.0
        ),
        "average_entry_score": (
            float(np.mean([trade.get("entry_score", 0.0) for trade in trades]))
            if trades else 0.0
        ),
        "average_entry_gap_bps": (
            float(np.mean([
                trade["entry_gap_bps"] for trade in trades
                if trade.get("entry_gap_bps") is not None
            ]))
            if any(trade.get("entry_gap_bps") is not None for trade in trades)
            else None
        ),
        "risk_adjusted_sharpe_per_trade": sharpe,
        "estimated_expenses": (
            float(sum(float(trade["estimated_expenses"]) for trade in trades))
            if funding_complete else None
        ),
        "known_expenses_ex_funding": float(sum(
            float(trade.get("entry_fee", 0.0))
            + float(trade.get("exit_fee", 0.0))
            + float(trade.get("slippage", 0.0))
            for trade in trades
        )),
        "funding_data_complete": funding_complete,
        "starting_capital": starting_capital,
        "daily_net_pnl": daily_rows,
        "trades": trades,
    }


def _bootstrap_daily_difference(
    metrics_a: dict,
    metrics_b: dict,
    *,
    iterations: int = 3000,
    block_days: int = 3,
) -> dict:
    by_day_a = dict(metrics_a["daily_net_pnl"])
    by_day_b = dict(metrics_b["daily_net_pnl"])
    days = sorted(set(by_day_a) | set(by_day_b))
    if not days:
        return {"ci_95": None, "probability_b_better": None, "days": 0}
    difference = np.asarray(
        [by_day_b.get(day, 0.0) - by_day_a.get(day, 0.0) for day in days],
        dtype=float,
    )
    if len(difference) < 5:
        return {"ci_95": None, "probability_b_better": None, "days": len(days)}
    rng = np.random.default_rng(42)
    samples = []
    n = len(difference)
    blocks = (n + block_days - 1) // block_days
    for _ in range(iterations):
        chosen = []
        for _ in range(blocks):
            start = int(rng.integers(0, n))
            chosen.extend(difference[(start + np.arange(block_days)) % n])
        samples.append(float(np.sum(chosen[:n])))
    lower, upper = np.percentile(samples, [2.5, 97.5])
    return {
        "ci_95": [float(lower), float(upper)],
        "probability_b_better": float(np.mean(np.asarray(samples) > 0)),
        "days": n,
    }


def run_comparison(
    exchange_client,
    config: dict,
    *,
    database: str | Path | None = None,
    days: int = 45,
    universe_size: int = 12,
    fetch_funding: bool = True,
    cached_only: bool = False,
) -> dict:
    database = database or data_path("crypto_short_bot.db")
    store = BingXHistoryStore(database)
    if cached_only:
        fetched = fetch_cached_bingx_history(store, days=days)
    else:
        if exchange_client is None:
            store.connection.close()
            raise ValueError("an exchange client is required for a live data download")
        fetched = fetch_bingx_history(
            exchange_client,
            store,
            days=days,
            universe_size=universe_size,
        )
    histories = fetched["data"]
    if "BTC/USDT:USDT" not in histories:
        raise RuntimeError("BTC benchmark OHLCV history is unavailable")
    common = {int(row[0]) for row in histories["BTC/USDT:USDT"]}
    for rows in histories.values():
        common &= {int(row[0]) for row in rows}
    timestamps = sorted(common)
    if len(timestamps) < 30 * 24 * 4:
        raise RuntimeError(
            f"Only {len(timestamps)} common completed 15-minute bars are available; "
            "at least 30 days of overlapping data are required"
        )
    timestamp_set = set(timestamps)
    histories = {
        symbol: [row for row in rows if int(row[0]) in timestamp_set]
        for symbol, rows in histories.items()
    }
    prepared = _prepare_backtest_signals(histories, config["weights"])
    train_end = int(len(timestamps) * 0.70)
    test_start = train_end
    test_end = len(timestamps)
    funding: dict[str, list[dict]] = {}
    funding_errors = {}
    if fetch_funding and not cached_only:
        since = timestamps[0]
        until = timestamps[-1]
        for symbol in histories:
            try:
                method = getattr(exchange_client.exchange, "fetch_funding_rate_history")
                rates = []
                cursor = since
                for _ in range(10):
                    page = method(symbol, since=cursor, limit=1000)
                    if not page:
                        break
                    rates.extend(
                        item for item in page
                        if item.get("timestamp") is not None
                        and since <= int(item["timestamp"]) <= until
                    )
                    next_cursor = int(page[-1]["timestamp"]) + 1
                    if next_cursor <= cursor or next_cursor > until:
                        break
                    cursor = next_cursor
                    if len(page) < 1000:
                        break
                validated, missing = _validate_funding_interval(
                    rates, since, until
                )
                if validated is None:
                    funding_errors[symbol] = (
                        "EMPTY_OR_INCOMPLETE_FUNDING_HISTORY"
                        if not missing
                        else f"MISSING_FUNDING_SETTLEMENTS:{len(missing)}"
                    )
                else:
                    funding[symbol] = validated
            except Exception as exc:
                funding_errors[symbol] = type(exc).__name__
    elif cached_only:
        funding_errors["all"] = (
            "Funding data unavailable in the candle cache; funding costs are "
            "marked unknown rather than assumed to be zero."
        )

    scores = {}
    for period, first, last in (
        ("training", 60, train_end),
        ("out_of_sample", test_start, test_end),
    ):
        for strategy in VARIANTS:
            scores[(period, strategy)] = _simulate(
                strategy,
                histories,
                timestamps,
                first,
                last,
                config,
                funding,
                prepared,
                fee_rate=float(config["paper_taker_fee_rate"]),
                slippage_bps=float(config["paper_slippage_bps"]),
            )
    stress = {}
    for strategy in VARIANTS:
        stress[strategy] = _simulate(
            strategy,
            histories,
            timestamps,
            test_start,
            test_end,
            config,
            funding,
            prepared,
            fee_rate=float(config["paper_taker_fee_rate"]) * 1.5,
            slippage_bps=float(config["paper_slippage_bps"]) * 2.0,
        )

    out_of_sample = {
        strategy: scores[("out_of_sample", strategy)]
        for strategy in VARIANTS
    }
    significance = {}
    for index, left in enumerate(VARIANTS):
        for right in VARIANTS[index + 1:]:
            significance[f"{left} vs {right}"] = _bootstrap_daily_difference(
                out_of_sample[left],
                out_of_sample[right],
            )
    all_tested = all(
        out_of_sample[strategy]["completed_trades"] >= 30
        for strategy in VARIANTS
    )
    validated = []
    funding_complete = all(
        out_of_sample[strategy]["funding_data_complete"]
        for strategy in VARIANTS
    )
    if all_tested and funding_complete:
        for candidate in VARIANTS:
            beats_all_others = True
            for other in VARIANTS:
                if other == candidate:
                    continue
                key = (
                    f"{candidate} vs {other}"
                    if VARIANTS.index(candidate) < VARIANTS.index(other)
                    else f"{other} vs {candidate}"
                )
                interval = significance[key]["ci_95"]
                if interval is None:
                    beats_all_others = False
                    break
                candidate_is_left = VARIANTS.index(candidate) < VARIANTS.index(other)
                lower_bound = interval[0] if candidate_is_left else -interval[1]
                if lower_bound <= 0:
                    beats_all_others = False
                    break
            if beats_all_others and out_of_sample[candidate]["net_pnl"] > 0:
                validated.append(candidate)
    if len(validated) == 1 and all_tested:
        verdict = f"{validated[0]} PASSED COMPARATIVE VALIDATION"
    elif all_tested and funding_complete and all(
        out_of_sample[strategy]["net_pnl"] <= 0 for strategy in VARIANTS
    ):
        verdict = "NEITHER STRATEGY PASSED VALIDATION"
    else:
        verdict = "INSUFFICIENT EVIDENCE"

    report = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "source": (
            "Previously cached BingX public perpetual-futures OHLCV; "
            "no cached funding history is available."
            if cached_only
            else "BingX public perpetual-futures OHLCV and funding-rate-history endpoints"
        ),
        "timeframe": TIMEFRAME,
        "requested_days": days,
        "period": {
            "start": datetime.fromtimestamp(timestamps[0] / 1000, timezone.utc).isoformat(),
            "end": datetime.fromtimestamp(timestamps[-1] / 1000, timezone.utc).isoformat(),
            "common_completed_bars": len(timestamps),
            "training_bars": train_end,
            "out_of_sample_bars": len(timestamps) - test_start,
            "training_fraction": 0.70,
        },
        "universe": {
            "symbols_with_data": sorted(histories),
            "current_liquidity_ranked_universe": fetched["universe"],
            "per_symbol_candle_counts": {
                symbol: len(rows) for symbol, rows in histories.items()
            },
            "download_errors": fetched["errors"],
            "survivorship_warning": (
                "The exchange's historical listing snapshot is unavailable; this "
                "universe is formed from currently listed liquid USDT swaps with "
                "matching active spot markets. Delisted assets are omitted."
            ),
            "spread_warning": (
                "Historical bid/ask spreads are not supplied by OHLCV and cannot be "
                "reconstructed. Strategy B uses a current spread eligibility screen; "
                "the backtest uses zero historical spread."
            ),
        },
        "assumptions": {
            "starting_active_capital": float(config["starting_active_capital"]),
            "leverage": float(config["leverage"]),
            "position_limit": int(config.get("forward_max_positions", 10)),
            "per_position_margin_pct": float(
                config.get("forward_max_position_margin_pct", 8.0)
            ),
            "portfolio_margin_pct": float(
                config.get("forward_max_portfolio_margin_pct", 80.0)
            ),
            "correlated_margin_pct": float(
                config.get("forward_max_correlated_margin_pct", 40.0)
            ),
            "correlation_threshold": float(
                config.get("forward_correlation_threshold", 0.80)
            ),
            "daily_loss_limit_pct": float(config["daily_loss_limit_pct"]),
            "three_loss_pause_seconds": int(config["losing_streak_pause_seconds"]),
            "trailing_activation_gross_roi_pct": float(
                config["trailing_activation_gross_roi_pct"]
            ),
            "trailing_distance_pct": float(config["trailing_distance_pct"]),
            "emergency_stop_gross_roi_pct": float(
                config["emergency_stop_gross_roi_pct"]
            ),
            "fixed_take_profit_gross_roi_pct": float(
                config.get("paper_fixed_take_profit_gross_roi_pct", 10.0)
            ),
            "fixed_stop_loss_gross_roi_pct": float(
                config.get("paper_fixed_stop_loss_gross_roi_pct", 5.0)
            ),
            "base_fee_rate_per_side": float(config["paper_taker_fee_rate"]),
            "base_slippage_bps_per_side": float(config["paper_slippage_bps"]),
            "funding_event_source": "BingX historical funding-rate API where available",
            "ohlc_execution": (
                "Signals use completed bars and execute at the next bar open; emergency "
                "and trailing stop gaps use the worse of the trigger and bar open. "
                "A newly activated trailing stop is evaluated from the next bar because "
                "OHLC does not reveal intrabar price order."
            ),
        },
        "strategies": {
            strategy: {
                "training": scores[("training", strategy)],
                "out_of_sample": out_of_sample[strategy],
                "stress_out_of_sample": stress[strategy],
            }
            for strategy in VARIANTS
        },
        "funding_errors": funding_errors,
        "daily_difference_bootstrap": significance,
        "verdict": verdict,
        "validation_note": (
            "No test-period parameter optimization was performed. A variant is only "
            "eligible for manual controlled-live consideration when all four variants "
            "have at least 30 out-of-sample trades, it has positive out-of-sample net "
            "P/L, and its paired three-day block-bootstrap interval versus variant A "
            "excludes zero. This is not evidence of live profitability."
        ),
    }
    store.save_report(report)
    store.connection.close()
    return report


def run_fixed_risk_reward_research(
    exchange_client,
    config: dict,
    *,
    database: str | Path | None = None,
    days: int = 90,
    fetch_funding: bool = True,
    cached_only: bool = True,
) -> dict:
    """Compare fixed 1:2 exits and existing exits on identical A-D entries."""
    database = database or data_path("crypto_short_bot.db")
    store = BingXHistoryStore(database)
    try:
        if cached_only or exchange_client is None:
            fetched = fetch_cached_bingx_history(store, days=days)
        else:
            fetched = fetch_bingx_history(
                exchange_client,
                store,
                days=days,
                universe_size=12,
            )
        histories = fetched["data"]
        if "BTC/USDT:USDT" not in histories:
            raise RuntimeError("BTC benchmark OHLCV history is unavailable")
        common = {int(row[0]) for row in histories["BTC/USDT:USDT"]}
        for rows in histories.values():
            common &= {int(row[0]) for row in rows}
        timestamps = sorted(common)
        if len(timestamps) < 30 * 24 * 4:
            raise RuntimeError(
                f"Only {len(timestamps)} common completed 15-minute bars are "
                "available; at least 30 days are required"
            )
        common_set = set(timestamps)
        histories = {
            symbol: [row for row in rows if int(row[0]) in common_set]
            for symbol, rows in histories.items()
        }
        prepared = _prepare_backtest_signals(histories, config["weights"])
        train_end = int(len(timestamps) * 0.70)
        validation_end = int(len(timestamps) * 0.85)
        periods = (
            ("training", 60, train_end),
            ("validation", train_end, validation_end),
            ("untouched_test", validation_end, len(timestamps)),
        )

        funding: dict[str, list[dict]] = {}
        funding_errors: dict[str, str] = {}
        if not cached_only and fetch_funding and exchange_client is not None:
            since, until = timestamps[0], timestamps[-1]
            for symbol in histories:
                try:
                    method = getattr(
                        exchange_client.exchange,
                        "fetch_funding_rate_history",
                        None,
                    )
                    if method is None:
                        funding_errors[symbol] = "FUNDING_HISTORY_METHOD_UNAVAILABLE"
                        continue
                    rows = []
                    cursor = since
                    for _ in range(10):
                        page = method(symbol, since=cursor, limit=1000)
                        if not page:
                            break
                        rows.extend(
                            item for item in page
                            if item.get("timestamp") is not None
                            and since <= int(item["timestamp"]) <= until
                        )
                        next_cursor = int(page[-1]["timestamp"]) + 1
                        if next_cursor <= cursor or next_cursor > until:
                            break
                        cursor = next_cursor
                        if len(page) < 1000:
                            break
                    validated, missing = _validate_funding_interval(
                        rows, since, until
                    )
                    if validated is None:
                        funding_errors[symbol] = (
                            "EMPTY_OR_INCOMPLETE_FUNDING_HISTORY"
                            if not missing
                            else f"MISSING_FUNDING_SETTLEMENTS:{len(missing)}"
                        )
                    else:
                        funding[symbol] = validated
                except Exception as exc:
                    funding_errors[symbol] = type(exc).__name__
        else:
            funding_errors["all"] = (
                "Funding unavailable in cached OHLCV-only backtest; "
                "funding costs are marked unknown."
            )

        results: dict[str, dict] = {}
        for config_name, label, exit_mode, tp_pct, sl_pct in RISK_REWARD_CONFIGS:
            strategy_results = {}
            for period_name, start_index, end_index in periods:
                period_metrics = {}
                for variant in VARIANTS:
                    metrics = _simulate(
                        variant,
                        histories,
                        timestamps,
                        start_index,
                        end_index,
                        config,
                        funding,
                        prepared,
                        fee_rate=float(config["paper_taker_fee_rate"]),
                        slippage_bps=float(config["paper_slippage_bps"]),
                        entry_filter="baseline",
                        liquidity_thresholds=None,
                        exit_mode_override=exit_mode,
                        fixed_tp_fraction_override=tp_pct,
                        fixed_sl_fraction_override=sl_pct,
                    )
                    period_metrics[variant] = _risk_reward_period_summary(metrics)
                strategy_results[period_name] = period_metrics
            results[config_name] = {
                "label": label,
                "exit_mode": exit_mode,
                "take_profit_gross_roi_pct": tp_pct,
                "stop_loss_gross_roi_pct": sl_pct,
                "periods": strategy_results,
            }

        report = {
            "created_at": datetime.now(timezone.utc).isoformat(),
            "status": "HISTORICAL_RESEARCH_ONLY",
            "source": (
                "Public/cached BingX perpetual OHLCV retrieved through the existing "
                "BingXHistoryStore; no live or paper positions were opened."
            ),
            "period": {
                "start": datetime.fromtimestamp(
                    timestamps[0] / 1000, timezone.utc
                ).isoformat(),
                "end": datetime.fromtimestamp(
                    timestamps[-1] / 1000, timezone.utc
                ).isoformat(),
                "common_completed_bars": len(timestamps),
                "training_bars": train_end,
                "validation_bars": validation_end - train_end,
                "untouched_test_bars": len(timestamps) - validation_end,
                "training_fraction": 0.70,
                "validation_fraction": 0.15,
                "untouched_fraction": 0.15,
            },
            "execution_assumptions": {
                "leverage": float(config["leverage"]),
                "fee_rate_per_side": float(config["paper_taker_fee_rate"]),
                "slippage_bps_per_side": float(config["paper_slippage_bps"]),
                "ohlc_execution": (
                    "Completed candles enter at the next bar open. "
                    "When TP and SL are both reachable on one candle, STOP is "
                    "assumed first because intrabar price order is unavailable."
                ),
                "funding_errors": funding_errors,
                "funding_unknown_not_zero": True,
            },
            "configurations": results,
            "limitations": [
                "OHLCV cannot reveal intrabar TP/SL touch order.",
                "Missing funding is excluded and never assumed zero.",
                "Historical results do not establish future profitability.",
                "Only one chronological untouched holdout was tested.",
                "No parameter was optimized on the untouched test period.",
            ],
        }
        store.save_risk_reward_report(report)
        return report
    finally:
        store.connection.close()


def run_entry_filter_research(
    exchange_client,
    config: dict,
    *,
    database: str | Path | None = None,
    days: int = 45,
    fetch_funding: bool = True,
) -> dict:
    """Compare research-only entry filters against the original trailing SHORT."""
    database = database or data_path("crypto_short_bot.db")
    store = BingXHistoryStore(database)
    try:
        fetched = fetch_cached_bingx_history(store, days=days)
        histories = fetched["data"]
        if "BTC/USDT:USDT" not in histories:
            raise RuntimeError("BTC benchmark OHLCV history is unavailable")
        common = {int(row[0]) for row in histories["BTC/USDT:USDT"]}
        for rows in histories.values():
            common &= {int(row[0]) for row in rows}
        timestamps = sorted(common)
        if len(timestamps) < 30 * 24 * 4:
            raise RuntimeError(
                f"Only {len(timestamps)} common completed 15-minute bars are "
                "available; at least 30 days are required"
            )
        common_set = set(timestamps)
        histories = {
            symbol: [row for row in rows if int(row[0]) in common_set]
            for symbol, rows in histories.items()
        }
        prepared = _prepare_backtest_signals(histories, config["weights"])
        train_end = int(len(timestamps) * 0.70)
        liquidity_thresholds, liquidity_sample_counts = (
            _training_liquidity_thresholds(
                histories, timestamps, prepared, config, train_end
            )
        )

        funding: dict[str, list[dict]] = {}
        funding_errors: dict[str, str] = {}
        if fetch_funding and exchange_client is not None:
            since, until = timestamps[0], timestamps[-1]
            method = getattr(
                exchange_client.exchange, "fetch_funding_rate_history", None
            )
            if method is None:
                funding_errors["all"] = (
                    "The exchange client does not expose historical funding data."
                )
            else:
                for symbol in histories:
                    try:
                        rates = []
                        cursor = since
                        for _ in range(10):
                            page = method(symbol, since=cursor, limit=1000)
                            if not page:
                                break
                            rates.extend(
                                row for row in page
                                if row.get("timestamp") is not None
                                and since <= int(row["timestamp"]) <= until
                            )
                            next_cursor = int(page[-1]["timestamp"]) + 1
                            if next_cursor <= cursor or next_cursor > until:
                                break
                            cursor = next_cursor
                            if len(page) < 1000:
                                break
                        validated, missing = _validate_funding_interval(
                            rates, since, until
                        )
                        if validated is None:
                            funding_errors[symbol] = (
                                "EMPTY_OR_INCOMPLETE_FUNDING_HISTORY"
                                if not missing
                                else f"MISSING_FUNDING_SETTLEMENTS:{len(missing)}"
                            )
                        else:
                            funding[symbol] = validated
                    except Exception as exc:
                        funding_errors[symbol] = type(exc).__name__
        else:
            funding_errors["all"] = (
                "Funding history was not fetched; costs and net P/L exclude "
                "unknown funding."
            )

        fee_rate = float(config["paper_taker_fee_rate"])
        slippage_bps = float(config["paper_slippage_bps"])
        periods = {
            "training": (60, train_end),
            "out_of_sample": (train_end, len(timestamps)),
        }
        baseline_results = {variant: {} for variant in VARIANTS}
        baseline_cost_analysis = {variant: {} for variant in VARIANTS}
        for variant in VARIANTS:
            for period_name, (start_index, end_index) in periods.items():
                metrics = _simulate(
                    variant,
                    histories,
                    timestamps,
                    start_index,
                    end_index,
                    config,
                    funding,
                    prepared,
                    fee_rate=fee_rate,
                    slippage_bps=slippage_bps,
                )
                baseline_results[variant][period_name] = metrics
                baseline_cost_analysis[variant][period_name] = (
                    _trade_cost_analysis(metrics)
                )

        filter_results = {}
        raw_filter_results = {}
        for period_name, (start_index, end_index) in periods.items():
            filter_results[period_name] = {}
            raw_filter_results[period_name] = {}
            for entry_filter in ENTRY_FILTERS:
                metrics = _simulate(
                    VARIANT_A,
                    histories,
                    timestamps,
                    start_index,
                    end_index,
                    config,
                    funding,
                    prepared,
                    fee_rate=fee_rate,
                    slippage_bps=slippage_bps,
                    entry_filter=entry_filter,
                    liquidity_thresholds=liquidity_thresholds,
                )
                raw_filter_results[period_name][entry_filter] = metrics
                filter_results[period_name][entry_filter] = {
                    "metrics": _research_metrics_summary(metrics),
                    "filter_rejection_reasons": metrics[
                        "filter_rejection_reasons"
                    ],
                    "trade_cost_analysis": _trade_cost_analysis(metrics),
                }
            baseline_metrics = raw_filter_results[period_name]["baseline"]
            for entry_filter in ENTRY_FILTERS:
                filter_results[period_name][entry_filter][
                    "paired_vs_baseline"
                ] = (
                    {"ci_95": None, "probability_b_better": None, "days": 0}
                    if entry_filter == "baseline"
                    else _bootstrap_daily_difference(
                        baseline_metrics,
                        raw_filter_results[period_name][entry_filter],
                    )
                )

        stress_results = {}
        for entry_filter in ENTRY_FILTERS:
            metrics = _simulate(
                VARIANT_A,
                histories,
                timestamps,
                train_end,
                len(timestamps),
                config,
                funding,
                prepared,
                fee_rate=fee_rate * 1.5,
                slippage_bps=slippage_bps * 2.0,
                entry_filter=entry_filter,
                liquidity_thresholds=liquidity_thresholds,
            )
            stress_results[entry_filter] = {
                "metrics": _research_metrics_summary(metrics),
                "filter_rejection_reasons": metrics["filter_rejection_reasons"],
            }

        oos_baseline = filter_results["out_of_sample"]["baseline"]["metrics"]
        oos_filtered = [
            (name, result["metrics"])
            for name, result in filter_results["out_of_sample"].items()
            if name != "baseline"
        ]
        best_filtered = max(
            oos_filtered,
            key=lambda row: row[1]["net_pnl"],
            default=None,
        )
        best_filter_interval = (
            filter_results["out_of_sample"][best_filtered[0]][
                "paired_vs_baseline"
            ]["ci_95"]
            if best_filtered else None
        )
        best_filter_statistically_supported = bool(
            best_filter_interval and best_filter_interval[0] > 0
        )
        all_oos_losing = all(
            metrics["net_pnl"] <= 0
            for metrics in [oos_baseline, *(row[1] for row in oos_filtered)]
        )
        if all_oos_losing:
            if best_filtered and best_filtered[1]["net_pnl"] > oos_baseline["net_pnl"]:
                verdict = (
                    "ALL TESTED RULES LOST; A FILTER REDUCED AGGREGATE LOSS "
                    "IN THIS WINDOW"
                    + (
                        " WITH BOOTSTRAP SUPPORT"
                        if best_filter_statistically_supported
                        else " BUT OUTPERFORMANCE WAS NOT STATISTICALLY SUPPORTED"
                    )
                )
            else:
                verdict = "NEITHER BASELINE NOR TESTED FILTERS WERE PROFITABLE"
        elif best_filtered and best_filtered[1]["net_pnl"] > oos_baseline["net_pnl"]:
            verdict = (
                "FILTERED RESULT IMPROVED IN THIS OUT-OF-SAMPLE WINDOW; "
                "NOT VALIDATED"
            )
        else:
            verdict = "NO FILTER SHOWED A CLEAR OUT-OF-SAMPLE IMPROVEMENT"

        report = {
            "created_at": datetime.now(timezone.utc).isoformat(),
            "verdict": verdict,
            "source": "Previously cached BingX public 15-minute perpetual OHLCV.",
            "period": {
                "start": datetime.fromtimestamp(
                    timestamps[0] / 1000, timezone.utc
                ).isoformat(),
                "end": datetime.fromtimestamp(
                    timestamps[-1] / 1000, timezone.utc
                ).isoformat(),
                "common_completed_bars": len(timestamps),
                "training_bars": train_end,
                "out_of_sample_bars": len(timestamps) - train_end,
                "training_fraction": 0.70,
                "symbols": sorted(histories),
            },
            "scope": {
                "filtered_strategy": VARIANT_A,
                "unchanged_strategies_analyzed": [
                    VARIANT_B, VARIANT_C, VARIANT_D,
                ],
                "execution": (
                    "Research-only historical simulations; no paper or live "
                    "positions, risk state, or trading rules are modified."
                ),
                "signal_counts": (
                    "Filter counts include only baseline-qualified candidates "
                    "observed while simulated risk gates permitted new entries."
                ),
            },
            "filter_definitions": {
                "baseline": "Original Strategy A entry rules without an added filter.",
                "relaxed_confirmation": (
                    "Training-selected research threshold: require an existing "
                    "score of at least 65 instead of the original 75. This is "
                    "an experiment only and is not a promoted strategy."
                ),
                "stronger_confirmation": (
                    "Require an existing score at least 10 points above the "
                    "configured minimum; with the current 75-point minimum this "
                    "requires 85."
                ),
                "relative_liquidity_proxy": (
                    "Reject when the 20-candle median of reported OHLCV volume "
                    "is below that symbol's training-period 25th percentile of "
                    "otherwise eligible Strategy A signals."
                ),
                "cost_to_volatility": (
                    "Reject when estimated round-trip fees and slippage exceed "
                    "25% of trailing 3-hour realized volatility, computed only "
                    "from completed candles available at the signal."
                ),
                "spread_filter": {
                    "status": "NOT TESTABLE",
                    "reason": (
                        "The stored historical dataset has OHLCV only; it has "
                        "no time-matched bid/ask quotes or spread observations."
                    ),
                },
                "thresholds": {
                    "liquidity_volume_25th_percentile_by_symbol": (
                        liquidity_thresholds
                    ),
                    "liquidity_training_signal_counts_by_symbol": (
                        liquidity_sample_counts
                    ),
                    "cost_to_volatility_max_fraction": 0.25,
                    "fee_rate_per_side": fee_rate,
                    "slippage_bps_per_side": slippage_bps,
                },
            },
            "assumptions": {
                "leverage": float(config["leverage"]),
                "position_limit": int(config.get("forward_max_positions", 10)),
                "daily_loss_limit_pct": float(config["daily_loss_limit_pct"]),
                "three_loss_pause_seconds": int(
                    config["losing_streak_pause_seconds"]
                ),
                "fee_rate_per_side": fee_rate,
                "slippage_bps_per_side": slippage_bps,
                "funding_complete_for_all_trades": all(
                    result["out_of_sample"]["funding_data_complete"]
                    for result in baseline_results.values()
                ),
                "funding_errors": funding_errors,
                "volume_limitation": (
                    "Reported OHLCV volume is used only as a within-symbol "
                    "relative proxy. Contract normalization and historical "
                    "market depth are not available in this cache; close × "
                    "volume is not presented as verified quote turnover."
                ),
                "execution_limitations": (
                    "Signals use completed candles and enter at the next candle "
                    "open. Costs are configured estimates, not actual fills. "
                    "Funding is applied only where historical rates were "
                    "successfully retrieved; otherwise it is explicitly unknown."
                ),
            },
            "baseline_trade_analysis": {
                variant: {
                    period_name: {
                        "metrics": _research_metrics_summary(
                            baseline_results[variant][period_name]
                        ),
                        "cost_outcome_analysis": (
                            baseline_cost_analysis[variant][period_name]
                        ),
                    }
                    for period_name in periods
                }
                for variant in VARIANTS
            },
            "filter_comparison": filter_results,
            "higher_cost_out_of_sample_sensitivity": stress_results,
            "best_filtered_out_of_sample": (
                {
                    "filter": best_filtered[0],
                    "net_pnl": best_filtered[1]["net_pnl"],
                    "baseline_net_pnl": oos_baseline["net_pnl"],
                    "improvement": (
                        best_filtered[1]["net_pnl"] - oos_baseline["net_pnl"]
                    ),
                    "paired_vs_baseline": filter_results[
                        "out_of_sample"
                    ][best_filtered[0]]["paired_vs_baseline"],
                    "outperformance_statistically_supported": (
                        best_filter_statistically_supported
                    ),
                    "not_a_validation_or_selection": True,
                }
                if best_filtered else None
            ),
            "limitations": [
                "The candidate universe is based on currently listed cached markets; "
                "delisted assets are missing.",
                "Historical bid/ask spreads and order-book depth are unavailable, "
                "so a spread/liquidity-depth filter cannot be tested.",
                "The volume screen is a relative within-market proxy, not verified "
                "notional liquidity.",
                "A three-hour realized-volatility proxy is not a forecast of "
                "directional reward and cannot establish that a trade is worth "
                "its costs.",
                "The paired block-bootstrap intervals are exploratory, cover a "
                "short holdout, and are not adjusted for testing three filters; "
                "they do not establish statistically meaningful outperformance.",
                "Unseen data is one chronological holdout from this short sample; "
                "improvement is exploratory and does not establish a durable edge.",
            ],
        }
        store.save_entry_filter_report(report)
        return report
    finally:
        store.connection.close()


def _forward_outcomes(
    candles: list[list],
    entry_index: int,
) -> dict[str, dict] | None:
    if entry_index < 0 or entry_index + max(FORWARD_HORIZONS.values()) > len(candles):
        return None
    entry_price = float(candles[entry_index][1])
    if entry_price <= 0:
        return None
    outcomes = {}
    for label, bars in FORWARD_HORIZONS.items():
        window = candles[entry_index:entry_index + bars]
        if len(window) != bars:
            return None
        closing_price = float(window[-1][4])
        lows = [float(row[3]) for row in window]
        highs = [float(row[2]) for row in window]
        outcomes[label] = {
            "forward_return_pct": (closing_price / entry_price - 1.0) * 100.0,
            "short_favorable_move_pct": max(
                0.0, (entry_price - min(lows)) / entry_price * 100.0
            ),
            "short_adverse_move_pct": max(
                0.0, (max(highs) - entry_price) / entry_price * 100.0
            ),
        }
    return outcomes


def _predictive_metrics(events: list[dict]) -> dict:
    horizons = {}
    for label in FORWARD_HORIZONS:
        returns = np.asarray([
            float(event["outcomes"][label]["forward_return_pct"])
            for event in events
        ], dtype=float)
        favorable = np.asarray([
            float(event["outcomes"][label]["short_favorable_move_pct"])
            for event in events
        ], dtype=float)
        adverse = np.asarray([
            float(event["outcomes"][label]["short_adverse_move_pct"])
            for event in events
        ], dtype=float)
        horizons[label] = {
            "observations": len(returns),
            "short_directional_accuracy_pct": (
                float(np.mean(returns < 0) * 100.0) if len(returns) else None
            ),
            "downward_moves": int(np.sum(returns < 0)),
            "upward_or_flat_moves": int(np.sum(returns >= 0)),
            "average_forward_return_pct": (
                float(np.mean(returns)) if len(returns) else None
            ),
            "median_forward_return_pct": (
                float(np.median(returns)) if len(returns) else None
            ),
            "mean_short_favorable_move_pct": (
                float(np.mean(favorable)) if len(favorable) else None
            ),
            "median_short_favorable_move_pct": (
                float(np.median(favorable)) if len(favorable) else None
            ),
            "mean_short_adverse_move_pct": (
                float(np.mean(adverse)) if len(adverse) else None
            ),
            "median_short_adverse_move_pct": (
                float(np.median(adverse)) if len(adverse) else None
            ),
        }
    return {
        "observations": len(events),
        "symbols": len({event["symbol"] for event in events}),
        "four_hour_time_blocks": len({
            int(event["entry_at_ms"]) // (4 * 60 * 60 * 1000)
            for event in events
        }),
        "horizons": horizons,
    }


def _select_non_overlapping_events(events: list[dict]) -> list[dict]:
    selected = []
    last_entry_by_symbol: dict[str, int] = {}
    for event in sorted(events, key=lambda row: (row["entry_at_ms"], row["symbol"])):
        previous = last_entry_by_symbol.get(event["symbol"])
        if previous is not None and event["entry_at_ms"] - previous < 16 * BAR_MS:
            continue
        selected.append(event)
        last_entry_by_symbol[event["symbol"]] = event["entry_at_ms"]
    return selected


def _group_predictive_events(
    events: list[dict],
    group_key,
) -> dict[str, dict]:
    groups: dict[str, list[dict]] = {}
    for event in events:
        groups.setdefault(str(group_key(event)), []).append(event)
    return {
        group: _predictive_metrics(rows)
        for group, rows in sorted(groups.items())
    }


def _paired_block_bootstrap(
    signal_events: list[dict],
    baseline_events: list[dict],
    horizon: str,
    *,
    iterations: int = 3000,
    minimum_days: int = 20,
    block_days: int = 3,
) -> dict:
    signal_daily: dict[str, list[float]] = {}
    baseline_daily: dict[str, list[float]] = {}
    for event in signal_events:
        day = datetime.fromtimestamp(
            event["entry_at_ms"] / 1000, timezone.utc
        ).date().isoformat()
        signal_daily.setdefault(day, []).append(
            float(event["outcomes"][horizon]["forward_return_pct"])
        )
    for event in baseline_events:
        day = datetime.fromtimestamp(
            event["entry_at_ms"] / 1000, timezone.utc
        ).date().isoformat()
        baseline_daily.setdefault(day, []).append(
            float(event["outcomes"][horizon]["forward_return_pct"])
        )
    days = sorted(set(signal_daily) & set(baseline_daily))
    if len(days) < minimum_days:
        return {
            "ci_95_mean_return_difference_pct": None,
            "probability_signal_short_better": None,
            "paired_days": len(days),
            "status": "INSUFFICIENT INDEPENDENT DAYS",
        }
    differences = np.asarray(
        [
            np.mean(signal_daily[day]) - np.mean(baseline_daily[day])
            for day in days
        ],
        dtype=float,
    )
    rng = np.random.default_rng(42)
    block_count = (len(differences) + block_days - 1) // block_days
    samples = []
    for _ in range(iterations):
        chosen = []
        for _ in range(block_count):
            start = int(rng.integers(0, len(differences)))
            chosen.extend(
                differences[(start + np.arange(block_days)) % len(differences)]
            )
        samples.append(float(np.mean(chosen[:len(differences)])))
    lower, upper = np.percentile(samples, [2.5, 97.5])
    return {
        "ci_95_mean_return_difference_pct": [float(lower), float(upper)],
        "probability_signal_short_better": float(
            np.mean(np.asarray(samples) < 0)
        ),
        "paired_days": len(days),
        "status": "EXPLORATORY BLOCK BOOTSTRAP",
    }


def _contiguous_timestamp_segments(timestamps: list[int]) -> list[list[int]]:
    segments: list[list[int]] = []
    current: list[int] = []
    for timestamp in timestamps:
        if current and timestamp - current[-1] != BAR_MS:
            segments.append(current)
            current = []
        current.append(timestamp)
    if current:
        segments.append(current)
    return segments


def _btc_regime(candles: list[list], index: int) -> tuple[str, float]:
    change_pct = (
        float(candles[index][4]) / float(candles[index - 96][4]) - 1.0
    ) * 100.0
    if change_pct <= -1.0:
        return "BTC_24H_BEARISH", change_pct
    if change_pct >= 1.0:
        return "BTC_24H_BULLISH", change_pct
    return "BTC_24H_SIDEWAYS", change_pct


def _evaluate_predictive_holdout(
    histories: dict[str, list[list]],
    *,
    event_start_exclusive: int,
    outcome_end_exclusive: int,
    config: dict,
) -> dict:
    if "BTC/USDT:USDT" not in histories:
        raise RuntimeError("BTC benchmark OHLCV history is unavailable")
    timestamp_sets = {
        symbol: {int(row[0]) for row in rows}
        for symbol, rows in histories.items()
    }
    common = set.intersection(*timestamp_sets.values()) if timestamp_sets else set()
    segments = _contiguous_timestamp_segments(sorted(common))
    all_signals = {
        STRATEGY_A: [],
        STRATEGY_B: [],
    }
    qualified_count = {STRATEGY_A: 0, STRATEGY_B: 0}
    incomplete_horizon_count = {STRATEGY_A: 0, STRATEGY_B: 0}
    market_baseline = []
    segment_summaries = []
    minimum_score = float(config["minimum_entry_score"])
    weights = config["weights"]
    processed_timestamps = 0

    for segment_number, segment_timestamps in enumerate(segments):
        if len(segment_timestamps) < 97:
            continue
        segment_set = set(segment_timestamps)
        segment_histories = {
            symbol: [
                row for row in rows if int(row[0]) in segment_set
            ]
            for symbol, rows in histories.items()
        }
        prepared = _prepare_backtest_signals(segment_histories, weights)
        index_by_timestamp = {
            timestamp: index
            for index, timestamp in enumerate(segment_timestamps)
        }
        processed_timestamps += sum(
            event_start_exclusive < timestamp + BAR_MS
            < outcome_end_exclusive
            for timestamp in segment_timestamps
        )
        signal_indices = range(96, len(segment_timestamps))
        segment_signal_count = {STRATEGY_A: 0, STRATEGY_B: 0}

        for index in signal_indices:
            signal_candle_timestamp = int(segment_timestamps[index])
            entry_timestamp = signal_candle_timestamp + BAR_MS
            if signal_candle_timestamp <= event_start_exclusive:
                continue
            if entry_timestamp >= outcome_end_exclusive:
                continue

            btc_candles = segment_histories["BTC/USDT:USDT"]
            regime, btc_24h_change = _btc_regime(btc_candles, index)
            candidates = []
            for symbol in segment_histories:
                detail = prepared[STRATEGY_A][symbol][index]
                candidates.append(
                    (detail["change"], float(detail["score"]), symbol, detail)
                )
            candidates.sort(key=lambda row: row[0])
            top_losers = []
            for change, score, symbol, detail in candidates[:10]:
                if (
                    change < 0
                    and score >= minimum_score
                    and not detail["reasons"]
                ):
                    top_losers.append((symbol, detail))

            bearish_continuations = [
                (symbol, prepared[STRATEGY_B][symbol][index])
                for symbol in segment_histories
                if (
                    not prepared[STRATEGY_B][symbol][index]["reasons"]
                    and prepared[STRATEGY_B][symbol][index]["score"] >= minimum_score
                )
            ]
            for family, qualifying in (
                (STRATEGY_A, top_losers),
                (STRATEGY_B, bearish_continuations),
            ):
                for symbol, detail in qualifying:
                    qualified_count[family] += 1
                    segment_signal_count[family] += 1
                    if entry_timestamp + 16 * BAR_MS > outcome_end_exclusive:
                        incomplete_horizon_count[family] += 1
                        continue
                    candles = segment_histories[symbol]
                    outcomes = _forward_outcomes(candles, index + 1)
                    if outcomes is None:
                        incomplete_horizon_count[family] += 1
                        continue
                    all_signals[family].append(
                        {
                            "strategy_family": family,
                            "symbol": symbol,
                            "signal_candle_timestamp_ms": signal_candle_timestamp,
                            "signal_at": datetime.fromtimestamp(
                                entry_timestamp / 1000, timezone.utc
                            ).isoformat(),
                            "entry_at_ms": entry_timestamp,
                            "entry_price": float(candles[index + 1][1]),
                            "entry_score": float(detail["score"]),
                            "change_24h_pct": float(detail["change"]),
                            "btc_24h_change_pct": btc_24h_change,
                            "market_regime": regime,
                            "segment": segment_number,
                            "outcomes": outcomes,
                        }
                    )

        first_control_index = 96
        while first_control_index + 16 <= len(segment_timestamps):
            control_entry_timestamp = int(
                segment_timestamps[first_control_index]
            )
            if (
                control_entry_timestamp > event_start_exclusive
                and control_entry_timestamp + 16 * BAR_MS
                <= outcome_end_exclusive
            ):
                regime, btc_24h_change = _btc_regime(
                    segment_histories["BTC/USDT:USDT"],
                    first_control_index,
                )
                for symbol, candles in segment_histories.items():
                    outcomes = _forward_outcomes(candles, first_control_index)
                    if outcomes is None:
                        continue
                    market_baseline.append(
                        {
                            "strategy_family": "MARKET_REGIME_BASELINE",
                            "symbol": symbol,
                            "signal_candle_timestamp_ms": control_entry_timestamp,
                            "signal_at": datetime.fromtimestamp(
                                control_entry_timestamp / 1000, timezone.utc
                            ).isoformat(),
                            "entry_at_ms": control_entry_timestamp,
                            "entry_price": float(candles[first_control_index][1]),
                            "entry_score": None,
                            "change_24h_pct": None,
                            "btc_24h_change_pct": btc_24h_change,
                            "market_regime": regime,
                            "segment": segment_number,
                            "outcomes": outcomes,
                        }
                    )
            first_control_index += 16
        segment_summaries.append(
            {
                "segment": segment_number,
                "start": datetime.fromtimestamp(
                    segment_timestamps[0] / 1000, timezone.utc
                ).isoformat(),
                "end": datetime.fromtimestamp(
                    segment_timestamps[-1] / 1000, timezone.utc
                ).isoformat(),
                "bars": len(segment_timestamps),
                "signals": segment_signal_count,
            }
        )

    family_results = {}
    non_overlapping_by_family = {}
    selected_keys_by_family = {}
    for family, events in all_signals.items():
        independent = _select_non_overlapping_events(events)
        selected_keys = {
            (event["symbol"], event["signal_candle_timestamp_ms"])
            for event in independent
        }
        selected_keys_by_family[family] = selected_keys
        non_overlapping_by_family[family] = independent
        score_bands = {
            "75-79.99": [
                event for event in independent
                if 75 <= event["entry_score"] < 80
            ],
            "80-89.99": [
                event for event in independent
                if 80 <= event["entry_score"] < 90
            ],
            "90_plus": [
                event for event in independent if event["entry_score"] >= 90
            ],
        }
        family_results[family] = {
            "qualified_signals": qualified_count[family],
            "signals_with_complete_four_hour_followup": len(events),
            "signals_without_complete_followup": incomplete_horizon_count[family],
            "overlapping_descriptive_metrics": _predictive_metrics(events),
            "non_overlapping_metrics": _predictive_metrics(independent),
            "by_score_band_non_overlapping": {
                band: _predictive_metrics(rows)
                for band, rows in score_bands.items()
            },
            "by_btc_market_regime_non_overlapping": _group_predictive_events(
                independent, lambda event: event["market_regime"]
            ),
            "individual_signals": [
                {
                    **event,
                    "independent_observation": (
                        event["symbol"],
                        event["signal_candle_timestamp_ms"],
                    ) in selected_keys,
                }
                for event in events
            ],
        }

    independent_baseline = _select_non_overlapping_events(market_baseline)
    baseline_by_regime = _group_predictive_events(
        independent_baseline, lambda event: event["market_regime"]
    )
    no_skill = {
        horizon: {
            "short_directional_accuracy_pct": 50.0,
            "average_forward_return_pct": 0.0,
            "description": "Coin-flip direction and zero mean return.",
        }
        for horizon in FORWARD_HORIZONS
    }
    for family in (STRATEGY_A, STRATEGY_B):
        signal_events = non_overlapping_by_family[family]
        comparisons = {}
        signal_by_regime = _group_predictive_events(
            signal_events, lambda event: event["market_regime"]
        )
        for regime, signal_metrics in signal_by_regime.items():
            baseline_metrics = baseline_by_regime.get(regime)
            if baseline_metrics is None:
                continue
            comparisons[regime] = {}
            for horizon in FORWARD_HORIZONS:
                signal_horizon = signal_metrics["horizons"][horizon]
                baseline_horizon = baseline_metrics["horizons"][horizon]
                comparisons[regime][horizon] = {
                    "signal_short_accuracy_pct": (
                        signal_horizon["short_directional_accuracy_pct"]
                    ),
                    "regime_baseline_short_accuracy_pct": (
                        baseline_horizon["short_directional_accuracy_pct"]
                    ),
                    "accuracy_difference_percentage_points": (
                        signal_horizon["short_directional_accuracy_pct"]
                        - baseline_horizon["short_directional_accuracy_pct"]
                        if signal_horizon["short_directional_accuracy_pct"] is not None
                        and baseline_horizon["short_directional_accuracy_pct"] is not None
                        else None
                    ),
                    "signal_average_return_pct": (
                        signal_horizon["average_forward_return_pct"]
                    ),
                    "regime_baseline_average_return_pct": (
                        baseline_horizon["average_forward_return_pct"]
                    ),
                    "average_return_difference_pct": (
                        signal_horizon["average_forward_return_pct"]
                        - baseline_horizon["average_forward_return_pct"]
                        if signal_horizon["average_forward_return_pct"] is not None
                        and baseline_horizon["average_forward_return_pct"] is not None
                        else None
                    ),
                    "short_edge_vs_regime_baseline_pct": (
                        baseline_horizon["average_forward_return_pct"]
                        - signal_horizon["average_forward_return_pct"]
                        if signal_horizon["average_forward_return_pct"] is not None
                        and baseline_horizon["average_forward_return_pct"] is not None
                        else None
                    ),
                }
        family_results[family]["signal_vs_regime_baseline"] = comparisons
        family_results[family]["paired_daily_block_bootstrap_vs_baseline"] = {
            horizon: _paired_block_bootstrap(
                signal_events, independent_baseline, horizon
            )
            for horizon in FORWARD_HORIZONS
        }

    return {
        "common_contiguous_segments": segment_summaries,
        "continuous_bars_processed": processed_timestamps,
        "family_results": family_results,
        "no_skill_baseline": no_skill,
        "market_regime_baseline": {
            "selection": (
                "For each contiguous segment, a passive next-open short observation "
                "for every available market every 16 bars (4 hours), grouped by the "
                "BTC 24-hour return regime. Observations do not overlap per market."
            ),
            "non_overlapping_metrics": _predictive_metrics(independent_baseline),
            "by_btc_market_regime": baseline_by_regime,
        },
        "independent_baseline_observations": independent_baseline,
    }


def _previous_research_boundaries(store: BingXHistoryStore) -> tuple[int, int, list[str]]:
    reports = [
        store.latest_report(),
        store.latest_direction_report(),
        store.latest_entry_filter_report(),
    ]
    starts = []
    ends = []
    symbols = []
    for report in reports:
        if not report:
            continue
        period = report.get("period", {})
        if period.get("start"):
            starts.append(datetime.fromisoformat(
                str(period["start"]).replace("Z", "+00:00")
            ).astimezone(timezone.utc))
        if period.get("end"):
            ends.append(datetime.fromisoformat(
                str(period["end"]).replace("Z", "+00:00")
            ).astimezone(timezone.utc))
        symbols.extend(
            report.get("period", {}).get("symbols", [])
            or report.get("universe", {}).get("symbols_with_data", [])
        )
    if not starts or not ends:
        raise RuntimeError(
            "No prior historical comparison boundaries are available to freeze "
            "the unused holdout periods."
        )
    return (
        _utc_ms(min(starts)),
        _utc_ms(max(ends)),
        sorted(set(symbols)),
    )


def _historical_coverage(
    rows_by_symbol: dict[str, list[list]],
    requested_start: int,
    requested_end: int,
) -> dict[str, dict]:
    coverage = {}
    first_expected = ((requested_start + BAR_MS - 1) // BAR_MS) * BAR_MS
    last_expected = ((requested_end - BAR_MS) // BAR_MS) * BAR_MS
    expected_count = (
        max(0, (last_expected - first_expected) // BAR_MS + 1)
        if last_expected >= first_expected else 0
    )
    for symbol, rows in rows_by_symbol.items():
        timestamps = sorted(
            int(row[0]) for row in rows
            if requested_start <= int(row[0]) < requested_end
        )
        gaps = []
        cursor = first_expected
        for timestamp in timestamps:
            if timestamp > cursor and len(gaps) < 20:
                gaps.append({
                    "start": datetime.fromtimestamp(
                        cursor / 1000, timezone.utc
                    ).isoformat(),
                    "end": datetime.fromtimestamp(
                        (timestamp - BAR_MS) / 1000, timezone.utc
                    ).isoformat(),
                    "missing_bars": (timestamp - cursor) // BAR_MS,
                })
            cursor = max(cursor, timestamp + BAR_MS)
        if cursor <= last_expected and len(gaps) < 20:
            gaps.append({
                "start": datetime.fromtimestamp(
                    cursor / 1000, timezone.utc
                ).isoformat(),
                "end": datetime.fromtimestamp(
                    last_expected / 1000, timezone.utc
                ).isoformat(),
                "missing_bars": (last_expected - cursor) // BAR_MS + 1,
            })
        coverage[symbol] = {
            "observed_candles": len(timestamps),
            "expected_candles": expected_count,
            "missing_candles": max(0, expected_count - len(timestamps)),
            "first_observed": (
                datetime.fromtimestamp(
                    timestamps[0] / 1000, timezone.utc
                ).isoformat()
                if timestamps else None
            ),
            "last_observed": (
                datetime.fromtimestamp(
                    timestamps[-1] / 1000, timezone.utc
                ).isoformat()
                if timestamps else None
            ),
            "reported_gap_ranges_capped_at_20": gaps,
        }
    return coverage


def run_signal_predictive_research(
    exchange_client,
    config: dict,
    *,
    database: str | Path | None = None,
    history_days: int = 90,
) -> dict:
    """Fetch public OHLCV and test frozen entry signals on untouched time windows."""
    database = database or data_path("crypto_short_bot.db")
    if exchange_client is None:
        raise ValueError("an exchange client is required for public OHLCV retrieval")
    store = BingXHistoryStore(database)
    try:
        first_test_start, last_test_end, symbols = _previous_research_boundaries(store)
        if not symbols:
            raise RuntimeError("The previous research market universe is unavailable")

        now = datetime.now(timezone.utc)
        now_ms = _utc_ms(now)
        requested_start = (
            _utc_ms(now - timedelta(days=history_days)) // BAR_MS
        ) * BAR_MS
        fetch_start = requested_start - 100 * BAR_MS
        requested_end = now_ms
        fetched_counts: dict[str, int] = {}
        download_errors: dict[str, str] = {}
        exchange = exchange_client.exchange
        request = getattr(exchange_client, "_request", None)
        if not callable(request):
            raise RuntimeError(
                "The exchange client does not provide bounded request retries"
            )
        max_pages = max(
            1,
            (history_days * 24 * 60 // 15 + 999) // 1000 + 2,
        )
        last_complete_candle = (
            (now_ms // BAR_MS) * BAR_MS - BAR_MS
        )
        expected_candles = (
            max(0, (last_complete_candle - fetch_start) // BAR_MS + 1)
            if last_complete_candle >= fetch_start else 0
        )
        for symbol in symbols:
            cached = [
                row for row in store.candles(
                    symbol, fetch_start, requested_end
                )
                if _is_complete(int(row[0]), now_ms)
            ]
            cached_timestamps = [int(row[0]) for row in cached]
            if (
                expected_candles > 0
                and len(cached_timestamps) == expected_candles
                and all(
                    current - previous == BAR_MS
                    for previous, current in zip(
                        cached_timestamps, cached_timestamps[1:]
                    )
                )
                and cached_timestamps[0] == fetch_start
                and cached_timestamps[-1] == last_complete_candle
            ):
                fetched_counts[symbol] = 0
                continue
            collected: dict[int, list] = {}
            cursor = fetch_start
            try:
                for _ in range(max_pages):
                    page = request(
                        exchange.fetch_ohlcv,
                        symbol,
                        timeframe=TIMEFRAME,
                        since=cursor,
                        limit=1000,
                    )
                    if not page:
                        break
                    for candle in page:
                        timestamp = int(candle[0])
                        if (
                            fetch_start <= timestamp < requested_end
                            and _is_complete(timestamp, now_ms)
                        ):
                            collected[timestamp] = candle
                    next_cursor = max(int(candle[0]) for candle in page) + BAR_MS
                    if next_cursor <= cursor or next_cursor >= requested_end:
                        break
                    cursor = next_cursor
                    if len(page) < 1000:
                        break
                if collected:
                    store.save_candles(
                        symbol,
                        [collected[timestamp] for timestamp in sorted(collected)],
                    )
                fetched_counts[symbol] = len(collected)
            except Exception as exc:
                download_errors[symbol] = type(exc).__name__
                fetched_counts[symbol] = len(collected)
                if collected:
                    store.save_candles(
                        symbol,
                        [collected[timestamp] for timestamp in sorted(collected)],
                    )

        rows_by_symbol = {
            symbol: [
                row for row in store.candles(symbol, fetch_start, requested_end)
                if _is_complete(int(row[0]), now_ms)
            ]
            for symbol in symbols
        }
        coverage = _historical_coverage(
            rows_by_symbol, requested_start, requested_end
        )
        timestamp_sets = [
            {int(row[0]) for row in rows}
            for rows in rows_by_symbol.values()
        ]
        common_timestamps = (
            sorted(set.intersection(*timestamp_sets))
            if timestamp_sets and all(timestamp_sets)
            else []
        )
        if not common_timestamps:
            raise RuntimeError(
                "No shared complete OHLCV timestamps exist for the frozen market "
                "universe."
            )
        common_start = common_timestamps[0]
        requested_common_timestamps = [
            timestamp for timestamp in common_timestamps
            if timestamp >= requested_start
        ]
        common_end_exclusive = common_timestamps[-1] + BAR_MS
        common_set = set(common_timestamps)

        histories = {
            symbol: [
                [int(row[0]), *map(float, row[1:])]
                for row in rows
                if int(row[0]) in common_set
            ]
            for symbol, rows in rows_by_symbol.items()
        }
        archive_end = min(
            datetime.fromtimestamp(first_test_start / 1000, timezone.utc),
            datetime.fromtimestamp(last_test_end / 1000, timezone.utc),
        )
        archive_end_ms = _utc_ms(archive_end)
        archive_result = _evaluate_predictive_holdout(
            histories,
            event_start_exclusive=requested_start,
            outcome_end_exclusive=archive_end_ms,
            config=config,
        )
        forward_result = _evaluate_predictive_holdout(
            histories,
            event_start_exclusive=last_test_end,
            outcome_end_exclusive=common_end_exclusive,
            config=config,
        )

        def summarize_holdout(result: dict) -> dict:
            return {
                family: {
                    "qualified_signals": values["qualified_signals"],
                    "signals_with_complete_four_hour_followup": (
                        values["signals_with_complete_four_hour_followup"]
                    ),
                    "signals_without_complete_followup": (
                        values["signals_without_complete_followup"]
                    ),
                    "overlapping_descriptive_metrics": (
                        values["overlapping_descriptive_metrics"]
                    ),
                    "non_overlapping_metrics": (
                        values["non_overlapping_metrics"]
                    ),
                    "by_score_band_non_overlapping": (
                        values["by_score_band_non_overlapping"]
                    ),
                    "by_btc_market_regime_non_overlapping": (
                        values["by_btc_market_regime_non_overlapping"]
                    ),
                    "signal_vs_regime_baseline": (
                        values["signal_vs_regime_baseline"]
                    ),
                    "paired_daily_block_bootstrap_vs_baseline": (
                        values["paired_daily_block_bootstrap_vs_baseline"]
                    ),
                    "individual_signals": values["individual_signals"],
                }
                for family, values in result["family_results"].items()
            }

        archive_metrics = summarize_holdout(archive_result)
        forward_metrics = summarize_holdout(forward_result)
        archive_event_count = sum(
            metrics["non_overlapping_metrics"]["observations"]
            for metrics in archive_metrics.values()
        )
        forward_event_count = sum(
            metrics["non_overlapping_metrics"]["observations"]
            for metrics in forward_metrics.values()
        )
        forward_block_count = max(
            (
                metrics["non_overlapping_metrics"]["four_hour_time_blocks"]
                for metrics in forward_metrics.values()
            ),
            default=0,
        )
        if forward_event_count == 0 and archive_event_count == 0:
            verdict = "INSUFFICIENT PREDICTIVE SIGNAL OBSERVATIONS"
        elif forward_block_count < 20:
            verdict = "INSUFFICIENT FORWARD OUT-OF-SAMPLE BLOCKS FOR INFERENCE"
        else:
            verdict = "EXPLORATORY RESULTS; NO STRATEGY SELECTED"

        report = {
            "created_at": datetime.now(timezone.utc).isoformat(),
            "verdict": verdict,
            "source": (
                "Public BingX swap OHLCV retrieved through CCXT and merged with "
                "previously stored BingX candles. No price data is synthesized."
            ),
            "frozen_config": {
                "minimum_entry_score": float(config["minimum_entry_score"]),
                "weights": dict(config["weights"]),
                "top_loser_candidate_limit": 10,
                "trailing_activation_gross_roi_pct": float(
                    config["trailing_activation_gross_roi_pct"]
                ),
                "trailing_distance_pct": float(config["trailing_distance_pct"]),
                "emergency_stop_gross_roi_pct": float(
                    config["emergency_stop_gross_roi_pct"]
                ),
                "leverage": float(config["leverage"]),
                "modified_during_research": False,
            },
            "previous_research_boundaries": {
                "first_test_start": datetime.fromtimestamp(
                    first_test_start / 1000, timezone.utc
                ).isoformat(),
                "last_test_end": datetime.fromtimestamp(
                    last_test_end / 1000, timezone.utc
                ).isoformat(),
            },
            "data": {
                "requested_since": datetime.fromtimestamp(
                    requested_start / 1000, timezone.utc
                ).isoformat(),
                "indicator_warmup_since": datetime.fromtimestamp(
                    fetch_start / 1000, timezone.utc
                ).isoformat(),
                "requested_until": now.isoformat(),
                "common_first_candle": datetime.fromtimestamp(
                    common_start / 1000, timezone.utc
                ).isoformat(),
                "common_first_candle_in_requested_range": (
                    datetime.fromtimestamp(
                        requested_common_timestamps[0] / 1000, timezone.utc
                    ).isoformat()
                    if requested_common_timestamps else None
                ),
                "common_last_candle": datetime.fromtimestamp(
                    common_timestamps[-1] / 1000, timezone.utc
                ).isoformat(),
                "symbols": symbols,
                "fetched_new_candles_by_symbol": fetched_counts,
                "download_errors_by_symbol": download_errors,
                "coverage_by_symbol": coverage,
                "common_complete_candles": len(common_timestamps),
                "common_contiguous_segments": len(
                    _contiguous_timestamp_segments(common_timestamps)
                ),
                "data_gaps_are_not_filled": True,
                "survivorship_limitation": (
                    "The universe is inherited from previous reports/current "
                    "exchange listings. Historical delisted-market listings "
                    "cannot be reconstructed from this data source."
                ),
            },
            "cohorts": {
                "previously_unused_archival": {
                    "meaning": (
                        "A fixed-parameter holdout before the earliest timestamp "
                        "used by prior backtests; it is not later than the old test."
                    ),
                    "period_start": datetime.fromtimestamp(
                        max(requested_start, common_start) / 1000, timezone.utc
                    ).isoformat(),
                    "period_end_exclusive": datetime.fromtimestamp(
                        archive_end_ms / 1000, timezone.utc
                    ).isoformat(),
                    "baseline": {
                        "no_skill": archive_result["no_skill_baseline"],
                        "market_regime": archive_result["market_regime_baseline"],
                    },
                    "segments": archive_result["common_contiguous_segments"],
                    "continuous_bars_processed": (
                        archive_result["continuous_bars_processed"]
                    ),
                    "strategies": archive_metrics,
                },
                "forward_after_previous_test": {
                    "meaning": (
                        "Strictly later than the last prior comparison period; "
                        "this is the true forward holdout."
                    ),
                    "period_start_exclusive": datetime.fromtimestamp(
                        last_test_end / 1000, timezone.utc
                    ).isoformat(),
                    "period_end": datetime.fromtimestamp(
                        common_timestamps[-1] / 1000, timezone.utc
                    ).isoformat(),
                    "baseline": {
                        "no_skill": forward_result["no_skill_baseline"],
                        "market_regime": forward_result["market_regime_baseline"],
                    },
                    "segments": forward_result["common_contiguous_segments"],
                    "continuous_bars_processed": (
                        forward_result["continuous_bars_processed"]
                    ),
                    "non_overlapping_four_hour_blocks": forward_block_count,
                    "strategies": forward_metrics,
                },
            },
            "method": {
                "entry_price": (
                    "The next completed-candle interval's open after the signal "
                    "bar closes; no signal-bar-close fill is assumed."
                ),
                "horizons": {
                    label: {"bars": bars, "minutes": bars * 15}
                    for label, bars in FORWARD_HORIZONS.items()
                },
                "short_success": "Forward close return below zero.",
                "favorable_adverse": (
                    "Maximum underlying-price move from next-bar entry open over "
                    "the horizon; favorable is downward and adverse is upward."
                ),
                "market_regime": (
                    "BTC 24-hour return at decision time: bearish <= -1%, "
                    "bullish >= +1%, otherwise sideways."
                ),
                "overlap_control": (
                    "Every eligible signal is recorded descriptively. Primary "
                    "metrics select at most one observation per symbol per 16 "
                    "bars (4h); the market baseline is sampled at 4h intervals. "
                    "Cross-market dependence is clustered by calendar day for "
                    "the exploratory block bootstrap."
                ),
                "statistical_inference": (
                    "Paired 3-day circular block bootstrap of daily mean-return "
                    "differences; intervals withheld with fewer than 20 paired "
                    "days. This is exploratory and not adjusted across horizons "
                    "or strategy families."
                ),
                "execution_costs": (
                    "This is a forward-price signal-quality study, not a P&L "
                    "backtest; fees, funding, leverage, and stops are not applied "
                    "to directional return metrics."
                ),
            },
            "limitations": [
                "The archived pre-test holdout is useful additional evidence but "
                "is earlier than the prior test period; only the forward cohort "
                "is strictly later than all previous comparisons.",
                "The forward period is bounded by the latest available complete "
                "BingX candles and may contain too few independent 4-hour blocks.",
                "Signal windows and regimes are based on a current-market universe; "
                "historical listings and delisted assets are unavailable.",
                "No overlapping or missing OHLCV bars are fabricated; affected "
                "segments and incomplete 4-hour outcomes are excluded.",
                "Forward price movement does not establish executable profitability "
                "after spread, fees, funding, slippage, or protective exits.",
            ],
        }
        store.save_predictive_report(report)
        return report
    finally:
        store.connection.close()
