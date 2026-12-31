import os
import sqlite3
import pandas as pd
import plotly.graph_objects as go

import streamlit as st

from app_support import CONFIG
from crypto_short_bot.exchange import ExchangeClient
from crypto_short_bot.github_research_store import (
    import_latest_snapshot,
    list_imported_snapshots,
)
from crypto_short_bot.market_pressure import (
    MarketPressureStore,
    MarketPressureResearch,
    market_pressure_report,
)
from crypto_short_bot.storage import REMOTE_DASHBOARD, data_path


@st.cache_data(ttl=60)
def imported_github_snapshots():
    return list_imported_snapshots()


st.subheader("Scheduled research snapshots")
st.caption(
    "Import reads the private repository's research-state branch. It does not "
    "merge or overwrite local trading or research history."
)
with st.form("github_research_snapshot_import"):
    repository = st.text_input(
        "Private GitHub repository (owner/name)",
        value=os.getenv("CRYPTO_SHORT_BOT_GITHUB_REPO", ""),
        help="GitHub CLI must be installed and authenticated for this repository.",
    )
    import_submitted = st.form_submit_button(
        "Import latest snapshot",
        icon=":material/download:",
    )
if import_submitted:
    try:
        imported_path = import_latest_snapshot(repository)
        imported_github_snapshots.clear()
        st.session_state["research_data_source"] = imported_path.name
        st.success(
            "Verified snapshot imported separately. Local databases were not changed."
        )
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        st.error(f"Snapshot import failed: {exc}")

github_snapshots = imported_github_snapshots()
snapshot_by_id = {
    item["snapshot_id"]: item
    for item in github_snapshots
}
source_options = ["local", *snapshot_by_id]
if st.session_state.get("research_data_source") not in source_options:
    st.session_state["research_data_source"] = "local"
if len(source_options) > 1:
    selected_source = st.selectbox(
        "Research data source",
        source_options,
        format_func=lambda value: (
            "Local research database"
            if value == "local"
            else (
                "GitHub snapshot · "
                f"{snapshot_by_id[value]['created_at']} · {value}"
            )
        ),
        key="research_data_source",
    )
else:
    selected_source = "local"

st.caption("Genuine BingX observations and unvalidated forward research.")
st.warning(
    "UNVALIDATED RESEARCH SIGNAL — NOT A REAL-MONEY TRADE RECOMMENDATION",
    icon=":material/warning:",
)
enable_live_research = st.toggle(
    "Enable live market research",
    value=False,
    key="enable_live_market_research",
    disabled=REMOTE_DASHBOARD,
    help="Optional collection worker. It does not create paper trades or submit orders.",
)


@st.cache_resource
def get_research():
    exchange = ExchangeClient(
        CONFIG["exchange"],
        market_cache_path=data_path("crypto_short_bot.db"),
        timeout_ms=int(CONFIG.get("exchange_request_timeout_ms", 6000)),
    )
    research = MarketPressureResearch(
        CONFIG,
        exchange,
        store_path=data_path("market_pressure.db"),
        runtime_db_path=data_path("crypto_short_bot.db"),
    )
    research.start()
    return research


