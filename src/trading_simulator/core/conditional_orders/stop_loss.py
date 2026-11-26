"""Stop Loss creation through the persistent simulation-only service."""

from decimal import Decimal
from uuid import UUID

from trading_simulator.core.conditional_orders.conditional_order_service import (
    ConditionalOrderService,
)


def create_stop_loss(
    service: ConditionalOrderService,
    *,
    session_id: UUID,
    account_id: UUID,
    symbol: str,
    quantity: int,
    stop_price: Decimal,
    order_type: str,
    limit_price: Decimal,
    idempotency_key: str,
):
    return service.create(
        session_id=session_id,
        account_id=account_id,
        symbol=symbol,
        condition_type="STOP_LOSS",
        quantity=quantity,
        trigger_price=stop_price,
        order_type=order_type,
        limit_price=limit_price,
        idempotency_key=idempotency_key,
    )
