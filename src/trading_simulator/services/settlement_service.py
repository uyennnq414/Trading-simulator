"""Coordinate the existing posting service's calendar and settlement workflows."""

from datetime import date
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from trading_simulator.data.database.models import (
    EventOutbox,
    Execution,
    Order,
    SettlementObligation,
)
from trading_simulator.services.ledger_posting_service import LedgerPostingService


class SettlementService:
    """Expose bounded settlement operations without duplicating ledger logic."""

    def __init__(
        self,
        session: Session,
        *,
        posting_service: LedgerPostingService | None = None,
    ) -> None:
        self._session = session
        self._posting = posting_service or LedgerPostingService(session)

    def schedule_pending(self, as_of: date, page_size: int = 100) -> int:
        """Resolve one indexed obligation page against the configured calendar."""
        return self._posting.schedule_pending_settlements(
            as_of=as_of,
            page_size=page_size,
        )

    def settle_due(self, as_of: date, page_size: int = 100) -> int:
        """Settle one bounded candidate page using atomic posting transactions."""
        return self._posting.settle_due(as_of=as_of, page_size=page_size)

    def run_once(self, as_of: date, page_size: int = 100) -> tuple[int, int]:
        """Schedule then settle one page; return (scheduled_count, settled_count)."""
        scheduled = self.schedule_pending(as_of, page_size)
        settled = self.settle_due(as_of, page_size)
        return scheduled, settled

    def list_obligations(
        self,
        account_id: UUID,
        *,
        source: str,
        status: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[SettlementObligation]:
        """Read a bounded account/source obligation page in O(log n + k)."""
        if limit <= 0 or offset < 0:
            raise ValueError("Page limit must be positive and offset cannot be negative.")
        statement = (
            select(SettlementObligation)
            .join(Execution, Execution.execution_id == SettlementObligation.execution_id)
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
            .where(SettlementObligation.account_id == account_id)
        )
        if status is not None:
            statement = statement.where(SettlementObligation.status == status.upper())
        statement = (
            statement.order_by(
                SettlementObligation.created_at.desc(),
                SettlementObligation.settlement_id,
            )
            .offset(offset)
            .limit(limit)
        )
        return list(self._session.scalars(statement).unique())
