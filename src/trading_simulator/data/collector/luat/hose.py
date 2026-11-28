"""
Bước giá và biên độ HOSE dùng nội bộ trong bộ thu thập dữ liệu (rút gọn từ OrderTempo).

Các hàm ở đây chỉ phục vụ sửa/ghép dữ liệu và kiểm tra chất lượng khi thu thập. Cùng file config/luat_hose.json
là nguồn quy tắc HOSE của Exchange Rule Engine (core/exchange/exchange_rule_engine.py: config_hose_rules), nên bộ
thu thập và khớp lệnh mô phỏng luôn dùng chung bước giá, lô và biên độ.
"""

import math

from trading_simulator.data.collector import cau_hinh as CH

MUA, BAN = "MUA", "BAN"


def tran_san_tu_tc(tc: float) -> tuple[int, int]:
    """Trần/sàn HOSE từ giá tham chiếu: ±biên độ (7%), trần làm tròn xuống, sàn làm tròn lên theo bước giá.
    Chỉ dùng khi chưa có trần/sàn chính thức của sàn (trước phiên, masterdata chưa công bố)."""
    bd = CH.luat().get("bien_do_pct", 7) / 100
    tran, san = tc * (1 + bd), tc * (1 - bd)
    bt, bs = buoc_gia(tran), buoc_gia(san)
    return int(math.floor(tran / bt + 1e-9) * bt), int(math.ceil(san / bs - 1e-9) * bs)


def buoc_gia(gia: float | None) -> int:
    if gia is None:
        return 10
    for b in CH.luat()["buoc_gia"]:
        if b["duoi"] is None or gia < b["duoi"]:
            return b["buoc"]
    return 100


def dung_buoc_gia(gia: int) -> bool:
    return gia % buoc_gia(gia) == 0


def them_buoc(gia: int, so_buoc: int) -> int:
    """Dịch giá đi so_buoc bước giá (âm = xuống), tôn trọng chỗ đổi bước giá."""
    g = gia
    for _ in range(abs(so_buoc)):
        if so_buoc > 0:
            g = g + buoc_gia(g)
        else:
            g = g - buoc_gia(g - 1)
    return g


def gia_mtl_con_lai(gia_khop_cuoi: int, chieu: str, tran: int | None, san: int | None) -> int:
    """Phần còn lại của MTL thành LO ở giá khớp cuối ±1 bước giá, không vượt trần/sàn (OrderTempo, nguyên văn).
    Trading Simulator dùng hàm này khi chuyển phần chưa khớp của lệnh MTL thành LO."""
    if chieu == MUA:
        g = them_buoc(gia_khop_cuoi, 1)
        return min(g, tran) if tran else g
    g = them_buoc(gia_khop_cuoi, -1)
    return max(g, san) if san else g
