from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from .history import TradeHistory
from .risk import RiskManager


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def reconcile_pending_funding(
    database_paths: Iterable[Path],
    exchange,
    *,
    minimum_retry_seconds: float = 300.0,
    max_attempts: int = 12,
    config: dict | None = None,
) -> list[dict]:
    """Retry genuine public funding history and finalize trades idempotently."""
    results: list[dict] = []
    for path in database_paths:
        if not Path(path).exists():
            continue
        history = TradeHistory(path)
        risk = None
        try:
            for trade in history.provisional_funding_trades():
                trade_id = str(trade["trade_id"])
                state = history.funding_reconciliation_state(trade_id)
                if state and state["finalized_at"]:
                    results.append({
                        "portfolio": str(path),
                        "trade_id": trade_id,
                        "status": "VERIFIED",
                        "reason": "already finalized",
                    })
                    continue
                attempt_count = int(state["attempt_count"]) if state else 0
                if attempt_count >= max_attempts:
                    history.record_funding_attempt(
                        trade_id,
                        status="MISSING_DATA",
                        reason="retry limit reached; genuine funding history remains unavailable",
                    )
                    results.append({
                        "portfolio": str(path),
                        "trade_id": trade_id,
                        "status": "MISSING_DATA",
                        "reason": "retry limit reached",
                    })
                    continue
                if state and state["last_attempt_at"]:
                    try:
                        last = datetime.fromisoformat(
                            str(state["last_attempt_at"]).replace("Z", "+00:00")
                        )
                        if last.tzinfo is None:
                            last = last.replace(tzinfo=timezone.utc)
                        required = minimum_retry_seconds * (2 ** min(attempt_count - 1, 4))
                        if (_utc_now() - last).total_seconds() < required:
                            results.append({
                                "portfolio": str(path),
                                "trade_id": trade_id,
                                "status": "PROVISIONAL",
                                "reason": "retry backoff active",
                            })
                            continue
                    except (TypeError, ValueError):
                        pass
                try:
                    result = exchange.estimate_paper_funding(
                        trade["symbol"],
                        trade["entry_at"],
                        trade["closed_at"],
                        float(trade["position_size"] or 0.0)
                        * float(trade["entry"] or 0.0),
                    )
                    funding_status = str(result.get("status") or "UNAVAILABLE")
                    funding_amount = result.get("amount")
                    coverage = result.get("coverage") or {}
                    if funding_amount is not None:
                        finalized = history.finalize_funding(
                            trade_id,
                            funding_amount=float(funding_amount),
                            funding_status=funding_status,
                            funding_source=str(result.get("source") or "unknown"),
                            settlement_count=coverage.get("settlement_count"),
                            missing_count=coverage.get("missing_count"),
                        )
                        if finalized:
                            if risk is None:
                                portfolio_config = dict(config or {})
                                portfolio_config.setdefault(
                                    "starting_active_capital", 8.0
                                )
                                portfolio_config.setdefault(
                                    "maximum_active_capital", 10.0
                                )
                                portfolio_config.setdefault(
                                    "daily_loss_limit_pct", 10.0
                                )
                                portfolio_config.setdefault(
                                    "losing_streak_pause_seconds", 1800
                                )
                                portfolio_config.setdefault("paper_trading", True)
                                portfolio_config.setdefault(
                                    "live_trading_enabled", False
                                )
                                risk = RiskManager(
                                    portfolio_config,
                                    path,
                                )
                            if not finalized.get("already_final"):
                                risk.reconcile_provisional_trade(
                                    trade_id,
                                    int(finalized["rowid"]),
                                    float(finalized["net_pnl"]),
                                    closed_at=str(trade["closed_at"]),
                                )
                            history.record_funding_attempt(
                                trade_id,
                                status="VERIFIED",
                                reason=f"reconciled with {funding_status}",
                                finalized=True,
                            )
                            results.append({
                                "portfolio": str(path),
                                "trade_id": trade_id,
                                "status": "VERIFIED",
                                "reason": "funding amount recovered",
                            })
                    else:
                        reason = str(result.get("source") or funding_status)
                        history.record_funding_attempt(
                            trade_id,
                            status=funding_status,
                            reason=reason,
                        )
                        results.append({
                            "portfolio": str(path),
                            "trade_id": trade_id,
                            "status": funding_status,
                            "reason": reason,
                        })
                except Exception as exc:
                    history.record_funding_attempt(
                        trade_id,
                        status="ERROR",
                        reason="funding reconciliation API failure",
                        error=f"{type(exc).__name__}: {exc}",
                    )
                    results.append({
                        "portfolio": str(path),
                        "trade_id": trade_id,
                        "status": "ERROR",
                        "reason": f"{type(exc).__name__}: {exc}",
                    })
        finally:
            history.connection.close()
            if risk is not None:
                risk.connection.close()
    return results
