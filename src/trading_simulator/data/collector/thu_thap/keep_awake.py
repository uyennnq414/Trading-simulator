"""
Giữ máy Windows không tự ngủ trong lúc bộ ghi chạy (SetThreadExecutionState).
Không tắt được màn hình hay ngăn việc gập máy nếu Windows đặt "gập máy = ngủ"; xem README.
Trên hệ điều hành khác thì không làm gì.
"""

import logging
import sys

log = logging.getLogger("neo.awake")

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001


def keep_awake(on: bool) -> bool:
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        flags = ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if on else 0)
        ok = bool(ctypes.windll.kernel32.SetThreadExecutionState(flags))
        log.info("Chống ngủ máy: %s", "BẬT" if on and ok else "TẮT")
        return ok
    except Exception as e:  # noqa: BLE001
        log.warning("Không bật được chống ngủ máy: %s", e)
        return False
