from collections.abc import Sequence
from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from trading_simulator.config.constants import MarketDataSource, OrderSide
from trading_simulator.data.database.models import (
    LiquidityConsumption,
    LiquidityReservationRecord,
    MarketLiquidityPool,
)


class LiquidityRepository:
    """Persist shared liquidity state with row locks in the caller's transaction."""

    def __init__(self, session: Session) -> None:
        self._session = session

    @property
    def session(self) -> Session:
        return self._session

    def ingest_level(
        self,
        *,
        source: MarketDataSource,
        symbol: str,
        side: OrderSide,
        price: int,
        observed_quantity: int,
        source_event_id: str,
        observed_at: datetime,
    ) -> tuple[UUID, bool, bool]:
        """Find or insert one indexed source level: O(log n) plus transaction flush."""
        existing_snapshot = self._session.scalar(
            select(MarketLiquidityPool).where(
                MarketLiquidityPool.source == source.value,
                MarketLiquidityPool.symbol == symbol.upper(),
                MarketLiquidityPool.side == side.value,
                MarketLiquidityPool.price == price,
                MarketLiquidityPool.source_event_id == source_event_id,
            )
        )
        if existing_snapshot is not None:
            if (
                existing_snapshot.observed_quantity != observed_quantity
                or existing_snapshot.observed_at != observed_at
            ):
                existing_snapshot.needs_reconciliation = True
                self._session.flush()
            return (
                existing_snapshot.pool_id,
                False,
                existing_snapshot.needs_reconciliation,
            )

        current = self._session.scalar(
            select(MarketLiquidityPool)
            .where(
                MarketLiquidityPool.source == source.value,
                MarketLiquidityPool.symbol == symbol.upper(),
                MarketLiquidityPool.side == side.value,
                MarketLiquidityPool.price == price,
            )
            .order_by(MarketLiquidityPool.observed_at.desc())
            .with_for_update()
        )
        if current is not None:
            current.needs_reconciliation = True
            self._session.flush()
            return current.pool_id, False, True

        level = MarketLiquidityPool(
            source=source.value,
            symbol=symbol.upper(),
            side=side.value,
            price=price,
            observed_quantity=observed_quantity,
            reserved_quantity=0,
            consumed_quantity=0,
            observed_at=observed_at,
            source_event_id=source_event_id,
            needs_reconciliation=False,
        )
        self._session.add(level)
        self._session.flush()
        return level.pool_id, True, False

    def reconcile_full_snapshot(
        self,
        *,
        symbol: str,
        bids: Sequence[tuple[int, int]],
        asks: Sequence[tuple[int, int]],
        source_event_id: str | None,
        observed_at: datetime,
    ) -> bool:
        """Replace one validated SSI full book while preserving active holds: O(log n + L)."""
        normalized_symbol = symbol.upper()
        incoming = {
            (side.value, price): quantity
            for side, levels in ((OrderSide.BUY, bids), (OrderSide.SELL, asks))
            for price, quantity in levels
            if quantity > 0
        }
        current_levels = list(
            self._session.scalars(
                select(MarketLiquidityPool)
                .where(
                    MarketLiquidityPool.source == MarketDataSource.SSI.value,
                    MarketLiquidityPool.symbol == normalized_symbol,
                )
                .with_for_update()
            )
        )
        needs_reconciliation = False
        for current in current_levels:
            key = (current.side, current.price)
            quantity = incoming.pop(key, None)
            held_quantity = current.reserved_quantity + current.consumed_quantity
            if quantity is None:
                if held_quantity:
                    current.needs_reconciliation = True
                    needs_reconciliation = True
                    continue
                current.observed_quantity = 0
            elif quantity < held_quantity:
                current.needs_reconciliation = True
                needs_reconciliation = True
                continue
            else:
                current.observed_quantity = quantity
                current.needs_reconciliation = False
            current.source_event_id = source_event_id
            current.observed_at = observed_at

        for (side, price), quantity in incoming.items():
            self._session.add(
                MarketLiquidityPool(
                    source=MarketDataSource.SSI.value,
                    symbol=normalized_symbol,
                    side=side,
                    price=price,
                    observed_quantity=quantity,
                    reserved_quantity=0,
                    consumed_quantity=0,
                    observed_at=observed_at,
                    source_event_id=source_event_id,
                    needs_reconciliation=False,
                )
            )
        self._session.flush()
        return needs_reconciliation

    def levels(
        self, source: MarketDataSource, symbol: str, side: OrderSide
    ) -> tuple[MarketLiquidityPool, ...]:
        """Read an indexed, price-ordered level range: O(log n + L) for L rows."""
        statement = (
            select(MarketLiquidityPool)
            .where(
                MarketLiquidityPool.source == source.value,
                MarketLiquidityPool.symbol == symbol.upper(),
                MarketLiquidityPool.side == side.value,
                MarketLiquidityPool.needs_reconciliation.is_(False),
                MarketLiquidityPool.observed_quantity
                > MarketLiquidityPool.reserved_quantity
                + MarketLiquidityPool.consumed_quantity,
            )
            .order_by(
                MarketLiquidityPool.price.asc()
                if side == OrderSide.SELL
                else MarketLiquidityPool.price.desc()
            )
        )
        return tuple(self._session.scalars(statement))

    def needs_reconciliation(self, source: MarketDataSource, symbol: str) -> bool:
        return (
            self._session.scalar(
                select(MarketLiquidityPool.pool_id)
                .where(
                    MarketLiquidityPool.source == source.value,
                    MarketLiquidityPool.symbol == symbol.upper(),
                    MarketLiquidityPool.needs_reconciliation.is_(True),
                )
                .limit(1)
            )
            is not None
        )

    def available(self, pool_id: UUID) -> int:
        level = self._session.get(MarketLiquidityPool, pool_id)
        if level is None:
            raise KeyError(f"Unknown liquidity pool {pool_id}.")
        return (
            level.observed_quantity
            - level.reserved_quantity
            - level.consumed_quantity
        )

    def reserve(
        self,
        pool_id: UUID,
        requested_quantity: int,
        *,
        reservation_id: UUID | None = None,
    ) -> tuple[UUID, int] | None:
        """Lock and reserve one row: O(log n) indexed lookup plus row lock."""
        level = self._locked_level(pool_id)
        if level.needs_reconciliation:
            return None
        quantity = min(
            requested_quantity,
            level.observed_quantity
            - level.reserved_quantity
            - level.consumed_quantity,
        )
        if quantity <= 0:
            return None
        reservation_key = reservation_id or uuid4()
        level.reserved_quantity += quantity
        self._session.add(
            LiquidityReservationRecord(
                reservation_id=reservation_key,
                pool_id=pool_id,
                original_quantity=quantity,
                remaining_quantity=quantity,
                status="ACTIVE",
            )
        )
        self._session.flush()
        return reservation_key, quantity

    def consume(
        self,
        reservation_id: UUID,
        quantity: int,
        execution_id: UUID,
    ) -> bool:
        """Lock reservation/pool and append consumption: O(log n) indexed lookups."""
        previous = self._session.scalar(
            select(LiquidityConsumption.consumption_id).where(
                LiquidityConsumption.execution_id == execution_id
            )
        )
        if previous is not None:
            return False
        reservation = self._session.scalar(
            select(LiquidityReservationRecord)
            .where(LiquidityReservationRecord.reservation_id == reservation_id)
            .with_for_update()
        )
        previous = self._session.scalar(
            select(LiquidityConsumption.consumption_id).where(
                LiquidityConsumption.execution_id == execution_id
            )
        )
        if previous is not None:
            return False
        if reservation is None or reservation.status != "ACTIVE":
            raise ValueError("Liquidity reservation is not active.")
        if quantity <= 0 or quantity > reservation.remaining_quantity:
            raise ValueError("Execution exceeds its active liquidity reservation.")
        level = self._locked_level(reservation.pool_id)
        if quantity > level.reserved_quantity:
            raise ValueError("Execution exceeds reserved shared liquidity.")
        level.reserved_quantity -= quantity
        level.consumed_quantity += quantity
        reservation.remaining_quantity -= quantity
        if reservation.remaining_quantity == 0:
            reservation.status = "CONSUMED"
        self._session.add(
            LiquidityConsumption(
                pool_id=reservation.pool_id,
                execution_id=execution_id,
                quantity=quantity,
            )
        )
        self._session.flush()
        return True

    def release(self, reservation_id: UUID) -> int:
        """Lock reservation/pool and return remaining quantity: O(log n) lookups."""
        reservation = self._session.scalar(
            select(LiquidityReservationRecord)
            .where(LiquidityReservationRecord.reservation_id == reservation_id)
            .with_for_update()
        )
        if reservation is None or reservation.status != "ACTIVE":
            return 0
        remaining = reservation.remaining_quantity
        if remaining:
            level = self._locked_level(reservation.pool_id)
            if level.reserved_quantity < remaining:
                raise ValueError("Persisted liquidity reservation exceeds its pool reserve.")
            level.reserved_quantity -= remaining
        reservation.remaining_quantity = 0
        reservation.status = "RELEASED"
        self._session.flush()
        return remaining

    def _locked_level(self, pool_id: UUID) -> MarketLiquidityPool:
        level = self._session.scalar(
            select(MarketLiquidityPool)
            .where(MarketLiquidityPool.pool_id == pool_id)
            .with_for_update()
        )
        if level is None:
            raise KeyError(f"Unknown liquidity pool {pool_id}.")
        return level
