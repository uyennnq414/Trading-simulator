"""
Cấu hình chung.

Hằng số lấy từ tài liệu NEO API của VPBankS (bản đầy đủ 136 trang):
- Mục "Môi trường": Production base URL https://neoapi.vpbanks.com.vn/neo-api/
- Mục 1.1: lấy token tại https://external.vpbanks.com.vn/auth/token
- Mục "Giới hạn tốc độ": tối đa 5 request/giây cho mỗi client
- Mục "Quy ước đặc biệt": múi giờ Asia/Ho_Chi_Minh (+07:00)
- Mục 6.1/6.2: WebSocket dữ liệu thị trường .../stock-stream/broker

Khác với tài liệu (đã kiểm chứng khi chạy thật ngày 28/10/2026, xem docs/5_nhat_ky_kiem_chung.md):
- ws:// bị máy chủ chuyển hướng sang https:// -> chỉ dùng wss://
- expires_in thực tế là 28.800 giây (8 giờ), không phải 10.800 -> luôn dùng giá trị máy chủ trả về

Mật khẩu và tài khoản chỉ đọc từ tệp .env (không bao giờ viết vào mã nguồn).
"""

import os
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")

AUTH_URL = "https://external.vpbanks.com.vn/auth/token"
API_BASE_URL = "https://neoapi.vpbanks.com.vn/neo-api"
WS_MARKET_URL = "wss://neoapi.vpbanks.com.vn/stock-stream/broker"

DOC_RATE_LIMIT_RPS = 5
DEFAULT_TOKEN_SECONDS = 10_800  # chỉ dùng khi máy chủ không trả expires_in

ROOT = Path(__file__).resolve().parents[6]  # thư mục gốc Trading Simulator


@dataclass(frozen=True)
class Settings:
    username: str
    password: str
    device_id: str
    device_type: str
    rps: float
    data_dir: Path
    log_dir: Path
    vn30_seconds: float      # chu kỳ chụp REST rổ VN30 khi không có WebSocket
    hose_seconds: float      # chu kỳ chụp REST toàn HOSE
    index_seconds: float     # chu kỳ chụp chỉ số
    mode: str                # auto | ws | rest


def _float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except ValueError:
        raise SystemExit(f"Giá trị {name} trong .env không phải số")


def load_settings(env_file: Path | None = None, require_login: bool = True) -> Settings:
    load_dotenv(env_file or ROOT / ".env", encoding="utf-8")
    username = os.getenv("NEO_USERNAME", "").strip()
    password = os.getenv("NEO_PASSWORD", "")
    if require_login and (not username or not password):
        raise SystemExit(
            "Chưa có tài khoản. Sao chép .env.example thành .env (lệnh: copy .env.example .env), "
            "mở .env và điền NEO_USERNAME, NEO_PASSWORD."
        )
    rps = _float("NEO_RPS", 4)
    if not 0 < rps <= DOC_RATE_LIMIT_RPS:
        raise SystemExit(f"NEO_RPS phải trong khoảng (0, {DOC_RATE_LIMIT_RPS}] theo tài liệu NEO API")
    mode = os.getenv("NEO_MODE", "auto").strip().lower()
    if mode not in {"auto", "ws", "rest"}:
        raise SystemExit("NEO_MODE chỉ nhận auto, ws hoặc rest")
    return Settings(
        username=username,
        password=password,
        device_id=os.getenv("NEO_DEVICE_ID", "neo-du-an"),
        device_type=os.getenv("NEO_DEVICE_TYPE", "chrome"),
        rps=rps,
        data_dir=ROOT / os.getenv("NEO_DATA_DIR", "data"),
        log_dir=ROOT / os.getenv("NEO_LOG_DIR", "logs"),
        vn30_seconds=_float("NEO_VN30_SECONDS", 2),
        hose_seconds=_float("NEO_HOSE_SECONDS", 10),
        index_seconds=_float("NEO_INDEX_SECONDS", 5),
        mode=mode,
    )
