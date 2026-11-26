from trading_simulator.config.constants import OrderSide
from trading_simulator.core.settlement.execution_cost import ExecutionCost


def cash_obligation_vnd(side: OrderSide, cost: ExecutionCost) -> int:
    """Return payable-positive/receivable-negative convention in O(1)."""
    return -cost.net_cash_change_vnd
