"""Trailing Stop creation initializes its high watermark on the first trade event."""

from decimal import Decimal
from uuid import UUID

from trading_simulator.core.conditional_orders.conditional_order_service import (
    ConditionalOrderService,
)


def create_trailing_stop(
    service: ConditionalOrderService,
    *,
    session_id: UUID,
    account_id: UUID,
    symbol: str,
    quantity: int,
    trailing_rate: Decimal,
    order_type: str,
    limit_price: Decimal,
    idempotency_key: str,
):
    return service.create(
        session_id=session_id,
        account_id=account_id,
        symbol=symbol,
        condition_type="TRAILING_STOP",
        quantity=quantity,
        trigger_price=None,
        trailing_rate=trailing_rate,
        order_type=order_type,
        limit_price=limit_price,
        idempotency_key=idempotency_key,
    )
