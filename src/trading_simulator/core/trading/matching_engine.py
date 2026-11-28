import heapq
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Protocol
from uuid import UUID, uuid4

from trading_simulator.config.constants import (
    AUCTION_ORDER_TYPES,
    MarketDataSource,
    OrderSide,
    OrderStatus,
    OrderType,
)
from trading_simulator.config.settings import ConfigError
from trading_simulator.core.exchange.price_limit import is_within_price_limits
from trading_simulator.core.exchange.tick_size import is_valid_tick
from trading_simulator.core.market.liquidity_pool import SharedMarketLiquidityPool
from trading_simulator.core.market.market_state import MarketState
from trading_simulator.core.trading.oms import ManagedOrder, OrderManagementSystem
from trading_simulator.models.execution import Execution


# An unpriced MTL takes the best price priority of its side (it executes immediately at the best contra prices).
_MARKET_PRIORITY = -(10**18)


def is_continuous_order(order: ManagedOrder) -> bool:
    """LO, converted MTL (now carrying its LO price) and unpriced MTL take part in continuous matching."""
    return order.order_type == OrderType.LIMIT or order.order_type == OrderType.MTL


class ExecutionSink(Protocol):
    def record(self, execution: Execution) -> bool:
        """Persist the execution once; return False for an existing execution ID."""


class PriorityOrderQueue:
    """Price/time heap; enqueue and pop are O(log n), peek is O(1), n queued orders."""

    def __init__(self) -> None:
        self._heap: list[tuple[int, int, datetime, int, int, int]] = []
        self._queued: set[tuple[UUID, int]] = set()

    def enqueue(self, order: ManagedOrder) -> bool:
        if order.order_type in AUCTION_ORDER_TYPES:
            return False  # ATO/ATC execute only in the periodic auction
        if not is_continuous_order(order) or (order.order_type == OrderType.LIMIT and order.limit_price is None):
            raise ConfigError("Priority matching requires a configured limit-order price.")
        revision_key = (order.order_id, order.priority_revision)
        if revision_key in self._queued:
            return False
        if order.limit_price is None:
            price_priority = _MARKET_PRIORITY
        else:
            price_priority = (
                -order.limit_price if order.side == OrderSide.BUY else order.limit_price
            )
        heapq.heappush(
            self._heap,
            (
                price_priority,
                0,
                order.priority_timestamp,
                order.sequence_number,
                order.order_id.int,
                order.priority_revision,
            ),
        )
        self._queued.add(revision_key)
        return True

    def peek(self, oms: OrderManagementSystem) -> ManagedOrder | None:
        """Return the highest price/time priority order, discarding stale queue entries."""
        self._discard_stale(oms)
        if not self._heap:
            return None
        order_id = UUID(int=self._heap[0][4])
        return oms.get_order(order_id)

    def pop(self, oms: OrderManagementSystem) -> ManagedOrder | None:
        """Remove the valid head: O(log n) amortized, including stale-entry cleanup."""
        self._discard_stale(oms)
        if not self._heap:
            return None
        entry = heapq.heappop(self._heap)
        order_id = UUID(int=entry[4])
        revision = entry[5]
        self._queued.discard((order_id, revision))
        return oms.get_order(order_id)

    def _discard_stale(self, oms: OrderManagementSystem) -> None:
        while self._heap:
            entry = self._heap[0]
            order_id = UUID(int=entry[4])
            revision = entry[5]
            order = oms.get_order(order_id)
            if (
                order is not None
                and order.priority_revision == revision
                and order.status in {OrderStatus.PENDING, OrderStatus.PARTIALLY_FILLED}
            ):
                return
            heapq.heappop(self._heap)
            self._queued.discard((order_id, revision))


