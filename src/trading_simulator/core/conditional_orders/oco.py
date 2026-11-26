"""Atomic Stop Loss and Take Profit pair creation."""

from decimal import Decimal
from uuid import UUID

from trading_simulator.core.conditional_orders.conditional_order_service import (
    ConditionalOrderService,
)


def create_oco_pair(
    service: ConditionalOrderService,
    *,
    session_id: UUID,
    account_id: UUID,
    symbol: str,
    quantity: int,
    stop_price: Decimal,
    stop_limit_price: Decimal,
    take_profit_price: Decimal,
    take_profit_limit_price: Decimal,
    order_type: str,
    idempotency_key: str,
):
    return service.create_oco(
        session_id=session_id,
        account_id=account_id,
        symbol=symbol,
        quantity=quantity,
        stop_price=stop_price,
        stop_limit_price=stop_limit_price,
        take_profit_price=take_profit_price,
        take_profit_limit_price=take_profit_limit_price,
        order_type=order_type,
        idempotency_key=idempotency_key,
    )
