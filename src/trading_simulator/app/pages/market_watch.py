"""Market Watch UI. All displayed records are read from FastAPI endpoints."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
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
_EXCHANGES = ("Tất cả", "HOSE", "HNX", "UPCOM")


def render() -> None:
    client: BackendClient = st.session_state["_frontend_api_client"]
    render_page_intro(
        "Market Watch",
        "Theo dõi chỉ số, giá và khối lượng giao dịch theo dữ liệu thị trường hiện có.",
    )
    index_slots = _render_indexes(client)
    if frontend_settings().market_data_source.upper() == "SSI":
        left, right = st.columns([3, 2], gap="medium")
        with left:
            with st.container(border=True):
                _render_ssi_local_quotes(client)
            with st.expander("Tìm kiếm và lọc Security Catalog", expanded=False):
                _render_ssi_catalog(client)
        with right:
            with st.container(border=True):
                _render_latest_quote_lookup(client)
                _render_ssi_ohlc(client, selected_symbol=st.session_state.get("ssi_latest_quote_loaded_symbol"))
        with st.expander("Market Session và trạng thái mã", expanded=False):
            _render_market_sessions(client)
        with st.expander("Danh sách chỉ số", expanded=False):
            if st.button("Làm mới danh sách chỉ số", key="market_index_list_load") or "market_index_list_result" not in st.session_state:
                st.session_state["market_index_list_result"] = client.get("/market/ssi/index-list")
            index_list = st.session_state.get("market_index_list_result")
            if isinstance(index_list, ApiResponse) and index_list.ok and isinstance(index_list.data, dict):
                st.dataframe(pd.DataFrame([
                    {"Mã": row.get("index"), "Tên chỉ số": row.get("index_name"), "Sàn": row.get("board")}
                    for row in index_list.data.get("items", []) if isinstance(row, dict)
                ]), hide_index=True, use_container_width=True)
            else:
                st.caption("Chọn tải để xem danh sách chỉ số.")
        _render_ssi_securities_summary(client)
        render_exchange_rules(client, key="market_rules", symbol=st.session_state.get("ssi_latest_quote_loaded_symbol") or "")
        with st.container(border=True):
            st.markdown("#### Tiếp tục rèn luyện kỹ năng đầu tư")
            st.caption("Xem Learning để tìm hiểu lệnh mô phỏng, danh mục và các cảnh báo.")
    else:
        _render_market_sessions(client)
        _render_quote_search(client)
        _render_security_catalog(client)
        _render_price_history(client)
    _sync_current_indexes(client, index_slots)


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


def _render_index_card(label: str, result: object, code: str, *, historical: bool = False) -> None:
    with st.container(border=True):
        st.markdown(f"**{label}**")
        if not _valid_index(result, code):
            st.metric("Giá trị", "—")
            st.caption("Chưa có dữ liệu.")
            return
        data = result.data
        st.metric("Giá trị", format_vi_decimal(data.get("value")))
        st.caption(
            f"Thay đổi: {format_vi_decimal(data.get('change_points'))} · "
            f"{format_vi_decimal(data.get('change_percent'), suffix='%')}"
        )
        actual_day = _index_day(data)
        st.caption(f"Phiên {actual_day.strftime('%d/%m/%Y')} · Nguồn {data['source']}")
        if data.get("cache_updated_at"):
            st.caption(f"Cập nhật {vi_timestamp(data['cache_updated_at'])}")
        if not historical and (actual_day < business_today() or data.get("data_basis") == "LAST_AVAILABLE"):
            st.caption("Dữ liệu phiên gần nhất")


def _render_indexes(client: BackendClient) -> list:
    st.markdown("#### Chỉ số thị trường")
    source = frontend_settings().market_data_source.upper()
    cache = st.session_state.setdefault("market_current_index_cache", {}).get(source, {})
    slots = []
    for column, (label, code) in zip(st.columns(len(_INDEXES)), _INDEXES, strict=True):
        with column:
            slot = st.empty()
            with slot.container():
                _render_index_card(label, cache.get(code), code)
            slots.append(slot)
    with st.expander("Tra cứu chỉ số theo ngày", expanded=False):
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
    return slots


def _sync_current_indexes(client: BackendClient, slots: list) -> None:
    """Refresh once per source/day after the page has rendered its retained data.

    O(4) requests and bounded session memory. Historical requests use separate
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
    for slot, (label, code) in zip(slots, _INDEXES, strict=True):
        result = client.get(f"/market/index/{code}")
        if _valid_index(result, code):
            current = cache.get(code)
            incoming_day = _index_day(result.data)
            current_day = _index_day(current.data) if _valid_index(current, code) else None
            if incoming_day <= today and (current_day is None or incoming_day >= current_day):
                cache[code] = result
        with slot.container():
            _render_index_card(label, cache.get(code), code)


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


