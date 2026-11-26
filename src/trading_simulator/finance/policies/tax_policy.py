from trading_simulator.finance.policies.policy_manager import SimulationPolicy


class TaxPolicy:
    """Apply policy-configured sell transfer tax; defaults are simulation assumptions."""

    @staticmethod
    def sell_tax_vnd(gross_value_vnd: int, policy: SimulationPolicy) -> int:
        """Calculate tax in O(1) using the active effective-dated policy."""
        return policy.fee_vnd(gross_value_vnd, policy.transfer_tax_rate)
