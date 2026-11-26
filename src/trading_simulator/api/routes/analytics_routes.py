from datetime import UTC, datetime, timedelta
from dataclasses import asdict
from decimal import Decimal
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from trading_simulator.data.database.connection import get_db
from trading_simulator.services.analytics_service import (
    AnalyticsScopeError,
    AnalyticsService,
    AnalyticsSnapshotPage,
    AnalyticsVisualizations,
    AllocationMetric,
    AttributionAvailability,
    BenchmarkReturnMetric,
    DrawdownMetric,
    ReturnMetric,
    RiskMetricsDTO,
    MetricAvailability,
    VisualizationSeries,
)

router = APIRouter(prefix="/analytics", tags=["analytics"])
DatabaseSession = Annotated[Session, Depends(get_db)]


@router.get("/sessions/{session_id}/accounts/{account_id}/explanations/{topic}")
def explain_simulation_data(
    session_id: UUID, account_id: UUID, topic: str, session: DatabaseSession,
    record_id: UUID | None = None, symbol: str | None = Query(default=None, max_length=16),
    period_start: datetime | None = None, period_end: datetime | None = None,
) -> dict[str, object]:
    """Expose the existing read-only engine with session/account/source validation."""
    from trading_simulator.api.routes.portfolio_routes import _require_scope
    from trading_simulator.config.settings import ConfigError, get_settings
    from trading_simulator.core.learning.explanation_engine import ExplanationEngine

    _require_scope(session, session_id, account_id, get_settings())
    engine = ExplanationEngine(session)
    if record_id is None and topic in {"order", "execution", "settlement", "snapshot", "risk"}:
        from sqlalchemy import select
        from trading_simulator.data.database.models import Order, Execution, SettlementObligation, PortfolioSnapshot, RiskAssessment
        choices = {
            "order": (Order, Order.order_id, Order.created_at),
            "execution": (Execution, Execution.execution_id, Execution.executed_at),
            "settlement": (SettlementObligation, SettlementObligation.settlement_id, SettlementObligation.created_at),
            "snapshot": (PortfolioSnapshot, PortfolioSnapshot.snapshot_id, PortfolioSnapshot.snapshot_at),
            "risk": (RiskAssessment, RiskAssessment.assessment_id, RiskAssessment.assessed_at),
        }
        model, identifier, timestamp = choices[topic]
        statement = select(identifier).where(model.account_id == account_id)
        if topic == "snapshot":
            statement = statement.where(PortfolioSnapshot.source == get_settings().market_data_source, PortfolioSnapshot.quality_status != "INVALID")
        record_id = session.scalar(statement.order_by(timestamp.desc(), identifier.desc()).limit(1))
        if record_id is None:
            return {"session_id": str(session_id), "account_id": str(account_id), "items": [], "data_status": "UNAVAILABLE"}
    try:
        if topic == "buying-power":
            rows = (engine.explain_buying_power(session_id, account_id),)
        elif topic == "position" and symbol:
            rows = (engine.explain_position(session_id, account_id, symbol.upper()),)
        elif topic == "analytics":
            end = period_end or datetime.now(UTC)
            start = period_start or end - timedelta(days=30)
            page = AnalyticsService(session).snapshot_history(session_id, account_id, period_start=start, period_end=end, limit=100)
            rows = engine.explain_analytics(session_id, account_id, page)
        elif record_id is not None:
            methods = {
                "order": engine.explain_order_history, "execution": engine.explain_execution,
                "settlement": engine.explain_settlement, "snapshot": engine.explain_portfolio_snapshot,
                "risk": engine.explain_risk_assessment,
            }
            if topic not in methods:
                raise HTTPException(status_code=422, detail="Unsupported explanation topic")
            result = methods[topic](session_id, account_id, record_id)
            rows = result if isinstance(result, tuple) else (result,)
        else:
            raise HTTPException(status_code=422, detail="A record identifier is required")
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Data not found in selected scope") from exc
    except (ConfigError, ValueError) as exc:
        raise HTTPException(status_code=409, detail={"status": "UNAVAILABLE", "reason": "EXPLANATION_INPUTS_UNAVAILABLE"}) from exc
    return {"session_id": str(session_id), "account_id": str(account_id), "items": jsonable_encoder([asdict(row) for row in rows], custom_encoder={Decimal: str})}


