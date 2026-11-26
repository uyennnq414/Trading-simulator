"""Deterministic, read-only explanations for persisted simulation events."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import ClassVar, Literal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from trading_simulator.config.settings import ConfigError
from trading_simulator.core.finance.buying_power import BuyingPowerManager
from trading_simulator.data.database.models import (
    CashBalance,
    Execution,
    MarketLiquidityPool,
    Order,
    OrderEvent,
    PortfolioPosition,
    PortfolioSnapshot,
    RiskAssessment,
    SettlementObligation,
    SimulationAccount,
)
from trading_simulator.finance.policies.policy_manager import PolicyManager
from trading_simulator.services.portfolio_service import PortfolioService

ExplanationStatus = Literal["AVAILABLE", "UNAVAILABLE", "BLOCKED"]


@dataclass(frozen=True, slots=True)
class Explanation:
    event_code: str
    title: str
    content: str
    reason: str | None
    metrics: Mapping[str, object] = field(default_factory=dict)
    sources: tuple[str, ...] = ()
    status: ExplanationStatus = "AVAILABLE"


class ExplanationEngine:
    """Build static Vietnamese explanations from scoped persisted facts.

    Database work is bounded per operation: order history is limited to the most
    recent 100 events, while entity explanations use indexed identifiers and
    session/account predicates. No method writes or updates simulator state.
    """

    _MESSAGES: ClassVar[dict[str, tuple[str, str]]] = {
        "ORDER_REJECTED_CASH": (
            "Lệnh bị từ chối do sức mua",
            "Hệ thống ghi nhận lệnh bị từ chối do điều kiện sức mua.",
        ),
        "ORDER_REJECTED_LOT": (
            "Lệnh bị từ chối do quy tắc lô",
            "Hệ thống ghi nhận lệnh không đáp ứng quy tắc lô đang áp dụng.",
        ),
        "PARTIAL_FILL": (
            "Lệnh khớp một phần",
            "Một phần khối lượng lệnh đã khớp; trạng thái hiện tại được lấy từ Order.",
        ),
        "FILL": (
            "Lệnh đã khớp",
            "Execution mô phỏng ghi nhận khối lượng đã khớp.",
        ),
        "CANCELLED": (
            "Lệnh đã hủy",
            "Order History ghi nhận sự kiện hủy lệnh.",
        ),
        "CANCELED": (
            "Lệnh đã hủy",
            "Order History ghi nhận sự kiện hủy lệnh.",
        ),
        "MARGIN_CALL": (
            "Cảnh báo ký quỹ",
            "Risk Assessment ghi nhận trạng thái margin. Đây là nội dung giáo dục; không phát sinh thanh lý.",
        ),
        "SETTLEMENT_POSTED": (
            "Nghĩa vụ settlement đã ghi nhận",
            "Trạng thái và ngày đến hạn được đọc từ Settlement Obligation.",
        ),
    }
    _STATUS_TITLES: ClassVar[dict[str, str]] = {
        "NEW": "Lệnh mới",
        "ACCEPTED": "Lệnh được tiếp nhận",
        "OPEN": "Lệnh đang chờ khớp",
        "PARTIALLY_FILLED": "Lệnh khớp một phần",
        "FILLED": "Lệnh khớp toàn bộ",
        "CANCELLED": "Lệnh đã hủy",
        "REJECTED": "Lệnh bị từ chối",
        "EXPIRED": "Lệnh hết hiệu lực",
        "PENDING": "Lệnh đang chờ xử lý",
        "CANCEL_REQUESTED": "Đã yêu cầu hủy lệnh",
        "CANCELED": "Lệnh đã hủy",
    }

    def __init__(self, session: Session | None = None) -> None:
        self._session = session

    def explain(self, event_code: str, details: Mapping[str, object] | None = None) -> str:
        """Keep the original deterministic text-only API for static templates."""
        template = self._MESSAGES.get(event_code)
        if template is None:
            return f"Sự kiện mô phỏng {event_code} chưa có mẫu giải thích."
        return template[1]

    def explain_order_history(
        self, session_id: UUID, account_id: UUID, order_id: UUID, *, limit: int = 100
    ) -> tuple[Explanation, ...]:
        """Explain one order and its latest events in O(log N + K) with K <= 100."""
        session = self._require_session()
        if limit < 1 or limit > 100:
            raise ValueError("limit must be between 1 and 100.")
        self._require_scope(session_id, account_id)
        order = session.execute(
            select(Order).join(
                SimulationAccount,
                SimulationAccount.account_id == Order.account_id,
            ).where(
                Order.order_id == order_id,
                Order.account_id == account_id,
                SimulationAccount.simulation_session_id == session_id,
            )
        ).scalar_one_or_none()
        if order is None:
            return (self._unavailable("ORDER_UNAVAILABLE", "Không tìm thấy lệnh trong phạm vi mô phỏng đã chọn."),)

        events = session.execute(
            select(OrderEvent)
            .where(OrderEvent.order_id == order_id)
            .order_by(OrderEvent.occurred_at.desc(), OrderEvent.event_id.desc())
            .limit(limit)
        ).scalars().all()
        metrics: dict[str, object] = {
            "order_id": str(order.order_id),
            "symbol": order.symbol,
            "side": order.side,
            "order_type": order.order_type,
            "quantity": order.quantity,
            "executed_quantity": order.executed_quantity,
            "status": order.status,
        }
        order_reason = self._order_reason(events, order.status)
        missing_terminal_reason = (
            order.status in {"REJECTED", "CANCELLED", "CANCELED"}
            and order_reason == "ORDER_REASON_NOT_RECORDED"
        )
        results = [
            Explanation(
                event_code=f"ORDER_{order.status}",
                title=self._STATUS_TITLES.get(order.status, "Trạng thái lệnh"),
                content=self._order_status_text(order.status, order.quantity, order.executed_quantity),
                reason=order_reason,
                metrics=metrics,
                sources=("orders", "order_events"),
                status="UNAVAILABLE" if missing_terminal_reason else "AVAILABLE",
            )
        ]
        for event in events:
            event_reason = self._payload_reason(event.payload)
            event_status: ExplanationStatus = "AVAILABLE"
            if event.event_type in {
                "REJECTED", "ORDER_REJECTED_CASH", "ORDER_REJECTED_LOT",
                "CANCELLED", "CANCELED",
            } and event_reason is None:
                event_reason = "EVENT_REASON_NOT_RECORDED"
                event_status = "UNAVAILABLE"
            title, content = self._MESSAGES.get(
                event.event_type,
                ("Sự kiện lệnh", f"Order History ghi nhận sự kiện {event.event_type}."),
            )
            results.append(
                Explanation(
                    event_code=event.event_type,
                    title=title,
                    content=content,
                    reason=event_reason,
                    metrics={**metrics, "occurred_at": event.occurred_at.isoformat()},
                    sources=("order_events",),
                    status=event_status,
                )
            )
        return tuple(results)

    def explain_execution(
        self, session_id: UUID, account_id: UUID, execution_id: UUID
    ) -> Explanation:
        """Explain one execution and its recorded settlement costs in O(log N)."""
        session = self._require_session()
        self._require_scope(session_id, account_id)
        row = session.execute(
            select(Execution, SettlementObligation, MarketLiquidityPool.source)
            .join(
                SimulationAccount,
                SimulationAccount.account_id == Execution.account_id,
            )
            .outerjoin(
                SettlementObligation,
                SettlementObligation.execution_id == Execution.execution_id,
            )
            .outerjoin(
                MarketLiquidityPool,
                MarketLiquidityPool.pool_id == Execution.liquidity_pool_id,
            )
            .where(
                Execution.execution_id == execution_id,
                Execution.account_id == account_id,
                SimulationAccount.simulation_session_id == session_id,
            )
        ).one_or_none()
        if row is None:
            return self._unavailable("EXECUTION_UNAVAILABLE", "Không tìm thấy execution trong phạm vi mô phỏng đã chọn.")
        execution, obligation, source = row
        metrics: dict[str, object] = {
            "execution_id": str(execution.execution_id),
            "symbol": execution.symbol,
            "price_vnd": execution.price,
            "quantity": execution.quantity,
            "executed_at": execution.executed_at.isoformat(),
            "market_data_source": source,
        }
        if obligation is None:
            return Explanation(
                event_code="EXECUTION_RECORDED",
                title="Execution mô phỏng",
                content="Giá và khối lượng lấy từ Execution; chưa có Settlement Obligation để xác nhận phí và thuế.",
                reason="SETTLEMENT_COSTS_UNAVAILABLE",
                metrics=metrics,
                sources=("executions",),
                status="UNAVAILABLE",
            )
        if source is None:
            missing_source = True
        else:
            missing_source = False
        metrics.update(
            {
                "gross_value_vnd": obligation.gross_value_vnd,
                "fee_vnd": obligation.fee_vnd,
                "tax_vnd": obligation.tax_vnd,
                "net_value_vnd": obligation.net_value_vnd,
                "settlement_id": str(obligation.settlement_id),
            }
        )
        return Explanation(
            event_code="EXECUTION_RECORDED",
            title="Execution mô phỏng",
            content="Giá, khối lượng, phí và thuế là các giá trị đã ghi nhận; engine không tính lại phí hoặc thuế.",
            metrics=metrics,
            sources=("executions", "settlement_obligations", "market_liquidity_pools"),
            reason=("MARKET_DATA_SOURCE_NOT_RECORDED" if missing_source else None),
            status="UNAVAILABLE" if missing_source else "AVAILABLE",
        )

    def explain_buying_power(
        self,
        session_id: UUID,
        account_id: UUID,
        *,
        rejected_order_id: UUID | None = None,
    ) -> Explanation:
        """Reuse the existing read-only buying-power manager and recorded rejection."""
        session = self._require_session()
        self._require_scope(session_id, account_id)
        balance = session.get(CashBalance, account_id)
        if balance is None:
            return self._unavailable("BUYING_POWER_UNAVAILABLE", "Không có Cash Projection cho tài khoản.")
        buying_power = BuyingPowerManager(session).current(account_id)
        reason = None
        sources = ["cash_balances", "buying_power_manager"]
        if rejected_order_id is not None:
            event = session.execute(
                select(OrderEvent)
                .join(Order, Order.order_id == OrderEvent.order_id)
                .where(
                    Order.order_id == rejected_order_id,
                    Order.account_id == account_id,
                    OrderEvent.event_type.in_(("REJECTED", "ORDER_REJECTED_CASH")),
                )
                .order_by(OrderEvent.occurred_at.desc(), OrderEvent.event_id.desc())
                .limit(1)
            ).scalar_one_or_none()
            if event is not None:
                reason = self._payload_reason(event.payload)
                sources.append("order_events")
        return Explanation(
            event_code="BUYING_POWER_SNAPSHOT",
            title="Sức mua hiện tại",
            content="Số dư khả dụng và sức mua được lấy từ projection và BuyingPowerManager hiện có.",
            reason=reason or (
                "REJECTION_REASON_NOT_RECORDED" if rejected_order_id is not None else None
            ),
            metrics={
                "cash_balance_vnd": balance.balance_vnd,
                "reserved_cash_vnd": balance.reserved_vnd + balance.order_reserved_vnd,
                "available_cash_vnd": buying_power.available_cash_vnd,
                "available_margin_vnd": buying_power.available_margin_vnd,
                "buying_power_vnd": buying_power.total_vnd,
            },
            sources=tuple(sources),
            status=(
                "UNAVAILABLE"
                if rejected_order_id is not None and reason is None
                else "AVAILABLE"
            ),
        )

    def explain_settlement(
        self, session_id: UUID, account_id: UUID, settlement_id: UUID
    ) -> Explanation:
        """Explain one stored settlement obligation without deriving a calendar."""
        session = self._require_session()
        self._require_scope(session_id, account_id)
        row = session.execute(
            select(SettlementObligation, Execution.executed_at, Execution.price)
            .join(Execution, Execution.execution_id == SettlementObligation.execution_id)
            .join(
                SimulationAccount,
                SimulationAccount.account_id == SettlementObligation.account_id,
            )
            .where(
                SettlementObligation.settlement_id == settlement_id,
                SettlementObligation.account_id == account_id,
                SimulationAccount.simulation_session_id == session_id,
            )
        ).one_or_none()
        if row is None:
            return self._unavailable("SETTLEMENT_UNAVAILABLE", "Không tìm thấy nghĩa vụ trong phạm vi mô phỏng đã chọn.")
        obligation, executed_at, price = row
        try:
            policy = PolicyManager(session).get_policy(
                obligation.profile_id, as_of=obligation.trade_date
            )
            policy_reason = None
        except ConfigError:
            policy = None
            policy_reason = "SETTLEMENT_POLICY_UNAVAILABLE"
        metrics: dict[str, object] = {
            "settlement_id": str(obligation.settlement_id),
            "execution_at": executed_at.isoformat(),
            "symbol": obligation.symbol,
            "side": obligation.side,
            "quantity": obligation.quantity,
            "execution_price_vnd": price,
            "gross_value_vnd": obligation.gross_value_vnd,
            "fee_vnd": obligation.fee_vnd,
            "tax_vnd": obligation.tax_vnd,
            "net_value_vnd": obligation.net_value_vnd,
            "status": obligation.status,
            "trade_date": obligation.trade_date.isoformat(),
            "due_date": obligation.due_date.isoformat() if obligation.due_date else None,
            "calendar_version": obligation.calendar_version,
            "cash_settlement_business_days": (
                policy.cash_settlement_business_days if policy is not None else None
            ),
            "securities_settlement_business_days": (
                policy.securities_settlement_business_days if policy is not None else None
            ),
            "cash_funded_vnd": obligation.cash_funded_vnd,
            "margin_funded_vnd": obligation.margin_funded_vnd,
        }
        return Explanation(
            event_code="SETTLEMENT_OBLIGATION",
            title="Nghĩa vụ thanh toán",
            content="Nghĩa vụ theo chu kỳ T+2 đã cấu hình; ngày đến hạn, trạng thái và giá trị chờ được đọc từ obligation đã lưu. Không tính lại lịch.",
            reason=(
                "SETTLEMENT_DATE_UNAVAILABLE"
                if obligation.due_date is None
                else policy_reason
            ),
            metrics=metrics,
            sources=("settlement_obligations", "executions"),
            status=(
                "UNAVAILABLE"
                if obligation.due_date is None or policy is None
                else "AVAILABLE"
            ),
        )

    def explain_portfolio_snapshot(
        self, session_id: UUID, account_id: UUID, snapshot_id: UUID
    ) -> Explanation:
        """Explain persisted NAV components and holdings from one scoped snapshot."""
        session = self._require_session()
        self._require_scope(session_id, account_id)
        snapshot = session.execute(
            select(PortfolioSnapshot)
            .join(
                SimulationAccount,
                SimulationAccount.account_id == PortfolioSnapshot.account_id,
            )
            .where(
                PortfolioSnapshot.snapshot_id == snapshot_id,
                PortfolioSnapshot.account_id == account_id,
                SimulationAccount.simulation_session_id == session_id,
            )
        ).scalar_one_or_none()
        if snapshot is None:
            return self._unavailable("PORTFOLIO_SNAPSHOT_UNAVAILABLE", "Không tìm thấy snapshot trong phạm vi mô phỏng đã chọn.")
        return Explanation(
            event_code="PORTFOLIO_SNAPSHOT",
            title="Snapshot danh mục",
            content="NAV và các thành phần được đọc nguyên trạng từ snapshot đã lưu; giá vốn và cơ cấu vị thế chỉ phản ánh dữ liệu snapshot.",
            reason=None,
            metrics={
                "snapshot_at": snapshot.snapshot_at.isoformat(),
                "source": snapshot.source,
                "cash_vnd": snapshot.cash_vnd,
                "securities_vnd": snapshot.securities_vnd,
                "receivables_vnd": snapshot.receivables_vnd,
                "payables_vnd": snapshot.payables_vnd,
                "margin_debt_vnd": snapshot.margin_debt_vnd,
                "cash_advance_liability_vnd": snapshot.cash_advance_liability_vnd,
                "nav_vnd": snapshot.nav_vnd,
                "positions": snapshot.positions,
            },
            sources=("portfolio_snapshots",),
        )

    def explain_position(
        self, session_id: UUID, account_id: UUID, symbol: str
    ) -> Explanation:
        """Explain one account security projection with a unique-key lookup."""
        session = self._require_session()
        self._require_scope(session_id, account_id)
        position = session.execute(
            select(PortfolioPosition)
            .join(
                SimulationAccount,
                SimulationAccount.account_id == PortfolioPosition.account_id,
            )
            .where(
                PortfolioPosition.account_id == account_id,
                PortfolioPosition.symbol == symbol.upper(),
                SimulationAccount.simulation_session_id == session_id,
            )
        ).scalar_one_or_none()
        if position is None:
            return self._unavailable(
                "POSITION_UNAVAILABLE",
                "Không tìm thấy vị thế trong phạm vi mô phỏng đã chọn.",
            )
        return Explanation(
            event_code="PORTFOLIO_POSITION",
            title="Vị thế chứng khoán",
            content="Số lượng và giá vốn lấy từ Securities Projection hiện tại; engine không tính lại giá vốn.",
            reason=None,
            metrics={
                "symbol": position.symbol,
                "settled_quantity": position.quantity,
                "pending_quantity": position.pending_quantity,
                "pending_delivery_quantity": position.pending_delivery_quantity,
                "reserved_quantity": position.reserved_quantity,
                "average_cost": position.average_cost,
                "updated_at": position.updated_at.isoformat(),
            },
            sources=("portfolio_positions",),
        )

    def explain_risk_assessment(
        self, session_id: UUID, account_id: UUID, assessment_id: UUID
    ) -> Explanation:
        """Explain a persisted margin assessment without reconstructing its threshold."""
        session = self._require_session()
        self._require_scope(session_id, account_id)
        assessment = session.execute(
            select(RiskAssessment)
            .join(
                SimulationAccount,
                SimulationAccount.account_id == RiskAssessment.account_id,
            )
            .where(
                RiskAssessment.assessment_id == assessment_id,
                RiskAssessment.account_id == account_id,
                SimulationAccount.simulation_session_id == session_id,
            )
        ).scalar_one_or_none()
        if assessment is None:
            return self._unavailable("RISK_ASSESSMENT_UNAVAILABLE", "Không tìm thấy Risk Assessment trong phạm vi mô phỏng đã chọn.")
        try:
            policy = PolicyManager(session).get_policy(
                assessment.profile_id, as_of=assessment.assessed_at.date()
            )
            reason = None
        except ConfigError:
            policy = None
            reason = "MARGIN_POLICY_UNAVAILABLE"
        if reason is None and assessment.status not in {"NORMAL", "WARNING"}:
            reason = "ASSESSMENT_CAUSE_NOT_RECORDED"
        return Explanation(
            event_code="MARGIN_RISK_ASSESSMENT",
            title="Đánh giá ký quỹ",
            content="Tỷ lệ và trạng thái lấy từ Risk Assessment; ngưỡng lấy từ policy áp dụng. Nghĩa vụ bổ sung ký quỹ phải căn cứ yêu cầu đã ghi nhận. Hệ thống chỉ giải thích cảnh báo; Force Sell Execution = DISABLED, trạng thái cảnh báo = EDUCATIONAL_ONLY.",
            reason=reason,
            metrics={
                "margin_ratio": assessment.margin_ratio,
                "maintenance_margin_ratio": (
                    policy.maintenance_margin_ratio if policy is not None else None
                ),
                "force_sell_threshold": (
                    policy.force_sell_threshold if policy is not None else None
                ),
                "status": assessment.status,
                "eligible_collateral_vnd": assessment.eligible_collateral_vnd,
                "debt_vnd": assessment.debt_vnd,
                "additional_margin_requirement_vnd": None,
                "additional_margin_reason": "NOT_RECORDED_IN_RISK_ASSESSMENT",
                "asset_processing_risk": assessment.status,
                "assessed_at": assessment.assessed_at.isoformat(),
                "profile_id": assessment.profile_id,
                "policy_version": assessment.policy_version,
                "force_sell_execution": "DISABLED",
                "warning_mode": "EDUCATIONAL_ONLY",
            },
            sources=("risk_assessments",),
            status=(
                "AVAILABLE"
                if policy is not None and assessment.status in {"NORMAL", "WARNING"}
                else "UNAVAILABLE"
            ),
        )

    def explain_analytics(
        self,
        session_id: UUID,
        account_id: UUID,
        analytics_response: object,
    ) -> tuple[Explanation, ...]:
        """Explain already-computed analytics without recalculating any metric."""
        self._require_scope(session_id, account_id)
        if hasattr(analytics_response, "model_dump"):
            payload = analytics_response.model_dump(mode="python")
        elif isinstance(analytics_response, Mapping):
            payload = analytics_response
        else:
            return (self._unavailable("ANALYTICS_INPUT_INVALID", "Dữ liệu Analytics không có định dạng được hỗ trợ."),)
        if (
            str(payload.get("session_id")) != str(session_id)
            or str(payload.get("account_id")) != str(account_id)
        ):
            return (
                self._unavailable(
                    "ANALYTICS_SCOPE_MISMATCH",
                    "Dữ liệu Analytics không thuộc session/account đã chọn.",
                ),
            )

        explanations: list[Explanation] = []
        metric_fields = (
            "nav_change_vnd",
            "maximum_drawdown_vnd",
            "maximum_drawdown_rate",
            "benchmark_return",
            "portfolio_return",
            "cumulative_return",
            "excess_return",
            "annualized_return",
            "volatility",
            "calmar_ratio",
        )
        titles = {
            "nav_change_vnd": "Biến động NAV",
            "maximum_drawdown_vnd": "Mức giảm NAV lớn nhất",
            "maximum_drawdown_rate": "Tỷ lệ giảm NAV lớn nhất",
            "benchmark_return": "Benchmark Return",
            "portfolio_return": "Portfolio Return",
            "cumulative_return": "Cumulative Return",
            "excess_return": "Excess Return",
            "annualized_return": "Annualized Return",
            "volatility": "Annualized Volatility",
            "calmar_ratio": "Calmar Ratio",
        }
        for field_name in metric_fields:
            value = payload.get(field_name)
            if field_name in {
                "maximum_drawdown_vnd", "maximum_drawdown_rate", "benchmark_return",
                "portfolio_return", "cumulative_return", "excess_return",
                "annualized_return", "volatility", "calmar_ratio",
            }:
                if hasattr(value, "model_dump"):
                    value = value.model_dump(mode="python")
            if field_name in {"volatility", "annualized_return", "calmar_ratio"}:
                risk_metrics = payload.get("risk_metrics", {})
                value = (
                    risk_metrics.get(field_name, {})
                    if isinstance(risk_metrics, Mapping)
                    else {}
                )
            status = value.get("status") if isinstance(value, Mapping) else None
            reason = value.get("reason") if isinstance(value, Mapping) else None
            metric_value = value.get("value") if isinstance(value, Mapping) else value
            if field_name == "nav_change_vnd":
                status = self._enum_text(payload.get("nav_change_status"))
                reason = payload.get("nav_change_unavailable_reason")
            if status not in {"AVAILABLE", "UNAVAILABLE", "BLOCKED"}:
                status = "UNAVAILABLE"
                reason = reason or "METRIC_NOT_PRESENT"
            explanations.append(
                Explanation(
                    event_code=f"ANALYTICS_{field_name.upper()}",
                    title=titles[field_name],
                    content=self._analytics_text(field_name, status, metric_value),
                    reason=reason,
                    metrics={"value": metric_value, "status": status},
                    sources=("analytics_response",),
                    status=status,
                )
            )
        for section_name in ("risk_metrics", "attribution"):
            section = payload.get(section_name)
            if hasattr(section, "model_dump"):
                section = section.model_dump(mode="python")
            if not isinstance(section, Mapping):
                continue
            for metric_name, metric in section.items():
                if hasattr(metric, "model_dump"):
                    metric = metric.model_dump(mode="python")
                if not isinstance(metric, Mapping):
                    continue
                status = self._enum_text(metric.get("status")) or "UNAVAILABLE"
                if status not in {"AVAILABLE", "UNAVAILABLE", "BLOCKED"}:
                    status = "UNAVAILABLE"
                explanations.append(
                    Explanation(
                        event_code=f"ANALYTICS_{section_name.upper()}_{metric_name.upper()}",
                        title=f"Analytics: {metric_name.replace('_', ' ').title()}",
                        content=self._analytics_text(
                            metric_name,
                            status,
                            metric.get("value", metric.get("values")),
                        ),
                        reason=metric.get("reason"),
                        metrics=dict(metric),
                        sources=("analytics_response",),
                        status=status,
                    )
                )
        return tuple(explanations)

    def _require_scope(self, session_id: UUID, account_id: UUID) -> None:
        try:
            PortfolioService(self._require_session()).require_account_scope(
                session_id,
                account_id,
                database_session=self._require_session(),
                allowed_session_statuses=("ACTIVE", "ARCHIVED"),
            )
        except ConfigError as exc:
            raise LookupError("Session or account is unavailable in this scope.") from exc

    def _require_session(self) -> Session:
        if self._session is None:
            raise RuntimeError("A database session is required for data-backed explanations.")
        return self._session

    @staticmethod
    def _order_status_text(status: str, quantity: int, executed: int) -> str:
        if status == "PARTIALLY_FILLED":
            return f"Đã khớp {executed} trên {quantity}; trạng thái lấy từ Order."
        if status == "FILLED":
            return f"Đã khớp đủ {executed} trên {quantity}; trạng thái lấy từ Order."
        if status in {"CANCELLED", "CANCELED"}:
            return "Order hiện ở trạng thái hủy; lý do chỉ được nêu nếu Order History đã lưu."
        return f"Trạng thái hiện tại là {status}, theo Order đã lưu."

    @staticmethod
    def _order_reason(events: list[OrderEvent], status: str) -> str | None:
        for event in events:
            if status == "REJECTED" and event.event_type not in {
                "REJECTED", "ORDER_REJECTED_CASH", "ORDER_REJECTED_LOT"
            }:
                continue
            if status in {"CANCELLED", "CANCELED"} and event.event_type not in {
                "CANCELLED", "CANCELED", "CANCEL_REQUESTED"
            }:
                continue
            reason = ExplanationEngine._payload_reason(event.payload)
            if reason:
                return reason
        if status in {"REJECTED", "CANCELLED", "CANCELED"}:
            return "ORDER_REASON_NOT_RECORDED"
        return None

    @staticmethod
    def _payload_reason(payload: object) -> str | None:
        if not isinstance(payload, Mapping):
            return None
        for key in ("reason", "rejection_reason", "message", "error"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return None

    @staticmethod
    def _enum_text(value: object) -> str | None:
        return getattr(value, "value", value) if value is not None else None

    @staticmethod
    def _analytics_text(field_name: str, status: str, value: object) -> str:
        if status == "BLOCKED":
            return "Chỉ tiêu đang BLOCKED theo trạng thái Analytics đã cung cấp."
        if status == "UNAVAILABLE":
            return "Chỉ tiêu hiện UNAVAILABLE theo dữ liệu Analytics đã cung cấp."
        if field_name == "nav_change_vnd":
            return "NAV Change là chênh lệch NAV; không đồng nghĩa với lợi nhuận đầu tư."
        if field_name == "benchmark_return":
            return "Benchmark Return được đọc nguyên trạng từ Analytics; không suy ra Portfolio Return."
        return "Giá trị và trạng thái được đọc nguyên trạng từ Analytics, không tính lại."

    @staticmethod
    def _unavailable(event_code: str, reason: str) -> Explanation:
        return Explanation(
            event_code=event_code,
            title="Không có dữ liệu giải thích",
            content="Không thể giải thích sự kiện nếu không có bản ghi trong phạm vi mô phỏng đã chọn.",
            reason=reason,
            metrics={},
            sources=(),
            status="UNAVAILABLE",
        )
