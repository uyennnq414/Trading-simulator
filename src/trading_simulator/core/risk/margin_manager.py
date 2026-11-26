from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from trading_simulator.finance.policies.policy_manager import SimulationPolicy


class MarginStatus(StrEnum):
    NORMAL = "NORMAL"
    MARGIN_CALL = "MARGIN_CALL"
    FORCE_SELL = "FORCE_SELL"


@dataclass(frozen=True, slots=True)
class MarginAssessment:
    eligible_collateral_vnd: int
    debt_vnd: int
    ratio: Decimal
    status: MarginStatus


class MarginManager:
    """Apply profile-defined collateral haircuts and margin thresholds."""

    @staticmethod
    def eligible_collateral(
        *,
        cash_vnd: int,
        positions: tuple[tuple[str, int, int], ...],
        policy: SimulationPolicy,
    ) -> int:
        """Value holdings with configured haircuts in O(P) for P supplied positions."""
        if cash_vnd < 0:
            raise ValueError("Cash collateral cannot be negative.")
        collateral = Decimal(cash_vnd)
        for symbol, quantity, price_vnd in positions:
            if quantity < 0 or price_vnd < 0:
                raise ValueError("Collateral quantity and price cannot be negative.")
            group = policy.collateral_groups.get(symbol.upper(), "INELIGIBLE")
            haircut = policy.collateral_haircuts[group]
            collateral += Decimal(quantity * price_vnd) * (Decimal(1) - haircut)
        return policy.round_vnd(collateral)

    @staticmethod
    def assess(
        eligible_collateral_vnd: int, debt_vnd: int, policy: SimulationPolicy
    ) -> MarginAssessment:
        if eligible_collateral_vnd < 0 or debt_vnd < 0:
            raise ValueError("Collateral and margin debt cannot be negative.")
        if eligible_collateral_vnd == 0:
            ratio = Decimal(1) if debt_vnd == 0 else Decimal(0)
        else:
            ratio = Decimal(eligible_collateral_vnd - debt_vnd) / Decimal(
                eligible_collateral_vnd
            )
        if ratio <= policy.force_sell_threshold:
            status = MarginStatus.FORCE_SELL
        elif ratio < policy.maintenance_margin_ratio:
            status = MarginStatus.MARGIN_CALL
        else:
            status = MarginStatus.NORMAL
        return MarginAssessment(eligible_collateral_vnd, debt_vnd, ratio, status)

    @staticmethod
    def maximum_debt_vnd(eligible_collateral_vnd: int, policy: SimulationPolicy) -> int:
        if eligible_collateral_vnd < 0:
            raise ValueError("Eligible collateral cannot be negative.")
        margin_cap = min(
            policy.maximum_loan_ratio,
            Decimal(1) - policy.initial_margin_ratio,
        )
        return policy.round_vnd(Decimal(eligible_collateral_vnd) * margin_cap)

    @staticmethod
    def daily_interest_vnd(debt_vnd: int, policy: SimulationPolicy) -> int:
        if debt_vnd < 0:
            raise ValueError("Margin debt cannot be negative.")
        return policy.round_vnd(
            Decimal(debt_vnd)
            * (
                policy.margin_interest_rate
                / Decimal(policy.margin_interest_day_count)
            )
        )