def _parse_period(value: str | None) -> datetime:
    if value is None:
        raise ValueError("period_start and period_end are required.")
    try:
        return datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("Period values must be ISO-8601 timestamps.") from exc


def _error_response(
    *,
    status_code: int,
    session_id: UUID,
    account_id: UUID,
    period_start: datetime | None,
    period_end: datetime | None,
    message: str,
) -> JSONResponse:
    payload = AnalyticsSnapshotPage(
        session_id=session_id,
        account_id=account_id,
        period_start=period_start,
        period_end=period_end,
        data_status=None,
        data_issues=(),
        snapshot_count=0,
        snapshots=(),
        next_cursor=None,
        error=message,
        beginning_nav=None,
        beginning_snapshot_at=None,
        ending_nav=None,
        ending_snapshot_at=None,
        nav_change_vnd=None,
        nav_change_status=None,
        nav_change_unavailable_reason=None,
        maximum_drawdown_vnd=DrawdownMetric(
            value=None, peak_at=None, trough_at=None,
            status=None, reason=None,
        ),
        maximum_drawdown_rate=DrawdownMetric(
            value=None, peak_at=None, trough_at=None,
            status=None, reason=None,
        ),
        benchmark_return=BenchmarkReturnMetric(
            index_code="VN-INDEX",
            source=None,
            beginning_index=None,
            beginning_index_at=None,
            ending_index=None,
            ending_index_at=None,
            value=None,
            status=None,
            reason=None,
        ),
        portfolio_return=ReturnMetric(value=None, status=None, reason=None),
        cumulative_return=ReturnMetric(value=None, status=None, reason=None),
        excess_return=ReturnMetric(value=None, status=None, reason=None),
        risk_metrics=RiskMetricsDTO(
            volatility=ReturnMetric(value=None, status=None, reason=None),
            annualized_return=ReturnMetric(value=None, status=None, reason=None),
            calmar_ratio=ReturnMetric(value=None, status=None, reason=None),
        ),
        visualizations=AnalyticsVisualizations(
            equity_curve=VisualizationSeries(
                status="UNAVAILABLE", reason="REQUEST_UNAVAILABLE", points=()
            ),
            drawdown_chart=VisualizationSeries(
                status="UNAVAILABLE", reason="REQUEST_UNAVAILABLE", points=()
            ),
            asset_allocation=VisualizationSeries(
                status="BLOCKED", reason="REQUEST_UNAVAILABLE", points=()
            ),
            sector_allocation=VisualizationSeries(
                status="BLOCKED", reason="REQUEST_UNAVAILABLE", points=()
            ),
            stock_concentration=VisualizationSeries(
                status="BLOCKED", reason="REQUEST_UNAVAILABLE", points=()
            ),
            monthly_returns_heatmap=VisualizationSeries(
                status="BLOCKED", reason="REQUEST_UNAVAILABLE", points=()
            ),
            pnl_distribution=VisualizationSeries(
                status="BLOCKED", reason="REQUEST_UNAVAILABLE", points=()
            ),
            sector_performance=VisualizationSeries(
                status="BLOCKED", reason="REQUEST_UNAVAILABLE", points=()
            ),
            benchmark_comparison=VisualizationSeries(
                status="BLOCKED", reason="REQUEST_UNAVAILABLE", points=()
            ),
            trading_cost_breakdown=VisualizationSeries(
                status="BLOCKED", reason="REQUEST_UNAVAILABLE", points=()
            ),
        ),
        attribution=AttributionAvailability(
            **{
                name: MetricAvailability(
                    status="BLOCKED", reason="REQUEST_UNAVAILABLE"
                )
                for name in (
                    "realized_pnl", "unrealized_pnl", "total_pnl",
                    "number_of_trades", "win_rate", "average_profit",
                    "average_loss", "profit_factor", "payoff_ratio", "expectancy",
                    "sector_contribution", "sector_win_rate", "sector_return",
                    "trading_costs", "execution_count", "closed_trade_count",
                    "incomplete_episode_count", "period_trading_pnl",
                    "net_investment_pnl", "average_holding_period",
                )
            },
            asset_allocation=AllocationMetric(
                status="BLOCKED", reason="REQUEST_UNAVAILABLE", values={}
            ),
            stock_concentration=AllocationMetric(
                status="BLOCKED", reason="REQUEST_UNAVAILABLE", values={}
            ),
            sector_allocation=AllocationMetric(
                status="BLOCKED", reason="REQUEST_UNAVAILABLE", values={}
            ),
        ),
    )
    return JSONResponse(status_code=status_code, content=payload.model_dump(mode="json"))


