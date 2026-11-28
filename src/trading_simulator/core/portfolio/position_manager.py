from uuid import UUID

from trading_simulator.data.database.models import PortfolioPosition
from trading_simulator.data.repositories.portfolio_repository import PortfolioRepository


class PositionManager:
    """Session-scoped position lookup over the account-indexed portfolio repository."""

    def __init__(self, repository: PortfolioRepository) -> None:
        self._repository = repository
        self._cache: dict[tuple[UUID, str], PortfolioPosition | None] = {}

    def get_position(self, account_id: UUID, symbol: str) -> PortfolioPosition | None:
        """Return a cached position in O(1) average; an uncached lookup uses its DB index."""
        key = (account_id, symbol.upper())
        if key not in self._cache:
            self._cache[key] = self._repository.get_position(*key)
        return self._cache[key]

    def list_positions(
        self, account_id: UUID, *, limit: int = 100, offset: int = 0
    ) -> list[PortfolioPosition]:
        """Load an indexed page in O(log n + k), where k is the page size."""
        positions = self._repository.list_positions(account_id, limit=limit, offset=offset)
        for position in positions:
            self._cache[(account_id, position.symbol.upper())] = position
        return positions

    def invalidate(self, account_id: UUID, symbol: str | None = None) -> None:
        if symbol is None:
            self._cache = {
                key: value for key, value in self._cache.items() if key[0] != account_id
            }
        else:
            self._cache.pop((account_id, symbol.upper()), None)
