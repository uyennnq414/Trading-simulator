"""Streamlit entry point for the API-only simulator frontend."""

import logging
import time

import streamlit as st

from trading_simulator.app.frontend_common import (
    auto_load_active_session,
    api_client,
    attach_styles,
    render_sidebar,
    render_topbar,
    render_waiting,
)
from trading_simulator.app.runtime_switch import start_auto_shutdown
from trading_simulator.app.pages import (
    analytics,
    market_watch,
    portfolio,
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
            st.Page(portfolio.render, title="Portfolio", icon=":material/account_balance_wallet:", url_path="portfolio"),
            st.Page(analytics.render, title="Execution Analytics", icon=":material/monitoring:", url_path="analytics"),
        ]
    }
navigation = st.navigation(page_groups, position="hidden")

attach_styles()
start_auto_shutdown()  # closing the last browser tab stops FastAPI and Streamlit after a short grace period
client = api_client()
client.begin_render()
previous_page = st.session_state.get("frontend_previous_page")
if navigation.title == "Market Watch" and previous_page != navigation.title:
    st.session_state.pop("market_current_index_attempt", None)
st.session_state["frontend_previous_page"] = navigation.title
try:
    auto_load_active_session(client)
    render_sidebar(client, pages=page_groups["MÔ PHỎNG"])
    render_topbar(navigation.title, client)
    navigation.run()
    st.session_state["_page_wait_attempts"] = 0
except Exception as exc:
    logging.getLogger(__name__).exception("Không thể hiển thị trang")
    attempts = int(st.session_state.get("_page_wait_attempts", 0)) + 1
    st.session_state["_page_wait_attempts"] = attempts
    detail = f"{type(exc).__name__}: {str(exc)[:300]}"
    if attempts <= 10:
        render_waiting(f"Trang {navigation.title} (tự thử lại lần {attempts}/10)", detail)
        time.sleep(2)
        st.rerun()
    st.warning("Máy chủ vẫn chưa trả đủ dữ liệu sau nhiều lần chờ. Kiểm tra cửa sổ start.bat còn chạy không, "
               "rồi bấm nút dưới để tải lại.", icon=":material/hourglass_disabled:")
    with st.expander("Chi tiết kỹ thuật", expanded=False):
        st.code(detail, language=None)
    if st.button("Tải lại trang", icon=":material/refresh:", key="page_wait_retry"):
        st.session_state["_page_wait_attempts"] = 0
        st.rerun()
