import streamlit as st
from datetime import datetime, timezone
import pandas as pd
import plotly.graph_objects as go

from app_support import BROKER, CONFIG, RISK, RUNTIME
from crypto_short_bot.history import TradeHistory
from crypto_short_bot.engine_process import engine_pid, engine_status
from crypto_short_bot.strategy_comparison import (
    BingXHistoryStore,
    VARIANTS,
)
from crypto_short_bot.strategy_forward import (
    HIGH_FREQUENCY_STRATEGY,
    STRATEGIES,
    STRATEGY_DATABASES,
    SHADOW_DATABASES,
    SHADOW_STRATEGIES,
    PLUS5_FORWARD_DATABASE,
    PLUS5_FORWARD_LABEL,
    read_shadow_status,
    AGGRESSIVE_PAPER_STRATEGY,
    read_aggressive_status,
    read_high_frequency_status,
    read_forward_status,
    read_plus5_status,
)
from crypto_short_bot.research_portfolio import read_research_status
from crypto_short_bot.research_strategies import (
    STRATEGY_E,
    STRATEGY_F,
    STRATEGY_G,
)
from crypto_short_bot.github_plus5_store import read_cloud_plus5_metrics
from crypto_short_bot.github_research_store import list_imported_snapshots
from crypto_short_bot.dashboard_data import (
    forward_portfolio_trade_data,
    portfolio_signal_counts,
    realized_pnl_curve,
    rejection_reasons,
)
from crypto_short_bot.storage import data_path


st.caption("Forward-paper portfolios are actual simulated trades; historical research is separate.")

engine_snapshot = RUNTIME.dashboard_status()
strategy_engine_status = engine_status(
    engine_pid(),
    RUNTIME.get_status(),
    engine_snapshot.get("bot_status", "stopped"),
    heartbeat_age_seconds=RUNTIME.heartbeat_age_seconds(),
    heartbeat_timeout_seconds=float(CONFIG.get("heartbeat_timeout_seconds", 180)),
)
st.metric("Paper engine", strategy_engine_status, border=True)

forward = read_forward_status(CONFIG)
plus5_status = read_plus5_status(CONFIG)
plus5_settings = CONFIG.get("plus5_net_roi_forward", {})
cloud_plus5_snapshot = next(
    (
        snapshot
        for snapshot in list_imported_snapshots()
        if snapshot.get("plus5_path") is not None
    ),
    None,
)
cloud_plus5_metrics = (
    read_cloud_plus5_metrics(cloud_plus5_snapshot["plus5_path"])
    if cloud_plus5_snapshot
    else None
)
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

if plus5_status:
    plus5_history = TradeHistory(PLUS5_FORWARD_DATABASE)
    plus5_stats = plus5_history.statistics()
    plus5_history.connection.close()
    rows.append({
        "Portfolio": PLUS5_FORWARD_LABEL,
        "Completed trades": plus5_status["completed_trades"],
        "Wins": plus5_stats["winning_trades"],
        "Losses": plus5_stats["losing_trades"],
        "Win rate": f"{plus5_status['win_rate_pct']:.1f}%",
        "Net P&L": f"${plus5_status['net_pnl']:.4f}",
        "Profit factor": (
            f"{plus5_status['profit_factor']:.3f}"
            if plus5_status["profit_factor"] is not None
            else "N/A"
        ),
        "Maximum drawdown": f"{plus5_status['maximum_drawdown_pct']:.2f}%",
        "Status": (
            "Disabled"
            if not plus5_status["enabled"]
            else "Trading blocked"
            if plus5_status["entry_block_reason"]
            or plus5_status["daily_loss_limit_reached"]
            else "Monitoring"
        ),
    })
else:
    rows.append({
        "Portfolio": PLUS5_FORWARD_LABEL,
        "Completed trades": 0,
        "Wins": 0,
        "Losses": 0,
        "Win rate": "N/A",
        "Net P&L": "$0.0000",
        "Profit factor": "N/A",
        "Maximum drawdown": "N/A",
        "Status": (
            "Enabled; waiting for engine initialization"
            if plus5_settings.get("enabled", False)
            else "Disabled"
        ),
    })

