import streamlit as st
from datetime import datetime, timezone

from app_support import BROKER, CONFIG, RISK, RUNTIME
from crypto_short_bot.history import TradeHistory
from crypto_short_bot.engine_process import engine_pid
from crypto_short_bot.strategy_comparison import (
    BingXHistoryStore,
    VARIANTS,
)
from crypto_short_bot.strategy_forward import (
    HIGH_FREQUENCY_STRATEGY,
    STRATEGIES,
    STRATEGY_DATABASES,
    SHADOW_STRATEGIES,
    read_shadow_status,
    read_high_frequency_status,
    read_forward_status,
)
from crypto_short_bot.research_portfolio import read_research_status
from crypto_short_bot.research_strategies import (
    STRATEGY_E,
    STRATEGY_F,
    STRATEGY_G,
)


st.caption("Forward-paper portfolios are actual simulated trades; historical research is separate.")

forward = read_forward_status(CONFIG)
rows = []
for strategy in STRATEGIES:
    status = forward.get(strategy)
    if not status:
        rows.append(
            {
                "Portfolio": strategy,
                "Completed trades": 0,
                "Wins": 0,
                "Losses": 0,
                "Win rate": "N/A",
                "Net P&L": "$0.0000",
                "Profit factor": "N/A",
                "Maximum drawdown": "N/A",
                "Status": "No forward database yet",
            }
        )
        continue
    wins = losses = 0
    db_path = STRATEGY_DATABASES[strategy]
    history = TradeHistory(db_path)
    stats = history.statistics()
    wins = stats["winning_trades"]
    losses = stats["losing_trades"]
    history.connection.close()
    rows.append(
        {
            "Portfolio": strategy,
            "Completed trades": status["completed_trades"],
            "Wins": wins,
            "Losses": losses,
            "Win rate": f"{status['win_rate_pct']:.1f}%",
            "Net P&L": f"${status['net_pnl']:.4f}",
            "Profit factor": (
                f"{status['profit_factor']:.3f}"
                if status["profit_factor"] is not None
                else "N/A"
            ),
            "Maximum drawdown": f"{status['maximum_drawdown_pct']:.2f}%",
            "Status": (
                "Trading blocked"
                if status["entry_block_reason"]
                or status["daily_loss_limit_reached"]
                else "Monitoring"
            ),
        }
    )

research_status = read_research_status(CONFIG)
research_labels = {
    STRATEGY_E: "E. Volatility-adjusted trend",
    STRATEGY_F: "F. BTC/ETH pairs",
    STRATEGY_G: "G. Short-term mean reversion",
}

st.subheader("Seven-strategy activity monitor")
activity_rows = []
for strategy in STRATEGIES:
    status = forward.get(strategy)
    if not status:
        activity_rows.append({
            "Strategy": strategy,
            "Status": "ERROR",
            "Last successful scan": "No forward database",
            "Signals detected": 0,
            "Signals accepted": 0,
            "Signals rejected": 0,
            "Open positions": 0,
            "Completed trades": 0,
            "Exact inactivity reason": "Forward database not initialized",
        })
        continue
    blocked_reason = (
        status.get("entry_block_reason")
        or status.get("latest_entry_rejection_reason")
    )
    if status["entry_block_reason"] or status["daily_loss_limit_reached"]:
        activity_status = "BLOCKED BY RISK"
    elif status["position_count"] > 0:
        activity_status = "ACTIVE"
    elif blocked_reason:
        activity_status = "WAITING FOR SIGNAL"
    else:
        activity_status = "ACTIVE"
    activity_rows.append({
        "Strategy": strategy,
        "Status": activity_status,
        "Last successful scan": status.get("latest_signal", {}).get("observed_at")
        if status.get("latest_signal") else "No signal scan recorded",
        "Signals detected": status.get("market_observations", 0),
        "Signals accepted": status.get("entries_approved", 0),
        "Signals rejected": status.get("entries_rejected", 0),
        "Open positions": status["position_count"],
        "Completed trades": status["completed_trades"],
        "Exact inactivity reason": blocked_reason or "Evaluating qualifying signals",
    })

