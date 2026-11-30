"""Shared, API-only Streamlit helpers. This module never imports the core engine or DB."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from html import escape
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
import tomllib
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID
from zoneinfo import ZoneInfo

import httpx
import streamlit as st
from pydantic import Field, field_validator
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

    @field_validator("market_data_source")
    @classmethod
    def normalize_source(cls, value: str) -> str:
        source = value.strip().upper()
        return "SSI" if source == "SSI_REALTIME" else source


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
        """Reuse identical reads only during one render, never stale across reruns.

        Auto-refreshing fragments rerun without a full page run, so each of them calls this first; otherwise
        they would keep showing the reads cached by the last full page run."""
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
        timeout: float | None = None,
    ) -> ApiResponse:
        return self._request("POST", path, params=params, json_body=json_body, timeout=timeout)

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
        timeout: float | None = None,
    ) -> ApiResponse:
        if method != "GET":
            self._render_reads.clear()
        try:
            response = self._client.request(
                method,
                path,
                params=params,
                json=json_body,
                timeout=httpx.Timeout(timeout, connect=3.0) if timeout else httpx.USE_CLIENT_DEFAULT,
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
            "<div class='brand-mark'><span class='brand-bars'><i></i><i></i><i></i></span>"
            "<span class='brand-text'>TRADING<br>SIMULATOR</span></div>"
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
            with (_PROJECT_ROOT / "pyproject.toml").open("rb") as metadata:
                app_version = tomllib.load(metadata)["project"]["version"]
        st.markdown(
            f"<div class='sidebar-landscape'>{_SIDEBAR_LANDSCAPE_SVG}</div>"
            f"<div class='app-version'>v{escape(app_version)}</div>",
            unsafe_allow_html=True,
        )


def _render_scope_controls(client: BackendClient) -> None:
    settings = frontend_settings()
    if True:
        st.text_input(
            "Mã chủ phiên (nếu có nhiều phiên)",
            key="frontend_owner_selection",
            on_change=_clear_loaded_scope,
        )
        if st.button("Chọn phiên đang hoạt động", use_container_width=True):
            _clear_loaded_scope()
            selection = st.session_state.get("frontend_owner_selection", "").strip()
            owner_id = parse_uuid(selection)
            if selection and owner_id is None:
                st.session_state["frontend_scope_message"] = (
                    "Mã chủ phiên không hợp lệ."
                )
            else:
                params = {"owner_id": owner_id} if owner_id else None
                result = client.get("/simulation/sessions/current", params=params)
                if result.ok and isinstance(result.data, dict):
                    st.session_state["frontend_owner_id"] = parse_uuid(result.data.get("owner_id"))
                    _store_active_session(result.data)
                else:
                    st.session_state["frontend_scope_message"] = "Chưa tải được phiên mô phỏng phù hợp."

        current_session = st.session_state.get("frontend_current_session")
        account_choices = st.session_state.get("frontend_account_choices", [])
        if isinstance(current_session, dict):
            session_id = st.session_state.get("frontend_active_session_id", "")
            st.caption(f"Phiên đang hoạt động · {short_id(session_id)}")
            if account_choices:
                st.selectbox(
                    "Tài khoản mô phỏng",
                    options=account_choices,
                    key="frontend_active_account_id",
                    format_func=short_id,
                )
            else:
                st.caption("Phiên này chưa có tài khoản.")
        else:
            st.text_input("Mã phiên", key="frontend_manual_session_id")
            st.text_input("Mã tài khoản", key="frontend_manual_account_id")
        message = st.session_state.get("frontend_scope_message")
        if message:
            st.caption(message)

        status, session_id, account_id, scope_verified = selected_scope()
        if status:
            st.caption(f"Trạng thái phiên · **{display_status(status)}**")
        elif session_id or account_id:
            st.caption("Đang dùng mã phiên và mã tài khoản đã nhập.")
        else:
            st.caption("Chưa chọn phiên và tài khoản.")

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
            st.caption("Chọn một tài khoản thuộc phiên đang hoạt động để quản lý lệnh.")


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
        "frontend_owner_id",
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


_ICONS = {
    "user": '<svg viewBox="0 0 24 24"><circle cx="12" cy="8" r="4"/><path d="M4 21c0-4 3.6-6.5 8-6.5s8 2.5 8 6.5"/></svg>',
    "calendar": '<svg viewBox="0 0 24 24"><rect x="3.5" y="5" width="17" height="15.5" rx="2.5"/><path d="M8 3v4M16 3v4M3.5 10h17"/></svg>',
    "database": '<svg viewBox="0 0 24 24"><ellipse cx="12" cy="6" rx="7.5" ry="3"/><path d="M4.5 6v6c0 1.7 3.4 3 7.5 3s7.5-1.3 7.5-3V6M4.5 12v6c0 1.7 3.4 3 7.5 3s7.5-1.3 7.5-3v-6"/></svg>',
    "bell": '<svg viewBox="0 0 24 24"><path d="M6 16V11a6 6 0 0 1 12 0v5l1.5 2h-15z"/><path d="M10 20.5a2 2 0 0 0 4 0"/></svg>',
    "chevron": '<svg viewBox="0 0 24 24"><path d="M7 10l5 5 5-5"/></svg>',
    "chart": '<svg viewBox="0 0 24 24" class="solid"><rect x="3" y="13" width="4.5" height="8" rx="1.5"/><rect x="9.75" y="8" width="4.5" height="13" rx="1.5"/><rect x="16.5" y="3" width="4.5" height="18" rx="1.5"/></svg>',
    "swap": '<svg viewBox="0 0 24 24"><path d="M4 8h14l-4-4M20 16H6l4 4"/></svg>',
    "wallet": '<svg viewBox="0 0 24 24"><rect x="3" y="6.5" width="18" height="13.5" rx="2.5"/><path d="M8 6.5V4.5h8v2M3 12h18"/></svg>',
    "analytics": '<svg viewBox="0 0 24 24"><path d="M4 20V10M10 20V4M16 20v-7M22 20H2"/></svg>',
    "shield": '<svg viewBox="0 0 24 24"><path d="M12 3l7.5 3v5.5c0 4.6-3.2 8.3-7.5 9.5-4.3-1.2-7.5-4.9-7.5-9.5V6z"/><path d="M9 12l2 2 4-4"/></svg>',
    "list": '<svg viewBox="0 0 24 24"><path d="M9 6h11M9 12h11M9 18h11"/><circle cx="4.5" cy="6" r="1"/><circle cx="4.5" cy="12" r="1"/><circle cx="4.5" cy="18" r="1"/></svg>',
    "coins": '<svg viewBox="0 0 24 24"><ellipse cx="9" cy="7" rx="6" ry="3"/><path d="M3 7v4c0 1.7 2.7 3 6 3s6-1.3 6-3V7"/><path d="M9 17c0 1.7 2.7 3 6 3s6-1.3 6-3v-4c0-1.7-2.7-3-6-3"/></svg>',
    "clock": '<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="8.5"/><path d="M12 7.5V12l3 2"/></svg>',
    "pie": '<svg viewBox="0 0 24 24"><path d="M12 3a9 9 0 1 0 9 9h-9z"/><path d="M15 3.5A9 9 0 0 1 20.5 9H15z"/></svg>',
    "filter": '<svg viewBox="0 0 24 24"><path d="M4 5h16l-6 7.5V19l-4-2v-4.5z"/></svg>',
    "bulb": '<svg viewBox="0 0 24 24"><path d="M9 18h6M10 21h4M12 3a6 6 0 0 0-3.5 10.9c.6.5 1 1.2 1 2.1h5c0-.9.4-1.6 1-2.1A6 6 0 0 0 12 3z"/></svg>',
    "book": '<svg viewBox="0 0 24 24"><path d="M12 6.5C10 5 7 4.5 3 5v14c4-.5 7 0 9 1.5 2-1.5 5-2 9-1.5V5c-4-.5-7 0-9 1.5zM12 6.5v14"/></svg>',
}

_PAGE_ICONS = {
    "Market Watch": "chart",
    "Trading Terminal": "swap",
    "Portfolio": "wallet",
    "Analytics": "analytics",
    "Execution Analytics": "analytics",
    "Learning": "book",
}

_SIDEBAR_LANDSCAPE_SVG = (
    '<svg viewBox="0 0 240 200" preserveAspectRatio="xMidYMax slice" aria-hidden="true">'
    '<g fill="#cfeee2" opacity=".75">'
    '<rect x="150" y="70" width="6" height="22" rx="2"/><rect x="152.5" y="62" width="1" height="38"/>'
    '<rect x="172" y="52" width="6" height="26" rx="2"/><rect x="174.5" y="44" width="1" height="42"/>'
    '<rect x="194" y="40" width="6" height="20" rx="2"/><rect x="196.5" y="30" width="1" height="38"/>'
    '<rect x="128" y="88" width="6" height="18" rx="2"/><rect x="130.5" y="80" width="1" height="32"/>'
    '</g>'
    '<path d="M0 130 C60 95 120 120 170 105 S230 95 240 100 V200 H0Z" fill="#dff3ea"/>'
    '<path d="M0 160 C50 130 110 150 160 140 S220 130 240 138 V200 H0Z" fill="#c4e9d8"/>'
    '<path d="M0 185 C70 165 140 182 240 170 V200 H0Z" fill="#a9dcc3"/>'
    '<rect x="38" y="138" width="5" height="34" rx="2" fill="#7a5c3e"/>'
    '<circle cx="40.5" cy="128" r="20" fill="#6cbf6a"/><circle cx="30" cy="136" r="12" fill="#5fb15e"/>'
    '<circle cx="52" cy="134" r="13" fill="#7ccc76"/>'
    '</svg>'
)


def icon(name: str) -> str:
    return f"<span class='ts-icon'>{_ICONS.get(name, '')}</span>"


def render_topbar(page_name: str, client: BackendClient) -> None:
    settings = frontend_settings()
    status, session_id, account_id, _ = selected_scope()
    current = st.session_state.get("frontend_current_session")
    session_name = None
    if isinstance(current, dict) and current.get("created_at"):
        try:
            created = datetime.fromisoformat(str(current["created_at"]).replace("Z", "+00:00"))
            if created.tzinfo is None:
                created = created.replace(tzinfo=UTC)
            session_name = f"SIM-{created.astimezone(_BUSINESS_TZ):%Y%m%d}"
        except ValueError:
            session_name = None
    session_label = escape(session_name) if session_name else (
        escape(short_id(session_id)) if session_id else "Chưa chọn phiên"
    )
    account_label = escape(short_id(account_id)) if account_id else "Chưa chọn"
    source = settings.market_data_source.upper()
    source_label = {"SSI": "SSI Realtime", "SSI_REALTIME": "SSI Realtime", "SQLITE_HISTORICAL": "SQLite lịch sử"}.get(source, source)
    connected = False
    clock_at = datetime.now(_BUSINESS_TZ)
    clock_note = "Giờ Việt Nam"
    if source == "SQLITE_HISTORICAL":
        market = client.get("/market/sessions")
        data = market.data if market.ok and isinstance(market.data, dict) else {}
        st.session_state["frontend_market_sessions"] = data
        connected = market.ok
        if data.get("as_of"):
            try:
                clock_at = datetime.fromisoformat(str(data["as_of"]).replace("Z", "+00:00")).astimezone(_BUSINESS_TZ)
                clock_note = "Đồng hồ mô phỏng"
            except ValueError:
                pass
    else:
        status_result = client.get("/market/ssi/status")
        data = status_result.data if status_result.ok and isinstance(status_result.data, dict) else {}
        st.session_state["frontend_market_capabilities"] = data
        connected = "CONNECTED" in (data.get("websocket_status"), data.get("rest_status"))
    session_status = f" ({escape(status)})" if status else ""
    session_class = "chip-green" if status == "ACTIVE" else "chip-muted"
    avatar = escape((account_id[:1] or "S").upper()) if account_id else "S"
    connection_title = "Đã kết nối dữ liệu" if connected else "Chưa xác nhận kết nối dữ liệu"
    left_html = (
        "<div class='ts-topbar ts-topbar-split'><div class='ts-topbar-left'>"
        "<div class='ts-chip chip-outline' title='Đổi tài khoản trong “Thiết lập phiên mô phỏng” ở thanh bên'>"
        f"{icon('user')}<span>Tài khoản cơ sở: <b>{account_label}</b></span>{icon('chevron')}</div>"
        f"<div class='ts-chip {session_class}'>{icon('calendar')}<span>Phiên: {session_label}{session_status}</span></div>"
        f"<div class='ts-chip chip-soft' title='{connection_title}'>{icon('database')}<span>Nguồn dữ liệu: {escape(source_label)}</span>"
        f"<i class='ts-conn {'on' if connected else 'off'}'></i></div>"
        "</div></div>"
    )
    right_html = (
        "<div class='ts-topbar ts-topbar-split ts-topbar-end'><div class='ts-topbar-right'>"
        f"<div class='ts-clock' title='{clock_note}'>{clock_at:%H:%M:%S}<span class='sep'></span>{clock_at:%d/%m/%Y}</div>"
        f"<div class='ts-avatar'>{avatar}</div></div></div>"
    )
    left, bell, right = st.columns([7.2, 0.9, 2.2], vertical_alignment="center", gap="small")
    left.markdown(left_html, unsafe_allow_html=True)
    with bell:
        render_notification_center(client)
    right.markdown(right_html, unsafe_allow_html=True)
    st.markdown("<div class='ts-topbar-rule'></div>", unsafe_allow_html=True)


# ---------------------------------------------------------------- Order notifications

_NOTIFY_ICONS = {
    "ORDER_PLACED": ":material/receipt_long:", "ORDER_FILLED": ":material/task_alt:",
    "ORDER_PARTIALLY_FILLED": ":material/pie_chart:", "ORDER_AMENDED": ":material/edit:",
    "ORDER_CANCELED": ":material/cancel:", "ORDER_AUTO_CANCELED": ":material/schedule:",
    "ORDER_HIDDEN": ":material/visibility_off:", "ORDER_REJECTED": ":material/error:",
    "SETTLED_T2": ":material/account_balance:", "ORDER_AUCTION_FILLED": ":material/gavel:",
    "ORDER_AUCTION_EXPIRED": ":material/timer_off:", "ORDER_MTL_CONVERTED": ":material/swap_horiz:",
    "ORDER_MTL_CANCELED": ":material/cancel:",
}
_TYPE_LABELS = {"LIMIT": "LO", "ATO": "ATO", "ATC": "ATC", "MTL": "MTL"}
_SIDE_LABELS = {"BUY": "MUA", "SELL": "BÁN"}


def _notification_scope() -> tuple[str, str] | None:
    _, session_id, account_id, verified = selected_scope()
    if not verified or not parse_uuid(session_id) or not parse_uuid(account_id):
        return None
    return session_id, account_id


def _notification_time(value: object) -> str:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return "—"
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(_BUSINESS_TZ).strftime("%H:%M:%S %d/%m")


def notification_text(item: dict[str, Any]) -> str:
    """Mã, chiều, giá, khối lượng, thời gian, trạng thái, phần còn chờ và lý do."""
    side = _SIDE_LABELS.get(str(item.get("side")), str(item.get("side") or ""))
    order_type = _TYPE_LABELS.get(str(item.get("order_type")), "") if item.get("order_type") else ""
    parts = [f"**{item.get('title')}**", f"{side} {order_type} {item.get('symbol') or ''}".replace("  ", " ").strip()]
    if item.get("quantity") is not None:
        parts.append(f"KL {format_vi_integer(item.get('quantity'))}")
    if item.get("price") is not None:
        parts.append(f"giá {format_vi_integer(item.get('price'))}")
    if item.get("kind") in {"ORDER_PLACED", "ORDER_PARTIALLY_FILLED", "ORDER_AMENDED", "ORDER_MTL_CONVERTED"}:
        parts.append(f"còn chờ {format_vi_integer(item.get('remaining'))}")
    parts.append(display_status(item.get("status")))
    parts.append(_notification_time(item.get("at")))
    text = " · ".join(part for part in parts if part)
    if item.get("reason"):
        text += f"  \nLý do: {item.get('reason')}"
    return text


def toast_failure(title: str, response: object) -> None:
    """Immediate client-side toast for a failed action (nothing was committed)."""
    reason = None
    if isinstance(response, ApiResponse):
        detail = response.data.get("detail") if isinstance(response.data, dict) else None
        reason = detail.get("reason") if isinstance(detail, dict) else detail or response.message
    st.toast(f"**{title}**  \nLý do: {reason or 'không xác định'}", icon=":material/error:", duration=5)


def _load_notifications(client: BackendClient, scope: tuple[str, str]) -> dict[str, Any]:
    session_id, account_id = scope
    result = client.get(f"/trading/sessions/{session_id}/accounts/{account_id}/notifications", params={"limit": 50})
    return result.data if result.ok and isinstance(result.data, dict) else {}


@st.fragment(run_every=3.0)
def _notification_poller(client: BackendClient) -> None:
    """Toast new committed notifications every 3 s without reloading the page.

    Seen keys are kept per (session, account); the first poll of a browser session
    only records existing keys, so refresh/reconnect never replays old toasts.
    """
    client.begin_render()  # fragment rerun: read fresh notifications, not the last full page run's cache
    scope = _notification_scope()
    if scope is None:
        return
    data = _load_notifications(client, scope)
    items = data.get("items") or []
    seen_key = f"notify_seen::{scope[0]}::{scope[1]}"
    seen = st.session_state.get(seen_key)
    if seen is None:
        st.session_state[seen_key] = {item["key"] for item in items}
    else:
        for item in reversed(items):
            if item["key"] in seen:
                continue
            seen.add(item["key"])
            st.toast(notification_text(item), icon=_NOTIFY_ICONS.get(item.get("kind"), ":material/notifications:"),
                     duration=5)
    unread = int(data.get("unread_count") or 0)
    st.session_state["notify_unread"] = unread
    if unread:
        st.markdown(f"<div class='ts-bell-badge'>{min(unread, 99)}{'+' if unread > 99 else ''}</div>",
                    unsafe_allow_html=True)


def render_notification_center(client: BackendClient) -> None:
    """Shared bell for all pages: unread badge, history, mark read, dismiss."""
    scope = _notification_scope()
    with st.popover("", icon=":material/notifications:", help="Thông báo lệnh", key="notify_bell"):
        if scope is None:
            st.caption("Chọn phiên và tài khoản mô phỏng để xem thông báo.")
        else:
            _notification_panel(client, scope)
    _notification_poller(client)


@st.fragment
def _notification_panel(client: BackendClient, scope: tuple[str, str]) -> None:
    session_id, account_id = scope
    data = _load_notifications(client, scope)
    items = data.get("items") or []
    root = f"/trading/sessions/{session_id}/accounts/{account_id}/notifications/state"
    st.markdown(f"<div class='ts-notify-head'><b>Thông báo lệnh</b><span>{int(data.get('unread_count') or 0)} chưa đọc</span></div>",
                unsafe_allow_html=True)
    if data.get("state_status") == "SCHEMA_UPGRADE_REQUIRED":
        st.caption("Cần nâng cấp database (alembic upgrade head) để lưu trạng thái đã đọc/đã xóa.")
    left, right = st.columns(2)
    if left.button("Đánh dấu tất cả đã đọc", key="notify_read_all", use_container_width=True, disabled=not items):
        response = client.post(root, json_body={"action": "read_all", "keys": []})
        if not response.ok:
            toast_failure("Chưa đánh dấu được", response)
        st.rerun(scope="fragment")
    if right.button("Làm mới", key="notify_refresh", use_container_width=True):
        st.rerun(scope="fragment")
    if not items:
        st.caption("Chưa có thông báo.")
        return
    for item in items[:30]:
        text_col, read_col, dismiss_col = st.columns([7, 1, 1], vertical_alignment="center")
        unread_class = "" if item.get("read") else " unread"
        text_col.markdown(f"<div class='ts-notify-item{unread_class}'>{escape_markdown_html(notification_text(item))}</div>",
                          unsafe_allow_html=True)
        if not item.get("read") and read_col.button("", icon=":material/done:", key=f"notify_read_{item['key']}",
                                                    help="Đánh dấu đã đọc"):
            client.post(root, json_body={"action": "read", "keys": [item["key"]]})
            st.rerun(scope="fragment")
        if dismiss_col.button("", icon=":material/close:", key=f"notify_dismiss_{item['key']}",
                              help="Xóa khỏi danh sách (không xóa dữ liệu lệnh)"):
            client.post(root, json_body={"action": "dismiss", "keys": [item["key"]]})
            st.rerun(scope="fragment")


def escape_markdown_html(text: str) -> str:
    """Render the toast text (with **bold** and line break) as safe HTML."""
    safe = escape(text)
    while "**" in safe:
        safe = safe.replace("**", "<b>", 1).replace("**", "</b>", 1)
    return safe.replace("  \n", "<br>")


def card(key: str):
    """White rounded card used by every page (styled through the ``st-key-card_*`` class)."""
    return st.container(key=f"card_{key}")


def section_title(title: str, icon_name: str = "chart", *, note: str | None = None) -> None:
    note_html = f"<span class='mw-link'>{escape(note)}</span>" if note else ""
    st.markdown(
        f"<div class='mw-card-title'>{icon(icon_name)}{escape(title)}{note_html}</div>",
        unsafe_allow_html=True,
    )


def status_strip(items: list[tuple[str, str, str]]) -> None:
    """Row of status pills: (label, value, tone) with tone in ok/warn/off."""
    html = "".join(
        f"<span class='ts-status {escape(tone)}'><i></i>{escape(label)}: <b>{escape(value)}</b></span>"
        for label, value, tone in items
    )
    st.markdown(f"<div class='ts-status-row'>{html}</div>", unsafe_allow_html=True)


def render_page_intro(title: str, description: str) -> None:
    glyph = _ICONS.get(_PAGE_ICONS.get(title, "chart"), _ICONS["chart"])
    st.markdown(
        f"<div class='ts-page-head'><div class='ts-page-icon'>{glyph}</div>"
        f"<div><h1 class='page-title'>{escape(title)}</h1>"
        f"<div class='page-subtitle'>{escape(description)}</div></div></div>",
        unsafe_allow_html=True,
    )


def render_api_response_error(response: ApiResponse, *, title: str = "Dữ liệu chưa khả dụng") -> None:
    detail = response.data.get("detail") if isinstance(response, ApiResponse) and isinstance(response.data, dict) else None
    reason = detail.get("reason") if isinstance(detail, dict) else None
    if reason == "SOURCE_MISMATCH":
        st.warning("Tài khoản này sử dụng nguồn dữ liệu khác với SSI hiện tại. Chọn tài khoản phù hợp để xem dữ liệu.")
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
        "EXPIRED": "Hết hạn", "SETTLED": "Đã thanh toán",
        "AVAILABLE": "Đã có dữ liệu", "UNAVAILABLE": "Chưa có dữ liệu", "BLOCKED": "Tính năng tạm thời chưa khả dụng",
        "UNKNOWN": "Chưa xác nhận", "DISABLED": "Chưa bật",
        "FIRST_TRADING_DAY": "Ngày giao dịch đầu tiên", "HALTED": "Tạm dừng", "SUSPENDED": "Đình chỉ",
        "NORMAL": "Bình thường", "WARNING": "Cần chú ý", "RESTRICTED": "Hạn chế",
    }.get(str(value), "Chưa xác nhận")


def render_empty_table(columns: list[str], message: str = "Chưa phát sinh dữ liệu.") -> None:
    import pandas as pd

    st.caption(message)
    st.dataframe(pd.DataFrame(columns=columns), hide_index=True, use_container_width=True)


def render_exchange_rules(client: BackendClient, *, key: str, symbol: str = "", on_date: date | None = None) -> None:
    """Read configured rules and observed status; no exchange calculations in UI."""
    import pandas as pd

    with st.expander("Quy tắc sàn và điều kiện giao dịch", expanded=False):
        exchange = "HOSE"
        day = on_date or business_today()
        signature = (exchange, day)
        if st.button("Làm mới quy tắc", key=f"{key}_refresh") or st.session_state.get(f"{key}_signature") != signature:
            st.session_state[f"{key}_rules"] = client.get("/market/rules", params={"exchange": exchange, "on_date": day.isoformat()})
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
            scope = (symbol, exchange, day)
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
        label = (
            "Dữ liệu lịch sử đã cũ" if freshness == "STALE"
            else "Dữ liệu lịch sử" if freshness == "HISTORICAL"
            else "Vừa cập nhật" if freshness == "FRESH_RECEIPT" else "Dữ liệu phiên gần nhất"
        )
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
        displayed = Decimal(str(value)).scaleb(2).quantize(Decimal("0.01")).normalize()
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
    st.markdown(f"<style>{_APP_CSS}</style>", unsafe_allow_html=True)


_APP_CSS = """
/* Auto-refresh (fragments) and button reruns: keep content steady instead of fading it while it re-renders. */
[data-stale="true"] { opacity:1 !important; transition:none !important; }
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&display=swap');
:root {
  color-scheme: light;
  --ts-green:#2FA97A; --ts-green-2:#35B587; --ts-green-soft:#E3F5EC; --ts-green-ink:#16805D;
  --ts-red:#E5484D; --ts-red-soft:#FDECEC; --ts-amber:#E3A008; --ts-violet:#C026D3;
  --ts-ink:#0F2A3A; --ts-muted:#6B7C85; --ts-line:#E7EFEC; --ts-bg:#F6F9F8;
  --ts-shadow:0 6px 22px rgba(16,43,63,.06);
}
html, body, [class*="css"], .stApp, .stApp button, .stApp input { font-family:Inter, system-ui, sans-serif; }
.stApp { background:var(--ts-bg); color:var(--ts-ink); }
#MainMenu, footer, [data-testid="stToolbar"], [data-testid="stStatusWidget"], [data-testid="stDecoration"] { visibility:hidden; }
[data-testid="stHeader"] { background:transparent; height:0; }
[data-testid="stSidebarCollapseButton"], [data-testid="stExpandSidebarButton"],
[data-testid="stSidebarCollapsedControl"] { visibility:visible !important; opacity:1 !important; }
[data-testid="stExpandSidebarButton"], [data-testid="stSidebarCollapsedControl"] { position:fixed; top:12px; left:12px; z-index:999999; }
[data-testid="stExpandSidebarButton"], [data-testid="stSidebarCollapseButton"] button {
  color:var(--ts-green-ink) !important; background:var(--ts-green-soft) !important; border-radius:10px; border:1px solid #c7ead9;
}
.block-container { padding:1.1rem 1.6rem 3rem 1.6rem; max-width:none; }

