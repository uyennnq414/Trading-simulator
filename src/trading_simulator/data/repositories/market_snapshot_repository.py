from datetime import datetime
from typing import Any

from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from trading_simulator.config.constants import MarketDataSource
from trading_simulator.data.database.models import MarketSnapshotReceipt


class MarketSnapshotRepository:
    """Persist whole-snapshot receipts idempotently; receipt writes stay in caller tx."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def record(
        self,
        *,
        source: MarketDataSource,
        symbol: str,
        fingerprint: str,
        source_event_id: str | None,
        sequence: int | None,
        semantics: str | None,
        status: str,
        observed_at: datetime,
        payload: dict[str, Any],
    ) -> bool:
        values = {
            "source": source.value,
            "symbol": symbol.upper(),
            "fingerprint": fingerprint,
            "source_event_id": source_event_id,
            "sequence": sequence,
            "semantics": semantics,
            "status": status,
            "observed_at": observed_at,
            "payload": payload,
        }
        statement = (
            sqlite_insert(MarketSnapshotReceipt)
            .values(**values)
            .on_conflict_do_nothing(
                index_elements=["source", "symbol", "fingerprint"]
            )
        )
        result = self._session.execute(statement)
        return result.rowcount == 1
