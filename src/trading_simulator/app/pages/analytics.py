"""Render Analytics API values and visualization points without recalculating metrics."""

from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from trading_simulator.app.frontend_common import (
    ApiResponse,
    BackendClient,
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
    selected_scope,
    vi_timestamp,
)


def render() -> None:
    client: BackendClient = st.session_state["_frontend_api_client"]
    render_page_intro(
        "Execution Analytics",
        "Hiệu quả thực thi lệnh, lãi/lỗ, lợi suất và rủi ro của phiên mô phỏng.",
    )
    _, session_id, account_id, _ = selected_scope()
    if not parse_uuid(session_id) or not parse_uuid(account_id):
        render_unavailable("Chưa có phiên mô phỏng đang hoạt động. Ở Market Watch, bấm Đổi ngày mô phỏng → Mở phiên mới.")
        _section("an_returns", "Hiệu suất danh mục", "analytics", _render_return_metrics, {})
        _section("an_pnl", "Lãi/lỗ và chất lượng giao dịch", "coins", _render_pnl_and_trades, {})
        _section("an_attr", "Tỷ trọng tài sản", "pie", _render_attribution, {})
        _section("an_charts", "Biểu đồ phân tích", "chart", _render_charts, {})
        return

    from trading_simulator.app.pages.portfolio import simulation_day_window

    default_start, default_end = simulation_day_window()
    toolbar = card("an_toolbar")
    first, second, load_col, next_col = toolbar.columns([1, 1, 0.8, 0.8], vertical_alignment="bottom")
    start_date = first.date_input(
        "Từ ngày",
        value=st.session_state.get("analytics_start_date", default_start),
        key="analytics_start_date",
    )
    end_date = second.date_input(
        "Đến ngày",
        value=st.session_state.get("analytics_end_date", default_end),
        key="analytics_end_date",
    )

    expected_signature = _signature(session_id, account_id, start_date, end_date)
    has_current_cursor = (
        bool(st.session_state.get("analytics_next_cursor"))
        and st.session_state.get("analytics_cursor_signature") == expected_signature
    )
    load_clicked = load_col.button("Cập nhật phân tích", type="primary", key="analytics_load", help="Tính lại các chỉ số theo dữ liệu mới nhất của phiên (lệnh, khớp, NAV) trong khoảng ngày đã chọn.", use_container_width=True)
    next_clicked = next_col.button(
        "Xem thêm mốc NAV",
        disabled=not has_current_cursor,
        key="analytics_next",
        help="Bảng Các mốc NAV mỗi lần hiện tối đa 100 mốc; nút này hiện 100 mốc tiếp theo. Các chỉ số luôn tính trên toàn kỳ.",
        use_container_width=True,
    )
    if load_clicked or st.session_state.get("analytics_signature") != expected_signature:
        _load_page(client, session_id, account_id, start_date, end_date, cursor=None)
    elif next_clicked:
        cursor = st.session_state.get("analytics_next_cursor")
        _load_page(client, session_id, account_id, start_date, end_date, cursor=cursor)

    result = st.session_state.get("analytics_result")
    if st.session_state.get("analytics_signature") != expected_signature:
        render_unavailable("Scope hoặc kỳ phân tích đã đổi. Nhấn Cập nhật phân tích để tính lại.")
        return
    if not isinstance(result, ApiResponse):
        render_unavailable("Chưa tính phân tích. Nhấn Cập nhật phân tích.")
        return
    if not result.ok:
        render_api_response_error(result, title="Analytics")
        _section("an_returns", "Hiệu suất danh mục", "analytics", _render_return_metrics, {})
        _section("an_pnl", "Lãi/lỗ và chất lượng giao dịch", "coins", _render_pnl_and_trades, {})
        _section("an_attr", "Tỷ trọng tài sản", "pie", _render_attribution, {})
        _section("an_charts", "Biểu đồ phân tích", "chart", _render_charts, {})
        return
    if not isinstance(result.data, dict):
        render_unavailable("Analytics API response không đúng schema.")
        return

    data = result.data
    st.caption(
        f"Trạng thái dữ liệu: {'Đã có dữ liệu' if data.get('data_status') == 'READY' else 'Chưa có dữ liệu'} · "
        f"{data.get('snapshot_count', 0)} mốc NAV trong kỳ · "
        f"cập nhật lúc {vi_timestamp(st.session_state.get('analytics_fetched_at'))}"
    )
    issues = [item for item in (data.get("data_issues") or []) if item not in {"STALE_NOT_EVALUATED", "TIME_GAPS_NOT_EVALUATED"}]
    if issues:
        st.warning("Một phần dữ liệu chưa đủ điều kiện để tính toán.")

    _section("an_returns", "Hiệu suất danh mục", "analytics", _render_return_metrics, data)
    _section("an_exec", "Thống kê lệnh và khớp", "list", _render_execution_metrics, data.get("execution_metrics") or {})
    attribution = data.get("attribution") or {}
    _section("an_pnl", "Lãi/lỗ và chất lượng giao dịch", "coins", _render_pnl_and_trades, attribution)
    _section("an_attr", "Tỷ trọng tài sản", "pie", _render_attribution, attribution)
    _section("an_charts", "Biểu đồ phân tích", "chart", _render_charts, data.get("visualizations") or {})
    _section("an_snap", "Các mốc NAV trong kỳ", "clock", _render_snapshot_page, data)


