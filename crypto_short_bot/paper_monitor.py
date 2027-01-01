import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable

from .paper_broker import PaperBroker
from .risk import RiskManager
from .runtime_state import RuntimeState
from .trailing_stop import calculate_realized_net_pnl
from .history import TradeHistory
from .exchange import MarketSymbolUnavailable


def estimate_paper_costs(
    *,
    size: float,
    entry_price: float,
    exit_price: float,
    margin: float,
    leverage: float,
    fee_rate: float,
    slippage_bps: float,
    funding_paid: float | None,
) -> dict:
    if min(size, entry_price, exit_price, margin, leverage) <= 0:
        raise ValueError("paper position values must be positive")
    if fee_rate < 0 or slippage_bps < 0:
        raise ValueError("fee and slippage assumptions cannot be negative")
    entry_notional = size * entry_price
    exit_notional = size * exit_price
    entry_fee = entry_notional * fee_rate
    exit_fee = exit_notional * fee_rate
    slippage = (entry_notional + exit_notional) * slippage_bps / 10_000.0
    gross_pnl = size * (entry_price - exit_price)
    funding_complete = funding_paid is not None
    estimated_funding = float(funding_paid) if funding_complete else None
    net_pnl = (
        gross_pnl - entry_fee - exit_fee - slippage - estimated_funding
        if funding_complete
        else None
    )
    return {
        "gross_pnl": gross_pnl,
        "entry_fee": entry_fee,
        "exit_fee": exit_fee,
        "slippage": slippage,
        "funding": funding_paid,
        "estimated_expenses": (
            entry_fee + exit_fee + slippage + estimated_funding
            if funding_complete
            else None
        ),
        "net_pnl": net_pnl,
        "gross_roi_pct": gross_pnl / margin * 100.0,
        "net_roi_pct": (
            net_pnl / margin * 100.0
            if net_pnl is not None
            else None
        ),
        "funding_complete": funding_paid is not None,
    }


