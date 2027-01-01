from __future__ import annotations

import json
import math
import sqlite3
import threading
import time
import uuid
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from .history import TradeHistory
from .paper_monitor import estimate_paper_costs
from .risk import RiskManager
from .runtime_state import RuntimeState
from .exchange import MarketSymbolUnavailable
from .storage import connect_database, connect_read_only_database, data_path
from .trailing_stop import TrailingStopState


STRATEGY_A = "A: TOP LOSERS + TRAILING"
STRATEGY_B = "B: TOP LOSERS + FIXED TP/SL"
STRATEGY_C = "C: BEARISH CONTINUATION + TRAILING"
STRATEGY_D = "D: BEARISH CONTINUATION + FIXED TP/SL"
STRATEGY_A_SHADOW = "A-SHADOW: TOP LOSERS + TRAILING"
STRATEGY_B_SHADOW = "B-SHADOW: TOP LOSERS + FIXED TP/SL"
AGGRESSIVE_PAPER_STRATEGY = "AGGRESSIVE PAPER: TOP LOSERS + TRAILING"
HIGH_FREQUENCY_STRATEGY = "HIGH-FREQUENCY PAPER EXPERIMENT"
STRATEGIES = (STRATEGY_A, STRATEGY_B, STRATEGY_C, STRATEGY_D)
SHADOW_STRATEGIES = (STRATEGY_A_SHADOW, STRATEGY_B_SHADOW)
HIGH_FREQUENCY_DATABASE = data_path("high_frequency_paper.db")
STRATEGY_DATABASES = {
    STRATEGY_A: data_path("strategy_a_forward.db"),
    STRATEGY_B: data_path("strategy_b_fixed_forward.db"),
    STRATEGY_C: data_path("strategy_b_forward.db"),
    STRATEGY_D: data_path("strategy_d_forward.db"),
}
SHADOW_DATABASES = {
    STRATEGY_A_SHADOW: data_path("strategy_a_shadow.db"),
    STRATEGY_B_SHADOW: data_path("strategy_b_shadow.db"),
}
AGGRESSIVE_PAPER_DATABASE = data_path("aggressive_paper.db")
PLUS5_FORWARD_DATABASE = data_path("strategy_plus5_forward.db")
PLUS5_FORWARD_LABEL = "+5% NET ROI: BEARISH CONTINUATION + FIXED TP/SL"
STRATEGY_FAMILY = {
    STRATEGY_A: "TOP LOSERS",
    STRATEGY_B: "TOP LOSERS",
    STRATEGY_C: "BEARISH CONTINUATION",
    STRATEGY_D: "BEARISH CONTINUATION",
    HIGH_FREQUENCY_STRATEGY: "TOP LOSERS",
    STRATEGY_A_SHADOW: "TOP LOSERS",
    STRATEGY_B_SHADOW: "TOP LOSERS",
    AGGRESSIVE_PAPER_STRATEGY: "TOP LOSERS",
}
EXIT_MODE = {
    STRATEGY_A: "trailing",
    STRATEGY_B: "fixed",
    STRATEGY_C: "trailing",
    STRATEGY_D: "fixed",
    HIGH_FREQUENCY_STRATEGY: "trailing",
    STRATEGY_A_SHADOW: "trailing",
    STRATEGY_B_SHADOW: "fixed",
    AGGRESSIVE_PAPER_STRATEGY: "trailing",
}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _returns_map(returns: tuple[tuple[int, float], ...] | list) -> dict[int, float]:
    result = {}
    for row in returns or ():
        if len(row) == 2:
            timestamp, value = int(row[0]), float(row[1])
            if math.isfinite(value):
                result[timestamp] = value
    return result


def _correlation(left: dict[int, float], right: dict[int, float]) -> float | None:
    shared = sorted(set(left) & set(right))[-64:]
    if len(shared) < 20:
        return None
    x = [left[key] for key in shared]
    y = [right[key] for key in shared]
    mean_x, mean_y = sum(x) / len(x), sum(y) / len(y)
    covariance = sum(
        (a - mean_x) * (b - mean_y) for a, b in zip(x, y)
    )
    variance_x = sum((a - mean_x) ** 2 for a in x)
    variance_y = sum((b - mean_y) ** 2 for b in y)
    if variance_x <= 0 or variance_y <= 0:
        return None
    return covariance / math.sqrt(variance_x * variance_y)