for strategy, label in research_labels.items():
    status = research_status[strategy]
    if status.get("status") == "RUNNING":
        activity_status = "ACTIVE" if status.get("open_position") else "WAITING FOR SIGNAL"
    elif status.get("status") == "BLOCKED":
        last_error = str(status.get("last_error") or "")
        activity_status = "STALE DATA" if "locked" in last_error.lower() or "data" in last_error.lower() else "BLOCKED BY RISK"
    elif status.get("status") == "PAUSED":
        activity_status = "BLOCKED BY RISK"
    else:
        activity_status = "ERROR"
    activity_rows.append({
        "Strategy": label,
        "Status": activity_status,
        "Last successful scan": (
            status.get("last_scan_utc")
            or status.get("last_scan_at")
            or "No scan recorded"
        ),
        "Signals detected": status.get("signals_detected", status.get("signal_observations", 0)),
        "Signals accepted": status.get("signals_accepted", 0),
        "Signals rejected": status.get("signals_rejected", 0),
        "Open positions": 1 if status.get("open_position") else 0,
        "Completed trades": status.get("completed_trades", 0),
        "Exact inactivity reason": status.get("last_error")
        or "Waiting for frozen strategy signal conditions",
    })

st.dataframe(
    activity_rows,
    hide_index=True,
    alt="Independent activity and rejection state for strategies A through G",
)

st.subheader("A/B Shadow Paper Portfolios")
shadows = read_shadow_status(CONFIG)
shadow_rows = []
for strategy in SHADOW_STRATEGIES:
    status = shadows.get(strategy)
    if not status:
        shadow_rows.append({
            "Portfolio": strategy,
            "Status": "ERROR",
            "Starting capital": "$8.0000",
            "Available capital": "N/A",
            "Reserved margin": "N/A",
            "Open positions": 0,
            "Completed trades": 0,
            "Realized net P&L": "N/A",
            "Provisional P&L": "N/A",
            "Saved profits": "N/A",
            "Inactivity reason": "Shadow database not initialized",
        })
        continue
    if status["entry_block_reason"]:
        shadow_status = "BLOCKED BY RISK"
    elif status["position_count"] > 0:
        shadow_status = "RUNNING"
    elif status["latest_entry_rejection_reason"]:
        shadow_status = "WAITING FOR SIGNAL"
    else:
        shadow_status = "RUNNING"
    shadow_rows.append({
        "Portfolio": strategy,
        "Status": shadow_status,
        "Starting capital": f"${status['starting_capital']:.4f}",
        "Available capital": f"${status['active_capital']:.4f}",
        "Reserved margin": f"${status['reserved_margin']:.4f}",
        "Open positions": status["position_count"],
        "Completed trades": status["completed_trades"],
        "Realized net P&L": f"${status['net_pnl']:.4f}",
        "Provisional P&L": f"${status['provisional_trades']:.0f} trade(s)",
        "Saved profits": f"${status['saved_profits']:.4f}",
        "Inactivity reason": (
            status["entry_block_reason"]
            or status["latest_entry_rejection_reason"]
            or "Waiting for frozen strategy conditions"
        ),
    })

st.dataframe(
    shadow_rows,
    hide_index=True,
    alt="Independent A-SHADOW and B-SHADOW paper portfolios",
)

