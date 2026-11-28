"""
Quản lý token JWT (tài liệu NEO API, mục 1.1 và mục "Xác thực").

- POST https://external.vpbanks.com.vn/auth/token, body {"username", "password"}
- Thành công: HTTP 200 và "status": 1; token ở data.access_token, hạn ở data.expires_in (giây)
- Token mới = gọi lại /auth/token (tài liệu không có /auth/refresh)

Tự đăng nhập lại khi token còn dưới 10 phút, nên chạy được cả phiên giao dịch mà không cần thao tác.
Không bao giờ ghi token hay mật khẩu ra log.
"""

import asyncio
import logging
import time

import httpx

from trading_simulator.data.collector.ket_noi.neo.config import AUTH_URL, DEFAULT_TOKEN_SECONDS
from trading_simulator.data.collector.ket_noi.neo.errors import NeoAuthError

log = logging.getLogger("neo.auth")

RENEW_MARGIN_SECONDS = 600


class TokenManager:
    def __init__(self, username: str, password: str, http: httpx.AsyncClient, auth_url: str = AUTH_URL):
        self._username = username
        self._password = password
        self._http = http
        self._auth_url = auth_url
        self._token: str | None = None
        self._expires_at = 0.0
        self._lock = asyncio.Lock()
        self.login_count = 0
        # Thông tin để báo cáo kiểm thử (không chứa giá trị bí mật)
        self.last_expires_in: float | None = None
        self.last_response_keys: list[str] = []
        self.last_code: str | None = None

    @property
    def username(self) -> str:
        return self._username

    @property
    def seconds_left(self) -> float:
        return max(0.0, self._expires_at - time.monotonic())

    async def get_token(self) -> str:
        async with self._lock:
            if self._token is None or self.seconds_left < RENEW_MARGIN_SECONDS:
                await self._login()
            return self._token

    async def force_relogin(self) -> str:
        async with self._lock:
            await self._login()
            return self._token

    async def _login(self) -> None:
        log.info("Đăng nhập NEO API...")
        try:
            r = await self._http.post(
                self._auth_url,
                json={"username": self._username, "password": self._password},
                headers={"Content-Type": "application/json"},
            )
        except httpx.HTTPError as e:
            raise NeoAuthError(f"Không kết nối được máy chủ đăng nhập: {type(e).__name__}: {e}") from e
        try:
            body = r.json()
        except ValueError:
            raise NeoAuthError(f"Máy chủ đăng nhập trả về dữ liệu không phải JSON (HTTP {r.status_code})", r.status_code)

        self.last_code = body.get("code")
        if r.status_code != 200 or body.get("status") != 1:
            raise NeoAuthError(f"Đăng nhập thất bại: {body.get('message')}", r.status_code, body.get("code"))
        data = body.get("data") or {}
        token = data.get("access_token")
        if not token:
            raise NeoAuthError("Phản hồi đăng nhập không có access_token", r.status_code, body.get("code"))

        lifetime = float(data.get("expires_in") or DEFAULT_TOKEN_SECONDS)
        self._token = token
        self._expires_at = time.monotonic() + lifetime
        self.login_count += 1
        self.last_expires_in = lifetime
        self.last_response_keys = sorted(data.keys())
        log.info("Đăng nhập thành công, token còn hạn %.0f phút", lifetime / 60)
