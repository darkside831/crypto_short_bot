import os

import streamlit as st

from crypto_short_bot.config import load_config
from crypto_short_bot.history import TradeHistory
from crypto_short_bot.paper_broker import PaperBroker
from crypto_short_bot.risk import RiskManager
from crypto_short_bot.runtime_state import RuntimeState


__all__ = (
    "BROKER",
    "CONFIG",
    "HISTORY",
    "RISK",
    "RUNTIME",
    "live_activation_enabled",
    "render_cloud_plus5_card",
)


CONFIG = load_config()
HISTORY = TradeHistory()
RISK = RiskManager(CONFIG)
RUNTIME = RuntimeState()
BROKER = PaperBroker()


def live_activation_enabled() -> bool:
    return os.getenv("LIVE_TRADING_ACTIVATED", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }


def render_cloud_plus5_card() -> dict | None:
    from crypto_short_bot.dashboard_data import cloud_plus5_dashboard_data
    from crypto_short_bot.sync_cloud_data import (
        DEFAULT_GITHUB_REPOSITORY,
        sync_github_plus5_snapshot,
    )

    st.subheader("GitHub Cloud Plus5 · 2× +5% Net ROI")
    if st.button(
        "Sync Cloud Plus5 from GitHub",
        key="sync_cloud_plus5_from_github",
        icon=":material/sync:",
        type="primary",
    ):
        try:
            with st.spinner("Downloading and verifying the latest cloud snapshot..."):
                sync_github_plus5_snapshot(
                    repository=DEFAULT_GITHUB_REPOSITORY,
                )
        except (OSError, RuntimeError, ValueError) as exc:
            st.error(
                f"Could not sync the private research-state snapshot: {exc}",
                title="Cloud sync failed",
            )
        else:
            st.rerun()

    snapshot = cloud_plus5_dashboard_data()
    if snapshot is None:
        with st.container(border=True):
            st.caption(
                "No verified cloud snapshot is cached yet. Sync downloads "
                f"research-state from {DEFAULT_GITHUB_REPOSITORY}. Git uses "
                "its configured credentials; the HTTPS fallback uses "
                "GH_TOKEN or GITHUB_TOKEN for private access."
            )
        return None

    metrics = snapshot["metrics"]
    with st.container(border=True):
        st.caption(
            f"Cloud run: {metrics['last_scan_status']} · "
            f"snapshot {snapshot['snapshot_at_utc'] or 'timestamp unavailable'} "
            f"({snapshot['snapshot_at_ist'] or 'IST unavailable'}) · "
            f"last sync {snapshot['synced_at_utc'] or 'unknown'} "
            f"({snapshot['synced_at_ist'] or 'IST unavailable'}). "
            "Paper-only; live trading is disabled. Funding is unavailable and "
            "excluded from reported net P&L."
        )
        st.caption(
            "Starting capital $8.00 · Maximum capital $10.00 · "
            f"Available ${metrics['active_capital']:.2f} · "
            f"Reserved margin ${metrics['reserved_margin']:.2f}."
        )
        with st.grid(3):
            st.metric(
                "Current cloud capital",
                f"${metrics['total_equity']:.2f}",
                border=True,
            )
            st.metric(
                "Open positions",
                metrics["position_count"],
                border=True,
            )
            st.metric(
                "Total closed trades",
                metrics["completed_trades"],
                border=True,
            )
            st.metric(
                "Win rate",
                f"{metrics['win_rate_pct']:.1f}%",
                border=True,
            )
            st.metric(
                "Net P&L before funding",
                f"${metrics['net_pnl_before_funding']:.4f}",
                border=True,
            )
            st.metric(
                "Signal observations",
                metrics["signals_observed"],
                border=True,
            )
        st.caption(
            f"Latest scan: {metrics['observations']} candidates observed · "
            f"{metrics['entries_rejected']} skipped · "
            f"{metrics['entries_approved']} entries approved."
        )
        if metrics["recent_rejection_reasons"]:
            breakdown = " · ".join(
                f"{item['reason']} ({item['count']})"
                for item in metrics["recent_rejection_reasons"]
            )
            st.caption(
                "Recent skip reasons "
                f"(latest {metrics['recent_rejections_sampled']} rejected "
                f"signals): {breakdown}"
            )
        else:
            st.caption("No rejected candidate signals have been recorded.")
        if metrics["last_error"]:
            with st.expander("Latest cloud run details"):
                st.write(metrics["last_error"])
    return snapshot