if cloud_plus5_metrics:
    rows.append({
        "Portfolio": "Plus5 cloud simulation (GitHub)",
        "Completed trades": cloud_plus5_metrics["completed_trades"],
        "Wins": cloud_plus5_metrics["wins"],
        "Losses": cloud_plus5_metrics["losses"],
        "Win rate": f"{cloud_plus5_metrics['win_rate_pct']:.1f}%",
        "Net P&L": f"${cloud_plus5_metrics['net_pnl_before_funding']:.4f}",
        "Profit factor": (
            f"{cloud_plus5_metrics['profit_factor']:.3f}"
            if cloud_plus5_metrics["profit_factor"] is not None
            else "N/A"
        ),
        "Maximum drawdown": f"{cloud_plus5_metrics['maximum_drawdown_pct']:.2f}%",
        "Status": (
            "Read-only cloud paper snapshot · funding excluded · "
            f"{cloud_plus5_metrics['last_scan_status']}"
        ),
    })

research_status = read_research_status(CONFIG)
research_labels = {
    STRATEGY_E: "E. Volatility-adjusted trend",
    STRATEGY_F: "F. BTC/ETH pairs",
    STRATEGY_G: "G. Short-term mean reversion",
}

st.subheader("Forward portfolio activity monitor")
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

if not plus5_status:
    activity_rows.append({
        "Strategy": PLUS5_FORWARD_LABEL,
        "Status": (
            "NOT INITIALIZED"
            if plus5_settings.get("enabled", False)
            else "DISABLED"
        ),
        "Last successful scan": "No forward database",
        "Signals detected": 0,
        "Signals accepted": 0,
        "Signals rejected": 0,
        "Open positions": 0,
        "Completed trades": 0,
        "Exact inactivity reason": (
            "Waiting for paper-engine initialization"
            if plus5_settings.get("enabled", False)
            else "Forward portfolio disabled in configuration"
        ),
    })
else:
    plus5_blocked_reason = (
        plus5_status.get("entry_block_reason")
        or plus5_status.get("latest_entry_rejection_reason")
    )
    if not plus5_status["enabled"]:
        plus5_activity_status = "DISABLED"
    elif plus5_status["entry_block_reason"] or plus5_status["daily_loss_limit_reached"]:
        plus5_activity_status = "BLOCKED BY RISK"
    elif plus5_status["position_count"] > 0:
        plus5_activity_status = "ACTIVE"
    elif strategy_engine_status != "RUNNING":
        plus5_activity_status = f"ENGINE {strategy_engine_status}"
    else:
        plus5_activity_status = "WAITING FOR SIGNAL"
    activity_rows.append({
        "Strategy": PLUS5_FORWARD_LABEL,
        "Status": plus5_activity_status,
        "Last successful scan": (
            plus5_status.get("latest_signal", {}).get("observed_at")
            if plus5_status.get("latest_signal")
            else "No signal scan recorded"
        ),
        "Signals detected": plus5_status.get("market_observations", 0),
        "Signals accepted": plus5_status.get("entries_approved", 0),
        "Signals rejected": plus5_status.get("entries_rejected", 0),
        "Open positions": plus5_status["position_count"],
        "Completed trades": plus5_status["completed_trades"],
        "Exact inactivity reason": (
            plus5_blocked_reason or "Evaluating qualifying signals"
        ),
    })

