"""
Bộ ghi dữ liệu một phiên giao dịch (mục A1–A3 của dự án).

Nguyên tắc: CHỈ tự thu những gì không nguồn nào lưu lại. Phần lấy lại được về sau (nến, tổng hợp ngày, khối
ngoại, tự doanh, trần/sàn, sự kiện) do tai_lich_su.py tải từ SSI sau giờ đóng cửa.

Thứ phải tự thu trong phiên:
  - Sổ lệnh 3 bước giá theo thời gian của VN30 (NEO WebSocket, REST 2 giây dự phòng) — lõi của chấm khớp lệnh.
  - Sổ lệnh toàn HOSE thưa hơn (REST 10 giây) — so ngang vi cấu trúc, bảng giá phát lại.
  - Từng lệnh khớp kèm chiều chủ động (luồng SSI, nếu có khóa SSI) — kiểm chứng Lee–Ready.
  - Chỉ số, trạng thái phiên: WebSocket NEO; REST chỉ còn dự phòng thưa.

Luồng chạy:
  1. Đăng nhập NEO; lấy rổ VN30. 2. Chọn nguồn VN30 (WebSocket Avro đã xác thực > REST).
  3. Song song: HOSE, chỉ số, trạng thái phiên qua REST (giãn ra khi WebSocket chạy); luồng khớp lệnh SSI.
  4. 15:05 dừng, ghi báo cáo chất lượng. Số liệu cuối ngày không chụp từ NEO nữa: SSI cung cấp (tai_lich_su).
Tổng số request REST NEO luôn dưới giới hạn 5/giây (bộ giới hạn tần suất dùng chung cho mọi tác vụ).
"""

import asyncio
import logging
import time as _time
from dataclasses import dataclass, field
from datetime import datetime, time
from pathlib import Path
from typing import Callable

import httpx

from trading_simulator.data.collector.du_lieu.normalize import parse_trading_date
from trading_simulator.data.collector.du_lieu.quality import write_report
from trading_simulator.data.collector.du_lieu.store import DayStore
from trading_simulator.data.collector.ket_noi.neo.client import make_clients, make_http
from trading_simulator.data.collector.ket_noi.neo.config import API_BASE_URL, AUTH_URL, ROOT, VN_TZ, WS_MARKET_URL, Settings
from trading_simulator.data.collector.ket_noi.neo.errors import NeoApiError, NeoAuthError
from trading_simulator.data.collector.ket_noi.neo.rest import records
from trading_simulator.data.collector.ket_noi.neo.stream import DOC_SAMPLE_ORIGIN, MarketStream
from trading_simulator.data.collector.ket_noi.ssi.config import SSI_API_URL, SSI_STREAM_URL, load_ssi_settings
from trading_simulator.data.collector.ket_noi.ssi.rest import SSIClient
from trading_simulator.data.collector.ket_noi.ssi.stream import TradeStream

from trading_simulator.data.collector.thu_thap import khoa as K
from trading_simulator.data.collector.thu_thap import schedule as S
from trading_simulator.data.collector.thu_thap.keep_awake import keep_awake

log = logging.getLogger("neo.thu_thap")

INDEXES = ["VNINDEX", "VN30"]


@dataclass
class RunOptions:
    run_now: bool = False                 # bỏ qua chờ 08:55 (để chạy thử)
    stop_at: time = S.DEFAULT_STOP
    max_minutes: float | None = None      # dừng sau N phút (để chạy thử)
    auth_url: str = AUTH_URL
    api_base_url: str = API_BASE_URL
    ws_url: str = WS_MARKET_URL
    ws_probe_seconds: float = 25.0
    ssi_api_url: str = SSI_API_URL
    ssi_stream_url: str = SSI_STREAM_URL
    ssi: bool = True                      # bật luồng khớp lệnh SSI nếu .env có khóa
    now: Callable[[], datetime] = field(default=lambda: datetime.now(VN_TZ))
    report_dir: Path = ROOT / "bao_cao_chat_luong"