comparison_rows = []
for original, shadow in (
    ("A: TOP LOSERS + TRAILING", "A-SHADOW: TOP LOSERS + TRAILING"),
    ("B: TOP LOSERS + FIXED TP/SL", "B-SHADOW: TOP LOSERS + FIXED TP/SL"),
):
    original_status = forward.get(original)
    shadow_status = shadows.get(shadow)
    comparison_rows.append({
        "Comparison": f"{original} vs {shadow}",
        "Original status": (
            "BLOCKED BY UNRESOLVED FUNDING"
            if original_status and original_status["entry_block_reason"]
            else "RUNNING"
        ),
        "Original completed trades": (
            original_status["completed_trades"] if original_status else 0
        ),
        "Shadow status": (
            "RUNNING"
            if shadow_status
            and not shadow_status["entry_block_reason"]
            else "BLOCKED"
        ),
        "Shadow completed trades": (
            shadow_status["completed_trades"] if shadow_status else 0
        ),
        "Period note": "Separate forward periods; do not compare old history to shadow history",
    })

st.dataframe(
    comparison_rows,
    hide_index=True,
    alt="Original A and B portfolios compared with independent shadow portfolios",
)


def _historical_test(strategy: str, report: dict | None) -> dict | None:
    if not report:
        return None
    result = report.get("new_strategies", {}).get(strategy, {})
    if strategy == STRATEGY_E:
        result = result.get("exit_variants", {}).get(
            "E: ATR STOP + TREND REVERSAL", {}
        )
    return result.get("untouched_test")


for strategy, label in research_labels.items():
    status = research_status[strategy]
    test = _historical_test(strategy, status.get("historical_report"))
    if strategy == STRATEGY_G and status.get("historical_report"):
        test = status["historical_report"].get("new_strategies", {}).get(
            strategy, {}
        ).get("untouched_test")
    if test:
        validation = (
            f"OOS research: {test['completed_trades']} trades; "
            f"${test['net_pnl']:.4f} net"
        )
    elif (
        strategy == STRATEGY_G
        and status.get("historical_report", {})
        .get("new_strategies", {})
        .get(strategy, {})
        .get("status")
        == "INSUFFICIENT_DATA"
    ):
        validation = "Historical test: insufficient genuine 5m data"
    else:
        validation = "Historical test: not available"
    latest = status.get("latest_signal") or {}
    runtime_label = status.get("status", "BLOCKED")
    status_label = f"{runtime_label} · {validation}"
    if status.get("last_error"):
        status_label += f" · {status['last_error']}"
    rows.append(
        {
            "Portfolio": label,
            "Completed trades": status.get("completed_trades", 0),
            "Wins": status.get("wins", 0),
            "Losses": status.get("losses", 0),
            "Win rate": f"{status.get('win_rate_pct', 0):.1f}%",
            "Net P&L": f"${status.get('net_pnl_known_costs', 0):.4f}",
            "Profit factor": (
                f"{status['profit_factor']:.3f}"
                if status.get("profit_factor") is not None
                else "N/A"
            ),
            "Maximum drawdown": (
                f"{status.get('maximum_drawdown_pct', 0):.2f}%"
            ),
            "Status": status_label,
        }
    )

st.dataframe(
    rows,
    hide_index=True,
    alt="Four existing and three independent research paper portfolios",
)

st.subheader(HIGH_FREQUENCY_STRATEGY)
st.caption(
    "Isolated $8 paper account; existing TOP LOSERS trailing logic and risk "
    "parameters; up to 50 positions; live trading is disabled."
)
experiment = read_high_frequency_status(
    CONFIG,
    original_risk=RISK,
    original_broker=BROKER,
)
if not experiment or not experiment.get("initialized"):
    st.info(
        "The experiment has not started yet. Its separate account initializes "
        "when the paper engine starts."
    )
