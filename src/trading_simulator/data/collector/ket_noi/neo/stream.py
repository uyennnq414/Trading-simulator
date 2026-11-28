"""
WebSocket dữ liệu thị trường (tài liệu NEO API, mục 6.1 và 6.2).

CẬP NHẬT 04/11/2026 — giao thức thật của luồng stock-stream (đối chiếu thư viện chính thức NeoInvestSDK 0.2.5
trên PyPI, tác giả "VPBankS NeoPro Development Team", tệp NeoInvestSDK/stock_stream/client.py):
  - Luồng DỮ LIỆU THỊ TRƯỜNG KHÔNG dùng tin {"action": "auth"} (tin này là của luồng trading-stream; tài liệu
    gộp chung nên mẫu "Auth Success" mới liệt kê kênh /order /asset /account). Đó là lý do máy chủ im lặng.
  - Sau khi kết nối, máy khách gửi {"type": "sync", "data": "<sha1 bộ lược đồ đã có, hoặc rỗng>"}.
    Máy chủ trả khung NHỊ PHÂN: byte đầu = 101, phần sau = base64(zlib(JSON {id: lược đồ Avro})).
    Máy khách gửi lại {"type": "sync", "data": sha1(phần sau)} và nhận b"\x65\x00" (đã đồng bộ).
  - Đăng ký kênh vẫn là JSON {"type": "sub", "channel": ..., "listId": [...]}.
  - Dữ liệu về dạng NHỊ PHÂN Avro: byte đầu = id lược đồ (1 marketData, 2 marketInfo, 3 stockInfo,
    10 marketVolume, 23 fuTopNPrice, 26 marketSession), phần sau = bản ghi Avro không kèm lược đồ.
  Tên trường giống tài liệu mục 6.2 (symbol, bidPrice1, closePrice, totalTradingVolume, ...), nên phần chuẩn hóa
  dữ liệu không phải đổi. Giao thức "auth" theo tài liệu vẫn được giữ làm phương án dự phòng.

Giao thức theo tài liệu:
  1. Kết nối .../stock-stream/broker
  2. Gửi {"action": "auth", "data": "<jwt_token>"}  -> nhận {"type": "auth", "status": "success"}
  3. Đăng ký {"type": "sub", "channel": <kênh>, "listId": [...]}
  Có đúng 4 kênh: marketInfo, marketSession, marketVolume, stockInfo

Điểm tài liệu không rõ / khác thực tế, xử lý thận trọng và ghi log:
- Chỉ dùng wss:// (ws:// bị chuyển hướng khi chạy thật).
- Mục 6.1 ghi "data": "<token>", mục 6.3 ghi "data": {"token": ...}: thử dạng 6.1 trước rồi 6.3.
- Khi chạy thật, máy chủ chưa phản hồi xác thực lần nào -> có tùy chọn gửi kèm header
  Authorization/x-device lúc bắt tay (NGOÀI tài liệu, chỉ dùng khi bật).
- Vỏ bọc của tin dữ liệu không được mô tả -> nhận diện kênh theo "channel"/"type" hoặc theo trường dữ liệu.
"""

import asyncio
import base64
import hashlib
import io
import json
import logging
import time
import zlib
from datetime import datetime
from typing import Awaitable, Callable

from websockets.asyncio.client import connect

from trading_simulator.data.collector.ket_noi.neo.auth import TokenManager
from trading_simulator.data.collector.ket_noi.neo.config import VN_TZ, WS_MARKET_URL

log = logging.getLogger("neo.ws")

CHANNELS = ("marketInfo", "marketSession", "marketVolume", "stockInfo")

# Giao thức đồng bộ lược đồ Avro (NeoInvestSDK/stock_stream/models/ws_message.py, common/schema_mapping.py)
SCHEMA_ID_SYNC = 101
SYNC_SUCCESS = b"\x00"
SCHEMA_CHANNEL = {1: "marketData", 2: "marketInfo", 3: "stockInfo", 10: "marketVolume", 23: "fuTopNPrice",
                  26: "marketSession"}


class AvroDecoder:
    """Giải mã khung nhị phân của stock-stream: byte đầu = id lược đồ, phần sau = bản ghi Avro."""

    def __init__(self):
        self.schemas: dict[int, object] = {}

    def load(self, payload: bytes) -> int:
        from fastavro import parse_schema
        raw = json.loads(zlib.decompress(base64.b64decode(payload)).decode("utf-8"))
        self.schemas = {int(k): parse_schema(v) for k, v in raw.items()}
        return len(self.schemas)

    def decode(self, frame: bytes) -> tuple[int, dict | None]:
        from fastavro import schemaless_reader
        sid = frame[0]
        sch = self.schemas.get(sid)
        if sch is None:
            return sid, None
        return sid, schemaless_reader(io.BytesIO(frame[1:]), sch)

