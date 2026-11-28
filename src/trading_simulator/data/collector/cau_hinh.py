"""
Cấu hình dùng chung (kế thừa OrderTempo): bộ thu thập, Exchange Rule Engine, Trading Session Engine và
Settlement T+2 của Trading Simulator cùng đọc các file JSON dưới đây (một nguồn lịch, một nguồn luật HOSE).

- Đường dẫn các thư mục của dự án
- Tham số điều chỉnh được: config/thong_so.json
- Luật HOSE: config/luat_hose.json
- Ngày nghỉ lễ: config/ngay_nghi.json

Thư mục dữ liệu mặc định là data/. Đặt biến môi trường NEO_DATA_DIR (hoặc dòng NEO_DATA_DIR trong .env)
để dùng thư mục khác, ví dụ data_mau/ chứa dữ liệu giả lập để thử giao diện.
"""

import hashlib
import json
import os
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")
ROOT = Path(__file__).resolve().parents[4]  # thư mục gốc Trading Simulator
CONFIG_DIR = Path(__file__).resolve().parent / "config"  # cấu hình riêng của bộ thu thập

try:  # .env là tùy chọn với phần phân tích; chỉ đọc NEO_DATA_DIR nếu có
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env", encoding="utf-8")
except Exception:  # noqa: BLE001
    pass


def data_dir() -> Path:
    p = Path(os.getenv("NEO_DATA_DIR", "data"))
    return p if p.is_absolute() else ROOT / p


def tong_hop_path() -> Path:
    return data_dir() / "tong_hop.sqlite"


def nhat_ky_path() -> Path:
    return data_dir() / "nhat_ky.sqlite"


def mo_hinh_dir() -> Path:
    return data_dir() / "mo_hinh"


def bao_cao_kiem_chung_dir() -> Path:
    return ROOT / "bao_cao_kiem_chung"


def log_dir() -> Path:
    return ROOT / "logs"


def _doc_json(ten: str) -> dict:
    return json.loads((CONFIG_DIR / ten).read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def thong_so() -> dict:
    return _doc_json("thong_so.json")


@lru_cache(maxsize=1)
def luat() -> dict:
    return _doc_json("luat_hose.json")


@lru_cache(maxsize=1)
def ngay_nghi() -> frozenset[date]:
    return frozenset(date.fromisoformat(d) for d in _doc_json("ngay_nghi.json")["ngay"])


def la_ngay_giao_dich(d: date) -> bool:
    return d.weekday() < 5 and d not in ngay_nghi()


def ngay_giao_dich_tiep(d: date, so_ngay: int) -> date:
    """Ngày giao dịch thứ `so_ngay` sau `d` (OrderTempo luat/hose.py). Không tự kiểm phạm vi lịch:
    bên gọi cần lich_day_du() cho mọi ngày đi qua."""
    x = d
    while so_ngay > 0:
        x += timedelta(days=1)
        if la_ngay_giao_dich(x):
            so_ngay -= 1
    return x


@lru_cache(maxsize=1)
def hieu_luc_luat() -> date:
    """Ngày luật HOSE trong config/luat_hose.json bắt đầu có hiệu lực."""
    return date.fromisoformat(luat()["hieu_luc_tu"])


@lru_cache(maxsize=1)
def pham_vi_lich() -> tuple[date, date] | None:
    """Khoảng ngày có lịch đầy đủ: các năm liên tiếp trong ngay_nghi.json > nam_day_du, tính từ năm nhỏ nhất,
    không sớm hơn ngày luật có hiệu lực. None nếu chưa khai báo năm nào."""
    nam = sorted({int(x) for x in _doc_json("ngay_nghi.json").get("nam_day_du", [])})
    if not nam:
        return None
    cuoi = nam[0]
    for n in nam[1:]:
        if n != cuoi + 1:
            break
        cuoi = n
    dau = max(date(nam[0], 1, 1), hieu_luc_luat())
    ket = date(cuoi, 12, 31)
    return (dau, ket) if dau <= ket else None


def lich_day_du(d: date) -> bool:
    p = pham_vi_lich()
    return p is not None and p[0] <= d <= p[1]


@lru_cache(maxsize=1)
def ma_bam_lich() -> str:
    """Mã băm của lịch + luật HOSE: làm phiên bản cấu hình (đổi file -> phiên bản mới)."""
    h = hashlib.sha1()
    for ten in ("ngay_nghi.json", "luat_hose.json"):
        h.update((CONFIG_DIR / ten).read_bytes())
    return h.hexdigest()[:10]


@lru_cache(maxsize=1)
def ma_bam_cau_hinh() -> str:
    """Mã băm của tham số + luật: ghi kèm mọi kết quả để biết kết quả được tính với cấu hình nào."""
    h = hashlib.sha1()
    for ten in ("thong_so.json", "luat_hose.json"):
        h.update((CONFIG_DIR / ten).read_bytes())
    return h.hexdigest()[:10]


def tham_so(nhom: str, khoa: str | None = None):
    v = thong_so()[nhom]
    return v if khoa is None else v[khoa]
