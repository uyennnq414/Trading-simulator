"""Shared, API-only Streamlit helpers. This module never imports the core engine or DB."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from html import escape
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
import logging
import re
import tomllib
from typing import Any, Iterator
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
    trading_simulator_api_timeout: float = Field(default=8.0, ge=0.01, le=600,
                                                 validation_alias="TRADING_SIMULATOR_API_TIMEOUT")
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


def _api_timeout() -> float:
    """Thời hạn chờ mỗi yêu cầu tới FastAPI (giây): TRADING_SIMULATOR_API_TIMEOUT trong .env, mặc định 8."""
    try:
        return frontend_settings().trading_simulator_api_timeout
    except ValueError:
        return 8.0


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
            timeout=httpx.Timeout(_api_timeout(), connect=3.0),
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


# Backend reasons -> câu giải thích cho người dùng.
REASONS = {
    "HISTORICAL_VN30_DEMO_SECURITY_REQUIRED": "Mã không thuộc danh mục mô phỏng VN30 của ngày đang xem. Bạn vẫn xem được thông tin và biểu đồ.",
    "HISTORICAL_CLOCK_SEEKING": "Đồng hồ đang tua tới mốc đã chọn. Chờ tua xong rồi đặt lệnh.",
    "HISTORICAL_CLOCK_NOT_RUNNING": "Đồng hồ mô phỏng đang dừng. Nhấn Phát để chạy phiên rồi đặt lệnh.",
    "HISTORICAL_FRESH_CONFIRMED_DEPTH_REQUIRED": "Sổ lệnh của mã chưa được cập nhật trong 5 giây mô phỏng gần nhất nên chưa nhận lệnh (quy tắc chống khớp trên giá cũ). Thử lại sau ít giây.",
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
    "HISTORICAL_SWITCH_UNAVAILABLE": "Ứng dụng đang ở chế độ chỉ xem nên chưa mở được phiên mới. Chạy lại start.bat rồi thử lại.",
    "HISTORICAL_DAY_UNAVAILABLE": "Ngày này không có trong kho dữ liệu (hoặc file dữ liệu bị hỏng).",
    "HISTORICAL_CLOCK_TRANSITION_UNAVAILABLE": "Đồng hồ mô phỏng không thực hiện được thao tác này ở trạng thái hiện tại.",
    "HISTORICAL_SETTLEMENT_UNAVAILABLE": "Chỉ tiến tới T+2 được sau khi ngày giao dịch kết thúc (15:00).",
    "HISTORICAL_SESSION_UNAVAILABLE": "Chưa có phiên mô phỏng đang hoạt động cho ngày này.",
    "HISTORICAL_STREAM_INTERRUPTED": "Luồng đọc dữ liệu lịch sử bị gián đoạn. Mở lại phiên để tiếp tục.",
    "HISTORICAL_CLOCK_NOT_AVAILABLE": "Chưa có đồng hồ mô phỏng.",
    "NO_ACTIVE_SIMULATION_SESSION": "Chưa có phiên mô phỏng đang hoạt động. Mở phiên mới ở nút Đổi ngày mô phỏng.",
    "SEEK_TARGET_REQUIRED": "Chưa chọn mốc giờ để tua tới.",
    "Insufficient available cash.": "Không đủ tiền khả dụng cho lệnh này.",
    "Insufficient available securities.": "Không đủ chứng khoán khả dụng để bán.",
    "Idempotency key conflicts": "Yêu cầu trùng với một lệnh đã gửi trước đó.",
    "Backend không phản hồi trong thời hạn chờ.": "Máy chủ dữ liệu phản hồi quá lâu. Thử lại sau ít giây.",
    "Không kết nối được FastAPI backend.": "Không kết nối được máy chủ dữ liệu (FastAPI). Kiểm tra cửa sổ chạy start.bat.",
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
    if re.fullmatch(r"[A-Z0-9_]{6,}", text):
        return f"Thao tác chưa thực hiện được (mã kỹ thuật: {text})."
    return text or "Thao tác chưa thực hiện được."


@st.dialog("Giới thiệu & phương pháp", width="large")
def about_dialog() -> None:
    intro, data_tab, method, limits = st.tabs(["Giới thiệu", "Dữ liệu", "Phương pháp tính", "Giới hạn"])
    with intro:
        st.markdown(
            "**Trading Simulator** là trình mô phỏng giao dịch cổ phiếu **VN30 (HOSE)** trên dữ liệu thị trường "
            "lịch sử thật, với tài khoản ảo **1.000.000.000 VND**.\n\n"
            "**Mục tiêu sử dụng**\n"
            "- Luyện đặt lệnh LO, ATO, ATC, MTL và quản lý danh mục theo đúng quy tắc HOSE, không dùng tiền thật.\n"
            "- Hiểu lệnh được khớp ra sao: giá khớp, trượt giá, tỷ lệ khớp, thanh toán T+2.\n"
            "- Đánh giá kết quả: NAV, lãi/lỗ, lợi suất, mức sụt giảm lớn nhất (drawdown).\n\n"
            "**Đối tượng người dùng**: sinh viên tài chính – ngân hàng, nhà đầu tư mới muốn làm quen với cơ chế "
            "khớp lệnh trên HOSE, giảng viên cần công cụ minh họa trên lớp.\n\n"
            "**Cách dùng nhanh**\n"
            "1. **Đổi ngày mô phỏng** → chọn ngày và phiên (cả ngày, sáng, chiều).\n"
            "2. Nhấn **Phát**, chọn một mã trên bảng giá để xem chi tiết, biểu đồ và **Đặt lệnh**.\n"
            "3. Xem **Portfolio** (tiền, NAV, lãi/lỗ, T+2, phân tích & cảnh báo) và **Execution Analytics** "
            "(hiệu quả thực thi, lợi suất, drawdown)."
        )
    with data_tab:
        st.markdown(
            "- **6 ngày giao dịch**: 09, 10, 11, 12, 13/11/2026 (5 phiên liên tiếp) và 17/11/2026, rổ 30 mã VN30 HOSE "
            "cùng chỉ số VNINDEX, VN30.\n"
            "- **Nguồn**: SSI FastConnect (09, 12, 13, 17/11); NEO WebSocket cho bảng giá, chỉ số, trạng thái phiên và "
            "luồng khớp lệnh SSI (10, 11/11). Nến ngày 28/09–27/11 cho biểu đồ 1 tháng, đã đưa về giá thực "
            "(bỏ điều chỉnh cổ tức/chia tách xảy ra sau ngày đó).\n"
            "- **Đồng hồ mô phỏng** phát lại dữ liệu theo đúng thứ tự thời gian ghi nhận. Ở mỗi thời điểm, mọi màn hình "
            "và bộ khớp lệnh chỉ dùng dữ liệu đã ghi nhận **trước** thời điểm đó (không dùng dữ liệu tương lai); "
            "nến ngày của ngày đang phát chỉ có sau 15:00.\n"
            "- **\"Dữ liệu tới\"** (góc trên phải) là mốc thời gian của dữ liệu mới nhất đang dùng; chấm "
            "**Đã kết nối / Mất kết nối** cho biết trạng thái máy chủ dữ liệu.\n"
            "- Mỗi ngày đều qua kiểm tra chất lượng khi thu thập (độ phủ bảng giá 100%, khoảng hở dài nhất 2–19 giây)."
        )
    with method:
        st.markdown(
            "**Khớp lệnh phiên liên tục (09:15–11:30, 13:00–14:30)**\n"
            "- Lệnh ăn ngay (giá chạm phía đối ứng) khớp theo **3 mức giá đang hiển thị** trên bảng giá; lượng khả dụng "
            "= lượng hiển thị trừ phần đã khớp ở mức đó trong 60 giây gần nhất.\n"
            "- Lệnh chờ khớp khi dữ liệu có **giao dịch thực tế chạm hoặc xuyên** giá đặt; chạm đúng giá thì phải chờ "
            "hết hàng đợi phía trước. Ưu tiên giá rồi thời gian.\n"
            "- Sổ lệnh phải được cập nhật trong **5 giây mô phỏng** gần nhất; nếu cũ hơn, lệnh tạm không nhận.\n"
            "- **MTL** khớp ngay theo các mức giá hiển thị; phần còn lại chuyển thành LO tại giá khớp cuối ± 1 bước giá "
            "(trong biên độ), không khớp được thì hủy.\n\n"
            "**Phiên định kỳ ATO (09:00–09:15) và ATC (14:30–14:45)**\n"
            "- Khớp tại **giá khớp định kỳ thực tế** của mã; mỗi chiều chỉ dùng tối đa **20%** khối lượng khớp định kỳ "
            "thực tế, chia chung cho mọi lệnh; ưu tiên theo QĐ 22/QĐ-HĐTV (16/03/2026), Điều 22. Lệnh mua ATO/ATC/MTL "
            "giữ chỗ tiền theo giá trần.\n\n"
            "**Quy tắc sàn**: bước giá, biên độ trần/sàn, lô 100 cổ phiếu theo luật HOSE; lệnh LO hết hiệu lực cuối ngày; "
            "không sửa/hủy lệnh trong ATO/ATC.\n\n"
            "**Tài chính**\n"
            "- Phí, thuế = 0. Giá vốn = bình quân gia quyền các lần mua.\n"
            "- Giá định giá = giá khớp gần nhất trước đồng hồ (nếu chưa có thì giá cuối của bảng giá).\n"
            "- **NAV** = tiền + giá trị chứng khoán − nghĩa vụ phải trả; **lãi/lỗ chưa thực hiện** = KL × (giá định giá − giá vốn).\n"
            "- **T+2**: tiền và cổ phiếu được thanh toán sau 2 ngày làm việc theo lịch nghỉ HOSE.\n\n"
            "**Phân tích**\n"
            "- **Lợi suất danh mục** = NAV cuối kỳ / NAV đầu kỳ − 1; **drawdown lớn nhất** = mức giảm lớn nhất của NAV "
            "so với đỉnh trước đó.\n"
            "- **Tỷ lệ khớp** = KL đã khớp / KL đặt; **trượt giá** = chênh lệch giữa giá khớp bình quân và giá tham chiếu "
            "lúc đặt lệnh (giá bán 1 khi mua, giá mua 1 khi bán).\n"
            "- **Xếp hạng thị trường** = % thay đổi so với giá tham chiếu và giá trị khớp tới mốc đang xem."
        )
    with limits:
        st.markdown(
            "- **Thị trường không phản ứng với lệnh của bạn**: dữ liệu là dữ liệu đã ghi lại, nên lệnh lớn không làm "
            "giá thay đổi như thực tế. Các giả định 20% thanh khoản định kỳ và 5 giây là lựa chọn mô phỏng.\n"
            "- **Chỉ 30 mã VN30, chỉ 6 ngày có sẵn**; HNX/UPCoM chưa có dữ liệu. Muốn thêm ngày phải chạy bộ thu thập "
            "(collect.bat) với SSI hoặc NEO.\n"
            "- **Mỗi phiên mô phỏng là một ngày**: cổ phiếu mua chỉ về sau T+2 nên chưa bán được trong cùng phiên; vì "
            "vậy lãi/lỗ **đã thực hiện**, tỷ lệ thắng, profit factor… thường chưa có số liệu.\n"
            "- **Không tính phí, thuế, ký quỹ**; một tài khoản dùng chung cho cả ứng dụng (chưa có nhiều người dùng).\n"
            "- Ngày 10/11 thiếu dữ liệu khớp lệnh sau 14:29 nên không có ATC; ngày 09/11 lấy giá tham chiếu/trần/sàn "
            "từ dữ liệu tổng hợp ngày SSI.\n"
            "- Kết quả chỉ phục vụ học tập, **không phải khuyến nghị đầu tư**."
        )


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
        st.markdown(
            "<div class='product-pitch'><b>Luyện giao dịch cổ phiếu VN30</b> trên dữ liệu thị trường lịch sử thật, "
            "theo đúng quy tắc khớp lệnh HOSE, không dùng tiền thật.<br>"
            "<span>Dành cho sinh viên tài chính, nhà đầu tư mới và giảng viên.</span></div>",
            unsafe_allow_html=True,
        )
        if st.button("Giới thiệu & phương pháp", icon=":material/info:", use_container_width=True, key="about_open"):
            st.session_state["_about_dialog_open"] = True  # hộp thoại phải mở ở vùng chính, không mở trong sidebar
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


def _session_label(item: dict[str, Any]) -> str:
    """'SIM-20261113 · ngày 13/11/2026 · Đang hoạt động' instead of a raw UUID."""
    try:
        created = datetime.fromisoformat(str(item.get("created_at")).replace("Z", "+00:00"))
        created = (created if created.tzinfo else created.replace(tzinfo=UTC)).astimezone(_BUSINESS_TZ)
        name, day = f"SIM-{created:%Y%m%d}", f"ngày {created:%d/%m/%Y}"
    except ValueError:
        name, day = short_id(str(item.get("simulation_session_id", ""))), "ngày chưa rõ"
    return f"{name} · {day} · {display_status(item.get('status'))}"


def _load_active_scope(client: BackendClient) -> None:
    _clear_loaded_scope()
    result = client.get("/simulation/sessions/current")
    st.session_state["terminal_active_scope_autoloaded"] = True
    if result.ok and isinstance(result.data, dict):
        st.session_state["frontend_owner_id"] = parse_uuid(result.data.get("owner_id"))
        _store_active_session(result.data)
    else:
        st.session_state["frontend_scope_message"] = (
            "Chưa có phiên mô phỏng đang hoạt động. Ở Market Watch, bấm Đổi ngày mô phỏng → Mở phiên mới."
        )


def _render_scope_controls(client: BackendClient) -> None:
    """Session/account are chosen from lists: nobody types an ID."""
    settings = frontend_settings()
    current = st.session_state.get("frontend_current_session")
    viewing_old = isinstance(current, dict) and current.get("status") != "ACTIVE"
    if st.button("Về phiên đang hoạt động" if viewing_old else "Tải lại phiên đang hoạt động",
                 icon=":material/sync:", use_container_width=True, key="scope_reload"):
        st.session_state.pop("frontend_history_pick", None)
        _load_active_scope(client)
        current = st.session_state.get("frontend_current_session")
        viewing_old = False
    if isinstance(current, dict):
        st.markdown(f"**Phiên đang xem**  \n{escape(_session_label(current))}")
        choices = st.session_state.get("frontend_account_choices", [])
        if len(choices) > 1:
            st.selectbox("Tài khoản mô phỏng", options=choices, key="frontend_active_account_id",
                         format_func=lambda value: f"Tài khoản cơ sở {short_id(value)}")
        elif choices:
            st.caption(f"Tài khoản cơ sở {short_id(choices[0])} · vốn ảo ban đầu 1.000.000.000 VND")
        else:
            st.caption("Phiên này chưa có tài khoản.")
        if viewing_old:
            st.info("Đang xem lại một phiên đã kết thúc: xem được Portfolio và Analytics, không đặt lệnh.")
    message = st.session_state.get("frontend_scope_message")
    if message:
        st.info(message)
    elif not isinstance(current, dict):
        st.info("Chưa có phiên mô phỏng. Ở Market Watch, bấm Đổi ngày mô phỏng → Mở phiên mới.")

    owner = parse_uuid(st.session_state.get("frontend_owner_id") or (current or {}).get("owner_id"))
    if owner:
        history = client.get("/simulation/sessions/history", params={"owner_id": owner, "limit": 50})
        items = [item for item in (history.data if history.ok and isinstance(history.data, list) else [])
                 if isinstance(item, dict) and item.get("status") != "ACTIVE" and item.get("account_ids")]
        if items:
            labels = {str(item["simulation_session_id"]): f"{_session_label(item)} · #{str(item['simulation_session_id'])[:4]}"
                      for item in items}
            by_id = {str(item["simulation_session_id"]): item for item in items}
            picked = st.selectbox("Xem lại phiên cũ", options=[""] + list(labels), key="frontend_history_pick",
                                  format_func=lambda value: "— Chọn một phiên đã chạy —" if not value else labels[value],
                                  help="Xem lại số dư, lệnh, NAV và phân tích của một phiên trước đó (chỉ xem).")
            if picked and picked != str(st.session_state.get("frontend_active_session_id", "")):
                _store_active_session(by_id[picked])
                st.rerun()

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
        st.error("Không kết nối được máy chủ dữ liệu. Kiểm tra cửa sổ chạy start.bat.")
    st.caption(f"Nguồn dữ liệu: **{'SQLite lịch sử' if settings.market_data_source.upper() == 'SQLITE_HISTORICAL' else settings.market_data_source.upper()}**")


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
    failure: ApiResponse | None = None
    clock_at = datetime.now(_BUSINESS_TZ)
    clock_note = "Giờ Việt Nam"
    if source == "SQLITE_HISTORICAL":
        market = client.get("/market/sessions")
        data = market.data if market.ok and isinstance(market.data, dict) else {}
        st.session_state["frontend_market_sessions"] = data
        connected = market.ok
        failure = None if market.ok else market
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
    waiting = not connected and is_waiting(failure)
    connection_title = ("Đã kết nối máy chủ dữ liệu" if connected else
                        "Máy chủ đang bận, đang chờ dữ liệu" if waiting else "Mất kết nối máy chủ dữ liệu")
    connection_text = "Đã kết nối" if connected else "Đang chờ dữ liệu" if waiting else "Mất kết nối"
    left_html = (
        "<div class='ts-topbar ts-topbar-split'><div class='ts-topbar-left'>"
        "<div class='ts-chip chip-outline' title='Đổi tài khoản trong “Thiết lập phiên mô phỏng” ở thanh bên'>"
        f"{icon('user')}<span>Tài khoản: <b>{account_label}</b></span>{icon('chevron')}</div>"
        f"<div class='ts-chip {session_class}'>{icon('calendar')}<span>Phiên: {session_label}{session_status}</span></div>"
        f"<div class='ts-chip chip-soft' title='{connection_title}'>{icon('database')}<span>Dữ liệu: {escape(source_label)} · "
        f"<b class='ts-conn-text {'on' if connected else 'off'}'>{connection_text}</b></span>"
        f"<i class='ts-conn {'on' if connected else 'off'}'></i></div>"
        "</div></div>"
    )
    right_html = (
        "<div class='ts-topbar ts-topbar-split ts-topbar-end'><div class='ts-topbar-right'>"
        f"<div class='ts-clock' title='{clock_note}'><span class='ts-clock-label'>"
        f"{'Dữ liệu tới' if clock_note == 'Đồng hồ mô phỏng' else 'Giờ máy'}</span>"
        f"{clock_at:%H:%M:%S}<span class='sep'></span>{clock_at:%d/%m/%Y}</div>"
        f"<div class='ts-avatar'>{avatar}</div></div></div>"
    )
    left, bell, right = st.columns([7.15, 0.6, 2.65], vertical_alignment="center", gap="small")
    left.markdown(left_html, unsafe_allow_html=True)
    with bell:
        render_notification_center(client)
    right.markdown(right_html, unsafe_allow_html=True)
    st.markdown("<div class='ts-topbar-rule'></div>", unsafe_allow_html=True)
    if st.session_state.pop("_about_dialog_open", False):
        about_dialog()
    st.session_state["frontend_backend_down"] = not connected
    if waiting:
        st.info("**Đang chờ dữ liệu từ máy chủ…** Máy chủ vẫn hoạt động nhưng đang bận xử lý (tua thời gian, nạp "
                "phiên hoặc máy chậm). Số liệu sẽ tự cập nhật sau vài giây; đặt lệnh và điều khiển đồng hồ tạm khóa "
                "trong lúc chờ.", icon=":material/hourglass_top:")
    elif not connected:
        if failure is not None and failure.status_code is None:
            reason = ("Không kết nối được máy chủ dữ liệu (FastAPI). Kiểm tra cửa sổ chạy start.bat, hoặc chạy lại "
                      "start.bat; trang tự kết nối lại khi máy chủ hoạt động.")
        else:
            code = failure.status_code if failure is not None else "?"
            reason = f"Máy chủ dữ liệu trả lỗi (mã {code}). Thử tải lại trang sau ít giây."
        st.error(f"**Mất kết nối dữ liệu.** {reason} Các số liệu bên dưới **chưa được cập nhật** và các thao tác "
                 "đặt lệnh, phát đồng hồ tạm khóa.", icon=":material/cloud_off:")
        if st.button("Thử kết nối lại", icon=":material/refresh:", key="reconnect_backend"):
            st.rerun()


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
    st.toast(f"**{title}**  \nLý do: {explain(reason) if reason else 'không xác định'}", icon=":material/error:", duration=5)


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


_TIMEOUT_MESSAGE = "Backend không phản hồi trong thời hạn chờ."


def is_waiting(response: object) -> bool:
    """Yêu cầu quá hạn: máy chủ vẫn chạy nhưng đang bận (đang tua, đang nạp phiên) — cần chờ, không phải mất kết nối."""
    return isinstance(response, ApiResponse) and response.status_code is None and response.message == _TIMEOUT_MESSAGE


def render_waiting(label: str = "Dữ liệu", detail: str | None = None) -> None:
    st.info(f"**{label}: đang chờ dữ liệu từ máy chủ…** Máy chủ đang xử lý (ví dụ đang tua hoặc nạp phiên); "
            "phần này tự cập nhật khi dữ liệu về, không cần thao tác gì.", icon=":material/hourglass_top:")
    if detail:
        with st.expander("Chi tiết kỹ thuật", expanded=False):
            st.code(detail, language=None)


@contextmanager
def waiting_guard(label: str) -> Iterator[None]:
    """Một khu vực lỗi/thiếu dữ liệu chỉ hiện "đang chờ" tại chỗ, không làm hỏng cả trang.

    Dùng được cả dạng ``with waiting_guard(...)`` lẫn decorator (fragment). Không bắt lệnh rerun/stop của Streamlit
    vì chúng không kế thừa Exception.
    """
    try:
        yield
    except Exception as exc:
        logging.getLogger(__name__).exception("Khu vực '%s' chưa hiển thị được", label)
        render_waiting(label, f"{type(exc).__name__}: {str(exc)[:300]}")


def render_api_response_error(response: ApiResponse, *, title: str = "Dữ liệu chưa khả dụng") -> None:
    detail = response.data.get("detail") if isinstance(response, ApiResponse) and isinstance(response.data, dict) else None
    reason = detail.get("reason") if isinstance(detail, dict) else None
    if reason == "SOURCE_MISMATCH":
        st.warning("Tài khoản này sử dụng nguồn dữ liệu khác với SSI hiện tại. Chọn tài khoản phù hợp để xem dữ liệu.")
    elif is_waiting(response):
        render_waiting(title)
    elif isinstance(response, ApiResponse) and response.status_code is None:
        st.warning("Không kết nối được máy chủ dữ liệu nên chưa tải được phần này. Số liệu không được hiển thị để tránh hiểu nhầm.")
    elif isinstance(response, ApiResponse) and response.status_code == 404:
        st.info("Chưa có dữ liệu cho tài khoản hoặc khoảng thời gian đã chọn.")
    elif reason or isinstance(detail, str):
        st.warning(explain(reason or detail))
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
/* Nút bị khóa trông khác hẳn (kể cả nút chính màu xanh). */
.stButton > button:disabled, .stFormSubmitButton > button:disabled { opacity:.42 !important; cursor:not-allowed !important;
  filter:grayscale(.6); box-shadow:none !important; transform:none !important; }
.product-pitch { font-size:.8rem; line-height:1.45; color:#41535E; background:#F2FAF6; border:1px solid #DCEFE6;
  border-radius:12px; padding:.6rem .75rem; margin:.35rem 0 .6rem 0; }
.product-pitch b { color:#0F2A3A; }
.product-pitch span { display:block; margin-top:.3rem; color:#5E7480; }
.ts-clock-label { font-size:.7rem; font-weight:600; color:var(--ts-muted); white-space:nowrap; }
.ts-clock { white-space:nowrap; }
.ts-conn-text.on { color:#16805D; } .ts-conn-text.off { color:#E5484D; }
.mw-insight { background:#fff; border:1px solid var(--ts-line); border-radius:14px; padding:.75rem .95rem; margin-bottom:.5rem; }
.mw-insight b { color:#0F2A3A; }
.mw-alert { border-radius:12px; padding:.55rem .8rem; margin-bottom:.4rem; font-size:.88rem; border:1px solid; }
.mw-alert.warn { background:#FFF8E6; border-color:#F3DFA6; color:#7A5600; }
.mw-alert.info { background:#EEF6FF; border-color:#CFE3FA; color:#1D4F86; }
.mw-alert.ok { background:#EAF7F0; border-color:#CDEBDB; color:#16805D; }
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
