from dataclasses import dataclass
from pathlib import Path

from .storage import connect_database, data_path
import sqlite3
import hashlib


@dataclass
class ControlledLiveState:
    authorization_token: str
    opening_used: bool = False
    position_closed: bool = False
    disabled: bool = True


class ControlledLiveTest:
    def __init__(self, path: str | Path | None = None):
        path = path or data_path("crypto_short_bot.db")
        self.connection = connect_database(path, check_same_thread=False)
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS controlled_live_test "
            "(id INTEGER PRIMARY KEY CHECK (id = 1), authorization_token TEXT, "
            "opening_used INTEGER NOT NULL DEFAULT 0, position_closed INTEGER "
            "NOT NULL DEFAULT 0, disabled INTEGER NOT NULL DEFAULT 1)"
        )
        self.connection.commit()

    def authorize(self, authorization_token: str) -> ControlledLiveState:
        token = authorization_token.strip()
        if not token:
            raise RuntimeError("Controlled live test requires a deliberate authorization token")
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        state = ControlledLiveState(token_hash, False, False, False)
        self.connection.execute(
            "INSERT OR REPLACE INTO controlled_live_test "
            "(id, authorization_token, opening_used, position_closed, disabled) "
            "VALUES (1, ?, 0, 0, 0)",
            (token_hash,),
        )
        self.connection.commit()
        return state

    def get_state(self) -> ControlledLiveState | None:
        row = self.connection.execute(
            "SELECT authorization_token, opening_used, position_closed, disabled "
            "FROM controlled_live_test WHERE id=1"
        ).fetchone()
        if not row:
            return None
        return ControlledLiveState(row[0], bool(row[1]), bool(row[2]), bool(row[3]))

    def can_open(
        self,
        authorization_token: str,
        available_balance: float,
        *,
        position_sync_verified: bool = False,
        emergency_stop_supported: bool = False,
        trailing_stop_supported: bool = False,
        margin_mode_verified: bool = False,
        leverage_verified: bool = False,
        order_precision_verified: bool = False,
        futures_permissions_verified: bool = False,
        withdrawal_disabled: bool = False,
        position_mode_verified: bool = False,
        fee_rate_verified: bool = False,
        order_affordable: bool = False,
        order_recovery_verified: bool = False,
        allocated_margin: float | None = None,
        max_margin: float = 2.0,
    ) -> tuple[bool, str]:
        authorized, reason = self.validate_authorization(authorization_token)
        if not authorized:
            return False, reason
        state = self.get_state()
        if not state or state.disabled:
            return False, "Controlled live test is disabled"
        if state.opening_used:
            return False, "The one manually authorized opening trade was already used"
        if available_balance <= 0:
            return False, "INSUFFICIENT TRADING CAPITAL"
        if not position_sync_verified:
            return False, "Position synchronization not verified"
        if not emergency_stop_supported:
            return False, "Protective stop support not exchange-verified"
        if not trailing_stop_supported:
            return False, "Native trailing stop support not exchange-verified"
        if not futures_permissions_verified:
            return False, "Futures trading permission not exchange-verified"
        if not withdrawal_disabled:
            return False, "API-key withdrawals are not verified disabled"
        if not position_mode_verified:
            return False, "One-way position mode not exchange-verified"
        if not fee_rate_verified:
            return False, "Account taker fee could not be verified"
        if not margin_mode_verified:
            return False, "Isolated margin not exchange-verified"
        if not leverage_verified:
            return False, "5x leverage not exchange-verified"
        if not order_precision_verified:
            return False, "Order precision not exchange-verified"
        if not order_affordable:
            return False, "Minimum order, fees, slippage, and safety reserve exceed the available budget"
        if not order_recovery_verified:
            return False, "Unknown order-response recovery is not verified"
        if allocated_margin is None or allocated_margin <= 0 or allocated_margin > max_margin:
            return False, f"Allocated margin must be positive and no more than ${max_margin:.2f}"
        return True, ""

    def validate_authorization(self, authorization_token: str) -> tuple[bool, str]:
        state = self.get_state()
        if not state or state.disabled:
            return False, "Controlled live test is disabled"
        supplied_hash = hashlib.sha256(
            authorization_token.strip().encode("utf-8")
        ).hexdigest()
        if supplied_hash != state.authorization_token:
            return False, "Authorization token mismatch"
        if state.opening_used:
            return False, "The one manually authorized opening trade was already used"
        return True, ""

    def mark_opening_used(self) -> None:
        self.connection.execute(
            "UPDATE controlled_live_test SET opening_used=1 WHERE id=1"
        )
        self.connection.commit()

    def mark_finished(self) -> None:
        self.connection.execute(
            "UPDATE controlled_live_test "
            "SET position_closed=1, disabled=1 WHERE id=1"
        )
        self.connection.commit()
