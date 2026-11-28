from dataclasses import dataclass
from datetime import UTC, datetime
from threading import RLock
from typing import ClassVar
from uuid import UUID, uuid4

from trading_simulator.config.constants import OrderSide, OrderStatus, OrderType
from trading_simulator.models.execution import Execution
from trading_simulator.models.order import OrderRequest


class IdempotencyConflict(ValueError):
    """Raised when an idempotency key is reused for different order data."""


class OrderStateError(ValueError):
    """Raised when an order mutation is invalid for its current state."""


@dataclass(slots=True)
class ManagedOrder:
    order_id: UUID
    account_id: UUID
    symbol: str
    side: OrderSide
    order_type: OrderType
    quantity: int
    limit_price: int | None
    status: OrderStatus
    priority_timestamp: datetime
    sequence_number: int
    idempotency_key: str
    executed_quantity: int = 0
    priority_revision: int = 0

    @property
    def cancelled_quantity(self) -> int:
        return (
            self.quantity - self.executed_quantity
            if self.status in {OrderStatus.CANCELED, OrderStatus.EXPIRED}
            else 0
        )

    @property
    def remaining_quantity(self) -> int:
        return self.quantity - self.executed_quantity - self.cancelled_quantity


@dataclass(frozen=True, slots=True)
class OrderEvent:
    order_event_id: UUID
    order_id: UUID
    event_type: str
    occurred_at: datetime
    idempotency_key: str
    details: dict[str, str | int | bool]


