"""Khu vực phân tích, xếp hạng và cảnh báo (giá trị tài chính của sản phẩm).

Chỉ dùng dữ liệu API trả về tại mốc đồng hồ mô phỏng hiện tại (bảng giá, danh mục, lệnh, nghĩa vụ T+2), nên không
dùng thông tin tương lai. Các ngưỡng cảnh báo là quy ước hiển thị cho người học, không phải khuyến nghị đầu tư.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from html import escape
from typing import Any

import plotly.graph_objects as go
import streamlit as st

from trading_simulator.app.frontend_common import (
    BackendClient,
    format_vi_decimal,
    format_vi_integer,
    render_api_response_error,
)

UP, DOWN, FLAT = "#13A36A", "#E5484D", "#C98A00"
CONCENTRATION_LIMIT = Decimal("0.25")   # một mã > 25% NAV: danh mục tập trung
LOSS_ALERT = Decimal("-0.05")           # lỗ > 5% so với giá vốn
LOW_CASH = Decimal("0.05")              # tiền khả dụng < 5% NAV
STALE_MARK = timedelta(minutes=15)      # giá định giá cũ hơn 15 phút mô phỏng


def _dec(value: object) -> Decimal | None:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return number if number.is_finite() else None


def _pct(value: Decimal | None) -> str:
    if value is None:
        return "—"
    return format_vi_decimal((value * 100).quantize(Decimal("0.01")), suffix="%").replace("+", "")


def _signed_vnd(value: Decimal | int) -> str:
    sign = "+" if value > 0 else ""
    return f"{sign}{format_vi_integer(int(value))} VND"


def _alert(kind: str, text: str) -> None:
    st.markdown(f"<div class='mw-alert {kind}'>{text}</div>", unsafe_allow_html=True)


def _time(value: object) -> datetime | None:
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment


# ---------------------------------------------------------------- xếp hạng thị trường (Market Watch)

def render_market_ranking(client: BackendClient) -> None:
    response = client.get("/market/quotes")
    if not response.ok:
        render_api_response_error(response)
        return
    rows = []
    for item in response.data if isinstance(response.data, list) else []:
        last, ref = _dec(item.get("last_price")), _dec(item.get("reference_price"))
        if not last or not ref:
            continue
        rows.append({
            "symbol": item.get("symbol"), "last": last, "ref": ref, "change": (last - ref) / ref,
            "value": _dec(item.get("total_val")) or Decimal(0), "volume": _dec(item.get("session_volume")) or Decimal(0),
        })
    if not rows:
        st.info("Chưa có giao dịch khớp tại mốc đang xem (trước giờ khớp lệnh hoặc chưa phát đồng hồ), nên chưa xếp "
                "hạng được. Nhấn Phát để chạy phiên.")
        return
    up = [r for r in rows if r["change"] > 0]
    down = [r for r in rows if r["change"] < 0]
    flat = len(rows) - len(up) - len(down)
    avg = sum((r["change"] for r in rows), Decimal(0)) / len(rows)
    total_value = sum((r["value"] for r in rows), Decimal(0))
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Mã tăng / giảm / đứng", f"{len(up)} / {len(down)} / {flat}")
    c2.metric("Thay đổi bình quân VN30", _pct(avg), help="Bình quân đơn giản % thay đổi của các mã so với giá tham chiếu.")
    c3.metric("Giá trị khớp VN30", f"{format_vi_decimal((total_value / Decimal(10**9)).quantize(Decimal('0.1')))} tỷ")
    leader = max(rows, key=lambda r: r["value"])
    c4.metric("Thanh khoản cao nhất", f"{leader['symbol']}",
              help=f"Giá trị khớp {format_vi_decimal((leader['value'] / Decimal(10**9)).quantize(Decimal('0.1')))} tỷ VND")

    best, worst = max(rows, key=lambda r: r["change"]), min(rows, key=lambda r: r["change"])
    tone = "nghiêng về **bên mua**" if len(up) > len(down) * 1.5 else (
        "nghiêng về **bên bán**" if len(down) > len(up) * 1.5 else "**giằng co**")
    st.markdown(
        f"<div class='mw-insight'>Độ rộng thị trường {tone.replace('**', '')}: {len(up)} mã tăng, {len(down)} mã giảm. "
        f"Tăng mạnh nhất <b>{escape(str(best['symbol']))}</b> ({_pct(best['change'])}), giảm mạnh nhất "
        f"<b>{escape(str(worst['symbol']))}</b> ({_pct(worst['change'])}); dòng tiền tập trung nhất ở "
        f"<b>{escape(str(leader['symbol']))}</b> "
        f"({_pct(leader['value'] / total_value if total_value else None)} giá trị khớp VN30).</div>",
        unsafe_allow_html=True,
    )

    ranked = sorted(rows, key=lambda r: r["change"])
    figure = go.Figure(go.Bar(
        x=[float(r["change"] * 100) for r in ranked], y=[r["symbol"] for r in ranked], orientation="h",
        marker_color=[UP if r["change"] > 0 else DOWN if r["change"] < 0 else FLAT for r in ranked],
        hovertemplate="%{y}: %{x:.2f}%<extra></extra>",
    ))
    figure.update_layout(height=max(320, 18 * len(ranked)), margin=dict(l=0, r=10, t=6, b=0), showlegend=False,
                         paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)", separators=",.",
                         xaxis=dict(title="% so với giá tham chiếu", gridcolor="#EEF3F1", zerolinecolor="#C9D6D1"),
                         font=dict(family="Inter, sans-serif", size=11, color="#41535E"))
    chart, tables = st.columns([1.15, 1], gap="medium")
    with chart:
        st.markdown("**Xếp hạng % thay đổi trong ngày**")
        st.plotly_chart(figure, use_container_width=True, config={"displayModeBar": False})
    with tables:
        def table(title: str, items: list[dict[str, Any]], *, value: bool = False) -> None:
            st.markdown(f"**{title}**")
            st.dataframe([{
                "Mã": r["symbol"], "Giá": format_vi_decimal((r["last"] / 1000).quantize(Decimal("0.01"))),
                "% thay đổi": _pct(r["change"]),
                **({"Giá trị khớp (tỷ)": format_vi_decimal((r["value"] / Decimal(10**9)).quantize(Decimal("0.01")))} if value else {}),
            } for r in items], hide_index=True, use_container_width=True)
        table("Tăng mạnh nhất", sorted(rows, key=lambda r: r["change"], reverse=True)[:5])
        table("Giảm mạnh nhất", ranked[:5])
        table("Giá trị khớp cao nhất", sorted(rows, key=lambda r: r["value"], reverse=True)[:5], value=True)
    st.caption("Tính tới mốc đồng hồ mô phỏng đang xem: % thay đổi = giá khớp gần nhất / giá tham chiếu − 1; giá trị khớp "
               "lũy kế từ đầu phiên. Giá: nghìn VND.")


# ---------------------------------------------------------------- phân tích & cảnh báo danh mục (Portfolio)

def render_portfolio_insights(client: BackendClient, session_id: str, account_id: str) -> None:
    summary = client.get(f"/portfolio/sessions/{session_id}/accounts/{account_id}/summary", params={"limit": 100, "offset": 0})
    if not summary.ok or not isinstance(summary.data, dict):
        render_api_response_error(summary)
        return
    data = summary.data
    valuation, cash = data.get("valuation") or {}, data.get("cash") or {}
    nav = _dec(valuation.get("nav_vnd"))
    available = _dec(cash.get("available_cash_vnd")) or Decimal(0)
    pending_settlement = _dec(cash.get("reserved_vnd")) or Decimal(0)
    order_reserved = _dec(cash.get("order_reserved_vnd")) or Decimal(0)
    as_of = _time(valuation.get("as_of"))
    if valuation.get("data_status") != "AVAILABLE" or not nav:
        st.info("Chưa định giá được danh mục tại mốc này (thiếu giá thị trường), nên chưa đưa ra nhận định để tránh hiểu nhầm.")
        return
    positions = []
    for row in data.get("positions") or []:
        qty = int(row.get("quantity") or 0) + int(row.get("pending_quantity") or 0)
        avg, mark, mv, pnl = (_dec(row.get(k)) for k in ("average_cost", "mark_price_vnd", "market_value_vnd", "unrealized_pnl_vnd"))
        if qty <= 0 or mv is None:
            continue
        positions.append({"symbol": row.get("symbol"), "qty": qty, "avg": avg, "mark": mark, "mv": mv, "pnl": pnl or Decimal(0),
                          "ret": (mark / avg - 1) if mark and avg else None, "observed": _time(row.get("quote_observed_at"))})
    if not positions:
        _alert("info", "Chưa có vị thế cổ phiếu. Hãy chọn một mã trên bảng giá ở Market Watch và đặt lệnh để bắt đầu; "
                       "phần này sẽ phân tích lãi/lỗ và cảnh báo rủi ro của danh mục.")
        return

    total_pnl = sum((p["pnl"] for p in positions), Decimal(0))
    securities = sum((p["mv"] for p in positions), Decimal(0))
    base = nav - total_pnl
    best, worst = max(positions, key=lambda p: p["pnl"]), min(positions, key=lambda p: p["pnl"])
    verdict = "đang lãi" if total_pnl > 0 else "đang lỗ" if total_pnl < 0 else "hòa vốn"
    lines = [
        f"Danh mục <b>{verdict} {_signed_vnd(total_pnl)}</b> ({_pct(total_pnl / base if base else None)} so với vốn) "
        f"trên {len(positions)} mã; NAV <b>{format_vi_integer(int(nav))} VND</b>.",
        f"Chứng khoán chiếm {_pct(securities / nav)} NAV, tiền khả dụng {_pct(available / nav)}.",
    ]
    if best["pnl"] > 0:
        lines.append(f"Đóng góp tích cực nhất: <b>{escape(str(best['symbol']))}</b> ({_signed_vnd(best['pnl'])}).")
    if worst["pnl"] < 0:
        lines.append(f"Kéo giảm nhiều nhất: <b>{escape(str(worst['symbol']))}</b> ({_signed_vnd(worst['pnl'])}, "
                     f"{_pct(worst['ret'])} so với giá vốn).")
    st.markdown("<div class='mw-insight'>" + "<br>".join(lines) + "</div>", unsafe_allow_html=True)

    chart, alerts = st.columns([1, 1.1], gap="medium")
    with chart:
        st.markdown("**Đóng góp lãi/lỗ theo mã (VND)**")
        ordered = sorted(positions, key=lambda p: p["pnl"])
        figure = go.Figure(go.Bar(
            x=[float(p["pnl"]) for p in ordered], y=[p["symbol"] for p in ordered], orientation="h",
            marker_color=[UP if p["pnl"] > 0 else DOWN if p["pnl"] < 0 else FLAT for p in ordered],
            customdata=[[_pct(p["ret"]), format_vi_integer(int(p["mv"]))] for p in ordered],
            hovertemplate="%{y}: %{x:,.0f} VND<br>So với giá vốn: %{customdata[0]}<br>Giá trị: %{customdata[1]} VND<extra></extra>",
        ))
        figure.update_layout(height=max(220, 46 * len(ordered)), margin=dict(l=0, r=10, t=6, b=0), showlegend=False,
                             paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)", separators=",.",
                             xaxis=dict(gridcolor="#EEF3F1", zerolinecolor="#C9D6D1", tickformat=",.0f"),
                             font=dict(family="Inter, sans-serif", size=11, color="#41535E"))
        st.plotly_chart(figure, use_container_width=True, config={"displayModeBar": False})
    with alerts:
        st.markdown("**Cảnh báo**")
        count = 0
        for p in sorted(positions, key=lambda p: -p["mv"]):
            weight = p["mv"] / nav
            if weight > CONCENTRATION_LIMIT:
                _alert("warn", f"<b>Tập trung</b>: {escape(str(p['symbol']))} chiếm {_pct(weight)} NAV "
                               f"(ngưỡng {_pct(CONCENTRATION_LIMIT)}); biến động của một mã ảnh hưởng mạnh tới danh mục.")
                count += 1
            if p["ret"] is not None and p["ret"] <= LOSS_ALERT:
                _alert("warn", f"<b>Lỗ sâu</b>: {escape(str(p['symbol']))} đang {_pct(p['ret'])} so với giá vốn "
                               f"({_signed_vnd(p['pnl'])}).")
                count += 1
            if as_of and p["observed"] and as_of - p["observed"] > STALE_MARK:
                _alert("info", f"<b>Giá cũ</b>: giá định giá {escape(str(p['symbol']))} lấy từ lần khớp lúc "
                               f"{p['observed'].astimezone(as_of.tzinfo):%H:%M}; giá trị có thể chưa phản ánh thị trường.")
                count += 1
        if available < LOW_CASH * nav:
            _alert("warn", f"<b>Sức mua thấp</b>: tiền khả dụng còn {format_vi_integer(int(available))} VND "
                           f"({_pct(available / nav)} NAV).")
            count += 1
        if pending_settlement > 0:
            due = _next_due(client, session_id, account_id)
            _alert("info", f"<b>Chờ thanh toán T+2</b>: {format_vi_integer(int(pending_settlement))} VND giá trị mua "
                           f"{'đến hạn ' + due if due else 'chưa đến hạn'}; cổ phiếu mua trong ngày chưa bán được trước ngày "
                           "thanh toán.")
            count += 1
        if order_reserved > 0:
            _alert("info", f"<b>Lệnh đang chờ</b>: giữ chỗ {format_vi_integer(int(order_reserved))} VND cho lệnh LO chưa khớp; "
                           "phần chưa khớp tự hết hiệu lực lúc 15:00.")
            count += 1
        if not count:
            _alert("ok", "Không có cảnh báo: danh mục không tập trung quá ngưỡng, không mã nào lỗ quá 5%, sức mua còn đủ.")
    st.caption(f"Ngưỡng cảnh báo: một mã > {_pct(CONCENTRATION_LIMIT)} NAV; lỗ > {_pct(-LOSS_ALERT)} so với giá vốn; tiền khả dụng "
               f"< {_pct(LOW_CASH)} NAV; giá định giá cũ hơn 15 phút mô phỏng. Đây là quy ước minh họa cho người học, "
               "không phải khuyến nghị đầu tư.")


def _next_due(client: BackendClient, session_id: str, account_id: str) -> str | None:
    response = client.get(f"/portfolio/sessions/{session_id}/accounts/{account_id}/settlements")
    items = response.data.get("items", []) if response.ok and isinstance(response.data, dict) else []
    dues = sorted(str(item.get("due_date")) for item in items if item.get("status") == "PENDING" and item.get("due_date"))
    if not dues:
        return None
    year, month, day = dues[0][:10].split("-")
    return f"{day}/{month}/{year}"
