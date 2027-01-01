import json
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .storage import connect_database, data_path

_TRADE_COLUMNS = {
    "trade_id": "TEXT",
    "entry_at": "TEXT",
    "entry_score": "REAL",
    "entry_signals": "TEXT",
    "position_size": "REAL",
    "leverage": "REAL",
    "exit_reason": "TEXT",
    "stop_triggered_at": "TEXT",
    "stop_trigger_price": "REAL",
    "observed_exit_price": "REAL",
    "max_favorable_excursion": "REAL",
    "max_adverse_excursion": "REAL",
    "gross_pnl": "REAL",
    "estimated_entry_fee": "REAL",
    "estimated_exit_fee": "REAL",
    "estimated_slippage": "REAL",
    "estimated_funding": "REAL",
    "estimated_expenses": "REAL",
    "gross_roi_pct": "REAL",
    "net_roi_pct": "REAL",
    "expense_source": "TEXT",
    "funding_source": "TEXT",
    "funding_status": "TEXT",
    "funding_settlement_count": "INTEGER",
    "funding_missing_settlement_count": "INTEGER",
    "known_trading_pnl": "REAL",
    "funding_adjustment": "REAL",
    "accounting_status": "TEXT",
}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class TradeHistory:
    def __init__(self, path: str | Path | None = None):
        path = path or data_path("crypto_short_bot.db")
        self.path = Path(path)
        self.lock = threading.RLock()
        self.connection = connect_database(path, check_same_thread=False)
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS trades "
            "(closed_at TEXT, symbol TEXT, net_pnl REAL, entry REAL, exit REAL, "
            "fees REAL DEFAULT 0, funding REAL DEFAULT 0, slippage REAL DEFAULT 0)"
        )
        columns = {
            row[1]
            for row in self.connection.execute("PRAGMA table_info(trades)").fetchall()
        }
        additions = {
            **{name: "REAL DEFAULT 0" for name in ("fees", "funding", "slippage")},
            **_TRADE_COLUMNS,
        }
        for name, sql_type in additions.items():
            if name not in columns:
                self.connection.execute(f"ALTER TABLE trades ADD COLUMN {name} {sql_type}")
        self.connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS trades_trade_id_unique "
            "ON trades(trade_id) WHERE trade_id IS NOT NULL"
        )
        self.connection.commit()

    def record(
        self,
        symbol: str,
        net_pnl: float | None,
        entry: float,
        exit_price: float,
        fees: float | None = 0.0,
        funding: float | None = 0.0,
        slippage: float | None = 0.0,
        *,
        trade_id: str | None = None,
        closed_at: str | None = None,
        entry_at: str | None = None,
        entry_score: float | None = None,
        entry_signals: dict | list | None = None,
        position_size: float | None = None,
        leverage: float | None = None,
        exit_reason: str | None = None,
        stop_triggered_at: str | None = None,
        stop_trigger_price: float | None = None,
        observed_exit_price: float | None = None,
        max_favorable_excursion: float | None = None,
        max_adverse_excursion: float | None = None,
        gross_pnl: float | None = None,
        estimated_entry_fee: float | None = None,
        estimated_exit_fee: float | None = None,
        estimated_slippage: float | None = None,
        estimated_funding: float | None = None,
        estimated_expenses: float | None = None,
        gross_roi_pct: float | None = None,
        net_roi_pct: float | None = None,
        expense_source: str | None = None,
        funding_source: str | None = None,
        funding_status: str | None = None,
        funding_settlement_count: int | None = None,
        funding_missing_settlement_count: int | None = None,
        known_trading_pnl: float | None = None,
        funding_adjustment: float | None = None,
        accounting_status: str | None = None,
    ) -> int:
        trade_id = trade_id or str(uuid.uuid4())
        signals_json = (
            json.dumps(entry_signals, sort_keys=True)
            if entry_signals is not None
            else None
        )
        values = (
            closed_at or _utc_now(),
            symbol,
            None if net_pnl is None else float(net_pnl),
            float(entry),
            float(exit_price),
            None if fees is None else float(fees),
            None if funding is None else float(funding),
            None if slippage is None else float(slippage),
            trade_id,
            entry_at,
            entry_score,
            signals_json,
            position_size,
            leverage,
            exit_reason,
            stop_triggered_at,
            stop_trigger_price,
            observed_exit_price if observed_exit_price is not None else exit_price,
            max_favorable_excursion,
            max_adverse_excursion,
            gross_pnl,
            estimated_entry_fee,
            estimated_exit_fee,
            estimated_slippage,
            estimated_funding,
            estimated_expenses,
            gross_roi_pct,
            net_roi_pct,
            expense_source,
            funding_source,
            funding_status,
            funding_settlement_count,
            funding_missing_settlement_count,
            known_trading_pnl,
            funding_adjustment,
            accounting_status,
        )
        with self.lock, self.connection:
            self.connection.execute(
                "INSERT OR IGNORE INTO trades "
                "(closed_at, symbol, net_pnl, entry, exit, fees, funding, slippage, "
                "trade_id, entry_at, entry_score, entry_signals, position_size, leverage, "
                "exit_reason, stop_triggered_at, stop_trigger_price, observed_exit_price, "
                "max_favorable_excursion, max_adverse_excursion, gross_pnl, "
                "estimated_entry_fee, estimated_exit_fee, estimated_slippage, "
                "estimated_funding, estimated_expenses, gross_roi_pct, net_roi_pct, "
                "expense_source, funding_source, funding_status, "
                "funding_settlement_count, funding_missing_settlement_count, "
                "known_trading_pnl, funding_adjustment, accounting_status) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                "?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ",
                values,
            )
            row = self.connection.execute(
                "SELECT rowid FROM trades WHERE trade_id=?",
                (trade_id,),
            ).fetchone()
        if not row:
            raise RuntimeError("trade history record was not persisted")
        return int(row[0])

    def has_trade_id(self, trade_id: str) -> bool:
        with self.lock:
            return self.connection.execute(
                "SELECT 1 FROM trades WHERE trade_id=?",
                (trade_id,),
            ).fetchone() is not None

    def statistics(self) -> dict:
        with self.lock:
            rows = self.connection.execute(
                "SELECT net_pnl, gross_pnl, estimated_expenses, "
                "estimated_entry_fee, estimated_exit_fee, estimated_funding, "
                "estimated_slippage, accounting_status FROM trades"
            ).fetchall()
        known_pnl = [row[0] for row in rows if row[0] is not None]
        wins = sum(value > 0 for value in known_pnl)
        losses = sum(value < 0 for value in known_pnl)
        total = len(rows)
        expense_rows = [row for row in rows if row[2] is not None]
        fee_rows = [
            row for row in rows
            if row[3] is not None or row[4] is not None
        ]
        gross_rows = [row for row in rows if row[1] is not None]
        gross_profit = sum(max(float(row[1]), 0.0) for row in gross_rows)
        gross_loss = sum(abs(min(float(row[1]), 0.0)) for row in gross_rows)
        net_profit = sum(max(float(value), 0.0) for value in known_pnl)
        net_loss = sum(abs(min(float(value), 0.0)) for value in known_pnl)
        return {
            "total_trades": total,
            "winning_trades": wins,
            "losing_trades": losses,
            "win_rate": 100 * wins / total if total else 0.0,
            "average_net_profit": (
                sum(value for value in known_pnl if value > 0) / wins if wins else 0.0
            ),
            "average_net_loss": (
                sum(value for value in known_pnl if value < 0) / losses
                if losses
                else 0.0
            ),
            "gross_pnl": sum(float(row[1]) for row in gross_rows),
            "net_pnl": sum(float(value) for value in known_pnl),
            "net_profit": net_profit,
            "net_loss": net_loss,
            "gross_profit": gross_profit,
            "gross_loss": gross_loss,
            "profit_factor": net_profit / net_loss if net_loss else None,
            "gross_profit_factor": (
                gross_profit / gross_loss if gross_loss else None
            ),
            "gross_complete_trades": len(gross_rows),
            "gross_unknown_trades": total - len(gross_rows),
            "total_fees": sum(
                float(row[3] or 0) + float(row[4] or 0)
                for row in fee_rows
            ),
            "fee_estimate_trades": len(fee_rows),
            "total_funding": sum(
                float(row[5] or 0) for row in rows if row[5] is not None
            ),
            "funding_estimate_trades": sum(row[5] is not None for row in rows),
            "total_slippage": sum(
                float(row[6] or 0) for row in rows if row[6] is not None
            ),
            "estimated_expenses": sum(float(row[2] or 0) for row in expense_rows),
            "expense_complete_trades": len(expense_rows),
            "expense_unknown_trades": total - len(expense_rows),
            "unresolved_accounting_trades": sum(row[0] is None for row in rows),
            "net_pnl_complete": all(row[0] is not None for row in rows),
        }

    def recent(self, limit: int = 100) -> list[dict]:
        rows = self.connection.execute(
            "SELECT closed_at, symbol, net_pnl, entry, exit, trade_id, entry_at, "
            "entry_score, entry_signals, position_size, leverage, exit_reason, "
            "stop_triggered_at, stop_trigger_price, observed_exit_price, max_favorable_excursion, "
            "max_adverse_excursion, gross_pnl, estimated_entry_fee, estimated_exit_fee, "
            "estimated_slippage, estimated_funding, estimated_expenses, gross_roi_pct, "
            "net_roi_pct, expense_source, funding_source, funding_status, "
            "funding_settlement_count, funding_missing_settlement_count, "
            "known_trading_pnl, funding_adjustment, accounting_status "
            "FROM trades ORDER BY closed_at DESC, rowid DESC LIMIT ?",
            (max(1, int(limit)),),
        ).fetchall()
        keys = (
            "closed_at", "symbol", "net_pnl", "entry", "exit", "trade_id",
            "entry_at", "entry_score", "entry_signals", "position_size", "leverage",
            "exit_reason", "stop_triggered_at", "stop_trigger_price", "observed_exit_price",
            "max_favorable_excursion", "max_adverse_excursion", "gross_pnl",
            "estimated_entry_fee", "estimated_exit_fee", "estimated_slippage",
            "estimated_funding", "estimated_expenses", "gross_roi_pct",
            "net_roi_pct", "expense_source", "funding_source", "funding_status",
            "funding_settlement_count", "funding_missing_settlement_count",
            "known_trading_pnl", "funding_adjustment", "accounting_status",
        )
        result = []
        for row in rows:
            item = dict(zip(keys, row))
            if item["entry_signals"]:
                try:
                    item["entry_signals"] = json.loads(item["entry_signals"])
                except json.JSONDecodeError:
                    item["entry_signals"] = None
            result.append(item)
        return result

    def ensure_funding_reconciliation_table(self) -> None:
        with self.connection:
            self.connection.execute(
                "CREATE TABLE IF NOT EXISTS funding_reconciliation "
                "(trade_id TEXT PRIMARY KEY, first_attempt_at TEXT, "
                "last_attempt_at TEXT, attempt_count INTEGER NOT NULL DEFAULT 0, "
                "status TEXT NOT NULL, last_error TEXT NOT NULL DEFAULT '', "
                "reason TEXT NOT NULL DEFAULT '', finalized_at TEXT)"
            )

    def provisional_funding_trades(self) -> list[dict]:
        self.ensure_funding_reconciliation_table()
        columns = {
            row[1]
            for row in self.connection.execute("PRAGMA table_info(trades)")
        }
        required = {
            "trade_id", "entry_at", "closed_at", "symbol", "position_size",
            "leverage", "entry", "exit", "known_trading_pnl",
            "estimated_entry_fee", "estimated_exit_fee", "estimated_slippage",
        }
        if not required <= columns:
            return []
        rows = self.connection.execute(
            "SELECT rowid,trade_id,symbol,entry_at,closed_at,entry,exit,"
            "position_size,leverage,known_trading_pnl,estimated_entry_fee,"
            "estimated_exit_fee,estimated_slippage,estimated_expenses,"
            "funding_status,accounting_status FROM trades "
            "WHERE net_pnl IS NULL AND accounting_status LIKE 'PROVISIONAL%'"
        ).fetchall()
        keys = (
            "rowid", "trade_id", "symbol", "entry_at", "closed_at", "entry",
            "exit", "position_size", "leverage", "known_trading_pnl",
            "estimated_entry_fee", "estimated_exit_fee", "estimated_slippage",
            "estimated_expenses", "funding_status", "accounting_status",
        )
        return [dict(zip(keys, row)) for row in rows]

    def funding_reconciliation_state(self, trade_id: str) -> dict | None:
        self.ensure_funding_reconciliation_table()
        row = self.connection.execute(
            "SELECT trade_id,first_attempt_at,last_attempt_at,attempt_count,"
            "status,last_error,reason,finalized_at "
            "FROM funding_reconciliation WHERE trade_id=?",
            (trade_id,),
        ).fetchone()
        if not row:
            return None
        return dict(zip(
            (
                "trade_id", "first_attempt_at", "last_attempt_at", "attempt_count",
                "status", "last_error", "reason", "finalized_at",
            ),
            row,
        ))

    def record_funding_attempt(
        self,
        trade_id: str,
        *,
        status: str,
        reason: str,
        error: str = "",
        finalized: bool = False,
    ) -> None:
        now = _utc_now()
        with self.connection:
            self.connection.execute(
                "INSERT INTO funding_reconciliation "
                "(trade_id,first_attempt_at,last_attempt_at,attempt_count,"
                "status,last_error,reason,finalized_at) "
                "VALUES (?,?,?,1,?,?,?,?) "
                "ON CONFLICT(trade_id) DO UPDATE SET "
                "last_attempt_at=excluded.last_attempt_at,"
                "attempt_count=funding_reconciliation.attempt_count+1,"
                "status=excluded.status,last_error=excluded.last_error,"
                "reason=excluded.reason,"
                "finalized_at=CASE WHEN excluded.finalized_at IS NULL "
                "THEN funding_reconciliation.finalized_at "
                "ELSE excluded.finalized_at END",
                (
                    trade_id,
                    now,
                    now,
                    status,
                    error,
                    reason,
                    now if finalized else None,
                ),
            )

    def finalize_funding(
        self,
        trade_id: str,
        *,
        funding_amount: float,
        funding_status: str,
        funding_source: str,
        settlement_count: int | None,
        missing_count: int | None,
    ) -> dict | None:
        row = self.connection.execute(
            "SELECT rowid,known_trading_pnl,estimated_entry_fee,"
            "estimated_exit_fee,estimated_slippage,entry,exit,position_size,"
            "leverage,accounting_status FROM trades WHERE trade_id=?",
            (trade_id,),
        ).fetchone()
        if not row:
            return None
        (
            rowid,
            known,
            entry_fee,
            exit_fee,
            slippage,
            entry,
            exit_price,
            position_size,
            leverage,
            accounting_status,
        ) = row
        if str(accounting_status or "").upper().startswith("FINAL"):
            return {"rowid": rowid, "net_pnl": None, "already_final": True}
        known_pnl = (
            float(known)
            if known is not None
            else float(row[1] or 0.0)
        )
        net_pnl = known_pnl - float(funding_amount)
        estimated_expenses = (
            (float(entry_fee or 0.0) + float(exit_fee or 0.0)
             + float(slippage or 0.0) + float(funding_amount))
        )
        margin = (
            float(position_size or 0.0)
            * float(entry or 0.0)
            / float(leverage or 1.0)
        )
        net_roi = net_pnl / margin * 100.0 if margin > 0 else None
        gross_pnl = float(row[1] or 0.0) + (
            float(entry_fee or 0.0)
            + float(exit_fee or 0.0)
            + float(slippage or 0.0)
        ) if known is not None else None
        with self.connection:
            cursor = self.connection.execute(
                "UPDATE trades SET net_pnl=?,funding=?,estimated_funding=?,"
                "estimated_expenses=?,net_roi_pct=?,funding_status=?,"
                "funding_source=?,funding_settlement_count=?,"
                "funding_missing_settlement_count=?,funding_adjustment=?,"
                "accounting_status='FINAL_NET' WHERE trade_id=? "
                "AND net_pnl IS NULL",
                (
                    net_pnl,
                    funding_amount,
                    funding_amount,
                    estimated_expenses,
                    net_roi,
                    funding_status,
                    funding_source,
                    settlement_count,
                    missing_count,
                    funding_amount,
                    trade_id,
                ),
            )
        if cursor.rowcount != 1:
            final = self.connection.execute(
                "SELECT net_pnl FROM trades WHERE trade_id=?",
                (trade_id,),
            ).fetchone()
            return {
                "rowid": rowid,
                "net_pnl": float(final[0]) if final and final[0] is not None else None,
                "already_final": True,
            }
        return {"rowid": rowid, "net_pnl": net_pnl, "already_final": False}
