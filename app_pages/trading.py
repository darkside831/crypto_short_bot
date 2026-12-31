import json

import pandas as pd
import streamlit as st
import plotly.graph_objects as go

from app_support import BROKER, CONFIG, HISTORY, RISK
from crypto_short_bot.accounting import reconcile_paper_account
from crypto_short_bot.funding_status import funding_status_display
from crypto_short_bot.dashboard_data import (
    available_candles,
    candle_data,
    forward_portfolio_trade_data,
)
from crypto_short_bot.storage import data_path
from crypto_short_bot.strategy_forward import (
    SHADOW_DATABASES,
    SHADOW_STRATEGIES,
    STRATEGY_DATABASES,
)


positions_tab, accounting_tab = st.tabs(
    ["Positions & Trades", "Accounting Reconciliation"]
)

with positions_tab:
    st.caption("Paper positions, unrealized P&L, and completed trade reasons.")

    position = BROKER.get_position()
    if position:
        entry = float(position["entry_price"])
        current = float(position["current_price"])
        gross_roi = BROKER.gross_roi_pct()
        cols = st.columns(4)
        cols[0].metric("Symbol", position["symbol"])
        cols[1].metric("Entry price", f"${entry:.6g}")
        cols[2].metric("Current price", f"${current:.6g}")
        cols[3].metric("Unrealized gross ROI", f"{gross_roi:.2f}%")

        trailing_status = "Active" if position["trailing_active"] else "Waiting"
        emergency = position["emergency_stop_price"]
        trailing = position["trailing_stop_price"]
        st.table(
            {
                "Protective stop": (
                    f"Emergency stop ${float(emergency):.6g}"
                    if emergency is not None
                    else "Not available"
                ),
                "Trailing stop": (
                    f"{trailing_status} at ${float(trailing):.6g}"
                    if trailing is not None
                    else f"{trailing_status}; no stop price yet"
                ),
                "Entry reason": str(
                    position.get("entry_signals") or "No saved entry reasons"
                ),
            },
            border="horizontal",
            width="content",
            alt="Active paper position and protective stop status",
        )
    else:
        st.info("No active paper position.")

    st.markdown("**Trade chart**")
    portfolio_paths = {
        "Original paper account": data_path("crypto_short_bot.db"),
        **{
            name: path
            for name, path in STRATEGY_DATABASES.items()
        },
        **{
            name: path
            for name, path in SHADOW_DATABASES.items()
        },
        "HIGH-FREQUENCY PAPER EXPERIMENT": data_path("high_frequency_paper.db"),
    }
    portfolio_name = st.selectbox(
        "Portfolio",
        list(portfolio_paths),
        key="trading_chart_portfolio",
    )
    trade_data = forward_portfolio_trade_data(portfolio_paths[portfolio_name])
    if trade_data.empty:
        st.info("No completed forward-paper trades are stored for this portfolio.")
    else:
        symbols = sorted(
            str(value)
            for value in trade_data.get("symbol", pd.Series(dtype=str)).dropna().unique()
        )
        selected_symbol = st.selectbox(
            "Symbol",
            symbols,
            key="trading_chart_symbol",
        )
        range_option = st.segmented_control(
            "Time range",
            ["7d", "30d", "90d", "All"],
            default="30d",
            key="trading_chart_range",
        )
        symbol_trades = trade_data[
            trade_data["symbol"].astype(str) == selected_symbol
        ].copy()
        timeframe = "15m"
        candles = candle_data(
            data_path("crypto_short_bot.db"),
            selected_symbol,
            timeframe,
        )
        if not candles.empty:
            latest = candles["timestamp"].max()
            if range_option != "All":
                days = int(range_option.replace("d", ""))
                candles = candles[
                    candles["timestamp"] >= latest - pd.Timedelta(days=days)
                ]
            fig = go.Figure()
            fig.add_trace(go.Candlestick(
                x=candles["timestamp"],
                open=candles["open"],
                high=candles["high"],
                low=candles["low"],
                close=candles["close"],
                name="Market price",
                increasing_line_color="#16A34A",
                decreasing_line_color="#DC2626",
            ))
            if "entry_at" in symbol_trades:
                entries = symbol_trades.dropna(subset=["entry_at"])
                fig.add_trace(go.Scatter(
                    x=entries["entry_at"],
                    y=entries["entry"],
                    mode="markers",
                    name="Entry",
                    marker={"symbol": "triangle-down", "size": 12, "color": "#2563EB"},
                    hovertemplate="%{x|%Y-%m-%d %H:%M UTC}<br>Entry: $%{y:.6g}<extra></extra>",
                ))
            if "closed_at" in symbol_trades and "exit" in symbol_trades:
                exits = symbol_trades.dropna(subset=["closed_at", "exit"])
                fig.add_trace(go.Scatter(
                    x=exits["closed_at"],
                    y=exits["exit"],
                    mode="markers",
                    name="Exit",
                    marker={"symbol": "triangle-up", "size": 12, "color": "#7C3AED"},
                    hovertemplate="%{x|%Y-%m-%d %H:%M UTC}<br>Exit: $%{y:.6g}<extra></extra>",
                ))
            if "stop_trigger_price" in symbol_trades:
                stops = symbol_trades[
                    symbol_trades["stop_trigger_price"].notna()
                ]
                for _, trade in stops.iterrows():
                    fig.add_hline(
                        y=float(trade["stop_trigger_price"]),
                        line_width=1,
                        line_dash="dot",
                        line_color="#DC2626",
                        annotation_text="Stop",
                        annotation_position="top right",
                    )
            fig.update_layout(
                template="plotly_white",
                height=460,
                margin={"l": 20, "r": 20, "t": 20, "b": 20},
                xaxis_rangeslider_visible=False,
                yaxis_title="Price (USDT)",
                xaxis_title="UTC",
                hovermode="x unified",
            )
            st.plotly_chart(
                fig,
                width="stretch",
                config={"displayModeBar": True, "responsive": True},
            )
        else:
            st.info(
                f"No genuine saved 15-minute candles are available for {selected_symbol}. "
                "The chart is intentionally empty."
            )

        cost_rows = []
        for _, trade in symbol_trades.iterrows():
            cost_rows.append({
                "Entry fee": float(trade["estimated_entry_fee"] or 0)
                if trade.get("estimated_entry_fee") is not None else None,
                "Exit fee": float(trade["estimated_exit_fee"] or 0)
                if trade.get("estimated_exit_fee") is not None else None,
                "Slippage": float(trade["estimated_slippage"] or 0)
                if trade.get("estimated_slippage") is not None else None,
                "Funding": float(trade["estimated_funding"])
                if trade.get("estimated_funding") is not None else None,
            })
        cost_frame = pd.DataFrame(cost_rows)
        if not cost_frame.empty:
            known = cost_frame.sum(numeric_only=True, min_count=1)
            cost_fig = go.Figure(go.Bar(
                x=["Entry fee", "Exit fee", "Slippage", "Funding"],
                y=[
                    known.get("Entry fee"),
                    known.get("Exit fee"),
                    known.get("Slippage"),
                    known.get("Funding"),
                ],
                marker_color=["#2563EB", "#2563EB", "#F59E0B", "#7C3AED"],
                hovertemplate="%{x}: $%{y:.6f}<extra></extra>",
            ))
            cost_fig.update_layout(
                template="plotly_white",
                height=260,
                margin={"l": 20, "r": 20, "t": 20, "b": 20},
                yaxis_title="USDT",
            )
            st.plotly_chart(
                cost_fig,
                width="stretch",
                config={"displayModeBar": False, "responsive": True},
            )
        provisional_count = int(
            (symbol_trades.get("accounting_status", pd.Series(dtype=str))
             .fillna("")
             .astype(str)
             .str.startswith("PROVISIONAL")).sum()
        ) if "accounting_status" in symbol_trades else 0
        if provisional_count:
            st.warning(
                f"{provisional_count} selected trade(s) remain provisional "
                "because funding or final net P&L is unresolved."
            )

    st.markdown("**Completed trades**")
    trades = HISTORY.recent(100)
    if trades:
        rows = [
            {
                "Closed at": item["closed_at"],
                "Symbol": item["symbol"],
                "Net P&L": (
                    round(float(item["net_pnl"]), 6)
                    if item["net_pnl"] is not None
                    else "Provisional"
                ),
                "Known P&L before funding": item["known_trading_pnl"],
                "Entry": item["entry"],
                "Exit": item["exit"],
                "Entry score": item["entry_score"],
                "Entry reason": item["entry_signals"],
                "Exit reason": item["exit_reason"] or "Not recorded",
                "Gross P&L": item["gross_pnl"],
                "Estimated expenses": item["estimated_expenses"],
                "Funding status": item["funding_status"] or "UNAVAILABLE",
                "Accounting status": item["accounting_status"] or (
                    "FINAL_NET" if item["net_pnl"] is not None else "PROVISIONAL"
                ),
                "Missing funding settlements": (
                    item["funding_missing_settlement_count"]
                    if item["funding_missing_settlement_count"] is not None
                    else "Unknown"
                ),
            }
            for item in trades
        ]
        st.dataframe(
            rows,
            hide_index=True,
            alt="Recent completed paper trades with entry and exit reasons",
        )
    else:
        st.caption("No completed trades have been preserved yet.")

