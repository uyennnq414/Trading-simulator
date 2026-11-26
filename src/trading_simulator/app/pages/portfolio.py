"""Portfolio page backed by Analytics and risk read endpoints that already exist."""

from datetime import UTC, date, datetime, timedelta
from typing import Any

import pandas as pd
import streamlit as st

from trading_simulator.app.frontend_common import (
    ApiResponse,
    BackendClient,
    business_today,
    date_period_params,
    format_fraction_percent,
    format_vi_decimal,
    format_vi_integer,
    parse_uuid,
    render_api_response_error,
    card,
    render_page_intro,
    render_unavailable,
    section_title,
    render_empty_table,
    display_status,
    selected_scope,
    vi_timestamp,
)


def render() -> None:
    client: BackendClient = st.session_state["_frontend_api_client"]
    render_page_intro(
        "Portfolio",
        "Theo dõi tài sản, NAV, nghĩa vụ thanh toán và cảnh báo rủi ro của phiên mô phỏng.",
    )

    status, session_id, account_id, scope_verified = selected_scope()
    if not parse_uuid(session_id) or not parse_uuid(account_id):
        render_unavailable("Chọn session/account hợp lệ ở sidebar.")
        return

    with card("pf_current"):
        section_title("Số dư, NAV và vị thế hiện tại", "wallet")
        _render_current_portfolio(client, session_id, account_id)

    today = business_today()
    with card("pf_nav"):
        section_title("Hiệu quả NAV theo kỳ", "analytics")
        start_col, end_col, load_col, next_col = st.columns([1, 1, 0.8, 0.8], vertical_alignment="bottom")
        start_date = start_col.date_input(
            "Từ ngày",
            value=st.session_state.get("portfolio_start_date", today - timedelta(days=30)),
            key="portfolio_start_date",
        )
        end_date = end_col.date_input(
            "Đến ngày",
            value=st.session_state.get("portfolio_end_date", today),
            key="portfolio_end_date",
        )

        signature = _signature(session_id, account_id, start_date, end_date)
        has_current_cursor = (
            bool(st.session_state.get("portfolio_next_cursor"))
            and st.session_state.get("portfolio_cursor_signature") == signature
        )
        load_clicked = load_col.button("Tải NAV snapshot", type="primary", key="portfolio_load", use_container_width=True)
        next_clicked = next_col.button(
            "Trang snapshot tiếp",
            disabled=not has_current_cursor,
            key="portfolio_next",
            use_container_width=True,
        )
        if load_clicked or st.session_state.get("portfolio_signature") != signature:
            st.session_state["portfolio_cursor"] = None
            _load_snapshot_page(
                client,
                session_id,
                account_id,
                start_date,
                end_date,
                cursor=None,
            )
        elif next_clicked:
            cursor = st.session_state.get("portfolio_next_cursor")
            _load_snapshot_page(
                client,
                session_id,
                account_id,
                start_date,
                end_date,
                cursor=cursor,
            )

        result = st.session_state.get("portfolio_result")
        if st.session_state.get("portfolio_signature") != signature:
            render_unavailable("Scope hoặc khoảng thời gian đã đổi. Nhấn Tải NAV snapshot để truy vấn lại.")
        elif isinstance(result, ApiResponse) and not result.ok:
            render_api_response_error(result, title="Portfolio snapshot unavailable")
        elif isinstance(result, ApiResponse) and isinstance(result.data, dict):
            _render_nav_summary(result.data)
            from trading_simulator.app.pages.analytics import _render_chart
            visuals = result.data.get("visualizations") or {}
            left_chart, right_chart = st.columns(2)
            with left_chart, card("pf_chart_nav"):
                section_title("Diễn biến NAV", "analytics")
                _render_chart("Diễn biến NAV", visuals.get("equity_curve"), "line")
            with right_chart, card("pf_chart_alloc"):
                section_title("Phân bổ tài sản", "pie")
                _render_chart("Phân bổ tài sản", visuals.get("asset_allocation"), "allocation")
            _render_snapshot_table(result.data.get("snapshots"))
            st.caption(f"Lần tải gần nhất: {vi_timestamp(st.session_state.get('portfolio_fetched_at'))} · page snapshot hiện tại.")
            if result.data.get("next_cursor"):
                st.caption("Có trang NAV tiếp theo. Beginning/Ending NAV và metric của API vẫn thuộc toàn khoảng.")
        else:
            render_unavailable("Chưa tải NAV snapshot.")

    power_col, settle_col = st.columns(2, gap="medium")
    with power_col, card("pf_power"):
        section_title("Sức mua và tài sản giữ chỗ", "coins")
        _render_buying_power_and_reservations(client, session_id, account_id)
    with settle_col, card("pf_settlement"):
        section_title("Nghĩa vụ thanh toán", "clock")
        _render_settlement_obligations(client, session_id, account_id)

    with card("pf_risk"):
        section_title("Ký quỹ và rủi ro", "shield")
        if scope_verified:
            if st.button("Làm mới cảnh báo", key="portfolio_load_margin") or st.session_state.get("portfolio_margin_account") != account_id:
                st.session_state["portfolio_margin_result"] = client.get(
                    f"/risk/accounts/{account_id}/margin",
                    params={"session_id": session_id},
                )
                st.session_state["portfolio_margin_account"] = account_id
                st.session_state["portfolio_margin_fetched_at"] = datetime.now(UTC).isoformat()
            if st.session_state.get("portfolio_margin_account") == account_id:
                _render_margin_warning(st.session_state.get("portfolio_margin_result"))
            else:
                render_unavailable("Nhấn Tải Margin Warning để đọc account hiện tại.")
        else:
            render_unavailable(
                "Margin Warning cần session/account đã nạp và được xác nhận ở sidebar.",
                blocked=True,
            )
        _render_margin_scenarios(client, session_id, account_id, scope_verified)

    with card("pf_corporate"):
        section_title("Sự kiện doanh nghiệp", "calendar")
        st.info("Cổ tức, quyền mua và điều chỉnh cổ phiếu tạm thời chưa khả dụng.")
        render_empty_table(["Mã", "Sự kiện", "Ngày giao dịch không hưởng quyền", "Ngày thực hiện", "Trạng thái"])


