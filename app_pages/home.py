import streamlit as st
import plotly.graph_objects as go

from app_support import (
    BROKER,
    CONFIG,
    HISTORY,
    RISK,
    RUNTIME,
    render_cloud_plus5_card,
)
from crypto_short_bot.dashboard_data import realized_pnl_curve
from crypto_short_bot.engine_process import engine_pid, engine_status, start_paper_engine
from crypto_short_bot.runtime_state import market_scan_status
from crypto_short_bot.storage import REMOTE_DASHBOARD, remote_snapshot_manifest


st.caption("A paper-only GitHub simulation, kept separate from local trading.")
render_cloud_plus5_card()

with st.expander(
    "Advanced / local paper account and engine controls",
    expanded=False,
    on_change="rerun",
) as advanced:
    if advanced.open:
        current_pid = engine_pid()
        control_status = RUNTIME.get_status()
        runtime_status = RUNTIME.dashboard_status()
        heartbeat_age = RUNTIME.heartbeat_age_seconds()
        heartbeat_timeout = float(CONFIG.get("heartbeat_timeout_seconds", 180))
        local_status = engine_status(
            current_pid,
            control_status,
            runtime_status.get("bot_status", "stopped"),
            heartbeat_age_seconds=heartbeat_age,
            heartbeat_timeout_seconds=heartbeat_timeout,
        )
        if REMOTE_DASHBOARD:
            snapshot_manifest = remote_snapshot_manifest()
            local_status = (
                "Cloud snapshot available"
                if snapshot_manifest
                else "SSH snapshot not imported"
            )

        snapshot = RUNTIME.scan_snapshot()
        bingx_status = market_scan_status(
            snapshot,
            float(CONFIG.get("scan_interval_seconds", 60)),
            connectivity=RUNTIME.market_connectivity(),
        )
        stats = HISTORY.statistics()
        position = BROKER.get_position()
        mode = RUNTIME.get_mode()
        mode_name = (
            "Paper trading"
            if mode == "paper"
            else mode.replace("_", " ").title()
        )

        with st.container(horizontal=True):
            st.metric("Local paper engine", local_status, border=True)
            st.metric("Trading mode", mode_name, border=True)
            st.metric("BingX connection", bingx_status, border=True)
            st.metric("Local paper balance", f"${RISK.active_capital:.2f}", border=True)

        with st.container(horizontal=True):
            pnl_label = (
                "Realized P&L"
                if stats["net_pnl_complete"]
                else "Final net P&L (incomplete)"
            )
            st.metric(pnl_label, f"${stats['net_pnl']:.4f}", border=True)
            st.metric("Win rate", f"{stats['win_rate']:.1f}%", border=True)
            st.metric("Completed trades", stats["total_trades"], border=True)
            st.metric("Active positions", 1 if position else 0, border=True)

        if not stats["net_pnl_complete"]:
            st.caption(
                f"{stats['unresolved_accounting_trades']} local trade(s) have "
                "provisional P&L while funding is unresolved."
            )

        curve = realized_pnl_curve(HISTORY.path, starting_value=0.0)
        if curve["closed_at"].notna().any():
            display_curve = curve.dropna(subset=["closed_at"]).copy()
            figure = go.Figure(
                go.Scatter(
                    x=display_curve["closed_at"],
                    y=display_curve["cumulative_pnl"],
                    mode="lines+markers",
                    name="Cumulative realized P&L",
                    hovertemplate=(
                        "%{x|%Y-%m-%d %H:%M UTC}<br>"
                        "P&L: $%{y:.6f}<extra></extra>"
                    ),
                )
            )
            figure.add_hline(y=0, line_dash="dot", line_color="#94A3B8")
            figure.update_layout(
                margin={"l": 20, "r": 20, "t": 20, "b": 20},
                height=300,
                hovermode="x unified",
                yaxis={"title": "USDT"},
                xaxis={"title": "UTC"},
            )
            st.plotly_chart(
                figure,
                width="stretch",
                config={"displayModeBar": False, "responsive": True},
                alt="Cumulative finalized net P&L in the local paper account",
            )
        else:
            st.caption("No finalized closed-trade P&L is stored in the local account.")

        st.markdown("**Local engine controls**")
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
                st.success("Local paper engine is running.")
            else:
                started, message = start_paper_engine()
                if started:
                    RUNTIME.set_mode("paper")
                    RUNTIME.set_status("running")
                    RUNTIME.update_status("running", "paper", message, "")
                    st.success(message)
                else:
                    RUNTIME.set_status("error")
                    RUNTIME.update_status(
                        "error",
                        "paper",
                        "Paper engine failed to start",
                        message,
                    )
                    RUNTIME.log_execution_error(message)
                    st.error(message, title="Local paper engine failed")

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
            st.markdown("**Latest local scan**")
            st.write(snapshot.get("last_scan") or "No successful scan recorded")
            if position:
                st.write(
                    f"{position['symbol']} is open at ${position['entry_price']:.6g}. "
                    f"Current gross ROI: {BROKER.gross_roi_pct():.2f}%."
                )
            else:
                st.write("No active local paper position.")
            if bingx_status in {"ERROR", "OFFLINE", "STALE DATA"}:
                st.caption(
                    "Local BingX market data is unavailable or stale. "
                    "This does not affect the separately hosted GitHub simulation."
                )