with accounting_tab:
    st.caption(
        "Read-only reconstruction of the original paper account. "
        "No balances or historical records are changed."
    )
    report = reconcile_paper_account(
        HISTORY.path,
        starting_capital=float(CONFIG["starting_active_capital"]),
        maximum_active_capital=float(CONFIG["maximum_active_capital"]),
        starting_saved_profits=float(CONFIG.get("saved_profits", 0.0)),
        dashboard_balance=float(RISK.active_capital),
    )
    summary = report["summary"]

    if report["status"] == "RECONCILED":
        st.success("GREEN: RECONCILED")
    elif report["status"] == "ACCOUNTING MISMATCH":
        st.error("RED: ACCOUNTING MISMATCH")
    else:
        st.warning("YELLOW: INCOMPLETE DATA")

    discrepancy = summary["expected_active_balance_discrepancy_recorded_minus_expected"]
    if discrepancy is not None:
        st.metric(
            "Active balance discrepancy (recorded − reconstructed)",
            f"{discrepancy:+.8f} USDT",
        )
    saved_discrepancy = summary[
        "saved_profits_discrepancy_recorded_minus_expected"
    ]
    if saved_discrepancy is not None:
        st.metric(
            "Saved-profit discrepancy (recorded − reconstructed)",
            f"{saved_discrepancy:+.8f} USDT",
        )
    st.caption(
        f"Dashboard balance: "
        f"{(summary['dashboard_active_capital'] or 0.0):.8f} USDT; "
        f"database balance: "
        f"{(summary['recorded_active_capital'] or 0.0):.8f} USDT."
    )

    st.markdown("**Reconstructed capital**")
    cols = st.columns(4)
    cols[0].metric(
        "Starting capital (configured)",
        f"${summary['starting_paper_capital_configured']:.4f}",
    )
    cols[1].metric(
        "Expected active balance",
        f"${summary['expected_active_capital_before_margin']:.4f}",
    )
    cols[2].metric(
        "Recorded active balance",
        (
            f"${summary['recorded_active_capital']:.4f}"
            if summary["recorded_active_capital"] is not None
            else "Unavailable"
        ),
    )
    cols[3].metric(
        "Recorded saved profits",
        (
            f"${summary['recorded_saved_profits']:.4f}"
            if summary["recorded_saved_profits"] is not None
            else "See discrepancy"
        ),
    )

    st.markdown("**Realized trading results and costs**")
    cols = st.columns(4)
    cols[0].metric(
        "Final net realized P&L",
        f"${summary['net_realized_pnl_recorded']:+.6f}",
    )
    cols[1].metric(
        "Gross P&L (known rows only)",
        f"${summary['gross_realized_pnl_known_trades_total']:+.6f}",
    )
    cols[2].metric(
        "Estimated fees",
        f"${summary['estimated_entry_fees'] + summary['estimated_exit_fees']:.6f}",
    )
    cols[3].metric("Estimated slippage", f"${summary['estimated_slippage']:.6f}")
    if summary["provisional_accounting_trade_count"]:
        st.warning(
            f"{summary['provisional_accounting_trade_count']} trade(s) have "
            "provisional P&L. Known losses are reserved against active capital; "
            "provisional wins are not allocated until funding is resolved."
        )
        st.metric(
            "Known provisional P&L before funding",
            f"${summary['provisional_known_trading_pnl_total']:+.6f}",
            help="This is price P&L less known fees and slippage, not final net P&L.",
        )
    elif not summary["final_net_pnl_complete"]:
        st.warning("Final net P&L is incomplete; funding adjustments are unresolved.")
    cols = st.columns(4)
    funding = summary["estimated_funding_paid_positive_received_negative"]
    cols[0].metric(
        "Estimated funding",
        f"${funding:+.6f}",
        help="Positive means paid; negative means received.",
    )
    funding_statuses = [
        str(status)
        for status in summary["funding_status_by_trade"].values()
        if status
    ]
    funding_level, funding_message = funding_status_display(funding_statuses)
    getattr(st, funding_level)(funding_message)
    cols[1].metric(
        "Reinvested profits",
        f"${summary['reinvested_profits_reconstructed']:.6f}",
    )
    cols[2].metric(
        "Saved profits (reconstructed)",
        f"${summary['saved_profits_reconstructed']:.6f}",
    )
    cols[3].metric(
        "Actual exchange-reported costs",
        "Not available",
        help="All recorded costs for this paper account are estimates.",
    )

    st.markdown("**Current paper equity**")
    cols = st.columns(4)
    cols[0].metric(
        "Available paper balance",
        f"${summary['recorded_available_paper_balance'] or 0.0:.6f}",
    )
    cols[1].metric(
        "Margin reserved",
        f"${summary['reserved_margin_open_positions']:.6f}",
    )
    cols[2].metric(
        "Unrealized gross P&L",
        f"${summary['unrealized_gross_pnl']:+.6f}",
        help="Uses the last stored position price and excludes closing costs.",
    )
    cols[3].metric(
        "Total equity incl. saved profits",
        (
            f"${summary['recorded_total_paper_equity_including_saved_profits']:.6f}"
            if summary["recorded_total_paper_equity_including_saved_profits"]
            is not None
            else "Unavailable"
        ),
    )

    allocation_match = summary["profit_allocation_matches_database"]
    if allocation_match:
        st.success(
            "The recorded active capital and saved profits match a replay of the "
            "50/50 winning-trade allocation rule."
        )
    else:
        st.error(
            "The recorded capital allocation does not match the independent "
            "50/50 replay. No automatic adjustment was made."
        )
    st.caption(
        f"Positive net trade P&L: ${summary['winning_net_pnl_total']:.8f}; "
        f"50% reinvested: ${summary['reinvested_profits_reconstructed']:.8f}; "
        f"50% saved: ${summary['saved_profits_from_winning_trades']:.8f}."
    )

    with st.expander("Data quality, missing records, and account scope"):
        st.write(
            {
                "Completed original-account trades": summary["completed_trades"],
                "Trades with complete gross/cost breakdown": (
                    summary["completed_trades"]
                    - summary["incomplete_cost_breakdown_trade_count"]
                ),
                "Trades with incomplete cost breakdown": (
                    summary["incomplete_cost_breakdown_trade_count"]
                ),
                "Gross P&L unavailable for trades": (
                    summary["gross_realized_pnl_unknown_trade_count"]
                ),
                "Trade records with no stable trade ID": (
                    summary["legacy_trades_without_trade_id"]
                ),
                "Duplicate trade IDs": summary["duplicate_trade_ids"],
                "Duplicate trade signatures": summary["duplicate_trade_signatures"],
                "Trade P&L formula mismatches": (
                    summary["trade_pnl_breakdown_mismatches"]
                ),
                "Missing risk events": summary["trades_missing_risk_events"],
                "Risk events without a trade": summary["risk_events_without_trades"],
                "Duplicate risk events": summary["duplicate_risk_events"],
                "Unapplied risk events": summary["unapplied_risk_events"],
                "Starting capital persisted as a ledger entry": (
                    summary["starting_capital_persisted_in_ledger"]
                ),
                "Deposit/adjustment ledger available": (
                    summary["adjustment_ledger_available"]
                ),
            }
        )
        for note in report["notes"]:
            st.caption(note)
        if summary["trades_missing_risk_events"]:
            st.warning("Some completed trades have no matching risk-event record.")
        if summary["duplicate_trade_ids"] or summary["duplicate_trade_signatures"]:
            st.error("Potential duplicate trade history entries were detected.")

    st.markdown("**Per-trade accounting**")
    if report["per_trade"]:
        per_trade = pd.DataFrame(report["per_trade"])
        st.dataframe(
            per_trade,
            hide_index=True,
            alt="Per-trade paper-account realized P&L and estimated cost breakdown",
        )
    else:
        st.info("No completed paper trades are available for reconciliation.")

    st.download_button(
        "Download reconciliation report",
        data=json.dumps(report, indent=2, allow_nan=False).encode("utf-8"),
        file_name="paper-account-reconciliation.json",
        mime="application/json",
        width="content",
    )

    st.caption(
        "Only the original paper account is included here. The four experimental "
        "forward-paper portfolios remain separate and are not added to these totals."
    )
