"""
BỘ GHI TRỰC TIẾP TỪ SSI — dùng khi máy KHÔNG có tài khoản NEO (hoặc NEO từ chối: sai IP, hết quyền).

SSI FastConnect chỉ cần khóa API trong .env (không cần IP tĩnh, không cần tài khoản giao dịch), nên ai mở giao diện cũng
có bảng giá trực tiếp. Bộ ghi này ghi CÙNG định dạng file ngày với bộ ghi NEO (data/YYYY-MM-DD.sqlite): mọi trang của
giao diện (bảng giá, sàn mô phỏng, phân tích) chạy y như nhau, chỉ khác nhãn nguồn.

Luồng wss://stream.ssi.com.vn/ws/v3 (chủ đề theo thư viện chính thức ssi-sdk 3.3.2, utils/topic.py):
  quote.HOSE@*        sổ lệnh 3 bước giá từng mã HOSE: {"s","t","bids":[[giá,KL],...],"asks":[...]}
  trade.HOSE@*        từng lệnh khớp: {"s","t","p","q","si"(B/S),"v"(tổng KL),"o","h","l","a"(giá bình quân)}
  room.HOSE@*         khối ngoại: {"s","t","tr","cr","bq","bv","sq","sv"}
  trade.index.VNINDEX / trade.index.VN30   chỉ số: phiên 09/11/2026 máy chủ chỉ gửi {"s","t","v"} với "v" = TỔNG KHỐI
      LƯỢNG KHỚP lũy kế (đối chiếu: 498.610.877 = kl_khop VNINDEX cuối ngày của SSI), không phải điểm chỉ số.
      Nên: điểm lấy từ trường nào có giá trị gần tham chiếu (tự dò, nếu máy chủ có gửi), không có thì ƯỚC TÍNH theo vốn
      hóa từ giá các mã (tham chiếu × Σ KL niêm yết·giá / Σ KL niêm yết·tham chiếu); tăng/giảm/đứng, giá trị khớp tính
      từ bảng giá của chính bộ ghi. Có quyền indexsummary thì điểm, độ rộng, KL/GT lấy thẳng số sàn tính (kể cả điểm
      dự kiến trong ATO); không có quyền thì trước 09:15 chỉ số = tham chiếu. SSI không gửi giá khớp dự kiến từng mã
      trong ATO (quote chỉ có bids/asks, trade chỉ có lệnh đã khớp); NEO stockInfo thì có.
  market.flag         phiên: {"b","t","f"} (ATO, LO, ATC, ...)
  ("@*" = máy chủ rải sàn/rổ ra từng mã; thiếu "@*" thì không nhận được tin nào.)

Trần/sàn/tham chiếu, tên công ty, rổ VN30: REST masterdata / securitiesByBoard lúc khởi động. Phiên 09/11 masterdata
lúc 08:55 mới có 14/400 mã -> mã thiếu tạm lấy tham chiếu = giá đóng cửa phiên trước (lịch sử SSI), trần/sàn ±7% làm tròn
theo bước giá, và hỏi lại masterdata mỗi 2 phút đến khi đủ. Mỗi loại tin, vài khung đầu được lưu NGUYÊN VĂN (bảng raw,
lý do "ssi_frame") để đối chiếu định dạng.
Ghi theo nhịp: VN30 mỗi 0,5 giây (src ssi_vn30), các mã khác mỗi 10 giây (src ssi_hose), chỉ mã có thay đổi.
Từng lệnh khớp kèm chiều chủ động ghi vào bảng trade như cũ. Tin đầu tiên của mỗi chủ đề được lưu nguyên văn (bảng raw)
để kiểm tra định dạng. Chỉ đọc dữ liệu: không có đường dẫn đặt lệnh nào trong mã.
"""

import asyncio
import logging
import time as _time
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Callable

from trading_simulator.data.collector.du_lieu import lich_su as LS
from trading_simulator.data.collector.du_lieu.normalize import to_int, to_number
from trading_simulator.data.collector.du_lieu.quality import write_report
from trading_simulator.data.collector.du_lieu.store import DayStore
from trading_simulator.data.collector.ket_noi.neo.client import make_http
from trading_simulator.data.collector.ket_noi.neo.config import ROOT, VN_TZ
from trading_simulator.data.collector.ket_noi.ssi.config import SSI_API_URL, SSI_STREAM_URL, load_ssi_settings
from trading_simulator.data.collector.ket_noi.ssi.rest import SSIClient, SSIError
from trading_simulator.data.collector.ket_noi.ssi.stream import TradeStream
from trading_simulator.data.collector.luat import hose as H
from trading_simulator.data.collector.thu_thap import khoa as K
from trading_simulator.data.collector.thu_thap import schedule as S
from trading_simulator.data.collector.thu_thap.keep_awake import keep_awake

log = logging.getLogger("ssi.thu_thap")

CHU_DE = ["quote.HOSE@*", "trade.HOSE@*", "room.HOSE@*", "trade.index.VNINDEX", "trade.index.VN30", "market.flag"]
NHIP_VN30, NHIP_HOSE = 0.5, 10.0     # giây; bảng giá làm mới 0,5 giây nên VN30 ghi cùng nhịp
# Tổng hợp chỉ số do sàn tính (điểm, tăng/giảm/đứng, KL/GT khớp; có cả điểm dự kiến trong ATO). Cần quyền riêng
# stream:DATA:indexsummary nên đi luồng riêng: máy chủ từ chối thì luồng chính vẫn chạy, chỉ số quay về cách ước tính.
CHU_DE_TONG_HOP = ["indexsummary.VNINDEX", "indexsummary.VN30"]


