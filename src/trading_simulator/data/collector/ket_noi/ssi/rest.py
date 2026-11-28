"""
Client REST SSI FastConnect v3, CHỈ ĐỌC dữ liệu thị trường.

An toàn:
  - Chỉ hai kiểu gọi tồn tại trong mã: POST /api/v3/auth/token (đăng nhập, KHÔNG gửi OTP) và GET /api/v3/data/*.
  - Mọi đường dẫn khác (trading, fco, account, ...) bị chặn TRƯỚC khi gửi.
  - Token không gửi OTP nên kể cả khi bị lộ cũng không có quyền giao dịch (tài liệu mục auth-token).
  - Không ghi token, khóa hay nội dung yêu cầu đăng nhập vào nhật ký.

Định dạng (tài liệu SSI API Overview + thư viện ssi-sdk 3.3.2):
  - Phản hồi phân trang: {"pageSize", "pageIndex", "pagesCount"?, "data": [...]}; một số API trả mảng trần.
  - Không có dữ liệu: HTTP 200 với {"code": 204}.
  - Mọi số trong phản hồi là CHUỖI.
"""

import asyncio
import logging
import time
from datetime import date, datetime

import httpx

from trading_simulator.data.collector.ket_noi.neo.rate_limit import RateLimiter

from trading_simulator.data.collector.ket_noi.ssi.config import SSI_API_URL, SSISettings

log = logging.getLogger("ssi.rest")

DUONG_DAN_DU_LIEU = "/api/v3/data/"
DUONG_DAN_DANG_NHAP = "/api/v3/auth/token"
MAX_RETRIES = 4


class SSIError(Exception):
    def __init__(self, message: str, http_status: int | None = None, code: str | None = None):
        super().__init__(message)
        self.http_status = http_status
        self.code = code


class SSIAuthError(SSIError):
    pass


def ngay_ssi(d: date | datetime | str) -> str:
    """YYYY/MM/DD (định dạng SSI)."""
    if isinstance(d, str):
        return d.replace("-", "/")
    return d.strftime("%Y/%m/%d")


