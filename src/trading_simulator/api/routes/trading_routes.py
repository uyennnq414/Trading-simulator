from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from trading_simulator.config.constants import OrderSide, OrderStatus, OrderType
from trading_simulator.config.settings import ConfigError, Settings, get_settings
from trading_simulator.core.exchange.exchange_rule_engine import ExchangeRuleEngine
from trading_simulator.core.finance.cash_reservation import (
    CashReservationService,
    ReservationRejected,
)
from trading_simulator.core.trading.oms import (
    IdempotencyConflict,
    ManagedOrder,
    OrderManagementSystem,
    OrderStateError,
)
from trading_simulator.core.trading.order_validator import OrderValidationError, OrderValidator
from trading_simulator.core.trading.trading_terminal import TradingTerminal
from trading_simulator.data.database.connection import get_db, run_idempotent_transaction
from trading_simulator.data.database.models import (
    EventOutbox,
    Order,
    OrderEvent,
    SettlementObligation,
    SimulationAccount,
    SimulationSession,
)
from trading_simulator.data.repositories.order_repository import OrderRepository
from trading_simulator.data.database.models import (
    Security as SecurityRecord,
)
from trading_simulator.finance.policies.policy_manager import PolicyManager, SimulationPolicy
from trading_simulator.models.order import OrderRequest
from trading_simulator.services.order_dispatch import (
    enqueue_matching_order,
    finish_matching_order,
)

router = APIRouter(prefix="/trading", tags=["trading"])
DatabaseSession = Annotated[Session, Depends(get_db)]
RuntimeSettings = Annotated[Settings, Depends(get_settings)]


class AmendOrderRequest(BaseModel):
    quantity: int = Field(gt=0)
    limit_price: int | None = Field(default=None, gt=0)
    retain_priority: bool
    idempotency_key: str = Field(min_length=1, max_length=128)


class CancelOrderRequest(BaseModel):
    idempotency_key: str = Field(min_length=1, max_length=128)