class Collector:
    def __init__(self, settings: Settings, opts: RunOptions):
        self.s = settings
        self.o = opts
        self.stop_event = asyncio.Event()
        self.store: DayStore | None = None
        self.stream: MarketStream | None = None
        self.ws_task: asyncio.Task | None = None
        self.ws_live = False
        self.errors: dict[str, int] = {}
        self.vn30: list[str] = []
        self.kiem_ngay_done = False
        self.ngay_nghi = False
        self._started = _time.monotonic()
        self.ssi_stream: TradeStream | None = None
        self.ssi_task: asyncio.Task | None = None

    # ------------------------------------------------------------------ chạy chính
    async def run(self) -> Path | None:
        now = self.o.now()
        if now.weekday() < 5 and not S.is_trading_weekday(now) and not self.o.run_now:
            log.info("Hôm nay %s không phải ngày giao dịch (cuối tuần hoặc nghỉ lễ trong config/ngay_nghi.json).",
                     now.date())
            return None
        ph = S.phase(now, self.o.stop_at)
        if ph == "sau_gio" and not self.o.run_now:
            # Số liệu cuối ngày (giá, KL, GT, khối ngoại) lấy từ SSI; ngoài giờ NEO không còn gì riêng để thu.
            log.info("Ngoài giờ giao dịch: không thu sổ lệnh. Số liệu cuối ngày lấy từ lịch sử SSI (tai_lich_su).")
            return None

        if K.dang_chay(self.s.data_dir, "thu_thap"):
            log.info("Một bộ thu thập khác đang chạy (lịch tự động hoặc giao diện): không chạy thêm.")
            return None
        K.danh_dau(self.s.data_dir, "thu_thap")
        nhip = asyncio.create_task(self._nhip())
        try:
            return await self._chay(ph)
        finally:
            nhip.cancel()
            K.bo(self.s.data_dir, "thu_thap")

    async def _nhip(self) -> None:
        while True:
            await asyncio.sleep(20)
            K.danh_dau(self.s.data_dir, "thu_thap")

    async def _chay(self, ph: str) -> Path | None:
        if ph == "cho" and not self.o.run_now:
            await self._wait_until_start()

        keep_awake(True)
        try:
            async with make_http() as http:
                self.tokens, self.rest = make_clients(self.s, http, self.o.auth_url, self.o.api_base_url)
                await self._login_with_retry()
                await self._load_vn30()
                self.store = DayStore(self.s.data_dir, self.o.now().date())
                self.store.log_event(self.o.now(), "start", f"vn30={len(self.vn30)} mode={self.s.mode}")
                log.info("Lưu vào %s", self.store.path)

                # REST ghi ngay từ đầu; WebSocket được thử song song (REST tự giãn ra khi WebSocket chạy)
                tasks = [
                    asyncio.create_task(self._choose_vn30_source()),
                    asyncio.create_task(self._loop("vn30", self._poll_vn30)),
                    asyncio.create_task(self._loop("hose", self._poll_hose)),
                    asyncio.create_task(self._loop("index", self._poll_index)),
                    asyncio.create_task(self._loop("status", self._poll_status)),
                    asyncio.create_task(self._clock()),
                    asyncio.create_task(self._stats()),
                    asyncio.create_task(self._ssi_trades(http)),
                ]
                try:
                    await self.stop_event.wait()
                finally:
                    for t in tasks:
                        t.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    await self._shutdown()
                return self.store.path
        finally:
            keep_awake(False)

    async def _shutdown(self) -> None:
        if self.stream:
            self.stream.stop()
        if self.ssi_stream:
            self.ssi_stream.stop()
        for t in (self.ws_task, self.ssi_task):
            if t:
                await asyncio.wait({t}, timeout=10)
        if self.store:
            self.store.log_event(self.o.now(), "stop",
                                 f"stats={self.store.stats} rest_requests={self.rest.request_count} "
                                 f"logins={self.tokens.login_count} errors={self.errors}")
            self.store.close()
            if self.ngay_nghi:
                for suffix in ("", "-wal", "-shm"):
                    Path(str(self.store.path) + suffix).unlink(missing_ok=True)
                log.info("Đã xóa file rỗng của ngày nghỉ")
                return
            try:
                out, m = write_report(self.store.path, self.o.report_dir)
                log.info("Báo cáo chất lượng: %s (%s)", out, "ĐẠT" if m.get("ok") else "CẦN XEM LẠI")
            except Exception as e:  # noqa: BLE001
                log.warning("Không tạo được báo cáo chất lượng: %s", e)

    # ------------------------------------------------------------------ khởi động
    async def _wait_until_start(self) -> None:
        while True:
            now = self.o.now()
            if S.phase(now, self.o.stop_at) != "cho":
                return
            start = datetime.combine(now.date(), S.START, VN_TZ)
            wait = (start - now).total_seconds()
            log.info("Chưa đến giờ. Sẽ bắt đầu ghi lúc %s (còn %.0f phút). Cứ để máy bật.",
                     S.START.strftime("%H:%M"), wait / 60)
            await asyncio.sleep(min(max(wait, 1), 600))

    async def _login_with_retry(self) -> None:
        for attempt in range(1, 11):
            try:
                await self.tokens.get_token()
                return
            except NeoAuthError as e:
                if e.http_status is not None and e.http_status < 500 and e.http_status != 0:
                    raise SystemExit(f"Đăng nhập thất bại: {e} (HTTP {e.http_status}, mã {e.code}). "
                                     "Kiểm tra NEO_USERNAME/NEO_PASSWORD trong .env")
                log.warning("Chưa đăng nhập được (lần %d/10): %s. Thử lại sau 30 giây", attempt, e)
                await asyncio.sleep(30)
        raise SystemExit("Không đăng nhập được sau 10 lần thử. Kiểm tra mạng.")

    async def _load_vn30(self) -> None:
        for attempt in range(1, 11):
            try:
                rows = await self.rest.get_all_pages("/stock/stockDetailByIndex", {"indexCode": "VN30"})
                self.vn30 = sorted({str(r["symbol"]).upper() for r in rows if r.get("symbol")})
                if self.vn30:
                    log.info("Rổ VN30: %d mã", len(self.vn30))
                    return
            except NeoAuthError as e:
                raise SystemExit(f"API từ chối truy cập: {e}")
            except (NeoApiError, httpx.HTTPError) as e:
                log.warning("Chưa lấy được rổ VN30 (lần %d/10): %s", attempt, e)
            await asyncio.sleep(15)
        raise SystemExit("Không lấy được danh sách VN30")

    async def _choose_vn30_source(self) -> None:
        if self.s.mode == "rest":
            self.store.log_event(self.o.now(), "mode", "REST (theo cấu hình NEO_MODE=rest)")
            log.info("Nguồn VN30: REST mỗi %.0f giây (theo cấu hình)", self.s.vn30_seconds)
            return
        attempts = [  # (giao thức, gửi tin auth trước sync, header xác thực lúc bắt tay, Origin, mô tả)
            # Thử 04/11: không gửi auth vẫn nhận lược đồ và chỉ số nhưng KHÔNG nhận stockInfo; gửi auth trước thì nhận đủ.
            ("sync", True, False, None, "xác thực rồi đồng bộ lược đồ Avro"),
            ("sync", False, False, None, "đồng bộ lược đồ Avro như thư viện chính thức NeoInvestSDK"),
            ("auth", False, False, None, "theo tài liệu"),
            ("auth", False, False, DOC_SAMPLE_ORIGIN, "theo tài liệu + Origin như code mẫu"),
            ("auth", False, True, DOC_SAMPLE_ORIGIN, "kèm header xác thực + Origin (ngoài tài liệu)"),
        ]
        for proto, sync_auth, with_headers, origin, how in attempts:
            stream = self._make_stream(with_headers, origin, proto, sync_auth)
            task = asyncio.create_task(stream.run())
            deadline = _time.monotonic() + self.o.ws_probe_seconds
            try:
                while _time.monotonic() < deadline and not stream.authenticated_once:
                    await asyncio.sleep(0.5)
            except asyncio.CancelledError:  # bộ ghi dừng giữa lúc đang thử: đóng kết nối thử
                stream.stop()
                await asyncio.gather(task, return_exceptions=True)
                raise
            if stream.authenticated_once:
                self.stream, self.ws_task = stream, task
                self.store.log_event(self.o.now(), "mode", f"WebSocket {how}" +
                                     (f", kiểu xác thực {stream.auth_style}" if proto == "auth" else ""))
                log.info("Nguồn VN30: WebSocket (%s)", how)
                return
            log.info("WebSocket (%s): chưa xác thực được", how)
            stream.stop()
            await asyncio.gather(task, return_exceptions=True)
        if self.s.mode == "ws":
            self.stream = self._make_stream(False, None, "sync", True)
            self.ws_task = asyncio.create_task(self.stream.run())
            self.store.log_event(self.o.now(), "mode", "WebSocket chưa xác thực; vẫn thử tiếp, REST chạy song song")
        else:
            self.store.log_event(self.o.now(), "mode", "REST (WebSocket không xác thực được)")
        log.info("Nguồn VN30: REST mỗi %.0f giây (WebSocket không xác thực được)", self.s.vn30_seconds)

    def _make_stream(self, with_headers: bool, origin: str | None, protocol: str = "sync",
                     sync_with_auth: bool = False) -> MarketStream:
        return MarketStream(
            self.tokens,
            {"stockInfo": self.vn30, "marketInfo": INDEXES, "marketVolume": INDEXES, "marketSession": ["HOSE"]},
            self._on_ws, url=self.o.ws_url, device_id=self.s.device_id, device_type=self.s.device_type,
            send_headers=with_headers, origin=origin, protocol=protocol, sync_with_auth=sync_with_auth)

    # ------------------------------------------------------------------ dữ liệu WebSocket
    def _on_ws(self, channel: str, payload: dict, received: datetime) -> None:
        received = self.o.now()     # cùng một đồng hồ với REST (ngoài thực tế là giờ thật; khi kiểm thử là giờ giả lập)
        if channel == "stockInfo":
            self.store.add_stock("ws", payload, received, allow_partial=True)
        elif channel in ("marketInfo", "marketVolume"):
            self.store.add_index("ws_" + channel, payload, received)
        elif channel == "marketSession":
            self.store.add_session("ws", payload, received)
        else:
            self.store._raw(received.isoformat(), "ws", "unknown", None, "unknown_channel", payload, anomaly=True)

    # ------------------------------------------------------------------ luồng khớp lệnh SSI
    async def _ssi_trades(self, http) -> None:
        """Luồng `trade` của SSI cho rổ VN30: mỗi lệnh khớp kèm chiều chủ động. Không có khóa thì bỏ qua."""
        if not self.o.ssi:
            return
        s = load_ssi_settings()
        if not s.co_khoa or s.stream == "off":
            self.store.log_event(self.o.now(), "ssi", "không dùng luồng SSI (chưa có khóa hoặc SSI_STREAM=off)")
            return
        try:
            client = SSIClient(s, http, self.o.ssi_api_url)
            await client.dang_nhap()
        except Exception as e:  # noqa: BLE001
            self._error("ssi", e)
            self.store.log_event(self.o.now(), "ssi", "không đăng nhập được SSI; chỉ dùng NEO")
            return
        # Mỗi chủ đề nhận MỘT mã hoặc một khoảng "A-B"; "@*" để máy chủ rải sàn ra từng mã (ssi-sdk utils/topic.py).
        # Trước đây ghép "trade.ACB-BCB-BID-..." nên máy chủ chỉ hiểu khoảng ACB–BCB: luồng chỉ phủ ~53 mã đầu bảng chữ cái.
        topics = ["trade.HOSE@*"]
        self.ssi_stream = TradeStream(client.token, topics, self._on_ssi, url=self.o.ssi_stream_url)
        self.ssi_task = asyncio.create_task(self.ssi_stream.run())
        await asyncio.sleep(30)
        st = self.ssi_stream
        if st.rejected:
            self.store.log_event(self.o.now(), "ssi", f"máy chủ SSI từ chối luồng dữ liệu: {st.rejected}")
        else:
            self.store.log_event(self.o.now(), "ssi", f"luồng khớp lệnh SSI {'ĐANG CHẠY' if st.connected else 'chưa kết nối'}"
                                 f", tin={sum(st.message_counts.values())}")
        await self.ssi_task

    def _on_ssi(self, kenh: str, data: dict, received: datetime) -> None:
        if kenh == "trade":
            self.store.add_trade("ssi", data, self.o.now())

    # ------------------------------------------------------------------ các vòng chụp REST
    async def _loop(self, name: str, fn) -> None:
        while not self.stop_event.is_set():
            ph = S.phase(self.o.now(), self.o.stop_at)
            self.ws_live = bool(self.stream and self.stream.connected)
            base = {"vn30": self.s.vn30_seconds, "hose": self.s.hose_seconds,
                    "index": self.s.index_seconds, "status": 30.0}[name]
            wait = S.interval(name, ph, base, self.ws_live)
            started = _time.monotonic()
            try:
                await fn()
            except NeoAuthError as e:
                self._error(name, e)
                wait = max(wait, 60.0)  # bị từ chối quyền: thử lại thưa, không dồn request
            except (NeoApiError, httpx.HTTPError) as e:
                self._error(name, e)
            except Exception as e:  # noqa: BLE001
                self._error(name, e)
            await asyncio.sleep(max(0.0, wait - (_time.monotonic() - started)))

    def _error(self, name: str, e: Exception) -> None:
        self.errors[name] = self.errors.get(name, 0) + 1
        msg = f"{name}: {type(e).__name__}: {e}"
        log.warning(msg)
        if self.errors[name] <= 20 or self.errors[name] % 50 == 0:
            self.store.log_event(self.o.now(), "error", msg[:500])

    async def _poll_vn30(self) -> None:
        rows = await self.rest.get_all_pages("/stock/stockDetailByIndex", {"indexCode": "VN30"})
        now = self.o.now()
        for r in rows:
            self.store.add_stock("rest_vn30", r, now)

    async def _poll_hose(self) -> None:
        rows = await self._hose_stocks()
        now = self.o.now()
        for r in rows:
            self.store.add_stock("rest_hose", r, now)

    async def _hose_stocks(self) -> list[dict]:
        """Chỉ cổ phiếu (stockType ST). Kiểm thử 03/11/2026: không lọc thì API trả 767 mã gồm cả CW, ETF, quỹ."""
        rows = await self.rest.get_all_pages("/stock/stockDetail", {"marketCode": "HOSE", "stockType": "ST"})
        return [r for r in rows if str(r.get("stockType") or "ST").upper() == "ST"]

    async def _poll_index(self) -> None:
        data = await self.rest.get("/market/marketIndexDetail", {"indexCode": "ALL"})
        now = self.o.now()
        for r in records(data):
            self.store.add_index("rest_index", r, now)

    async def _poll_status(self) -> None:
        data = await self.rest.get("/market/marketStatus", {"marketCode": "ALL"})
        now = self.o.now()
        for r in records(data):
            self.store.add_session("rest_status", r, now)

    # ------------------------------------------------------------------ đồng hồ, thống kê
    async def _clock(self) -> None:
        while not self.stop_event.is_set():
            await asyncio.sleep(0.25)       # commit dày: giao diện thấy tin WebSocket mới gần như ngay
            self.store.commit()
            now = self.o.now()
            if not self.kiem_ngay_done and now.time() >= time(9, 20):
                self.kiem_ngay_done = True
                if self._la_ngay_nghi(now):
                    log.warning("Dữ liệu vẫn là của ngày giao dịch trước: hôm nay sàn nghỉ. Dừng bộ ghi.")
                    self.store.log_event(now, "ngay_nghi", "tradingDate khác hôm nay sau 09:20")
                    self.ngay_nghi = True
                    self.stop_event.set()
                    continue
            if now.time() >= self.o.stop_at or (
                    self.o.max_minutes and _time.monotonic() - self._started >= self.o.max_minutes * 60):
                log.info("Đến giờ dừng")
                self.stop_event.set()

    def _la_ngay_nghi(self, now: datetime) -> bool:
        """Sau 09:20 mà mọi tradingDate trong dữ liệu đều khác hôm nay -> ngày nghỉ không có trong danh sách."""
        rows = self.store.conn.execute("SELECT DISTINCT trading_date FROM static").fetchall()
        ngay = {parse_trading_date(r[0]) for r in rows if r[0]}
        ngay.discard(None)
        return bool(ngay) and now.date() not in ngay

    async def _stats(self) -> None:
        last = dict(self.store.stats)
        while not self.stop_event.is_set():
            await asyncio.sleep(60)
            st = self.store.stats
            delta = {k: st[k] - last.get(k, 0) for k in ("quote", "idx", "duplicate", "partial")}
            last = dict(st)
            ws = "không dùng"
            if self.stream:
                ws = f"{'ĐANG CHẠY' if self.stream.connected else 'mất kết nối'}, tin={sum(self.stream.message_counts.values())}"
            if self.ssi_stream:
                ws += (f" | SSI: {'ĐANG CHẠY' if self.ssi_stream.connected else ('từ chối' if self.ssi_stream.rejected else 'mất kết nối')}"
                       f", khớp={self.store.stats.get('trade', 0)}")
            detail = (f"phút qua: {delta} | WS: {ws} | REST đã gọi: {self.rest.request_count} | "
                      f"token còn {self.tokens.seconds_left / 60:.0f} phút | lỗi: {self.errors or 0}")
            log.info("Thống kê: %s", detail)
            self.store.log_event(self.o.now(), "stats", detail)


async def run_collector(settings: Settings, opts: RunOptions) -> Path | None:
    return await Collector(settings, opts).run()
