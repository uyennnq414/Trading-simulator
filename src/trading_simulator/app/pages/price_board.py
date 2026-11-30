"""Bảng giá kiểu công ty chứng khoán: bảng thị trường, popup chi tiết mã và hộp đặt lệnh.

Mọi số liệu đọc từ FastAPI. Trang chỉ tô màu bằng cách so sánh giá do API trả về,
không tự tính giá, phí hay khớp lệnh.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from html import escape
from typing import Any
from uuid import uuid4

import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots
import streamlit as st

from trading_simulator.app.frontend_common import (
    ApiResponse,
    BackendClient,
    format_vi_integer,
    frontend_settings,
    icon,
    selected_scope,
    vi_timestamp,
)

BOARDS = ("VN30", "HOSE", "HNX", "UPCOM")
ORDER_TYPE_LABELS = {"LIMIT": "LO", "ATO": "ATO", "ATC": "ATC", "MTL": "MTL"}
BOARD_LABELS = {"VN30": "VN30", "HOSE": "HOSE", "HNX": "HNX", "UPCOM": "UPCoM"}
UP, DOWN, REF, CEIL, FLOOR, MUTED = "#13A36A", "#E5484D", "#C98A00", "#B43BC8", "#0B8FCF", "#6B7C85"

# Backend reasons -> câu giải thích cho người dùng.
REASONS = {
    "HISTORICAL_VN30_DEMO_SECURITY_REQUIRED": "Mã không thuộc danh mục mô phỏng VN30 của ngày đang xem. Bạn vẫn xem được thông tin và biểu đồ.",
    "HISTORICAL_CLOCK_SEEKING": "Đồng hồ đang tua tới mốc đã chọn. Chờ tua xong rồi đặt lệnh.",
    "HISTORICAL_CLOCK_NOT_RUNNING": "Đồng hồ mô phỏng đang dừng. Nhấn Phát để chạy phiên rồi đặt lệnh.",
    "HISTORICAL_FRESH_CONFIRMED_DEPTH_REQUIRED": "Chưa có độ sâu thị trường đủ điều kiện trong 5 giây mô phỏng gần nhất (cần phiên khớp lệnh liên tục và Quote hợp lệ).",
    "HISTORICAL_CONTINUOUS_SESSION_NOT_CONFIRMED": "Ngoài phiên khớp lệnh liên tục. Chỉ đặt lệnh trong phiên liên tục (LO).",
    "HISTORICAL_REFERENCE_FLOOR_CEILING_REQUIRED": "Chưa có giá tham chiếu/trần/sàn đúng ngày cho mã này nên chưa thể đặt lệnh.",
    "HISTORICAL_SECURITY_STATUS_NOT_CONFIRMED": "Trạng thái giao dịch của mã đang bị hạn chế hoặc chưa giải nghĩa được.",
    "HISTORICAL_CONFLICTING_SECURITY_STATUS": "Dữ liệu trạng thái mã mâu thuẫn tại mốc này nên mã tạm khóa.",
    "HISTORICAL_EXCHANGE_RULES_UNAVAILABLE": "Ngày mô phỏng chưa có bộ quy tắc sàn/lịch giao dịch có nguồn nên chỉ xem dữ liệu, không đặt lệnh.",
    "READ_ONLY_STARTUP": "Ứng dụng đang ở chế độ chỉ xem. Mở một phiên mô phỏng mới để đặt lệnh.",
    "READ_ONLY_STARTUP_ORDER_CREATION_DISABLED": "Ứng dụng đang ở chế độ chỉ xem. Mở một phiên mô phỏng mới để đặt lệnh.",
    "SSI_STREAM_NOT_CONNECTED": "Chưa kết nối luồng dữ liệu SSI.",
    "HISTORICAL_AUCTION_DATA_UNAVAILABLE": "Không có dữ liệu khớp định kỳ thực tế (Trade) của mã trong phiên này nên khóa đặt lệnh phiên định kỳ; chỉ xem dữ liệu.",
    "HISTORICAL_AUCTION_CLOSED": "Phiên định kỳ của mã đã khớp xong.",
    "AUCTION_SESSION_REQUIRED": "Lệnh ATO chỉ đặt trong 09:00–09:15, lệnh ATC chỉ đặt trong 14:30–14:45.",
    "AUCTION_EXECUTION_PENDING": "Đang chờ khớp định kỳ của mã; thử lại sau ít giây.",
    "AUCTION_CHANGE_NOT_ALLOWED": "Không được sửa/hủy lệnh trong phiên ATO và ATC.",
    "AUCTION_ORDER_LOCKED": "Lệnh ATO/ATC không sửa/hủy được; phần chưa khớp tự hủy sau phiên định kỳ.",
    "ORDER_TYPE_NOT_AMENDABLE": "Chỉ sửa được lệnh LO (kể cả phần MTL đã chuyển thành LO).",
    "does not allow this order": "Loại lệnh không được phép trong phiên hiện tại (ATO: LO/ATO · liên tục: LO/MTL · ATC: LO/ATC).",
    "do not take a price": "Lệnh ATO/ATC/MTL không nhập giá.",
    "SSI_FRESH_VALIDATED_BOOK_REQUIRED": "Chưa có sổ lệnh SSI hợp lệ cho mã này.",
}
STRUCTURAL_BLOCKERS = {
    "HISTORICAL_VN30_DEMO_SECURITY_REQUIRED", "HISTORICAL_EXCHANGE_RULES_UNAVAILABLE",
    "HISTORICAL_AUCTION_DATA_UNAVAILABLE", "HISTORICAL_AUCTION_CLOSED",
    "READ_ONLY_STARTUP", "READ_ONLY_STARTUP_ORDER_CREATION_DISABLED",
}


def explain(reason: object) -> str:
    text = str(reason or "")
    if text in REASONS:
        return REASONS[text]
    for key, value in REASONS.items():
        if key in text:
            return value
    if "Insufficient" in text or "insufficient" in text:
        return "Không đủ sức mua hoặc chứng khoán khả dụng cho lệnh này."
    if "lot" in text.lower():
        return "Khối lượng phải là bội số của lô 100 cổ phiếu."
    if "tick" in text.lower():
        return "Giá không đúng bước giá của sàn."
    if "price" in text.lower() and ("limit" in text.lower() or "band" in text.lower()):
        return "Giá nằm ngoài biên độ trần/sàn."
    return text or "Thao tác chưa thực hiện được."


# ---------------------------------------------------------------- number helpers

def _dec(value: object) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def _fixed(number: Decimal, places: int = 2) -> str:
    """Vietnamese fixed-point text: 1234.5 -> '1.234,50'."""
    text = f"{number:,.{places}f}"
    return text.replace(",", "\u2009").replace(".", ",").replace("\u2009", ".")


def _price_text(value: object) -> str:
    number = _dec(value)
    return "" if number is None else _fixed(number / 1000)


def _qty_text(value: object) -> str:
    number = _dec(value)
    return "" if number is None or number == 0 else format_vi_integer(int(number))


def _color(price: object, row: dict[str, Any]) -> str:
    value = _dec(price)
    if value is None:
        return MUTED
    ceiling, floor, ref = _dec(row.get("ceiling")), _dec(row.get("floor")), _dec(row.get("reference_price"))
    if ceiling is not None and value >= ceiling:
        return CEIL
    if floor is not None and value <= floor:
        return FLOOR
    if ref is None:
        return "#0F2A3A"
    return UP if value > ref else DOWN if value < ref else REF


def _levels(row: dict[str, Any], side: str) -> list[dict]:
    quote = ((row.get("ssi_observations") or {}).get("quote") or {}).get("fields") or {}
    levels = [item for item in quote.get(side) or [] if isinstance(item, dict)]
    return (levels + [{}, {}, {}])[:3]


def _change(row: dict[str, Any]) -> tuple[Decimal | None, Decimal | None]:
    last, ref = _dec(row.get("last_price")), _dec(row.get("reference_price"))
    change = _dec(row.get("change"))
    percent = _dec(row.get("change_percent"))
    if change is None and last is not None and ref:
        change = last - ref  # display difference of two API prices, no new price is created
    if percent is None and change is not None and ref:
        percent = change / ref * 100
    return change, percent


def _signed(value: Decimal | None, *, thousands: bool = True, suffix: str = "") -> str:
    if value is None:
        return ""
    shown = value / 1000 if thousands else value
    text = _fixed(abs(shown)) + suffix
    return ("+" if value > 0 else "−" if value < 0 else "") + text


# ---------------------------------------------------------------- data loaders

def load_quotes(client: BackendClient, board: str) -> tuple[list[dict], str | None]:
    params: dict[str, object] = {"limit": 500, "offset": 0}
    if board in {"HOSE", "HNX", "UPCOM"}:
        params["exchange"] = board
    result = client.get("/market/quotes", params=params)
    if not result.ok or not isinstance(result.data, list):
        return [], result.message or "Chưa tải được bảng giá."
    rows = [row for row in result.data if isinstance(row, dict) and row.get("symbol")]
    if board == "VN30":
        members = vn30_members(client)
        if members:
            rows = [row for row in rows if row["symbol"] in members]
    return sorted(rows, key=lambda row: row["symbol"]), None


def vn30_members(client: BackendClient) -> set[str]:
    result = client.get("/market/securities", params={"exchange": "HOSE", "limit": 500})
    items = result.data.get("items", []) if result.ok and isinstance(result.data, dict) else []
    st.session_state["board_vn30_verified"] = bool(items) and all(item.get("membership_verified") for item in items)
    names = st.session_state.setdefault("board_names", {})
    for item in items:
        if item.get("symbol") and item.get("name"):
            names[item["symbol"]] = item["name"]
    return {item["symbol"] for item in items if item.get("symbol")}


# ---------------------------------------------------------------- board

def render_board(client: BackendClient, *, historical: bool) -> None:
    head_left, head_right = st.columns([2.2, 1.3], vertical_alignment="center")
    with head_left:
        board = st.segmented_control(
            "Bảng", BOARDS, format_func=lambda value: BOARD_LABELS[value], default="VN30",
            key="board_tab", label_visibility="collapsed",
        ) or "VN30"
    with head_right:
        query = st.text_input(
            "Tìm mã", placeholder="Tìm mã chứng khoán…", key="board_search", label_visibility="collapsed",
        ).strip().upper()
    rows, error = load_quotes(client, board)
    if query:
        rows = [row for row in rows if query in row["symbol"]]
    with st.container(key="card_board"):
        if error:
            st.markdown(f"<div class='mw-empty'>{escape(explain(error))}</div>", unsafe_allow_html=True)
            return
        if not rows:
            if board in {"HNX", "UPCOM"} and historical:
                st.markdown(
                    f"<div class='board-empty'>{icon('database')}<div><b>Chưa có dữ liệu sàn {BOARD_LABELS[board]}</b>"
                    "<p>Bộ dữ liệu demo hiện chỉ gồm các mã HOSE thuộc danh mục mô phỏng VN30. Khi bổ sung file dữ liệu "
                    f"{BOARD_LABELS[board]} vào <code>data/market_data/</code>, bảng sẽ tự hiển thị để xem.</p></div></div>",
                    unsafe_allow_html=True,
                )
            else:
                st.markdown("<div class='mw-empty'>Chưa có bảng giá tại mốc đang xem.</div>", unsafe_allow_html=True)
            return
        _board_table(rows)
        render_open_dialog()
        notes = ["Giá: nghìn VND · KL: cổ phiếu", "Nhấn vào một dòng để xem chi tiết và đặt lệnh"]
        if board == "HOSE" and historical:
            notes.append("Dữ liệu demo HOSE gồm các mã thuộc VN30")
        if historical and not st.session_state.get("board_vn30_verified"):
            notes.append("Danh mục mô phỏng VN30 chưa được xác minh chính thức")
        st.caption(" · ".join(notes))


def _board_table(rows: list[dict[str, Any]]) -> None:
    records = []
    styles = []
    for row in rows:
        bids, asks = _levels(row, "bids"), _levels(row, "asks")
        change, percent = _change(row)
        record = {
            "CK": row["symbol"],
            "Trần": _price_text(row.get("ceiling")), "Sàn": _price_text(row.get("floor")),
            "TC": _price_text(row.get("reference_price")),
            "Mua G3": _price_text(bids[2].get("price")), "KL3 ": _qty_text(bids[2].get("quantity")),
            "Mua G2": _price_text(bids[1].get("price")), "KL2 ": _qty_text(bids[1].get("quantity")),
            "Mua G1": _price_text(bids[0].get("price")), "KL1 ": _qty_text(bids[0].get("quantity")),
            "Khớp": _price_text(row.get("last_price")), "KL khớp": _qty_text(row.get("last_quantity")),
            "+/-": _signed(change), "+/- %": _signed(percent, thousands=False, suffix="%"),
            "Bán G1": _price_text(asks[0].get("price")), "KL1": _qty_text(asks[0].get("quantity")),
            "Bán G2": _price_text(asks[1].get("price")), "KL2": _qty_text(asks[1].get("quantity")),
            "Bán G3": _price_text(asks[2].get("price")), "KL3": _qty_text(asks[2].get("quantity")),
            "Tổng KL": _qty_text(row.get("session_volume")),
            "Cao": _price_text(row.get("high_price")), "Thấp": _price_text(row.get("low_price")),
        }
        records.append(record)
        last_color = _color(row.get("last_price"), row)
        styles.append({
            "CK": f"color:{last_color};font-weight:700",
            "Trần": f"color:{CEIL}", "Sàn": f"color:{FLOOR}", "TC": f"color:{REF}",
            **{key: f"color:{_color(level.get('price'), row)}" for key, level in (
                ("Mua G3", bids[2]), ("KL3 ", bids[2]), ("Mua G2", bids[1]), ("KL2 ", bids[1]),
                ("Mua G1", bids[0]), ("KL1 ", bids[0]), ("Bán G1", asks[0]), ("KL1", asks[0]),
                ("Bán G2", asks[1]), ("KL2", asks[1]), ("Bán G3", asks[2]), ("KL3", asks[2]),
            )},
            **{key: f"color:{last_color};font-weight:600" for key in ("Khớp", "KL khớp", "+/-", "+/- %")},
            "Cao": f"color:{_color(row.get('high_price'), row)}", "Thấp": f"color:{_color(row.get('low_price'), row)}",
        })
    frame = pd.DataFrame(records)
    tint = {"Mua G3": "#F7FBF9", "KL3 ": "#F7FBF9", "Mua G2": "#F7FBF9", "KL2 ": "#F7FBF9", "Mua G1": "#F7FBF9",
            "KL1 ": "#F7FBF9", "Khớp": "#EEF8F3", "KL khớp": "#EEF8F3", "+/-": "#EEF8F3", "+/- %": "#EEF8F3"}

    def paint(data: pd.DataFrame) -> pd.DataFrame:
        result = pd.DataFrame("", index=data.index, columns=data.columns)
        for index, style in enumerate(styles):
            for column, css in style.items():
                result.iat[index, data.columns.get_loc(column)] = css
        for column, background in tint.items():
            result[column] = result[column] + f";background-color:{background}"
        return result

    event = st.dataframe(
        frame.style.apply(paint, axis=None),
        hide_index=True,
        use_container_width=True,
        height=min(38 + 35 * len(records), 38 + 35 * 16),
        row_height=35,
        on_select="rerun",
        selection_mode="single-row",
        key=f"board_table_{st.session_state.get('board_table_nonce', 0)}",
        column_config={
            "CK": st.column_config.TextColumn("CK", width=58, pinned=True),
            **{name: st.column_config.TextColumn(name, width=56) for name in (
                "Trần", "Sàn", "TC", "Mua G3", "Mua G2", "Mua G1", "Khớp", "+/-", "Bán G1", "Bán G2", "Bán G3", "Cao", "Thấp",
            )},
            **{name: st.column_config.TextColumn(name.strip(), width=66) for name in (
                "KL3 ", "KL2 ", "KL1 ", "KL khớp", "KL1", "KL2", "KL3",
            )},
            "+/- %": st.column_config.TextColumn("%", width=60),
            "Tổng KL": st.column_config.TextColumn("Tổng KL", width=82),
        },
    )
    selected = getattr(getattr(event, "selection", None), "rows", None) or []
    if selected and 0 <= selected[0] < len(rows):
        open_stock_dialog(rows[selected[0]]["symbol"])


# ---------------------------------------------------------------- popup

def open_stock_dialog(symbol: str) -> None:
    if st.session_state.get("stock_dialog_symbol") != symbol:
        st.session_state["stock_dialog_mode"] = "detail"
        st.session_state.pop("order_result", None)
    st.session_state["stock_dialog_symbol"] = symbol
    st.session_state["stock_dialog_open"] = True
    # A fresh table key clears the row selection so closing the popup does not reopen it.
    st.session_state["board_table_nonce"] = st.session_state.get("board_table_nonce", 0) + 1


def _close_dialog() -> None:
    st.session_state["stock_dialog_open"] = False
    st.session_state["stock_dialog_mode"] = "detail"
    st.session_state.pop("order_result", None)


def render_open_dialog() -> None:
    """Re-draw the popup on every (auto) refresh until the user dismisses it."""
    symbol = st.session_state.get("stock_dialog_symbol")
    if st.session_state.get("stock_dialog_open") and symbol:
        _stock_dialog(symbol)


@st.dialog("Thông tin cổ phiếu", width="large", on_dismiss=_close_dialog)
def _stock_dialog(symbol: str) -> None:
    client: BackendClient = st.session_state["_frontend_api_client"]
    quote_result = client.get(f"/market/quotes/{symbol}")
    row = quote_result.data if quote_result.ok and isinstance(quote_result.data, dict) else {"symbol": symbol}
    eligibility = order_eligibility(client, symbol)
    if st.session_state.get("stock_dialog_mode") == "order" and eligibility["allowed"]:
        _order_form(client, row, eligibility)
    else:
        _stock_detail(client, row, eligibility)


def order_eligibility(client: BackendClient, symbol: str) -> dict[str, Any]:
    """Structural rules disable the button; transient market blockers are shown as hints."""
    settings = frontend_settings()
    status, session_id, account_id, verified = selected_scope()
    historical = settings.market_data_source.upper() == "SQLITE_HISTORICAL"
    members = vn30_members(client) if historical else set()
    market = st.session_state.get("frontend_market_sessions") or {}
    trading_day = None
    try:
        trading_day = date.fromisoformat(str(market.get("trading_date")))
    except ValueError:
        pass
    params = {"symbol": symbol, **({"session_id": session_id} if verified else {})}
    capability = client.get("/market/ssi/status", params=params)
    data = capability.data if capability.ok and isinstance(capability.data, dict) else {}
    reason = data.get("order_entry_reason")
    if not settings.simulation_mode:
        return {"allowed": False, "reason": "Chế độ mô phỏng chưa bật.", "hint": None, "session": (session_id, account_id)}
    if historical and symbol not in members:
        return {"allowed": False, "reason": "Mã ngoài danh mục mô phỏng VN30: chỉ xem thông tin và biểu đồ, không hỗ trợ đặt lệnh.",
                "hint": None, "session": (session_id, account_id)}
    if historical and trading_day is None:
        return {"allowed": False, "reason": "Chưa xác định được ngày mô phỏng; chờ kết nối backend rồi thử lại.",
                "hint": None, "session": (session_id, account_id)}
    if not verified or not account_id:
        return {"allowed": False, "reason": "Chưa có phiên và tài khoản mô phỏng đang hoạt động. Mở phiên mới ở thanh điều khiển phía trên bảng giá.",
                "hint": None, "session": (session_id, account_id)}
    if data.get("runtime_mode") == "READ_ONLY_STARTUP" or reason in STRUCTURAL_BLOCKERS:
        return {"allowed": False, "reason": explain(reason or "READ_ONLY_STARTUP"), "hint": None, "session": (session_id, account_id)}
    hint = explain(reason) if data.get("order_entry_status") != "AVAILABLE" and reason else None
    return {"allowed": True, "reason": None, "hint": hint, "session": (session_id, account_id),
            "order_types": data.get("order_types") or ["LIMIT"], "auction_session": data.get("auction_session")}


def _stock_detail(client: BackendClient, row: dict[str, Any], eligibility: dict[str, Any]) -> None:
    symbol = row.get("symbol")
    name = row.get("name") or st.session_state.get("board_names", {}).get(symbol, "")
    change, percent = _change(row)
    color = _color(row.get("last_price"), row)
    head, action = st.columns([3.2, 1.2], vertical_alignment="top")
    with head:
        st.markdown(
            f"<div class='sd-head'><span class='sd-sym'>{escape(str(symbol))}</span>"
            f"<span class='sd-ex'>({escape(str(row.get('exchange') or 'HOSE'))})</span>"
            f"<span class='sd-name'>{escape(str(name))}</span></div>"
            f"<div class='sd-price'><span style='color:{color}'>{_price_text(row.get('last_price')) or '—'}</span>"
            f"<small style='color:{color}'>{_signed(change)}<br>{_signed(percent, thousands=False, suffix='%')}</small></div>",
            unsafe_allow_html=True,
        )
    with action:
        if st.button("Đặt lệnh", type="primary", use_container_width=True, disabled=not eligibility["allowed"],
                     key="sd_order_button", icon=":material/shopping_cart:"):
            st.session_state["stock_dialog_mode"] = "order"
            st.rerun(scope="fragment")
    if not eligibility["allowed"]:
        st.markdown(f"<div class='sd-blocked'>{icon('shield')}<span>{escape(eligibility['reason'])}</span></div>",
                    unsafe_allow_html=True)
    stats = [
        ("Trần", row.get("ceiling"), CEIL), ("Sàn", row.get("floor"), FLOOR), ("Tham chiếu", row.get("reference_price"), REF),
        ("Mở cửa", row.get("open_price"), _color(row.get("open_price"), row)),
        ("Trung bình", row.get("avg_price"), _color(row.get("avg_price"), row)),
        ("Thấp", row.get("low_price"), _color(row.get("low_price"), row)),
        ("Cao", row.get("high_price"), _color(row.get("high_price"), row)),
    ]
    cells = "".join(
        f"<div><span>{label}</span><b style='color:{tone}'>{_price_text(value) or '—'}</b></div>" for label, value, tone in stats
    )
    cells += f"<div><span>Tổng KL</span><b>{_qty_text(row.get('session_volume')) or '—'}</b></div>"
    st.markdown(f"<div class='sd-stats'>{cells}</div>", unsafe_allow_html=True)
    chart_tab, depth_tab, trades_tab = st.tabs(["Biểu đồ", "Độ sâu thị trường", "Khớp lệnh"])
    with chart_tab:
        _stock_chart(client, row)
    with depth_tab:
        _depth(row)
    with trades_tab:
        _trades(client, row)
    observed = row.get("observed_at")
    st.caption(f"Dữ liệu tại {vi_timestamp(observed)} · Giá: nghìn VND" if observed else "Giá: nghìn VND")


def _market_day() -> date | None:
    market = st.session_state.get("frontend_market_sessions") or {}
    try:
        return date.fromisoformat(str(market.get("trading_date")))
    except ValueError:
        return None


def _day_label(value: object) -> str:
    """Daily bar label as dd/mm (Vietnamese order)."""
    try:
        return date.fromisoformat(str(value)[:10].replace("/", "-")).strftime("%d/%m")
    except ValueError:
        return str(value)[-5:]


def _stock_chart(client: BackendClient, row: dict[str, Any]) -> None:
    symbol = row["symbol"]
    choice = st.segmented_control("Khung", ["Trong ngày", "1 tháng (1D)"], default="Trong ngày",
                                  key="sd_chart_range", label_visibility="collapsed") or "Trong ngày"
    day = _market_day()
    if choice == "Trong ngày":
        if day is None:
            st.caption("Chưa xác định ngày giao dịch.")
            return
        opened = datetime(day.year, day.month, day.day, 2, 0, tzinfo=UTC)
        result = client.get(f"/market/history/{symbol}", params={
            "period_start": opened.isoformat(), "period_end": (opened + timedelta(hours=7)).isoformat(), "limit": 500, "offset": 0,
        })
        points = result.data.get("points", []) if result.ok and isinstance(result.data, dict) else []
        pages = 0
        while result.ok and isinstance(result.data, dict) and result.data.get("next_offset") and pages < 20:
            pages += 1
            result = client.get(f"/market/history/{symbol}", params={
                "period_start": opened.isoformat(), "period_end": (opened + timedelta(hours=7)).isoformat(),
                "limit": 500, "offset": result.data["next_offset"],
            })
            points += result.data.get("points", []) if result.ok and isinstance(result.data, dict) else []
        frame = pd.DataFrame([
            {"at": pd.to_datetime(point["observed_at"]).tz_convert("Asia/Ho_Chi_Minh"),
             "price": float(point["last_price"]), "qty": float(point.get("last_quantity") or 0)}
            for point in points if point.get("last_price")
        ])
        if frame.empty:
            st.markdown("<div class='mw-empty'>Chưa có giao dịch khớp trong ngày tại mốc đang xem (ngày 04/11 không có dữ liệu Trade).</div>",
                        unsafe_allow_html=True)
            return
        bars = frame.set_index("at").resample("1min").agg({"price": ["first", "max", "min", "last"], "qty": "sum"}).dropna()
        bars.columns = ["open", "high", "low", "close", "volume"]
        _candles([t.strftime("%H:%M") for t in bars.index], bars, ref=_dec(row.get("reference_price")))
        st.caption(f"Nến 1 phút dựng từ {len(frame):,} lệnh khớp ghi nhận đến mốc mô phỏng.".replace(",", "."))
    else:
        end = day or date.today()
        result = client.get(f"/market/ssi/ohlc/{symbol}", params={
            "period_start": (end - timedelta(days=31)).isoformat(), "period_end": end.isoformat(),
            "time_frame": "1d", "page_index": 1, "page_size": 100,
        })
        points = result.data.get("points", []) if result.ok and isinstance(result.data, dict) else []
        if not points:
            st.markdown("<div class='mw-empty'>Chưa có dữ liệu OHLCV ngày trong khoảng một tháng đến ngày mô phỏng.</div>",
                        unsafe_allow_html=True)
            return
        rows = [{k: float(p[k]) for k in ("open", "high", "low", "close", "volume")} for p in points]
        labels = [_day_label(p["trading_date"]) for p in points]
        # The playing day has no daily bar before 15:00: show a provisional candle built from the session so far.
        today = day.strftime("%d/%m") if day else None
        live = [_dec(row.get(key)) for key in ("open_price", "high_price", "low_price", "last_price")]
        provisional = today is not None and today not in labels and all(value is not None for value in live)
        if provisional:
            rows.append(dict(zip(("open", "high", "low", "close"), map(float, live)),
                             volume=float(_dec(row.get("session_volume")) or 0)))
            labels.append(f"{today}*")
        _candles(labels, pd.DataFrame(rows), ref=None)
        note = f" {today}* là nến tạm tính của ngày đang phát, tới mốc mô phỏng hiện tại." if provisional else ""
        st.caption(f"{len(points)} phiên có dữ liệu ngày trong một tháng trước ngày đang phát (giá thực, chưa điều chỉnh quyền).{note}")


def _candles(labels: list[str], bars: pd.DataFrame, *, ref: Decimal | None) -> None:
    positions = list(range(len(labels)))
    figure = make_subplots(rows=2, cols=1, shared_xaxes=True, row_heights=[0.74, 0.26], vertical_spacing=0.03)
    figure.add_trace(go.Candlestick(
        x=positions, open=bars["open"], high=bars["high"], low=bars["low"], close=bars["close"], text=labels,
        increasing=dict(line=dict(color=UP, width=1), fillcolor=UP),
        decreasing=dict(line=dict(color=DOWN, width=1), fillcolor=DOWN), name="Giá",
    ), row=1, col=1)
    colors = ["rgba(19,163,106,.35)" if c >= o else "rgba(229,72,77,.35)" for o, c in zip(bars["open"], bars["close"])]
    figure.add_trace(go.Bar(x=positions, y=bars["volume"], marker_color=colors, name="KL"), row=2, col=1)
    if ref is not None:
        figure.add_hline(y=float(ref), line=dict(color=REF, width=1, dash="dot"), row=1, col=1)
    step = max(1, len(labels) // 6)
    figure.update_layout(height=330, margin=dict(l=0, r=0, t=6, b=0), showlegend=False, bargap=0.2,
                         paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)", separators=",.",
                         xaxis_rangeslider_visible=False, font=dict(family="Inter, sans-serif", size=11, color="#41535E"))
    figure.update_xaxes(showgrid=False, tickvals=positions[::step], ticktext=labels[::step], range=[-0.8, len(labels) - 0.2])
    figure.update_xaxes(showticklabels=False, row=1, col=1)
    figure.update_yaxes(side="right", gridcolor="#EEF3F1", tickformat=",~f", row=1, col=1)
    figure.update_yaxes(visible=False, row=2, col=1)
    st.plotly_chart(figure, use_container_width=True, config={"displayModeBar": False})


def _depth(row: dict[str, Any]) -> None:
    bids, asks = _levels(row, "bids"), _levels(row, "asks")
    biggest = max([_dec(level.get("quantity")) or 0 for level in bids + asks] + [1])
    lines = []
    for bid, ask in zip(bids, asks):
        bq, aq = _dec(bid.get("quantity")) or 0, _dec(ask.get("quantity")) or 0
        lines.append(
            "<tr>"
            f"<td class='q'>{_qty_text(bq)}<i class='bar b' style='width:{int(bq / biggest * 100)}%'></i></td>"
            f"<td style='color:{_color(bid.get('price'), row)}'>{_price_text(bid.get('price'))}</td>"
            f"<td style='color:{_color(ask.get('price'), row)}'>{_price_text(ask.get('price'))}</td>"
            f"<td class='q'>{_qty_text(aq)}<i class='bar a' style='width:{int(aq / biggest * 100)}%'></i></td>"
            "</tr>"
        )
    st.markdown(
        "<table class='sd-depth'><thead><tr><th>KL mua</th><th>Giá mua</th><th>Giá bán</th><th>KL bán</th></tr></thead>"
        f"<tbody>{''.join(lines)}</tbody></table>",
        unsafe_allow_html=True,
    )
    st.caption("Ba bước giá quan sát tại mốc mô phỏng; không đại diện toàn bộ sổ lệnh thực.")


def _trades(client: BackendClient, row: dict[str, Any]) -> None:
    day = _market_day()
    if day is None:
        return
    opened = datetime(day.year, day.month, day.day, 2, 0, tzinfo=UTC)
    market = st.session_state.get("frontend_market_sessions") or {}
    end = market.get("as_of") or (opened + timedelta(hours=7)).isoformat()
    try:
        end_at = datetime.fromisoformat(str(end).replace("Z", "+00:00"))
    except ValueError:
        end_at = opened + timedelta(hours=7)
    start_at = max(opened, end_at - timedelta(minutes=10))
    result = client.get(f"/market/history/{row['symbol']}", params={
        "period_start": start_at.isoformat(), "period_end": (end_at + timedelta(seconds=1)).isoformat(), "limit": 500, "offset": 0,
    })
    points = result.data.get("points", []) if result.ok and isinstance(result.data, dict) else []
    if not points:
        st.markdown("<div class='mw-empty'>Chưa có lệnh khớp trong 10 phút gần nhất.</div>", unsafe_allow_html=True)
        return
    ref = _dec(row.get("reference_price"))
    lines = []
    for point in reversed(points[-40:]):
        price = _dec(point.get("last_price"))
        diff = price - ref if price is not None and ref else None
        tone = _color(point.get("last_price"), row)
        stamp = pd.to_datetime(point["observed_at"]).tz_convert("Asia/Ho_Chi_Minh").strftime("%H:%M:%S")
        lines.append(f"<tr><td>{stamp}</td><td>{_qty_text(point.get('last_quantity'))}</td>"
                     f"<td style='color:{tone}'>{_price_text(price)}</td><td style='color:{tone}'>{_signed(diff)}</td></tr>")
    st.markdown("<table class='sd-trades'><thead><tr><th>Thời gian</th><th>KL</th><th>Giá</th><th>+/-</th></tr></thead>"
                f"<tbody>{''.join(lines)}</tbody></table>", unsafe_allow_html=True)


# ---------------------------------------------------------------- order form

def _tick(price: int) -> int:
    return 10 if price < 10_000 else 50 if price < 50_000 else 100


def _order_form(client: BackendClient, row: dict[str, Any], eligibility: dict[str, Any]) -> None:
    symbol = row["symbol"]
    session_id, account_id = eligibility["session"]
    st.markdown(
        f"<div class='sd-head'><span class='sd-sym'>{escape(symbol)}</span><span class='sd-ex'>Đặt lệnh mô phỏng</span></div>",
        unsafe_allow_html=True,
    )
    side = st.segmented_control("Chiều lệnh", ["MUA", "BÁN"], default="MUA", key="order_side",
                                label_visibility="collapsed") or "MUA"
    is_buy = side == "MUA"
    bids, asks = _levels(row, "bids"), _levels(row, "asks")
    suggested = _dec((asks[0] if is_buy else bids[0]).get("price")) or _dec(row.get("last_price")) or _dec(row.get("reference_price")) or Decimal(1000)
    power = client.get(f"/portfolio/sessions/{session_id}/accounts/{account_id}/buying-power", params={"symbol": symbol})
    power_data = power.data if power.ok and isinstance(power.data, dict) else {}
    cash = (power_data.get("buying_power") or {}).get("total_vnd")
    sellable = power_data.get("available_securities_quantity")
    info = [
        ("Trần", row.get("ceiling"), CEIL), ("Sàn", row.get("floor"), FLOOR), ("TC", row.get("reference_price"), REF),
        ("Giá mua tốt nhất", bids[0].get("price"), UP), ("Giá bán tốt nhất", asks[0].get("price"), DOWN),
    ]
    st.markdown("<div class='sd-stats'>" + "".join(
        f"<div><span>{label}</span><b style='color:{tone}'>{_price_text(value) or '—'}</b></div>" for label, value, tone in info
    ) + f"<div><span>{'Sức mua' if is_buy else 'KL có thể bán'}</span><b>"
        f"{format_vi_integer(cash, suffix=' VND') if is_buy else format_vi_integer(sellable)}</b></div></div>",
        unsafe_allow_html=True)
    nonce = st.session_state.setdefault("order_nonce", str(uuid4()))
    # Order types the current session accepts (backend rules): ATO 09:00–09:15, continuous LO/MTL, ATC 14:30–14:45.
    allowed_types = [item for item in eligibility.get("order_types") or ["LIMIT"] if item in ORDER_TYPE_LABELS] or ["LIMIT"]
    order_type = st.segmented_control(
        "Loại lệnh", allowed_types, default=allowed_types[0], key=f"order_type_{symbol}",
        format_func=lambda item: ORDER_TYPE_LABELS[item],
    ) or allowed_types[0]
    priceless = order_type != "LIMIT"
    price_col, qty_col = st.columns(2)
    price = None
    if not priceless:
        price = price_col.number_input("Giá (VND)", min_value=10, value=int(suggested), step=_tick(int(suggested)),
                                       key=f"order_price_{symbol}_{side}")
    else:
        price_col.markdown(f"<div class='sd-total'>Giá <b>{ORDER_TYPE_LABELS[order_type]}</b>"
                           "<span>Không nhập giá</span></div>", unsafe_allow_html=True)
    quantity = qty_col.number_input("Khối lượng (cổ phiếu)", min_value=100, value=100, step=100, key=f"order_qty_{symbol}")
    if not priceless:
        value = int(price) * int(quantity)
        st.markdown(f"<div class='sd-total'>Giá trị lệnh <b>{format_vi_integer(value, suffix=' VND')}</b>"
                    "<span>Phí 0 · Thuế 0 · Thanh toán T+2</span></div>", unsafe_allow_html=True)
    elif is_buy:
        ceiling = _dec(row.get("ceiling"))
        reserve = int(ceiling) * int(quantity) if ceiling else None
        st.markdown(f"<div class='sd-total'>Tiền giữ chỗ theo giá trần <b>{format_vi_integer(reserve, suffix=' VND') if reserve else '—'}</b>"
                    "<span>Thanh toán theo giá khớp thực tế; phần dư được giải phóng · Phí 0 · Thuế 0 · T+2</span></div>",
                    unsafe_allow_html=True)
    else:
        st.markdown("<div class='sd-total'>Giữ chỗ chứng khoán theo khối lượng đặt"
                    "<span>Phí 0 · Thuế 0 · Thanh toán T+2</span></div>", unsafe_allow_html=True)
    if order_type in {"ATO", "ATC"}:
        st.caption(f"Lệnh {order_type} được giữ chỗ ngay và chỉ khớp khi kết thúc phiên định kỳ, tại giá khớp định kỳ thực tế; "
                   "phần chưa khớp tự hủy. Không sửa/hủy được trong phiên ATO/ATC.")
    elif order_type == "MTL":
        st.caption("MTL khớp ngay từ giá đối ứng tốt nhất; không có đối ứng thì hủy. Phần còn lại chuyển thành LO tại "
                   "giá khớp cuối ± 1 bước giá (không vượt trần/sàn).")
    if eligibility.get("hint"):
        st.info(eligibility["hint"])
    back, submit = st.columns([1, 1.6])
    if back.button("Quay lại chi tiết", use_container_width=True, key="order_back"):
        st.session_state["stock_dialog_mode"] = "detail"
        st.session_state.pop("order_result", None)
        st.rerun(scope="fragment")
    if submit.button(f"Xác nhận {'MUA' if is_buy else 'BÁN'}", type="primary", use_container_width=True, key="order_submit"):
        if int(quantity) % 100:
            st.session_state["order_result"] = ApiResponse(False, 422, message="Khối lượng phải là bội số của lô 100 cổ phiếu.")
        else:
            result = client.post("/trading/orders", json_body={
                "account_id": account_id, "symbol": symbol, "side": "BUY" if is_buy else "SELL", "order_type": order_type,
                "quantity": int(quantity), "limit_price": int(price) if price is not None else None, "idempotency_key": nonce,
            })
            st.session_state["order_result"] = result
            st.session_state["order_nonce"] = str(uuid4())
    result = st.session_state.get("order_result")
    if isinstance(result, ApiResponse):
        if result.ok and isinstance(result.data, dict):
            data = result.data
            status = {"PENDING": "Đang chờ khớp", "PARTIALLY_FILLED": "Khớp một phần", "FILLED": "Đã khớp",
                      "REJECTED": "Bị từ chối"}.get(str(data.get("status")), str(data.get("status")))
            price_text = (format_vi_integer(data.get("limit_price")) if data.get("limit_price") is not None
                          else ORDER_TYPE_LABELS.get(str(data.get("order_type")), str(data.get("order_type"))))
            st.success(f"Đã gửi lệnh {side} {format_vi_integer(data.get('quantity'))} {symbol} giá "
                       f"{price_text} · {status}. Xem trạng thái ở mục Sổ lệnh bên dưới bảng giá.")
        else:
            detail = result.data.get("detail") if isinstance(result.data, dict) else None
            reason = detail.get("reason") if isinstance(detail, dict) else detail or result.message
            st.error(explain(reason))
