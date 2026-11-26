"""Take Profit creation through the persistent simulation-only service."""

from decimal import Decimal
from uuid import UUID

from trading_simulator.core.conditional_orders.conditional_order_service import (
    ConditionalOrderService,
)


def create_take_profit(
    service: ConditionalOrderService,
    *,
    session_id: UUID,
    account_id: UUID,
    symbol: str,
    quantity: int,
    trigger_price: Decimal,
    order_type: str,
    limit_price: Decimal,
    idempotency_key: str,
):
    return service.create(
        session_id=session_id,
        account_id=account_id,
        symbol=symbol,
        condition_type="TAKE_PROFIT",
        quantity=quantity,
        trigger_price=trigger_price,
        order_type=order_type,
        limit_price=limit_price,
        idempotency_key=idempotency_key,
    )
