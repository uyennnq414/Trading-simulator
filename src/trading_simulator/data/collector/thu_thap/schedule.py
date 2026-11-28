"""
Lịch phiên giao dịch HOSE (quy định HOSE 2025, xem đặc tả mục 2) và chu kỳ chụp dữ liệu.

  08:55        bắt đầu ghi (trước phiên ATO 5 phút)
  09:00–09:15  ATO
  09:15–11:30  khớp lệnh liên tục I
  11:30–13:00  nghỉ trưa  -> chụp thưa
  13:00–14:30  khớp lệnh liên tục II
  14:30–14:45  ATC
  14:45–15:00  thỏa thuận
  15:05        dừng
"""

from datetime import datetime, time

START = time(8, 55)
LUNCH = (time(11, 30), time(13, 0))
MARKET_CLOSE = time(15, 0)
DEFAULT_STOP = time(15, 5)


def is_trading_weekday(now: datetime) -> bool:
    """Thứ Hai–thứ Sáu và không nằm trong config/ngay_nghi.json."""
    from trading_simulator.data.collector.cau_hinh import la_ngay_giao_dich
    return la_ngay_giao_dich(now.date())


def phase(now: datetime, stop: time = DEFAULT_STOP) -> str:
    """cho | trong_phien | nghi_trua | cuoi_phien | sau_gio"""
    if not is_trading_weekday(now):
        return "sau_gio"
    t = now.time()
    if t < START:
        return "cho"
    if LUNCH[0] <= t < LUNCH[1]:
        return "nghi_trua"
    if t < MARKET_CLOSE:
        return "trong_phien"
    if t < stop:
        return "cuoi_phien"
    return "sau_gio"


def interval(kind: str, ph: str, base: float, ws_live: bool = False) -> float:
    """Chu kỳ chụp REST (giây) theo loại dữ liệu và giai đoạn trong ngày."""
    if ph in ("nghi_trua", "cuoi_phien"):
        return max(base, 30.0 if kind != "hose" else 60.0)
    if ws_live and kind in ("vn30", "index"):
        return max(base, 30.0)  # WebSocket đã có VN30 và chỉ số theo từng thay đổi: REST chỉ còn để đối chiếu/dự phòng
    return base
