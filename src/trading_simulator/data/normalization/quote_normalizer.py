from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from trading_simulator.models.market import MarketQuote


def normalize_quote(raw: dict[str, Any], *, source: str, price_multiplier: int) -> MarketQuote:
    """Map a provider quote into the internal model in O(1) time."""
    observed = raw.get("observed_at") or raw.get("time")
    if isinstance(observed, str):
        timestamp = datetime.fromisoformat(observed)
    elif isinstance(observed, datetime):
        timestamp = observed
    else:
        raise TypeError("Quote is missing its observation timestamp.")
    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        raise ValueError("Quote timestamp must include a timezone.")
    timestamp = timestamp.astimezone(UTC)
    def price(field: str) -> int | None:
        value = raw.get(field)
        if value is None:
            return None
        decimal_value = Decimal(str(value)) * price_multiplier
        if price_multiplier <= 0 or decimal_value != decimal_value.to_integral_value():
            raise ValueError(f"{field} does not normalize to whole VND.")
        return int(decimal_value)

    return MarketQuote(
        symbol=str(raw["symbol"]).strip().upper(), observed_at=timestamp,
        last_price=price("last_price"),
        last_quantity=int(raw["last_quantity"]) if raw.get("last_quantity") is not None else None,
        reference_price=price("reference_price"),
        bid_price=price("bid_price"),
        bid_quantity=int(raw["bid_quantity"]) if raw.get("bid_quantity") is not None else None,
        ask_price=price("ask_price"),
        ask_quantity=int(raw["ask_quantity"]) if raw.get("ask_quantity") is not None else None,
        change_percent=Decimal(str(raw["change_percent"])) if raw.get("change_percent") is not None else None,
        source=source.upper(),
    )
