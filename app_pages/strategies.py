import pandas as pd
import streamlit as st

from app_support import (
    BROKER,
    CONFIG,
    RISK,
    render_cloud_plus5_card,
)
from crypto_short_bot.engine_process import engine_pid
from crypto_short_bot.research_portfolio import read_research_status
from crypto_short_bot.research_strategies import STRATEGY_E, STRATEGY_F, STRATEGY_G
from crypto_short_bot.strategy_forward import (
    AGGRESSIVE_PAPER_STRATEGY,
    HIGH_FREQUENCY_STRATEGY,
    PLUS5_FORWARD_LABEL,
    SHADOW_STRATEGIES,
    STRATEGIES,
    read_aggressive_status,
    read_forward_status,
    read_high_frequency_status,
    read_plus5_status,
    read_shadow_status,
)
from crypto_short_bot.storage import REMOTE_DASHBOARD


st.caption(
    "GitHub Cloud Plus5 is an isolated paper simulation; local portfolios are "
    "shown separately."
)
render_cloud_plus5_card()

plus5_status = read_plus5_status(CONFIG)
if plus5_status:
    st.subheader("Local Plus5 paper portfolio")
    local_engine_status = (
        "Running"
        if engine_pid()
        else "Stopped · Cloud simulation continues independently"
    )
    st.caption(
        f"Local paper engine: {local_engine_status} · "
        "separate database; live trading disabled."
    )
    with st.container(horizontal=True):
        st.metric("Open positions", plus5_status["position_count"], border=True)
        st.metric("Closed trades", plus5_status["completed_trades"], border=True)
        st.metric("Win rate", f"{plus5_status['win_rate_pct']:.1f}%", border=True)
        st.metric("Net P&L", f"${plus5_status['net_pnl']:.4f}", border=True)
else:
    st.caption("The local Plus5 portfolio is not initialized.")

forward = read_forward_status(CONFIG)
core_rows = []
for strategy in STRATEGIES:
    status = forward.get(strategy)
    if status:
        core_rows.append(
            {
                "Portfolio": strategy,
                "Status": (
                    "Monitoring"
                    if not status["entry_block_reason"]
                    and not status["daily_loss_limit_reached"]
                    else "Trading blocked"
                ),
                "Open positions": status["position_count"],
                "Closed trades": status["completed_trades"],
                "Win rate": f"{status['win_rate_pct']:.1f}%",
                "Net P&L": f"${status['net_pnl']:.4f}",
            }
        )
if core_rows:
    st.subheader("Core local paper portfolios")
    st.dataframe(
        pd.DataFrame(core_rows),
        hide_index=True,
        alt="Status and realized results for the core local paper portfolios",
    )

with st.expander(
    "Advanced / Disabled Experiments",
    expanded=False,
    on_change="rerun",
) as advanced:
    if advanced.open:
        research = read_research_status(CONFIG)
        experiment = read_high_frequency_status(
            CONFIG,
            original_risk=RISK,
            original_broker=BROKER,
        )
        shadows = read_shadow_status(CONFIG)
        aggressive = read_aggressive_status(CONFIG)

        rows = []
        for strategy, label in (
            (STRATEGY_E, "E · Volatility-adjusted trend"),
            (STRATEGY_F, "F · BTC/ETH pairs"),
            (STRATEGY_G, "G · Short-term mean reversion"),
        ):
            status = research.get(strategy, {})
            rows.append(
                {
                    "Experiment": label,
                    "Status": status.get("status", "Not initialized"),
                    "Closed trades": status.get("completed_trades", 0),
                    "Net P&L": (
                        f"${status['net_pnl_known_costs']:.4f}"
                        if status.get("net_pnl_known_costs") is not None
                        else "N/A"
                    ),
                    "Last note": status.get("last_error") or "No current warning",
                }
            )

        rows.append(
            {
                "Experiment": HIGH_FREQUENCY_STRATEGY,
                "Status": (
                    "Monitoring"
                    if experiment and experiment.get("initialized")
                    else "Not initialized"
                ),
                "Closed trades": (
                    experiment.get("completed_trades", 0) if experiment else 0
                ),
                "Net P&L": (
                    f"${experiment['net_realized_pnl']:.4f}"
                    if experiment and experiment.get("initialized")
                    else "N/A"
                ),
                "Last note": "Separate paper experiment",
            }
        )

        for strategy in SHADOW_STRATEGIES:
            status = shadows.get(strategy)
            rows.append(
                {
                    "Experiment": strategy,
                    "Status": (
                        "Not initialized"
                        if not status
                        else "Trading blocked"
                        if status["entry_block_reason"]
                        else "Monitoring"
                    ),
                    "Closed trades": status["completed_trades"] if status else 0,
                    "Net P&L": (
                        f"${status['net_pnl']:.4f}" if status else "N/A"
                    ),
                    "Last note": (
                        status["entry_block_reason"]
                        if status and status["entry_block_reason"]
                        else "Separate shadow portfolio"
                    ),
                }
            )

        rows.append(
            {
                "Experiment": AGGRESSIVE_PAPER_STRATEGY,
                "Status": (
                    "Not initialized"
                    if not aggressive
                    else "Trading blocked"
                    if aggressive["entry_block_reason"]
                    else "Monitoring"
                ),
                "Closed trades": (
                    aggressive["completed_trades"] if aggressive else 0
                ),
                "Net P&L": (
                    f"${aggressive['net_pnl']:.4f}" if aggressive else "N/A"
                ),
                "Last note": (
                    aggressive["entry_block_reason"]
                    if aggressive and aggressive["entry_block_reason"]
                    else "Isolated paper experiment"
                ),
            }
        )
        st.dataframe(
            pd.DataFrame(rows),
            hide_index=True,
            alt="Status of disabled or isolated strategy research experiments",
        )
        if REMOTE_DASHBOARD:
            st.caption(
                "Remote Linux snapshots are read-only. GitHub Cloud Plus5 sync "
                "above does not use SSH and does not affect this view."
            )
