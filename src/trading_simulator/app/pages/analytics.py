"""Render Analytics API values and visualization points without recalculating metrics."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

import pandas as pd
import plotly.graph_objects as go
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
    selected_scope,
    vi_timestamp,
)


def render() -> None:
    client: BackendClient = st.session_state["_frontend_api_client"]
    render_page_intro(
        "Analytics",
        "Theo dõi hiệu suất, rủi ro và phân bổ danh mục theo dữ liệu của phiên mô phỏng.",
    )
    _, session_id, account_id, _ = selected_scope()
    if not parse_uuid(session_id) or not parse_uuid(account_id):
        render_unavailable("Chọn session/account hợp lệ ở sidebar.")
        _section("an_returns", "Lợi suất và rủi ro", "analytics", _render_return_metrics, {})
        _section("an_pnl", "Lãi/lỗ và thống kê giao dịch", "coins", _render_pnl_and_trades, {})
        _section("an_attr", "Phân bổ và đóng góp theo ngành", "pie", _render_attribution, {})
        _section("an_costs", "Chi phí giao dịch", "list", _render_costs, {})
        _section("an_charts", "Biểu đồ", "chart", _render_charts, {})
        return

    today = business_today()
    toolbar = card("an_toolbar")
    first, second, load_col, next_col = toolbar.columns([1, 1, 0.8, 0.8], vertical_alignment="bottom")
    start_date = first.date_input(
        "Từ ngày",
        value=st.session_state.get("analytics_start_date", today - timedelta(days=90)),
        key="analytics_start_date",
    )
    end_date = second.date_input(
        "Đến ngày",
        value=st.session_state.get("analytics_end_date", today),
        key="analytics_end_date",
    )

    expected_signature = _signature(session_id, account_id, start_date, end_date)
    has_current_cursor = (
        bool(st.session_state.get("analytics_next_cursor"))
        and st.session_state.get("analytics_cursor_signature") == expected_signature
    )
    load_clicked = load_col.button("Tải Analytics", type="primary", key="analytics_load", use_container_width=True)
    next_clicked = next_col.button(
        "Trang snapshot tiếp",
        disabled=not has_current_cursor,
        key="analytics_next",
        use_container_width=True,
    )
    if load_clicked or st.session_state.get("analytics_signature") != expected_signature:
        _load_page(client, session_id, account_id, start_date, end_date, cursor=None)
    elif next_clicked:
        cursor = st.session_state.get("analytics_next_cursor")
        _load_page(client, session_id, account_id, start_date, end_date, cursor=cursor)

    result = st.session_state.get("analytics_result")
    if st.session_state.get("analytics_signature") != expected_signature:
        render_unavailable("Scope hoặc kỳ phân tích đã đổi. Nhấn Tải Analytics để truy vấn lại.")
        return
    if not isinstance(result, ApiResponse):
        render_unavailable("Chưa tải Analytics.")
        return
    if not result.ok:
        render_api_response_error(result, title="Analytics")
        _section("an_returns", "Lợi suất và rủi ro", "analytics", _render_return_metrics, {})
        _section("an_pnl", "Lãi/lỗ và thống kê giao dịch", "coins", _render_pnl_and_trades, {})
        _section("an_attr", "Phân bổ và đóng góp theo ngành", "pie", _render_attribution, {})
        _section("an_costs", "Chi phí giao dịch", "list", _render_costs, {})
        _section("an_charts", "Biểu đồ", "chart", _render_charts, {})
        return
    if not isinstance(result.data, dict):
        render_unavailable("Analytics API response không đúng schema.")
        return

    data = result.data
    st.caption(
        f"Trạng thái dữ liệu: {'Đã có dữ liệu' if data.get('data_status') == 'AVAILABLE' else 'Chưa có dữ liệu'} · "
        f"{data.get('snapshot_count', 0)} snapshots toàn khoảng · "
        f"response tải lúc {vi_timestamp(st.session_state.get('analytics_fetched_at'))}"
    )
    issues = data.get("data_issues") or []
    if issues:
        st.warning("Một phần dữ liệu chưa đủ điều kiện để tính toán.")

    _section("an_returns", "Lợi suất và rủi ro", "analytics", _render_return_metrics, data)
    attribution = data.get("attribution") or {}
    _section("an_pnl", "Lãi/lỗ và thống kê giao dịch", "coins", _render_pnl_and_trades, attribution)
    _section("an_attr", "Phân bổ và đóng góp theo ngành", "pie", _render_attribution, attribution)
    _section("an_costs", "Chi phí giao dịch", "list", _render_costs, attribution)
    _section("an_charts", "Biểu đồ", "chart", _render_charts, data.get("visualizations") or {})
    _section("an_snapshots", "Trang NAV snapshot", "clock", _render_snapshot_page, data)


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
    portfolio_return = data.get("portfolio_return") or {}
    cumulative = data.get("cumulative_return") or {}
    benchmark = data.get("benchmark_return") or {}
    excess = data.get("excess_return") or {}
    nav_change = _metric(
        data.get("nav_change_status"),
        data.get("nav_change_vnd"),
        data.get("nav_change_unavailable_reason"),
    )
    drawdown_vnd = data.get("maximum_drawdown_vnd") or {}
    drawdown_rate = data.get("maximum_drawdown_rate") or {}
    risk = data.get("risk_metrics") or {}
    groups = [
        (
            ("Portfolio Return", portfolio_return, "fraction"),
            ("NAV Change", nav_change, "vnd"),
            ("Cumulative Return", cumulative, "fraction"),
            ("Annualized Return", risk.get("annualized_return", {}), "fraction"),
        ),
        (
            ("Benchmark Return", benchmark, "fraction"),
            ("Excess Return", excess, "fraction"),
            ("Maximum Drawdown", drawdown_vnd, "vnd"),
            ("Maximum Drawdown Rate", drawdown_rate, "fraction"),
        ),
        (
            ("Volatility", risk.get("volatility", {}), "fraction"),
            ("Calmar Ratio", risk.get("calmar_ratio", {}), "decimal"),
        ),
    ]
    for group in groups:
        columns = st.columns(len(group))
        for column, (label, metric, kind) in zip(columns, group, strict=True):
            value, status, reason = _metric_parts(metric)
            displayed = _format_metric(value, kind) if status == "AVAILABLE" else "—"
            with column:
                st.metric(label, displayed, help="Giá trị được cập nhật theo dữ liệu danh mục.")
                if status != "AVAILABLE":
                    st.caption("Tính năng tạm thời chưa khả dụng." if status == "BLOCKED" else "Chưa có dữ liệu.")


def _render_pnl_and_trades(attribution: dict[str, Any]) -> None:
    pnl_fields = (
        ("Realized P&L", "realized_pnl", "vnd"),
        ("Unrealized P&L", "unrealized_pnl", "vnd"),
        ("Period Trading P&L", "period_trading_pnl", "vnd"),
        ("Total P&L", "total_pnl", "vnd"),
        ("Net Investment P&L", "net_investment_pnl", "vnd"),
    )
    columns = st.columns(len(pnl_fields))
    for column, (label, key, kind) in zip(columns, pnl_fields, strict=True):
        _metric_card(column, label, attribution.get(key), kind)

    trade_fields = (
        ("Execution Count", "execution_count", "count"),
        ("Closed Trade Count", "closed_trade_count", "count"),
        ("Incomplete Episodes", "incomplete_episode_count", "count"),
        ("Win Rate", "win_rate", "fraction"),
        ("Average Profit", "average_profit", "vnd"),
        ("Average Loss", "average_loss", "vnd"),
        ("Profit Factor", "profit_factor", "decimal"),
        ("Payoff Ratio", "payoff_ratio", "decimal"),
        ("Expectancy", "expectancy", "vnd"),
        ("Average Holding Period (seconds)", "average_holding_period", "decimal"),
    )
    columns = st.columns(5)
    for index, (label, key, kind) in enumerate(trade_fields):
        _metric_card(columns[index % len(columns)], label, attribution.get(key), kind)


def _render_costs(attribution: dict[str, Any]) -> None:
    metric = attribution.get("trading_costs") or {}
    value, status, reason = _metric_parts(metric)
    if status != "AVAILABLE":
        render_unavailable(f"Trading Cost Breakdown · {status} · {reason or 'API chưa trả chi phí'}", blocked=status == "BLOCKED")
        return
    details = metric.get("details") or {}
    if isinstance(details, dict) and details:
        rows = [
            {"Loại chi phí": category, "Giá trị (VND)": format_vi_integer(amount)}
            for category, amount in details.items()
        ]
        st.dataframe(pd.DataFrame(rows), hide_index=True, use_container_width=True)
    st.caption(f"Tổng chi phí: {format_vi_integer(value, suffix=' VND')} · phát sinh trong khoảng thời gian đã chọn.")


def _render_attribution(attribution: dict[str, Any]) -> None:
    for label, key in (
        ("Sector Contribution", "sector_contribution"),
        ("Sector Win Rate", "sector_win_rate"),
    ):
        metric = attribution.get(key)
        st.markdown(f"**{label}**")
        if not isinstance(metric, dict):
            render_unavailable("Metric không có trong response.")
        elif metric.get("status") != "AVAILABLE":
            render_unavailable(
                f"{metric.get('status', 'UNAVAILABLE')} · {metric.get('reason') or 'Không có lý do từ API'}",
                blocked=metric.get("status") == "BLOCKED",
            )
        elif isinstance(metric.get("values"), dict) and metric["values"]:
            st.dataframe(
                pd.DataFrame(
                    [
                        {"Ngành": name, "Giá trị (API)": format_fraction_percent(value)}
                        for name, value in metric["values"].items()
                    ]
                ),
                hide_index=True,
                use_container_width=True,
            )
        else:
            _metric_card(st.columns(1)[0], label, metric, "fraction")

    st.markdown("**Sector Return**")
    _metric_card(st.columns(1)[0], "Sector Return", attribution.get("sector_return"), "fraction")

    allocations = (
        ("Asset Allocation", "asset_allocation"),
        ("Sector Allocation", "sector_allocation"),
        ("Stock Concentration", "stock_concentration"),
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
            {"Nhóm": name, "Tỷ trọng (API)": format_fraction_percent(value)}
            for name, value in values.items()
        ]
        st.dataframe(pd.DataFrame(rows), hide_index=True, use_container_width=True)


def _render_charts(visualizations: dict[str, Any]) -> None:
    st.caption("Biểu đồ theo khoảng thời gian đã chọn.")
    chart_definitions = (
        ("Equity Curve", "equity_curve", "line"),
        ("Drawdown Chart", "drawdown_chart", "drawdown"),
        ("Asset Allocation", "asset_allocation", "allocation"),
        ("Sector Allocation", "sector_allocation", "allocation"),
        ("Stock Concentration", "stock_concentration", "allocation"),
        ("Monthly Returns Heatmap", "monthly_returns_heatmap", "heatmap"),
        ("P&L Distribution", "pnl_distribution", "distribution"),
        ("Sector Performance", "sector_performance", "sector"),
        ("Benchmark Comparison", "benchmark_comparison", "benchmark"),
        ("Trading Cost Breakdown", "trading_cost_breakdown", "costs"),
    )
    for start in range(0, len(chart_definitions), 2):
        columns = st.columns(2)
        for column, (title, key, chart_type) in zip(
            columns, chart_definitions[start : start + 2], strict=False
        ):
            with column:
                with card(f"an_chart_{key}"):
                    st.markdown(f"<div class='ts-subtitle'>{title}</div>", unsafe_allow_html=True)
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
        labels = [row.get("label") for row in rows]
        weights = [_chart_number(row.get("weight")) for row in rows]
        if any(label is None or weight is None for label, weight in zip(labels, weights, strict=True)):
            render_unavailable("Allocation API points không đầy đủ.")
            return
        figure = go.Figure(go.Pie(labels=labels, values=weights, hole=0.58, sort=False))
        figure.update_layout(height=285, margin={"l": 5, "r": 5, "t": 5, "b": 5}, showlegend=True)
        st.plotly_chart(figure, use_container_width=True, config={"displayModeBar": False})
        return

    if chart_type == "heatmap":
        _render_heatmap(rows)
        return

    if chart_type == "distribution":
        categories = [
            f"{format_vi_decimal(row.get('bin_start'))} – {format_vi_decimal(row.get('bin_end'))}"
            for row in rows
        ]
        counts = [row.get("count") for row in rows]
        figure = go.Figure(go.Bar(x=categories, y=counts, marker_color="#65b6df"))
        figure.update_layout(height=285, margin={"l": 5, "r": 5, "t": 5, "b": 65}, showlegend=False)
        figure.update_xaxes(tickangle=-35)
        st.plotly_chart(figure, use_container_width=True, config={"displayModeBar": False})
        return

    if chart_type == "sector":
        x_key, y_key = "sector", "contribution"
    elif chart_type == "benchmark":
        x_key, y_key = "x", "index"
    else:
        x_key, y_key = "category", "cost_vnd"
    if any(row.get(x_key) is None or row.get(y_key) is None for row in rows):
        render_unavailable("API chart points không đầy đủ.")
        return
    figure = go.Figure(
        go.Bar(
            x=[row.get(x_key) for row in rows],
            y=[_chart_number(row.get(y_key)) for row in rows],
            marker_color="#43b994" if chart_type == "sector" else "#65b6df",
        )
    )
    figure.update_layout(height=285, margin={"l": 5, "r": 5, "t": 5, "b": 40}, showlegend=False)
    st.plotly_chart(figure, use_container_width=True, config={"displayModeBar": False})


def _render_heatmap(rows: list[dict[str, Any]]) -> None:
    years = sorted({int(row["year"]) for row in rows if row.get("year") is not None})
    months = list(range(1, 13))
    if not years:
        render_unavailable("Heatmap không có năm để hiển thị.")
        return
    by_month = {
        (int(row["year"]), int(row["month"])): row
        for row in rows
        if row.get("year") is not None and row.get("month") is not None
    }
    values: list[list[float | None]] = []
    custom: list[list[list[str]]] = []
    for year in years:
        year_values: list[float | None] = []
        year_custom: list[list[str]] = []
        for month in months:
            point = by_month.get((year, month))
            number = _chart_number(point.get("return")) if point else None
            year_values.append(number)
            year_custom.append(
                [
                    "Đã có dữ liệu" if (point or {}).get("status") == "AVAILABLE" else "Chưa có dữ liệu",
                    "",
                ]
            )
        values.append(year_values)
        custom.append(year_custom)
    figure = go.Figure(
        go.Heatmap(
            x=[str(month) for month in months],
            y=[str(year) for year in years],
            z=values,
            customdata=custom,
            colorscale="Mint",
            hovertemplate="Năm %{y} · tháng %{x}<br>Return API: %{z}<br>%{customdata[0]} %{customdata[1]}<extra></extra>",
            connectgaps=False,
        )
    )
    figure.update_layout(height=250, margin={"l": 5, "r": 5, "t": 5, "b": 5})
    st.plotly_chart(figure, use_container_width=True, config={"displayModeBar": False})


def _render_snapshot_page(data: dict[str, Any]) -> None:
    snapshots = data.get("snapshots") or []
    if not isinstance(snapshots, list) or not snapshots:
        render_unavailable("API không trả snapshot cho trang hiện tại.")
        return
    rows = [
        {
            "Snapshot ID": row.get("snapshot_id"),
            "Thời điểm": vi_timestamp(row.get("snapshot_at")),
            "NAV (VND)": format_vi_integer(row.get("nav")),
            "Source": row.get("source"),
            "Type": row.get("snapshot_type"),
            "Trading date": row.get("trading_date"),
            "Quality": row.get("quality_status"),
        }
        for row in snapshots
        if isinstance(row, dict)
    ]
    if rows:
        st.dataframe(pd.DataFrame(rows), hide_index=True, use_container_width=True)
    if data.get("next_cursor"):
        st.caption("Metric được backend tính theo toàn khoảng; cursor chỉ phân trang snapshot response.")


def _metric_card(column, label: str, metric: object, kind: str) -> None:
    value, status, reason = _metric_parts(metric)
    shown = _format_metric(value, kind) if status == "AVAILABLE" else "—"
    with column:
        st.metric(label, shown, help="Giá trị được cập nhật theo dữ liệu danh mục.")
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
