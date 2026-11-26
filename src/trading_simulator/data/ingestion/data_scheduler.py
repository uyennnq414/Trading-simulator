import asyncio
from collections.abc import Awaitable, Callable


class DataScheduler:
    """Run one async ingestion job at a fixed delay; cancellation is cooperative."""

    async def run(self, job: Callable[[], Awaitable[None]], interval_seconds: int) -> None:
        """Schedule at O(1) memory; total cost is the sum of job costs."""
        if interval_seconds < 1:
            raise ValueError("Scheduler interval must be positive.")
        while True:
            await job()
            await asyncio.sleep(interval_seconds)
