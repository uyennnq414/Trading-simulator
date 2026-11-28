from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from trading_simulator.data.database.models import (
    CashBalance,
    CashLedgerEntry,
    SecuritiesLedgerEntry,
)


class LedgerRepository:
    """Append-only ledger writes; correction entries reference the reversed entry."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def append_cash(self, entries: Sequence[CashLedgerEntry]) -> None:
        """Stage a batch of append-only rows; persistence cost is O(b log n) for b rows."""
        self._session.add_all(entries)

    def append_securities(self, entries: Sequence[SecuritiesLedgerEntry]) -> None:
        """Stage a batch of append-only rows; persistence cost is O(b log n) for b rows."""
        self._session.add_all(entries)

    def get_cash_balance(self, account_id: UUID) -> CashBalance | None:
        """Primary-key cash snapshot lookup: O(log n) in the database."""
        return self._session.get(CashBalance, account_id)

    def cash_entries(
        self, account_id: UUID, *, limit: int = 100, offset: int = 0
    ) -> list[CashLedgerEntry]:
        """Paginated indexed cash history: O(log n + k), where k is page size."""
        statement = (
            select(CashLedgerEntry)
            .where(CashLedgerEntry.account_id == account_id)
            .order_by(CashLedgerEntry.created_at.desc(), CashLedgerEntry.entry_id)
            .offset(offset)
            .limit(limit)
        )
        return list(self._session.scalars(statement))
