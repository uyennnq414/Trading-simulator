"""Session-scoped orchestration for existing portfolio projections and snapshots."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from trading_simulator.config.settings import ConfigError
from trading_simulator.core.portfolio.portfolio_manager import PortfolioManager
from trading_simulator.core.portfolio.portfolio_valuation import PortfolioValuation
from trading_simulator.data.database.models import (
    Order,
    OrderReservation,
    PortfolioPosition,
    PortfolioSnapshot,
    SimulationAccount,
    SimulationSession,
)
from trading_simulator.data.repositories.portfolio_repository import PortfolioRepository


class PortfolioService:
    """Scope existing portfolio reads and snapshots to one simulation session."""

    def __init__(
        self,
        session: Session,
        *,
        manager: PortfolioManager | None = None,
    ) -> None:
        self._session = session
        self._manager = manager or PortfolioManager(session)
        self._repository = PortfolioRepository(session)

    def value(
        self,
        simulation_session_id: UUID,
        account_id: UUID,
        *,
        as_of: datetime | None = None,
        database_session: Session | None = None,
    ) -> PortfolioValuation:
        """Value one account in O(H) held symbols with one batched quote lookup."""
        self.require_account_scope(
            simulation_session_id,
            account_id,
            database_session=database_session,
        )
        return self._manager.valuator.value(account_id, as_of=as_of)

    def create_snapshot(
        self,
        simulation_session_id: UUID,
        account_id: UUID,
        *,
        idempotency_key: str,
        as_of: datetime | None = None,
    ) -> PortfolioSnapshot:
        """Persist an idempotent snapshot after O(log A) scope lookup and O(H) valuation."""
        self.require_account_scope(simulation_session_id, account_id)
        return self._manager.snapshots.create(
            account_id,
            idempotency_key=idempotency_key,
            as_of=as_of,
        )

    def positions(
        self,
        simulation_session_id: UUID,
        account_id: UUID,
        *,
        limit: int = 100,
        offset: int = 0,
        database_session: Session | None = None,
    ) -> list[PortfolioPosition]:
        """Return one indexed position page in O(log A + K), K being page size."""
        self._validate_page(limit, offset)
        self.require_account_scope(
            simulation_session_id,
            account_id,
            database_session=database_session,
        )
        return self._manager.positions.list_positions(
            account_id, limit=limit, offset=offset
        )

    def active_reservations(
        self,
        simulation_session_id: UUID,
        account_id: UUID,
        *,
        source: str,
        limit: int = 100,
        offset: int = 0,
        database_session: Session | None = None,
    ) -> list[tuple[OrderReservation, Order]]:
        """Return active source-bound reservation rows in O(log n + k)."""
        self._validate_page(limit, offset)
        self.require_account_scope(
            simulation_session_id,
            account_id,
            database_session=database_session,
        )
        return self._repository.list_active_reservations(
            account_id,
            source=source,
            limit=limit,
            offset=offset,
        )

    def snapshots(
        self,
        simulation_session_id: UUID,
        account_id: UUID,
        *,
        limit: int = 100,
        offset: int = 0,
        database_session: Session | None = None,
    ) -> list[PortfolioSnapshot]:
        """Return one indexed snapshot page in O(log N + K), K being page size."""
        self._validate_page(limit, offset)
        self.require_account_scope(
            simulation_session_id,
            account_id,
            database_session=database_session,
        )
        return self._manager.snapshots.history(account_id, limit=limit, offset=offset)

    def require_account_scope(
        self,
        simulation_session_id: UUID,
        account_id: UUID,
        *,
        database_session: Session | None = None,
        allowed_session_statuses: tuple[str, ...] | None = None,
    ) -> None:
        """Verify an account/session relation, optionally in the caller's transaction."""
        owns_session = database_session is None
        if owns_session:
            # Snapshot creation requires its manager session to be transaction-clean.
            scope_session = Session(bind=self._session.get_bind())
        else:
            scope_session = database_session
        try:
            statement = (
                select(SimulationAccount.account_id)
                .join(
                    SimulationSession,
                    SimulationSession.simulation_session_id
                    == SimulationAccount.simulation_session_id,
                )
                .where(
                    SimulationAccount.account_id == account_id,
                    SimulationAccount.simulation_session_id == simulation_session_id,
                )
            )
            if allowed_session_statuses is not None:
                statement = statement.where(
                    SimulationSession.status.in_(allowed_session_statuses)
                )
            account = scope_session.scalar(statement)
            if account is None:
                raise ConfigError(
                    "Account does not belong to the requested simulation session."
                )
        finally:
            if owns_session:
                scope_session.close()

    @staticmethod
    def _validate_page(limit: int, offset: int) -> None:
        if limit <= 0 or offset < 0:
            raise ValueError("Page limit must be positive and offset cannot be negative.")