def _render_margin_scenarios(client: BackendClient, session_id: str, account_id: str, scope_verified: bool) -> None:
    with st.expander("Minh họa ảnh hưởng khi giá giảm", expanded=False):
        current = st.session_state.get("portfolio_margin_result")
        ready = scope_verified and isinstance(current, ApiResponse) and current.ok
        with st.form("portfolio_margin_scenarios"):
            declines = st.text_input("Các mức giảm giá (%)", placeholder="Nhập các mức cần minh họa, ngăn cách bằng dấu chấm phẩy")
            submitted = st.form_submit_button("Xem minh họa", disabled=not ready)
        if not ready:
            st.caption("Cần tài khoản margin phù hợp và dữ liệu định giá đầy đủ để minh họa.")
        if submitted:
            from trading_simulator.app.frontend_common import parse_decimal_text
            try:
                values = [str(parse_decimal_text(item.strip())) for item in declines.split(";") if item.strip()]
                if not 1 <= len(values) <= 10:
                    raise ValueError("Chọn từ một đến mười mức giảm.")
            except ValueError:
                st.warning("Nhập từ một đến mười mức giảm giá hợp lệ.")
            else:
                result = client.post(f"/risk/accounts/{account_id}/margin/scenarios", params={"session_id": session_id}, json_body={"declines_percent": values})
                if not result.ok:
                    render_api_response_error(result)
                else:
                    st.dataframe(pd.DataFrame([
                        {"Giảm giá (%)": row.get("decline_percent"), "Giá trị trước": format_vi_integer(row.get("market_value_before_vnd")), "Giá trị sau": format_vi_integer(row.get("market_value_after_vnd")), "Tỷ lệ ký quỹ": format_vi_decimal(row.get("margin_ratio"))}
                        for row in result.data
                    ]), hide_index=True, use_container_width=True)



