from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict


class LedgerEntry(BaseModel):
    model_config = ConfigDict(frozen=True)

    entry_id: UUID
    account_id: UUID
    amount_vnd: int
    entry_type: str
    reference_id: UUID | None = None
    reversal_of: UUID | None = None
    created_at: datetime


class SecuritiesLedgerEntry(BaseModel):
    model_config = ConfigDict(frozen=True)

    entry_id: UUID
    account_id: UUID
    symbol: str
    quantity: int
    reference_id: UUID | None = None
    created_at: datetime