class _PortfolioBook:
    def __init__(self, path: Path, strategy: str, config: dict):
        self.path = path
        self.strategy = strategy
        self.exit_mode = EXIT_MODE[strategy]
        self.config = config
        self.lock = threading.RLock()
        self.connection = connect_database(path, check_same_thread=False)
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS forward_positions ("
            "position_id TEXT PRIMARY KEY, symbol TEXT NOT NULL UNIQUE, "
            "entry_price REAL NOT NULL, current_price REAL NOT NULL, "
            "size REAL NOT NULL, margin REAL NOT NULL, leverage REAL NOT NULL, "
            "entry_at TEXT NOT NULL, entry_score REAL, entry_signals TEXT, "
            "entry_fee_rate REAL NOT NULL, entry_slippage_bps REAL NOT NULL, "
            "emergency_stop_price REAL NOT NULL, take_profit_price REAL NOT NULL, "
            "fixed_stop_price REAL NOT NULL, trailing_active INTEGER NOT NULL, "
            "lowest_price REAL NOT NULL, trailing_stop_price REAL, "
            "max_favorable_excursion REAL NOT NULL DEFAULT 0, "
            "max_adverse_excursion REAL NOT NULL DEFAULT 0, "
            "stop_triggered_at TEXT, pending_exit_reason TEXT, "
            "pending_stop_trigger_price REAL)"
        )
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS forward_position_reconciliations "
            "(position_id TEXT PRIMARY KEY, strategy TEXT NOT NULL, "
            "symbol TEXT NOT NULL, entry_at TEXT NOT NULL, entry_price REAL NOT NULL, "
            "last_observed_price REAL NOT NULL, reconciled_at TEXT NOT NULL, "
            "reason TEXT NOT NULL, accounting_status TEXT NOT NULL DEFAULT "
            "'UNRESOLVED_MARKET_UNAVAILABLE', position_json TEXT NOT NULL)"
        )
        reconciliation_columns = {
            row[1]
            for row in self.connection.execute(
                "PRAGMA table_info(forward_position_reconciliations)"
            ).fetchall()
        }
        if "accounting_status" not in reconciliation_columns:
            self.connection.execute(
                "ALTER TABLE forward_position_reconciliations ADD COLUMN "
                "accounting_status TEXT NOT NULL DEFAULT "
                "'UNRESOLVED_MARKET_UNAVAILABLE'"
            )
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS forward_signals ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, observed_at TEXT NOT NULL, "
            "strategy TEXT NOT NULL, symbol TEXT, score REAL NOT NULL, "
            "qualified INTEGER NOT NULL, reasons TEXT NOT NULL, "
            "market_conditions TEXT)"
        )
        signal_columns = {
            row[1]
            for row in self.connection.execute(
                "PRAGMA table_info(forward_signals)"
            ).fetchall()
        }
        if "strategy" not in signal_columns:
            self.connection.execute(
                "ALTER TABLE forward_signals "
                "ADD COLUMN strategy TEXT NOT NULL DEFAULT ''"
            )
        self.connection.execute(
            "UPDATE forward_signals SET strategy=? WHERE strategy=''",
            (self.strategy,),
        )
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS forward_observations ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, observed_at TEXT NOT NULL, "
            "symbol TEXT NOT NULL, score REAL NOT NULL, qualified INTEGER NOT NULL, "
            "reasons TEXT NOT NULL, market_conditions TEXT)"
        )
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS forward_scan_decisions ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, observed_at TEXT NOT NULL, "
            "market_observations INTEGER NOT NULL, signals_generated INTEGER NOT NULL, "
            "entries_approved INTEGER NOT NULL, entries_rejected INTEGER NOT NULL, "
            "blocked_reason TEXT NOT NULL)"
        )
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS research_signals ("
            "research_id TEXT PRIMARY KEY, symbol TEXT NOT NULL, "
            "source_candle_at INTEGER NOT NULL, observed_at TEXT NOT NULL, "
            "entry_price REAL NOT NULL, entry_score REAL NOT NULL, "
            "status TEXT NOT NULL, rejection_reason TEXT NOT NULL DEFAULT '', "
            "UNIQUE(symbol,source_candle_at))"
        )
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS research_positions ("
            "research_id TEXT PRIMARY KEY, symbol TEXT NOT NULL, "
            "entry_price REAL NOT NULL, current_price REAL NOT NULL, "
            "size REAL NOT NULL, leverage REAL NOT NULL, entry_at TEXT NOT NULL, "
            "entry_score REAL NOT NULL, entry_fee_rate REAL NOT NULL, "
            "slippage_bps REAL NOT NULL, emergency_stop_price REAL NOT NULL, "
            "take_profit_price REAL NOT NULL, fixed_stop_price REAL NOT NULL, "
            "exit_mode TEXT NOT NULL, trailing_active INTEGER NOT NULL, "
            "lowest_price REAL NOT NULL, trailing_stop_price REAL, "
            "max_favorable_excursion REAL NOT NULL DEFAULT 0, "
            "max_adverse_excursion REAL NOT NULL DEFAULT 0, "
            "stop_triggered_at TEXT, pending_exit_reason TEXT, "
            "pending_stop_trigger_price REAL)"
        )
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS research_trades ("
            "research_id TEXT PRIMARY KEY, symbol TEXT NOT NULL, "
            "entry_at TEXT NOT NULL, exit_at TEXT NOT NULL, "
            "entry_price REAL NOT NULL, exit_price REAL NOT NULL, "
            "entry_score REAL NOT NULL, exit_reason TEXT NOT NULL, "
            "gross_pnl REAL NOT NULL, fees REAL NOT NULL, slippage REAL NOT NULL, "
            "funding REAL, net_pnl REAL NOT NULL, estimated_expenses REAL)"
        )
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS research_reconciliations ("
            "research_id TEXT PRIMARY KEY, symbol TEXT NOT NULL, "
            "entry_at TEXT NOT NULL, entry_price REAL NOT NULL, "
            "last_observed_price REAL NOT NULL, reconciled_at TEXT NOT NULL, "
            "reason TEXT NOT NULL, accounting_status TEXT NOT NULL)"
        )
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS forward_market_data ("
            "symbol TEXT PRIMARY KEY, observed_at TEXT NOT NULL, "
            "returns_json TEXT NOT NULL)"
        )
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS forward_account_metrics ("
            "id INTEGER PRIMARY KEY CHECK(id=1), peak_equity REAL NOT NULL, "
            "maximum_drawdown_pct REAL NOT NULL, updated_at TEXT NOT NULL)"
        )
        starting = float(config["starting_active_capital"]) + float(
            config.get("saved_profits", 0.0)
        )
        self.connection.execute(
            "INSERT OR IGNORE INTO forward_account_metrics "
            "(id,peak_equity,maximum_drawdown_pct,updated_at) VALUES (1,?,?,?)",
            (starting, 0.0, _utc_now()),
        )
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS forward_exposure_snapshots ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, observed_at TEXT NOT NULL, "
            "position_count INTEGER NOT NULL, margin_exposure REAL NOT NULL, "
            "notional_exposure REAL NOT NULL, correlated_margin REAL NOT NULL, "
            "details_json TEXT NOT NULL)"
        )
        self.connection.commit()
        self._migrate_legacy_position()

    def _migrate_legacy_position(self) -> None:
        table = self.connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='paper_position'"
        ).fetchone()
        if not table:
            return
        columns = {
            row[1] for row in self.connection.execute(
                "PRAGMA table_info(paper_position)"
            ).fetchall()
        }
        required = {
            "symbol", "entry_price", "current_price", "size", "margin",
            "leverage", "emergency_stop_price",
        }
        if not required <= columns:
            return
        row = self.connection.execute(
            "SELECT * FROM paper_position WHERE id=1"
        ).fetchone()
        if not row:
            return
        legacy = dict(zip(
            [column[1] for column in self.connection.execute(
                "PRAGMA table_info(paper_position)"
            ).fetchall()],
            row,
        ))
        position_id = legacy.get("position_id") or f"legacy-{uuid.uuid4()}"
        try:
            self.connection.execute(
                "INSERT OR IGNORE INTO forward_positions ("
                "position_id,symbol,entry_price,current_price,size,margin,leverage,"
                "entry_at,entry_score,entry_signals,entry_fee_rate,entry_slippage_bps,"
                "emergency_stop_price,take_profit_price,fixed_stop_price,"
                "trailing_active,lowest_price,trailing_stop_price,"
                "max_favorable_excursion,max_adverse_excursion,stop_triggered_at,"
                "pending_exit_reason,pending_stop_trigger_price) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    position_id,
                    legacy["symbol"],
                    float(legacy["entry_price"]),
                    float(legacy["current_price"]),
                    float(legacy["size"]),
                    float(legacy["margin"]),
                    float(legacy["leverage"]),
                    legacy.get("entry_at") or _utc_now(),
                    legacy.get("entry_score"),
                    legacy.get("entry_signals"),
                    float(legacy.get("entry_fee_rate") or self.config.get(
                        "paper_taker_fee_rate", 0.0005
                    )),
                    float(legacy.get("entry_slippage_bps") or self.config.get(
                        "paper_slippage_bps", 5.0
                    )),
                    float(legacy["emergency_stop_price"]),
                    float(legacy["entry_price"]) * (
                        1.0 - float(self.config.get(
                            "paper_fixed_take_profit_gross_roi_pct", 10.0
                        )) / (100.0 * float(legacy["leverage"]))
                    ),
                    float(legacy["emergency_stop_price"]),
                    int(legacy.get("trailing_active") or 0),
                    float(legacy.get("lowest_price") or legacy["entry_price"]),
                    legacy.get("trailing_stop_price"),
                    float(legacy.get("max_favorable_excursion") or 0.0),
                    float(legacy.get("max_adverse_excursion") or 0.0),
                    legacy.get("stop_triggered_at"),
                    legacy.get("pending_exit_reason"),
                    legacy.get("pending_stop_trigger_price"),
                ),
            )
            self.connection.commit()
        except sqlite3.Error:
            self.connection.rollback()
            raise

    @staticmethod
    def _decode(row: tuple) -> dict:
        keys = (
            "position_id", "symbol", "entry_price", "current_price", "size",
            "margin", "leverage", "entry_at", "entry_score", "entry_signals",
            "entry_fee_rate", "entry_slippage_bps", "emergency_stop_price",
            "take_profit_price", "fixed_stop_price", "trailing_active",
            "lowest_price", "trailing_stop_price", "max_favorable_excursion",
            "max_adverse_excursion", "stop_triggered_at", "pending_exit_reason",
            "pending_stop_trigger_price",
        )
        position = dict(zip(keys, row))
        if position["entry_signals"]:
            try:
                position["entry_signals"] = json.loads(position["entry_signals"])
            except json.JSONDecodeError:
                position["entry_signals"] = None
        return position

    def positions(self) -> list[dict]:
        with self.lock:
            rows = self.connection.execute(
                "SELECT position_id,symbol,entry_price,current_price,size,margin,"
                "leverage,entry_at,entry_score,entry_signals,entry_fee_rate,"
                "entry_slippage_bps,emergency_stop_price,take_profit_price,"
                "fixed_stop_price,trailing_active,lowest_price,trailing_stop_price,"
                "max_favorable_excursion,max_adverse_excursion,stop_triggered_at,"
                "pending_exit_reason,pending_stop_trigger_price "
                "FROM forward_positions ORDER BY entry_at"
            ).fetchall()
        return [self._decode(row) for row in rows]

    def get_position(self, position_id: str) -> dict | None:
        return next(
            (item for item in self.positions() if item["position_id"] == position_id),
            None,
        )

    def save_market_data(self, candidates: list) -> None:
        observed_at = _utc_now()
        with self.lock, self.connection:
            for candidate in candidates:
                returns = _returns_map(candidate.market_returns)
                self.connection.execute(
                    "INSERT INTO forward_market_data(symbol,observed_at,returns_json) "
                    "VALUES (?,?,?) ON CONFLICT(symbol) DO UPDATE SET "
                    "observed_at=excluded.observed_at,returns_json=excluded.returns_json",
                    (
                        candidate.symbol,
                        observed_at,
                        json.dumps(returns, sort_keys=True),
                    ),
                )

    def record_scan_observations(
        self,
        candidates: list,
        qualified_candidates: list,
        *,
        entries_approved: int,
        entries_rejected: int,
        blocked_reason: str,
    ) -> None:
        observed_at = _utc_now()
        qualified_ids = {id(candidate) for candidate in qualified_candidates}
        with self.lock, self.connection:
            for candidate in candidates:
                details = {
                    "change_24h_pct": candidate.change_24h_pct,
                    "family": STRATEGY_FAMILY[self.strategy],
                    "market_returns_observations": len(candidate.market_returns),
                    "component_scores": {
                        "trend": candidate.trend_score,
                        "pullback": candidate.pullback_score,
                        "price_action": candidate.price_action_score,
                        "macd": candidate.macd_score,
                        "rsi": candidate.rsi_score,
                        "volume": candidate.volume_score,
                    },
                }
                self.connection.execute(
                    "INSERT INTO forward_observations "
                    "(observed_at,symbol,score,qualified,reasons,market_conditions) "
                    "VALUES (?,?,?,?,?,?)",
                    (
                        observed_at,
                        candidate.symbol,
                        float(candidate.score),
                        int(id(candidate) in qualified_ids),
                        json.dumps(list(candidate.rejection_reasons)),
                        json.dumps(details, sort_keys=True),
                    ),
                )
            self.connection.execute(
                "INSERT INTO forward_scan_decisions "
                "(observed_at,market_observations,signals_generated,"
                "entries_approved,entries_rejected,blocked_reason) "
                "VALUES (?,?,?,?,?,?)",
                (
                    observed_at,
                    len(candidates),
                    len(qualified_candidates),
                    int(entries_approved),
                    int(entries_rejected),
                    str(blocked_reason),
                ),
            )

    def research_open_positions(self) -> list[dict]:
        with self.lock:
            rows = self.connection.execute(
                "SELECT research_id,symbol,entry_price,current_price,size,leverage,"
                "entry_at,entry_score,entry_fee_rate,slippage_bps,"
                "emergency_stop_price,take_profit_price,fixed_stop_price,"
                "exit_mode,trailing_active,lowest_price,trailing_stop_price,"
                "max_favorable_excursion,max_adverse_excursion,stop_triggered_at,"
                "pending_exit_reason,pending_stop_trigger_price "
                "FROM research_positions ORDER BY entry_at"
            ).fetchall()
        keys = (
            "research_id", "symbol", "entry_price", "current_price", "size",
            "leverage", "entry_at", "entry_score", "entry_fee_rate",
            "slippage_bps", "emergency_stop_price", "take_profit_price",
            "fixed_stop_price", "exit_mode", "trailing_active", "lowest_price",
            "trailing_stop_price", "max_favorable_excursion",
            "max_adverse_excursion", "stop_triggered_at", "pending_exit_reason",
            "pending_stop_trigger_price",
        )
        return [dict(zip(keys, row)) for row in rows]

    def open_research_signal(
        self,
        candidate,
        *,
        fee_rate: float,
        leverage: float,
        slippage_bps: float,
    ) -> tuple[bool, str]:
        candle_times = [
            int(timestamp)
            for timestamp, _ in candidate.market_returns
        ]
        if not candle_times:
            return False, "completed-candle timestamp unavailable"
        source_candle_at = max(candle_times)
        entry = float(candidate.close)
        if entry <= 0:
            return False, "invalid completed-candle entry price"
        research_id = str(uuid.uuid4())
        now = _utc_now()
        try:
            with self.lock:
                self.connection.execute("BEGIN IMMEDIATE")
                if self.connection.execute(
                    "SELECT 1 FROM research_signals "
                    "WHERE symbol=? AND source_candle_at=?",
                    (candidate.symbol, source_candle_at),
                ).fetchone():
                    self.connection.rollback()
                    return False, "completed candle already evaluated"
                if self.connection.execute(
                    "SELECT 1 FROM research_positions WHERE symbol=?",
                    (candidate.symbol,),
                ).fetchone():
                    self.connection.execute(
                        "INSERT INTO research_signals "
                        "(research_id,symbol,source_candle_at,observed_at,"
                        "entry_price,entry_score,status,rejection_reason) "
                        "VALUES (?,?,?,?,?,?,?,?)",
                        (
                            research_id,
                            candidate.symbol,
                            source_candle_at,
                            now,
                            entry,
                            float(candidate.score),
                            "REJECTED",
                            "research position already open for symbol",
                        ),
                    )
                    self.connection.commit()
                    return False, "research position already open for symbol"

                margin = float(self.config["starting_active_capital"]) * float(
                    self.config.get("forward_max_position_margin_pct", 8.0)
                ) / 100.0
                size = margin * leverage / entry
                emergency = entry * (
                    1.0 + float(self.config["emergency_stop_gross_roi_pct"])
                    / (100.0 * leverage)
                )
                take_profit = entry * (
                    1.0 - float(
                        self.config.get(
                            "paper_fixed_take_profit_gross_roi_pct", 10.0
                        )
                    ) / (100.0 * leverage)
                )
                fixed_stop = entry * (
                    1.0 + float(
                        self.config.get(
                            "paper_fixed_stop_loss_gross_roi_pct", 5.0
                        )
                    ) / (100.0 * leverage)
                )
                self.connection.execute(
                    "INSERT INTO research_signals "
                    "(research_id,symbol,source_candle_at,observed_at,"
                    "entry_price,entry_score,status) VALUES (?,?,?,?,?,?,?)",
                    (
                        research_id,
                        candidate.symbol,
                        source_candle_at,
                        now,
                        entry,
                        float(candidate.score),
                        "OPEN",
                    ),
                )
                self.connection.execute(
                    "INSERT INTO research_positions "
                    "(research_id,symbol,entry_price,current_price,size,leverage,"
                    "entry_at,entry_score,entry_fee_rate,slippage_bps,"
                    "emergency_stop_price,take_profit_price,fixed_stop_price,"
                    "exit_mode,trailing_active,lowest_price) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        research_id,
                        candidate.symbol,
                        entry,
                        entry,
                        size,
                        leverage,
                        now,
                        float(candidate.score),
                        fee_rate,
                        slippage_bps,
                        emergency,
                        take_profit,
                        fixed_stop,
                        EXIT_MODE[self.strategy],
                        0,
                        entry,
                    ),
                )
                self.connection.commit()
                return True, ""
        except sqlite3.IntegrityError:
            self.connection.rollback()
            return False, "research signal already recorded"
        except Exception:
            self.connection.rollback()
            raise

    def update_research_position(self, position: dict) -> None:
        with self.lock, self.connection:
            self.connection.execute(
                "UPDATE research_positions SET current_price=?,trailing_active=?,"
                "lowest_price=?,trailing_stop_price=?,max_favorable_excursion=?,"
                "max_adverse_excursion=?,stop_triggered_at=?,pending_exit_reason=?,"
                "pending_stop_trigger_price=? WHERE research_id=?",
                (
                    position["current_price"],
                    int(position["trailing_active"]),
                    position["lowest_price"],
                    position["trailing_stop_price"],
                    position["max_favorable_excursion"],
                    position["max_adverse_excursion"],
                    position["stop_triggered_at"],
                    position["pending_exit_reason"],
                    position["pending_stop_trigger_price"],
                    position["research_id"],
                ),
            )

    def close_research_position(self, position: dict, costs: dict, exit_reason: str) -> None:
        with self.lock:
            self.connection.execute("BEGIN IMMEDIATE")
            try:
                self.connection.execute(
                    "INSERT INTO research_trades "
                    "(research_id,symbol,entry_at,exit_at,entry_price,exit_price,"
                    "entry_score,exit_reason,gross_pnl,fees,slippage,funding,"
                    "net_pnl,estimated_expenses) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        position["research_id"],
                        position["symbol"],
                        position["entry_at"],
                        _utc_now(),
                        float(position["entry_price"]),
                        float(position["current_price"]),
                        float(position["entry_score"]),
                        exit_reason,
                        float(costs["gross_pnl"]),
                        float(costs["entry_fee"]) + float(costs["exit_fee"]),
                        float(costs["slippage"]),
                        costs.get("funding"),
                        (
                            float(costs["net_pnl"])
                            if costs.get("net_pnl") is not None
                            else None
                        ),
                        costs.get("estimated_expenses"),
                    ),
                )
                self.connection.execute(
                    "UPDATE research_signals SET status='COMPLETED' "
                    "WHERE research_id=?",
                    (position["research_id"],),
                )
                self.connection.execute(
                    "DELETE FROM research_positions WHERE research_id=?",
                    (position["research_id"],),
                )
                self.connection.commit()
            except Exception:
                self.connection.rollback()
                raise

    def reconcile_unavailable_research_position(
        self,
        position: dict,
        reason: str,
    ) -> None:
        with self.lock:
            self.connection.execute("BEGIN IMMEDIATE")
            try:
                self.connection.execute(
                    "INSERT OR IGNORE INTO research_reconciliations "
                    "(research_id,symbol,entry_at,entry_price,last_observed_price,"
                    "reconciled_at,reason,accounting_status) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (
                        position["research_id"],
                        position["symbol"],
                        position["entry_at"],
                        float(position["entry_price"]),
                        float(position["current_price"]),
                        _utc_now(),
                        reason,
                        "UNRESOLVED_MARKET_UNAVAILABLE",
                    ),
                )
                self.connection.execute(
                    "UPDATE research_signals SET status="
                    "'UNRESOLVED_MARKET_UNAVAILABLE' WHERE research_id=?",
                    (position["research_id"],),
                )
                self.connection.execute(
                    "DELETE FROM research_positions WHERE research_id=?",
                    (position["research_id"],),
                )
                self.connection.commit()
            except Exception:
                self.connection.rollback()
                raise

    def research_metrics(self) -> dict:
        with self.lock:
            observation_count = self.connection.execute(
                "SELECT COUNT(*) FROM forward_observations"
            ).fetchone()[0]
            decision_metrics = self.connection.execute(
                "SELECT COALESCE(SUM(market_observations),0),"
                "COALESCE(SUM(signals_generated),0),"
                "COALESCE(SUM(entries_approved),0),"
                "COALESCE(SUM(entries_rejected),0) "
                "FROM forward_scan_decisions"
            ).fetchone()
            latest_blocked_reason = self.connection.execute(
                "SELECT blocked_reason FROM forward_scan_decisions "
                "ORDER BY id DESC LIMIT 1"
            ).fetchone()
            research_signal_metrics = self.connection.execute(
                "SELECT COUNT(*),"
                "SUM(CASE WHEN status IN ('OPEN','COMPLETED') THEN 1 ELSE 0 END),"
                "SUM(CASE WHEN status='REJECTED' THEN 1 ELSE 0 END) "
                "FROM research_signals"
            ).fetchone()
            completed = self.connection.execute(
                "SELECT COUNT(*),COALESCE(SUM(net_pnl),0),"
                "COALESCE(SUM(estimated_expenses),0),"
                "SUM(CASE WHEN estimated_expenses IS NULL THEN 1 ELSE 0 END) "
                "FROM research_trades"
            ).fetchone()
            open_count = self.connection.execute(
                "SELECT COUNT(*) FROM research_positions"
            ).fetchone()[0]
        return {
            "market_observations": int(observation_count),
            "observation_candidate_total": int(decision_metrics[0]),
            "signals_generated": int(decision_metrics[1]),
            "entries_approved": int(decision_metrics[2]),
            "entries_rejected": int(decision_metrics[3]),
            "blocked_reason": (
                latest_blocked_reason[0] if latest_blocked_reason else ""
            ),
            "research_signals": int(research_signal_metrics[0] or 0),
            "research_entries_approved": int(research_signal_metrics[1] or 0),
            "research_entries_rejected": int(research_signal_metrics[2] or 0),
            "research_completed_outcomes": int(completed[0]),
            "research_net_pnl": float(completed[1]),
            "research_estimated_expenses": float(completed[2]),
            "research_funding_unknown_trades": int(completed[3] or 0),
            "research_open_positions": int(open_count),
        }

    def market_data(self) -> dict[str, dict[int, float]]:
        with self.lock:
            rows = self.connection.execute(
                "SELECT symbol,returns_json FROM forward_market_data"
            ).fetchall()
        result = {}
        for symbol, payload in rows:
            try:
                result[symbol] = {
                    int(key): float(value)
                    for key, value in json.loads(payload).items()
                }
            except (TypeError, ValueError, json.JSONDecodeError):
                result[symbol] = {}
        return result

    def open_short(
        self,
        candidate,
        *,
        margin: float,
        leverage: float,
        fee_rate: float,
        slippage_bps: float,
        emergency_stop_roi_pct: float,
        take_profit_roi_pct: float,
        fixed_stop_roi_pct: float,
        size_override: float | None = None,
        minimum_amount: float = 0.0,
        minimum_cost: float = 0.0,
        contract_size: float = 1.0,
    ) -> dict:
        entry = float(candidate.close)
        if entry <= 0 or margin <= 0 or leverage <= 0:
            raise ValueError("forward paper position values must be positive")
        size = (
            float(size_override)
            if size_override is not None
            else margin * leverage / entry
        )
        if size <= 0:
            raise ValueError("forward paper position size must be positive")
        notional = size * entry * contract_size
        if size < minimum_amount:
            raise ValueError("forward paper position is below exchange minimum amount")
        if notional < minimum_cost:
            raise ValueError("forward paper position is below exchange minimum cost")
        margin = notional / leverage
        position_id = str(uuid.uuid4())
        emergency = entry * (1.0 + emergency_stop_roi_pct / (100.0 * leverage))
        take_profit = entry * (1.0 - take_profit_roi_pct / (100.0 * leverage))
        fixed_stop = entry * (1.0 + fixed_stop_roi_pct / (100.0 * leverage))
        signals = {
            "strategy": self.strategy,
            "family": STRATEGY_FAMILY[self.strategy],
            "exit_mode": self.exit_mode,
            "change_24h_pct": candidate.change_24h_pct,
            "trend_score": candidate.trend_score,
            "pullback_score": candidate.pullback_score,
            "price_action_score": candidate.price_action_score,
            "macd_score": candidate.macd_score,
            "rsi_score": candidate.rsi_score,
            "volume_score": candidate.volume_score,
            "market_returns_observations": len(candidate.market_returns),
        }
        with self.lock:
            self.connection.execute("BEGIN IMMEDIATE")
            try:
                self.connection.execute(
                    "INSERT INTO forward_positions (position_id,symbol,entry_price,"
                    "current_price,size,margin,leverage,entry_at,entry_score,"
                    "entry_signals,entry_fee_rate,entry_slippage_bps,"
                    "emergency_stop_price,take_profit_price,fixed_stop_price,"
                    "trailing_active,lowest_price,trailing_stop_price) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL)",
                    (
                        position_id,
                        candidate.symbol,
                        entry,
                        entry,
                        size,
                        margin,
                        leverage,
                        _utc_now(),
                        float(candidate.score),
                        json.dumps(signals, sort_keys=True),
                        fee_rate,
                        slippage_bps,
                        emergency,
                        take_profit,
                        fixed_stop,
                        0,
                        entry,
                    ),
                )
                self.connection.commit()
            except Exception:
                self.connection.rollback()
                raise
        return self.get_position(position_id)

    def update_position(self, position: dict) -> None:
        with self.lock, self.connection:
            self.connection.execute(
                "UPDATE forward_positions SET current_price=?,trailing_active=?,"
                "lowest_price=?,trailing_stop_price=?,max_favorable_excursion=?,"
                "max_adverse_excursion=?,stop_triggered_at=?,pending_exit_reason=?,"
                "pending_stop_trigger_price=? WHERE position_id=?",
                (
                    position["current_price"],
                    int(position["trailing_active"]),
                    position["lowest_price"],
                    position["trailing_stop_price"],
                    position["max_favorable_excursion"],
                    position["max_adverse_excursion"],
                    position["stop_triggered_at"],
                    position["pending_exit_reason"],
                    position["pending_stop_trigger_price"],
                    position["position_id"],
                ),
            )

    def close_position(self, position_id: str) -> None:
        with self.lock, self.connection:
            self.connection.execute(
                "DELETE FROM forward_positions WHERE position_id=?",
                (position_id,),
            )

    def reconcile_unavailable_position(
        self,
        position: dict,
        reason: str,
    ) -> None:
        last_price = float(position.get("current_price") or position["entry_price"])
        with self.lock:
            self.connection.execute("BEGIN IMMEDIATE")
            try:
                self.connection.execute(
                    "INSERT OR IGNORE INTO forward_position_reconciliations "
                    "(position_id,strategy,symbol,entry_at,entry_price,"
                    "last_observed_price,reconciled_at,reason,accounting_status,"
                    "position_json) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (
                        position["position_id"],
                        self.strategy,
                        position["symbol"],
                        position["entry_at"],
                        float(position["entry_price"]),
                        last_price,
                        _utc_now(),
                        reason,
                        "UNRESOLVED_MARKET_UNAVAILABLE",
                        json.dumps(position, sort_keys=True, default=str),
                    ),
                )
                self.connection.execute(
                    "DELETE FROM forward_positions WHERE position_id=?",
                    (position["position_id"],),
                )
                self.connection.commit()
            except Exception:
                self.connection.rollback()
                raise

    def append_signal(
        self,
        candidate,
        *,
        qualified: bool,
        reasons: list[str],
    ) -> None:
        market_conditions = None
        if candidate is not None:
            market_conditions = json.dumps(
                {
                    "change_24h_pct": candidate.change_24h_pct,
                    "exit_mode": self.exit_mode,
                    "family": STRATEGY_FAMILY[self.strategy],
                    "market_returns_observations": len(candidate.market_returns),
                    "component_scores": {
                        "trend": candidate.trend_score,
                        "pullback": candidate.pullback_score,
                        "price_action": candidate.price_action_score,
                        "macd": candidate.macd_score,
                        "rsi": candidate.rsi_score,
                        "volume": candidate.volume_score,
                    },
                },
                sort_keys=True,
            )
        with self.lock, self.connection:
            self.connection.execute(
                "INSERT INTO forward_signals "
                "(observed_at,strategy,symbol,score,qualified,reasons,market_conditions) "
                "VALUES (?,?,?,?,?,?,?)",
                (
                    _utc_now(),
                    self.strategy,
                    candidate.symbol if candidate else None,
                    float(candidate.score) if candidate else 0.0,
                    int(qualified),
                    json.dumps(reasons),
                    market_conditions,
                ),
            )

    def latest_signal(self):
        with self.lock:
            row = self.connection.execute(
                "SELECT observed_at,symbol,score,qualified,reasons "
                "FROM forward_signals ORDER BY id DESC LIMIT 1"
            ).fetchone()
        if not row:
            return None
        try:
            reasons = json.loads(row[4])
        except json.JSONDecodeError:
            reasons = [row[4]]
        return {
            "observed_at": row[0],
            "symbol": row[1],
            "score": float(row[2]),
            "qualified": bool(row[3]),
            "reasons": reasons,
        }

    def save_exposure_snapshot(self, risk: RiskManager) -> dict:
        positions = self.positions()
        returns = self.market_data()
        threshold = float(self.config.get("forward_correlation_threshold", 0.80))
        parent = {position["symbol"]: position["symbol"] for position in positions}

        def find(symbol):
            while parent[symbol] != symbol:
                parent[symbol] = parent[parent[symbol]]
                symbol = parent[symbol]
            return symbol

        correlations = []
        for index, left in enumerate(positions):
            for right in positions[index + 1:]:
                corr = _correlation(
                    returns.get(left["symbol"], {}),
                    returns.get(right["symbol"], {}),
                )
                if corr is not None:
                    correlations.append(
                        {
                            "symbols": [left["symbol"], right["symbol"]],
                            "correlation": corr,
                        }
                    )
                    if corr >= threshold:
                        parent[find(left["symbol"])] = find(right["symbol"])
        clusters = {}
        for position in positions:
            clusters.setdefault(find(position["symbol"]), []).append(position)
        cluster_rows = [
            {
                "symbols": [item["symbol"] for item in group],
                "margin": sum(float(item["margin"]) for item in group),
                "notional": sum(
                    float(item["margin"]) * float(item["leverage"])
                    for item in group
                ),
            }
            for group in clusters.values()
        ]
        correlated_margin = max(
            (item["margin"] for item in cluster_rows),
            default=0.0,
        )
        margin_exposure = sum(float(item["margin"]) for item in positions)
        notional_exposure = sum(
            float(item["margin"]) * float(item["leverage"])
            for item in positions
        )
        unrealized_gross = sum(
            float(item["size"])
            * (float(item["entry_price"]) - float(item["current_price"]))
            for item in positions
        )
        unrealized_costs = sum(
            float(item["size"]) * (
                float(item["entry_price"]) * float(item["entry_fee_rate"])
                + float(item["current_price"]) * float(item["entry_fee_rate"])
                + (
                    float(item["entry_price"]) + float(item["current_price"])
                ) * float(item["entry_slippage_bps"]) / 10_000.0
            )
            for item in positions
        )
        unrealized_net_estimate = unrealized_gross - unrealized_costs
        equity = max(
            0.0,
            float(risk.active_capital)
            + float(risk.saved_profits)
            + unrealized_net_estimate,
        )
        with self.lock:
            metric = self.connection.execute(
                "SELECT peak_equity,maximum_drawdown_pct "
                "FROM forward_account_metrics WHERE id=1"
            ).fetchone()
            peak = max(float(metric[0]), equity)
            drawdown = (peak - equity) / peak * 100.0 if peak > 0 else 0.0
            maximum_drawdown = max(float(metric[1]), drawdown)
            with self.connection:
                self.connection.execute(
                    "UPDATE forward_account_metrics SET peak_equity=?,"
                    "maximum_drawdown_pct=?,updated_at=? WHERE id=1",
                    (peak, maximum_drawdown, _utc_now()),
                )
                self.connection.execute(
                    "INSERT INTO forward_exposure_snapshots "
                    "(observed_at,position_count,margin_exposure,notional_exposure,"
                    "correlated_margin,details_json) VALUES (?,?,?,?,?,?)",
                    (
                        _utc_now(),
                        len(positions),
                        margin_exposure,
                        notional_exposure,
                        correlated_margin,
                        json.dumps(
                            {"clusters": cluster_rows, "correlations": correlations},
                            sort_keys=True,
                        ),
                    ),
                )
                self.connection.execute(
                    "DELETE FROM forward_exposure_snapshots WHERE id NOT IN "
                    "(SELECT id FROM forward_exposure_snapshots ORDER BY id DESC LIMIT 500)"
                )
        return {
            "position_count": len(positions),
            "margin_exposure": margin_exposure,
            "notional_exposure": notional_exposure,
            "correlated_margin": correlated_margin,
            "clusters": cluster_rows,
            "correlations": correlations,
            "equity": equity,
            "unrealized_gross_pnl": unrealized_gross,
            "unrealized_net_estimate": unrealized_net_estimate,
            "peak_equity": peak,
            "maximum_drawdown_pct": maximum_drawdown,
        }

    def correlation_to_positions(self, symbol: str, candidate_returns) -> tuple[float, float]:
        candidate = _returns_map(candidate_returns)
        returns = self.market_data()
        position_margin = 0.0
        max_corr = 0.0
        for position in self.positions():
            corr = _correlation(candidate, returns.get(position["symbol"], {}))
            if corr is not None:
                max_corr = max(max_corr, corr)
                if corr >= float(self.config.get("forward_correlation_threshold", 0.80)):
                    position_margin += float(position["margin"])
        return position_margin, max_corr


