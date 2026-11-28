from typing import Any

from trading_simulator.config.settings import ConfigError


def is_valid_lot(quantity: int, rule_value: dict[str, Any]) -> bool:
    """Validate configured lot multiples without embedding exchange-specific quantities."""
    lot_size = rule_value.get("lot_size")
    allow_odd_lot = rule_value.get("allow_odd_lot", False)
    if (
        not isinstance(lot_size, int)
        or isinstance(lot_size, bool)
        or lot_size <= 0
        or not isinstance(allow_odd_lot, bool)
    ):
        raise ConfigError("LOT rule requires positive integer 'lot_size' and boolean policy.")
    return quantity > 0 and (allow_odd_lot or quantity % lot_size == 0)
