from collections.abc import Callable
from datetime import UTC, datetime
from uuid import UUID

from trading_simulator.config.constants import MarketDataSource
from trading_simulator.config.settings import ConfigError
from trading_simulator.core.market.liquidity_pool import SharedMarketLiquidityPool
from trading_simulator.core.market.market_state import MarketState
from trading_simulator.core.trading.execution import ExecutionRecorder
from trading_simulator.core.trading.matching_engine import MatchingEngine
from trading_simulator.core.trading.oms import (
    ManagedOrder,
    OrderManagementSystem,
    OrderStateError,
)
from trading_simulator.core.trading.order_validator import OrderValidator
from trading_simulator.models.execution import Execution
from trading_simulator.models.order import OrderRequest


class TradingTerminal:
    """Orchestrate validation, order-state changes, and optional simulated matching."""

    def __init__(
        self,
        *,
        oms: OrderManagementSystem,
        validator: OrderValidator,
        source: MarketDataSource | str = MarketDataSource.FAKE,
        matcher: MatchingEngine | None = None,
    ) -> None:
        self._oms = oms
        self._validator = validator
        self.source = MarketDataSource(source.upper())
        self._matcher = matcher or MatchingEngine(self.source)
        if self._matcher.source != self.source:
            raise ConfigError("TradingTerminal and MatchingEngine sources must match.")

    def place_order(
        self,
        request: OrderRequest,
        *,
        exchange: str,
        security_type: str,
        security_is_active: bool,
        security_status: str | None,
        at: datetime,
        order_id: UUID | None = None,
    ) -> ManagedOrder:
        self.validate_order(
            request,
            exchange=exchange,
            security_type=security_type,
            security_is_active=security_is_active,
            security_status=security_status,
            at=at,
        )
        return self._oms.create_order(request, order_id=order_id, at=at)

    def validate_order(
        self,
        request: OrderRequest,
        *,
        exchange: str,
        security_type: str,
        security_is_active: bool,
        security_status: str | None,
        at: datetime,
    ) -> dict | None:
        """Validate a new order and return the resolved daily price band (floor/ceiling)."""
        return self._validator.validate(
            request,
            exchange=exchange,
            security_type=security_type,
            security_is_active=security_is_active,
            security_status=security_status,
            at=at,
        )

    def validate_amend_order(
        self,
        order_id: UUID,
        *,
        quantity: int,
        limit_price: int | None,
        exchange: str,
        security_type: str,
        security_is_active: bool,
        security_status: str | None,
        at: datetime,
    ) -> None:
        order = self._required_order(order_id)
        if quantity <= order.executed_quantity:
            raise OrderStateError(
                "Amended total quantity must exceed already executed quantity."
            )
        request = OrderRequest(
            account_id=order.account_id,
            symbol=order.symbol,
            side=order.side,
            order_type=order.order_type,
            quantity=quantity,
            limit_price=limit_price,
            idempotency_key=order.idempotency_key,
        )
        self._validator.validate(
            request,
            exchange=exchange,
            security_type=security_type,
            security_is_active=security_is_active,
            security_status=security_status,
            at=at,
            action="AMEND",
        )

    def validate_cancel_order(
        self,
        order_id: UUID,
        *,
        exchange: str,
        security_type: str,
        security_is_active: bool,
        security_status: str | None,
        at: datetime,
    ) -> None:
        order = self._required_order(order_id)
        request = OrderRequest(
            account_id=order.account_id,
            symbol=order.symbol,
            side=order.side,
            order_type=order.order_type,
            quantity=order.quantity,
            limit_price=order.limit_price,
            idempotency_key=order.idempotency_key,
        )
        self._validator.validate(
            request,
            exchange=exchange,
            security_type=security_type,
            security_is_active=security_is_active,
            security_status=security_status,
            at=at,
            action="CANCEL",
        )

    def amend_order(
        self,
        order_id: UUID,
        *,
        quantity: int,
        limit_price: int | None,
        retain_priority: bool,
        idempotency_key: str,
        exchange: str,
        security_type: str,
        security_is_active: bool,
        security_status: str | None,
        at: datetime,
    ) -> ManagedOrder:
        order = self._required_order(order_id)
        request = OrderRequest(
            account_id=order.account_id,
            symbol=order.symbol,
            side=order.side,
            order_type=order.order_type,
            quantity=quantity,
            limit_price=limit_price,
            idempotency_key=idempotency_key,
        )
        self._validator.validate(
            request,
            exchange=exchange,
            security_type=security_type,
            security_is_active=security_is_active,
            security_status=security_status,
            at=at,
            action="AMEND",
        )
        return self._oms.amend_order(
            order_id,
            quantity=quantity,
            limit_price=limit_price,
            retain_priority=retain_priority,
            idempotency_key=idempotency_key,
            at=at,
        )

    def cancel_order(
        self,
        order_id: UUID,
        *,
        idempotency_key: str,
        exchange: str,
        security_type: str,
        security_is_active: bool,
        security_status: str | None,
        at: datetime,
    ) -> ManagedOrder:
        order = self._required_order(order_id)
        request = OrderRequest(
            account_id=order.account_id,
            symbol=order.symbol,
            side=order.side,
            order_type=order.order_type,
            quantity=order.quantity,
            limit_price=order.limit_price,
            idempotency_key=idempotency_key,
        )
        self._validator.validate(
            request,
            exchange=exchange,
            security_type=security_type,
            security_is_active=security_is_active,
            security_status=security_status,
            at=at,
            action="CANCEL",
        )
        return self._oms.cancel_order(order_id, idempotency_key=idempotency_key)

    async def match_order(
        self,
        order_id: UUID,
        *,
        exchange: str,
        liquidity: SharedMarketLiquidityPool,
        market_state: MarketState,
        execution_recorder: ExecutionRecorder,
        tick_rule: dict[str, object],
        band_rule: dict[str, object],
        matching_until: datetime | None = None,
        lot_size: int = 1,
        ssi_book_eligible: Callable[[datetime], bool] | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> list[Execution]:
        async def match_once() -> list[Execution]:
            return await self._matcher.match(
                order_id,
                exchange=exchange,
                oms=self._oms,
                liquidity=liquidity,
                market_state=market_state,
                execution_sink=execution_recorder,
                tick_rule=tick_rule,
                band_rule=band_rule,
                matching_until=matching_until,
                lot_size=lot_size,
                ssi_book_eligible=ssi_book_eligible,
                clock=clock,
            )

        return await execution_recorder.run_transaction(match_once)

    async def execute_allocations(
        self,
        allocations: list[tuple[UUID, int]],
        *,
        price: int,
        liquidity: SharedMarketLiquidityPool,
        execution_recorder: ExecutionRecorder,
        tick_rule: dict[str, object],
        band_rule: dict[str, object],
        lot_size: int,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        prepare: Callable[[], bool] | None = None,
        finish: Callable[[list[Execution]], None] | None = None,
    ) -> list[Execution]:
        async def execute_once() -> list[Execution]:
            return await self._matcher.execute_allocations(
                allocations, price=price, oms=self._oms, liquidity=liquidity, execution_sink=execution_recorder,
                tick_rule=tick_rule, band_rule=band_rule, lot_size=lot_size, clock=clock,
                prepare=prepare, finish=finish,
            )

        return await execution_recorder.run_transaction(execute_once)

    def order(self, order_id: UUID) -> ManagedOrder | None:
        return self._oms.get_order(order_id)

    def ensure_sequence_at_least(self, sequence_number: int) -> None:
        """Keep OMS priority numbering above persisted orders after recovery."""
        self._oms.ensure_sequence_at_least(sequence_number)

    def restore_order(self, order: ManagedOrder) -> ManagedOrder:
        """Load one transactionally persisted order into the matching OMS."""
        return self._oms.restore_order(order)

    @property
    def open_orders(self) -> tuple[ManagedOrder, ...]:
        return self._oms.all_open_orders()

    def _required_order(self, order_id: UUID) -> ManagedOrder:
        order = self._oms.get_order(order_id)
        if order is None:
            raise KeyError(f"Unknown order {order_id}.")
        return order
