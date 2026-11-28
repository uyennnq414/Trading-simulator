from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from trading_simulator.config.constants import OrderStatus
from trading_simulator.config.settings import ConfigError
from trading_simulator.core.market.liquidity_pool import SharedMarketLiquidityPool
from trading_simulator.core.trading.oms import OrderManagementSystem
from trading_simulator.data.database.models import (
    Execution as ExecutionRecord,
)
from trading_simulator.data.database.connection import run_async_idempotent_transaction
from trading_simulator.data.database.models import (
    Order,
    OrderEvent,
    SimulationAccount,
    SimulationOwner,
    SimulationSession,
)
from trading_simulator.models.execution import Execution
from trading_simulator.services.order_dispatch import finish_matching_order


class ExecutionRecorder:
    """Persist match effects atomically with order events and their in-memory projections."""

    def __init__(self, session: Session) -> None:
        self._session = session
        self._ledger_stager: Callable[..., None] | None = None
        self._memory_mutations: list[
            tuple[Execution, OrderManagementSystem, SharedMarketLiquidityPool]
        ] | None = None

    def set_ledger_stager(
        self, stager: Callable[..., None] | None
    ) -> None:
        """Register settlement-aware ledger writes for the same database transaction."""
        self._ledger_stager = stager

    async def run_transaction(self, operation):
        """Retry one complete matching transaction on recoverable SQLite locks only."""
        if self._session.in_transaction():
            raise ConfigError("Matching requires a clean database session.")

        async def run_attempt():
            self._memory_mutations = []
            return await operation()

        async def rollback_projection() -> None:
            for execution, oms, liquidity in reversed(self._memory_mutations or ()):
                oms.rollback_execution(execution)
                await liquidity.rollback_consumption(execution.execution_id)
            self._memory_mutations = []

        try:
            return await run_async_idempotent_transaction(
                self._session,
                run_attempt,
                rollback_projection=rollback_projection,
            )
        finally:
            self._memory_mutations = None

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        """Own one match transaction; compensate memory projections if commit fails."""
        if self._session.in_transaction():
            raise ConfigError(
                "Matching requires a clean database session so the recorder owns the transaction."
            )
        self._memory_mutations = []
        try:
            with self._session.begin():
                yield
        except BaseException:
            for execution, oms, liquidity in reversed(self._memory_mutations):
                oms.rollback_execution(execution)
                await liquidity.rollback_consumption(execution.execution_id)
            raise
        finally:
            self._memory_mutations = None

    async def record_match(
        self,
        execution: Execution,
        *,
        oms: OrderManagementSystem,
        liquidity: SharedMarketLiquidityPool,
        reservation_id: UUID,
    ) -> bool:
        """Persist execution, order state/event, and pool consumption in one DB transaction."""
        if self._memory_mutations is None:
            raise ConfigError("Execution matches require the recorder transaction boundary.")
        if liquidity.database_session is None:
            raise ConfigError(
                "Database execution recording requires a persistent liquidity repository."
            )
        if liquidity.database_session is not self._session:
            raise ConfigError(
                "Execution and persistent liquidity repositories must share one database session."
            )
        event_key = str(execution.execution_id)
        if self._session.get(ExecutionRecord, execution.execution_id) is not None:
            return False
        if self._session.scalar(
            select(ExecutionRecord.execution_id).where(
                ExecutionRecord.idempotency_key == event_key
            )
        ) is not None:
            return False

        statement = (
            select(Order)
            .where(Order.order_id == execution.order_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        order = self._session.scalar(statement)
        if order is None:
            raise KeyError(f"Unknown persisted order {execution.order_id}.")
        simulation_session_id = self._lock_active_session(order.account_id)
        if liquidity.simulation_session_id != simulation_session_id:
            raise ConfigError("Execution and liquidity belong to different simulation sessions.")
        managed = oms.get_order(order.order_id)
        priority_at = order.priority_timestamp.replace(tzinfo=order.priority_timestamp.tzinfo or UTC)
        if (
            managed is None
            or order.limit_price != managed.limit_price
            or order.quantity != managed.quantity
            or order.side != managed.side
            or order.order_type != managed.order_type
            or order.executed_quantity != managed.executed_quantity
            or priority_at != managed.priority_timestamp
            or order.sequence_number != managed.sequence_number
        ):
            raise ConfigError("Order priority or reservation changed before execution.")
        if (
            order.account_id != execution.account_id
            or order.symbol != execution.symbol.upper()
            or order.status
            not in {
                OrderStatus.PENDING.value,
                OrderStatus.PARTIALLY_FILLED.value,
            }
            or execution.quantity <= 0
            or execution.quantity > order.quantity - order.executed_quantity
        ):
            raise ConfigError("Execution does not match the persisted order's remaining state.")

        consumed = False
        applied = False
        try:
            self._session.add(
                ExecutionRecord(
                    execution_id=execution.execution_id,
                    order_id=execution.order_id,
                    account_id=execution.account_id,
                    symbol=execution.symbol.upper(),
                    price=execution.price,
                    quantity=execution.quantity,
                    executed_at=execution.executed_at,
                    idempotency_key=event_key,
                    liquidity_pool_id=execution.liquidity_pool_id,
                )
            )
            self._session.flush()
            consumed = await liquidity.consume(
                reservation_id, execution.quantity, execution.execution_id
            )
            if not consumed:
                raise ConfigError("Execution liquidity was already consumed.")
            if not oms.record_execution(execution):
                raise ConfigError("Execution ID was already applied to OMS.")
            applied = True
            order.executed_quantity += execution.quantity
            order.status = (
                OrderStatus.FILLED.value
                if order.executed_quantity == order.quantity
                else OrderStatus.PARTIALLY_FILLED.value
            )
            if order.status == OrderStatus.FILLED.value:
                finish_matching_order(
                    self._session,
                    order.order_id,
                    liquidity.source,
                    order.symbol,
                    at=execution.executed_at,
                )
            managed_event = oms.order_events(execution.order_id)[-1]
            self._session.add(
                OrderEvent(
                    event_id=managed_event.order_event_id,
                    order_id=execution.order_id,
                    idempotency_key=event_key,
                    event_type=managed_event.event_type,
                    occurred_at=managed_event.occurred_at,
                    payload={
                        **managed_event.details,
                        "idempotency_key": event_key,
                    },
                )
            )
            if self._ledger_stager is not None:
                # Persist the order fill state first: the ledger stager re-reads the
                # order with populate_existing (autoflush is off), which would otherwise
                # discard the in-memory executed_quantity update and reject the posting.
                self._session.flush()
                self._ledger_stager(
                    self._session, execution, source=liquidity.source.value
                )
            self._session.flush()
        except BaseException:
            if applied:
                oms.rollback_execution(execution)
            if consumed:
                await liquidity.rollback_consumption(execution.execution_id)
            raise
        self._memory_mutations.append((execution, oms, liquidity))
        return True

    def record(self, execution: Execution) -> bool:
        """Execution ID/unique key checks and INSERT: O(log n) through database indexes."""
        existing = self._session.get(ExecutionRecord, execution.execution_id)
        if existing is not None:
            return False
        idempotency_key = str(execution.execution_id)
        duplicate = self._session.scalar(
            select(ExecutionRecord.execution_id).where(
                ExecutionRecord.idempotency_key == idempotency_key
            )
        )
        if duplicate is not None:
            return False
        self._lock_active_session(execution.account_id)
        self._session.add(
            ExecutionRecord(
                execution_id=execution.execution_id,
                order_id=execution.order_id,
                account_id=execution.account_id,
                symbol=execution.symbol,
                price=execution.price,
                quantity=execution.quantity,
                executed_at=execution.executed_at,
                idempotency_key=idempotency_key,
                liquidity_pool_id=execution.liquidity_pool_id,
            )
        )
        self._session.flush()
        return True

    def _lock_active_session(self, account_id: UUID) -> UUID:
        account = self._session.get(SimulationAccount, account_id)
        if account is None or not account.is_active:
            raise ConfigError("Execution requires an active simulation account.")
        simulation_session_id = account.simulation_session_id
        owner_id = self._session.scalar(
            select(SimulationSession.owner_id).where(
                SimulationSession.simulation_session_id == simulation_session_id
            )
        )
        if owner_id is None:
            raise ConfigError("Execution account has no simulation-session owner.")
        owner = self._session.scalar(
            select(SimulationOwner)
            .where(SimulationOwner.owner_id == owner_id)
            .with_for_update()
        )
        simulation_session = self._session.scalar(
            select(SimulationSession)
            .where(
                SimulationSession.simulation_session_id == simulation_session_id
            )
            .with_for_update()
        )
        if (
            owner is None
            or simulation_session is None
            or simulation_session.status != "ACTIVE"
        ):
            raise ConfigError("Cannot create executions for an archived simulation session.")
        return simulation_session_id
