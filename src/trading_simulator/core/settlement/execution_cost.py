from dataclasses import dataclass

from trading_simulator.config.constants import OrderSide
from trading_simulator.finance.policies.fee_policy import FeePolicy
from trading_simulator.finance.policies.policy_manager import SimulationPolicy


@dataclass(frozen=True, slots=True)
class ExecutionCost:
    gross_value_vnd: int
    commission_vnd: int
    tax_vnd: int
    net_cash_change_vnd: int


class ExecutionCostEngine:
    """Calculate execution cash impact with exact integer VND arithmetic."""

    def calculate(self, *, price_vnd: int, quantity: int, side: OrderSide,
                  policy: SimulationPolicy) -> ExecutionCost:
        """Calculate one fill in O(1); no external tariffs are embedded in this engine."""
        if price_vnd <= 0 or quantity <= 0:
            raise ValueError("Execution price and quantity must be positive.")
        gross = price_vnd * quantity
        fees = FeePolicy.calculate(gross, side, policy)
        cash_change = -(gross + fees.commission_vnd) if side == OrderSide.BUY else (
            gross - fees.commission_vnd - fees.tax_vnd
        )
        return ExecutionCost(gross, fees.commission_vnd, fees.tax_vnd, cash_change)