else:
    if engine_pid() and RUNTIME.get_mode() == "paper":
        experiment_status = (
            "Paused"
            if RUNTIME.get_status() == "paused"
            else "Running (paper)"
            if RUNTIME.get_status() == "running"
            else "Protecting open paper positions"
        )
    else:
        experiment_status = "Stopped (paper records preserved)"
    st.caption(
        f"Status: {experiment_status} · Started {experiment['experiment_started_at']} · "
        f"Live orders: disabled"
    )
    with st.container(horizontal=True):
        st.metric(
            "Starting capital",
            f"${experiment['starting_capital']:.2f}",
            border=True,
        )
        st.metric(
            "Current equity",
            f"${experiment['current_equity']:.4f}",
            border=True,
        )
        st.metric(
            "Available margin",
            f"${experiment['available_margin']:.4f}",
            border=True,
        )
        st.metric(
            "Open positions",
            f"{experiment['position_count']} / {experiment['max_positions']}",
            border=True,
        )
        st.metric(
            "Total allocated margin",
            f"${experiment['margin_exposure']:.4f}",
            border=True,
        )
        st.metric(
            "Remaining available margin",
            f"${experiment['available_margin']:.4f}",
            border=True,
        )
        st.metric(
            "Total portfolio exposure",
            f"${experiment['notional_exposure']:.4f}",
            border=True,
        )
        st.metric(
            "Completed trades",
            str(experiment["completed_trades"]),
            border=True,
        )
    with st.container(horizontal=True):
        st.metric("Win rate", f"{experiment['win_rate_pct']:.1f}%", border=True)
        st.metric(
            "Net realized P&L",
            f"${experiment['net_realized_pnl']:.4f}",
            border=True,
        )
        st.metric(
            "Unrealized P&L",
            f"${experiment['unrealized_pnl']:.4f}",
            border=True,
        )
        st.metric(
            "Profit factor",
            (
                f"{experiment['profit_factor']:.3f}"
                if experiment["profit_factor"] is not None
                else "N/A"
            ),
            border=True,
        )
        st.metric(
            "Maximum drawdown",
            f"{experiment['maximum_drawdown_pct']:.2f}%",
            border=True,
        )
    with st.container(horizontal=True):
        st.metric(
            "Average win",
            (
                f"${experiment['average_win']:.4f}"
                if experiment["average_win"] is not None
                else "N/A"
            ),
            border=True,
        )
        st.metric(
            "Average loss",
            (
                f"${experiment['average_loss']:.4f}"
                if experiment["average_loss"] is not None
                else "N/A"
            ),
            border=True,
        )
        st.metric(
            "Trades per day",
            f"{experiment['trades_per_day']:.2f}",
            border=True,
        )
        st.metric(
            "Estimated expenses",
            f"${experiment['estimated_expenses']:.4f}",
            border=True,
        )
        st.metric(
            "Known trading P&L (provisional)",
            f"${experiment['provisional_known_trading_pnl']:.4f}",
            border=True,
        )
        st.metric(
            "Signals detected / accepted / rejected",
            (
                f"{experiment['signals_detected']} / "
                f"{experiment['signals_accepted']} / "
                f"{experiment['signals_rejected']}"
            ),
            border=True,
        )
    st.caption(
        f"Duplicate same-candle signals suppressed: "
        f"{experiment['duplicate_signals_suppressed']}; signals with uncertain "
        f"restart recovery: {experiment['signals_unresolved_after_restart']}."
    )
    if experiment["expense_unknown_trades"] or experiment["accounting_provisional_trades"]:
        st.warning(
            f"PROVISIONAL: "
            f"{experiment['accounting_provisional_trades']} trade(s) in the "
            f"High-Frequency Paper Experiment have unresolved funding; "
            f"{experiment['expense_unknown_trades']} trade(s) lack estimated "
            "expenses. Reported P&L is not fully verified."
        )
        reconciliation_rows = [
            {
                "Trade ID": item["trade_id"],
                "Status": item.get("status") or "MISSING DATA",
                "Last attempt": item.get("last_attempt_at") or "Not attempted",
                "Attempts": item.get("attempt_count") or 0,
                "Reason": item.get("reason") or "Exchange funding history unavailable",
            }
            for item in experiment.get("funding_reconciliation", [])
        ]
        if reconciliation_rows:
            st.dataframe(
                reconciliation_rows,
                hide_index=True,
                alt="Funding reconciliation state for provisional high-frequency paper trades",
            )

    positions = [
        {
            "Symbol": item["symbol"],
            "Entry": item["entry_price"],
            "Current price": item["current_price"],
            "Margin": item["margin"],
            "Trailing active": "Yes" if item["trailing_active"] else "No",
            "Trailing stop": item["trailing_stop_price"],
            "Emergency stop": item["emergency_stop_price"],
        }
        for item in experiment["positions"]
    ]
    st.dataframe(
        positions,
        hide_index=True,
        alt="High-frequency paper positions and their protective trailing and emergency stops",
    )
    recent_trades = [
        {
            "Closed": item["closed_at"],
            "Symbol": item["symbol"],
            "Entry": item["entry"],
            "Exit": item["exit"],
            "Net P&L": item["net_pnl"],
            "Estimated expenses": item["estimated_expenses"],
            "Funding status": item["funding_status"],
            "Accounting status": item["accounting_status"],
        }
        for item in experiment["recent_trades"]
    ]
    st.dataframe(
        recent_trades,
        hide_index=True,
        alt="Recent completed trades from the separate high-frequency paper account",
    )

    comparison = experiment.get("comparison")
    if comparison:
        def display_value(value, suffix=""):
            return f"{value:.2f}{suffix}" if value is not None else "N/A"

        comparison_rows = []
        for name, metrics in (
            ("Original paper portfolio", comparison["original"]),
            ("High-frequency paper experiment", comparison["experiment"]),
        ):
            comparison_rows.append(
                {
                    "Portfolio": name,
                    "Completed trades": metrics["completed_trades"],
                    "Trades per day": display_value(metrics["trades_per_day"]),
                    "Win rate": display_value(metrics["win_rate_pct"], "%"),
                    "Average win": (
                        f"${metrics['average_win']:.4f}"
                        if metrics["average_win"] is not None
                        else "N/A"
                    ),
                    "Average loss": (
                        f"${metrics['average_loss']:.4f}"
                        if metrics["average_loss"] is not None
                        else "N/A"
                    ),
                    "Net return": display_value(metrics["return_pct"], "%"),
                    "Known P&L with unknown funding": (
                        f"${metrics['provisional_known_trading_pnl']:.4f}"
                    ),
                    "Profit factor": display_value(metrics["profit_factor"]),
                    "Maximum drawdown": display_value(
                        metrics["maximum_drawdown_pct"], "%"
                    ),
                    "Estimated expenses": f"${metrics['estimated_expenses']:.4f}",
                    "P&L / average margin": display_value(
                        metrics["exposure_adjusted_pnl_pct"], "%"
                    ),
                    "Cost status": (
                        "Complete"
                        if metrics["net_pnl_complete"]
                        and not metrics["expense_unknown_trades"]
                        else "Provisional / incomplete"
                    ),
                }
            )
        st.markdown("**Same forward period comparison**")
        st.dataframe(
            comparison_rows,
            hide_index=True,
            alt="Original and experimental paper portfolios compared over the same forward period",
        )
        st.caption(
            f"Comparison starts {comparison['period_start']} UTC. "
            "Exposure-adjusted P&L is net realized P&L divided by average deployed "
            "margin; it is descriptive, not a risk-adjusted return. "
            f"Overlapping trades: {comparison['overlap']['overlapping_trade_pairs']} "
            f"pair(s), including "
            f"{comparison['overlap']['same_symbol_overlapping_pairs']} same-symbol "
            "pair(s). High-correlation open-position snapshots above the configured "
            f"threshold: {comparison['overlap']['high_correlation_snapshot_pairs']}; "
            f"unreadable correlation snapshots: "
            f"{comparison['overlap']['unreadable_correlation_snapshots']}. "
            "these correlated observations are not independent evidence. Overlap "
            "uses closed trade intervals because the original paper account does not "
            "retain a complete signal ledger. Known trading P&L with unresolved "
            "funding is shown separately and is excluded from net P&L."
        )