def _section(key: str, title: str, icon_name: str, renderer, *args) -> None:
    with card(key):
        section_title(title, icon_name)
        renderer(*args)


def _load_page(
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
        st.session_state["analytics_result"] = ApiResponse(False, 422, message=str(exc))
        st.session_state["analytics_signature"] = _signature(
            session_id, account_id, start_date, end_date
        )
        return
    if cursor:
        params["cursor"] = cursor
        previous = st.session_state.get("analytics_result")
        if isinstance(previous, ApiResponse) and previous.ok and isinstance(previous.data, dict):
            params["period_end"] = previous.data["period_end"]
    result = client.get(
        f"/analytics/sessions/{session_id}/accounts/{account_id}/performance",
        params=params,
    )
    st.session_state["analytics_result"] = result
    st.session_state["analytics_signature"] = _signature(
        session_id, account_id, start_date, end_date
    )
    st.session_state["analytics_cursor_signature"] = _signature(
        session_id, account_id, start_date, end_date
    )
    st.session_state["analytics_next_cursor"] = (
        result.data.get("next_cursor")
        if result.ok and isinstance(result.data, dict)
        else None
    )
    st.session_state["analytics_fetched_at"] = datetime.now(UTC).isoformat()


def _render_return_metrics(data: dict[str, Any]) -> None:
    fields = (
        ("Lợi suất danh mục", data.get("portfolio_return"), "fraction"),
        ("Thay đổi NAV", _metric(data.get("nav_change_status"), data.get("nav_change_vnd"), None), "vnd"),
        ("Sụt giảm lớn nhất (%)", data.get("maximum_drawdown_rate"), "fraction"),
        ("Sụt giảm lớn nhất (VND)", data.get("maximum_drawdown_vnd"), "vnd"),
    )
    for column, (label, value, kind) in zip(st.columns(4), fields, strict=True):
        _metric_card(column, label, value, kind)


def _render_execution_metrics(data: dict[str, Any]) -> None:
    fields = (
        ("Đã gửi", "total_order_count", format_vi_integer),
        ("Đã tiếp nhận", "accepted_count", format_vi_integer),
        ("Bị từ chối", "rejected_count", format_vi_integer),
        ("Tỷ lệ từ chối", "rejection_rate", format_fraction_percent),
        ("Khớp đủ", "filled_count", format_vi_integer),
        ("Khớp một phần", "partially_filled_count", format_vi_integer),
        ("Chưa khớp", "unfilled_count", format_vi_integer),
        ("Đã hủy", "cancelled_count", format_vi_integer),
        ("Số lượt khớp", "execution_count", format_vi_integer),
        ("Tỷ lệ khớp (KL)", "fill_rate", format_fraction_percent),
        ("Giá khớp bình quân (VND)", "average_fill_price_vnd", format_vi_decimal),
        ("Trượt giá (VND)", "slippage_vnd", format_vi_integer),
        ("Trượt giá (bps)", "slippage_bps", lambda value: format_vi_decimal(Decimal(str(value)).quantize(Decimal("0.01")).normalize()) if value is not None else "—"),
        ("Khớp đầu tiên (ms)", "first_fill_ms", format_vi_decimal),
        ("Khớp trung bình (ms)", "average_fill_ms", format_vi_decimal),
        ("Khớp đủ (ms)", "full_fill_ms", format_vi_decimal),
    )
    columns = st.columns(4)
    for index, (label, key, formatter) in enumerate(fields):
        columns[index % 4].metric(label, formatter(data.get(key)))
    statuses = data.get("statuses") or {}
    labels = {"PENDING": "Chờ khớp", "PARTIALLY_FILLED": "Khớp một phần", "FILLED": "Khớp đủ",
              "CANCELED": "Đã hủy", "REJECTED": "Bị từ chối", "EXPIRED": "Hết hạn"}
    if data.get("fill_rate_reason"):
        st.caption("Chưa đủ lịch sử khối lượng để tính tỷ lệ khớp.")
    if statuses:
        st.caption(" · ".join(f"{label}: {statuses.get(key, 0)}" for key, label in labels.items()))
        st.caption(f"Lệnh có mốc so sánh: {data['orders_with_reference']} · thiếu mốc: {data['orders_without_reference']}.")
        st.caption("Lệnh bị từ chối được tính khi tài khoản hợp lệ và yêu cầu qua kiểm tra nghiệp vụ.")
    if data.get("orders"):
        st.dataframe(pd.DataFrame([{
            "Mã": row["symbol"], "Lệnh": row["order_id"][:8], "Trạng thái": labels.get(row["status"], "Chưa xác nhận"),
            "Đã khớp": format_vi_integer(row["filled_quantity"]),
            "Khớp đầu (ms)": format_vi_decimal(row["first_fill_ms"]),
            "Khớp trung bình (ms)": format_vi_decimal(row["average_fill_ms"]),
            "Khớp đủ (ms)": format_vi_decimal(row["full_fill_ms"]),
            "Giá khớp bình quân": format_vi_decimal(row["average_fill_price_vnd"]),
            "Trượt giá (VND)": format_vi_integer(row["slippage_vnd"]),
            "Trượt giá (bps)": format_vi_decimal(row["slippage_bps"]),
        } for row in data["orders"]]), hide_index=True, use_container_width=True)


def _render_pnl_and_trades(attribution: dict[str, Any]) -> None:
    pnl_fields = (
        ("Lãi/lỗ đã thực hiện", "realized_pnl", "vnd"),
        ("Lãi/lỗ chưa thực hiện (cuối kỳ)", "unrealized_pnl", "vnd"),
        ("Tổng P&L trong kỳ", "total_pnl", "vnd"),
    )
    columns = st.columns(len(pnl_fields))
    for column, (label, key, kind) in zip(columns, pnl_fields, strict=True):
        _metric_card(column, label, attribution.get(key), kind)
    st.caption(
        "Tổng P&L trong kỳ = Lãi/lỗ đã thực hiện trong kỳ + (Lãi/lỗ chưa thực hiện cuối kỳ − đầu kỳ), "
        "tính giữa mốc NAV đầu và cuối của khoảng ngày đã chọn."
    )

    trade_fields = (
        ("Số lần khớp", "execution_count", "count"),
        ("Giao dịch đã đóng", "closed_trade_count", "count"),
        ("Vị thế chưa đóng", "incomplete_episode_count", "count"),
        ("Tỷ lệ thắng", "win_rate", "fraction"),
        ("Lãi bình quân", "average_profit", "vnd"),
        ("Lỗ bình quân", "average_loss", "vnd"),
        ("Hệ số lợi nhuận", "profit_factor", "decimal"),
        ("Tỷ lệ lãi/lỗ", "payoff_ratio", "decimal"),
        ("Kỳ vọng mỗi giao dịch", "expectancy", "vnd"),
        ("Thời gian nắm giữ TB (giây)", "average_holding_period", "decimal"),
    )
    columns = st.columns(5)
    for index, (label, key, kind) in enumerate(trade_fields):
        _metric_card(columns[index % len(columns)], label, attribution.get(key), kind)
    if not (attribution.get("closed_trade_count") or {}).get("value"):
        st.caption("Các chỉ tiêu chất lượng giao dịch (tỷ lệ thắng, hệ số lợi nhuận…) chỉ có khi có giao dịch đã đóng "
                   "(mua rồi bán). Trong mô phỏng một ngày, cổ phiếu mua chỉ về sau T+2 nên thường chưa bán được; "
                   "xem lãi/lỗ chưa thực hiện ở trên và mục Phân tích & cảnh báo ở trang Portfolio.")


def _render_attribution(attribution: dict[str, Any]) -> None:
    allocations = (
        ("Phân bổ tài sản", "asset_allocation"),
        ("Tỷ trọng theo mã", "stock_concentration"),
    )
    for label, key in allocations:
        metric = attribution.get(key)
        st.markdown(f"**{label}**")
        if not isinstance(metric, dict):
            render_unavailable("Metric không có trong response.")
            continue
        if metric.get("status") != "AVAILABLE":
            render_unavailable(
                f"{metric.get('status', 'UNAVAILABLE')} · {metric.get('reason') or 'Không có lý do từ API'}",
                blocked=metric.get("status") == "BLOCKED",
            )
            continue
        values = metric.get("values") or {}
        if not isinstance(values, dict) or not values:
            render_unavailable("API chưa trả allocation values.")
            continue
        rows = [
            {"Nhóm": _VI_GROUP.get(str(name), name), "Tỷ trọng": format_fraction_percent(value)}
            for name, value in values.items()
        ]
        st.dataframe(pd.DataFrame(rows), hide_index=True, use_container_width=True)


def _render_charts(visualizations: dict[str, Any]) -> None:
    st.caption("Biểu đồ theo khoảng thời gian đã chọn.")
    chart_definitions = (
        ("Đường NAV (equity curve)", "equity_curve", "line"),
        ("Mức sụt giảm từ đỉnh (drawdown)", "drawdown_chart", "drawdown"),
        ("Phân bổ tài sản", "asset_allocation", "allocation"),
        ("Tỷ trọng theo mã", "stock_concentration", "allocation"),
    )
    for start in range(0, len(chart_definitions), 2):
        columns = st.columns(2)
        for column, (title, key, chart_type) in zip(
            columns, chart_definitions[start : start + 2], strict=False
        ):
            with column:
                with st.container(border=True):
                    st.markdown(f"**{title}**")
                    _render_chart(title, visualizations.get(key), chart_type)


def _render_chart(title: str, series: object, chart_type: str) -> None:
    if not isinstance(series, dict):
        render_unavailable("Analytics API chưa trả chart schema.")
        return
    status = str(series.get("status", "UNAVAILABLE"))
    reason = series.get("reason")
    points = series.get("points") or []
    if status != "AVAILABLE":
        render_unavailable(f"{status} · {reason or 'Không có dữ liệu'}", blocked=status == "BLOCKED")
        return
    if not isinstance(points, list) or not points:
        render_unavailable(reason or "API không trả points.")
        return
    rows = [item for item in points if isinstance(item, dict)]
    if not rows:
        render_unavailable("Chart points không hợp lệ.")
        return

    if chart_type in {"line", "drawdown"}:
        x_key = "x"
        y_key = "y_vnd" if chart_type == "line" else "drawdown_vnd"
        if any(row.get(x_key) is None or row.get(y_key) is None for row in rows):
            render_unavailable("Một phần chuỗi không hợp lệ; giữ nguyên các snapshot ở bảng.")
            return
        frame = pd.DataFrame(rows)
        figure = go.Figure(
            go.Scatter(
                x=frame[x_key],
                y=frame[y_key],
                mode="lines",
                line={"color": "#31ad82", "width": 2.5},
                fill="tozeroy" if chart_type == "drawdown" else None,
                hovertemplate="%{x}<br>%{y}<extra></extra>",
            )
        )
        figure.update_layout(height=285, margin={"l": 5, "r": 5, "t": 5, "b": 5}, showlegend=False)
        st.plotly_chart(figure, use_container_width=True, config={"displayModeBar": False})
        return

    if chart_type == "allocation":
        labels = [_VI_GROUP.get(str(row.get("label")), row.get("label")) for row in rows]
        weights = [_chart_number(row.get("weight")) for row in rows]
        if any(label is None or weight is None for label, weight in zip(labels, weights, strict=True)):
            render_unavailable("Allocation API points không đầy đủ.")
            return
        figure = go.Figure(go.Pie(labels=labels, values=weights, hole=0.58, sort=False))
        figure.update_layout(height=285, margin={"l": 5, "r": 5, "t": 5, "b": 5}, showlegend=True)
        st.plotly_chart(figure, use_container_width=True, config={"displayModeBar": False})
        return

def _render_snapshot_page(data: dict[str, Any]) -> None:
    snapshots = data.get("snapshots") or []
    if not isinstance(snapshots, list) or not snapshots:
        render_unavailable("API không trả snapshot cho trang hiện tại.")
        return
    rows = [
        {
            "Mã mốc": str(row.get("snapshot_id"))[:8],
            "Thời điểm": vi_timestamp(row.get("snapshot_at")),
            "NAV (VND)": format_vi_integer(row.get("nav")),
            "Nguồn": row.get("source"),
            "Loại": row.get("snapshot_type"),
            "Ngày giao dịch": row.get("trading_date"),
            "Chất lượng": row.get("quality_status"),
        }
        for row in snapshots
        if isinstance(row, dict)
    ]
    if rows:
        st.dataframe(pd.DataFrame(rows), hide_index=True, use_container_width=True)
    if data.get("next_cursor"):
        st.caption("Các chỉ tiêu bao quát toàn bộ kỳ đang xem.")


_VI_GROUP = {"CASH": "Tiền", "SECURITIES": "Chứng khoán", "cash": "Tiền", "securities": "Chứng khoán"}
_METRIC_HELP = {
    "Lợi suất danh mục": "NAV cuối kỳ / NAV đầu kỳ − 1.",
    "Thay đổi NAV": "NAV cuối kỳ − NAV đầu kỳ (VND).",
    "Sụt giảm lớn nhất (%)": "Mức giảm lớn nhất của NAV so với đỉnh trước đó trong kỳ, tính theo %.",
    "Sụt giảm lớn nhất (VND)": "Mức giảm lớn nhất của NAV so với đỉnh trước đó trong kỳ, tính theo VND.",
    "Lãi/lỗ đã thực hiện": "Lãi/lỗ của phần cổ phiếu đã bán, so với giá vốn bình quân.",
    "Lãi/lỗ chưa thực hiện (cuối kỳ)": "KL đang nắm giữ × (giá định giá − giá vốn) tại mốc NAV cuối kỳ.",
    "Tổng P&L trong kỳ": "Lãi/lỗ đã thực hiện + thay đổi lãi/lỗ chưa thực hiện giữa đầu và cuối kỳ.",
    "Tỷ lệ thắng": "Số giao dịch đã đóng có lãi / tổng số giao dịch đã đóng.",
    "Hệ số lợi nhuận": "Tổng lãi / tổng lỗ của các giao dịch đã đóng.",
    "Tỷ lệ lãi/lỗ": "Lãi bình quân / lỗ bình quân của các giao dịch đã đóng.",
    "Kỳ vọng mỗi giao dịch": "Lãi/lỗ trung bình kỳ vọng cho một giao dịch đã đóng.",
}


def _metric_card(column, label: str, metric: object, kind: str) -> None:
    value, status, reason = _metric_parts(metric)
    shown = _format_metric(value, kind) if status == "AVAILABLE" else "—"
    with column:
        st.metric(label, shown, help=_METRIC_HELP.get(label, "Tính từ các mốc NAV và lệnh khớp trong khoảng ngày đã chọn."))
        if status != "AVAILABLE":
            st.caption("Tính năng tạm thời chưa khả dụng." if status == "BLOCKED" else "Chưa có dữ liệu.")


def _metric(value_status: object, value: object, reason: object) -> dict[str, object]:
    return {"status": value_status, "value": value, "reason": reason}


def _metric_parts(metric: object) -> tuple[object, str, str | None]:
    if not isinstance(metric, dict):
        return None, "UNAVAILABLE", "METRIC_NOT_IN_RESPONSE"
    return metric.get("value"), str(metric.get("status") or "UNAVAILABLE"), metric.get("reason")


def _format_metric(value: object, kind: str) -> str:
    if kind == "fraction":
        return format_fraction_percent(value)
    if kind == "vnd":
        return format_vi_integer(value, suffix=" VND")
    if kind == "count":
        return format_vi_integer(value)
    return format_vi_decimal(value)


def _chart_number(value: object) -> float | int | None:
    """Convert API numbers only for Plotly's numeric renderer; never derives a metric."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not number.is_finite():
        return None
    return float(number)


def _signature(session_id: str, account_id: str, start: date, end: date) -> tuple[str, str, date, date]:
    return session_id, account_id, start, end
