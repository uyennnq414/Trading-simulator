from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from trading_simulator.data.database.connection import get_db
from trading_simulator.data.database.models import SimulationAccount, SimulationSession
from trading_simulator.config.settings import get_settings
from trading_simulator.finance.policies.policy_manager import PolicyManager
from trading_simulator.services.analytics_service import (
    AnalyticsScopeError,
    AnalyticsService,
    AnalyticsSnapshotPage,
    AnalyticsVisualizations,
    AllocationMetric,
    AttributionAvailability,
    DrawdownMetric,
    ReturnMetric,
    MetricAvailability,
    VisualizationSeries,
)

router = APIRouter(prefix="/analytics", tags=["analytics"])
DatabaseSession = Annotated[Session, Depends(get_db)]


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
        portfolio_return=ReturnMetric(value=None, status=None, reason=None),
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
            stock_concentration=VisualizationSeries(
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
                    "execution_count", "closed_trade_count",
                    "incomplete_episode_count", "period_trading_pnl", "average_holding_period",
                )
            },
            asset_allocation=AllocationMetric(
                status="BLOCKED", reason="REQUEST_UNAVAILABLE", values={}
            ),
            stock_concentration=AllocationMetric(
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
            {
                "name": "include_execution", "in": "query", "required": False,
                "schema": {"type": "boolean", "default": True},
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
    """Return one bounded snapshot page with full-period NAV and execution metrics."""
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
        include_execution = one("include_execution", default="true")
        if include_execution not in {"true", "false"}:
            raise ValueError("include_execution must be true or false.")
        if limit is None or not limit.isdecimal():
            raise ValueError("limit must be an integer.")
        historical = getattr(request.app.state, "historical_adapter", None)
        selected_source = get_settings().market_data_source
        scope_date = historical.trading_date if historical is not None else datetime.now(UTC).date()
        allowed = session.scalar(select(SimulationAccount.account_id).join(
            SimulationSession, SimulationSession.simulation_session_id == SimulationAccount.simulation_session_id,
        ).where(
            SimulationAccount.account_id == account_id, SimulationAccount.simulation_session_id == session_id,
            PolicyManager.source_session_filter(scope_date, selected_source),
        ))
        if allowed is None:
            raise AnalyticsScopeError("Simulation account not found.")
        if historical is not None:
            if parsed_end.utcoffset() is not None:
                parsed_end = min(parsed_end, historical.now() + timedelta(microseconds=1))
        page = AnalyticsService(session).snapshot_history(
            session_id,
            account_id,
            period_start=parsed_start,
            period_end=parsed_end,
            limit=int(limit),
            cursor=cursor,
            include_execution=include_execution == "true",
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
