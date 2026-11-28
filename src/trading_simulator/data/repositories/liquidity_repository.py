from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from trading_simulator.config.constants import MarketDataSource, OrderSide
from trading_simulator.data.database.models import (
    Execution,
    LiquidityConsumption,
    LiquidityReservationRecord,
    MarketLiquidityPool,
    ScopedMarketSnapshotState,
    SimulationAccount,
)


class LiquidityRepository:
    """Persist shared liquidity state with row locks in the caller's transaction."""

    def __init__(
        self, session: Session, simulation_session_id: UUID | None = None,
        source: MarketDataSource | None = None,
    ) -> None:
        if (simulation_session_id is None) != (source is None):
            raise ValueError("A matching pool requires both a source and a simulation session.")
        self._session = session
        self.simulation_session_id = simulation_session_id
        self.source = source

    @property
    def session(self) -> Session:
        return self._session

    def _scope(self, source: MarketDataSource | None = None):
        if self.source is not None and source is not None and source != self.source:
            raise ValueError("Liquidity source does not match the pool scope.")
        selected = self.source or source
        return (
            MarketLiquidityPool.simulation_session_id == self.simulation_session_id,
            *([MarketLiquidityPool.source == selected.value] if selected is not None else []),
        )

    def has_legacy_consumption(self, symbol: str) -> bool:
        """Older unscoped executions cannot be used to reconstruct a safe budget."""
        if self.simulation_session_id is None:
            return False
        return self._session.scalar(
            select(Execution.execution_id)
            .join(SimulationAccount, Execution.account_id == SimulationAccount.account_id)
            .join(MarketLiquidityPool, Execution.liquidity_pool_id == MarketLiquidityPool.pool_id)
            .where(
                SimulationAccount.simulation_session_id == self.simulation_session_id,
                Execution.symbol == symbol,
                MarketLiquidityPool.simulation_session_id.is_(None),
            )
            .limit(1)
        ) is not None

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
        if source != MarketDataSource.FAKE:
            raise ValueError("Single-level seeding is unsupported for observed market data.")
        existing_snapshot = self._session.scalar(
            select(MarketLiquidityPool).where(
                *self._scope(source),
                MarketLiquidityPool.symbol == symbol.upper(),
                MarketLiquidityPool.side == side.value,
                MarketLiquidityPool.price == price,
                MarketLiquidityPool.source_event_id == (
                    source_event_id if self.simulation_session_id is None else None
                ),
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
                *self._scope(source),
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
            simulation_session_id=self.simulation_session_id,
            source=source.value,
            symbol=symbol.upper(),
            side=side.value,
            price=price,
            observed_quantity=observed_quantity,
            reserved_quantity=0,
            consumed_quantity=0,
            observed_at=observed_at,
            source_event_id=source_event_id if self.simulation_session_id is None else None,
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
        previous_depth: dict[tuple[str, int], int] | None = None,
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
                    *self._scope(MarketDataSource.SSI),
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
            if previous_depth is not None:
                # Keep the effective budget separate from the last provider quantity.
                # The previous provider quantities come from the committed snapshot audit.
                available = max(0, current.observed_quantity - held_quantity)
                old_observed = previous_depth.get(key)
                if quantity is None:
                    available = 0
                elif old_observed is None:
                    # The verified view contains this price again. Do not restore old fills.
                    available = max(0, quantity - held_quantity)
                elif quantity < old_observed:
                    available = min(available, max(0, quantity - current.reserved_quantity))
                else:
                    available += quantity - old_observed
                current.observed_quantity = held_quantity + available
                current.needs_reconciliation = False
                if self.simulation_session_id is None:
                    current.source_event_id = source_event_id
                current.observed_at = observed_at
                continue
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
            if self.simulation_session_id is None:
                current.source_event_id = source_event_id
            current.observed_at = observed_at

        for (side, price), quantity in incoming.items():
            self._session.add(
                MarketLiquidityPool(
                    simulation_session_id=self.simulation_session_id,
                    source=MarketDataSource.SSI.value,
                    symbol=normalized_symbol,
                    side=side,
                    price=price,
                    observed_quantity=quantity,
                    reserved_quantity=0,
                    consumed_quantity=0,
                    observed_at=observed_at,
                    source_event_id=source_event_id if self.simulation_session_id is None else None,
                    needs_reconciliation=False,
                )
            )
        self._session.flush()
        return needs_reconciliation

    def apply_conservative_visible_depth(
        self, *,
        symbol: str,
        bids: Sequence[tuple[int, int]],
        asks: Sequence[tuple[int, int]],
        fingerprint: str,
        observed_at: datetime,
        row_id: int,
    ) -> bool:
        """Persist the historical budget in the caller's write transaction.

        One indexed scope lookup plus O(L) work and memory for at most six levels.
        The first eligible book defines the only levels that can receive quantity.
        """
        if self.source != MarketDataSource.SQLITE_HISTORICAL or self.simulation_session_id is None:
            raise ValueError("Conservative historical depth requires a scoped historical pool.")
        symbol = symbol.upper()
        if observed_at.utcoffset() is None or row_id < 1:
            raise ValueError("A dated local quote and its archive row ID are required.")
        observed_at = observed_at.astimezone(UTC)
        key = (self.source.value, self.simulation_session_id, symbol)
        state = self._session.get(ScopedMarketSnapshotState, key)
        if state is not None:
            updated_at = state.updated_at.replace(tzinfo=state.updated_at.tzinfo or UTC)
            if (observed_at, row_id) <= (updated_at, state.last_sequence):
                return False
            state.updated_at = observed_at
            state.last_sequence = row_id
            if fingerprint == state.last_fingerprint:
                return False
        levels = tuple(self._session.scalars(
            select(MarketLiquidityPool).where(*self._scope(), MarketLiquidityPool.symbol == symbol)
        ))
        if state is None and (levels or self.has_legacy_consumption(symbol)):
            # Missing state must never be treated as the first available depth.
            return False

        depth = {
            (side.value, price): quantity
            for side, quotes in ((OrderSide.BUY, bids), (OrderSide.SELL, asks))
            for price, quantity in quotes
        }
        if state is None and not depth:
            return False
        if state is None:
            state = ScopedMarketSnapshotState(
                source=self.source.value, simulation_session_id=self.simulation_session_id,
                symbol=symbol, last_sequence=row_id, updated_at=observed_at,
            )
            self._session.add(state)
            self._session.add_all(
                MarketLiquidityPool(
                    simulation_session_id=self.simulation_session_id, source=self.source.value,
                    symbol=symbol, side=side, price=price, observed_quantity=quantity,
                    reserved_quantity=0, consumed_quantity=0, observed_at=observed_at,
                )
                for (side, price), quantity in depth.items()
            )
        else:
            for level in levels:
                held = level.reserved_quantity + level.consumed_quantity
                observed = depth.get((level.side, level.price), 0)
                available = min(level.observed_quantity - held, max(0, observed - level.reserved_quantity))
                level.observed_quantity = held + available
                level.observed_at = observed_at
        state.last_fingerprint = fingerprint
        state.last_observed_at = observed_at
        self._session.flush()
        return True

    def apply_visible_depth_snapshot(
        self, *,
        symbol: str,
        bids: Sequence[tuple[int, int]],
        asks: Sequence[tuple[int, int]],
        fingerprint: str,
        observed_at: datetime,
        row_id: int,
        replenish_window: timedelta = timedelta(seconds=60),
    ) -> bool:
        """Historical policy VISIBLE_DEPTH_SNAPSHOT_REPLENISHMENT (phương án C, phần A).

        Each eligible quote is treated as a snapshot of the three visible levels:
        available = visible quantity − in-flight reservations − quantity this session
        consumed at that level during the last ``replenish_window`` of simulated time
        (the recorded market never reflects the simulator's own fills). New prices get
        quantity; levels absent from the snapshot drop to zero. O(L) for L <= 6 levels
        plus one grouped consumption query.
        """
        if self.source != MarketDataSource.SQLITE_HISTORICAL or self.simulation_session_id is None:
            raise ValueError("Historical depth requires a scoped historical pool.")
        symbol = symbol.upper()
        if observed_at.utcoffset() is None or row_id < 1:
            raise ValueError("A dated local quote and its archive row ID are required.")
        observed_at = observed_at.astimezone(UTC)
        key = (self.source.value, self.simulation_session_id, symbol)
        state = self._session.get(ScopedMarketSnapshotState, key)
        if state is not None:
            updated_at = state.updated_at.replace(tzinfo=state.updated_at.tzinfo or UTC)
            if (observed_at, row_id) <= (updated_at, state.last_sequence):
                return False
            state.updated_at = observed_at
            state.last_sequence = row_id
            if fingerprint == state.last_fingerprint:
                return False
        else:
            state = ScopedMarketSnapshotState(
                source=self.source.value, simulation_session_id=self.simulation_session_id,
                symbol=symbol, last_sequence=row_id, updated_at=observed_at,
            )
            self._session.add(state)
        depth = {
            (side.value, price): quantity
            for side, quotes in ((OrderSide.BUY, bids), (OrderSide.SELL, asks))
            for price, quantity in quotes
        }
        levels = {
            (level.side, level.price): level
            for level in self._session.scalars(
                select(MarketLiquidityPool).where(*self._scope(), MarketLiquidityPool.symbol == symbol)
            )
        }
        recent: dict[UUID, int] = {}
        if levels:
            since = observed_at - replenish_window
            recent = dict(self._session.execute(
                select(LiquidityConsumption.pool_id, func.sum(LiquidityConsumption.quantity))
                .join(Execution, Execution.execution_id == LiquidityConsumption.execution_id)
                .where(
                    LiquidityConsumption.pool_id.in_([level.pool_id for level in levels.values()]),
                    Execution.executed_at > since,
                )
                .group_by(LiquidityConsumption.pool_id)
            ).all())
        for (side, price), quantity in depth.items():
            level = levels.get((side, price))
            if level is None:
                self._session.add(MarketLiquidityPool(
                    simulation_session_id=self.simulation_session_id, source=self.source.value,
                    symbol=symbol, side=side, price=price, observed_quantity=quantity,
                    reserved_quantity=0, consumed_quantity=0, observed_at=observed_at,
                ))
                continue
            held = level.reserved_quantity + level.consumed_quantity
            available = max(0, quantity - level.reserved_quantity - int(recent.get(level.pool_id) or 0))
            level.observed_quantity = held + available
            level.observed_at = observed_at
        for key_level, level in levels.items():
            if key_level not in depth:
                level.observed_quantity = level.reserved_quantity + level.consumed_quantity
                level.observed_at = observed_at
        state.last_fingerprint = fingerprint
        state.last_observed_at = observed_at
        self._session.flush()
        return True

    def grant_trade_liquidity(
        self, *, symbol: str, side: OrderSide, price: int, quantity: int, observed_at: datetime,
    ) -> None:
        """Phương án C, phần B: temporary liquidity derived from a recorded trade.

        A trade printed at or through a resting limit order means a counterparty traded
        at that price; the simulator offers that quantity at the order's own price on
        the opposite side. The next quote snapshot resets the level (it is not visible).
        """
        if self.source != MarketDataSource.SQLITE_HISTORICAL or self.simulation_session_id is None:
            raise ValueError("Trade liquidity requires a scoped historical pool.")
        if quantity <= 0 or price <= 0 or observed_at.utcoffset() is None:
            raise ValueError("Trade liquidity needs a positive price, quantity and a dated time.")
        level = self._session.scalar(
            select(MarketLiquidityPool).where(
                *self._scope(), MarketLiquidityPool.symbol == symbol.upper(),
                MarketLiquidityPool.side == side.value, MarketLiquidityPool.price == price,
            ).with_for_update()
        )
        if level is None:
            self._session.add(MarketLiquidityPool(
                simulation_session_id=self.simulation_session_id, source=self.source.value,
                symbol=symbol.upper(), side=side.value, price=price, observed_quantity=quantity,
                reserved_quantity=0, consumed_quantity=0, observed_at=observed_at.astimezone(UTC),
            ))
        else:
            held = level.reserved_quantity + level.consumed_quantity
            available = max(0, level.observed_quantity - held)
            level.observed_quantity = held + available + quantity
            level.observed_at = observed_at.astimezone(UTC)
        self._session.flush()

    def revoke_trade_liquidity(self, *, symbol: str, side: OrderSide, price: int, quantity: int) -> int:
        """Remove up to ``quantity`` unreserved, unconsumed shares granted from recorded trades at one level.

        Used after a historical auction so auction-derived liquidity is never consumed later. O(log n)."""
        if quantity <= 0:
            return 0
        level = self._session.scalar(
            select(MarketLiquidityPool).where(
                *self._scope(), MarketLiquidityPool.symbol == symbol.upper(),
                MarketLiquidityPool.side == side.value, MarketLiquidityPool.price == price,
            ).with_for_update()
        )
        if level is None:
            return 0
        available = max(0, level.observed_quantity - level.reserved_quantity - level.consumed_quantity)
        removed = min(quantity, available)
        level.observed_quantity -= removed
        self._session.flush()
        return removed

    def levels(
        self, source: MarketDataSource, symbol: str, side: OrderSide
    ) -> tuple[MarketLiquidityPool, ...]:
        """Read an indexed, price-ordered level range: O(log n + L) for L rows."""
        statement = (
            select(MarketLiquidityPool)
            .where(
                *self._scope(source),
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
                    *self._scope(source),
                    MarketLiquidityPool.symbol == symbol.upper(),
                    MarketLiquidityPool.needs_reconciliation.is_(True),
                )
                .limit(1)
            )
            is not None
        )

    def available(self, pool_id: UUID) -> int:
        level = self._session.scalar(
            select(MarketLiquidityPool).where(MarketLiquidityPool.pool_id == pool_id, *self._scope())
        )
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
        execution = self._session.get(Execution, execution_id)
        if execution is None or execution.liquidity_pool_id != level.pool_id:
            raise ValueError("Execution does not reference the reserved liquidity level.")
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
        level = self._locked_level(reservation.pool_id)
        if remaining:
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
            .where(MarketLiquidityPool.pool_id == pool_id, *self._scope())
            .with_for_update()
        )
        if level is None:
            raise KeyError(f"Unknown liquidity pool {pool_id}.")
        return level
