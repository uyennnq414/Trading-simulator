"""
Kho LỊCH SỬ thị trường lấy từ SSI: data/ssi_lich_su.sqlite (một file, chỉ tai_lich_su.py ghi).

Phân vai hai nguồn (docs/3_phuong_phap.md, mục "Hai nguồn dữ liệu"):
  - SSI lấy lại được quá khứ -> KHÔNG cần tự thu hằng ngày: nến phút (1 năm), nến ngày, tổng hợp ngày từng mã
    (giá trị khớp thật, dư mua/bán, số lệnh, khối ngoại, thỏa thuận), tổng hợp chỉ số (độ rộng, khối ngoại, tự doanh),
    trần/sàn/tham chiếu, sự kiện quyền, danh mục mã (ngành ICB).
  - Sổ lệnh 3 bước giá theo thời gian thì KHÔNG nguồn nào lưu -> bộ thu thập NEO vẫn ghi mỗi ngày (data/YYYY-MM-DD.sqlite).

Bảng:
  nen_phut     symbol, ts 'YYYY-MM-DD HH:MM', ngay, o, h, l, c, v          (VN30 + chỉ số)
  nen_ngay     symbol, ngay, o, h, l, c, v                                 (VN30 + chỉ số; dài từ khi niêm yết)
  ngay_ma      tổng hợp ngày từng mã HOSE (securitiesSummary)
  ngay_chi_so  tổng hợp ngày của chỉ số (indexSummary)
  tran_san     trần, sàn, tham chiếu theo ngày (masterdata)
  su_kien      sự kiện quyền (corporateActions)
  dm_ma        danh mục mã: sàn, tên, ngành ICB, số CP niêm yết (securitiesByBoard)
  tai_ve       độ phủ: bảng, khóa (mã), đã tải đến ngày nào
Cột "value" của nến SSI = khối lượng × giá đóng (đã kiểm chứng 04/11/2026), KHÔNG phải giá trị khớp thật -> không lưu.
"""

import sqlite3
from functools import lru_cache
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd

from trading_simulator.data.collector import cau_hinh as CH