st.caption(
    "E, F, and G use isolated paper capital. Historical test results are research "
    "only; none is validated for live execution or automatically promoted."
)
for strategy, label in research_labels.items():
    status = research_status[strategy]
    latest = status.get("latest_signal")
    with st.expander(f"{label} · {status.get('status', 'BLOCKED')}"):
        st.write(
            "Latest decision: "
            + (
                f"{latest['disposition']} at {latest['observed_at']} "
                f"for {', '.join(latest['symbols'])}."
                if latest
                else "No persisted observations yet."
            )
        )
        if latest and latest.get("reasons"):
            st.write("Reason: " + "; ".join(latest["reasons"]))
        if status.get("open_position"):
            position = status["open_position"]
            st.write(
                f"Open paper position: {position['direction']} · "
                f"{', '.join(position['symbols'])} · entry {position['opened_at']}."
            )
        if status.get("last_error"):
            st.warning(status["last_error"])
        st.caption(
            "Forward results include estimated fees, spread, and slippage. "
            "Funding is reported separately when genuine exchange history is available."
        )
        with st.expander("Frozen configuration hash and stored data"):
            st.code(status.get("config_sha256", "not initialized"), language="text")
            st.write(
                f"Persisted signal observations: {status.get('signal_observations', 0)}"
            )
            st.write(
                f"Genuine candles stored: {status.get('stored_genuine_candles', 0)}"
            )

