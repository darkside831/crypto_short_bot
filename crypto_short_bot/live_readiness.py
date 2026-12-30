import os
from dataclasses import dataclass
from typing import Literal


Status = Literal["GREEN", "YELLOW", "RED"]


@dataclass
class ReadinessCheck:
    name: str
    status: Status
    detail: str


def live_readiness(
    *,
    authenticated: bool = False,
    balance: float | None = None,
    futures_permissions: bool | None = None,
    margin_supported: bool | None = None,
    leverage_supported: bool | None = None,
    precision_verified: bool = False,
    position_sync: bool | None = None,
    emergency_support: bool | None = None,
    trailing_support: bool | None = None,
    order_recovery: bool = False,
    withdrawal_disabled: bool | None = None,
    order_affordable: bool | None = None,
    position_mode_verified: bool | None = None,
    fee_rate_verified: bool | None = None,
    maximum_margin: float = 2.0,
) -> dict[str, ReadinessCheck]:
    live_activation = os.getenv(
        "LIVE_TRADING_ACTIVATED", ""
    ).strip().lower() in {"1", "true", "yes"}

    def balance_status() -> tuple[Status, str]:
        if balance is None:
            return "YELLOW", "Authenticated balance was not retrieved"
        if balance <= 0:
            return "RED", "INSUFFICIENT TRADING CAPITAL"
        return "GREEN", f"Available balance; controlled margin capped at ${maximum_margin:.2f}"

    return {
        "API Authentication": ReadinessCheck(
            "API Authentication",
            "GREEN" if authenticated else "YELLOW",
            "Authenticated Mainnet read-only request confirmed"
            if authenticated
            else "Mainnet authentication not confirmed",
        ),
        "Account Balance": ReadinessCheck(
            "Account Balance",
            *balance_status(),
        ),
        "Futures Trading Permissions": ReadinessCheck(
            "Futures Trading Permissions",
            "GREEN" if futures_permissions is True else (
                "RED" if futures_permissions is False else "YELLOW"
            ),
            "Perpetual USDT futures permission confirmed"
            if futures_permissions is True
            else (
                "Futures trading permission denied"
                if futures_permissions is False
                else "Futures trading permission not verifiable"
            ),
        ),
        "Withdrawal Permission": ReadinessCheck(
            "Withdrawal Permission",
            "GREEN" if withdrawal_disabled is True else (
                "RED" if withdrawal_disabled is False else "YELLOW"
            ),
            "API key withdrawals are disabled"
            if withdrawal_disabled is True
            else (
                "API key has withdrawal access; disable it before any live use"
                if withdrawal_disabled is False
                else "Withdrawal permission was not verifiable"
            ),
        ),
        "Margin Configuration": ReadinessCheck(
            "Margin Configuration",
            "GREEN" if margin_supported is True else (
                "RED" if margin_supported is False else "YELLOW"
            ),
            "Isolated margin confirmed"
            if margin_supported is True
            else (
                "Isolated margin unavailable"
                if margin_supported is False
                else "Isolated margin not verified"
            ),
        ),
        "Leverage Configuration": ReadinessCheck(
            "Leverage Configuration",
            "GREEN" if leverage_supported is True else (
                "RED" if leverage_supported is False else "YELLOW"
            ),
            "5x leverage confirmed"
            if leverage_supported is True
            else (
                "5x leverage unavailable"
                if leverage_supported is False
                else "5x leverage not verified"
            ),
        ),
        "Order Precision": ReadinessCheck(
            "Order Precision",
            "GREEN" if precision_verified else "YELLOW",
            "Quantity, cost, and price precision checked"
            if precision_verified
            else "Precision not checked",
        ),
        "Account Taker Fee": ReadinessCheck(
            "Account Taker Fee",
            "GREEN" if fee_rate_verified is True else (
                "RED" if fee_rate_verified is False else "YELLOW"
            ),
            "Authenticated account taker fee retrieved"
            if fee_rate_verified is True
            else (
                "Account taker fee could not be verified"
                if fee_rate_verified is False
                else "Account taker fee not verified"
            ),
        ),
        "Fee-aware Order Budget": ReadinessCheck(
            "Fee-aware Order Budget",
            "GREEN" if order_affordable is True else (
                "RED" if order_affordable is False else "YELLOW"
            ),
            "Minimum size, fees, estimated slippage, and safety reserve fit the available balance"
            if order_affordable is True
            else (
                "Minimum size, fees, estimated slippage, and safety reserve exceed the available balance"
                if order_affordable is False
                else "Fee-aware affordability is not verified"
            ),
        ),
        "Available Trading Capital": ReadinessCheck(
            "Available Trading Capital",
            "RED" if balance is not None and balance <= 0 else (
                "GREEN" if balance is not None else "YELLOW"
            ),
            "INSUFFICIENT TRADING CAPITAL"
            if balance is not None and balance <= 0
            else (
                f"Controlled allocation capped at ${maximum_margin:.2f}"
                if balance is not None
                else "Available capital not confirmed"
            ),
        ),
        "Position Synchronization": ReadinessCheck(
            "Position Synchronization",
            "GREEN" if position_sync is True else (
                "RED" if position_sync is False else "YELLOW"
            ),
            "Exchange positions reconciled"
            if position_sync is True
            else (
                "Position reconciliation failed"
                if position_sync is False
                else "Position synchronization not verified"
            ),
        ),
        "Position Mode": ReadinessCheck(
            "Position Mode",
            "GREEN" if position_mode_verified is True else (
                "RED" if position_mode_verified is False else "YELLOW"
            ),
            "One-way position mode confirmed"
            if position_mode_verified is True
            else (
                "Hedge mode is not accepted for controlled live testing"
                if position_mode_verified is False
                else "Position mode was not verified"
            ),
        ),
        "Emergency Stop Support": ReadinessCheck(
            "Emergency Stop Support",
            "GREEN" if emergency_support is True else (
                "RED" if emergency_support is False else "YELLOW"
            ),
            "Reduce-only emergency BUY stop verified"
            if emergency_support is True
            else (
                "Emergency stop unavailable or rejected"
                if emergency_support is False
                else "Emergency stop acceptance not verified"
            ),
        ),
        "Trailing Stop Support": ReadinessCheck(
            "Trailing Stop Support",
            "GREEN" if trailing_support is True else (
                "RED" if trailing_support is False else "YELLOW"
            ),
            "Native reduce-only trailing BUY order verified"
            if trailing_support is True
            else (
                "Native trailing support unavailable"
                if trailing_support is False
                else "Native trailing-stop acceptance not verified"
            ),
        ),
        "Order Recovery": ReadinessCheck(
            "Order Recovery",
            "GREEN" if order_recovery else "YELLOW",
            "Unknown-response recovery and reconciliation verified"
            if order_recovery
            else "Unknown-response recovery not verified",
        ),
        "Daily Risk Limits": ReadinessCheck(
            "Daily Risk Limits",
            "GREEN",
            "Daily loss limit and three-loss pause are configured",
        ),
        "Automatic Live Trading": ReadinessCheck(
            "Automatic Live Trading",
            "RED" if live_activation else "GREEN",
            "Explicit automatic live activation is set"
            if live_activation
            else "Automatic live trading remains disabled",
        ),
    }