def _render_current_portfolio(client: BackendClient, session_id: str, account_id: str) -> None:
    signature = (session_id, account_id)
    if st.button("Làm mới", key="portfolio_current_load") or st.session_state.get("portfolio_current_signature") != signature:
        st.session_state["portfolio_current_result"] = client.get(
            f"/portfolio/sessions/{session_id}/accounts/{account_id}/summary",
            params={"limit": 100, "offset": 0},
        )
        st.session_state["portfolio_current_signature"] = signature
        st.session_state["portfolio_current_offset"] = 0
        st.session_state["portfolio_current_fetched_at"] = datetime.now(UTC).isoformat()
    result = st.session_state.get("portfolio_current_result")
    if st.session_state.get("portfolio_current_signature") != signature:
        render_unavailable("Nhấn Tải danh mục hiện tại để truy vấn đúng session/account.")
        return
    if not isinstance(result, ApiResponse):
        render_unavailable("Chưa tải số dư và vị thế.")
        return
    if not result.ok or not isinstance(result.data, dict):
        render_api_response_error(result, title="Danh mục")
        for column, label in zip(st.columns(4), ("NAV", "Tiền mặt", "Giá trị chứng khoán", "Sức mua")):
            column.metric(label, "—")
        render_empty_table(["Mã", "Khối lượng", "Giá vốn", "Giá thị trường", "Giá trị", "P&L"])
        return
    data = result.data
    cash = data.get("cash") or {}
    valuation = data.get("valuation") or {}
    first, second, third, fourth = st.columns(4)
    first.metric("Cash Balance", format_vi_integer(cash.get("balance_vnd"), suffix=" VND"))
    second.metric("Cash khả dụng", format_vi_integer(cash.get("available_cash_vnd"), suffix=" VND"))
    third.metric("NAV", format_vi_integer(valuation.get("nav_vnd"), suffix=" VND"))
    fourth.metric("Nợ margin", format_vi_integer(cash.get("margin_debt_vnd"), suffix=" VND"))
    if valuation.get("data_status") != "AVAILABLE":
        render_unavailable(str(valuation.get("reason") or "PORTFOLIO_VALUATION_NOT_AVAILABLE"))
    positions = data.get("positions") or []
    if positions:
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "Mã": row.get("symbol"),
                        "Khối lượng settled": format_vi_integer(row.get("quantity")),
                        "Chờ giao": format_vi_integer(row.get("pending_quantity")),
                        "Giữ chỗ": format_vi_integer(row.get("reserved_quantity")),
                        "Chờ nhận": format_vi_integer(row.get("pending_delivery_quantity")),
                        "Giá vốn bình quân (API)": format_vi_decimal(row.get("average_cost")),
                        "Giá đánh dấu (API)": format_vi_integer(row.get("mark_price_vnd")),
                        "Giá trị thị trường (API)": format_vi_integer(row.get("market_value_vnd")),
                        "P&L": "Chưa có dữ liệu",
                        "Cập nhật giá": vi_timestamp(row.get("quote_observed_at")),
                    }
                    for row in positions
                    if isinstance(row, dict)
                ]
            ),
            hide_index=True,
            use_container_width=True,
        )
    else:
        render_empty_table(["Mã", "Khối lượng đã về", "Chờ nhận", "Giá vốn", "Giá thị trường", "Giá trị", "P&L"], "Chưa có vị thế chứng khoán trong trang này.")
    st.caption(f"Nguồn {data.get('source')} · {vi_timestamp(st.session_state.get('portfolio_current_fetched_at'))}")
    offset = int(st.session_state.get("portfolio_current_offset", 0))
    previous, next_page = st.columns(2)
    with previous:
        if st.button("Vị thế · trang trước", disabled=offset == 0, key="portfolio_positions_prev"):
            next_offset = max(0, offset - 100)
            st.session_state["portfolio_current_offset"] = next_offset
            st.session_state["portfolio_current_result"] = client.get(
                f"/portfolio/sessions/{session_id}/accounts/{account_id}/summary",
                params={"limit": 100, "offset": next_offset},
            )
            st.rerun()
    with next_page:
        if st.button(
            "Vị thế · trang tiếp",
            disabled=data.get("positions_next_offset") is None,
            key="portfolio_positions_next",
        ):
            next_offset = int(data["positions_next_offset"])
            st.session_state["portfolio_current_offset"] = next_offset
            st.session_state["portfolio_current_result"] = client.get(
                f"/portfolio/sessions/{session_id}/accounts/{account_id}/summary",
                params={"limit": 100, "offset": next_offset},
            )
            st.rerun()


