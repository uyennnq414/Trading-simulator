"""Read-only, session-scoped access to portfolio snapshot history."""

from __future__ import annotations

import base64
from bisect import bisect_right
import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation, localcontext
from enum import StrEnum
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict
from sqlalchemy import case, cast, exists, func, literal, select, union_all, or_
from sqlalchemy.orm import aliased
from sqlalchemy.orm import Session
from sqlalchemy.sql.sqltypes import String

from trading_simulator.analytics.benchmark import benchmark_return
from trading_simulator.analytics.performance import nav_change_vnd, portfolio_return
from trading_simulator.analytics.risk_metrics import calculate_maximum_drawdown
from trading_simulator.analytics.visualization_data import (
    normalize_drawdown_chart,
    normalize_equity_curve,
)
from trading_simulator.config.constants import MarketDataSource
from trading_simulator.config.settings import ConfigError
from trading_simulator.data.database.models import (
    CashLedgerEntry,
    Execution,
    ExecutionAccounting,
    ExecutionEpisodeLink,
    LedgerJournal,
    LedgerPosting,
    MarketIndexSnapshot,
    PortfolioSnapshot,
    PositionEpisode,
    Security,
    SimulationAccount,
)
from trading_simulator.services.portfolio_service import PortfolioService
from trading_simulator.finance.policies.trading_calendar import CalendarService


class AnalyticsScopeError(RuntimeError):
    """The requested session/account pair is unavailable within this scope."""


class AnalyticsDataStatus(StrEnum):
    EMPTY = "EMPTY"
    SINGLE_SNAPSHOT = "SINGLE_SNAPSHOT"
    READY = "READY"
    DUPLICATE_TIMESTAMP = "DUPLICATE_TIMESTAMP"
    INVALID_DATA = "INVALID_DATA"


class NavChangeStatus(StrEnum):
    AVAILABLE = "AVAILABLE"
    UNAVAILABLE = "UNAVAILABLE"


class MetricStatus(StrEnum):
    AVAILABLE = "AVAILABLE"
    UNAVAILABLE = "UNAVAILABLE"


class ReturnStatus(StrEnum):
    AVAILABLE = "AVAILABLE"
    UNAVAILABLE = "UNAVAILABLE"
    BLOCKED = "BLOCKED"


class SnapshotDTO(BaseModel):
    model_config = ConfigDict(frozen=True)

    snapshot_id: UUID
    snapshot_at: str
    nav: int | None
    source: str
    snapshot_type: str = "UNKNOWN"
    trading_date: str | None = None
    quality_status: str = "UNKNOWN"
    drawdown_vnd: int | None = None
    drawdown_rate: Decimal | None = None


