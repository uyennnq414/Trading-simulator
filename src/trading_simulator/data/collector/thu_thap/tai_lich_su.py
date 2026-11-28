"""
Tải và cập nhật LỊCH SỬ từ SSI vào data/ssi_lich_su.sqlite (chỉ đọc, chỉ GET dữ liệu).

Trong giờ giao dịch: việc ĐẦU TIÊN là lấy nến 1 phút HÔM NAY (VN30 + chỉ số) để giao diện có ngay diễn biến từ 09:00
dù bộ thu thập NEO bật muộn; sau đó mới bù lịch sử xa hơn. `chi_hom_nay=True` chỉ làm bước đầu này (gọi lại vài phút
một lần trong phiên).

Lần đầu: lùi về `lan_dau_ngay` ngày (mặc định 365 — giới hạn nến phút của SSI là 1 năm) và `so_nam_nen_ngay` năm
cho nến ngày. Các lần sau: chỉ tải phần còn thiếu, tính từ ngày cuối đã có (tải lại ngày cuối để thay dữ liệu
dở dang nếu lần trước chạy trong phiên).

Phạm vi (config/thong_so.json > lich_su):
  nen_phut, nen_ngay : rổ VN30 + các chỉ số trong `chi_so`
  ngay_ma            : mọi cổ phiếu HOSE (để so ngang toàn sàn nhiều tháng)
  ngay_chi_so        : các chỉ số (1 lần gọi mỗi ngày giao dịch)
  tran_san, su_kien, dm_ma
"""

import json
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Callable

from trading_simulator.data.collector import cau_hinh as CH
from trading_simulator.data.collector.du_lieu import lich_su as LS
from trading_simulator.data.collector.ket_noi.ssi.rest import SSIClient, SSIError, ngay_ssi

log = logging.getLogger("ssi.lich_su")


@dataclass
class KetQuaTai:
    so_dong: dict = field(default_factory=dict)
    loi: list = field(default_factory=list)
    so_request: int = 0

    def cong(self, bang: str, n: int) -> None:
        self.so_dong[bang] = self.so_dong.get(bang, 0) + n


def _cau_hinh() -> dict:
    mac_dinh = {"lan_dau_ngay": 365, "so_nam_nen_ngay": 3, "chi_so": ["VNINDEX", "VN30"], "cua_so_phut_ngay": 7,
                "chi_so_phu": [], "chi_so_phu_ngay": 30,  # Trading Simulator: không tải chỉ số HNX/UPCoM
                "phut_toan_san_ngay": 30}
    return {**mac_dinh, **CH.thong_so().get("lich_su", {})}


def _bat_dau(kho: LS.KhoLichSu, bang: str, khoa: str, mac_dinh: date) -> date:
    _, den = kho.da_tai(bang, khoa)
    return date.fromisoformat(den) if den else mac_dinh


def _co_quyen_moi(kho: LS.KhoLichSu, bang: str, sym: str, hom_nay: date) -> bool:
    """Mã có ngày GDKHQ kèm hệ số điều chỉnh (corporateActions.ty_le) rơi SAU lần tải trước của bảng này?

    SSI trả giá lịch sử ĐÃ điều chỉnh quyền tính đến ngày tải; các ngày tải sau chỉ nối thêm phiên mới nên phần cũ
    giữ hệ số cũ -> ngày GDKHQ thành một bước nhảy giả (cổ tức, thưởng, chia tách) làm sai lợi suất, beta, biến động,
    ATR. Có sự kiện như vậy thì tải lại cả chuỗi để SSI điều chỉnh lại từ đầu."""
    _, den = kho.da_tai(bang, sym)
    if not den:
        return False
    r = kho.conn.execute("SELECT 1 FROM su_kien WHERE symbol=? AND ngay_gdkhq>? AND ngay_gdkhq<=? AND ty_le<>'' "
                         "AND CAST(ty_le AS REAL) NOT IN (0, 1) LIMIT 1", (sym, den, hom_nay.isoformat())).fetchone()
    return r is not None


def _cac_cua_so(tu: date, den: date, buoc: int):
    d = tu
    while d <= den:
        e = min(den, d + timedelta(days=buoc - 1))
        yield d, e
        d = e + timedelta(days=1)