class StrategyForwardPaper:
    """Isolated paper portfolios fed the same completed market snapshot."""

    def __init__(
        self,
        config: dict,
        exchange,
        operation_lock=None,
        *,
        strategies: tuple[str, ...] = STRATEGIES,
        database_paths: dict[str, Path] | None = None,
    ):
        self.config = dict(config)
        self.exchange = exchange
        self.operation_lock = operation_lock or threading.RLock()
        self.strategies = tuple(strategies)
        paths = database_paths or STRATEGY_DATABASES
        self.accounts = {}
        self.started = False
        self.stop_event = threading.Event()
        self.shutdown_when_flat = threading.Event()
        self.monitor_thread = None
        for strategy in self.strategies:
            path = paths[strategy]
            path.parent.mkdir(parents=True, exist_ok=True)
            account_config = {
                **self.config,
                "paper_trading": True,
                "live_trading_enabled": False,
            }
            self.accounts[strategy] = {
                "path": path,
                "history": TradeHistory(path),
                "risk": RiskManager(account_config, path),
                "runtime": RuntimeState(path),
                "book": _PortfolioBook(path, strategy, account_config),
            }
            self.accounts[strategy]["runtime"].set_status("running")
            self.accounts[strategy]["runtime"].update_status(
                "running", "forward_paper", "waiting for signal"
            )

    def start(self) -> None:
        if self.started:
            return
        self.stop_event.clear()
        self.monitor_thread = threading.Thread(
            target=self._monitor_loop,
            name="four-strategy-paper-position-monitor",
            daemon=False,
        )
        self.monitor_thread.start()
        self.started = True

    def process_signals(self, strategy_candidates: dict[str, list]) -> None:
        all_candidates = [
            item
            for candidate_list in strategy_candidates.values()
            for item in candidate_list
        ]
        data_unavailable = [
            item
            for item in all_candidates
            if any(
                "market data unavailable" in reason.lower()
                or "candle is stale" in reason.lower()
                for reason in item.rejection_reasons
            )
        ]
        market_state = (
            "OFFLINE"
            if all_candidates and len(data_unavailable) == len(all_candidates)
            else "STALE DATA"
            if data_unavailable
            else "CONNECTED"
        )
        market_error = (
            f"Fresh OHLCV unavailable for {len(data_unavailable)} "
            f"of {len(all_candidates)} candidates"
            if data_unavailable else ""
        )
        for account in self.accounts.values():
            account["book"].save_market_data(all_candidates)
            account["runtime"].set_market_state(market_state, market_error)

        for strategy, account in self.accounts.items():
            book: _PortfolioBook = account["book"]
            risk: RiskManager = account["risk"]
            family = STRATEGY_FAMILY[strategy]
            candidates = strategy_candidates.get(family, [])
            qualified = [
                candidate for candidate in candidates
                if candidate.score >= float(self.config["minimum_entry_score"])
                and not candidate.rejection_reasons
            ]
            qualified.sort(key=lambda candidate: candidate.score, reverse=True)
            if qualified:
                signal_candidate = qualified[0]
                signal_reasons = []
            elif candidates:
                signal_candidate = max(candidates, key=lambda item: item.score)
                signal_reasons = list(signal_candidate.rejection_reasons)
                if not signal_reasons:
                    signal_reasons.append("candidate score below entry threshold")
            else:
                signal_candidate = None
                signal_reasons = ["no market candidates"]

            research_fee_rate = float(
                self.config.get("paper_taker_fee_rate", 0.0005)
            )
            if self.config.get("forward_record_research_signals", True):
                for candidate in qualified:
                    try:
                        market = self.exchange.exchange.market(candidate.symbol)
                        market_fee = market.get("taker") if market else None
                        if market_fee is not None and float(market_fee) >= 0:
                            research_fee_rate = float(market_fee)
                    except Exception:
                        pass
                    book.open_research_signal(
                        candidate,
                        fee_rate=research_fee_rate,
                        leverage=float(self.config["leverage"]),
                        slippage_bps=float(
                            self.config.get("paper_slippage_bps", 5.0)
                        ),
                    )

            opened = 0
            blocked_reasons = []
            allowed_to_enter, risk_block_reason = risk.can_enter()
            for candidate in qualified:
                positions = book.positions()
                max_positions = max(
                    1, int(self.config.get("forward_max_positions", 10))
                )
                if len(positions) >= max_positions:
                    blocked_reasons.append("maximum simulated positions reached")
                    break
                if any(item["symbol"] == candidate.symbol for item in positions):
                    blocked_reasons.append(
                        f"{candidate.symbol} already open in this strategy"
                    )
                    continue
                if not allowed_to_enter:
                    blocked_reasons.append(risk_block_reason)
                    break

                active_capital = float(risk.active_capital)
                per_position_cap = active_capital * float(
                    self.config.get("forward_max_position_margin_pct", 8.0)
                ) / 100.0
                portfolio_cap = active_capital * float(
                    self.config.get("forward_max_portfolio_margin_pct", 80.0)
                ) / 100.0
                current_margin = sum(float(item["margin"]) for item in positions)
                margin = min(per_position_cap, portfolio_cap - current_margin)
                if margin <= 0:
                    blocked_reasons.append("portfolio simulated margin cap reached")
                    break

                market = self.exchange.exchange.market(candidate.symbol)
                market_fee = market.get("taker") if market else None
                fee_rate = (
                    float(market_fee)
                    if market_fee is not None and float(market_fee) >= 0
                    else float(self.config.get("paper_taker_fee_rate", 0.0005))
                )
                size_override = None
                minimum_amount = 0.0
                minimum_cost = 0.0
                contract_size = float(market.get("contractSize") or 1.0)
                if strategy == HIGH_FREQUENCY_STRATEGY:
                    raw_size = (
                        margin * float(self.config["leverage"])
                        / (float(candidate.close) * contract_size)
                    )
                    amount_precision = getattr(
                        self.exchange.exchange,
                        "amount_to_precision",
                        None,
                    )
                    if callable(amount_precision):
                        try:
                            size_override = float(
                                amount_precision(candidate.symbol, raw_size)
                            )
                        except Exception:
                            size_override = raw_size
                    else:
                        size_override = raw_size
                    minimum_amount = float(
                        (market.get("limits", {}).get("amount") or {}).get("min")
                        or 0.0
                    )
                    minimum_cost = float(
                        (market.get("limits", {}).get("cost") or {}).get("min")
                        or 0.0
                    )
                    notional = (
                        size_override
                        * float(candidate.close)
                        * contract_size
                    )
                    margin = notional / float(self.config["leverage"])
                    if size_override < minimum_amount:
                        blocked_reasons.append(
                            f"{candidate.symbol} below exchange minimum amount"
                        )
                        continue
                    if notional < minimum_cost:
                        blocked_reasons.append(
                            f"{candidate.symbol} below exchange minimum notional"
                        )
                        continue
                    if margin <= 0:
                        blocked_reasons.append(
                            f"{candidate.symbol} produces no valid position margin"
                        )
                        continue

                correlated_margin, max_correlation = book.correlation_to_positions(
                    candidate.symbol,
                    candidate.market_returns,
                )
                correlated_limit = active_capital * float(
                    self.config.get("forward_max_correlated_margin_pct", 40.0)
                ) / 100.0
                if correlated_margin + margin > correlated_limit:
                    blocked_reasons.append(
                        f"correlated exposure cap reached "
                        f"(max observed correlation {max_correlation:.2f})"
                    )
                    continue

                book.open_short(
                    candidate,
                    margin=margin,
                    leverage=float(self.config["leverage"]),
                    fee_rate=fee_rate,
                    slippage_bps=float(self.config.get("paper_slippage_bps", 5.0)),
                    emergency_stop_roi_pct=float(
                        self.config["emergency_stop_gross_roi_pct"]
                    ),
                    take_profit_roi_pct=float(
                        self.config.get("paper_fixed_take_profit_gross_roi_pct", 10.0)
                    ),
                    fixed_stop_roi_pct=float(
                        self.config.get("paper_fixed_stop_loss_gross_roi_pct", 5.0)
                    ),
                    size_override=size_override,
                    minimum_amount=minimum_amount,
                    minimum_cost=minimum_cost,
                    contract_size=contract_size,
                )
                opened += 1

            if opened:
                signal_reasons.append(f"opened {opened} simulated position(s)")
            elif not qualified:
                signal_reasons.append("no candidate passed signal filters")
            elif blocked_reasons:
                signal_reasons.extend(dict.fromkeys(blocked_reasons))
            elif not signal_reasons:
                signal_reasons.append("no position opened")
            book.append_signal(
                signal_candidate,
                qualified=bool(qualified),
                reasons=signal_reasons,
            )
            blocked_reason = (
                risk_block_reason
                if not allowed_to_enter
                else (
                    "; ".join(dict.fromkeys(blocked_reasons))
                    if blocked_reasons
                    else (
                        "No candidate passed strategy filters"
                        if not qualified
                        else ""
                    )
                )
            )
            book.record_scan_observations(
                candidates,
                qualified,
                entries_approved=opened,
                entries_rejected=max(0, len(qualified) - opened),
                blocked_reason=blocked_reason,
            )
            book.save_exposure_snapshot(risk)
            account["runtime"].update_status(
                "running",
                "forward_paper",
                (
                    f"{signal_candidate.symbol} score {signal_candidate.score:.1f}"
                    if signal_candidate else "no candidate"
                ),
                "; ".join(signal_reasons),
            )

    def _observed_prices(self, symbols: list[str]) -> dict[str, float]:
        prices = {}
        failed = None
        for symbol in symbols:
            if failed is not None:
                continue
            try:
                ticker = self.exchange.fetch_ticker(symbol)
                value = ticker.get("last")
                if value is None or float(value) <= 0:
                    raise RuntimeError(f"No valid observed price for {symbol}")
                prices[symbol] = float(value)
            except Exception as exc:
                if getattr(self.exchange, "is_retryable_error", lambda _error: False)(exc):
                    failed = exc
                if isinstance(exc, MarketSymbolUnavailable):
                    self._reconcile_unavailable_symbol(symbol, exc)
                for account in self.accounts.values():
                    if (
                        any(
                            position["symbol"] == symbol
                            for position in account["book"].positions()
                        )
                        or any(
                            position["symbol"] == symbol
                            for position in account["book"].research_open_positions()
                        )
                    ):
                        account["runtime"].log_execution_error(
                            f"Forward paper price unavailable for {symbol}: "
                            f"{type(exc).__name__}"
                        )
        if failed is not None:
            for account in self.accounts.values():
                if account["book"].positions():
                    account["runtime"].set_market_state("OFFLINE", str(failed))
        return prices

    def _reconcile_unavailable_symbol(
        self,
        symbol: str,
        error: MarketSymbolUnavailable,
    ) -> None:
        reason = f"{type(error).__name__}: {error}"
        for strategy, account in self.accounts.items():
            book: _PortfolioBook = account["book"]
            reconciled = False
            for position in book.positions():
                if position["symbol"] != symbol:
                    continue
                reconciled = True
                history: TradeHistory = account["history"]
                if not history.has_trade_id(position["position_id"]):
                    book.reconcile_unavailable_position(
                        position,
                        reason,
                    )
                else:
                    book.close_position(position["position_id"])

            for position in book.research_open_positions():
                if position["symbol"] == symbol:
                    reconciled = True
                    book.reconcile_unavailable_research_position(
                        position,
                        reason,
                    )

            if not reconciled:
                continue
            account["runtime"].log_execution_error(
                f"Forward paper position reconciled with unknown P&L: {reason}"
            )
            account["runtime"].update_status(
                "running",
                "forward_paper",
                (
                    f"{strategy}: unavailable-market positions closed at their "
                    "last saved marks; realized P&L remains unknown"
                ),
                reason,
            )

    def _monitor_research_position(
        self,
        strategy: str,
        account: dict,
        position: dict,
        price: float,
    ) -> None:
        book: _PortfolioBook = account["book"]
        entry = float(position["entry_price"])
        leverage = float(position["leverage"])
        pending_before = bool(position["pending_exit_reason"])
        reason = position["pending_exit_reason"]
        trigger = position["pending_stop_trigger_price"]
        if not reason:
            emergency_price = float(position["emergency_stop_price"])
            if position["exit_mode"] == "fixed":
                fixed_stop = float(position["fixed_stop_price"])
                if price >= min(fixed_stop, emergency_price):
                    reason = (
                        "fixed_stop_loss"
                        if fixed_stop <= emergency_price else "emergency_stop"
                    )
                    trigger = min(fixed_stop, emergency_price)
                elif price <= float(position["take_profit_price"]):
                    reason = "fixed_take_profit"
                    trigger = float(position["take_profit_price"])
            elif price >= emergency_price:
                reason = "emergency_stop"
                trigger = emergency_price
            else:
                trailing = TrailingStopState(
                    entry_price=entry,
                    lowest_price=float(position["lowest_price"]),
                    trailing_active=bool(position["trailing_active"]),
                    trailing_stop_price=(
                        float(position["trailing_stop_price"])
                        if position["trailing_stop_price"] is not None else None
                    ),
                    emergency_stop_price=emergency_price,
                )
                fired, trailing_price = trailing.update(
                    price,
                    leverage,
                    float(self.config["trailing_activation_gross_roi_pct"]),
                    float(self.config["trailing_distance_pct"]),
                )
                position["trailing_active"] = int(trailing.trailing_active)
                position["lowest_price"] = trailing.lowest_price
                position["trailing_stop_price"] = trailing_price
                if fired:
                    reason = "trailing_stop"
                    trigger = trailing_price

        gross_pnl = float(position["size"]) * (entry - price)
        position["current_price"] = price
        position["max_favorable_excursion"] = max(
            float(position["max_favorable_excursion"]), gross_pnl
        )
        position["max_adverse_excursion"] = min(
            float(position["max_adverse_excursion"]), gross_pnl
        )
        if reason and not position["stop_triggered_at"]:
            position["stop_triggered_at"] = _utc_now()
            position["pending_exit_reason"] = reason
            position["pending_stop_trigger_price"] = trigger
        book.update_research_position(position)
        if not reason or not pending_before:
            return

        triggered_at = datetime.fromisoformat(
            str(position["stop_triggered_at"]).replace("Z", "+00:00")
        )
        if triggered_at.tzinfo is None:
            triggered_at = triggered_at.replace(tzinfo=timezone.utc)
        elapsed = (
            datetime.now(timezone.utc) - triggered_at.astimezone(timezone.utc)
        ).total_seconds()
        if elapsed < max(
            0.0, float(self.config.get("paper_execution_delay_seconds", 1.0))
        ):
            return

        closed_at = _utc_now()
        fee_rate = float(position["entry_fee_rate"])
        try:
            market = self.exchange.exchange.market(position["symbol"])
            market_fee = market.get("taker") if market else None
            if market_fee is not None and float(market_fee) >= 0:
                fee_rate = float(market_fee)
        except Exception:
            pass
        funding_estimator = getattr(
            self.exchange, "estimate_paper_funding", None
        )
        funding = (
            funding_estimator(
                position["symbol"],
                position["entry_at"],
                closed_at,
                float(position["size"]) * entry,
            )
            if callable(funding_estimator)
            else {"amount": None, "source": "unavailable"}
        )
        costs = estimate_paper_costs(
            size=float(position["size"]),
            entry_price=entry,
            exit_price=price,
            margin=entry * float(position["size"]) / leverage,
            leverage=leverage,
            fee_rate=(float(position["entry_fee_rate"]) + fee_rate) / 2.0,
            slippage_bps=float(position["slippage_bps"]),
            funding_paid=funding.get("amount"),
        )
        costs["entry_fee"] = (
            float(position["size"]) * entry * float(position["entry_fee_rate"])
        )
        costs["exit_fee"] = float(position["size"]) * price * fee_rate
        costs["net_pnl"] = (
            costs["gross_pnl"]
            - costs["entry_fee"]
            - costs["exit_fee"]
            - costs["slippage"]
            - (
                float(funding["amount"])
                if funding.get("amount") is not None else 0.0
            )
            if funding.get("amount") is not None
            else None
        )
        costs["estimated_expenses"] = (
            costs["entry_fee"]
            + costs["exit_fee"]
            + costs["slippage"]
            + float(funding["amount"])
            if funding.get("amount") is not None
            else None
        )
        costs["funding"] = funding.get("amount")
        book.close_research_position(position, costs, reason)

    def _monitor_position(self, strategy: str, account: dict, position: dict, price: float):
        book: _PortfolioBook = account["book"]
        risk: RiskManager = account["risk"]
        leverage = float(position["leverage"])
        entry = float(position["entry_price"])
        pending_before = bool(position["pending_exit_reason"])
        reason = position["pending_exit_reason"]
        trigger = position["pending_stop_trigger_price"]
        if not reason:
            emergency_price = float(position["emergency_stop_price"])
            if EXIT_MODE[strategy] == "fixed":
                fixed_stop = float(position["fixed_stop_price"])
                if price >= min(fixed_stop, emergency_price):
                    reason = (
                        "fixed_stop_loss"
                        if fixed_stop <= emergency_price
                        else "emergency_stop"
                    )
                    trigger = min(fixed_stop, emergency_price)
                elif price <= float(position["take_profit_price"]):
                    reason = "fixed_take_profit"
                    trigger = float(position["take_profit_price"])
            elif price >= emergency_price:
                reason = "emergency_stop"
                trigger = emergency_price
            else:
                trailing = TrailingStopState(
                    entry_price=entry,
                    lowest_price=float(position["lowest_price"]),
                    trailing_active=bool(position["trailing_active"]),
                    trailing_stop_price=(
                        float(position["trailing_stop_price"])
                        if position["trailing_stop_price"] is not None else None
                    ),
                    emergency_stop_price=emergency_price,
                )
                fired, trailing_price = trailing.update(
                    price,
                    leverage,
                    float(self.config["trailing_activation_gross_roi_pct"]),
                    float(self.config["trailing_distance_pct"]),
                )
                position["trailing_active"] = int(trailing.trailing_active)
                position["lowest_price"] = trailing.lowest_price
                position["trailing_stop_price"] = trailing_price
                if fired:
                    reason = "trailing_stop"
                    trigger = trailing_price

        gross_pnl = float(position["size"]) * (entry - price)
        position["current_price"] = price
        position["max_favorable_excursion"] = max(
            float(position["max_favorable_excursion"]), gross_pnl
        )
        position["max_adverse_excursion"] = min(
            float(position["max_adverse_excursion"]), gross_pnl
        )
        if reason and not position["stop_triggered_at"]:
            position["stop_triggered_at"] = _utc_now()
            position["pending_exit_reason"] = reason
            position["pending_stop_trigger_price"] = trigger
        book.update_position(position)
        if reason:
            delay = max(
                0.0,
                float(self.config.get("paper_execution_delay_seconds", 1.0)),
            )
            try:
                if not position["stop_triggered_at"]:
                    return
                triggered_at = datetime.fromisoformat(
                    str(position["stop_triggered_at"]).replace("Z", "+00:00")
                )
                if triggered_at.tzinfo is None:
                    triggered_at = triggered_at.replace(tzinfo=timezone.utc)
                elapsed = (
                    datetime.now(timezone.utc) - triggered_at.astimezone(timezone.utc)
                ).total_seconds()
                if not pending_before or elapsed < delay:
                    return
                self._close_observed_position(
                    strategy,
                    account,
                    position,
                    price,
                    reason,
                    trigger,
                )
            except Exception as exc:
                account["runtime"].log_execution_error(
                    f"Forward paper exit pending for {position['symbol']}: "
                    f"{type(exc).__name__}"
                )
                account["runtime"].update_status(
                    "error",
                    "forward_paper",
                    f"Exit pending for {position['symbol']}; position retained",
                    f"{type(exc).__name__}",
                )

    def _close_observed_position(
        self,
        strategy: str,
        account: dict,
        position: dict,
        exit_price: float,
        reason: str,
        trigger: float | None,
    ) -> None:
        history: TradeHistory = account["history"]
        risk: RiskManager = account["risk"]
        book: _PortfolioBook = account["book"]
        position_id = position["position_id"]
        if history.has_trade_id(position_id):
            risk.reconcile()
            book.close_position(position_id)
            return
        closed_at = _utc_now()
        fee_rate = float(position["entry_fee_rate"])
        try:
            market = self.exchange.exchange.market(position["symbol"])
            current_fee = market.get("taker") if market else None
            if current_fee is not None and float(current_fee) >= 0:
                fee_rate = float(current_fee)
        except Exception:
            pass
        funding = self.exchange.estimate_paper_funding(
            position["symbol"],
            position["entry_at"],
            closed_at,
            float(position["size"]) * float(position["entry_price"]),
        )
        costs = estimate_paper_costs(
            size=float(position["size"]),
            entry_price=float(position["entry_price"]),
            exit_price=exit_price,
            margin=float(position["margin"]),
            leverage=float(position["leverage"]),
            fee_rate=(float(position["entry_fee_rate"]) + fee_rate) / 2.0,
            slippage_bps=float(position["entry_slippage_bps"]),
            funding_paid=funding.get("amount"),
        )
        entry_fee = (
            float(position["size"])
            * float(position["entry_price"])
            * float(position["entry_fee_rate"])
        )
        exit_fee = float(position["size"]) * exit_price * fee_rate
        costs["entry_fee"] = entry_fee
        costs["exit_fee"] = exit_fee
        costs["known_trading_pnl"] = (
            costs["gross_pnl"]
            - entry_fee
            - exit_fee
            - costs["slippage"]
        )
        costs["net_pnl"] = (
            costs["known_trading_pnl"] - float(funding["amount"])
            if funding.get("amount") is not None
            else None
        )
        costs["net_roi_pct"] = (
            costs["net_pnl"] / float(position["margin"]) * 100.0
            if costs["net_pnl"] is not None
            else None
        )
        if costs["estimated_expenses"] is not None:
            costs["estimated_expenses"] = (
                entry_fee + exit_fee + costs["slippage"] + float(funding["amount"])
            )
        rowid = history.record(
            position["symbol"],
            costs["net_pnl"],
            float(position["entry_price"]),
            exit_price,
            fees=entry_fee + exit_fee,
            funding=funding.get("amount"),
            slippage=costs["slippage"],
            trade_id=position_id,
            closed_at=closed_at,
            entry_at=position["entry_at"],
            entry_score=position["entry_score"],
            entry_signals=position["entry_signals"],
            position_size=float(position["size"]),
            leverage=float(position["leverage"]),
            exit_reason=reason,
            stop_triggered_at=position["stop_triggered_at"],
            stop_trigger_price=trigger,
            observed_exit_price=exit_price,
            max_favorable_excursion=float(position["max_favorable_excursion"]),
            max_adverse_excursion=float(position["max_adverse_excursion"]),
            gross_pnl=costs["gross_pnl"],
            estimated_entry_fee=entry_fee,
            estimated_exit_fee=exit_fee,
            estimated_slippage=costs["slippage"],
            estimated_funding=funding.get("amount"),
            estimated_expenses=costs["estimated_expenses"],
            gross_roi_pct=costs["gross_roi_pct"],
            net_roi_pct=costs["net_roi_pct"],
            known_trading_pnl=costs["known_trading_pnl"],
            funding_adjustment=funding.get("amount"),
            accounting_status=(
                "FINAL_NET"
                if costs["net_pnl"] is not None
                else "PROVISIONAL_FUNDING_UNKNOWN"
            ),
            expense_source=(
                "BingX public taker metadata or configured fee estimate; "
                f"configured slippage {position['entry_slippage_bps']:g} bps per side"
            ),
            funding_source=funding.get("source"),
            funding_status=funding.get("status"),
            funding_settlement_count=(
                funding.get("coverage", {}).get("settlement_count")
            ),
            funding_missing_settlement_count=(
                funding.get("coverage", {}).get("missing_count")
            ),
        )
        if costs["net_pnl"] is not None:
            risk.record_closed_trade(
                costs["net_pnl"],
                event_id=position_id,
                history_rowid=rowid,
                closed_at=closed_at,
            )
        else:
            risk.record_provisional_closed_trade(
                costs["known_trading_pnl"],
                event_id=position_id,
                history_rowid=rowid,
                closed_at=closed_at,
            )
        book.close_position(position_id)
        account["runtime"].update_status(
            "running",
            "forward_paper",
            (
                f"{strategy}: {reason}; observed exit {exit_price}; "
                f"estimated net P/L {costs['net_pnl']:.6f}"
            ),
            "",
        )

    def _monitor_loop(self) -> None:
        interval = max(
            0.5,
            float(self.config.get("position_monitor_interval_seconds", 2)),
        )
        while not self.stop_event.is_set():
            open_positions = [
                (strategy, account, position)
                for strategy, account in self.accounts.items()
                for position in account["book"].positions()
            ]
            research_positions = [
                (strategy, account, position)
                for strategy, account in self.accounts.items()
                for position in account["book"].research_open_positions()
            ]
            if self.shutdown_when_flat.is_set() and not open_positions and not research_positions:
                return
            prices = self._observed_prices(
                list(dict.fromkeys(
                    item[2]["symbol"]
                    for item in (*open_positions, *research_positions)
                ))
            ) if open_positions or research_positions else {}
            for strategy, account, position in open_positions:
                price = prices.get(position["symbol"])
                if price is None:
                    continue
                try:
                    self._monitor_position(strategy, account, position, price)
                except Exception as exc:
                    account["runtime"].log_execution_error(
                        f"Forward paper position monitor: "
                        f"{type(exc).__name__}: {exc}"
                    )
                    account["runtime"].update_status(
                        "error",
                        "forward_paper",
                        f"Monitoring failed for {position['symbol']}; position preserved",
                        f"{type(exc).__name__}",
                    )
            for strategy, account, position in research_positions:
                price = prices.get(position["symbol"])
                if price is None:
                    continue
                try:
                    self._monitor_research_position(
                        strategy, account, position, price
                    )
                except Exception as exc:
                    account["runtime"].log_execution_error(
                        f"Research-only monitor for {position['symbol']}: "
                        f"{type(exc).__name__}: {exc}"
                    )
            for account in self.accounts.values():
                account["book"].save_exposure_snapshot(account["risk"])
            self.stop_event.wait(interval)

    def status(self) -> dict:
        result = {}
        for strategy, account in self.accounts.items():
            positions = account["book"].positions()
            stats = account["history"].statistics()
            exposure = account["book"].save_exposure_snapshot(account["risk"])
            risk_allowed, risk_reason = account["risk"].can_enter()
            research_metrics = account["book"].research_metrics()
            result[strategy] = {
                "strategy": strategy,
                "family": STRATEGY_FAMILY[strategy],
                "exit_mode": EXIT_MODE[strategy],
                "positions": positions,
                "position": positions[0] if positions else None,
                "position_count": len(positions),
                "active_capital": account["risk"].active_capital,
                "saved_profits": account["risk"].saved_profits,
                "daily_realized_pnl": account["risk"].daily_realized_pnl,
                "risk_reconciled": account["risk"].reconciled,
                "daily_loss_limit_reached": account["risk"].daily_loss_limit_reached,
                "entry_block_reason": (
                    risk_reason if not risk_allowed else ""
                ),
                "latest_entry_rejection_reason": research_metrics[
                    "blocked_reason"
                ],
                "completed_trades": stats["total_trades"],
                "win_rate_pct": stats["win_rate"],
                "net_pnl": stats["net_pnl"],
                "profit_factor": stats["profit_factor"],
                "estimated_expenses": stats["estimated_expenses"],
                "expense_complete_trades": stats["expense_complete_trades"],
                "maximum_drawdown_pct": exposure["maximum_drawdown_pct"],
                "margin_exposure": exposure["margin_exposure"],
                "notional_exposure": exposure["notional_exposure"],
                "correlated_margin": exposure["correlated_margin"],
                "unrealized_gross_pnl": exposure["unrealized_gross_pnl"],
                "unrealized_net_estimate": exposure["unrealized_net_estimate"],
                "correlated_clusters": exposure["clusters"],
                "latest_signal": account["book"].latest_signal(),
                **research_metrics,
            }
        return result

    def request_shutdown_when_flat(self) -> None:
        self.shutdown_when_flat.set()
        if not any(
            account["book"].positions()
            or account["book"].research_open_positions()
            for account in self.accounts.values()
        ):
            self.stop_event.set()

    def has_open_positions(self) -> bool:
        return any(
            account["book"].positions()
            or account["book"].research_open_positions()
            for account in self.accounts.values()
        )

    def join(self, timeout: float = 5.0) -> None:
        if self.monitor_thread:
            self.monitor_thread.join(timeout=timeout)