def gia_tri_dung_don_vi(gt, kl) -> int | None:
    """Giá trị khớp của chỉ số về đồng: nếu máy chủ gửi theo nghìn/triệu đồng thì giá bình quân (gt/kl) sẽ < 100đ."""
    gt, kl = to_number(gt), to_number(kl)
    if gt is None:
        return None
    if kl:
        for _ in range(3):
            if gt / kl >= 100:
                break
            gt *= 1000
    return int(round(gt))


def _gio(t, nhan: datetime) -> str:
    """Giờ của tin ('HH:MM:SS', ISO, hoặc mili giây kể từ 1970) -> 'HH:MM:SS'; không đọc được thì giờ nhận."""
    s = str(t or "").strip()
    try:
        if s.isdigit() and len(s) >= 12:
            return datetime.fromtimestamp(int(s) / 1000, VN_TZ).strftime("%H:%M:%S")
        if len(s) >= 8 and s[2] == ":":
            return time.fromisoformat(s[:8]).strftime("%H:%M:%S")
        if "T" in s or " " in s:
            d = datetime.fromisoformat(s.replace(" ", "T"))
            return (d if d.tzinfo else d.replace(tzinfo=VN_TZ)).astimezone(VN_TZ).strftime("%H:%M:%S")
    except (ValueError, OSError):
        pass
    return nhan.strftime("%H:%M:%S")


def ap_tin(m: dict, kenh: str, d: dict) -> bool:
    """Ghép một tin SSI vào bản ghi kiểu NEO stockInfo `m` của mã (đặt tên trường như NEO để dùng lại normalize/store).
    Trả True nếu có trường thay đổi."""
    moi: dict = {}
    if kenh == "quote":
        for ben, ten in (("bids", "bid"), ("asks", "ask")):
            muc = d.get(ben) if isinstance(d.get(ben), list) else []
            for i in range(3):
                x = muc[i] if i < len(muc) and isinstance(muc[i], (list, tuple)) and len(muc[i]) >= 2 else (None, None)
                gia = x[0]
                # SSI gửi bước giá trống là 0; NEO để trống (NULL). Ghi như NEO, nếu không 0 bị coi là giá ngoài biên độ
                gia = gia if isinstance(gia, str) and not _la_so(gia) else (to_number(gia) or None)
                moi[f"{ten}Price{i + 1}"] = gia
                moi[f"{ten}Vol{i + 1}"] = to_int(x[1]) if gia is not None else None
    elif kenh == "trade":
        p, q, v, a = to_number(d.get("p")), to_int(d.get("q")), to_int(d.get("v")), to_number(d.get("a"))
        if p:
            moi.update({"closePrice": p, "closeVol": q})
        if v is not None:
            moi["totalTradingVolume"] = v
            if a:
                moi["totalTradingValue"] = int(round(a * v))
        for k, nk in (("o", "openPrice"), ("h", "highPrice"), ("l", "lowPrice"), ("a", "averagePrice")):
            if to_number(d.get(k)):
                moi[nk] = to_number(d.get(k))
    elif kenh == "room":
        for k, nk in (("tr", "foreignRoom"), ("cr", "foreignRemain"), ("bq", "foreignBuyVolume"),
                      ("bv", "foreignBuyValue"), ("sq", "foreignSellVolume"), ("sv", "foreignSellValue")):
            if d.get(k) is not None:
                moi[nk] = to_int(d.get(k))
    doi = any(m.get(k) != v for k, v in moi.items())
    m.update(moi)
    return doi


_KHONG_PHAI_DIEM = {"s", "b", "t", "ss", "v", "c", "cr", "adv", "dec", "nc", "ce", "fl", "tmq", "tmv", "tq", "tv", "tqp",
                    "tvp"}


def tim_khoa_diem(d: dict, tc: float | None) -> str | None:
    """Trường chứa ĐIỂM chỉ số: giá trị số nằm trong ±10% tham chiếu (không đoán theo tên)."""
    if not tc:
        return None
    for k, v in d.items():
        x = to_number(v) if k not in _KHONG_PHAI_DIEM else None
        if x and abs(x / tc - 1) <= 0.10:
            return k
    return None


def _la_so(s: str) -> bool:
    try:
        float(s)
        return True
    except ValueError:
        return False


