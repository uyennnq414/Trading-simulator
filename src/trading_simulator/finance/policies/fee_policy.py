from dataclasses import dataclass

from trading_simulator.config.constants import OrderSide
from trading_simulator.finance.policies.policy_manager import SimulationPolicy


@dataclass(frozen=True, slots=True)
class TradingFees:
    commission_vnd: int
    tax_vnd: int


class FeePolicy:
    """Calculate configured commission and sell tax using integer VND."""

    @staticmethod
    def calculate(gross_value_vnd: int, side: OrderSide,
                  policy: SimulationPolicy) -> TradingFees:
        """Calculate fees in O(1), with rates/version/effective date from policy."""
        if gross_value_vnd < 0:
            raise ValueError("Gross value cannot be negative.")
        if side == OrderSide.BUY:
            return TradingFees(policy.fee_vnd(gross_value_vnd, policy.buy_fee_rate,
                                               minimum_fee_vnd=policy.minimum_fee_vnd), 0)
        return TradingFees(
            policy.fee_vnd(gross_value_vnd, policy.sell_fee_rate,
                           minimum_fee_vnd=policy.minimum_fee_vnd),
            policy.fee_vnd(gross_value_vnd, policy.transfer_tax_rate),
        )