def phien_gan_nhat(hom_nay: date, now: datetime | None = None) -> date:
    """Phiên có nến phút gần nhất: hôm nay nếu là ngày giao dịch và đã qua 09:00, nếu không thì phiên liền trước
    (mở máy ngoài giờ, cuối tuần: vẫn bù đủ phiên vừa rồi)."""
    now = now or datetime.now(CH.VN_TZ)
    d = hom_nay
    if not CH.la_ngay_giao_dich(d) or (d == now.date() and now.time() < time(9, 0)):
        d -= timedelta(days=1)
        while not CH.la_ngay_giao_dich(d):
            d -= timedelta(days=1)
    return d


def phien_da_xong(now: datetime | None = None) -> date:
    """Phiên gần nhất đã kết thúc (SSI đã có số cuối ngày): hôm nay sau 15:00, nếu không thì phiên liền trước."""
    now = now or datetime.now(CH.VN_TZ)
    d = now.date()
    if not (CH.la_ngay_giao_dich(d) and now.time() >= time(15, 0)):
        d -= timedelta(days=1)
        while not CH.la_ngay_giao_dich(d):
            d -= timedelta(days=1)
    return d


def _thieu_dau_hom_nay(hom_nay: date) -> bool:
    """Bộ ghi không phủ đủ phiên: chưa có file, bắt đầu sau 09:20, hoặc (phiên đã qua) dừng trước 14:45. Khi đó lấy
    nến phút toàn HOSE từ SSI để bảng giá, độ rộng thị trường được bù đủ."""
    import sqlite3
    from trading_simulator.data.collector.du_lieu import reader as R
    p = R.duong_dan_ngay(hom_nay)
    if not p.exists() or R.thieu_dau_phien(hom_nay):
        return True
    if hom_nay >= datetime.now(CH.VN_TZ).date() and datetime.now(CH.VN_TZ).time() < time(14, 45):
        return False                # phiên đang chạy: bộ ghi đang ghi tiếp
    try:
        c = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)
        try:
            r = c.execute("SELECT ts FROM quote ORDER BY rowid DESC LIMIT 1").fetchone()
        finally:
            c.close()
    except sqlite3.Error:
        return True
    return not r or str(r[0])[11:19] < "14:45:00"


async def _phut_hom_nay(client: SSIClient, kho: LS.KhoLichSu, ds: list[str], hom_nay: date, kq: KetQuaTai,
                        in_ra) -> None:
    """Nến 1 phút của riêng hôm nay. Không đánh dấu tai_ve để lần bù lịch sử sau vẫn tải đủ các ngày còn thiếu."""
    n = 0
    for sym in ds:
        try:
            rows = await client.ohlc(sym, f"{ngay_ssi(hom_nay)} 00:00:00", f"{ngay_ssi(hom_nay)} 23:59:59", "1m")
            n += kho.ghi("nen_phut", [LS.tu_nen(r, sym, True) for r in rows])
        except SSIError as e:
            kq.loi.append(f"nến phút hôm nay {sym}: {e}")
    kq.cong("nen_phut_hom_nay", n)
    in_ra(f"  Nến 1 phút hôm nay: {n:,} nến ({len(ds)} mã)".replace(",", "."))


async def _ohlc_ngay(client: SSIClient, sym: str, tu: date, den: date) -> list[dict]:
    """Nến ngày [tu, den]. SSI trả HTTP 400 (mã 400213) khi khoảng ngày quá dài: chia đôi khoảng rồi gọi lại
    (đệ quy), nên chạy đúng dù SSI giới hạn khoảng ngày bao nhiêu."""
    try:
        return await client.ohlc(sym, ngay_ssi(tu), ngay_ssi(den), "1d")
    except SSIError as e:
        if e.http_status != 400 or (den - tu).days < 14:
            raise
    giua = tu + (den - tu) / 2
    return await _ohlc_ngay(client, sym, tu, giua) + await _ohlc_ngay(client, sym, giua + timedelta(days=1), den)


