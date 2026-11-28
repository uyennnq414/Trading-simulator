"""Simulation-only order entry through the existing FastAPI contracts."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from html import escape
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
    render_page_intro,
    render_ssi_observations,
    render_unavailable,
    render_empty_table,
    display_status,
    render_exchange_rules,
    selected_scope,
    toast_failure,
    vi_timestamp,
)
from trading_simulator.app.pages.price_board import explain


def render(*, embedded: bool = False) -> None:
    client: BackendClient = st.session_state["_frontend_api_client"]
    settings = frontend_settings()
    if embedded:
        st.markdown("#### Lệnh mô phỏng")
    else:
        render_page_intro(
            "Trading Terminal",
            "Theo dõi giá và đặt lệnh trong tài khoản mô phỏng.",
        )
    viewed_symbol = str(
        st.session_state.get("terminal_quote_symbol") or st.session_state.get("ssi_latest_quote_loaded_symbol") or ""
    ).strip().upper()
    if len(viewed_symbol) > 16:
        viewed_symbol = ""
    status, session_id, account_id, scope_verified = selected_scope()
    status_params = {"symbol": viewed_symbol} if viewed_symbol else {}
    if scope_verified:
        status_params["session_id"] = session_id
    runtime_status = client.get("/market/ssi/status", params=status_params)
    capabilities = runtime_status.data if runtime_status.ok and isinstance(runtime_status.data, dict) else {}
    matching_available = capabilities.get("matching_status") == "AVAILABLE"
    entry_available = capabilities.get("order_entry_status") == "AVAILABLE"
    read_only_startup = capabilities.get("runtime_mode") == "READ_ONLY_STARTUP"
    if embedded:
        # Market Watch đặt lệnh qua popup của bảng giá; mục nhúng chỉ hiển thị tài khoản và sổ lệnh.
        if not scope_verified:
            st.info("Chưa có phiên mô phỏng đang hoạt động cho nguồn dữ liệu hiện tại.")
        _render_buying_power(client, session_id, account_id, scope_verified and settings.simulation_mode, symbol=viewed_symbol)
        _render_order_history(
            client, session_id, account_id,
            scope_verified and settings.simulation_mode and not read_only_startup,
        )
        return
    if settings.market_data_source.upper() == "SQLITE_HISTORICAL" and not entry_available:
        st.info("Chưa có độ sâu và trạng thái giao dịch được xác nhận cho mã này tại mốc mô phỏng.")
    elif not entry_available:
        render_unavailable(str(capabilities.get("order_entry_reason") or ""), blocked=True)
    elif not matching_available:
        st.info("Lệnh đã tiếp nhận sẽ chờ thanh khoản đủ điều kiện.")
    if read_only_startup:
        st.caption("Chế độ xem đang bật.")
    if capabilities.get("simulation_session_basis") == "SIMULATED_SESSION_BY_SCHEDULE":
        st.caption("Phiên mô phỏng theo lịch. Trạng thái SSI chưa được xác nhận.")
    if capabilities.get("simulation_security_basis") == "SIMULATED_ELIGIBILITY_UNCONFIRMED":
        st.caption("Mã đủ điều kiện mô phỏng. Trạng thái giao dịch thực tế của mã chưa được xác minh.")

    if not settings.simulation_mode:
        render_unavailable("SIMULATION_MODE không bật trong cấu hình frontend.", blocked=True)
    elif not scope_verified:
        auto_result = st.session_state.get("terminal_active_scope_result")
        if isinstance(auto_result, ApiResponse) and auto_result.status_code == 404:
            scope_help = "Chưa có phiên mô phỏng phù hợp với nguồn dữ liệu hiện tại."
        elif isinstance(auto_result, ApiResponse) and auto_result.status_code == 409:
            scope_help = (
                "Có nhiều phiên đang hoạt động. Chọn phiên của bạn ở thanh bên."
            )
        else:
            scope_help = (
                "Chưa tải được phiên mô phỏng. Thử chọn lại phiên ở thanh bên."
            )
        st.info(scope_help)
    else:
        st.caption("Tài khoản mô phỏng đang hoạt động.")

    order_entry_enabled = (
        scope_verified and settings.simulation_mode and entry_available and not read_only_startup
    )
    quote_tab, order_tab = st.tabs(["Mã chứng khoán", "Lệnh LO"])
    with quote_tab:
        _render_quote_lookup(client)
    with order_tab:
        st.caption("Giao dịch mô phỏng mới không có phí và thuế.")
        _render_order_entry(client, account_id, order_entry_enabled)

    st.markdown("#### Buying Power & Reservation")
    _render_buying_power(client, session_id, account_id, scope_verified and settings.simulation_mode, symbol=viewed_symbol)
    st.markdown("#### Order History & Execution History")
    _render_order_history(client, session_id, account_id, scope_verified and settings.simulation_mode)
    _render_order_amendment(client, session_id, account_id, order_entry_enabled)


def _render_buying_power(
    client: BackendClient, session_id: str, account_id: str, enabled: bool, *, symbol: str | None
) -> None:
    if not parse_uuid(session_id) or not parse_uuid(account_id):
        render_unavailable("Chọn session/account hợp lệ ở sidebar.")
        return
    signature = (session_id, account_id, symbol)
    params = {"limit": 50, "offset": 0, **({"symbol": symbol} if symbol else {})}
    if st.button("Làm mới sức mua", key="terminal_load_buying_power") or st.session_state.get("terminal_buying_power_signature") != signature:
        st.session_state["terminal_buying_power_result"] = client.get(
            f"/portfolio/sessions/{session_id}/accounts/{account_id}/buying-power",
            params=params,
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
        for column, label in zip(st.columns(2), ("Tiền khả dụng", "Tổng sức mua")):
            column.metric(label, "—")
        render_empty_table(["Mã", "Khối lượng còn lại", "Tiền giữ chỗ", "Chứng khoán giữ chỗ"])
        return
    data = result.data
    power = data.get("buying_power") or {}
    if power.get("data_status") == "AVAILABLE":
        first, second = st.columns(2)
        first.metric("Tiền khả dụng", format_vi_integer(power.get("available_cash_vnd"), suffix=" VND"))
        second.metric("Tổng sức mua", format_vi_integer(power.get("total_vnd"), suffix=" VND"))
    else:
        render_unavailable(str(power.get("reason") or "BUYING_POWER_INPUTS_UNAVAILABLE"))

    st.caption(f"Nguồn dữ liệu: {data.get('source', '—')} · chỉ giữ chỗ đang ACTIVE.")
    if data.get("selected_symbol"):
        st.caption(
            f"{data['selected_symbol']} khả dụng: "
            f"{format_vi_integer(data.get('available_securities_quantity'))} cổ phiếu"
        )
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
                        "CK giữ chỗ": format_vi_integer(row.get("reserved_securities_quantity")),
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
        render_empty_table(["Mã", "Khối lượng còn lại", "Tiền giữ chỗ", "Chứng khoán giữ chỗ"], "Chưa có tài sản giữ chỗ trong trang này.")
    if data.get("next_offset") is not None and st.button(
        "Tải reservation tiếp", key="terminal_reservation_next"
    ):
        st.session_state["terminal_buying_power_result"] = client.get(
            f"/portfolio/sessions/{session_id}/accounts/{account_id}/buying-power",
            params={**params, "offset": int(data["next_offset"])},
        )
        st.rerun()


def _render_order_history(
    client: BackendClient, session_id: str, account_id: str, enabled: bool
) -> None:
    if not parse_uuid(session_id) or not parse_uuid(account_id):
        render_unavailable("Chọn session/account hợp lệ ở sidebar.")
        return
    view = st.segmented_control(
        "Hiển thị", ["active", "all", "hidden"], default="active", key="terminal_order_view",
        format_func=lambda value: {"active": "Đang hiển thị", "all": "Lịch sử đầy đủ", "hidden": "Đã ẩn"}[value],
        label_visibility="collapsed",
    ) or "active"
    with st.form("terminal_history_filters"):
        first, second = st.columns(2)
        symbol = first.text_input("Lọc mã", key="terminal_history_symbol").strip().upper()
        status = second.selectbox(
            "Trạng thái lệnh",
            options=["Tất cả", "NEW", "PENDING", "PARTIALLY_FILLED", "FILLED", "CANCEL_REQUESTED", "CANCELED", "REJECTED", "EXPIRED"],
            key="terminal_history_status",
        )
        submitted = st.form_submit_button("Tải lịch sử", type="primary")
    signature = (session_id, account_id, symbol, "" if status == "Tất cả" else status, view)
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
        if order_result.data.get("view_state_status") == "SCHEMA_UPGRADE_REQUIRED":
            st.caption("Ẩn lệnh cần nâng cấp database (alembic upgrade head); danh sách đang hiển thị toàn bộ lịch sử.")
        if orders:
            _render_order_rows(client, session_id, account_id, orders, enabled, symbol, status)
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


_OPEN = {"PENDING", "PARTIALLY_FILLED", "NEW"}
_FINISHED = {"FILLED", "CANCELED", "CANCELLED", "REJECTED", "EXPIRED"}


def _reload_orders(client: BackendClient, session_id: str, account_id: str, symbol: str, status: str) -> None:
    st.session_state.pop("terminal_buying_power_signature", None)
    _load_order_history_page(
        client, session_id, account_id, symbol, status,
        int(st.session_state.get("terminal_order_offset", 0)),
        int(st.session_state.get("terminal_execution_offset", 0)),
    )


def _action_key(name: str, order_id: str) -> str:
    """Stable idempotency key per pending action, rotated after success (safe retries)."""
    state_key = f"terminal_{name}_key_{order_id}"
    st.session_state.setdefault(state_key, str(uuid4()))
    return st.session_state[state_key]


_TYPE_LABELS = {"LIMIT": "LO", "ATO": "ATO", "ATC": "ATC", "MTL": "MTL"}


def _render_order_rows(
    client: BackendClient, session_id: str, account_id: str, orders: list, enabled: bool, symbol: str, status: str,
) -> None:
    """Sổ lệnh: Sửa/Hủy cho lệnh đang mở, Ẩn/Hiện cho lệnh đã kết thúc (không xóa dữ liệu)."""
    st.markdown(
        "<div class='ob-row head'><span>Mã</span><span>Chiều</span><span>Loại · Giá</span><span>KL đặt</span>"
        "<span>Đã khớp</span><span>Còn chờ</span><span>Trạng thái</span><span>Thời gian</span></div>",
        unsafe_allow_html=True,
    )
    for row in orders:
        if not isinstance(row, dict):
            continue
        order_id = parse_uuid(row.get("order_id"))
        if order_id is None:
            continue
        state = str(row.get("status"))
        side = str(row.get("side"))
        tone = "open" if state in _OPEN else "done" if state == "FILLED" else ""
        original = str(row.get("original_order_type") or row.get("order_type") or "LIMIT")
        current = str(row.get("current_order_type") or original)
        type_text = _TYPE_LABELS.get(original, original)
        if original == "MTL" and current == "LIMIT":
            type_text = "MTL→LO"  # remainder converted at mtl_conversion_price
        price_value = row.get("mtl_conversion_price") if original == "MTL" else row.get("limit_price")
        price_text = f"{type_text} {format_vi_integer(price_value)}" if price_value is not None else type_text
        blocker = row.get("change_blocker")
        can_change = enabled and not blocker
        can_amend = can_change and current == "LIMIT"
        info, actions = st.columns([6.2, 2.4], vertical_alignment="center")
        info.markdown(
            f"<div class='ob-row{' ob-hidden' if row.get('hidden') else ''}'><b>{row.get('symbol')}</b>"
            f"<span class='{'ob-buy' if side == 'BUY' else 'ob-sell'}'>{'MUA' if side == 'BUY' else 'BÁN'}</span>"
            f"<span>{escape(price_text)}</span><span>{format_vi_integer(row.get('quantity'))}</span>"
            f"<span>{format_vi_integer(row.get('executed_quantity'))}</span><span>{format_vi_integer(row.get('remaining_quantity'))}</span>"
            f"<span><i class='ob-status {tone}'>{display_status(state)}</i>{' · đã ẩn' if row.get('hidden') else ''}</span>"
            f"<span>{vi_timestamp(row.get('created_at'))[-8:]}</span></div>",
            unsafe_allow_html=True,
        )
        with actions:
            if state in _OPEN:
                edit_col, cancel_col = st.columns(2)
                reason = explain(blocker) if blocker else None
                if edit_col.button("Sửa", key=f"ob_edit_{order_id}", disabled=not can_amend, use_container_width=True,
                                   help=reason or (None if current == "LIMIT" else "Chỉ sửa được lệnh LO.")):
                    _amend_dialog(client, session_id, account_id, row, symbol, status)
                partial = state == "PARTIALLY_FILLED"
                if cancel_col.button("Hủy phần còn lại" if partial else "Hủy", key=f"ob_cancel_{order_id}",
                                     disabled=not can_change, use_container_width=True, help=reason):
                    result = client.delete(
                        f"/trading/orders/{order_id}", params={"session_id": session_id, "account_id": account_id},
                        json_body={"idempotency_key": _action_key("cancel", order_id)},
                    )
                    if result.ok:
                        st.session_state.pop(f"terminal_cancel_key_{order_id}", None)
                        _reload_orders(client, session_id, account_id, symbol, status)
                        st.rerun()
                    else:
                        toast_failure(f"Không hủy được lệnh {row.get('symbol')}", result)
            elif state in _FINISHED:
                hidden = bool(row.get("hidden"))
                if st.button("Hiện lại" if hidden else "Ẩn", key=f"ob_hide_{order_id}", use_container_width=True,
                             help="Chỉ ẩn khỏi danh sách hiển thị; lịch sử lệnh, khớp, sổ cái và Analytics giữ nguyên."):
                    result = client.post(
                        f"/trading/orders/{order_id}/view", params={"session_id": session_id, "account_id": account_id},
                        json_body={"hidden": not hidden},
                    )
                    if result.ok:
                        if hidden:
                            st.toast(f"**Đã hiện lại lệnh** · {row.get('symbol')}", icon=":material/visibility:", duration=5)
                        _reload_orders(client, session_id, account_id, symbol, status)
                        st.rerun()
                    else:
                        toast_failure(f"Không cập nhật được hiển thị lệnh {row.get('symbol')}", result)


@st.dialog("Sửa lệnh", width="small")
def _amend_dialog(client: BackendClient, session_id: str, account_id: str, row: dict, symbol: str, status: str) -> None:
    order_id = str(row.get("order_id"))
    executed = int(row.get("executed_quantity") or 0)
    old_price, old_quantity = int(row.get("limit_price") or 0), int(row.get("quantity") or 0)
    st.markdown(f"**{row.get('symbol')}** · {'MUA' if row.get('side') == 'BUY' else 'BÁN'} · đã khớp "
                f"{format_vi_integer(executed)} / {format_vi_integer(old_quantity)}")
    tick = 10 if old_price < 10_000 else 50 if old_price < 50_000 else 100
    price = st.number_input("Giá mới (VND)", min_value=10, value=old_price, step=tick, key=f"amend_price_{order_id}")
    quantity = st.number_input("Tổng khối lượng mới (gồm phần đã khớp)", min_value=executed + 100,
                               value=max(old_quantity, executed + 100), step=100, key=f"amend_qty_{order_id}")
    retain = int(price) == old_price and int(quantity) < old_quantity
    st.caption("Giữ thứ tự ưu tiên: chỉ khi giữ nguyên giá và giảm khối lượng." if retain else
               "Đổi giá hoặc tăng khối lượng: lệnh mất ưu tiên và xếp lại theo thời điểm sửa (quy tắc OMS).")
    if st.button("Xác nhận sửa", type="primary", use_container_width=True, key=f"amend_submit_{order_id}"):
        if (int(quantity) - executed) % 100:
            st.error("Phần còn chờ phải là bội số của lô 100.")
            return
        result = client.patch(f"/trading/orders/{order_id}", json_body={
            "quantity": int(quantity), "limit_price": int(price), "retain_priority": retain,
            # One key per (order, new price, new quantity): a retry of the same request is
            # idempotent, a different amendment gets a fresh key.
            "idempotency_key": _action_key(f"amend_{int(price)}_{int(quantity)}", order_id),
        })
        if result.ok:
            st.session_state.pop(f"terminal_amend_{int(price)}_{int(quantity)}_key_{order_id}", None)
            _reload_orders(client, session_id, account_id, symbol, status)
            st.rerun()
        else:
            toast_failure(f"Không sửa được lệnh {row.get('symbol')}", result)


def _load_order_history_page(
    client: BackendClient,
    session_id: str,
    account_id: str,
    symbol: str,
    status: str,
    order_offset: int,
    execution_offset: int,
) -> None:
    order_params: dict[str, object] = {
        "limit": 50, "offset": order_offset, "view": st.session_state.get("terminal_order_view") or "active",
    }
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
    if symbol and frontend_settings().market_data_source.upper() in {"SSI", "SQLITE_HISTORICAL"}:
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
                st.session_state.pop("terminal_buying_power_signature", None)
                st.session_state.pop("terminal_history_signature", None)
                st.session_state["terminal_last_created_order"] = result.data
                st.session_state["terminal_last_created_order_account"] = account_id
                st.session_state["_rotate_terminal_order_idempotency"] = True
    if st.session_state.get("terminal_order_signature") == account_id:
        _render_order_result(st.session_state.get("terminal_order_result"))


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


def _render_order_result(result: object, *, title: str = "Kết quả thao tác lệnh") -> None:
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
    st.caption("Trạng thái ghi nhận tại thời điểm thao tác.")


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


def _prepare_idempotency(key: str) -> None:
    rotate_key = f"_rotate_{key}"
    if st.session_state.pop(rotate_key, False):
        st.session_state[key] = str(uuid4())
    st.session_state.setdefault(key, str(uuid4()))