@st.fragment(run_every=15)
def research_view():
    imported_snapshot = snapshot_by_id.get(selected_source)
    store = None
    close_store = False
    try:
        if imported_snapshot:
            store = MarketPressureStore(
                imported_snapshot["path"],
                readonly=True,
            )
            close_store = True
            research = None
        elif REMOTE_DASHBOARD:
            remote_database = data_path("market_pressure.db")
            if not remote_database.is_file():
                st.error(
                    "No verified GitHub or cloud research snapshot is synced."
                )
                st.caption(
                    "Import a snapshot above or sync a cloud snapshot locally "
                    "before viewing remote research data."
                )
                return
            store = MarketPressureStore(
                remote_database,
                readonly=True,
            )
            close_store = True
            research = None
        else:
            if selected_source == "local" and enable_live_research and not REMOTE_DASHBOARD:
                research = get_research()
                store = research.store
            else:
                research = None
                local_database = data_path("market_pressure.db")
                if not local_database.is_file():
                    st.info(
                        "Live market research is optional and currently disabled. "
                        "Enable it to start a read-only research collector."
                    )
                    return
                store = MarketPressureStore(
                    local_database,
                    readonly=True,
                )
                close_store = True
        report = market_pressure_report(
            store,
            fee_rate_fallback=float(CONFIG.get("paper_taker_fee_rate", 0.0005)),
        )
        report["worker"] = store.worker_state() if research is None else research.status()
    except Exception as exc:
        st.error(
            "The research collector could not load: "
            f"{type(exc).__name__}. Paper trading controls are independent."
        )
        return
    finally:
        if close_store and store is not None:
            store.connection.close()

    worker = report["worker"]
    state = worker.get("state", "STARTING")
    state_label = (
        "IMPORTED SNAPSHOT"
        if imported_snapshot
        else "OPTIONAL OFF"
        if selected_source == "local"
        and not enable_live_research
        and not REMOTE_DASHBOARD
        else state
        if state in {"CONNECTED", "RECONNECTING", "STALE DATA", "OFFLINE"}
        else "Needs attention"
    )
    cols = st.columns(4)
    cols[0].metric("Collector", state_label)
    cols[1].metric("Observed markets", worker.get("symbols_observed", 0))
    cols[2].metric("Observations", report["observations"])
    cols[3].metric(
        "Completed outcomes",
        report["outcome_status_counts"].get("COMPLETE", 0),
    )

    if imported_snapshot:
        st.info(
            "Read-only GitHub snapshot from "
            f"{imported_snapshot['created_at']}. The recorded collector state "
            f"was {state}; this is not a live connection."
        )
    elif state == "CONNECTED":
        st.success("Working: fresh market research is being collected.")
    elif state == "RECONNECTING":
        st.warning("Needs attention: BingX is reconnecting.")
    else:
        st.error("Collector error: market data is stale or unavailable.")

    latest = report.get("latest") or []
    if latest:
        current = latest[0]
        frames = current.get("timeframes") or {}
        pressure = current.get("taker_pressure") or {}
        book = current.get("order_book") or {}
        five = frames.get("5m") or {}
        market_cols = st.columns(4)
        market_cols[0].metric(
            "Market direction",
            current.get("market_direction", "UNKNOWN"),
        )
        market_cols[1].metric(
            "5m relative volume",
            f"{five['rvol']:.2f}x" if five.get("rvol") is not None else "UNKNOWN",
        )
        pressure_text = (
            f"{pressure.get('imbalance') * 100:.1f}% sell imbalance"
            if pressure.get("status") == "KNOWN"
            and pressure.get("imbalance") is not None
            else "UNKNOWN"
        )
        market_cols[2].metric("Aggressive pressure", pressure_text)
        market_cols[3].metric(
            "Spread",
            f"{book['spread_bps']:.2f} bps"
            if book.get("spread_bps") is not None
            else "UNKNOWN",
        )

        st.markdown("**Recent research snapshot**")
        st.write(
            f"Market: {current['symbol']} | "
            f"Observed: {current['observed_at']} | "
            f"Assessment: {current['assessment']} | "
            f"Liquidity: "
            f"{'Available' if book.get('available') else 'Unavailable'}"
        )
    else:
        st.info("Waiting for the first genuine BingX research snapshot.")

    if latest:
        research_frame = pd.DataFrame([
            {
                "observed_at": item.get("observed_at"),
                "symbol": item.get("symbol"),
                "relative_volume": (
                    (item.get("timeframes") or {}).get("5m", {}).get("rvol")
                ),
                "spread_bps": (
                    (item.get("order_book") or {}).get("spread_bps")
                ),
            }
            for item in latest
        ])
        if "observed_at" in research_frame:
            research_frame["observed_at"] = pd.to_datetime(
                research_frame["observed_at"],
                utc=True,
                errors="coerce",
            )
        if research_frame["relative_volume"].notna().any():
            research_chart = go.Figure(go.Bar(
                x=research_frame["symbol"],
                y=research_frame["relative_volume"],
                marker_color="#2563EB",
                hovertemplate="%{x}<br>5m relative volume: %{y:.2f}x<extra></extra>",
            ))
            research_chart.update_layout(
                template="plotly_white",
                height=320,
                margin={"l": 20, "r": 20, "t": 20, "b": 80},
                xaxis={"tickangle": -35},
                yaxis_title="Relative volume",
            )
            st.plotly_chart(
                research_chart,
                width="stretch",
                config={"displayModeBar": False, "responsive": True},
            )

    completeness = report.get("outcome_completeness") or []
    if completeness:
        st.markdown("**Forward outcome completion**")
        st.dataframe(
            [
                {
                    "Horizon": f"{row['horizon_minutes']}m",
                    "Complete": row["complete"],
                    "Pending": row["pending"],
                    "Recovered from 1m candles": row["historical_candle_measurements"],
                    "Missed": row["missed"],
                    "Completion": (
                        f"{row['complete'] / row['total'] * 100:.1f}%"
                        if row["total"] else "N/A"
                    ),
                }
                for row in completeness
            ],
            hide_index=True,
            alt="Forward research outcome completion by horizon",
        )

    st.markdown("**Frozen hypothesis**")
    freeze = report.get("hypothesis_freeze")
    if freeze:
        definition = freeze["definition"]
        st.write(
            f"Definition: {definition['required_label']} | "
            f"RVOL ≥ {definition['rvol_threshold']:.1f}x | "
            f"Frozen: {freeze['frozen_at']} | "
            f"Hash: {freeze['config_hash']}"
        )
        st.caption(
            f"{report.get('qualifying_signal_count', 0)} post-freeze qualifying observations."
        )
    else:
        st.info("No hypothesis freeze is stored.")

    with st.expander("Advanced market measurements"):
        signal_counts = report.get("signal_counts") or []
        if signal_counts:
            st.dataframe(
                signal_counts,
                hide_index=True,
                alt="Persisted market-pressure and Top Losers research signal counts",
            )
        missed = report.get("missed_outcome_causes") or []
        if missed:
            st.dataframe(
                missed,
                hide_index=True,
                alt="Verified causes for missed research outcomes",
            )
        if latest:
            st.write(
                "The latest snapshot is available above as a summary. "
                "Raw JSON and full order-book snapshots are intentionally hidden."
            )


research_view()
