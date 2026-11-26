from trading_simulator.core.risk.margin_manager import MarginAssessment, MarginManager
from trading_simulator.finance.policies.policy_manager import SimulationPolicy


class MarginPolicy:
    """Policy facade for collateral eligibility and margin thresholds."""

    @staticmethod
    def assess(collateral_vnd: int, debt_vnd: int,
               policy: SimulationPolicy) -> MarginAssessment:
        """Assess in O(1); thresholds are loaded from the versioned simulation policy."""
        return MarginManager.assess(collateral_vnd, debt_vnd, policy)
