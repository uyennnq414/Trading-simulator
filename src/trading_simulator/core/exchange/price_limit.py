from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

from trading_simulator.config.settings import ConfigError
from trading_simulator.core.market.market_state import ConfirmedPriceBand


def resolve_price_band(
    rule_value: dict[str, Any],
    observation: ConfirmedPriceBand | None,
    *,
    at: datetime,
    security_status: str | None,
    allow_configured_limits: bool = False,
) -> dict[str, Any]:
    """Prefer verified daily limits, else use the exact configured interval."""
    business_date = at.astimezone(ZoneInfo("Asia/Ho_Chi_Minh")).date()
    if (
        observation is None
        or observation.trading_date != business_date
        or observation.observed_at > at
    ):
        if allow_configured_limits and "floor" in rule_value and "ceiling" in rule_value:
            return rule_value
        raise ConfigError("PRICE_BAND_UNAVAILABLE: verified daily prices are required.")
    if observation.floor is not None and observation.ceiling is not None:
        return {"floor": observation.floor, "ceiling": observation.ceiling}

    rates = rule_value.get("rates_by_status")
    raw_rate = rates.get(security_status) if isinstance(rates, dict) else None
    if not isinstance(raw_rate, str):
        raise ConfigError("PRICE_BAND_UNAVAILABLE: no band rate for the observed security status.")
    try:
        rate = Decimal(raw_rate)
    except InvalidOperation as exc:
        raise ConfigError("BAND rate must be a decimal fraction.") from exc
    if not rate.is_finite() or not 0 < rate < 1:
        raise ConfigError("BAND rate must be a decimal fraction between zero and one.")
    reference = Decimal(observation.reference_price)
    return {
        "floor": observation.floor if observation.floor is not None else reference * (1 - rate),
        "ceiling": observation.ceiling if observation.ceiling is not None else reference * (1 + rate),
    }


def is_within_price_limits(price: int, rule_value: dict[str, Any]) -> bool:
    """Check a resolved interval without rounding a theoretical limit into an official price."""
    floor = rule_value.get("floor")
    ceiling = rule_value.get("ceiling")
    if (
        not _valid_bound(floor)
        or not _valid_bound(ceiling)
        or floor > ceiling
    ):
        raise ConfigError("BAND requires finite positive 'floor' and 'ceiling' values.")
    return floor <= price <= ceiling


def _valid_bound(value: object) -> bool:
    return (type(value) is int or isinstance(value, Decimal) and value.is_finite()) and value > 0
