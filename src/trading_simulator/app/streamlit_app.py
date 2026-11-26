"""Streamlit entry point for the API-only simulator frontend."""

import streamlit as st

from trading_simulator.app.frontend_common import (
    auto_load_active_session,
    api_client,
    attach_styles,
    render_sidebar,
    render_topbar,
)
from trading_simulator.app.pages import (
    analytics,
    market_watch,
    portfolio,
    trading_terminal,
    user_guide,
)


st.set_page_config(
    page_title="Trading Simulator",
    page_icon=":material/candlestick_chart:",
    layout="wide",
    initial_sidebar_state="expanded",
)

page_groups = {
        "MÔ PHỎNG": [
            st.Page(
                market_watch.render,
                title="Market Watch",
                icon=":material/candlestick_chart:",
                url_path="market-watch",
                default=True,
            ),
            st.Page(
                trading_terminal.render,
                title="Trading Terminal",
                icon=":material/swap_horiz:",
                url_path="trading-terminal",
            ),
            st.Page(portfolio.render, title="Portfolio", icon=":material/account_balance_wallet:", url_path="portfolio"),
            st.Page(analytics.render, title="Analytics", icon=":material/monitoring:", url_path="analytics"),
            st.Page(user_guide.render, title="Learning", icon=":material/menu_book:", url_path="user-guide"),
        ]
    }
navigation = st.navigation(page_groups, position="hidden")
st.session_state["_frontend_pages"] = page_groups["MÔ PHỎNG"]

attach_styles()
client = api_client()
client.begin_render()
previous_page = st.session_state.get("frontend_previous_page")
if navigation.title == "Market Watch" and previous_page != navigation.title:
    st.session_state.pop("market_current_index_attempt", None)
st.session_state["frontend_previous_page"] = navigation.title
auto_load_active_session(client)
try:
    render_sidebar(client, pages=page_groups["MÔ PHỎNG"])
    render_topbar(navigation.title, client)
    navigation.run()
except Exception:
    import logging

    logging.getLogger(__name__).exception("Không thể hiển thị trang")
    st.error("Không thể tải trang lúc này. Vui lòng thử lại sau.")
