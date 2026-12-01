"""
Điều phối bộ thu thập dữ liệu thị trường cho Trading Simulator (tùy chọn, chạy độc lập với backend và frontend).

Phạm vi: chỉ HOSE, tập trung VN30; chỉ gọi API dữ liệu thị trường (không có đường dẫn đặt lệnh nào).
Dữ liệu thu được KHÔNG đi thẳng vào Matching Engine: bộ thu thập chỉ ghi vào thư mục làm việc, sau khi ghi xong và
kiểm tra chất lượng đạt thì bản sao mới được công bố vào kho Historical, nơi Historical Replay đọc như các ngày demo.

Một nhà cung cấp tại một thời điểm (DATA_PROVIDER = DISABLED | SSI | NEO, mặc định DISABLED):
- Chỉ xác thực và kết nối nhà cung cấp đã chọn. Không chạy SSI và NEO song song, không tự chuyển nguồn khi lỗi.
- Khóa tiến trình dùng chung `data/collector/.collector.dang_chay` (nhịp tim) chặn hai bộ thu thập cùng lúc,
  kể cả khi khác nhà cung cấp. Đổi nhà cung cấp: `collect.py stop` (dừng, ghi nốt, đóng kết nối), sửa
  DATA_PROVIDER trong .env, rồi `collect.py start`.

Thư mục (đường dẫn tương đối theo thư mục gốc dự án):
- data/collector/<PROVIDER>/        đang ghi: file ngày YYYY-MM-DD.sqlite, ssi_lich_su.sqlite, reports/
- data/market_data/<PROVIDER>/      đã công bố (chỉ đọc): YYYY-MM-DD.sqlite, YYYY-MM-DD_supplement_ssi.sqlite,
                                    YYYY-MM-DD.manifest.json
Kho nghiệp vụ (data/trading_simulator.db) không bao giờ được mở ở đây.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import logging
import os
import sqlite3
import time as _time
from contextlib import closing, contextmanager
from datetime import date, datetime, time, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
DATA = ROOT / "data"
WORK_ROOT = DATA / "collector"
PUBLISHED_ROOT = DATA / "market_data"
PROVIDERS = ("SSI", "NEO")
LOCK_NAME = "collector"
LOCK_STALE_SECONDS = 120
HEARTBEAT_SECONDS = 20
STOP_FILE = WORK_ROOT / "STOP"
EOD_ATTEMPTS = 6
EOD_RETRY_SECONDS = 600
OHLCV_LOOKBACK_DAYS = 45            # đủ cho biểu đồ 1 tháng (khoảng 22 phiên) kèm biên
VN30_SOURCES = ("ssi_vn30", "rest_vn30")
INDEXES = ("VNINDEX", "VN30")
SESSION_STOP = time(15, 5)

log = logging.getLogger("collector.pipeline")


class Blocked(RuntimeError):
    """Không thể làm tiếp mà không có quyết định của người dùng (ví dụ thiếu khóa API, sai cấu hình)."""


# ---------------------------------------------------------------- cấu hình
def _load_env() -> None:
    try:
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env", encoding="utf-8")
    except ImportError:
        pass


def ssi_supplement_enabled() -> bool:
    """Có khóa SSI (chỉ đọc dữ liệu) trong .env: dùng SSI bổ sung Trade và OHLCV cho chế độ NEO.

    NEO là nhà cung cấp chính (Master, Quote, Index, Session) nhưng không có từng lệnh khớp (Trade) và nến ngày
    (OHLCV); SSI chỉ lấp hai nhóm đó. Tắt bằng SSI_STREAM=off (luồng Trade) hoặc để trống khóa SSI.
    """
    from trading_simulator.data.collector.ket_noi.ssi.config import load_ssi_settings

    try:
        return bool(load_ssi_settings().co_khoa)
    except Exception:  # noqa: BLE001 - cấu hình SSI lỗi: chạy NEO thuần, không chặn thu thập
        return False


def provider() -> str:
    _load_env()
    value = os.getenv("DATA_PROVIDER", "DISABLED").strip().upper() or "DISABLED"
    if value not in ("DISABLED", *PROVIDERS):
        raise Blocked("DATA_PROVIDER chỉ nhận DISABLED, SSI hoặc NEO.")
    return value


def work_dir(name: str) -> Path:
    return WORK_ROOT / name


def published_dir(name: str) -> Path:
    return PUBLISHED_ROOT / name


def _relative(path: Path) -> str:
    try:
        return path.resolve().relative_to(ROOT).as_posix()
    except ValueError:
        return path.name


def prepare_environment(name: str) -> None:
    """Trỏ thư mục dữ liệu/log của mã OrderTempo vào thư mục làm việc của nhà cung cấp (đường dẫn tương đối).

    Đặt trước khi gọi mã thu thập; python-dotenv không ghi đè biến đã có nên giá trị này được dùng."""
    os.environ["NEO_DATA_DIR"] = work_dir(name).relative_to(ROOT).as_posix()
    os.environ["NEO_LOG_DIR"] = "logs/collector"


def now_vn() -> datetime:
    from trading_simulator.data.collector.cau_hinh import VN_TZ
    return datetime.now(VN_TZ)


# ---------------------------------------------------------------- khóa tiến trình dùng chung
def lock_file() -> Path:
    from trading_simulator.data.collector.thu_thap import khoa as K
    return K.tep(WORK_ROOT, LOCK_NAME)


def lock_info() -> dict | None:
    from trading_simulator.data.collector.thu_thap import khoa as K
    if not K.dang_chay(WORK_ROOT, LOCK_NAME, LOCK_STALE_SECONDS):
        return None
    try:
        info = json.loads(lock_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        info = {}
    info["heartbeat_age_s"] = round(_time.time() - lock_file().stat().st_mtime, 1)
    return info


def acquire_lock(name: str, role: str) -> None:
    """Tạo khóa nguyên tử (O_EXCL). Khóa cũ (không còn nhịp tim) được thay; khóa còn sống thì từ chối."""
    from trading_simulator.data.collector.thu_thap import khoa as K
    path = lock_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps({"provider": name, "role": role, "pid": os.getpid(),
                       "started_at": now_vn().isoformat(timespec="seconds")})
    for _ in range(2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            if K.dang_chay(WORK_ROOT, LOCK_NAME, LOCK_STALE_SECONDS):
                info = lock_info() or {}
                raise Blocked(f"Đã có bộ thu thập đang chạy (nhà cung cấp {info.get('provider', '?')}, "
                              f"việc {info.get('role', '?')}). Không chạy song song; dùng collect.py stop trước.")
            path.unlink(missing_ok=True)       # khóa cũ của tiến trình đã chết
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(body)
        return
    raise Blocked("Không tạo được khóa bộ thu thập.")


def heartbeat() -> None:
    try:
        os.utime(lock_file())
    except OSError:
        pass


def release_lock() -> None:
    from trading_simulator.data.collector.thu_thap import khoa as K
    K.bo(WORK_ROOT, LOCK_NAME)


def request_stop() -> bool:
    if lock_info() is None:
        return False
    STOP_FILE.parent.mkdir(parents=True, exist_ok=True)
    STOP_FILE.write_text(now_vn().isoformat(timespec="seconds"), encoding="utf-8")
    return True


# ---------------------------------------------------------------- đọc file ngày (chỉ khi không có tiến trình ghi)
@contextmanager
def _connect_ro(path: Path):
    """Mở chỉ đọc và luôn đóng kết nối (Windows không cho đổi tên/xóa file còn mở)."""
    with closing(sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)) as db:
        yield db


def _date_forms(day: date) -> tuple[str, str, str]:
    return day.isoformat(), day.strftime("%d/%m/%Y"), day.strftime("%Y/%m/%d")


def vn30_basket(path: Path, day: date) -> tuple[list[str], list[str]]:
    """Rổ VN30 ghi trong file ngày (dòng static nguồn ssi_vn30/rest_vn30 có trading_date đúng ngày) và các nguồn."""
    with _connect_ro(path) as db:
        rows = db.execute(
            f"""SELECT DISTINCT symbol, src FROM static WHERE exchange_code='HOSE'
                AND src IN ({','.join('?' * len(VN30_SOURCES))}) AND trading_date IN (?,?,?)""",
            (*VN30_SOURCES, *_date_forms(day)),
        ).fetchall()
    return sorted({r[0] for r in rows if isinstance(r[0], str)}), sorted({r[1] for r in rows})


def check_day(path: Path, day: date) -> tuple[list[str], dict]:
    """Kiểm tra tương thích với Historical Replay. Trả (danh sách lỗi, thông tin). Không sửa file."""
    problems: list[str] = []
    info: dict = {}
    try:
        with _connect_ro(path) as db:
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            missing = {"meta", "quote", "static", "idx", "session"} - tables
            if missing:
                return [f"Thiếu bảng: {', '.join(sorted(missing))}"], info
            recorded = db.execute("SELECT value FROM meta WHERE key='trading_date'").fetchone()
            if recorded is None or str(recorded[0]) != day.isoformat():
                problems.append("meta.trading_date không khớp tên file")
            basket, sources = vn30_basket(path, day)
            info.update(vn30=basket, vn30_sources=sources)
            if len(basket) != 30:
                problems.append(f"Rổ VN30 trong ngày có {len(basket)} mã (cần đúng 30 mã có căn cứ từ API trong ngày)")
            if basket:
                slots = ",".join("?" * len(basket))
                banded = {r[0] for r in db.execute(
                    f"""SELECT DISTINCT symbol FROM static WHERE symbol IN ({slots}) AND ref_price IS NOT NULL
                        AND ceiling_price IS NOT NULL AND floor_price IS NOT NULL""", basket)}
                quoted = {r[0] for r in db.execute(
                    f"SELECT DISTINCT symbol FROM quote WHERE symbol IN ({slots})", basket)}
                if banded != set(basket):
                    problems.append(f"Thiếu tham chiếu/trần/sàn: {', '.join(sorted(set(basket) - banded))}")
                if quoted != set(basket):
                    problems.append(f"Thiếu bảng giá: {', '.join(sorted(set(basket) - quoted))}")
            indexes = {r[0] for r in db.execute("SELECT DISTINCT index_code FROM idx")}
            if not set(INDEXES) <= indexes:
                problems.append(f"Thiếu chỉ số: {', '.join(sorted(set(INDEXES) - indexes))}")
            if db.execute("SELECT 1 FROM session WHERE market_code='HOSE' LIMIT 1").fetchone() is None:
                problems.append("Thiếu trạng thái phiên HOSE")
            info["trades"] = ("trade" in tables
                              and db.execute("SELECT 1 FROM trade LIMIT 1").fetchone() is not None)
            info["counts"] = {t: db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                              for t in ("quote", "static", "idx", "session", "trade") if t in tables}
    except sqlite3.Error as exc:
        problems.append(f"Không đọc được file: {type(exc).__name__}")
    return problems, info


def published_names() -> set[str]:
    """Tên file ngày đã có trong kho Historical (demo + mọi nhà cung cấp)."""
    names: set[str] = set()
    for directory in (PUBLISHED_ROOT, *(published_dir(p) for p in PROVIDERS)):
        if directory.is_dir():
            names.update(p.name for p in directory.glob("*.sqlite"))
    return names


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _place(prepared: Path, destination: Path) -> None:
    """Đặt file đã chuẩn bị vào chỗ, không bao giờ ghi đè: link cứng (POSIX/NTFS) hoặc rename (Windows từ chối
    khi đích đã có)."""
    try:
        os.link(prepared, destination)
        prepared.unlink()
    except FileExistsError:
        prepared.unlink(missing_ok=True)
        raise
    except OSError:
        if destination.exists():
            prepared.unlink(missing_ok=True)
            raise FileExistsError(destination.name)
        os.rename(prepared, destination)
    try:
        os.chmod(destination, 0o444)       # file đã công bố là bất biến
    except OSError:
        pass


def _snapshot(source: Path, prepared: Path, provider_name: str) -> None:
    """Bản sao nhất quán (SQLite backup) ra một file, journal DELETE, kèm nguồn trong meta (INSERT OR IGNORE)."""
    prepared.unlink(missing_ok=True)
    with _connect_ro(source) as src, closing(sqlite3.connect(prepared)) as dst:
        src.backup(dst)
    with closing(sqlite3.connect(prepared)) as dst:
        dst.execute("PRAGMA journal_mode=DELETE")
        if dst.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='meta'").fetchone():
            dst.execute("INSERT OR IGNORE INTO meta VALUES ('source_provider', ?)", (provider_name,))
            dst.execute("INSERT OR IGNORE INTO meta VALUES ('published_at', ?)",
                        (now_vn().isoformat(timespec="seconds"),))
        dst.commit()


def publish(name: str, day: date) -> dict:
    """Kiểm tra chất lượng + tương thích rồi công bố file ngày của `name` vào data/market_data/<name>/.

    Không ghi đè: ngày đã có (demo hoặc nhà cung cấp khác) bị từ chối. Không đọc file khi bộ thu thập đang ghi:
    hàm này chỉ được gọi khi đang giữ khóa dùng chung."""
    from trading_simulator.data.collector.du_lieu.quality import write_report

    source = work_dir(name) / f"{day.isoformat()}.sqlite"
    destination_dir = published_dir(name)
    result: dict = {"provider": name, "trading_date": day.isoformat(), "published": False}
    if not source.is_file():
        result["reason"] = "Không có file thu thập của ngày này."
        return result
    if day > now_vn().date() or (day == now_vn().date() and now_vn().time() < SESSION_STOP):
        result["reason"] = "Phiên chưa kết thúc: không công bố dữ liệu đang thu thập."
        return result
    if source.name in published_names():
        result["reason"] = "Ngày này đã có trong kho Historical (demo hoặc nhà cung cấp khác); không ghi đè."
        return result

    report_path, metrics = write_report(source, work_dir(name) / "reports")
    problems, info = check_day(source, day)
    if not metrics.get("ok"):
        problems.insert(0, "Báo cáo chất lượng chưa đạt (xem " + _relative(report_path) + ")")
    result.update(quality=metrics, quality_report=_relative(report_path), **info)
    if problems:
        result["reason"] = "; ".join(problems)
        return result

    destination_dir.mkdir(parents=True, exist_ok=True)
    prepared = destination_dir / f"{source.name}.partial"
    _snapshot(source, prepared, name)
    sha = _sha256(prepared)
    try:
        _place(prepared, destination_dir / source.name)
    except FileExistsError:
        result["reason"] = "Ngày này vừa được công bố bởi tiến trình khác; không ghi đè."
        return result
    result.update(published=True, file=_relative(destination_dir / source.name), sha256=sha,
                  matching="QUOTE_AND_TRADE" if info.get("trades") else "QUOTE_ONLY",
                  units="Giá VND/cổ phiếu, khối lượng cổ phiếu theo chuẩn hóa của bộ thu thập (normalize.py); "
                        "chưa đối chiếu độc lập giữa SSI và NEO.",
                  vn30_evidence=f"{'/'.join(info.get('vn30_sources', []))} trong file ngày, trading_date={day}")
    supplement = None
    if name == "SSI" or ssi_supplement_enabled():
        supplement = build_ssi_supplement(day, info.get("vn30", []))
    result["supplement"] = supplement
    _write_manifest(destination_dir, day, result)
    return result


def _write_manifest(directory: Path, day: date, result: dict) -> None:
    path = directory / f"{day.isoformat()}.manifest.json"
    if path.exists():
        return
    prepared = path.with_name(path.name + ".partial")
    prepared.write_text(json.dumps({**result, "written_at": now_vn().isoformat(timespec="seconds")},
                                   ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    try:
        _place(prepared, path)
    except FileExistsError:
        pass


# ---------------------------------------------------------------- lịch sử SSI -> supplement
_SUMMARY_FIELDS = {        # cột ssi_lich_su.ngay_ma -> tên trường SSI securitiesSummary (chỉ trường ánh xạ 1-1)
    "mo": "open", "cao": "high", "thap": "low", "dong": "close", "tb": "average", "thay_doi": "priceChange",
    "thay_doi_pct": "priceChangePercentage", "kl_khop": "totalMatch", "gt_khop": "totalMatchValue",
    "nn_kl_mua": "totalForeignBuy", "nn_gt_mua": "totalForeignBuyValue", "nn_kl_ban": "totalForeignSell",
    "nn_gt_ban": "totalForeignSellValue", "room_con": "remainForeignRoom", "room_tong": "totalForeignRoom",
    "kl_tt": "totalDeal", "gt_tt": "totalDealValue",
}
_ADJUSTED_PRICES = {"mo", "cao", "thap", "dong", "tb"}   # SSI trả các giá này đã điều chỉnh theo quyền về sau


def _adjustment_factors(summary: list, bands: dict) -> dict:
    """Hệ số điều chỉnh quyền SSI áp lên giá lịch sử của từng mã-ngày, suy từ tham chiếu THỰC TẾ (bảng tran_san).

    SSI trả giá lịch sử đã điều chỉnh theo các sự kiện quyền xảy ra tới lúc tải: giá(d) = giá thực(d) x F(d).
    Tham chiếu thực của ngày d = đóng cửa thực phiên trước (đã tính sự kiện ngày d nếu có), nên
    F(d) = đóng cửa điều chỉnh phiên trước / tham chiếu thực(d). F chỉ đổi ở ngày GDKHQ, nên ngày thiếu số liệu
    lấy hệ số của ngày gần nhất phía sau (rồi phía trước). Không đủ căn cứ thì không điều chỉnh (hệ số None)."""
    close_at = list(_SUMMARY_FIELDS).index("dong") + 2
    by_symbol: dict[str, list] = {}
    for row in summary:
        by_symbol.setdefault(row[0], []).append(row)
    factors: dict = {}
    for symbol, rows in by_symbol.items():
        rows.sort(key=lambda row: row[1])
        known: dict[str, float] = {}
        for previous, row in zip(rows, rows[1:]):
            reference = (bands.get((symbol, row[1])) or (None,))[0]
            adjusted_close = previous[close_at]
            if reference and adjusted_close and reference > 0 and adjusted_close > 0:
                ratio = adjusted_close / reference
                known[row[1]] = 1.0 if abs(ratio - 1) < 0.0005 else ratio
        if not known:
            continue
        carried, days = None, [row[1] for row in rows]
        for ngay in reversed(days):
            carried = known.get(ngay, carried)
            if carried is not None:
                factors[(symbol, ngay)] = carried
        carried = None
        for ngay in days:
            if (symbol, ngay) in factors:
                carried = factors[(symbol, ngay)]
            elif carried is not None:
                factors[(symbol, ngay)] = carried
    return factors


def _unadjust(value, factor):
    """Giá thực = giá điều chỉnh / hệ số, làm tròn tới 10 VND (bước giá nhỏ nhất HOSE)."""
    if value is None or not factor or factor == 1.0:
        return value
    return round(value / factor / 10) * 10


_SUPPLEMENT_SCHEMA = """
CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE ohlcv (
    symbol TEXT NOT NULL, trading_date TEXT NOT NULL, timeframe TEXT NOT NULL CHECK(timeframe='1d'),
    received_at TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(symbol,trading_date,timeframe));
