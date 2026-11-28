"""
Đọc file dữ liệu ngày (data/YYYY-MM-DD.sqlite) ở chế độ CHỈ ĐỌC.

Bộ thu thập (tiến trình khác) có thể đang ghi file hôm nay; mở với mode=ro + WAL nên không khóa nhau.
Mọi hàm trả pandas.DataFrame với cột thời gian ts_ms (mili-giây, UTC epoch) và giờ Việt Nam.
"""

import re
import sqlite3
from datetime import date
from pathlib import Path

import pandas as pd

from trading_simulator.data.collector import cau_hinh as CH

NGUON_UU_TIEN = ("ws", "ssi_vn30", "rest_vn30", "ssi_hose", "rest_hose")   # dày -> thưa; 'eod' chỉ cho cuối ngày
NGUON_VN30 = ("ws", "ssi_vn30", "rest_vn30")
_IN = ",".join(f"'{x}'" for x in NGUON_UU_TIEN)
_TEN_FILE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.sqlite$")

COT_QUOTE = ["ts_ms", "src", "symbol", "bid_price1", "bid_text1", "bid_vol1", "bid_price2", "bid_vol2",
             "bid_price3", "bid_vol3", "ask_price1", "ask_text1", "ask_vol1", "ask_price2", "ask_vol2",
             "ask_price3", "ask_vol3", "last_price", "last_vol", "total_vol", "total_val", "open_price",
             "high_price", "low_price", "avg_price", "avg_check", "f_net_val"]


def danh_sach_ngay(thu_muc: Path | None = None) -> list[date]:
    d = thu_muc or CH.data_dir()
    if not d.exists():
        return []
    out = []
    for p in d.iterdir():
        m = _TEN_FILE.match(p.name)
        # ngày nghỉ lễ thêm muộn (bộ ghi đã chạy sáng hôm đó, tệp rỗng) không phải phiên giao dịch
        if m and CH.la_ngay_giao_dich(date.fromisoformat(m.group(1))):
            out.append(date.fromisoformat(m.group(1)))
    return sorted(out)


def duong_dan_ngay(ngay: date, thu_muc: Path | None = None) -> Path:
    """File NEO của ngày; nếu không có thì file phiên dựng từ nến phút SSI (ssi_phien/, xem phien_ssi.py)."""
    p = (thu_muc or CH.data_dir()) / f"{ngay.isoformat()}.sqlite"
    if not p.exists():
        ssi = p.parent / "ssi_phien" / p.name
        if ssi.exists():
            return ssi
    return p


_THIEU: dict = {}


def thieu_dau_phien(ngay: date, thu_muc: Path | None = None) -> bool:
    """File của bộ ghi có nhưng bắt đầu muộn (bộ ghi bật sau 09:20, ví dụ chỉ chạy buổi chiều)."""
    p = (thu_muc or CH.data_dir()) / f"{ngay.isoformat()}.sqlite"
    if not p.exists():
        return False
    k = (str(p), p.stat().st_mtime)
    if k not in _THIEU:
        from datetime import datetime, time
        c = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)
        try:
            # theo rowid (thứ tự ghi), dừng ở dòng đầu tiên: MIN(ts_ms) phải quét cả bảng (vài trăm MB mỗi file)
            r = c.execute("SELECT ts_ms FROM quote WHERE last_price > 0 ORDER BY rowid LIMIT 1").fetchone()
            dau = r[0] if r else None
        except sqlite3.Error:
            dau = None
        finally:
            c.close()
        moc = datetime.combine(ngay, time(9, 20), CH.VN_TZ).timestamp() * 1000
        _THIEU[k] = dau is None or dau > moc
    return _THIEU[k]


def dung_ssi_thay(ngay: date, thu_muc: Path | None = None) -> bool:
    """Phát lại phiên đã qua mà file bộ ghi thiếu đầu phiên: dùng phiên dựng từ nến 1 phút SSI (đủ cả ngày) nếu có.
    Hôm nay chỉ khi phiên đã đóng cửa (sau 15:05)."""
    from datetime import datetime, time
    now = datetime.now(CH.VN_TZ)
    xong = ngay < now.date() or (ngay == now.date() and now.time() >= time(15, 5))
    return xong and thieu_dau_phien(ngay, thu_muc)


def mo(ngay: date, thu_muc: Path | None = None, phat_lai: bool = False) -> sqlite3.Connection:
    """`phat_lai`: ngày đã qua mà file bộ ghi thiếu đầu phiên thì mở phiên dựng từ SSI (nếu đã dựng)."""
    p = duong_dan_ngay(ngay, thu_muc)
    if phat_lai and dung_ssi_thay(ngay, thu_muc):
        s = p.parent / "ssi_phien" / p.name
        p = s if s.exists() else p
    if not p.exists():
        raise FileNotFoundError(p)
    conn = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True, check_same_thread=False)
    conn.execute("PRAGMA query_only=1")
    return conn


