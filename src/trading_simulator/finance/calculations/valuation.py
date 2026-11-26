from collections.abc import Mapping


def market_value_vnd(positions: Mapping[str, tuple[int, int]]) -> int:
    """Sum quantity × integer-VND mark in O(n) time and O(1) auxiliary space."""
    total = 0
    for symbol, (quantity, price_vnd) in positions.items():
        if quantity < 0 or price_vnd < 0:
            raise ValueError(f"Negative quantity or price for {symbol}.")
        total += quantity * price_vnd
    return total