# Code mẫu Python trong tài liệu (mục 6.1) dùng thư viện websocket-client, thư viện này TỰ gửi header
# Origin = https://<host> khi kết nối wss://. Thư viện websockets thì không. Đây là khác biệt duy nhất
# giữa code mẫu và cách kết nối "theo tài liệu" của dự án, nên được thử như một phương án.
DOC_SAMPLE_ORIGIN = "https://neoapi.vpbanks.com.vn"

Handler = Callable[[str, dict, datetime], Awaitable[None] | None]


def detect_channel(msg: dict) -> str | None:
    for key in ("channel", "type"):
        if msg.get(key) in CHANNELS:
            return msg[key]
    if "symbol" in msg:
        return "stockInfo"
    if "indexCode" in msg and ("advances" in msg or "indexChange" in msg):
        return "marketInfo"
    if "indexCode" in msg and "volume" in msg:
        return "marketVolume"
    if "marketCode" in msg and "marketStatus" in msg:
        return "marketSession"
    return None


def unwrap(msg: dict) -> list[dict]:
    """Lấy phần dữ liệu nếu tin có vỏ bọc {"data": ...}."""
    data = msg.get("data")
    if isinstance(data, dict) and detect_channel(data):
        return [data]
    if isinstance(data, list) and data and all(isinstance(x, dict) for x in data):
        return data
    return [msg]


def auth_headers(token: str, device_id: str, device_type: str) -> dict:
    return {"Authorization": f"Bearer {token}", "x-device": device_id, "x-devicetype": device_type}


