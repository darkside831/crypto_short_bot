import streamlit as st
from crypto_short_bot.credentials import clear_mainnet_credentials
from crypto_short_bot.storage import REMOTE_DASHBOARD


if REMOTE_DASHBOARD:
    clear_mainnet_credentials()


st.set_page_config(
    page_title="Crypto Short Bot",
    page_icon=":material/query_stats:",
    layout="wide",
)

pages = [
    st.Page(
        "app_pages/home.py",
        title="Home",
        icon=":material/home:",
        url_path="home",
        help="See bot status, paper balance, recent activity, and engine controls.",
    ),
    st.Page(
        "app_pages/trading.py",
        title="Trading",
        icon=":material/swap_horiz:",
        url_path="trading",
        help="Review active positions and completed paper trades.",
    ),
    st.Page(
        "app_pages/strategies.py",
        title="Strategies",
        icon=":material/tune:",
        url_path="strategies",
        help=(
            "Compare core portfolios, the isolated +5% Net ROI simulation, "
            "and validation reports."
        ),
    ),
    st.Page(
        "app_pages/research.py",
        title="Market Research",
        icon=":material/insights:",
        url_path="market-research",
        help="Review genuine BingX market observations and unvalidated research outcomes.",
    ),
    st.Page(
        "app_pages/settings.py",
        title="Settings",
        icon=":material/settings:",
        url_path="settings",
        help="Manage credentials, paper configuration, account verification, and live readiness.",
    ),
]

page = st.navigation(pages, position="top")
st.title(page.title, icon=page.icon, anchor=False)
if page.url_path in {"home", "strategies"}:
    st.caption(
        "GitHub Cloud Plus5 · isolated 2× paper simulation · "
        "live trading disabled."
    )
page.run()
