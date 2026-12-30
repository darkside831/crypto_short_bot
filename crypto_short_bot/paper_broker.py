import json
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .storage import data_path
from .trailing_stop import TrailingStopState


_POSITION_COLUMNS = {
    "position_id": "TEXT",
    "entry_at": "TEXT",
    "entry_score": "REAL",
    "entry_signals": "TEXT",
    "max_favorable_excursion": "REAL NOT NULL DEFAULT 0",
    "max_adverse_excursion": "REAL NOT NULL DEFAULT 0",
    "stop_triggered_at": "TEXT",
    "pending_exit_reason": "TEXT",
    "pending_stop_trigger_price": "REAL",
    "entry_fee_rate": "REAL",
    "entry_slippage_bps": "REAL",
    "expense_source": "TEXT",
}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class PaperBroker:
    def __init__(self, path: str | Path | None = None):
        path = path or data_path("crypto_short_bot.db")
        self.path = Path(path)
        self.connection = sqlite3.connect(
            str(path),
            check_same_thread=False,
            timeout=30,
        )
        self.connection.execute("PRAGMA busy_timeout=30000")
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS paper_position "
            "(id INTEGER PRIMARY KEY CHECK (id = 1), symbol TEXT, entry_price REAL, "
            "current_price REAL, size REAL, margin REAL, leverage INTEGER, "
            "emergency_stop_price REAL, trailing_active INTEGER, lowest_price REAL, "
            "trailing_stop_price REAL)"
        )
        columns = {
            row[1]
            for row in self.connection.execute(
                "PRAGMA table_info(paper_position)"
            ).fetchall()
        }
        for name, sql_type in _POSITION_COLUMNS.items():
            if name not in columns:
                self.connection.execute(
                    f"ALTER TABLE paper_position ADD COLUMN {name} {sql_type}"
                )
        self.connection.execute(
            "UPDATE paper_position SET position_id=? "
            "WHERE id=1 AND position_id IS NULL",
            (str(uuid.uuid4()),),
        )
        self.connection.commit()

    def get_position(self) -> dict | None:
        row = self.connection.execute(
            "SELECT symbol, entry_price, current_price, size, margin, leverage, "
            "emergency_stop_price, trailing_active, lowest_price, trailing_stop_price, "
            "position_id, entry_at, entry_score, entry_signals, "
            "max_favorable_excursion, max_adverse_excursion, stop_triggered_at, "
            "pending_exit_reason, pending_stop_trigger_price, entry_fee_rate, "
            "entry_slippage_bps, expense_source FROM paper_position WHERE id=1"
        ).fetchone()
        if not row:
            return None
        keys = (
            "symbol", "entry_price", "current_price", "size", "margin", "leverage",
            "emergency_stop_price", "trailing_active", "lowest_price",
            "trailing_stop_price", "position_id", "entry_at", "entry_score",
            "entry_signals", "max_favorable_excursion", "max_adverse_excursion",
            "stop_triggered_at", "pending_exit_reason", "pending_stop_trigger_price",
            "entry_fee_rate", "entry_slippage_bps", "expense_source",
        )
        position = dict(zip(keys, row))
        if position["entry_signals"]:
            try:
                position["entry_signals"] = json.loads(position["entry_signals"])
            except json.JSONDecodeError:
                position["entry_signals"] = None
        return position

    def open_short(
        self,
        symbol: str,
        entry_price: float,
        margin: float,
        leverage: int,
        emergency_stop_gross_roi_pct: float,
        *,
        entry_score: float | None = None,
        entry_signals: dict | list | None = None,
        entry_at: str | None = None,
        entry_fee_rate: float | None = None,
        entry_slippage_bps: float | None = None,
        expense_source: str | None = None,
    ) -> dict:
        entry_price = float(entry_price)
        margin = float(margin)
        leverage = int(leverage)
        if entry_price <= 0 or margin <= 0 or leverage <= 0:
            raise ValueError("entry price, margin, and leverage must be positive")
        size = margin * leverage / entry_price
        emergency_move = float(emergency_stop_gross_roi_pct) / (100.0 * leverage)
        emergency_stop = entry_price * (1.0 + emergency_move)
        position_id = str(uuid.uuid4())
        signals_json = (
            json.dumps(entry_signals, sort_keys=True)
            if entry_signals is not None
            else None
        )
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            if self.connection.execute(
                "SELECT 1 FROM paper_position WHERE id=1"
            ).fetchone():
                raise RuntimeError("a paper position is already open")
            self.connection.execute(
                "INSERT INTO paper_position "
                "(id, symbol, entry_price, current_price, size, margin, leverage, "
                "emergency_stop_price, trailing_active, lowest_price, trailing_stop_price, "
                "position_id, entry_at, entry_score, entry_signals, "
                "max_favorable_excursion, max_adverse_excursion, entry_fee_rate, "
                "entry_slippage_bps, expense_source) "
                "VALUES (1, ?, ?, ?, ?, ?, ?, ?, 0, ?, NULL, ?, ?, ?, ?, 0, 0, ?, ?, ?)",
                (
                    symbol,
                    entry_price,
                    entry_price,
                    size,
                    margin,
                    leverage,
                    emergency_stop,
                    entry_price,
                    position_id,
                    entry_at or _utc_now(),
                    entry_score,
                    signals_json,
                    entry_fee_rate,
                    entry_slippage_bps,
                    expense_source,
                ),
            )
            self.connection.commit()
        except Exception:
            self.connection.rollback()
            raise
        return self.get_position()

    def update_with_decision(
        self,
        current_price: float,
        activation_gross_roi_pct: float,
        trailing_distance_pct: float,
    ) -> tuple[dict | None, str | None, float | None]:
        position = self.get_position()
        if not position:
            return None, None, None
        current_price = float(current_price)
        if current_price <= 0:
            raise ValueError("observed market price must be positive")
        entry = float(position["entry_price"])
        state = TrailingStopState(
            entry_price=entry,
            lowest_price=float(position["lowest_price"]),
            trailing_active=bool(position["trailing_active"]),
            trailing_stop_price=(
                float(position["trailing_stop_price"])
                if position["trailing_stop_price"] is not None
                else None
            ),
            emergency_stop_price=float(position["emergency_stop_price"]),
        )
        reason = position["pending_exit_reason"]
        trigger_price = position["pending_stop_trigger_price"]
        if not reason:
            emergency_close = state.should_emergency_close(current_price)
            trailing_close, _ = state.update(
                current_price,
                float(position["leverage"]),
                float(activation_gross_roi_pct),
                float(trailing_distance_pct),
            )
            if emergency_close:
                reason = "emergency_stop"
                trigger_price = state.emergency_stop_price
            elif trailing_close:
                reason = "trailing_stop"
                trigger_price = state.trailing_stop_price

        gross_pnl = float(position["size"]) * (entry - current_price)
        mfe = max(float(position["max_favorable_excursion"] or 0.0), gross_pnl)
        mae = min(float(position["max_adverse_excursion"] or 0.0), gross_pnl)
        triggered_at = position["stop_triggered_at"]
        if reason and not triggered_at:
            triggered_at = _utc_now()
        self.connection.execute(
            "UPDATE paper_position SET current_price=?, trailing_active=?, "
            "lowest_price=?, trailing_stop_price=?, max_favorable_excursion=?, "
            "max_adverse_excursion=?, stop_triggered_at=?, pending_exit_reason=?, "
            "pending_stop_trigger_price=? WHERE id=1 AND position_id=?",
            (
                current_price,
                int(state.trailing_active),
                state.lowest_price,
                state.trailing_stop_price,
                mfe,
                mae,
                triggered_at,
                reason,
                trigger_price,
                position["position_id"],
            ),
        )
        self.connection.commit()
        return self.get_position(), reason, trigger_price

    def update(
        self,
        current_price: float,
        activation_gross_roi_pct: float,
        trailing_distance_pct: float,
    ) -> tuple[dict | None, bool]:
        position, reason, _ = self.update_with_decision(
            current_price,
            activation_gross_roi_pct,
            trailing_distance_pct,
        )
        return position, reason is not None

    def close_position(self, position_id: str | None = None) -> dict | None:
        position = self.get_position()
        if not position or (
            position_id is not None and position["position_id"] != position_id
        ):
            return None
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            self.connection.execute(
                "DELETE FROM paper_position WHERE id=1 AND position_id=?",
                (position["position_id"],),
            )
            self.connection.commit()
        except Exception:
            self.connection.rollback()
            raise
        return position

    def gross_roi_pct(self) -> float:
        position = self.get_position()
        if not position:
            return 0.0
        entry = float(position["entry_price"])
        current = float(position["current_price"])
        return ((entry - current) / entry) * int(position["leverage"]) * 100.0