TEN_FILE = "ssi_lich_su.sqlite"

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS nen_phut (symbol TEXT, ts TEXT, ngay TEXT, o REAL, h REAL, l REAL, c REAL, v INTEGER,
    PRIMARY KEY (symbol, ts)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS ix_nen_phut_ngay ON nen_phut(ngay);
CREATE TABLE IF NOT EXISTS nen_ngay (symbol TEXT, ngay TEXT, o REAL, h REAL, l REAL, c REAL, v INTEGER,
    PRIMARY KEY (symbol, ngay)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS ngay_ma (symbol TEXT, ngay TEXT, mo REAL, cao REAL, thap REAL, dong REAL, tb REAL,
    thay_doi REAL, thay_doi_pct REAL, kl_khop REAL, gt_khop REAL, kl_dat_mua REAL, so_lenh_mua REAL,
    kl_dat_ban REAL, so_lenh_ban REAL, nn_kl_mua REAL, nn_gt_mua REAL, nn_kl_ban REAL, nn_gt_ban REAL,
    room_con REAL, room_tong REAL, kl_tt REAL, gt_tt REAL, PRIMARY KEY (symbol, ngay)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS ix_ngay_ma_ngay ON ngay_ma(ngay);
CREATE TABLE IF NOT EXISTS ngay_chi_so (chi_so TEXT, ngay TEXT, gia_tri REAL, thay_doi REAL, thay_doi_pct REAL,
    kl_khop REAL, gt_khop REAL, kl_tt REAL, gt_tt REAL, so_tang REAL, so_giam REAL, so_dung REAL, so_tran REAL,
    so_san REAL, td_kl_mua REAL, td_gt_mua REAL, td_kl_ban REAL, td_gt_ban REAL, nn_kl_mua REAL, nn_gt_mua REAL,
    nn_kl_ban REAL, nn_gt_ban REAL, PRIMARY KEY (chi_so, ngay)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS tran_san (symbol TEXT, ngay TEXT, san_gd TEXT, tran REAL, san REAL, tham_chieu REAL,
    PRIMARY KEY (symbol, ngay)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS su_kien (symbol TEXT, ngay_gdkhq TEXT, tieu_de TEXT, ngay_chot TEXT, ngay_thuc_hien TEXT,
    san_gd TEXT, ty_le TEXT, PRIMARY KEY (symbol, ngay_gdkhq, tieu_de)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS dm_ma (symbol TEXT PRIMARY KEY, san_gd TEXT, ten TEXT, nganh TEXT, kl_niem_yet REAL,
    ngay_gd_dau TEXT, cap_nhat TEXT);
CREATE TABLE IF NOT EXISTS tai_ve (bang TEXT, khoa TEXT, tu_ngay TEXT, den_ngay TEXT, luc TEXT, so_dong INTEGER,
    PRIMARY KEY (bang, khoa));
"""

COT = {
    "nen_phut": ["symbol", "ts", "ngay", "o", "h", "l", "c", "v"],
    "nen_ngay": ["symbol", "ngay", "o", "h", "l", "c", "v"],
    "ngay_ma": ["symbol", "ngay", "mo", "cao", "thap", "dong", "tb", "thay_doi", "thay_doi_pct", "kl_khop", "gt_khop",
                "kl_dat_mua", "so_lenh_mua", "kl_dat_ban", "so_lenh_ban", "nn_kl_mua", "nn_gt_mua", "nn_kl_ban",
                "nn_gt_ban", "room_con", "room_tong", "kl_tt", "gt_tt"],
    "ngay_chi_so": ["chi_so", "ngay", "gia_tri", "thay_doi", "thay_doi_pct", "kl_khop", "gt_khop", "kl_tt", "gt_tt",
                    "so_tang", "so_giam", "so_dung", "so_tran", "so_san", "td_kl_mua", "td_gt_mua", "td_kl_ban",
                    "td_gt_ban", "nn_kl_mua", "nn_gt_mua", "nn_kl_ban", "nn_gt_ban"],
    "tran_san": ["symbol", "ngay", "san_gd", "tran", "san", "tham_chieu"],
    "su_kien": ["symbol", "ngay_gdkhq", "tieu_de", "ngay_chot", "ngay_thuc_hien", "san_gd", "ty_le"],
    "dm_ma": ["symbol", "san_gd", "ten", "nganh", "kl_niem_yet", "ngay_gd_dau", "cap_nhat"],
}


def duong_dan(thu_muc: Path | None = None) -> Path:
    return (thu_muc or CH.data_dir()) / TEN_FILE


def moc_doi(thu_muc: Path | None = None) -> float:
    """Lúc kho đổi gần nhất, làm khóa bộ nhớ đệm. Kho chạy WAL: ghi mới nằm ở file -wal tới lúc checkpoint, file chính
    không đổi giờ sửa, nên phải xét cả hai (thiếu cái này thì nến phút vừa tải không hiện tới khi khởi động lại)."""
    p = duong_dan(thu_muc)
    return max((x.stat().st_mtime for x in (p, p.with_name(p.name + "-wal")) if x.exists()), default=0.0)


# ---------------------------------------------------------------- chuyển đổi định dạng SSI
def so(v) -> float | None:
    if v is None:
        return None
    try:
        s = str(v).strip().replace(",", "")
        return float(s) if s not in ("", "null", "None", "-") else None
    except ValueError:
        return None


def parse_ngay(v) -> str | None:
    """'2026/11/04', '2026-11-04', '04/11/2026', '2026/11/04 14:45:00' -> '2026-11-04'."""
    if not v:
        return None
    s = str(v).strip()[:10].replace("-", "/")
    for f in ("%Y/%m/%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(s, f).date().isoformat()
        except ValueError:
            pass
    return None


def parse_phut(v) -> str | None:
    """'2026/11/04 14:45:00' -> '2026-11-04 14:45'."""
    if not v:
        return None
    s = str(v).strip().replace("-", "/")
    for f in ("%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M", "%d/%m/%Y %H:%M:%S"):
        try:
            return datetime.strptime(s, f).strftime("%Y-%m-%d %H:%M")
        except ValueError:
            pass
    return None


def tu_nen(r: dict, symbol: str, phut: bool) -> tuple | None:
    if phut:
        ts = parse_phut(r.get("tradingDate") or r.get("time"))
        if not ts:
            return None
        k = (symbol, ts, ts[:10])
    else:
        ng = parse_ngay(r.get("tradingDate"))
        if not ng:
            return None
        k = (symbol, ng)
    o, h, l, c = (so(r.get(x)) for x in ("open", "high", "low", "close"))
    if c is None:
        return None
    return (*k, o, h, l, c, int(so(r.get("volume")) or 0))


def kl_va_so_lenh(a, b) -> tuple:
    """(khối lượng đặt, số lệnh đặt) từ hai trường totalBuy / totalTradeBuy (hoặc Sell) của SSI.

    Số liệu thật cho thấy totalBuy là SỐ LỆNH còn totalTradeBuy là KHỐI LƯỢNG (ACB 13/11/2026: 7.918 và 35,8 triệu,
    khớp 10,1 triệu cp), ngược với tên gọi. Không dựa vào tên: khối lượng luôn lớn hơn số lệnh (lô 100 cổ phiếu)."""
    if a is None or b is None:
        return a, b
    return max(a, b), min(a, b)


def tu_tong_hop_ma(r: dict) -> tuple | None:
    ng = parse_ngay(r.get("tradingDate"))
    sym = str(r.get("symbol") or "").upper()
    if not ng or not sym:
        return None
    g = lambda k: so(r.get(k))  # noqa: E731
    return (sym, ng, g("open"), g("high"), g("low"), g("close"), g("average"), g("priceChange"),
            g("priceChangePercentage"), g("totalMatch"), g("totalMatchValue"),
            *kl_va_so_lenh(g("totalBuy"), g("totalTradeBuy")), *kl_va_so_lenh(g("totalSell"), g("totalTradeSell")),
            g("totalForeignBuy"), g("totalForeignBuyValue"),
            g("totalForeignSell"), g("totalForeignSellValue"), g("remainForeignRoom"), g("totalForeignRoom"),
            g("totalDeal"), g("totalDealValue"))


def tu_tong_hop_chi_so(r: dict, chi_so: str, ngay: str) -> tuple:
    g = lambda k: so(r.get(k))  # noqa: E731
    return (chi_so, parse_ngay(r.get("tradingDate")) or ngay, g("indexValue"), g("indexChange"),
            g("indexChangePercentage"), g("totalMatch"), g("totalMatchValue"), g("totalDeal"), g("totalDealValue"),
            g("totalAdvanceStock"), g("totalDeclineStock"), g("totalNoChangeStock"), g("totalCeilingStock"),
            g("totalFloorStock"), g("totalPropBuy"), g("totalPropBuyValue"), g("totalPropSell"),
            g("totalPropSellValue"), g("totalBuyForeign"), g("totalBuyForeignValue"), g("totalSellForeign"),
            g("totalSellForeignValue"))


def tu_tran_san(r: dict) -> tuple | None:
    ng, sym = parse_ngay(r.get("tradingDate")), str(r.get("symbol") or "").upper()
    if not ng or not sym:
        return None
    return (sym, ng, r.get("exchange"), so(r.get("ceiling")), so(r.get("floor")), so(r.get("refPrice")))


def tu_su_kien(r: dict) -> tuple | None:
    sym = str(r.get("symbol") or "").upper()
    if not sym:
        return None
    return (sym, parse_ngay(r.get("exrightDate")) or "", str(r.get("eventTitle") or "")[:300],
            parse_ngay(r.get("recordDate")), parse_ngay(r.get("issueDate")), r.get("exchange"),
            str(r.get("ratio") or ""))


def tu_dm_ma(r: dict, luc: str) -> tuple | None:
    sym = str(r.get("symbol") or "").upper()
    if not sym:
        return None
    return (sym, r.get("board"), r.get("symbolNameVi") or r.get("symbolNameEn"), r.get("icbName"),
            so(r.get("listedShare")), parse_ngay(r.get("firstTradingDate")), luc)


def la_co_phieu(symbol: str) -> bool:
    """Mã cổ phiếu HOSE: 3 ký tự, bắt đầu bằng chữ (có cả HT1, NT2, PC1...). Loại chứng quyền CFPT2501, ETF E1VFVN30/FUE...,
    trái phiếu (đều dài hơn 3 ký tự)."""
    return len(symbol) == 3 and symbol.isalnum() and symbol[0].isalpha()


# ---------------------------------------------------------------- ghi (chỉ tai_lich_su.py)
class KhoLichSu:
    def __init__(self, thu_muc: Path | None = None, gia_lap: bool = False):
        p = duong_dan(thu_muc)
        p.parent.mkdir(parents=True, exist_ok=True)
        self.path = p
        self.conn = sqlite3.connect(p)
        self.conn.executescript(SCHEMA)
        self.conn.execute("INSERT OR IGNORE INTO meta VALUES ('nguon', ?)", ("gia_lap" if gia_lap else "ssi",))
        # Bản trước 16/11/2026 ghi lẫn số lệnh đặt vào cột khối lượng đặt (xem kl_va_so_lenh): đổi lại các dòng cũ.
        # SQLite tính vế phải theo giá trị cũ nên hai cột hoán đổi được trong một câu; chạy lại không đổi gì thêm.
        for ben in ("mua", "ban"):
            self.conn.execute(f"UPDATE ngay_ma SET kl_dat_{ben}=so_lenh_{ben}, so_lenh_{ben}=kl_dat_{ben} "
                              f"WHERE kl_dat_{ben} < so_lenh_{ben}")
        self.conn.commit()

    def ghi(self, bang: str, rows: list[tuple]) -> int:
        rows = [r for r in rows if r]
        if not rows:
            return 0
        cot = COT[bang]
        self.conn.executemany(f"INSERT OR REPLACE INTO {bang}({','.join(cot)}) VALUES ({','.join('?' * len(cot))})",
                              rows)
        self.conn.commit()
        return len(rows)

    def da_tai(self, bang: str, khoa: str) -> tuple[str | None, str | None]:
        r = self.conn.execute("SELECT tu_ngay, den_ngay FROM tai_ve WHERE bang=? AND khoa=?", (bang, khoa)).fetchone()
        return (r[0], r[1]) if r else (None, None)

    def danh_dau(self, bang: str, khoa: str, tu: date, den: date, so_dong: int) -> None:
        cu_tu, cu_den = self.da_tai(bang, khoa)
        tu_s = min(x for x in (cu_tu, tu.isoformat()) if x)
        den_s = max(x for x in (cu_den, den.isoformat()) if x)
        self.conn.execute("INSERT OR REPLACE INTO tai_ve VALUES (?,?,?,?,?,?)",
                          (bang, khoa, tu_s, den_s, datetime.now(CH.VN_TZ).isoformat(timespec="seconds"), so_dong))
        self.conn.commit()

    def dong(self) -> None:
        self.conn.commit()
        self.conn.close()


# ---------------------------------------------------------------- đọc (giao diện, phân tích)
def _mo(thu_muc: Path | None = None) -> sqlite3.Connection | None:
    p = duong_dan(thu_muc)
    if not p.exists():
        return None
    c = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True, check_same_thread=False)
    c.execute("PRAGMA query_only=1")
    return c


def _doc(sql: str, params=(), cot: list | None = None, thu_muc: Path | None = None) -> pd.DataFrame:
    c = _mo(thu_muc)
    if c is None:
        return pd.DataFrame(columns=cot or [])
    try:
        return pd.read_sql_query(sql, c, params=params)
    except (sqlite3.Error, pd.errors.DatabaseError):
        return pd.DataFrame(columns=cot or [])
    finally:
        c.close()


def co_lich_su(thu_muc: Path | None = None) -> bool:
    return duong_dan(thu_muc).exists()


def la_gia_lap(thu_muc: Path | None = None) -> bool:
    d = _doc("SELECT value FROM meta WHERE key='nguon'", thu_muc=thu_muc)
    return bool(len(d)) and d.iloc[0, 0] == "gia_lap"


def nen_phut(symbol: str, tu: str | None = None, den: str | None = None, thu_muc: Path | None = None) -> pd.DataFrame:
    """Nến 1 phút của một mã. `tu`/`den`: 'YYYY-MM-DD' (bao gồm hai đầu)."""
    cond, p = ["symbol=?"], [symbol]
    if tu:
        cond.append("ngay>=?")
        p.append(tu)
    if den:
        cond.append("ngay<=?")
        p.append(den)
    return _doc(f"SELECT ts, ngay, o, h, l, c, v FROM nen_phut WHERE {' AND '.join(cond)} ORDER BY ts", p,
                COT["nen_phut"][1:], thu_muc)


def nen_phut_ngay(ngay: str, thu_muc: Path | None = None) -> pd.DataFrame:
    """Nến 1 phút của MỌI mã (cả chỉ số) trong một ngày: symbol, ts ('YYYY-MM-DD HH:MM', đầu phút), c."""
    return _doc("SELECT symbol, ts, c FROM nen_phut WHERE ngay=? ORDER BY ts", (ngay,), ["symbol", "ts", "c"], thu_muc)


def nen_phut_ngay_du(ngay: str, thu_muc: Path | None = None) -> pd.DataFrame:
    """Như nen_phut_ngay nhưng đủ c, h, l, v (bù bảng giá khi bộ ghi tắt giữa phiên)."""
    return _doc("SELECT symbol, ts, c, h, l, v FROM nen_phut WHERE ngay=? ORDER BY ts", (ngay,),
                ["symbol", "ts", "c", "h", "l", "v"], thu_muc)


def phut_cuoi(symbol: str, ngay: str, thu_muc: Path | None = None) -> str | None:
    """Giờ ('HH:MM') của nến 1 phút cuối cùng đã có của mã trong ngày, hoặc None."""
    d = _doc("SELECT MAX(ts) m FROM nen_phut WHERE symbol=? AND ngay=?", (symbol, ngay), ["m"], thu_muc)
    return str(d.iloc[0, 0])[11:16] if len(d) and d.iloc[0, 0] else None


def do_rong_phut(ngay: str, thu_muc: Path | None = None, ma: list | None = None,
                 toi_thieu: int = 100) -> pd.DataFrame:
    """Độ rộng theo từng phút, dựng từ nến 1 phút SSI của toàn HOSE (hoặc chỉ các mã `ma`, vd rổ VN30):
    ts ('YYYY-MM-DD HH:MM'), adv, dec, dung, tran, san. Mỗi mã lấy giá khớp gần nhất tính đến phút đó so với tham chiếu
    (masterdata; thiếu thì giá đóng phiên trước) và trần/sàn. Mã chưa khớp tính là đứng giá. Trống khi chưa có nến
    phút của ít nhất `toi_thieu` mã."""
    rong = pd.DataFrame(columns=["ts", "adv", "dec", "dung", "tran", "san"])
    n = nen_phut_ngay(ngay, thu_muc)
    n = n[n["symbol"].isin(set(ma)) if ma is not None else n["symbol"].map(la_co_phieu)] if len(n) else n
    if not len(n) or n["symbol"].nunique() < toi_thieu:
        return rong
    ts = tran_san_ngay(ngay, thu_muc) if co_lich_su(thu_muc) else pd.DataFrame(columns=["tran", "san", "tham_chieu"])
    ref = ts["tham_chieu"].dropna()
    truoc = ngay_ma(tu=(date.fromisoformat(ngay) - timedelta(days=14)).isoformat(),
                    den=(date.fromisoformat(ngay) - timedelta(days=1)).isoformat(), thu_muc=thu_muc)
    if len(truoc):
        ref = ref.combine_first(truoc.groupby("symbol")["dong"].last())
    gia = n.pivot_table(index="ts", columns="symbol", values="c", aggfunc="last").sort_index().ffill()
    gia = gia[[c for c in gia.columns if c in ref.index]]
    if gia.shape[1] < toi_thieu:
        return rong
    r = ref[gia.columns].astype(float)
    tr = pd.to_numeric(ts["tran"].reindex(gia.columns), errors="coerce")
    sa = pd.to_numeric(ts["san"].reindex(gia.columns), errors="coerce")
    adv, dec = gia.gt(r).sum(axis=1).values, gia.lt(r).sum(axis=1).values
    return pd.DataFrame({"ts": gia.index, "adv": adv, "dec": dec, "dung": gia.shape[1] - adv - dec,
                         "tran": gia.ge(tr).sum(axis=1).values, "san": gia.le(sa).sum(axis=1).values})


def ngay_phut_toan_san(toi_thieu: int = 100, thu_muc: Path | None = None) -> list[str]:
    """Các ngày có nến 1 phút của ít nhất `toi_thieu` mã (đủ để phát lại toàn sàn)."""
    d = _doc("SELECT ngay, COUNT(DISTINCT symbol) n FROM nen_phut GROUP BY ngay", (), ["ngay", "n"], thu_muc)
    return sorted(d.loc[d["n"] >= toi_thieu, "ngay"].tolist()) if len(d) else []


def nen_ngay(symbol: str, so_ngay: int | None = None, den: str | None = None, thu_muc: Path | None = None) -> pd.DataFrame:
    cond, p = ["symbol=?"], [symbol]
    if den:
        cond.append("ngay<=?")
        p.append(den)
    lim = f" LIMIT {int(so_ngay)}" if so_ngay else ""
    d = _doc(f"SELECT ngay, o, h, l, c, v FROM nen_ngay WHERE {' AND '.join(cond)} ORDER BY ngay DESC{lim}", p,
             COT["nen_ngay"][1:], thu_muc)
    if not len(d):      # mã ngoài rổ tải nến ngày: dựng từ tổng hợp ngày từng mã (toàn HOSE, cùng nguồn SSI)
        d = _doc(f"SELECT ngay, COALESCE(mo, dong) o, COALESCE(cao, dong) h, COALESCE(thap, dong) l, dong c, kl_khop v "
                 f"FROM ngay_ma WHERE {' AND '.join(cond)} AND dong>0 "
                 f"ORDER BY ngay DESC{lim}", p, COT["nen_ngay"][1:], thu_muc)
    return d.iloc[::-1].reset_index(drop=True)


def ngay_ma(symbol: str | None = None, tu: str | None = None, den: str | None = None,
            thu_muc: Path | None = None) -> pd.DataFrame:
    cond, p = ["1=1"], []
    if symbol:
        cond.append("symbol=?")
        p.append(symbol)
    if tu:
        cond.append("ngay>=?")
        p.append(tu)
    if den:
        cond.append("ngay<=?")
        p.append(den)
    return _doc(f"SELECT * FROM ngay_ma WHERE {' AND '.join(cond)} ORDER BY ngay, symbol", p, COT["ngay_ma"], thu_muc)


def ngay_chi_so(chi_so: str, tu: str | None = None, den: str | None = None, thu_muc: Path | None = None) -> pd.DataFrame:
    cond, p = ["chi_so=?"], [chi_so]
    if tu:
        cond.append("ngay>=?")
        p.append(tu)
    if den:
        cond.append("ngay<=?")
        p.append(den)
    d = _doc(f"SELECT * FROM ngay_chi_so WHERE {' AND '.join(cond)} ORDER BY ngay", p, COT["ngay_chi_so"], thu_muc)
    if chi_so == "VNINDEX" and len(d):
        # SSI indexSummary trả khối ngoại = 0 cho VNINDEX: cộng từ tổng hợp từng mã HOSE (securitiesSummary) cùng ngày
        nn = _doc("SELECT ngay, SUM(nn_kl_mua) a, SUM(nn_gt_mua) b, SUM(nn_kl_ban) c, SUM(nn_gt_ban) e FROM ngay_ma "
                  f"WHERE ngay BETWEEN ? AND ? GROUP BY ngay", (d["ngay"].min(), d["ngay"].max()),
                  ["ngay", "a", "b", "c", "e"], thu_muc).set_index("ngay")
        thieu = d["ngay"].isin(nn.index) & (d["nn_gt_mua"].fillna(0) == 0) & (d["nn_gt_ban"].fillna(0) == 0)
        for cot, k in (("nn_kl_mua", "a"), ("nn_gt_mua", "b"), ("nn_kl_ban", "c"), ("nn_gt_ban", "e")):
            # cột có thể là số nguyên (cả ngày toàn 0): đổi sang float trước khi gán số thực, pandas mới báo lỗi
            d[cot] = pd.to_numeric(d[cot], errors="coerce").astype(float)
            d.loc[thieu, cot] = pd.to_numeric(d.loc[thieu, "ngay"].map(nn[k]), errors="coerce").values
    return d


def tran_san(symbol: str, ngay: str, thu_muc: Path | None = None) -> dict | None:
    d = _doc("SELECT * FROM tran_san WHERE symbol=? AND ngay=?", (symbol, ngay), COT["tran_san"], thu_muc)
    return d.iloc[0].to_dict() if len(d) else None


def tran_san_ngay(ngay: str, thu_muc: Path | None = None) -> pd.DataFrame:
    """Trần/sàn/tham chiếu mọi mã của một ngày (masterdata SSI), chỉ mục = mã."""
    return _doc("SELECT * FROM tran_san WHERE ngay=?", (ngay,), COT["tran_san"], thu_muc).set_index("symbol")


def su_kien(symbol: str | None = None, tu: str | None = None, thu_muc: Path | None = None) -> pd.DataFrame:
    cond, p = ["1=1"], []
    if symbol:
        cond.append("symbol=?")
        p.append(symbol)
    if tu:
        cond.append("ngay_gdkhq>=?")
        p.append(tu)
    return _doc(f"SELECT * FROM su_kien WHERE {' AND '.join(cond)} ORDER BY ngay_gdkhq DESC", p, COT["su_kien"], thu_muc)


def dm_ma(thu_muc: Path | None = None) -> pd.DataFrame:
    return _doc("SELECT * FROM dm_ma ORDER BY symbol", cot=COT["dm_ma"], thu_muc=thu_muc)


def ma_co_nen_phut(thu_muc: Path | None = None) -> list[str]:
    d = _doc("SELECT khoa FROM tai_ve WHERE bang='nen_phut' ORDER BY khoa", cot=["khoa"], thu_muc=thu_muc)
    return d["khoa"].tolist()


def cac_ngay_phut(symbol: str, thu_muc: Path | None = None) -> list[str]:
    d = _doc("SELECT DISTINCT ngay FROM nen_phut WHERE symbol=? ORDER BY ngay", (symbol,), ["ngay"], thu_muc)
    return d["ngay"].tolist()


def do_phu(thu_muc: Path | None = None) -> pd.DataFrame:
    """Bảng độ phủ: mỗi loại dữ liệu đã tải bao nhiêu khóa, từ ngày nào đến ngày nào, lần cập nhật cuối."""
    return _doc("""SELECT bang, COUNT(*) so_khoa, MIN(tu_ngay) tu_ngay, MAX(den_ngay) den_ngay, MAX(luc) cap_nhat,
                   SUM(so_dong) so_dong FROM tai_ve GROUP BY bang ORDER BY bang""",
                cot=["bang", "so_khoa", "tu_ngay", "den_ngay", "cap_nhat", "so_dong"], thu_muc=thu_muc)


# ---------------------------------------------------------------- dùng SSI khi NEO không có ngày đó
VN30_MIN = 20       # rổ VN30 thật có 30 mã: ít hơn 20 hoặc hơn 40 là danh sách hỏng (rỗng, thiếu, lẫn cả sàn)


def ro_hop_le(ds) -> bool:
    return VN30_MIN <= len(ds) <= 40


def vn30(thu_muc: Path | None = None) -> list[str]:
    """Rổ VN30 do SSI trả (securitiesByBoard index=VN30). SSI chưa trả được thì lấy rổ mà bộ ghi trực tiếp đã ghi
    trong file ngày gần nhất, để "VN30" không thành cả sàn HOSE. Danh sách rỗng hoặc trên 40 mã (lẫn cả sàn) coi như chưa có."""
    import json
    d = _doc("SELECT value FROM meta WHERE key='vn30'", cot=["value"], thu_muc=thu_muc)
    ds = json.loads(d.iloc[0, 0]) if len(d) else []
    if ro_hop_le(ds):
        return ds
    goc = thu_muc or CH.data_dir()
    tep = sorted(goc.glob("????-??-??.sqlite"), reverse=True)[:10] if goc.exists() else []
    return list(_vn30_tu_file(tuple((str(p), p.stat().st_mtime) for p in tep)))


def co_ro_vn30(thu_muc: Path | None = None) -> bool:
    import json
    d = _doc("SELECT value FROM meta WHERE key='vn30'", cot=["value"], thu_muc=thu_muc)
    return bool(len(d)) and ro_hop_le(json.loads(d.iloc[0, 0] or "[]"))


@lru_cache(maxsize=8)
def _vn30_tu_file(tep: tuple) -> tuple:
    # chỉ nguồn bộ ghi trực tiếp đánh dấu VN30 (ws = NEO, ssi_vn30 = SSI); rest_vn30 có ở cả file dựng từ nến
    for p, _ in tep:
        try:
            c = sqlite3.connect(f"file:{Path(p).as_posix()}?mode=ro", uri=True)    # as_posix: đường dẫn Windows có \\
            try:
                ds = sorted(r[0] for r in c.execute("SELECT DISTINCT symbol FROM quote WHERE src IN ('ws','ssi_vn30')"))
            finally:
                c.close()
        except sqlite3.Error:
            continue
        if ro_hop_le(ds):
            return tuple(ds)
    return ()


def nn_du(ngay: str, thu_muc: Path | None = None) -> bool:
    """Tổng hợp ngày SSI của `ngay` đã về ĐỦ mã: số mã ≥ 90% số mã của phiên trước (≥ 100 mã) và có khối ngoại.
    SSI để TRỐNG khối ngoại (cả room) ở mã nhà đầu tư nước ngoài không giao dịch trong ngày (13/11/2026: 142/369 mã;
    không mã nào có mua = bán = 0), nên trống là "không giao dịch", không phải "chưa có"; chỉ đòi ≥ 30% mã có số."""
    d = _doc("SELECT COUNT(*) n, SUM(nn_kl_mua IS NOT NULL) c FROM ngay_ma WHERE ngay=?", (ngay,), ["n", "c"],
             thu_muc)
    n, c = (int(d.iloc[0, 0] or 0), int(d.iloc[0, 1] or 0)) if len(d) else (0, 0)
    t = _doc("SELECT COUNT(*) n FROM ngay_ma WHERE ngay=(SELECT MAX(ngay) FROM ngay_ma WHERE ngay<?)", (ngay,), ["n"],
             thu_muc)
    truoc = int(t.iloc[0, 0] or 0) if len(t) else 0
    return n >= 100 and n >= 0.9 * truoc and c >= 0.3 * n


def tong_ngay_ma(ngay: str, thu_muc: Path | None = None) -> dict | None:
    """Khối ngoại và thỏa thuận TOÀN SÀN của một ngày, cộng từ tổng hợp từng mã (securitiesSummary). None khi ngày đó
    chưa về đủ mã (cộng dở sẽ ra số sai). Mã trống khối ngoại tính 0 (xem nn_du)."""
    if not nn_du(ngay, thu_muc):
        return None
    cot = ["nn_kl_mua", "nn_gt_mua", "nn_kl_ban", "nn_gt_ban", "gt_tt"]
    d = _doc(f"SELECT {', '.join(f'SUM({c}) {c}' for c in cot)} FROM ngay_ma WHERE ngay=?", (ngay,), cot, thu_muc)
    return {c: float(d.iloc[0][c] or 0) for c in cot} if len(d) else None


def co_chi_so_ngay(ngay: str, thu_muc: Path | None = None, can_tu_doanh: bool = False) -> bool:
    """indexSummary VNINDEX của ngày đã về (độ rộng, tự doanh, thỏa thuận do sàn tính). `can_tu_doanh`: đòi thêm số tự
    doanh khác 0 (SSI có ngày trả dòng chỉ số trước, tự doanh = 0, rồi mới bổ sung; 10/11/2026 = 0 đến hôm sau)."""
    d = _doc("SELECT COALESCE(td_gt_mua, 0) + COALESCE(td_gt_ban, 0) td FROM ngay_chi_so WHERE chi_so='VNINDEX' AND ngay=?",
             (ngay,), ["td"], thu_muc)
    return len(d) > 0 and (not can_tu_doanh or float(d.iloc[0, 0] or 0) > 0)


def ngay_moi_nhat(thu_muc: Path | None = None) -> date | None:
    """Phiên mới nhất có tổng hợp ngày SSI."""
    d = _doc("SELECT MAX(ngay) n FROM ngay_ma", cot=["n"], thu_muc=thu_muc)
    return date.fromisoformat(d.iloc[0, 0]) if len(d) and d.iloc[0, 0] else None


def bang_ngay(ngay: str, thu_muc: Path | None = None) -> pd.DataFrame:
    """Bảng giá cuối ngày toàn HOSE từ SSI: tổng hợp ngày + trần/sàn/tham chiếu + tên, ngành."""
    return _doc("""SELECT m.*, t.tran, t.san, COALESCE(t.tham_chieu, m.dong - m.thay_doi) tc, d.ten, d.nganh
                   FROM ngay_ma m LEFT JOIN tran_san t ON t.symbol=m.symbol AND t.ngay=m.ngay
                   LEFT JOIN dm_ma d ON d.symbol=m.symbol WHERE m.ngay=? ORDER BY m.symbol""", (ngay,),
                thu_muc=thu_muc)


def do_rong_ro_ngay(ngay: str, ro: list, thu_muc: Path | None = None) -> dict | None:
    """Độ rộng cuối ngày của một rổ, tự đếm từ giá đóng cửa và trần/sàn của từng mã trong rổ."""
    b = bang_ngay(ngay, thu_muc)
    b = b[b["symbol"].isin(ro) & b["dong"].notna() & b["tc"].notna()]
    if len(b) < VN30_MIN:
        return None
    d = b["dong"] - b["tc"]
    return {"so_tang": int((d > 0).sum()), "so_giam": int((d < 0).sum()), "so_dung": int((d == 0).sum()),
            "so_tran": int((b["dong"] >= b["tran"]).sum()), "so_san": int((b["dong"] <= b["san"]).sum())}


def chi_so_trong_ngay(ma: str, ngay: str, thu_muc: Path | None = None) -> pd.DataFrame:
    """Chỉ số trong ngày theo phút, cùng dạng bảng `idx` của file ngày NEO (để dùng lại biểu đồ chỉ số)."""
    n = nen_phut(ma, ngay, ngay, thu_muc)
    cs = ngay_chi_so(ma, ngay, ngay, thu_muc)
    if not len(n):
        return pd.DataFrame()
    t = pd.to_datetime(n["ts"]).dt.tz_localize(CH.VN_TZ)
    tc = (cs["gia_tri"].iloc[0] - cs["thay_doi"].iloc[0]) if len(cs) else n["o"].iloc[0]
    ms = (t - pd.Timestamp(0, tz="UTC")) // pd.Timedelta(milliseconds=1)
    out = pd.DataFrame({"ts_ms": ms, "value": n["c"], "change": n["c"] - tc,
                        "total_vol": n["v"].cumsum()})
    if len(cs):
        r = cs.iloc[0].copy()
        tong = sum(int(r[k] or 0) for k in ("so_tang", "so_giam", "so_dung"))
        if ma == "VN30" and not 0 < tong <= 40:     # SSI trả 0 (hoặc số toàn sàn) cho rổ VN30: tự đếm trong rổ
            for k, v in (do_rong_ro_ngay(ngay, vn30(thu_muc), thu_muc) or {}).items():
                r[k] = v
        out.loc[out.index[-1], ["pct_change", "total_val", "advances", "declines", "no_change", "ceiling_count",
                                "floor_count"]] = [r["thay_doi_pct"], r["gt_khop"], r["so_tang"], r["so_giam"],
                                                   r["so_dung"], r["so_tran"], r["so_san"]]
        out.loc[out.index[-1], "total_vol"] = r["kl_khop"] or out["total_vol"].iloc[-1]
    return out
