from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID, uuid4


@dataclass(frozen=True, slots=True)
class CashEntryCommand:
    account_id: UUID
    amount_vnd: int
    entry_type: str
    idempotency_key: str
    reference_id: UUID | None = None
    entry_id: UUID = field(default_factory=uuid4)
    reversal_of: UUID | None = None
    occurred_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class SecuritiesEntryCommand:
    account_id: UUID
    symbol: str
    quantity: int
    entry_type: str
    idempotency_key: str
    reference_id: UUID | None = None
    entry_id: UUID = field(default_factory=uuid4)
    reversal_of: UUID | None = None
    occurred_at: datetime | None = None
