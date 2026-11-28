"""
Giới hạn tần suất REST. Tài liệu NEO API: tối đa 5 request/giây mỗi client.
Hai request liên tiếp luôn cách nhau ít nhất 1/rps giây, kể cả khi nhiều tác vụ chạy song song.
"""

import asyncio
import time


class RateLimiter:
    def __init__(self, rps: float, clock=time.monotonic, sleep=asyncio.sleep):
        if rps <= 0:
            raise ValueError("rps phải > 0")
        self.min_interval = 1.0 / rps
        self._clock = clock
        self._sleep = sleep
        self._next = 0.0
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        async with self._lock:
            now = self._clock()
            if self._next > now:
                await self._sleep(self._next - now)
                now = self._next
            self._next = now + self.min_interval
