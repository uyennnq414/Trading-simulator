"""
PHIÊN SÀN MÔ PHỎNG DỰNG TỪ NẾN 1 PHÚT SSI (cho những ngày bộ thu thập NEO không ghi).

SSI chỉ lưu nến 1 phút, không lưu sổ lệnh quá khứ. Để sàn mô phỏng mở được trên mọi phiên trong 1 năm, mỗi nến được
đổi thành 4 ảnh chụp cùng định dạng NEO (mở → cao/thấp → thấp/cao → đóng, theo chiều nến) và một sổ lệnh ƯỚC TÍNH:
  - Chênh lệch mua–bán ước theo biên độ nến 1 phút: (cao − thấp) tính bằng bước giá, trừ 1, trong [1, 4] bước
    (xem so_buoc_spread: đã đối chiếu với sổ lệnh NEO thật). Bản cũ cố định 1 bước giá nên trục chênh lệch của phiếu
    trên phiên SSI luôn "xanh".
  - Giá khớp nằm ở phía của lệnh chủ động: giá đi lên = khớp ở giá bán 1, đi xuống = khớp ở giá mua 1.
  - Mỗi bước giá ~30% khối lượng phút chia cho số bước của chênh lệch (chênh lệch rộng = sổ mỏng), nghiêng theo chiều
    nến: nến tăng thì bên mua dày hơn 20%, bên bán mỏng hơn 20% (nến giảm ngược lại).
Nên: giá và khối lượng là THẬT (SSI), độ sâu sổ lệnh là ƯỚC TÍNH. Giao diện gắn nhãn "Sổ lệnh ước tính".

File ghi vào <data>/ssi_phien/YYYY-MM-DD.sqlite (meta nguon=ssi_phut), tách khỏi file NEO; reader.mo() tự tìm ở đây
khi ngày đó không có file NEO. Dựng lại được bất cứ lúc nào từ ssi_lich_su.sqlite (không gọi API).
"""

import random
import time as _time
from datetime import date, datetime, time, timedelta
from pathlib import Path

import pandas as pd

from trading_simulator.data.collector import cau_hinh as CH
from trading_simulator.data.collector.du_lieu import lich_su as LS
from trading_simulator.data.collector.du_lieu.store import DayStore
from trading_simulator.data.collector.luat.hose import buoc_gia, them_buoc

THU_MUC = "ssi_phien"
TRUOC_KHI_THAY: list = []      # hàm(ngày) gọi trước khi thay file phiên cũ (đóng kết nối đang mở tới file đó)
PHIEN_BAN = "12"          # tăng khi đổi cách dựng để file cũ được dựng lại (6: dựng lại file đã lỡ dựng cả sàn khi thiếu rổ VN30)


def thu_muc(goc: Path | None = None) -> Path:
    return (goc or CH.data_dir()) / THU_MUC


def cac_ngay(goc: Path | None = None) -> list[date]:
    """Các phiên có nến 1 phút SSI (dùng VNINDEX hoặc mã VN30 đầu tiên làm mốc)."""
    if not LS.co_lich_su(goc):
        return []
    ds = LS.ma_co_nen_phut(goc)
    for sym in (["VNINDEX"] if "VNINDEX" in ds else []) + [m for m in ds if m not in ("VNINDEX", "VN30")][:1]:
        n = LS.cac_ngay_phut(sym, goc)
        if n:
            return [date.fromisoformat(x) for x in n]
    return []


def _lam_tron(g: float) -> int:
    b = buoc_gia(g)
    return int(round(g / b) * b)


def _tc(sym: str, ngay: str, goc) -> tuple[int, int, int] | None:
    r = LS.tran_san(sym, ngay, goc)
    if r and r.get("tham_chieu"):
        return int(r["tham_chieu"]), int(r["tran"]), int(r["san"])
    t = LS.ngay_ma(sym, den=ngay, thu_muc=goc)
    t = t[t["ngay"] < ngay]
    ref = float(t["dong"].iloc[-1]) if len(t) else None
    if not ref:
        n = LS.nen_ngay(sym, den=(date.fromisoformat(ngay) - timedelta(days=1)).isoformat(), so_ngay=1, thu_muc=goc)
        ref = float(n["c"].iloc[-1]) if len(n) else None
    if not ref:
        return None
    return _lam_tron(ref), _lam_tron(ref * 1.07 - buoc_gia(ref * 1.07) / 2), _lam_tron(ref * 0.93 + buoc_gia(ref * 0.93) / 2)