class ThuSSI:
    def __init__(self, data_dir: Path, run_now: bool = False, stop_at: time = S.DEFAULT_STOP,
                 max_minutes: float | None = None, api_url: str = SSI_API_URL, stream_url: str = SSI_STREAM_URL,
                 now: Callable[[], datetime] = lambda: datetime.now(VN_TZ),
                 report_dir: Path = ROOT / "bao_cao_chat_luong"):
        self.data_dir, self.run_now, self.stop_at, self.max_minutes = data_dir, run_now, stop_at, max_minutes
        self.api_url, self.stream_url, self.now, self.report_dir = api_url, stream_url, now, report_dir
        self.store: DayStore | None = None
        self.stream: TradeStream | None = None
        self.stop_event = asyncio.Event()
        self.vn30: set[str] = set()
        self.ma: dict[str, dict] = {}            # mã -> bản ghi kiểu NEO stockInfo (đủ trường)
        self.doi: set[str] = set()               # mã có thay đổi chưa ghi
        self.phien: str | None = None
        self._started = _time.monotonic()
        self.thieu_gia: set[str] = set()         # mã chưa có trần/sàn/tham chiếu thật từ masterdata
        self.dong_truoc: dict[str, float] = {}   # giá đóng cửa phiên trước (tham chiếu tạm)
        self.tc_cs: dict[str, float] = {}        # điểm tham chiếu chỉ số (đóng cửa phiên trước)
        self.kl_ny: dict[str, float] = {}        # khối lượng niêm yết (trọng số ước tính chỉ số)
        self.cs_moi: dict[str, float] = {}       # chỉ số -> lúc nhận khung gần nhất (monotonic)
        self.cs_kl: dict[str, int] = {}          # chỉ số -> tổng KL khớp lũy kế máy chủ gửi ("v")
        self.khoa_diem: dict[str, str] = {}      # chỉ số -> trường chứa điểm (nếu máy chủ có gửi)
        self.cs_diem: dict[str, float] = {}      # chỉ số -> điểm thật gần nhất máy chủ gửi
        self.cs_tong: dict[str, dict] = {}       # chỉ số -> khung indexsummary gần nhất (độ rộng, KL/GT do sàn tính)
        self.stream_th: TradeStream | None = None
        self._mau_khung: dict[tuple, int] = {}

    async def run(self) -> Path | None:
        now = self.now()
        if not S.is_trading_weekday(now) and not self.run_now:
            log.info("Hôm nay không phải ngày giao dịch.")
            return None
        ph = S.phase(now, self.stop_at)
        if ph == "sau_gio" and not self.run_now:
            log.info("Ngoài giờ giao dịch: không thu.")
            return None
        if K.dang_chay(self.data_dir, "thu_thap"):
            log.info("Một bộ thu thập khác đang chạy: không chạy thêm.")
            return None
        K.danh_dau(self.data_dir, "thu_thap")
        nhip = asyncio.create_task(self._nhip())
        try:
            if ph == "cho" and not self.run_now:
                await self._cho()
            keep_awake(True)
            return await self._chay()
        finally:
            keep_awake(False)
            nhip.cancel()
            K.bo(self.data_dir, "thu_thap")

    async def _nhip(self) -> None:
        while True:
            await asyncio.sleep(20)
            K.danh_dau(self.data_dir, "thu_thap")

    async def _cho(self) -> None:
        while S.phase(self.now(), self.stop_at) == "cho":
            start = datetime.combine(self.now().date(), S.START, VN_TZ)
            log.info("Chưa đến giờ, sẽ bắt đầu lúc %s.", S.START.strftime("%H:%M"))
            await asyncio.sleep(min(max((start - self.now()).total_seconds(), 1), 600))

    async def _chay(self) -> Path:
        s = load_ssi_settings()
        if not s.co_khoa:
            raise SystemExit("Thiếu SSI_API_KEY / SSI_API_SECRET trong .env: không có nguồn dữ liệu trực tiếp nào.")
        async with make_http() as http:
            client = SSIClient(s, http, self.api_url)
            await client.dang_nhap()
            await self._nap_danh_muc(client)
            self.store = DayStore(self.data_dir, self.now().date())
            self.store.log_event(self.now(), "start", f"nguon=SSI vn30={len(self.vn30)} ma={len(self.ma)}")
            log.info("Nguồn trực tiếp: SSI FastConnect. Lưu vào %s", self.store.path)
            self.stream = TradeStream(client.token, CHU_DE, self._tin, url=self.stream_url)
            self.stream_th = TradeStream(client.token, CHU_DE_TONG_HOP, self._tin, url=self.stream_url, max_reject=1)
            tasks = [asyncio.create_task(x) for x in (self.stream.run(), self.stream_th.run(), self._ghi(),
                                                       self._dong_ho(), self._thong_ke(), self._bo_sung_gia(client))]
            try:
                await self.stop_event.wait()
            finally:
                self.stream.stop()
                self.stream_th.stop()
                for t in tasks:
                    t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                self._ghi_het(self.now())
                self.store.log_event(self.now(), "stop", f"stats={self.store.stats} tin={self.stream.message_counts}"
                                     + (f" tu_choi={self.stream.rejected}" if self.stream.rejected else ""))
                self.store.close()
                try:
                    out, m = write_report(self.store.path, self.report_dir)
                    log.info("Báo cáo chất lượng: %s (%s)", out, "ĐẠT" if m.get("ok") else "CẦN XEM LẠI")
                except Exception as e:  # noqa: BLE001
                    log.warning("Không tạo được báo cáo chất lượng: %s", e)
            return self.store.path

    async def _nap_danh_muc(self, client: SSIClient) -> None:
        """Mã cổ phiếu HOSE + tên, rổ VN30, trần/sàn/tham chiếu hôm nay (REST, một lần lúc khởi động)."""
        hom_nay = self.now().date()
        ten: dict[str, str] = {}
        try:
            for r in await client.danh_muc_ma(board="HOSE"):
                x = LS.tu_dm_ma(r, "")
                if x and LS.la_co_phieu(x[0]):
                    ten[x[0]] = x[2] or ""
        except SSIError as e:
            log.warning("Không lấy được danh mục HOSE: %s", e)
        if not ten:     # 23/11/2026: REST lỗi lúc khởi động -> danh sách rỗng, mọi khung giá bị bỏ: dùng danh mục SSI đã tải
            try:
                ten = {r.symbol: r.ten if isinstance(r.ten, str) else "" for r in LS.dm_ma().itertuples()
                       if LS.la_co_phieu(r.symbol)}
            except Exception as e:  # noqa: BLE001
                log.warning("Không đọc được danh mục mã đã lưu: %s", e)
        await self._nap_ro_vn30(client)
        gia = await self._masterdata(client)
        # chưa có masterdata hôm nay: tham chiếu tạm = đóng cửa phiên trước, trần/sàn ±7% (hỏi lại sau, xem _bo_sung_gia)
        dong_truoc: dict[str, float] = {}
        try:
            truoc = LS.ngay_ma(den=(hom_nay - timedelta(days=1)).isoformat(), tu=(hom_nay - timedelta(days=10)).isoformat())
            if len(truoc):
                truoc = truoc.sort_values("ngay").drop_duplicates("symbol", keep="last")
                dong_truoc = {r.symbol: float(r.dong) for r in truoc.itertuples() if r.dong and r.dong == r.dong}
            for r in LS.dm_ma().itertuples():
                if r.kl_niem_yet and r.kl_niem_yet == r.kl_niem_yet:
                    self.kl_ny[r.symbol] = float(r.kl_niem_yet)
            ngay_cs: dict[str, str] = {}
            for cs in ("VNINDEX", "VN30"):
                d = LS.ngay_chi_so(cs, den=(hom_nay - timedelta(days=1)).isoformat())
                if len(d):
                    self.tc_cs[cs], ngay_cs[cs] = float(d.iloc[-1]["gia_tri"]), str(d.iloc[-1].get("ngay", ""))
        except Exception as e:  # noqa: BLE001  thiếu lịch sử SSI: chỉ mất phần dự phòng
            log.warning("Không đọc được lịch sử SSI cho giá dự phòng: %s", e)
            truoc, ngay_cs = [], {}
        # lịch sử SSI có thể chưa có phiên trước (SSI công bố tổng hợp muộn hơn lúc tai_lich_su chạy 15:05):
        # khi đó file ngày do chính bộ ghi lưu hôm trước mới hơn -> lấy đóng cửa và điểm chỉ số từ đó (lỗi 13/11/2026)
        f = cuoi_ngay_truoc(self.data_dir, hom_nay)
        if f:
            ngay_f, gia_f, cs_f = f
            if not len(truoc) or ngay_f > str(truoc["ngay"].max()):
                dong_truoc.update(gia_f)
            for cs, v in cs_f.items():
                if ngay_f > ngay_cs.get(cs, ""):
                    self.tc_cs[cs] = v
        self.dong_truoc = dong_truoc
        for sym in sorted(set(ten) | {m for m in gia if LS.la_co_phieu(m)} | self.vn30):
            self._them_ma(sym, ten.get(sym), gia.get(sym))
        if self.thieu_gia:
            log.info("Masterdata hôm nay mới có %d/%d mã: mã còn lại tạm dùng giá đóng cửa phiên trước.",
                     len(self.ma) - len(self.thieu_gia), len(self.ma))

    def _them_ma(self, sym: str, ten: str | None = None, gia: tuple | None = None) -> None:
        """Bản ghi một mã. Chưa có trần/sàn/tham chiếu thật: tạm theo đóng cửa phiên trước, _bo_sung_gia hỏi lại."""
        tran, san, tc = gia or (None, None, None)
        if not tc:
            self.thieu_gia.add(sym)
            if self.dong_truoc.get(sym):
                tc = int(round(self.dong_truoc[sym] / 10) * 10)
                tran, san = H.tran_san_tu_tc(tc)
        self.ma[sym] = {"symbol": sym, "stockName": ten or None, "exchangeCode": "HOSE", "marketCode": "HOSE",
                        "stockType": "ST", "tradingDate": self.now().strftime("%d/%m/%Y"),
                        "refPrice": tc, "ceilingPrice": tran, "floorPrice": san}

    async def _nap_ro_vn30(self, client: SSIClient) -> None:
        try:
            self.vn30 = {str(r.get("symbol") or "").upper() for r in await client.danh_muc_ma(index="VN30")} - {""}
        except SSIError as e:
            log.warning("Không lấy được rổ VN30: %s", e)
        if not LS.ro_hop_le(self.vn30):
            # Trading Simulator: danh mục VN30 phải có căn cứ đúng ngày. Không dùng rổ của ngày khác; ngày không lấy
            # được rổ từ API sẽ không có dòng ssi_vn30 và không đủ điều kiện công bố để giao dịch mô phỏng.
            log.warning("Chưa có rổ VN30 hợp lệ từ API trong ngày; không dùng rổ của ngày khác.")

    async def _masterdata(self, client: SSIClient) -> dict[str, tuple]:
        hom_nay = self.now().date()
        gia: dict[str, tuple] = {}
        try:
            for r in await client.tran_san(hom_nay, hom_nay):
                x = LS.tu_tran_san(r)
                if x and x[5]:
                    gia[x[0]] = (x[3], x[4], x[5])
        except SSIError as e:
            log.warning("Không lấy được trần/sàn hôm nay: %s", e)
        return gia

    async def _bo_sung_gia(self, client: SSIClient) -> None:
        """Mỗi 2 phút: hỏi lại masterdata cho mã chưa có trần/sàn/tham chiếu thật, và rổ VN30 nếu lúc đầu chưa lấy được."""
        while not self.stop_event.is_set():
            await asyncio.sleep(120)
            if not LS.ro_hop_le(self.vn30):
                await self._nap_ro_vn30(client)
            if not self.thieu_gia:
                continue
            gia = await self._masterdata(client)
            for sym in [m for m in self.thieu_gia if m in gia]:
                tran, san, tc = gia[sym]
                self.ma[sym].update({"refPrice": tc, "ceilingPrice": tran, "floorPrice": san})
                self.thieu_gia.discard(sym)
                self.doi.add(sym)
            if gia:
                log.info("Masterdata: còn %d mã chưa có trần/sàn thật.", len(self.thieu_gia))

    # ------------------------------------------------------------------ nhận tin
    def _tin(self, kenh: str, d: dict, nhan: datetime) -> None:
        now = self.now()
        k = (kenh, self.phien)              # vài khung nguyên văn MỖI PHIÊN (ATO, LO, ATC...) để đối chiếu định dạng
        n = self._mau_khung[k] = self._mau_khung.get(k, 0) + 1
        if n <= 3 or (kenh == "index" and n % 500 == 0):
            self.store._raw(now.isoformat(), "ssi", kenh, str(d.get("s") or d.get("b") or ""),
                            f"ssi_frame_{self.phien or ''}", d)
        if kenh == "index":
            self._chi_so(d, now)
            return
        if kenh == "indexsummary":
            self._tong_hop_chi_so(d, now)
            return
        if kenh == "market":
            if str(d.get("b") or "").upper() == "HOSE" and d.get("f"):
                self.phien = str(d["f"]).upper()
                self.store.add_session("ssi", {"marketCode": "HOSE", "marketStatus": self.phien}, now)
            return
        sym = str(d.get("s") or "").strip().upper()
        if kenh not in ("quote", "trade", "room") or not LS.la_co_phieu(sym):
            return                              # chứng quyền, ETF... (luồng chỉ đăng ký HOSE)
        if sym not in self.ma:                  # danh mục lúc khởi động thiếu mã này: thêm, không bỏ khung giá
            self._them_ma(sym)
        if kenh == "trade":
            self.store.add_trade("ssi", d, now)
        m = self.ma[sym]
        if self.phien:
            m["tradingSession"] = self.phien
        if ap_tin(m, kenh, d):
            self.doi.add(sym)

    def _chi_so(self, d: dict, now: datetime) -> None:
        ma = str(d.get("s") or "").upper()
        if ma not in ("VNINDEX", "VN30"):
            return
        if to_int(d.get("v")) is not None:
            self.cs_kl[ma] = to_int(d.get("v"))
        k = self.khoa_diem.get(ma) or tim_khoa_diem(d, self.tc_cs.get(ma))
        if k and ma not in self.khoa_diem:
            self.khoa_diem[ma] = k
            log.info("Chỉ số %s: điểm nằm ở trường '%s' của khung trade.index.", ma, k)
        self.cs_moi[ma] = _time.monotonic()
        if k and to_number(d.get(k)):
            self.cs_diem[ma] = to_number(d.get(k))
        self._ghi_chi_so(ma, now, self.cs_diem.get(ma), _gio(d.get("t"), now))

    def _tong_hop_chi_so(self, d: dict, now: datetime) -> None:
        """Khung indexsummary: điểm và độ rộng do sàn tính, ưu tiên hơn ước tính theo vốn hóa."""
        s = str(d.get("s") or "").upper()
        ma = "VN30" if s.startswith("VN30") else "VNINDEX" if s.startswith("VNIND") else None
        v = to_number(d.get("v"))
        if ma is None or not v:
            return
        self.cs_diem[ma], self.cs_tong[ma], self.cs_moi[ma] = v, d, _time.monotonic()
        self.khoa_diem.setdefault(ma, "indexsummary")
        self._ghi_chi_so(ma, now, v, _gio(d.get("t"), now))

    def _ghi_chi_so(self, ma: str, now: datetime, diem: float | None = None, gio: str | None = None) -> None:
        """Một dòng chỉ số: điểm (máy chủ gửi, hoặc ước tính theo vốn hóa), tăng/giảm/đứng/trần/sàn, KL và GT khớp."""
        tc = self.tc_cs.get(ma)
        ds = [m for s, m in self.ma.items() if ma == "VNINDEX" or s in self.vn30]
        tang = giam = dung = tran = san = 0
        gt = 0
        tu = mau = mau_co = 0.0
        for m in ds:
            ref, p = to_number(m.get("refPrice")), to_number(m.get("closePrice"))
            gt += to_int(m.get("totalTradingValue")) or 0
            if not ref:
                continue
            w = self.kl_ny.get(m["symbol"], 0.0)
            mau += w * ref
            if not p:
                continue
            tu += w * p
            mau_co += w * ref
            tang += p > ref
            giam += p < ref
            dung += p == ref
            tran += bool(m.get("ceilingPrice")) and p >= m["ceilingPrice"]
            san += bool(m.get("floorPrice")) and p <= m["floorPrice"]
        src = "ssi_index"
        # Ước tính (chỉ khi máy chủ chưa gửi điểm): tc × tỷ lệ vốn hóa của các mã ĐÃ CÓ GIÁ. Mã chưa có giá (bộ ghi
        # vừa bật giữa giờ nghỉ trưa, chưa mã nào khớp lại) không được tính như đứng tham chiếu: làm vậy điểm ước tính
        # bằng đúng tham chiếu và biểu đồ rơi xuống đường tham chiếu suốt giờ nghỉ. Chưa đủ 80% vốn hóa có giá: bỏ qua.
        nghi_trua = time(11, 30) <= now.time() < time(13, 0)      # sàn nghỉ: chỉ số không đổi, không ước tính
        if diem is None and tc and mau and mau_co >= DU_VON_HOA * mau and not nghi_trua:
            diem, src = round(tc * tu / mau_co, 2), "ssi_uoc"
        if diem is None:
            return
        th = self.cs_tong.get(ma) or {}
        if th:          # số do sàn tính (indexsummary) thay cho số tự đếm từ bảng giá của bộ ghi
            f = lambda k, mac: to_int(th.get(k)) if to_int(th.get(k)) is not None else mac  # noqa: E731
            tang, giam, dung, tran, san = f("adv", tang), f("dec", giam), f("nc", dung), f("ce", tran), f("fl", san)
            gt = f("tmv", gt)
            self.cs_kl[ma] = f("tmq", self.cs_kl.get(ma))
            if th.get("ss"):
                self.phien = self.phien or str(th["ss"]).upper()
        self.store.add_index(src, {
            "indexCode": ma, "indexValue": diem, "indexChange": round(diem - tc, 2) if tc else None,
            "indexPercentChange": round(100 * (diem / tc - 1), 2) if tc else None,
            "totalVolume": self.cs_kl.get(ma) or sum(to_int(m.get("totalTradingVolume")) or 0 for m in ds),
            "totalValue": gt or None, "advances": tang, "declines": giam, "noChange": dung, "numberOfCe": tran,
            "numberOfFl": san, "marketStatus": self.phien, "indexTime": gio or now.strftime("%H:%M:%S"),
            "dateString": now.date().isoformat()}, now)

    # ------------------------------------------------------------------ ghi theo nhịp
    def _ghi_het(self, now: datetime, chi_vn30: bool = False) -> None:
        for sym in [s for s in self.doi if not chi_vn30 or s in self.vn30]:
            self.store.add_stock("ssi_vn30" if sym in self.vn30 else "ssi_hose", dict(self.ma[sym]), now)
            self.doi.discard(sym)

    async def _ghi(self) -> None:
        lan = 0
        while not self.stop_event.is_set():
            await asyncio.sleep(NHIP_VN30)
            lan += 1
            self._ghi_het(self.now(), chi_vn30=lan % int(NHIP_HOSE / NHIP_VN30) != 0)
            if lan % int(10 / NHIP_VN30) == 0:  # mỗi 10 giây; quá 10 giây không có khung chỉ số (ATO, nghỉ trưa): tự ghi điểm hiện tại
                for ma in ("VNINDEX", "VN30"):
                    if _time.monotonic() - self.cs_moi.get(ma, -1e9) > 10:
                        self._ghi_chi_so(ma, self.now(), self.cs_diem.get(ma))

    async def _dong_ho(self) -> None:
        while not self.stop_event.is_set():
            await asyncio.sleep(0.25)       # commit dày: giao diện thấy tin mới gần như ngay
            self.store.commit()
            if self.stream.rejected:
                log.error("Máy chủ SSI từ chối luồng dữ liệu: %s", self.stream.rejected)
                self.stop_event.set()
            if self.now().time() >= self.stop_at or (
                    self.max_minutes and _time.monotonic() - self._started >= self.max_minutes * 60):
                self.stop_event.set()

    async def _thong_ke(self) -> None:
        while not self.stop_event.is_set():
            await asyncio.sleep(60)
            st = self.stream
            chi_tiet = (f"SSI {'ĐANG CHẠY' if st.connected else 'mất kết nối'}, tin={st.message_counts}, "
                        f"ghi={dict(self.store.stats)}")
            log.info("Thống kê: %s", chi_tiet)
            self.store.log_event(self.now(), "stats", chi_tiet)