CREATE TABLE securities_summary (
    symbol TEXT NOT NULL, trading_date TEXT NOT NULL, received_at TEXT NOT NULL, payload TEXT NOT NULL,
    PRIMARY KEY(symbol,trading_date));
"""


def _text(value) -> str | None:
    """Số SSI (REAL trong kho lịch sử) -> chuỗi như payload SSI, không thêm chữ số nào."""
    if value is None:
        return None
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _ssi_day(iso: str) -> str:
    return iso.replace("-", "/")


def build_ssi_supplement(day: date, basket: list[str], *, overwrite: bool = False) -> dict:
    """Ghi YYYY-MM-DD_supplement_ssi.sqlite từ ssi_lich_su.sqlite (đã tải): nến ngày và tổng hợp ngày của rổ VN30
    trong `OHLCV_LOOKBACK_DAYS` ngày tới `day`, tham chiếu/trần/sàn từ bảng tran_san. Chỉ trường SSI trả về."""
    history = work_dir("SSI") / "ssi_lich_su.sqlite"
    destination = published_dir("SSI") / f"{day.isoformat()}_supplement_ssi.sqlite"
    if destination.exists() and not overwrite:
        return {"file": _relative(destination), "status": "ĐÃ CÓ (không ghi đè; thêm --overwrite để ghi lại)"}
    if not history.is_file() or not basket:
        return {"status": "BỎ QUA", "reason": "Chưa có lịch sử SSI hoặc rổ VN30."}
    start = (day - timedelta(days=OHLCV_LOOKBACK_DAYS)).isoformat()
    symbols = [*basket, *INDEXES]
    slots = ",".join("?" * len(symbols))
    basket_slots = ",".join("?" * len(basket))
    with _connect_ro(history) as db:
        loaded = {(r[0], r[1]): r[2] for r in db.execute("SELECT bang, khoa, luc FROM tai_ve")}
        bars = db.execute(f"""SELECT symbol, ngay, o, h, l, c, v FROM nen_ngay WHERE symbol IN ({slots})
                              AND ngay BETWEEN ? AND ? ORDER BY ngay, symbol""", (*symbols, start, day.isoformat()))
        bars = bars.fetchall()
        cols = ["symbol", "ngay", *_SUMMARY_FIELDS]
        # thêm vài tuần trước cửa sổ: cần đóng cửa phiên liền trước để tính hệ số điều chỉnh của ngày đầu
        early = (day - timedelta(days=OHLCV_LOOKBACK_DAYS + 20)).isoformat()
        summary = db.execute(f"""SELECT {','.join(cols)} FROM ngay_ma WHERE symbol IN ({basket_slots})
                                 AND ngay BETWEEN ? AND ? ORDER BY ngay, symbol""", (*basket, early, day.isoformat()))
        summary = summary.fetchall()
        bands = {(r[0], r[1]): r[2:] for r in db.execute(
            f"""SELECT symbol, ngay, tham_chieu, tran, san FROM tran_san WHERE symbol IN ({basket_slots})
                AND ngay BETWEEN ? AND ?""", (*basket, early, day.isoformat()))}
    factors = _adjustment_factors(summary, bands)
    summary = [row for row in summary if row[1] >= start]
    ohlcv_rows, summary_rows = [], []
    for symbol, ngay, o, h, low, c, v in bars:
        stamp = loaded.get(("nen_ngay", symbol))
        if not stamp:
            continue
        o, h, low, c = (_unadjust(x, factors.get((symbol, ngay))) for x in (o, h, low, c))
        body = {"symbol": symbol, "tradingDate": _ssi_day(ngay), "open": _text(o), "high": _text(h),
                "low": _text(low), "close": _text(c), "volume": _text(v)}
        ohlcv_rows.append((symbol, ngay, "1d", stamp, json.dumps({k: x for k, x in body.items() if x is not None},
                                                                  sort_keys=True)))
    # SSI dailyOhlc có thể không trả nến cổ phiếu (NO_DATA) trong khi securitiesSummary có đủ mở/cao/thấp/đóng/KL
    # khớp của phiên: dựng nến ngày từ đó cho mã-ngày chưa có nến, không thay nến dailyOhlc đã có.
    have = {(row[0], row[1]) for row in ohlcv_rows}
    position = {name: index for index, name in enumerate(_SUMMARY_FIELDS)}
    for row in summary:
        symbol, ngay, values = row[0], row[1], row[2:]
        stamp = loaded.get(("ngay_ma", symbol))
        o, h, low, c, v = (values[position[key]] for key in ("mo", "cao", "thap", "dong", "kl_khop"))
        if (symbol, ngay) in have or not stamp or not all(x and x > 0 for x in (o, h, low, c)) or v is None:
            continue
        o, h, low, c = (_unadjust(x, factors.get((symbol, ngay))) for x in (o, h, low, c))
        body = {"symbol": symbol, "tradingDate": _ssi_day(ngay), "open": _text(o), "high": _text(h),
                "low": _text(low), "close": _text(c), "volume": _text(v), "derivedFrom": "securitiesSummary"}
        ohlcv_rows.append((symbol, ngay, "1d", stamp, json.dumps(body, sort_keys=True)))
    for row in summary:
        symbol, ngay, values = row[0], row[1], row[2:]
        stamp = loaded.get(("ngay_ma", symbol))
        if not stamp:
            continue
        body = {"symbol": symbol, "tradingDate": _ssi_day(ngay)}
        factor = factors.get((symbol, ngay))
        body.update({wire: _text(_unadjust(x, factor) if name in _ADJUSTED_PRICES else x)
                     for (name, wire), x in zip(_SUMMARY_FIELDS.items(), values) if x is not None})
        ref, ceiling, floor = bands.get((symbol, ngay), (None, None, None))
        body.update({k: _text(x) for k, x in (("refPrice", ref), ("ceiling", ceiling), ("floor", floor))
                     if x is not None})
        summary_rows.append((symbol, ngay, stamp, json.dumps(body, sort_keys=True)))
    if not ohlcv_rows and not summary_rows:
        return {"status": "BỎ QUA", "reason": "Lịch sử SSI chưa có nến ngày/tổng hợp cho rổ VN30 của ngày này."}
    destination.parent.mkdir(parents=True, exist_ok=True)
    prepared = destination.with_name(destination.name + ".partial")
    prepared.unlink(missing_ok=True)
    with closing(sqlite3.connect(prepared)) as out:
        out.executescript(_SUPPLEMENT_SCHEMA)
        out.executemany("INSERT INTO metadata VALUES (?,?)", [
            ("source", "SSI FastConnect Data (securitiesSummary, dailyOhlc, dailyStockPrice) qua ssi_lich_su.sqlite"),
            ("trading_date", day.isoformat()), ("written_at", now_vn().isoformat(timespec="seconds")),
            ("note", "received_at = lúc tải lịch sử (sau phiên); chỉ hiển thị, không dùng làm tham chiếu khớp lệnh."),
        ])
        out.executemany("INSERT OR IGNORE INTO ohlcv VALUES (?,?,?,?,?)", ohlcv_rows)
        out.executemany("INSERT OR IGNORE INTO securities_summary VALUES (?,?,?,?)", summary_rows)
        out.commit()
    if overwrite:
        prepared.replace(destination)  # file bổ sung chỉ để hiển thị biểu đồ, ghi lại an toàn
    else:
        try:
            _place(prepared, destination)
        except FileExistsError:
            return {"file": _relative(destination), "status": "ĐÃ CÓ (không ghi đè)"}
    return {"file": _relative(destination), "status": "ĐÃ GHI", "ohlcv": len(ohlcv_rows),
            "stocks_with_bars": len({row[0] for row in ohlcv_rows} - set(INDEXES)),
            "securities_summary": len(summary_rows)}


def history_supplements(only: date | None = None, *, overwrite: bool = False) -> dict:
    """Ghi file bổ sung nến ngày (biểu đồ 1 tháng) cho MỌI ngày mô phỏng có trong kho Historical:
    các ngày demo (data/market_data), ngày đã công bố của SSI và của NEO. Rổ VN30 lấy từ chính file ngày."""
    from trading_simulator.data.ingestion.historical_data_loader import HistoricalDataLoader

    result: dict = {}
    for day, path in HistoricalDataLoader().files():
        if path.stem != day.isoformat() or (only is not None and day != only):
            continue                                    # bỏ file bổ sung, chỉ lấy file ngày
        basket, _ = vn30_basket(path, day)
        result[day.isoformat()] = build_ssi_supplement(day, basket, overwrite=overwrite)
    return result


async def ssi_history(day: date | None, *, end_of_day: bool, should_stop=lambda: False) -> dict:
    """Cập nhật ssi_lich_su.sqlite (danh mục HOSE, nến ngày VN30 + VNINDEX/VN30, tổng hợp ngày, trần/sàn).
    `end_of_day`: thử lại tới khi tổng hợp và nến ngày của `day` đủ cho rổ VN30 hoặc hết số lần."""
    from trading_simulator.data.collector.du_lieu import lich_su as LS
    from trading_simulator.data.collector.ket_noi.neo.client import make_http
    from trading_simulator.data.collector.ket_noi.ssi.config import SSI_API_URL, load_ssi_settings
    from trading_simulator.data.collector.ket_noi.ssi.rest import SSIClient
    from trading_simulator.data.collector.thu_thap import tai_lich_su as T

    settings = load_ssi_settings()
    if not settings.co_khoa:
        raise Blocked("Thiếu SSI_API_KEY / SSI_API_SECRET trong .env.")
    day = day or T.phien_da_xong(now_vn())
    tables = {"nen_ngay", "ngay_ma", "ngay_chi_so", "tran_san"}
    summary: dict = {"trading_date": day.isoformat(), "attempts": 0, "errors": []}
    for attempt in range(1, (EOD_ATTEMPTS if end_of_day else 1) + 1):
        summary["attempts"] = attempt
        kho = LS.KhoLichSu(work_dir("SSI"))
        try:
            async with make_http() as http:
                client = SSIClient(settings, http, SSI_API_URL)
                await client.dang_nhap()
                result = await T.cap_nhat(client, kho, day, chi=tables, in_ra=log.info)
                if end_of_day:
                    await T.cuoi_ngay_hom_nay(client, kho, day, in_ra=log.info)
                summary["errors"] = result.loi[:20]
                summary["requests"] = client.request_count
            vn30 = json.loads((kho.conn.execute("SELECT value FROM meta WHERE key='vn30'").fetchone() or ["[]"])[0])
            have = kho.conn.execute(
                f"SELECT COUNT(DISTINCT symbol) FROM nen_ngay WHERE ngay=? AND symbol IN ({','.join('?' * len(vn30))})",
                (day.isoformat(), *vn30)).fetchone()[0] if vn30 else 0
            summary["vn30_daily_bars"] = have
        except Exception as exc:  # noqa: BLE001 - lỗi mạng/máy chủ: ghi lại và thử lại
            summary["errors"] = [f"{type(exc).__name__}: {str(exc)[:300]}"]
            have = 0
        finally:
            kho.dong()
        if not end_of_day or have >= 30:
            summary["complete"] = have >= 30
            return summary
        log.warning("Số liệu cuối ngày %s chưa đủ (%d/30 mã), thử lại sau %d phút (lần %d/%d).",
                    day, have, EOD_RETRY_SECONDS // 60, attempt, EOD_ATTEMPTS)
        for _ in range(EOD_RETRY_SECONDS // 5):
            if should_stop():
                summary["complete"] = False
                return summary
            await asyncio.sleep(5)
    summary["complete"] = False
    return summary


# ---------------------------------------------------------------- chạy hằng ngày
class Runner:
    """Vòng lặp: chờ ngày giao dịch -> thu 08:55–15:05 -> cuối ngày (SSI) -> công bố -> lặp lại hôm sau."""

    def __init__(self, name: str, *, run_now: bool = False, once: bool = False):
        self.name, self.run_now, self.once = name, run_now, once
        self.stopping = False
        self.collector = None
        self.task: asyncio.Task | None = None

    def should_stop(self) -> bool:
        return self.stopping

    async def _watch(self) -> None:
        while True:
            heartbeat()
            for _ in range(HEARTBEAT_SECONDS):
                if STOP_FILE.exists() and not self.stopping:
                    log.info("Nhận yêu cầu dừng: dừng thu, ghi nốt dữ liệu, đóng kết nối.")
                    self.stopping = True
                    if self.collector is not None:
                        self.collector.stop_event.set()
                        if getattr(self.collector, "store", None) is None and self.task is not None:
                            self.task.cancel()       # đang chờ giờ mở phiên: chưa có gì để ghi
                await asyncio.sleep(1)

    def _make_collector(self):
        report_dir = work_dir(self.name) / "reports"
        if self.name == "NEO":
            from trading_simulator.data.collector.ket_noi.neo.config import load_settings
            from trading_simulator.data.collector.thu_thap.collector import Collector, RunOptions
            settings = dataclasses.replace(load_settings(), data_dir=work_dir(self.name), log_dir=ROOT / "logs" / "collector")
            # NEO là nhà cung cấp chính; có khóa SSI thì mở thêm luồng khớp lệnh SSI để có nhóm Trade (NEO không có).
            supplement = ssi_supplement_enabled()
            log.info("Chế độ NEO: Master/Quote/Index/Session từ NEO; Trade %s.",
                     "từ luồng khớp lệnh SSI (bổ sung)" if supplement else "KHÔNG CÓ (chưa có khóa SSI trong .env)")
            return Collector(settings, RunOptions(run_now=self.run_now, ssi=supplement, report_dir=report_dir))
        from trading_simulator.data.collector.ket_noi.ssi.config import load_ssi_settings
        from trading_simulator.data.collector.thu_thap.thu_ssi import ThuSSI
        if not load_ssi_settings().co_khoa:
            raise Blocked("Thiếu SSI_API_KEY / SSI_API_SECRET trong .env.")
        return ThuSSI(work_dir(self.name), run_now=self.run_now, report_dir=report_dir)

    async def _sleep_until(self, moment: datetime) -> None:
        while not self.stopping and now_vn() < moment:
            await asyncio.sleep(min(5.0, max(0.5, (moment - now_vn()).total_seconds())))

    async def _collect_today(self, day: date) -> None:
        restarts = 0
        while not self.stopping and (self.run_now or now_vn().time() < SESSION_STOP):
            try:
                self.collector = self._make_collector()
            except SystemExit as exc:          # thiếu tài khoản/cấu hình trong .env
                raise Blocked(str(exc)) from None
            current = self.collector
            self.task = asyncio.create_task(current.run())
            try:
                await self.task
            except asyncio.CancelledError:
                if not self.stopping:
                    raise
            except SystemExit as exc:          # mã thu thập báo lỗi cấu hình/đăng nhập bằng SystemExit
                raise Blocked(str(exc)) from None
            except Exception as exc:  # noqa: BLE001 - lỗi mạng/máy chủ: kết nối lại bên dưới
                log.error("Bộ thu thập lỗi: %s: %s", type(exc).__name__, str(exc)[:300])
            finally:
                self.collector, self.task = None, None
            if self.run_now or self.stopping or now_vn().time() >= SESSION_STOP:
                return
            if getattr(current, "ngay_nghi", False):
                log.warning("Sàn không giao dịch hôm nay (dữ liệu vẫn là của phiên trước): bỏ qua ngày %s.", day)
                return
            restarts += 1
            if restarts > 20:
                log.error("Bộ thu thập dừng sớm quá nhiều lần trong ngày %s; chờ ngày giao dịch tiếp theo.", day)
                return
            log.warning("Bộ thu thập dừng trước giờ kết thúc; kết nối lại sau 60 giây (lần %d).", restarts)
            await self._sleep_until(now_vn() + timedelta(seconds=60))

    async def _after_session(self, day: date) -> None:
        name = f"{day.isoformat()}.sqlite"
        if self.stopping or not (work_dir(self.name) / name).is_file() or name in published_names():
            return
        if self.name == "SSI" or ssi_supplement_enabled():   # OHLCV/tổng hợp cuối ngày luôn lấy từ SSI
            try:
                result = await ssi_history(day, end_of_day=True, should_stop=self.should_stop)
                log.info("Cuối ngày SSI: %s", result)
            except Exception as exc:  # noqa: BLE001 - thiếu số liệu cuối ngày không chặn công bố file ngày
                log.error("Cuối ngày SSI: %s", exc)
        if self.stopping:
            return
        try:
            outcome = publish(self.name, day)
        except Exception as exc:  # noqa: BLE001 - để vòng lặp sang ngày sau; chạy lại bằng collect.py publish
            log.error("Công bố %s lỗi: %s: %s", day, type(exc).__name__, exc)
            return
        log.info("Công bố %s: %s", day, "ĐÃ CÔNG BỐ" if outcome.get("published") else outcome.get("reason"))

    async def run(self) -> int:
        from trading_simulator.data.collector import cau_hinh as CH
        acquire_lock(self.name, "start")
        STOP_FILE.unlink(missing_ok=True)      # yêu cầu dừng cũ (chỉ xóa khi đã giữ khóa)
        watcher = asyncio.create_task(self._watch())
        try:
            while not self.stopping:
                current = now_vn()
                day = current.date()
                if self.run_now or (CH.la_ngay_giao_dich(day) and current.time() < SESSION_STOP):
                    await self._collect_today(day)
                if CH.la_ngay_giao_dich(day) or self.run_now:
                    await self._after_session(day)
                if self.once or self.stopping:
                    break
                tomorrow = datetime.combine(day + timedelta(days=1), time(8, 50), current.tzinfo)
                log.info("Chờ phiên tiếp theo (kiểm tra lúc %s).", tomorrow.strftime("%d/%m/%Y %H:%M"))
                await self._sleep_until(tomorrow)
            return 0
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
            STOP_FILE.unlink(missing_ok=True)
            release_lock()


def status() -> dict:
    name = provider()
    info = lock_info()
    published = {}
    for p in PROVIDERS:
        directory = published_dir(p)
        published[p] = sorted(x.stem for x in directory.glob("????-??-??.sqlite")) if directory.is_dir() else []
    pending = {}
    for p in PROVIDERS:
        directory = work_dir(p)
        days = sorted(x.stem for x in directory.glob("????-??-??.sqlite")) if directory.is_dir() else []
        pending[p] = [d for d in days if d not in published[p]]
    demo = sorted(x.stem for x in PUBLISHED_ROOT.glob("????-??-??.sqlite")) if PUBLISHED_ROOT.is_dir() else []
    ssi_key = ssi_supplement_enabled()
    groups = {
        "SSI": "Master, Quote, Trade, Index, Session, OHLCV: SSI" if ssi_key else "BLOCKED: thiếu SSI_API_KEY/SECRET",
        "NEO": ("Master, Quote, Index, Session: NEO; Trade, OHLCV: SSI (bổ sung)" if ssi_key
                else "Master, Quote, Index, Session: NEO; THIẾU Trade, OHLCV (thêm khóa SSI vào .env để đủ 6 nhóm)"),
    }.get(name, "DISABLED")
    return {"DATA_PROVIDER": name, "data_groups": groups, "running": info, "demo_days": demo,
            "published": published, "collected_not_published": pending}
