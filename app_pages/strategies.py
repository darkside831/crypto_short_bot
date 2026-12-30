import streamlit as st
from datetime import datetime, timezone

from app_support import CONFIG
from crypto_short_bot.history import TradeHistory
from crypto_short_bot.strategy_comparison import (
    BingXHistoryStore,
    VARIANTS,
)
from crypto_short_bot.strategy_forward import (
    STRATEGIES,
    STRATEGY_DATABASES,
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
