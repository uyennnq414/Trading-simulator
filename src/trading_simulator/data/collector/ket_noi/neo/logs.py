"""Ghi log ra màn hình và tệp, thời gian theo giờ Việt Nam."""

import logging
import re
import sys
from datetime import datetime
from pathlib import Path

from trading_simulator.data.collector.ket_noi.neo.config import VN_TZ


# Thông tin không bao giờ được nằm trong tệp log: token JWT, khóa/mật khẩu dạng KEY=giá_trị, tham số token trên đường
# dẫn (vd connectionToken của luồng SignalR), địa chỉ IP thật (mỗi nhóm 0–255, không số 0 đứng đầu, không nằm trong một
# dãy số dài hơn — nên số tiền kiểu 1.200.100.000 không bị nhầm là IP). Dùng chung cho bộ lọc log và kiểm chứng K10.
MAU_NHAY_CAM = {
    "token JWT": re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}(?:\.[A-Za-z0-9_-]+)?"),
    "khóa/mật khẩu": re.compile(r"(?i)\b(?:NEO_PASSWORD|NEO_USERNAME|SSI_API_SECRET|SSI_API_KEY|SSI_PRIVATE_KEY|"
                                r"GITHUB_TOKEN|password|api_?secret|api_?key)\b[\"']?[ \t]*[=:][ \t]*[\"']?[^\s\"',#}]{4,}"),
    "tham số token": re.compile(r"(?i)\b(?:access_?token|connection_?token|token)=[^\s&\"']{8,}"),
    "khóa GitHub": re.compile(r"\b(?:ghp|gho|ghu|ghs|github_pat)_[A-Za-z0-9_]{20,}"),
    "địa chỉ IP": re.compile(r"(?<![\d.,])(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}"
                             r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)(?![\d.,]|\.\d)"),
}
_BO_QUA_IP = ("127.", "0.0.0.0")


# Trong mã nguồn, «password = os.getenv(...)» là tham chiếu biến, không phải bí mật: chỉ tính khi tên biến môi trường
# được gán thẳng một giá trị; mã nguồn cũng được phép chứa 127.0.0.1 / IP của máy chủ giả lập.
_KHOA_MA_NGUON = re.compile(r"(?:NEO_PASSWORD|SSI_API_SECRET|SSI_API_KEY|SSI_PRIVATE_KEY|GITHUB_TOKEN)[ \t]*=[ \t]*[^\s#]{4,}")


def tim_nhay_cam(txt: str, ma_nguon: bool = False) -> list[str]:
    """Loại thông tin nhạy cảm có trong `txt` (mỗi lần gặp một phần tử; không trả lại giá trị)."""
    out = []
    for loai, m in MAU_NHAY_CAM.items():
        if ma_nguon and loai == "địa chỉ IP":
            continue
        m = _KHOA_MA_NGUON if ma_nguon and loai == "khóa/mật khẩu" else m
        out += [loai for h in m.findall(txt) if not (loai == "địa chỉ IP" and h.startswith(_BO_QUA_IP))]
    return out


def che(txt: str) -> str:
    """Thay mọi thông tin nhạy cảm bằng [đã che]."""
    for loai, m in MAU_NHAY_CAM.items():
        txt = m.sub(lambda x: x.group(0) if loai == "địa chỉ IP" and x.group(0).startswith(_BO_QUA_IP)
                    else "[đã che]", txt)
    return txt


class _CheFilter(logging.Filter):
    """Che thông tin nhạy cảm trong mọi dòng log (kể cả thông báo lỗi mạng chứa IP/đường dẫn có token)."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:  # noqa: BLE001
            return True
        moi = che(msg)
        if moi != msg:
            record.msg, record.args = moi, None
        if record.exc_info and record.exc_info[1] is not None:
            record.exc_text = che(logging.Formatter().formatException(record.exc_info))
            record.exc_info = None
        return True


class _VNFormatter(logging.Formatter):
    def formatTime(self, record, datefmt=None):
        return datetime.fromtimestamp(record.created, VN_TZ).strftime("%Y-%m-%d %H:%M:%S")


def setup_logging(log_dir: Path, name: str, console_level=logging.INFO) -> Path:
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / f"{name}_{datetime.now(VN_TZ):%Y-%m-%d}.log"
    fmt = _VNFormatter("%(asctime)s | %(levelname)-7s | %(name)s | %(message)s")
    fh = logging.FileHandler(log_file, encoding="utf-8")
    fh.setFormatter(fmt)
    fh.setLevel(logging.INFO)
    ch = logging.StreamHandler(sys.stdout)
    ch.setFormatter(fmt)
    ch.setLevel(console_level)
    for h in (fh, ch):
        h.addFilter(_CheFilter())
    root = logging.getLogger()
    root.handlers[:] = [fh, ch]
    root.setLevel(logging.INFO)
    for noisy in ("httpx", "httpcore", "websockets"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    try:  # cho phép in tiếng Việt trên PowerShell cũ
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    return log_file