async def tai_ma(client: SSIClient, kho: LS.KhoLichSu, ds: list[str], hom_nay: date | None = None,
                 in_ra: Callable[[str], None] = print) -> KetQuaTai:
    """Tải theo yêu cầu cho vài mã (giao diện gọi khi người dùng mở một mã chưa có lịch sử): nến ngày
    `so_nam_nen_ngay` năm (1 lần gọi) và nến 1 phút 30 ngày gần nhất (lịch thanh khoản, so cùng giờ)."""
    cfg = _cau_hinh()
    hom_nay = hom_nay or datetime.now(CH.VN_TZ).date()
    kq = KetQuaTai()
    for sym in ds:
        tu = hom_nay - timedelta(days=365 * int(cfg["so_nam_nen_ngay"]))
        try:
            n = kho.ghi("nen_ngay", [LS.tu_nen(r, sym, False) for r in await _ohlc_ngay(client, sym, tu, hom_nay)])
            if n:
                kho.danh_dau("nen_ngay", sym, tu, hom_nay, n)
            kq.cong("nen_ngay", n)
            m = 0
            for a, b in _cac_cua_so(hom_nay - timedelta(days=30), hom_nay, int(cfg["cua_so_phut_ngay"])):
                rows = await client.ohlc(sym, f"{ngay_ssi(a)} 00:00:00", f"{ngay_ssi(b)} 23:59:59", "1m")
                m += kho.ghi("nen_phut", [LS.tu_nen(r, sym, True) for r in rows])
            kq.cong("nen_phut", m)
            in_ra(f"  {sym}: {n} nến ngày, {m:,} nến 1 phút".replace(",", "."))
        except SSIError as e:
            kq.loi.append(f"{sym}: {e}")
    kq.so_request = client.request_count
    return kq


async def cuoi_ngay_hom_nay(client: SSIClient, kho: LS.KhoLichSu, hom_nay: date | None = None,
                            in_ra: Callable[[str], None] = print) -> KetQuaTai:
    """Ngay sau phiên: tổng hợp ngày HÔM NAY của mọi mã cổ phiếu HOSE (khối ngoại, thỏa thuận, dư mua/bán; một lần gọi
    mỗi mã, khoảng 400 lần, hơn 1 phút) và tổng hợp chỉ số (tự doanh, độ rộng, thỏa thuận)."""
    cfg = _cau_hinh()
    hom_nay = hom_nay or datetime.now(CH.VN_TZ).date()
    kq = KetQuaTai()
    ma = {x[0] for x in kho.conn.execute("SELECT symbol FROM dm_ma")}
    rows: list[dict] = []
    # đã đủ mã (lần trước) thì chỉ hỏi lại chỉ số: lần thử lại chờ tự doanh chỉ tốn vài lần gọi, không 400 lần
    da_du = LS.nn_du(hom_nay.isoformat(), kho.path.parent)
    # securitiesSummary bắt buộc có mã: hỏi không kèm mã bị HTTP 400, mã 504209 (thử ngày 18/11/2026), nên hỏi từng mã
    for sym in ([] if da_du else sorted(m for m in ma if LS.la_co_phieu(m))):
        try:
            rows += [{**r, "symbol": r.get("symbol") or sym} for r in await client.tong_hop_ma(sym, hom_nay, hom_nay)]
        except SSIError as e:
            kq.loi.append(f"tổng hợp {sym}: {e}")
    kq.cong("ngay_ma", kho.ghi("ngay_ma", [LS.tu_tong_hop_ma(r) for r in rows]))
    for cs in list(cfg["chi_so"]) + [c for c in cfg["chi_so_phu"] if c not in cfg["chi_so"]]:
        try:
            r = await client.tong_hop_chi_so(cs, hom_nay)
            kq.cong("ngay_chi_so", kho.ghi("ngay_chi_so", [LS.tu_tong_hop_chi_so(x, cs, hom_nay.isoformat()) for x in r]))
        except SSIError as e:
            kq.loi.append(f"tổng hợp chỉ số {cs}: {e}")
    in_ra(f"Cuối ngày {hom_nay}: {kq.so_dong.get('ngay_ma', 0)} mã, {kq.so_dong.get('ngay_chi_so', 0)} chỉ số")
    kq.so_request = client.request_count
    return kq


async def dam_bao_vn30(client: SSIClient, kho: LS.KhoLichSu, in_ra: Callable[[str], None] = print,
                       lam_moi: bool = False) -> list[str]:
    """Kho chưa có rổ VN30 hợp lệ (hoặc `lam_moi`) thì hỏi SSI một lần và lưu. Trả rổ đang dùng."""
    r = kho.conn.execute("SELECT value FROM meta WHERE key='vn30'").fetchone()
    ds = json.loads(r[0]) if r else []
    if LS.ro_hop_le(ds) and not lam_moi:
        return ds
    ds = sorted({str(x.get("symbol") or "").upper() for x in await client.danh_muc_ma(index="VN30")} - {""})
    if LS.ro_hop_le(ds):
        kho.conn.execute("INSERT OR REPLACE INTO meta VALUES ('vn30', ?)", (json.dumps(ds),))
        kho.conn.commit()
        in_ra(f"Rổ VN30: lưu {len(ds)} mã")
    return ds


