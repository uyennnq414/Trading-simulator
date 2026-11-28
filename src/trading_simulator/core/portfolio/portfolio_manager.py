from uuid import UUID

from sqlalchemy.orm import Session

from trading_simulator.core.portfolio.portfolio_snapshot import PortfolioSnapshotManager
from trading_simulator.core.portfolio.portfolio_valuation import (
    PortfolioValuation,
    PortfolioValuator,
)
from trading_simulator.core.portfolio.position_manager import PositionManager
from trading_simulator.data.repositories.portfolio_repository import PortfolioRepository


class PortfolioManager:
    """Coordinate account positions, valuation, and persistent portfolio snapshots."""

    def __init__(self, session: Session) -> None:
        self._repository = PortfolioRepository(session)
        self.positions = PositionManager(self._repository)
        self.valuator = PortfolioValuator(session)
        self.snapshots = PortfolioSnapshotManager(session, valuator=self.valuator)

    def value(self, account_id: UUID) -> PortfolioValuation:
        return self.valuator.value(account_id)
