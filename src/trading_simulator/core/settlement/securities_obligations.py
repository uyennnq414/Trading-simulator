from trading_simulator.config.constants import OrderSide


def securities_obligation_quantity(side: OrderSide, quantity: int) -> int:
    """Return delivery-positive/receipt-negative convention in O(1)."""
    if quantity <= 0:
        raise ValueError("Settlement quantity must be positive.")
    return quantity if side == OrderSide.SELL else -quantity