class VisualizationSeries(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: ReturnStatus
    reason: str | None
    points: tuple[dict[str, Any], ...]


class AnalyticsVisualizations(BaseModel):
    model_config = ConfigDict(frozen=True)

    equity_curve: VisualizationSeries
    drawdown_chart: VisualizationSeries
    asset_allocation: VisualizationSeries
    sector_allocation: VisualizationSeries
    stock_concentration: VisualizationSeries
    monthly_returns_heatmap: VisualizationSeries
    pnl_distribution: VisualizationSeries
    sector_performance: VisualizationSeries
    benchmark_comparison: VisualizationSeries
    trading_cost_breakdown: VisualizationSeries


class RiskMetricsDTO(BaseModel):
    model_config = ConfigDict(frozen=True)

    volatility: ReturnMetric
    annualized_return: ReturnMetric
    calmar_ratio: ReturnMetric


class MetricAvailability(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: ReturnStatus
    reason: str | None
    value: int | Decimal | None = None
    details: dict[str, int | Decimal | str] = {}
    values: dict[str, Decimal | int] = {}


class AllocationMetric(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: ReturnStatus
    reason: str | None
    values: dict[str, Decimal]


class AttributionAvailability(BaseModel):
    model_config = ConfigDict(frozen=True)

    realized_pnl: MetricAvailability
    unrealized_pnl: MetricAvailability
    total_pnl: MetricAvailability
    number_of_trades: MetricAvailability
    win_rate: MetricAvailability
    average_profit: MetricAvailability
    average_loss: MetricAvailability
    profit_factor: MetricAvailability
    payoff_ratio: MetricAvailability
    expectancy: MetricAvailability
    asset_allocation: AllocationMetric
    stock_concentration: AllocationMetric
    sector_allocation: AllocationMetric
    sector_contribution: MetricAvailability
    sector_win_rate: MetricAvailability
    sector_return: MetricAvailability
    trading_costs: MetricAvailability
    execution_count: MetricAvailability
    closed_trade_count: MetricAvailability
    incomplete_episode_count: MetricAvailability
    period_trading_pnl: MetricAvailability
    net_investment_pnl: MetricAvailability
    average_holding_period: MetricAvailability


class DrawdownMetric(BaseModel):
    model_config = ConfigDict(frozen=True)

    value: int | Decimal | None
    peak_at: str | None
    trough_at: str | None
    status: MetricStatus | None
    reason: str | None


class ReturnMetric(BaseModel):
    model_config = ConfigDict(frozen=True)

    value: Decimal | None
    status: ReturnStatus | None
    reason: str | None


class BenchmarkReturnMetric(ReturnMetric):
    index_code: str
    source: str | None
    beginning_index: Decimal | None
    beginning_index_at: str | None
    ending_index: Decimal | None
    ending_index_at: str | None


class AnalyticsSnapshotPage(BaseModel):
    model_config = ConfigDict(frozen=True)

    session_id: UUID
    account_id: UUID
    period_start: datetime | None
    period_end: datetime | None
    data_status: AnalyticsDataStatus | None
    data_issues: tuple[str, ...]
    snapshot_count: int
    snapshots: tuple[SnapshotDTO, ...]
    next_cursor: str | None
    error: str | None
    beginning_nav: int | None
    beginning_snapshot_at: str | None
    ending_nav: int | None
    ending_snapshot_at: str | None
    nav_change_vnd: int | None
    nav_change_status: NavChangeStatus | None
    nav_change_unavailable_reason: str | None
    maximum_drawdown_vnd: DrawdownMetric
    maximum_drawdown_rate: DrawdownMetric
    benchmark_return: BenchmarkReturnMetric
    portfolio_return: ReturnMetric
    cumulative_return: ReturnMetric
    excess_return: ReturnMetric
    risk_metrics: RiskMetricsDTO
    visualizations: AnalyticsVisualizations
    attribution: AttributionAvailability


class AnalyticsService:
    """Validate scope and return bounded pages with full-period NAV metrics.

    For N snapshots in a period and page size K, page retrieval is O(log N + K)
    with the account/time/id index. Beginning/ending probes are O(log N) each.
    Integrity validation and MDD scan the indexed range in O(N) database work.
    For M benchmark rows in the period, the benchmark scan is O(M); both scans
    stream with O(B) driver buffering (B=512). Response memory is O(K).
    Snapshot range scans are O(N) with O(B) cursor buffering; endpoint probes
    use the account/time index. Portfolio Return uses one aggregate, two edge
    probes, and one constant-size cash-flow existence query. EOD risk scans use
    one snapshot stream and one calendar-config query; no query is issued per
    snapshot. Response memory is O(K), excluding each requested calculation's
    fixed-size running state.
    """

    _MAX_LIMIT = 5000
    _STREAM_BATCH_SIZE = 512
    _BENCHMARK_INDEX_CODE = "VN-INDEX"
    _SCOPE_ERROR = "Session or account not found for the requested scope."

    def __init__(self, session: Session) -> None:
        self._session = session
        self._calendar_service = CalendarService(session)

    def snapshot_history(
        self,
        session_id: UUID,
        account_id: UUID,
        *,
        period_start: datetime,
        period_end: datetime,
        limit: int = 500,
        cursor: str | None = None,
    ) -> AnalyticsSnapshotPage:
        start = self._normalize_request_time(period_start)
        end = self._normalize_request_time(period_end)
        if end <= start:
            raise ValueError("period_end must be later than period_start.")
        if limit < 1 or limit > self._MAX_LIMIT:
            raise ValueError(f"limit must be between 1 and {self._MAX_LIMIT}.")

        after: tuple[str, str] | None = None
        if cursor is not None:
            after = self._decode_cursor(
                cursor,
                session_id=session_id,
                account_id=account_id,
                period_start=start,
                period_end=end,
            )

        try:
            PortfolioService(self._session).require_account_scope(
                session_id,
                account_id,
                database_session=self._session,
                allowed_session_statuses=("ACTIVE", "ARCHIVED"),
            )
        except ConfigError as exc:
            raise AnalyticsScopeError(self._SCOPE_ERROR) from exc

        # Aggregate across the complete requested period, independent of cursor.
        julian_time = func.julianday(PortfolioSnapshot.snapshot_at)
        invalid_nav = func.typeof(PortfolioSnapshot.nav_vnd) != "integer"
        timestamp_groups = (
            select(
                PortfolioSnapshot.snapshot_at.label("snapshot_at"),
                func.count(PortfolioSnapshot.snapshot_id).label("row_count"),
                func.sum(case((julian_time.is_(None), 1), else_=0)).label(
                    "invalid_count"
                ),
                func.sum(case((invalid_nav, 1), else_=0)).label("invalid_nav_count"),
                func.min(PortfolioSnapshot.source).label("min_source"),
                func.max(PortfolioSnapshot.source).label("max_source"),
            )
            .select_from(PortfolioSnapshot)
            .join(
                SimulationAccount,
                SimulationAccount.account_id == PortfolioSnapshot.account_id,
            )
            .where(
                PortfolioSnapshot.account_id == account_id,
                PortfolioSnapshot.quality_status != "INVALID",
                SimulationAccount.simulation_session_id == session_id,
                PortfolioSnapshot.snapshot_at >= start,
                PortfolioSnapshot.snapshot_at < end,
            )
            .group_by(PortfolioSnapshot.snapshot_at)
            .subquery()
        )
        aggregate = self._session.execute(
            select(
                func.coalesce(func.sum(timestamp_groups.c.row_count), 0),
                func.coalesce(
                    func.max(
                        case((timestamp_groups.c.row_count > 1, 1), else_=0)
                    ),
                    0,
                ),
                func.coalesce(func.sum(timestamp_groups.c.invalid_count), 0),
                func.coalesce(func.sum(timestamp_groups.c.invalid_nav_count), 0),
                func.min(timestamp_groups.c.min_source),
                func.max(timestamp_groups.c.max_source),
            )
        ).one()
        (
            snapshot_count,
            duplicate_timestamp,
            invalid_timestamp_count,
            invalid_nav_count,
            source_min,
            source_max,
        ) = aggregate
        (
            snapshot_count,
            duplicate_timestamp,
            invalid_timestamp_count,
            invalid_nav_count,
        ) = map(
            int,
            (snapshot_count, duplicate_timestamp, invalid_timestamp_count, invalid_nav_count),
        )
        duplicate_timestamp = bool(duplicate_timestamp)

        beginning = ending = None
        if snapshot_count:
            def endpoint_query(*, ascending: bool):
                order = (
                    (PortfolioSnapshot.snapshot_at.asc(), PortfolioSnapshot.snapshot_id.asc())
                    if ascending
                    else (PortfolioSnapshot.snapshot_at.desc(), PortfolioSnapshot.snapshot_id.desc())
                )
                return (
                    select(
                        PortfolioSnapshot.snapshot_id,
                        cast(PortfolioSnapshot.snapshot_at, String).label("snapshot_at_text"),
                        PortfolioSnapshot.nav_vnd,
                        func.typeof(PortfolioSnapshot.nav_vnd).label("nav_type"),
                        literal("BEGINNING" if ascending else "ENDING").label("edge"),
                    )
                    .select_from(PortfolioSnapshot)
                    .join(
                        SimulationAccount,
                        SimulationAccount.account_id == PortfolioSnapshot.account_id,
                    )
                    .where(
                        PortfolioSnapshot.account_id == account_id,
                        PortfolioSnapshot.quality_status != "INVALID",
                        SimulationAccount.simulation_session_id == session_id,
                        PortfolioSnapshot.snapshot_at >= start,
                        PortfolioSnapshot.snapshot_at < end,
                    )
                    .order_by(*order)
                    .limit(1)
                )

            beginning_edge = endpoint_query(ascending=True).cte("beginning_edge")
            ending_edge = endpoint_query(ascending=False).cte("ending_edge")
            edges = self._session.execute(
                union_all(
                    select(
                        beginning_edge.c.snapshot_id,
                        beginning_edge.c.snapshot_at_text,
                        beginning_edge.c.nav_vnd,
                        beginning_edge.c.nav_type,
                        beginning_edge.c.edge,
                    ),
                    select(
                        ending_edge.c.snapshot_id,
                        ending_edge.c.snapshot_at_text,
                        ending_edge.c.nav_vnd,
                        ending_edge.c.nav_type,
                        ending_edge.c.edge,
                    ),
                )
            )
            for edge in edges:
                if edge.edge == "BEGINNING":
                    beginning = edge
                else:
                    ending = edge

        page_statement = select(
            PortfolioSnapshot.snapshot_id,
            cast(PortfolioSnapshot.snapshot_at, String).label("snapshot_at_text"),
            PortfolioSnapshot.nav_vnd,
            PortfolioSnapshot.source,
            PortfolioSnapshot.snapshot_type,
            cast(PortfolioSnapshot.trading_date, String).label("trading_date_text"),
            PortfolioSnapshot.quality_status,
        ).select_from(PortfolioSnapshot).join(
            SimulationAccount,
            SimulationAccount.account_id == PortfolioSnapshot.account_id,
        ).where(
            PortfolioSnapshot.account_id == account_id,
            PortfolioSnapshot.quality_status != "INVALID",
            SimulationAccount.simulation_session_id == session_id,
            PortfolioSnapshot.snapshot_at >= start,
            PortfolioSnapshot.snapshot_at < end,
        )
        if after is not None:
            after_timestamp, after_id = after
            parsed_cursor_time = self._parse_database_time(after_timestamp)
            if parsed_cursor_time is None:
                page_statement = page_statement.where(
                    (cast(PortfolioSnapshot.snapshot_at, String) > after_timestamp)
                    | (
                        (cast(PortfolioSnapshot.snapshot_at, String) == after_timestamp)
                        & (PortfolioSnapshot.snapshot_id > UUID(after_id))
                    )
                )
            else:
                page_statement = page_statement.where(
                    (PortfolioSnapshot.snapshot_at > parsed_cursor_time)
                    | (
                        (PortfolioSnapshot.snapshot_at == parsed_cursor_time)
                        & (PortfolioSnapshot.snapshot_id > UUID(after_id))
                    )
                )
        page_statement = page_statement.order_by(
            PortfolioSnapshot.snapshot_at.asc(), PortfolioSnapshot.snapshot_id.asc()
        ).limit(limit + 1)
        rows = list(self._session.execute(page_statement))
        has_more = len(rows) > limit
        rows = rows[:limit]

        data_issues: list[str] = []
        data_issues.extend(("STALE_NOT_EVALUATED", "TIME_GAPS_NOT_EVALUATED"))
        mixed_source = (
            source_min is not None
            and source_max is not None
            and source_min.upper() != source_max.upper()
        )
        if mixed_source:
            data_issues.append("MIXED_MARKET_DATA_SOURCE")
        if duplicate_timestamp:
            data_issues.append("DUPLICATE_TIMESTAMP")
        if invalid_timestamp_count:
            data_issues.append("INVALID_TIMESTAMP")
        if invalid_nav_count:
            data_issues.append("INVALID_NAV")
        page_has_invalid_timestamp = any(
            self._parse_database_time(row.snapshot_at_text) is None for row in rows
        )
        if page_has_invalid_timestamp and "INVALID_TIMESTAMP" not in data_issues:
            data_issues.append("INVALID_TIMESTAMP")
        page_has_invalid_nav = any(type(row.nav_vnd) is not int for row in rows)
        if page_has_invalid_nav and "INVALID_NAV" not in data_issues:
            data_issues.append("INVALID_NAV")
        timestamp_invalid = invalid_timestamp_count > 0 or page_has_invalid_timestamp

        if (
            "INVALID_TIMESTAMP" in data_issues
            or "INVALID_NAV" in data_issues
            or mixed_source
        ):
            data_status = AnalyticsDataStatus.INVALID_DATA
        elif duplicate_timestamp:
            data_status = AnalyticsDataStatus.DUPLICATE_TIMESTAMP
        elif snapshot_count == 0:
            data_status = AnalyticsDataStatus.EMPTY
        elif snapshot_count == 1:
            data_status = AnalyticsDataStatus.SINGLE_SNAPSHOT
        else:
            data_status = AnalyticsDataStatus.READY

        beginning_time_valid = (
            beginning is not None
            and self._parse_database_time(beginning.snapshot_at_text) is not None
            and not timestamp_invalid
        )
        ending_time_valid = (
            ending is not None
            and self._parse_database_time(ending.snapshot_at_text) is not None
            and not timestamp_invalid
        )
        beginning_nav = (
            beginning.nav_vnd
            if beginning_time_valid and beginning.nav_type == "integer"
            and type(beginning.nav_vnd) is int
            else None
        )
        ending_nav = (
            ending.nav_vnd
            if ending_time_valid and ending.nav_type == "integer"
            and type(ending.nav_vnd) is int
            else None
        )
        beginning_at = (
            self._display_database_time(beginning.snapshot_at_text)
            if beginning_time_valid
            else None
        )
        ending_at = (
            self._display_database_time(ending.snapshot_at_text)
            if ending_time_valid
            else None
        )

        unavailable_reason = None
        if timestamp_invalid:
            unavailable_reason = "INVALID_TIMESTAMP"
        elif duplicate_timestamp:
            unavailable_reason = "DUPLICATE_TIMESTAMP"
        elif invalid_nav_count or page_has_invalid_nav or (
            snapshot_count and (beginning_nav is None or ending_nav is None)
        ):
            unavailable_reason = "INVALID_NAV"
        elif mixed_source:
            unavailable_reason = "MIXED_MARKET_DATA_SOURCE"
        elif snapshot_count < 2:
            unavailable_reason = "INSUFFICIENT_SNAPSHOTS"
        nav_change = (
            nav_change_vnd(beginning_nav, ending_nav)
            if unavailable_reason is None
            else None
        )

        mdd_result = None
        page_ids = {row.snapshot_id for row in rows}
        drawdown_by_id: dict[UUID, tuple[int, Decimal | None]] = {}
        if unavailable_reason is None:
            mdd_statement = (
                select(
                    PortfolioSnapshot.snapshot_id,
                    cast(PortfolioSnapshot.snapshot_at, String).label("snapshot_at_text"),
                    PortfolioSnapshot.nav_vnd,
                )
                .select_from(PortfolioSnapshot)
                .join(
                    SimulationAccount,
                    SimulationAccount.account_id == PortfolioSnapshot.account_id,
                )
                .where(
                    PortfolioSnapshot.account_id == account_id,
                    PortfolioSnapshot.quality_status != "INVALID",
                    SimulationAccount.simulation_session_id == session_id,
                    PortfolioSnapshot.snapshot_at >= start,
                    PortfolioSnapshot.snapshot_at < end,
                )
                .order_by(
                    PortfolioSnapshot.snapshot_at.asc(),
                    PortfolioSnapshot.snapshot_id.asc(),
                )
                .execution_options(yield_per=self._STREAM_BATCH_SIZE)
            )

            def observations():
                running_peak: int | None = None
                for item in self._session.execute(mdd_statement):
                    timestamp = self._parse_database_time(item.snapshot_at_text)
                    if timestamp is None or type(item.nav_vnd) is not int:
                        return
                    running_peak = (
                        item.nav_vnd
                        if running_peak is None
                        else max(running_peak, item.nav_vnd)
                    )
                    if item.snapshot_id in page_ids:
                        absolute = running_peak - item.nav_vnd
                        rate = (
                            Decimal(absolute) / Decimal(running_peak)
                            if running_peak > 0
                            else None
                        )
                        drawdown_by_id[item.snapshot_id] = (absolute, rate)
                    yield timestamp, item.nav_vnd

            mdd_result = calculate_maximum_drawdown(observations())

        snapshots = tuple(
            SnapshotDTO(
                snapshot_id=row.snapshot_id,
                snapshot_at=self._display_database_time(row.snapshot_at_text),
                nav=row.nav_vnd if type(row.nav_vnd) is int else None,
                source=row.source,
                snapshot_type=row.snapshot_type,
                trading_date=row.trading_date_text,
                quality_status=row.quality_status,
                drawdown_vnd=drawdown_by_id.get(row.snapshot_id, (None, None))[0],
                drawdown_rate=drawdown_by_id.get(row.snapshot_id, (None, None))[1],
            )
            for row in rows
        )

        mdd_vnd, mdd_rate = self._drawdown_metrics(
            mdd_result,
            unavailable_reason=unavailable_reason,
            snapshot_count=snapshot_count,
        )
        benchmark_metric = self._benchmark_metric(
            session_id=session_id,
            account_id=account_id,
            period_start=start,
            period_end=end,
            snapshot_count=snapshot_count,
            source_min=source_min,
            source_max=source_max,
            beginning_at=beginning_at,
            ending_at=ending_at,
        )
        portfolio_return_metric = self._portfolio_return_metric(
            session_id=session_id,
            account_id=account_id,
            period_start=start,
            period_end=end,
        )
        cumulative_return_metric, risk_metrics = self._eod_return_metrics(
            session_id=session_id,
            account_id=account_id,
            period_start=start,
            period_end=end,
        )
        if (
            portfolio_return_metric.status == ReturnStatus.AVAILABLE
            and benchmark_metric.status == ReturnStatus.AVAILABLE
            and portfolio_return_metric.value is not None
            and benchmark_metric.value is not None
        ):
            excess_return_metric = ReturnMetric(
                value=portfolio_return_metric.value - benchmark_metric.value,
                status=ReturnStatus.AVAILABLE,
                reason=None,
            )
        else:
            excess_return_metric = ReturnMetric(
                value=None,
                status=ReturnStatus.UNAVAILABLE,
                reason="PORTFOLIO_OR_BENCHMARK_RETURN_UNAVAILABLE",
            )
        visualizations = self._visualizations(snapshots, benchmark=benchmark_metric)
        attribution = self._build_attribution(
            session_id=session_id,
            account_id=account_id,
            source=(source_min.upper() if source_min and source_min == source_max else None),
            period_start=start,
            period_end=end,
            beginning_snapshot_id=beginning.snapshot_id if beginning else None,
            ending_snapshot_id=ending.snapshot_id if ending else None,
        )
        visualizations = self._visualizations(
            snapshots, benchmark=benchmark_metric, attribution=attribution
        )
        if ending is not None and ending_nav is not None:
            asset_allocation, stock_concentration, sector_allocation = (
                self._snapshot_allocations(
                    session_id=session_id,
                    account_id=account_id,
                    snapshot_id=ending.snapshot_id,
                )
            )
            attribution = attribution.model_copy(
                update={
                    "asset_allocation": asset_allocation,
                    "stock_concentration": stock_concentration,
                    "sector_allocation": sector_allocation,
                }
            )
            visualizations = self._visualizations(
                snapshots,
                asset_allocation=asset_allocation,
                sector_allocation=sector_allocation,
                stock_concentration=stock_concentration,
                benchmark=benchmark_metric,
                attribution=attribution,
            )
        monthly_heatmap = self._monthly_returns_heatmap(
            session_id=session_id, account_id=account_id, source=(source_min.upper() if source_min and source_min == source_max else None),
            period_start=start, period_end=end,
        )
        pnl_distribution = self._pnl_distribution(
            session_id=session_id, account_id=account_id,
            source=(source_min.upper() if source_min and source_min == source_max else None),
            period_start=start, period_end=end,
        )
        visualizations = self._visualizations(
            snapshots, asset_allocation=attribution.asset_allocation,
            sector_allocation=attribution.sector_allocation,
            stock_concentration=attribution.stock_concentration,
            benchmark=benchmark_metric, attribution=attribution,
            monthly_returns_heatmap=monthly_heatmap,
            pnl_distribution=pnl_distribution,
        )

        next_cursor = None
        if has_more and rows:
            last = rows[-1]
            next_cursor = self._encode_cursor(
                session_id=session_id,
                account_id=account_id,
                period_start=start,
                period_end=end,
                after_timestamp=last.snapshot_at_text,
                after_id=str(last.snapshot_id),
            )

        return AnalyticsSnapshotPage(
            session_id=session_id,
            account_id=account_id,
            period_start=start,
            period_end=end,
            data_status=data_status,
            data_issues=tuple(data_issues),
            snapshot_count=snapshot_count,
            snapshots=snapshots,
            next_cursor=next_cursor,
            error=None,
            beginning_nav=beginning_nav,
            beginning_snapshot_at=beginning_at,
            ending_nav=ending_nav,
            ending_snapshot_at=ending_at,
            nav_change_vnd=nav_change,
            nav_change_status=(
                NavChangeStatus.AVAILABLE
                if unavailable_reason is None
                else NavChangeStatus.UNAVAILABLE
            ),
            nav_change_unavailable_reason=unavailable_reason,
            maximum_drawdown_vnd=mdd_vnd,
            maximum_drawdown_rate=mdd_rate,
            benchmark_return=benchmark_metric,
            portfolio_return=portfolio_return_metric,
            cumulative_return=cumulative_return_metric,
            excess_return=excess_return_metric,
            risk_metrics=risk_metrics,
            visualizations=visualizations,
            attribution=attribution,
        )

    @staticmethod
    def _blocked_risk_metrics() -> RiskMetricsDTO:
        return RiskMetricsDTO(
            volatility=ReturnMetric(
                value=None, status=ReturnStatus.BLOCKED,
                reason="EOD_SNAPSHOT_METADATA_UNAVAILABLE",
            ),
            annualized_return=ReturnMetric(
                value=None, status=ReturnStatus.BLOCKED,
                reason="EOD_SNAPSHOT_METADATA_UNAVAILABLE",
            ),
            calmar_ratio=ReturnMetric(
                value=None, status=ReturnStatus.BLOCKED,
                reason="ANNUALIZED_RETURN_UNAVAILABLE",
            ),
        )

    def _portfolio_return_metric(
        self,
        *,
        session_id: UUID,
        account_id: UUID,
        period_start: datetime,
        period_end: datetime,
    ) -> ReturnMetric:
        """Endpoint return is O(log N) with indexed edge probes and flow checks."""
        scope = (
            PortfolioSnapshot.account_id == account_id,
            SimulationAccount.simulation_session_id == session_id,
            PortfolioSnapshot.snapshot_at >= period_start,
            PortfolioSnapshot.snapshot_at < period_end,
            PortfolioSnapshot.quality_status == "VALID",
        )
        aggregate = self._session.execute(
            select(
                func.count(PortfolioSnapshot.snapshot_id),
                func.min(PortfolioSnapshot.source),
                func.max(PortfolioSnapshot.source),
                func.sum(case((func.julianday(PortfolioSnapshot.snapshot_at).is_(None), 1), else_=0)),
                func.sum(case((func.typeof(PortfolioSnapshot.nav_vnd) != "integer", 1), else_=0)),
            )
            .join(SimulationAccount, SimulationAccount.account_id == PortfolioSnapshot.account_id)
            .where(*scope)
        ).one()
        count, source_min, source_max, invalid_time_count, invalid_nav_count = aggregate
        if count < 2:
            return ReturnMetric(value=None, status=ReturnStatus.UNAVAILABLE, reason="INSUFFICIENT_VALID_SNAPSHOTS")
        if invalid_time_count:
            return ReturnMetric(value=None, status=ReturnStatus.UNAVAILABLE, reason="INVALID_TIMESTAMP")
        if invalid_nav_count:
            return ReturnMetric(value=None, status=ReturnStatus.UNAVAILABLE, reason="INVALID_NAV")
        if source_min is None or source_min != source_max:
            return ReturnMetric(value=None, status=ReturnStatus.UNAVAILABLE, reason="MIXED_MARKET_DATA_SOURCE")

        def edge(ascending: bool) -> PortfolioSnapshot | None:
            order = (
                (PortfolioSnapshot.snapshot_at.asc(), PortfolioSnapshot.snapshot_id.asc())
                if ascending
                else (PortfolioSnapshot.snapshot_at.desc(), PortfolioSnapshot.snapshot_id.desc())
            )
            return self._session.scalar(
                select(PortfolioSnapshot)
                .join(SimulationAccount, SimulationAccount.account_id == PortfolioSnapshot.account_id)
                .where(*scope)
                .order_by(*order)
                .limit(1)
            )

        beginning, ending = edge(True), edge(False)
        if beginning is None or ending is None:
            return ReturnMetric(value=None, status=ReturnStatus.UNAVAILABLE, reason="INSUFFICIENT_VALID_SNAPSHOTS")
        if beginning.nav_vnd <= 0:
            return ReturnMetric(value=None, status=ReturnStatus.UNAVAILABLE, reason="NON_POSITIVE_BEGINNING_NAV")

        known_internal = {
            "BUY_PENDING", "SELL_TRADE", "BUY_SETTLEMENT", "BUY_PENDING_SETTLEMENT",
            "BUY_AVAILABLE_SETTLEMENT", "SELL_SETTLEMENT", "REVERSAL",
        }
        flow_interval = (
            CashLedgerEntry.account_id == account_id,
            CashLedgerEntry.created_at >= beginning.snapshot_at,
            CashLedgerEntry.created_at <= ending.snapshot_at,
        )
        initial_flow = exists().where(*flow_interval, CashLedgerEntry.entry_type == "INITIAL_CAPITAL")
        unknown_flow = exists().where(
            *flow_interval,
            ~CashLedgerEntry.entry_type.in_(known_internal | {"INITIAL_CAPITAL"}),
        )
        original_cash = aliased(CashLedgerEntry)
        initial_reversal = exists(
            select(CashLedgerEntry.entry_id)
            .join(original_cash, original_cash.entry_id == CashLedgerEntry.reversal_of)
            .where(*flow_interval, CashLedgerEntry.entry_type == "REVERSAL")
            .where(original_cash.entry_type == "INITIAL_CAPITAL")
        )
        unknown_reversal = exists(
            select(CashLedgerEntry.entry_id)
            .join(original_cash, original_cash.entry_id == CashLedgerEntry.reversal_of)
            .where(*flow_interval, CashLedgerEntry.entry_type == "REVERSAL")
            .where(~original_cash.entry_type.in_(known_internal | {"INITIAL_CAPITAL"}))
        )
        has_initial, has_initial_reversal, has_unknown, has_unknown_reversal = (
            self._session.execute(
                select(initial_flow, initial_reversal, unknown_flow, unknown_reversal)
            ).one()
        )
        if has_initial or has_initial_reversal:
            return ReturnMetric(value=None, status=ReturnStatus.UNAVAILABLE, reason="EXTERNAL_CASH_FLOW")
        if has_unknown or has_unknown_reversal:
            return ReturnMetric(value=None, status=ReturnStatus.UNAVAILABLE, reason="UNCLASSIFIED_CASH_FLOW")

        value = portfolio_return(beginning.nav_vnd, ending.nav_vnd)
        if value is None:
            return ReturnMetric(value=None, status=ReturnStatus.UNAVAILABLE, reason="NON_POSITIVE_BEGINNING_NAV")
        return ReturnMetric(value=value, status=ReturnStatus.AVAILABLE, reason=None)

    def _eod_return_metrics(
        self,
        *,
        session_id: UUID,
        account_id: UUID,
        period_start: datetime,
        period_end: datetime,
    ) -> tuple[ReturnMetric, RiskMetricsDTO]:
        """Stream a calendar-complete EOD series in O(N) time and O(1) memory."""
        from decimal import Decimal, localcontext

        start_day = period_start.astimezone(ZoneInfo("Asia/Ho_Chi_Minh")).date()
        end_day = (
            (period_end - timedelta(microseconds=1))
            .astimezone(ZoneInfo("Asia/Ho_Chi_Minh"))
            .date()
        )
        rows = self._session.execute(
            select(
                PortfolioSnapshot.trading_date,
                PortfolioSnapshot.snapshot_at,
                PortfolioSnapshot.nav_vnd,
                PortfolioSnapshot.source,
                PortfolioSnapshot.quality_status,
            )
            .join(
                SimulationAccount,
                SimulationAccount.account_id == PortfolioSnapshot.account_id,
            )
            .where(
                PortfolioSnapshot.account_id == account_id,
                SimulationAccount.simulation_session_id == session_id,
                PortfolioSnapshot.snapshot_type == "EOD",
                PortfolioSnapshot.quality_status == "VALID",
                PortfolioSnapshot.snapshot_at >= period_start,
                PortfolioSnapshot.snapshot_at < period_end,
            )
            .order_by(PortfolioSnapshot.trading_date, PortfolioSnapshot.snapshot_id)
            .execution_options(yield_per=self._STREAM_BATCH_SIZE)
        ).yield_per(self._STREAM_BATCH_SIZE)
        iterator = iter(rows)
        current = next(iterator, None)
        start_nav = previous_nav = ending_nav = None
        source: str | None = None
        count = return_count = 0
        mean = Decimal(0)
        m2 = Decimal(0)
        growth = Decimal(1)
        peak: int | None = None
        max_drawdown_rate = Decimal(0)
        has_positive_peak = False
        reason: str | None = None

        try:
            expected_days = self._calendar_service.iter_trading_dates(start_day, end_day)
            for expected_day in expected_days:
                while current is not None and current.trading_date < expected_day:
                    reason = "UNEXPECTED_EOD_TRADING_DATE"
                    current = next(iterator, None)
                if current is None or current.trading_date != expected_day:
                    reason = reason or "MISSING_EOD_SNAPSHOT"
                    continue
                row = current
                current = next(iterator, None)
                if current is not None and current.trading_date == expected_day:
                    reason = "DUPLICATE_EOD_TRADING_DATE"
                if row.quality_status != "VALID" or type(row.nav_vnd) is not int:
                    reason = "INVALID_EOD_SNAPSHOT"
                    continue
                if row.snapshot_at.tzinfo is None:
                    row_time = row.snapshot_at.replace(tzinfo=UTC)
                else:
                    row_time = row.snapshot_at.astimezone(UTC)
                if row_time.astimezone(ZoneInfo("Asia/Ho_Chi_Minh")).date() != expected_day:
                    reason = "INVALID_EOD_TIMESTAMP"
                    continue
                if source is not None and row.source.upper() != source:
                    reason = "MIXED_EOD_SOURCE"
                source = row.source.upper()
                count += 1
                ending_nav = row.nav_vnd
                if start_nav is None:
                    start_nav = row.nav_vnd
                if peak is None or row.nav_vnd > peak:
                    peak = row.nav_vnd
                if peak is not None and peak > 0:
                    with localcontext() as context:
                        context.prec = 34
                        drawdown = Decimal(peak - row.nav_vnd) / Decimal(peak)
                    if not has_positive_peak or drawdown > max_drawdown_rate:
                        max_drawdown_rate = drawdown
                    has_positive_peak = True
                if previous_nav is not None:
                    if previous_nav <= 0:
                        reason = "NON_POSITIVE_PREVIOUS_NAV"
                    else:
                        with localcontext() as context:
                            context.prec = 34
                            daily_return = Decimal(row.nav_vnd) / Decimal(previous_nav) - Decimal(1)
                            return_count += 1
                            delta = daily_return - mean
                            mean += delta / Decimal(return_count)
                            m2 += delta * (daily_return - mean)
                            growth *= Decimal(1) + daily_return
                previous_nav = row.nav_vnd
            if current is not None:
                reason = reason or "UNEXPECTED_EOD_TRADING_DATE"
        except ConfigError:
            reason = "NEEDS_CALENDAR"

        if count == 0:
            reason = reason or "NO_EOD_SNAPSHOTS"
        elif count < 2:
            reason = reason or "INSUFFICIENT_EOD_SNAPSHOTS"
        if reason is not None:
            unavailable = ReturnMetric(value=None, status=ReturnStatus.UNAVAILABLE, reason=reason)
            return unavailable, RiskMetricsDTO(
                volatility=unavailable,
                annualized_return=unavailable,
                calmar_ratio=unavailable,
            )

        with localcontext() as context:
            context.prec = 34
            cumulative = ReturnMetric(
                value=growth - Decimal(1), status=ReturnStatus.AVAILABLE, reason=None
            )
            volatility = (
                ReturnMetric(
                    value=(m2 / Decimal(return_count - 1)).sqrt() * Decimal(252).sqrt(),
                    status=ReturnStatus.AVAILABLE,
                    reason=None,
                )
                if return_count >= 30
                else ReturnMetric(value=None, status=ReturnStatus.UNAVAILABLE, reason="INSUFFICIENT_DAILY_RETURNS")
            )
            if (
                return_count >= 252
                and start_nav is not None
                and ending_nav is not None
                and start_nav > 0
                and ending_nav > 0
            ):
                base = Decimal(ending_nav) / Decimal(start_nav)
                annualized_value = base ** (Decimal(252) / Decimal(return_count)) - Decimal(1)
                annualized = ReturnMetric(
                    value=annualized_value, status=ReturnStatus.AVAILABLE, reason=None
                )
            else:
                annualized = ReturnMetric(
                    value=None,
                    status=ReturnStatus.UNAVAILABLE,
                    reason=("INSUFFICIENT_DAILY_RETURNS" if return_count < 252 else "NON_POSITIVE_ENDPOINT_NAV"),
                )
            if not has_positive_peak:
                calmar = ReturnMetric(value=None, status=ReturnStatus.UNAVAILABLE, reason="NO_POSITIVE_PEAK")
            elif max_drawdown_rate == 0:
                calmar = ReturnMetric(value=None, status=ReturnStatus.UNAVAILABLE, reason="ZERO_DRAWDOWN_RATE")
            elif annualized.status != ReturnStatus.AVAILABLE or annualized.value is None:
                calmar = ReturnMetric(value=None, status=ReturnStatus.UNAVAILABLE, reason="ANNUALIZED_RETURN_UNAVAILABLE")
            else:
                calmar = ReturnMetric(
                    value=annualized.value / max_drawdown_rate,
                    status=ReturnStatus.AVAILABLE,
                    reason=None,
                )
        return cumulative, RiskMetricsDTO(
            volatility=volatility,
            annualized_return=annualized,
            calmar_ratio=calmar,
        )

    def _build_attribution(
        self,
        *,
        session_id: UUID,
        account_id: UUID,
        source: str | None,
        period_start: datetime,
        period_end: datetime,
        beginning_snapshot_id: UUID | None,
        ending_snapshot_id: UUID | None,
    ) -> AttributionAvailability:
        pnl_missing = MetricAvailability(
            status=ReturnStatus.UNAVAILABLE,
            reason="EXECUTION_ACCOUNTING_UNAVAILABLE",
        )
        episode_missing = MetricAvailability(
            status=ReturnStatus.UNAVAILABLE,
            reason="POSITION_EPISODE_DATA_UNAVAILABLE",
        )
        base = AttributionAvailability(
            realized_pnl=pnl_missing,
            unrealized_pnl=pnl_missing,
            total_pnl=pnl_missing,
            number_of_trades=episode_missing,
            win_rate=episode_missing,
            average_profit=episode_missing,
            average_loss=episode_missing,
            profit_factor=episode_missing,
            payoff_ratio=episode_missing,
            expectancy=episode_missing,
            asset_allocation=AllocationMetric(
                status=ReturnStatus.BLOCKED,
                reason="PERIOD_END_POSITION_ALLOCATION_NOT_INTEGRATED",
                values={},
            ),
            stock_concentration=AllocationMetric(
                status=ReturnStatus.BLOCKED,
                reason="PERIOD_END_POSITION_ALLOCATION_NOT_INTEGRATED",
                values={},
            ),
            sector_allocation=AllocationMetric(
                status=ReturnStatus.BLOCKED,
                reason="SECURITY_SECTOR_DATA_NOT_AVAILABLE",
                values={},
            ),
            sector_contribution=MetricAvailability(
                status=ReturnStatus.BLOCKED,
                reason="SECTOR_PNL_SOURCE_NOT_AVAILABLE",
            ),
            sector_win_rate=MetricAvailability(
                status=ReturnStatus.BLOCKED,
                reason="CLOSED_TRADE_SECTOR_SOURCE_NOT_AVAILABLE",
            ),
            sector_return=MetricAvailability(
                status=ReturnStatus.BLOCKED,
                reason="SECTOR_CAPITAL_AND_CASH_FLOW_SPECIFICATION_REQUIRED",
            ),
            trading_costs=MetricAvailability(
                status=ReturnStatus.UNAVAILABLE,
                reason="NO_RECOGNIZED_LEDGER_COSTS_IN_PERIOD",
            ),
            execution_count=episode_missing,
            closed_trade_count=episode_missing,
            incomplete_episode_count=MetricAvailability(
                status=ReturnStatus.AVAILABLE, reason=None, value=0
            ),
            period_trading_pnl=pnl_missing,
            net_investment_pnl=MetricAvailability(
                status=ReturnStatus.UNAVAILABLE,
                reason="INVESTMENT_INCOME_AND_OTHER_EXPENSE_MAPPING_UNAVAILABLE",
            ),
            average_holding_period=episode_missing,
        )

        if source is None:
            return base

        missing_accounting = self._session.scalar(
            select(func.count(Execution.execution_id))
            .join(SimulationAccount, SimulationAccount.account_id == Execution.account_id)
            .outerjoin(ExecutionAccounting, ExecutionAccounting.execution_id == Execution.execution_id)
            .where(
                Execution.account_id == account_id,
                SimulationAccount.simulation_session_id == session_id,
                Execution.executed_at >= period_start,
                Execution.executed_at < period_end,
                ExecutionAccounting.execution_id.is_(None),
            )
        ) or 0
        acc_scope = (
            ExecutionAccounting.account_id == account_id,
            ExecutionAccounting.simulation_session_id == session_id,
            ExecutionAccounting.source == source,
            ExecutionAccounting.executed_at >= period_start,
            ExecutionAccounting.executed_at < period_end,
        )
        reversal_journal = aliased(LedgerJournal)
        realized_rows = self._session.execute(
            select(
                ExecutionAccounting.realized_pnl_vnd,
                LedgerJournal.created_at.label("posted_at"),
                reversal_journal.created_at.label("reversed_at"),
                Security.sector_code,
                Security.sector_name,
            )
            .join(LedgerJournal, LedgerJournal.journal_id == ExecutionAccounting.journal_id)
            .join(Security, Security.symbol == ExecutionAccounting.symbol)
            .outerjoin(
                reversal_journal,
                reversal_journal.reversal_of == LedgerJournal.journal_id,
            )
            .where(*acc_scope)
            .execution_options(yield_per=self._STREAM_BATCH_SIZE)
        )
        # Reversal rows are accounted at their journal timestamp; the original is never erased.
        realized_total = 0
        sector_pnl: dict[str, int] = {}
        for pnl, posted_at, reversed_at, sector_code, sector_name in realized_rows:
            posted_at = self._utc_database_value(posted_at)
            sector_label = f"{sector_code}:{sector_name}" if sector_code and sector_name else "UNCLASSIFIED"
            if period_start <= posted_at < period_end:
                realized_total += pnl
                sector_pnl[sector_label] = sector_pnl.get(sector_label, 0) + pnl
            if reversed_at is not None and period_start <= self._utc_database_value(reversed_at) < period_end:
                realized_total -= pnl
                sector_pnl[sector_label] = sector_pnl.get(sector_label, 0) - pnl
        realized = (
            MetricAvailability(status=ReturnStatus.AVAILABLE, reason=None, value=realized_total)
            if missing_accounting == 0
            else MetricAvailability(status=ReturnStatus.UNAVAILABLE, reason="MISSING_EXECUTION_ACCOUNTING")
        )
        execution_count = self._session.scalar(
            select(func.count(ExecutionAccounting.execution_id)).where(
                *acc_scope, ExecutionAccounting.reversed_by_journal_id.is_(None)
            )
        ) or 0
        count_metric = MetricAvailability(
            status=ReturnStatus.AVAILABLE, reason=None, value=int(execution_count)
        ) if missing_accounting == 0 else MetricAvailability(
            status=ReturnStatus.UNAVAILABLE, reason="MISSING_EXECUTION_ACCOUNTING"
        )

        episode_scope = (
            PositionEpisode.simulation_session_id == session_id,
            PositionEpisode.account_id == account_id,
            PositionEpisode.source == source,
            PositionEpisode.status == "CLOSED",
            PositionEpisode.closed_at >= period_start,
            PositionEpisode.closed_at < period_end,
        )
        incomplete_count = int(self._session.scalar(
            select(func.count(PositionEpisode.episode_id)).where(
                *episode_scope, PositionEpisode.history_complete.is_(False)
            )
        ) or 0)
        episode_totals = self._session.execute(
            select(
                func.count(PositionEpisode.episode_id),
                func.sum(case((PositionEpisode.realized_pnl_vnd > 0, 1), else_=0)),
                func.sum(case((PositionEpisode.realized_pnl_vnd < 0, 1), else_=0)),
                func.sum(case((PositionEpisode.realized_pnl_vnd > 0, PositionEpisode.realized_pnl_vnd), else_=0)),
                func.sum(case((PositionEpisode.realized_pnl_vnd < 0, -PositionEpisode.realized_pnl_vnd), else_=0)),
                func.sum(PositionEpisode.realized_pnl_vnd),
                func.avg((func.julianday(PositionEpisode.closed_at) - func.julianday(PositionEpisode.opened_at)) * 86400),
            ).where(*episode_scope, PositionEpisode.history_complete.is_(True))
        ).one()
        closed_count, win_count, loss_count, gross_profit, gross_loss, net_episode_pnl, avg_holding = episode_totals
        closed_count = int(closed_count or 0)
        win_count, loss_count = int(win_count or 0), int(loss_count or 0)
        gross_profit, gross_loss, net_episode_pnl = int(gross_profit or 0), int(gross_loss or 0), int(net_episode_pnl or 0)
        def episode_metric(value, reason="NO_ELIGIBLE_CLOSED_EPISODES"):
            return MetricAvailability(
                status=ReturnStatus.AVAILABLE if value is not None else ReturnStatus.UNAVAILABLE,
                reason=None if value is not None else reason,
                value=value,
                details={"excluded_incomplete_episodes": incomplete_count},
            )
        if closed_count:
            win_rate = Decimal(win_count) / Decimal(closed_count)
            avg_profit = Decimal(gross_profit) / win_count if win_count else None
            avg_loss = Decimal(gross_loss) / loss_count if loss_count else None
            episode_values = {
                "number_of_trades": closed_count,
                "win_rate": win_rate,
                "average_profit": avg_profit,
                "average_loss": avg_loss,
                "profit_factor": Decimal(gross_profit) / gross_loss if gross_loss else None,
                "payoff_ratio": (avg_profit / avg_loss) if avg_profit is not None and avg_loss else None,
                "expectancy": Decimal(net_episode_pnl) / closed_count,
                "average_holding_period_seconds": Decimal(str(avg_holding)) if avg_holding is not None else None,
            }
        else:
            episode_values = {key: None for key in (
                "number_of_trades", "win_rate", "average_profit", "average_loss",
                "profit_factor", "payoff_ratio", "expectancy", "average_holding_period_seconds",
            )}
        episode_metrics = {
            key: episode_metric(value)
            for key, value in episode_values.items()
        }
        sector_episode_rows = self._session.execute(
            select(
                Security.sector_code,
                Security.sector_name,
                func.count(PositionEpisode.episode_id),
                func.sum(case((PositionEpisode.realized_pnl_vnd > 0, 1), else_=0)),
            )
            .join(Security, Security.symbol == PositionEpisode.symbol)
            .where(*episode_scope, PositionEpisode.history_complete.is_(True))
            .group_by(Security.sector_code, Security.sector_name)
        ).all()
        sector_win_rates = {
            (f"{code}:{name}" if code and name else "UNCLASSIFIED"):
            Decimal(int(wins or 0)) / int(count)
            for code, name, count, wins in sector_episode_rows
        }

        unrealized_values = []
        for snap_id in (beginning_snapshot_id, ending_snapshot_id):
            if snap_id is None:
                unrealized_values.append(None)
                continue
            positions = self._session.scalar(
                select(PortfolioSnapshot.positions).where(
                    PortfolioSnapshot.snapshot_id == snap_id,
                    PortfolioSnapshot.account_id == account_id,
                    PortfolioSnapshot.quality_status == "VALID",
                )
            )
            if not isinstance(positions, list):
                unrealized_values.append(None)
                continue
            total_unrealized = 0
            valid = True
            for item in positions:
                if (not isinstance(item, dict) or item.get("cost_basis_status") != "VALID"
                    or type(item.get("remaining_cost_vnd")) is not int
                    or type(item.get("market_value_vnd")) is not int):
                    valid = False
                    break
                total_unrealized += item["market_value_vnd"] - item["remaining_cost_vnd"]
            unrealized_values.append(total_unrealized if valid else None)
        begin_u, end_u = unrealized_values
        beginning_nav = (
            self._session.scalar(
                select(PortfolioSnapshot.nav_vnd).where(
                    PortfolioSnapshot.snapshot_id == beginning_snapshot_id,
                    PortfolioSnapshot.account_id == account_id,
                    PortfolioSnapshot.quality_status == "VALID",
                )
            )
            if beginning_snapshot_id is not None else None
        )
        sector_contribution = MetricAvailability(
            status=ReturnStatus.UNAVAILABLE,
            reason="SECTOR_PNL_UNAVAILABLE",
        )
        beginning_sector_u = self._snapshot_sector_unrealized(beginning_snapshot_id, account_id)
        ending_sector_u = self._snapshot_sector_unrealized(ending_snapshot_id, account_id)
        if beginning_nav is not None and beginning_nav <= 0:
            sector_contribution = MetricAvailability(status=ReturnStatus.UNAVAILABLE, reason="NON_POSITIVE_BEGINNING_NAV")
        elif beginning_nav is not None and beginning_sector_u is not None and ending_sector_u is not None and missing_accounting == 0:
            sectors = set(sector_pnl) | set(beginning_sector_u) | set(ending_sector_u)
            sector_contribution = MetricAvailability(
                status=ReturnStatus.AVAILABLE, reason=None,
                values={
                    label: Decimal(sector_pnl.get(label, 0) + ending_sector_u.get(label, 0) - beginning_sector_u.get(label, 0)) / Decimal(beginning_nav)
                    for label in sectors
                },
            )
        sector_win_metric = MetricAvailability(
            status=ReturnStatus.AVAILABLE, reason=None, values=sector_win_rates,
        ) if sector_win_rates else MetricAvailability(
            status=ReturnStatus.UNAVAILABLE, reason="NO_ELIGIBLE_CLOSED_EPISODES",
        )
        unrealized_end = MetricAvailability(
            status=ReturnStatus.AVAILABLE if end_u is not None else ReturnStatus.UNAVAILABLE,
            reason=None if end_u is not None else "SNAPSHOT_COST_BASIS_UNAVAILABLE",
            value=end_u,
        )
        period_trading = None if realized.value is None or begin_u is None or end_u is None else realized.value + end_u - begin_u
        period_metric = MetricAvailability(
            status=ReturnStatus.AVAILABLE if period_trading is not None else ReturnStatus.UNAVAILABLE,
            reason=None if period_trading is not None else "PERIOD_PNL_COMPONENT_UNAVAILABLE",
            value=period_trading,
        )
        total_metric = MetricAvailability(
            status=period_metric.status,
            reason=period_metric.reason,
            value=period_trading,
        )
        costs = self._ledger_cost_breakdown(
            session_id=session_id, account_id=account_id, source=source,
            period_start=period_start, period_end=period_end,
        )
        return base.model_copy(update={
            "realized_pnl": realized,
            "unrealized_pnl": unrealized_end,
            "total_pnl": total_metric,
            "period_trading_pnl": period_metric,
            "execution_count": count_metric,
            "number_of_trades": episode_metrics["number_of_trades"],
            "closed_trade_count": episode_metrics["number_of_trades"],
            "incomplete_episode_count": MetricAvailability(status=ReturnStatus.AVAILABLE, reason=None, value=incomplete_count),
            "average_holding_period": episode_metrics["average_holding_period_seconds"],
            "win_rate": episode_metrics["win_rate"],
            "average_profit": episode_metrics["average_profit"],
            "average_loss": episode_metrics["average_loss"],
            "profit_factor": episode_metrics["profit_factor"],
            "payoff_ratio": episode_metrics["payoff_ratio"],
            "expectancy": episode_metrics["expectancy"],
            "trading_costs": costs,
            "sector_contribution": sector_contribution,
            "sector_win_rate": sector_win_metric,
            "net_investment_pnl": self._net_investment_pnl(
                session_id=session_id, account_id=account_id,
                period_start=period_start, period_end=period_end,
                period_trading_pnl=period_trading, cost_metric=costs,
            ),
        })

    def _net_investment_pnl(self, *, session_id, account_id, period_start, period_end, period_trading_pnl, cost_metric):
        if period_trading_pnl is None:
            return MetricAvailability(status=ReturnStatus.UNAVAILABLE, reason="PERIOD_TRADING_PNL_UNAVAILABLE")
        # These are the only ledger account codes emitted by the current posting service.
        known_codes = (
            "CASH", "PAID_IN_CAPITAL", "SECURITIES_PENDING", "SECURITIES_AVAILABLE",
            "TRADE_PAYABLE", "TRADE_RECEIVABLE", "MARGIN_DEBT", "CASH_ADVANCE_LIABILITY",
            "TRADING_FEE_EXPENSE", "TRADING_FEE_PAYABLE", "TRANSFER_TAX_EXPENSE",
            "TRANSFER_TAX_PAYABLE", "MARGIN_INTEREST_EXPENSE", "CASH_ADVANCE_FEE_EXPENSE",
            "REALIZED_GAIN", "REALIZED_LOSS",
        )
        unknown_code = self._session.scalar(
            select(exists().where(
                LedgerJournal.account_id == account_id,
                LedgerJournal.status == "POSTED",
                LedgerJournal.created_at >= period_start,
                LedgerJournal.created_at < period_end,
                LedgerPosting.journal_id == LedgerJournal.journal_id,
                ~LedgerPosting.account_code.in_(known_codes),
            ))
        )
        if unknown_code:
            return MetricAvailability(status=ReturnStatus.UNAVAILABLE, reason="UNCLASSIFIED_LEDGER_ACCOUNT_CODE")
        if cost_metric.status != ReturnStatus.AVAILABLE:
            return MetricAvailability(status=ReturnStatus.UNAVAILABLE, reason="FINANCING_COST_DATA_UNAVAILABLE")
        financing = int(cost_metric.details.get("MARGIN_INTEREST", 0)) + int(cost_metric.details.get("CASH_ADVANCE_FEE", 0))
        return MetricAvailability(
            status=ReturnStatus.AVAILABLE, reason=None,
            value=period_trading_pnl - financing,
            details={"investment_income_vnd": 0, "financing_costs_vnd": financing, "other_expenses_vnd": 0},
        )

    @staticmethod
    def _utc_database_value(value: datetime | None) -> datetime:
        if value is None:
            return datetime.min.replace(tzinfo=UTC)
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)

    def _snapshot_sector_unrealized(self, snapshot_id: UUID | None, account_id: UUID):
        if snapshot_id is None:
            return None
        positions = self._session.scalar(select(PortfolioSnapshot.positions).where(
            PortfolioSnapshot.snapshot_id == snapshot_id,
            PortfolioSnapshot.account_id == account_id,
            PortfolioSnapshot.quality_status == "VALID",
        ))
        if not isinstance(positions, list):
            return None
        symbols = [item.get("symbol") for item in positions if isinstance(item, dict)]
        sectors = {
            symbol: (f"{code}:{name}" if code and name else "UNCLASSIFIED")
            for symbol, code, name in self._session.execute(
                select(Security.symbol, Security.sector_code, Security.sector_name)
                .where(Security.symbol.in_(symbols))
            )
        }
        values: dict[str, int] = {}
        for item in positions:
            if (not isinstance(item, dict) or item.get("cost_basis_status") != "VALID"
                or type(item.get("remaining_cost_vnd")) is not int
                or type(item.get("market_value_vnd")) is not int
                or not isinstance(item.get("symbol"), str)):
                return None
            label = sectors.get(item["symbol"], "UNCLASSIFIED")
            values[label] = values.get(label, 0) + item["market_value_vnd"] - item["remaining_cost_vnd"]
        return values

    def _ledger_cost_breakdown(self, *, session_id, account_id, source, period_start, period_end):
        # Expense-account debits less credits are net of posted reversal journals.
        original = aliased(LedgerJournal)
        rows = self._session.execute(
            select(LedgerJournal.created_at, LedgerPosting.account_code,
                   LedgerPosting.debit_vnd, LedgerPosting.credit_vnd,
                   ExecutionAccounting.side)
            .join(SimulationAccount, SimulationAccount.account_id == LedgerJournal.account_id)
            .join(LedgerPosting, LedgerPosting.journal_id == LedgerJournal.journal_id)
            .outerjoin(original, original.journal_id == LedgerJournal.reversal_of)
            .outerjoin(
                ExecutionAccounting,
                ExecutionAccounting.journal_id
                == func.coalesce(original.journal_id, LedgerJournal.journal_id),
            )
            .where(
                LedgerJournal.account_id == account_id,
                SimulationAccount.simulation_session_id == session_id,
                LedgerJournal.status == "POSTED",
                or_(
                    ExecutionAccounting.source == source,
                    func.coalesce(original.reference_type, LedgerJournal.reference_type).in_(
                        ("EXECUTION", "EXECUTION_REVERSAL", "MARGIN_INTEREST", "SETTLEMENT")
                    ),
                ),
                LedgerJournal.created_at >= period_start,
                LedgerJournal.created_at < period_end,
                LedgerPosting.account_code.in_((
                    "TRADING_FEE_EXPENSE", "TRANSFER_TAX_EXPENSE",
                    "MARGIN_INTEREST_EXPENSE", "CASH_ADVANCE_FEE_EXPENSE",
                )),
            )
            .execution_options(yield_per=self._STREAM_BATCH_SIZE)
        )
        totals = {key: 0 for key in ("BUY_FEE", "SELL_FEE", "SELL_TAX", "MARGIN_INTEREST", "CASH_ADVANCE_FEE", "OTHER_RECOGNIZED_COST", "UNCLASSIFIED")}
        for _, code, debit, credit, side in rows:
            amount = debit - credit
            category = {
                ("TRADING_FEE_EXPENSE", "BUY"): "BUY_FEE",
                ("TRADING_FEE_EXPENSE", "SELL"): "SELL_FEE",
                ("TRANSFER_TAX_EXPENSE", "SELL"): "SELL_TAX",
                ("MARGIN_INTEREST_EXPENSE", None): "MARGIN_INTEREST",
                ("CASH_ADVANCE_FEE_EXPENSE", None): "CASH_ADVANCE_FEE",
            }.get((code, side))
            totals[category or "UNCLASSIFIED"] += amount
        return MetricAvailability(status=ReturnStatus.AVAILABLE, reason=None, value=sum(totals.values()), details=totals)

    def _pnl_distribution(self, *, session_id, account_id, source, period_start, period_end):
        def unavailable(reason):
            return VisualizationSeries(status=ReturnStatus.UNAVAILABLE, reason=reason, points=())
        if source is None:
            return unavailable("MIXED_OR_MISSING_SOURCE")
        scope = (
            PositionEpisode.simulation_session_id == session_id,
            PositionEpisode.account_id == account_id,
            PositionEpisode.source == source,
            PositionEpisode.status == "CLOSED",
            PositionEpisode.history_complete.is_(True),
            PositionEpisode.closed_at >= period_start,
            PositionEpisode.closed_at < period_end,
        )
        count, minimum, maximum = self._session.execute(
            select(func.count(PositionEpisode.episode_id), func.min(PositionEpisode.realized_pnl_vnd), func.max(PositionEpisode.realized_pnl_vnd)).where(*scope)
        ).one()
        if not count:
            return unavailable("NO_ELIGIBLE_CLOSED_EPISODES")
        if minimum == maximum:
            points = ({"bin_start": int(minimum), "bin_end": int(maximum), "count": int(count)},)
            return VisualizationSeries(status=ReturnStatus.AVAILABLE, reason=None, points=points)
        with localcontext() as context:
            context.prec = 34
            width = (Decimal(maximum) - Decimal(minimum)) / Decimal(20)
        counts = [0] * 20
        values = self._session.scalars(
            select(PositionEpisode.realized_pnl_vnd).where(*scope).execution_options(yield_per=self._STREAM_BATCH_SIZE)
        )
        for value in values:
            index = int((Decimal(value) - Decimal(minimum)) / width)
            counts[min(index, 19)] += 1
        with localcontext() as context:
            context.prec = 34
            points = tuple(
                {
                    "bin_start": Decimal(minimum) + width * index,
                    "bin_end": Decimal(maximum) if index == 19 else Decimal(minimum) + width * (index + 1),
                    "count": counts[index],
                }
                for index in range(20)
            )
        return VisualizationSeries(status=ReturnStatus.AVAILABLE, reason=None, points=points)

    def _monthly_returns_heatmap(self, *, session_id, account_id, source, period_start, period_end):
        def unavailable(reason):
            return VisualizationSeries(status=ReturnStatus.UNAVAILABLE, reason=reason, points=())
        if source is None:
            return unavailable("MIXED_OR_MISSING_SOURCE")
        tz = ZoneInfo("Asia/Ho_Chi_Minh")
        first_local = period_start.astimezone(tz).date().replace(day=1)
        last_local = period_end.astimezone(tz).date()
        today_local = datetime.now(UTC).astimezone(tz).date()
        months: list[tuple[int, int, date, date]] = []
        cursor = first_local
        while cursor <= last_local:
            next_month = (cursor.replace(day=28) + timedelta(days=4)).replace(day=1)
            month_last = next_month - timedelta(days=1)
            month_exclusive_utc = datetime.combine(next_month, datetime.min.time()).replace(tzinfo=tz).astimezone(UTC)
            if month_last < today_local and month_exclusive_utc <= period_end:
                prev_month_start = (cursor - timedelta(days=1)).replace(day=1)
                months.append((cursor.year, cursor.month, prev_month_start, month_last))
            cursor = next_month
        if not months:
            return unavailable("NO_COMPLETED_MONTH_IN_PERIOD")
        try:
            trading_dates = tuple(self._calendar_service.iter_trading_dates(
                min(item[2] for item in months), max(item[3] for item in months)
            ))
        except ConfigError:
            return unavailable("NEEDS_CALENDAR")
        target_dates = set()
        month_last_days: dict[tuple[int, int], date | None] = {}
        dates_by_month: dict[tuple[int, int], list[date]] = {}
        for trading_day in trading_dates:
            dates_by_month.setdefault((trading_day.year, trading_day.month), []).append(trading_day)
        for year, month, prev_start, end_day in months:
            prev_end = max(dates_by_month.get((prev_start.year, prev_start.month), ()), default=None)
            cur_end = max(dates_by_month.get((year, month), ()), default=None)
            month_last_days[(year, month)] = cur_end
            if prev_end is not None:
                target_dates.add(prev_end)
            if cur_end is not None:
                target_dates.add(cur_end)
        snapshots = self._session.execute(
            select(PortfolioSnapshot.trading_date, PortfolioSnapshot.snapshot_at, PortfolioSnapshot.nav_vnd)
            .join(SimulationAccount, SimulationAccount.account_id == PortfolioSnapshot.account_id)
            .where(
                SimulationAccount.simulation_session_id == session_id,
                PortfolioSnapshot.account_id == account_id,
                PortfolioSnapshot.source == source,
                PortfolioSnapshot.snapshot_type == "EOD",
                PortfolioSnapshot.quality_status == "VALID",
                PortfolioSnapshot.trading_date.in_(target_dates),
            )
        ).all() if target_dates else ()
        by_day = {row.trading_date: row for row in snapshots}
        monthly_rows = []
        for year, month, prev_start, _ in months:
            prev_day = max(dates_by_month.get((prev_start.year, prev_start.month), ()), default=None)
            end_day = month_last_days[(year, month)]
            if prev_day in by_day and end_day in by_day:
                monthly_rows.append((year, month, by_day[prev_day], by_day[end_day]))
        external_times: list[datetime] = []
        if monthly_rows:
            earliest = min(row[2].snapshot_at for row in monthly_rows)
            latest = max(row[3].snapshot_at for row in monthly_rows)
            original_cash = aliased(CashLedgerEntry)
            cash_rows = self._session.execute(
                select(CashLedgerEntry.created_at, CashLedgerEntry.entry_type, original_cash.entry_type)
                .outerjoin(original_cash, original_cash.entry_id == CashLedgerEntry.reversal_of)
                .where(
                    CashLedgerEntry.account_id == account_id,
                    CashLedgerEntry.created_at > earliest,
                    CashLedgerEntry.created_at <= latest,
                )
                .execution_options(yield_per=self._STREAM_BATCH_SIZE)
            )
            internal_types = {"BUY_PENDING", "SELL_TRADE", "BUY_SETTLEMENT", "BUY_PENDING_SETTLEMENT", "BUY_AVAILABLE_SETTLEMENT", "SELL_SETTLEMENT", "REVERSAL"}
            for occurred_at, entry_type, original_type in cash_rows:
                external = (
                    entry_type == "INITIAL_CAPITAL"
                    or entry_type == "REVERSAL" and original_type == "INITIAL_CAPITAL"
                    or entry_type not in internal_types | {"INITIAL_CAPITAL"}
                    or entry_type == "REVERSAL" and original_type not in internal_types | {"INITIAL_CAPITAL", None}
                )
                if external:
                    external_times.append(self._utc_database_value(occurred_at))
            external_times.sort()
        points = []
        for year, month, prev_start, end_day in months:
            cur_day = month_last_days[(year, month)]
            prev_day = max(dates_by_month.get((prev_start.year, prev_start.month), ()), default=None)
            reason = None
            value = None
            if cur_day is None or prev_day is None or cur_day not in by_day or prev_day not in by_day:
                reason = "MISSING_EOD_MONTH_ENDPOINT"
            else:
                beginning, ending = by_day[prev_day], by_day[cur_day]
                if beginning.nav_vnd <= 0:
                    reason = "NON_POSITIVE_BEGINNING_NAV"
                elif bisect_right(external_times, self._utc_database_value(ending.snapshot_at)) > bisect_right(external_times, self._utc_database_value(beginning.snapshot_at)):
                    reason = "EXTERNAL_OR_UNCLASSIFIED_CASH_FLOW"
                else:
                    with localcontext() as context:
                        context.prec = 34
                        value = Decimal(ending.nav_vnd) / Decimal(beginning.nav_vnd) - Decimal(1)
            points.append({"year": year, "month": month, "return": value,
                           "status": "AVAILABLE" if reason is None else "UNAVAILABLE", "reason": reason})
        return VisualizationSeries(status=ReturnStatus.AVAILABLE if any(p["return"] is not None for p in points) else ReturnStatus.UNAVAILABLE,
                                   reason=None if any(p["return"] is not None for p in points) else "MONTHLY_RETURNS_UNAVAILABLE", points=tuple(points))

    @staticmethod
    def _visualizations(
        snapshots: tuple[SnapshotDTO, ...],
        *,
        asset_allocation: AllocationMetric | None = None,
        sector_allocation: AllocationMetric | None = None,
        stock_concentration: AllocationMetric | None = None,
        benchmark: BenchmarkReturnMetric | None = None,
        attribution: AttributionAvailability | None = None,
        monthly_returns_heatmap: VisualizationSeries | None = None,
        pnl_distribution: VisualizationSeries | None = None,
    ) -> AnalyticsVisualizations:
        equity_points = tuple((item.snapshot_at, item.nav) for item in snapshots)
        drawdown_points = tuple(
            (item.snapshot_at, item.drawdown_vnd, item.drawdown_rate)
            for item in snapshots
        )
        equity_status = ReturnStatus.AVAILABLE if snapshots else ReturnStatus.UNAVAILABLE
        drawdown_available = bool(snapshots) and all(
            item.drawdown_vnd is not None for item in snapshots
        )
        unavailable = VisualizationSeries(
            status=ReturnStatus.UNAVAILABLE,
            reason="REQUIRED_SOURCE_OR_METRIC_UNAVAILABLE",
            points=(),
        )
        benchmark_chart = unavailable
        if benchmark is not None and benchmark.status == ReturnStatus.AVAILABLE:
            benchmark_chart = VisualizationSeries(
                status=ReturnStatus.AVAILABLE,
                reason=None,
                points=(
                    {"x": benchmark.beginning_index_at, "index": benchmark.beginning_index},
                    {"x": benchmark.ending_index_at, "index": benchmark.ending_index},
                ),
            )
        cost_chart = unavailable
        if attribution is not None and attribution.trading_costs.status == ReturnStatus.AVAILABLE:
            cost_chart = VisualizationSeries(
                status=ReturnStatus.AVAILABLE,
                reason=None,
                points=tuple(
                    {"category": category, "cost_vnd": amount}
                    for category, amount in attribution.trading_costs.details.items()
                ),
            )
        sector_chart = unavailable
        if attribution is not None and attribution.sector_contribution.values:
            sector_chart = VisualizationSeries(
                status=ReturnStatus.AVAILABLE,
                reason=None,
                points=tuple(
                    {"sector": sector, "contribution": value}
                    for sector, value in attribution.sector_contribution.values.items()
                ),
            )
        return AnalyticsVisualizations(
            equity_curve=VisualizationSeries(
                status=equity_status,
                reason=None if snapshots else "NO_SNAPSHOTS",
                points=normalize_equity_curve(equity_points),
            ),
            drawdown_chart=VisualizationSeries(
                status=(
                    ReturnStatus.AVAILABLE
                    if drawdown_available
                    else ReturnStatus.UNAVAILABLE
                ),
                reason=None if drawdown_available else "DRAWDOWN_UNAVAILABLE",
                points=(
                    normalize_drawdown_chart(drawdown_points)
                    if drawdown_available
                    else ()
                ),
            ),
            asset_allocation=AnalyticsService._allocation_chart(asset_allocation),
            sector_allocation=AnalyticsService._allocation_chart(sector_allocation),
            stock_concentration=AnalyticsService._allocation_chart(stock_concentration),
            monthly_returns_heatmap=monthly_returns_heatmap or unavailable.model_copy(update={"reason": "MONTHLY_RETURN_DATA_UNAVAILABLE"}),
            pnl_distribution=pnl_distribution or unavailable.model_copy(update={"reason": "CLOSED_EPISODE_DISTRIBUTION_UNAVAILABLE"}),
            sector_performance=sector_chart,
            benchmark_comparison=benchmark_chart,
            trading_cost_breakdown=cost_chart,
        )

    @staticmethod
    def _allocation_chart(metric: AllocationMetric | None) -> VisualizationSeries:
        if metric is None:
            return VisualizationSeries(
                status=ReturnStatus.BLOCKED,
                reason="ALLOCATION_SOURCE_UNAVAILABLE",
                points=(),
            )
        return VisualizationSeries(
            status=metric.status,
            reason=metric.reason,
            points=tuple(
                {"label": label, "weight": weight}
                for label, weight in metric.values.items()
            ),
        )

    def _snapshot_allocations(
        self, *, session_id: UUID, account_id: UUID, snapshot_id: UUID
    ) -> tuple[AllocationMetric, AllocationMetric, AllocationMetric]:
        row = self._session.execute(
            select(
                PortfolioSnapshot.positions,
                PortfolioSnapshot.cash_vnd,
                PortfolioSnapshot.securities_vnd,
                PortfolioSnapshot.receivables_vnd,
                PortfolioSnapshot.total_assets_vnd,
            )
            .join(
                SimulationAccount,
                SimulationAccount.account_id == PortfolioSnapshot.account_id,
            )
            .where(
                PortfolioSnapshot.snapshot_id == snapshot_id,
                PortfolioSnapshot.account_id == account_id,
                SimulationAccount.simulation_session_id == session_id,
            )
        ).one_or_none()

        def unavailable(reason: str) -> tuple[AllocationMetric, AllocationMetric, AllocationMetric]:
            empty = AllocationMetric(
                status=ReturnStatus.UNAVAILABLE, reason=reason, values={}
            )
            return empty, empty, empty

        if row is None or not isinstance(row.positions, list):
            return unavailable("INVALID_POSITION_SNAPSHOT")
        market_values: dict[str, int] = {}
        for item in row.positions:
            if not isinstance(item, dict):
                return unavailable("INVALID_POSITION_SNAPSHOT")
            symbol = item.get("symbol")
            market_value = item.get("market_value_vnd")
            if (
                not isinstance(symbol, str)
                or not symbol
                or type(market_value) is not int
                or market_value < 0
            ):
                return unavailable("INVALID_POSITION_SNAPSHOT")
            market_values[symbol] = market_values.get(symbol, 0) + market_value
        total = sum(market_values.values())
        cash_vnd, securities_vnd, receivables_vnd, gross_assets_vnd = (
            row.cash_vnd, row.securities_vnd, row.receivables_vnd, row.total_assets_vnd
        )
        if any(type(value) is not int or value < 0 for value in (
            cash_vnd, securities_vnd, receivables_vnd, gross_assets_vnd
        )) or total != securities_vnd or (
            cash_vnd + securities_vnd + receivables_vnd != gross_assets_vnd
        ):
            return unavailable("INVALID_POSITION_SNAPSHOT")
        if gross_assets_vnd <= 0:
            return unavailable("ZERO_GROSS_ASSETS")
        with localcontext() as context:
            context.prec = 34
            asset_weights = {
                label: Decimal(value) / Decimal(gross_assets_vnd)
                for label, value in (
                    ("CASH", cash_vnd),
                    ("SECURITIES", securities_vnd),
                    ("RECEIVABLES", receivables_vnd),
                )
                if value > 0
            }
        allocation = AllocationMetric(
            status=ReturnStatus.AVAILABLE, reason=None, values=asset_weights
        )
        if total <= 0:
            empty_stock = AllocationMetric(
                status=ReturnStatus.UNAVAILABLE,
                reason="ZERO_SECURITIES_MARKET_VALUE",
                values={},
            )
            empty_sector = empty_stock.model_copy()
            return allocation, empty_stock, empty_sector
        with localcontext() as context:
            context.prec = 34
            stock_weights = {
                symbol: Decimal(value) / Decimal(total)
                for symbol, value in market_values.items()
            }
        stock_allocation = AllocationMetric(
            status=ReturnStatus.AVAILABLE, reason=None, values=stock_weights
        )
        sector_rows = self._session.execute(
            select(Security.symbol, Security.sector_code, Security.sector_name)
            .where(Security.symbol.in_(tuple(market_values)))
        ).all()
        sector_by_symbol = {
            symbol: (code, name) for symbol, code, name in sector_rows
        }
        sector_values: dict[str, int] = {}
        for symbol, value in market_values.items():
            code, name = sector_by_symbol.get(symbol, (None, None))
            label = f"{code}:{name}" if code and name else "UNCLASSIFIED"
            sector_values[label] = sector_values.get(label, 0) + value
        sector = AllocationMetric(
            status=ReturnStatus.AVAILABLE,
            reason=None,
            values={
                label: Decimal(value) / Decimal(total)
                for label, value in sector_values.items()
            },
        )
        return allocation, stock_allocation, sector

    def _benchmark_metric(
        self,
        *,
        session_id: UUID,
        account_id: UUID,
        period_start: datetime,
        period_end: datetime,
        snapshot_count: int,
        source_min: str | None,
        source_max: str | None,
        beginning_at: str | None,
        ending_at: str | None,
    ) -> BenchmarkReturnMetric:
        def unavailable(reason: str, source: str | None = None) -> BenchmarkReturnMetric:
            return BenchmarkReturnMetric(
                index_code=self._BENCHMARK_INDEX_CODE,
                source=source,
                beginning_index=None,
                beginning_index_at=beginning_at,
                ending_index=None,
                ending_index_at=ending_at,
                value=None,
                status=ReturnStatus.UNAVAILABLE,
                reason=reason,
            )

        eod_scope = (
            PortfolioSnapshot.account_id == account_id,
            SimulationAccount.simulation_session_id == session_id,
            PortfolioSnapshot.snapshot_type == "EOD",
            PortfolioSnapshot.quality_status == "VALID",
            PortfolioSnapshot.snapshot_at >= period_start,
            PortfolioSnapshot.snapshot_at < period_end,
        )
        def eod_edge(*, ascending: bool):
            order = (
                (PortfolioSnapshot.trading_date.asc(), PortfolioSnapshot.snapshot_id.asc())
                if ascending
                else (PortfolioSnapshot.trading_date.desc(), PortfolioSnapshot.snapshot_id.desc())
            )
            return (
                select(
                    PortfolioSnapshot.snapshot_id,
                    PortfolioSnapshot.trading_date,
                    cast(PortfolioSnapshot.snapshot_at, String).label("snapshot_at_text"),
                    PortfolioSnapshot.source,
                    literal("BEGINNING" if ascending else "ENDING").label("edge"),
                )
                .join(SimulationAccount, SimulationAccount.account_id == PortfolioSnapshot.account_id)
                .where(*eod_scope)
                .order_by(*order)
                .limit(1)
            )

        eod_begin_cte = eod_edge(ascending=True).cte("benchmark_eod_begin")
        eod_end_cte = eod_edge(ascending=False).cte("benchmark_eod_end")
        eod_edges = list(
            self._session.execute(
                union_all(
                    select(
                        eod_begin_cte.c.snapshot_id,
                        eod_begin_cte.c.trading_date,
                        eod_begin_cte.c.snapshot_at_text,
                        eod_begin_cte.c.source,
                        eod_begin_cte.c.edge,
                    ),
                    select(
                        eod_end_cte.c.snapshot_id,
                        eod_end_cte.c.trading_date,
                        eod_end_cte.c.snapshot_at_text,
                        eod_end_cte.c.source,
                        eod_end_cte.c.edge,
                    ),
                )
            )
        )
        if eod_edges:
            eod_begin = next((row for row in eod_edges if row.edge == "BEGINNING"), None)
            eod_end = next((row for row in eod_edges if row.edge == "ENDING"), None)
            if (
                eod_begin is None
                or eod_end is None
                or eod_begin.snapshot_id == eod_end.snapshot_id
            ):
                return unavailable("INSUFFICIENT_EOD_SNAPSHOTS")
            eod_source = eod_begin.source.upper()
            if eod_source != eod_end.source.upper():
                return unavailable("MIXED_EOD_SOURCE", eod_source)
            benchmark_rows = []
            for trading_day in (eod_begin.trading_date, eod_end.trading_date):
                matching = self._session.execute(
                    select(
                        MarketIndexSnapshot.observed_at,
                        MarketIndexSnapshot.value,
                        MarketIndexSnapshot.confirmation_reference,
                    ).where(
                        MarketIndexSnapshot.index_code == self._BENCHMARK_INDEX_CODE,
                        MarketIndexSnapshot.source == eod_source,
                        MarketIndexSnapshot.trading_date == trading_day,
                        MarketIndexSnapshot.price_type == "OFFICIAL_CLOSE",
                        MarketIndexSnapshot.confirmation_reference.is_not(None),
                    )
                ).all()
                if len(matching) != 1:
                    return unavailable("OFFICIAL_EOD_BENCHMARK_UNAVAILABLE", eod_source)
                observed_at, value, confirmation = matching[0]
                value = Decimal(value)
                if (
                    not value.is_finite()
                    or value <= 0
                    or not confirmation
                    or observed_at is None
                ):
                    return unavailable("INVALID_EOD_BENCHMARK", eod_source)
                benchmark_rows.append((observed_at, value))
            beginning_index, ending_index = benchmark_rows[0][1], benchmark_rows[1][1]
            try:
                result = benchmark_return(beginning_index, ending_index)
            except ValueError:
                return unavailable("INVALID_BENCHMARK_RETURN", eod_source)
            return BenchmarkReturnMetric(
                index_code=self._BENCHMARK_INDEX_CODE,
                source=eod_source,
                beginning_index=beginning_index,
                beginning_index_at=(
                    benchmark_rows[0][0].replace(tzinfo=UTC).isoformat()
                    if benchmark_rows[0][0].tzinfo is None
                    else benchmark_rows[0][0].astimezone(UTC).isoformat()
                ),
                ending_index=ending_index,
                ending_index_at=(
                    benchmark_rows[1][0].replace(tzinfo=UTC).isoformat()
                    if benchmark_rows[1][0].tzinfo is None
                    else benchmark_rows[1][0].astimezone(UTC).isoformat()
                ),
                value=result,
                status=ReturnStatus.AVAILABLE,
                reason=None,
            )

        if snapshot_count < 2:
            return unavailable("INSUFFICIENT_SNAPSHOTS")
        if beginning_at is None or ending_at is None:
            return unavailable("INVALID_PORTFOLIO_TIMESTAMP")
        if source_min is None or source_max is None:
            return unavailable("MISSING_MARKET_DATA_SOURCE")
        if source_min != source_max:
            return unavailable("MIXED_MARKET_DATA_SOURCE")
        source = source_min.upper()
        if source not in {item.value for item in MarketDataSource}:
            return unavailable("INVALID_MARKET_DATA_SOURCE", source)

        beginning_time = self._parse_database_time(beginning_at)
        ending_time = self._parse_database_time(ending_at)
        if (
            beginning_time is None
            or ending_time is None
            or not period_start <= beginning_time < period_end
            or not period_start <= ending_time < period_end
        ):
            return unavailable("INVALID_PORTFOLIO_TIMESTAMP", source)

        def latest_index_at(nav_time: datetime):
            return self._session.execute(
                select(
                    MarketIndexSnapshot.observed_at,
                    cast(MarketIndexSnapshot.value, String).label("value_text"),
                )
                .where(
                    MarketIndexSnapshot.index_code == self._BENCHMARK_INDEX_CODE,
                    MarketIndexSnapshot.source == source,
                    MarketIndexSnapshot.observed_at <= nav_time,
                    MarketIndexSnapshot.observed_at >= nav_time - timedelta(seconds=60),
                )
                .order_by(MarketIndexSnapshot.observed_at.desc())
                .limit(1)
            ).one_or_none()

        aligned = (latest_index_at(beginning_time), latest_index_at(ending_time))
        if any(row is None for row in aligned):
            return unavailable("NO_INDEX_WITHIN_60_SECONDS_BEFORE_NAV", source)
        aligned_values: list[tuple[datetime, Decimal]] = []
        for row in aligned:
            observed_at, value_text = row
            observed_at = (
                observed_at.replace(tzinfo=UTC)
                if observed_at.tzinfo is None
                else observed_at.astimezone(UTC)
            )
            try:
                index_value = Decimal(value_text)
            except (InvalidOperation, TypeError, ValueError):
                return unavailable("INVALID_INDEX_VALUE", source)
            if not index_value.is_finite() or index_value <= 0:
                return unavailable("INVALID_INDEX_VALUE", source)
            aligned_values.append((observed_at, index_value))
        beginning_index, ending_index = aligned_values[0][1], aligned_values[1][1]
        try:
            result = benchmark_return(beginning_index, ending_index)
        except ValueError:
            return unavailable("INVALID_BENCHMARK_RETURN", source)
        return BenchmarkReturnMetric(
            index_code=self._BENCHMARK_INDEX_CODE,
            source=source,
            beginning_index=beginning_index,
            beginning_index_at=aligned_values[0][0].isoformat(),
            ending_index=ending_index,
            ending_index_at=aligned_values[1][0].isoformat(),
            value=result,
            status=ReturnStatus.AVAILABLE,
            reason=None,
        )

    @staticmethod
    def _drawdown_metrics(mdd, *, unavailable_reason: str | None, snapshot_count: int):
        if unavailable_reason is not None:
            unavailable = DrawdownMetric(
                value=None, peak_at=None, trough_at=None,
                status=MetricStatus.UNAVAILABLE, reason=unavailable_reason,
            )
            return unavailable, unavailable
        if snapshot_count < 2 or mdd is None:
            unavailable = DrawdownMetric(
                value=None, peak_at=None, trough_at=None,
                status=MetricStatus.UNAVAILABLE, reason="INSUFFICIENT_SNAPSHOTS",
            )
            return unavailable, unavailable
        vnd = DrawdownMetric(
            value=mdd.vnd.value,
            peak_at=mdd.vnd.peak_at.isoformat(),
            trough_at=mdd.vnd.trough_at.isoformat(),
            status=MetricStatus.AVAILABLE,
            reason=None,
        )
        rate = (
            DrawdownMetric(
                value=mdd.rate.value,
                peak_at=mdd.rate.peak_at.isoformat(),
                trough_at=mdd.rate.trough_at.isoformat(),
                status=MetricStatus.AVAILABLE,
                reason=None,
            )
            if mdd.rate is not None
            else DrawdownMetric(
                value=None, peak_at=None, trough_at=None,
                status=MetricStatus.UNAVAILABLE, reason="NO_POSITIVE_PEAK",
            )
        )
        return vnd, rate

    @staticmethod
    def _normalize_request_time(value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("period_start and period_end must include a timezone.")
        return value.astimezone(UTC)

    @staticmethod
    def _parse_database_time(value: str) -> datetime | None:
        try:
            parsed = datetime.fromisoformat(value)
        except (TypeError, ValueError):
            return None
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            # SQLite drops the offset; all snapshot writes normalize to UTC first.
            return parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)

    @classmethod
    def _display_database_time(cls, value: str) -> str:
        parsed = cls._parse_database_time(value)
        return parsed.isoformat() if parsed is not None else value

    @classmethod
    def _decode_cursor(
        cls,
        token: str,
        *,
        session_id: UUID,
        account_id: UUID,
        period_start: datetime,
        period_end: datetime,
    ) -> tuple[str, str]:
        try:
            if len(token) > 2048:
                raise ValueError("Cursor is too large.")
            raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
            payload: dict[str, Any] = json.loads(raw)
            if not isinstance(payload, dict):
                raise TypeError("Cursor payload must be an object.")
            expected = {
                "session_id": str(session_id),
                "account_id": str(account_id),
                "period_start": period_start.isoformat(),
                "period_end": period_end.isoformat(),
            }
            if any(payload.get(key) != value for key, value in expected.items()):
                raise ValueError("Cursor does not match this query.")
            after_timestamp = payload["after_timestamp"]
            if (
                not isinstance(after_timestamp, str)
                or not after_timestamp
                or len(after_timestamp) > 64
            ):
                raise ValueError("Invalid cursor timestamp.")
            after_id = str(UUID(payload["after_id"]))
            return after_timestamp, after_id
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise ValueError("Invalid or mismatched cursor.") from exc

    @staticmethod
    def _encode_cursor(
        *,
        session_id: UUID,
        account_id: UUID,
        period_start: datetime,
        period_end: datetime,
        after_timestamp: str,
        after_id: str,
    ) -> str:
        payload = {
            "session_id": str(session_id),
            "account_id": str(account_id),
            "period_start": period_start.isoformat(),
            "period_end": period_end.isoformat(),
            "after_timestamp": after_timestamp,
            "after_id": after_id,
        }
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")
