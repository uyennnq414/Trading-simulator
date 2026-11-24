from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from trading_simulator.data.database.models import Order, OrderEvent


class OrderRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def get_order(self, order_id: UUID) -> Order | None:
        """Primary-key lookup: O(log n) in the database, O(1) if identity-mapped."""
        return self._session.get(Order, order_id)

    def list_account_orders(
        self, account_id: UUID, *, limit: int = 100, offset: int = 0
    ) -> list[Order]:
        """Paginated indexed lookup: O(log n + k), where k is the returned page size."""
        statement = (
            select(Order)
            .where(Order.account_id == account_id)
            .order_by(Order.created_at.desc(), Order.order_id)
            .offset(offset)
            .limit(limit)
        )
        return list(self._session.scalars(statement))

    def add_order(self, order: Order, initial_event: OrderEvent) -> None:
        self._session.add_all((order, initial_event))

    def add_events(self, events: Sequence[OrderEvent]) -> None:
        self._session.add_all(events)
