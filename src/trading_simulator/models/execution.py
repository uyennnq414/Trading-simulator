from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class Execution(BaseModel):
    model_config = ConfigDict(frozen=True)

    execution_id: UUID
    order_id: UUID
    account_id: UUID
    symbol: str
    price: int = Field(gt=0)
    quantity: int = Field(gt=0)
    executed_at: datetime
    liquidity_pool_id: UUID | None = None