st.markdown("**Validation status**")
store = BingXHistoryStore()
report = store.latest_report()
if report:
    verdict = report["verdict"]
    if verdict == "INSUFFICIENT EVIDENCE":
        st.warning("Historical validation: insufficient evidence")
    elif verdict == "NEITHER STRATEGY PASSED VALIDATION":
        st.error("Historical validation: neither strategy passed")
    else:
        st.success(f"Historical validation: {verdict}")
    period = report["period"]
    st.caption(
        f"Out-of-sample: {period['start']} to {period['end']} UTC."
        " Results are research only and do not activate a strategy."
    )
else:
    st.info(
        "No completed historical validation report is stored. "
        "This does not indicate that a paper portfolio is profitable."
    )
store.connection.close()

with st.expander("Research-only validation details"):
    if report:
        validation_rows = []
        for strategy in VARIANTS:
            test = (
                report.get("strategies", {})
                .get(strategy, {})
                .get("out_of_sample")
            )
            validation_rows.append(
                {
                    "Variant": strategy,
                    "Completed trades": (
                        test["completed_trades"] if test else "Not tested"
                    ),
                    "Net P&L": (
                        f"${test['net_pnl']:.4f}" if test else "N/A"
                    ),
                    "Profit factor": (
                        f"{test['profit_factor']:.3f}"
                        if test and test["profit_factor"] is not None
                        else "N/A"
                    ),
                    "Maximum drawdown": (
                        f"{test['maximum_drawdown_pct']:.2f}%"
                        if test else "N/A"
                    ),
                }
            )
        st.dataframe(
            validation_rows,
            hide_index=True,
            alt="Historical out-of-sample validation for strategy variants",
        )
    else:
        st.write(
            "Run an explicit research action only; no strategy is automatically selected."
        )

