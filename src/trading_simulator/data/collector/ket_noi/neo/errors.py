"""Các loại lỗi của lớp kết nối NEO API."""


class NeoApiError(Exception):
    """API trả lỗi (HTTP lỗi hoặc "status": 0). code = mã lỗi NeoAPI (tài liệu mục 7.2)."""

    def __init__(self, message: str, http_status: int | None = None, code: str | None = None):
        super().__init__(message)
        self.http_status = http_status
        self.code = code


class NeoAuthError(NeoApiError):
    """Đăng nhập thất bại, hoặc token mới vẫn bị từ chối (thường do IP chưa đăng ký)."""