def _df(conn: sqlite3.Connection, sql: str, params=()) -> pd.DataFrame:
    return pd.read_sql_query(sql, conn, params=params)


def meta(conn) -> dict:
    try:
        return dict(conn.execute("SELECT key, value FROM meta").fetchall())
    except sqlite3.Error:
        return {}


def nguon_cua_ma(conn) -> dict[str, str]:
    """Mỗi mã chọn MỘT nguồn dày nhất có dữ liệu (theo thứ tự NGUON_UU_TIEN)."""
    rows = conn.execute(f"SELECT symbol, src, COUNT(*) FROM quote WHERE src IN ({_IN}) GROUP BY symbol, src",
                        ).fetchall()
    best: dict[str, str] = {}
    for sym, src, _n in rows:
        if sym not in best or NGUON_UU_TIEN.index(src) < NGUON_UU_TIEN.index(best[sym]):
            best[sym] = src
    return best


def doc_quote(conn, symbol: str | None = None, den_ms: int | None = None, tu_ms: int | None = None,
              nguon: dict[str, str] | None = None, cot: list[str] | None = None) -> pd.DataFrame:
    """Ảnh chụp sổ lệnh theo nguồn tốt nhất của từng mã, sắp theo (symbol, ts_ms). `cot`: chỉ đọc các cột này (luôn
    kèm symbol, src, ts_ms) để đỡ tốn bộ nhớ khi đọc cả sàn."""
    cot = list(dict.fromkeys(["symbol", "src", "ts_ms", *cot])) if cot else COT_QUOTE
    nguon = nguon or nguon_cua_ma(conn)
    cond, params = [], []
    if symbol:
        src = nguon.get(symbol)
        if not src:
            return pd.DataFrame(columns=cot)
        cond.append("symbol=? AND src=?")
        params += [symbol, src]
    else:
        cond.append(f"src IN ({','.join('?' * len(NGUON_UU_TIEN))})")
        params += list(NGUON_UU_TIEN)
    if den_ms is not None:
        cond.append("ts_ms<=?")
        params.append(int(den_ms))
    if tu_ms is not None:
        cond.append("ts_ms>=?")
        params.append(int(tu_ms))
    df = _df(conn, f"SELECT {','.join(cot)} FROM quote WHERE {' AND '.join(cond)} ORDER BY symbol, ts_ms",
             params)
    if not symbol and len(df):
        best = pd.Series(nguon)
        df = df[df["src"].values == best.reindex(df["symbol"]).values]
    return df.reset_index(drop=True)


def doc_eod(conn) -> pd.DataFrame:
    return _df(conn, f"SELECT {','.join(COT_QUOTE)} FROM quote WHERE src='eod' ORDER BY symbol, ts_ms")


def doc_static(conn) -> pd.DataFrame:
    """Thông tin tĩnh mới nhất của mỗi mã (tham chiếu, trần, sàn, tên...). Lấy giá trị KHÁC RỖNG mới nhất của từng cột:
    tin WebSocket từng phần (vd. chỉ có trần/sàn, không có tên) không được xóa tên công ty đã có."""
    d = _df(conn, """
        SELECT s.* FROM static s JOIN (SELECT symbol, MAX(id) mid FROM static GROUP BY symbol) t
        ON s.id = t.mid ORDER BY s.symbol""")
    for c in ("stock_name", "listed_share", "foreign_room"):      # file cũ: dòng mới nhất có thể thiếu các trường này
        if len(d) and d[c].isna().any():
            v = dict(conn.execute(f"SELECT symbol, {c} FROM static s JOIN (SELECT MAX(id) mid FROM static WHERE {c} IS "
                                  f"NOT NULL GROUP BY symbol) t ON s.id = t.mid").fetchall())
            d[c] = d[c].where(d[c].notna(), d["symbol"].map(v))
    return d


