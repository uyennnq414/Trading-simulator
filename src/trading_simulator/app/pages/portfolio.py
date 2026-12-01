"""Portfolio balances, positions, reservations, settlements and NAV history."""

from datetime import UTC, date, datetime, timedelta
from typing import Any

import pandas as pd
import streamlit as st

from trading_simulator.app.pages.insights import render_portfolio_insights

from trading_simulator.app.frontend_common import (
    waiting_guard,
    explain,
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


def simulation_day_window() -> tuple[date, date]:
    """Default period: around the simulated trading day (historical) or the last 30 days."""
    market = st.session_state.get("frontend_market_sessions") or {}
    try:
        day = date.fromisoformat(str(market.get("trading_date")))
    except ValueError:
        today = business_today()
        return today - timedelta(days=30), today
    return day - timedelta(days=7), day + timedelta(days=7)


def render() -> None:
    client: BackendClient = st.session_state["_frontend_api_client"]
    render_page_intro(
        "Portfolio",
        "Tiền, sức mua, chứng khoán, giá vốn, NAV, lãi/lỗ chưa thực hiện và nghĩa vụ thanh toán T+2 của tài khoản cơ sở.",
    )

    status, session_id, account_id, scope_verified = selected_scope()
    if not parse_uuid(session_id) or not parse_uuid(account_id):
        render_unavailable("Chưa có phiên mô phỏng đang hoạt động. Ở Market Watch, bấm Đổi ngày mô phỏng → Mở phiên mới.")
        return

    with card("pf_current"):
        section_title("Số dư, NAV và vị thế hiện tại", "wallet")
        with waiting_guard("Số dư và vị thế"):
            _render_current_portfolio(client, session_id, account_id)

    with card("pf_insights"):
        section_title("Phân tích & cảnh báo danh mục", "shield",
                      note="Tự cập nhật theo mốc đồng hồ mô phỏng; không phải khuyến nghị đầu tư.")
        with waiting_guard("Phân tích danh mục"):
            render_portfolio_insights(client, session_id, account_id)

    default_start, default_end = simulation_day_window()
    with card("pf_nav"):
        section_title("NAV theo kỳ", "analytics")
        start_col, end_col, load_col, next_col = st.columns([1, 1, 0.8, 0.8], vertical_alignment="bottom")
        start_date = start_col.date_input(
            "Từ ngày", value=st.session_state.get("portfolio_start_date", default_start), key="portfolio_start_date",
        )
        end_date = end_col.date_input(
            "Đến ngày", value=st.session_state.get("portfolio_end_date", default_end), key="portfolio_end_date",
        )
        signature = _signature(session_id, account_id, start_date, end_date)
        has_current_cursor = (
            bool(st.session_state.get("portfolio_next_cursor"))
            and st.session_state.get("portfolio_cursor_signature") == signature
        )
        load_clicked = load_col.button("Cập nhật NAV", type="primary", key="portfolio_load", use_container_width=True)
        next_clicked = next_col.button(
            "Xem thêm mốc NAV", disabled=not has_current_cursor, key="portfolio_next", help="Bảng Các mốc NAV mỗi lần hiện tối đa 100 mốc; nút này hiện 100 mốc tiếp theo.", use_container_width=True,
        )
        if load_clicked or st.session_state.get("portfolio_signature") != signature:
            st.session_state["portfolio_cursor"] = None
            _load_snapshot_page(client, session_id, account_id, start_date, end_date, cursor=None)
        elif next_clicked:
            cursor = st.session_state.get("portfolio_next_cursor")
            _load_snapshot_page(client, session_id, account_id, start_date, end_date, cursor=cursor)

        result = st.session_state.get("portfolio_result")
        if st.session_state.get("portfolio_signature") != signature:
            render_unavailable("Scope hoặc khoảng thời gian đã đổi. Nhấn Cập nhật NAV để tải lại.")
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
            with st.expander("Lịch sử các mốc NAV", expanded=False):
                _render_snapshot_table(result.data.get("snapshots"))
            st.caption(f"Cập nhật lúc {vi_timestamp(st.session_state.get('portfolio_fetched_at'))}.")
            if result.data.get("next_cursor"):
                st.caption("Còn mốc NAV ở trang tiếp theo. Các chỉ tiêu bao quát toàn bộ kỳ.")
        else:
            render_unavailable("Chưa tải NAV snapshot.")

    power_col, settle_col = st.columns(2, gap="medium")
    with power_col, card("pf_power"):
        section_title("Sức mua và giữ chỗ", "coins")
        _render_buying_power_and_reservations(client, session_id, account_id)
    with settle_col, card("pf_settlement"):
        section_title("Nghĩa vụ thanh toán T+2", "clock")
        if st.session_state.get("frontend_market_capabilities", {}).get("runtime_mode") == "READ_ONLY_STARTUP":
            st.caption("Chế độ xem hiển thị nghĩa vụ đã ghi nhận. Thanh toán tự động đang tạm dừng.")
        _render_settlement_obligations(client, session_id, account_id)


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
    first.metric("Tiền mặt", format_vi_integer(cash.get("balance_vnd"), suffix=" VND"))
    second.metric("Tiền khả dụng", format_vi_integer(cash.get("available_cash_vnd"), suffix=" VND"))
    third.metric("NAV", format_vi_integer(valuation.get("nav_vnd"), suffix=" VND"))
    fourth.metric("Giá trị chứng khoán", format_vi_integer(valuation.get("securities_vnd"), suffix=" VND"))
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
                        "Giá vốn bình quân": format_vi_decimal(row.get("average_cost")),
                        "Giá định giá": format_vi_integer(row.get("mark_price_vnd")),
                        "Giá trị thị trường": format_vi_integer(row.get("market_value_vnd")),
                        "P&L chưa thực hiện": format_vi_integer(row.get("unrealized_pnl_vnd"), suffix=" VND"),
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
        for column, label in zip(st.columns(2), ("Tiền khả dụng", "Tổng sức mua")):
            column.metric(label, "—")
        render_empty_table(["Mã", "Tiền giữ chỗ", "Chứng khoán giữ chỗ"])
        return
    data = result.data
    power = data.get("buying_power") or {}
    if power.get("data_status") == "AVAILABLE":
        first, second = st.columns(2)
        first.metric("Tiền khả dụng", format_vi_integer(power.get("available_cash_vnd"), suffix=" VND"))
        second.metric("Tổng sức mua", format_vi_integer(power.get("total_vnd"), suffix=" VND"))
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
                        "Chiều": {"BUY": "MUA", "SELL": "BÁN"}.get(str(row.get("side")), row.get("side")),
                        "Tiền giữ": format_vi_integer(row.get("reserved_cash_vnd"), suffix=" VND"),
                        "CK giữ": format_vi_integer(row.get("reserved_securities_quantity")),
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
        render_empty_table(["Mã", "Khối lượng còn lại", "Tiền giữ chỗ", "Chứng khoán giữ chỗ"], "Chưa có tài sản giữ chỗ trong trang này.")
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
                        "Mã nghĩa vụ": str(row.get("settlement_id"))[:8],
                        "Mã": row.get("symbol"),
                        "Chiều": {"BUY": "MUA", "SELL": "BÁN"}.get(str(row.get("side")), row.get("side")),
                        "Khối lượng": format_vi_integer(row.get("quantity")),
                        "Ngày giao dịch": row.get("trade_date"),
                        "Ngày đến hạn": row.get("due_date") or "Chưa xác định",
                        "Giá trị thanh toán": format_vi_integer(row.get("net_value_vnd"), suffix=" VND"),
                        "Giá trị giao dịch": format_vi_integer(row.get("gross_value_vnd"), suffix=" VND"),
                        "Phí": format_vi_integer(row.get("fee_vnd"), suffix=" VND"),
                        "Thuế": format_vi_integer(row.get("tax_vnd"), suffix=" VND"),
                        "Trạng thái": display_status(row.get("status")),
                        "Thông tin": "Chưa đủ lịch thanh toán" if row.get("reason") == "NEEDS_CALENDAR" else explain(row.get("reason")) if row.get("reason") else "—",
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
        previous = st.session_state.get("portfolio_result")
        if isinstance(previous, ApiResponse) and previous.ok and isinstance(previous.data, dict):
            params["period_end"] = previous.data["period_end"]
    result = client.get(
        f"/analytics/sessions/{session_id}/accounts/{account_id}/performance",
        params={**params, "include_execution": "false"},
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
    first.metric("NAV đầu kỳ", format_vi_integer(data.get("beginning_nav"), suffix=" VND"))
    second.metric("NAV cuối kỳ", format_vi_integer(data.get("ending_nav"), suffix=" VND"))
    nav_change = data.get("nav_change_vnd")
    third.metric(
        "Thay đổi NAV",
        format_vi_integer(nav_change, suffix=" VND"),
        help="Thay đổi NAV có thể bao gồm cả nạp và rút tiền.",
    )
    portfolio_return = data.get("portfolio_return") or {}
    fourth.metric(
        "Lợi suất danh mục",
        format_fraction_percent(portfolio_return.get("value")),
        help="Hiệu suất danh mục trong khoảng thời gian đã chọn.",
    )
    st.caption(
        f"Số mốc NAV: {data.get('snapshot_count', 0)} · "
        f"đầu kỳ: {vi_timestamp(data.get('beginning_snapshot_at'))} · "
        f"cuối kỳ: {vi_timestamp(data.get('ending_snapshot_at'))}"
    )
    issues = [item for item in (data.get("data_issues") or []) if item not in {"STALE_NOT_EVALUATED", "TIME_GAPS_NOT_EVALUATED"}]
    if issues:
        st.warning("Một phần dữ liệu chưa đủ điều kiện để tính toán.")
    _render_mdd(data)


def _render_mdd(data: dict[str, Any]) -> None:
    vnd = data.get("maximum_drawdown_vnd") or {}
    rate = data.get("maximum_drawdown_rate") or {}
    first, second = st.columns(2)
    first.metric(
        "Sụt giảm lớn nhất (VND)",
        format_vi_integer(vnd.get("value"), suffix=" VND"),
        help="Mức giảm lớn nhất của NAV trong kỳ.",
    )
    second.metric(
        "Sụt giảm lớn nhất (%)",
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
                "Mã mốc": str(item.get("snapshot_id"))[:8],
                "Thời điểm": vi_timestamp(item.get("snapshot_at")),
                "NAV (VND)": format_vi_integer(item.get("nav")),
                "Loại": item.get("snapshot_type", "UNKNOWN"),
                "Ngày giao dịch": item.get("trading_date"),
                "Nguồn": item.get("source"),
                "Chất lượng": item.get("quality_status"),
            }
        )
    if rows:
        st.dataframe(pd.DataFrame(rows), hide_index=True, use_container_width=True)


def _signature(session_id: str, account_id: str, start: date, end: date) -> tuple[str, str, date, date]:
    return session_id, account_id, start, end