DU_VON_HOA = 0.8          # phần vốn hóa phải có giá khớp thì mới ước tính điểm chỉ số
CS_THAT = ("ssi_index", "ws_marketInfo", "rest_index")     # nguồn điểm chỉ số do sàn tính (không phải ssi_uoc)


def cuoi_ngay_truoc(data_dir: Path, hom_nay: date) -> tuple[str, dict, dict] | None:
    """Đóng cửa từng mã và điểm VNINDEX/VN30 cuối phiên, đọc từ file ngày gần nhất trước hôm nay mà bộ ghi đã ghi đủ
    đến ATC (>= 14:45). Trả (ngày, {mã: giá}, {chỉ số: điểm}) hoặc None."""
    import sqlite3
    for p in sorted(data_dir.glob("20[0-9][0-9]-[0-9][0-9]-[0-9][0-9].sqlite"), reverse=True):
        if p.stem >= hom_nay.isoformat():
            continue
        try:
            c = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)
            try:
                if (c.execute("SELECT MAX(substr(ts, 12, 8)) FROM quote").fetchone()[0] or "") < "14:45:00":
                    continue
                gia = {s: float(g) for s, g in c.execute(
                    "SELECT q.symbol, q.last_price FROM quote q JOIN (SELECT symbol, MAX(id) id FROM quote "
                    "WHERE last_price > 0 GROUP BY symbol) z ON q.id = z.id")}
                cs = {}
                for ma in ("VNINDEX", "VN30"):
                    r = c.execute(f"SELECT value FROM idx WHERE index_code=? AND src IN ({','.join('?' * len(CS_THAT))}) "
                                  "AND value > 0 ORDER BY ts_ms DESC LIMIT 1", (ma, *CS_THAT)).fetchone()
                    if r:
                        cs[ma] = float(r[0])
            finally:
                c.close()
        except sqlite3.Error as e:
            log.warning("Không đọc được %s: %s", p.name, e)
            continue
        return p.stem, gia, cs
    return None