/* ---------- Sidebar ---------- */
[data-testid="stSidebar"] { background:linear-gradient(180deg,#FBFDFC 0%,#F3FAF6 100%); border-right:1px solid var(--ts-line); }
[data-testid="stSidebar"][data-collapsed="false"] { min-width:272px !important; max-width:272px !important; width:272px !important; }
[data-testid="stSidebarHeader"] { height:2.2rem; padding:0 .5rem; }
[data-testid="stSidebarUserContent"] { padding:0 .85rem 0 .85rem !important; display:flex; flex-direction:column; min-height:calc(100vh - 2.4rem); }
[data-testid="stSidebarUserContent"] > div { flex:1; display:flex; flex-direction:column; }
.brand-mark { display:flex; gap:.7rem; align-items:center; color:#102B3F; padding:.1rem .3rem 0 .3rem; }
.brand-text { font-size:1.15rem; font-weight:800; line-height:1.08; letter-spacing:.01em; }
.brand-bars { display:flex; align-items:flex-end; gap:4px; height:34px; }
.brand-bars i { display:block; width:8px; border-radius:3px; background:#7BD3AA; height:16px; }
.brand-bars i:nth-child(2) { height:24px; background:#52C291; }
.brand-bars i:nth-child(3) { height:34px; background:var(--ts-green); }
.sim-badge { display:inline-block; margin:.75rem 0 1.4rem 2.2rem; padding:.3rem .75rem; border-radius:999px;
  background:var(--ts-green-soft); color:var(--ts-green-ink); font-size:.68rem; font-weight:700; letter-spacing:.02em; white-space:nowrap; }
[data-testid="stSidebar"] [data-testid="stPageLink"] a {
  border-radius:12px; padding:.7rem .95rem; margin:0; gap:.75rem; background:transparent; }
[data-testid="stSidebar"] [data-testid="stPageLink"] a [data-testid="stIconMaterial"] { font-size:1.35rem; color:#3B4C57; }
[data-testid="stSidebar"] [data-testid="stPageLink"] a[aria-current="page"] [data-testid="stIconMaterial"] { color:#fff; }
[data-testid="stSidebar"] [data-testid="stVerticalBlock"] { gap:.35rem; }
[data-testid="stSidebar"] [data-testid="stPageLink"] a p,
[data-testid="stSidebar"] [data-testid="stPageLink"] a span { color:#102B3F; font-weight:600; font-size:.95rem; }
[data-testid="stSidebar"] [data-testid="stPageLink"] a:hover { background:#EAF6F0; }
[data-testid="stSidebar"] [data-testid="stPageLink"] a[aria-current="page"] {
  background:linear-gradient(135deg,#46BE8E,#2C9F73); box-shadow:0 8px 18px rgba(44,159,115,.28); }
[data-testid="stSidebar"] [data-testid="stPageLink"] a[aria-current="page"] p,
[data-testid="stSidebar"] [data-testid="stPageLink"] a[aria-current="page"] span { color:#fff !important; }
[data-testid="stSidebar"] [data-testid="stExpander"] { margin-top:1rem; background:rgba(255,255,255,.7); }
.sidebar-landscape { margin:1.2rem -.85rem 0 -.85rem; height:190px; overflow:hidden; }
.sidebar-landscape svg { width:100%; height:100%; display:block; }
.app-version { color:#7C8C94; font-size:.78rem; padding:.4rem .3rem .6rem .3rem; }

/* ---------- Top bar ---------- */
.ts-icon { display:inline-flex; width:18px; height:18px; flex:none; }
.ts-icon svg, .ts-page-icon svg { width:100%; height:100%; fill:none; stroke:currentColor; stroke-width:1.8; stroke-linecap:round; stroke-linejoin:round; }
.ts-icon svg.solid, .ts-page-icon svg.solid { fill:currentColor; stroke:none; }
.ts-topbar { display:flex; align-items:center; justify-content:space-between; gap:1rem; flex-wrap:wrap;
  padding:.1rem 0 .9rem 0; border-bottom:1px solid var(--ts-line); margin-bottom:1rem; }
.ts-topbar-left, .ts-topbar-right { display:flex; align-items:center; gap:.7rem; flex-wrap:wrap; }
.ts-chip { display:inline-flex; align-items:center; gap:.5rem; height:38px; padding:0 1rem; border-radius:999px;
  font-size:.86rem; font-weight:500; color:var(--ts-ink); white-space:nowrap; }
.ts-chip b { font-weight:600; }
.chip-outline { background:#fff; border:1px solid #DDE7E3; }
.chip-outline .ts-icon:last-child { width:16px; height:16px; color:#5B6B73; margin-left:.4rem; }
.chip-green { background:var(--ts-green-soft); color:#127452; font-weight:600; }
.chip-muted { background:#EEF2F4; color:#4F6470; }
.chip-soft { background:#F1F4F5; color:#24394A; }
.ts-icon-btn { position:relative; width:38px; height:38px; display:grid; place-items:center; border-radius:50%; color:#3B4C57; }
.ts-icon-btn .ts-icon { width:21px; height:21px; }
.ts-icon-btn.has-dot::after { content:""; position:absolute; top:8px; right:9px; width:8px; height:8px; border-radius:50%; background:var(--ts-red); border:2px solid var(--ts-bg); }
.ts-clock { color:#5B6B73; font-size:.9rem; font-variant-numeric:tabular-nums; display:flex; align-items:center; gap:.7rem; }
.ts-clock .sep { width:1px; height:16px; background:#D3DDD9; }
.ts-avatar { width:38px; height:38px; border-radius:50%; display:grid; place-items:center; color:#fff; font-weight:700;
  background:linear-gradient(135deg,#46BE8E,#2C9F73); }

/* ---------- Page heading ---------- */
.ts-page-head { display:flex; align-items:center; gap:1rem; margin:.2rem 0 1.1rem 0; }
.ts-page-icon { width:54px; height:54px; border-radius:14px; background:#fff; box-shadow:var(--ts-shadow);
  border:1px solid var(--ts-line); color:var(--ts-green); display:grid; place-items:center; padding:13px; }
.page-title { color:#0B3B31; font-size:1.85rem !important; font-weight:800 !important; margin:0 !important; padding:0 !important; line-height:1.2 !important; }
.page-subtitle { color:var(--ts-muted); font-size:.9rem; margin-top:.15rem; }

/* ---------- Cards / widgets ---------- */
div[data-testid="stVerticalBlockBorderWrapper"], .stVerticalBlock[class*="st-key-card"] {
  border:1px solid var(--ts-line) !important; border-radius:18px !important; background:#fff; box-shadow:var(--ts-shadow); }
.stVerticalBlock[class*="st-key-card"] { padding:1.05rem 1.2rem !important; }
[data-testid="stMetric"] { background:#fff; border:1px solid var(--ts-line); border-radius:16px; padding:.9rem 1.05rem; box-shadow:var(--ts-shadow); }
[data-testid="stMetricLabel"] { color:#5d7077; }
.stButton > button, .stFormSubmitButton > button, [data-testid="stPopover"] button {
  border-radius:12px; border-color:#DDE7E3; font-weight:600; background:#fff; }
.stButton > button[kind="primary"], .stFormSubmitButton > button[kind="primary"] { background:var(--ts-green); border-color:var(--ts-green); color:#fff; }
[data-testid="stDataFrame"] { border-radius:14px; overflow:hidden; }
[data-testid="stExpander"] { background:#fff; border:1px solid var(--ts-line); border-radius:16px; }
[data-testid="stExpander"] details { border:none; }
[data-testid="stTabs"] button { font-weight:600; }
.stTextInput input { border-radius:999px; }
div[data-baseweb="input"] { border-radius:999px; background:#fff; border-color:#DDE7E3; }
[data-testid="stButtonGroup"] { flex-wrap:nowrap; }
[data-testid="stButtonGroup"] [role="radiogroup"] { gap:.4rem; flex-wrap:nowrap; overflow:visible; }
[data-testid="stButtonGroup"] button { border-radius:999px !important; white-space:nowrap; border:1px solid #E1E9E6 !important; background:#fff;
  padding:.35rem 1rem; min-height:38px; font-weight:500; color:#41535E; box-shadow:0 2px 6px rgba(16,43,63,.05); }
[data-testid="stButtonGroup"] button[kind$="Active"], [data-testid="stButtonGroup"] button[aria-checked="true"],
[data-testid="stButtonGroup"] button[aria-pressed="true"] {
  background:linear-gradient(135deg,#46BE8E,#2C9F73) !important; color:#fff !important; border-color:transparent !important; }
[data-testid="stButtonGroup"] button[kind$="Active"] *, [data-testid="stButtonGroup"] button[aria-checked="true"] *,
[data-testid="stButtonGroup"] button[aria-pressed="true"] * { color:#fff !important; }

/* ---------- Market Watch ---------- */
.mw-index { position:relative; background:#fff; border:1px solid var(--ts-line); border-radius:18px; box-shadow:var(--ts-shadow);
  padding:1rem 1.2rem .2rem 1.2rem; height:128px; overflow:hidden; }
.mw-index.up { background:linear-gradient(180deg,#fff 55%,#F2FBF6 100%); }
.mw-index.down { background:linear-gradient(180deg,#fff 55%,#FEF4F4 100%); }
.mw-index-name { font-weight:600; font-size:.95rem; color:var(--ts-ink); }
.mw-index-row { display:flex; justify-content:space-between; align-items:flex-start; gap:.5rem; }
.mw-index-value { font-size:1.75rem; font-weight:700; letter-spacing:-.01em; margin-top:.05rem; }
.mw-index-change { font-size:.85rem; font-weight:600; margin-top:.9rem; white-space:nowrap; }
.mw-index svg.spark { position:absolute; left:0; right:0; bottom:0; width:100%; height:56px; }
.mw-index-meta { position:absolute; left:1.2rem; bottom:.45rem; font-size:.72rem; color:var(--ts-muted); }
.up-text { color:var(--ts-green) !important; } .down-text { color:var(--ts-red) !important; } .ref-text { color:var(--ts-amber) !important; }
.mw-session { background:linear-gradient(160deg,#fff,#F3FBF7); border:1px solid var(--ts-line); border-radius:18px; box-shadow:var(--ts-shadow);
  height:128px; display:flex; flex-direction:column; align-items:center; justify-content:center; gap:.55rem; text-align:center; padding:.8rem; }
.mw-session-title { display:flex; align-items:center; gap:.55rem; font-weight:600; color:#0B3B31; }
.mw-dot { width:16px; height:16px; border-radius:50%; background:var(--ts-green); box-shadow:0 0 0 4px #D6F1E4; position:relative; }
.mw-dot::after { content:""; position:absolute; left:5px; top:3.5px; width:4px; height:7px; border:solid #fff; border-width:0 2px 2px 0; transform:rotate(45deg); }
.mw-dot.off { background:#A5B3BA; box-shadow:0 0 0 4px #EAEFF1; }
.mw-dot.off::after { display:none; }
.mw-session-boards { font-size:.82rem; color:#24394A; letter-spacing:.02em; }
.mw-session-time { font-size:.8rem; color:var(--ts-muted); }
.mw-card-title { display:flex; align-items:center; gap:.6rem; font-weight:700; font-size:1.02rem; color:var(--ts-ink); margin-bottom:.4rem; }
.mw-card-title .ts-icon { width:30px; height:30px; padding:6px; border-radius:50%; background:#F1F5F4; color:#3B4C57; }
.mw-card-title .mw-link { margin-left:auto; font-size:.8rem; font-weight:600; color:var(--ts-green-ink); }
.mw-sym-head { display:flex; align-items:baseline; gap:.6rem; }
.mw-sym { font-size:1.45rem; font-weight:800; color:var(--ts-ink); }
.mw-sym-name { font-size:.8rem; color:var(--ts-muted); }
.mw-sym-price { display:flex; align-items:baseline; gap:.8rem; margin:.1rem 0 .3rem 0; }
.mw-sym-price .big { font-size:2rem; font-weight:700; }
.mw-sym-price .chg { font-size:.9rem; font-weight:600; }
.mw-sector { display:grid; grid-template-columns: 1.25fr 1fr auto; align-items:center; gap:.8rem; padding:.42rem 0; font-size:.86rem; }
.mw-bar { height:10px; border-radius:999px; background:#EEF3F1; overflow:hidden; }
.mw-bar > i { display:block; height:100%; border-radius:999px; background:linear-gradient(90deg,#4CC08F,#2FA97A); }
.mw-bar.neg > i { background:linear-gradient(90deg,#F26B70,#E5484D); }
.mw-sector b { font-weight:600; min-width:3.8rem; text-align:right; }
.mw-empty { color:var(--ts-muted); font-size:.86rem; padding:.8rem 0; }
.mw-promo { position:relative; border-radius:18px; height:100%; min-height:196px; padding:1.5rem 1.5rem 1.5rem 9.5rem; overflow:hidden;
  background:radial-gradient(ellipse at 10% 120%,#BFE8D4 0 30%,transparent 31%),radial-gradient(ellipse at 95% 130%,#CBEEDD 0 40%,transparent 41%),linear-gradient(160deg,#F1FBF6,#E2F5EC);
  border:1px solid var(--ts-line); }
.mw-promo h3 { font-size:1.25rem !important; font-weight:700 !important; color:#0B3B31; line-height:1.3 !important; margin:0 0 .5rem 0 !important; padding:0 !important; }
.mw-promo p { color:#5B6B73; font-size:.84rem; margin:0; }
.mw-promo svg { position:absolute; left:1.1rem; bottom:.6rem; width:120px; height:150px; }
.st-key-mw_quotes [data-testid="stDataFrame"] { border:none; }
/* ---------- Shared page components ---------- */
.stVerticalBlock[class*="st-key-card"] { margin-bottom:.35rem; }
.stVerticalBlock[class*="st-key-card"] [data-testid="stMetric"] { background:#F7FAF9; box-shadow:none; border-color:#EDF3F0; }
.stVerticalBlock[class*="st-key-card"] h4 { color:#0F2A3A; font-weight:700; font-size:1.05rem !important; padding:.4rem 0 .2rem 0 !important; }
.stVerticalBlock[class*="st-key-card"] h5 { color:#0F2A3A; font-weight:600; font-size:.95rem !important; }
.stVerticalBlock[class*="st-key-card"] [data-testid="stExpander"] { box-shadow:none; background:#FBFDFC; }
[data-testid="stMetricValue"] { font-weight:700; color:#0F2A3A; }
[data-testid="stTabs"] [role="tablist"] { gap:.45rem; flex-wrap:wrap; padding-bottom:.4rem; }
[data-testid="stTabs"] [role="tablist"]::after, [data-testid="stTabs"] .react-aria-SelectionIndicator { display:none !important; }
[data-testid="stTab"] { border-radius:999px; padding:.42rem 1.05rem !important; background:#fff; border:1px solid #E1E9E6;
  color:#41535E; height:auto !important; box-shadow:0 2px 6px rgba(16,43,63,.04); }
[data-testid="stTab"] p { font-weight:500; font-size:.88rem; margin:0; }
[data-testid="stTab"][aria-selected="true"] { background:linear-gradient(135deg,#46BE8E,#2C9F73); border-color:transparent; }
[data-testid="stTab"][aria-selected="true"] p { color:#fff !important; }
[data-testid="stAlertContainer"] { border-radius:14px; }
[data-testid="stAlertContentInfo"] { color:#33515E; }
[data-testid="stAlertContainer"]:has([data-testid="stAlertContentInfo"]) { background:#F1F6F4; border:1px solid #E2ECE8; }
[data-testid="stMetricValue"] { font-size:1.35rem !important; line-height:1.3; }
[data-testid="stMetricValue"], [data-testid="stMetricValue"] * { white-space:normal !important; overflow:visible !important; text-overflow:clip !important; overflow-wrap:anywhere; }
[data-testid="stForm"] { border:1px solid #EDF3F0; border-radius:16px; background:#FBFDFC; }
.stDateInput div[data-baseweb="input"], .stSelectbox div[data-baseweb="select"] > div { border-radius:12px; }
.ts-subtitle { font-weight:600; font-size:.92rem; color:#0F2A3A; margin-bottom:.2rem; }
.ts-status-row { display:flex; flex-wrap:wrap; gap:.55rem; margin:-.3rem 0 1rem 0; }
.ts-status { display:inline-flex; align-items:center; gap:.45rem; padding:.42rem .85rem; border-radius:999px; font-size:.82rem;
  background:#fff; border:1px solid var(--ts-line); color:#41535E; box-shadow:0 2px 6px rgba(16,43,63,.04); }
.ts-status b { font-weight:600; color:#0F2A3A; }
.ts-status i { width:8px; height:8px; border-radius:50%; background:#A5B3BA; }
.ts-status.ok i { background:var(--ts-green); box-shadow:0 0 0 3px #D6F1E4; }
.ts-status.warn i { background:#F0A020; box-shadow:0 0 0 3px #FCEBC8; }
.ts-feature { border:1px solid #EDF3F0; border-radius:14px; padding:.8rem .95rem; background:#FBFDFC; min-height:112px; margin-bottom:.3rem; }
.ts-feature b { color:#0F2A3A; font-size:.92rem; }
.ts-feature p { color:var(--ts-muted); font-size:.8rem; margin:.25rem 0 0 0; }
.ts-feature span { display:inline-block; margin-top:.45rem; font-size:.72rem; padding:.15rem .55rem; border-radius:999px; background:var(--ts-green-soft); color:var(--ts-green-ink); }
/* ---------- Thông báo ---------- */
.ts-topbar-split { border-bottom:none; margin-bottom:0; padding-bottom:0; }
.ts-topbar-end { justify-content:flex-end; }
.ts-topbar-rule { border-bottom:1px solid var(--ts-line); margin:.2rem 0 1rem 0; }
.ts-conn { width:8px; height:8px; border-radius:50%; display:inline-block; margin-left:.2rem; }
.ts-conn.on { background:var(--ts-green); } .ts-conn.off { background:var(--ts-red); }
.st-key-notify_bell button { border-radius:50% !important; width:40px; height:40px; padding:0 !important; }
.ts-bell-badge { position:relative; top:-46px; left:26px; width:max-content; min-width:18px; height:18px; padding:0 5px;
  border-radius:999px; background:var(--ts-red); color:#fff; font-size:.68rem; font-weight:700; line-height:18px;
  text-align:center; margin-bottom:-18px; pointer-events:none; }
.ts-notify-head { display:flex; justify-content:space-between; align-items:baseline; gap:1rem; margin-bottom:.4rem; min-width:420px; }
.ts-notify-head span { color:var(--ts-muted); font-size:.8rem; }
.ts-notify-item { font-size:.82rem; color:#41535E; line-height:1.35; padding:.35rem .5rem; border-radius:10px; }
.ts-notify-item.unread { background:var(--ts-green-soft); color:#0F2A3A; }
[data-testid="stToastContainer"] { top:1rem !important; right:1rem !important; bottom:auto !important; left:auto !important; }
[data-testid="stToast"] { background:#fff; border:1px solid var(--ts-line); border-left:4px solid var(--ts-green);
  box-shadow:0 10px 28px rgba(16,43,63,.14); color:#0F2A3A; }
.ob-row { display:grid; grid-template-columns:.9fr .8fr 1fr 1fr 1fr 1fr 1.3fr 1.2fr; gap:.4rem; align-items:center;
  font-size:.86rem; color:#24394A; font-variant-numeric:tabular-nums; }
.ob-row.head { color:var(--ts-muted); font-size:.76rem; border-bottom:1px solid var(--ts-line); padding-bottom:.3rem; }
.ob-row b { color:#0F2A3A; } .ob-buy { color:#13A36A; font-weight:700; } .ob-sell { color:#E5484D; font-weight:700; }
.ob-status { display:inline-block; padding:.1rem .5rem; border-radius:999px; background:#F1F5F4; font-size:.74rem; }
.ob-status.open { background:#FFF4DE; color:#8A5A00; } .ob-status.done { background:var(--ts-green-soft); color:var(--ts-green-ink); }
.ob-hidden { opacity:.55; }

/* ---------- Bảng giá & popup ---------- */
.st-key-card_mw_controls { padding:.7rem 1rem !important; }
.mw-clock { font-size:.92rem; color:#0F2A3A; line-height:1.35; }
.mw-clock b { font-weight:700; }
.mw-clock span { display:block; color:var(--ts-muted); font-size:.8rem; }
.mw-seek-label { font-size:.8rem; color:var(--ts-muted); font-weight:600; }
.st-key-card_board { padding:.6rem .7rem .4rem .7rem !important; }
.st-key-card_board [data-testid="stDataFrame"] { border:1px solid #EDF3F0; }
.board-empty { display:flex; gap:1rem; align-items:flex-start; padding:1.2rem .6rem; color:#41535E; }
.board-empty .ts-icon { width:38px; height:38px; padding:8px; border-radius:12px; background:var(--ts-green-soft); color:var(--ts-green-ink); }
.board-empty b { color:#0F2A3A; } .board-empty p { margin:.3rem 0 0 0; font-size:.86rem; color:var(--ts-muted); }
div[role="dialog"], [data-testid="stDialog"] [role="dialog"] { border-radius:20px !important; background:#fff !important; }
[data-testid="stDialog"] > div:first-child { background:rgba(15,42,58,.28); }
.sd-head { display:flex; align-items:baseline; gap:.55rem; flex-wrap:wrap; }
.sd-sym { font-size:1.6rem; font-weight:800; color:#0F2A3A; }
.sd-ex { color:var(--ts-muted); font-size:.85rem; }
.sd-name { color:#24394A; font-weight:600; font-size:.95rem; }
.sd-price { display:flex; align-items:center; gap:.9rem; margin:.2rem 0 .4rem 0; }
.sd-price > span { font-size:2.3rem; font-weight:700; letter-spacing:-.01em; }
.sd-price small { font-size:.9rem; font-weight:600; line-height:1.25; }
.sd-blocked { display:flex; gap:.6rem; align-items:center; background:#FFF7E8; border:1px solid #F6E2B8; color:#7A5300;
  border-radius:12px; padding:.6rem .8rem; font-size:.86rem; margin:.2rem 0 .6rem 0; }
.sd-blocked .ts-icon { color:#C98A00; }
.sd-stats { display:grid; grid-template-columns:repeat(auto-fit,minmax(110px,1fr)); gap:.45rem; margin:.3rem 0 .7rem 0; }
.sd-stats > div { background:#F7FAF9; border:1px solid #EDF3F0; border-radius:12px; padding:.4rem .65rem; }
.sd-stats span { display:block; color:var(--ts-muted); font-size:.74rem; }
.sd-stats b { font-size:1rem; font-weight:700; color:#0F2A3A; }
.sd-depth, .sd-trades { width:100%; border-collapse:collapse; font-size:.88rem; font-variant-numeric:tabular-nums; }
.sd-depth th, .sd-trades th { color:var(--ts-muted); font-weight:500; text-align:right; padding:.35rem .5rem; border-bottom:1px solid #EDF3F0; }
.sd-depth td, .sd-trades td { text-align:right; padding:.42rem .5rem; border-bottom:1px solid #F3F6F5; font-weight:600; }
.sd-depth td.q { position:relative; color:#24394A; }
.sd-depth .bar { position:absolute; top:6px; bottom:6px; opacity:.16; border-radius:4px; }
.sd-depth .bar.b { right:0; background:#13A36A; } .sd-depth .bar.a { left:0; background:#E5484D; }
.sd-total { display:flex; align-items:baseline; gap:.6rem; flex-wrap:wrap; background:var(--ts-green-soft); color:#0B5D40;
  border-radius:12px; padding:.6rem .85rem; margin:.3rem 0 .7rem 0; }
.sd-total b { font-size:1.1rem; } .sd-total span { margin-left:auto; font-size:.78rem; color:#3E7A62; }
.st-key-order_side button[aria-checked="true"], .st-key-order_side button[kind$="Active"] { background:#13A36A !important; }
.mw-index { height:112px; }
.mw-ready { background:#EAF7F0; border:1px solid #CBEBDB; color:#0B5D40; border-radius:14px; padding:.75rem 1rem; margin:0 0 .8rem 0; font-size:.9rem; }
.mw-session { height:112px; }
.stVerticalBlock[class*="st-key-card_mw_orders"] h4 { display:none; }
@media(max-width:900px) { .block-container { padding:1rem .8rem; } .page-title { font-size:1.5rem !important; } .ts-clock { display:none; } }
/* ---- Chuyển động: chỉ chạy khi một khối MỚI xuất hiện (đổi trang, đổi tab, mở hộp thoại); khối đang tự làm mới
   (đồng hồ, bảng giá khi phát) được Streamlit giữ nguyên nên không nhấp nháy. ---- */
@keyframes ts-rise { from { opacity:0; transform:translateY(8px); } to { opacity:1; transform:none; } }
@keyframes ts-pop { from { opacity:0; transform:translateY(10px) scale(.985); } to { opacity:1; transform:none; } }
@keyframes ts-fade { from { opacity:0; } to { opacity:1; } }
[data-testid="stMainBlockContainer"] > [data-testid="stVerticalBlock"] > * {
  animation:ts-rise .34s cubic-bezier(.2,.7,.2,1) both; }
[data-testid="stMainBlockContainer"] > [data-testid="stVerticalBlock"] > :nth-child(2) { animation-delay:.03s; }
[data-testid="stMainBlockContainer"] > [data-testid="stVerticalBlock"] > :nth-child(3) { animation-delay:.06s; }
[data-testid="stMainBlockContainer"] > [data-testid="stVerticalBlock"] > :nth-child(4) { animation-delay:.09s; }
[data-testid="stMainBlockContainer"] > [data-testid="stVerticalBlock"] > :nth-child(n+5) { animation-delay:.12s; }
[data-testid="stTabPanel"] { animation:ts-rise .28s cubic-bezier(.2,.7,.2,1) both; }
div[role="dialog"] { animation:ts-pop .26s cubic-bezier(.2,.7,.2,1) both; }
[data-testid="stPopoverBody"] { animation:ts-pop .2s cubic-bezier(.2,.7,.2,1) both; }
[data-testid="stToast"], [data-testid="stAlertContainer"] { animation:ts-fade .25s ease both; }
.stButton > button, .stFormSubmitButton > button, [data-testid="stPopover"] button, [data-testid="stTab"],
[data-testid="stButtonGroup"] button, [data-testid="stSidebar"] a, [data-testid="stExpander"] summary {
  transition:background-color .18s ease, color .18s ease, border-color .18s ease, box-shadow .18s ease, transform .12s ease; }
.stButton > button:hover:not(:disabled), .stFormSubmitButton > button:hover:not(:disabled),
[data-testid="stTab"]:hover, [data-testid="stButtonGroup"] button:hover {
  transform:translateY(-1px); box-shadow:0 6px 16px rgba(16,43,63,.10); }
.stButton > button:active:not(:disabled), .stFormSubmitButton > button:active:not(:disabled),
[data-testid="stTab"]:active, [data-testid="stButtonGroup"] button:active { transform:translateY(0) scale(.98); }
[data-testid="stSidebar"] a:hover { transform:translateX(2px); }
[data-testid="stMetric"], .stVerticalBlock[class*="st-key-card"] { transition:box-shadow .2s ease; }
[data-testid="stMetric"]:hover { box-shadow:0 10px 26px rgba(16,43,63,.09); }
@media (prefers-reduced-motion: reduce) {
  *, *::before, *::after { animation:none !important; transition:none !important; } }
"""