@router.get(
    "/sessions/{session_id}/accounts/{account_id}/performance",
    response_model=AnalyticsSnapshotPage,
    responses={
        404: {"model": AnalyticsSnapshotPage},
        422: {"model": AnalyticsSnapshotPage},
    },
    openapi_extra={
        "parameters": [
            {
                "name": "session_id", "in": "path", "required": True,
                "schema": {"type": "string", "format": "uuid"},
            },
            {
                "name": "account_id", "in": "path", "required": True,
                "schema": {"type": "string", "format": "uuid"},
            },
            {
                "name": "period_start", "in": "query", "required": True,
                "schema": {"type": "string", "format": "date-time"},
            },
            {
                "name": "period_end", "in": "query", "required": True,
                "schema": {"type": "string", "format": "date-time"},
            },
            {
                "name": "limit", "in": "query", "required": False,
                "schema": {"type": "integer", "default": 500, "minimum": 1, "maximum": 5000},
            },
            {
                "name": "cursor", "in": "query", "required": False,
                "schema": {"type": "string"},
            },
        ]
    },
)
def account_performance(
    session_id: UUID,
    account_id: UUID,
    session: DatabaseSession,
    request: Request,
) -> AnalyticsSnapshotPage | JSONResponse:
    """Return one bounded snapshot page with full-period NAV/benchmark metrics."""
    parsed_start: datetime | None = None
    parsed_end: datetime | None = None
    try:
        query = request.query_params

        def one(name: str, *, required: bool = False, default: str | None = None) -> str | None:
            values = query.getlist(name)
            if len(values) > 1 or (required and not values):
                raise ValueError(f"{name} must be provided exactly once.")
            return values[0] if values else default

        parsed_start = _parse_period(one("period_start", required=True))
        parsed_end = _parse_period(one("period_end", required=True))
        limit = one("limit", default="500")
        cursor = one("cursor")
        if limit is None or not limit.isdecimal():
            raise ValueError("limit must be an integer.")
        page = AnalyticsService(session).snapshot_history(
            session_id,
            account_id,
            period_start=parsed_start,
            period_end=parsed_end,
            limit=int(limit),
            cursor=cursor,
        )
        return page
    except AnalyticsScopeError:
        return _error_response(
            status_code=404,
            session_id=session_id,
            account_id=account_id,
            period_start=parsed_start,
            period_end=parsed_end,
            message="Session or account not found for the requested scope.",
        )
    except ValueError as exc:
        return _error_response(
            status_code=422,
            session_id=session_id,
            account_id=account_id,
            period_start=parsed_start,
            period_end=parsed_end,
            message=str(exc),
        )
    except OperationalError:
        session.rollback()
        return _error_response(
            status_code=503,
            session_id=session_id,
            account_id=account_id,
            period_start=parsed_start,
            period_end=parsed_end,
            message="ANALYTICS_SCHEMA_OR_DATA_NOT_AVAILABLE",
        )