def sua_file_ngay(path: Path) -> str | None:
    """Sửa file ngày do bộ ghi SSI các bản trước ghi, khi lịch sử SSI đã có masterdata của ngày đó:
      - bước giá trống ghi là 0 -> rỗng; thay đổi chỉ số tính theo tham chiếu cũ (13/11/2026) -> tính lại;
      - mã thiếu tham chiếu/trần/sàn: thêm dòng static từ masterdata (bảng giá có TC, màu giá, +/-, %);
      - dòng chỉ số ghi nhầm khối lượng vào ô điểm (giá trị > 10 lần tham chiếu): điểm ước tính theo vốn hóa từ giá
        các mã tại đúng thời điểm, KL = số máy chủ gửi, GT/tăng/giảm/đứng/trần/sàn từ bảng giá. Đánh dấu src=ssi_uoc.
    Chạy lại nhiều lần không sao (chỉ sửa dòng còn sai). Trả mô tả việc đã làm, hoặc None nếu không có gì để sửa."""
    import sqlite3
    ngay = path.stem
    c = sqlite3.connect(path)
    try:
        if not c.execute("SELECT 1 FROM event WHERE kind='start' AND detail LIKE 'nguon=SSI%'").fetchone():
            return None
        ts = LS.tran_san_ngay(ngay)
        viec = []
        if len(ts):
            thieu = [r[0] for r in c.execute(
                "SELECT s.symbol FROM static s JOIN (SELECT symbol, MAX(id) m FROM static GROUP BY symbol) t "
                "ON s.id=t.m WHERE s.ref_price IS NULL")]
            them = [(sym, ts.loc[sym]) for sym in thieu if sym in ts.index and ts.loc[sym, "tham_chieu"]]
            if them:
                c.executemany("INSERT INTO static(ts_ms, ts, src, symbol, ref_price, ceiling_price, floor_price) "
                              "SELECT MIN(ts_ms), MIN(ts), 'ssi_bo_sung', ?, ?, ?, ? FROM static",
                              [(sym, int(r["tham_chieu"]), int(r["tran"]), int(r["san"])) for sym, r in them])
                viec.append(f"bổ sung tham chiếu/trần/sàn cho {len(them)} mã")
        tc_ma = {sym: float(r["tham_chieu"]) for sym, r in ts.iterrows() if r["tham_chieu"]} if len(ts) else {}
        kl_ny = {r.symbol: float(r.kl_niem_yet) for r in LS.dm_ma().itertuples() if r.kl_niem_yet == r.kl_niem_yet
                 and r.kl_niem_yet}
        vn30 = {r[0] for r in c.execute("SELECT DISTINCT symbol FROM quote WHERE src='ssi_vn30'")}
        q = c.execute("SELECT ts_ms, symbol, last_price, total_val FROM quote WHERE src IN ('ssi_vn30','ssi_hose') "
                      "ORDER BY ts_ms").fetchall()
        for cs in ("VNINDEX", "VN30"):
            d = LS.ngay_chi_so(cs, den=(date.fromisoformat(ngay) - timedelta(days=1)).isoformat())
            if not len(d) or not tc_ma:
                continue
            tc = float(d.iloc[-1]["gia_tri"])
            sai = c.execute("SELECT id, ts_ms, value FROM idx WHERE index_code=? AND src='ssi_index' AND value>? "
                            "ORDER BY ts_ms", (cs, 10 * tc)).fetchall()
            if not sai:
                continue
            ds = {s for s in tc_ma if cs == "VNINDEX" or s in vn30}
            gia, gt = {}, {}
            mau = sum(kl_ny.get(s, 0) * tc_ma[s] for s in ds)
            i, sua = 0, []
            for id_, t, kl in sai:
                while i < len(q) and q[i][0] <= t:
                    _, s, p, v = q[i]
                    if s in ds:
                        if p:
                            gia[s] = p
                        if v:
                            gt[s] = v
                    i += 1
                if not mau:
                    break
                diem = round(tc * sum(kl_ny.get(s, 0) * gia.get(s, tc_ma[s]) for s in ds) / mau, 2)
                p_ = [(gia[s], tc_ma[s]) for s in ds if s in gia]
                sua.append((diem, round(diem - tc, 2), round(100 * (diem / tc - 1), 2), int(kl), int(sum(gt.values())),
                            sum(a > b for a, b in p_), sum(a < b for a, b in p_), sum(a == b for a, b in p_), id_))
            c.executemany("UPDATE idx SET value=?, change=?, pct_change=?, total_vol=?, total_val=?, advances=?, "
                          "declines=?, no_change=?, src='ssi_uoc' WHERE id=?", sua)
            viec.append(f"tính lại {len(sua)} dòng chỉ số {cs}")
        # bước giá trống SSI ghi là 0 (bản trước 14/11/2026) -> NULL như NEO
        n0 = 0
        for ben in ("bid", "ask"):
            for i in (1, 2, 3):
                n0 += c.execute(f"UPDATE quote SET {ben}_price{i}=NULL, {ben}_vol{i}=NULL WHERE {ben}_price{i}=0 "
                                "AND src IN ('ssi_vn30','ssi_hose')").rowcount
        if n0:
            viec.append(f"đổi {n0} ô giá 0 (bước giá trống) thành rỗng")
        # điểm tham chiếu chỉ số sai (lịch sử chưa có phiên trước lúc khởi động): tính lại thay đổi; dòng ước tính
        # (ssi_uoc = tc × tỷ lệ vốn hóa) thì co giãn lại theo tc đúng
        for cs in ("VNINDEX", "VN30"):
            d = LS.ngay_chi_so(cs, den=(date.fromisoformat(ngay) - timedelta(days=1)).isoformat())
            if not len(d):
                continue
            tc = float(d.iloc[-1]["gia_tri"])
            sua = []
            for id_, src, v, ch in c.execute("SELECT id, src, value, change FROM idx WHERE index_code=? AND src IN "
                                             "('ssi_index','ssi_uoc') AND value > 0 AND change IS NOT NULL", (cs,)):
                tc_cu = v - ch
                if abs(tc_cu - tc) < 0.02 or tc_cu <= 0:
                    continue
                v2 = round(v * tc / tc_cu, 2) if src == "ssi_uoc" else v
                sua.append((v2, round(v2 - tc, 2), round(100 * (v2 / tc - 1), 2), id_))
            if sua:
                c.executemany("UPDATE idx SET value=?, change=?, pct_change=? WHERE id=?", sua)
                viec.append(f"tính lại thay đổi {len(sua)} dòng {cs} theo tham chiếu {tc:,.2f}")
        # dòng ước tính ghi lúc gần như chưa mã nào có giá (bản trước 16/11/2026 coi mã chưa có giá là đứng tham
        # chiếu): điểm bằng đúng tham chiếu, kéo biểu đồ xuống đường tham chiếu suốt giờ nghỉ trưa -> xóa
        for cs in ("VNINDEX", "VN30"):
            mx = c.execute("SELECT MAX(advances + declines + no_change) FROM idx WHERE index_code=?", (cs,)).fetchone()[0]
            if mx:
                n = c.execute("DELETE FROM idx WHERE index_code=? AND src='ssi_uoc' AND "
                              "COALESCE(advances,0) + COALESCE(declines,0) + COALESCE(no_change,0) < ?",
                              (cs, DU_VON_HOA * mx)).rowcount
                if n:
                    viec.append(f"xóa {n} dòng {cs} ước tính khi chưa đủ mã có giá")
        c.commit()
        return "; ".join(viec) or None
    finally:
        c.close()


