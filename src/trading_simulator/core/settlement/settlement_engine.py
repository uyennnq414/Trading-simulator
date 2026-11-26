from datetime import date

from trading_simulator.finance.policies.policy_manager import SimulationPolicy


class SettlementEngine:
    """Resolve due dates only against a loaded effective-dated settlement calendar."""

    def due_date(self, trade_date: date, policy: SimulationPolicy) -> date | None:
        """Resolve in O(B) for B configured business days; returns None outside coverage."""
        return policy.settlement_date(trade_date, policy.cash_settlement_business_days)
