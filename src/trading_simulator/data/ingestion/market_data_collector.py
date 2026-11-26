from collections.abc import AsyncIterable, Awaitable, Callable
from typing import Any, Protocol

from trading_simulator.data.ingestion.market_events import MarketEvent


class EventDispatcher(Protocol):
    async def dispatch(self, event: MarketEvent) -> object:
        """Consume one already normalized and explicitly typed market event."""


class MarketDataCollector:
    """Consume provider messages and hand them to the ingestion pipeline."""

    async def collect(self, messages: AsyncIterable[dict[str, Any]],
                      handler: Callable[[dict[str, Any]], Awaitable[None]]) -> int:
        """Stream messages with O(1) memory and O(n) time for n messages."""
        count = 0
        async for message in messages:
            await handler(message)
            count += 1
        return count

    async def collect_normalized(
        self,
        messages: AsyncIterable[MarketEvent],
        dispatcher: EventDispatcher,
    ) -> int:
        """Stream typed events with O(1) collector memory and O(n) dispatch work."""
        count = 0
        async for event in messages:
            await dispatcher.dispatch(event)
            count += 1
        return count
