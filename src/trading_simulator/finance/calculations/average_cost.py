from decimal import Decimal, localcontext


def average_cost_after_purchase(
    *,
    current_quantity: int,
    current_average_cost: Decimal,
    purchase_quantity: int,
    purchase_value_vnd: int,
    rounding_mode: str,
    precision: int = 34,
) -> Decimal:
    """Weighted average cost update using Decimal precision 34 and O(1) work."""
    if (
        current_quantity < 0
        or current_average_cost < 0
        or purchase_quantity <= 0
        or purchase_value_vnd < 0
        or precision < 0
    ):
        raise ValueError("Average-cost inputs are outside the permitted range.")
    total_quantity = current_quantity + purchase_quantity
    with localcontext() as context:
        context.prec = 34
        total_cost = (
            Decimal(current_quantity) * current_average_cost + Decimal(purchase_value_vnd)
        )
        quantum = Decimal(1).scaleb(-precision)
        return (total_cost / Decimal(total_quantity)).quantize(
            quantum, rounding=rounding_mode
        )


def cost_basis_vnd(
    quantity: int, average_cost: Decimal, *, rounding_mode: str
) -> int:
    if quantity < 0 or average_cost < 0:
        raise ValueError("Cost-basis inputs cannot be negative.")
    with localcontext() as context:
        context.prec = 34
        return int(
            (Decimal(quantity) * average_cost).quantize(
                Decimal(1), rounding=rounding_mode
            )
        )
