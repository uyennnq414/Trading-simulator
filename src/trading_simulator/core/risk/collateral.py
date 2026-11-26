from trading_simulator.core.risk.margin_manager import MarginManager


class Collateral:
    """Collateral calculation facade for the risk package."""

    eligible_value_vnd = staticmethod(MarginManager.eligible_collateral)
