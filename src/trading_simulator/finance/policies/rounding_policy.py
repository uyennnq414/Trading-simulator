from decimal import Decimal

from trading_simulator.finance.policies.policy_manager import SimulationPolicy


class RoundingPolicy:
    """Centralize integer VND rounding through the selected policy."""

    @staticmethod
    def to_vnd(value: Decimal, policy: SimulationPolicy) -> int:
        """Round one amount in O(1) with the configured Decimal rounding mode."""
        return policy.round_vnd(value)
