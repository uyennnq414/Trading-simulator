"""
Đánh dấu "đang chạy" cho các tiến trình ghi dữ liệu (bộ thu thập NEO, tải lịch sử SSI) bằng file nhịp tim.

Mỗi file dữ liệu chỉ được MỘT tiến trình ghi. Lịch Windows 08:45 và giao diện (tự khởi động khi mở trang) có thể cùng
muốn chạy bộ thu thập: tiến trình đến sau thấy nhịp tim còn mới thì không chạy. Tiến trình chết đột ngột -> nhịp tim
cũ dần, sau `giay` giây coi như đã dừng.
"""

import time
from pathlib import Path


def tep(thu_muc: Path, ten: str) -> Path:
    return Path(thu_muc) / f".{ten}.dang_chay"


def danh_dau(thu_muc: Path, ten: str) -> None:
    p = tep(thu_muc, ten)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(str(time.time()), encoding="utf-8")


def dang_chay(thu_muc: Path, ten: str, giay: float = 120) -> bool:
    p = tep(thu_muc, ten)
    try:
        return time.time() - p.stat().st_mtime < giay
    except OSError:
        return False


def bo(thu_muc: Path, ten: str) -> None:
    tep(thu_muc, ten).unlink(missing_ok=True)


if __name__ == "__main__":     # tự kiểm
    import tempfile
    d = Path(tempfile.mkdtemp())
    assert not dang_chay(d, "x")
    danh_dau(d, "x")
    assert dang_chay(d, "x") and not dang_chay(d, "x", giay=-1)
    bo(d, "x")
    assert not dang_chay(d, "x")
    print("ok")
