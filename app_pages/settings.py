import os
import streamlit as st

from app_support import CONFIG, live_activation_enabled
from crypto_short_bot.credentials import (
    apply_mainnet_credentials,
    clear_mainnet_credentials,
)
from crypto_short_bot.live_readiness import live_readiness
from crypto_short_bot.storage import REMOTE_DASHBOARD


st.caption("Secure account setup, paper configuration, and live-trading readiness.")

st.markdown("**BingX credentials**")
st.info(
    "Credentials are held in this dashboard process only. "
    "Do not grant withdrawal access.",
    icon=":material/shield:",
)
if REMOTE_DASHBOARD:
    st.warning(
        "Remote dashboard mode is read-only. Mainnet credentials must never be "
        "entered or transferred to the cloud worker."
    )

with st.form("mainnet_credentials", clear_on_submit=True):
    api_key = st.text_input(
        "BingX Mainnet API key",
        type="password",
        disabled=REMOTE_DASHBOARD,
    )
    api_secret = st.text_input(
        "BingX Mainnet API secret",
        type="password",
        disabled=REMOTE_DASHBOARD,
    )
    submitted = st.form_submit_button(
        "Apply credentials for this session",
        type="primary",
        width="stretch",
        disabled=REMOTE_DASHBOARD,
    )
if submitted:
    if api_key and api_secret:
        apply_mainnet_credentials(api_key, api_secret)
        st.success("Credentials are available only to this dashboard session.")
    else:
        st.warning("Enter both API key and API secret.")

if st.button(
    "Forget credentials",
    icon=":material/logout:",
    type="secondary",
    disabled=REMOTE_DASHBOARD,
):
    clear_mainnet_credentials()
    st.success("Credentials removed from this dashboard process.")

credential_cols = st.columns(3)
credential_cols[0].metric(
    "API key",
    "NOT TRANSFERRED"
    if REMOTE_DASHBOARD
    else "SET" if bool(os.getenv("CCXT_API_KEY")) else "NOT SET",
)
credential_cols[1].metric(
    "API secret",
    "NOT TRANSFERRED"
    if REMOTE_DASHBOARD
    else "SET" if bool(os.getenv("CCXT_API_SECRET")) else "NOT SET",
)
credential_cols[2].metric(
    "Live activation",
    "OFF"
    if REMOTE_DASHBOARD or not live_activation_enabled()
    else "ON",
)

st.markdown("**Account verification**")
readiness = live_readiness(
    authenticated=bool(os.getenv("CCXT_API_KEY") and os.getenv("CCXT_API_SECRET")),
    maximum_margin=float(CONFIG.get("controlled_live_max_margin_usdt", 2.0)),
)
for name, check in readiness.items():
    if check.status == "GREEN":
        st.success(f"{name}: {check.detail}")
    elif check.status == "RED":
        st.error(f"{name}: {check.detail}")
    else:
        st.warning(f"{name}: {check.detail}")

st.markdown("**Paper configuration**")
paper_rows = {
    "Paper trading": "Enabled",
    "Live trading": "Disabled",
    "Leverage": f"{CONFIG.get('leverage', 5)}x",
    "Maximum active capital": f"${CONFIG.get('maximum_active_capital', 10):.2f}",
    "Daily loss limit": f"{CONFIG.get('daily_loss_limit_pct', 100):.1f}%",
    "Trailing activation": (
        f"{CONFIG.get('trailing_activation_gross_roi_pct', 5):.1f}% gross ROI"
    ),
    "Trailing distance": (
        f"{CONFIG.get('trailing_distance_pct', 0.6):.2f}%"
    ),
    "Emergency stop": (
        f"{CONFIG.get('emergency_stop_gross_roi_pct', 5):.1f}% gross ROI"
    ),
}
st.table(
    paper_rows,
    border="horizontal",
    width="content",
    alt="Paper trading configuration and live-trading protection",
)

with st.expander("Advanced exchange and scan settings"):
    st.write(
        {
            "Exchange": CONFIG.get("exchange"),
            "Scan interval seconds": CONFIG.get("scan_interval_seconds"),
            "Request timeout ms": CONFIG.get("exchange_request_timeout_ms"),
            "Market retry limit": CONFIG.get("exchange_max_retries"),
            "Minimum entry score": CONFIG.get("minimum_entry_score"),
            "Paper taker fee rate": CONFIG.get("paper_taker_fee_rate"),
            "Paper slippage bps": CONFIG.get("paper_slippage_bps"),
        }
    )
