"""Education-only margin alerts. This module never creates orders or posts ledger entries."""

from dataclasses import dataclass
from decimal import Decimal

from trading_simulator.core.risk.margin_manager import MarginAssessment, MarginManager, MarginStatus
from trading_simulator.finance.policies.policy_manager import SimulationPolicy

FORCE_SELL_EXECUTION_STATUS = "DISABLED"
MARGIN_WARNING_STATUS = "EDUCATIONAL_ONLY"


@dataclass(frozen=True, slots=True)
class MarginWarning:
    status: MarginStatus
    ratio: Decimal
    configured_maintenance_ratio: Decimal
    configured_force_sell_threshold: Decimal
    title: str
    explanation: str
    force_sell_execution_status: str = FORCE_SELL_EXECUTION_STATUS
    warning_status: str = MARGIN_WARNING_STATUS


@dataclass(frozen=True, slots=True)
class DownsideScenario:
    decline_percent: Decimal
    market_value_before_vnd: int
    market_value_after_vnd: int
    market_value_change_vnd: int
    assessment: MarginAssessment


class ForceSellEducation:
    """Produce warning copy and hypothetical price scenarios from configured policy only."""

    @staticmethod
    def warning(assessment: MarginAssessment, policy: SimulationPolicy) -> MarginWarning:
        """Map one assessment in O(1); no order, ledger or balance mutation is possible."""
        if assessment.status == MarginStatus.NORMAL:
            title = "Tỷ lệ margin đang trong ngưỡng cấu hình."
            explanation = "Tiếp tục theo dõi tỷ lệ theo policy tài khoản đang áp dụng."
        elif assessment.status == MarginStatus.MARGIN_CALL:
            title = "Cảnh báo: tỷ lệ margin thấp hơn ngưỡng duy trì."
            explanation = (
                "Người học cần xem lại policy và nghĩa vụ bổ sung ký quỹ với đơn vị cung cấp dịch vụ. "
                "Simulator không tự tính số tiền yêu cầu hoặc thay đổi tài sản."
            )
        else:
            title = "Cảnh báo giáo dục: tỷ lệ đã chạm ngưỡng force-sell cấu hình."
            explanation = (
                "Tài khoản có thể đối mặt nguy cơ xử lý tài sản theo thỏa thuận/policy áp dụng. "
                "Đây chỉ là cảnh báo mô phỏng; không tạo lệnh bán hoặc thanh lý."
            )
        return MarginWarning(
            status=assessment.status,
            ratio=assessment.ratio,
            configured_maintenance_ratio=policy.maintenance_margin_ratio,
            configured_force_sell_threshold=policy.force_sell_threshold,
            title=title,
            explanation=explanation,
        )

    @staticmethod
    def downside_scenario(
        *, cash_vnd: int, debt_vnd: int,
        positions: tuple[tuple[str, int, int], ...],
        decline_percent: Decimal, policy: SimulationPolicy,
    ) -> DownsideScenario:
        """Revalue positions after a decline in O(P), returning a hypothetical assessment only."""
        decline = Decimal(decline_percent)
        if decline < 0 or decline > 100:
            raise ValueError("Decline percent must be between zero and 100.")
        before = 0
        shocked: list[tuple[str, int, int]] = []
        for symbol, quantity, price in positions:
            if quantity < 0 or price < 0:
                raise ValueError("Position quantity and price cannot be negative.")
            before += quantity * price
            shocked_price = policy.round_vnd(
                Decimal(price) * (Decimal(1) - decline / Decimal(100))
            )
            shocked.append((symbol, quantity, shocked_price))
        after = sum(quantity * price for _, quantity, price in shocked)
        collateral = MarginManager.eligible_collateral(
            cash_vnd=cash_vnd, positions=tuple(shocked), policy=policy
        )
        assessment = MarginManager.assess(collateral, debt_vnd, policy)
        return DownsideScenario(decline, before, after, after - before, assessment)
