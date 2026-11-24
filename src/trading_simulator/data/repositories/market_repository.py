import json
from collections.abc import Sequence

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.orm import Session

from trading_simulator.data.database.models import MarketQuote, Security


class MarketCache:
    """Redis cache with exact-key invalidation for market, reference, and config data."""

    def __init__(self, redis: Redis, *, ttl_seconds: int = 30) -> None:
        if ttl_seconds <= 0:
            raise ValueError("Cache TTL must be positive")
        self._redis = redis
        self._ttl_seconds = ttl_seconds

    async def get_security(self, symbol: str) -> dict[str, object] | None:
        return await self._get(f"security:{symbol.upper()}")

    async def set_security(self, symbol: str, value: dict[str, object]) -> None:
        await self._set(f"security:{symbol.upper()}", value)

    async def invalidate_security(self, symbol: str) -> None:
        await self._invalidate(f"security:{symbol.upper()}")

    async def get_quote(self, symbol: str) -> dict[str, object] | None:
        return await self._get(f"market:quote:{symbol.upper()}")

    async def set_quote(self, symbol: str, value: dict[str, object]) -> None:
        await self._set(f"market:quote:{symbol.upper()}", value)

    async def invalidate_quote(self, symbol: str) -> None:
        await self._invalidate(f"market:quote:{symbol.upper()}")

    async def get_config(self, config_key: str) -> dict[str, object] | None:
        return await self._get(f"config:{config_key}")

    async def set_config(self, config_key: str, value: dict[str, object]) -> None:
        await self._set(f"config:{config_key}", value)

    async def invalidate_config(self, config_key: str) -> None:
        await self._invalidate(f"config:{config_key}")

    async def _get(self, key: str) -> dict[str, object] | None:
        """One exact-key Redis read: O(1) average."""
        cached = await self._redis.get(key)
        if cached is None:
            return None
        value = json.loads(cached)
        if not isinstance(value, dict):
            raise TypeError(f"Cached value for {key} must be a JSON object")
        return value

    async def _set(self, key: str, value: dict[str, object]) -> None:
        """One exact-key Redis write with TTL: O(1) average."""
        await self._redis.set(key, json.dumps(value, separators=(",", ":")), ex=self._ttl_seconds)

    async def _invalidate(self, key: str) -> None:
        """One exact-key invalidation without a keyspace scan: O(1) average."""
        await self._redis.delete(key)


class MarketRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def get_security(self, symbol: str) -> Security | None:
        """Primary-key lookup: O(log n) in the database, O(1) if identity-mapped."""
        return self._session.get(Security, symbol.upper())

    def list_securities(self, *, limit: int = 100, offset: int = 0) -> list[Security]:
        statement = select(Security).order_by(Security.symbol).offset(offset).limit(limit)
        return list(self._session.scalars(statement))

    def latest_quote(self, symbol: str) -> MarketQuote | None:
        """Indexed latest-value lookup: O(log n) plus one-row retrieval."""
        statement = (
            select(MarketQuote)
            .where(MarketQuote.symbol == symbol.upper())
            .order_by(MarketQuote.observed_at.desc())
            .limit(1)
        )
        return self._session.scalar(statement)

    def add_quotes(self, quotes: Sequence[MarketQuote]) -> None:
        self._session.add_all(quotes)
