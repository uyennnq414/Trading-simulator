"""Public conditional-order engine entry point.

The persistent service owns state and event transitions; there is no parallel
in-memory trigger engine.
"""

from trading_simulator.core.conditional_orders.conditional_order_service import (
    ActivationResult,
    ConditionalOrderService,
    TradeObservation,
)

ConditionalOrderEngine = ConditionalOrderService

__all__ = [
    "ActivationResult",
    "ConditionalOrderEngine",
    "ConditionalOrderService",
    "TradeObservation",
]