@router.get("/sessions/{session_id}/accounts/{account_id}/orders")
async def list_order_history(
    session_id: UUID,
    account_id: UUID,
    session: DatabaseSession,
    settings: RuntimeSettings,
    request: Request,
    symbol: str | None = Query(default=None, min_length=1, max_length=16),
    status: str | None = Query(default=None, max_length=32),
    period_start: datetime | None = None,
    period_end: datetime | None = None,
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> dict[str, object]:
    policy = _read_source_scope(session, session_id, account_id, settings.market_data_source)
    await _sync_ssi_subscriptions(request, session, policy.market_data_source)
    start_at = _optional_utc(period_start, "period_start")
    end_at = _optional_utc(period_end, "period_end")
    if start_at is not None and end_at is not None and end_at <= start_at:
        raise HTTPException(status_code=422, detail="period_end must be later than period_start.")
    rows = OrderRepository(session).list_account_orders(
        account_id,
        source=policy.market_data_source,
        symbol=symbol.strip().upper() if symbol else None,
        status=status,
        start_at=start_at,
        end_at=end_at,
        limit=limit + 1,
        offset=offset,
    )
    has_more = len(rows) > limit
    page = rows[:limit]
    return {
        "session_id": str(session_id),
        "account_id": str(account_id),
        "source": policy.market_data_source,
        "data_status": "AVAILABLE",
        "reason": None,
        "items": [
            {
                "order_id": str(row.order_id),
                "account_id": str(row.account_id),
                "symbol": row.symbol,
                "side": row.side,
                "order_type": row.order_type,
                "limit_price": row.limit_price,
                "quantity": row.quantity,
                "executed_quantity": row.executed_quantity,
                "remaining_quantity": row.remaining_quantity,
                "status": row.status,
                "created_at": row.created_at,
                "updated_at": row.updated_at,
                "source": policy.market_data_source,
            }
            for row in page
        ],
        "returned_count": len(page),
        "next_offset": offset + len(page) if has_more else None,
    }


@router.get("/sessions/{session_id}/accounts/{account_id}/executions")
def list_execution_history(
    session_id: UUID,
    account_id: UUID,
    session: DatabaseSession,
    settings: RuntimeSettings,
    symbol: str | None = Query(default=None, min_length=1, max_length=16),
    period_start: datetime | None = None,
    period_end: datetime | None = None,
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> dict[str, object]:
    policy = _read_source_scope(session, session_id, account_id, settings.market_data_source)
    start_at = _optional_utc(period_start, "period_start")
    end_at = _optional_utc(period_end, "period_end")
    if start_at is not None and end_at is not None and end_at <= start_at:
        raise HTTPException(status_code=422, detail="period_end must be later than period_start.")
    rows = OrderRepository(session).list_account_executions(
        account_id,
        source=policy.market_data_source,
        symbol=symbol.strip().upper() if symbol else None,
        start_at=start_at,
        end_at=end_at,
        limit=limit + 1,
        offset=offset,
    )
    has_more = len(rows) > limit
    page = rows[:limit]
    # Recorded amounts only: one indexed batch read, never a query per execution.
    costs = {row.execution_id: row for row in session.scalars(select(SettlementObligation).where(
        SettlementObligation.account_id == account_id,
        SettlementObligation.execution_id.in_([row.execution_id for row in page]),
    ))} if page else {}
    return {
        "session_id": str(session_id),
        "account_id": str(account_id),
        "source": policy.market_data_source,
        "data_status": "AVAILABLE",
        "reason": None,
        "items": [
            {
                "execution_id": str(row.execution_id),
                "order_id": str(row.order_id),
                "account_id": str(row.account_id),
                "symbol": row.symbol,
                "price_vnd": row.price,
                "gross_value_vnd": costs[row.execution_id].gross_value_vnd if row.execution_id in costs else None,
                "fee_vnd": costs[row.execution_id].fee_vnd if row.execution_id in costs else None,
                "tax_vnd": costs[row.execution_id].tax_vnd if row.execution_id in costs else None,
                "net_value_vnd": costs[row.execution_id].net_value_vnd if row.execution_id in costs else None,
                "quantity": row.quantity,
                "executed_at": row.executed_at,
                "source": policy.market_data_source,
            }
            for row in page
        ],
        "returned_count": len(page),
        "next_offset": offset + len(page) if has_more else None,
    }


@router.post("/orders")
async def place_order(
    request: OrderRequest,
    session: DatabaseSession,
    http_request: Request,
) -> dict[str, object]:
    if bool(getattr(http_request.app.state, "read_only_startup", False)):
        raise HTTPException(
            status_code=503,
            detail={"status": "BLOCKED", "reason": "READ_ONLY_STARTUP_ORDER_CREATION_DISABLED"},
        )
    if get_settings().market_data_source.upper() == "SSI":
        raise HTTPException(
            status_code=503,
            detail={
                "status": "BLOCKED",
                "reason": "SSI_VISIBLE_DEPTH_OBSERVED_SESSION_SECURITY_STATUS_AND_UPDATE_SEMANTICS_REQUIRED",
            },
        )
    runtime = http_request.app.state.shared_runtime
    source = get_settings().market_data_source
    source_runtime = runtime.for_source(source)
    accepted_at = datetime.now(UTC)
    order_id = uuid4()
    source_holder = {"source": source_runtime.source.value}

    def create_in_transaction(tx: Session) -> tuple[ManagedOrder, str]:
        existing = tx.scalar(
            select(Order).where(Order.idempotency_key == request.idempotency_key)
        )
        if existing is not None:
            existing_source = _source_for_order(tx, existing.order_id)
            source_holder["source"] = existing_source
            create_event = _event_by_idempotency_key(tx, request.idempotency_key)
            if not _same_request(existing, request, create_event):
                raise HTTPException(
                    status_code=409,
                    detail="Idempotency key conflicts with an existing order.",
                )
            managed_existing = _managed_from_record(existing)
            runtime.for_source(existing_source).oms.restore_order(managed_existing)
            return managed_existing, existing_source

        account, security = _resolve_account_security(
            tx, request.account_id, request.symbol
        )
        policy = _policy_for_account(tx, account, accepted_at)
        if policy.market_data_source.upper() != source_runtime.source.value:
            raise ConfigError(
                "Configured runtime source does not match the account's effective policy."
            )
        source_holder["source"] = source_runtime.source.value
        terminal = _terminal(tx, source_runtime)
        terminal.validate_order(
            request,
            exchange=security.exchange,
            security_type=security.security_type,
            security_is_active=security.is_active and account.is_active,
            security_status=source_runtime.market_state.security_status(security.symbol),
            at=accepted_at,
        )
        tx.add(
            Order(
                order_id=order_id,
                account_id=account.account_id,
                symbol=request.symbol.upper(),
                side=request.side.value,
                order_type=request.order_type.value,
                limit_price=request.limit_price,
                quantity=request.quantity,
                executed_quantity=0,
                status=OrderStatus.PENDING.value,
                idempotency_key=request.idempotency_key,
                priority_timestamp=accepted_at,
                sequence_number=0,
            )
        )
        tx.flush()
        CashReservationService(tx).reserve_order(
            order_id=order_id,
            account_id=account.account_id,
            symbol=request.symbol,
            side=request.side,
            order_type=request.order_type,
            quantity=request.quantity,
            reserve_price_vnd=request.limit_price,
            idempotency_key=request.idempotency_key,
            policy=policy,
        )
        managed = terminal.place_order(
            request,
            exchange=security.exchange,
            security_type=security.security_type,
            security_is_active=security.is_active and account.is_active,
            security_status=source_runtime.market_state.security_status(security.symbol),
            at=accepted_at,
            order_id=order_id,
        )
        _persist_order(tx, managed, source_runtime.oms, source)
        return managed, source

    try:
        managed, committed_source = run_idempotent_transaction(
            session,
            create_in_transaction,
            rollback_projection=lambda: runtime.for_source(
                source_holder["source"]
            ).oms.discard_order(order_id),
        )
    except ReservationRejected as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ConfigError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except OrderValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except IdempotencyConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    await runtime.dispatch_after_commit(committed_source, managed.symbol)
    return _order_payload(managed)


@router.patch("/orders/{order_id}")
async def amend_order(
    order_id: UUID,
    request: AmendOrderRequest,
    session: DatabaseSession,
    http_request: Request,
) -> dict[str, object]:
    if bool(getattr(http_request.app.state, "read_only_startup", False)):
        raise HTTPException(
            status_code=503,
            detail={"status": "BLOCKED", "reason": "READ_ONLY_STARTUP_ORDER_AMEND_DISABLED"},
        )
    if get_settings().market_data_source.upper() == "SSI":
        raise HTTPException(
            status_code=503,
            detail={
                "status": "BLOCKED",
                "reason": "SSI_VISIBLE_DEPTH_OBSERVED_SESSION_SECURITY_STATUS_AND_UPDATE_SEMANTICS_REQUIRED",
            },
        )
    runtime = http_request.app.state.shared_runtime
    changed_at = datetime.now(UTC)
    source_holder: dict[str, str] = {}

    def amend_in_transaction(tx: Session) -> tuple[ManagedOrder, str]:
        record = tx.get(Order, order_id)
        if record is None:
            raise HTTPException(status_code=404, detail="Order not found.")
        source = _source_for_order(tx, order_id)
        source_holder["source"] = source
        source_runtime = runtime.for_source(source)
        source_runtime.oms.restore_order(_managed_from_record(record))
        previous_event = _event_by_idempotency_key(tx, request.idempotency_key)
        if previous_event is not None:
            if (
                previous_event.order_id != order_id
                or previous_event.event_type != "AMENDED"
                or previous_event.payload.get("quantity") != request.quantity
                or previous_event.payload.get("limit_price")
                != (str(request.limit_price) if request.limit_price is not None else "")
                or previous_event.payload.get("retain_priority") != request.retain_priority
            ):
                raise HTTPException(
                    status_code=409,
                    detail="Idempotency key conflicts with another operation.",
                )
            return _managed_from_record(record), source

        account, security = _resolve_account_security(tx, record.account_id, record.symbol)
        terminal = _terminal(tx, source_runtime)
        terminal.validate_amend_order(
            order_id,
            quantity=request.quantity,
            limit_price=request.limit_price,
            exchange=security.exchange,
            security_type=security.security_type,
            security_is_active=security.is_active and account.is_active,
            security_status=source_runtime.market_state.security_status(security.symbol),
            at=changed_at,
        )
        policy = _policy_for_account(tx, account, changed_at)
        if policy.market_data_source.upper() != source_runtime.source.value:
            raise ConfigError(
                "Order source does not match the account's effective policy."
            )
        CashReservationService(tx).amend_order(
            order_id=order_id,
            account_id=account.account_id,
            symbol=record.symbol,
            side=OrderSide(record.side),
            order_type=OrderType(record.order_type),
            remaining_quantity=request.quantity - record.executed_quantity,
            reserve_price_vnd=request.limit_price,
            policy=policy,
        )
        updated = terminal.amend_order(
            order_id,
            quantity=request.quantity,
            limit_price=request.limit_price,
            retain_priority=request.retain_priority,
            idempotency_key=request.idempotency_key,
            exchange=security.exchange,
            security_type=security.security_type,
            security_is_active=security.is_active and account.is_active,
            security_status=source_runtime.market_state.security_status(security.symbol),
            at=changed_at,
        )
        _persist_order(tx, updated, source_runtime.oms, source)
        return updated, source

    try:
        updated, source = run_idempotent_transaction(
            session,
            amend_in_transaction,
            rollback_projection=lambda: runtime.for_source(
                source_holder.get("source", get_settings().market_data_source)
            ).oms.discard_order(order_id),
        )
    except ReservationRejected as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ConfigError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except (OrderValidationError, OrderStateError, IdempotencyConflict) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    await runtime.dispatch_after_commit(source, updated.symbol)
    await _sync_ssi_subscriptions(http_request, session, source)
    return _order_payload(updated)


@router.delete("/orders/{order_id}")
async def cancel_order(
    order_id: UUID,
    request: CancelOrderRequest,
    session: DatabaseSession,
    http_request: Request,
    settings: RuntimeSettings,
    session_id: UUID = Query(...),
    account_id: UUID = Query(...),
) -> dict[str, object]:
    runtime = http_request.app.state.shared_runtime
    canceled_at = datetime.now(UTC)
    source_holder: dict[str, str] = {}
    hydrated_projection = [False]

    def cancel_in_transaction(tx: Session) -> tuple[ManagedOrder, str]:
        record = tx.get(Order, order_id)
        if record is None:
            raise HTTPException(status_code=404, detail="Order not found.")
        if record.account_id != account_id:
            raise HTTPException(status_code=404, detail="Order not found.")
        account, security = _resolve_account_security(tx, account_id, record.symbol)
        if account.simulation_session_id != session_id:
            raise HTTPException(status_code=404, detail="Order not found.")
        source = _source_for_order(tx, order_id)
        policy = _policy_for_account(tx, account, canceled_at)
        if (
            source != policy.market_data_source.upper()
            or source != settings.market_data_source.upper()
        ):
            raise HTTPException(
                status_code=409,
                detail={"status": "BLOCKED", "reason": "SOURCE_MISMATCH"},
            )
        source_holder["source"] = source
        source_runtime = runtime.for_source(source)
        source_runtime.oms.restore_order(_managed_from_record(record))
        hydrated_projection[0] = True
        previous_event = _event_by_idempotency_key(tx, request.idempotency_key)
        if previous_event is not None:
            if previous_event.order_id != order_id or previous_event.event_type != "CANCELED":
                raise HTTPException(
                    status_code=409,
                    detail="Idempotency key conflicts with another operation.",
                )
            return _managed_from_record(record), source
        terminal = _terminal(tx, source_runtime)
        terminal.validate_cancel_order(
            order_id,
            exchange=security.exchange,
            security_type=security.security_type,
            security_is_active=security.is_active and account.is_active,
            security_status=source_runtime.market_state.security_status(security.symbol),
            at=canceled_at,
        )
        CashReservationService(tx).release_order(order_id)
        updated = terminal.cancel_order(
            order_id,
            idempotency_key=request.idempotency_key,
            exchange=security.exchange,
            security_type=security.security_type,
            security_is_active=security.is_active and account.is_active,
            security_status=source_runtime.market_state.security_status(security.symbol),
            at=canceled_at,
        )
        _persist_order(tx, updated, source_runtime.oms, source)
        return updated, source

    def rollback_projection() -> None:
        if hydrated_projection[0]:
            runtime.for_source(source_holder["source"]).oms.discard_order(order_id)

    try:
        updated, source = run_idempotent_transaction(
            session,
            cancel_in_transaction,
            rollback_projection=rollback_projection,
        )
    except ConfigError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except (OrderValidationError, OrderStateError, IdempotencyConflict) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    await runtime.dispatch_after_commit(source, updated.symbol)
    await _sync_ssi_subscriptions(http_request, session, source)
    return _order_payload(updated)


def _terminal(session: Session, runtime) -> TradingTerminal:
    validator = OrderValidator(
        ExchangeRuleEngine(session), market_state=runtime.market_state, source=runtime.source,
    )
    return TradingTerminal(
        oms=runtime.oms,
        validator=validator,
        matcher=runtime.matcher,
        source=runtime.source,
    )


async def _sync_ssi_subscriptions(
    request: Request, session: Session, source: str
) -> None:
    if source.strip().upper() != "SSI":
        return
    stream = getattr(request.app.state, "ssi_stream", None)
    if stream is None:
        return
    symbols = request.app.state.shared_runtime.active_ssi_symbols(session)
    await stream.set_active_symbols(symbols)


def _policy_for_account(
    session: Session, account: SimulationAccount, at: datetime
) -> SimulationPolicy:
    simulation_session = session.get(SimulationSession, account.simulation_session_id)
    if simulation_session is None:
        raise ConfigError("Account has no simulation session.")
    return PolicyManager(session).get_policy(
        simulation_session.profile_id or "DEFAULT",
        as_of=at.astimezone(ZoneInfo("Asia/Ho_Chi_Minh")).date(),
    )


def _resolve_account_security(
    session: Session, account_id: UUID, symbol: str
) -> tuple[SimulationAccount, SecurityRecord]:
    account = session.scalar(
        select(SimulationAccount)
        .join(
            SimulationSession,
            SimulationSession.simulation_session_id
            == SimulationAccount.simulation_session_id,
        )
        .where(
            SimulationAccount.account_id == account_id,
            SimulationAccount.is_active.is_(True),
            SimulationSession.status == "ACTIVE",
        )
        .with_for_update(of=SimulationSession)
    )
    if account is None:
        raise HTTPException(status_code=404, detail="Active simulation account not found.")
    security = session.get(SecurityRecord, symbol.upper())
    if security is None:
        raise HTTPException(status_code=404, detail="Security not found.")
    return account, security


def _persist_order(
    session: Session,
    managed: ManagedOrder,
    oms: OrderManagementSystem,
    source: str,
) -> None:
    record = session.get(Order, managed.order_id)
    if record is None:
        record = Order(
            order_id=managed.order_id,
            account_id=managed.account_id,
            symbol=managed.symbol,
            side=managed.side.value,
            order_type=managed.order_type.value,
            limit_price=managed.limit_price,
            quantity=managed.quantity,
            executed_quantity=managed.executed_quantity,
            status=managed.status.value,
            idempotency_key=managed.idempotency_key,
            priority_timestamp=managed.priority_timestamp,
            sequence_number=managed.sequence_number,
        )
        session.add(record)
    else:
        record.limit_price = managed.limit_price
        record.quantity = managed.quantity
        record.executed_quantity = managed.executed_quantity
        record.status = managed.status.value
        record.priority_timestamp = managed.priority_timestamp
        record.sequence_number = managed.sequence_number
    events = oms.order_events(managed.order_id)
    event_ids = [event.order_event_id for event in events]
    persisted_ids = set(
        session.scalars(
            select(OrderEvent.event_id).where(OrderEvent.event_id.in_(event_ids))
        )
    ) if event_ids else set()
    for event in events:
        if event.order_event_id not in persisted_ids:
            session.add(
                OrderEvent(
                    event_id=event.order_event_id,
                    order_id=event.order_id,
                    idempotency_key=event.idempotency_key,
                    event_type=event.event_type,
                    occurred_at=event.occurred_at,
                    payload={
                        **event.details,
                        "idempotency_key": event.idempotency_key,
                    },
                )
            )
    if managed.status in {OrderStatus.PENDING, OrderStatus.PARTIALLY_FILLED}:
        enqueue_matching_order(session, record, source)
    else:
        finish_matching_order(session, record.order_id, source, record.symbol)


def _source_for_order(session: Session, order_id: UUID) -> str:
    rows = session.scalars(
        select(EventOutbox.event_type).where(
            EventOutbox.aggregate_type == "ORDER",
            EventOutbox.aggregate_id == order_id,
            EventOutbox.event_type.like("MATCHING_PENDING:%"),
        )
    ).all()
    for event_type in rows:
        parts = event_type.split(":", 2)
        if len(parts) == 3 and parts[1] in {"SSI", "FAKE"}:
            return parts[1]
    raise ConfigError("Order has no durable market-data source identity; operation is blocked.")


def _managed_from_record(record: Order) -> ManagedOrder:
    priority_timestamp = record.priority_timestamp
    if priority_timestamp.tzinfo is None:
        priority_timestamp = priority_timestamp.replace(tzinfo=UTC)
    return ManagedOrder(
        order_id=record.order_id,
        account_id=record.account_id,
        symbol=record.symbol,
        side=OrderSide(record.side),
        order_type=OrderType(record.order_type),
        quantity=record.quantity,
        limit_price=record.limit_price,
        status=OrderStatus(record.status),
        priority_timestamp=priority_timestamp,
        sequence_number=record.sequence_number,
        idempotency_key=record.idempotency_key,
        executed_quantity=record.executed_quantity,
    )


def _same_request(
    record: Order, request: OrderRequest, create_event: OrderEvent | None = None
) -> bool:
    if create_event is not None and create_event.event_type == "ACCEPTED":
        payload = create_event.payload
        original_price = payload.get("limit_price")
        return (
            record.account_id == request.account_id
            and payload.get("symbol") == request.symbol.upper()
            and payload.get("side") == request.side.value
            and payload.get("order_type") == request.order_type.value
            and payload.get("quantity") == request.quantity
            and original_price
            == (str(request.limit_price) if request.limit_price is not None else "")
        )
    return (
        record.account_id == request.account_id
        and record.symbol == request.symbol.upper()
        and record.side == request.side.value
        and record.order_type == request.order_type.value
        and record.quantity == request.quantity
        and record.limit_price == request.limit_price
    )


def _event_by_idempotency_key(session: Session, key: str) -> OrderEvent | None:
    return session.scalar(
        select(OrderEvent).where(OrderEvent.idempotency_key == key)
    )


def _order_payload(order: ManagedOrder) -> dict[str, object]:
    return {
        "order_id": order.order_id,
        "account_id": order.account_id,
        "symbol": order.symbol,
        "side": order.side.value,
        "order_type": order.order_type.value,
        "quantity": order.quantity,
        "executed_quantity": order.executed_quantity,
        "remaining_quantity": order.remaining_quantity,
        "limit_price": order.limit_price,
        "status": order.status.value,
    }


def _read_source_scope(
    session: Session,
    session_id: UUID,
    account_id: UUID,
    configured_source: str,
) -> SimulationPolicy:
    scoped = session.execute(
        select(SimulationAccount, SimulationSession)
        .join(
            SimulationSession,
            SimulationSession.simulation_session_id
            == SimulationAccount.simulation_session_id,
        )
        .where(
            SimulationAccount.account_id == account_id,
            SimulationAccount.simulation_session_id == session_id,
        )
    ).one_or_none()
    if scoped is None:
        raise HTTPException(status_code=404, detail="Simulation account was not found.")
    _, simulation_session = scoped
    try:
        policy = PolicyManager(session).get_policy(
            simulation_session.profile_id or "DEFAULT",
            as_of=datetime.now(UTC).date(),
        )
    except ConfigError as exc:
        raise HTTPException(
            status_code=503,
            detail={"status": "UNAVAILABLE", "reason": "SIMULATION_POLICY_UNAVAILABLE"},
        ) from exc
    if policy.market_data_source.upper() != configured_source.upper():
        raise HTTPException(
            status_code=409,
            detail={"status": "BLOCKED", "reason": "SOURCE_MISMATCH"},
        )
    return policy


def _optional_utc(value: datetime | None, name: str) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        raise HTTPException(status_code=422, detail=f"{name} must include a timezone.")
    return value.astimezone(UTC)
