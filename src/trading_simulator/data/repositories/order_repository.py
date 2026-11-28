from collections.abc import Sequence
from datetime import datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from trading_simulator.data.database.models import EventOutbox, Execution, Order, OrderEvent, OrderViewState


class OrderRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def get_order(self, order_id: UUID) -> Order | None:
        """Primary-key lookup: O(log n) in the database, O(1) if identity-mapped."""
        return self._session.get(Order, order_id)

    def list_account_orders(
        self,
        account_id: UUID,
        *,
        limit: int = 100,
        offset: int = 0,
        source: str | None = None,
        symbol: str | None = None,
        status: str | None = None,
        start_at: datetime | None = None,
        end_at: datetime | None = None,
        hidden: bool | None = None,
    ) -> list[Order]:
        """Paginated indexed lookup: O(log n + k), where k is the returned page size.

        ``hidden``: None = all orders, False = exclude orders hidden from the view,
        True = only hidden orders. Requires migration 0030 when not None.
        """
        statement = select(Order)
        if source is not None:
            statement = statement.join(
                EventOutbox,
                (EventOutbox.aggregate_type == "ORDER")
                & (EventOutbox.aggregate_id == Order.order_id)
                & (
                    EventOutbox.event_type
                    == "MATCHING_PENDING:" + source.strip().upper() + ":" + Order.symbol
                ),
            )
        conditions = [Order.account_id == account_id]
        if symbol:
            conditions.append(Order.symbol == symbol.upper())
        if status:
            conditions.append(Order.status == status.upper())
        if start_at is not None:
            conditions.append(Order.created_at >= start_at)
        if end_at is not None:
            conditions.append(Order.created_at < end_at)
        if hidden is not None:
            hidden_ids = select(OrderViewState.order_id).where(
                OrderViewState.account_id == account_id, OrderViewState.hidden_at.is_not(None),
            )
            conditions.append(Order.order_id.in_(hidden_ids) if hidden else Order.order_id.not_in(hidden_ids))
        statement = (
            statement.where(*conditions)
            .order_by(Order.created_at.desc(), Order.order_id)
            .offset(offset)
            .limit(limit)
        )
        return list(self._session.scalars(statement).unique())

    def hidden_order_ids(self, account_id: UUID, order_ids: Sequence[UUID]) -> set[UUID]:
        if not order_ids:
            return set()
        return set(self._session.scalars(select(OrderViewState.order_id).where(
            OrderViewState.account_id == account_id, OrderViewState.order_id.in_(list(order_ids)),
            OrderViewState.hidden_at.is_not(None),
        )))

    def list_account_executions(
        self,
        account_id: UUID,
        *,
        source: str,
        limit: int = 100,
        offset: int = 0,
        symbol: str | None = None,
        start_at: datetime | None = None,
        end_at: datetime | None = None,
    ) -> list[Execution]:
        """Fetch a bounded source-bound execution page in O(log n + k)."""
        conditions = [Execution.account_id == account_id]
        if symbol:
            conditions.append(Execution.symbol == symbol.upper())
        if start_at is not None:
            conditions.append(Execution.executed_at >= start_at)
        if end_at is not None:
            conditions.append(Execution.executed_at < end_at)
        statement = (
            select(Execution)
            .join(Order, Order.order_id == Execution.order_id)
            .join(
                EventOutbox,
                (EventOutbox.aggregate_type == "ORDER")
                & (EventOutbox.aggregate_id == Order.order_id)
                & (
                    EventOutbox.event_type
                    == "MATCHING_PENDING:" + source.strip().upper() + ":" + Order.symbol
                ),
            )
            .where(*conditions)
            .order_by(Execution.executed_at.desc(), Execution.execution_id)
            .offset(offset)
            .limit(limit)
        )
        return list(self._session.scalars(statement).unique())

    def add_order(self, order: Order, initial_event: OrderEvent) -> None:
        self._session.add_all((order, initial_event))

    def add_events(self, events: Sequence[OrderEvent]) -> None:
        self._session.add_all(events)
