"""
Client REST cho NEO API, CHỈ ĐỌC dữ liệu.

Theo tài liệu NEO API:
- Header bắt buộc: Authorization: Bearer <token>, x-device, x-devicetype ("Quy ước chung")
- Response {status, code, message, timestamp, data}; status 1 = thành công
- Phân trang pageNo bắt đầu từ 1, pageSize mặc định 1000
- Tối đa 5 request/giây

An toàn (đề thi mục 8): chặn mọi đường dẫn /trading/orders và chỉ dùng phương thức GET.
"""

import asyncio
import logging
import time
from dataclasses import dataclass

import httpx

from trading_simulator.data.collector.ket_noi.neo.auth import TokenManager
from trading_simulator.data.collector.ket_noi.neo.config import API_BASE_URL
from trading_simulator.data.collector.ket_noi.neo.errors import NeoApiError, NeoAuthError
from trading_simulator.data.collector.ket_noi.neo.rate_limit import RateLimiter

log = logging.getLogger("neo.rest")

# Lớp chặn đặt lệnh THẬT (đề bài: không phát sinh lệnh thật, kể cả UAT). Client này chỉ có phương thức GET,
# và mọi đường dẫn đặt/sửa/hủy lệnh bị chặn TRƯỚC khi gửi, so sánh không phân biệt hoa thường.
FORBIDDEN_PREFIXES = ("/trading/orders", "/trading/order/", "/trading/placeorder", "/trading/cancelorder",
                      "/trading/modifyorder", "/trading/conditional", "/derivative/orders")
MAX_RETRIES = 3


@dataclass
class RawResponse:
    """Kết quả gọi API nguyên dạng, dùng cho chương trình kiểm thử."""
    path: str
    params: dict
    http_status: int | None
    body: dict | None
    elapsed_ms: float
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.http_status == 200 and isinstance(self.body, dict) and self.body.get("status") == 1


class NeoRestClient:
    def __init__(self, tokens: TokenManager, http: httpx.AsyncClient, limiter: RateLimiter,
                 device_id: str, device_type: str, base_url: str = API_BASE_URL):
        self._tokens = tokens
        self._http = http
        self._limiter = limiter
        self._device_id = device_id
        self._device_type = device_type
        self._base = base_url.rstrip("/")
        self.request_count = 0
        self.auth_rejected = False  # đã đăng nhập lại mà vẫn 401 -> thôi không đăng nhập lại nữa

    @staticmethod
    def _check_path(path: str) -> None:
        chuan = "/" + "/".join(x for x in path.lower().split("?")[0].split("/") if x)
        if any(chuan.startswith(p.rstrip("/")) and not chuan.startswith(("/trading/orderbook", "/trading/orderhistory"))
               for p in FORBIDDEN_PREFIXES):
            raise PermissionError(f"Không được gọi {path}: hệ thống chỉ đọc dữ liệu, không phát sinh lệnh thật")

    async def _send(self, path: str, params: dict, token: str) -> httpx.Response:
        await self._limiter.acquire()
        self.request_count += 1
        return await self._http.get(
            self._base + path,
            params=params,
            headers={
                "Authorization": f"Bearer {token}",
                "x-device": self._device_id,
                "x-devicetype": self._device_type,
            },
        )

    async def get_raw(self, path: str, params: dict | None = None) -> RawResponse:
        """Gọi một lần, không ném lỗi, trả nguyên phản hồi (dùng để kiểm thử API)."""
        self._check_path(path)
        params = {k: v for k, v in (params or {}).items() if v is not None}
        started = time.perf_counter()
        try:
            token = await self._tokens.get_token()
            r = await self._send(path, params, token)
        except Exception as e:  # noqa: BLE001
            return RawResponse(path, params, None, None, (time.perf_counter() - started) * 1000,
                               f"{type(e).__name__}: {e}")
        try:
            body = r.json()
        except ValueError:
            body = None
        return RawResponse(path, params, r.status_code, body, (time.perf_counter() - started) * 1000,
                           None if isinstance(body, dict) else f"Phản hồi không phải JSON: {r.text[:200]}")

    async def get(self, path: str, params: dict | None = None):
        """Gọi API, trả trường "data". Đăng nhập lại tối đa 1 lần khi gặp 401; lỗi mạng/5xx thì thử lại."""
        self._check_path(path)
        params = {k: v for k, v in (params or {}).items() if v is not None}
        relogged = False
        last_problem = ""
        for attempt in range(1, MAX_RETRIES + 1):
            token = await self._tokens.get_token()
            try:
                r = await self._send(path, params, token)
            except httpx.HTTPError as e:
                last_problem = f"lỗi mạng {type(e).__name__}"
                log.warning("Lỗi mạng tại %s (lần %d/%d): %s", path, attempt, MAX_RETRIES, e)
                await asyncio.sleep(min(2 ** attempt, 10))
                continue

            if r.status_code == 401:
                if not relogged and not self.auth_rejected:
                    log.warning("401 tại %s: đăng nhập lại một lần", path)
                    await self._tokens.force_relogin()
                    relogged = True
                    continue
                self.auth_rejected = True
                body = _json_or_empty(r)
                raise NeoAuthError(
                    f"{path}: {body.get('message')} - token mới vẫn bị từ chối. Thường do IP hiện tại chưa được "
                    "đăng ký với VPBankS, hoặc tài khoản chưa có quyền NeoAPI", 401, body.get("code"))
            if r.status_code >= 500:
                last_problem = f"máy chủ lỗi {r.status_code}"
                log.warning("Máy chủ lỗi %d tại %s (lần %d/%d)", r.status_code, path, attempt, MAX_RETRIES)
                await asyncio.sleep(min(2 ** attempt, 10))
                continue

            body = _json_or_empty(r)
            if not body:
                raise NeoApiError(f"{path}: phản hồi không phải JSON", r.status_code)
            if r.status_code >= 400 or body.get("status") != 1:
                raise NeoApiError(f"{path}: {body.get('message')}", r.status_code, body.get("code"))
            self.auth_rejected = False
            return body.get("data")
        raise NeoApiError(f"{path}: thất bại sau {MAX_RETRIES} lần ({last_problem})")

    async def get_all_pages(self, path: str, params: dict | None = None, page_size: int = 1000,
                            max_pages: int = 20) -> list:
        """Đọc đủ mọi trang (data.content) của API có phân trang."""
        items: list = []
        for page in range(1, max_pages + 1):
            data = await self.get(path, {**(params or {}), "pageNo": page, "pageSize": page_size})
            if isinstance(data, list):
                return items + data
            if not isinstance(data, dict):
                return items
            content = data.get("content") or []
            items.extend(content)
            if data.get("last", True) or not content:
                return items
        log.warning("%s: dừng ở %d trang", path, max_pages)
        return items


def _json_or_empty(r: httpx.Response) -> dict:
    try:
        body = r.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def records(data) -> list[dict]:
    """Rút danh sách bản ghi từ trường data (list, {content:[...]}, hoặc 1 object)."""
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        if isinstance(data.get("content"), list):
            return [x for x in data["content"] if isinstance(x, dict)]
        return [data]
    return []
