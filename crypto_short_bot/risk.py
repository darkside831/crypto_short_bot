import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .storage import data_path

def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


class RiskManager:
    def __init__(self, config: dict, path: str | Path | None = None):
        path = path or data_path("crypto_short_bot.db")
        self.config = config
        self.path = Path(path)
        self.lock = threading.RLock()
        self.connection = sqlite3.connect(
            str(self.path),
            check_same_thread=False,
            timeout=30,
        )
        self.connection.execute("PRAGMA busy_timeout=30000")
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS capital_state "
            "(id INTEGER PRIMARY KEY CHECK (id = 1), active_capital REAL, saved_profits REAL)"
        )
        existing_capital = self.connection.execute(
            "SELECT active_capital, saved_profits FROM capital_state WHERE id=1"
        ).fetchone()
        if existing_capital:
            self.active_capital = float(existing_capital[0])
            self.saved_profits = float(existing_capital[1])
        else:
            self.active_capital = float(config["starting_active_capital"])
            self.saved_profits = float(config.get("saved_profits", 0.0))
            self.connection.execute(
                "INSERT INTO capital_state(id, active_capital, saved_profits) VALUES (1, ?, ?)",
                (self.active_capital, self.saved_profits),
            )
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS risk_state "
            "(id INTEGER PRIMARY KEY CHECK (id = 1), calendar_day TEXT NOT NULL, "
            "daily_realized_pnl REAL NOT NULL, consecutive_losses INTEGER NOT NULL, "
            "paused_until TEXT, reconciled INTEGER NOT NULL, recovery_error TEXT, "
            "last_processed_trade_rowid INTEGER NOT NULL DEFAULT 0, "
            "risk_event_count INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL)"
        )
        risk_state_columns = {
            row[1]
            for row in self.connection.execute(
                "PRAGMA table_info(risk_state)"
            ).fetchall()
        }
        if "risk_event_count" not in risk_state_columns:
            self.connection.execute(
                "ALTER TABLE risk_state ADD COLUMN risk_event_count "
                "INTEGER NOT NULL DEFAULT 0"
            )
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS risk_events "
            "(event_id TEXT PRIMARY KEY, history_rowid INTEGER UNIQUE, "
            "closed_at TEXT NOT NULL, net_pnl REAL NOT NULL, capital_applied INTEGER NOT NULL, "
            "provisional INTEGER NOT NULL DEFAULT 0)"
        )
        risk_event_columns = {
            row[1] for row in self.connection.execute(
                "PRAGMA table_info(risk_events)"
            ).fetchall()
        }
        if "provisional" not in risk_event_columns:
            self.connection.execute(
                "ALTER TABLE risk_events ADD COLUMN provisional "
                "INTEGER NOT NULL DEFAULT 0"
            )
        self.connection.commit()
        self.emergency_stop = bool(config.get("emergency_stop", False))
        self.daily_realized_pnl = 0.0
        self.consecutive_losses = 0
        self.paused_until: datetime | None = None
        self.reconciled = False
        self.recovery_error = ""
        self._recover()

    def _table_exists(self, name: str) -> bool:
        return self.connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (name,),
        ).fetchone() is not None

    def _read_history(self) -> list[tuple[int, str, float, str | None, bool]]:
        if not self._table_exists("trades"):
            return []
        columns = {
            row[1]
            for row in self.connection.execute("PRAGMA table_info(trades)").fetchall()
        }
        if not {"closed_at", "net_pnl"} <= columns:
            raise ValueError("trade history is missing required risk-recovery columns")
        trade_id = "trade_id" if "trade_id" in columns else "NULL"
        gross = "gross_pnl" if "gross_pnl" in columns else "NULL"
        entry_fee = (
            "estimated_entry_fee" if "estimated_entry_fee" in columns else "NULL"
        )
        exit_fee = (
            "estimated_exit_fee" if "estimated_exit_fee" in columns else "NULL"
        )
        slippage = (
            "estimated_slippage" if "estimated_slippage" in columns else "NULL"
        )
        known_trading_pnl = (
            "known_trading_pnl" if "known_trading_pnl" in columns else "NULL"
        )
        rows = self.connection.execute(
            f"SELECT rowid, closed_at, net_pnl, {trade_id}, {known_trading_pnl}, "
            f"{gross}, {entry_fee}, {exit_fee}, {slippage} "
            "FROM trades ORDER BY rowid"
        ).fetchall()
        valid = []
        for rowid, closed_at, net_pnl, identifier, known, gross_value, entry_cost, exit_cost, slip in rows:
            if closed_at is None:
                raise ValueError(f"trade history row {rowid} has no close time")
            _parse_timestamp(str(closed_at))
            provisional = net_pnl is None
            if provisional:
                if known is None and all(
                    value is not None
                    for value in (gross_value, entry_cost, exit_cost, slip)
                ):
                    known = (
                        float(gross_value) - float(entry_cost)
                        - float(exit_cost) - float(slip)
                    )
                if known is None:
                    raise ValueError(
                        f"unresolved trade row {rowid} has no known trading P&L"
                    )
                risk_pnl = min(float(known), 0.0)
            else:
                risk_pnl = float(net_pnl)
            valid.append(
                (int(rowid), str(closed_at), risk_pnl, identifier, provisional)
            )
        return valid

    def _write_risk_state_locked(
        self,
        *,
        reconciled: bool,
        recovery_error: str = "",
        last_processed_trade_rowid: int = 0,
        risk_event_count: int | None = None,
    ) -> None:
        events = self.connection.execute(
            "SELECT closed_at, net_pnl, provisional FROM risk_events ORDER BY rowid"
        ).fetchall()
        event_count = (
            len(events) if risk_event_count is None else risk_event_count
        )
        parsed_events = sorted(
            (
                (_parse_timestamp(row[0]), float(row[1]), bool(row[2]))
                for row in events
            ),
            key=lambda row: row[0],
        )
        now = _utc_now()
        daily_pnl = sum(
            pnl
            for closed_at, pnl, _provisional in parsed_events
            if closed_at.date() == now.date()
        )
        losses = 0
        paused_until = None
        pause_seconds = int(self.config.get("losing_streak_pause_seconds", 1800))
        for closed_at, pnl, provisional in parsed_events:
            if pnl < 0:
                losses += 1
                if losses >= 3:
                    paused_until = closed_at + timedelta(seconds=pause_seconds)
                    losses = 0
            elif not provisional:
                losses = 0
        pause_value = paused_until.isoformat() if paused_until else None
        self.connection.execute(
            "INSERT INTO risk_state "
            "(id, calendar_day, daily_realized_pnl, consecutive_losses, paused_until, "
            "reconciled, recovery_error, last_processed_trade_rowid, "
            "risk_event_count, updated_at) "
            "VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET calendar_day=excluded.calendar_day, "
            "daily_realized_pnl=excluded.daily_realized_pnl, "
            "consecutive_losses=excluded.consecutive_losses, "
            "paused_until=excluded.paused_until, reconciled=excluded.reconciled, "
            "recovery_error=excluded.recovery_error, "
            "last_processed_trade_rowid=excluded.last_processed_trade_rowid, "
            "risk_event_count=excluded.risk_event_count, "
            "updated_at=excluded.updated_at",
            (
                now.date().isoformat(),
                daily_pnl,
                losses,
                pause_value,
                int(reconciled),
                recovery_error[:500],
                last_processed_trade_rowid,
                event_count,
                now.isoformat(),
            ),
        )

    def _apply_pnl_to_capital_locked(self, net_pnl: float) -> None:
        row = self.connection.execute(
            "SELECT active_capital, saved_profits FROM capital_state WHERE id=1"
        ).fetchone()
        active = float(row[0])
        saved = float(row[1])
        if net_pnl < 0:
            active = max(0.0, active + net_pnl)
        else:
            reinvested = net_pnl * 0.50
            active = min(
                float(self.config["maximum_active_capital"]),
                active + reinvested,
            )
            saved += net_pnl - reinvested
        self.connection.execute(
            "UPDATE capital_state SET active_capital=?, saved_profits=? WHERE id=1",
            (active, saved),
        )

    def _apply_provisional_pnl_to_capital_locked(self, known_trading_pnl: float) -> None:
        if known_trading_pnl >= 0:
            return
        row = self.connection.execute(
            "SELECT active_capital FROM capital_state WHERE id=1"
        ).fetchone()
        active = max(0.0, float(row[0]) + known_trading_pnl)
        self.connection.execute(
            "UPDATE capital_state SET active_capital=? WHERE id=1",
            (active,),
        )

    def _unresolved_history_count(self) -> int:
        if not self._table_exists("trades"):
            return 0
        columns = {
            row[1]
            for row in self.connection.execute("PRAGMA table_info(trades)")
        }
        if "net_pnl" not in columns:
            return 0
        return int(
            self.connection.execute(
                "SELECT COUNT(*) FROM trades WHERE net_pnl IS NULL"
            ).fetchone()[0]
        )

    def _recover(self) -> None:
        with self.lock:
            try:
                self.connection.execute("BEGIN IMMEDIATE")
                state = self.connection.execute(
                    "SELECT last_processed_trade_rowid, risk_event_count "
                    "FROM risk_state WHERE id=1"
                ).fetchone()
                history = self._read_history()
                last_processed = int(state[0]) if state else 0
                if not state and not self._table_exists("trades"):
                    prior_capital = self.connection.execute(
                        "SELECT active_capital FROM capital_state WHERE id=1"
                    ).fetchone()
                    position_exists = self._table_exists("paper_position") and bool(
                        self.connection.execute(
                            "SELECT 1 FROM paper_position LIMIT 1"
                        ).fetchone()
                    )
                    starting = float(self.config["starting_active_capital"])
                    if position_exists or (
                        prior_capital
                        and abs(float(prior_capital[0]) - starting) > 1e-8
                    ):
                        raise ValueError(
                            "trade history is unavailable for risk-state recovery"
                        )

                existing_events = self.connection.execute(
                    "SELECT event_id, history_rowid, capital_applied "
                    "FROM risk_events"
                ).fetchall()
                if state and len(existing_events) < int(state[1]):
                    raise ValueError(
                        "persisted risk events are missing; risk history cannot be reconciled"
                    )
                if state and int(state[0]) > 0 and not existing_events:
                    raise ValueError(
                        "persisted risk events are missing for previously processed trades"
                    )
                history_rowids = {row[0] for row in history}
                if any(
                    row[1] is not None and int(row[1]) not in history_rowids
                    for row in existing_events
                ):
                    raise ValueError(
                        "trade history is missing records referenced by risk events"
                    )
                event_rows = {
                    int(row[1]): (str(row[0]), bool(row[2]))
                    for row in existing_events
                    if row[1] is not None
                }
                max_rowid = last_processed
                for rowid, closed_at, risk_pnl, identifier, provisional in history:
                    max_rowid = max(max_rowid, rowid)
                    if rowid in event_rows:
                        continue
                    if provisional:
                        event_id = str(identifier) if identifier else f"history:{rowid}"
                        applied = 0
                    elif state and rowid > last_processed:
                        event_id = str(identifier) if identifier else f"history:{rowid}"
                        applied = 0
                    else:
                        event_id = f"legacy:{rowid}"
                        applied = 1
                    self.connection.execute(
                        "INSERT OR IGNORE INTO risk_events "
                        "(event_id, history_rowid, closed_at, net_pnl, capital_applied, provisional) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (event_id, rowid, closed_at, risk_pnl, applied, int(provisional)),
                    )

                unapplied = self.connection.execute(
                    "SELECT event_id, net_pnl, provisional "
                    "FROM risk_events WHERE capital_applied=0"
                ).fetchall()
                for event_id, net_pnl, provisional in unapplied:
                    if provisional:
                        self._apply_provisional_pnl_to_capital_locked(
                            float(net_pnl)
                        )
                    else:
                        self._apply_pnl_to_capital_locked(float(net_pnl))
                    self.connection.execute(
                        "UPDATE risk_events SET capital_applied=1 WHERE event_id=?",
                        (event_id,),
                    )

                if not self.connection.execute(
                    "SELECT 1 FROM risk_events LIMIT 1"
                ).fetchone() and not state:
                    self._write_risk_state_locked(
                        reconciled=True,
                        last_processed_trade_rowid=max_rowid,
                    )
                else:
                    self._write_risk_state_locked(
                        reconciled=True,
                        last_processed_trade_rowid=max_rowid,
                    )
                self.connection.commit()
                self._refresh_attributes()
            except (sqlite3.Error, ValueError, TypeError) as exc:
                self.connection.rollback()
                try:
                    self.connection.execute("BEGIN IMMEDIATE")
                    state = self.connection.execute(
                        "SELECT last_processed_trade_rowid, risk_event_count "
                        "FROM risk_state WHERE id=1"
                    ).fetchone()
                    self._write_risk_state_locked(
                        reconciled=False,
                        recovery_error=str(exc),
                        last_processed_trade_rowid=int(state[0]) if state else 0,
                        risk_event_count=int(state[1]) if state else None,
                    )
                    self.connection.commit()
                    self._refresh_attributes()
                except (sqlite3.Error, ValueError, TypeError):
                    self.connection.rollback()
                    self.reconciled = False
                    self.recovery_error = "risk database reconciliation failed"

    def _refresh_attributes(self) -> None:
        row = self.connection.execute(
            "SELECT daily_realized_pnl, consecutive_losses, paused_until, "
            "reconciled, recovery_error FROM risk_state WHERE id=1"
        ).fetchone()
        capital = self.connection.execute(
            "SELECT active_capital, saved_profits FROM capital_state WHERE id=1"
        ).fetchone()
        if row:
            self.daily_realized_pnl = float(row[0])
            self.consecutive_losses = int(row[1])
            self.paused_until = _parse_timestamp(row[2]) if row[2] else None
            self.reconciled = bool(row[3])
            self.recovery_error = str(row[4] or "")
        if capital:
            self.active_capital = float(capital[0])
            self.saved_profits = float(capital[1])

    def persist_capital(self) -> None:
        with self.lock:
            self.connection.execute(
                "UPDATE capital_state SET active_capital=?, saved_profits=? WHERE id=1",
                (self.active_capital, self.saved_profits),
            )
            self.connection.commit()

    def reconcile(self) -> None:
        self._recover()

    @property
    def daily_loss_limit_reached(self) -> bool:
        self.reconcile()
        limit = (
            float(self.config["starting_active_capital"])
            * float(self.config.get("daily_loss_limit_pct", 0.0))
            / 100.0
        )
        return self.daily_realized_pnl <= -limit

    def status(self) -> dict:
        self.reconcile()
        now = _utc_now()
        limit = (
            float(self.config["starting_active_capital"])
            * float(self.config.get("daily_loss_limit_pct", 0.0))
            / 100.0
        )
        return {
            "daily_realized_pnl": self.daily_realized_pnl,
            "daily_loss_limit": limit,
            "daily_loss_limit_reached": self.daily_realized_pnl <= -limit,
            "consecutive_losses": self.consecutive_losses,
            "paused_until": self.paused_until.isoformat() if self.paused_until else None,
            "pause_active": bool(self.paused_until and now < self.paused_until),
            "reconciled": self.reconciled,
            "recovery_error": self.recovery_error,
            "active_capital": self.active_capital,
            "saved_profits": self.saved_profits,
            "unresolved_accounting_trades": self._unresolved_history_count(),
        }

    def can_enter(self) -> tuple[bool, str]:
        self.reconcile()
        with self.lock:
            if not self.reconciled:
                return False, "risk history reconciliation required"
            unresolved = self._unresolved_history_count()
            if unresolved:
                return (
                    False,
                    f"{unresolved} closed trade(s) have provisional P&L; resolve funding before new entries",
                )
            if self.emergency_stop:
                return False, "emergency stop active"
            if (
                not self.config.get("paper_trading", True)
                and not self.config.get("live_trading_enabled", False)
            ):
                return False, "live trading is disabled"
            now = _utc_now()
            if self.paused_until and now < self.paused_until:
                return False, "three-loss pause active"
            limit = (
                float(self.config["starting_active_capital"])
                * float(self.config.get("daily_loss_limit_pct", 0.0))
                / 100.0
            )
            if self.daily_realized_pnl <= -limit:
                return False, "DAILY LOSS LIMIT REACHED"
            if self.active_capital < 1.0:
                return False, "insufficient capital"
            return True, ""

    def record_closed_trade(
        self,
        net_pnl: float,
        *,
        event_id: str | None = None,
        history_rowid: int | None = None,
        closed_at: str | None = None,
    ) -> None:
        closed_at = closed_at or _utc_now().isoformat()
        _parse_timestamp(closed_at)
        event_id = event_id or (
            f"history:{history_rowid}" if history_rowid is not None else str(uuid.uuid4())
        )
        with self.lock:
            try:
                self.connection.execute("BEGIN IMMEDIATE")
                existing = self.connection.execute(
                    "SELECT event_id FROM risk_events WHERE event_id=? "
                    "OR (? IS NOT NULL AND history_rowid=?) LIMIT 1",
                    (event_id, history_rowid, history_rowid),
                ).fetchone()
                if not existing:
                    self.connection.execute(
                        "INSERT INTO risk_events "
                        "(event_id, history_rowid, closed_at, net_pnl, capital_applied) "
                        "VALUES (?, ?, ?, ?, 0)",
                        (event_id, history_rowid, closed_at, float(net_pnl)),
                    )
                    self._apply_pnl_to_capital_locked(float(net_pnl))
                    self.connection.execute(
                        "UPDATE risk_events SET capital_applied=1 WHERE event_id=?",
                        (event_id,),
                    )
                row = self.connection.execute(
                    "SELECT last_processed_trade_rowid FROM risk_state WHERE id=1"
                ).fetchone()
                last_rowid = int(row[0]) if row else 0
                if history_rowid is not None:
                    last_rowid = max(last_rowid, int(history_rowid))
                self._write_risk_state_locked(
                    reconciled=self.reconciled,
                    last_processed_trade_rowid=last_rowid,
                )
                self.connection.commit()
                self._refresh_attributes()
            except sqlite3.Error:
                self.connection.rollback()
                self.reconciled = False
                self.recovery_error = "failed to persist closed-trade risk state"
                raise

    def record_provisional_closed_trade(
        self,
        known_trading_pnl: float,
        *,
        event_id: str,
        history_rowid: int,
        closed_at: str | None = None,
    ) -> None:
        """Apply known losses only; provisional wins never increase capital or reset losses."""
        closed_at = closed_at or _utc_now().isoformat()
        _parse_timestamp(closed_at)
        conservative_pnl = min(float(known_trading_pnl), 0.0)
        with self.lock:
            try:
                self.connection.execute("BEGIN IMMEDIATE")
                existing = self.connection.execute(
                    "SELECT event_id FROM risk_events WHERE event_id=? "
                    "OR history_rowid=? LIMIT 1",
                    (event_id, history_rowid),
                ).fetchone()
                if not existing:
                    self.connection.execute(
                        "INSERT INTO risk_events "
                        "(event_id, history_rowid, closed_at, net_pnl, "
                        "capital_applied, provisional) VALUES (?, ?, ?, ?, 0, 1)",
                        (
                            event_id,
                            int(history_rowid),
                            closed_at,
                            conservative_pnl,
                        ),
                    )
                    self._apply_provisional_pnl_to_capital_locked(
                        conservative_pnl
                    )
                    self.connection.execute(
                        "UPDATE risk_events SET capital_applied=1 "
                        "WHERE event_id=?",
                        (event_id,),
                    )
                state = self.connection.execute(
                    "SELECT last_processed_trade_rowid FROM risk_state WHERE id=1"
                ).fetchone()
                last_rowid = max(
                    int(state[0]) if state else 0,
                    int(history_rowid),
                )
                self._write_risk_state_locked(
                    reconciled=self.reconciled,
                    last_processed_trade_rowid=last_rowid,
                )
                self.connection.commit()
                self._refresh_attributes()
            except sqlite3.Error:
                self.connection.rollback()
                self.reconciled = False
                self.recovery_error = "failed to persist provisional closed-trade risk state"
                raise

    def reconcile_provisional_trade(
        self,
        event_id: str,
        history_rowid: int,
        final_net_pnl: float,
        *,
        closed_at: str,
    ) -> bool:
        """Replace a provisional risk event with one final net-P&L event once."""
        with self.lock:
            try:
                self.connection.execute("BEGIN IMMEDIATE")
                event = self.connection.execute(
                    "SELECT net_pnl,provisional FROM risk_events "
                    "WHERE event_id=? OR history_rowid=? LIMIT 1",
                    (event_id, history_rowid),
                ).fetchone()
                if not event:
                    existing = False
                    old_effect = 0.0
                    old_provisional = True
                else:
                    existing = True
                    old_effect = float(event[0])
                    old_provisional = bool(event[1])
                if existing and not old_provisional:
                    self.connection.rollback()
                    return False
                final_net_pnl = float(final_net_pnl)
                if existing:
                    delta = final_net_pnl - old_effect
                    if abs(delta) > 1e-12:
                        self._apply_pnl_to_capital_locked(delta)
                    self.connection.execute(
                        "UPDATE risk_events SET net_pnl=?,closed_at=?,"
                        "capital_applied=1,provisional=0 "
                        "WHERE event_id=? OR history_rowid=?",
                        (final_net_pnl, closed_at, event_id, history_rowid),
                    )
                else:
                    self.connection.execute(
                        "INSERT INTO risk_events "
                        "(event_id,history_rowid,closed_at,net_pnl,"
                        "capital_applied,provisional) VALUES (?,?,?,?,1,0)",
                        (event_id, history_rowid, closed_at, final_net_pnl),
                    )
                    self._apply_pnl_to_capital_locked(final_net_pnl)
                self._write_risk_state_locked(
                    reconciled=True,
                    last_processed_trade_rowid=max(
                        int(history_rowid),
                        int(
                            self.connection.execute(
                                "SELECT last_processed_trade_rowid "
                                "FROM risk_state WHERE id=1"
                            ).fetchone()[0]
                            if self.connection.execute(
                                "SELECT 1 FROM risk_state WHERE id=1"
                            ).fetchone()
                            else 0
                        ),
                    ),
                )
                self.connection.commit()
                self._refresh_attributes()
                return True
            except (sqlite3.Error, ValueError, TypeError) as exc:
                self.connection.rollback()
                self.reconciled = False
                self.recovery_error = str(exc)
                raise
