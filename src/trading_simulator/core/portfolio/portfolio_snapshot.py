from datetime import UTC, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from trading_simulator.config.settings import ConfigError
from trading_simulator.core.portfolio.portfolio_valuation import PortfolioValuator
from trading_simulator.data.database.models import (
    CashBalance,
    PortfolioPosition,
    PortfolioSnapshot,
    PortfolioSnapshotQualityAudit,
    PositionEpisode,
    SimulationAccount,
)
from trading_simulator.data.repositories.portfolio_repository import PortfolioRepository


class PortfolioSnapshotManager:
    """Persist idempotent, account-scoped NAV snapshots in one database transaction."""

    def __init__(
        self,
        session: Session,
        *,
        valuator: PortfolioValuator | None = None,
        clock=lambda: datetime.now(UTC),
    ) -> None:
        self._session = session
        self._valuator = valuator or PortfolioValuator(session, clock=clock)
        self._repository = PortfolioRepository(session)
        self._clock = clock

    def create(
        self,
        account_id: UUID,
        *,
        idempotency_key: str,
        as_of: datetime | None = None,
        only_if_changed: bool = False,
    ) -> PortfolioSnapshot:
        """Snapshot creation is O(n) holdings; indexed idempotency is O(log n) on a miss."""
        if not idempotency_key.strip() or len(idempotency_key) > 128:
            raise ValueError("Snapshot idempotency key must contain 1 to 128 characters.")
        timestamp = as_of or self._clock()
        if timestamp.tzinfo is None or timestamp.utcoffset() is None:
            raise ValueError("Portfolio snapshot time must include a timezone.")
        timestamp = timestamp.astimezone(UTC)
        transaction = (
            self._session.begin_nested()
            if self._session.in_transaction()
            else self._session.begin()
        )
        with transaction:
            account = self._session.scalar(
                select(SimulationAccount)
                .where(SimulationAccount.account_id == account_id)
                .with_for_update()
            )
            if account is None:
                raise ConfigError(f"Unknown simulation account {account_id}.")
            existing = self._repository.get_snapshot_by_key(account_id, idempotency_key)
            if existing is not None:
                result = existing
            else:
                # Several fills can share one simulated instant (one quote event). Keep
                # snapshot times strictly increasing in processing order so NAV change,
                # drawdown and the equity curve never see duplicate timestamps.
                latest = self._session.scalar(
                    select(func.max(PortfolioSnapshot.snapshot_at)).where(
                        PortfolioSnapshot.account_id == account_id
                    )
                )
                if latest is not None:
                    latest = latest.replace(tzinfo=latest.tzinfo or UTC).astimezone(UTC)
                    if latest >= timestamp and latest - timestamp < timedelta(seconds=1):
                        timestamp = latest + timedelta(microseconds=1)
                self._session.scalar(
                    select(CashBalance)
                    .where(CashBalance.account_id == account_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
                positions = list(
                    self._session.scalars(
                        select(PortfolioPosition)
                        .where(PortfolioPosition.account_id == account_id)
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    )
                )
                valuation = self._valuator.value(
                    account_id,
                    as_of=timestamp,
                    positions=positions,
                )
                episode_rows = self._session.execute(
                    select(PositionEpisode.symbol, PositionEpisode.history_complete)
                    .where(
                        PositionEpisode.account_id == account_id,
                        PositionEpisode.source == valuation.source,
                        PositionEpisode.status == "OPEN",
                    )
                ).all()
                episode_quality = {symbol: complete for symbol, complete in episode_rows}
                result = PortfolioSnapshot(
                    account_id=account_id,
                    snapshot_at=timestamp,
                    source=valuation.source,
                    cash_vnd=valuation.cash_vnd,
                    securities_vnd=valuation.securities_vnd,
                    receivables_vnd=valuation.receivables_vnd,
                    payables_vnd=valuation.payables_vnd,
                    margin_debt_vnd=valuation.margin_debt_vnd,
                    cash_advance_liability_vnd=valuation.cash_advance_liability_vnd,
                    total_assets_vnd=valuation.total_assets_vnd,
                    total_liabilities_vnd=valuation.total_liabilities_vnd,
                    nav_vnd=valuation.nav_vnd,
                    positions=[
                        {
                            "symbol": position.symbol,
                            "settled_quantity": position.settled_quantity,
                            "unsettled_quantity": position.unsettled_quantity,
                            "average_cost": str(position.average_cost),
                            "remaining_cost_vnd": (
                                int(
                                    (position.average_cost * Decimal(
                                        position.settled_quantity + position.unsettled_quantity
                                    )).quantize(Decimal(1), rounding=ROUND_HALF_UP)
                                )
                                if episode_quality.get(position.symbol) is True
                                else None
                            ),
                            "cost_basis_status": (
                                "VALID"
                                if episode_quality.get(position.symbol) is True
                                else "INCOMPLETE_HISTORY"
                            ),
                            "mark_price_vnd": position.mark_price_vnd,
                            "market_value_vnd": position.market_value_vnd,
                            "quote_observed_at": position.quote_observed_at.isoformat(),
                        }
                        for position in valuation.positions
                    ],
                    idempotency_key=idempotency_key,
                    snapshot_type="INTRADAY",
                )
                if only_if_changed:
                    previous = self._session.scalar(select(PortfolioSnapshot).where(
                        PortfolioSnapshot.account_id == account_id,
                        PortfolioSnapshot.source == valuation.source,
                        PortfolioSnapshot.quality_status == "VALID",
                    ).order_by(PortfolioSnapshot.snapshot_at.desc(), PortfolioSnapshot.snapshot_id.desc()).limit(1))
                    fields = ("cash_vnd", "securities_vnd", "receivables_vnd", "payables_vnd",
                              "total_liabilities_vnd", "nav_vnd")
                    if previous is not None and all(getattr(previous, field) == getattr(result, field) for field in fields):
                        def without_mark_time(rows):
                            return [{k: v for k, v in row.items() if k != "quote_observed_at"} for row in rows]
                        if without_mark_time(previous.positions) == without_mark_time(result.positions):
                            return previous
                self._session.add(result)
                self._session.flush()
        return result

    def history(
        self, account_id: UUID, *, limit: int = 100, offset: int = 0
    ) -> list[PortfolioSnapshot]:
        """Load an indexed snapshot page in O(log n + k)."""
        return self._repository.list_snapshots(account_id, limit=limit, offset=offset)

    def invalidate(
        self,
        snapshot_id: UUID,
        *,
        reason: str,
        idempotency_key: str,
    ) -> PortfolioSnapshot:
        """Mark snapshot quality INVALID with an append-only, idempotent audit record."""
        normalized_reason = reason.strip()
        normalized_key = idempotency_key.strip()
        if not normalized_reason or len(normalized_key) < 1 or len(normalized_key) > 128:
            raise ValueError("Invalidation requires a reason and a 1 to 128 character key.")
        transaction = (
            self._session.begin_nested()
            if self._session.in_transaction()
            else self._session.begin()
        )
        with transaction:
            prior = self._session.scalar(
                select(PortfolioSnapshotQualityAudit).where(
                    PortfolioSnapshotQualityAudit.idempotency_key == normalized_key
                )
            )
            if prior is not None:
                if prior.snapshot_id != snapshot_id or prior.reason != normalized_reason:
                    raise ConfigError("Snapshot invalidation idempotency key conflicts with prior audit.")
                snapshot = self._session.get(PortfolioSnapshot, snapshot_id)
                if snapshot is None:
                    raise ConfigError("Unknown portfolio snapshot.")
                return snapshot
            snapshot = self._session.scalar(
                select(PortfolioSnapshot)
                .where(PortfolioSnapshot.snapshot_id == snapshot_id)
                .with_for_update()
            )
            if snapshot is None:
                raise ConfigError("Unknown portfolio snapshot.")
            snapshot.quality_status = "INVALID"
            self._session.add(
                PortfolioSnapshotQualityAudit(
                    snapshot_id=snapshot_id,
                    reason=normalized_reason,
                    idempotency_key=normalized_key,
                )
            )
            self._session.flush()
        return snapshot
