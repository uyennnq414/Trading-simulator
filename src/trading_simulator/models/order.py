from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from trading_simulator.config.constants import OrderSide, OrderStatus, OrderType


class OrderRequest(BaseModel):
    account_id: UUID
    symbol: str = Field(min_length=1, max_length=16)
    side: OrderSide
    order_type: OrderType
    quantity: int = Field(gt=0)
    limit_price: int | None = Field(default=None, gt=0)
    idempotency_key: str = Field(min_length=1, max_length=128)


class OrderView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    order_id: UUID
    account_id: UUID
    symbol: str
    side: OrderSide
    order_type: OrderType
    limit_price: int | None
    quantity: int
    executed_quantity: int
    status: OrderStatus
    created_at: datetime
    updated_at: datetime


class OrderEventView(BaseModel):
    order_id: UUID
    event_type: str
    occurred_at: datetime
    payload: dict[str, object] = Field(default_factory=dict)