class HighFrequencyPaperExperiment(StrategyForwardPaper):
    """Paper-only three-position experiment using the primary paper signals."""

    def __init__(
        self,
        config: dict,
        exchange,
        *,
        original_risk: RiskManager,
        original_broker,
        operation_lock=None,
    ):
        max_positions = int(config.get("high_frequency_max_positions", 50))
        if not 1 <= max_positions <= 50:
            raise ValueError("high-frequency experiment allows one to fifty positions")
        portfolio_margin_pct = float(
            config.get("forward_max_portfolio_margin_pct", 80.0)
        )
        if not 0 < portfolio_margin_pct <= 100:
            raise ValueError("high-frequency portfolio margin cap must be in (0, 100]")
        starting_capital = float(
            config.get("high_frequency_starting_capital", 8.0)
        )
        if not math.isfinite(starting_capital) or starting_capital <= 0:
            raise ValueError("high-frequency starting capital must be positive")
        experiment_config = {
            **config,
            "paper_trading": True,
            "live_trading_enabled": False,
            "starting_active_capital": starting_capital,
            "saved_profits": 0.0,
            "forward_max_positions": max_positions,
            "forward_max_position_margin_pct": portfolio_margin_pct / max_positions,
            "forward_record_research_signals": False,
        }
        super().__init__(
            experiment_config,
            exchange,
            operation_lock,
            strategies=(HIGH_FREQUENCY_STRATEGY,),
            database_paths={
                HIGH_FREQUENCY_STRATEGY: HIGH_FREQUENCY_DATABASE,
            },
        )
        self.original_risk = original_risk
        self.original_broker = original_broker
        self.max_positions = max_positions
        self.account = self.accounts[HIGH_FREQUENCY_STRATEGY]
        self.book: _PortfolioBook = self.account["book"]
        self.connection = self.book.connection
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS high_frequency_metadata "
            "(key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS high_frequency_signal_ledger "
            "(symbol TEXT NOT NULL, source_candle_at INTEGER NOT NULL, "
            "first_seen_at TEXT NOT NULL, score REAL NOT NULL, status TEXT NOT NULL, "
            "reason TEXT NOT NULL DEFAULT '', position_id TEXT, "
            "PRIMARY KEY(symbol, source_candle_at))"
        )
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS high_frequency_signal_events "
            "(id INTEGER PRIMARY KEY AUTOINCREMENT, observed_at TEXT NOT NULL, "
            "symbol TEXT NOT NULL, source_candle_at INTEGER, score REAL NOT NULL, "
            "signal_detected INTEGER NOT NULL, accepted INTEGER NOT NULL, "
            "rejected INTEGER NOT NULL, status TEXT NOT NULL, reason TEXT NOT NULL)"
        )
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS high_frequency_comparison_snapshots "
            "(id INTEGER PRIMARY KEY AUTOINCREMENT, observed_at TEXT NOT NULL, "
            "experiment_equity REAL NOT NULL, experiment_margin REAL NOT NULL, "
            "original_equity REAL, original_margin REAL)"
        )
        self.connection.commit()
        self._recover_pending_signals()
        self._ensure_experiment_started()

    def _original_exposure(self) -> dict:
        with self.original_risk.lock:
            active_capital = float(self.original_risk.active_capital)
            saved_profits = float(self.original_risk.saved_profits)
        position = self.original_broker.get_position()
        margin = 0.0
        notional = 0.0
        unrealized = 0.0
        if position:
            entry = float(position["entry_price"])
            current = float(position["current_price"])
            size = float(position["size"])
            margin = float(position["margin"])
            notional = size * current
            gross = size * (entry - current)
            fee_rate = (
                float(position["entry_fee_rate"])
                if position.get("entry_fee_rate") is not None
                else float(self.config.get("paper_taker_fee_rate", 0.0005))
            )
            slippage_bps = (
                float(position["entry_slippage_bps"])
                if position.get("entry_slippage_bps") is not None
                else float(self.config.get("paper_slippage_bps", 5.0))
            )
            closing_costs = (
                size * entry * fee_rate
                + size * current * fee_rate
                + (size * entry + size * current) * slippage_bps / 10_000.0
            )
            unrealized = gross - closing_costs
        return {
            "equity": max(
                0.0,
                active_capital + saved_profits + unrealized,
            ),
            "margin": margin,
            "notional": notional,
        }

    def _recover_pending_signals(self) -> None:
        pending = self.connection.execute(
            "SELECT symbol,source_candle_at,first_seen_at FROM "
            "high_frequency_signal_ledger WHERE status='PENDING'"
        ).fetchall()
        if not pending:
            return
        open_by_symbol = {
            position["symbol"]: position for position in self.book.positions()
        }
        with self.book.lock, self.connection:
            for symbol, source_candle, first_seen_at in pending:
                position = open_by_symbol.get(symbol)
                if position:
                    disposition = "ACCEPTED"
                    reason = "recovered open paper position after restart"
                    position_id = position["position_id"]
                else:
                    closed = self.account["history"].connection.execute(
                        "SELECT trade_id FROM trades WHERE symbol=? AND entry_at>=? "
                        "ORDER BY rowid DESC LIMIT 1",
                        (symbol, first_seen_at),
                    ).fetchone()
                    if closed:
                        disposition = "ACCEPTED"
                        reason = "recovered completed paper trade after restart"
                        position_id = closed[0]
                    else:
                        disposition = "RECOVERY_UNCERTAIN"
                        reason = (
                            "processing was interrupted; signal was not replayed "
                            "to prevent a duplicate entry"
                        )
                        position_id = None
                self.connection.execute(
                    "UPDATE high_frequency_signal_ledger SET status=?,reason=?,"
                    "position_id=? WHERE symbol=? AND source_candle_at=?",
                    (
                        disposition,
                        reason,
                        position_id,
                        symbol,
                        source_candle,
                    ),
                )

    def _ensure_experiment_started(self) -> None:
        if self.connection.execute(
            "SELECT 1 FROM high_frequency_metadata WHERE key='started_at'"
        ).fetchone():
            return
        now = _utc_now()
        original = self._original_exposure()
        starting_equity = float(self.config["starting_active_capital"])
        self.connection.executemany(
            "INSERT OR IGNORE INTO high_frequency_metadata(key,value) VALUES (?,?)",
            (
                ("started_at", now),
                ("starting_capital", str(starting_equity)),
                ("comparison_starting_equity", str(original["equity"])),
            ),
        )
        self.connection.execute(
            "INSERT INTO high_frequency_comparison_snapshots "
            "(observed_at,experiment_equity,experiment_margin,original_equity,"
            "original_margin) VALUES (?,?,?,?,?)",
            (
                now,
                starting_equity,
                0.0,
                original["equity"],
                original["margin"],
            ),
        )
        self.connection.commit()

    def _save_comparison_snapshot(self) -> None:
        original = self._original_exposure()
        exposure = self.book.save_exposure_snapshot(self.account["risk"])
        with self.book.lock, self.connection:
            self.connection.execute(
                "INSERT INTO high_frequency_comparison_snapshots "
                "(observed_at,experiment_equity,experiment_margin,original_equity,"
                "original_margin) VALUES (?,?,?,?,?)",
                (
                    _utc_now(),
                    float(exposure["equity"]),
                    float(exposure["margin_exposure"]),
                    original["equity"],
                    original["margin"],
                ),
            )

    def process_signals(self, strategy_candidates: dict[str, list]) -> None:
        candidates = [
            replace(
                item,
                rejection_reasons=tuple(item.rejection_reasons),
            )
            for item in strategy_candidates.get("TOP LOSERS", [])
        ]
        threshold = float(self.config["minimum_entry_score"])
        scan_at = _utc_now()
        ledger_keys: dict[int, tuple[str, int] | None] = {}
        duplicate_candidates: set[int] = set()
        with self.book.lock:
            for candidate in candidates:
                candle_times = [
                    int(timestamp)
                    for timestamp, _ in candidate.market_returns
                ]
                source_candle = max(candle_times) if candle_times else None
                key = (
                    (candidate.symbol, source_candle)
                    if source_candle is not None
                    else None
                )
                ledger_keys[id(candidate)] = key
                if candidate.score < threshold:
                    continue
                if key is None:
                    candidate.rejection_reasons += (
                        "completed-candle timestamp unavailable",
                    )
                    continue
                cursor = self.connection.execute(
                    "INSERT OR IGNORE INTO high_frequency_signal_ledger "
                    "(symbol,source_candle_at,first_seen_at,score,status) "
                    "VALUES (?,?,?,?, 'PENDING')",
                    (key[0], key[1], scan_at, float(candidate.score)),
                )
                if cursor.rowcount == 0:
                    duplicate_candidates.add(id(candidate))
                    candidate.rejection_reasons += (
                        "completed-candle signal already processed",
                    )
            self.connection.commit()

        before_ids = {
            position["position_id"]
            for position in self.book.positions()
        }
        self._ensure_experiment_started()
        self._save_comparison_snapshot()
        super().process_signals({"TOP LOSERS": candidates})
        minimum_reasons: dict[int, str] = {}
        for candidate in candidates:
            if candidate.score < threshold:
                continue
            try:
                market = self.exchange.exchange.market(candidate.symbol)
                contract_size = float(market.get("contractSize") or 1.0)
                minimum_amount = float(
                    (market.get("limits", {}).get("amount") or {}).get("min")
                    or 0.0
                )
                minimum_cost = float(
                    (market.get("limits", {}).get("cost") or {}).get("min")
                    or 0.0
                )
                positions = self.book.positions()
                remaining_margin = max(
                    0.0,
                    float(self.config["starting_active_capital"])
                    * float(self.config["forward_max_portfolio_margin_pct"])
                    / 100.0
                    - sum(float(position["margin"]) for position in positions),
                )
                slot_margin = remaining_margin / max(
                    1,
                    int(self.config["forward_max_positions"])
                    - len(positions),
                )
                raw_size = (
                    slot_margin
                    * float(self.config["leverage"])
                    / (float(candidate.close) * contract_size)
                )
                amount_precision = getattr(
                    self.exchange.exchange,
                    "amount_to_precision",
                    None,
                )
                size = (
                    float(amount_precision(candidate.symbol, raw_size))
                    if callable(amount_precision)
                    else raw_size
                )
                notional = size * float(candidate.close) * contract_size
                if size < minimum_amount:
                    minimum_reasons[id(candidate)] = (
                        f"{candidate.symbol} below exchange minimum amount"
                    )
                elif notional < minimum_cost:
                    minimum_reasons[id(candidate)] = (
                        f"{candidate.symbol} below exchange minimum notional"
                    )
            except Exception as exc:
                minimum_reasons[id(candidate)] = (
                    f"{candidate.symbol} exchange sizing unavailable: "
                    f"{type(exc).__name__}"
                )
        after = self.book.positions()
        opened_by_symbol = {
            position["symbol"]: position
            for position in after
            if position["position_id"] not in before_ids
        }
        last_decision = self.connection.execute(
            "SELECT blocked_reason FROM forward_scan_decisions "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
        blocked_reason = str(last_decision[0] or "") if last_decision else ""
        with self.book.lock, self.connection:
            for candidate in candidates:
                key = ledger_keys[id(candidate)]
                detected = int(candidate.score >= threshold)
                opened = (
                    opened_by_symbol.get(candidate.symbol)
                    if key is not None and id(candidate) not in duplicate_candidates
                    else None
                )
                if opened:
                    disposition = "ACCEPTED"
                    reason = ""
                elif id(candidate) in duplicate_candidates:
                    disposition = "DUPLICATE_SUPPRESSED"
                    reason = "completed-candle signal already processed"
                elif detected:
                    disposition = "REJECTED"
                    reason = (
                        minimum_reasons.get(id(candidate))
                        or "; ".join(candidate.rejection_reasons)
                        or blocked_reason
                    )
                else:
                    disposition = "BELOW_THRESHOLD"
                    reason = "; ".join(candidate.rejection_reasons)

                if (
                    key is not None
                    and detected
                    and id(candidate) not in duplicate_candidates
                ):
                    self.connection.execute(
                        "UPDATE high_frequency_signal_ledger SET status=?,reason=?,"
                        "position_id=? WHERE symbol=? AND source_candle_at=?",
                        (
                            disposition,
                            reason,
                            opened["position_id"] if opened else None,
                            key[0],
                            key[1],
                        ),
                    )
                self.connection.execute(
                    "INSERT INTO high_frequency_signal_events "
                    "(observed_at,symbol,source_candle_at,score,signal_detected,"
                    "accepted,rejected,status,reason) VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        scan_at,
                        candidate.symbol,
                        key[1] if key else None,
                        float(candidate.score),
                        detected,
                        int(bool(opened)),
                        int(bool(detected and not opened)),
                        disposition,
                        reason,
                    ),
                )
            if minimum_reasons:
                minimum_reason = "; ".join(dict.fromkeys(minimum_reasons.values()))
                self.connection.execute(
                    "UPDATE forward_scan_decisions SET blocked_reason=? "
                    "WHERE id=(SELECT MAX(id) FROM forward_scan_decisions)",
                    (minimum_reason,),
                )
        self._save_comparison_snapshot()

    def status(self) -> dict:
        result = super().status()[HIGH_FREQUENCY_STRATEGY]
        meta = dict(
            self.connection.execute(
                "SELECT key,value FROM high_frequency_metadata"
            ).fetchall()
        )
        counts = self.connection.execute(
            "SELECT COUNT(*), "
            "SUM(CASE WHEN status='ACCEPTED' THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN status='REJECTED' THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN status='RECOVERY_UNCERTAIN' THEN 1 ELSE 0 END) "
            "FROM high_frequency_signal_ledger"
        ).fetchone()
        duplicate_count = self.connection.execute(
            "SELECT COUNT(*) FROM high_frequency_signal_events "
            "WHERE status='DUPLICATE_SUPPRESSED'"
        ).fetchone()[0]
        result.update(
            {
                "starting_capital": float(meta.get("starting_capital", 8.0)),
                "experiment_started_at": meta.get("started_at"),
                "signals_detected": int(counts[0] or 0),
                "signals_accepted": int(counts[1] or 0),
                "signals_rejected": int(counts[2] or 0),
                "duplicate_signals_suppressed": int(duplicate_count or 0),
                "signals_unresolved_after_restart": int(counts[3] or 0),
                "available_margin": max(
                    0.0,
                    float(self.account["risk"].active_capital)
                    - float(result["margin_exposure"]),
                ),
                "average_win": self._average_trade_pnl("net_pnl > 0"),
                "average_loss": self._average_trade_pnl("net_pnl < 0"),
                "trades_per_day": self._trades_per_day(meta.get("started_at")),
            }
        )
        return {HIGH_FREQUENCY_STRATEGY: result}

    def _average_trade_pnl(self, where: str) -> float | None:
        row = self.connection.execute(
            f"SELECT AVG(net_pnl) FROM trades WHERE net_pnl IS NOT NULL AND {where}"
        ).fetchone()
        return float(row[0]) if row and row[0] is not None else None

    def _trades_per_day(self, started_at: str | None) -> float:
        if not started_at:
            return 0.0
        elapsed_days = max(
            (
                datetime.now(timezone.utc)
                - datetime.fromisoformat(started_at.replace("Z", "+00:00"))
            ).total_seconds() / 86_400.0,
            1.0 / 86_400.0,
        )
        completed = int(
            self.connection.execute("SELECT COUNT(*) FROM trades").fetchone()[0]
        )
        return completed / elapsed_days


