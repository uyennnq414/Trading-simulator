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
        context.rounding = rounding_mode
        total_cost = Decimal(current_quantity) * current_average_cost + Decimal(purchase_value_vnd)
        return average_cost_for_position(
            total_quantity, total_cost, rounding_mode=rounding_mode, precision=precision,
        )


def average_cost_for_position(
    quantity: int, total_cost_vnd: int | Decimal, *, rounding_mode: str, precision: int = 34,
) -> Decimal:
    """Represent remaining integer cost as a per-share average without losing VND residuals."""
    if quantity < 0 or total_cost_vnd < 0 or precision < 0:
        raise ValueError("Average-cost inputs are outside the permitted range.")
    if quantity == 0:
        if total_cost_vnd != 0:
            raise ValueError("A closed position must have zero remaining cost.")
        return Decimal(0)
    with localcontext() as context:
        context.prec = 34
        context.rounding = rounding_mode
        average = Decimal(total_cost_vnd) / Decimal(quantity)
        if average.as_tuple().exponent < -precision:
            return average.quantize(Decimal(1).scaleb(-precision))
        return average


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
