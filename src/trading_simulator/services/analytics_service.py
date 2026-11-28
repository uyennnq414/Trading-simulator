"""Read-only, session-scoped access to portfolio snapshot history."""

from __future__ import annotations

import base64
import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation, localcontext
from enum import StrEnum
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict
from sqlalchemy import case, cast, exists, func, inspect, literal, select, union_all, or_
from sqlalchemy.orm import aliased
from sqlalchemy.orm import Session
from sqlalchemy.sql.sqltypes import String

from trading_simulator.analytics.performance import nav_change_vnd, portfolio_return
from trading_simulator.analytics.execution_metrics import execution_metrics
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
    PortfolioSnapshot,
    PositionEpisode,
    Security,
    SimulationAccount,
    SimulationSession,
)
from trading_simulator.services.portfolio_service import PortfolioService
from trading_simulator.finance.policies.policy_manager import PolicyManager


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
    stock_concentration: VisualizationSeries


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
    execution_count: MetricAvailability
    closed_trade_count: MetricAvailability
    incomplete_episode_count: MetricAvailability
    period_trading_pnl: MetricAvailability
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
    portfolio_return: ReturnMetric
    visualizations: AnalyticsVisualizations
    attribution: AttributionAvailability
    execution_metrics: dict[str, Any] | None = None


