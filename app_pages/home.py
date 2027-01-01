import streamlit as st
import pandas as pd
import plotly.graph_objects as go

from app_support import BROKER, CONFIG, HISTORY, RISK, RUNTIME
from crypto_short_bot.engine_process import engine_pid, engine_status, start_paper_engine
from crypto_short_bot.runtime_state import market_scan_status
from crypto_short_bot.storage import (
    REMOTE_DASHBOARD,
    remote_snapshot_manifest,
)
from crypto_short_bot.dashboard_data import realized_pnl_curve
from crypto_short_bot.strategy_forward import (
    PLUS5_FORWARD_LABEL,
    read_plus5_status,
)


st.caption("A simple overview of the paper trading system.")

current_pid = engine_pid()
control_status = RUNTIME.get_status()
runtime_status = RUNTIME.dashboard_status()
heartbeat_age = RUNTIME.heartbeat_age_seconds()
heartbeat_timeout = float(CONFIG.get("heartbeat_timeout_seconds", 180))
status_text = engine_status(
    current_pid,
    control_status,
    runtime_status.get("bot_status", "stopped"),
    heartbeat_age_seconds=heartbeat_age,
    heartbeat_timeout_seconds=heartbeat_timeout,
)
snapshot_manifest = remote_snapshot_manifest()
if REMOTE_DASHBOARD:
    reported = str(runtime_status.get("bot_status") or "unknown").upper()
    status_text = (
        f"CLOUD REPORTED {reported}"
        if snapshot_manifest
        else "CLOUD SNAPSHOT NOT SYNCED"
    )
    if snapshot_manifest:
        st.info(
            "Read-only cloud snapshot from "
            f"{snapshot_manifest.get('created_at', 'unknown time')}. "
            "Refresh it with the SSH sync command, then restart this dashboard."
        )
    else:
        st.error(
            "No complete cloud snapshot is available. Run the SSH sync command "
            "before using the remote dashboard."
        )

snapshot = RUNTIME.scan_snapshot()
connectivity = RUNTIME.market_connectivity()
bingx_status = market_scan_status(
    snapshot,
    float(CONFIG.get("scan_interval_seconds", 60)),
    connectivity=connectivity,
)
stats = HISTORY.statistics()
position = BROKER.get_position()
mode = RUNTIME.get_mode()
mode_name = "Paper trading" if mode == "paper" else mode.replace("_", " ").title()
plus5_status = read_plus5_status(CONFIG)
plus5_settings = CONFIG.get("plus5_net_roi_forward", {})

with st.container(horizontal=True):
    st.metric("Bot status", status_text, border=True)
    st.metric("Trading mode", mode_name, border=True)
    st.metric("BingX connection", bingx_status, border=True)
    st.metric(
        "Paper balance",
        f"${RISK.active_capital:.2f}",
        border=True,
    )

with st.container(horizontal=True):
    pnl_label = (
        "Realized P&L"
        if stats["net_pnl_complete"]
        else "Final net P&L (incomplete)"
    )
    st.metric(pnl_label, f"${stats['net_pnl']:.4f}", border=True)
    st.metric("Win rate", f"{stats['win_rate']:.1f}%", border=True)
    st.metric("Completed trades", stats["total_trades"], border=True)
    st.metric(
        "Active positions",
        1 if position else 0,
        border=True,
    )