class PaperPositionMonitor:
    def __init__(
        self,
        config: dict,
        exchange,
        broker: PaperBroker,
        history: TradeHistory,
        risk: RiskManager,
        runtime: RuntimeState,
        operation_lock: Any = None,
        stop_event: threading.Event | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.config = config
        self.exchange = exchange
        self.broker = broker
        self.history = history
        self.risk = risk
        self.runtime = runtime
        self.operation_lock = operation_lock or threading.RLock()
        self.stop_event = stop_event or threading.Event()
        self.shutdown_when_flat = threading.Event()
        self.sleep = sleep
        self.interval = max(
            0.5,
            float(config.get("position_monitor_interval_seconds", 2)),
        )

    def _ticker_price(self, symbol: str) -> float:
        ticker = self.exchange.fetch_ticker(symbol)
        price = ticker.get("last")
        if price is None or float(price) <= 0:
            raise RuntimeError(f"No valid observed price for {symbol}")
        return float(price)

    def _fee_rate(self, symbol: str) -> tuple[float, str]:
        market = self.exchange.exchange.market(symbol)
        rate = market.get("taker") if market else None
        if rate is not None and float(rate) >= 0:
            return float(rate), "public exchange market taker-rate estimate"
        fallback = float(self.config.get("paper_taker_fee_rate", 0.0005))
        return fallback, "configured taker-fee assumption"

    def _funding_estimate(
        self,
        position: dict,
        exit_at: str,
        exit_price: float,
    ) -> dict:
        method = getattr(self.exchange, "estimate_paper_funding", None)
        if not callable(method):
            return {"amount": None, "source": "unavailable: funding estimator missing"}
        return method(
            position["symbol"],
            position.get("entry_at"),
            exit_at,
            float(position["size"]) * float(position["entry_price"]),
        )

    def _finish_pending_exit(
        self,
        position: dict,
        exit_reason: str,
        stop_trigger_price: float | None,
    ) -> bool:
        trade_id = position["position_id"]
        if self.history.has_trade_id(trade_id):
            with self.operation_lock:
                self.risk.reconcile()
                self.broker.close_position(trade_id)
            return True

        delay = max(0.0, float(self.config.get("paper_execution_delay_seconds", 1.0)))
        if delay:
            self.sleep(delay)
        observed_exit_price = self._ticker_price(position["symbol"])
        closed_position, _, _ = self.broker.update_with_decision(
            observed_exit_price,
            float(self.config["trailing_activation_gross_roi_pct"]),
            float(self.config["trailing_distance_pct"]),
        )
        if closed_position is None:
            return False
        closed_at = datetime.now(timezone.utc).isoformat()
        fee_rate, fee_source = self._fee_rate(position["symbol"])
        entry_fee_rate = (
            float(position["entry_fee_rate"])
            if position.get("entry_fee_rate") is not None
            else fee_rate
        )
        slippage_bps = (
            float(position["entry_slippage_bps"])
            if position.get("entry_slippage_bps") is not None
            else float(self.config.get("paper_slippage_bps", 5.0))
        )
        funding = self._funding_estimate(
            closed_position,
            closed_at,
            observed_exit_price,
        )
        costs = estimate_paper_costs(
            size=float(closed_position["size"]),
            entry_price=float(closed_position["entry_price"]),
            exit_price=observed_exit_price,
            margin=float(closed_position["margin"]),
            leverage=float(closed_position["leverage"]),
            fee_rate=(entry_fee_rate + fee_rate) / 2.0,
            slippage_bps=slippage_bps,
            funding_paid=funding.get("amount"),
        )
        # Recompute entry and exit fees separately when the entry fee tier was stored.
        entry_notional = (
            float(closed_position["size"]) * float(closed_position["entry_price"])
        )
        exit_notional = float(closed_position["size"]) * observed_exit_price
        entry_fee = entry_notional * entry_fee_rate
        exit_fee = exit_notional * fee_rate
        costs["entry_fee"] = entry_fee
        costs["exit_fee"] = exit_fee
        costs["known_trading_pnl"] = (
            costs["gross_pnl"] - entry_fee - exit_fee - costs["slippage"]
        )
        costs["net_pnl"] = (
            costs["known_trading_pnl"] - float(funding["amount"])
            if funding.get("amount") is not None
            else None
        )
        costs["net_roi_pct"] = (
            costs["net_pnl"] / float(closed_position["margin"]) * 100.0
            if costs["net_pnl"] is not None
            else None
        )
        if costs["estimated_expenses"] is not None:
            costs["estimated_expenses"] = (
                entry_fee
                + exit_fee
                + costs["slippage"]
                + float(funding["amount"])
            )

        expense_source = (
            f"{fee_source}; configured slippage estimate "
            f"{slippage_bps:g} bps per side"
        )
        if position.get("entry_at") is None:
            expense_source += "; legacy entry cost estimated at close"
        with self.operation_lock:
            if self.history.has_trade_id(trade_id):
                self.risk.reconcile()
                self.broker.close_position(trade_id)
                return True
            history_rowid = self.history.record(
                closed_position["symbol"],
                costs["net_pnl"],
                float(closed_position["entry_price"]),
                observed_exit_price,
                fees=entry_fee + exit_fee,
                funding=funding.get("amount"),
                slippage=costs["slippage"],
                trade_id=trade_id,
                closed_at=closed_at,
                entry_at=closed_position.get("entry_at"),
                entry_score=closed_position.get("entry_score"),
                entry_signals=closed_position.get("entry_signals"),
                position_size=float(closed_position["size"]),
                leverage=float(closed_position["leverage"]),
                exit_reason=exit_reason,
                stop_triggered_at=closed_position.get("stop_triggered_at"),
                stop_trigger_price=stop_trigger_price,
                observed_exit_price=observed_exit_price,
                max_favorable_excursion=float(
                    closed_position["max_favorable_excursion"] or 0.0
                ),
                max_adverse_excursion=float(
                    closed_position["max_adverse_excursion"] or 0.0
                ),
                gross_pnl=costs["gross_pnl"],
                estimated_entry_fee=entry_fee,
                estimated_exit_fee=exit_fee,
                estimated_slippage=costs["slippage"],
                estimated_funding=funding.get("amount"),
                estimated_expenses=costs["estimated_expenses"],
                gross_roi_pct=costs["gross_roi_pct"],
                net_roi_pct=costs["net_roi_pct"],
                expense_source=expense_source,
                funding_source=funding.get("source"),
                funding_status=funding.get("status"),
                funding_settlement_count=(
                    funding.get("coverage", {}).get("settlement_count")
                ),
                funding_missing_settlement_count=(
                    funding.get("coverage", {}).get("missing_count")
                ),
                known_trading_pnl=costs["known_trading_pnl"],
                funding_adjustment=funding.get("amount"),
                accounting_status=(
                    "FINAL_NET"
                    if costs["net_pnl"] is not None
                    else "PROVISIONAL_FUNDING_UNKNOWN"
                ),
            )
            if costs["net_pnl"] is not None:
                self.risk.record_closed_trade(
                    costs["net_pnl"],
                    event_id=trade_id,
                    history_rowid=history_rowid,
                    closed_at=closed_at,
                )
            else:
                self.risk.record_provisional_closed_trade(
                    costs["known_trading_pnl"],
                    event_id=trade_id,
                    history_rowid=history_rowid,
                    closed_at=closed_at,
                )
            self.broker.close_position(trade_id)
        funding_note = (
            f"Funding estimate {funding['amount']:.8f} USDT."
            if funding.get("amount") is not None
            else f"Funding estimate unavailable: {funding.get('source', 'unknown')}."
        )
        net_note = (
            "net P/L unknown until funding coverage is complete"
            if costs["net_pnl"] is None
            else f"estimated net P/L {costs['net_pnl']:.6f}"
        )
        self.runtime.update_status(
            "running",
            "paper",
            (
                f"{exit_reason} triggered at {stop_trigger_price}; observed exit "
                f"{observed_exit_price}; {net_note}. {funding_note}"
            ),
            "",
        )
        return True

    def monitor_once(self) -> bool:
        position = self.broker.get_position()
        if not position:
            return False
        observed_price = self._ticker_price(position["symbol"])
        updated, reason, trigger_price = self.broker.update_with_decision(
            observed_price,
            float(self.config["trailing_activation_gross_roi_pct"]),
            float(self.config["trailing_distance_pct"]),
        )
        if not updated:
            return False
        if not reason:
            self.runtime.update_status(
                "running",
                "paper",
                (
                    f"Monitoring {updated['symbol']} at {observed_price}; "
                    f"gross ROI {self.broker.gross_roi_pct():.2f}%"
                ),
                "",
            )
            return False
        self.runtime.update_status(
            "running",
            "paper",
            (
                f"{reason} triggered at {trigger_price}; awaiting delayed observed "
                "market price for paper close"
            ),
            "",
        )
        return self._finish_pending_exit(updated, reason, trigger_price)

    def reconcile_unavailable_position(self, error: Exception) -> bool:
        with self.operation_lock:
            position = self.broker.get_position()
            if not position:
                return False
            trade_id = position["position_id"]
            if self.history.has_trade_id(trade_id):
                self.broker.close_position(trade_id)
            else:
                self.broker.reconcile_unavailable_position(
                    trade_id,
                    f"{type(error).__name__}: {error}",
                )
        safe_error = f"{type(error).__name__}: {error}"
        self.runtime.log_execution_error(
            f"Paper position reconciled with unknown P&L: {safe_error}"
        )
        self.runtime.update_status(
            "running",
            "paper",
            "Unavailable-market paper position closed at its last saved mark; "
            "realized P&L remains unknown",
            safe_error,
        )
        return True

    def _report_monitor_error(self, error: Exception) -> None:
        message = f"Paper position monitor: {type(error).__name__}: {error}"
        try:
            self.runtime.log_execution_error(message)
        except Exception as logging_error:
            print(
                f"Unable to log paper monitor error: "
                f"{type(logging_error).__name__}: {logging_error}; {message}",
                flush=True,
            )
        try:
            self.runtime.update_status(
                "running",
                "paper",
                "Paper position monitoring is retrying after an error",
                message,
            )
        except Exception as status_error:
            print(
                f"Unable to persist paper monitor status: "
                f"{type(status_error).__name__}: {status_error}",
                flush=True,
            )

    def run(self) -> None:
        while not self.stop_event.is_set():
            try:
                position = self.broker.get_position()
                if (
                    self.shutdown_when_flat.is_set()
                    and not position
                ) or (
                    self.runtime.get_status() == "stopped"
                    and not position
                ):
                    return
                if position:
                    try:
                        self.monitor_once()
                    except MarketSymbolUnavailable as exc:
                        self.reconcile_unavailable_position(exc)
                    except Exception as exc:
                        self._report_monitor_error(exc)
                if (
                    self.shutdown_when_flat.is_set()
                    and not self.broker.get_position()
                ) or (
                    self.runtime.get_status() == "stopped"
                    and not self.broker.get_position()
                ):
                    return
            except Exception as exc:
                self._report_monitor_error(exc)
            self.stop_event.wait(self.interval)

    def request_shutdown_when_flat(self) -> None:
        self.shutdown_when_flat.set()
