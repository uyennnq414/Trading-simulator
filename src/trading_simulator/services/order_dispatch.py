from datetime import UTC, datetime

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from trading_simulator.config.constants import MarketDataSource
from trading_simulator.data.database.models import EventOutbox, Order


_MATCHING_PREFIX = "MATCHING_PENDING"


def matching_event_type(source: MarketDataSource | str, symbol: str) -> str:
    """Build an indexed per-source/symbol outbox key in O(1)."""
    source_value = source.value if isinstance(source, MarketDataSource) else source.upper()
    symbol_value = symbol.strip().upper()
    if source_value not in {item.value for item in MarketDataSource}:
        raise ValueError("Unsupported market data source.")
    if not symbol_value or len(symbol_value) > 16:
        raise ValueError("Invalid matching symbol.")
    return f"{_MATCHING_PREFIX}:{source_value}:{symbol_value}"


def enqueue_matching_order(
    session: Session,
    order: Order,
    source: MarketDataSource | str,
) -> EventOutbox:
    """Persist a resting-order dispatch record in the caller's order transaction."""
    event_type = matching_event_type(source, order.symbol)
    existing = session.scalar(
        select(EventOutbox).where(
            EventOutbox.aggregate_type == "ORDER",
            EventOutbox.aggregate_id == order.order_id,
            EventOutbox.event_type == event_type,
        )
    )
    if existing is not None:
        return existing
    record = EventOutbox(
        aggregate_type="ORDER",
        aggregate_id=order.order_id,
        event_type=event_type,
        payload={
            "source": source.value if isinstance(source, MarketDataSource) else source.upper(),
            "symbol": order.symbol.upper(),
        },
    )
    session.add(record)
    session.flush()
    return record


def finish_matching_order(
    session: Session,
    order_id,
    source: MarketDataSource | str,
    symbol: str,
    *,
    at: datetime | None = None,
) -> None:
    """Close all matching outbox records after a terminal order state."""
    source_value = source.value if isinstance(source, MarketDataSource) else source.upper()
    session.execute(
        update(EventOutbox)
        .where(
            EventOutbox.aggregate_type == "ORDER",
            EventOutbox.aggregate_id == order_id,
            EventOutbox.event_type == matching_event_type(source_value, symbol),
            EventOutbox.published_at.is_(None),
        )
        .values(published_at=at or datetime.now(UTC))
    )
