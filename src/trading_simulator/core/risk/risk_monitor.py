from trading_simulator.core.risk.force_sell import ForceSellEducation, MarginWarning
from trading_simulator.core.risk.margin_manager import MarginAssessment, MarginManager
from trading_simulator.finance.policies.policy_manager import SimulationPolicy


class RiskMonitor:
    """Assess account collateral using the active, versioned simulation policy."""

    @staticmethod
    def assess_margin(
        *,
        cash_vnd: int,
        debt_vnd: int,
        positions: tuple[tuple[str, int, int], ...],
        policy: SimulationPolicy,
    ) -> MarginAssessment:
        collateral = MarginManager.eligible_collateral(
            cash_vnd=cash_vnd,
            positions=positions,
            policy=policy,
        )
        return MarginManager.assess(collateral, debt_vnd, policy)

    @staticmethod
    def margin_warning(assessment: MarginAssessment, policy: SimulationPolicy) -> MarginWarning:
        """Translate configured margin status into education text in O(1), without mutation."""
        return ForceSellEducation.warning(assessment, policy)