async def chay_ssi(data_dir: Path, **kw) -> Path | None:
    return await ThuSSI(data_dir, **kw).run()


if __name__ == "__main__":     # tự kiểm phần ghép tin
    m: dict = {}
    assert ap_tin(m, "quote", {"s": "FPT", "bids": [[52800, "1000"], ["52700", 200]], "asks": [["ATC", 500]]})
    assert m["bidPrice1"] == 52800 and m["bidVol2"] == 200 and m["bidPrice3"] is None and m["askPrice1"] == "ATC"
    assert ap_tin(m, "quote", {"s": "FPT", "bids": [[52800, 100], [0, 0]], "asks": []})
    assert m["bidPrice2"] is None and m["bidVol2"] is None and m["askPrice1"] is None
    assert ap_tin(m, "trade", {"s": "FPT", "p": "52900", "q": 100, "v": "1500", "a": 52850.5, "h": 53000})
    assert m["closePrice"] == 52900 and m["totalTradingVolume"] == 1500 and m["totalTradingValue"] == 79275750
    assert not ap_tin(m, "trade", {"s": "FPT", "p": "52900", "q": 100, "v": "1500", "a": 52850.5, "h": 53000})
    assert gia_tri_dung_don_vi(18557.94e9, 972.6e6) == 18557940000000
    assert gia_tri_dung_don_vi(18557940, 972.6e6) == 18557940000000       # gửi theo triệu đồng
    assert _gio("10:15:03", datetime(2026, 11, 9, 10, 15, 4, tzinfo=VN_TZ)) == "10:15:03"
    print("ok")