async def cap_nhat(client: SSIClient, kho: LS.KhoLichSu, hom_nay: date | None = None,
                   chi: set | None = None, in_ra: Callable[[str], None] = print, chi_hom_nay: bool = False) -> KetQuaTai:
    """Tải phần còn thiếu của mọi bảng (hoặc chỉ các bảng trong `chi`). Ngày giao dịch: nến phút hôm nay trước tiên."""
    cfg = _cau_hinh()
    hom_nay = hom_nay or datetime.now(CH.VN_TZ).date()
    dau = hom_nay - timedelta(days=int(cfg["lan_dau_ngay"]))
    kq = KetQuaTai()
    lam = lambda b: chi is None or b in chi  # noqa: E731
    r = kho.conn.execute("SELECT value FROM meta WHERE key='vn30'").fetchone()
    ng = phien_gan_nhat(hom_nay)    # mở máy ngoài giờ / cuối tuần: bù nến phút phiên vừa rồi trước tiên
    if chi_hom_nay or lam("nen_phut"):
        ds = await dam_bao_vn30(client, kho, in_ra)          # rổ trong kho hỏng (rỗng, 1 mã...) thì lấy lại
        ds = [str(x).upper() for x in ds] + list(cfg["chi_so"])
        if chi_hom_nay and _thieu_dau_hom_nay(ng):
            # bộ ghi bật muộn: lấy một lần nến phút toàn HOSE (mã nào đã có nến hôm nay thì bỏ) để dựng độ rộng đầu phiên
            # trong phiên: mã đã có nến hôm nay thì bỏ (đầu phiên chỉ cần lấy một lần). Phiên đã qua: chỉ bỏ mã đã có
            # nến tới cuối phiên, mã dở dang (bộ ghi tắt giữa phiên) thì lấy lại cả ngày
            dang = ng == datetime.now(CH.VN_TZ).date() and datetime.now(CH.VN_TZ).time() < time(14, 45)
            co = {x[0] for x in kho.conn.execute(
                "SELECT symbol FROM nen_phut WHERE ngay=? GROUP BY symbol HAVING MAX(ts) >= ?",
                (ng.isoformat(), f"{ng.isoformat()} {'00:00' if dang else '14:29'}"))}
            ds += [x[0] for x in kho.conn.execute("SELECT symbol FROM dm_ma ORDER BY symbol")
                   if LS.la_co_phieu(x[0]) and x[0] not in co and x[0] not in ds]
        await _phut_hom_nay(client, kho, ds, ng, kq, in_ra)
    if chi_hom_nay:
        kq.so_request = client.request_count
        return kq

    # 1. Danh mục: HOSE + rổ VN30
    vn30: list[str] = []
    try:
        hose = await client.danh_muc_ma(board="HOSE")
        luc = datetime.now(CH.VN_TZ).isoformat(timespec="seconds")
        kq.cong("dm_ma", kho.ghi("dm_ma", [LS.tu_dm_ma(r, luc) for r in hose]))
        vn30 = sorted({str(r.get("symbol")).upper() for r in await client.danh_muc_ma(index="VN30") if r.get("symbol")})
        if not LS.ro_hop_le(vn30):          # SSI trả rỗng, thiếu hoặc lẫn cả sàn: không ghi đè rổ đang có
            in_ra(f"Rổ VN30 SSI trả {len(vn30)} mã, không hợp lệ: bỏ qua")
            vn30 = []
        if vn30:
            kho.conn.execute("INSERT OR REPLACE INTO meta VALUES ('vn30', ?)", (json.dumps(vn30),))
            kho.conn.commit()
        ma_hose = sorted({str(r.get("symbol")).upper() for r in hose if LS.la_co_phieu(str(r.get("symbol") or ""))})
    except SSIError as e:
        kq.loi.append(f"danh mục: {e}")
        ma_hose = []
    if not vn30:
        r = kho.conn.execute("SELECT value FROM meta WHERE key='vn30'").fetchone()
        vn30 = json.loads(r[0]) if r else []
    in_ra(f"Danh mục: {len(ma_hose)} cổ phiếu HOSE, rổ VN30 {len(vn30)} mã")
    chi_so = list(cfg["chi_so"])
    ma_chinh = vn30 + chi_so

    # 2. Nến 1 phút (VN30 + chỉ số), tối đa 1 năm
    if lam("nen_phut"):
        for i, sym in enumerate(ma_chinh, 1):
            tu = max(dau, _bat_dau(kho, "nen_phut", sym, dau))
            n = 0
            try:
                for a, b in _cac_cua_so(tu, hom_nay, int(cfg["cua_so_phut_ngay"])):
                    rows = await client.ohlc(sym, f"{ngay_ssi(a)} 00:00:00", f"{ngay_ssi(b)} 23:59:59", "1m")
                    n += kho.ghi("nen_phut", [LS.tu_nen(r, sym, True) for r in rows])
                kho.danh_dau("nen_phut", sym, tu, hom_nay, n)
            except SSIError as e:
                kq.loi.append(f"nến phút {sym}: {e}")
            kq.cong("nen_phut", n)
            in_ra(f"  Nến 1 phút {sym:8s} ({i}/{len(ma_chinh)}): {n:,} nến từ {tu:%d/%m/%Y}".replace(",", "."))

    # 2b. Nến 1 phút các cổ phiếu HOSE còn lại, `phut_toan_san_ngay` ngày gần nhất: đủ để "Xem nhanh" phát lại cả
    # những phiên bộ ghi không chạy. Giữ cửa sổ ngắn (xóa phần cũ hơn) để file lịch sử không phình ra.
    if lam("nen_phut") and ma_hose:
        so_ngay = int(cfg["phut_toan_san_ngay"])
        dau_ts = hom_nay - timedelta(days=so_ngay)
        con = [s for s in ma_hose if s not in set(ma_chinh)]
        n_all = 0
        for i, sym in enumerate(con, 1):
            tu = max(dau_ts, _bat_dau(kho, "nen_phut", sym, dau_ts))
            n = 0
            try:
                for a, b in _cac_cua_so(tu, hom_nay, int(cfg["cua_so_phut_ngay"])):
                    rows = await client.ohlc(sym, f"{ngay_ssi(a)} 00:00:00", f"{ngay_ssi(b)} 23:59:59", "1m")
                    n += kho.ghi("nen_phut", [LS.tu_nen(r, sym, True) for r in rows])
                kho.danh_dau("nen_phut", sym, tu, hom_nay, n)
            except SSIError as e:
                kq.loi.append(f"nến phút {sym}: {e}")
            n_all += n
            if i % 50 == 0 or i == len(con):
                in_ra(f"  Nến 1 phút toàn sàn: {i}/{len(con)} mã, {n_all:,} nến".replace(",", "."))
        kq.cong("nen_phut", n_all)
        giu = set(ma_chinh)
        cu = (dau_ts - timedelta(days=5)).isoformat()
        kho.conn.execute(f"DELETE FROM nen_phut WHERE ngay < ? AND symbol NOT IN ({','.join('?' * len(giu))})",
                         (cu, *giu))
        kho.conn.commit()

    # 3. Nến ngày (dài hơn: từ `so_nam_nen_ngay` năm trước)
    if lam("nen_ngay"):
        dau_ngay = hom_nay - timedelta(days=365 * int(cfg["so_nam_nen_ngay"]))
        n_all = 0
        for sym in ma_chinh:
            tu = _bat_dau(kho, "nen_ngay", sym, dau_ngay)
            if not kho.conn.execute("SELECT 1 FROM nen_ngay WHERE symbol=? LIMIT 1", (sym,)).fetchone():
                tu = dau_ngay                   # chưa có dòng nào (lần trước API trả rỗng): tải lại từ đầu
            elif _co_quyen_moi(kho, "nen_ngay", sym, hom_nay):
                tu = dau_ngay                   # vừa qua ngày GDKHQ: lấy lại chuỗi giá đã điều chỉnh
                in_ra(f"  {sym}: có sự kiện quyền mới, tải lại nến ngày đã điều chỉnh")
            try:
                rows = await _ohlc_ngay(client, sym, tu, hom_nay)
            except SSIError as e:
                rows = []
                if sym not in chi_so:
                    kq.loi.append(f"nến ngày {sym}: {e}")
            n = kho.ghi("nen_ngay", [LS.tu_nen(r, sym, False) for r in rows])
            if not n and sym in chi_so:
                # API nến có thể không nhận mã chỉ số: lấy mở/cao/thấp/đóng ngày từ securitiesSummary?index=
                try:
                    rows = await client.tong_hop_ma(None, tu, hom_nay, index=sym)
                    n = kho.ghi("nen_ngay", [LS.tu_nen({**r, "volume": r.get("totalMatch")}, sym, False) for r in rows])
                except SSIError as e:
                    kq.loi.append(f"nến ngày chỉ số {sym}: {e}")
            if n:
                kho.danh_dau("nen_ngay", sym, tu, hom_nay, n)
            n_all += n
        kq.cong("nen_ngay", n_all)
        in_ra(f"  Nến ngày: {n_all:,} dòng".replace(",", "."))

    # 4. Tổng hợp ngày từng mã (toàn HOSE)
    if lam("ngay_ma"):
        n_all = n_lai = 0
        for i, sym in enumerate(ma_hose, 1):
            tu = _bat_dau(kho, "ngay_ma", sym, dau)
            if _co_quyen_moi(kho, "ngay_ma", sym, hom_nay):
                tu = dau
                n_lai += 1
            try:
                rows = await client.tong_hop_ma(sym, tu, hom_nay)
                n = kho.ghi("ngay_ma", [LS.tu_tong_hop_ma({**r, "symbol": r.get("symbol") or sym}) for r in rows])
                kho.danh_dau("ngay_ma", sym, tu, hom_nay, n)
                n_all += n
            except SSIError as e:
                kq.loi.append(f"tổng hợp {sym}: {e}")
            if i % 50 == 0:
                in_ra(f"  Tổng hợp ngày từng mã: {i}/{len(ma_hose)} mã")
        kq.cong("ngay_ma", n_all)
        in_ra(f"  Tổng hợp ngày từng mã: {n_all:,} dòng".replace(",", ".")
              + (f" ({n_lai} mã tải lại cả năm vì vừa qua ngày GDKHQ)" if n_lai else ""))

    # 5. Tổng hợp chỉ số (một lần gọi mỗi ngày giao dịch)
    if lam("ngay_chi_so"):
        n_all = 0
        # chỉ số phụ (bảng chỉ số trên trang chủ): chỉ tổng hợp ngày, mốc đầu ngắn để lần đầu không gọi quá nhiều
        dau_phu = max(dau, hom_nay - timedelta(days=int(cfg["chi_so_phu_ngay"])))
        for cs in chi_so + [c for c in cfg["chi_so_phu"] if c not in chi_so]:
            tu = _bat_dau(kho, "ngay_chi_so", cs, dau if cs in chi_so else dau_phu)
            n = 0
            d = tu
            try:
                while d <= hom_nay:
                    if CH.la_ngay_giao_dich(d):
                        rows = await client.tong_hop_chi_so(cs, d)
                        n += kho.ghi("ngay_chi_so", [LS.tu_tong_hop_chi_so(r, cs, d.isoformat()) for r in rows])
                    d += timedelta(days=1)
                kho.danh_dau("ngay_chi_so", cs, tu, hom_nay, n)
            except SSIError as e:
                kq.loi.append(f"tổng hợp chỉ số {cs}: {e}")
            n_all += n
        kq.cong("ngay_chi_so", n_all)
        in_ra(f"  Tổng hợp chỉ số: {n_all:,} ngày".replace(",", "."))

    # 6. Trần/sàn/tham chiếu (mọi mã, cửa sổ 30 ngày)
    if lam("tran_san"):
        tu = _bat_dau(kho, "tran_san", "ALL", dau)
        n = 0
        try:
            for a, b in _cac_cua_so(tu, hom_nay, 30):
                n += kho.ghi("tran_san", [LS.tu_tran_san(r) for r in await client.tran_san(a, b)])
            kho.danh_dau("tran_san", "ALL", tu, hom_nay, n)
        except SSIError as e:
            kq.loi.append(f"trần/sàn: {e}")
        kq.cong("tran_san", n)
        in_ra(f"  Trần/sàn/tham chiếu: {n:,} dòng".replace(",", "."))

    # 7. Sự kiện quyền (cửa sổ tối đa 5 ngày theo tài liệu); lùi thêm 1 năm tới để thấy sự kiện sắp diễn ra
    if lam("su_kien"):
        tu = _bat_dau(kho, "su_kien", "ALL", dau)
        den = hom_nay + timedelta(days=60)
        n = 0
        try:
            for a, b in _cac_cua_so(tu, den, 5):
                n += kho.ghi("su_kien", [LS.tu_su_kien(r) for r in await client.su_kien(a, b)])
            kho.danh_dau("su_kien", "ALL", tu, hom_nay, n)
        except SSIError as e:
            kq.loi.append(f"sự kiện quyền: {e}")
        kq.cong("su_kien", n)
        in_ra(f"  Sự kiện quyền: {n:,} dòng".replace(",", "."))

    kq.so_request = client.request_count
    return kq
