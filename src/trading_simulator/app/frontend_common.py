"""Shared, API-only Streamlit helpers. This module never imports the core engine or DB."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from html import escape
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID
from zoneinfo import ZoneInfo

import httpx
import streamlit as st
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


_PROJECT_ROOT = Path(__file__).resolve().parents[3]
_BUSINESS_TZ = ZoneInfo("Asia/Ho_Chi_Minh")


class FrontendSettings(BaseSettings):
    """Only frontend-safe settings are loaded; SSI credential fields are not defined here."""

    model_config = SettingsConfigDict(
        env_file=_PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    trading_simulator_api_url: str = Field(
        default="http://127.0.0.1:8000",
        validation_alias="TRADING_SIMULATOR_API_URL",
    )
    simulation_mode: bool = True
    market_data_source: str = "SSI"


@lru_cache(maxsize=1)
def frontend_settings() -> FrontendSettings:
    return FrontendSettings()


@dataclass(frozen=True, slots=True)
class ApiResponse:
    ok: bool
    status_code: int | None
    data: Any = None
    message: str | None = None


class BackendClient:
    """Small connection-reusing HTTP client for existing FastAPI routes only."""

    def __init__(self, base_url: str) -> None:
        parsed = urlsplit(base_url.strip())
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.netloc
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("TRADING_SIMULATOR_API_URL must be a plain HTTP(S) base URL.")
        self.base_url = base_url.rstrip("/")
        self._client = httpx.Client(
            base_url=self.base_url,
            timeout=httpx.Timeout(8.0, connect=3.0),
            limits=httpx.Limits(max_connections=8, max_keepalive_connections=4),
            headers={"Accept": "application/json"},
        )
        self._render_reads: dict[str, ApiResponse] = {}

    def begin_render(self) -> None:
        """Reuse identical reads only during one render, never stale across reruns."""
        self._render_reads.clear()

    def close(self) -> None:
        self._client.close()

    def get(self, path: str, *, params: dict[str, object] | None = None) -> ApiResponse:
        key = repr((path, sorted((str(k), str(v)) for k, v in (params or {}).items())))
        if key not in self._render_reads:
            self._render_reads[key] = self._request("GET", path, params=params)
        return self._render_reads[key]

    def post(
        self,
        path: str,
        *,
        params: dict[str, object] | None = None,
        json_body: dict[str, object] | None = None,
    ) -> ApiResponse:
        return self._request("POST", path, params=params, json_body=json_body)

    def delete(
        self,
        path: str,
        *,
        params: dict[str, object] | None = None,
        json_body: dict[str, object] | None = None,
    ) -> ApiResponse:
        return self._request("DELETE", path, params=params, json_body=json_body)

    def patch(self, path: str, *, json_body: dict[str, object]) -> ApiResponse:
        return self._request("PATCH", path, json_body=json_body)

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, object] | None = None,
        json_body: dict[str, object] | None = None,
    ) -> ApiResponse:
        if method != "GET":
            self._render_reads.clear()
        try:
            response = self._client.request(
                method,
                path,
                params=params,
                json=json_body,
            )
        except httpx.TimeoutException:
            return ApiResponse(False, None, message="Backend không phản hồi trong thời hạn chờ.")
        except httpx.ConnectError:
            return ApiResponse(False, None, message="Không kết nối được FastAPI backend.")
        except httpx.RequestError:
            return ApiResponse(False, None, message="Không thể gửi yêu cầu tới FastAPI backend.")

        try:
            payload = response.json()
        except ValueError:
            payload = None
        if response.is_success:
            return ApiResponse(True, response.status_code, payload)

        message = None
        if isinstance(payload, dict):
            detail = payload.get("detail") or payload.get("error")
            if isinstance(detail, str):
                message = detail
            elif isinstance(detail, dict):
                reason = detail.get("reason") or detail.get("message")
                status = detail.get("status")
                if isinstance(reason, str):
                    message = f"{status} · {reason}" if isinstance(status, str) else reason
        if message is None:
            message = f"Backend trả HTTP {response.status_code}."
        return ApiResponse(False, response.status_code, payload, message)


def api_client() -> BackendClient:
    """Keep one HTTP connection pool per Streamlit browser session."""
    settings = frontend_settings()
    current = st.session_state.get("_frontend_api_client")
    current_url = st.session_state.get("_frontend_api_client_url")
    if current is None or current_url != settings.trading_simulator_api_url:
        if current is not None:
            current.close()
        current = BackendClient(settings.trading_simulator_api_url)
        st.session_state["_frontend_api_client"] = current
        st.session_state["_frontend_api_client_url"] = settings.trading_simulator_api_url
    return current


def render_sidebar(client: BackendClient, *, pages: list | None = None) -> None:
    settings = frontend_settings()
    with st.sidebar:
        mode_badge = (
            "SIMULATION MODE"
            if settings.simulation_mode
            else "Chế độ mô phỏng chưa bật"
        )
        st.markdown(
            "<div class='brand-mark'><span class='brand-bars'><i></i><i></i><i></i></span><span>TRADING<br>SIMULATOR</span></div>"
            f"<div class='sim-badge'>{mode_badge}</div>",
            unsafe_allow_html=True,
        )
        if pages:
            for page in pages:
                st.page_link(page, label=page.title, icon=page.icon, use_container_width=True)
        with st.expander("Thiết lập phiên mô phỏng", expanded=False):
            _render_scope_controls(client)
        try:
            app_version = version("trading-simulator")
        except PackageNotFoundError:
            app_version = "chưa xác định"
        st.markdown(f"<div class='sidebar-landscape'></div><div class='app-version'>v{escape(app_version)}</div>", unsafe_allow_html=True)


def _render_scope_controls(client: BackendClient) -> None:
    settings = frontend_settings()
    if True:
        st.text_input(
            "Owner ID",
            key="frontend_owner_id",
            placeholder="UUID owner",
            on_change=_clear_loaded_scope,
        )
        if st.button("Chọn phiên đang hoạt động", use_container_width=True):
            _clear_loaded_scope()
            owner_id = parse_uuid(st.session_state.get("frontend_owner_id", ""))
            if owner_id is None:
                st.session_state["frontend_scope_message"] = (
                    "Nhập Owner ID dạng UUID để lấy phiên hiện tại."
                )
            else:
                result = client.get("/simulation/sessions/current", params={"owner_id": owner_id})
                if result.ok and isinstance(result.data, dict):
                    _store_active_session(result.data)
                else:
                    st.session_state["frontend_scope_message"] = result.message or "Không tải được phiên."

        current_session = st.session_state.get("frontend_current_session")
        account_choices = st.session_state.get("frontend_account_choices", [])
        if isinstance(current_session, dict):
            session_id = st.session_state.get("frontend_active_session_id", "")
            st.text_input("Session ID · ACTIVE", value=session_id, disabled=True)
            if account_choices:
                st.selectbox(
                    "Account ID",
                    options=account_choices,
                    key="frontend_active_account_id",
                )
            else:
                st.caption("Phiên không có account trong response hiện tại.")
        else:
            st.text_input("Session ID", key="frontend_manual_session_id", placeholder="UUID session")
            st.text_input("Account ID", key="frontend_manual_account_id", placeholder="UUID account")
        message = st.session_state.get("frontend_scope_message")
        if message:
            st.caption(message)

        status, session_id, account_id, scope_verified = selected_scope()
        if status:
            st.caption(f"Trạng thái session: **{status}**")
        elif session_id or account_id:
            st.caption("Scope nhập tay · API sẽ xác thực quan hệ session/account.")
        else:
            st.caption("Chưa chọn session/account.")

        st.divider()
        st.markdown("**Kết nối**")
        if st.button("Kiểm tra kết nối", use_container_width=True):
            health = client.get("/health")
            st.session_state["frontend_health"] = {
                "ok": health.ok,
                "checked_at": datetime.now(UTC).isoformat(),
                "message": health.message,
            }
        health_state = st.session_state.get("frontend_health")
        if not isinstance(health_state, dict):
            st.caption("Chưa kiểm tra kết nối")
        elif health_state.get("ok"):
            st.success("Đã kết nối")
        else:
            st.error("Không thể kết nối. Vui lòng thử lại.")
        st.caption(f"Nguồn dữ liệu: **{settings.market_data_source.upper()}**")

        if not scope_verified and session_id and account_id:
            st.caption("Lệnh thường chỉ bật khi nạp được phiên ACTIVE và account thuộc phiên đó.")


def selected_scope() -> tuple[str | None, str, str, bool]:
    current = st.session_state.get("frontend_current_session")
    if isinstance(current, dict):
        session_id = str(st.session_state.get("frontend_active_session_id", "")).strip()
        account_id = str(st.session_state.get("frontend_active_account_id", "")).strip()
        account_ids = {str(item) for item in current.get("account_ids", [])}
        owner_id = parse_uuid(st.session_state.get("frontend_owner_id", ""))
        response_owner_id = parse_uuid(current.get("owner_id"))
        if (
            current.get("status") == "ACTIVE"
            and owner_id == st.session_state.get("frontend_loaded_owner_id")
            and response_owner_id == owner_id
            and session_id == str(current.get("simulation_session_id", ""))
            and account_id in account_ids
        ):
            return "ACTIVE", session_id, account_id, True
        return str(current.get("status") or "UNVERIFIED"), session_id, account_id, False
    session_id = str(st.session_state.get("frontend_manual_session_id", "")).strip()
    account_id = str(st.session_state.get("frontend_manual_account_id", "")).strip()
    return None, session_id, account_id, False


def auto_load_active_session(client: BackendClient) -> None:
    """Read the existing ACTIVE scope once before widgets render on any page."""
    if st.session_state.get("terminal_active_scope_autoloaded"):
        return
    st.session_state["terminal_active_scope_autoloaded"] = True
    if isinstance(st.session_state.get("frontend_current_session"), dict):
        return

    owner_id = parse_uuid(st.session_state.get("frontend_owner_id", ""))
    params = {"owner_id": owner_id} if owner_id is not None else None
    result = client.get("/simulation/sessions/current", params=params)
    st.session_state["terminal_active_scope_result"] = result
    if result.ok and isinstance(result.data, dict):
        # This function is called before sidebar widgets are created, so it can
        # initialize the owner selector without modifying a live widget key.
        owner = parse_uuid(result.data.get("owner_id"))
        if owner is not None:
            st.session_state["frontend_owner_id"] = str(owner)
        _store_active_session(result.data)


def _store_active_session(current_session: dict[str, Any]) -> None:
    owner_id = parse_uuid(current_session.get("owner_id"))
    accounts = current_session.get("account_ids") or []
    st.session_state["frontend_current_session"] = current_session
    st.session_state["frontend_loaded_owner_id"] = owner_id
    st.session_state["frontend_active_session_id"] = str(
        current_session.get("simulation_session_id", "")
    )
    st.session_state["frontend_account_choices"] = [str(item) for item in accounts]
    st.session_state["frontend_active_account_id"] = str(accounts[0]) if accounts else ""
    st.session_state["frontend_scope_message"] = None


def _clear_loaded_scope() -> None:
    """Drop previously loaded IDs when the owner scope changes or is reloaded."""
    for key in (
        "frontend_current_session",
        "frontend_loaded_owner_id",
        "frontend_account_choices",
        "frontend_active_session_id",
        "frontend_active_account_id",
        "frontend_manual_session_id",
        "frontend_manual_account_id",
    ):
        st.session_state.pop(key, None)
    st.session_state.pop("frontend_scope_message", None)
    st.session_state.pop("terminal_active_scope_result", None)
    st.session_state["terminal_active_scope_autoloaded"] = False


def render_topbar(page_name: str, client: BackendClient) -> None:
    settings = frontend_settings()
    status, session_id, account_id, _ = selected_scope()
    safe_session = escape(short_id(session_id)) if session_id else "Chưa chọn session"
    safe_account = escape(short_id(account_id)) if account_id else "chưa chọn"
    source = settings.market_data_source.upper()
    current_connection = client.get("/market/ssi/status") if source == "SSI" else None
    connection_data = current_connection.data if isinstance(current_connection, ApiResponse) and current_connection.ok and isinstance(current_connection.data, dict) else {}
    safe_source = source if source in {"SSI", "FAKE"} else "Chưa xác nhận"
    first, second, third, fourth = st.columns([2.0, 2.2, 2.8, 2.6])
    with first:
        st.markdown(f"<div class='top-chip blue-chip'>Tài khoản · {safe_account}</div>", unsafe_allow_html=True)
    with second:
        session_label = {"ACTIVE": "Đang hoạt động", "ARCHIVED": "Đã lưu trữ"}.get(status, "Chưa xác nhận")
        st.markdown(f"<div class='top-chip'>Phiên · {session_label}</div>", unsafe_allow_html=True)
        st.caption(safe_session)
    with third:
        st.markdown(
            f"<div class='top-chip blue-chip'>Nguồn dữ liệu · {safe_source}</div>",
            unsafe_allow_html=True,
        )
    with fourth:
        health_state = st.session_state.get("frontend_health")
        connection = "Đã kết nối" if connection_data.get("websocket_status") == "CONNECTED" or connection_data.get("rest_status") == "CONNECTED" or isinstance(health_state, dict) and health_state.get("ok") else "Chưa xác nhận"
        mode = "SIMULATION MODE" if settings.simulation_mode else "Chế độ xem"
        st.markdown(
            f"<div class='top-chip'>{mode} · {safe_source} · {connection}</div>",
            unsafe_allow_html=True,
        )
        st.caption(datetime.now(_BUSINESS_TZ).strftime("%H:%M · %d/%m/%Y") + " · giờ Việt Nam")
        if safe_source == "SSI":
            status_result = client.get("/market/ssi/status")
            status_data = status_result.data if status_result.ok and isinstance(status_result.data, dict) else {}
            st.session_state["frontend_market_capabilities"] = status_data
            rest_status = str(status_data.get("rest_status") or "UNAVAILABLE")
            ws_status = str(status_data.get("websocket_status") or "BLOCKED")
            updated = vi_timestamp(status_data.get("updated_at")) if status_data.get("updated_at") else "chưa có dữ liệu"
            ws_updated_value = status_data.get("websocket_updated_at")
            ws_updated = vi_timestamp(ws_updated_value) if ws_updated_value else "chưa có dữ liệu"
            connection_label = "Đã kết nối" if ws_status == "CONNECTED" else "Chưa xác nhận"
            st.caption(f"Dữ liệu SSI · {connection_label} · cập nhật {ws_updated}")


def render_page_intro(title: str, description: str) -> None:
    st.markdown(f"<h1 class='page-title'>{title}</h1>", unsafe_allow_html=True)
    st.markdown(f"<div class='page-subtitle'>{description}</div>", unsafe_allow_html=True)


def render_api_response_error(response: ApiResponse, *, title: str = "Dữ liệu chưa khả dụng") -> None:
    detail = response.data.get("detail") if isinstance(response, ApiResponse) and isinstance(response.data, dict) else None
    reason = detail.get("reason") if isinstance(detail, dict) else None
    if reason == "SOURCE_MISMATCH":
        st.warning("Tài khoản này sử dụng nguồn dữ liệu khác với SSI hiện tại. Chọn tài khoản phù hợp để xem dữ liệu.")
    elif isinstance(detail, str) and "requires a margin account" in detail.lower():
        st.info("Thông tin ký quỹ chỉ áp dụng cho tài khoản margin.")
    elif isinstance(response, ApiResponse) and response.status_code == 404:
        st.info("Chưa có dữ liệu cho tài khoản hoặc khoảng thời gian đã chọn.")
    else:
        st.warning("Chưa thể tải dữ liệu. Vui lòng thử lại sau.")


def render_unavailable(reason: str, *, blocked: bool = False) -> None:
    label = "Tính năng tạm thời chưa khả dụng." if blocked else "Chưa có dữ liệu."
    if "NEEDS_CALENDAR" in str(reason):
        label = "Chưa có đủ lịch thanh toán để xác định ngày đến hạn."
    st.info(label)


def display_status(value: object) -> str:
    """Translate persisted states without changing the state used for decisions."""
    return {
        "ACTIVE": "Đang hoạt động", "ARCHIVED": "Đã lưu trữ", "PENDING": "Đang chờ",
        "NEW": "Mới tạo", "PARTIALLY_FILLED": "Khớp một phần", "FILLED": "Đã khớp",
        "CANCELED": "Đã hủy", "CANCELLED": "Đã hủy", "REJECTED": "Bị từ chối",
        "EXPIRED": "Hết hạn", "TRIGGERED": "Đã kích hoạt", "SETTLED": "Đã thanh toán",
        "AVAILABLE": "Đã có dữ liệu", "UNAVAILABLE": "Chưa có dữ liệu", "BLOCKED": "Tính năng tạm thời chưa khả dụng",
        "UNKNOWN": "Chưa xác nhận", "DISABLED": "Chưa bật", "EDUCATIONAL_ONLY": "Cảnh báo và hướng dẫn",
        "FIRST_TRADING_DAY": "Ngày giao dịch đầu tiên", "HALTED": "Tạm dừng", "SUSPENDED": "Đình chỉ",
        "NORMAL": "Bình thường", "WARNING": "Cần chú ý", "RESTRICTED": "Hạn chế",
    }.get(str(value), "Chưa xác nhận")


def render_empty_table(columns: list[str], message: str = "Chưa phát sinh dữ liệu.") -> None:
    import pandas as pd

    st.caption(message)
    st.dataframe(pd.DataFrame(columns=columns), hide_index=True, use_container_width=True)


def render_exchange_rules(client: BackendClient, *, key: str, symbol: str = "") -> None:
    """Read configured rules and observed status; no exchange calculations in UI."""
    import pandas as pd

    with st.expander("Quy tắc sàn và điều kiện giao dịch", expanded=False):
        exchange = st.selectbox("Sàn giao dịch", ["HOSE", "HNX", "UPCOM"], key=f"{key}_exchange")
        signature = (exchange, business_today())
        if st.button("Làm mới quy tắc", key=f"{key}_refresh") or st.session_state.get(f"{key}_signature") != signature:
            st.session_state[f"{key}_rules"] = client.get("/market/rules", params={"exchange": exchange})
            st.session_state[f"{key}_signature"] = signature
        result = st.session_state.get(f"{key}_rules")
        if not isinstance(result, ApiResponse) or not result.ok:
            render_api_response_error(result)
            return
        rules = result.data.get("rules") or {}
        lot = (rules.get("LOT") or {}).get("value") or {}
        st.metric("Khối lượng lô chẵn", format_vi_integer(lot.get("lot_size")))
        ticks = ((rules.get("TICK") or {}).get("value") or {}).get("bands") or []
        if ticks:
            st.dataframe(pd.DataFrame([{"Giá từ": format_vi_integer(row.get("lower")), "Giá dưới": format_vi_integer(row.get("upper")) if row.get("upper") is not None else "Không giới hạn trên", "Bước giá (VND)": format_vi_integer(row.get("tick"))} for row in ticks]), hide_index=True, use_container_width=True)
        rates = ((rules.get("BAND") or {}).get("value") or {}).get("rates_by_status") or {}
        for status, rate in rates.items():
            label = {"ACTIVE": "Giao dịch thông thường", "FIRST_TRADING_DAY": "Ngày giao dịch đầu tiên"}.get(status, "Trạng thái riêng")
            st.caption(f"{label} · Biên độ {format_fraction_percent(rate)}")
        windows = ((rules.get("SESSION") or {}).get("value") or {}).get("windows") or []
        if windows:
            labels = {"CONTINUOUS": "Khớp lệnh liên tục", "ATO": "Mở cửa", "ATC": "Đóng cửa", "PLO": "Sau giờ", "PUT_THROUGH": "Thỏa thuận"}
            st.dataframe(pd.DataFrame([{"Phiên theo lịch": labels.get(row.get("state"), "Chưa xác nhận"), "Bắt đầu": row.get("start"), "Kết thúc": row.get("end")} for row in windows]), hide_index=True, use_container_width=True)
        st.caption("Lịch dự kiến và quy tắc cấu hình cần được đối chiếu với trạng thái thị trường thực tế trước giao dịch. Đấu giá chưa được bật.")
        statuses = ((rules.get("STATUS") or {}).get("value") or {}).get("allowed_statuses") or []
        if statuses:
            st.caption("Trạng thái mã được quy tắc cho phép: " + ", ".join(display_status(value) for value in statuses))
        if symbol:
            scope = (symbol, exchange)
            if st.session_state.get(f"{key}_status_scope") != scope:
                st.session_state[f"{key}_status"] = client.get(f"/market/securities/{symbol}/status")
                st.session_state[f"{key}_status_scope"] = scope
            observed = st.session_state.get(f"{key}_status")
            state = observed.data.get("market_status") if isinstance(observed, ApiResponse) and observed.ok else None
            st.caption(f"Trạng thái giao dịch của {symbol}: {display_status(state)}")


def render_ssi_observations(data: object) -> None:
    if not isinstance(data, dict) or not isinstance(data.get("ssi_observations"), dict):
        return
    observations = data["ssi_observations"]
    quote = observations.get("quote")
    trade = observations.get("trade")
    master = observations.get("master")
    if isinstance(master, dict):
        bands = master.get("fields") or {}
        columns = st.columns(3)
        for column, title, field in zip(columns, ("Tham chiếu", "Trần", "Sàn"), ("reference_price", "ceiling", "floor")):
            column.metric(title, format_vi_decimal(bands.get(field)))
    if isinstance(trade, dict):
        fields = trade.get("fields") or {}
        st.caption(f"Giá giao dịch gần nhất: {format_vi_decimal(fields.get('price'))} · Khối lượng: {format_vi_integer(fields.get('quantity'))}")
        if trade.get("timestamp_raw"):
            st.caption(f"Thời gian từ nguồn: {str(trade['timestamp_raw'])[:80]} · Múi giờ nguồn chưa xác nhận.")
    if isinstance(quote, dict):
        fields = quote.get("fields") or {}
        freshness = quote.get("freshness_status")
        label = "Vừa cập nhật" if freshness == "FRESH_RECEIPT" else "Dữ liệu phiên gần nhất"
        st.caption(f"{label} · Cập nhật {vi_timestamp(quote.get('received_at_utc'))}")
        if quote.get("received_age_seconds") is not None:
            st.caption(f"Tuổi dữ liệu: {format_vi_decimal(quote['received_age_seconds'])} giây")
        left, right = st.columns(2)
        for column, title, key in ((left, "Dư mua", "bids"), (right, "Dư bán", "asks")):
            with column:
                st.caption(title)
                rows = fields.get(key) or []
                if rows:
                    st.dataframe([{"Giá": format_vi_decimal(row.get("price")), "Khối lượng": format_vi_integer(row.get("quantity"))} for row in rows if isinstance(row, dict)], hide_index=True, use_container_width=True)
                else:
                    st.caption("Chưa có dữ liệu.")
        st.caption("Giá và khối lượng được trình bày theo giả định của hệ thống mô phỏng.")


def format_vi_integer(value: object, *, suffix: str = "") -> str:
    if value is None or isinstance(value, bool):
        return "—"
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return "—"
    formatted = f"{number:,}".replace(",", ".")
    return f"{formatted}{suffix}"


def format_vi_decimal(value: object, *, suffix: str = "") -> str:
    if value is None or isinstance(value, bool):
        return "—"
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return "—"
    if not number.is_finite():
        return "—"
    raw = format(number, ",f")
    integer, dot, fraction = raw.partition(".")
    integer = integer.replace(",", ".")
    if dot:
        fraction = fraction.rstrip("0")
    return integer + ("," + fraction if dot and fraction else "") + suffix


def format_fraction_percent(value: object) -> str:
    if value is None:
        return "—"
    try:
        # Display conversion only: API retains and returns the Decimal fraction.
        displayed = Decimal(str(value)).scaleb(2)
    except (InvalidOperation, ValueError):
        return "—"
    return format_vi_decimal(displayed, suffix="%")


def parse_decimal_text(value: str) -> Decimal:
    text = value.strip().replace(" ", "")
    if not text:
        raise ValueError("Nhập giá trị Decimal.")
    if "," in text and "." in text:
        text = text.replace(".", "").replace(",", ".")
    else:
        text = text.replace(",", ".")
    try:
        result = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError("Giá trị Decimal không hợp lệ.") from exc
    if not result.is_finite():
        raise ValueError("Giá trị Decimal phải hữu hạn.")
    return result


def parse_uuid(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return str(UUID(value.strip()))
    except (ValueError, AttributeError):
        return None


def date_period_params(start: date, end_inclusive: date) -> dict[str, str]:
    if end_inclusive < start:
        raise ValueError("Ngày kết thúc phải bằng hoặc sau ngày bắt đầu.")
    start_at = datetime.combine(start, time.min, tzinfo=_BUSINESS_TZ)
    end_exclusive = datetime.combine(end_inclusive + timedelta(days=1), time.min, tzinfo=_BUSINESS_TZ)
    return {
        "period_start": start_at.astimezone(UTC).isoformat(),
        "period_end": end_exclusive.astimezone(UTC).isoformat(),
    }


def business_today() -> date:
    return datetime.now(_BUSINESS_TZ).date()


def short_id(value: str) -> str:
    return value if len(value) <= 15 else f"{value[:8]}…{value[-4:]}"


def vi_timestamp(value: object) -> str:
    if value is None:
        return "—"
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(_BUSINESS_TZ).strftime("%d/%m/%Y %H:%M:%S")
    except ValueError:
        return str(value)


def attach_styles() -> None:
    st.markdown(
        """
        <style>
        :root { color-scheme: light; }
        @import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&display=swap');
        html, body, [class*="css"], .stApp { font-family:Inter, sans-serif; }
        .stApp { background: #F5F8FA; color: #102B3F; }
        [data-testid="stHeader"] { background: rgba(245,248,250,.96); }
        #MainMenu, footer, [data-testid="stToolbar"], [data-testid="stStatusWidget"] { visibility:hidden; }
        [data-testid="stHeader"], [data-testid="stSidebarHeader"],
        [data-testid="stSidebarCollapseButton"], [data-testid="stSidebarCollapsedControl"],
        [data-testid="stExpandSidebarButton"], [data-testid="stExpandSidebarButton"] * {
          visibility:visible !important; opacity:1 !important;
        }
        [data-testid="stSidebarCollapseButton"] button,
        [data-testid="stSidebarCollapsedControl"] button,
        [data-testid="stExpandSidebarButton"] {
          color:#16805d !important; background:#e0f6ed !important;
          border-radius:10px; border:1px solid #bde8d7;
        }
        [data-testid="stSidebarCollapseButton"] span,
        [data-testid="stExpandSidebarButton"] span { color:#16805d !important; }
        [data-testid="stSidebarCollapsedControl"], [data-testid="stExpandSidebarButton"] { position:fixed; top:10px; left:12px; z-index:999999; }
        [data-testid="stSidebar"] { background: #f7fafb; border-right: 1px solid #eaf0f1; }
        [data-testid="stSidebar"][data-collapsed="false"] { min-width:230px; max-width:260px; }
        [data-testid="stSidebar"][data-collapsed="true"] { min-width:0 !important; }
        [data-testid="stSidebarUserContent"] { padding-top:0.5rem; }
        [data-testid="stSidebar"] [data-testid="stPageLink"] a { border-radius:12px; padding:12px 14px; margin:3px 0; font-weight:650; }
        [data-testid="stSidebar"] [data-testid="stPageLink"] a[aria-current="page"] { background:linear-gradient(135deg,#5bc99b,#2da97e); color:white; }
        [data-testid="stSidebarNav"] { padding-top: 1rem; }
        [data-testid="stSidebarNav"] a { border-radius:14px; color:#102B3F; font-weight:650; margin:4px 10px; }
        [data-testid="stSidebarNav"] a[aria-current="page"] { background:linear-gradient(135deg,#5bc99b,#2da97e); color:white; box-shadow:0 5px 12px #299e7730; }
        .block-container { padding-top:2.5rem; padding-bottom:3rem; max-width:none; }
        .brand-mark { display:flex; gap:.65rem; align-items:center; color:#123e35;
          font-size:1.05rem; font-weight:800; line-height:1.02; letter-spacing:.02em; }
        .brand-mark:first-letter { color:#38b98e; font-size:1.6rem; }
        .brand-bars { display:flex; align-items:end; gap:4px; height:30px; }
        .brand-bars i { display:block; width:8px; border-radius:5px; background:#66cca1; height:16px; }
        .brand-bars i:nth-child(2) { height:23px; }.brand-bars i:nth-child(3) { height:30px; background:#35b587; }
        .sidebar-landscape { height:90px; margin-top:30px; border-radius:22px; background:radial-gradient(ellipse at 15% 100%,#b7e7d8 0 27%,transparent 28%),radial-gradient(ellipse at 90% 105%,#b0e2d6 0 35%,transparent 36%),linear-gradient(165deg,#f6fbfa,#e4f6f1); }
        .app-version { color:#718096; font-size:.75rem; padding:12px 4px; }
        .sim-badge { display:inline-block; margin-top:.8rem; padding:.35rem .7rem;
          border-radius:999px; background:#e0f6ed; color:#16805d; font-size:.7rem;
          font-weight:800; letter-spacing:.06em; }
        .eyebrow { color:#138361; font-size:.92rem; font-weight:800; padding-top:.5rem; }
        .top-chip { display:inline-block; border-radius:999px; padding:.55rem .9rem;
          background:#e5f5ed; color:#176349; font-size:.78rem; font-weight:700; }
        .blue-chip { background:#edf4fc; color:#315a81; }
        .page-title { color:#073D35; font-size:2rem; font-weight:800; margin:.3rem 0 0 0; }
        .page-subtitle { color:#718096; margin:.15rem 0 1.1rem 0; }
        [data-testid="stMetric"] { background:#fff; border:1px solid #edf3f1;
          border-radius:18px; padding:1rem 1.1rem; box-shadow:0 5px 18px rgba(35,74,65,.04); }
        [data-testid="stMetricLabel"] { color:#5d7077; }
        div[data-testid="stVerticalBlockBorderWrapper"] { border-color:#e8f0ed; border-radius:16px; background:white; box-shadow:0 4px 16px rgba(16,43,63,.06); }
        .stButton > button { border-radius:12px; border-color:#dcece6; font-weight:600; }
        .stButton > button[kind="primary"] { background:#35B587; border-color:#35B587; }
        [data-testid="stDataFrame"] { border-radius:14px; overflow:hidden; }
        [data-testid="stExpander"] { background:white; border:1px solid #edf2f4; border-radius:16px; }
        [data-testid="stTabs"] button { font-weight:600; }
        @media(max-width:800px) { .block-container { padding-top:1rem; } .page-title {font-size:1.6rem;} }
        </style>
        """,
        unsafe_allow_html=True,
    )