def _render_ssi_local_quotes(client: BackendClient) -> None:
    st.markdown("#### Bảng giá")
    with st.form("market_price_filters"):
        first, second, third = st.columns([1, 2, 1])
        exchange = first.selectbox("Sàn", _EXCHANGES, key="market_price_exchange")
        symbols = second.text_input("Mã cần xem", placeholder="Ngăn cách các mã bằng dấu phẩy", key="market_price_symbols").strip().upper()
        sector = third.text_input("Mã ngành ICB", key="market_price_sector").strip()
        refresh = st.form_submit_button("Áp dụng / Làm mới")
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
    result = st.session_state.get("ssi_local_quotes_result")
    if not isinstance(result, ApiResponse) or not result.ok:
        render_api_response_error(result, title="Bảng giá")
        return
    if not isinstance(result.data, list) or not result.data:
        render_unavailable("NO_LOCAL_MARKET_DATA_FOR_SSI_SOURCE")
        if int(st.session_state.get("ssi_local_quotes_offset", 0)) > 0 and st.button("Về trang bảng giá trước"):
            params = dict(st.session_state.get("ssi_local_quotes_params") or {"limit": 100})
            params["offset"] = max(0, int(st.session_state["ssi_local_quotes_offset"]) - 100)
            st.session_state["ssi_local_quotes_offset"] = params["offset"]
            st.session_state["ssi_local_quotes_result"] = client.get("/market/quotes", params=params)
            st.rerun()
        return
    rows = [row for row in result.data if isinstance(row, dict)]
    st.dataframe(
        pd.DataFrame(
            [
                {
                    "Mã": row.get("symbol"),
                    "Sàn": row.get("exchange") or row.get("board") or "—",
                    "Tham chiếu": format_vi_decimal(row.get("reference_price")),
                    "Trần": format_vi_decimal(row.get("ceiling")),
                    "Sàn giá": format_vi_decimal(row.get("floor")),
                    "Giá quan sát": format_vi_decimal(row.get("last_price")),
                    "Thay đổi": format_vi_decimal(row.get("change")),
                    "Thay đổi %": format_vi_decimal(row.get("change_percent")),
                    "KL gần nhất": format_vi_integer(row.get("last_quantity")),
                    "KL cả phiên": format_vi_integer(row.get("session_volume")),
                    "Ngày giao dịch": row.get("trading_date") or "Chưa xác nhận",
                    "Nguồn": row.get("source"),
                                        "Trạng thái dữ liệu": "Dữ liệu phiên gần nhất" if row.get("data_basis") == "LAST_AVAILABLE" else "Chưa xác nhận",
                    "Độ mới": "Dữ liệu phiên gần nhất" if row.get("freshness_status") == "LAST_AVAILABLE" else "Chưa xác nhận",
                    "Tuổi dữ liệu (giây)": row.get("age_seconds"),
                    "Cập nhật": vi_timestamp(row.get("received_at_utc") or row.get("observed_at") or row.get("updated_at")),
                }
                for row in rows
            ]
        ),
        hide_index=True,
        use_container_width=True,
    )
    st.caption(f"Cập nhật {vi_timestamp(st.session_state.get('ssi_local_quotes_fetched_at'))} · Dữ liệu đã lưu gần nhất.")
    offset = int(st.session_state.get("ssi_local_quotes_offset", 0))
    previous, following = st.columns(2)
    previous_clicked = previous.button("Bảng giá · trang trước", disabled=offset == 0)
    following_clicked = following.button("Bảng giá · trang tiếp", disabled=len(rows) < 100)
    if previous_clicked or following_clicked:
        params = dict(st.session_state.get("ssi_local_quotes_params") or {"limit": 100})
        offset = max(0, offset - 100) if previous_clicked else offset + 100
        params["offset"] = offset
        st.session_state["ssi_local_quotes_offset"] = offset
        st.session_state["ssi_local_quotes_result"] = client.get("/market/quotes", params=params)
        st.rerun()