class MatchingEngine:
    """Match prioritized simulator orders against shared provider liquidity."""

    def __init__(self, source: MarketDataSource | str = MarketDataSource.FAKE) -> None:
        try:
            self.source = MarketDataSource(source.upper())
        except ValueError as exc:
            raise ValueError(f"Unsupported market data source: {source!r}.") from exc
        self._queues: dict[tuple[str, OrderSide], PriorityOrderQueue] = {}

    async def match(
        self,
        order_id: UUID,
        *,
        exchange: str,
        oms: OrderManagementSystem,
        liquidity: SharedMarketLiquidityPool,
        market_state: MarketState,
        execution_sink: ExecutionSink,
        tick_rule: dict[str, object],
        band_rule: dict[str, object],
        matching_until: datetime | None = None,
        lot_size: int = 1,
        ssi_book_eligible: Callable[[datetime], bool] | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> list[Execution]:
        """Match pending orders in priority order: O((n + f) log n + fL), n orders,
        f executions, L eligible market-liquidity levels examined per order.
        """
        submitted = oms.get_order(order_id)
        if submitted is None:
            raise KeyError(f"Unknown order {order_id}.")
        if liquidity.source != self.source.value:
            raise ConfigError(
                f"MatchingEngine source is {self.source.value}; "
                f"liquidity source is {liquidity.source}."
            )
        if self.source in {MarketDataSource.SSI, MarketDataSource.SQLITE_HISTORICAL} and (
            ssi_book_eligible is None or not ssi_book_eligible(clock())
        ):
            return []
        status = market_state.session(exchange)
        scheduled_simulation = self.source == MarketDataSource.SSI and status is None and matching_until is not None
        if not scheduled_simulation and (status is None or not status.confirmed or not status.matching_allowed):
            return []
        if matching_until is not None and clock() >= matching_until:
            return []
        if type(lot_size) is not int or lot_size <= 0:
            raise ConfigError("Matching requires a positive lot size.")
        if self.source == MarketDataSource.SQLITE_HISTORICAL and lot_size != 100:
            raise ConfigError("Historical matching requires round lots of 100 shares.")
        if submitted.status not in {OrderStatus.PENDING, OrderStatus.PARTIALLY_FILLED}:
            return []
        if status is not None and status.state.upper() != "CONTINUOUS":
            raise ConfigError(
                f"MatchingEngine cannot process session state {status.state!r}."
            )
        queue_key = (submitted.symbol, submitted.side)
        queue = self._queues.setdefault(queue_key, PriorityOrderQueue())
        for resting_order in oms.open_orders(submitted.symbol, submitted.side):
            queue.enqueue(resting_order)
        executions: list[Execution] = []

        while (order := queue.peek(oms)) is not None:
            if not is_continuous_order(order) or (order.order_type == OrderType.LIMIT and order.limit_price is None):
                raise ConfigError("Matching requires a limit-order price and configured priority rule.")
            contra_side = OrderSide.SELL if order.side == OrderSide.BUY else OrderSide.BUY
            levels = await liquidity.levels(order.symbol, contra_side)
            order_had_fill = False
            for level in levels:
                if not self._crosses(order, level.price):
                    break
                if not is_valid_tick(level.price, tick_rule):
                    raise ValueError(f"Observed execution price {level.price} violates active tick rule.")
                if not is_within_price_limits(level.price, band_rule):
                    raise ValueError(f"Observed execution price {level.price} is outside active limits.")
                # Never combine odd quantities from different price levels.
                available = min(level.available_quantity, order.remaining_quantity)
                quantity = available // lot_size * lot_size
                if quantity <= 0:
                    continue
                reservation = await liquidity.reserve_up_to(level.pool_id, quantity)
                if reservation is None:
                    continue
                executed_at = clock()
                if (
                    market_state.session(exchange) != status
                    or (matching_until is not None and executed_at >= matching_until)
                    or (ssi_book_eligible is not None and not ssi_book_eligible(executed_at))
                ):
                    await liquidity.release(reservation.reservation_id)
                    return executions
                if reservation.quantity % lot_size:
                    await liquidity.release(reservation.reservation_id)
                    continue
                execution = Execution(
                    execution_id=uuid4(),
                    order_id=order.order_id,
                    account_id=order.account_id,
                    symbol=order.symbol,
                    price=level.price,
                    quantity=reservation.quantity,
                    executed_at=executed_at,
                    liquidity_pool_id=level.pool_id,
                )
                recorded = False
                try:
                    record_match = getattr(execution_sink, "record_match", None)
                    if record_match is not None:
                        recorded = await record_match(
                            execution,
                            oms=oms,
                            liquidity=liquidity,
                            reservation_id=reservation.reservation_id,
                        )
                    else:
                        recorded = execution_sink.record(execution)
                finally:
                    if not recorded:
                        await liquidity.release(reservation.reservation_id)
                if not recorded:
                    continue
                if record_match is None:
                    consumed = await liquidity.consume(
                        reservation.reservation_id,
                        reservation.quantity,
                        execution.execution_id,
                    )
                    if not consumed:
                        await liquidity.release(reservation.reservation_id)
                        raise ConfigError("Execution liquidity was already consumed.")
                    if not oms.record_execution(execution):
                        await liquidity.rollback_consumption(execution.execution_id)
                        await liquidity.release(reservation.reservation_id)
                        raise ConfigError("Execution ID was already applied to OMS.")
                executions.append(execution)
                order_had_fill = True
                if order.status == OrderStatus.FILLED:
                    break

            if order.status == OrderStatus.FILLED:
                continue
            if not order_had_fill:
                break
            break
        return executions

    async def execute_allocations(
        self,
        allocations: list[tuple[UUID, int]],
        *,
        price: int,
        oms: OrderManagementSystem,
        liquidity: SharedMarketLiquidityPool,
        execution_sink: ExecutionSink,
        tick_rule: dict[str, object],
        band_rule: dict[str, object],
        lot_size: int,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        prepare: Callable[[], bool] | None = None,
        finish: Callable[[list[Execution]], None] | None = None,
    ) -> list[Execution]:
        """Historical periodic auction: execute pre-allocated quantities at the recorded auction price.

        ``prepare`` (marker + liquidity) and ``finish`` (expiry, leftover removal) run inside the same recorder
        transaction, so the whole auction step commits or rolls back as one unit.

        Allocation (priority, shared 20% cap, queue ahead) is decided by the caller; this reuses the pool
        reserve/consume and the ExecutionRecorder (OMS + Ledger in one transaction). O(a log n) for a allocations.
        """
        if liquidity.source != self.source.value:
            raise ConfigError("Auction execution liquidity belongs to another source.")
        if allocations and (not is_valid_tick(price, tick_rule) or not is_within_price_limits(price, band_rule)):
            raise ValueError(f"Recorded auction price {price} violates the active tick or price limits.")
        record_match = getattr(execution_sink, "record_match", None)
        if record_match is None:
            raise ConfigError("Auction execution requires the transactional execution recorder.")
        executions: list[Execution] = []
        if prepare is not None and not prepare():
            return executions
        for order_id, wanted in allocations:
            order = oms.get_order(order_id)
            if order is None or order.status not in {OrderStatus.PENDING, OrderStatus.PARTIALLY_FILLED}:
                continue
            quantity = min(wanted, order.remaining_quantity) // lot_size * lot_size
            if quantity <= 0:
                continue
            contra_side = OrderSide.SELL if order.side == OrderSide.BUY else OrderSide.BUY
            level = next((item for item in await liquidity.levels(order.symbol, contra_side) if item.price == price), None)
            if level is None:
                continue
            reservation = await liquidity.reserve_up_to(level.pool_id, quantity)
            if reservation is None:
                continue
            if reservation.quantity % lot_size:
                await liquidity.release(reservation.reservation_id)
                continue
            execution = Execution(
                execution_id=uuid4(), order_id=order.order_id, account_id=order.account_id, symbol=order.symbol,
                price=price, quantity=reservation.quantity, executed_at=clock(), liquidity_pool_id=level.pool_id,
            )
            recorded = False
            try:
                recorded = await record_match(
                    execution, oms=oms, liquidity=liquidity, reservation_id=reservation.reservation_id,
                )
            finally:
                if not recorded:
                    await liquidity.release(reservation.reservation_id)
            if recorded:
                executions.append(execution)
        if finish is not None:
            finish(executions)
        return executions

    @staticmethod
    def _crosses(order: ManagedOrder, market_price: int) -> bool:
        if order.limit_price is None:
            # Unpriced MTL: any valid contra price (levels are already bounded by the daily price limits).
            return order.order_type == OrderType.MTL
        if order.side == OrderSide.BUY:
            return order.limit_price >= market_price
        return order.limit_price <= market_price
