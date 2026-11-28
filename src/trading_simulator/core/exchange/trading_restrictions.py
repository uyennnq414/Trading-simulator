from typing import Any

from trading_simulator.config.settings import ConfigError


def is_security_tradable(
    *, is_active: bool, security_status: str | None, rule_value: dict[str, Any],
    allow_simulated_unconfirmed: bool = False,
) -> bool:
    """Check security eligibility using configured status allow/block lists."""
    allowed = rule_value.get("allowed_statuses")
    blocked = rule_value.get("blocked_statuses")
    if not isinstance(allowed, list) or not isinstance(blocked, list):
        raise ConfigError("STATUS rule requires 'allowed_statuses' and 'blocked_statuses' lists.")
    if not is_active:
        return False
    if not all(isinstance(item, str) for item in (*allowed, *blocked)):
        raise ConfigError("STATUS rule entries must be strings.")
    if security_status is None:
        return allow_simulated_unconfirmed
    return security_status in allowed and security_status not in blocked
