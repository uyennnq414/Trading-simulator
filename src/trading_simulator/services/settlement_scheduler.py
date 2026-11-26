import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from trading_simulator.config.settings import ConfigError
from trading_simulator.services.settlement_service import SettlementService
from trading_simulator.services.portfolio_eod_service import PortfolioEODService

logger = logging.getLogger(__name__)
_VIETNAM_TIMEZONE = ZoneInfo("Asia/Ho_Chi_Minh")


@dataclass(frozen=True, slots=True)
class SettlementCycle:
    scheduled: int
    settled: int


class SettlementScheduler:
    """Poll configured calendars and settle due obligations in bounded batches."""

    def __init__(
        self,
        session_factory: Callable[[], Session],
        *,
        page_size: int = 100,
        clock: Callable[[], datetime] = lambda: datetime.now(_VIETNAM_TIMEZONE),
    ) -> None:
        if page_size <= 0:
            raise ValueError("Settlement scheduler page size must be positive.")
        self._session_factory = session_factory
        self._page_size = page_size
        self._clock = clock

    def run_once(self) -> SettlementCycle:
        today = self._clock().astimezone(_VIETNAM_TIMEZONE).date()
        with self._session_factory() as session:
            service = SettlementService(session)
            scheduled, settled = service.run_once(today, self._page_size)
            PortfolioEODService(session, page_size=min(self._page_size, 512)).run_once(
                now=self._clock().astimezone(UTC)
            )
        return SettlementCycle(scheduled=scheduled, settled=settled)

    async def run_forever(self, interval_seconds: int) -> None:
        if interval_seconds <= 0:
            raise ValueError("Settlement scheduler interval must be positive.")
        while True:
            try:
                await asyncio.to_thread(self.run_once)
            except (ConfigError, SQLAlchemyError):
                logger.exception("Settlement scheduler iteration failed; it will retry.")
            await asyncio.sleep(interval_seconds)
