from datetime import date
from uuid import UUID

from pydantic import BaseModel, ConfigDict


class CorporateAction(BaseModel):
    model_config = ConfigDict(frozen=True)

    corporate_action_id: UUID
    symbol: str
    action_type: str
    effective_date: date
    record_date: date | None = None
    payment_date: date | None = None
    source_reference: str | None = None
