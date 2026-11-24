from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from trading_simulator.data.database.models import PortfolioPosition


class PortfolioRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def get_position(self, account_id: UUID, symbol: str) -> PortfolioPosition | None:
        """Unique-index holding lookup: O(log n) in the database."""
        statement = select(PortfolioPosition).where(
            PortfolioPosition.account_id == account_id,
            PortfolioPosition.symbol == symbol.upper(),
        )
        return self._session.scalar(statement)

    def list_positions(
        self, account_id: UUID, *, limit: int = 100, offset: int = 0
    ) -> list[PortfolioPosition]:
        """Paginated account holdings lookup: O(log n + k), where k is page size."""
        statement = (
            select(PortfolioPosition)
            .where(PortfolioPosition.account_id == account_id)
            .order_by(PortfolioPosition.symbol)
            .offset(offset)
            .limit(limit)
        )
        return list(self._session.scalars(statement))