def _period_trade_metrics(path: Path, started_at: str) -> dict:
    connection = connect_read_only_database(path)
    try:
        has_trades = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='trades'"
        ).fetchone()
        if not has_trades:
            return {
                "trades": [],
                "completed_trades": 0,
                "wins": 0,
                "losses": 0,
                "win_rate_pct": 0.0,
                "net_pnl": 0.0,
                "provisional_known_trading_pnl": 0.0,
                "known_net_pnl_trades": 0,
                "provisional_trades": 0,
                "average_win": None,
                "average_loss": None,
                "profit_factor": None,
                "estimated_expenses": 0.0,
                "expense_complete_trades": 0,
                "expense_unknown_trades": 0,
                "net_pnl_complete": True,
            }
        rows = connection.execute(
            "SELECT symbol,closed_at,entry_at,net_pnl,gross_pnl,estimated_expenses,"
            "accounting_status,known_trading_pnl FROM trades WHERE closed_at >= ? "
            "ORDER BY closed_at,rowid",
            (started_at,),
        ).fetchall()
    finally:
        connection.close()
    known = [float(row[3]) for row in rows if row[3] is not None]
    wins = [value for value in known if value > 0]
    losses = [value for value in known if value < 0]
    expenses = [float(row[5]) for row in rows if row[5] is not None]
    provisional_rows = [
        row
        for row in rows
        if str(row[6] or "").upper().startswith("PROVISIONAL")
        or row[3] is None
    ]
    profit = sum(wins)
    loss = abs(sum(losses))
    return {
        "trades": [
            {
                "symbol": str(row[0]),
                "closed_at": str(row[1]),
                "entry_at": str(row[2] or ""),
            }
            for row in rows
        ],
        "completed_trades": len(rows),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate_pct": 100.0 * len(wins) / len(rows) if rows else 0.0,
        "net_pnl": sum(known),
        "provisional_known_trading_pnl": sum(
            float(row[7])
            for row in provisional_rows
            if row[7] is not None
        ),
        "known_net_pnl_trades": len(known),
        "provisional_trades": len(provisional_rows),
        "average_win": sum(wins) / len(wins) if wins else None,
        "average_loss": sum(losses) / len(losses) if losses else None,
        "profit_factor": profit / loss if loss else None,
        "estimated_expenses": sum(expenses),
        "expense_complete_trades": len(expenses),
        "expense_unknown_trades": len(rows) - len(expenses),
        "net_pnl_complete": len(known) == len(rows) and not provisional_rows,
    }


