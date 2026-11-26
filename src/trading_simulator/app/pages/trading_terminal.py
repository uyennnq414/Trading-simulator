"""Simulation-only order entry through the existing FastAPI contracts."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from trading_simulator.app.frontend_common import (
    ApiResponse,
    BackendClient,
    business_today,
    date_period_params,
    format_vi_decimal,
    format_vi_integer,
    frontend_settings,
    parse_decimal_text,
    parse_uuid,
    render_api_response_error,
    card,
    render_page_intro,
    section_title,
    status_strip,
    render_ssi_observations,
    render_unavailable,
    render_empty_table,
    display_status,
    render_exchange_rules,
    selected_scope,
    vi_timestamp,
)


def render() -> None:
    client: BackendClient = st.session_state["_frontend_api_client"]
    settings = frontend_settings()
    render_page_intro(
        "Trading Terminal",
        "Theo dõi giá và đặt lệnh trong tài khoản mô phỏng.",
    )
    runtime_status = client.get("/market/ssi/status")
    capabilities = runtime_status.data if runtime_status.ok and isinstance(runtime_status.data, dict) else {}
    matching_available = capabilities.get("matching_status") == "AVAILABLE"
    conditional_available = capabilities.get("conditional_orders_status") == "AVAILABLE"
    read_only_startup = capabilities.get("runtime_mode") == "READ_ONLY_STARTUP"
    status, session_id, account_id, scope_verified = selected_scope()
    status_strip([
        ("Tài khoản", "Đang hoạt động" if scope_verified else "Chưa xác nhận", "ok" if scope_verified else "warn"),
        ("Đặt & khớp lệnh", "Sẵn sàng" if matching_available else "Tạm thời chưa khả dụng", "ok" if matching_available else "warn"),
        ("Lệnh điều kiện", "Sẵn sàng" if conditional_available else "Tạm thời chưa khả dụng", "ok" if conditional_available else "warn"),
        ("Chế độ", "Chỉ xem" if read_only_startup else "Mô phỏng", "off" if read_only_startup else "ok"),
    ])
    if not settings.simulation_mode:
        render_unavailable("SIMULATION_MODE không bật trong cấu hình frontend.", blocked=True)
    elif not scope_verified:
        auto_result = st.session_state.get("terminal_active_scope_result")
        if isinstance(auto_result, ApiResponse) and auto_result.status_code == 404:
            scope_help = (
                "Không tìm thấy phiên ACTIVE. READ_ONLY_STARTUP không tự tạo phiên hoặc ghi database. "
                "Để khởi tạo, dùng luồng reset phiên hiện có khi chủ động chạy chế độ cho phép ghi; "
                "sau đó Terminal sẽ tự nạp phiên ACTIVE."
            )
        elif isinstance(auto_result, ApiResponse) and auto_result.status_code == 409:
            scope_help = (
                "Có nhiều phiên ACTIVE nên không tự chọn. Nhập Owner ID để nạp đúng phiên và account."
            )
        else:
            scope_help = (
                "Không tải được phiên ACTIVE. Kiểm tra backend hoặc nhập Owner ID của phiên hiện có."
            )
        render_unavailable(
            scope_help,
            blocked=True,
        )

    order_entry_enabled = (
        scope_verified and settings.simulation_mode and matching_available and not read_only_startup
    )
    conditional_entry_enabled = (
        scope_verified and settings.simulation_mode and conditional_available and not read_only_startup
    )
    with card("tt_main"):
        section_title("Đặt lệnh và theo dõi mã", "swap")
        quote_tab, order_tab, conditional_tab, oco_tab, existing_tab = st.tabs(
            ["Mã chứng khoán", "Lệnh LIMIT", "Lệnh điều kiện", "OCO", "Lệnh điều kiện đã tạo"]
        )
        with quote_tab:
            _render_quote_lookup(client)
        with order_tab:
            _render_order_entry(client, account_id, order_entry_enabled)
        with conditional_tab:
            _render_conditional_entry(
                client,
                session_id,
                account_id,
                conditional_entry_enabled,
            )
        with oco_tab:
            _render_oco_entry(
                client,
                session_id,
                account_id,
                conditional_entry_enabled,
            )
        with existing_tab:
            _render_conditional_orders(
                client,
                session_id,
                account_id,
                scope_verified and settings.simulation_mode,
            )

    with card("tt_power"):
        section_title("Sức mua và tài sản giữ chỗ", "wallet")
        _render_buying_power(client, session_id, account_id, scope_verified and settings.simulation_mode)
    with card("tt_history"):
        section_title("Sổ lệnh và lịch sử khớp", "list")
        _render_order_history(client, session_id, account_id, scope_verified and settings.simulation_mode)
        _render_order_amendment(client, session_id, account_id, order_entry_enabled)


def _render_buying_power(
    client: BackendClient, session_id: str, account_id: str, enabled: bool
) -> None:
    if not parse_uuid(session_id) or not parse_uuid(account_id):
        render_unavailable("Chọn session/account hợp lệ ở sidebar.")
        return
    signature = (session_id, account_id)
    if st.button("Làm mới sức mua", key="terminal_load_buying_power") or st.session_state.get("terminal_buying_power_signature") != signature:
        st.session_state["terminal_buying_power_result"] = client.get(
            f"/portfolio/sessions/{session_id}/accounts/{account_id}/buying-power",
            params={"limit": 50, "offset": 0},
        )
        st.session_state["terminal_buying_power_signature"] = signature
        st.session_state["terminal_reservation_offset"] = 0
    result = st.session_state.get("terminal_buying_power_result")
    if st.session_state.get("terminal_buying_power_signature") != signature:
        render_unavailable("Nhấn Tải Buying Power để đọc account hiện tại.")
        return
    if not isinstance(result, ApiResponse):
        render_unavailable("Chưa tải Buying Power.")
        return
    if not result.ok or not isinstance(result.data, dict):
        render_api_response_error(result, title="Buying Power unavailable")
        for column, label in zip(st.columns(3), ("Tiền khả dụng", "Sức mua margin", "Tổng sức mua")):
            column.metric(label, "—")
        render_empty_table(["Mã", "Khối lượng còn lại", "Tiền giữ chỗ", "Chứng khoán giữ chỗ", "Phí dự kiến"])
        return
    data = result.data
    power = data.get("buying_power") or {}
    if power.get("data_status") == "AVAILABLE":
        first, second, third = st.columns(3)
        first.metric("Tiền khả dụng", format_vi_integer(power.get("available_cash_vnd"), suffix=" VND"))
        second.metric("Buying Power từ margin", format_vi_integer(power.get("available_margin_vnd"), suffix=" VND"))
        third.metric("Tổng Buying Power", format_vi_integer(power.get("total_vnd"), suffix=" VND"))
    else:
        render_unavailable(str(power.get("reason") or "BUYING_POWER_INPUTS_UNAVAILABLE"))

    st.caption(f"Nguồn dữ liệu: {data.get('source', '—')} · chỉ giữ chỗ đang ACTIVE.")
    reservations = data.get("reservations") or []
    if reservations:
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "Mã lệnh": row.get("order_id"),
                        "Mã": row.get("symbol"),
                        "Chiều": row.get("side"),
                        "Khối lượng còn lại": format_vi_integer(row.get("remaining_quantity")),
                        "Tiền giữ chỗ": format_vi_integer(row.get("reserved_cash_vnd"), suffix=" VND"),
                        "Margin giữ chỗ": format_vi_integer(row.get("reserved_margin_vnd"), suffix=" VND"),
                        "CK giữ chỗ": format_vi_integer(row.get("reserved_securities_quantity")),
                        "Phí dự kiến": format_vi_integer(row.get("fee_reserved_vnd"), suffix=" VND"),
                        "Cập nhật": vi_timestamp(row.get("updated_at")),
                    }
                    for row in reservations
                    if isinstance(row, dict)
                ]
            ),
            hide_index=True,
            use_container_width=True,
        )
    else:
        render_empty_table(["Mã", "Khối lượng còn lại", "Tiền giữ chỗ", "Chứng khoán giữ chỗ", "Phí dự kiến"], "Chưa có tài sản giữ chỗ trong trang này.")
    if data.get("next_offset") is not None and st.button(
        "Tải reservation tiếp", key="terminal_reservation_next"
    ):
        st.session_state["terminal_buying_power_result"] = client.get(
            f"/portfolio/sessions/{session_id}/accounts/{account_id}/buying-power",
            params={"limit": 50, "offset": int(data["next_offset"])},
        )
        st.rerun()


def _render_order_history(
    client: BackendClient, session_id: str, account_id: str, enabled: bool
) -> None:
    if not parse_uuid(session_id) or not parse_uuid(account_id):
        render_unavailable("Chọn session/account hợp lệ ở sidebar.")
        return
    with st.form("terminal_history_filters"):
        first, second = st.columns(2)
        symbol = first.text_input("Lọc mã", key="terminal_history_symbol").strip().upper()
        status = second.selectbox(
            "Trạng thái lệnh",
            options=["Tất cả", "NEW", "PENDING", "PARTIALLY_FILLED", "FILLED", "CANCEL_REQUESTED", "CANCELED", "REJECTED", "EXPIRED"],
            key="terminal_history_status",
        )
        submitted = st.form_submit_button("Tải lịch sử", type="primary")
    signature = (session_id, account_id, symbol, "" if status == "Tất cả" else status)
    if submitted or st.session_state.get("terminal_history_signature") != signature:
        st.session_state["terminal_history_signature"] = signature
        st.session_state["terminal_order_offset"] = 0
        st.session_state["terminal_execution_offset"] = 0
        _load_order_history_page(client, session_id, account_id, symbol, status, 0, 0)
    if st.session_state.get("terminal_history_signature") != signature:
        render_unavailable("Bộ lọc hoặc scope đã đổi. Nhấn Tải lịch sử để truy vấn lại.")
        return

    order_result = st.session_state.get("terminal_orders_result")
    execution_result = st.session_state.get("terminal_executions_result")
    st.markdown("##### Lệnh")
    if isinstance(order_result, ApiResponse) and order_result.ok and isinstance(order_result.data, dict):
        orders = order_result.data.get("items") or []
        st.caption(f"Source {order_result.data.get('source')} · {len(orders)} lệnh trong trang.")
        if orders:
            st.dataframe(
                pd.DataFrame(
                    [
                        {
                            "Order ID": row.get("order_id"),
                            "Mã": row.get("symbol"),
                            "Chiều": row.get("side"),
                            "Loại": row.get("order_type"),
                            "Limit price": format_vi_integer(row.get("limit_price"), suffix=" VND"),
                            "Khối lượng": format_vi_integer(row.get("quantity")),
                            "Đã khớp": format_vi_integer(row.get("executed_quantity")),
                            "Còn lại": format_vi_integer(row.get("remaining_quantity")),
                            "Trạng thái": display_status(row.get("status")),
                            "Thời điểm": vi_timestamp(row.get("created_at")),
                        }
                        for row in orders
                        if isinstance(row, dict)
                    ]
                ),
                hide_index=True,
                use_container_width=True,
            )
            for row in orders:
                if not isinstance(row, dict):
                    continue
                order_id = parse_uuid(row.get("order_id"))
                can_cancel = enabled and st.session_state.get("frontend_market_capabilities", {}).get("runtime_mode") != "READ_ONLY_STARTUP" and row.get("status") in {"PENDING", "PARTIALLY_FILLED"}
                if order_id is None or not can_cancel:
                    continue
                label_col, action_col = st.columns([5, 1])
                label_col.caption(
                    f"{row.get('symbol')} · {row.get('side')} · {row.get('status')} · "
                    f"còn {format_vi_integer(row.get('remaining_quantity'))}"
                )
                with action_col:
                    if st.button("Hủy", key=f"terminal_history_cancel_{order_id}"):
                        idem_key = st.session_state.get(f"terminal_history_cancel_key_{order_id}")
                        if not idem_key:
                            idem_key = str(uuid4())
                            st.session_state[f"terminal_history_cancel_key_{order_id}"] = idem_key
                        cancel_result = client.delete(
                            f"/trading/orders/{order_id}",
                            params={"session_id": session_id, "account_id": account_id},
                            json_body={"idempotency_key": idem_key},
                        )
                        st.session_state[f"terminal_history_cancel_result_{order_id}"] = cancel_result
                        if cancel_result.ok:
                            st.session_state.pop(f"terminal_history_cancel_key_{order_id}", None)
                            _load_order_history_page(
                                client,
                                session_id,
                                account_id,
                                symbol,
                                status,
                                int(st.session_state.get("terminal_order_offset", 0)),
                                int(st.session_state.get("terminal_execution_offset", 0)),
                            )
                        st.rerun()
                cancel_result = st.session_state.get(f"terminal_history_cancel_result_{order_id}")
                if isinstance(cancel_result, ApiResponse) and not cancel_result.ok:
                    render_api_response_error(cancel_result, title=f"Không hủy được {row.get('symbol')}")
        else:
            render_empty_table(["Mã", "Chiều", "Giá giới hạn", "Khối lượng", "Đã khớp", "Trạng thái"], "Chưa có lệnh trong khoảng đã chọn.")
        offset = int(st.session_state.get("terminal_order_offset", 0))
        page_size = 50
        previous, next_page = st.columns(2)
        with previous:
            if st.button("Lệnh · trang trước", disabled=offset == 0, key="terminal_orders_prev"):
                next_offset = max(0, offset - page_size)
                st.session_state["terminal_order_offset"] = next_offset
                _load_order_history_page(client, session_id, account_id, symbol, status, next_offset, int(st.session_state.get("terminal_execution_offset", 0)))
                st.rerun()
        with next_page:
            if st.button("Lệnh · trang tiếp", disabled=order_result.data.get("next_offset") is None, key="terminal_orders_next"):
                next_offset = int(order_result.data["next_offset"])
                st.session_state["terminal_order_offset"] = next_offset
                _load_order_history_page(client, session_id, account_id, symbol, status, next_offset, int(st.session_state.get("terminal_execution_offset", 0)))
                st.rerun()
    elif isinstance(order_result, ApiResponse):
        render_api_response_error(order_result, title="Lệnh")
        render_empty_table(["Mã", "Chiều", "Giá giới hạn", "Khối lượng", "Trạng thái"])
    else:
        render_unavailable("Nhấn Tải lịch sử để đọc Order History.")

    st.markdown("##### Khớp lệnh")
    if isinstance(execution_result, ApiResponse) and execution_result.ok and isinstance(execution_result.data, dict):
        executions = execution_result.data.get("items") or []
        if executions:
            st.dataframe(
                pd.DataFrame(
                    [
                        {
                            "Execution ID": row.get("execution_id"),
                            "Order ID": row.get("order_id"),
                            "Mã": row.get("symbol"),
                            "Giá khớp (VND)": format_vi_integer(row.get("price_vnd")),
                            "Giá trị giao dịch": format_vi_integer(row.get("gross_value_vnd")),
                            "Phí đã ghi nhận": format_vi_integer(row.get("fee_vnd")),
                            "Thuế đã ghi nhận": format_vi_integer(row.get("tax_vnd")),
                            "Giá trị ròng": format_vi_integer(row.get("net_value_vnd")),
                            "Khối lượng": format_vi_integer(row.get("quantity")),
                            "Thời điểm": vi_timestamp(row.get("executed_at")),
                            "Nguồn": row.get("source"),
                        }
                        for row in executions
                        if isinstance(row, dict)
                    ]
                ),
                hide_index=True,
                use_container_width=True,
            )
        else:
            render_empty_table(["Mã", "Giá khớp", "Khối lượng", "Thời điểm"], "Chưa có giao dịch khớp lệnh.")
        offset = int(st.session_state.get("terminal_execution_offset", 0))
        previous, next_page = st.columns(2)
        with previous:
            if st.button("Execution · trang trước", disabled=offset == 0, key="terminal_exec_prev"):
                next_offset = max(0, offset - 50)
                st.session_state["terminal_execution_offset"] = next_offset
                _load_order_history_page(client, session_id, account_id, symbol, status, int(st.session_state.get("terminal_order_offset", 0)), next_offset)
                st.rerun()
        with next_page:
            if st.button("Execution · trang tiếp", disabled=execution_result.data.get("next_offset") is None, key="terminal_exec_next"):
                next_offset = int(execution_result.data["next_offset"])
                st.session_state["terminal_execution_offset"] = next_offset
                _load_order_history_page(client, session_id, account_id, symbol, status, int(st.session_state.get("terminal_order_offset", 0)), next_offset)
                st.rerun()
    elif isinstance(execution_result, ApiResponse):
        render_api_response_error(execution_result, title="Lịch sử khớp lệnh")
        render_empty_table(["Mã", "Giá khớp", "Khối lượng", "Thời điểm"])
    else:
        render_unavailable("Execution History chưa được tải.")


def _load_order_history_page(
    client: BackendClient,
    session_id: str,
    account_id: str,
    symbol: str,
    status: str,
    order_offset: int,
    execution_offset: int,
) -> None:
    order_params: dict[str, object] = {"limit": 50, "offset": order_offset}
    execution_params: dict[str, object] = {"limit": 50, "offset": execution_offset}
    if symbol:
        order_params["symbol"] = symbol
        execution_params["symbol"] = symbol
    if status != "Tất cả":
        order_params["status"] = status
    root = f"/trading/sessions/{session_id}/accounts/{account_id}"
    st.session_state["terminal_orders_result"] = client.get(f"{root}/orders", params=order_params)
    st.session_state["terminal_executions_result"] = client.get(
        f"{root}/executions", params=execution_params
    )
    st.session_state["terminal_order_offset"] = order_offset
    st.session_state["terminal_execution_offset"] = execution_offset


def _render_quote_lookup(client: BackendClient) -> None:
    st.markdown("#### Quote hiện tại")
    if not st.session_state.get("terminal_quote_symbol") and st.session_state.get("ssi_latest_quote_loaded_symbol"):
        st.session_state["terminal_quote_symbol"] = st.session_state["ssi_latest_quote_loaded_symbol"]
    symbol = st.text_input("Mã chứng khoán", key="terminal_quote_symbol").strip().upper()
    render_exchange_rules(client, key="terminal_rules", symbol=symbol)
    if symbol and frontend_settings().market_data_source.upper() == "SSI":
        from trading_simulator.app.pages.market_watch import _render_ssi_ohlc

        _render_ssi_ohlc(client, selected_symbol=symbol)
    refresh = st.button("Tải / làm mới Trade & Quote quan sát", type="primary", key="terminal_load_quote")
    loaded_symbol = str(st.session_state.get("terminal_quote_symbol_loaded", "")).upper()
    if symbol and (symbol != loaded_symbol or refresh):
        result = client.get(f"/market/quotes/{symbol}")
        st.session_state["terminal_quote_result"] = result
        st.session_state["terminal_quote_symbol_loaded"] = symbol
        st.session_state["terminal_quote_fetched_at"] = datetime.now(UTC).isoformat()

    result = st.session_state.get("terminal_quote_result")
    if st.session_state.get("terminal_quote_symbol_loaded") != st.session_state.get(
        "terminal_quote_symbol", ""
    ).strip().upper():
        render_unavailable("Mã đã đổi. Nhấn Tải quote để lấy snapshot mới.")
        return
    if not isinstance(result, ApiResponse):
        render_unavailable("Nhập mã và nhấn Tải quote.")
        return
    if not result.ok:
        render_api_response_error(result, title="Quote chưa khả dụng")
        return
    if not isinstance(result.data, dict):
        render_unavailable("Quote API trả schema không hợp lệ.")
        return
    data = result.data
    if data.get("observation_channel") == "SSI_REST_SECURITIES_SUMMARY":
        st.metric("Giá gần nhất", format_vi_decimal(data.get("last_price")))
        st.caption(
            f"{data.get('symbol', '—')} · {data.get('source', '—')} · "
            f"ngày dữ liệu {data.get('trading_date')} · truy vấn {vi_timestamp(data.get('updated_at'))}. "
            "Dữ liệu phiên gần nhất."
        )
        st.caption("Giá tổng hợp phiên chỉ dùng tham khảo; chưa có độ sâu mua bán của phiên này.")
    else:
        first, second, third, fourth = st.columns(4)
        first.metric("Giá gần nhất (đơn vị nguồn)", format_vi_integer(data.get("last_price")))
        second.metric("Giá tham chiếu", format_vi_integer(data.get("reference_price")))
        third.metric("KL khớp gần nhất", format_vi_integer(data.get("last_quantity")))
        fourth.metric("Thay đổi", format_vi_decimal(data.get("change_percent"), suffix="%"))
        st.caption(
            f"{data.get('symbol', '—')} · {data.get('source', '—')} · "
            + ("Dữ liệu phiên gần nhất" if data.get("data_basis") == "LAST_AVAILABLE" else "Dữ liệu quan sát; trạng thái phiên chưa xác nhận")
            + f" · Cập nhật {vi_timestamp(data.get('received_at_utc') or data.get('observed_at'))}"
        )
        _render_price_history(client, data["symbol"])
    render_ssi_observations(data)


def _render_price_history(client: BackendClient, symbol: str) -> None:
    with st.expander("Biểu đồ giá từ lịch sử quote đã lưu", expanded=True):
        today = business_today()
        first, second = st.columns(2)
        start = first.date_input(
            "Từ ngày", value=today - timedelta(days=30), key="terminal_history_start"
        )
        end = second.date_input("Đến ngày", value=today, key="terminal_history_end")
        signature = (symbol, start, end)
        load_col, previous_col, next_col = st.columns(3)
        if load_col.button("Tải chuỗi giá", key="terminal_history_load"):
            _load_price_history(client, symbol, start, end, offset=0)
            st.session_state["terminal_price_history_signature"] = signature

        result = st.session_state.get("terminal_history_result")
        if st.session_state.get("terminal_price_history_signature") != signature:
            render_unavailable("Mã hoặc khoảng ngày đã đổi. Nhấn Tải chuỗi giá để áp dụng.")
            return
        if not isinstance(result, ApiResponse):
            render_unavailable("Chưa tải lịch sử giá.")
            return
        if not result.ok or not isinstance(result.data, dict):
            render_api_response_error(result, title="Lịch sử giá unavailable")
            return

        data = result.data
        points = data.get("points") or []
        if data.get("data_status") != "AVAILABLE" or not points:
            render_unavailable(str(data.get("reason") or "NO_MARKET_HISTORY_IN_PERIOD"))
        else:
            rows = [
                {
                    "Thời điểm": row.get("observed_at"),
                    "Giá gần nhất (VND)": row.get("last_price"),
                    "Khối lượng gần nhất": row.get("last_quantity"),
                }
                for row in points
                if isinstance(row, dict) and row.get("last_price") is not None
            ]
            if rows:
                frame = pd.DataFrame(rows)
                figure = go.Figure(
                    go.Scatter(
                        x=frame["Thời điểm"],
                        y=frame["Giá gần nhất (VND)"],
                        mode="lines",
                        line={"color": "#35ad85", "width": 2},
                    )
                )
                figure.update_layout(
                    height=300,
                    margin={"l": 5, "r": 5, "t": 8, "b": 5},
                    showlegend=False,
                    xaxis_title="Thời điểm",
                    yaxis_title="Giá (VND)",
                )
                st.plotly_chart(
                    figure,
                    use_container_width=True,
                    config={"displayModeBar": False},
                )
                st.caption(
                    f"Source {data.get('source')} · {len(rows)} điểm trong trang · "
                    "dữ liệu quote, không phải OHLCV."
                )
            else:
                render_unavailable("Lịch sử không có last_price hợp lệ để vẽ.")

        offset = int(st.session_state.get("terminal_history_offset", 0))
        page_size = 500
        if previous_col.button(
            "Trang trước", disabled=offset == 0, key="terminal_history_prev"
        ):
            new_offset = max(0, offset - page_size)
            _load_price_history(client, symbol, start, end, offset=new_offset)
            st.rerun()
        if next_col.button(
            "Trang tiếp",
            disabled=data.get("next_offset") is None,
            key="terminal_history_next",
        ):
            _load_price_history(
                client,
                symbol,
                start,
                end,
                offset=int(data["next_offset"]),
            )
            st.rerun()


def _load_price_history(
    client: BackendClient,
    symbol: str,
    start: date,
    end: date,
    *,
    offset: int,
) -> None:
    try:
        params = {**date_period_params(start, end), "limit": 500, "offset": offset}
    except ValueError as exc:
        st.session_state["terminal_history_result"] = ApiResponse(
            False, 422, message=str(exc)
        )
    else:
        st.session_state["terminal_history_result"] = client.get(
            f"/market/history/{symbol}", params=params
        )
    st.session_state["terminal_history_offset"] = offset


def _render_order_entry(client: BackendClient, account_id: str, enabled: bool) -> None:
    st.markdown("#### Tạo lệnh mô phỏng")
    st.caption("Lệnh giới hạn cho phép chọn giá mong muốn.​")
    _prepare_idempotency("terminal_order_idempotency")
    with st.form("terminal_order_form"):
        first, second = st.columns(2)
        symbol = first.text_input("Mã", key="terminal_order_symbol").strip().upper()
        side = second.selectbox("Chiều lệnh", options=["BUY", "SELL"])
        price_text = st.text_input("Limit price (VND)", placeholder="Ví dụ: 27600")
        quantity_text = st.text_input("Khối lượng", placeholder="Số nguyên dương")
        idempotency_key = st.session_state["terminal_order_idempotency"]
        submitted = st.form_submit_button("Gửi lệnh mô phỏng", type="primary", disabled=not enabled)

    if submitted:
        try:
            price = _positive_decimal(price_text, "Limit price", integral=True)
            quantity = _positive_quantity(quantity_text)
            if not symbol:
                raise ValueError("Nhập mã chứng khoán.")
            if not idempotency_key.strip():
                raise ValueError("Idempotency key không được để trống.")
        except ValueError as exc:
            st.session_state["terminal_order_result"] = ApiResponse(False, 422, message=str(exc))
            st.session_state["terminal_order_signature"] = account_id
        else:
            result = client.post(
                "/trading/orders",
                json_body={
                    "account_id": account_id,
                    "symbol": symbol,
                    "side": side,
                    "order_type": "LIMIT",
                    "quantity": quantity,
                    "limit_price": int(price),
                    "idempotency_key": idempotency_key.strip(),
                },
            )
            st.session_state["terminal_order_result"] = result
            st.session_state["terminal_order_signature"] = account_id
            if result.ok and isinstance(result.data, dict):
                st.session_state["terminal_last_created_order"] = result.data
                st.session_state["terminal_last_created_order_account"] = account_id
                st.session_state["_rotate_terminal_order_idempotency"] = True
    if st.session_state.get("terminal_order_signature") == account_id:
        _render_order_result(st.session_state.get("terminal_order_result"))


def _render_conditional_entry(
    client: BackendClient, session_id: str, account_id: str, enabled: bool
) -> None:
    st.markdown("#### Tạo Stop Loss / Take Profit / Trailing Stop")
    st.caption("Lệnh điều kiện được theo dõi theo mức giá bạn chọn.")
    _prepare_idempotency("terminal_conditional_idempotency")
    condition_type = st.selectbox(
        "Điều kiện",
        options=["STOP_LOSS", "TAKE_PROFIT", "TRAILING_STOP"],
        format_func=lambda value: {
            "STOP_LOSS": "Stop Loss",
            "TAKE_PROFIT": "Take Profit",
            "TRAILING_STOP": "Trailing Stop",
        }[value],
    )
    tif = st.selectbox("Thời hạn", options=["GTC", "GTD"], key="terminal_conditional_tif")
    with st.form("terminal_conditional_form"):
        symbol = st.text_input("Mã", key="terminal_conditional_symbol").strip().upper()
        quantity_text = st.text_input("Khối lượng", placeholder="Số nguyên dương")
        trigger_text = ""
        trailing_text = ""
        if condition_type == "TRAILING_STOP":
            trailing_text = st.text_input("Trailing Rate (Decimal fraction)", placeholder="Ví dụ: 0,05")
            st.caption("Trailing Stop bắt đầu theo dõi từ trade event hợp lệ đầu tiên.")
        else:
            trigger_text = st.text_input("Trigger price (VND)", placeholder="Ví dụ: 27600")
        limit_text = st.text_input("Limit price gửi sang OMS (VND)", placeholder="Ví dụ: 27600")
        expires_text = ""
        if tif == "GTD":
            expires_text = st.text_input(
                "Expires at (ISO 8601 có UTC offset)",
                placeholder="2026-12-31T09:00:00+00:00",
            )
        idem = st.session_state["terminal_conditional_idempotency"]
        submitted = st.form_submit_button("Tạo lệnh điều kiện", type="primary", disabled=not enabled)

    if submitted:
        try:
            limit_price = _positive_decimal(limit_text, "Limit price", integral=True)
            quantity = _positive_quantity(quantity_text)
            trigger_price: Decimal | None = None
            trailing_rate: Decimal | None = None
            if condition_type == "TRAILING_STOP":
                trailing_rate = _positive_decimal(trailing_text, "Trailing Rate")
                if not Decimal(0) < trailing_rate < Decimal(1):
                    raise ValueError("Trailing Rate phải nằm giữa 0 và 1.")
            else:
                trigger_price = _positive_decimal(trigger_text, "Trigger price")
            expires_at = _utc_expiry(expires_text) if tif == "GTD" else None
            if not symbol or not idem.strip():
                raise ValueError("Mã và Idempotency key không được để trống.")
        except ValueError as exc:
            st.session_state["terminal_conditional_result"] = ApiResponse(False, 422, message=str(exc))
            st.session_state["terminal_conditional_signature"] = (session_id, account_id)
        else:
            body: dict[str, object] = {
                "session_id": session_id,
                "account_id": account_id,
                "symbol": symbol,
                "condition_type": condition_type,
                "quantity": quantity,
                "trigger_price": str(trigger_price) if trigger_price is not None else None,
                "trailing_rate": str(trailing_rate) if trailing_rate is not None else None,
                "order_type": "LIMIT",
                "limit_price": str(limit_price),
                "time_in_force": tif,
                "expires_at": expires_at,
                "idempotency_key": idem.strip(),
            }
            result = client.post("/conditional-orders", json_body=body)
            st.session_state["terminal_conditional_result"] = result
            st.session_state["terminal_conditional_signature"] = (session_id, account_id)
            if result.ok:
                st.session_state["_rotate_terminal_conditional_idempotency"] = True
    if st.session_state.get("terminal_conditional_signature") == (session_id, account_id):
        _render_conditional_result(st.session_state.get("terminal_conditional_result"))


def _render_oco_entry(
    client: BackendClient, session_id: str, account_id: str, enabled: bool
) -> None:
    st.markdown("#### Tạo cặp OCO")
    st.caption("Kết hợp Stop Loss và Take Profit cho cùng mã và khối lượng.")
    _prepare_idempotency("terminal_oco_idempotency")
    tif = st.selectbox("Thời hạn", options=["GTC", "GTD"], key="terminal_oco_tif")
    with st.form("terminal_oco_form"):
        symbol = st.text_input("Mã", key="terminal_oco_symbol").strip().upper()
        quantity_text = st.text_input("Khối lượng", placeholder="Số nguyên dương")
        first, second = st.columns(2)
        stop_price = first.text_input("Stop Loss trigger price (VND)", placeholder="27600")
        stop_limit = second.text_input("Stop Loss LIMIT price (VND)", placeholder="27600")
        third, fourth = st.columns(2)
        take_price = third.text_input("Take Profit trigger price (VND)", placeholder="27600")
        take_limit = fourth.text_input("Take Profit LIMIT price (VND)", placeholder="27600")
        expires_text = ""
        if tif == "GTD":
            expires_text = st.text_input(
                "Expires at (ISO 8601 có UTC offset)",
                placeholder="2026-12-31T09:00:00+00:00",
            )
        idem = st.session_state["terminal_oco_idempotency"]
        submitted = st.form_submit_button("Tạo OCO", type="primary", disabled=not enabled)

    if submitted:
        try:
            payload = {
                "stop_price": _positive_decimal(stop_price, "Stop Loss trigger price"),
                "stop_limit_price": _positive_decimal(stop_limit, "Stop Loss LIMIT price", integral=True),
                "take_profit_price": _positive_decimal(take_price, "Take Profit trigger price"),
                "take_profit_limit_price": _positive_decimal(take_limit, "Take Profit LIMIT price", integral=True),
            }
            quantity = _positive_quantity(quantity_text)
            expires_at = _utc_expiry(expires_text) if tif == "GTD" else None
            if not symbol or not idem.strip():
                raise ValueError("Mã và Idempotency key không được để trống.")
        except ValueError as exc:
            st.session_state["terminal_oco_result"] = ApiResponse(False, 422, message=str(exc))
            st.session_state["terminal_oco_signature"] = (session_id, account_id)
        else:
            body = {
                "session_id": session_id,
                "account_id": account_id,
                "symbol": symbol,
                "quantity": quantity,
                **{key: str(value) for key, value in payload.items()},
                "order_type": "LIMIT",
                "time_in_force": tif,
                "expires_at": expires_at,
                "idempotency_key": idem.strip(),
            }
            result = client.post("/conditional-orders/oco", json_body=body)
            st.session_state["terminal_oco_result"] = result
            st.session_state["terminal_oco_signature"] = (session_id, account_id)
            if result.ok:
                st.session_state["_rotate_terminal_oco_idempotency"] = True
    if st.session_state.get("terminal_oco_signature") == (session_id, account_id):
        _render_conditional_result(st.session_state.get("terminal_oco_result"))


def _render_conditional_orders(
    client: BackendClient, session_id: str, account_id: str, scope_verified: bool
) -> None:
    st.markdown("#### Conditional Orders")
    scope = (session_id, account_id)
    same_scope = st.session_state.get("terminal_conditional_list_scope") == scope
    offset = int(st.session_state.get("terminal_conditional_offset", 0)) if same_scope else 0
    result = st.session_state.get("terminal_conditional_list")
    page_rows = result.data if same_scope and isinstance(result, ApiResponse) and result.ok else None
    needs_refresh = bool(st.session_state.get("terminal_conditional_list_needs_refresh"))
    can_next = isinstance(page_rows, list) and len(page_rows) == 100 and not needs_refresh
    refresh_col, previous_col, next_col, cancel_col = st.columns([1.2, 1, 1, 2])
    refresh_clicked = refresh_col.button(
        "Tải danh sách",
        disabled=not scope_verified,
        key="terminal_conditional_refresh",
    )
    previous_clicked = previous_col.button(
        "Trang trước",
        disabled=not scope_verified or offset == 0 or needs_refresh,
        key="terminal_conditional_previous",
    )
    next_clicked = next_col.button(
        "Trang tiếp",
        disabled=not scope_verified or not can_next,
        key="terminal_conditional_next",
    )
    target_offset = 0 if refresh_clicked or not same_scope else max(0, offset - 100) if previous_clicked else offset + 100
    if refresh_clicked or previous_clicked or next_clicked or not same_scope:
        result = client.get(
            "/conditional-orders",
            params={
                "session_id": session_id,
                "account_id": account_id,
                "limit": 100,
                "offset": target_offset,
            },
        )
        st.session_state["terminal_conditional_list"] = result
        st.session_state["terminal_conditional_list_at"] = datetime.now(UTC).isoformat()
        st.session_state["terminal_conditional_list_scope"] = scope
        st.session_state["terminal_conditional_offset"] = target_offset
        st.session_state["terminal_conditional_list_needs_refresh"] = False
        offset = target_offset
    result = st.session_state.get("terminal_conditional_list")
    if st.session_state.get("terminal_conditional_list_scope") != scope:
        render_unavailable("Scope đã đổi. Nhấn Tải danh sách để đọc lại account hiện tại.")
    elif not isinstance(result, ApiResponse):
        render_unavailable("Nhấn Tải danh sách để truy vấn API.")
    elif not result.ok:
        render_api_response_error(result, title="Conditional Orders unavailable")
    elif not isinstance(result.data, list):
        render_unavailable("Conditional Orders API trả schema không hợp lệ.")
    elif not result.data:
        render_empty_table(["Mã", "Điều kiện", "Giá kích hoạt", "Giá đặt", "Khối lượng", "Trạng thái"], "Chưa có lệnh điều kiện trong tài khoản này.")
    elif st.session_state.get("terminal_conditional_list_needs_refresh"):
        render_unavailable("Danh sách đã thay đổi sau thao tác hủy. Nhấn Tải danh sách để lấy trạng thái mới.")
    else:
        records = [row for row in result.data if isinstance(row, dict)]
        choices = {str(row["conditional_id"]): row for row in records}
        with st.expander("Chi tiết lệnh điều kiện", expanded=False):
            selected_detail = st.selectbox("Chọn lệnh", list(choices), format_func=lambda value: f"{choices[value]['symbol']} · {choices[value]['condition_type']} · {value[:8]}")
            if st.button("Xem chi tiết", key="conditional_detail_load"):
                detail = client.get(f"/conditional-orders/{selected_detail}", params={"session_id": session_id, "account_id": account_id})
                if detail.ok:
                    _render_conditional_result(detail)
                else:
                    render_api_response_error(detail)
        rows = [
            {
                "Conditional ID": row.get("conditional_id"),
                "Mã": row.get("symbol"),
                "Điều kiện": row.get("condition_type"),
                "Trạng thái": display_status(row.get("status")),
                "Trigger price": format_vi_decimal(row.get("trigger_price")),
                "Trailing Rate": format_vi_decimal(row.get("trailing_rate")),
                "Limit price": format_vi_decimal(row.get("limit_price")),
                "Khối lượng": format_vi_integer(row.get("quantity")),
                "TIF": row.get("time_in_force"),
                "Expires at": vi_timestamp(row.get("expires_at")),
                "OMS Order ID": row.get("oms_order_id"),
                "Giải thích": "Xem Learning" if row.get("reason") else "—",
            }
            for row in records
        ]
        st.dataframe(pd.DataFrame(rows), hide_index=True, use_container_width=True)
        st.caption(
            f"Tải lúc {vi_timestamp(st.session_state.get('terminal_conditional_list_at'))} · "
            "Tối đa 100 lệnh mỗi trang."
        )
        active_ids = [
            str(row["conditional_id"])
            for row in records
            if row.get("status") == "ACTIVE" and row.get("conditional_id")
        ]
        if active_ids:
            selected = cancel_col.selectbox("Hủy Conditional ID đang ACTIVE", active_ids)
            if cancel_col.button("Hủy lệnh điều kiện", disabled=not scope_verified or st.session_state.get("frontend_market_capabilities", {}).get("runtime_mode") == "READ_ONLY_STARTUP"):
                canceled = client.delete(
                    f"/conditional-orders/{selected}",
                    params={"session_id": session_id, "account_id": account_id},
                )
                st.session_state["terminal_conditional_cancel_result"] = canceled
                st.session_state["terminal_conditional_cancel_scope"] = (session_id, account_id)
                if canceled.ok:
                    st.session_state["terminal_conditional_list_needs_refresh"] = True
                    st.info("Đã nhận response hủy. Tải danh sách lại để cập nhật trạng thái.")
                else:
                    render_api_response_error(canceled, title="Không hủy được Conditional Order")
    cancel_result = st.session_state.get("terminal_conditional_cancel_result")
    if (
        st.session_state.get("terminal_conditional_cancel_scope") == (session_id, account_id)
        and isinstance(cancel_result, ApiResponse)
        and cancel_result.ok
    ):
        _render_conditional_result(cancel_result)


def _render_order_amendment(client: BackendClient, session_id: str, account_id: str, enabled: bool) -> None:
    with st.expander("Sửa lệnh giới hạn đang chờ", expanded=False):
        current = st.session_state.get("terminal_orders_result")
        rows = current.data.get("items", []) if isinstance(current, ApiResponse) and current.ok and isinstance(current.data, dict) and current.data.get("session_id") == session_id and current.data.get("account_id") == account_id else []
        eligible = {str(row["order_id"]): row for row in rows if row.get("status") in {"PENDING", "PARTIALLY_FILLED"} and row.get("order_type") == "LIMIT"}
        if not eligible:
            st.caption("Chưa có lệnh giới hạn đủ điều kiện sửa trong trang đang xem.")
            return
        with st.form("terminal_amend_form"):
            selected = st.selectbox("Lệnh", list(eligible), format_func=lambda value: f"{eligible[value]['symbol']} · {eligible[value]['side']} · {value[:8]}")
            quantity_text = st.text_input("Tổng khối lượng sau sửa")
            price_text = st.text_input("Giá giới hạn mới (VND)")
            retain = st.checkbox("Yêu cầu giữ thứ tự ưu tiên nếu đủ điều kiện")
            submitted = st.form_submit_button("Sửa lệnh mô phỏng", disabled=not enabled)
        if not enabled:
            st.caption("Sửa lệnh tạm thời chưa khả dụng trong chế độ xem.")
        if submitted:
            try:
                quantity = _positive_quantity(quantity_text)
                price = int(_positive_decimal(price_text, "Giá giới hạn", integral=True))
            except ValueError:
                st.warning("Nhập giá và khối lượng nguyên dương hợp lệ.")
            else:
                signature = (session_id, account_id, selected, quantity, price, retain)
                if st.session_state.get("terminal_amend_signature") != signature:
                    st.session_state["terminal_amend_signature"] = signature
                    st.session_state["terminal_amend_key"] = str(uuid4())
                result = client.patch(f"/trading/orders/{selected}", json_body={"quantity": quantity, "limit_price": price, "retain_priority": retain, "idempotency_key": st.session_state["terminal_amend_key"]})
                _render_order_result(result, title="Sửa lệnh")
                if result.ok:
                    st.session_state.pop("terminal_history_signature", None)
                    st.session_state.pop("terminal_buying_power_signature", None)
                    st.session_state.pop("terminal_amend_signature", None)
                    st.rerun()


def _render_order_result(result: object, *, title: str = "Phản hồi OMS") -> None:
    if not isinstance(result, ApiResponse):
        return
    if not result.ok:
        render_api_response_error(result, title=title)
        return
    if not isinstance(result.data, dict):
        render_unavailable("API không trả response order hợp lệ.")
        return
    data = result.data
    message = (
        f"Lệnh mô phỏng · {data.get('symbol', '—')} · "
        f"{data.get('symbol', '—')} {data.get('side', '—')}"
    )
    if data.get("status") == "REJECTED":
        st.warning(message)
    else:
        st.success(message)
    st.caption(
        f"Khối lượng {format_vi_integer(data.get('quantity'))} · "
        f"đã khớp {format_vi_integer(data.get('executed_quantity'))} · "
        f"còn lại {format_vi_integer(data.get('remaining_quantity'))} · "
        f"Limit {format_vi_integer(data.get('limit_price'), suffix=' VND')}"
    )
    st.caption("Đây là response tại thời điểm thao tác, không phải danh sách trạng thái cập nhật liên tục.")


def _render_conditional_result(result: object) -> None:
    if not isinstance(result, ApiResponse):
        return
    if not result.ok:
        render_api_response_error(result, title="Conditional Order API")
        return
    if isinstance(result.data, dict):
        if isinstance(result.data.get("orders"), list):
            records = result.data["orders"]
        else:
            records = [result.data]
    else:
        render_unavailable("Conditional Order response không đúng schema.")
        return
    for row in records:
        if not isinstance(row, dict):
            continue
        message = (
            f"{row.get('condition_type', 'OCO')} · {display_status(row.get('status'))} · "
            "Lệnh điều kiện mô phỏng"
        )
        if row.get("status") == "REJECTED":
            st.warning(message)
        else:
            st.success(message)
        if row.get("reason"):
            st.caption("Lệnh chưa đủ điều kiện thực hiện.")


def _positive_decimal(value: str, label: str, *, integral: bool = False) -> Decimal:
    parsed = parse_decimal_text(value)
    if parsed <= 0:
        raise ValueError(f"{label} phải lớn hơn 0.")
    if integral and parsed != parsed.to_integral_value():
        raise ValueError(f"{label} phải là số nguyên VND theo API hiện tại.")
    return parsed


def _positive_quantity(value: str) -> int:
    text = value.strip()
    if not text.isascii() or not text.isdecimal() or int(text) <= 0:
        raise ValueError("Khối lượng phải là số nguyên dương.")
    return int(text)


def _utc_expiry(value: str) -> str:
    if not value.strip():
        raise ValueError("GTD bắt buộc có Expires at.")
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("Expires at phải là ISO 8601 hợp lệ.") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("Expires at phải có UTC offset rõ ràng.")
    return parsed.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _prepare_idempotency(key: str) -> None:
    rotate_key = f"_rotate_{key}"
    if st.session_state.pop(rotate_key, False):
        st.session_state[key] = str(uuid4())
    st.session_state.setdefault(key, str(uuid4()))
