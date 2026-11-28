from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from trading_simulator.data.database.models import SecuritiesLedgerEntry
from trading_simulator.finance.ledger.ledger_entries import SecuritiesEntryCommand


class SecuritiesLedger:
    """Append-only share-quantity ledger with linked reversal entries."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def append(self, command: SecuritiesEntryCommand) -> SecuritiesLedgerEntry:
        if not command.idempotency_key.strip():
            raise ValueError("Securities ledger entry requires an idempotency key.")
        existing = self._session.scalar(
            select(SecuritiesLedgerEntry).where(
                SecuritiesLedgerEntry.idempotency_key == command.idempotency_key
            )
        )
        if existing is not None:
            if not self._matches(existing, command):
                raise ValueError("Securities ledger idempotency key was reused with different data.")
            return existing
        entry = SecuritiesLedgerEntry(
            entry_id=command.entry_id,
            account_id=command.account_id,
            symbol=command.symbol.upper(),
            quantity=command.quantity,
            entry_type=command.entry_type,
            reference_id=command.reference_id,
            idempotency_key=command.idempotency_key,
            reversal_of=command.reversal_of,
            **({"created_at": command.occurred_at} if command.occurred_at is not None else {}),
        )
        self._session.add(entry)
        self._session.flush()
        return entry

    def reverse(self, entry_id: UUID, *, idempotency_key: str) -> SecuritiesLedgerEntry:
        original = self._session.get(SecuritiesLedgerEntry, entry_id)
        if original is None:
            raise KeyError(f"Unknown securities ledger entry {entry_id}.")
        command = SecuritiesEntryCommand(
            account_id=original.account_id,
            symbol=original.symbol,
            quantity=-original.quantity,
            entry_type="REVERSAL",
            idempotency_key=idempotency_key,
            reference_id=original.reference_id,
            reversal_of=original.entry_id,
        )
        existing = self._session.scalar(
            select(SecuritiesLedgerEntry).where(
                SecuritiesLedgerEntry.idempotency_key == idempotency_key
            )
        )
        if existing is not None:
            return self.append(command)
        previous_reversal = self._session.scalar(
            select(SecuritiesLedgerEntry.entry_id).where(
                SecuritiesLedgerEntry.reversal_of == original.entry_id
            )
        )
        if previous_reversal is not None:
            raise ValueError("Securities ledger entry has already been reversed.")
        return self.append(command)

    @staticmethod
    def _matches(entry: SecuritiesLedgerEntry, command: SecuritiesEntryCommand) -> bool:
        return (
            entry.account_id == command.account_id
            and entry.symbol == command.symbol.upper()
            and entry.quantity == command.quantity
            and entry.entry_type == command.entry_type
            and entry.reference_id == command.reference_id
            and entry.reversal_of == command.reversal_of
        )