def doc_idx(conn, ma: str | None = None, den_ms: int | None = None) -> pd.DataFrame:
    cond, p = ["1=1"], []
    if ma:
        cond.append("index_code=?")
        p.append(ma)
    if den_ms is not None:
        cond.append("ts_ms<=?")
        p.append(int(den_ms))
    d = _df(conn, f"SELECT * FROM idx WHERE {' AND '.join(cond)} ORDER BY ts_ms", p)
    if len(d) and "src" in d:
        # Điểm ước tính (ssi_uoc) ghi trong giờ nghỉ trưa: chỉ số không đổi khi sàn nghỉ, mà bản cũ của bộ ghi SSI lại
        # ước tính ra đúng tham chiếu (mã chưa có giá bị coi như đứng giá) -> đường rơi về tham chiếu, tô đỏ. Bỏ đi.
        # giờ trong ngày theo giờ VN (UTC+7, không đổi giờ mùa hè), tính vector: vòng lặp datetime từng dòng chạy mỗi
        # lượt làm mới sàn mô phỏng và chiếm phần lớn thời gian đọc chỉ số
        gio = (pd.to_numeric(d["ts_ms"]) + 7 * 3_600_000) % 86_400_000
        trua = (gio >= 41_400_000) & (gio < 46_800_000)         # 11:30 – 13:00
        # cũng bỏ điểm giờ nghỉ đứng ĐÚNG tham chiếu (thay đổi 0) trong khi cuối phiên sáng chỉ số đã khác tham chiếu:
        # chỉ số không thể tự về tham chiếu khi không có lệnh khớp, đó là số rỗng/ước tính của nguồn
        sang = pd.to_numeric(d["change"], errors="coerce").where(gio < 41_400_000)
        lech = d.assign(s=sang).groupby("index_code")["s"].transform(lambda x: x.dropna().iloc[-1] if x.notna().any() else 0)
        ve_tc = trua & (pd.to_numeric(d["change"], errors="coerce").abs() < 0.005) & (lech.abs() >= 0.01)
        d = d[~((d["src"] == "ssi_uoc") & trua) & ~ve_tc].reset_index(drop=True)
    return d


def doc_trade(conn, symbol: str | None = None) -> pd.DataFrame:
    """Lệnh khớp từ luồng SSI (có nhãn chiều chủ động). File ngày cũ không có bảng này -> bảng rỗng."""
    cot = ["ts_ms", "symbol", "t", "price", "qty", "side", "total_vol"]
    try:
        if symbol:
            return _df(conn, f"SELECT {','.join(cot)} FROM trade WHERE symbol=? ORDER BY ts_ms", (symbol,))
        return _df(conn, f"SELECT {','.join(cot)} FROM trade ORDER BY symbol, ts_ms")
    except Exception:  # noqa: BLE001
        return pd.DataFrame(columns=cot)


def doc_trade_khung(conn, tu_ms: int, den_ms: int) -> pd.DataFrame:
    """Lệnh khớp mọi mã trong (tu_ms, den_ms] (cho Xu hướng). File cũ không có bảng trade -> bảng rỗng."""
    cot = ["ts_ms", "symbol", "price", "qty", "side"]
    try:
        return _df(conn, f"SELECT {','.join(cot)} FROM trade WHERE ts_ms>? AND ts_ms<=? ORDER BY ts_ms",
                   (int(tu_ms), int(den_ms)))
    except Exception:  # noqa: BLE001
        return pd.DataFrame(columns=cot)


def doc_event(conn) -> pd.DataFrame:
    return _df(conn, "SELECT * FROM event ORDER BY id")


def ts_moi_nhat(conn) -> int | None:
    # 200 dòng ghi sau cùng (theo id) thay vì MAX(ts_ms) quét cả bảng: hàm này chạy mỗi lần giao diện làm mới
    r = conn.execute(f"SELECT MAX(ts_ms) FROM (SELECT ts_ms FROM quote WHERE src IN ({_IN}) ORDER BY id DESC "
                     "LIMIT 200)").fetchone()
    return r[0] if r and r[0] is not None else None


def ma_vn30(conn) -> list[str]:
    """Mã VN30 = các mã có nguồn dày (ws / ssi_vn30 / rest_vn30) trong ngày."""
    rows = conn.execute(f"SELECT DISTINCT symbol FROM quote WHERE src IN ({','.join(repr(x) for x in NGUON_VN30)})"
                        ).fetchall()
    return sorted(r[0] for r in rows)


def nguon_file(ngay: date, thu_muc: Path | None = None) -> str:
    """'SSI' nếu file ngày do bộ ghi trực tiếp SSI ghi (khi máy không có NEO), ngược lại 'NEO'."""
    try:
        c = mo(ngay, thu_muc)
        try:
            r = c.execute("SELECT 1 FROM event WHERE kind='start' AND detail LIKE 'nguon=SSI%' LIMIT 1").fetchone()
        finally:
            c.close()
        return "SSI" if r else "NEO"
    except (OSError, sqlite3.Error):
        return "NEO"


def la_gia_lap(conn) -> bool:
    return meta(conn).get("gia_lap") == "1"


def la_uoc_tinh(conn) -> bool:
    """File phiên dựng từ nến 1 phút SSI: giá/khối lượng thật, sổ lệnh ước tính."""
    return meta(conn).get("nguon") == "ssi_phut"