def _render_latest_quote_lookup(client: BackendClient) -> None:
    st.markdown("#### Tra cứu dữ liệu phiên gần nhất")
    st.caption("Xem giá và độ sâu thị trường theo mã chứng khoán.")
    if not st.session_state.get("ssi_latest_quote_symbol"):
        cached = st.session_state.get("ssi_local_quotes_result")
        if isinstance(cached, ApiResponse) and cached.ok and isinstance(cached.data, list) and cached.data:
            st.session_state["ssi_latest_quote_symbol"] = cached.data[0].get("symbol") or ""
    with st.form("ssi_latest_quote_lookup_form"):
        symbol = st.text_input("Mã chứng khoán", key="ssi_latest_quote_symbol").strip().upper()
        submitted = st.form_submit_button("Tải dữ liệu gần nhất", use_container_width=True)
    if submitted or (symbol and st.session_state.get("ssi_latest_quote_loaded_symbol") != symbol):
        if not symbol:
            st.session_state["ssi_latest_quote_result"] = ApiResponse(
                False, 422, message="Nhập mã chứng khoán để tra cứu."
            )
            st.session_state["ssi_latest_quote_loaded_symbol"] = None
        else:
            st.session_state["ssi_latest_quote_result"] = client.get(f"/market/quotes/{symbol}")
            st.session_state["ssi_latest_quote_loaded_symbol"] = symbol
            st.session_state["ssi_latest_quote_fetched_at"] = datetime.now(UTC).isoformat()
            st.session_state["ssi_latest_quote_status"] = client.get(
                f"/market/securities/{symbol}/status"
            )
    result = st.session_state.get("ssi_latest_quote_result")
    if st.session_state.get("ssi_latest_quote_loaded_symbol") != symbol:
        render_unavailable("Nhập mã và tải dữ liệu; không tự tạo hoặc chọn mã mẫu.")
        return
    if not isinstance(result, ApiResponse) or not result.ok or not isinstance(result.data, dict):
        render_api_response_error(result, title="Dữ liệu giá gần nhất")
        return
    data = result.data
    render_ssi_observations(data)
    left, right = st.columns(2)
    left.metric(
        "Giá quan sát (đơn vị nguồn)",
        format_vi_decimal(data.get("last_price")),
    )
    right.metric("Ngày dữ liệu", str(data.get("trading_date") or vi_timestamp(data.get("observed_at"))))
    st.caption(f"Dữ liệu phiên gần nhất · Cập nhật {vi_timestamp(data.get('updated_at'))}")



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