if cloud_plus5_metrics:
    activity_rows.append({
        "Strategy": "Plus5 cloud simulation (GitHub)",
        "Status": f"READ-ONLY SNAPSHOT · {cloud_plus5_metrics['last_scan_status']}",
        "Last successful scan": cloud_plus5_metrics["last_scan_at"] or "No scan recorded",
        "Signals detected": cloud_plus5_metrics["observations"],
        "Signals accepted": cloud_plus5_metrics["entries_approved"],
        "Signals rejected": cloud_plus5_metrics["entries_rejected"],
        "Open positions": cloud_plus5_metrics["position_count"],
        "Completed trades": cloud_plus5_metrics["completed_trades"],
        "Exact inactivity reason": (
            cloud_plus5_metrics["last_error"]
            or "Imported GitHub paper snapshot; not a live dashboard connection"
        ),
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
    alt="Activity and rejection status for strategies A through G and the +5% Net ROI portfolio",
)

st.subheader(PLUS5_FORWARD_LABEL)
if plus5_status is None:
    if plus5_settings.get("enabled", False):
        st.info(
            "The isolated +5% Net ROI portfolio is enabled and will initialize "
            "when the paper engine starts. Live trading remains disabled."
        )
    else:
        st.caption("The isolated +5% Net ROI portfolio is disabled.")
else:
    with st.container(border=True):
        st.caption(
            f"Portfolio status: {strategy_engine_status}. "
            "Bearish Continuation only · "
            f"BTC 1H bearish {'required' if plus5_status['require_btc_1h_bearish'] else 'not required'} · "
            f"15m RSI {plus5_status['minimum_15m_rsi']:.0f}–"
            f"{plus5_status['maximum_15m_rsi']:.0f} · "
            f"{plus5_status['leverage']}x leverage · fixed +"
            f"{plus5_status['gross_take_profit_pct']:.1f}% / −"
            f"{plus5_status['gross_stop_loss_pct']:.1f}% gross-ROI exits · "
            "trailing stop disabled · live trading disabled."
        )
        with st.container(horizontal=True):
            st.metric("Open positions", plus5_status["position_count"], border=True)
            st.metric("Completed trades", plus5_status["completed_trades"], border=True)
            st.metric(
                "Win rate",
                f"{plus5_status['win_rate_pct']:.1f}%",
                border=True,
            )
            st.metric("Net P&L", f"${plus5_status['net_pnl']:.4f}", border=True)

st.subheader("GitHub cloud Plus5 (read-only snapshot)")
if cloud_plus5_metrics:
    st.caption(
        f"Imported snapshot {cloud_plus5_snapshot['snapshot_id']} · "
        f"last scan {cloud_plus5_metrics['last_scan_at'] or 'not recorded'} · "
        "paper-only 2x simulation · P&L includes configured fees and slippage; "
        "funding is unavailable and excluded. This is separate from the local "
        "Plus5 portfolio."
    )
    with st.container(horizontal=True):
        st.metric("Cloud open positions", cloud_plus5_metrics["position_count"], border=True)
        st.metric("Cloud completed trades", cloud_plus5_metrics["completed_trades"], border=True)
        st.metric("Cloud win rate", f"{cloud_plus5_metrics['win_rate_pct']:.1f}%", border=True)
        st.metric(
            "Cloud net P&L before funding",
            f"${cloud_plus5_metrics['net_pnl_before_funding']:.4f}",
            border=True,
        )
else:
    st.caption(
        "No verified GitHub Plus5 snapshot is imported. Run "
        "`python -m crypto_short_bot.sync_cloud_data --from-github "
        "--repository OWNER/REPOSITORY` after a workflow run."
    )

st.subheader("Strategy performance")
performance_rows = []
for strategy in STRATEGIES:
    status = forward.get(strategy)
    if status:
        performance_rows.append({
            "Portfolio": strategy,
            "Net P&L": float(status["net_pnl"]),
            "Profit factor": (
                float(status["profit_factor"])
                if status["profit_factor"] is not None
                else None
            ),
            "Maximum drawdown": float(status["maximum_drawdown_pct"]),
            "Completed trades": int(status["completed_trades"]),
            "View": "Forward paper",
        })
if plus5_status:
    performance_rows.append({
        "Portfolio": PLUS5_FORWARD_LABEL,
        "Net P&L": float(plus5_status["net_pnl"]),
        "Profit factor": (
            float(plus5_status["profit_factor"])
            if plus5_status["profit_factor"] is not None
            else None
        ),
        "Maximum drawdown": float(plus5_status["maximum_drawdown_pct"]),
        "Completed trades": int(plus5_status["completed_trades"]),
        "View": "Isolated forward paper",
    })
if cloud_plus5_metrics:
    performance_rows.append({
        "Portfolio": "Plus5 cloud simulation (GitHub)",
        "Net P&L": float(cloud_plus5_metrics["net_pnl_before_funding"]),
        "Profit factor": (
            float(cloud_plus5_metrics["profit_factor"])
            if cloud_plus5_metrics["profit_factor"] is not None
            else None
        ),
        "Maximum drawdown": float(cloud_plus5_metrics["maximum_drawdown_pct"]),
        "Completed trades": int(cloud_plus5_metrics["completed_trades"]),
        "View": "Read-only GitHub paper snapshot; funding excluded",
    })
for strategy, label in research_labels.items():
    status = research_status[strategy]
    performance_rows.append({
        "Portfolio": label,
        "Net P&L": float(status.get("net_pnl_known_costs", 0.0)),
        "Profit factor": (
            float(status["profit_factor"])
            if status.get("profit_factor") is not None
            else None
        ),
        "Maximum drawdown": float(status.get("maximum_drawdown_pct", 0.0)),
        "Completed trades": int(status.get("completed_trades", 0)),
        "View": "Forward research",
    })

shadows = read_shadow_status(CONFIG)
for strategy in SHADOW_STRATEGIES:
    status = shadows.get(strategy)
    if status:
        performance_rows.append({
            "Portfolio": strategy,
            "Net P&L": float(status["net_pnl"]),
            "Profit factor": (
                float(status["profit_factor"])
                if status["profit_factor"] is not None
                else None
            ),
            "Maximum drawdown": float(status["maximum_drawdown_pct"]),
            "Completed trades": int(status["completed_trades"]),
            "View": "Forward shadow",
        })
experiment = read_high_frequency_status(
    CONFIG,
    original_risk=RISK,
    original_broker=BROKER,
)
aggressive = read_aggressive_status(CONFIG)
if experiment:
    performance_rows.append({
        "Portfolio": "HIGH-FREQUENCY PAPER EXPERIMENT",
        "Net P&L": float(experiment["net_realized_pnl"]),
        "Profit factor": (
            float(experiment["profit_factor"])
            if experiment["profit_factor"] is not None
            else None
        ),
        "Maximum drawdown": float(experiment["maximum_drawdown_pct"]),
        "Completed trades": int(experiment["completed_trades"]),
        "View": "Forward shadow",
    })
if aggressive:
    performance_rows.append({
        "Portfolio": AGGRESSIVE_PAPER_STRATEGY,
        "Net P&L": float(aggressive["net_pnl"]),
        "Profit factor": (
            float(aggressive["profit_factor"])
            if aggressive["profit_factor"] is not None
            else None
        ),
        "Maximum drawdown": float(aggressive["maximum_drawdown_pct"]),
        "Completed trades": int(aggressive["completed_trades"]),
        "View": "Forward aggressive",
    })

performance_frame = pd.DataFrame(performance_rows)
if not performance_frame.empty:
    left, right = st.columns(2)
    with left:
        net_fig = go.Figure(go.Bar(
            x=performance_frame["Net P&L"],
            y=performance_frame["Portfolio"],
            orientation="h",
            marker_color=[
                "#16A34A" if value >= 0 else "#DC2626"
                for value in performance_frame["Net P&L"]
            ],
            customdata=performance_frame["View"],
            hovertemplate="%{y}<br>%{customdata}<br>Net P&L: $%{x:.6f}<extra></extra>",
        ))
        net_fig.update_layout(
            template="plotly_white",
            height=420,
            margin={"l": 20, "r": 20, "t": 20, "b": 20},
            xaxis_title="USDT",
            yaxis={"categoryorder": "total ascending"},
        )
        st.plotly_chart(
            net_fig,
            width="stretch",
            config={"displayModeBar": False, "responsive": True},
            alt="Net realized P&L by forward and research portfolio",
        )
    with right:
        drawdown_fig = go.Figure(go.Bar(
            x=performance_frame["Portfolio"],
            y=performance_frame["Maximum drawdown"],
            marker_color="#F59E0B",
            hovertemplate="%{x}<br>Max drawdown: %{y:.2f}%<extra></extra>",
        ))
        drawdown_fig.update_layout(
            template="plotly_white",
            height=420,
            margin={"l": 20, "r": 20, "t": 20, "b": 80},
            xaxis={"tickangle": -35},
            yaxis_title="Drawdown %",
        )
        st.plotly_chart(
            drawdown_fig,
            width="stretch",
            config={"displayModeBar": False, "responsive": True},
            alt="Maximum drawdown by forward and research portfolio",
        )

st.subheader("Equity and realized-P&L curves")
curve_paths = {}
for strategy, path in STRATEGY_DATABASES.items():
    curve_paths[strategy] = path
curve_paths[PLUS5_FORWARD_LABEL] = PLUS5_FORWARD_DATABASE
for strategy, path in SHADOW_DATABASES.items():
    curve_paths[strategy] = path
curve_paths["HIGH-FREQUENCY PAPER EXPERIMENT"] = data_path("high_frequency_paper.db")
curve_paths[AGGRESSIVE_PAPER_STRATEGY] = data_path("aggressive_paper.db")
selected_curves = st.multiselect(
    "Portfolios",
    list(curve_paths),
    default=list(curve_paths)[:3],
)
curve_range = st.segmented_control(
    "History",
    ["30d", "90d", "All"],
    default="All",
    key="strategy_equity_range",
)
equity_fig = go.Figure()
for selected in selected_curves:
    curve = realized_pnl_curve(curve_paths[selected])
    curve = curve.dropna(subset=["closed_at"])
    if curve.empty:
        continue
    if curve_range != "All":
        latest = curve["closed_at"].max()
        days = int(curve_range.replace("d", ""))
        curve = curve[curve["closed_at"] >= latest - pd.Timedelta(days=days)]
    equity_fig.add_trace(go.Scatter(
        x=curve["closed_at"],
        y=curve["cumulative_pnl"],
        mode="lines+markers",
        name=selected,
        hovertemplate="%{x|%Y-%m-%d %H:%M UTC}<br>Cumulative P&L: $%{y:.6f}<extra></extra>",
    ))
equity_fig.update_layout(
    template="plotly_white",
    height=420,
    margin={"l": 20, "r": 20, "t": 20, "b": 20},
    yaxis_title="Cumulative realized P&L (USDT)",
    xaxis_title="UTC",
    hovermode="x unified",
)
st.plotly_chart(
    equity_fig,
    width="stretch",
    config={"displayModeBar": True, "responsive": True},
    alt="Cumulative realized P&L over time for the selected portfolios",
)

st.subheader("Signal acceptance")
signal_rows = []
for strategy, path in STRATEGY_DATABASES.items():
    counts = portfolio_signal_counts(path)
    signal_rows.append({"Portfolio": strategy, **counts})
signal_rows.append({
    "Portfolio": PLUS5_FORWARD_LABEL,
    **portfolio_signal_counts(PLUS5_FORWARD_DATABASE),
})
for strategy, path in SHADOW_DATABASES.items():
    counts = portfolio_signal_counts(path)
    signal_rows.append({"Portfolio": strategy, **counts})
signal_rows.append({
    "Portfolio": "HIGH-FREQUENCY PAPER EXPERIMENT",
    **portfolio_signal_counts(
        data_path("high_frequency_paper.db"),
    ),
})
aggressive_status = read_aggressive_status(CONFIG)
if aggressive_status:
    signal_rows.append({
        "Portfolio": AGGRESSIVE_PAPER_STRATEGY,
        "detected": aggressive_status["signals_detected"],
        "qualified": None,
        "accepted": aggressive_status["signals_accepted"],
        "rejected": aggressive_status["signals_rejected"],
    })
for strategy, label in research_labels.items():
    status = research_status[strategy]
    signal_rows.append({
        "Portfolio": label,
        "detected": int(status.get("signals_detected", status.get("signal_observations", 0))),
        "qualified": int(status.get("signals_qualified", 0)),
        "accepted": int(status.get("signals_accepted", 0)),
        "rejected": int(status.get("signals_rejected", 0)),
    })
signal_frame = pd.DataFrame(signal_rows)
selected_signal_portfolio = st.selectbox(
    "Signal portfolio",
    signal_frame["Portfolio"].tolist(),
    key="strategy_signal_portfolio",
)
selected_signal = signal_frame[
    signal_frame["Portfolio"] == selected_signal_portfolio
].iloc[0]
acceptance = (
    100.0 * float(selected_signal["accepted"])
    / float(selected_signal["detected"])
    if float(selected_signal["detected"]) > 0
    else 0.0
)
signal_fig = go.Figure(go.Bar(
    x=["Evaluated", "Qualified", "Accepted", "Rejected"],
    y=[
        selected_signal["detected"],
        selected_signal["qualified"],
        selected_signal["accepted"],
        selected_signal["rejected"],
    ],
    marker_color=["#94A3B8", "#2563EB", "#16A34A", "#DC2626"],
    hovertemplate="%{x}: %{y}<extra></extra>",
))
signal_fig.update_layout(
    template="plotly_white",
    height=300,
    margin={"l": 20, "r": 20, "t": 20, "b": 20},
)
st.plotly_chart(
    signal_fig,
    width="stretch",
    config={"displayModeBar": False, "responsive": True},
    alt="Evaluated signals by qualification, acceptance, and rejection for the selected portfolio",
)
st.caption(
    f"{selected_signal_portfolio}: "
    f"{int(selected_signal['accepted'])} accepted from "
    f"{int(selected_signal['detected'])} evaluated observations "
    f"({acceptance:.1f}% accepted)."
)

st.subheader("Rejection reasons")
rejection_frame_parts = []
for strategy, path in STRATEGY_DATABASES.items():
    part = rejection_reasons(path, "forward_observations")
    if not part.empty:
        part["Portfolio"] = strategy
        rejection_frame_parts.append(part)
plus5_rejections = rejection_reasons(
    PLUS5_FORWARD_DATABASE,
    "forward_observations",
)
if not plus5_rejections.empty:
    plus5_rejections["Portfolio"] = PLUS5_FORWARD_LABEL
    rejection_frame_parts.append(plus5_rejections)
for strategy, path in SHADOW_DATABASES.items():
    part = rejection_reasons(path, "forward_observations")
    if not part.empty:
        part["Portfolio"] = strategy
        rejection_frame_parts.append(part)
for strategy, label in research_labels.items():
    status = research_status[strategy]
    latest = status.get("latest_signal") or {}
    if latest.get("reasons"):
        part = pd.DataFrame({
            "reason": [str(reason) for reason in latest["reasons"]],
            "count": [1] * len(latest["reasons"]),
        })
        part["Portfolio"] = label
        rejection_frame_parts.append(part)
rejection_frame = (
    pd.concat(rejection_frame_parts, ignore_index=True)
    if rejection_frame_parts
    else pd.DataFrame(columns=["reason", "count", "Portfolio"])
)
if rejection_frame.empty:
    st.info("No recorded rejection reasons are available.")
else:
    rejection_portfolio = st.selectbox(
        "Rejection portfolio",
        sorted(rejection_frame["Portfolio"].unique()),
        key="strategy_rejection_portfolio",
    )
    selected_rejections = rejection_frame[
        rejection_frame["Portfolio"] == rejection_portfolio
    ].sort_values("count", ascending=False).head(12)
    rejection_fig = go.Figure(go.Bar(
        x=selected_rejections["count"],
        y=selected_rejections["reason"],
        orientation="h",
        marker_color="#DC2626",
        hovertemplate="%{y}: %{x}<extra></extra>",
    ))
    rejection_fig.update_layout(
        template="plotly_white",
        height=max(260, 28 * len(selected_rejections)),
        margin={"l": 20, "r": 20, "t": 20, "b": 20},
        yaxis={"categoryorder": "total ascending"},
    )
    st.plotly_chart(
        rejection_fig,
        width="stretch",
        config={"displayModeBar": False, "responsive": True},
        alt="Most common recorded signal rejection reasons for the selected portfolio",
    )

st.subheader("Win/loss distribution")
win_loss_rows = []
for strategy in STRATEGIES:
    status = forward.get(strategy)
    if status:
        db_path = STRATEGY_DATABASES[strategy]
        history = TradeHistory(db_path)
        history_stats = history.statistics()
        history.connection.close()
        win_loss_rows.append({
            "Portfolio": strategy,
            "Wins": int(history_stats["winning_trades"]),
            "Losses": int(history_stats["losing_trades"]),
        })
if plus5_status:
    plus5_history = TradeHistory(PLUS5_FORWARD_DATABASE)
    plus5_stats = plus5_history.statistics()
    plus5_history.connection.close()
    win_loss_rows.append({
        "Portfolio": PLUS5_FORWARD_LABEL,
        "Wins": int(plus5_stats["winning_trades"]),
        "Losses": int(plus5_stats["losing_trades"]),
    })
for strategy, label in research_labels.items():
    status = research_status[strategy]
    win_loss_rows.append({
        "Portfolio": label,
        "Wins": int(status.get("wins", 0)),
        "Losses": int(status.get("losses", 0)),
    })
for strategy in SHADOW_STRATEGIES:
    status = shadows.get(strategy)
    if status:
        path = SHADOW_DATABASES[strategy]
        history = TradeHistory(path)
        stats = history.statistics()
        history.connection.close()
        win_loss_rows.append({
            "Portfolio": strategy,
            "Wins": int(stats["winning_trades"]),
            "Losses": int(stats["losing_trades"]),
        })
if experiment:
    experiment_trades = forward_portfolio_trade_data(
        data_path("high_frequency_paper.db")
    )
    experiment_wins = 0
    experiment_losses = 0
    if not experiment_trades.empty and "net_pnl" in experiment_trades:
        known = experiment_trades["net_pnl"].dropna()
        experiment_wins = int((known > 0).sum())
        experiment_losses = int((known < 0).sum())
    win_loss_rows.append({
        "Portfolio": "HIGH-FREQUENCY PAPER EXPERIMENT",
        "Wins": experiment_wins,
        "Losses": experiment_losses,
    })
if aggressive_status:
    aggressive_trades = forward_portfolio_trade_data(
        data_path("aggressive_paper.db")
    )
    aggressive_wins = aggressive_losses = 0
    if not aggressive_trades.empty and "net_pnl" in aggressive_trades:
        known = aggressive_trades["net_pnl"].dropna()
        aggressive_wins = int((known > 0).sum())
        aggressive_losses = int((known < 0).sum())
    win_loss_rows.append({
        "Portfolio": AGGRESSIVE_PAPER_STRATEGY,
        "Wins": aggressive_wins,
        "Losses": aggressive_losses,
    })
win_loss_frame = pd.DataFrame(win_loss_rows)
if "Losses" not in win_loss_frame:
    win_loss_frame["Losses"] = 0
if not win_loss_frame.empty:
    win_loss_fig = go.Figure()
    win_loss_fig.add_trace(go.Bar(
        x=win_loss_frame["Portfolio"],
        y=win_loss_frame["Wins"],
        name="Winning trades",
        marker_color="#16A34A",
    ))
    win_loss_fig.add_trace(go.Bar(
        x=win_loss_frame["Portfolio"],
        y=win_loss_frame["Losses"],
        name="Losing trades",
        marker_color="#DC2626",
    ))
    win_loss_fig.update_layout(
        template="plotly_white",
        barmode="group",
        height=360,
        margin={"l": 20, "r": 20, "t": 20, "b": 80},
        xaxis={"tickangle": -35},
        yaxis_title="Completed trades",
        legend={"orientation": "h"},
    )
    st.plotly_chart(
        win_loss_fig,
        width="stretch",
        config={"displayModeBar": False, "responsive": True},
        alt="Winning and losing completed trades across paper portfolios",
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

st.subheader("AGGRESSIVE PAPER EXPERIMENT")
aggressive = read_aggressive_status(CONFIG)
if not aggressive:
    st.info(
        "The aggressive paper experiment has not initialized yet. "
        "It uses the exact Top Losers trailing strategy with a training-selected "
        "65-point entry threshold."
    )
else:
    st.caption(
        "Training-selected threshold: "
        f"{aggressive['minimum_entry_score']} points. "
        f"Selection basis: {aggressive['selection_basis']}."
    )
    with st.container(horizontal=True):
        st.metric("Starting capital", f"${aggressive['starting_capital']:.2f}", border=True)
        st.metric("Available capital", f"${aggressive['active_capital']:.4f}", border=True)
        st.metric("Reserved margin", f"${aggressive['reserved_margin']:.4f}", border=True)
        st.metric("Open positions", str(aggressive["position_count"]), border=True)
        st.metric("Completed trades", str(aggressive["completed_trades"]), border=True)
    with st.container(horizontal=True):
        st.metric("Net P&L", f"${aggressive['net_pnl']:.4f}", border=True)
        st.metric(
            "Unrealized P&L",
            f"${aggressive['unrealized_pnl']:.4f}",
            border=True,
        )
        st.metric(
            "Profit factor",
            (
                f"{aggressive['profit_factor']:.3f}"
                if aggressive["profit_factor"] is not None
                else "N/A"
            ),
            border=True,
        )
        st.metric(
            "Maximum drawdown",
            f"{aggressive['maximum_drawdown_pct']:.2f}%",
            border=True,
        )
        st.metric(
            "Unresolved trades",
            str(aggressive["provisional_trades"]),
            border=True,
        )
    st.caption(
        "Signals: "
        f"{aggressive['signals_detected']} detected / "
        f"{aggressive['signals_accepted']} accepted / "
        f"{aggressive['signals_rejected']} rejected; "
        f"{aggressive['duplicate_signals_suppressed']} duplicate observations suppressed."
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
    alt="Four core portfolios, the isolated +5% Net ROI portfolio, and three research portfolios",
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