research_report = next(
    (
        status.get("historical_report")
        for status in research_status.values()
        if status.get("historical_report")
    ),
    None,
)
if research_report:
    st.subheader("Comparable historical test")
    test_rows = []
    historical_a_d = research_report.get(
        "existing_a_d_oos_with_incremental_spread_assumption", {}
    )
    for strategy in STRATEGIES:
        metrics = historical_a_d.get(strategy, {})
        test_rows.append(
            {
                "Strategy": strategy,
                "Completed trades": (
                    str(metrics["completed_trades"])
                    if metrics.get("completed_trades") is not None
                    else "N/A"
                ),
                "Win rate": (
                    f"{metrics['win_rate_pct']:.1f}%"
                    if metrics.get("win_rate_pct") is not None
                    else "N/A"
                ),
                "Gross P&L": (
                    f"${metrics['gross_pnl']:.4f}"
                    if metrics.get("gross_pnl") is not None
                    else "N/A"
                ),
                "Estimated expenses": (
                    f"${metrics['estimated_expenses']:.4f}"
                    if metrics.get("estimated_expenses") is not None
                    else "N/A"
                ),
                "Net P&L": (
                    f"${metrics['net_pnl']:.4f}"
                    if metrics.get("net_pnl") is not None
                    else "N/A"
                ),
                "Profit factor": (
                    f"{metrics['profit_factor']:.3f}"
                    if metrics.get("profit_factor") is not None
                    else "N/A"
                ),
                "Maximum drawdown": (
                    f"{metrics['maximum_drawdown_pct']:.2f}%"
                    if metrics.get("maximum_drawdown_pct") is not None
                    else "N/A"
                ),
                "Status": "Existing A-D report + incremental spread sensitivity",
            }
        )

    e_result = research_report.get("new_strategies", {}).get(STRATEGY_E, {})
    e_metrics = e_result.get("exit_variants", {}).get(
        "E: ATR STOP + TREND REVERSAL", {}
    ).get("untouched_test", {})
    f_metrics = research_report.get("new_strategies", {}).get(
        STRATEGY_F, {}
    ).get("untouched_test", {})
    g_result = research_report.get("new_strategies", {}).get(STRATEGY_G, {})
    for strategy, label, metrics, status_label in (
        (STRATEGY_E, "E. Volatility-adjusted trend", e_metrics, "Calculated"),
        (STRATEGY_F, "F. BTC/ETH pairs", f_metrics, "Calculated"),
        (
            STRATEGY_G,
            "G. Short-term mean reversion",
            {},
            "Insufficient genuine 5m history",
        ),
    ):
        test_rows.append(
            {
                "Strategy": label,
                "Completed trades": (
                    str(metrics["completed_trades"])
                    if metrics.get("completed_trades") is not None
                    else "N/A"
                ),
                "Win rate": (
                    f"{metrics['win_rate_pct']:.1f}%"
                    if metrics.get("win_rate_pct") is not None
                    else "N/A"
                ),
                "Gross P&L": (
                    f"${metrics['gross_pnl']:.4f}"
                    if metrics.get("gross_pnl") is not None
                    else "N/A"
                ),
                "Estimated expenses": (
                    f"${metrics['estimated_expenses']:.4f}"
                    if metrics.get("estimated_expenses") is not None
                    else "N/A"
                ),
                "Net P&L": (
                    f"${metrics['net_pnl']:.4f}"
                    if metrics.get("net_pnl") is not None
                    else "N/A"
                ),
                "Profit factor": (
                    f"{metrics['profit_factor']:.3f}"
                    if metrics.get("profit_factor") is not None
                    else "N/A"
                ),
                "Maximum drawdown": (
                    f"{metrics['maximum_drawdown_pct']:.2f}%"
                    if metrics.get("maximum_drawdown_pct") is not None
                    else "N/A"
                ),
                "Status": (
                    status_label
                    if strategy != STRATEGY_G
                    else (
                        f"{status_label}: {g_result.get('reason', 'data unavailable')}"
                    )
                ),
            }
        )
    st.dataframe(
        test_rows,
        hide_index=True,
        alt="Seven strategies on the shared untouched historical test window",
    )
    st.caption(
        f"Untouched test window: "
        f"UTC "
        f"{datetime.fromtimestamp(research_report['period']['untouched_test_start_ms'] / 1000, timezone.utc):%Y-%m-%d %H:%M} "
        f"to {datetime.fromtimestamp(research_report['period']['untouched_test_end_ms'] / 1000, timezone.utc):%Y-%m-%d %H:%M}. "
        "A–D include a stated incremental spread sensitivity; cached OHLCV "
        "does not supply historical funding. This is exploratory, not proof of edge."
    )
