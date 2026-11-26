"""Market Watch UI. All displayed records are read from FastAPI endpoints."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from html import escape
from typing import Any
from time import monotonic

import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots
import streamlit as st

from trading_simulator.app.frontend_common import (
    ApiResponse,
    BackendClient,
    business_today,
    date_period_params,
    format_vi_decimal,
    format_vi_integer,
    frontend_settings,
    icon,
    render_api_response_error,
    render_page_intro,
    render_ssi_observations,
    render_unavailable,
    render_exchange_rules,
    vi_timestamp,
)

# Index codes not verified by the existing application contract remain blocked.
_INDEXES = (
    ("VN-Index", "VN-INDEX"),
    ("VN30", "VN30"),
    ("HNX-Index", "HNX-INDEX"),
    ("UPCoM-Index", "UPCOM-INDEX"),
)
# The overview row mirrors the design: three headline indexes and a session card.
_HEADLINE_INDEXES = (
    ("VN-Index", "VN-INDEX"),
    ("HNX-Index", "HNX-INDEX"),
    ("UPCoM-Index", "UPCOM-INDEX"),
)
_EXCHANGES = ("Tất cả", "HOSE", "HNX", "UPCOM")
_EXCHANGE_LABELS = {"Tất cả": "Tất cả", "HOSE": "HOSE", "HNX": "HNX", "UPCOM": "UPCoM"}
# Chart ranges -> (SSI time frame, calendar days requested, keep only last trading day)
_CHART_RANGES = {
    "1D": ("5m", 5, True),
    "1W": ("30m", 7, False),
    "1M": ("1d", 31, False),
    "3M": ("1d", 92, False),
    "6M": ("1d", 183, False),
    "1Y": ("1d", 366, False),
}
_UP, _DOWN, _REF, _CEIL, _FLOOR = "#2FA97A", "#E5484D", "#D99A06", "#C026D3", "#0F2A3A"


def render() -> None:
    client: BackendClient = st.session_state["_frontend_api_client"]
    render_page_intro(
        "Market Watch",
        "Theo dõi thị trường và biến động giá trong phiên giao dịch mô phỏng.",
    )
    index_slots = _render_indexes(client)
    if frontend_settings().market_data_source.upper() == "SSI":
        left, right = st.columns([1.62, 1], gap="medium")
        with left:
            rows = _render_ssi_local_quotes(client)
        with right:
            with st.container(key="card_mw_detail"):
                _render_symbol_detail(client, rows)
        st.write("")
        sector_col, promo_col = st.columns([1.62, 1], gap="medium")
        with sector_col:
            with st.container(key="card_mw_sector"):
                _render_sector_moves(rows)
        with promo_col:
            _render_learning_promo()
        st.write("")
        with st.container(key="card_mw_tools"):
            st.markdown(
                f"<div class='mw-card-title'>{icon('analytics')}Công cụ tra cứu nâng cao</div>",
                unsafe_allow_html=True,
            )
            tabs = st.tabs([
                "Chỉ số theo ngày", "Security Catalog", "Phiên & trạng thái",
                "Danh sách chỉ số", "Tổng hợp giá", "Quy tắc sàn",
            ])
            with tabs[0]:
                _render_index_history(client)
            with tabs[1]:
                _render_ssi_catalog(client)
            with tabs[2]:
                _render_market_sessions(client)
            with tabs[3]:
                _render_index_list(client)
            with tabs[4]:
                _render_ssi_securities_summary(client)
            with tabs[5]:
                render_exchange_rules(
                    client, key="market_rules",
                    symbol=st.session_state.get("ssi_latest_quote_loaded_symbol") or "",
                )
    else:
        _render_market_sessions(client)
        _render_quote_search(client)
        _render_security_catalog(client)
        _render_price_history(client)
        with st.expander("Tra cứu chỉ số theo ngày", expanded=False):
            _render_index_history(client)
    _sync_current_indexes(client, index_slots)


# ---------------------------------------------------------------- helpers

def _to_decimal(value: object) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def _signed(value: object, *, suffix: str = "") -> str:
    number = _to_decimal(value)
    if number is None:
        return "—"
    text = format_vi_decimal(abs(number).quantize(Decimal("0.01")), suffix=suffix)
    return ("+" if number > 0 else "−" if number < 0 else "") + text


def _direction(value: object) -> str:
    number = _to_decimal(value)
    if number is None or number == 0:
        return "flat"
    return "up" if number > 0 else "down"


def _price_color(row: dict[str, Any]) -> str:
    """Colour only; compares API values without deriving new prices."""
    last = _to_decimal(row.get("last_price"))
    if last is None:
        return "#6B7C85"
    ceiling, floor = _to_decimal(row.get("ceiling")), _to_decimal(row.get("floor"))
    reference = _to_decimal(row.get("reference_price"))
    if ceiling is not None and last >= ceiling:
        return _CEIL
    if floor is not None and last <= floor:
        return "#0EA5E9"
    if reference is not None:
        return _UP if last > reference else _DOWN if last < reference else _REF
    direction = _direction(row.get("change_percent"))
    return {"up": _UP, "down": _DOWN}.get(direction, _REF)


def _sparkline(values: list[Decimal], color: str) -> str:
    if len(values) < 2:
        return ""
    low, high = min(values), max(values)
    span = (high - low) or Decimal(1)
    width, height = 300, 56
    points = [
        (round(i * width / (len(values) - 1), 1), round(float(height - 6 - (v - low) / span * (height - 16)), 1))
        for i, v in enumerate(values)
    ]
    line = " ".join(f"{x},{y}" for x, y in points)
    area = f"M0,{height} L" + " L".join(f"{x},{y}" for x, y in points) + f" L{width},{height} Z"
    gid = f"g{abs(hash((color, line))) % 10**8}"
    return (
        f"<svg class='spark' viewBox='0 0 {width} {height}' preserveAspectRatio='none'>"
        f"<defs><linearGradient id='{gid}' x1='0' y1='0' x2='0' y2='1'>"
        f"<stop offset='0%' stop-color='{color}' stop-opacity='.28'/>"
        f"<stop offset='100%' stop-color='{color}' stop-opacity='0'/></linearGradient></defs>"
        f"<path d='{area}' fill='url(#{gid})'/>"
        f"<polyline points='{line}' fill='none' stroke='{color}' stroke-width='2' vector-effect='non-scaling-stroke'/></svg>"
    )


# ---------------------------------------------------------------- indexes

def _index_day(data: dict[str, Any]) -> date | None:
    value = data.get("trading_date")
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value.replace("/", "-"))
    except ValueError:
        return None


def _valid_index(result: object, code: str) -> bool:
    if not isinstance(result, ApiResponse) or not result.ok or not isinstance(result.data, dict):
        return False
    data = result.data
    if data.get("source") != frontend_settings().market_data_source.upper():
        return False
    if data.get("index_code") != code or data.get("data_status") == "UNAVAILABLE":
        return False
    try:
        value = Decimal(str(data.get("value")))
        return value.is_finite() and value > 0 and _index_day(data) is not None
    except InvalidOperation:
        return False


def _index_trend(client: BackendClient | None, code: str) -> list[Decimal]:
    """Daily closes for the sparkline; one bounded read per index per business day."""
    cache = st.session_state.setdefault("market_index_trend_cache", {})
    signature = (code, business_today())
    if signature in cache or client is None or frontend_settings().market_data_source.upper() != "SSI":
        return cache.get(signature, [])
    result = client.get(
        "/market/ssi/securities-summary",
        params={
            "index": code,
            "period_start": (business_today() - timedelta(days=45)).isoformat(),
            "period_end": business_today().isoformat(),
            "page_index": 1,
            "page_size": 100,
        },
    )
    closes: list[Decimal] = []
    if result.ok and isinstance(result.data, dict) and result.data.get("data_status") == "AVAILABLE":
        rows = [row for row in (result.data.get("data") or []) if isinstance(row, dict)]
        rows.sort(key=lambda row: _summary_day(row.get("tradingDate")) or date.min)
        closes = [value for value in (_to_decimal(row.get("close")) for row in rows) if value is not None]
    cache[signature] = closes
    return closes


def _summary_day(value: object) -> date | None:
    """SSI summaries use dd/mm/yyyy; ISO dates are accepted too."""
    text = str(value or "").strip()
    for pattern in ("%d/%m/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(text[:10], pattern).date()
        except ValueError:
            continue
    return None


def _render_index_card(
    label: str, result: object, code: str, *, historical: bool = False, client: BackendClient | None = None
) -> None:
    if not _valid_index(result, code):
        st.markdown(
            f"<div class='mw-index'><div class='mw-index-name'>{label}</div>"
            "<div class='mw-index-value' style='color:#A5B3BA'>—</div>"
            "<div class='mw-index-meta'>Chưa có dữ liệu.</div></div>",
            unsafe_allow_html=True,
        )
        return
    data = result.data
    direction = _direction(data.get("change_points") if data.get("change_points") is not None else data.get("change_percent"))
    color = {"up": _UP, "down": _DOWN}.get(direction, _REF)
    arrow = {"up": "▲", "down": "▼"}.get(direction, "■")
    change = (
        f"{arrow} {_signed(data.get('change_points'))} ({_signed(data.get('change_percent'), suffix='%')})"
    )
    actual_day = _index_day(data)
    meta = f"Phiên {actual_day.strftime('%d/%m/%Y')} · {escape(str(data['source']))}"
    if not historical and (actual_day < business_today() or data.get("data_basis") == "LAST_AVAILABLE"):
        meta += " · Phiên gần nhất"
    spark = "" if historical else _sparkline(_index_trend(client, code), color)
    title = f"Cập nhật {vi_timestamp(data['cache_updated_at'])}" if data.get("cache_updated_at") else ""
    st.markdown(
        f"<div class='mw-index {direction}' title='{escape(title)}'>"
        f"<div class='mw-index-name'>{label}</div>"
        f"<div class='mw-index-row'><div class='mw-index-value' style='color:{color}'>"
        f"{format_vi_decimal(_to_decimal(data.get('value')).quantize(Decimal('0.01')))}</div>"
        f"<div class='mw-index-change' style='color:{color}'>{change}</div></div>"
        f"{spark if spark else f'<div class=mw-index-meta>{meta}</div>'}</div>",
        unsafe_allow_html=True,
    )


def _market_session_card(client: BackendClient) -> None:
    if "market_sessions_result" not in st.session_state:
        st.session_state["market_sessions_result"] = client.get("/market/sessions")
        st.session_state["market_sessions_fetched_at"] = datetime.now(UTC).isoformat()
    result = st.session_state.get("market_sessions_result")
    sessions = []
    if isinstance(result, ApiResponse) and result.ok and isinstance(result.data, dict):
        sessions = [row for row in result.data.get("sessions") or [] if isinstance(row, dict)]
    open_states = {"CONTINUOUS", "OPEN", "AUCTION"}
    is_open = any(row.get("state") in open_states for row in sessions)
    boards = [str(row.get("exchange")) for row in sessions if row.get("exchange")]
    boards_text = " | ".join(_EXCHANGE_LABELS.get(board, board) for board in boards) or "HOSE | HNX | UPCoM"
    if is_open:
        title = "Phiên giao dịch đang mở"
    elif sessions:
        title = "Ngoài phiên giao dịch"
    else:
        title = "Chưa có trạng thái phiên"
    window = _session_window(client)
    st.markdown(
        f"<div class='mw-session'><div class='mw-session-title'><span class='mw-dot {'' if is_open else 'off'}'></span>{title}</div>"
        f"<div class='mw-session-boards'>{escape(boards_text)}</div>"
        f"<div class='mw-session-time'>{escape(window)}</div></div>",
        unsafe_allow_html=True,
    )


def _session_window(client: BackendClient) -> str:
    """Configured trading window from /market/rules (HOSE), cached per business day."""
    signature = business_today()
    if st.session_state.get("mw_session_window_day") != signature:
        result = client.get("/market/rules", params={"exchange": "HOSE"})
        text = "Lịch phiên chưa xác nhận"
        if result.ok and isinstance(result.data, dict):
            windows = (((result.data.get("rules") or {}).get("SESSION") or {}).get("value") or {}).get("windows") or []
            starts = sorted(str(row.get("start")) for row in windows if isinstance(row, dict) and row.get("start"))
            ends = sorted(str(row.get("end")) for row in windows if isinstance(row, dict) and row.get("end"))
            if starts and ends:
                text = f"{starts[0][:5]} – {ends[-1][:5]}"
        st.session_state["mw_session_window"] = text
        st.session_state["mw_session_window_day"] = signature
    return st.session_state.get("mw_session_window", "")


def _render_indexes(client: BackendClient) -> list:
    source = frontend_settings().market_data_source.upper()
    cache = st.session_state.setdefault("market_current_index_cache", {}).get(source, {})
    slots = []
    columns = st.columns([1, 1, 1, 0.86], gap="medium")
    for column, (label, code) in zip(columns, _HEADLINE_INDEXES, strict=False):
        with column:
            slot = st.empty()
            with slot.container():
                _render_index_card(label, cache.get(code), code, client=client)
            slots.append(slot)
    with columns[-1]:
        _market_session_card(client)
    st.write("")
    return slots


def _render_index_history(client: BackendClient) -> None:
    source = frontend_settings().market_data_source.upper()
    with st.form("market_index_history_form"):
        selected_day = st.date_input("Ngày giao dịch", value=business_today() - timedelta(days=1), max_value=business_today(), key="market_index_history_day")
        submitted = st.form_submit_button("Xem lịch sử")
    if submitted:
        results = {}
        for label, code in _INDEXES:
            result = client.get(f"/market/index/{code}", params={"trading_date": selected_day.isoformat()})
            if _valid_index(result, code) and _index_day(result.data) == selected_day:
                results[code] = result
        st.session_state["market_index_history_results"] = (source, selected_day, results)
    historical = st.session_state.get("market_index_history_results")
    if historical and historical[:2] == (source, selected_day):
        for column, (label, code) in zip(st.columns(len(_INDEXES)), _INDEXES, strict=True):
            with column:
                if code in historical[2]:
                    _render_index_card(label, historical[2][code], code, historical=True)
                else:
                    st.markdown(f"**{label}**")
                    st.info(f"Chưa có dữ liệu cho ngày {selected_day.strftime('%d/%m/%Y')}.")
    elif historical:
        st.caption("Chọn Xem lịch sử để áp dụng ngày đã chọn.")


def _render_index_list(client: BackendClient) -> None:
    if st.button("Làm mới danh sách chỉ số", key="market_index_list_load") or "market_index_list_result" not in st.session_state:
        st.session_state["market_index_list_result"] = client.get("/market/ssi/index-list")
    index_list = st.session_state.get("market_index_list_result")
    if isinstance(index_list, ApiResponse) and index_list.ok and isinstance(index_list.data, dict):
        st.dataframe(pd.DataFrame([
            {"Mã": row.get("index"), "Tên chỉ số": row.get("index_name"), "Sàn": row.get("board")}
            for row in index_list.data.get("items", []) if isinstance(row, dict)
        ]), hide_index=True, use_container_width=True)
    else:
        st.caption("Chưa tải được danh sách chỉ số.")


def _sync_current_indexes(client: BackendClient, slots: list) -> None:
    """Refresh once per source/day after the page has rendered its retained data.

    O(3) requests and bounded session memory. Historical requests use separate
    state. Empty responses, errors and older trading dates never replace valid cards.
    """
    source = frontend_settings().market_data_source.upper()
    today = business_today()
    signature = (source, today)
    last_read = st.session_state.get("market_current_index_read_at")
    if st.session_state.get("market_current_index_attempt") == signature and last_read is not None and monotonic() - last_read < 60:
        return
    st.session_state["market_current_index_attempt"] = signature
    st.session_state["market_current_index_read_at"] = monotonic()
    cache = st.session_state.setdefault("market_current_index_cache", {}).setdefault(source, {})
    for slot, (label, code) in zip(slots, _HEADLINE_INDEXES, strict=True):
        result = client.get(f"/market/index/{code}")
        if _valid_index(result, code):
            current = cache.get(code)
            incoming_day = _index_day(result.data)
            current_day = _index_day(current.data) if _valid_index(current, code) else None
            if incoming_day <= today and (current_day is None or incoming_day >= current_day):
                cache[code] = result
        with slot.container():
            _render_index_card(label, cache.get(code), code, client=client)


def _render_market_sessions(client: BackendClient) -> None:
    st.markdown("#### Phiên giao dịch và trạng thái mã")
    refresh = st.button("Làm mới trạng thái thị trường", key="market_load_sessions")
    if "market_sessions_result" not in st.session_state or refresh:
        st.session_state["market_sessions_result"] = client.get("/market/sessions")
        st.session_state["market_sessions_fetched_at"] = datetime.now(UTC).isoformat()
    result = st.session_state.get("market_sessions_result")
    if not isinstance(result, ApiResponse):
        render_unavailable("Trạng thái phiên chỉ được hiển thị sau khi API có quan sát.")
    elif not result.ok:
        render_api_response_error(result, title="Market Session unavailable")
    elif isinstance(result.data, dict):
        sessions = result.data.get("sessions") or []
        for observation in result.data.get("display_observations", []):
            if isinstance(observation, dict):
                flag = observation.get("flag_raw") or observation.get("status_raw")
                label = {"ATO": "Phiên mở cửa", "LO": "Phiên lệnh giới hạn", "ATC": "Phiên đóng cửa"}.get(flag)
                if label:
                    st.caption(f"{observation.get('board') or 'Thị trường'} · {label} · Cập nhật {vi_timestamp(observation.get('received_at_utc'))}")
        rows = [
            {
                "Sàn": row.get("exchange"),
                "Phiên theo lịch": {"CONTINUOUS": "Khớp lệnh liên tục", "ATO": "Mở cửa", "ATC": "Đóng cửa", "PLO": "Sau giờ", "OUTSIDE_CONFIGURED_WINDOW": "Ngoài khung giờ dự kiến"}.get(row.get("scheduled_state"), "Chưa có dữ liệu"),
                "Trạng thái thị trường": {"CONTINUOUS": "Khớp lệnh liên tục", "CLOSED": "Đã đóng cửa", "OPEN": "Đang mở", "AUCTION": "Phiên đấu giá", "HALTED": "Tạm dừng"}.get(row.get("state"), "Chưa xác nhận"),
                "Thời điểm": vi_timestamp(row.get("observed_at")),
            }
            for row in sessions
            if isinstance(row, dict)
        ]
        if rows:
            st.dataframe(pd.DataFrame(rows), hide_index=True, use_container_width=True)
            st.caption(
                "Trạng thái quan sát được tách khỏi phiên dự kiến; dữ liệu thiếu không được suy ra từ giờ hệ thống. "
                f"Cập nhật {vi_timestamp(st.session_state.get('market_sessions_fetched_at'))}."
            )
        else:
            render_unavailable(str(result.data.get("reason") or "NO_MARKET_STATUS_OBSERVATION"))


def _render_ssi_connection_status(client: BackendClient) -> None:
    refresh = st.button("Làm mới trạng thái kết nối SSI", key="ssi_connection_status_refresh")
    if "ssi_connection_status" not in st.session_state or refresh:
        st.session_state["ssi_connection_status"] = client.get("/market/ssi/status")
        st.session_state["ssi_connection_status_fetched_at"] = datetime.now(UTC).isoformat()
    result = st.session_state.get("ssi_connection_status")
    if not isinstance(result, ApiResponse) or not result.ok or not isinstance(result.data, dict):
        render_api_response_error(result, title="SSI Market Data status")
        return
    data = result.data
    st.markdown("#### SSI Market Data Connection")
    first, second, third = st.columns(3)
    first.metric("Nguồn", str(data.get("source") or "SSI"))
    second.metric("WebSocket", str(data.get("websocket_status") or "UNAVAILABLE"))
    third.metric("REST", str(data.get("rest_status") or "UNAVAILABLE"))
    st.caption(
        f"WebSocket: {data.get('websocket_reason') or 'OK'} · "
        f"REST: {data.get('rest_reason') or 'OK'} · "
        f"cập nhật trạng thái {vi_timestamp(data.get('websocket_updated_at') or data.get('updated_at'))}. "
        "Làm mới thủ công; không dùng FAKE làm dự phòng."
    )
    st.warning(
        f"Matching {data.get('matching_status', 'BLOCKED')} · "
        f"Conditional Orders {data.get('conditional_orders_status', 'BLOCKED')} · "
        f"EOD {data.get('eod_status', 'BLOCKED')} · "
        f"Force Sell {data.get('force_sell_execution_status', 'DISABLED')} · "
        f"Auction {data.get('auction_status', 'DISABLED')}."
    )
    st.markdown("##### Quan sát WebSocket · chỉ hiển thị")
    st.caption(
        "Timestamp SSI được giữ nguyên; received_at_utc là giờ nhận tại backend. "
        "Freshness và Market Flag không được suy diễn. Dữ liệu này không đi vào pipeline giao dịch."
    )
    observed = data.get("observed_events")
    if not isinstance(observed, list) or not observed:
        render_unavailable("Chưa có WebSocket event quan sát được · Market Flag: UNKNOWN.")
        return
    rows = []
    for event in observed:
        if not isinstance(event, dict):
            continue
        fields = event.get("fields")
        raw_fields = event.get("raw_fields")
        display_fields = fields if isinstance(fields, dict) else raw_fields
        if event.get("event_type") == "MARKET_FLAG":
            display_fields = {"flag_raw": event.get("flag_raw")}
        rows.append(
            {
                "Loại": event.get("event_type"),
                "Mã/Sàn": event.get("symbol") or event.get("board"),
                "Timestamp SSI (raw)": event.get("timestamp_raw"),
                "Backend nhận (UTC)": event.get("received_at_utc"),
                "Dữ liệu quan sát": str(display_fields),
                "Freshness": event.get("freshness_status"),
            }
        )
    if rows:
        st.dataframe(pd.DataFrame(rows), hide_index=True, use_container_width=True)
    if data.get("market_flag_status") != "UNKNOWN":
        st.caption(f"Market Flag: {data.get('market_flag_status')}")


# ---------------------------------------------------------------- price board

def _watchlist() -> list[str]:
    return st.session_state.setdefault("mw_watchlist", [])


def _render_ssi_local_quotes(client: BackendClient) -> list[dict[str, Any]]:
    pills_col, search_col, filter_col, watch_col = st.columns([1.95, 1.85, 0.34, 1.3], gap="small", vertical_alignment="center")
    with pills_col:
        exchange = st.segmented_control(
            "Sàn", _EXCHANGES, format_func=lambda value: _EXCHANGE_LABELS[value],
            default="Tất cả", key="market_price_exchange", label_visibility="collapsed",
        ) or "Tất cả"
    with search_col:
        symbols = st.text_input(
            "Tìm mã chứng khoán", placeholder="🔍  Tìm mã chứng khoán… (VD: SSI, FPT)",
            key="market_price_symbols", label_visibility="collapsed",
        ).strip().upper().replace(" ", "")
    with filter_col:
        with st.popover("", icon=":material/tune:", use_container_width=True, help="Bộ lọc"):
            sector = st.text_input("Mã ngành ICB", key="market_price_sector").strip()
            refresh = st.button("Làm mới bảng giá", key="market_price_refresh", use_container_width=True)
    with watch_col:
        watch_only = bool(st.session_state.get("mw_watch_only"))
        if st.button(
            "Danh mục theo dõi", icon=":material/star:" if watch_only else ":material/star_outline:",
            key="mw_watch_only_button", use_container_width=True,
            type="primary" if watch_only else "secondary",
            help="Chỉ hiển thị các mã đã gắn sao",
        ):
            watch_only = not watch_only
            st.session_state["mw_watch_only"] = watch_only
    signature = (exchange, symbols, sector)
    if refresh or st.session_state.get("ssi_local_quotes_signature") != signature:
        st.session_state["ssi_local_quotes_signature"] = signature
        st.session_state["ssi_local_quotes_offset"] = 0
        params = {"limit": 100, "offset": 0}
        if exchange != "Tất cả":
            params["exchange"] = exchange
        if symbols:
            params["symbols"] = symbols
        if sector:
            params["sector_code"] = sector
        st.session_state["ssi_local_quotes_result"] = client.get("/market/quotes", params=params)
        st.session_state["ssi_local_quotes_params"] = params
        st.session_state["ssi_local_quotes_fetched_at"] = datetime.now(UTC).isoformat()

    with st.container(key="card_mw_quotes"):
        result = st.session_state.get("ssi_local_quotes_result")
        if not isinstance(result, ApiResponse) or not result.ok:
            render_api_response_error(result, title="Bảng giá")
            return []
        if not isinstance(result.data, list) or not result.data:
            render_unavailable("NO_LOCAL_MARKET_DATA_FOR_SSI_SOURCE")
            if int(st.session_state.get("ssi_local_quotes_offset", 0)) > 0 and st.button("Về trang bảng giá trước"):
                _load_local_quote_page(client, max(0, int(st.session_state["ssi_local_quotes_offset"]) - 100))
                st.rerun()
            return []
        rows = [row for row in result.data if isinstance(row, dict) and row.get("symbol")]
        watchlist = _watchlist()
        visible = [row for row in rows if row["symbol"] in watchlist] if watch_only else rows
        if not visible:
            st.markdown("<div class='mw-empty'>Danh mục theo dõi chưa có mã nào trong trang này. Gắn sao một mã ở khung chi tiết bên phải.</div>", unsafe_allow_html=True)
            return rows
        _render_price_table(visible, watchlist)
        offset = int(st.session_state.get("ssi_local_quotes_offset", 0))
        info, previous, following = st.columns([6, 0.55, 0.55], vertical_alignment="center")
        info.caption(
            f"{len(rows)} mã · cập nhật {vi_timestamp(st.session_state.get('ssi_local_quotes_fetched_at'))} · dữ liệu đã lưu gần nhất."
        )
        previous_clicked = previous.button("", icon=":material/chevron_left:", key="mw_quotes_prev", disabled=offset == 0, use_container_width=True)
        following_clicked = following.button("", icon=":material/chevron_right:", key="mw_quotes_next", disabled=len(rows) < 100, use_container_width=True)
        if previous_clicked or following_clicked:
            _load_local_quote_page(client, max(0, offset - 100) if previous_clicked else offset + 100)
            st.rerun()
    return rows


def _load_local_quote_page(client: BackendClient, offset: int) -> None:
    params = dict(st.session_state.get("ssi_local_quotes_params") or {"limit": 100})
    params["offset"] = offset
    st.session_state["ssi_local_quotes_offset"] = offset
    st.session_state["ssi_local_quotes_result"] = client.get("/market/quotes", params=params)


def _render_price_table(rows: list[dict[str, Any]], watchlist: list[str]) -> None:
    frame = pd.DataFrame(
        [
            {
                "★": "★" if row["symbol"] in watchlist else "☆",
                "Mã": row.get("symbol"),
                "Sàn": _EXCHANGE_LABELS.get(str(row.get("exchange") or row.get("board") or ""), row.get("exchange") or row.get("board") or "—"),
                "Giá TC": _to_decimal(row.get("reference_price")),
                "Trần": _to_decimal(row.get("ceiling")),
                "Giá sàn": _to_decimal(row.get("floor")),
                "Giá hiện tại": _to_decimal(row.get("last_price")),
                "+/-": _to_decimal(row.get("change")),
                "+/- (%)": _to_decimal(row.get("change_percent")),
                "KL": _to_decimal(row.get("session_volume")),
            }
            for row in rows
        ]
    )
    for column in ("Giá TC", "Trần", "Giá sàn", "Giá hiện tại", "+/-", "+/- (%)", "KL"):
        frame[column] = pd.to_numeric(frame[column], errors="coerce").astype("float64")
    colors = [_price_color(row) for row in rows]

    def paint(data: pd.DataFrame) -> pd.DataFrame:
        styles = pd.DataFrame("", index=data.index, columns=data.columns)
        styles["★"] = ["color:#F5B301" if value == "★" else "color:#B9C5C1" for value in data["★"]]
        styles["Mã"] = "font-weight:700;color:#0F2A3A"
        styles["Giá TC"] = f"color:{_REF}"
        styles["Trần"] = f"color:{_CEIL}"
        for column in ("Giá hiện tại", "+/-", "+/- (%)"):
            styles[column] = [f"color:{color};font-weight:600" for color in colors]
        return styles

    def number(value: object, *, signed: bool = False, suffix: str = "") -> str:
        if value is None or pd.isna(value):
            return "—"
        if signed:
            return _signed(value, suffix=suffix)
        return format_vi_decimal(Decimal(str(value)).quantize(Decimal("0.01")) if suffix else Decimal(str(value)), suffix=suffix)

    styler = frame.style.apply(paint, axis=None).format({
        "Giá TC": number, "Trần": number, "Giá sàn": number, "Giá hiện tại": number,
        "+/-": lambda value: number(value, signed=True),
        "+/- (%)": lambda value: number(value, signed=True, suffix="%"),
        "KL": lambda value: format_vi_integer(None if pd.isna(value) else int(value)),
    })
    event = st.dataframe(
        styler,
        hide_index=True,
        use_container_width=True,
        height=min(44 + 40 * len(rows), 446),
        row_height=40,
        on_select="rerun",
        selection_mode="single-row",
        key="mw_quotes_table",
        column_config={"★": st.column_config.TextColumn("★", width=36), "Mã": st.column_config.TextColumn(width=70)},
    )
    selected = getattr(getattr(event, "selection", None), "rows", None) or []
    if selected and 0 <= selected[0] < len(rows):
        st.session_state["mw_selected_symbol"] = rows[selected[0]]["symbol"]


# ---------------------------------------------------------------- detail panel

def _render_symbol_detail(client: BackendClient, rows: list[dict[str, Any]]) -> None:
    symbols = [row["symbol"] for row in rows]
    symbol = st.session_state.get("mw_selected_symbol")
    if symbol not in symbols:
        symbol = st.session_state.get("ssi_latest_quote_loaded_symbol") if st.session_state.get("ssi_latest_quote_loaded_symbol") in symbols else (symbols[0] if symbols else None)
    if not symbol:
        st.markdown("<div class='mw-card-title'>Chi tiết mã</div><div class='mw-empty'>Chọn một mã trong bảng giá để xem biểu đồ.</div>", unsafe_allow_html=True)
        return
    st.session_state["mw_selected_symbol"] = symbol
    if st.session_state.get("ssi_latest_quote_loaded_symbol") != symbol or "ssi_latest_quote_result" not in st.session_state:
        st.session_state["ssi_latest_quote_result"] = client.get(f"/market/quotes/{symbol}")
        st.session_state["ssi_latest_quote_loaded_symbol"] = symbol
        st.session_state["ssi_latest_quote_fetched_at"] = datetime.now(UTC).isoformat()
    result = st.session_state.get("ssi_latest_quote_result")
    detail = result.data if isinstance(result, ApiResponse) and result.ok and isinstance(result.data, dict) else {}
    row = {**next((item for item in rows if item["symbol"] == symbol), {}), **{k: v for k, v in detail.items() if v is not None}}
    name = row.get("name") or _catalog_name(client, symbol) or ""
    color = _price_color(row)
    direction = _direction(row.get("change_percent") if row.get("change_percent") is not None else row.get("change"))
    arrow = {"up": "▲", "down": "▼"}.get(direction, "")
    change_parts = []
    if row.get("change") is not None:
        change_parts.append(_signed(row.get("change")))
    if row.get("change_percent") is not None:
        change_parts.append(f"({_signed(row.get('change_percent'), suffix='%')})")

    head, link = st.columns([3, 1.3], vertical_alignment="top")
    with head:
        st.markdown(
            f"<div class='mw-sym-head'><span class='mw-sym'>{escape(symbol)}</span>"
            f"<span class='mw-sym-name'>{escape(str(name))}</span></div>"
            f"<div class='mw-sym-price'><span class='big' style='color:{color}'>{format_vi_decimal(row.get('last_price'))}</span>"
            f"<span class='chg' style='color:{color}'>{arrow} {' '.join(change_parts)}</span></div>",
            unsafe_allow_html=True,
        )
    with link:
        if st.button("Xem chi tiết", icon=":material/arrow_forward:", key="mw_open_terminal", use_container_width=True):
            st.switch_page(_terminal_page())
        watchlist = _watchlist()
        starred = symbol in watchlist
        if st.button("Bỏ theo dõi" if starred else "Theo dõi", icon=":material/star:" if starred else ":material/star_outline:", key="mw_toggle_watch", use_container_width=True):
            if starred:
                watchlist.remove(symbol)
            else:
                watchlist.append(symbol)
            st.rerun()

    chart_range = st.segmented_control(
        "Khung thời gian", list(_CHART_RANGES), default="1D", key="mw_chart_range", label_visibility="collapsed",
    ) or "1D"
    _render_candles(client, symbol, chart_range)
    with st.expander("Độ sâu thị trường và thông tin nguồn", expanded=False):
        if detail:
            render_ssi_observations(detail)
            st.caption(f"Dữ liệu phiên gần nhất · Cập nhật {vi_timestamp(detail.get('updated_at'))}")
        else:
            render_api_response_error(result, title="Dữ liệu giá gần nhất")


def _terminal_page():
    for page in st.session_state.get("_frontend_pages", []):
        if getattr(page, "title", None) == "Trading Terminal":
            return page
    raise RuntimeError("Trading Terminal page is not registered")


def _catalog_name(client: BackendClient, symbol: str) -> str | None:
    names = st.session_state.setdefault("mw_symbol_names", {})
    if symbol not in names:
        result = client.get("/market/securities", params={"query": symbol, "limit": 5, "offset": 0})
        items = result.data.get("items") if result.ok and isinstance(result.data, dict) else []
        match = next((item for item in items or [] if isinstance(item, dict) and item.get("symbol") == symbol), {})
        names[symbol] = match.get("name")
    return names.get(symbol)


def _render_candles(client: BackendClient, symbol: str, chart_range: str) -> None:
    time_frame, days, last_day_only = _CHART_RANGES[chart_range]
    signature = (symbol, chart_range, business_today())
    cache = st.session_state.setdefault("mw_chart_cache", {})
    if signature not in cache:
        if len(cache) > 24:
            cache.clear()
        cache[signature] = client.get(
            f"/market/ssi/ohlc/{symbol}",
            params={
                "period_start": (business_today() - timedelta(days=days)).isoformat(),
                "period_end": business_today().isoformat(),
                "time_frame": time_frame,
                "page_index": 1,
                "page_size": 500,
            },
        )
    result = cache[signature]
    if not isinstance(result, ApiResponse) or not result.ok or not isinstance(result.data, dict):
        render_api_response_error(result, title="Biểu đồ giá")
        return
    data = result.data
    points = [row for row in data.get("points") or [] if isinstance(row, dict)]
    if data.get("data_status") != "AVAILABLE" or not points:
        st.markdown("<div class='mw-empty'>Chưa có dữ liệu biểu đồ cho khung thời gian này.</div>", unsafe_allow_html=True)
        return
    try:
        stamps = [str(row.get("time") or row.get("trading_date")) for row in points]
        if last_day_only:
            last_day = str(points[-1].get("trading_date"))
            keep = [i for i, row in enumerate(points) if str(row.get("trading_date")) == last_day]
            points = [points[i] for i in keep]
            stamps = [stamps[i] for i in keep]
        opens = [float(Decimal(row["open"])) for row in points]
        highs = [float(Decimal(row["high"])) for row in points]
        lows = [float(Decimal(row["low"])) for row in points]
        closes = [float(Decimal(row["close"])) for row in points]
        volumes = [float(row.get("volume") or 0) for row in points]
    except (KeyError, InvalidOperation, ValueError, TypeError) as exc:
        render_unavailable(f"SSI_OHLC_VISUALIZATION_INVALID · {type(exc).__name__}")
        return
    bar_colors = ["rgba(47,169,122,.35)" if c >= o else "rgba(229,72,77,.35)" for o, c in zip(opens, closes)]
    figure = make_subplots(rows=2, cols=1, shared_xaxes=True, row_heights=[0.76, 0.24], vertical_spacing=0.02,
                           specs=[[{"secondary_y": False}], [{"secondary_y": False}]])
    positions = list(range(len(points)))
    figure.add_trace(go.Candlestick(
        x=positions, text=stamps, open=opens, high=highs, low=lows, close=closes, name="Giá",
        increasing=dict(line=dict(color=_UP, width=1), fillcolor=_UP),
        decreasing=dict(line=dict(color=_DOWN, width=1), fillcolor=_DOWN),
    ), row=1, col=1)
    figure.add_trace(go.Bar(x=positions, y=volumes, marker_color=bar_colors, name="Khối lượng"), row=2, col=1)
    last = closes[-1]
    figure.add_hline(y=last, line=dict(color=_UP, width=1, dash="dot"), row=1, col=1)
    figure.add_annotation(
        x=1, xref="paper", y=last, yref="y", text=f"&nbsp;{format_vi_decimal(Decimal(str(last)))}&nbsp;&nbsp;", showarrow=False,
        xanchor="left", xshift=0, font=dict(color="white", size=11), bgcolor=_UP if closes[-1] >= opens[0] else _DOWN, borderpad=4,
    )
    figure.update_layout(
        height=250, margin={"l": 0, "r": 8, "t": 8, "b": 0}, showlegend=False, bargap=0.25,
        paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
        font=dict(family="Inter, sans-serif", size=11, color="#41535E"),
        xaxis_rangeslider_visible=False, hovermode="x unified", separators=",.",
    )
    step = max(1, len(points) // 5)
    tick_positions = positions[::step]
    figure.update_xaxes(
        showgrid=False, showline=False, tickangle=0, range=[-0.8, len(points) - 0.2],
        tickvals=tick_positions, ticktext=[stamps[i] for i in tick_positions],
    )
    figure.update_xaxes(showticklabels=False, row=1, col=1)
    figure.update_yaxes(side="right", gridcolor="#EEF3F1", zeroline=False, tickformat=",~f", ticklabelstandoff=8, row=1, col=1)
    figure.update_yaxes(visible=False, row=2, col=1)
    st.plotly_chart(figure, use_container_width=True, config={"displayModeBar": False})
    st.caption(f"Nguồn SSI · khung {data.get('time_frame') or time_frame} · {len(points)} nến")


# ---------------------------------------------------------------- bottom cards

def _render_sector_moves(rows: list[dict[str, Any]]) -> None:
    st.markdown(f"<div class='mw-card-title'>{icon('database')}Diễn biến ngành</div>", unsafe_allow_html=True)
    groups: dict[str, list[Decimal]] = {}
    for row in rows:
        name = row.get("sector_name")
        value = _to_decimal(row.get("change_percent"))
        if name and value is not None:
            groups.setdefault(str(name), []).append(value)
    if not groups:
        st.markdown("<div class='mw-empty'>Chưa có dữ liệu ngành cho các mã trong bảng giá.</div>", unsafe_allow_html=True)
        return
    # Simple display average of API change percentages for symbols on the current page.
    averages = sorted(
        ((name, sum(values) / len(values)) for name, values in groups.items()),
        key=lambda item: item[1], reverse=True,
    )[:5]
    scale = max(abs(value) for _, value in averages) or Decimal(1)
    html = []
    for name, value in averages:
        width = max(4, int(abs(value) / scale * 80))
        negative = value < 0
        html.append(
            f"<div class='mw-sector'><span>{escape(name)}</span>"
            f"<div class='mw-bar {'neg' if negative else ''}'><i style='width:{width}%'></i></div>"
            f"<b class='{'down-text' if negative else 'up-text'}'>{_signed(value, suffix='%')}</b></div>"
        )
    st.markdown("".join(html), unsafe_allow_html=True)
    st.caption("Trung bình % thay đổi của các mã trên trang bảng giá hiện tại.")


_PROMO_SVG = (
    "<svg viewBox='0 0 120 150' aria-hidden='true'>"
    "<rect x='52' y='40' width='12' height='40' rx='3' fill='#7BD3AA'/>"
    "<rect x='70' y='22' width='12' height='58' rx='3' fill='#52C291'/>"
    "<rect x='88' y='4' width='12' height='76' rx='3' fill='#2FA97A'/>"
    "<path d='M30 150 C20 120 40 110 60 112 S100 120 108 150Z' fill='#9AA7A3'/>"
    "<path d='M40 150 C38 132 52 124 66 128 S92 136 96 150Z' fill='#B9C4C0'/>"
    "<path d='M60 118 C60 100 58 92 58 84' stroke='#2E8B57' stroke-width='3' fill='none'/>"
    "<path d='M58 98 C44 96 38 86 40 76 C52 78 58 86 58 98Z' fill='#5FB15E'/>"
    "<path d='M59 90 C70 84 80 86 84 78 C74 72 62 78 59 90Z' fill='#7CCC76'/>"
    "</svg>"
)


def _render_learning_promo() -> None:
    st.markdown(
        f"<div class='mw-promo'>{_PROMO_SVG}<h3>Tiếp tục rèn luyện<br>kỹ năng đầu tư</h3>"
        "<p>Giao dịch, theo dõi danh mục và phân tích hiệu quả trong môi trường an toàn.</p></div>",
        unsafe_allow_html=True,
    )


def _render_quote_search(client: BackendClient) -> None:
    st.markdown("#### Bảng quote")
    if st.button("Làm mới Security Catalog", key="market_catalog_refresh"):
        st.session_state["market_security_catalog"] = client.get(
            "/market/securities", params={"limit": 500, "offset": 0}
        )
    catalog = _load_catalog(client)
    sector_status = "UNAVAILABLE"
    sector_options: list[str] = []
    if isinstance(catalog, ApiResponse) and catalog.ok and isinstance(catalog.data, dict):
        sector_status = str(catalog.data.get("sector_metadata_status", "UNAVAILABLE"))
        items = catalog.data.get("items") or []
        sector_options = sorted(
            {
                str(item.get("sector_code"))
                for item in items
                if isinstance(item, dict) and item.get("sector_code")
            }
        )

    with st.form("market_quote_search", clear_on_submit=False):
        first, second, third, fourth = st.columns([2, 1, 1.2, 1])
        symbol_query = first.text_input(
            "Mã chính xác (tuỳ chọn)", placeholder="Ví dụ: FPT", key="market_symbol_query"
        ).strip().upper()
        exchange_label = second.selectbox("Sàn", options=_EXCHANGES, key="market_exchange_filter")
        if sector_status == "AVAILABLE":
            sector_label = third.selectbox(
                "Ngành", options=["Tất cả", *sector_options], key="market_sector_filter"
            )
        else:
            sector_label = "Tất cả"
            third.selectbox("Ngành", options=["Không khả dụng"], disabled=True)
        page_size = fourth.selectbox("Số dòng", options=[25, 50, 100, 250, 500], index=2)
        submitted = st.form_submit_button("Tải quote", type="primary", use_container_width=True)

    if sector_status != "AVAILABLE":
        render_unavailable(
            "Sector metadata chưa có trong database revision hiện tại; lọc theo sàn vẫn dùng được."
        )
    if submitted:
        filters = {
            "query": symbol_query,
            "exchange": "" if exchange_label == "Tất cả" else exchange_label,
            "sector": "" if sector_label == "Tất cả" else sector_label,
            "limit": int(page_size),
        }
        st.session_state["market_quotes_filters"] = filters
        st.session_state["market_quotes_offset"] = 0
        _load_quote_page(client, filters, 0)

    result = st.session_state.get("market_quotes_result")
    filters = st.session_state.get("market_quotes_filters")
    if not isinstance(filters, dict) or filters != {
        "query": symbol_query,
        "exchange": "" if exchange_label == "Tất cả" else exchange_label,
        "sector": "" if sector_label == "Tất cả" else sector_label,
        "limit": int(page_size),
    }:
        render_unavailable("Bộ lọc đã đổi. Nhấn Tải quote để áp dụng.")
        return
    if not isinstance(result, ApiResponse):
        render_unavailable("Chưa tải quote.")
        return
    if not result.ok:
        render_api_response_error(result, title="Không tải được quote")
        return
    if not isinstance(result.data, list):
        render_unavailable("Quote API không trả danh sách theo schema hiện tại.")
        return

    catalog_items = []
    if isinstance(catalog, ApiResponse) and catalog.ok and isinstance(catalog.data, dict):
        catalog_items = catalog.data.get("items") or []
    _render_quotes(result.data, catalog_items)
    st.caption(
        f"Nguồn {result.data[0].get('source') if result.data else '—'} · "
        f"lần tải {vi_timestamp(st.session_state.get('market_quotes_fetched_at'))} · "
        "snapshot API tại thời điểm tải."
    )
    offset = int(st.session_state.get("market_quotes_offset", 0))
    previous, next_page, detail_col = st.columns([1, 1, 2])
    with previous:
        if st.button("Trang trước", disabled=offset == 0, key="market_quotes_prev"):
            next_offset = max(0, offset - int(filters["limit"]))
            st.session_state["market_quotes_offset"] = next_offset
            _load_quote_page(client, filters, next_offset)
            st.rerun()
    with next_page:
        if st.button(
            "Trang tiếp",
            disabled=len(result.data) < int(filters["limit"]),
            key="market_quotes_next",
        ):
            next_offset = offset + int(filters["limit"])
            st.session_state["market_quotes_offset"] = next_offset
            _load_quote_page(client, filters, next_offset)
            st.rerun()
    symbols = [
        row.get("symbol") for row in result.data
        if isinstance(row, dict) and row.get("symbol")
    ]
    if symbols:
        with detail_col:
            selected = st.selectbox("Quote chi tiết", options=symbols, key="market_detail_symbol")
            if st.button("Tải chi tiết", key="market_detail_load"):
                st.session_state["market_quote_detail"] = client.get(f"/market/quotes/{selected}")
                st.session_state["market_quote_detail_symbol_loaded"] = selected
    _render_detail(
        st.session_state.get("market_quote_detail"),
        selected_symbol=st.session_state.get("market_detail_symbol"),
    )


def _load_catalog(client: BackendClient) -> ApiResponse:
    result = st.session_state.get("market_security_catalog")
    if not isinstance(result, ApiResponse):
        result = client.get("/market/securities", params={"limit": 500, "offset": 0})
        st.session_state["market_security_catalog"] = result
    return result


def _load_quote_page(client: BackendClient, filters: dict[str, Any], offset: int) -> None:
    params: dict[str, object] = {"limit": filters["limit"], "offset": offset}
    if filters.get("query"):
        params["symbols"] = filters["query"]
    if filters.get("exchange"):
        params["exchange"] = filters["exchange"]
    if filters.get("sector"):
        params["sector_code"] = filters["sector"]
    result = client.get("/market/quotes", params=params)
    st.session_state["market_quotes_result"] = result
    st.session_state["market_quotes_offset"] = offset
    st.session_state["market_quotes_fetched_at"] = datetime.now(UTC).isoformat()


def _render_quotes(rows: list[object], catalog_items: list[object]) -> None:
    valid_rows = [row for row in rows if isinstance(row, dict)]
    if not valid_rows:
        render_unavailable("API chưa có quote cho bộ lọc này.")
        return
    view_rows: list[dict[str, Any]] = []
    catalog_by_symbol = {
        str(item.get("symbol")): item
        for item in catalog_items
        if isinstance(item, dict) and item.get("symbol")
    }
    for row in valid_rows:
        security = catalog_by_symbol.get(str(row.get("symbol")), {})
        view_rows.append(
            {
                "Mã": row.get("symbol", "—"),
                "Tên": security.get("name") or "—",
                "Sàn": security.get("exchange") or "UNAVAILABLE",
                "Ngành": security.get("sector_name") or security.get("sector_code") or "UNAVAILABLE",
                "Nguồn": row.get("source", "—"),
                "Giá hiện tại": format_vi_integer(row.get("last_price")),
                "Giá tham chiếu": format_vi_integer(row.get("reference_price")),
                "Thay đổi % (API)": format_vi_decimal(row.get("change_percent"), suffix="%"),
                "KL khớp gần nhất": format_vi_integer(row.get("last_quantity")),
                "Bid": format_vi_integer(row.get("bid_price")),
                "Bid KL": format_vi_integer(row.get("bid_quantity")),
                "Ask": format_vi_integer(row.get("ask_price")),
                "Ask KL": format_vi_integer(row.get("ask_quantity")),
                "Thời điểm": vi_timestamp(row.get("observed_at")),
            }
        )
    st.dataframe(pd.DataFrame(view_rows), hide_index=True, use_container_width=True)
    st.caption("Ngành chỉ có khi metadata đã được nạp vào database; API hiện không cung cấp thanh khoản tích lũy hoặc OHLCV.")


def _render_detail(result: object, *, selected_symbol: str | None = None) -> None:
    if st.session_state.get("market_quote_detail_symbol_loaded") != selected_symbol:
        render_unavailable("Chọn mã quote rồi nhấn Tải chi tiết.")
        return
    if not isinstance(result, ApiResponse):
        render_unavailable("Chọn mã quote rồi nhấn Tải chi tiết.")
        return
    if not result.ok:
        render_api_response_error(result, title="Quote chi tiết unavailable")
        return
    if not isinstance(result.data, dict):
        render_unavailable("Quote API trả schema không hợp lệ.")
        return
    row = result.data
    with st.container(border=True):
        st.markdown(f"### {row.get('symbol', '—')} · quote hiện tại")
        first, second, third = st.columns(3)
        first.metric("Giá gần nhất", format_vi_integer(row.get("last_price"), suffix=" VND"))
        second.metric("Giá tham chiếu", format_vi_integer(row.get("reference_price"), suffix=" VND"))
        third.metric("Khối lượng khớp gần nhất", format_vi_integer(row.get("last_quantity")))
        st.caption(f"Nguồn {row.get('source', '—')} · {vi_timestamp(row.get('observed_at'))}")
    render_ssi_observations(row)
    status_result = st.session_state.get("market_selected_security_status")
    status_symbol = st.session_state.get("market_selected_security_status_symbol")
    if st.button("Tải Security Status", key="market_load_security_status"):
        status_result = st.session_state["market_selected_security_status"] = st.session_state[
            "_frontend_api_client"
        ].get(f"/market/securities/{row['symbol']}/status")
        st.session_state["market_selected_security_status_symbol"] = row["symbol"]
        status_symbol = row["symbol"]
    if status_symbol == row["symbol"] and isinstance(status_result, ApiResponse) and status_result.ok and isinstance(status_result.data, dict):
        st.caption(
            f"Security Master: {status_result.data.get('security_master_status')} · "
            f"Market Status: {status_result.data.get('market_status') or 'UNAVAILABLE'}"
        )


def _render_ssi_catalog(client: BackendClient) -> None:
    st.markdown("#### Security Catalog · SSI / ICB")
    st.caption("Tìm kiếm chứng khoán theo mã, sàn hoặc chỉ số.")
    with st.form("ssi_catalog_form"):
        first, second = st.columns([2, 1])
        symbol = first.text_input("Mã chính xác", key="ssi_catalog_symbol").strip().upper()
        board_label = second.selectbox(
            "Sàn",
            options=["Chọn sàn", "HOSE", "HNX", "UPCOM"],
            index=1,
            key="ssi_catalog_board",
        )
        submitted = st.form_submit_button("Tải catalog SSI", use_container_width=True)
    if submitted:
        if bool(symbol) == (board_label != "Chọn sàn"):
            st.session_state["ssi_catalog_result"] = ApiResponse(
                False,
                422,
                message="Chỉ nhập mã hoặc chọn một sàn; không gửi đồng thời hai selector.",
            )
            st.session_state["ssi_catalog_loaded_selector"] = None
        else:
            params: dict[str, object] = {"limit": 500, "offset": 0}
            params["query" if symbol else "exchange"] = symbol if symbol else board_label
            st.session_state["ssi_catalog_result"] = client.get("/market/securities", params=params)
            st.session_state["ssi_catalog_loaded_selector"] = symbol or board_label
            st.session_state["ssi_catalog_offset"] = 0
            st.session_state["ssi_catalog_fetched_at"] = datetime.now(UTC).isoformat()

    if "ssi_catalog_result" not in st.session_state:
        st.session_state["ssi_catalog_result"] = client.get("/market/securities", params={"exchange": "HOSE", "limit": 500, "offset": 0})
        st.session_state["ssi_catalog_loaded_selector"] = "HOSE"
        st.session_state["ssi_catalog_fetched_at"] = datetime.now(UTC).isoformat()
    result = st.session_state.get("ssi_catalog_result")
    if not isinstance(result, ApiResponse):
        render_unavailable("Chọn một mã hoặc một sàn rồi tải catalog SSI.")
        return
    if not result.ok:
        render_api_response_error(result, title="SSI Security Catalog")
        return
    data = result.data if isinstance(result.data, dict) else {}
    items = data.get("items") or []
    if data.get("excluded_count"):
        st.caption("Một số mã chưa đủ thông tin để hiển thị.")
    valid_items = [row for row in items if isinstance(row, dict)]
    if not valid_items:
        render_unavailable(str(data.get("reason") or "NO_SECURITIES_MATCH_FILTERS"))
        return
    sectors = sorted({str(row.get("sector_code")) for row in valid_items if row.get("sector_code")})
    sector = st.selectbox("Lọc ICB", ["Tất cả", *sectors], key="ssi_catalog_sector_filter")
    visible = valid_items if sector == "Tất cả" else [row for row in valid_items if row.get("sector_code") == sector]
    view = [
        {
            "Mã": row.get("symbol"),
            "Tên tiếng Việt": row.get("name"),
            "Tên tiếng Anh": row.get("name_en"),
            "Sàn": row.get("exchange"),
            "Lô": row.get("lot_size"),
            "Mã ngành ICB": row.get("sector_code") or "Chưa phân ngành",
            "Ngành": row.get("sector_name") or "Chưa phân ngành",
        }
        for row in visible
    ]
    st.dataframe(pd.DataFrame(view), hide_index=True, use_container_width=True)
    current_offset = int(st.session_state.get("ssi_catalog_offset", 0))
    previous, following = st.columns(2)
    previous_clicked = previous.button("Trang trước", key="ssi_catalog_previous", disabled=current_offset == 0)
    next_offset = data.get("next_offset")
    next_clicked = following.button("Trang tiếp", key="ssi_catalog_next", disabled=next_offset is None)
    if previous_clicked or next_clicked:
        offset = max(0, current_offset - 500) if previous_clicked else int(next_offset)
        selector = st.session_state.get("ssi_catalog_loaded_selector", "HOSE")
        params = {"exchange" if selector in {"HOSE", "HNX", "UPCOM"} else "query": selector, "limit": 500, "offset": offset}
        st.session_state["ssi_catalog_result"] = client.get("/market/securities", params=params)
        st.session_state["ssi_catalog_offset"] = offset
        st.session_state["ssi_catalog_fetched_at"] = datetime.now(UTC).isoformat()
        st.rerun()
    st.caption(
        f"Nguồn SSI · {len(visible)} mã · tải lúc {vi_timestamp(st.session_state.get('ssi_catalog_fetched_at'))}. "
        "Thông tin chứng khoán theo dữ liệu SSI."
    )


def _render_ssi_securities_summary(client: BackendClient) -> None:
    st.markdown("#### Tổng hợp giá theo phiên")
    local_result = st.session_state.get("ssi_local_quotes_result")
    local_empty = (
        isinstance(local_result, ApiResponse)
        and local_result.ok
        and isinstance(local_result.data, list)
        and not local_result.data
    )
    with st.expander("Tra cứu chứng khoán hoặc chỉ số", expanded=False):
        st.caption(
            "Chọn mã chứng khoán hoặc chỉ số và khoảng ngày cần xem."
        )
        with st.form("ssi_securities_summary_form"):
            first, second, third, fourth = st.columns([1.4, 1.4, 1.2, 1.2])
            symbol = first.text_input("Mã", key="ssi_summary_symbol").strip().upper()
            index_options = ["Chọn index", "VN-INDEX", "VN30", "HNX-INDEX", "UPCOM-INDEX"]
            index = second.selectbox("Index", index_options, key="ssi_summary_index")
            period_start = third.date_input(
                "Từ ngày", value=business_today() - timedelta(days=30), key="ssi_summary_start"
            )
            period_end = fourth.date_input("Đến ngày", value=business_today(), key="ssi_summary_end")
            page_col, size_col = st.columns([1, 1])
            page_index_text = page_col.text_input(
                "Trang", key="ssi_summary_page_index", value="1"
            ).strip()
            page_size = size_col.selectbox("Số dòng", [50, 100, 250, 500], index=1, key="ssi_summary_page_size")
            submitted = st.form_submit_button("Tải Summary", use_container_width=True)
        if submitted:
            if bool(symbol) == (index != "Chọn index"):
                st.session_state["ssi_summary_result"] = ApiResponse(
                    False, 422, message="Chọn đúng một trong hai: mã hoặc index."
                )
            elif not page_index_text.isdigit() or int(page_index_text) < 1:
                st.session_state["ssi_summary_result"] = ApiResponse(
                    False, 422, message="pageIndex SSI bắt đầu từ 1 theo tài liệu FastConnect V3."
                )
            elif period_end < period_start:
                st.session_state["ssi_summary_result"] = ApiResponse(
                    False, 422, message="Ngày kết thúc phải bằng hoặc sau ngày bắt đầu."
                )
            else:
                params: dict[str, object] = {
                    "period_start": period_start.isoformat(),
                    "period_end": period_end.isoformat(),
                    "page_index": int(page_index_text),
                    "page_size": int(page_size),
                }
                params["symbol" if symbol else "index"] = symbol if symbol else index
                st.session_state["ssi_summary_result"] = client.get(
                    "/market/ssi/securities-summary", params=params
                )
                st.session_state["ssi_summary_fetched_at"] = datetime.now(UTC).isoformat()
        result = st.session_state.get("ssi_summary_result")
        if not isinstance(result, ApiResponse):
            render_unavailable("Chọn mã hoặc index, kỳ dữ liệu và pageIndex SSI.")
        elif not result.ok:
            render_api_response_error(result, title="SSI Securities Summary")
        elif isinstance(result.data, dict):
            response_data = result.data
            if response_data.get("data_status") != "AVAILABLE":
                render_unavailable(str(response_data.get("reason") or "SSI_SUMMARY_UNAVAILABLE"))
            else:
                summary = response_data.get("data")
                if response_data.get("cache_coverage") == "PARTIAL":
                    st.caption("Dữ liệu đã lưu có thể chưa bao phủ toàn bộ khoảng đã chọn. Dữ liệu mới đang được đồng bộ.")
                if isinstance(summary, list) and all(isinstance(row, dict) for row in summary):
                    st.dataframe(pd.DataFrame([
                        {"Mã": row.get("symbol"), "Ngày": row.get("tradingDate"),
                         "Mở cửa": format_vi_decimal(row.get("open")), "Cao nhất": format_vi_decimal(row.get("high")),
                         "Thấp nhất": format_vi_decimal(row.get("low")), "Giá cuối phiên": format_vi_decimal(row.get("close")),
                         "Khối lượng khớp": format_vi_integer(row.get("totalMatch"))}
                        for row in summary
                    ]), hide_index=True, use_container_width=True)
                else:
                    render_unavailable("Chưa có dữ liệu tổng hợp.")
                metadata = response_data.get("metadata")
                page_number = metadata.get("pageIndex", "—") if isinstance(metadata, dict) else "—"
                st.caption(
                    f"Nguồn SSI · Trang {page_number} · Cập nhật {vi_timestamp(st.session_state.get('ssi_summary_fetched_at'))}"
                )


def _render_price_history(client: BackendClient) -> None:
    st.markdown("#### Lịch sử giá")
    today = business_today()
    with st.expander("Truy vấn chuỗi giá theo mã, nguồn và khoảng thời gian", expanded=False):
        first, second, third = st.columns([1, 1, 1.5])
        symbol = first.text_input("Mã", key="market_history_symbol").strip().upper()
        start = second.date_input("Từ ngày", value=today - timedelta(days=30), key="market_history_start")
        end = third.date_input("Đến ngày", value=today, key="market_history_end")
        if st.button("Tải lịch sử giá", key="market_history_load"):
            try:
                params = {**date_period_params(start, end), "limit": 500, "offset": 0}
            except ValueError as exc:
                st.session_state["market_history_result"] = ApiResponse(False, 422, message=str(exc))
            else:
                st.session_state["market_history_result"] = client.get(
                    f"/market/history/{symbol}", params=params
                ) if symbol else ApiResponse(False, 422, message="Nhập mã chứng khoán.")
                st.session_state["market_history_params"] = params
            st.session_state["market_history_symbol_loaded"] = symbol
            st.session_state["market_history_offset"] = 0
            st.session_state["market_history_fetched_at"] = datetime.now(UTC).isoformat()

        result = st.session_state.get("market_history_result")
        if st.session_state.get("market_history_symbol_loaded") != symbol:
            render_unavailable("Mã đã đổi. Tải lại lịch sử giá để áp dụng.")
        elif isinstance(result, ApiResponse) and not result.ok:
            render_api_response_error(result, title="Lịch sử giá unavailable")
        elif isinstance(result, ApiResponse) and isinstance(result.data, dict):
            data = result.data
            points = data.get("points") or []
            if data.get("data_status") != "AVAILABLE" or not points:
                render_unavailable(str(data.get("reason") or "NO_MARKET_HISTORY_IN_PERIOD"))
            else:
                frame = pd.DataFrame(
                    [
                        {"Thời điểm": row.get("observed_at"), "Giá (VND)": row.get("last_price")}
                        for row in points
                        if isinstance(row, dict) and row.get("last_price") is not None
                    ]
                )
                if not frame.empty:
                    figure = go.Figure(
                        go.Scatter(
                            x=frame["Thời điểm"],
                            y=frame["Giá (VND)"],
                            mode="lines",
                            line={"color": "#35ad85", "width": 2},
                        )
                    )
                    figure.update_layout(
                        height=330,
                        margin={"l": 10, "r": 10, "t": 20, "b": 10},
                        paper_bgcolor="rgba(0,0,0,0)",
                        plot_bgcolor="rgba(0,0,0,0)",
                        xaxis_title="Thời điểm",
                        yaxis_title="Giá VND",
                    )
                    st.plotly_chart(figure, use_container_width=True, config={"displayModeBar": False})
                    st.caption(
                        f"{len(points)} điểm · nguồn {data.get('source')} · "
                        f"tải lúc {vi_timestamp(st.session_state.get('market_history_fetched_at'))}. "
                        "Đây là các quote đã lưu; không nội suy thành nến hoặc giá giao dịch."
                    )
                    next_offset = data.get("next_offset")
                    current_offset = int(st.session_state.get("market_history_offset", 0))
                    previous, next_page = st.columns(2)
                    with previous:
                        if st.button(
                            "Lịch sử · trang trước",
                            disabled=current_offset == 0,
                            key="market_history_prev",
                        ):
                            page_offset = max(0, current_offset - 500)
                            params = dict(st.session_state.get("market_history_params") or {})
                            params["offset"] = page_offset
                            st.session_state["market_history_offset"] = page_offset
                            st.session_state["market_history_result"] = client.get(
                                f"/market/history/{symbol}", params=params
                            )
                            st.rerun()
                    with next_page:
                        if st.button(
                            "Lịch sử · trang tiếp",
                            disabled=next_offset is None,
                            key="market_history_next",
                        ):
                            page_offset = int(next_offset)
                            params = dict(st.session_state.get("market_history_params") or {})
                            params["offset"] = page_offset
                            st.session_state["market_history_offset"] = page_offset
                            st.session_state["market_history_result"] = client.get(
                                f"/market/history/{symbol}", params=params
                            )
                            st.rerun()
                else:
                    render_unavailable("Không có last_price hợp lệ để vẽ chuỗi giá.")


def _render_security_catalog(client: BackendClient) -> None:
    with st.expander("Security Catalog", expanded=False):
        with st.form("market_security_catalog_form"):
            first, second, third = st.columns([2, 1, 1])
            query = first.text_input("Mã bắt đầu bằng", key="catalog_symbol_prefix").strip().upper()
            exchange = second.selectbox("Sàn", options=_EXCHANGES, key="catalog_exchange")
            sector_code = third.text_input("Sector code", key="catalog_sector_code").strip().upper()
            submitted = st.form_submit_button("Tải Security Catalog")
        filters = {
            "query": query,
            "exchange": "" if exchange == "Tất cả" else exchange,
            "sector_code": sector_code,
        }
        if submitted:
            st.session_state["catalog_filters"] = filters
            st.session_state["catalog_offset"] = 0
            _load_security_catalog_page(client, filters, 0)
        if st.session_state.get("catalog_filters") != filters:
            render_unavailable("Bộ lọc đã đổi. Nhấn Tải Security Catalog để áp dụng.")
            return
        result = st.session_state.get("catalog_result")
        if not isinstance(result, ApiResponse):
            render_unavailable("Chưa tải Security Catalog.")
            return
        if not result.ok or not isinstance(result.data, dict):
            render_api_response_error(result, title="Security Catalog unavailable")
            return
        data = result.data
        if data.get("data_status") != "AVAILABLE":
            render_unavailable(str(data.get("reason") or "SECURITY_CATALOG_UNAVAILABLE"))
            return
        rows = data.get("items") or []
        st.caption(
            f"Sector metadata: {data.get('sector_metadata_status')} · "
            f"source: {data.get('source')} · {len(rows)} mã trong trang."
        )
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "Mã": row.get("symbol"),
                        "Tên": row.get("name"),
                        "Sàn": row.get("exchange"),
                        "Ngành": row.get("sector_name") or row.get("sector_code") or "UNAVAILABLE",
                        "Loại": row.get("security_type"),
                        "Hoạt động": row.get("is_active"),
                    }
                    for row in rows
                    if isinstance(row, dict)
                ]
            ),
            hide_index=True,
            use_container_width=True,
        )
        offset = int(st.session_state.get("catalog_offset", 0))
        previous, next_page = st.columns(2)
        with previous:
            if st.button("Catalog · trang trước", disabled=offset == 0, key="catalog_prev"):
                next_offset = max(0, offset - 100)
                st.session_state["catalog_offset"] = next_offset
                _load_security_catalog_page(client, filters, next_offset)
                st.rerun()
        with next_page:
            if st.button(
                "Catalog · trang tiếp",
                disabled=data.get("next_offset") is None,
                key="catalog_next",
            ):
                next_offset = int(data["next_offset"])
                st.session_state["catalog_offset"] = next_offset
                _load_security_catalog_page(client, filters, next_offset)
                st.rerun()


def _load_security_catalog_page(
    client: BackendClient, filters: dict[str, str], offset: int
) -> None:
    params: dict[str, object] = {"limit": 100, "offset": offset}
    if filters.get("query"):
        params["query"] = filters["query"]
    if filters.get("exchange"):
        params["exchange"] = filters["exchange"]
    if filters.get("sector_code"):
        params["sector_code"] = filters["sector_code"]
    st.session_state["catalog_result"] = client.get("/market/securities", params=params)
    st.session_state["catalog_offset"] = offset
