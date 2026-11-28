from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from trading_simulator.data.database.models import CashLedgerEntry
from trading_simulator.finance.ledger.ledger_entries import CashEntryCommand


class CashLedger:
    """Append-only VND ledger; lookups are O(log n) through primary/unique indexes."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def append(self, command: CashEntryCommand) -> CashLedgerEntry:
        if not command.idempotency_key.strip():
            raise ValueError("Cash ledger entry requires an idempotency key.")
        existing = self._session.scalar(
            select(CashLedgerEntry).where(
                CashLedgerEntry.idempotency_key == command.idempotency_key
            )
        )
        if existing is not None:
            if not self._matches(existing, command):
                raise ValueError("Cash ledger idempotency key was reused with different data.")
            return existing
        entry = CashLedgerEntry(
            entry_id=command.entry_id,
            account_id=command.account_id,
            amount_vnd=command.amount_vnd,
            entry_type=command.entry_type,
            reference_id=command.reference_id,
            idempotency_key=command.idempotency_key,
            reversal_of=command.reversal_of,
            **({"created_at": command.occurred_at} if command.occurred_at is not None else {}),
        )
        self._session.add(entry)
        self._session.flush()
        return entry

    def reverse(self, entry_id: UUID, *, idempotency_key: str) -> CashLedgerEntry:
        original = self._session.get(CashLedgerEntry, entry_id)
        if original is None:
            raise KeyError(f"Unknown cash ledger entry {entry_id}.")
        command = CashEntryCommand(
            account_id=original.account_id,
            amount_vnd=-original.amount_vnd,
            entry_type="REVERSAL",
            idempotency_key=idempotency_key,
            reference_id=original.reference_id,
            reversal_of=original.entry_id,
        )
        existing = self._session.scalar(
            select(CashLedgerEntry).where(
                CashLedgerEntry.idempotency_key == idempotency_key
            )
        )
        if existing is not None:
            return self.append(command)
        previous_reversal = self._session.scalar(
            select(CashLedgerEntry.entry_id).where(
                CashLedgerEntry.reversal_of == original.entry_id
            )
        )
        if previous_reversal is not None:
            raise ValueError("Cash ledger entry has already been reversed.")
        return self.append(command)

    @staticmethod
    def _matches(entry: CashLedgerEntry, command: CashEntryCommand) -> bool:
        return (
            entry.account_id == command.account_id
            and entry.amount_vnd == command.amount_vnd
            and entry.entry_type == command.entry_type
            and entry.reference_id == command.reference_id
            and entry.reversal_of == command.reversal_of
        )
