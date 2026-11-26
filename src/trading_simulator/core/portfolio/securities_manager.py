from uuid import UUID

from trading_simulator.core.portfolio.position_manager import PositionManager
from trading_simulator.data.database.models import PortfolioPosition


class SecuritiesManager:
    """Expose holdings through the indexed portfolio position manager."""

    def __init__(self, positions: PositionManager) -> None:
        self._positions = positions

    def holding(self, account_id: UUID, symbol: str) -> PortfolioPosition | None:
        """Resolve one holding in O(1) average with repository index on cold cache."""
        return self._positions.get_position(account_id, symbol)

    def holdings(self, account_id: UUID, *, limit: int = 100,
                 offset: int = 0) -> list[PortfolioPosition]:
        """Read a page in O(log n + k), where k is page size."""
        return self._positions.list_positions(account_id, limit=limit, offset=offset)
