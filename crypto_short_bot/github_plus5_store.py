from __future__ import annotations

import json
import sqlite3
import uuid
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .storage import connect_database, connect_read_only_database


PLUS5_DATABASE_NAME = "strategy_plus5_cloud.db"
BAR_MILLISECONDS = 15 * 60 * 1000
INITIAL_CAPITAL_USD = 8.0
MAXIMUM_CAPITAL_USD = 10.0
RECENT_REJECTION_SAMPLE_SIZE = 100


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _rejection_label(reason: str) -> str:
    lowered = reason.lower()
    if "bitcoin 1-hour trend is not bearish" in lowered:
        return "BTC 1H bearish trend filter"
    if "bitcoin market context is not bearish" in lowered:
        return "BTC bearish market-context filter"
    rsi_prefix = "15-minute rsi is outside the "
    if lowered.startswith(rsi_prefix):
        band = reason[len(rsi_prefix):].removesuffix(" strategy band")
        return f"15m RSI outside {band}"
    score_prefix = "score below minimum "
    if lowered.startswith(score_prefix):
        return f"Score below {reason[len(score_prefix):]}"
    return reason


def initialize_cloud_database(
    path: str | Path,
    *,
    config_hash: str,
    parameters: dict[str, Any],
) -> sqlite3.Connection:
    Path(path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
    connection = connect_database(path)
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS cloud_plus5_metadata (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS cloud_plus5_account (
            id INTEGER PRIMARY KEY CHECK(id=1),
            active_capital REAL NOT NULL,
            saved_profits REAL NOT NULL,
            peak_equity REAL NOT NULL,
            maximum_drawdown_pct REAL NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS cloud_plus5_positions (
            position_id TEXT PRIMARY KEY,
            symbol TEXT NOT NULL UNIQUE,
            entry_at TEXT NOT NULL,
            entry_candle_ms INTEGER NOT NULL,
            last_checked_candle_ms INTEGER NOT NULL,
            entry_price REAL NOT NULL,
            size REAL NOT NULL,
            margin REAL NOT NULL,
            leverage REAL NOT NULL,
            entry_score REAL NOT NULL,
            fee_rate REAL NOT NULL,
            slippage_bps REAL NOT NULL,
            entry_fee REAL NOT NULL,
            entry_slippage REAL NOT NULL,
            stop_price REAL NOT NULL,
            take_profit_price REAL NOT NULL,
            source_signals TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS cloud_plus5_trades (
            position_id TEXT PRIMARY KEY,
            symbol TEXT NOT NULL,
            entry_at TEXT NOT NULL,
            exit_at TEXT NOT NULL,
            entry_candle_ms INTEGER NOT NULL,
            exit_candle_ms INTEGER NOT NULL,
            entry_price REAL NOT NULL,
            exit_price REAL NOT NULL,
            size REAL NOT NULL,
            margin REAL NOT NULL,
            leverage REAL NOT NULL,
            entry_score REAL NOT NULL,
            exit_reason TEXT NOT NULL,
            gross_pnl REAL NOT NULL,
            fees REAL NOT NULL,
            slippage REAL NOT NULL,
            funding REAL,
            net_pnl REAL NOT NULL,
            net_roi_pct REAL NOT NULL,
            estimated_expenses REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS cloud_plus5_daily_risk (
            utc_date TEXT PRIMARY KEY,
            starting_equity REAL NOT NULL,
            realized_pnl REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS cloud_plus5_signals (
            symbol TEXT NOT NULL,
            source_candle_ms INTEGER NOT NULL,
            observed_at TEXT NOT NULL,
            score REAL NOT NULL,
            eligible INTEGER NOT NULL,
            decision TEXT NOT NULL,
            position_id TEXT,
            PRIMARY KEY(symbol,source_candle_ms)
        );
        CREATE TABLE IF NOT EXISTS cloud_plus5_scan_runs (
            run_id TEXT PRIMARY KEY,
            observed_at TEXT NOT NULL,
            status TEXT NOT NULL,
            observations INTEGER NOT NULL,
            entries_approved INTEGER NOT NULL,
            entries_rejected INTEGER NOT NULL,
            error TEXT NOT NULL
        );
        """
    )
    existing_hash = connection.execute(
        "SELECT value FROM cloud_plus5_metadata WHERE key='config_hash'"
    ).fetchone()
    if existing_hash and existing_hash[0] != config_hash:
        connection.close()
        raise ValueError(
            "cloud Plus5 database was initialized with a different frozen config"
        )
    connection.execute(
        "INSERT OR IGNORE INTO cloud_plus5_metadata(key,value) VALUES('config_hash',?)",
        (config_hash,),
    )
    connection.execute(
        "INSERT OR IGNORE INTO cloud_plus5_metadata(key,value) "
        "VALUES('parameters_json',?)",
        (json.dumps(parameters, sort_keys=True, allow_nan=False),),
    )
    connection.execute(
        "INSERT OR IGNORE INTO cloud_plus5_account "
        "(id,active_capital,saved_profits,peak_equity,maximum_drawdown_pct,updated_at) "
        "VALUES(1,8.0,0.0,8.0,0.0,?)",
        (_utc_now(),),
    )
    realized_net_pnl = float(
        connection.execute(
            "SELECT COALESCE(SUM(net_pnl),0) FROM cloud_plus5_trades"
        ).fetchone()[0]
    )
    open_margin = float(
        connection.execute(
            "SELECT COALESCE(SUM(margin),0) FROM cloud_plus5_positions"
        ).fetchone()[0]
    )
    available = INITIAL_CAPITAL_USD + realized_net_pnl - open_margin
    if available >= MAXIMUM_CAPITAL_USD:
        active = MAXIMUM_CAPITAL_USD
        saved = max(0.0, available - MAXIMUM_CAPITAL_USD)
    else:
        active = max(0.0, available)
        saved = 0.0
    account = connection.execute(
        "SELECT peak_equity,maximum_drawdown_pct FROM cloud_plus5_account WHERE id=1"
    ).fetchone()
    peak = max(float(account[0]), INITIAL_CAPITAL_USD + realized_net_pnl)
    connection.execute(
        "UPDATE cloud_plus5_account SET active_capital=?,saved_profits=?,"
        "peak_equity=?,updated_at=? WHERE id=1",
        (active, saved, peak, _utc_now()),
    )
    connection.commit()
    return connection


def verify_cloud_database(
    path: str | Path,
    *,
    expected_config_hash: str,
    expected_parameters: dict[str, Any] | None = None,
) -> None:
    try:
        connection = connect_read_only_database(path)
    except sqlite3.Error as exc:
        raise ValueError("cloud Plus5 database is unreadable") from exc
    try:
        integrity = connection.execute("PRAGMA integrity_check").fetchone()
        if not integrity or integrity[0] != "ok":
            raise ValueError("cloud Plus5 database failed SQLite integrity check")
        metadata = dict(
            connection.execute(
                "SELECT key,value FROM cloud_plus5_metadata"
            ).fetchall()
        )
        if metadata.get("config_hash") != expected_config_hash:
            raise ValueError("cloud Plus5 database strategy hash does not match")
        parameters = json.loads(metadata.get("parameters_json", "null"))
        if not isinstance(parameters, dict):
            raise ValueError("cloud Plus5 database has invalid strategy parameters")
        if expected_parameters is not None and parameters != expected_parameters:
            raise ValueError("cloud Plus5 database parameters do not match its freeze")
        if not connection.execute(
            "SELECT 1 FROM cloud_plus5_account WHERE id=1"
        ).fetchone():
            raise ValueError("cloud Plus5 database is missing account state")
    except sqlite3.Error as exc:
        raise ValueError("cloud Plus5 database is unreadable") from exc
    finally:
        connection.close()


def reconcile_cloud_plus5_capital(
    connection: sqlite3.Connection,
    *,
    initial_capital: float = INITIAL_CAPITAL_USD,
    maximum_capital: float = MAXIMUM_CAPITAL_USD,
    tolerance: float = 1e-6,
) -> dict[str, float]:
    account = connection.execute(
        "SELECT active_capital,saved_profits FROM cloud_plus5_account WHERE id=1"
    ).fetchone()
    if not account:
        raise ValueError("cloud Plus5 account row is missing")
    active = float(account[0])
    saved = float(account[1])
    open_margin = float(
        connection.execute(
            "SELECT COALESCE(SUM(margin),0) FROM cloud_plus5_positions"
        ).fetchone()[0]
    )
    realized_net_pnl = float(
        connection.execute(
            "SELECT COALESCE(SUM(net_pnl),0) FROM cloud_plus5_trades"
        ).fetchone()[0]
    )
    available = active
    reconciled_equity = active + saved + open_margin
    expected_equity = float(initial_capital) + realized_net_pnl
    drift = reconciled_equity - expected_equity
    if abs(drift) > tolerance:
        raise RuntimeError(
            "cloud Plus5 capital reconciliation failed: "
            f"available={active:.10f}, saved={saved:.10f}, "
            f"open_margin={open_margin:.10f}, "
            f"initial={initial_capital:.10f}, realized={realized_net_pnl:.10f}, "
            f"drift={drift:.10f}"
        )
    if reconciled_equity > float(maximum_capital) + tolerance:
        raise RuntimeError(
            "cloud Plus5 capital exceeds the frozen maximum: "
            f"equity={reconciled_equity:.10f}, maximum={maximum_capital:.10f}"
        )
    return {
        "initial_capital": float(initial_capital),
        "realized_net_pnl": realized_net_pnl,
        "open_margin": open_margin,
        "available_capital": available,
        "saved_profits": saved,
        "total_equity": reconciled_equity,
        "drift": drift,
    }


def evaluate_completed_candle_exit(
    *,
    entry_price: float,
    leverage: float,
    take_profit_roi_pct: float,
    stop_loss_roi_pct: float,
    candle: list,
) -> dict[str, Any] | None:
    if len(candle) < 5:
        raise ValueError("OHLCV candle must contain timestamp, open, high, low, close")
    entry = float(entry_price)
    lev = float(leverage)
    if entry <= 0 or lev <= 0:
        raise ValueError("entry price and leverage must be positive")
    timestamp = int(candle[0])
    open_price, high, low = (float(candle[index]) for index in (1, 2, 3))
    if min(open_price, high, low) <= 0 or low > high:
        raise ValueError("OHLC candle prices are invalid")
    target = entry * (
        1.0 - float(take_profit_roi_pct) / (100.0 * lev)
    )
    stop = entry * (1.0 + float(stop_loss_roi_pct) / (100.0 * lev))
    hit_stop = high >= stop
    hit_target = low <= target
    if hit_stop:
        return {
            "exit_reason": "fixed_stop_loss",
            "exit_price": max(open_price, stop),
            "exit_candle_ms": timestamp,
        }
    if hit_target:
        return {
            "exit_reason": "fixed_take_profit",
            "exit_price": min(open_price, target),
            "exit_candle_ms": timestamp,
        }
    return None


def _close_at_bar(
    connection: sqlite3.Connection,
    position: dict[str, Any],
    candle: list,
    exit: dict[str, Any],
    maximum_capital: float,
) -> None:
    exit_price = float(exit["exit_price"])
    size = float(position["size"])
    entry_price = float(position["entry_price"])
    entry_fee = float(position["entry_fee"])
    exit_fee = size * exit_price * float(position["fee_rate"])
    entry_slippage = float(position["entry_slippage"])
    exit_slippage = size * exit_price * float(position["slippage_bps"]) / 10_000.0
    gross_pnl = size * (entry_price - exit_price)
    fees = entry_fee + exit_fee
    slippage = entry_slippage + exit_slippage
    net_pnl = gross_pnl - fees - slippage
    margin = float(position["margin"])
    net_roi_pct = net_pnl / margin * 100.0
    connection.execute(
        "INSERT INTO cloud_plus5_trades "
        "(position_id,symbol,entry_at,exit_at,entry_candle_ms,exit_candle_ms,"
        "entry_price,exit_price,size,margin,leverage,entry_score,exit_reason,"
        "gross_pnl,fees,slippage,funding,net_pnl,net_roi_pct,estimated_expenses) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL,?,?,?)",
        (
            position["position_id"],
            position["symbol"],
            position["entry_at"],
            datetime.fromtimestamp(
                (int(candle[0]) + BAR_MILLISECONDS) / 1000.0,
                tz=timezone.utc,
            ).isoformat(),
            position["entry_candle_ms"],
            int(candle[0]),
            entry_price,
            exit_price,
            size,
            margin,
            float(position["leverage"]),
            float(position["entry_score"]),
            str(exit["exit_reason"]),
            gross_pnl,
            fees,
            slippage,
            net_pnl,
            net_roi_pct,
            fees + slippage,
        ),
    )
    account = connection.execute(
        "SELECT active_capital,saved_profits,peak_equity,maximum_drawdown_pct "
        "FROM cloud_plus5_account WHERE id=1"
    ).fetchone()
    active, saved, peak, max_drawdown = (float(value) for value in account)
    close_at = datetime.fromtimestamp(
        (int(candle[0]) + BAR_MILLISECONDS) / 1000.0,
        tz=timezone.utc,
    )
    utc_date = close_at.date().isoformat()
    connection.execute(
        "INSERT OR IGNORE INTO cloud_plus5_daily_risk "
        "(utc_date,starting_equity,realized_pnl) VALUES(?,?,0)",
        (utc_date, active + saved),
    )
    connection.execute(
        "UPDATE cloud_plus5_daily_risk SET realized_pnl=realized_pnl+? "
        "WHERE utc_date=?",
        (net_pnl, utc_date),
    )
    active = max(0.0, active + margin + net_pnl)
    total_equity = active + saved
    if total_equity > float(maximum_capital):
        saved += total_equity - float(maximum_capital)
        active = float(maximum_capital)
    equity = active + saved
    peak = max(peak, equity)
    drawdown = (peak - equity) / peak * 100.0 if peak > 0 else 0.0
    connection.execute(
        "UPDATE cloud_plus5_account SET active_capital=?,saved_profits=?,"
        "peak_equity=?,maximum_drawdown_pct=?,updated_at=? WHERE id=1",
        (active, saved, peak, max(max_drawdown, drawdown), _utc_now()),
    )
    connection.execute(
        "DELETE FROM cloud_plus5_positions WHERE position_id=?",
        (position["position_id"],),
    )


def process_completed_position_candles(
    connection: sqlite3.Connection,
    *,
    symbol: str,
    candles: list[list],
    now_ms: int,
    take_profit_roi_pct: float = 6.0,
    stop_loss_roi_pct: float = 6.0,
    maximum_capital: float = 10.0,
) -> int:
    position_row = connection.execute(
        "SELECT * FROM cloud_plus5_positions WHERE symbol=?", (symbol,)
    ).fetchone()
    if not position_row:
        return 0
    columns = [
        column[1]
        for column in connection.execute(
            "PRAGMA table_info(cloud_plus5_positions)"
        ).fetchall()
    ]
    position = dict(zip(columns, position_row))
    exit_count = 0
    for candle in sorted(candles, key=lambda row: int(row[0])):
        candle_ms = int(candle[0])
        if candle_ms <= int(position["last_checked_candle_ms"]):
            continue
        if candle_ms + BAR_MILLISECONDS > now_ms:
            continue
        exit = evaluate_completed_candle_exit(
            entry_price=float(position["entry_price"]),
            leverage=float(position["leverage"]),
            take_profit_roi_pct=take_profit_roi_pct,
            stop_loss_roi_pct=stop_loss_roi_pct,
            candle=candle,
        )
        if exit:
            _close_at_bar(
                connection,
                position,
                candle,
                exit,
                maximum_capital,
            )
            exit_count += 1
            break
        connection.execute(
            "UPDATE cloud_plus5_positions SET last_checked_candle_ms=? "
            "WHERE position_id=?",
            (candle_ms, position["position_id"]),
        )
        position["last_checked_candle_ms"] = candle_ms
    connection.commit()
    return exit_count


def open_cloud_plus5_position(
    connection: sqlite3.Connection,
    *,
    candidate: Any,
    source_candle_ms: int,
    observed_at: str,
    leverage: float,
    take_profit_roi_pct: float,
    stop_loss_roi_pct: float,
    fee_rate: float,
    slippage_bps: float,
    max_positions: int,
    max_position_margin_pct: float,
    max_portfolio_margin_pct: float,
    daily_loss_limit_pct: float,
) -> str | None:
    if connection.execute(
        "SELECT 1 FROM cloud_plus5_positions WHERE symbol=?",
        (candidate.symbol,),
    ).fetchone():
        return None
    count, current_margin = connection.execute(
        "SELECT COUNT(*),COALESCE(SUM(margin),0) FROM cloud_plus5_positions"
    ).fetchone()
    if int(count) >= int(max_positions):
        return None
    active_capital = float(
        connection.execute(
            "SELECT active_capital FROM cloud_plus5_account WHERE id=1"
        ).fetchone()[0]
    )
    today = datetime.now(timezone.utc).date().isoformat()
    starting_equity = connection.execute(
        "SELECT active_capital+saved_profits FROM cloud_plus5_account WHERE id=1"
    ).fetchone()[0]
    connection.execute(
        "INSERT OR IGNORE INTO cloud_plus5_daily_risk "
        "(utc_date,starting_equity,realized_pnl) VALUES(?,?,0)",
        (today, float(starting_equity)),
    )
    daily_start, daily_pnl = connection.execute(
        "SELECT starting_equity,realized_pnl FROM cloud_plus5_daily_risk "
        "WHERE utc_date=?",
        (today,),
    ).fetchone()
    if float(daily_pnl) <= -float(daily_start) * float(daily_loss_limit_pct) / 100.0:
        return None
    margin = min(
        active_capital * float(max_position_margin_pct) / 100.0,
        active_capital * float(max_portfolio_margin_pct) / 100.0
        - float(current_margin),
    )
    entry_price = float(candidate.close)
    if margin <= 0 or entry_price <= 0:
        return None
    size = margin * float(leverage) / entry_price
    notional = size * entry_price
    entry_fee = notional * float(fee_rate)
    entry_slippage = notional * float(slippage_bps) / 10_000.0
    position_id = str(uuid.uuid4())
    stop_price = entry_price * (
        1.0 + float(stop_loss_roi_pct) / (100.0 * float(leverage))
    )
    take_profit_price = entry_price * (
        1.0 - float(take_profit_roi_pct) / (100.0 * float(leverage))
    )
    source_signals = json.dumps(
        {
            "strategy": "BEARISH_CONTINUATION",
            "score": float(candidate.score),
            "trend_score": float(candidate.trend_score),
            "pullback_score": float(candidate.pullback_score),
            "price_action_score": float(candidate.price_action_score),
            "macd_score": float(candidate.macd_score),
            "rsi_score": float(candidate.rsi_score),
            "volume_score": float(candidate.volume_score),
        },
        sort_keys=True,
        allow_nan=False,
    )
    connection.execute(
        "INSERT INTO cloud_plus5_positions "
        "(position_id,symbol,entry_at,entry_candle_ms,last_checked_candle_ms,"
        "entry_price,size,margin,leverage,entry_score,fee_rate,slippage_bps,"
        "entry_fee,entry_slippage,stop_price,take_profit_price,source_signals) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            position_id,
            candidate.symbol,
            observed_at,
            int(source_candle_ms),
            int(source_candle_ms),
            entry_price,
            size,
            margin,
            float(leverage),
            float(candidate.score),
            float(fee_rate),
            float(slippage_bps),
            entry_fee,
            entry_slippage,
            stop_price,
            take_profit_price,
            source_signals,
        ),
    )
    connection.execute(
        "UPDATE cloud_plus5_account "
        "SET active_capital=?,updated_at=? WHERE id=1",
        (max(0.0, active_capital - margin), _utc_now()),
    )
    connection.execute(
        "INSERT INTO cloud_plus5_signals "
        "(symbol,source_candle_ms,observed_at,score,eligible,decision,position_id) "
        "VALUES(?,?,?,?,1,'entered',?)",
        (
            candidate.symbol,
            int(source_candle_ms),
            observed_at,
            float(candidate.score),
            position_id,
        ),
    )
    return position_id


def record_scan(
    connection: sqlite3.Connection,
    *,
    status: str,
    observations: int,
    entries_approved: int,
    entries_rejected: int,
    error: str = "",
) -> None:
    observed_at = _utc_now()
    connection.execute(
        "INSERT INTO cloud_plus5_scan_runs "
        "(run_id,observed_at,status,observations,entries_approved,entries_rejected,error) "
        "VALUES(?,?,?,?,?,?,?)",
        (
            str(uuid.uuid4()),
            observed_at,
            status,
            int(observations),
            int(entries_approved),
            int(entries_rejected),
            error,
        ),
    )
    connection.execute(
        "INSERT INTO cloud_plus5_metadata(key,value) VALUES('last_scan_at',?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (observed_at,),
    )
    connection.execute(
        "INSERT INTO cloud_plus5_metadata(key,value) VALUES('last_scan_status',?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (status,),
    )
    connection.execute(
        "INSERT INTO cloud_plus5_metadata(key,value) VALUES('last_error',?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (error,),
    )
    connection.commit()


def read_cloud_plus5_metrics(path: str | Path) -> dict[str, Any]:
    connection = connect_read_only_database(path)
    try:
        integrity = connection.execute("PRAGMA integrity_check").fetchone()
        if not integrity or integrity[0] != "ok":
            raise ValueError("cloud Plus5 database failed SQLite integrity check")
        account = connection.execute(
            "SELECT active_capital,saved_profits,maximum_drawdown_pct,updated_at "
            "FROM cloud_plus5_account WHERE id=1"
        ).fetchone()
        if not account:
            raise ValueError("cloud Plus5 database is missing account state")
        stats = connection.execute(
            "SELECT COUNT(*),"
            "SUM(CASE WHEN net_pnl > 0 THEN 1 ELSE 0 END),"
            "SUM(CASE WHEN net_pnl <= 0 THEN 1 ELSE 0 END),"
            "SUM(CASE WHEN net_pnl > 0 THEN net_pnl ELSE 0 END),"
            "SUM(CASE WHEN net_pnl < 0 THEN -net_pnl ELSE 0 END),"
            "SUM(net_pnl),AVG(net_roi_pct) "
            "FROM cloud_plus5_trades"
        ).fetchone()
        position_count = int(
            connection.execute(
                "SELECT COUNT(*) FROM cloud_plus5_positions"
            ).fetchone()[0]
        )
        reserved_margin = float(
            connection.execute(
                "SELECT COALESCE(SUM(margin),0) FROM cloud_plus5_positions"
            ).fetchone()[0]
        )
        signal_count = int(
            connection.execute(
                "SELECT COUNT(*) FROM cloud_plus5_signals"
            ).fetchone()[0]
        )
        recent_rejections = connection.execute(
            "SELECT decision FROM cloud_plus5_signals "
            "WHERE eligible=0 AND decision!='' "
            "ORDER BY observed_at DESC,source_candle_ms DESC "
            "LIMIT ?",
            (RECENT_REJECTION_SAMPLE_SIZE,),
        ).fetchall()
        rejection_counts: Counter[str] = Counter()
        for row in recent_rejections:
            for reason in str(row[0]).split(";"):
                cleaned = reason.strip()
                if cleaned:
                    rejection_counts[_rejection_label(cleaned)] += 1
        primary_filter_reasons = (
            "BTC 1H bearish trend filter",
            "BTC bearish market-context filter",
            "15m RSI outside 38-65",
            "Score below 80",
        )
        recent_rejection_summary = [
            {"reason": reason, "count": rejection_counts.pop(reason, 0)}
            for reason in primary_filter_reasons
        ]
        recent_rejection_summary.extend(
            {
                "reason": reason,
                "count": count,
            }
            for reason, count in sorted(
                rejection_counts.items(),
                key=lambda item: (-item[1], item[0]),
            )[:2]
        )
        scan = connection.execute(
            "SELECT observed_at,status,observations,entries_approved,"
            "entries_rejected,error FROM cloud_plus5_scan_runs "
            "ORDER BY observed_at DESC LIMIT 1"
        ).fetchone()
        config_hash = connection.execute(
            "SELECT value FROM cloud_plus5_metadata WHERE key='config_hash'"
        ).fetchone()
        last_scan = connection.execute(
            "SELECT value FROM cloud_plus5_metadata WHERE key='last_scan_at'"
        ).fetchone()
        wins, losses = int(stats[1] or 0), int(stats[2] or 0)
        total = int(stats[0] or 0)
        gross_wins, gross_losses = float(stats[3] or 0), float(stats[4] or 0)
        return {
            "completed_trades": total,
            "wins": wins,
            "losses": losses,
            "win_rate_pct": wins / total * 100.0 if total else 0.0,
            "profit_factor": (
                gross_wins / gross_losses if gross_losses else None
            ),
            "net_pnl_before_funding": float(stats[5] or 0),
            "average_net_roi_pct_before_funding": float(stats[6] or 0),
            "maximum_drawdown_pct": float(account[2]),
            "active_capital": float(account[0]),
            "saved_profits": float(account[1]),
            "reserved_margin": reserved_margin,
            "total_equity": (
                float(account[0]) + float(account[1]) + reserved_margin
            ),
            "position_count": position_count,
            "signals_observed": signal_count,
            "recent_rejections_sampled": len(recent_rejections),
            "recent_rejection_reasons": recent_rejection_summary,
            "last_scan_at": (scan[0] if scan else (last_scan[0] if last_scan else None)),
            "last_scan_status": scan[1] if scan else "NOT RUN",
            "observations": int(scan[2]) if scan else 0,
            "entries_approved": int(scan[3]) if scan else 0,
            "entries_rejected": int(scan[4]) if scan else 0,
            "last_error": scan[5] if scan else "",
            "config_hash": config_hash[0] if config_hash else "",
            "account_updated_at": account[3],
        }
    except sqlite3.Error as exc:
        raise ValueError("cloud Plus5 database is unreadable") from exc
    finally:
        connection.close()
