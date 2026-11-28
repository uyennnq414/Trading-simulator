import asyncio
import json
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from hashlib import sha256
from uuid import UUID, uuid4

from sqlalchemy.orm import Session

from trading_simulator.config.constants import MarketDataSource, OrderSide
from trading_simulator.config.settings import ConfigError
from trading_simulator.data.repositories.liquidity_repository import LiquidityRepository
from trading_simulator.data.repositories.market_snapshot_repository import (
    MarketSnapshotRepository,
)


class SnapshotDisposition(StrEnum):
    DUPLICATE = "DUPLICATE"
    NEEDS_RECONCILIATION = "NEEDS_RECONCILIATION"


@dataclass(frozen=True, slots=True)
class SnapshotLevel:
    price: int
    quantity: int


@dataclass(frozen=True, slots=True)
class SSIMarketSnapshot:
    symbol: str
    observed_at: datetime
    bids: tuple[SnapshotLevel, ...]
    asks: tuple[SnapshotLevel, ...]
    source_event_id: str | None = None
    sequence: int | None = None
    semantics: str | None = None
    fingerprint: str | None = None


@dataclass(frozen=True, slots=True)
class SnapshotReceipt:
    fingerprint: str
    disposition: SnapshotDisposition
    source_event_id: str | None


@dataclass(slots=True)
class LiquidityLevel:
    pool_id: UUID
    source: str
    symbol: str
    side: OrderSide
    price: int
    observed_quantity: int
    reserved_quantity: int
    consumed_quantity: int
    source_event_id: str
    observed_at: datetime
    needs_reconciliation: bool = False

    @property
    def available_quantity(self) -> int:
        return self.observed_quantity - self.reserved_quantity - self.consumed_quantity


@dataclass(frozen=True, slots=True)
class LiquidityReservation:
    reservation_id: UUID
    pool_id: UUID
    quantity: int