class MarketStream:
    def __init__(self, tokens: TokenManager, subscriptions: dict[str, list[str]], handler: Handler,
                 url: str = WS_MARKET_URL, device_id: str = "neo-du-an", device_type: str = "chrome",
                 send_headers: bool = False, origin: str | None = None,
                 silence_timeout: float = 90.0, auth_timeout: float = 10.0, protocol: str = "sync",
                 sync_with_auth: bool = False):
        """protocol: "sync" (Avro, như thư viện chính thức) hoặc "auth" (theo tài liệu mục 6.1)."""
        unknown = set(subscriptions) - set(CHANNELS)
        if unknown:
            raise ValueError(f"Kênh không có trong tài liệu: {unknown}")
        self._tokens = tokens
        self._subs = subscriptions
        self._handler = handler
        self._url = url
        self._device = (device_id, device_type)
        self.send_headers = send_headers
        self.origin = origin
        self._silence_timeout = silence_timeout
        self._auth_timeout = auth_timeout
        self._stop = asyncio.Event()
        self.auth_style = "string"
        self.protocol = protocol
        self.sync_with_auth = sync_with_auth
        self.decoder = AvroDecoder()

        self.connected = False            # đang kết nối VÀ đã xác thực
        self.authenticated_once = False
        self.last_message_at: datetime | None = None
        self.message_counts: dict[str, int] = {}
        self.reconnects = 0
        self.last_error: str | None = None

    def stop(self) -> None:
        self._stop.set()

    async def run(self) -> None:
        """Chạy đến khi stop(); tự kết nối lại (chờ 1, 2, 4... tối đa 60 giây)."""
        backoff = 1.0
        while not self._stop.is_set():
            session = asyncio.create_task(self._run_once())
            stopper = asyncio.create_task(self._stop.wait())
            done, _ = await asyncio.wait({session, stopper}, return_when=asyncio.FIRST_COMPLETED)
            if stopper not in done:
                stopper.cancel()
            if session not in done:
                session.cancel()
                try:
                    await session
                except BaseException:  # noqa: BLE001
                    pass
                break
            try:
                session.result()
                backoff = 1.0
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                self.last_error = f"{type(e).__name__}: {e}"
                log.warning("Mất kết nối WebSocket: %s", self.last_error)
            self.connected = False
            if self._stop.is_set():
                break
            self.reconnects += 1
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=backoff)
            except asyncio.TimeoutError:
                pass
            backoff = min(backoff * 2, 60.0)
        self.connected = False

    async def _open(self):
        headers = None
        if self.send_headers:
            headers = auth_headers(await self._tokens.get_token(), *self._device)
        ws = await connect(self._url, additional_headers=headers, origin=self.origin, open_timeout=10,
                           ping_interval=20, ping_timeout=20, max_size=None)
        if not self.authenticated_once and ws.response is not None:
            log.info("Bắt tay WebSocket: HTTP %s, header máy chủ: %s", ws.response.status_code,
                     dict(ws.response.headers.raw_items()))
        return ws

    async def _authenticate(self, ws) -> None:
        other = "object" if self.auth_style == "string" else "string"
        for style in (self.auth_style, other):
            token = await self._tokens.get_token()
            await ws.send(json.dumps({"action": "auth", "data": token if style == "string" else {"token": token}}))
            try:
                reply = await self._wait_auth_reply(ws)
            except asyncio.TimeoutError:
                log.warning("Máy chủ không phản hồi xác thực (dạng %s)", style)
                continue
            if reply.get("status") == "success":
                self.auth_style = style
                return
            log.warning("Xác thực bị từ chối (dạng %s): %.200s", style, reply.get("data"))
        raise PermissionError("Không xác thực được WebSocket với cả hai dạng tin trong tài liệu")

    async def _wait_auth_reply(self, ws) -> dict:
        deadline = time.monotonic() + self._auth_timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise asyncio.TimeoutError()
            raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
            try:
                msg = json.loads(raw)
            except (TypeError, ValueError):
                log.info("Tin khi chờ xác thực (không phải JSON): %.200r", raw)
                continue
            if isinstance(msg, dict) and msg.get("type") == "auth":
                return msg
            log.info("Tin khi chờ xác thực (không đúng dạng tài liệu): %.300s", raw)

    async def _sync(self, ws) -> None:
        """Đồng bộ lược đồ Avro (giao thức của thư viện chính thức)."""
        if self.sync_with_auth:      # phương án: gửi kèm tin xác thực trước (máy chủ bỏ qua nếu không cần)
            await ws.send(json.dumps({"action": "auth", "data": await self._tokens.get_token()}))
        await ws.send(json.dumps({"type": "sync", "data": ""}))
        deadline = time.monotonic() + self._auth_timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Máy chủ không gửi lược đồ Avro (sync) trong thời gian chờ")
            raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
            if isinstance(raw, str):
                log.info("Tin chữ khi chờ đồng bộ lược đồ: %.300s", raw)
                continue
            if not raw or raw[0] != SCHEMA_ID_SYNC:
                continue
            body = raw[1:]
            if body == SYNC_SUCCESS:
                if self.decoder.schemas:
                    return
                continue
            n = self.decoder.load(body)
            log.info("Nhận %d lược đồ Avro từ máy chủ: %s", n, sorted(self.decoder.schemas))
            await ws.send(json.dumps({"type": "sync", "data": hashlib.sha1(body).hexdigest()}))
            try:
                ok = await asyncio.wait_for(ws.recv(), timeout=5)
                if ok != bytes([SCHEMA_ID_SYNC]) + SYNC_SUCCESS:
                    log.info("Xác nhận đồng bộ không đúng dạng mong đợi: %.60r", ok)
            except asyncio.TimeoutError:
                log.info("Không nhận xác nhận đồng bộ; vẫn tiếp tục với lược đồ đã có")
            return

    async def _run_once(self) -> None:
        ws = await self._open()
        try:
            if self.protocol == "sync":
                await self._sync(ws)
            else:
                await self._authenticate(ws)
            for channel, ids in self._subs.items():
                if ids:
                    await ws.send(json.dumps({"type": "sub", "channel": channel, "listId": list(ids)}))
            self.connected = True
            self.authenticated_once = True
            log.info("WebSocket (%s) sẵn sàng, đã đăng ký %s", self.protocol,
                     {k: len(v) for k, v in self._subs.items()})
            while not self._stop.is_set():
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=self._silence_timeout)
                except asyncio.TimeoutError:
                    raise TimeoutError(f"Không có dữ liệu trong {self._silence_timeout:.0f} giây")
                await self._dispatch(raw)
        finally:
            self.connected = False
            await ws.close()

    async def _dispatch(self, raw) -> None:
        received_at = datetime.now(VN_TZ)
        if isinstance(raw, bytes) and self.protocol == "sync":
            if not raw or raw[0] == SCHEMA_ID_SYNC:
                return
            try:
                sid, item = self.decoder.decode(raw)
            except Exception as e:  # noqa: BLE001
                log.warning("Không giải mã được khung Avro (lược đồ %s): %s", raw[0], e)
                return
            if item is None:
                log.debug("Bỏ khung lược đồ chưa biết %s", sid)
                return
            channel = SCHEMA_CHANNEL.get(sid) or detect_channel(item) or "unknown"
            if channel not in CHANNELS:
                return                     # marketData / fuTopNPrice: dự án không dùng
            self.message_counts[channel] = self.message_counts.get(channel, 0) + 1
            self.last_message_at = received_at
            result = self._handler(channel, item, received_at)
            if asyncio.iscoroutine(result):
                await result
            return
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="replace")
        try:
            msg = json.loads(raw)
        except ValueError:
            log.warning("Bỏ tin không phải JSON: %.200s", raw)
            return
        if not isinstance(msg, dict):
            return
        for item in unwrap(msg):
            channel = detect_channel(item) or "unknown"
            self.message_counts[channel] = self.message_counts.get(channel, 0) + 1
            self.last_message_at = received_at
            result = self._handler(channel, item, received_at)
            if asyncio.iscoroutine(result):
                await result
