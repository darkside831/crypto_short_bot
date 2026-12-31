from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .engine_process import _pid_is_running
from .research_strategies import (
    STRATEGY_CONFIGS,
    STRATEGY_E,
    STRATEGY_F,
    STRATEGY_G,
    config_hash,
)
from .storage import DATA_DIR, data_path


PROJECT_ROOT = Path(__file__).resolve().parent.parent
RESEARCH_DATABASES = {
    STRATEGY_E: data_path("strategy_e_forward.db"),
    STRATEGY_F: data_path("strategy_f_forward.db"),
    STRATEGY_G: data_path("strategy_g_forward.db"),
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _now_iso() -> str:
    return _now().isoformat()


def utc_timestamp_display(value: str | None) -> dict[str, str | None]:
    """Normalize persisted timestamps for UTC/internal and local/dashboard use."""
    if not value:
        return {"utc": None, "local": None}
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        utc_value = parsed.astimezone(timezone.utc)
        local_value = utc_value.astimezone()
        return {
            "utc": utc_value.isoformat(timespec="seconds").replace("+00:00", "Z"),
            "local": local_value.isoformat(timespec="seconds"),
        }
    except (TypeError, ValueError, OverflowError):
        return {"utc": None, "local": None}


class ResearchPortfolio:
    """Isolated, paper-only account for one frozen research strategy."""

    def __init__(
        self,
        strategy: str,
        path: str | Path,
        config: dict,
    ):
        if strategy not in STRATEGY_CONFIGS:
            raise ValueError(f"Unknown research strategy: {strategy}")
        self.strategy = strategy
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.config = dict(config)
        self.lock = threading.RLock()
        self.connection = sqlite3.connect(
            str(self.path), check_same_thread=False, timeout=30
        )
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA busy_timeout=30000")
        self._create_schema()
        self._freeze_config()

    def _create_schema(self) -> None:
        self.connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS strategy_freeze (
                id INTEGER PRIMARY KEY CHECK(id=1),
                strategy TEXT NOT NULL,
                config_json TEXT NOT NULL,
                config_sha256 TEXT NOT NULL,
                frozen_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS portfolio_state (
                id INTEGER PRIMARY KEY CHECK(id=1),
                starting_capital REAL NOT NULL,
                balance REAL NOT NULL,
                peak_equity REAL NOT NULL,
                maximum_drawdown_pct REAL NOT NULL DEFAULT 0,
                daily_pnl REAL NOT NULL DEFAULT 0,
                daily_pnl_date TEXT NOT NULL,
                consecutive_losses INTEGER NOT NULL DEFAULT 0,
                paused_until TEXT,
                state TEXT NOT NULL DEFAULT 'BLOCKED',
                last_scan_at TEXT,
                last_error TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS strategy_signals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                observed_at TEXT NOT NULL,
                strategy TEXT NOT NULL,
                symbols_json TEXT NOT NULL,
                direction TEXT,
                qualified INTEGER NOT NULL,
                disposition TEXT NOT NULL,
                reasons_json TEXT NOT NULL,
                conditions_json TEXT NOT NULL,
                config_sha256 TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS strategy_signals_observed
                ON strategy_signals(observed_at);
            CREATE TABLE IF NOT EXISTS position_groups (
                position_id TEXT PRIMARY KEY,
                opened_at TEXT NOT NULL,
                direction TEXT NOT NULL,
                symbols_json TEXT NOT NULL,
                entry_reason TEXT NOT NULL,
                conditions_json TEXT NOT NULL,
                btc_regime TEXT NOT NULL,
                config_sha256 TEXT NOT NULL,
                partial_execution_stress_estimate REAL
            );
            CREATE TABLE IF NOT EXISTS open_legs (
                position_id TEXT NOT NULL,
                leg_number INTEGER NOT NULL,
                symbol TEXT NOT NULL,
                side TEXT NOT NULL CHECK(side IN ('LONG','SHORT')),
                quantity REAL NOT NULL,
                entry_price REAL NOT NULL,
                entry_notional REAL NOT NULL,
                entry_fee_rate REAL NOT NULL,
                entry_spread_bps REAL NOT NULL,
                slippage_bps_per_side REAL NOT NULL,
                stop_price REAL,
                highest_price REAL NOT NULL,
                lowest_price REAL NOT NULL,
                PRIMARY KEY(position_id, leg_number),
                FOREIGN KEY(position_id) REFERENCES position_groups(position_id)
            );
            CREATE TABLE IF NOT EXISTS strategy_trades (
                trade_id TEXT PRIMARY KEY,
                position_id TEXT NOT NULL UNIQUE,
                entry_at TEXT NOT NULL,
                exit_at TEXT NOT NULL,
                direction TEXT NOT NULL,
                symbols_json TEXT NOT NULL,
                gross_pnl REAL NOT NULL,
                estimated_fees REAL NOT NULL,
                estimated_spread REAL NOT NULL,
                estimated_slippage REAL NOT NULL,
                estimated_funding REAL,
                estimated_expenses_known REAL NOT NULL,
                net_pnl_known_costs REAL NOT NULL,
                funding_source TEXT NOT NULL,
                funding_complete INTEGER NOT NULL,
                exit_reason TEXT NOT NULL,
                holding_hours REAL NOT NULL,
                btc_regime TEXT NOT NULL,
                partial_execution_stress_estimate REAL,
                config_sha256 TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS strategy_trade_legs (
                trade_id TEXT NOT NULL,
                leg_number INTEGER NOT NULL,
                symbol TEXT NOT NULL,
                side TEXT NOT NULL,
                entry_price REAL NOT NULL,
                exit_price REAL NOT NULL,
                quantity REAL NOT NULL,
                gross_pnl REAL NOT NULL,
                estimated_fees REAL NOT NULL,
                estimated_spread REAL NOT NULL,
                estimated_slippage REAL NOT NULL,
                estimated_funding REAL,
                funding_source TEXT NOT NULL,
                simulated_execution_status TEXT NOT NULL,
                PRIMARY KEY(trade_id, leg_number),
                FOREIGN KEY(trade_id) REFERENCES strategy_trades(trade_id)
            );
            CREATE TABLE IF NOT EXISTS risk_events (
                event_id TEXT PRIMARY KEY,
                trade_id TEXT NOT NULL UNIQUE,
                closed_at TEXT NOT NULL,
                net_pnl_known_costs REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS historical_runs (
                run_id TEXT PRIMARY KEY,
                created_at TEXT NOT NULL,
                report_json TEXT NOT NULL,
                config_sha256 TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS market_candles (
                symbol TEXT NOT NULL,
                timeframe TEXT NOT NULL,
                timestamp INTEGER NOT NULL,
                open REAL NOT NULL,
                high REAL NOT NULL,
                low REAL NOT NULL,
                close REAL NOT NULL,
                volume REAL NOT NULL,
                PRIMARY KEY(symbol,timeframe,timestamp)
            );
            """
        )
        self.connection.commit()

    def _freeze_config(self) -> None:
        frozen = {
            "strategy": self.strategy,
            "parameters": STRATEGY_CONFIGS[self.strategy],
            "execution": {
                "mode": "paper_only",
                "starting_capital": float(
                    self.config.get("starting_active_capital", 8.0)
                ),
                "maximum_active_capital": float(
                    self.config.get("maximum_active_capital", 10.0)
                ),
                "daily_loss_limit_pct": float(
                    self.config.get("daily_loss_limit_pct", 10.0)
                ),
                "losing_streak_pause_seconds": int(
                    self.config.get("losing_streak_pause_seconds", 1800)
                ),
                "fee_rate_fallback": float(
                    self.config.get("paper_taker_fee_rate", 0.0005)
                ),
                "slippage_bps_per_side": float(
                    self.config.get("paper_slippage_bps", 5.0)
                ),
            },
        }
        encoded = json.dumps(
            frozen, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
        digest = config_hash(frozen)
        existing = self.connection.execute(
            "SELECT strategy,config_sha256 FROM strategy_freeze WHERE id=1"
        ).fetchone()
        if existing and (
            existing["strategy"] != self.strategy
            or existing["config_sha256"] != digest
        ):
            raise RuntimeError(
                f"{self.strategy} frozen configuration differs from its stored hash"
            )
        if not existing:
            self.connection.execute(
                "INSERT INTO strategy_freeze "
                "(id,strategy,config_json,config_sha256,frozen_at) "
                "VALUES (1,?,?,?,?)",
                (self.strategy, encoded, digest, _now_iso()),
            )
        starting = float(self.config.get("starting_active_capital", 8.0))
        self.connection.execute(
            "INSERT OR IGNORE INTO portfolio_state "
            "(id,starting_capital,balance,peak_equity,daily_pnl_date,state,updated_at) "
            "VALUES (1,?,?,?,?,?,?)",
            (
                starting,
                starting,
                starting,
                _now().date().isoformat(),
                "BLOCKED",
                _now_iso(),
            ),
        )
        self.connection.commit()

    @property
    def config_sha256(self) -> str:
        row = self.connection.execute(
            "SELECT config_sha256 FROM strategy_freeze WHERE id=1"
        ).fetchone()
        return str(row[0])

    def record_signal(
        self,
        *,
        observed_at: str,
        symbols: list[str],
        direction: str | None,
        qualified: bool,
        disposition: str,
        reasons: list[str],
        conditions: dict,
    ) -> int:
        with self.lock, self.connection:
            cursor = self.connection.execute(
                "INSERT INTO strategy_signals "
                "(observed_at,strategy,symbols_json,direction,qualified,disposition,"
                "reasons_json,conditions_json,config_sha256) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    observed_at,
                    self.strategy,
                    json.dumps(symbols, sort_keys=True),
                    direction,
                    int(qualified),
                    disposition,
                    json.dumps(reasons, sort_keys=True, allow_nan=False),
                    json.dumps(conditions, sort_keys=True, allow_nan=False),
                    self.config_sha256,
                ),
            )
            return int(cursor.lastrowid)

    def can_open(self, now: datetime | None = None) -> tuple[bool, str]:
        now = now or _now()
        state = self.connection.execute(
            "SELECT starting_capital,balance,daily_pnl,daily_pnl_date,"
            "consecutive_losses,paused_until FROM portfolio_state WHERE id=1"
        ).fetchone()
        if not state:
            return False, "independent portfolio state is unavailable"
        if self.connection.execute(
            "SELECT 1 FROM position_groups LIMIT 1"
        ).fetchone():
            return False, "one simulated position group is already open"
        if state["daily_pnl_date"] != now.date().isoformat():
            self.connection.execute(
                "UPDATE portfolio_state SET daily_pnl=0,daily_pnl_date=?,"
                "consecutive_losses=0,paused_until=NULL,updated_at=? WHERE id=1",
                (now.date().isoformat(), now.isoformat()),
            )
            self.connection.commit()
            state = self.connection.execute(
                "SELECT starting_capital,balance,daily_pnl,daily_pnl_date,"
                "consecutive_losses,paused_until FROM portfolio_state WHERE id=1"
            ).fetchone()
        if state["paused_until"]:
            paused = datetime.fromisoformat(state["paused_until"])
            if paused.tzinfo is None:
                paused = paused.replace(tzinfo=timezone.utc)
            if now < paused:
                return False, "independent three-loss pause is active"
        limit = (
            float(state["starting_capital"])
            * float(self.config.get("daily_loss_limit_pct", 10.0))
            / 100.0
        )
        if float(state["daily_pnl"]) <= -limit:
            return False, "independent daily loss limit reached"
        if float(state["balance"]) <= 0:
            return False, "independent paper capital is exhausted"
        return True, ""

    def open_position(
        self,
        *,
        direction: str,
        symbols: list[str],
        legs: list[dict],
        entry_reason: str,
        conditions: dict,
        btc_regime: str,
        partial_execution_stress_estimate: float | None = None,
    ) -> tuple[bool, str]:
        if not legs:
            return False, "no executable simulated legs"
        allowed, reason = self.can_open()
        if not allowed:
            return False, reason
        balance_row = self.connection.execute(
            "SELECT balance FROM portfolio_state WHERE id=1"
        ).fetchone()
        total_notional = sum(float(leg["entry_notional"]) for leg in legs)
        if total_notional > float(balance_row["balance"]):
            return False, "simulated notional exceeds independent portfolio balance"
        position_id = str(uuid.uuid4())
        opened_at = _now_iso()
        with self.lock:
            self.connection.execute("BEGIN IMMEDIATE")
            try:
                if self.connection.execute(
                    "SELECT 1 FROM position_groups LIMIT 1"
                ).fetchone():
                    self.connection.rollback()
                    return False, "one simulated position group is already open"
                self.connection.execute(
                    "INSERT INTO position_groups "
                    "(position_id,opened_at,direction,symbols_json,entry_reason,"
                    "conditions_json,btc_regime,config_sha256,"
                    "partial_execution_stress_estimate) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        position_id,
                        opened_at,
                        direction,
                        json.dumps(symbols, sort_keys=True),
                        entry_reason,
                        json.dumps(conditions, sort_keys=True, allow_nan=False),
                        btc_regime,
                        self.config_sha256,
                        partial_execution_stress_estimate,
                    ),
                )
                self.connection.executemany(
                    "INSERT INTO open_legs "
                    "(position_id,leg_number,symbol,side,quantity,entry_price,"
                    "entry_notional,entry_fee_rate,entry_spread_bps,"
                    "slippage_bps_per_side,stop_price,highest_price,lowest_price) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    [
                        (
                            position_id,
                            index,
                            leg["symbol"],
                            leg["side"],
                            float(leg["quantity"]),
                            float(leg["entry_price"]),
                            float(leg["entry_notional"]),
                            float(leg["entry_fee_rate"]),
                            float(leg["entry_spread_bps"]),
                            float(leg["slippage_bps_per_side"]),
                            leg.get("stop_price"),
                            float(leg["entry_price"]),
                            float(leg["entry_price"]),
                        )
                        for index, leg in enumerate(legs)
                    ],
                )
                self.connection.execute(
                    "UPDATE portfolio_state SET state='RUNNING',updated_at=? WHERE id=1",
                    (_now_iso(),),
                )
                self.connection.commit()
            except Exception:
                self.connection.rollback()
                raise
        return True, position_id

    def position(self) -> dict | None:
        group = self.connection.execute(
            "SELECT * FROM position_groups LIMIT 1"
        ).fetchone()
        if not group:
            return None
        result = dict(group)
        result["symbols"] = json.loads(result.pop("symbols_json"))
        result["conditions"] = json.loads(result.pop("conditions_json"))
        result["legs"] = [
            dict(row)
            for row in self.connection.execute(
                "SELECT * FROM open_legs WHERE position_id=? ORDER BY leg_number",
                (result["position_id"],),
            )
        ]
        return result

    def update_leg_marks(self, position_id: str, marks: dict[str, float]) -> None:
        with self.lock, self.connection:
            for symbol, price in marks.items():
                self.connection.execute(
                    "UPDATE open_legs SET highest_price=MAX(highest_price,?),"
                    "lowest_price=MIN(lowest_price,?) "
                    "WHERE position_id=? AND symbol=?",
                    (float(price), float(price), position_id, symbol),
                )

    def close_position(
        self,
        position_id: str,
        *,
        exits: dict[str, dict],
        exit_reason: str,
        funding_estimates: dict[str, dict | None],
    ) -> dict | None:
        with self.lock:
            self.connection.execute("BEGIN IMMEDIATE")
            try:
                group = self.connection.execute(
                    "SELECT * FROM position_groups WHERE position_id=?",
                    (position_id,),
                ).fetchone()
                if not group:
                    self.connection.rollback()
                    return None
                legs = self.connection.execute(
                    "SELECT * FROM open_legs WHERE position_id=? ORDER BY leg_number",
                    (position_id,),
                ).fetchall()
                if len(legs) != len(exits):
                    raise ValueError("all simulated legs need an observed exit quote")
                closed_at = _now_iso()
                gross = fees = spread = slippage = 0.0
                funding_total = 0.0
                funding_complete = True
                funding_sources = []
                leg_results = []
                for leg in legs:
                    exit_info = exits.get(leg["symbol"])
                    if not exit_info:
                        raise ValueError(f"exit quote missing for {leg['symbol']}")
                    exit_price = float(exit_info["price"])
                    exit_notional = float(leg["quantity"]) * exit_price
                    sign = 1.0 if leg["side"] == "LONG" else -1.0
                    leg_gross = (
                        (exit_price - float(leg["entry_price"]))
                        * float(leg["quantity"])
                        * sign
                    )
                    leg_fees = (
                        float(leg["entry_notional"]) * float(leg["entry_fee_rate"])
                        + exit_notional * float(exit_info["fee_rate"])
                    )
                    leg_spread = (
                        float(leg["entry_notional"])
                        * float(leg["entry_spread_bps"])
                        + exit_notional * float(exit_info["spread_bps"])
                    ) / 20_000.0
                    leg_slippage = (
                        float(leg["entry_notional"])
                        * float(leg["slippage_bps_per_side"])
                        + exit_notional * float(exit_info["slippage_bps_per_side"])
                    ) / 10_000.0
                    funding_data = funding_estimates.get(leg["symbol"])
                    funding_amount = (
                        float(funding_data["amount"])
                        if funding_data and funding_data.get("amount") is not None
                        else None
                    )
                    if funding_amount is None:
                        funding_complete = False
                        funding_sources.append(
                            str((funding_data or {}).get("source", "funding unavailable"))
                        )
                    else:
                        if leg["side"] == "LONG":
                            funding_amount = -funding_amount
                        funding_total += funding_amount
                        funding_sources.append(str(funding_data.get("source", "")))
                    gross += leg_gross
                    fees += leg_fees
                    spread += leg_spread
                    slippage += leg_slippage
                    leg_results.append(
                        {
                            "leg_number": int(leg["leg_number"]),
                            "symbol": leg["symbol"],
                            "side": leg["side"],
                            "entry_price": float(leg["entry_price"]),
                            "exit_price": exit_price,
                            "quantity": float(leg["quantity"]),
                            "gross_pnl": leg_gross,
                            "estimated_fees": leg_fees,
                            "estimated_spread": leg_spread,
                            "estimated_slippage": leg_slippage,
                            "estimated_funding": funding_amount,
                            "funding_source": (
                                str(funding_data.get("source", ""))
                                if funding_data
                                else "funding unavailable"
                            ),
                        }
                    )
                expenses_known = fees + spread + slippage
                net_known = gross - expenses_known - (
                    funding_total if funding_complete else 0.0
                )
                trade_id = str(uuid.uuid4())
                entry_at = str(group["opened_at"])
                holding_hours = max(
                    0.0,
                    (
                        datetime.fromisoformat(closed_at).timestamp()
                        - datetime.fromisoformat(entry_at).timestamp()
                    ) / 3600.0,
                )
                self.connection.execute(
                    "INSERT INTO strategy_trades "
                    "(trade_id,position_id,entry_at,exit_at,direction,symbols_json,"
                    "gross_pnl,estimated_fees,estimated_spread,estimated_slippage,"
                    "estimated_funding,estimated_expenses_known,net_pnl_known_costs,"
                    "funding_source,funding_complete,exit_reason,holding_hours,"
                    "btc_regime,partial_execution_stress_estimate,config_sha256) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        trade_id,
                        position_id,
                        entry_at,
                        closed_at,
                        group["direction"],
                        group["symbols_json"],
                        gross,
                        fees,
                        spread,
                        slippage,
                        funding_total if funding_complete else None,
                        expenses_known,
                        net_known,
                        "; ".join(dict.fromkeys(funding_sources)),
                        int(funding_complete),
                        exit_reason,
                        holding_hours,
                        group["btc_regime"],
                        group["partial_execution_stress_estimate"],
                        group["config_sha256"],
                    ),
                )
                for result in leg_results:
                    self.connection.execute(
                        "INSERT INTO strategy_trade_legs "
                        "(trade_id,leg_number,symbol,side,entry_price,exit_price,"
                        "quantity,gross_pnl,estimated_fees,estimated_spread,"
                        "estimated_slippage,estimated_funding,funding_source,"
                        "simulated_execution_status) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            trade_id,
                            result["leg_number"],
                            result["symbol"],
                            result["side"],
                            result["entry_price"],
                            result["exit_price"],
                            result["quantity"],
                            result["gross_pnl"],
                            result["estimated_fees"],
                            result["estimated_spread"],
                            result["estimated_slippage"],
                            result["estimated_funding"],
                            result["funding_source"],
                            "PAPER_SIMULATED_BOTH_LEGS",
                        ),
                    )
                self.connection.execute(
                    "INSERT INTO risk_events "
                    "(event_id,trade_id,closed_at,net_pnl_known_costs) "
                    "VALUES (?,?,?,?)",
                    (trade_id, trade_id, closed_at, net_known),
                )
                state = self.connection.execute(
                    "SELECT * FROM portfolio_state WHERE id=1"
                ).fetchone()
                balance = max(0.0, float(state["balance"]) + net_known)
                peak = max(float(state["peak_equity"]), balance)
                drawdown = (
                    (peak - balance) / peak * 100.0 if peak > 0 else 0.0
                )
                max_drawdown = max(
                    float(state["maximum_drawdown_pct"]), drawdown
                )
                daily_pnl = float(state["daily_pnl"]) + net_known
                consecutive = (
                    int(state["consecutive_losses"]) + 1
                    if net_known < 0
                    else 0
                )
                pause = None
                pause_after = int(
                    self.config.get("losing_streak_pause_seconds", 1800)
                )
                if consecutive >= 3:
                    pause = (_now() + timedelta(seconds=pause_after)).isoformat()
                    consecutive = 0
                daily_limit = (
                    float(state["starting_capital"])
                    * float(self.config.get("daily_loss_limit_pct", 10.0))
                    / 100.0
                )
                next_status = (
                    "BLOCKED"
                    if daily_pnl <= -daily_limit
                    else "PAUSED"
                    if pause
                    else "RUNNING"
                )
                self.connection.execute(
                    "UPDATE portfolio_state SET balance=?,peak_equity=?,"
                    "maximum_drawdown_pct=?,daily_pnl=?,daily_pnl_date=?,"
                    "consecutive_losses=?,paused_until=?,state=?,updated_at=? WHERE id=1",
                    (
                        balance,
                        peak,
                        max_drawdown,
                        daily_pnl,
                        _now().date().isoformat(),
                        consecutive,
                        pause,
                        next_status,
                        closed_at,
                    ),
                )
                self.connection.execute(
                    "DELETE FROM open_legs WHERE position_id=?",
                    (position_id,),
                )
                self.connection.execute(
                    "DELETE FROM position_groups WHERE position_id=?",
                    (position_id,),
                )
                self.connection.commit()
            except Exception:
                self.connection.rollback()
                raise
        return {
            "trade_id": trade_id,
            "gross_pnl": gross,
            "estimated_expenses_known": expenses_known,
            "estimated_funding": funding_total if funding_complete else None,
            "net_pnl_known_costs": net_known,
            "funding_complete": funding_complete,
            "legs": leg_results,
        }

    def record_scan(
        self,
        *,
        observed_at: str,
        state: str,
        error: str = "",
    ) -> None:
        if state not in {"RUNNING", "PAUSED", "BLOCKED"}:
            raise ValueError("research portfolio status must be RUNNING, PAUSED, or BLOCKED")
        with self.lock, self.connection:
            self.connection.execute(
                "UPDATE portfolio_state SET state=?,last_scan_at=?,last_error=?,"
                "updated_at=? WHERE id=1",
                (state, observed_at, error[:500], observed_at),
            )

    def save_market_candles(
        self,
        symbol: str,
        timeframe: str,
        candles: list[list],
    ) -> int:
        if timeframe not in {"5m", "15m"}:
            raise ValueError("research market-candle timeframe must be 5m or 15m")
        with self.lock, self.connection:
            cursor = self.connection.executemany(
                "INSERT OR IGNORE INTO market_candles "
                "(symbol,timeframe,timestamp,open,high,low,close,volume) "
                "VALUES (?,?,?,?,?,?,?,?)",
                [
                    (
                        symbol,
                        timeframe,
                        int(row[0]),
                        *map(float, row[1:6]),
                    )
                    for row in candles
                ],
            )
            return max(0, int(cursor.rowcount))

    def market_candles(self, timeframe: str) -> dict[str, list[list]]:
        result: dict[str, list[list]] = {}
        for row in self.connection.execute(
            "SELECT symbol,timestamp,open,high,low,close,volume "
            "FROM market_candles WHERE timeframe=? ORDER BY symbol,timestamp",
            (timeframe,),
        ):
            result.setdefault(str(row["symbol"]), []).append(
                [int(row["timestamp"]), *[float(row[key]) for key in (
                    "open", "high", "low", "close", "volume"
                )]]
            )
        return result

    def save_historical_report(self, report: dict) -> str:
        run_id = str(uuid.uuid4())
        with self.lock, self.connection:
            self.connection.execute(
                "INSERT INTO historical_runs "
                "(run_id,created_at,report_json,config_sha256) VALUES (?,?,?,?)",
                (
                    run_id,
                    _now_iso(),
                    json.dumps(report, sort_keys=True, allow_nan=False),
                    self.config_sha256,
                ),
            )
        return run_id

    def latest_historical_report(self) -> dict | None:
        row = self.connection.execute(
            "SELECT report_json FROM historical_runs ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
        return json.loads(row["report_json"]) if row else None

    def status(self) -> dict[str, Any]:
        state = self.connection.execute(
            "SELECT * FROM portfolio_state WHERE id=1"
        ).fetchone()
        trade_rows = self.connection.execute(
            "SELECT gross_pnl,estimated_expenses_known,net_pnl_known_costs,"
            "funding_complete,holding_hours FROM strategy_trades ORDER BY exit_at"
        ).fetchall()
        wins = sum(float(row["net_pnl_known_costs"]) > 0 for row in trade_rows)
        losses = sum(float(row["net_pnl_known_costs"]) < 0 for row in trade_rows)
        gross_profit = sum(
            max(float(row["net_pnl_known_costs"]), 0.0) for row in trade_rows
        )
        gross_loss = sum(
            abs(min(float(row["net_pnl_known_costs"]), 0.0))
            for row in trade_rows
        )
        position = self.position()
        margin = sum(
            float(leg["entry_notional"])
            for leg in (position["legs"] if position else [])
        )
        saved = self.connection.execute(
            "SELECT COUNT(*) FROM strategy_signals"
        ).fetchone()[0]
        candle_count = int(
            self.connection.execute(
                "SELECT COUNT(*) FROM market_candles"
            ).fetchone()[0]
        )
        latest_signal_row = self.connection.execute(
            "SELECT observed_at,symbols_json,direction,qualified,disposition,"
            "reasons_json,conditions_json,config_sha256 "
            "FROM strategy_signals ORDER BY id DESC LIMIT 1"
        ).fetchone()
        latest_signal = None
        if latest_signal_row:
            observed_display = utc_timestamp_display(
                str(latest_signal_row["observed_at"])
            )
            latest_signal = {
                "observed_at": latest_signal_row["observed_at"],
                "observed_at_utc": observed_display["utc"],
                "observed_at_local": observed_display["local"],
                "symbols": json.loads(latest_signal_row["symbols_json"]),
                "direction": latest_signal_row["direction"],
                "qualified": bool(latest_signal_row["qualified"]),
                "disposition": latest_signal_row["disposition"],
                "reasons": json.loads(latest_signal_row["reasons_json"]),
                "conditions": json.loads(latest_signal_row["conditions_json"]),
                "config_sha256": latest_signal_row["config_sha256"],
            }
        signal_counts = self.connection.execute(
            "SELECT COUNT(*),"
            "COALESCE(SUM(qualified),0),"
            "SUM(CASE WHEN disposition='OPENED_PAPER' THEN 1 ELSE 0 END),"
            "SUM(CASE WHEN disposition IN "
            "('OBSERVATION_ONLY','RISK_OR_EXECUTION_BLOCKED','"
            "BLOCKED_DATA_UNAVAILABLE','PAUSED_BY_PAPER_ENGINE') "
            "THEN 1 ELSE 0 END) "
            "FROM strategy_signals"
        ).fetchone()
        return {
            "strategy": self.strategy,
            "status": state["state"],
            "starting_capital": float(state["starting_capital"]),
            "balance": float(state["balance"]),
            "available_balance": max(0.0, float(state["balance"]) - margin),
            "reserved_margin": margin,
            "completed_trades": len(trade_rows),
            "wins": wins,
            "losses": losses,
            "win_rate_pct": 100 * wins / len(trade_rows) if trade_rows else 0.0,
            "gross_pnl": sum(float(row["gross_pnl"]) for row in trade_rows),
            "estimated_expenses_known": sum(
                float(row["estimated_expenses_known"]) for row in trade_rows
            ),
            "net_pnl_known_costs": sum(
                float(row["net_pnl_known_costs"]) for row in trade_rows
            ),
            "funding_complete_trades": sum(
                bool(row["funding_complete"]) for row in trade_rows
            ),
            "profit_factor": (
                gross_profit / gross_loss if gross_loss > 0 else None
            ),
            "maximum_drawdown_pct": float(state["maximum_drawdown_pct"]),
            "average_holding_hours": (
                sum(float(row["holding_hours"]) for row in trade_rows)
                / len(trade_rows)
                if trade_rows
                else None
            ),
            "signal_observations": int(saved),
            "signals_detected": int(signal_counts[0] or 0),
            "signals_qualified": int(signal_counts[1] or 0),
            "signals_accepted": int(signal_counts[2] or 0),
            "signals_rejected": int(signal_counts[3] or 0),
            "stored_genuine_candles": candle_count,
            "historical_report": self.latest_historical_report(),
            "open_position": position,
            "last_scan_at": state["last_scan_at"],
            "last_error": state["last_error"],
            "paused_until": state["paused_until"],
            "daily_pnl": float(state["daily_pnl"]),
            "latest_signal": latest_signal,
            "config_sha256": self.config_sha256,
        }

    def close(self) -> None:
        self.connection.close()


def read_research_status(config: dict) -> dict[str, dict]:
    lock_path = DATA_DIR / ".research-strategy-engine.lock"
    project_lock = PROJECT_ROOT / ".research-strategy-engine.lock"
    if project_lock.exists():
        lock_path = project_lock
    try:
        lock_pid = int(lock_path.read_text(encoding="ascii").strip())
        engine_running = _pid_is_running(lock_pid)
    except (OSError, ValueError):
        engine_running = False

    result = {}
    for strategy, path in RESEARCH_DATABASES.items():
        if not path.exists():
            result[strategy] = {
                "strategy": strategy,
                "status": "BLOCKED",
                "engine_process_running": engine_running,
                "last_error": "research portfolio has not been initialized",
                "completed_trades": 0,
                "signal_observations": 0,
                "net_pnl_known_costs": 0.0,
                "profit_factor": None,
                "maximum_drawdown_pct": 0.0,
                "open_position": None,
            }
            continue
        portfolio = ResearchPortfolio(strategy, path, config)
        status = portfolio.status()
        portfolio.close()
        status["engine_process_running"] = engine_running
        last_scan_at = status.get("last_scan_at")
        scan_display = utc_timestamp_display(last_scan_at)
        status["last_scan_utc"] = scan_display["utc"]
        status["last_scan_local"] = scan_display["local"]
        if not engine_running:
            status["status"] = "BLOCKED"
            status["last_error"] = (
                "research strategy engine process is not running"
            )
        elif last_scan_at:
            try:
                scanned = datetime.fromisoformat(
                    str(last_scan_at).replace("Z", "+00:00")
                )
                if scanned.tzinfo is None:
                    scanned = scanned.replace(tzinfo=timezone.utc)
                max_age = max(
                    900,
                    2 * int(config.get("research_scan_interval_seconds", 300)),
                )
                if (_now() - scanned).total_seconds() > max_age:
                    status["status"] = "BLOCKED"
                    status["last_error"] = (
                        "research engine heartbeat is stale"
                    )
            except ValueError:
                status["status"] = "BLOCKED"
                status["last_error"] = "research engine heartbeat is invalid"
        else:
            status["status"] = "BLOCKED"
            status["last_error"] = "research engine has not completed a scan"
        result[strategy] = status
    return result
