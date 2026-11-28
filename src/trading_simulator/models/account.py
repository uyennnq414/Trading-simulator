from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class SimulationAccount(BaseModel):
    model_config = ConfigDict(frozen=True)

    account_id: UUID
    owner_id: UUID
    cash_balance: int = Field(ge=0)
    currency: str = "VND"
    is_active: bool = True
    created_at: datetime
