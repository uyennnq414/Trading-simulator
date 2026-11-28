"""
Cấu hình SSI FastConnect API v3 (tài liệu "SSI API Overview", 177 trang; thư viện chính thức ssi-sdk 3.3.2).

- REST: https://api.ssi.com.vn  · đăng nhập POST /api/v3/auth/token {apiKey, apiSecret}
  "Trường hợp chỉ sử dụng để truy vấn dữ liệu (data, query trading) thì không cần truyền OTP."
- Luồng dữ liệu: wss://stream.ssi.com.vn/ws/v3, header Authorization: Bearer <token>
- Giới hạn tốc độ: máy chủ báo X-RATELIMIT-LIMIT = 20 (đo 04/11/2026); dự án dùng 8 request/giây.
- Dữ liệu nến: intraday 1 năm gần nhất, daily từ khi niêm yết (mục data-ohlc).

Khóa chỉ đọc từ .env (SSI_API_KEY, SSI_API_SECRET). Private Key KHÔNG dùng: nó chỉ để ký lệnh giao dịch thật.
"""

import os
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[6]  # thư mục gốc Trading Simulator
SSI_API_URL = "https://api.ssi.com.vn"
SSI_STREAM_URL = "wss://stream.ssi.com.vn/ws/v3"
SSI_SERVER_RPS = 20


@dataclass(frozen=True)
class SSISettings:
    api_key: str
    api_secret: str
    rps: float
    stream: str          # auto | off

    @property
    def co_khoa(self) -> bool:
        return bool(self.api_key and self.api_secret)


def load_ssi_settings(env_file: Path | None = None) -> SSISettings:
    try:
        from dotenv import load_dotenv
        load_dotenv(env_file or ROOT / ".env", encoding="utf-8")
    except ImportError:
        pass
    try:
        rps = float(os.getenv("SSI_RPS", 8))
    except ValueError:
        raise SystemExit("SSI_RPS trong .env không phải số")
    if not 0 < rps <= SSI_SERVER_RPS:
        raise SystemExit(f"SSI_RPS phải trong khoảng (0, {SSI_SERVER_RPS}]")
    stream = os.getenv("SSI_STREAM", "auto").strip().lower()
    return SSISettings(api_key=os.getenv("SSI_API_KEY", "").strip(),
                       api_secret=os.getenv("SSI_API_SECRET", "").strip(),
                       rps=rps, stream=stream if stream in ("auto", "off") else "auto")
