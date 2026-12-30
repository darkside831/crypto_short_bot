import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


_TOLERANCE = 1e-8


def _read_only_connection(path: str | Path) -> sqlite3.Connection:
    database_uri = f"{Path(path).resolve().as_uri()}?mode=ro"
    connection = sqlite3.connect(database_uri, uri=True, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only=ON")
    connection.execute("BEGIN")
    return connection


def _table_columns(connection: sqlite3.Connection, table: str) -> set[str]:
    exists = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table,),
    ).fetchone()
    if not exists:
        return set()
    return {
        str(row["name"])
        for row in connection.execute(f"PRAGMA table_info({table})")
    }


def _number(row: sqlite3.Row, name: str) -> float | None:
    value = row[name]
    return float(value) if value is not None else None


def reconcile_paper_account(
    database_path: str | Path,
    *,
    starting_capital: float,
    maximum_active_capital: float,
    starting_saved_profits: float = 0.0,
    dashboard_balance: float | None = None,
) -> dict[str, Any]:
    """Reconstruct the original paper account without modifying its SQLite records."""
    with _read_only_connection(database_path) as connection:
        trade_columns = _table_columns(connection, "trades")
        capital_columns = _table_columns(connection, "capital_state")
        risk_event_columns = _table_columns(connection, "risk_events")
        position_columns = _table_columns(connection, "paper_position")

        trade_fields = (
            "closed_at", "symbol", "net_pnl", "entry", "exit", "trade_id",
            "gross_pnl", "estimated_entry_fee", "estimated_exit_fee",
            "estimated_slippage", "estimated_funding", "estimated_expenses",
            "expense_source", "funding_source", "funding_status",
            "funding_settlement_count", "funding_missing_settlement_count",
            "known_trading_pnl", "funding_adjustment", "accounting_status",
        )
        selected = [
            f'"{field}"' if field in trade_columns else f'NULL AS "{field}"'
            for field in trade_fields
        ]
        trades = (
            connection.execute(
                f"SELECT rowid AS accounting_rowid, {', '.join(selected)} "
                "FROM trades ORDER BY rowid"
            ).fetchall()
            if trade_columns
            else []
        )

        recorded_active = None
        recorded_saved = None
        if {"active_capital", "saved_profits"} <= capital_columns:
            capital = connection.execute(
                "SELECT active_capital, saved_profits "
                "FROM capital_state WHERE id=1"
            ).fetchone()
            if capital:
                recorded_active = float(capital["active_capital"])
                recorded_saved = float(capital["saved_profits"])

        risk_rows = []
        if {"history_rowid", "event_id", "capital_applied"} <= risk_event_columns:
            risk_rows = connection.execute(
                "SELECT history_rowid, event_id, capital_applied FROM risk_events"
            ).fetchall()

        position_fields = (
            "symbol", "entry_price", "current_price", "size", "margin",
            "leverage", "entry_at",
        )
        selected_position = [
            f'"{field}"' if field in position_columns else f'NULL AS "{field}"'
            for field in position_fields
        ]
        positions = (
            connection.execute(
                f"SELECT {', '.join(selected_position)} FROM paper_position"
            ).fetchall()
            if position_columns
            else []
        )

    active = float(starting_capital)
    saved = float(starting_saved_profits)
    total_net = 0.0
    gross_known = 0.0
    gross_known_count = 0
    estimated_entry_fees = 0.0
    estimated_exit_fees = 0.0
    estimated_slippage = 0.0
    estimated_funding = 0.0
    provisional_known_trading_pnl = 0.0
    provisional_losses_applied = 0.0
    provisional_trade_count = 0
    fee_known_count = 0
    slippage_known_count = 0
    funding_known_count = 0
    expense_complete_count = 0
    positive_net = 0.0
    reinvested = 0.0
    saved_from_wins = 0.0
    unreplayable = 0
    per_trade: list[dict[str, Any]] = []
    duplicate_ids: set[str] = set()
    seen_ids: set[str] = set()
    seen_signatures: set[tuple[Any, ...]] = set()
    duplicate_signatures = 0
    pnl_breakdown_mismatches: list[str] = []

    for row in trades:
        net = _number(row, "net_pnl")
        gross = _number(row, "gross_pnl")
        entry_fee = _number(row, "estimated_entry_fee")
        exit_fee = _number(row, "estimated_exit_fee")
        slippage = _number(row, "estimated_slippage")
        funding = _number(row, "estimated_funding")
        expenses = _number(row, "estimated_expenses")
        funding_status = row["funding_status"]
        known_trading_pnl = _number(row, "known_trading_pnl")
        funding_adjustment = _number(row, "funding_adjustment")
        funding_settlement_count = _number(row, "funding_settlement_count")
        funding_missing_count = _number(row, "funding_missing_settlement_count")
        rowid = int(row["accounting_rowid"])
        trade_id = row["trade_id"]

        if trade_id:
            if str(trade_id) in seen_ids:
                duplicate_ids.add(str(trade_id))
            seen_ids.add(str(trade_id))

        signature_fields = (
            row["closed_at"], row["symbol"], row["entry"], row["exit"], net,
        )
        if all(value is not None for value in signature_fields):
            signature = tuple(signature_fields)
            if signature in seen_signatures:
                duplicate_signatures += 1
            seen_signatures.add(signature)

        if gross is not None:
            gross_known += gross
            gross_known_count += 1
        if entry_fee is not None and exit_fee is not None:
            estimated_entry_fees += entry_fee
            estimated_exit_fees += exit_fee
            fee_known_count += 1
        if slippage is not None:
            estimated_slippage += slippage
            slippage_known_count += 1
        if funding is not None:
            estimated_funding += funding
            funding_known_count += 1
        if expenses is not None:
            expense_complete_count += 1
        if net is None:
            provisional_trade_count += 1
            if known_trading_pnl is None and all(
                value is not None for value in (gross, entry_fee, exit_fee, slippage)
            ):
                known_trading_pnl = gross - entry_fee - exit_fee - slippage
            if known_trading_pnl is not None:
                provisional_known_trading_pnl += known_trading_pnl
                if known_trading_pnl < 0:
                    provisional_losses_applied += known_trading_pnl
                    active = max(0.0, active + known_trading_pnl)
        if (
            net is not None
            and gross is not None
            and expenses is not None
            and abs(net - (gross - expenses)) > _TOLERANCE
        ):
            pnl_breakdown_mismatches.append(f"SQLite row {rowid}")

        if net is None:
            unreplayable += 1
        else:
            total_net += net
            if net > 0:
                positive_net += net
                half = net * 0.5
                applied_reinvestment = min(
                    half,
                    max(0.0, float(maximum_active_capital) - active),
                )
                active += applied_reinvestment
                saved += net - half
                reinvested += applied_reinvestment
                saved_from_wins += net - half
            elif net < 0:
                active = max(0.0, active + net)

        per_trade.append(
            {
                "record": f"SQLite row {rowid}",
                "trade_id": str(trade_id) if trade_id else None,
                "closed_at": row["closed_at"],
                "symbol": row["symbol"],
                "gross_realized_pnl": gross,
                "estimated_entry_fee": entry_fee,
                "estimated_exit_fee": exit_fee,
                "estimated_slippage": slippage,
                "estimated_funding_paid_positive_received_negative": funding,
                "estimated_total_expenses": expenses,
                "recorded_net_realized_pnl": net,
                "known_trading_pnl_before_funding": known_trading_pnl,
                "funding_adjustment_paid_positive_received_negative": (
                    funding_adjustment
                ),
                "accounting_status": (
                    row["accounting_status"]
                    or ("FINAL_NET" if net is not None else "PROVISIONAL")
                ),
                "funding_status": funding_status,
                "funding_settlement_count": (
                    int(funding_settlement_count)
                    if funding_settlement_count is not None
                    else None
                ),
                "funding_missing_settlement_count": (
                    int(funding_missing_count)
                    if funding_missing_count is not None
                    else None
                ),
                "gross_and_cost_breakdown_complete": (
                    gross is not None
                    and entry_fee is not None
                    and exit_fee is not None
                    and slippage is not None
                    and funding is not None
                    and expenses is not None
                ),
                "expense_source": row["expense_source"],
                "funding_source": row["funding_source"],
            }
        )

    position_margin = 0.0
    unrealized_gross = 0.0
    open_position_count = 0
    position_incomplete_count = 0
    for position in positions:
        open_position_count += 1
        margin = _number(position, "margin")
        if margin is not None:
            position_margin += margin
        entry_price = _number(position, "entry_price")
        current_price = _number(position, "current_price")
        size = _number(position, "size")
        if entry_price is None or current_price is None or size is None:
            position_incomplete_count += 1
            continue
        unrealized_gross += size * (entry_price - current_price)

    recorded_total_equity = (
        recorded_active + recorded_saved + unrealized_gross
        if recorded_active is not None and recorded_saved is not None
        else None
    )
    expected_total_equity = active + saved + unrealized_gross
    expected_to_recorded = (
        recorded_active - active if recorded_active is not None else None
    )
    saved_discrepancy = (
        recorded_saved - saved if recorded_saved is not None else None
    )
    dashboard_discrepancy = (
        dashboard_balance - recorded_active
        if dashboard_balance is not None and recorded_active is not None
        else None
    )

    history_rowids = {int(row["accounting_rowid"]) for row in trades}
    risk_events_available = {
        "history_rowid", "event_id", "capital_applied"
    } <= risk_event_columns
    risk_rowids = [
        int(row["history_rowid"])
        for row in risk_rows
        if row["history_rowid"] is not None
    ]
    risk_rowid_set = set(risk_rowids)
    missing_risk_events = (
        sorted(history_rowids - risk_rowid_set) if risk_events_available
        else sorted(history_rowids)
    )
    orphaned_risk_events = (
        sorted(risk_rowid_set - history_rowids) if risk_events_available else []
    )
    duplicated_risk_events = len(risk_rowids) - len(risk_rowid_set)
    unapplied_events = sum(not bool(row["capital_applied"]) for row in risk_rows)

    initial_capital_persisted = False
    missing_adjustment_ledger = True
    complete_cost_rows = sum(
        bool(row["gross_and_cost_breakdown_complete"]) for row in per_trade
    )
    unknown_cost_rows = len(trades) - complete_cost_rows
    accounted_balances_exist = (
        recorded_active is not None and recorded_saved is not None
    )
    active_matches = (
        expected_to_recorded is not None
        and abs(expected_to_recorded) <= _TOLERANCE
    )
    saved_matches = (
        saved_discrepancy is not None
        and abs(saved_discrepancy) <= _TOLERANCE
    )
    risk_history_matches = risk_events_available and not (
        missing_risk_events or orphaned_risk_events or duplicated_risk_events
        or unapplied_events
    )
    hard_mismatch = (
        (expected_to_recorded is not None and not active_matches)
        or (saved_discrepancy is not None and not saved_matches)
        or (dashboard_discrepancy is not None
            and abs(dashboard_discrepancy) > _TOLERANCE)
        or bool(missing_risk_events or orphaned_risk_events
                or duplicated_risk_events or unapplied_events)
        or bool(duplicate_ids or duplicate_signatures or pnl_breakdown_mismatches)
    )
    incomplete = (
        not accounted_balances_exist
        or not trade_columns
        or unreplayable > 0
        or unknown_cost_rows > 0
        or not initial_capital_persisted
        or missing_adjustment_ledger
        or not risk_history_matches
        or position_incomplete_count > 0
    )
    status = (
        "ACCOUNTING MISMATCH"
        if hard_mismatch
        else "INCOMPLETE DATA"
        if incomplete
        else "RECONCILED"
    )

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "status": status,
        "summary": {
            "starting_paper_capital_configured": float(starting_capital),
            "starting_capital_persisted_in_ledger": initial_capital_persisted,
            "virtual_deposits_or_adjustments_recorded": 0,
            "adjustment_ledger_available": not missing_adjustment_ledger,
            "completed_trades": len(trades),
            "gross_realized_pnl_known_trades_total": gross_known,
            "gross_realized_pnl_known_trade_count": gross_known_count,
            "gross_realized_pnl_unknown_trade_count": len(trades) - gross_known_count,
            "estimated_entry_fees": estimated_entry_fees,
            "estimated_exit_fees": estimated_exit_fees,
            "estimated_fee_complete_trade_count": fee_known_count,
            "estimated_slippage": estimated_slippage,
            "estimated_slippage_known_trade_count": slippage_known_count,
            "estimated_funding_paid_positive_received_negative": estimated_funding,
            "funding_known_trade_count": funding_known_count,
            "funding_status_by_trade": {
                str(item["record"]): item["funding_status"]
                for item in per_trade
            },
            "funding_missing_settlement_trade_count": sum(
                bool(item["funding_missing_settlement_count"])
                for item in per_trade
            ),
            "estimated_expenses_complete_trade_count": expense_complete_count,
            "estimated_expenses_unknown_trade_count": len(trades) - expense_complete_count,
            "actual_exchange_reported_costs_available": False,
            "net_realized_pnl_recorded": total_net,
            "final_net_pnl_trade_count": sum(
                item["recorded_net_realized_pnl"] is not None
                for item in per_trade
            ),
            "provisional_accounting_trade_count": provisional_trade_count,
            "provisional_known_trading_pnl_total": provisional_known_trading_pnl,
            "provisional_losses_applied_to_active_capital": (
                provisional_losses_applied
            ),
            "final_net_pnl_complete": provisional_trade_count == 0,
            "reinvested_profits_reconstructed": reinvested,
            "saved_profits_reconstructed": saved,
            "recorded_saved_profits": recorded_saved,
            "saved_profits_discrepancy_recorded_minus_expected": saved_discrepancy,
            "saved_profits_from_winning_trades": saved_from_wins,
            "winning_net_pnl_total": positive_net,
            "profit_allocation_rule": "50% of each positive net trade to active capital and 50% to saved profits, subject to configured active-capital cap",
            "profit_allocation_matches_database": active_matches and saved_matches,
            "expected_available_paper_balance": (
                max(0.0, active - position_margin)
            ),
            "recorded_available_paper_balance": (
                max(0.0, recorded_active - position_margin)
                if recorded_active is not None
                else None
            ),
            "expected_active_capital_before_margin": active,
            "recorded_active_capital": recorded_active,
            "dashboard_active_capital": dashboard_balance,
            "expected_active_balance_discrepancy_recorded_minus_expected": expected_to_recorded,
            "dashboard_balance_discrepancy_dashboard_minus_database": dashboard_discrepancy,
            "reserved_margin_open_positions": position_margin,
            "open_position_count": open_position_count,
            "unrealized_gross_pnl": unrealized_gross,
            "unrealized_pnl_is_before_closing_costs": True,
            "expected_total_paper_equity_including_saved_profits": expected_total_equity,
            "recorded_total_paper_equity_including_saved_profits": recorded_total_equity,
            "recorded_minus_expected_total_equity": (
                recorded_total_equity - expected_total_equity
                if recorded_total_equity is not None
                else None
            ),
            "risk_events_match_trade_history": risk_history_matches,
            "trades_missing_risk_events": missing_risk_events,
            "risk_events_without_trades": orphaned_risk_events,
            "duplicate_risk_events": duplicated_risk_events,
            "unapplied_risk_events": unapplied_events,
            "duplicate_trade_ids": sorted(duplicate_ids),
            "duplicate_trade_signatures": duplicate_signatures,
            "trade_pnl_breakdown_mismatches": pnl_breakdown_mismatches,
            "legacy_trades_without_trade_id": sum(
                not bool(row["trade_id"]) for row in trades
            ),
            "unreplayable_trade_count": unreplayable,
            "incomplete_cost_breakdown_trade_count": unknown_cost_rows,
        },
        "per_trade": per_trade,
        "notes": [
            "This report reads only the original paper-account database and does not modify it.",
            "The four experimental forward-paper portfolios are separate accounts and excluded.",
            "Starting capital comes from configuration because the database has no immutable opening-capital ledger.",
            "No deposit or virtual-adjustment ledger exists; zero recorded adjustments does not prove that none occurred.",
            "Paper trade fee, slippage, and funding fields are estimates where recorded; there are no exchange-reported paper costs.",
            "Missing legacy cost data is left unknown and is not inferred from net P&L.",
            "Unrealized P&L is gross and uses the last price stored for the open paper position.",
            "Reserved margin is already part of active capital; it is subtracted for available balance and not added again to equity.",
        ],
    }