def _drawdown_from_snapshots(values: list[float]) -> float:
    peak = 0.0
    maximum = 0.0
    for value in values:
        peak = max(peak, value)
        if peak > 0:
            maximum = max(maximum, (peak - value) / peak * 100.0)
    return maximum


def _overlap_metrics(original_trades: list[dict], experiment_trades: list[dict]) -> dict:
    overlap_pairs = 0
    same_symbol_pairs = 0
    for original in original_trades:
        original_start = original["entry_at"]
        original_end = original["closed_at"]
        if not original_start:
            continue
        for experiment in experiment_trades:
            experiment_start = experiment["entry_at"]
            experiment_end = experiment["closed_at"]
            if not experiment_start or not experiment_end:
                continue
            if original_start <= experiment_end and experiment_start <= original_end:
                overlap_pairs += 1
                if original["symbol"] == experiment["symbol"]:
                    same_symbol_pairs += 1
    return {
        "overlapping_trade_pairs": overlap_pairs,
        "same_symbol_overlapping_pairs": same_symbol_pairs,
    }


def read_high_frequency_status(
    config: dict,
    *,
    original_risk: RiskManager | None = None,
    original_broker=None,
) -> dict | None:
    """Read the isolated experiment and same-period primary-paper comparison."""
    path = HIGH_FREQUENCY_DATABASE
    if not path.exists():
        return None

    account_config = {
        **config,
        "paper_trading": True,
        "live_trading_enabled": False,
        "starting_active_capital": float(
            config.get("high_frequency_starting_capital", 8.0)
        ),
        "saved_profits": 0.0,
    }
    book = _PortfolioBook(path, HIGH_FREQUENCY_STRATEGY, account_config)
    history = TradeHistory(path)
    risk = RiskManager(account_config, path)
    try:
        book.connection.execute(
            "CREATE TABLE IF NOT EXISTS high_frequency_metadata "
            "(key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        book.connection.execute(
            "CREATE TABLE IF NOT EXISTS high_frequency_signal_ledger "
            "(symbol TEXT NOT NULL, source_candle_at INTEGER NOT NULL, "
            "first_seen_at TEXT NOT NULL, score REAL NOT NULL, status TEXT NOT NULL, "
            "reason TEXT NOT NULL DEFAULT '', position_id TEXT, "
            "PRIMARY KEY(symbol, source_candle_at))"
        )
        book.connection.execute(
            "CREATE TABLE IF NOT EXISTS high_frequency_signal_events "
            "(id INTEGER PRIMARY KEY AUTOINCREMENT, observed_at TEXT NOT NULL, "
            "symbol TEXT NOT NULL, source_candle_at INTEGER, score REAL NOT NULL, "
            "signal_detected INTEGER NOT NULL, accepted INTEGER NOT NULL, "
            "rejected INTEGER NOT NULL, status TEXT NOT NULL, reason TEXT NOT NULL)"
        )
        book.connection.execute(
            "CREATE TABLE IF NOT EXISTS high_frequency_comparison_snapshots "
            "(id INTEGER PRIMARY KEY AUTOINCREMENT, observed_at TEXT NOT NULL, "
            "experiment_equity REAL NOT NULL, experiment_margin REAL NOT NULL, "
            "original_equity REAL, original_margin REAL)"
        )
        book.connection.commit()
        meta = dict(
            book.connection.execute(
                "SELECT key,value FROM high_frequency_metadata"
            ).fetchall()
        )
        started_at = meta.get("started_at")
        if not started_at:
            return {
                "exists": True,
                "initialized": False,
                "live_trading_enabled": False,
            }

        positions = book.positions()
        stats = history.statistics()
        exposure = book.save_exposure_snapshot(risk)
        counts = book.connection.execute(
            "SELECT COUNT(*),"
            "SUM(CASE WHEN status='ACCEPTED' THEN 1 ELSE 0 END),"
            "SUM(CASE WHEN status='REJECTED' THEN 1 ELSE 0 END),"
            "SUM(CASE WHEN status='RECOVERY_UNCERTAIN' THEN 1 ELSE 0 END) "
            "FROM high_frequency_signal_ledger"
        ).fetchone()
        duplicate_count = book.connection.execute(
            "SELECT COUNT(*) FROM high_frequency_signal_events "
            "WHERE status='DUPLICATE_SUPPRESSED'"
        ).fetchone()[0]
        ledger_counts = {
            "signals_detected": int(counts[0] or 0),
            "signals_accepted": int(counts[1] or 0),
            "signals_rejected": int(counts[2] or 0),
            "duplicate_signals_suppressed": int(duplicate_count or 0),
            "signals_unresolved_after_restart": int(counts[3] or 0),
        }
        experiment_trades = _period_trade_metrics(path, started_at)
        now = datetime.now(timezone.utc)
        elapsed_days = max(
            (now - datetime.fromisoformat(started_at.replace("Z", "+00:00")))
            .total_seconds()
            / 86_400.0,
            1.0 / 86_400.0,
        )

        original_equity = None
        original_margin = None
        if original_risk is not None:
            with original_risk.lock:
                active_capital = float(original_risk.active_capital)
                saved_profits = float(original_risk.saved_profits)
            original_position = (
                original_broker.get_position() if original_broker is not None else None
            )
            unrealized = 0.0
            if original_position:
                entry = float(original_position["entry_price"])
                current = float(original_position["current_price"])
                size = float(original_position["size"])
                fee_rate = (
                    float(original_position["entry_fee_rate"])
                    if original_position.get("entry_fee_rate") is not None
                    else float(config.get("paper_taker_fee_rate", 0.0005))
                )
                slippage_bps = (
                    float(original_position["entry_slippage_bps"])
                    if original_position.get("entry_slippage_bps") is not None
                    else float(config.get("paper_slippage_bps", 5.0))
                )
                gross = size * (entry - current)
                closing_costs = (
                    size * entry * fee_rate
                    + size * current * fee_rate
                    + (size * entry + size * current) * slippage_bps / 10_000.0
                )
                unrealized = gross - closing_costs
                original_margin = float(original_position["margin"])
            else:
                original_margin = 0.0
            original_equity = max(
                0.0,
                active_capital + saved_profits + unrealized,
            )

        comparison = None
        if data_path("crypto_short_bot.db").exists():
            original_metrics = _period_trade_metrics(
                data_path("crypto_short_bot.db"),
                started_at,
            )
            snapshots = book.connection.execute(
                "SELECT experiment_equity,experiment_margin,original_equity,"
                "original_margin FROM high_frequency_comparison_snapshots "
                "ORDER BY id"
            ).fetchall()
            experiment_equities = [float(row[0]) for row in snapshots]
            original_equities = [
                float(row[2]) for row in snapshots if row[2] is not None
            ]
            average_experiment_margin = (
                sum(float(row[1]) for row in snapshots) / len(snapshots)
                if snapshots
                else 0.0
            )
            original_margin_values = [
                float(row[3]) for row in snapshots if row[3] is not None
            ]
            average_original_margin = (
                sum(original_margin_values) / len(original_margin_values)
                if original_margin_values
                else 0.0
            )
            if original_equity is None and original_equities:
                original_equity = original_equities[-1]
            if original_margin is None and original_margin_values:
                original_margin = original_margin_values[-1]
            starting_original_equity = float(
                meta.get(
                    "comparison_starting_equity",
                    original_equities[0] if original_equities else 0.0,
                )
            )
            starting_experiment_equity = float(
                meta.get("starting_capital", account_config["starting_active_capital"])
            )
            experiment_current_equity = float(exposure["equity"])
            comparisons = _overlap_metrics(
                original_metrics["trades"],
                experiment_trades["trades"],
            )
            correlations = []
            unreadable_correlation_snapshots = 0
            if snapshots:
                correlation_rows = book.connection.execute(
                    "SELECT details_json FROM forward_exposure_snapshots"
                ).fetchall()
                for (raw_details,) in correlation_rows:
                    try:
                        correlations.extend(
                            json.loads(raw_details).get("correlations", [])
                        )
                    except json.JSONDecodeError:
                        unreadable_correlation_snapshots += 1
            correlated_pairs = sum(
                float(item.get("correlation", 0.0))
                >= float(config.get("forward_correlation_threshold", 0.80))
                for item in correlations
            )

            def return_pct(current: float | None, starting: float) -> float | None:
                if current is None or starting <= 0:
                    return None
                return (current / starting - 1.0) * 100.0

            comparison = {
                "period_start": started_at,
                "elapsed_days": elapsed_days,
                "original": {
                    **{
                        key: value
                        for key, value in original_metrics.items()
                        if key != "trades"
                    },
                    "return_pct": return_pct(
                        original_equity, starting_original_equity
                    ),
                    "maximum_drawdown_pct": _drawdown_from_snapshots(
                        original_equities
                    ),
                    "average_margin": average_original_margin,
                    "exposure_adjusted_pnl_pct": (
                        original_metrics["net_pnl"] / average_original_margin * 100.0
                        if average_original_margin > 0
                        else None
                    ),
                    "trades_per_day": (
                        original_metrics["completed_trades"] / elapsed_days
                    ),
                },
                "experiment": {
                    **{
                        key: value
                        for key, value in experiment_trades.items()
                        if key != "trades"
                    },
                    "return_pct": return_pct(
                        experiment_current_equity, starting_experiment_equity
                    ),
                    "maximum_drawdown_pct": _drawdown_from_snapshots(
                        experiment_equities
                    ),
                    "average_margin": average_experiment_margin,
                    "exposure_adjusted_pnl_pct": (
                        experiment_trades["net_pnl"]
                        / average_experiment_margin
                        * 100.0
                        if average_experiment_margin > 0
                        else None
                    ),
                    "trades_per_day": (
                        experiment_trades["completed_trades"] / elapsed_days
                    ),
                },
                "overlap": {
                    **comparisons,
                    "high_correlation_snapshot_pairs": correlated_pairs,
                    "unreadable_correlation_snapshots": (
                        unreadable_correlation_snapshots
                    ),
                    "correlation_source": (
                        "forward open-position snapshots; not independent trade evidence"
                    ),
                },
            }
        return {
            "exists": True,
            "initialized": True,
            "live_trading_enabled": False,
            "strategy": HIGH_FREQUENCY_STRATEGY,
            "starting_capital": float(meta.get("starting_capital", 8.0)),
            "experiment_started_at": started_at,
            "positions": positions,
            "position_count": len(positions),
            "max_positions": int(config.get("high_frequency_max_positions", 50)),
            "active_capital": risk.active_capital,
            "saved_profits": risk.saved_profits,
            "available_margin": max(
                0.0, float(risk.active_capital) - float(exposure["margin_exposure"])
            ),
            "margin_exposure": float(exposure["margin_exposure"]),
            "notional_exposure": float(exposure["notional_exposure"]),
            "current_equity": float(exposure["equity"]),
            "unrealized_pnl": float(exposure["unrealized_net_estimate"]),
            "completed_trades": stats["total_trades"],
            "win_rate_pct": stats["win_rate"],
            "net_realized_pnl": stats["net_pnl"],
            "profit_factor": stats["profit_factor"],
            "maximum_drawdown_pct": exposure["maximum_drawdown_pct"],
            "estimated_expenses": stats["estimated_expenses"],
            "expense_complete_trades": stats["expense_complete_trades"],
            "expense_unknown_trades": stats["expense_unknown_trades"],
            "accounting_provisional_trades": experiment_trades[
                "provisional_trades"
            ],
            "provisional_known_trading_pnl": experiment_trades[
                "provisional_known_trading_pnl"
            ],
            "average_win": stats["average_net_profit"],
            "average_loss": stats["average_net_loss"],
            "trades_per_day": stats["total_trades"] / elapsed_days,
            "signals_detected": ledger_counts["signals_detected"],
            "signals_accepted": ledger_counts["signals_accepted"],
            "signals_rejected": ledger_counts["signals_rejected"],
            "duplicate_signals_suppressed": ledger_counts[
                "duplicate_signals_suppressed"
            ],
            "signals_unresolved_after_restart": ledger_counts[
                "signals_unresolved_after_restart"
            ],
            "recent_trades": history.recent(20),
            "funding_reconciliation": [
                history.funding_reconciliation_state(
                    str(trade["trade_id"])
                )
                for trade in history.recent(100)
                if trade["accounting_status"]
                and str(trade["accounting_status"]).startswith("PROVISIONAL")
                and history.funding_reconciliation_state(str(trade["trade_id"]))
            ],
            "comparison": comparison,
        }
    finally:
        book.connection.close()
        history.connection.close()
        risk.connection.close()