def _render_ssi_ohlc(client: BackendClient, *, selected_symbol: str | None = None) -> None:
    st.markdown("#### Biểu đồ giá và khối lượng")
    page = st.session_state.get("frontend_previous_page", "Market Watch")
    symbol_key = f"ssi_ohlc_symbol_{page}"
    selection_key = f"ssi_ohlc_selected_{page}"
    if selected_symbol and (st.session_state.get(selection_key) != selected_symbol or symbol_key not in st.session_state):
        st.session_state[symbol_key] = selected_symbol
        st.session_state[selection_key] = selected_symbol
        st.session_state.pop("ssi_ohlc_result", None)
    st.caption("Biểu đồ hiển thị lịch sử giá theo khoảng thời gian đã chọn.")
    with st.expander("Chọn mã và thời gian", expanded=True):
        with st.form("ssi_ohlc_form"):
            first, second, third = st.columns([1.2, 1, 1])
            symbol = first.text_input("Mã", key=symbol_key).strip().upper()
            period_start = second.date_input(
                "Từ ngày", value=business_today() - timedelta(days=30), key="ssi_ohlc_start"
            )
            period_end = third.date_input("Đến ngày", value=business_today(), key="ssi_ohlc_end")
            fourth, fifth, sixth = st.columns([1, 1, 1])
            time_frame = fourth.selectbox(
                "Khung thời gian", ["1m", "3m", "5m", "15m", "30m", "1h", "1d"], index=6,
                key="ssi_ohlc_time_frame",
            )
            page_index_text = fifth.text_input(
                "Trang", key="ssi_ohlc_page_index", value="1"
            ).strip()
            page_size = sixth.selectbox("Số dòng", [50, 100, 250, 500], index=1, key="ssi_ohlc_page_size")
            submitted = st.form_submit_button("Xem biểu đồ", use_container_width=True)
        if submitted or (selected_symbol and symbol == selected_symbol and "ssi_ohlc_result" not in st.session_state):
            if not symbol:
                st.session_state["ssi_ohlc_result"] = ApiResponse(False, 422, message="Nhập mã chứng khoán.")
            elif not page_index_text.isdigit() or int(page_index_text) < 1:
                st.session_state["ssi_ohlc_result"] = ApiResponse(
                    False, 422, message="pageIndex SSI bắt đầu từ 1 theo tài liệu FastConnect V3."
                )
            elif period_end < period_start:
                st.session_state["ssi_ohlc_result"] = ApiResponse(
                    False, 422, message="Ngày kết thúc phải bằng hoặc sau ngày bắt đầu."
                )
            else:
                st.session_state["ssi_ohlc_result"] = client.get(
                    f"/market/ssi/ohlc/{symbol}",
                    params={
                        "period_start": period_start.isoformat(),
                        "period_end": period_end.isoformat(),
                        "time_frame": time_frame,
                        "page_index": int(page_index_text),
                        "page_size": int(page_size),
                    },
                )
                st.session_state["ssi_ohlc_fetched_at"] = datetime.now(UTC).isoformat()
        result = st.session_state.get("ssi_ohlc_result")
        if not isinstance(result, ApiResponse):
            render_unavailable("Nhập mã và pageIndex SSI để tải OHLCV.")
        elif not result.ok:
            render_api_response_error(result, title="SSI OHLCV")
        elif isinstance(result.data, dict):
            response_data = result.data
            points = response_data.get("points") or []
            if response_data.get("data_status") != "AVAILABLE" or not points:
                render_unavailable(str(response_data.get("reason") or "SSI_OHLC_UNAVAILABLE"))
            else:
                if response_data.get("cache_coverage") == "PARTIAL":
                    st.caption("Dữ liệu đã lưu có thể chưa bao phủ toàn bộ khoảng đã chọn. Dữ liệu mới đang được đồng bộ.")
                try:
                    dates = [row["trading_date"] for row in points]
                    opens = [Decimal(row["open"]) for row in points]
                    highs = [Decimal(row["high"]) for row in points]
                    lows = [Decimal(row["low"]) for row in points]
                    closes = [Decimal(row["close"]) for row in points]
                    figure = make_subplots(rows=2, cols=1, shared_xaxes=True, row_heights=[0.75, 0.25], vertical_spacing=0.04)
                    figure.add_trace(go.Candlestick(x=dates, open=opens, high=highs, low=lows, close=closes, name="Giá", increasing_line_color="#35B587", decreasing_line_color="#EF5261"), row=1, col=1)
                    figure.add_trace(go.Bar(x=dates, y=[row["volume"] for row in points], name="Khối lượng", marker_color="#AFE3CF"), row=2, col=1)
                    figure.update_layout(xaxis_rangeslider_visible=False, showlegend=False)
                except (KeyError, InvalidOperation, ValueError) as exc:
                    render_unavailable(f"SSI_OHLC_VISUALIZATION_INVALID · {type(exc).__name__}")
                else:
                    figure.update_layout(
                        height=360,
                        margin={"l": 10, "r": 10, "t": 20, "b": 10},
                        paper_bgcolor="rgba(0,0,0,0)",
                        plot_bgcolor="rgba(0,0,0,0)",
                        xaxis_title="Ngày giao dịch",
                        yaxis_title="Giá",
                    )
                    st.plotly_chart(figure, use_container_width=True, config={"displayModeBar": False})
                    
                    st.caption(
                        f"Nguồn SSI · {response_data.get('time_frame')} · tải lúc "
                        f"{vi_timestamp(st.session_state.get('ssi_ohlc_fetched_at'))}. "
                        "Dữ liệu giá theo thời gian đã chọn."
                    )
                    if response_data.get("cache_updated_at"):
                        st.caption(f"Dữ liệu đã lưu · Cập nhật {vi_timestamp(response_data['cache_updated_at'])}")
                    pass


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
