from decimal import Decimal

from trading_simulator.finance.calculations.average_cost import (
    average_cost_after_purchase,
    cost_basis_vnd,
)


def update_average_cost(
    *,
    current_quantity: int,
    current_average_cost: Decimal,
    purchase_quantity: int,
    purchase_value_vnd: int,
    rounding_mode: str,
) -> Decimal:
    """Delegate weighted cost calculation to the shared Decimal policy function: O(1)."""
    return average_cost_after_purchase(
        current_quantity=current_quantity,
        current_average_cost=current_average_cost,
        purchase_quantity=purchase_quantity,
        purchase_value_vnd=purchase_value_vnd,
        rounding_mode=rounding_mode,
    )


def position_cost_basis_vnd(
    quantity: int, average_cost: Decimal, *, rounding_mode: str
) -> int:
    """Delegate integer-VND cost basis calculation: O(1)."""
    return cost_basis_vnd(quantity, average_cost, rounding_mode=rounding_mode)
