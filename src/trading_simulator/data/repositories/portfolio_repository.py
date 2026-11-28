from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from trading_simulator.data.database.models import (
    EventOutbox,
    Order,
    OrderReservation,
    PortfolioPosition,
    PortfolioSnapshot,
)


class PortfolioRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def get_position(self, account_id: UUID, symbol: str) -> PortfolioPosition | None:
        """Unique-index holding lookup: O(log n) in the database."""
        statement = select(PortfolioPosition).where(
            PortfolioPosition.account_id == account_id,
            PortfolioPosition.symbol == symbol.upper(),
        )
        return self._session.scalar(statement)

    def list_positions(
        self, account_id: UUID, *, limit: int = 100, offset: int = 0
    ) -> list[PortfolioPosition]:
        """Paginated account holdings lookup: O(log n + k), where k is page size."""
        statement = (
            select(PortfolioPosition)
            .where(PortfolioPosition.account_id == account_id)
            .order_by(PortfolioPosition.symbol)
            .offset(offset)
            .limit(limit)
        )
        return list(self._session.scalars(statement))

    def get_snapshot_by_key(
        self, account_id: UUID, idempotency_key: str
    ) -> PortfolioSnapshot | None:
        """Snapshot idempotency lookup uses its unique composite B-tree index: O(log n)."""
        statement = select(PortfolioSnapshot).where(
            PortfolioSnapshot.account_id == account_id,
            PortfolioSnapshot.idempotency_key == idempotency_key,
        )
        return self._session.scalar(statement)

    def list_snapshots(
        self, account_id: UUID, *, limit: int = 100, offset: int = 0
    ) -> list[PortfolioSnapshot]:
        """Indexed snapshot history: O(log n + k), where k is the requested page size."""
        statement = (
            select(PortfolioSnapshot)
            .where(PortfolioSnapshot.account_id == account_id)
            .order_by(PortfolioSnapshot.snapshot_at.desc(), PortfolioSnapshot.snapshot_id)
            .offset(offset)
            .limit(limit)
        )
        return list(self._session.scalars(statement))

    def list_active_reservations(
        self,
        account_id: UUID,
        *,
        source: str,
        limit: int = 100,
        offset: int = 0,
    ) -> list[tuple[OrderReservation, Order]]:
        """Read one source-bound page of active order holds in O(log n + k)."""
        source_event = (
            "MATCHING_PENDING:" + source.strip().upper() + ":" + Order.symbol
        )
        statement = (
            select(OrderReservation, Order)
            .join(Order, Order.order_id == OrderReservation.order_id)
            .join(
                EventOutbox,
                (EventOutbox.aggregate_type == "ORDER")
                & (EventOutbox.aggregate_id == Order.order_id)
                & (EventOutbox.event_type == source_event),
            )
            .where(
                OrderReservation.account_id == account_id,
                OrderReservation.status == "ACTIVE",
            )
            .order_by(OrderReservation.updated_at.desc(), OrderReservation.order_id)
            .offset(offset)
            .limit(limit)
        )
        return list(self._session.execute(statement).all())
