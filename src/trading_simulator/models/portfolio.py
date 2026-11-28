from datetime import datetime
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class PortfolioPosition(BaseModel):
    model_config = ConfigDict(frozen=True)

    account_id: UUID
    symbol: str
    quantity: int = Field(ge=0)
    average_cost: Decimal = Field(ge=0)
    updated_at: datetime