def so_buoc_spread(cao: float, thap: float, gia: float) -> int:
    """Chênh lệch mua–bán ước tính (số bước giá) của một phút = biên độ nến 1 phút (bước giá) − 1, trong [1, 4].

    Hiệu chỉnh trên sổ lệnh NEO thật 05/11/2026 (30 mã VN30, 5.820 phút): sai số tuyệt đối trung bình 0,27 bước
    (cố định 1 bước: 0,33; Corwin–Schultz 2012 trên hai nến liên tiếp: 0,31), tương quan với spread thật 0,53."""
    b = buoc_gia(gia)
    return int(min(4, max(1, round((cao - thap) / b - 1))))


def _book(last: int, tran: int, san: int, kl: int, n: int = 1, len_: bool = False, nghieng: float = 1.0) -> dict:
    """Sổ lệnh ước tính quanh giá khớp `last`: chênh lệch `n` bước giá; `len_` = giá vừa đi lên (khớp ở giá bán 1);
    `nghieng` > 1 = bên mua dày hơn."""
    if len_:
        a1 = min(max(last, san), tran)
        b1 = them_buoc(a1, -n)
    else:
        b1 = min(max(last, san), tran)
        a1 = them_buoc(b1, n)
    v = max(100, int(kl * 0.3 / n))
    # mỗi bước giá, mỗi bên một độ dày khác nhau (sổ lệnh thật không bao giờ đều 3 bước); cố định theo (giá, KL) để
    # cùng một phút luôn ra cùng một sổ lệnh
    rd = random.Random(last * 1_000_003 + kl * 31 + n)
    he = lambda i: 1.0 if i == 1 else rd.uniform(0.35, 2.4)  # noqa: E731
    lam = lambda x: max(100, int(v * x) // 100 * 100)  # noqa: E731
    bk = {}
    for i in (1, 2, 3):
        b, a = them_buoc(b1, 1 - i), them_buoc(a1, i - 1)
        # bước 1: bên nghiêng giữ dày hơn; không nghiêng thì hai bên vẫn lệch nhau một chút
        fb, fa = he(i) * nghieng, (he(i) if i > 1 else rd.uniform(0.6, 1.6) if nghieng == 1 else 1) * (2 - nghieng)
        bk[f"bidPrice{i}"], bk[f"bidVol{i}"] = (b, lam(fb)) if b >= san else (None, None)
        bk[f"askPrice{i}"], bk[f"askVol{i}"] = (a, lam(fa)) if a <= tran else (None, None)
    return bk


def _ban_ghi(sym, ten, ngay, ref, tran, san, last, kl, gt, mo, cao, thap, vol_phut, text=None, n=1, len_=False,
             nghieng=1.0) -> dict:
    r = {"symbol": sym, "stockName": ten, "exchangeCode": "HOSE", "marketCode": "HOSE", "stockType": "ST",
         "tradingDate": ngay, "tradingStatus": "NORMAL", "refPrice": ref, "ceilingPrice": tran, "floorPrice": san,
         "closePrice": last, "closeVol": vol_phut, "openPrice": mo, "highPrice": cao, "lowPrice": thap,
         "totalTradingVolume": kl, "totalTradingValue": gt, "averagePrice": round(gt / kl, 2) if kl else None,
         **_book(last, tran, san, vol_phut, n, len_, nghieng)}
    if text:
        r["bidPrice1"] = text
    return r


def _duong_gia(o, h, l, c) -> list[float]:
    """Thứ tự giá trong một nến: nến tăng đi mở → thấp → cao → đóng, nến giảm đi mở → cao → thấp → đóng."""
    return [o, l, h, c] if c >= o else [o, h, l, c]


def anh_tu_nen(sym, ten, ng, ref, tran, san, d: pd.DataFrame, luc, dau: tuple = (0, 0, None, None, None, None)):
    """Ảnh chụp ước tính (bản ghi kiểu REST, giờ) từ nến 1 phút `d` (ts, o, h, l, c, v). `dau` = trạng thái lũy kế
    trước nến đầu tiên (KL, GT, mở, cao, thấp, giá cuối): nối tiếp được sau phần bộ ghi đã ghi."""
    kl, gt, mo, cao, thap, cuoi = dau
    for r in d.itertuples(index=False):
        hm = r.ts[11:16]
        if hm >= "14:45":       # nến 14:45 là kết quả ATC: một ảnh chụp
            if hm == "14:45" and kl and cuoi:
                # đợt ATC không có nến phút: một ảnh đầu đợt và một ảnh sát cuối đợt, để lệnh đặt trong 14:30–14:45
                # vẫn có ảnh ATC mà vào sổ rồi khớp ở giá đóng cửa
                for g_ in (luc("14:30", 1), luc("14:44", 59)):
                    yield _ban_ghi(sym, ten, ng, ref, tran, san, int(cuoi), kl, gt, mo, cao, thap, 0, "ATC"), g_
            gia = [r.c]
            giay = [5]
        else:
            gia = _duong_gia(r.o, r.h, r.l, r.c)
            giay = [10, 25, 40, 55]
        n = so_buoc_spread(r.h, r.l, r.c)
        nghieng = 1.2 if r.c > r.o else 0.8 if r.c < r.o else 1.0
        v = int(r.v or 0)
        for j, (g, s) in enumerate(zip(gia, giay)):
            g = int(min(max(_lam_tron(g), san), tran))
            len_ = cuoi is not None and g > cuoi
            vj = v // len(gia) + (v % len(gia) if j == len(gia) - 1 else 0)
            kl += vj
            gt += vj * g
            mo = mo or g
            cao, thap = max(cao or g, g), min(thap or g, g)
            cuoi = g
            yield _ban_ghi(sym, ten, ng, ref, tran, san, g, kl, gt, mo, cao, thap, max(vj, 100), n=n, len_=len_,
                           nghieng=nghieng), luc(hm, s)


def _dau(ngay: str, goc) -> str:
    """Dấu dữ liệu SSI của ngày: phút cuối VNINDEX + đã có tổng hợp chỉ số chưa. Đổi thì file dựng toàn sàn đã cũ."""
    return f"{LS.phut_cuoi('VNINDEX', ngay, goc)}|{len(LS.ngay_chi_so('VNINDEX', ngay, ngay, goc))}"


def dung(ngay: date, goc: Path | None = None, ra: Path | None = None, tat_ca: bool = False) -> Path | None:
    """Dựng file phiên từ nến phút SSI. Trả đường dẫn, hoặc None nếu ngày này không có nến phút hoặc tiến trình khác
    đang dựng đúng ngày này (giao diện và việc nền tải lịch sử có thể cùng dựng).
    Mặc định chỉ rổ VN30 (sàn mô phỏng, nhanh); `tat_ca`: mọi mã có nến (bảng giá trang chủ cho phiên chưa ghi)."""
    from trading_simulator.data.collector.thu_thap import khoa as K
    goc_dir, ten = goc or CH.data_dir(), f"dung_phien_{ngay.isoformat()}"
    if K.dang_chay(goc_dir, ten, 180):
        return None
    K.danh_dau(goc_dir, ten)
    try:
        return _dung(ngay, goc, ra, tat_ca)
    finally:
        K.bo(goc_dir, ten)


def _dung(ngay: date, goc: Path | None, ra: Path | None, tat_ca: bool) -> Path | None:
    ra = ra or thu_muc(goc)
    ng = ngay.isoformat()
    ma = [m for m in LS.ma_co_nen_phut(goc) if m not in ("VNINDEX", "VN30")]
    vn30 = set(LS.vn30(goc))
    if not tat_ca:      # dựng cả ~400 mã chậm gấp 10 lần
        ma = [m for m in ma if m in vn30] or ma
    nguon_ma = lambda m: "rest_vn30" if m in vn30 else "rest_hose"  # noqa: E731  chỉ mã trong rổ mới gắn nhãn VN30
    nen = {m: LS.nen_phut(m, ng, ng, goc) for m in ma}
    nen = {m: d for m, d in nen.items() if len(d)}
    if not nen:
        return None
    p = ra / f"{ng}.sqlite"
    tam = ra / f"{ng}.dang_dung"
    tam.mkdir(parents=True, exist_ok=True)
    (tam / f"{ng}.sqlite").unlink(missing_ok=True)
    store = DayStore(tam, ngay)
    for k, v in (("nguon", "ssi_phut"), ("phien_ban_ssi", PHIEN_BAN), ("gia_lap", "1" if LS.la_gia_lap(goc) else "0"),
                 ("tat_ca", "1" if tat_ca else "0"), ("dau_ssi", _dau(ng, goc))):
        store.conn.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (k, v))
    dm = LS.dm_ma(goc).set_index("symbol") if LS.co_lich_su(goc) else pd.DataFrame()
    tz = CH.VN_TZ
    luc = lambda hm, giay: datetime.combine(ngay, time(int(hm[:2]), int(hm[3:5])), tz) + timedelta(seconds=giay)  # noqa: E731
    for sym, d in nen.items():
        tc = _tc(sym, ng, goc)
        if tc is None:
            continue
        ref, tran, san = tc
        ten = str(dm["ten"].get(sym) or sym) if len(dm) and "ten" in dm else sym
        store.add_stock(nguon_ma(sym), _ban_ghi(sym, ten, ng, ref, tran, san, ref, 0, 0, None, None, None, 0, "ATO"),
                        luc("09:00", 0))     # có ảnh ngay lúc mở sàn 09:00
        for rec, t in anh_tu_nen(sym, ten, ng, ref, tran, san, d, luc):
            store.add_stock(nguon_ma(sym), rec, t)
        store.commit()
    _chi_so(store, ngay, goc, luc)
    store.conn.commit()
    store.conn.execute("PRAGMA journal_mode=DELETE")     # gộp WAL vào file chính trước khi đổi tên
    store.close()
    for f in TRUOC_KHI_THAY:        # Windows không cho xóa file đang mở: giao diện đóng kết nối tới file cũ trước
        f(ngay)
    for lan in range(5):
        try:
            p.unlink(missing_ok=True)
            break
        except PermissionError:
            if lan == 4:
                raise
            _time.sleep(0.3)
    (tam / f"{ng}.sqlite").replace(p)
    for f in tam.iterdir():
        f.unlink()
    tam.rmdir()
    return p