class OrderManagementSystem:
    """Owns order state, event identity, and mutation idempotency in O(1) dictionaries."""

    _ACTIVE: ClassVar[set[OrderStatus]] = {
        OrderStatus.PENDING,
        OrderStatus.PARTIALLY_FILLED,
    }

    def __init__(self) -> None:
        self._orders: dict[UUID, ManagedOrder] = {}
        self._active_by_book: dict[tuple[str, OrderSide], dict[UUID, ManagedOrder]] = {}
        self._idempotency: dict[str, tuple[tuple[object, ...], UUID]] = {}
        self._mutation_keys: dict[str, tuple[tuple[object, ...], UUID]] = {}
        self._event_ids: set[UUID] = set()
        self._execution_ids: set[UUID] = set()
        self._events: list[OrderEvent] = []
        self._events_by_order: dict[UUID, list[OrderEvent]] = {}
        self._sequence = 0
        self._lock = RLock()

    def create_order(
        self,
        request: OrderRequest,
        *,
        order_id: UUID | None = None,
        at: datetime | None = None,
    ) -> ManagedOrder:
        fingerprint = self._request_fingerprint(request)
        with self._lock:
            previous = self._idempotency.get(request.idempotency_key)
            if previous is not None:
                if previous[0] != fingerprint:
                    raise IdempotencyConflict("Order idempotency key was reused with different data.")
                return self._orders[previous[1]]
            self._sequence += 1
            now = datetime.now(UTC)
            order = ManagedOrder(
                order_id=order_id or uuid4(),
                account_id=request.account_id,
                symbol=request.symbol.upper(),
                side=request.side,
                order_type=request.order_type,
                quantity=request.quantity,
                limit_price=request.limit_price,
                status=OrderStatus.PENDING,
                priority_timestamp=at or now,
                sequence_number=self._sequence,
                idempotency_key=request.idempotency_key,
            )
            self._orders[order.order_id] = order
            self._index_active(order)
            self._idempotency[request.idempotency_key] = (fingerprint, order.order_id)
            self._append_event(
                order,
                "ACCEPTED",
                request.idempotency_key,
                {
                    "symbol": order.symbol,
                    "side": order.side.value,
                    "order_type": order.order_type.value,
                    "quantity": order.quantity,
                    "limit_price": str(order.limit_price) if order.limit_price is not None else "",
                },
                at=order.priority_timestamp,
            )
            return order

    def get_order(self, order_id: UUID) -> ManagedOrder | None:
        """Order ID lookup: O(1) average in the in-memory indexed order store."""
        with self._lock:
            return self._orders.get(order_id)

    def ensure_sequence_at_least(self, sequence_number: int) -> None:
        """Advance the local priority counter after loading persisted orders."""
        if sequence_number < 0:
            raise ValueError("Sequence number cannot be negative.")
        with self._lock:
            self._sequence = max(self._sequence, sequence_number)

    def restore_order(self, order: ManagedOrder) -> ManagedOrder:
        """Hydrate one persisted order by ID: O(1) average."""
        with self._lock:
            existing = self._orders.get(order.order_id)
            if existing is not None:
                return existing
            fingerprint = (
                order.account_id,
                order.symbol.upper(),
                order.side,
                order.order_type,
                order.quantity,
                order.limit_price,
            )
            previous = self._idempotency.get(order.idempotency_key)
            if previous is not None and previous[1] != order.order_id:
                raise IdempotencyConflict("Persisted order idempotency key conflicts with OMS state.")
            self._orders[order.order_id] = order
            self._index_active(order)
            self._idempotency[order.idempotency_key] = (fingerprint, order.order_id)
            self._sequence = max(self._sequence, order.sequence_number)
            return order

    def discard_order(self, order_id: UUID) -> None:
        """Remove an order that is no longer eligible in this source runtime: O(1)."""
        with self._lock:
            order = self._orders.pop(order_id, None)
            if order is None:
                return
            self._unindex_active(order)
            previous = self._idempotency.get(order.idempotency_key)
            if previous is not None and previous[1] == order_id:
                self._idempotency.pop(order.idempotency_key, None)
            for key, (_, linked_order_id) in tuple(self._mutation_keys.items()):
                if linked_order_id == order_id:
                    self._mutation_keys.pop(key, None)
            order_events = self._events_by_order.pop(order_id, ())
            if order_events:
                removed_event_ids = {event.order_event_id for event in order_events}
                self._event_ids.difference_update(removed_event_ids)
                self._events = [event for event in self._events if event.order_id != order_id]

    def open_orders(self, symbol: str, side: OrderSide) -> tuple[ManagedOrder, ...]:
        """Lookup one symbol/side book: O(k), k active orders in that book."""
        with self._lock:
            return tuple(
                order
                for order in self._active_by_book.get((symbol.upper(), side), {}).values()
                if order.status in self._ACTIVE
            )

    def all_open_orders(self) -> tuple[ManagedOrder, ...]:
        """Return the personal order book: O(n) over indexed in-memory orders."""
        with self._lock:
            return tuple(order for order in self._orders.values() if order.status in self._ACTIVE)

    def amend_order(
        self,
        order_id: UUID,
        *,
        quantity: int,
        limit_price: int | None,
        retain_priority: bool,
        idempotency_key: str,
        at: datetime | None = None,
    ) -> ManagedOrder:
        fingerprint = (order_id, quantity, limit_price, retain_priority)
        with self._lock:
            duplicate = self._mutation_keys.get(idempotency_key)
            if duplicate is not None:
                if duplicate[0] != fingerprint:
                    raise IdempotencyConflict("Amend idempotency key was reused with different data.")
                return self._orders[duplicate[1]]
            order = self._require_active_order(order_id)
            if quantity <= order.executed_quantity:
                raise OrderStateError(
                    "Amended total quantity must exceed already executed quantity."
                )
            if limit_price is not None and limit_price <= 0:
                raise OrderStateError("Amended limit price must be positive.")
            old_quantity = order.quantity
            old_price = order.limit_price
            order.quantity = quantity
            order.limit_price = limit_price
            if not retain_priority:
                self._sequence += 1
                order.sequence_number = self._sequence
                order.priority_timestamp = at or datetime.now(UTC)
            if old_quantity != quantity or old_price != limit_price:
                order.priority_revision += 1
            self._mutation_keys[idempotency_key] = (fingerprint, order_id)
            self._append_event(
                order,
                "AMENDED",
                idempotency_key,
                {
                    "old_quantity": old_quantity,
                    "quantity": quantity,
                    "limit_price": str(limit_price) if limit_price is not None else "",
                    "retain_priority": retain_priority,
                },
                at=at,
            )
            return order

    def cancel_order(self, order_id: UUID, *, idempotency_key: str, at: datetime | None = None) -> ManagedOrder:
        fingerprint = (order_id, "CANCEL")
        with self._lock:
            duplicate = self._mutation_keys.get(idempotency_key)
            if duplicate is not None:
                if duplicate[0] != fingerprint:
                    raise IdempotencyConflict("Cancel idempotency key was reused for another operation.")
                return self._orders[duplicate[1]]
            order = self._require_active_order(order_id)
            order.status = OrderStatus.CANCELED
            self._unindex_active(order)
            order.priority_revision += 1
            self._mutation_keys[idempotency_key] = (fingerprint, order_id)
            self._append_event(
                order, "CANCELED", idempotency_key, {"cancelled_quantity": order.quantity - order.executed_quantity},
                at=at,
            )
            return order

    def record_execution(self, execution: Execution) -> bool:
        """Apply one persisted execution: O(1) average duplicate and order lookup."""
        with self._lock:
            if execution.execution_id in self._execution_ids:
                return False
            order = self._require_active_order(execution.order_id)
            if (
                execution.account_id != order.account_id
                or execution.symbol.upper() != order.symbol
                or execution.quantity <= 0
                or execution.quantity > order.remaining_quantity
            ):
                raise OrderStateError("Execution does not match the order's remaining state.")
            order.executed_quantity += execution.quantity
            order.status = (
                OrderStatus.FILLED
                if order.remaining_quantity == 0
                else OrderStatus.PARTIALLY_FILLED
            )
            if order.status == OrderStatus.FILLED:
                self._unindex_active(order)
            self._execution_ids.add(execution.execution_id)
            self._append_event(
                order,
                "EXECUTION_RECORDED",
                str(execution.execution_id),
                {"execution_id": str(execution.execution_id), "quantity": execution.quantity},
                at=execution.executed_at,
            )
            return True

    def rollback_execution(self, execution: Execution) -> None:
        """Undo one execution while its encompassing persistence transaction rolls back."""
        with self._lock:
            if execution.execution_id not in self._execution_ids:
                raise KeyError(f"Unknown OMS execution {execution.execution_id}.")
            order = self._orders.get(execution.order_id)
            if order is None or order.executed_quantity < execution.quantity:
                raise OrderStateError("Cannot compensate an inconsistent OMS execution.")
            events = self._events_by_order.get(execution.order_id, [])
            event = next(
                (
                    item
                    for item in reversed(events)
                    if item.details.get("execution_id") == str(execution.execution_id)
                ),
                None,
            )
            if event is None or not events or events[-1] is not event:
                raise OrderStateError("Cannot compensate an execution after a later order event.")
            events.pop()
            self._events.remove(event)
            self._event_ids.remove(event.order_event_id)
            self._execution_ids.remove(execution.execution_id)
            order.executed_quantity -= execution.quantity
            order.status = (
                OrderStatus.PENDING
                if order.executed_quantity == 0
                else OrderStatus.PARTIALLY_FILLED
            )
            self._index_active(order)

    def _index_active(self, order: ManagedOrder) -> None:
        if order.status in self._ACTIVE:
            self._active_by_book.setdefault(
                (order.symbol.upper(), order.side), {}
            )[order.order_id] = order

    def _unindex_active(self, order: ManagedOrder) -> None:
        key = (order.symbol.upper(), order.side)
        orders = self._active_by_book.get(key)
        if orders is None:
            return
        orders.pop(order.order_id, None)
        if not orders:
            self._active_by_book.pop(key, None)

    def order_events(self, order_id: UUID | None = None) -> tuple[OrderEvent, ...]:
        with self._lock:
            if order_id is None:
                return tuple(self._events)
            return tuple(self._events_by_order.get(order_id, ()))

    def _require_active_order(self, order_id: UUID) -> ManagedOrder:
        order = self._orders.get(order_id)
        if order is None:
            raise KeyError(f"Unknown order {order_id}.")
        if order.status not in self._ACTIVE:
            raise OrderStateError(f"Order in state {order.status.value} cannot be changed or matched.")
        return order

    def _append_event(
        self,
        order: ManagedOrder,
        event_type: str,
        idempotency_key: str,
        details: dict[str, str | int | bool],
        *,
        at: datetime | None = None,
    ) -> None:
        event_id = uuid4()
        if event_id in self._event_ids:
            raise IdempotencyConflict("Duplicate order event ID.")
        self._event_ids.add(event_id)
        event = OrderEvent(
            order_event_id=event_id,
            order_id=order.order_id,
            event_type=event_type,
            occurred_at=at or datetime.now(UTC),
            idempotency_key=idempotency_key,
            details=details,
        )
        self._events.append(event)
        self._events_by_order.setdefault(order.order_id, []).append(event)

    @staticmethod
    def _request_fingerprint(request: OrderRequest) -> tuple[object, ...]:
        return (
            request.account_id,
            request.symbol.upper(),
            request.side,
            request.order_type,
            request.quantity,
            request.limit_price,
        )