class SSIClient:
    def __init__(self, settings: SSISettings, http: httpx.AsyncClient, base_url: str = SSI_API_URL):
        if not settings.co_khoa:
            raise SSIAuthError("Thiếu SSI_API_KEY hoặc SSI_API_SECRET trong .env")
        self._s = settings
        self._http = http
        self._base = base_url.rstrip("/")
        self._limiter = RateLimiter(settings.rps)
        self._token: str | None = None
        self._het_han = 0.0
        self.request_count = 0
        self.login_count = 0
        self.rate_limit: dict = {}

    # ------------------------------------------------------------------ đăng nhập
    async def dang_nhap(self) -> None:
        await self._limiter.acquire()
        self.request_count += 1
        r = await self._http.post(self._base + DUONG_DAN_DANG_NHAP,
                                  json={"apiKey": self._s.api_key, "apiSecret": self._s.api_secret},
                                  headers={"Content-Type": "application/json"})
        body = _json(r)
        if r.status_code != 200 or not isinstance(body, dict):
            raise SSIAuthError(f"Đăng nhập SSI thất bại (HTTP {r.status_code}, mã {_ma(body)})", r.status_code, _ma(body))
        data = body.get("data") if isinstance(body.get("data"), dict) else body
        tok = data.get("accessToken") or data.get("access_token")
        if not tok:
            raise SSIAuthError(f"Phản hồi đăng nhập SSI không có accessToken (mã {_ma(body)})", r.status_code, _ma(body))
        het = data.get("expiresAt") or 0
        try:
            het = float(het)
            het = het / 1000 if het > 1e12 else het
        except (TypeError, ValueError):
            het = 0
        self._token = str(tok)
        self._het_han = het if het > 0 else time.time() + 3600
        self.login_count += 1
        log.info("Đăng nhập SSI thành công (chỉ quyền dữ liệu, không OTP)")

    async def token(self) -> str:
        if not self._token or time.time() > self._het_han - 120:
            await self.dang_nhap()
        return self._token  # type: ignore[return-value]

    @property
    def giay_con_lai(self) -> float:
        return max(0.0, self._het_han - time.time())

    # ------------------------------------------------------------------ gọi dữ liệu
    @staticmethod
    def kiem_tra_duong_dan(path: str) -> None:
        chuan = "/" + "/".join(x for x in path.lower().split("?")[0].split("/") if x) + "/"
        if not chuan.startswith(DUONG_DAN_DU_LIEU.lower()) or ".." in chuan:
            raise PermissionError(f"Không được gọi {path}: dự án chỉ đọc dữ liệu thị trường SSI, không giao dịch")

    async def get(self, path: str, params: dict | None = None):
        self.kiem_tra_duong_dan(path)
        params = {k: v for k, v in (params or {}).items() if v is not None}
        da_dang_nhap_lai = False
        for lan in range(MAX_RETRIES + 1):
            tok = await self.token()
            await self._limiter.acquire()
            self.request_count += 1
            try:
                r = await self._http.get(self._base + path, params=params,
                                         headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"})
            except httpx.HTTPError as e:
                if lan >= MAX_RETRIES:
                    raise SSIError(f"{path}: lỗi mạng {type(e).__name__}") from e
                await asyncio.sleep(2 ** lan)
                continue
            self._ghi_gioi_han(r)
            if r.status_code == 401 and not da_dang_nhap_lai:
                da_dang_nhap_lai = True
                self._token = None
                continue
            if r.status_code == 429 or r.status_code >= 500:
                if lan >= MAX_RETRIES:
                    raise SSIError(f"{path}: HTTP {r.status_code}", r.status_code)
                await asyncio.sleep(_cho(r, lan))
                continue
            body = _json(r)
            if r.status_code == 204 or (isinstance(body, dict) and str(body.get("code")) == "204"):
                return []
            if r.status_code != 200:
                raise SSIError(f"{path}: HTTP {r.status_code}, mã {_ma(body)}", r.status_code, _ma(body))
            return body
        raise SSIError(f"{path}: hết số lần thử")

    async def tat_ca_trang(self, path: str, params: dict, page_size: int = 1000, toi_da_trang: int = 500) -> list:
        """Gom mọi trang. Dừng khi trang trả ít hơn page_size dòng hoặc đã đủ pagesCount."""
        out: list = []
        for trang in range(1, toi_da_trang + 1):
            body = await self.get(path, {**params, "pageIndex": trang, "pageSize": page_size})
            rows = dong(body)
            out += rows
            so_trang = (body.get("pagesCount") or body.get("pageCount")) if isinstance(body, dict) else None
            co_trang = (int(body.get("pageSize") or page_size) if isinstance(body, dict) else page_size) or page_size
            if not rows or (so_trang and trang >= int(so_trang)) or (not so_trang and len(rows) < min(page_size, co_trang)):
                break
        return out

    def _ghi_gioi_han(self, r: httpx.Response) -> None:
        h = {k.lower(): v for k, v in r.headers.items()}
        if "x-ratelimit-limit" in h:
            self.rate_limit = {"limit": h.get("x-ratelimit-limit"), "remaining": h.get("x-ratelimit-remaining")}

    # ------------------------------------------------------------------ các API dữ liệu (mục Market Data)
    async def ohlc(self, symbol: str, tu: str, den: str, khung: str = "1d") -> list[dict]:
        """Nến OHLCV. Intraday: `tu`/`den` dạng 'YYYY/MM/DD HH:mm:ss' (1 năm gần nhất); daily: 'YYYY/MM/DD'."""
        return await self.tat_ca_trang("/api/v3/data/ohlc", {"symbol": symbol, "from": tu, "to": den, "timeFrame": khung})

    async def tong_hop_ma(self, symbol: str | None, tu: date, den: date, index: str | None = None) -> list[dict]:
        """securitiesSummary: tổng hợp giao dịch từng ngày (giá trị khớp thật, dư mua/bán, khối ngoại, thỏa thuận)."""
        return await self.tat_ca_trang("/api/v3/data/securitiesSummary",
                                       {"symbol": symbol, "index": index, "from": ngay_ssi(tu), "to": ngay_ssi(den)})

    async def tong_hop_chi_so(self, index: str, ngay: date) -> list[dict]:
        """indexSummary của MỘT ngày: độ rộng, khối ngoại, TỰ DOANH, thỏa thuận."""
        return dong(await self.get("/api/v3/data/indexSummary", {"index": index, "tradingDate": ngay_ssi(ngay)}))

    async def tran_san(self, tu: date, den: date) -> list[dict]:
        """masterdata: trần, sàn, tham chiếu của mọi mã theo ngày."""
        return await self.tat_ca_trang("/api/v3/data/masterdata", {"from": ngay_ssi(tu), "to": ngay_ssi(den)})

    async def su_kien(self, tu: date, den: date, symbol: str | None = None) -> list[dict]:
        """corporateActions: sự kiện quyền. Khoảng from–to tối đa 5 ngày (tài liệu)."""
        return await self.tat_ca_trang("/api/v3/data/corporateActions",
                                       {"symbol": symbol, "from": ngay_ssi(tu), "to": ngay_ssi(den)}, page_size=100)

    async def danh_muc_ma(self, board: str | None = None, index: str | None = None) -> list[dict]:
        return dong(await self.get("/api/v3/data/securitiesByBoard", {"board": board, "index": index}))


def dong(body) -> list[dict]:
    """Các dòng dữ liệu của một phản hồi (mảng trần hoặc {"data": [...]})."""
    if isinstance(body, list):
        return [x for x in body if isinstance(x, dict)]
    if isinstance(body, dict):
        d = body.get("data")
        if isinstance(d, list):
            return [x for x in d if isinstance(x, dict)]
        if isinstance(d, dict):
            for k in ("items", "data", "list"):
                if isinstance(d.get(k), list):
                    return d[k]
    return []


def _json(r: httpx.Response):
    try:
        return r.json()
    except ValueError:
        return None


def _ma(body) -> str | None:
    if isinstance(body, dict):
        for k in ("code", "errorCode", "status"):
            if body.get(k) is not None:
                return str(body.get(k))
    return None


def _cho(r: httpx.Response, lan: int) -> float:
    h = {k.lower(): v for k, v in r.headers.items()}
    for k in ("retry-after", "x-ratelimit-reset"):
        try:
            v = float(h[k])
            if v > 1e9:            # mốc thời gian (giây hoặc ms) -> đổi ra số giây chờ
                v = (v / 1000 if v > 1e12 else v) - time.time()
            if 0 < v < 60:
                return v
        except (KeyError, ValueError):
            pass
    return min(30.0, 1.0 * 2 ** lan)
