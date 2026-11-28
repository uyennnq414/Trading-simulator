from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import exists, select
from sqlalchemy.orm import Session

from trading_simulator.config.settings import ConfigError
from trading_simulator.services.settlement_service import SettlementService
from trading_simulator.core.portfolio.portfolio_snapshot import PortfolioSnapshotManager
from trading_simulator.data.database.models import PortfolioSnapshot, SimulationAccount, SimulationSession

_VIETNAM_TIMEZONE = ZoneInfo("Asia/Ho_Chi_Minh")


@dataclass(frozen=True, slots=True)
class SettlementCycle:
    scheduled: int
    settled: int


class SettlementScheduler:
    """Poll configured calendars and settle due obligations in bounded batches."""

    def __init__(
        self,
        session_factory: Callable[[], Session],
        *,
        page_size: int = 100,
        clock: Callable[[], datetime] = lambda: datetime.now(_VIETNAM_TIMEZONE),
    ) -> None:
        if page_size <= 0:
            raise ValueError("Settlement scheduler page size must be positive.")
        self._session_factory = session_factory
        self._page_size = page_size
        self._clock = clock
        self._snapshot_cursor = None

    def run_once(self) -> SettlementCycle:
        today = self._clock().astimezone(_VIETNAM_TIMEZONE).date()
        with self._session_factory() as session:
            service = SettlementService(session)
            scheduled, settled = service.run_once(today, self._page_size)
        self._snapshot_active_accounts()
        return SettlementCycle(scheduled=scheduled, settled=settled)

    def _snapshot_active_accounts(self) -> None:
        now = self._clock().astimezone(UTC)
        with self._session_factory() as session:
            statement = select(SimulationAccount.account_id).join(
                SimulationSession, SimulationSession.simulation_session_id == SimulationAccount.simulation_session_id,
            ).where(
                SimulationSession.status == "ACTIVE",
                SimulationSession.profile_id.is_distinct_from("SQLITE_HISTORICAL"),
                SimulationAccount.is_active.is_(True),
                SimulationAccount.account_type == "CASH",
                ~exists().where(
                    PortfolioSnapshot.account_id == SimulationAccount.account_id,
                    PortfolioSnapshot.snapshot_at > now - timedelta(seconds=60),
                ),
            )
            if self._snapshot_cursor is not None:
                statement = statement.where(SimulationAccount.account_id > self._snapshot_cursor)
            ids = list(session.scalars(statement.order_by(SimulationAccount.account_id).limit(self._page_size)))
        self._snapshot_cursor = ids[-1] if len(ids) == self._page_size else None
        for account_id in ids:
            with self._session_factory() as session, session.begin():
                still_active = session.scalar(select(SimulationAccount.account_id).join(
                    SimulationSession, SimulationSession.simulation_session_id == SimulationAccount.simulation_session_id,
                ).where(
                    SimulationAccount.account_id == account_id,
                    SimulationAccount.is_active.is_(True),
                    SimulationSession.status == "ACTIVE",
                    SimulationSession.profile_id.is_distinct_from("SQLITE_HISTORICAL"),
                    ~exists().where(
                        PortfolioSnapshot.account_id == account_id,
                        PortfolioSnapshot.snapshot_at > now - timedelta(seconds=60),
                    ),
                ))
                if still_active is not None:
                    try:
                        PortfolioSnapshotManager(session).create(
                            account_id, as_of=now,
                            idempotency_key=f"periodic:{account_id}:{int(now.timestamp()) // 60}",
                            only_if_changed=True,
                        )
                    except ConfigError:
                        continue