if not stats["net_pnl_complete"]:
    st.warning(
        f"{stats['unresolved_accounting_trades']} closed trade(s) have "
        "provisional P&L because funding is unresolved. The displayed total "
        "includes only finalized net P&L."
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
    portfolio_status = (
        "DISABLED"
        if not plus5_status["enabled"]
        else status_text
    )
    with st.container(border=True):
        st.caption(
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
            st.metric("Portfolio engine", portfolio_status, border=True)
            st.metric("Leverage", f"{plus5_status['leverage']}x", border=True)
            st.metric("Open positions", plus5_status["position_count"], border=True)
        with st.container(horizontal=True):
            st.metric("Completed trades", plus5_status["completed_trades"], border=True)
            st.metric(
                "Win rate",
                f"{plus5_status['win_rate_pct']:.1f}%",
                border=True,
            )
            st.metric("Net P&L", f"${plus5_status['net_pnl']:.4f}", border=True)

st.subheader("Verified paper performance")
curve = realized_pnl_curve(
    HISTORY.path,
    starting_value=0.0,
)
if curve["closed_at"].notna().any():
    display_curve = curve.dropna(subset=["closed_at"]).copy()
    fig = go.Figure()
    fig.add_trace(go.Scatter(
        x=display_curve["closed_at"],
        y=display_curve["cumulative_pnl"],
        mode="lines+markers",
        name="Cumulative realized P&L",
        line={"width": 3, "color": "#2563EB"},
        marker={"size": 7},
        hovertemplate="%{x|%Y-%m-%d %H:%M UTC}<br>P&L: $%{y:.6f}<extra></extra>",
    ))
    fig.add_hline(
        y=0,
        line_width=1,
        line_dash="dot",
        line_color="#94A3B8",
        annotation_text="No realized change",
        annotation_position="bottom right",
    )
    fig.update_layout(
        template="plotly_dark" if str(
            getattr(getattr(st, "context", None), "theme", None)
        ).lower().find("dark") >= 0 else "plotly_white",
        margin={"l": 20, "r": 20, "t": 20, "b": 20},
        height=320,
        legend={"orientation": "h"},
        hovermode="x unified",
        yaxis={"title": "USDT"},
        xaxis={"title": "UTC"},
    )
    st.plotly_chart(
        fig,
        width="stretch",
        config={"displayModeBar": False, "responsive": True},
        alt="Cumulative finalized net P&L in the main paper account",
    )
else:
    st.info(
        "No verified closed-trade P&L history is stored. "
        "This chart will appear only after finalized paper trades are recorded."
    )

st.markdown("**Engine controls**")
controls = st.container(horizontal=True)
if controls.button(
    "Start",
    icon=":material/play_arrow:",
    type="primary",
    width="stretch",
    disabled=REMOTE_DASHBOARD,
):
    if current_pid:
        RUNTIME.set_status("running")
        RUNTIME.update_status(
            "running",
            "paper",
            "Paper scanning resumed; protective monitors remain active",
            "",
        )
        st.success("Paper engine is running.")
    else:
        started, message = start_paper_engine()
        if started:
            RUNTIME.set_mode("paper")
            RUNTIME.set_status("running")
            RUNTIME.update_status("running", "paper", message, "")
            st.success(message)
        else:
            RUNTIME.set_status("error")
            RUNTIME.update_status("error", "paper", "Paper engine failed to start", message)
            RUNTIME.log_execution_error(message)
            st.error(message)

if controls.button(
    "Pause",
    icon=":material/pause:",
    width="stretch",
    disabled=current_pid is None or REMOTE_DASHBOARD,
):
    RUNTIME.set_status("paused")
    st.toast("Pause requested. The paper position will be preserved.")

if controls.button(
    "Stop",
    icon=":material/stop:",
    width="stretch",
    disabled=current_pid is None or REMOTE_DASHBOARD,
):
    RUNTIME.set_status("stopped")
    st.toast("Stop requested. State and trade history will be preserved.")

with st.container(border=True):
    st.markdown("**Latest scan**")
    st.write(snapshot.get("last_scan") or "No successful scan recorded")
    if position:
        unrealized = BROKER.gross_roi_pct()
        st.write(
            f"{position['symbol']} is open at ${position['entry_price']:.6g}. "
            f"Current gross ROI: {unrealized:.2f}%."
        )
    else:
        st.info("No active paper position.")

if bingx_status in {"ERROR", "OFFLINE", "STALE DATA"}:
    st.warning(
        "The bot needs attention: BingX market data is unavailable or stale. "
        "Protective monitoring remains separate from new-entry authorization."
    )
