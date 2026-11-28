"""
Luồng dữ liệu trực tiếp SSI (kênh DATA). Bộ ghi NEO chỉ dùng topic `trade` (mỗi lệnh khớp kèm NHÃN CHIỀU CHỦ ĐỘNG);
bộ ghi SSI (thu_thap/thu_ssi.py) dùng thêm quote/room/trade.index/market.flag. Handler nhận (kênh, data, giờ nhận);
kênh "index" là trade.index.<mã chỉ số>.

Đây là thứ duy nhất của SSI không lấy lại được về sau (API lịch sử chỉ có nến), và NEO không có
(kênh marketData của NEO chỉ có màu tăng/giảm so với tham chiếu). Dùng để kiểm chứng phương pháp Lee–Ready.

Giao thức (tài liệu SSI API Overview, mục WebSocket):
  - Kết nối wss://stream.ssi.com.vn/ws/v3 với header Authorization: Bearer <token>
  - Gửi {"method":"SUBSCRIBE","channel":"DATA","topics":["trade.vn30"]}
  - Máy chủ gửi {"method":"PING","channel":"HEARTBEAT","time":...} -> trả {"method":"PONG",...}
  - Tin dữ liệu: {"topic":"trade.FPT","data":{"s","t","p","q","a","si","o","h","l","v"}}; si = B (mua chủ động) / S
  - Từ chối: máy chủ nhận kết nối rồi gửi {"code":401|403|429,"msg":...} và đóng.

Token không có OTP. Theo tài liệu, quyền dữ liệu không cần OTP; nếu máy chủ vẫn đòi OTP (mã 401016) thì luồng
tự tắt và ghi rõ lý do — bộ thu thập vẫn chạy bình thường với NEO.
"""

import asyncio
import json
import logging
from datetime import datetime
from typing import Callable

from websockets.asyncio.client import connect

from trading_simulator.data.collector.ket_noi.neo.config import VN_TZ

from trading_simulator.data.collector.ket_noi.ssi.config import SSI_STREAM_URL

log = logging.getLogger("ssi.stream")


class TradeStream:
    def __init__(self, token_fn, topics: list[str], handler: Callable[[str, dict, datetime], None],
                 url: str = SSI_STREAM_URL, max_reject: int = 2):
        self._token_fn = token_fn
        self.topics = topics
        self._handler = handler
        self.url = url
        self._stop = asyncio.Event()
        self.connected = False
        self.ever_data = False
        self.rejected: str | None = None       # lý do máy chủ từ chối (đã tắt luồng)
        self.message_counts: dict[str, int] = {}
        self.reconnects = 0
        self._reject_count = 0
        self._max_reject = max_reject

    def stop(self) -> None:
        self._stop.set()

    async def run(self) -> None:
        delay = 2.0
        while not self._stop.is_set() and not self.rejected:
            try:
                await self._run_once()
                delay = 2.0
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.warning("Luồng SSI lỗi: %s: %s", type(e).__name__, str(e)[:200])
            self.connected = False
            if self._stop.is_set() or self.rejected:
                break
            self.reconnects += 1
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass
            delay = min(60.0, delay * 2)

    async def _run_once(self) -> None:
        token = await self._token_fn()
        async with connect(self.url, additional_headers={"Authorization": f"Bearer {token}"},
                           open_timeout=15, ping_interval=20, max_size=None) as ws:
            self.connected = True
            try:
                await ws.send(json.dumps({"method": "SUBSCRIBE", "channel": "DATA", "topics": self.topics}))
            except Exception:  # noqa: BLE001  máy chủ có thể đã gửi lý do từ chối rồi đóng: vẫn đọc tin đó
                pass
            stop_task = asyncio.create_task(self._stop.wait())
            try:
                while not self._stop.is_set():
                    recv = asyncio.create_task(ws.recv())
                    done, _ = await asyncio.wait({recv, stop_task}, return_when=asyncio.FIRST_COMPLETED)
                    if stop_task in done:
                        recv.cancel()
                        break
                    await self._xu_ly(ws, recv.result())
                    if self.rejected:
                        break
            finally:
                stop_task.cancel()

    async def _xu_ly(self, ws, raw) -> None:
        try:
            m = json.loads(raw)
        except (TypeError, ValueError):
            return
        if not isinstance(m, dict):
            return
        method = str(m.get("method") or "").upper()
        if method == "PING":
            await ws.send(json.dumps({"method": "PONG", "channel": "HEARTBEAT", "time": m.get("time")}))
            return
        if "topic" not in m and m.get("code") not in (None, 200, "200") and "msg" in m:
            self._reject_count += 1
            ly_do = f"mã {m.get('code')}: {str(m.get('msg'))[:120]}"
            log.warning("Máy chủ SSI từ chối luồng dữ liệu (%s)", ly_do)
            if str(m.get("code")) in ("401016", "403") or self._reject_count >= self._max_reject:
                self.rejected = ly_do
            return
        topic = m.get("topic")
        data = m.get("data")
        if not isinstance(topic, str) or not isinstance(data, dict):
            return       # ack SUBSCRIBE, heartbeat của máy chủ...
        kenh = "index" if topic.lower().startswith("trade.index.") else topic.split(".")[0].lower()
        self.message_counts[kenh] = self.message_counts.get(kenh, 0) + 1
        self.ever_data = True
        self._handler(kenh, data, datetime.now(VN_TZ))
