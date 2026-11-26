from decimal import Decimal


def price_to_vnd(value: object, *, multiplier: int) -> int:
    """Normalize a configured provider price unit to VND without assuming its scale."""
    if multiplier <= 0:
        raise ValueError("Price multiplier must be positive.")
    price = Decimal(str(value))
    if not price.is_finite() or price < 0:
        raise ValueError("Price must be a finite nonnegative decimal.")
    result = price * multiplier
    if result != result.to_integral_value():
        raise ValueError("Normalized price must resolve to whole VND.")
    return int(result)