class AnalyticsService:
    """Validate scope and return bounded pages with full-period NAV metrics.

    For N snapshots in a period and page size K, page retrieval is O(log N + K)
    with the account/time/id index. Beginning/ending probes are O(log N) each.
    Integrity validation and MDD scan the indexed range in O(N) database work.
    Requests use bounded page and stream buffers.
    """

    _MAX_LIMIT = 5000
    _STREAM_BATCH_SIZE = 512
    _SCOPE_ERROR = "Session or account not found for the requested scope."

    def __init__(self, session: Session) -> None:
        self._session = session

    def snapshot_history(
        self,
        session_id: UUID,
        account_id: UUID,
        *,
        period_start: datetime,
        period_end: datetime,
        limit: int = 500,
        cursor: str | None = None,
        include_execution: bool = True,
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
        portfolio_return_metric = self._portfolio_return_metric(
            session_id=session_id,
            account_id=account_id,
            period_start=start,
            period_end=end,
        )
        attribution_source = source_min.upper() if source_min and source_min == source_max else None
        if source_min is None and source_max is None:
            simulation = self._session.get(SimulationSession, session_id)
            if simulation is not None:
                try:
                    attribution_source = PolicyManager(self._session).get_policy(
                        simulation.profile_id or "DEFAULT", as_of=end.date(),
                    ).market_data_source
                except ConfigError:
                    pass
        attribution = self._build_attribution(
            session_id=session_id,
            account_id=account_id,
            source=attribution_source,
            period_start=start,
            period_end=end,
            beginning_snapshot_id=beginning.snapshot_id if beginning else None,
            ending_snapshot_id=ending.snapshot_id if ending else None,
        )
        if ending is not None and ending_nav is not None and not mixed_source:
            cash_and_assets, stocks = self._snapshot_allocations(
                session_id=session_id, account_id=account_id, snapshot_id=ending.snapshot_id,
            )
            attribution = attribution.model_copy(update={
                "asset_allocation": cash_and_assets, "stock_concentration": stocks,
            })
        visualizations = self._visualizations(
            snapshots if not mixed_source else (), asset_allocation=attribution.asset_allocation,
            stock_concentration=attribution.stock_concentration,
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
            portfolio_return=portfolio_return_metric,
            visualizations=visualizations,
            attribution=attribution,
            execution_metrics=(
                execution_metrics(self._session, account_id, attribution_source, start, end)
                if include_execution and attribution_source is not None else None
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
        # The beginning NAV already contains every entry booked at or before its
        # snapshot (e.g. the opening INITIAL_CAPITAL written with the opening
        # snapshot), so only flows strictly after the first mark are external.
        flow_interval = (
            CashLedgerEntry.account_id == account_id,
            CashLedgerEntry.created_at > beginning.snapshot_at,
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
            execution_count=episode_missing,
            closed_trade_count=episode_missing,
            incomplete_episode_count=MetricAvailability(
                status=ReturnStatus.AVAILABLE, reason=None, value=0
            ),
            period_trading_pnl=pnl_missing,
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
        account_scope = (
            ExecutionAccounting.account_id == account_id,
            ExecutionAccounting.simulation_session_id == session_id,
            ExecutionAccounting.source == source,
        )
        execution_period = (
            ExecutionAccounting.executed_at >= period_start,
            ExecutionAccounting.executed_at < period_end,
        )
        reversal = aliased(LedgerJournal)
        posted_in_period = (LedgerJournal.created_at >= period_start) & (LedgerJournal.created_at < period_end)
        reversed_in_period = (reversal.created_at >= period_start) & (reversal.created_at < period_end)
        consistent_reversal = (
            reversal.status == "POSTED"
        ) & (ExecutionAccounting.reversed_by_journal_id == reversal.journal_id)
        mismatch = (
            (reversal.journal_id.is_not(None) & ~func.coalesce(consistent_reversal, False))
            | (reversal.journal_id.is_(None) & ExecutionAccounting.reversed_by_journal_id.is_not(None))
        )
        pnl = ExecutionAccounting.realized_pnl_vnd
        realized_total, inconsistent_count = self._session.execute(
            select(
                func.coalesce(func.sum(
                    case((posted_in_period, pnl), else_=0)
                    - case((reversed_in_period & consistent_reversal, pnl), else_=0)
                ), 0),
                func.coalesce(func.sum(case((mismatch, 1), else_=0)), 0),
            )
            .join(LedgerJournal, LedgerJournal.journal_id == ExecutionAccounting.journal_id)
            .outerjoin(reversal, reversal.reversal_of == LedgerJournal.journal_id)
            .where(*account_scope, LedgerJournal.status == "POSTED", or_(posted_in_period, reversed_in_period))
        ).one()
        accounting_reason = (
            "INCONSISTENT_EXECUTION_REVERSAL" if inconsistent_count
            else "MISSING_EXECUTION_ACCOUNTING" if missing_accounting else None
        )
        realized = MetricAvailability(
            status=ReturnStatus.UNAVAILABLE if accounting_reason else ReturnStatus.AVAILABLE,
            reason=accounting_reason,
            value=None if accounting_reason else realized_total,
        )
        execution_count = self._session.scalar(
            select(func.count(ExecutionAccounting.execution_id)).where(
                *account_scope, *execution_period, ExecutionAccounting.reversed_by_journal_id.is_(None)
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
        })

    @staticmethod
    def _utc_database_value(value: datetime | None) -> datetime:
        if value is None:
            return datetime.min.replace(tzinfo=UTC)
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)

    @staticmethod
    def _visualizations(
        snapshots: tuple[SnapshotDTO, ...],
        *,
        asset_allocation: AllocationMetric | None = None,
        stock_concentration: AllocationMetric | None = None,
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
            stock_concentration=AnalyticsService._allocation_chart(stock_concentration),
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
    ) -> tuple[AllocationMetric, AllocationMetric]:
        row = self._session.execute(
            select(
                PortfolioSnapshot.positions,
                PortfolioSnapshot.cash_vnd,
                PortfolioSnapshot.securities_vnd,
                PortfolioSnapshot.receivables_vnd,
                PortfolioSnapshot.total_assets_vnd,
                PortfolioSnapshot.source,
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

        def unavailable(reason: str) -> tuple[AllocationMetric, AllocationMetric]:
            empty = AllocationMetric(
                status=ReturnStatus.UNAVAILABLE, reason=reason, values={}
            )
            return empty, empty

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
            return allocation, empty_stock
        with localcontext() as context:
            context.prec = 34
            stock_weights = {
                symbol: Decimal(value) / Decimal(total)
                for symbol, value in market_values.items()
            }
        stock_allocation = AllocationMetric(
            status=ReturnStatus.AVAILABLE, reason=None, values=stock_weights
        )
        return allocation, stock_allocation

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