def _chi_so(store: DayStore, ngay: date, goc, luc) -> None:
    ng = ngay.isoformat()
    for code in ("VNINDEX", "VN30"):
        d = LS.nen_phut(code, ng, ng, goc)
        if not len(d):
            continue
        cs = LS.ngay_chi_so(code, den=ng, thu_muc=goc)
        hom = cs[cs["ngay"] == ng]
        truoc = cs[cs["ngay"] < ng]
        goc_v = float(truoc["gia_tri"].iloc[-1]) if len(truoc) else float(d["o"].iloc[0])
        h = hom.iloc[0] if len(hom) else {}
        f = lambda c: None if not len(hom) or pd.isna(h[c]) else int(h[c])  # noqa: E731
        ro = LS.vn30(goc) if code == "VN30" else None
        dr = LS.do_rong_phut(ng, goc, ro, LS.VN30_MIN if ro is not None else 100).set_index("ts")
        dr = dr if len(dr) else None
        kl = 0
        for j, r in enumerate(d.itertuples(index=False)):
            hm = r.ts[11:16]
            if j == 0:      # điểm mở cửa (kết quả ATO) ngay đầu phút đầu tiên: không phải chờ tới giây 55 mới có chỉ số
                store.add_index("rest_index", {"indexCode": code, "indexValue": round(float(r.o), 2),
                                               "indexChange": round(float(r.o) - goc_v, 2),
                                               "indexPercentChange": round(100 * (float(r.o) / goc_v - 1), 2),
                                               "totalVolume": 0, "totalValue": f("gt_khop"), "marketStatus": "LO",
                                               "indexTime": f"{hm}:00", "tradingDate": ng}, luc(hm, 0))
            kl += int(r.v or 0)
            co = dr is not None and r.ts in dr.index    # độ rộng từng phút; thiếu nến các mã thì dùng số cuối ngày
            tg, gi, du, ce, fl = (int(dr.at[r.ts, c]) for c in ("adv", "dec", "dung", "tran", "san")) if co \
                else (f("so_tang"), f("so_giam"), f("so_dung"), None, None)
            ph = "ATC" if hm >= "14:30" else "LO"
            store.add_index("rest_index", {"indexCode": code, "indexValue": round(float(r.c), 2),
                                           "indexChange": round(float(r.c) - goc_v, 2),
                                           "indexPercentChange": round(100 * (float(r.c) / goc_v - 1), 2),
                                           "totalVolume": kl, "totalValue": f("gt_khop"), "advances": tg,
                                           "declines": gi, "noChange": du, "numberOfCe": ce, "numberOfFl": fl,
                                           "marketStatus": ph,
                                           "indexTime": f"{hm}:55", "tradingDate": ng}, luc(hm, 55))
    for hm, ph in (("09:00", "ATO"), ("09:15", "LO"), ("11:30", "BREAK"), ("13:00", "LO"), ("14:30", "ATC"),
                   ("14:45", "CLOSE")):
        store.add_session("rest_status", {"marketCode": "HOSE", "marketStatus": ph}, luc(hm, 0))