class ShadowForwardPaper(StrategyForwardPaper):
    """Two independent A/B shadow portfolios using shared forward-paper logic."""

    def __init__(self, config: dict, exchange, operation_lock=None):
        shadow_config = {
            **config,
            "paper_trading": True,
            "live_trading_enabled": False,
            "starting_active_capital": 8.0,
            "saved_profits": 0.0,
        }
        super().__init__(
            shadow_config,
            exchange,
            operation_lock,
            strategies=SHADOW_STRATEGIES,
            database_paths=SHADOW_DATABASES,
        )
        for strategy, account in self.accounts.items():
            connection = account["book"].connection
            connection.execute(
                "CREATE TABLE IF NOT EXISTS shadow_metadata "
                "(key TEXT PRIMARY KEY,value TEXT NOT NULL)"
            )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS shadow_signal_ledger "
                "(strategy TEXT NOT NULL,symbol TEXT NOT NULL,"
                "source_candle_at INTEGER NOT NULL,observed_at TEXT NOT NULL,"
                "score REAL NOT NULL,status TEXT NOT NULL,"
                "rejection_reason TEXT NOT NULL DEFAULT '',position_id TEXT,"
                "PRIMARY KEY(strategy,symbol,source_candle_at))"
            )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS shadow_comparison_snapshots "
                "(id INTEGER PRIMARY KEY AUTOINCREMENT,observed_at TEXT NOT NULL,"
                "equity REAL NOT NULL,margin REAL NOT NULL,"
                "unrealized_pnl REAL NOT NULL)"
            )
            connection.executemany(
                "INSERT OR IGNORE INTO shadow_metadata(key,value) VALUES (?,?)",
                (
                    ("started_at", _utc_now()),
                    ("starting_capital", "8.0"),
                    ("strategy_equivalence", strategy),
                ),
            )
            connection.commit()

    def process_signals(self, strategy_candidates: dict[str, list]) -> None:
        candidates = [
            replace(
                item,
                rejection_reasons=tuple(item.rejection_reasons),
            )
            for item in strategy_candidates.get("TOP LOSERS", [])
        ]
        observed_at = _utc_now()
        duplicate_ids: dict[str, set[int]] = {
            strategy: set() for strategy in self.accounts
        }
        ledger_keys: dict[int, tuple[str, int] | None] = {}

        for strategy, account in self.accounts.items():
            connection = account["book"].connection
            for candidate in candidates:
                candle_times = [
                    int(timestamp)
                    for timestamp, _ in candidate.market_returns
                ]
                if not candle_times:
                    ledger_keys[id(candidate)] = None
                    continue
                source_candle = max(candle_times)
                ledger_keys[id(candidate)] = (candidate.symbol, source_candle)
                cursor = connection.execute(
                    "INSERT OR IGNORE INTO shadow_signal_ledger "
                    "(strategy,symbol,source_candle_at,observed_at,score,status)"
                    " VALUES (?,?,?,?,?, 'PENDING')",
                    (
                        strategy,
                        candidate.symbol,
                        source_candle,
                        observed_at,
                        float(candidate.score),
                    ),
                )
                if cursor.rowcount == 0:
                    duplicate_ids[strategy].add(id(candidate))
            connection.commit()

        before = {
            strategy: {
                position["position_id"]
                for position in account["book"].positions()
            }
            for strategy, account in self.accounts.items()
        }
        super().process_signals({"TOP LOSERS": candidates})

        for strategy, account in self.accounts.items():
            connection = account["book"].connection
            after = account["book"].positions()
            opened = {
                position["symbol"]: position
                for position in after
                if position["position_id"] not in before[strategy]
            }
            with account["book"].lock, connection:
                for candidate in candidates:
                    key = ledger_keys[id(candidate)]
                    if key is None:
                        continue
                    symbol, source_candle = key
                    position = opened.get(symbol)
                    if position:
                        status = "ACCEPTED"
                        reason = ""
                        position_id = position["position_id"]
                    elif id(candidate) in duplicate_ids[strategy]:
                        status = "DUPLICATE_SUPPRESSED"
                        reason = "completed-candle signal already processed"
                        position_id = None
                    else:
                        status = "REJECTED"
                        reason = "; ".join(candidate.rejection_reasons)
                        position_id = None
                    connection.execute(
                        "UPDATE shadow_signal_ledger SET status=?,"
                        "rejection_reason=?,position_id=? "
                        "WHERE strategy=? AND symbol=? AND source_candle_at=?",
                        (
                            status,
                            reason,
                            position_id,
                            strategy,
                            symbol,
                            source_candle,
                        ),
                    )

                exposure = account["book"].save_exposure_snapshot(account["risk"])
                connection.execute(
                    "INSERT INTO shadow_comparison_snapshots "
                    "(observed_at,equity,margin,unrealized_pnl) "
                    "VALUES (?,?,?,?)",
                    (
                        observed_at,
                        float(exposure["equity"]),
                        float(exposure["margin_exposure"]),
                        float(exposure["unrealized_net_estimate"]),
                    ),
                )
                connection.commit()