class SharedMarketLiquidityPool:
    """A locked, source-bound shared pool; unseen snapshots never replenish a level."""

    def __init__(
        self,
        source: MarketDataSource | str = MarketDataSource.FAKE,
        *,
        snapshot_repository: MarketSnapshotRepository | None = None,
        liquidity_repository: LiquidityRepository | None = None,
    ) -> None:
        try:
            self.source = MarketDataSource(source.upper())
        except ValueError as exc:
            raise ValueError(f"Unsupported market data source: {source!r}.") from exc
        self._snapshot_repository = snapshot_repository
        self._liquidity_repository = liquidity_repository
        if liquidity_repository is not None and liquidity_repository.source not in (None, self.source):
            raise ConfigError("Persistent liquidity scope does not match the market source.")
        self._levels: dict[UUID, LiquidityLevel] = {}
        self._level_keys: dict[tuple[str, OrderSide, int], UUID] = {}
        self._reconciliation_symbols: set[str] = set()
        self._reservations: dict[UUID, LiquidityReservation] = {}
        self._reservation_remaining: dict[UUID, int] = {}
        self._consumed_execution_ids: set[UUID] = set()
        self._consumptions: dict[UUID, tuple[UUID, UUID, int]] = {}
        self._lock = asyncio.Lock()

    async def ingest_snapshot(
        self,
        *,
        symbol: str,
        side: OrderSide,
        price: int,
        observed_quantity: int,
        source_event_id: str,
        observed_at: datetime,
    ) -> tuple[UUID, bool]:
        """Ingest one snapshot level once; lookup/insert is O(1) average under the lock."""
        if self.source != MarketDataSource.FAKE:
            raise ConfigError("Observed depth must enter through its source-specific validation.")
        if price <= 0 or observed_quantity < 0 or not source_event_id.strip():
            raise ValueError("Liquidity snapshot requires positive price, nonnegative quantity, and ID.")
        normalized_symbol = symbol.upper()
        level_key = (normalized_symbol, side, price)
        async with self._lock:
            if self._liquidity_repository is not None:
                pool_id, created, needs_reconciliation = (
                    self._liquidity_repository.ingest_level(
                        source=self.source,
                        symbol=normalized_symbol,
                        side=side,
                        price=price,
                        observed_quantity=observed_quantity,
                        source_event_id=source_event_id,
                        observed_at=observed_at,
                    )
                )
                if needs_reconciliation:
                    self._reconciliation_symbols.add(normalized_symbol)
                return pool_id, created
            existing_id = self._level_keys.get(level_key)
            if existing_id is not None:
                level = self._levels[existing_id]
                if (
                    level.source_event_id != source_event_id
                    or level.observed_quantity != observed_quantity
                    or level.observed_at != observed_at
                ):
                    level.needs_reconciliation = True
                    self._reconciliation_symbols.add(normalized_symbol)
                return existing_id, False
            pool_id = uuid4()
            self._levels[pool_id] = LiquidityLevel(
                pool_id=pool_id,
                source=self.source.value,
                symbol=normalized_symbol,
                side=side,
                price=price,
                observed_quantity=observed_quantity,
                reserved_quantity=0,
                consumed_quantity=0,
                source_event_id=source_event_id,
                observed_at=observed_at,
            )
            self._level_keys[level_key] = pool_id
            return pool_id, True

    async def record_ssi_snapshot(self, snapshot: SSIMarketSnapshot) -> SnapshotReceipt:
        """Fingerprint one complete SSI quote; event ID/time are opaque payload fields."""
        if self.source != MarketDataSource.SSI:
            raise ConfigError("SSI snapshots cannot be recorded in a non-SSI liquidity pool.")
        if self._snapshot_repository is None:
            raise ConfigError("SSI snapshot receipts require a transactional repository.")
        if self.simulation_session_id is not None:
            raise ConfigError("Scoped SSI depth requires the snapshot reconciliation pipeline.")
        if not snapshot.symbol.strip() or (not snapshot.bids and not snapshot.asks):
            raise ValueError("SSI snapshot requires a symbol and at least one bid or ask.")
        levels = [
            {"side": OrderSide.BUY.value, "price": item.price, "quantity": item.quantity}
            for item in snapshot.bids
        ] + [
            {"side": OrderSide.SELL.value, "price": item.price, "quantity": item.quantity}
            for item in snapshot.asks
        ]
        if any(item["price"] <= 0 or item["quantity"] < 0 for item in levels):
            raise ValueError("SSI snapshot levels require positive prices and nonnegative quantities.")
        payload = {
            "symbol": snapshot.symbol.upper(),
            "observed_at": snapshot.observed_at.isoformat(),
            "levels": sorted(levels, key=lambda item: (item["side"], item["price"])),
        }
        fingerprint = sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        async with self._lock:
            accepted = self._snapshot_repository.record(
                source=self.source,
                symbol=snapshot.symbol,
                fingerprint=fingerprint,
                source_event_id=snapshot.source_event_id,
                sequence=snapshot.sequence,
                semantics=snapshot.semantics,
                status=SnapshotDisposition.NEEDS_RECONCILIATION.value,
                observed_at=snapshot.observed_at,
                payload=payload,
            )
            self._reconciliation_symbols.add(snapshot.symbol.upper())
            disposition = (
                SnapshotDisposition.NEEDS_RECONCILIATION
                if accepted
                else SnapshotDisposition.DUPLICATE
            )
            return SnapshotReceipt(fingerprint, disposition, snapshot.source_event_id)

    async def apply_validated_ssi_snapshot(
        self, snapshot: SSIMarketSnapshot, fingerprint: str, *,
        previous_depth: dict[tuple[str, int], int] | None = None,
    ) -> bool:
        """Apply one verified sequenced depth view while retaining reservations and fills."""
        if self.source != MarketDataSource.SSI:
            raise ConfigError("Validated SSI liquidity cannot enter a non-SSI pool.")
        if snapshot.sequence is None or snapshot.sequence <= 0:
            raise ConfigError("SSI liquidity requires an adapter-provided sequence watermark.")
        if snapshot.semantics not in {"FULL_BOOK", "VISIBLE_DEPTH"}:
            raise ConfigError("SSI liquidity requires verified current-depth semantics.")

        async with self._lock:
            if self._liquidity_repository is not None:
                needs_reconciliation = self._liquidity_repository.reconcile_full_snapshot(
                    symbol=snapshot.symbol,
                    bids=tuple((item.price, item.quantity) for item in snapshot.bids),
                    asks=tuple((item.price, item.quantity) for item in snapshot.asks),
                    source_event_id=snapshot.source_event_id,
                    observed_at=snapshot.observed_at,
                    previous_depth=previous_depth,
                )
                if needs_reconciliation:
                    self._reconciliation_symbols.add(snapshot.symbol.upper())
                return needs_reconciliation

            symbol = snapshot.symbol.upper()
            incoming = {
                (side, level.price): level.quantity
                for side, levels in (
                    (OrderSide.BUY, snapshot.bids),
                    (OrderSide.SELL, snapshot.asks),
                )
                for level in levels
                if level.quantity > 0
            }
            needs_reconciliation = False
            for level in self._levels.values():
                if level.source != MarketDataSource.SSI.value or level.symbol != symbol:
                    continue
                quantity = incoming.pop((level.side, level.price), None)
                held_quantity = level.reserved_quantity + level.consumed_quantity
                if quantity is None:
                    if held_quantity:
                        level.needs_reconciliation = True
                        needs_reconciliation = True
                        continue
                    level.observed_quantity = 0
                elif quantity < held_quantity:
                    level.needs_reconciliation = True
                    needs_reconciliation = True
                    continue
                else:
                    level.observed_quantity = quantity
                    level.needs_reconciliation = False
                level.source_event_id = snapshot.source_event_id or ""
                level.observed_at = snapshot.observed_at

            for (side, price), quantity in incoming.items():
                pool_id = uuid4()
                level = LiquidityLevel(
                    pool_id=pool_id,
                    source=MarketDataSource.SSI.value,
                    symbol=symbol,
                    side=side,
                    price=price,
                    observed_quantity=quantity,
                    reserved_quantity=0,
                    consumed_quantity=0,
                    source_event_id=snapshot.source_event_id or "",
                    observed_at=snapshot.observed_at,
                )
                self._levels[pool_id] = level
                self._level_keys[(symbol, side, price)] = pool_id
            if needs_reconciliation:
                self._reconciliation_symbols.add(symbol)
            else:
                self._reconciliation_symbols.discard(symbol)
            return needs_reconciliation

    def needs_reconciliation(self, symbol: str) -> bool:
        normalized_symbol = symbol.upper()
        return (
            normalized_symbol in self._reconciliation_symbols
            or (
                self._liquidity_repository is not None
                and self._liquidity_repository.needs_reconciliation(
                    self.source, normalized_symbol
                )
            )
        )

    async def levels(self, symbol: str, side: OrderSide) -> tuple[LiquidityLevel, ...]:
        """Read levels in O(L log L) in memory or O(log n + L) with the indexed repository."""
        async with self._lock:
            if self._liquidity_repository is not None:
                return tuple(
                    LiquidityLevel(
                        pool_id=record.pool_id,
                        source=record.source,
                        symbol=record.symbol,
                        side=OrderSide(record.side),
                        price=record.price,
                        observed_quantity=record.observed_quantity,
                        reserved_quantity=record.reserved_quantity,
                        consumed_quantity=record.consumed_quantity,
                        source_event_id=record.source_event_id or "",
                        observed_at=record.observed_at,
                        needs_reconciliation=record.needs_reconciliation,
                    )
                    for record in self._liquidity_repository.levels(
                        self.source, symbol, side
                    )
                )
            candidates = [
                level
                for level in self._levels.values()
                if level.symbol == symbol.upper()
                and level.side == side
                and not level.needs_reconciliation
                and symbol.upper() not in self._reconciliation_symbols
                and level.available_quantity > 0
            ]
            candidates.sort(key=lambda level: level.price, reverse=side == OrderSide.BUY)
            return tuple(replace(level) for level in candidates)

    async def available(self, pool_id: UUID) -> int:
        """Read by ID in O(1) memory or O(log n) through the persistent primary key."""
        async with self._lock:
            if self._liquidity_repository is not None:
                return self._liquidity_repository.available(pool_id)
            return self._get_level(pool_id).available_quantity

    async def reserve(self, pool_id: UUID, quantity: int) -> LiquidityReservation:
        """Reserve atomically: O(1) in memory or O(log n) plus a DB row lock."""
        if quantity <= 0:
            raise ValueError("Reservation quantity must be positive.")
        async with self._lock:
            if self._liquidity_repository is not None:
                reservation = self._liquidity_repository.reserve(
                    pool_id, quantity
                )
                if reservation is None or reservation[1] != quantity:
                    if reservation is not None:
                        self._liquidity_repository.release(reservation[0])
                    raise ValueError("Requested quantity exceeds available shared liquidity.")
                return LiquidityReservation(reservation[0], pool_id, reservation[1])
            level = self._get_level(pool_id)
            if level.needs_reconciliation:
                raise ConfigError("Liquidity level requires reconciliation before reservation.")
            if quantity > level.available_quantity:
                raise ValueError("Requested quantity exceeds available shared liquidity.")
            return self._reserve_level(level, quantity)

    async def reserve_up_to(
        self, pool_id: UUID, requested_quantity: int
    ) -> LiquidityReservation | None:
        """Reserve up to availability: O(1) in memory or O(log n) plus a DB row lock."""
        if requested_quantity <= 0:
            raise ValueError("Requested reservation quantity must be positive.")
        async with self._lock:
            if self._liquidity_repository is not None:
                reservation = self._liquidity_repository.reserve(
                    pool_id, requested_quantity
                )
                if reservation is None:
                    return None
                return LiquidityReservation(reservation[0], pool_id, reservation[1])
            level = self._get_level(pool_id)
            if level.needs_reconciliation:
                return None
            quantity = min(requested_quantity, level.available_quantity)
            return self._reserve_level(level, quantity) if quantity else None

    async def consume(
        self, reservation_id: UUID, quantity: int, execution_id: UUID
    ) -> bool:
        """Consume once: O(1) in memory or O(log n) plus DB index checks and row locks."""
        if quantity <= 0:
            raise ValueError("Consumed quantity must be positive.")
        async with self._lock:
            if self._liquidity_repository is not None:
                return self._liquidity_repository.consume(
                    reservation_id, quantity, execution_id
                )
            if execution_id in self._consumed_execution_ids:
                return False
            remaining = self._reservation_remaining.get(reservation_id)
            if remaining is None or quantity > remaining:
                raise ValueError("Execution exceeds its active liquidity reservation.")
            reservation = self._reservations[reservation_id]
            level = self._get_level(reservation.pool_id)
            level.reserved_quantity -= quantity
            level.consumed_quantity += quantity
            self._reservation_remaining[reservation_id] = remaining - quantity
            self._consumed_execution_ids.add(execution_id)
            self._consumptions[execution_id] = (
                reservation_id,
                reservation.pool_id,
                quantity,
            )
            if remaining == quantity:
                self._reservation_remaining.pop(reservation_id)
                self._reservations.pop(reservation_id)
            return True

    async def rollback_consumption(self, execution_id: UUID) -> None:
        """Compensate an uncommitted execution: O(1) average under the pool lock."""
        async with self._lock:
            if self._liquidity_repository is not None:
                return
            consumption = self._consumptions.pop(execution_id, None)
            if consumption is None:
                raise KeyError(f"Unknown liquidity consumption for execution {execution_id}.")
            reservation_id, pool_id, quantity = consumption
            level = self._get_level(pool_id)
            level.consumed_quantity -= quantity
            level.reserved_quantity += quantity
            remaining = self._reservation_remaining.get(reservation_id, 0) + quantity
            reservation = self._reservations.get(reservation_id)
            if reservation is None:
                self._reservations[reservation_id] = LiquidityReservation(
                    reservation_id, pool_id, remaining
                )
            self._reservation_remaining[reservation_id] = remaining
            self._consumed_execution_ids.remove(execution_id)

    async def release(self, reservation_id: UUID) -> int:
        """Release reserve: O(1) in memory or O(log n) through persistent row locks."""
        async with self._lock:
            if self._liquidity_repository is not None:
                return self._liquidity_repository.release(reservation_id)
            remaining = self._reservation_remaining.pop(reservation_id, 0)
            reservation = self._reservations.pop(reservation_id, None)
            if reservation is not None:
                self._get_level(reservation.pool_id).reserved_quantity -= remaining
            return remaining

    @property
    def database_session(self) -> Session | None:
        return (
            self._liquidity_repository.session
            if self._liquidity_repository is not None
            else None
        )

    @property
    def simulation_session_id(self) -> UUID | None:
        return self._liquidity_repository.simulation_session_id if self._liquidity_repository else None

    def _get_level(self, pool_id: UUID) -> LiquidityLevel:
        try:
            return self._levels[pool_id]
        except KeyError as exc:
            raise KeyError(f"Unknown liquidity pool {pool_id}.") from exc

    def _reserve_level(self, level: LiquidityLevel, quantity: int) -> LiquidityReservation:
        reservation = LiquidityReservation(uuid4(), level.pool_id, quantity)
        level.reserved_quantity += quantity
        self._reservations[reservation.reservation_id] = reservation
        self._reservation_remaining[reservation.reservation_id] = quantity
        return reservation