def _render_buying_power_and_reservations(
    client: BackendClient, session_id: str, account_id: str
) -> None:
    signature = (session_id, account_id)
    if st.button("Làm mới", key="portfolio_buying_power_load") or st.session_state.get("portfolio_buying_power_signature") != signature:
        st.session_state["portfolio_buying_power_result"] = client.get(
            f"/portfolio/sessions/{session_id}/accounts/{account_id}/buying-power",
            params={"limit": 100, "offset": 0},
        )
        st.session_state["portfolio_buying_power_signature"] = signature
    result = st.session_state.get("portfolio_buying_power_result")
    if st.session_state.get("portfolio_buying_power_signature") != signature:
        render_unavailable("Nhấn Tải Buying Power để đọc dữ liệu.")
        return
    if not isinstance(result, ApiResponse):
        render_unavailable("Chưa tải Buying Power.")
        return
    if not result.ok or not isinstance(result.data, dict):
        render_api_response_error(result, title="Sức mua")
        for column, label in zip(st.columns(3), ("Tiền khả dụng", "Sức mua margin", "Tổng sức mua")):
            column.metric(label, "—")
        render_empty_table(["Mã", "Tiền giữ chỗ", "Chứng khoán giữ chỗ", "Phí dự kiến"])
        return
    data = result.data
    power = data.get("buying_power") or {}
    if power.get("data_status") == "AVAILABLE":
        first, second, third = st.columns(3)
        first.metric("Tiền khả dụng", format_vi_integer(power.get("available_cash_vnd"), suffix=" VND"))
        second.metric("Buying Power margin", format_vi_integer(power.get("available_margin_vnd"), suffix=" VND"))
        third.metric("Tổng Buying Power", format_vi_integer(power.get("total_vnd"), suffix=" VND"))
    else:
        render_unavailable(str(power.get("reason") or "BUYING_POWER_INPUTS_UNAVAILABLE"))
    rows = data.get("reservations") or []
    if rows:
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "Order": row.get("order_id"),
                        "Mã": row.get("symbol"),
                        "Chiều": row.get("side"),
                        "Tiền giữ": format_vi_integer(row.get("reserved_cash_vnd"), suffix=" VND"),
                        "Margin giữ": format_vi_integer(row.get("reserved_margin_vnd"), suffix=" VND"),
                        "CK giữ": format_vi_integer(row.get("reserved_securities_quantity")),
                        "Phí dự kiến": format_vi_integer(row.get("fee_reserved_vnd"), suffix=" VND"),
                        "Còn lại": format_vi_integer(row.get("remaining_quantity")),
                        "Trạng thái": display_status(row.get("status")),
                    }
                    for row in rows
                    if isinstance(row, dict)
                ]
            ),
            hide_index=True,
            use_container_width=True,
        )
    else:
        render_empty_table(["Mã", "Khối lượng còn lại", "Tiền giữ chỗ", "Chứng khoán giữ chỗ", "Phí dự kiến"], "Chưa có tài sản giữ chỗ trong trang này.")
    if data.get("next_offset") is not None and st.button(
        "Tải trang reservation tiếp", key="portfolio_reservations_next"
    ):
        st.session_state["portfolio_buying_power_result"] = client.get(
            f"/portfolio/sessions/{session_id}/accounts/{account_id}/buying-power",
            params={"limit": 100, "offset": int(data["next_offset"])},
        )
        st.rerun()