def dam_bao(ngay: date, goc: Path | None = None, tat_ca: bool = False) -> Path | None:
    """Đường dẫn file phiên dùng cho sàn mô phỏng: file NEO nếu có, không thì file dựng từ SSI (dựng nếu thiếu/cũ).
    `tat_ca`: cần file đủ mọi mã và khớp dữ liệu SSI mới nhất của ngày (bảng giá trang chủ)."""
    from trading_simulator.data.collector.du_lieu import reader as R
    neo = (goc or CH.data_dir()) / f"{ngay.isoformat()}.sqlite"
    if neo.exists() and not (R.dung_ssi_thay(ngay, goc) and ngay in cac_ngay(goc)):
        return neo
    p = thu_muc(goc) / f"{ngay.isoformat()}.sqlite"
    if p.exists():
        try:
            conn = R.mo(ngay, thu_muc(goc))
            m = R.meta(conn)
            conn.close()
            ok = m.get("phien_ban_ssi") == PHIEN_BAN and (not tat_ca or (m.get("tat_ca") == "1"
                                                                          and m.get("dau_ssi") == _dau(ngay.isoformat(), goc)))
            if ok:
                return p
        except Exception:  # noqa: BLE001
            pass
    return dung(ngay, goc, tat_ca=tat_ca)


if __name__ == "__main__":      # tự kiểm: thứ tự giá trong nến và sổ lệnh ước tính
    assert _duong_gia(10, 12, 9, 11) == [10, 9, 12, 11] and _duong_gia(11, 12, 9, 10) == [11, 12, 9, 10]
    b = _book(25000, 26750, 23250, 1000)
    assert b["bidPrice1"] == 25000 and b["askPrice1"] == 25050 and b["bidVol1"] == 300
    assert len({b["bidVol1"], b["bidVol2"], b["bidVol3"]}) > 1 and b == _book(25000, 26750, 23250, 1000)
    b = _book(26750, 26750, 23250, 1000)
    assert b["askPrice1"] is None and b["bidPrice2"] == 26700
    b = _book(25000, 26750, 23250, 3000, n=3, len_=True, nghieng=1.2)      # giá vừa lên: khớp ở giá bán 1
    assert b["askPrice1"] == 25000 and b["bidPrice1"] == 24850 and b["bidVol1"] > b["askVol1"]
    assert so_buoc_spread(25050, 25000, 25000) == 1 and so_buoc_spread(25200, 25000, 25100) == 3
    assert so_buoc_spread(26000, 25000, 25500) == 4
    print("ok")
