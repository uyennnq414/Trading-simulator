from typing import Any

from trading_simulator.config.settings import ConfigError


def is_valid_tick(price: int, rule_value: dict[str, Any]) -> bool:
    """Validate a price against configured tick bands; O(b) for b configured bands."""
    bands = rule_value.get("bands")
    if not isinstance(bands, list) or not bands:
        raise ConfigError("TICK rule requires a non-empty 'bands' list.")
    matches: list[dict[str, Any]] = []
    for band in bands:
        if not isinstance(band, dict):
            raise ConfigError("Each TICK band must be an object.")
        lower = band.get("lower")
        upper = band.get("upper")
        tick = band.get("tick")
        origin = band.get("origin", 0)
        if (
            not isinstance(lower, int)
            or isinstance(lower, bool)
            or (upper is not None and (not isinstance(upper, int) or isinstance(upper, bool)))
            or not isinstance(tick, int)
            or isinstance(tick, bool)
            or tick <= 0
            or not isinstance(origin, int)
            or isinstance(origin, bool)
        ):
            raise ConfigError("TICK bands require integer lower/upper/tick/origin values.")
        if price >= lower and (upper is None or price < upper):
            matches.append(band)
    if len(matches) != 1:
        if not matches:
            return False
        raise ConfigError("TICK bands overlap for the requested price.")
    band = matches[0]
    return (price - band.get("origin", 0)) % band["tick"] == 0