def _render_settlement_obligations(
    client: BackendClient, session_id: str, account_id: str
) -> None:
    signature = (session_id, account_id)
    if st.button("Làm mới", key="portfolio_settlements_load") or st.session_state.get("portfolio_settlements_signature") != signature:
        st.session_state["portfolio_settlements_result"] = client.get(
            f"/portfolio/sessions/{session_id}/accounts/{account_id}/settlements",
            params={"limit": 100, "offset": 0},
        )
        st.session_state["portfolio_settlements_signature"] = signature
    result = st.session_state.get("portfolio_settlements_result")
    if st.session_state.get("portfolio_settlements_signature") != signature:
        render_unavailable("Nhấn Tải Settlement Obligations để đọc nghĩa vụ của account.")
        return
    if not isinstance(result, ApiResponse):
        render_unavailable("Chưa tải settlement.")
        return
    if not result.ok or not isinstance(result.data, dict):
        render_api_response_error(result, title="Thanh toán")
        render_empty_table(["Mã", "Khối lượng", "Ngày giao dịch", "Ngày đến hạn", "Trạng thái"])
        return
    data = result.data
    if data.get("data_status") != "AVAILABLE":
        render_unavailable(str(data.get("reason") or "SETTLEMENT_DATA_UNAVAILABLE"))
        return
    rows = data.get("items") or []
    if rows:
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "Settlement ID": row.get("settlement_id"),
                        "Mã": row.get("symbol"),
                        "Chiều": row.get("side"),
                        "Khối lượng": format_vi_integer(row.get("quantity")),
                        "Trade date": row.get("trade_date"),
                        "Ngày đến hạn": row.get("due_date") or "Chưa xác định",
                        "Net value": format_vi_integer(row.get("net_value_vnd"), suffix=" VND"),
                        "Giá trị giao dịch": format_vi_integer(row.get("gross_value_vnd"), suffix=" VND"),
                        "Phí": format_vi_integer(row.get("fee_vnd"), suffix=" VND"),
                        "Thuế": format_vi_integer(row.get("tax_vnd"), suffix=" VND"),
                        "Trạng thái": display_status(row.get("status")),
                        "Thông tin": "Chưa đủ lịch thanh toán" if row.get("reason") == "NEEDS_CALENDAR" else "Xem Learning" if row.get("reason") else "—",
                    }
                    for row in rows
                    if isinstance(row, dict)
                ]
            ),
            hide_index=True,
            use_container_width=True,
        )
    else:
        render_empty_table(["Mã", "Chiều", "Khối lượng", "Ngày giao dịch", "Ngày đến hạn", "Giá trị", "Phí", "Thuế", "Trạng thái"], "Chưa có nghĩa vụ thanh toán trong trang này.")
    if data.get("next_offset") is not None and st.button(
        "Tải trang settlement tiếp", key="portfolio_settlements_next"
    ):
        st.session_state["portfolio_settlements_result"] = client.get(
            f"/portfolio/sessions/{session_id}/accounts/{account_id}/settlements",
            params={"limit": 100, "offset": int(data["next_offset"])},
        )
        st.rerun()


def _load_snapshot_page(
    client: BackendClient,
    session_id: str,
    account_id: str,
    start_date: date,
    end_date: date,
    *,
    cursor: str | None,
) -> None:
    try:
        params: dict[str, object] = {
            **date_period_params(start_date, end_date),
            "limit": 100,
        }
    except ValueError as exc:
        st.session_state["portfolio_result"] = ApiResponse(False, 422, message=str(exc))
        st.session_state["portfolio_signature"] = _signature(
            session_id, account_id, start_date, end_date
        )
        return
    if cursor:
        params["cursor"] = cursor
    result = client.get(
        f"/analytics/sessions/{session_id}/accounts/{account_id}/performance",
        params=params,
    )
    st.session_state["portfolio_result"] = result
    st.session_state["portfolio_signature"] = _signature(
        session_id, account_id, start_date, end_date
    )
    st.session_state["portfolio_cursor_signature"] = _signature(
        session_id, account_id, start_date, end_date
    )
    st.session_state["portfolio_cursor"] = cursor
    st.session_state["portfolio_next_cursor"] = (
        result.data.get("next_cursor")
        if result.ok and isinstance(result.data, dict)
        else None
    )
    st.session_state["portfolio_fetched_at"] = datetime.now(UTC).isoformat()