class AggressiveForwardPaper(StrategyForwardPaper):
    """Isolated lower-threshold top-losers paper experiment."""

    def __init__(self, config: dict, exchange, operation_lock=None):
        aggressive_threshold = float(
            config.get("aggressive_paper_minimum_entry_score", 65.0)
        )
        if aggressive_threshold >= float(config["minimum_entry_score"]):
            raise ValueError(
                "aggressive paper threshold must be lower than the original threshold"
            )
        aggressive_config = {
            **config,
            "paper_trading": True,
            "live_trading_enabled": False,
            "starting_active_capital": 8.0,
            "saved_profits": 0.0,
            "minimum_entry_score": aggressive_threshold,
            "forward_max_positions": int(
                config.get("aggressive_paper_max_positions", 10)
            ),
            "forward_max_position_margin_pct": float(
                config.get("forward_max_position_margin_pct", 8.0)
            ),
            "forward_record_research_signals": False,
        }
        super().__init__(
            aggressive_config,
            exchange,
            operation_lock,
            strategies=(AGGRESSIVE_PAPER_STRATEGY,),
            database_paths={
                AGGRESSIVE_PAPER_STRATEGY: AGGRESSIVE_PAPER_DATABASE,
            },
        )
        self.account = self.accounts[AGGRESSIVE_PAPER_STRATEGY]
        self.book: _PortfolioBook = self.account["book"]
        self.connection = self.book.connection
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS aggressive_metadata "
            "(key TEXT PRIMARY KEY,value TEXT NOT NULL)"
        )
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS aggressive_signal_ledger "
            "(symbol TEXT NOT NULL,source_candle_at INTEGER NOT NULL,"
            "observed_at TEXT NOT NULL,score REAL NOT NULL,"
            "status TEXT NOT NULL,reason TEXT NOT NULL DEFAULT '',"
            "position_id TEXT,PRIMARY KEY(symbol,source_candle_at))"
        )
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS aggressive_comparison_snapshots "
            "(id INTEGER PRIMARY KEY AUTOINCREMENT,observed_at TEXT NOT NULL,"
            "equity REAL NOT NULL,margin REAL NOT NULL,"
            "unrealized_pnl REAL NOT NULL)"
        )
        self.connection.executemany(
            "INSERT OR IGNORE INTO aggressive_metadata(key,value) VALUES (?,?)",
            (
                ("started_at", _utc_now()),
                ("starting_capital", "8.0"),
                ("minimum_entry_score", str(aggressive_threshold)),
                ("selection_basis", "training-window 65-point candidate; forward not used for selection"),
                ("original_strategy", "A: TOP LOSERS + TRAILING"),
                ("status", "PAPER_ONLY"),
            ),
        )
        self.connection.commit()
        self._reconcile_aggressive_ledger()

    def _reconcile_aggressive_ledger(self) -> None:
        """Repair live signal-ledger accepted status without rewriting trades."""
        columns = {
            row[1]
            for row in self.connection.execute("PRAGMA table_info(trades)")
        }
        if not {"trade_id", "symbol", "entry_at"} <= columns:
            return
        rows = self.connection.execute(
            "SELECT trade_id,symbol,entry_at FROM trades "
            "WHERE trade_id IS NOT NULL"
        ).fetchall()
        for trade_id, symbol, entry_at in rows:
            if not entry_at:
                continue
            try:
                entry = datetime.fromisoformat(
                    str(entry_at).replace("Z", "+00:00")
                )
                if entry.tzinfo is None:
                    entry = entry.replace(tzinfo=timezone.utc)
                source_candle = (
                    int(entry.timestamp() * 1000) // 900_000
                ) * 900_000
            except (TypeError, ValueError, OverflowError):
                continue
            self.connection.execute(
                "UPDATE aggressive_signal_ledger "
                "SET status='ACCEPTED',position_id=? "
                "WHERE symbol=? AND source_candle_at=? "
                "AND status!='ACCEPTED'",
                (str(trade_id), str(symbol), source_candle),
            )
        self.connection.commit()

    def process_signals(self, strategy_candidates: dict[str, list]) -> None:
        candidates = [
            replace(
                item,
                rejection_reasons=tuple(item.rejection_reasons),
            )
            for item in strategy_candidates.get("TOP LOSERS", [])
        ]
        observed_at = _utc_now()
        duplicate_ids: set[int] = set()
        ledger_keys: dict[int, tuple[str, int] | None] = {}
        with self.book.lock, self.connection:
            for candidate in candidates:
                candle_times = [
                    int(timestamp)
                    for timestamp, _ in candidate.market_returns
                ]
                if not candle_times:
                    ledger_keys[id(candidate)] = None
                    continue
                source_candle = max(candle_times)
                ledger_keys[id(candidate)] = (candidate.symbol, source_candle)
                cursor = self.connection.execute(
                    "INSERT OR IGNORE INTO aggressive_signal_ledger "
                    "(symbol,source_candle_at,observed_at,score,status) "
                    "VALUES (?,?,?,?, 'PENDING')",
                    (
                        candidate.symbol,
                        source_candle,
                        observed_at,
                        float(candidate.score),
                    ),
                )
                if cursor.rowcount == 0:
                    duplicate_ids.add(id(candidate))
        before = {
            position["position_id"]
            for position in self.book.positions()
        }
        super().process_signals({"TOP LOSERS": candidates})
        after = self.book.positions()
        opened = {
            position["symbol"]: position
            for position in after
            if position["position_id"] not in before
        }
        with self.book.lock, self.connection:
            for candidate in candidates:
                key = ledger_keys[id(candidate)]
                if key is None:
                    continue
                symbol, source_candle = key
                position = opened.get(symbol)
                if position:
                    status = "ACCEPTED"
                    reason = ""
                    position_id = position["position_id"]
                elif id(candidate) in duplicate_ids:
                    status = "DUPLICATE_SUPPRESSED"
                    reason = "completed-candle signal already processed"
                    position_id = None
                else:
                    status = "REJECTED"
                    reason = "; ".join(candidate.rejection_reasons)
                    position_id = None
                self.connection.execute(
                    "UPDATE aggressive_signal_ledger SET status=?,reason=?,"
                    "position_id=? WHERE symbol=? AND source_candle_at=? "
                    "AND status!='ACCEPTED'",
                    (
                        status,
                        reason,
                        position_id,
                        symbol,
                        source_candle,
                    ),
                )
            exposure = self.book.save_exposure_snapshot(
                self.account["risk"]
            )
            self.connection.execute(
                "INSERT INTO aggressive_comparison_snapshots "
                "(observed_at,equity,margin,unrealized_pnl) "
                "VALUES (?,?,?,?)",
                (
                    observed_at,
                    float(exposure["equity"]),
                    float(exposure["margin_exposure"]),
                    float(exposure["unrealized_net_estimate"]),
                ),
            )
            self.connection.commit()


def read_aggressive_status(config: dict) -> dict | None:
    path = AGGRESSIVE_PAPER_DATABASE
    if not path.exists():
        return None
    account_config = {
        **config,
        "paper_trading": True,
        "live_trading_enabled": False,
        "starting_active_capital": 8.0,
        "saved_profits": 0.0,
        "minimum_entry_score": float(
            config.get("aggressive_paper_minimum_entry_score", 65.0)
        ),
    }
    book = _PortfolioBook(
        path,
        AGGRESSIVE_PAPER_STRATEGY,
        account_config,
    )
    history = TradeHistory(path)
    risk = RiskManager(account_config, path)
    try:
        positions = book.positions()
        stats = history.statistics()
        exposure = book.save_exposure_snapshot(risk)
        risk_allowed, risk_reason = risk.can_enter()
        meta = dict(
            book.connection.execute(
                "SELECT key,value FROM aggressive_metadata"
            ).fetchall()
        ) if book.connection.execute(
            "SELECT 1 FROM sqlite_master "
            "WHERE type='table' AND name='aggressive_metadata'"
        ).fetchone() else {}
        counts = book.connection.execute(
            "SELECT COUNT(*),"
            "SUM(CASE WHEN status='ACCEPTED' THEN 1 ELSE 0 END),"
            "SUM(CASE WHEN status='REJECTED' THEN 1 ELSE 0 END),"
            "SUM(CASE WHEN status='DUPLICATE_SUPPRESSED' THEN 1 ELSE 0 END) "
            "FROM aggressive_signal_ledger"
        ).fetchone() if book.connection.execute(
            "SELECT 1 FROM sqlite_master "
            "WHERE type='table' AND name='aggressive_signal_ledger'"
        ).fetchone() else (0, 0, 0, 0)
        return {
            "strategy": AGGRESSIVE_PAPER_STRATEGY,
            "started_at": meta.get("started_at"),
            "starting_capital": 8.0,
            "active_capital": risk.active_capital,
            "saved_profits": risk.saved_profits,
            "reserved_margin": float(exposure["margin_exposure"]),
            "available_margin": max(
                0.0,
                float(risk.active_capital) - float(exposure["margin_exposure"]),
            ),
            "notional_exposure": float(exposure["notional_exposure"]),
            "position_count": len(positions),
            "completed_trades": stats["total_trades"],
            "win_rate_pct": stats["win_rate"],
            "net_pnl": stats["net_pnl"],
            "profit_factor": stats["profit_factor"],
            "maximum_drawdown_pct": exposure["maximum_drawdown_pct"],
            "estimated_expenses": stats["estimated_expenses"],
            "provisional_trades": stats["unresolved_accounting_trades"],
            "signals_detected": int(counts[0] or 0),
            "signals_accepted": int(counts[1] or 0),
            "signals_rejected": int(counts[2] or 0),
            "duplicate_signals_suppressed": int(counts[3] or 0),
            "entry_block_reason": risk_reason if not risk_allowed else "",
            "unrealized_pnl": exposure["unrealized_net_estimate"],
            "recent_trades": history.recent(20),
            "minimum_entry_score": meta.get("minimum_entry_score", "65"),
            "selection_basis": meta.get(
                "selection_basis",
                "training-window 65-point candidate; forward not used for selection",
            ),
        }
    finally:
        book.connection.close()
        history.connection.close()
        risk.connection.close()


def read_shadow_status(config: dict) -> dict:
    result = {}
    for strategy, path in SHADOW_DATABASES.items():
        if not path.exists():
            result[strategy] = None
            continue
        account_config = {
            **config,
            "paper_trading": True,
            "live_trading_enabled": False,
            "starting_active_capital": 8.0,
            "saved_profits": 0.0,
        }
        book = _PortfolioBook(path, strategy, account_config)
        history = TradeHistory(path)
        risk = RiskManager(account_config, path)
        positions = book.positions()
        stats = history.statistics()
        exposure = book.save_exposure_snapshot(risk)
        risk_allowed, risk_reason = risk.can_enter()
        metrics = book.research_metrics()
        meta = dict(
            book.connection.execute(
                "SELECT key,value FROM shadow_metadata"
            ).fetchall()
        ) if book.connection.execute(
            "SELECT 1 FROM sqlite_master "
            "WHERE type='table' AND name='shadow_metadata'"
        ).fetchone() else {}
        counts = book.connection.execute(
            "SELECT COUNT(*),"
            "SUM(CASE WHEN status='ACCEPTED' THEN 1 ELSE 0 END),"
            "SUM(CASE WHEN status='REJECTED' THEN 1 ELSE 0 END),"
            "SUM(CASE WHEN status='DUPLICATE_SUPPRESSED' THEN 1 ELSE 0 END) "
            "FROM shadow_signal_ledger"
        ).fetchone() if book.connection.execute(
            "SELECT 1 FROM sqlite_master "
            "WHERE type='table' AND name='shadow_signal_ledger'"
        ).fetchone() else (0, 0, 0, 0)
        result[strategy] = {
            "strategy": strategy,
            "exit_mode": EXIT_MODE[strategy],
            "family": STRATEGY_FAMILY[strategy],
            "started_at": meta.get("started_at"),
            "starting_capital": 8.0,
            "active_capital": risk.active_capital,
            "saved_profits": risk.saved_profits,
            "available_margin": max(
                0.0,
                float(risk.active_capital) - float(exposure["margin_exposure"]),
            ),
            "reserved_margin": float(exposure["margin_exposure"]),
            "notional_exposure": float(exposure["notional_exposure"]),
            "position_count": len(positions),
            "positions": positions,
            "completed_trades": stats["total_trades"],
            "win_rate_pct": stats["win_rate"],
            "net_pnl": stats["net_pnl"],
            "provisional_trades": stats["unresolved_accounting_trades"],
            "profit_factor": stats["profit_factor"],
            "maximum_drawdown_pct": exposure["maximum_drawdown_pct"],
            "estimated_expenses": stats["estimated_expenses"],
            "funding_status": (
                "VERIFIED" if stats["net_pnl_complete"] else "PROVISIONAL"
            ),
            "signals_detected": int(counts[0] or 0),
            "signals_accepted": int(counts[1] or 0),
            "signals_rejected": int(counts[2] or 0),
            "duplicate_signals_suppressed": int(counts[3] or 0),
            "entry_block_reason": risk_reason if not risk_allowed else "",
            "latest_entry_rejection_reason": metrics["blocked_reason"],
            "unrealized_pnl": exposure["unrealized_net_estimate"],
            "recent_trades": history.recent(20),
        }
        book.connection.close()
        history.connection.close()
        risk.connection.close()
    return result


def plus5_forward_config(config: dict) -> dict:
    settings = config.get("plus5_net_roi_forward", {})
    leverage = float(settings["leverage"])
    if leverage not in {2.0, 3.0}:
        raise ValueError("plus5 forward leverage must be either 2x or 3x")
    take_profit = float(settings["gross_take_profit_pct"])
    stop_loss = float(settings["gross_stop_loss_pct"])
    if take_profit <= 0 or stop_loss <= 0:
        raise ValueError("plus5 forward gross ROI exits must be positive")
    return {
        **config,
        "paper_trading": True,
        "live_trading_enabled": False,
        "leverage": int(leverage),
        "emergency_stop_gross_roi_pct": stop_loss,
        "paper_fixed_take_profit_gross_roi_pct": take_profit,
        "paper_fixed_stop_loss_gross_roi_pct": stop_loss,
    }


def read_forward_status(
    config: dict,
    *,
    database_paths: dict[str, Path] | None = None,
) -> dict:
    results = {}
    paths = STRATEGY_DATABASES if database_paths is None else database_paths
    for strategy, path in paths.items():
        if not path.exists():
            results[strategy] = None
            continue
        account_config = {
            **config,
            "paper_trading": True,
            "live_trading_enabled": False,
        }
        book = _PortfolioBook(path, strategy, account_config)
        history = TradeHistory(path)
        risk = RiskManager(account_config, path)
        positions = book.positions()
        stats = history.statistics()
        exposure = book.save_exposure_snapshot(risk)
        risk_allowed, risk_reason = risk.can_enter()
        research_metrics = book.research_metrics()
        results[strategy] = {
            "strategy": strategy,
            "family": STRATEGY_FAMILY[strategy],
            "exit_mode": EXIT_MODE[strategy],
            "position": positions[0] if positions else None,
            "positions": positions,
            "position_count": len(positions),
            "active_capital": risk.active_capital,
            "saved_profits": risk.saved_profits,
            "daily_realized_pnl": risk.daily_realized_pnl,
            "risk_reconciled": risk.reconciled,
            "daily_loss_limit_reached": risk.daily_loss_limit_reached,
            "entry_block_reason": risk_reason if not risk_allowed else "",
            "latest_entry_rejection_reason": research_metrics[
                "blocked_reason"
            ],
            "completed_trades": stats["total_trades"],
            "win_rate_pct": stats["win_rate"],
            "net_pnl": stats["net_pnl"],
            "profit_factor": stats["profit_factor"],
            "estimated_expenses": stats["estimated_expenses"],
            "expense_complete_trades": stats["expense_complete_trades"],
            "maximum_drawdown_pct": exposure["maximum_drawdown_pct"],
            "margin_exposure": exposure["margin_exposure"],
            "notional_exposure": exposure["notional_exposure"],
            "correlated_margin": exposure["correlated_margin"],
            "unrealized_gross_pnl": exposure["unrealized_gross_pnl"],
            "unrealized_net_estimate": exposure["unrealized_net_estimate"],
            "correlated_clusters": exposure["clusters"],
            "latest_signal": book.latest_signal(),
            **research_metrics,
            "research_positions": book.research_open_positions(),
        }
        book.connection.close()
        history.connection.close()
        risk.connection.close()
    return results


def read_plus5_status(config: dict) -> dict | None:
    settings = config.get("plus5_net_roi_forward")
    if not isinstance(settings, dict) or not settings:
        return None
    if not PLUS5_FORWARD_DATABASE.exists():
        return None
    account_config = plus5_forward_config(config)
    status = read_forward_status(
        account_config,
        database_paths={STRATEGY_D: PLUS5_FORWARD_DATABASE},
    )[STRATEGY_D]
    if status is not None:
        status.update({
            "enabled": bool(settings.get("enabled", False)),
            "leverage": int(float(settings["leverage"])),
            "gross_take_profit_pct": float(settings["gross_take_profit_pct"]),
            "gross_stop_loss_pct": float(settings["gross_stop_loss_pct"]),
            "minimum_15m_rsi": float(settings["minimum_15m_rsi"]),
            "maximum_15m_rsi": float(settings["maximum_15m_rsi"]),
            "require_btc_1h_bearish": bool(
                settings.get("require_btc_1h_bearish", True)
            ),
        })
    return status