def _render_nav_summary(data: dict[str, Any]) -> None:
    first, second, third, fourth = st.columns(4)
    first.metric("Beginning NAV", format_vi_integer(data.get("beginning_nav"), suffix=" VND"))
    second.metric("Ending NAV", format_vi_integer(data.get("ending_nav"), suffix=" VND"))
    nav_change = data.get("nav_change_vnd")
    third.metric(
        "NAV Change",
        format_vi_integer(nav_change, suffix=" VND"),
        help="Thay đổi NAV có thể bao gồm cả nạp và rút tiền.",
    )
    portfolio_return = data.get("portfolio_return") or {}
    fourth.metric(
        "Portfolio Return",
        format_fraction_percent(portfolio_return.get("value")),
        help="Hiệu suất danh mục trong khoảng thời gian đã chọn.",
    )
    st.caption(
        f"Snapshot count: {data.get('snapshot_count', 0)} · "
        f"Beginning: {vi_timestamp(data.get('beginning_snapshot_at'))} · "
        f"Ending: {vi_timestamp(data.get('ending_snapshot_at'))}"
    )
    issues = data.get("data_issues") or []
    if issues:
        st.warning("Một phần dữ liệu chưa đủ điều kiện để tính toán.")
    _render_mdd(data)


def _render_mdd(data: dict[str, Any]) -> None:
    vnd = data.get("maximum_drawdown_vnd") or {}
    rate = data.get("maximum_drawdown_rate") or {}
    first, second = st.columns(2)
    first.metric(
        "Maximum Drawdown",
        format_vi_integer(vnd.get("value"), suffix=" VND"),
        help="Mức giảm lớn nhất của NAV trong kỳ.",
    )
    second.metric(
        "Maximum Drawdown Rate",
        format_fraction_percent(rate.get("value")),
        help="Tỷ lệ giảm lớn nhất của NAV trong kỳ.",
    )


def _render_snapshot_table(snapshots: object) -> None:
    if not isinstance(snapshots, list) or not snapshots:
        render_unavailable("Khoảng này không có snapshot hợp lệ để hiển thị.")
        return
    rows = []
    for item in snapshots:
        if not isinstance(item, dict):
            continue
        rows.append(
            {
                "Snapshot ID": item.get("snapshot_id"),
                "Thời điểm": vi_timestamp(item.get("snapshot_at")),
                "NAV (VND)": format_vi_integer(item.get("nav")),
                "Loại": item.get("snapshot_type", "UNKNOWN"),
                "Trading date": item.get("trading_date"),
                "Nguồn": item.get("source"),
                "Chất lượng": item.get("quality_status"),
            }
        )
    if rows:
        st.dataframe(pd.DataFrame(rows), hide_index=True, use_container_width=True)


def _render_margin_warning(result: object) -> None:
    if not isinstance(result, ApiResponse):
        render_unavailable("Chưa tải Margin Warning.")
        return
    if not result.ok:
        render_api_response_error(result, title="Margin Warning unavailable")
        return
    data = result.data
    if not isinstance(data, dict):
        render_unavailable("Margin response không đúng schema hiện tại.")
        return
    a, b, c = st.columns(3)
    a.metric("Margin Ratio (API)", format_vi_decimal(data.get("ratio")))
    b.metric("Trạng thái rủi ro", display_status(data.get("status")))
    c.metric("Cảnh báo", display_status(data.get("warning_status")))
    st.info(str(data.get("explanation") or "Không có nội dung giải thích từ API."))
    st.caption(
        f"Policy version: {data.get('policy_version', '—')} · "
        f"Thresholds theo policy: maintenance {format_vi_decimal(data.get('maintenance_threshold'))}, "
        f"education {format_vi_decimal(data.get('force_sell_education_threshold'))}"
    )
    st.caption("Cảnh báo chỉ phục vụ học tập. Chức năng bán cưỡng chế chưa được bật.")



def _signature(session_id: str, account_id: str, start: date, end: date) -> tuple[str, str, date, date]:
    return session_id, account_id, start, end
