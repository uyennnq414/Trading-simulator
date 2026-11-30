from datetime import UTC, datetime
from hashlib import sha256
from typing import Annotated
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from trading_simulator.config.constants import (
    AUCTION_ORDER_TYPES, PRICELESS_ORDER_TYPES, MarketDataSource, OrderSide, OrderStatus, OrderType,
)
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
from trading_simulator.data.ingestion.historical_data_loader import HISTORICAL_QUOTE_UNIT_BASIS
from trading_simulator.data.database.models import (
    NotificationState,
    OrderViewState,
    Execution as ExecutionRecord,
    EventOutbox,
    IdempotencyRecord,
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
from trading_simulator.data.database.write_gate import serialized_writes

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
    view: str = Query(default="all", pattern="^(all|active|hidden)$"),
) -> dict[str, object]:
    """``view``: all (lịch sử đầy đủ), active (ẩn các lệnh đã ẩn), hidden (chỉ lệnh đã ẩn)."""
    policy = _read_source_scope(session, session_id, account_id, settings.market_data_source)
    await _sync_ssi_subscriptions(request, session, policy.market_data_source)
    view_ready = bool(getattr(request.app.state, "view_state_ready", False))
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
        hidden=None if view == "all" or not view_ready else view == "hidden",
    )
    has_more = len(rows) > limit
    page = rows[:limit]
    hidden_ids = OrderRepository(session).hidden_order_ids(account_id, [row.order_id for row in page]) if view_ready else set()
    runtime = request.app.state.shared_runtime
    now = _runtime_now(request)

    def change_blocker(row) -> str | None:
        if row.status not in {OrderStatus.PENDING.value, OrderStatus.PARTIALLY_FILLED.value}:
            return None
        return runtime.auction_change_blocker(session, row.symbol, row.order_type, now)

    return {
        "session_id": str(session_id),
        "account_id": str(account_id),
        "source": policy.market_data_source,
        "data_status": "AVAILABLE",
        "reason": None,
        "view": view,
        "view_state_status": "AVAILABLE" if view_ready else "SCHEMA_UPGRADE_REQUIRED",
        "items": [
            {
                "hidden": row.order_id in hidden_ids,
                "order_id": str(row.order_id),
                "account_id": str(row.account_id),
                "symbol": row.symbol,
                "side": row.side,
                "order_type": row.order_type,
                "original_order_type": row.order_type,
                "current_order_type": current_order_type(row.order_type, row.limit_price),
                "mtl_conversion_price": row.limit_price if row.order_type == OrderType.MTL.value else None,
                "change_blocker": change_blocker(row),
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
@serialized_writes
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
    runtime = http_request.app.state.shared_runtime
    if not get_settings().simulation_mode:
        raise HTTPException(status_code=503, detail="SIMULATION_MODE_REQUIRED")
    source = get_settings().market_data_source
    source_runtime = runtime.for_source(source)
    historical = runtime.historical if source_runtime.source == MarketDataSource.SQLITE_HISTORICAL else None
    accepted_at = historical.now() if historical is not None else datetime.now(UTC)
    order_id = uuid4()
    source_holder = {"source": source_runtime.source.value}
    rejection_key = "order-rejection:" + sha256(request.idempotency_key.encode()).hexdigest()
    request_payload = request.model_dump(mode="json")
    validated_scope = False
    scope_id: UUID | None = None

    def create_in_transaction(tx: Session) -> tuple[ManagedOrder, str]:
        nonlocal validated_scope, scope_id
        prior = tx.get(IdempotencyRecord, rejection_key)
        if prior is not None:
            payload = prior.response_payload or {}
            if prior.operation != "ORDER_REJECTED" or payload.get("request") != request_payload or payload.get("source") != source:
                raise HTTPException(status_code=409, detail="Idempotency key conflicts with an existing request.")
            raise HTTPException(status_code=payload["http_status"], detail=payload["detail"])
        existing = tx.scalar(
            select(Order).where(Order.idempotency_key == request.idempotency_key)
        )
        if existing is not None:
            existing_source = _source_for_order(tx, existing.order_id)
            if existing_source != source:
                raise HTTPException(status_code=409, detail="Idempotency key conflicts with the selected source.")
            source_holder["source"] = existing_source
            create_event = _event_by_idempotency_key(tx, request.idempotency_key)
            if not _same_request(existing, request, create_event):
                raise HTTPException(
                    status_code=409,
                    detail="Idempotency key conflicts with an existing order.",
                )
            managed_existing = _managed_from_record(existing)
            return managed_existing, existing_source

        account, security = _resolve_account_security(
            tx, request.account_id, request.symbol
        )
        scope_id = account.simulation_session_id
        policy = _policy_for_account(tx, account, accepted_at)
        if policy.market_data_source.upper() != source_runtime.source.value:
            raise ConfigError(
                "Configured runtime source does not match the account's effective policy."
            )
        source_holder["source"] = source_runtime.source.value
        validated_scope = True
        _require_execution_admission(
            runtime, tx, source, security.symbol, accepted_at, scope_id, order_type=request.order_type,
        )
        terminal = _terminal(tx, source_runtime)
        band = terminal.validate_order(
            request,
            exchange=security.exchange,
            security_type=security.security_type,
            security_is_active=security.is_active and account.is_active,
            security_status=source_runtime.market_state.security_status(security.symbol),
            at=accepted_at,
        )
        reserve_price = _reserve_price(request, band)
        _restore_priority_sequence(tx, terminal, scope_id, security.symbol)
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
                created_at=accepted_at,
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
            reserve_price_vnd=reserve_price,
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
        _persist_order(
            tx, managed, source_runtime.oms, source,
            accepted_metadata={
                "accepted_at": accepted_at.isoformat(),
                "source": source_runtime.source.value,
                **(
                    {
                        "quote_unit_status": HISTORICAL_QUOTE_UNIT_BASIS,
                        "rule_policy_basis": runtime.historical_rule_basis,
                        "simulation_security_basis": (
                            "SIMULATED_ELIGIBILITY_UNCONFIRMED"
                            if source_runtime.market_state.security_status(security.symbol) is None
                            else "OBSERVED_SECURITY_STATUS"
                        ),
                    }
                    if historical is not None
                    else {}
                ),
                # ATO/ATC: no pre-trade benchmark exists for an auction fill, slippage is N/A.
                "slippage_reference": None if request.order_type in AUCTION_ORDER_TYPES else runtime.slippage_reference(
                    source_runtime.source, security.symbol, request.side, accepted_at, simulation_session_id=scope_id,
                ),
                **({"reserve_price_vnd": reserve_price, "reserve_basis": "CEILING" if request.side == OrderSide.BUY
                    else "FLOOR"} if request.order_type in PRICELESS_ORDER_TYPES else {}),
            },
        )
        return managed, source

    try:
        managed, committed_source = run_idempotent_transaction(
            session,
            create_in_transaction,
            rollback_projection=lambda: runtime.for_source(
                source_holder["source"]
            ).oms.discard_order(order_id),
        )
    except (ReservationRejected, OrderValidationError) as exc:
        status = 409 if isinstance(exc, ReservationRejected) else 422
        detail = str(exc)
        if validated_scope:
            def record_rejection(tx: Session) -> None:
                if tx.scalar(select(Order.order_id).where(Order.idempotency_key == request.idempotency_key)) is not None:
                    raise HTTPException(status_code=409, detail="Idempotency key conflicts with an existing order.")
                prior = tx.get(IdempotencyRecord, rejection_key)
                if prior is not None:
                    payload = prior.response_payload or {}
                    if payload.get("request") != request_payload or payload.get("source") != source:
                        raise HTTPException(status_code=409, detail="Idempotency key conflicts with an existing request.")
                    raise HTTPException(status_code=payload["http_status"], detail=payload["detail"])
                tx.add(IdempotencyRecord(
                    idempotency_key=rejection_key, operation="ORDER_REJECTED",
                    resource_id=request.account_id, created_at=accepted_at,
                    response_payload={"source": source, "request": request_payload, "http_status": status, "detail": detail},
                ))
            run_idempotent_transaction(session, record_rejection)
        raise HTTPException(status_code=status, detail=detail) from exc
    except ConfigError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except IdempotencyConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if scope_id is not None:
        result = await runtime.dispatch_after_commit(committed_source, managed.symbol, simulation_session_id=scope_id)
        if managed.order_type == OrderType.MTL:
            # MTL executes immediately against visible depth; the remainder becomes LO or the order is cancelled.
            await runtime.finalize_mtl_orders(committed_source, managed.symbol, simulation_session_id=scope_id)
            result = "DISPATCHED"
        if result == "DISPATCHED":
            session.expire_all()
            managed = _managed_from_record(session.get(Order, managed.order_id))
    return _order_payload(managed)


@router.patch("/orders/{order_id}")
@serialized_writes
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
    runtime = http_request.app.state.shared_runtime
    if not get_settings().simulation_mode:
        raise HTTPException(status_code=503, detail="SIMULATION_MODE_REQUIRED")
    changed_at = runtime.historical.now() if runtime.historical is not None else datetime.now(UTC)
    source_holder: dict[str, str] = {}
    scope_id: UUID | None = None

    def amend_in_transaction(tx: Session) -> tuple[ManagedOrder, str]:
        nonlocal scope_id
        record = tx.get(Order, order_id)
        if record is None:
            raise HTTPException(status_code=404, detail="Order not found.")
        source = _source_for_order(tx, order_id)
        if source != get_settings().market_data_source.upper():
            raise HTTPException(status_code=409, detail={"status": "BLOCKED", "reason": "SOURCE_MISMATCH"})
        source_holder["source"] = source
        source_runtime = runtime.for_source(source)
        source_runtime.oms.discard_order(order_id)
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
        scope_id = account.simulation_session_id
        _require_change_allowed(runtime, tx, record, changed_at)
        if record.order_type != OrderType.LIMIT.value and not (
            record.order_type == OrderType.MTL.value and record.limit_price is not None
        ):
            raise HTTPException(status_code=409, detail={"status": "BLOCKED", "reason": "ORDER_TYPE_NOT_AMENDABLE"})
        if request.limit_price is None:
            raise HTTPException(status_code=422, detail="LO amendments require a limit price.")
        _require_execution_admission(runtime, tx, source, record.symbol, changed_at, scope_id)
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
        if not request.retain_priority:
            _restore_priority_sequence(tx, terminal, scope_id, security.symbol)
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

    symbol = _order_symbol(session, order_id)
    try:
        # Serialize with matching of the same symbol (dispatch holds this lock), so an
        # amendment never interleaves with an in-flight match of the old order state.
        async with runtime.for_source(get_settings().market_data_source).symbol_lock(symbol):
            updated, source = run_idempotent_transaction(
                session,
                amend_in_transaction,
                rollback_projection=lambda: runtime.for_source(
                    source_holder.get("source", get_settings().market_data_source)
                ).oms.discard_order(order_id),
            )
        if not request.retain_priority:
            runtime.forget_order_queue(order_id)  # new price/time priority: re-estimate the queue
    except ReservationRejected as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ConfigError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except (OrderValidationError, OrderStateError, IdempotencyConflict) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if scope_id is not None:
        result = await runtime.dispatch_after_commit(source, updated.symbol, simulation_session_id=scope_id)
        if result == "DISPATCHED":
            session.expire_all()
            updated = _managed_from_record(session.get(Order, order_id))
    await _sync_ssi_subscriptions(http_request, session, source)
    return _order_payload(updated)


@router.delete("/orders/{order_id}")
@serialized_writes
async def cancel_order(
    order_id: UUID,
    request: CancelOrderRequest,
    session: DatabaseSession,
    http_request: Request,
    settings: RuntimeSettings,
    session_id: UUID = Query(...),
    account_id: UUID = Query(...),
) -> dict[str, object]:
    if getattr(http_request.app.state, "read_only_startup", False):
        raise HTTPException(status_code=503, detail={"status": "BLOCKED", "reason": "READ_ONLY_STARTUP"})
    runtime = http_request.app.state.shared_runtime
    historical = getattr(http_request.app.state, "historical_adapter", None)
    canceled_at = historical.now() if historical is not None else datetime.now(UTC)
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
        if record.status in {OrderStatus.PENDING.value, OrderStatus.PARTIALLY_FILLED.value}:
            _require_change_allowed(runtime, tx, record, canceled_at)
        source_runtime.oms.discard_order(order_id)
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
        updated = source_runtime.oms.cancel_order(order_id, idempotency_key=request.idempotency_key, at=canceled_at)
        CashReservationService(tx).release_order(order_id)
        _persist_order(tx, updated, source_runtime.oms, source)
        return updated, source

    def rollback_projection() -> None:
        if hydrated_projection[0]:
            runtime.for_source(source_holder["source"]).oms.discard_order(order_id)

    symbol = _order_symbol(session, order_id)
    try:
        # Atomic with matching: the matcher holds the same symbol lock while it reads
        # open orders and records executions, and record_match re-checks the persisted
        # order state under BEGIN IMMEDIATE. After a committed cancel the order is no
        # longer open, so neither quote- nor trade-based matching can fill it.
        async with runtime.for_source(settings.market_data_source).symbol_lock(symbol):
            updated, source = run_idempotent_transaction(
                session,
                cancel_in_transaction,
                rollback_projection=rollback_projection,
            )
        runtime.forget_order_queue(order_id)
    except ConfigError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except (OrderValidationError, OrderStateError, IdempotencyConflict) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    await runtime.dispatch_after_commit(source, updated.symbol, simulation_session_id=session_id)
    await _sync_ssi_subscriptions(http_request, session, source)
    return _order_payload(updated)


def _order_symbol(session: Session, order_id: UUID) -> str:
    """Read the order's symbol for lock selection, leaving the session clean."""
    symbol = session.scalar(select(Order.symbol).where(Order.order_id == order_id))
    session.rollback()
    if symbol is None:
        raise HTTPException(status_code=404, detail="Order not found.")
    return symbol


_HIDEABLE_STATES = {"FILLED", "CANCELED", "CANCELLED", "REJECTED", "EXPIRED"}


class OrderViewRequest(BaseModel):
    hidden: bool = True


def _require_view_state(http_request: Request) -> None:
    if not getattr(http_request.app.state, "view_state_ready", False):
        raise HTTPException(
            status_code=409,
            detail={"status": "BLOCKED", "reason": "SCHEMA_UPGRADE_REQUIRED_0030"},
        )


def _runtime_now(http_request: Request) -> datetime:
    historical = getattr(http_request.app.state, "historical_adapter", None)
    return historical.now() if historical is not None else datetime.now(UTC)


@router.post("/orders/{order_id}/view")
def set_order_view(
    order_id: UUID,
    request: OrderViewRequest,
    session: DatabaseSession,
    http_request: Request,
    settings: RuntimeSettings,
    session_id: UUID = Query(...),
    account_id: UUID = Query(...),
) -> dict[str, object]:
    """Hide/unhide a finished order in the order book. Never deletes business data."""
    _require_view_state(http_request)
    at = _runtime_now(http_request)
    _read_source_scope(session, session_id, account_id, settings.market_data_source)
    session.rollback()

    def apply(tx: Session) -> dict[str, object]:
        record = tx.get(Order, order_id)
        if record is None or record.account_id != account_id:
            raise HTTPException(status_code=404, detail="Order not found.")
        if request.hidden and record.status not in _HIDEABLE_STATES:
            raise HTTPException(status_code=409, detail={"status": "BLOCKED", "reason": "ORDER_STILL_OPEN"})
        state = tx.get(OrderViewState, order_id)
        if state is None:
            state = OrderViewState(order_id=order_id, account_id=account_id)
            tx.add(state)
        state.hidden_at = at if request.hidden else None
        state.updated_at = at
        return {"order_id": str(order_id), "hidden": request.hidden, "symbol": record.symbol,
                "side": record.side, "status": record.status, "at": at}

    return run_idempotent_transaction(session, apply)


_NOTIFICATION_WINDOW = 200


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.replace(tzinfo=value.tzinfo or UTC).astimezone(UTC).isoformat()


def _order_notifications(session: Session, account_id: UUID, source: str, view_ready: bool) -> list[dict]:
    """Derive notifications from committed rows only (newest first, bounded window).

    Keys are stable row identities, so refresh, reconnect or retry never duplicates a
    notification and every recorded execution (quote- or trade-based) appears once.
    Times are the stored business times: simulated clock for historical sessions.
    """
    in_source = select(EventOutbox.aggregate_id).where(
        EventOutbox.aggregate_type == "ORDER",
        EventOutbox.event_type.like(f"MATCHING_PENDING:{source}:%"),
    )
    rows = session.execute(
        select(OrderEvent, Order)
        .join(Order, Order.order_id == OrderEvent.order_id)
        .where(Order.account_id == account_id, Order.order_id.in_(in_source))
        .order_by(OrderEvent.occurred_at.desc())
        .limit(_NOTIFICATION_WINDOW)
    ).all()
    execution_ids = [
        UUID(event.payload["execution_id"]) for event, _ in rows
        if event.event_type == "EXECUTION_RECORDED" and event.payload.get("execution_id")
    ]
    prices = dict(session.execute(
        select(ExecutionRecord.execution_id, ExecutionRecord.price).where(ExecutionRecord.execution_id.in_(execution_ids))
    ).all()) if execution_ids else {}
    filled_upto: dict[UUID, int] = {}
    order_ids = list({order.order_id for _, order in rows})
    if order_ids:
        # Cumulative fills per execution event (chronological) to tell partial from full fills.
        history = session.execute(
            select(OrderEvent.order_id, OrderEvent.event_id, OrderEvent.payload)
            .where(OrderEvent.order_id.in_(order_ids), OrderEvent.event_type == "EXECUTION_RECORDED")
            .order_by(OrderEvent.occurred_at.asc())
        ).all()
        totals: dict[UUID, int] = {}
        for order_id, event_id, payload in history:
            totals[order_id] = totals.get(order_id, 0) + int((payload or {}).get("quantity") or 0)
            filled_upto[event_id] = totals[order_id]
    # Executions of a historical ATO/ATC auction happen at the time recorded by its per-simulation claim.
    scope_id = session.scalar(select(SimulationAccount.simulation_session_id).where(SimulationAccount.account_id == account_id))
    auction_marks = {
        ((record.response_payload or {}).get("symbol"), _iso(record.created_at))
        for record in session.scalars(select(IdempotencyRecord).where(
            IdempotencyRecord.operation == "HISTORICAL_AUCTION", IdempotencyRecord.resource_id == scope_id,
        ).limit(500))
    } if scope_id is not None else set()
    items: list[dict] = []
    for event, order in rows:
        base = {"order_id": str(order.order_id), "symbol": order.symbol, "side": order.side, "order_type": order.order_type,
                "at": _iso(event.occurred_at), "quantity": order.quantity, "price": order.limit_price,
                "remaining": order.quantity - order.executed_quantity, "reason": None}
        payload = event.payload or {}
        if event.event_type == "ACCEPTED":
            kind, title = "ORDER_PLACED", "Đặt lệnh thành công"
            base.update(price=int(payload["limit_price"]) if str(payload.get("limit_price") or "").isdigit() else order.limit_price,
                        quantity=payload.get("quantity", order.quantity))
        elif event.event_type == "AMENDED":
            kind, title = "ORDER_AMENDED", "Sửa lệnh thành công"
            base.update(price=int(payload["limit_price"]) if str(payload.get("limit_price") or "").isdigit() else order.limit_price,
                        quantity=payload.get("quantity", order.quantity))
        elif event.event_type == "CANCELED" and payload.get("reason") == "MTL_NO_CONTRA_LIQUIDITY":
            kind, title = "ORDER_MTL_CANCELED", "Hủy lệnh MTL"
            base.update(quantity=payload.get("cancelled_quantity"), remaining=0,
                        reason="Không có thanh khoản đối ứng hợp lệ khi tiếp nhận; tài sản giữ chỗ đã được giải phóng.")
        elif event.event_type == "CANCELED":
            auto = payload.get("reason") == "SESSION_ARCHIVED"
            kind = "ORDER_AUTO_CANCELED" if auto else "ORDER_CANCELED"
            title = "Tự hủy khi đóng phiên" if auto else "Hủy lệnh thành công"
            base.update(quantity=payload.get("cancelled_quantity"), remaining=0,
                        reason="Phiên giao dịch kết thúc hoặc phiên mô phỏng được thay thế." if auto else None)
        elif event.event_type == "EXPIRED" and payload.get("reason") == "END_OF_DAY":
            kind, title = "ORDER_AUTO_CANCELED", "Hết hiệu lực cuối ngày"
            base.update(quantity=payload.get("cancelled_quantity"), remaining=0,
                        reason="Lệnh chưa khớp hết hiệu lực khi kết thúc ngày giao dịch; tài sản giữ chỗ đã được giải phóng.")
        elif event.event_type == "EXPIRED":
            kind, title = "ORDER_AUCTION_EXPIRED", "Hủy phần chưa khớp sau phiên định kỳ"
            base.update(quantity=payload.get("cancelled_quantity"), remaining=0,
                        reason=f"Lệnh {order.order_type} chỉ có hiệu lực trong phiên {order.order_type}.")
        elif event.event_type == "MTL_CONVERTED":
            kind, title = "ORDER_MTL_CONVERTED", "Chuyển MTL thành LO"
            base.update(price=int(payload["limit_price"]) if str(payload.get("limit_price") or "").isdigit() else order.limit_price,
                        quantity=payload.get("remaining_quantity"), remaining=payload.get("remaining_quantity"),
                        reason=f"Giá khớp cuối {payload.get('last_fill_price')} ± 1 bước giá.")
        elif event.event_type == "EXECUTION_RECORDED":
            cumulative = filled_upto.get(event.event_id, 0)
            full = cumulative >= order.quantity
            kind = "ORDER_FILLED" if full else "ORDER_PARTIALLY_FILLED"
            title = "Khớp toàn bộ" if full else "Khớp một phần"
            if (order.symbol, _iso(event.occurred_at)) in auction_marks:
                kind = "ORDER_AUCTION_FILLED"
                title = "Khớp định kỳ toàn bộ" if full else "Khớp định kỳ một phần"
            execution_id = UUID(payload["execution_id"]) if payload.get("execution_id") else None
            base.update(quantity=payload.get("quantity"), price=prices.get(execution_id),
                        remaining=max(0, order.quantity - cumulative))
        else:
            continue
        items.append({"key": f"evt:{event.event_id}", "kind": kind, "title": title, "status": order.status, **base})
    rejected = session.execute(
        select(IdempotencyRecord).where(
            IdempotencyRecord.operation == "ORDER_REJECTED", IdempotencyRecord.resource_id == account_id,
            IdempotencyRecord.response_payload["source"].as_string() == source,
        ).order_by(IdempotencyRecord.created_at.desc()).limit(50)
    ).scalars().all()
    for record in rejected:
        payload = record.response_payload or {}
        body = payload.get("request") or {}
        detail = payload.get("detail")
        items.append({
            "key": f"rej:{record.idempotency_key}", "kind": "ORDER_REJECTED", "title": "Lệnh bị từ chối",
            "order_id": None, "symbol": body.get("symbol"), "side": body.get("side"), "price": body.get("limit_price"),
            "quantity": body.get("quantity"), "remaining": 0, "status": "REJECTED", "at": _iso(record.created_at),
            "reason": detail if isinstance(detail, str) else (detail or {}).get("reason") if isinstance(detail, dict) else None,
        })
    settled = session.execute(
        select(SettlementObligation, ExecutionRecord.price)
        .join(ExecutionRecord, ExecutionRecord.execution_id == SettlementObligation.execution_id)
        .where(SettlementObligation.account_id == account_id, SettlementObligation.status == "SETTLED",
               SettlementObligation.settled_at.is_not(None))
        .order_by(SettlementObligation.settled_at.desc()).limit(50)
    ).all()
    for obligation, price in settled:
        items.append({
            "key": f"set:{obligation.settlement_id}", "kind": "SETTLED_T2", "title": "Hoàn tất thanh toán T+2",
            "order_id": None, "symbol": obligation.symbol, "side": obligation.side, "price": price,
            "quantity": obligation.quantity, "remaining": 0, "status": "SETTLED", "at": _iso(obligation.settled_at),
            "reason": None,
        })
    if view_ready:
        hidden = session.execute(
            select(OrderViewState, Order).join(Order, Order.order_id == OrderViewState.order_id)
            .where(OrderViewState.account_id == account_id, OrderViewState.hidden_at.is_not(None),
                   Order.order_id.in_(in_source))
            .order_by(OrderViewState.hidden_at.desc()).limit(50)
        ).all()
        for state, order in hidden:
            items.append({
                "key": f"hide:{order.order_id}:{_iso(state.hidden_at)}", "kind": "ORDER_HIDDEN", "title": "Đã ẩn lệnh",
                "order_id": str(order.order_id), "symbol": order.symbol, "side": order.side, "price": order.limit_price,
                "quantity": order.quantity, "remaining": order.quantity - order.executed_quantity, "status": order.status,
                "at": _iso(state.hidden_at), "reason": None,
            })
    items.sort(key=lambda item: item.get("at") or "", reverse=True)
    return items[:_NOTIFICATION_WINDOW]


@router.get("/sessions/{session_id}/accounts/{account_id}/notifications")
def list_notifications(
    session_id: UUID,
    account_id: UUID,
    session: DatabaseSession,
    settings: RuntimeSettings,
    http_request: Request,
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, object]:
    """Order notifications isolated by account, its session and the configured source."""
    policy = _read_source_scope(session, session_id, account_id, settings.market_data_source)
    source = policy.market_data_source.upper()
    view_ready = bool(getattr(http_request.app.state, "view_state_ready", False))
    items = _order_notifications(session, account_id, source, view_ready)
    states = {}
    if view_ready and items:
        states = {
            row.notification_key: row for row in session.scalars(select(NotificationState).where(
                NotificationState.account_id == account_id, NotificationState.source == source,
                NotificationState.notification_key.in_([item["key"] for item in items]),
            ))
        }
    visible = []
    for item in items:
        state = states.get(item["key"])
        if state is not None and state.dismissed_at is not None:
            continue
        visible.append({**item, "read": state is not None and state.read_at is not None})
    return {
        "session_id": str(session_id), "account_id": str(account_id), "source": source,
        "state_status": "AVAILABLE" if view_ready else "SCHEMA_UPGRADE_REQUIRED",
        "unread_count": sum(1 for item in visible if not item["read"]),
        "items": visible[:limit],
    }


class NotificationStateRequest(BaseModel):
    action: str = Field(pattern="^(read|dismiss|read_all)$")
    keys: list[str] = Field(default_factory=list, max_length=200)


@router.post("/sessions/{session_id}/accounts/{account_id}/notifications/state")
def update_notification_state(
    session_id: UUID,
    account_id: UUID,
    request: NotificationStateRequest,
    session: DatabaseSession,
    settings: RuntimeSettings,
    http_request: Request,
) -> dict[str, object]:
    """Mark read / dismiss notifications. Only display state changes; no business data."""
    _require_view_state(http_request)
    policy = _read_source_scope(session, session_id, account_id, settings.market_data_source)
    source = policy.market_data_source.upper()
    keys = request.keys
    if request.action == "read_all":
        keys = [item["key"] for item in _order_notifications(session, account_id, source, True)]
    session.rollback()
    at = _runtime_now(http_request)

    def apply(tx: Session) -> int:
        existing = {
            row.notification_key: row for row in tx.scalars(select(NotificationState).where(
                NotificationState.account_id == account_id, NotificationState.source == source,
                NotificationState.notification_key.in_(keys),
            ))
        } if keys else {}
        for key in keys:
            state = existing.get(key)
            if state is None:
                state = NotificationState(account_id=account_id, source=source, notification_key=key[:160])
                tx.add(state)
            if request.action == "dismiss":
                state.dismissed_at = state.dismissed_at or at
            state.read_at = state.read_at or at
        return len(keys)

    changed = run_idempotent_transaction(session, apply)
    return {"changed": changed, "action": request.action}


def _reserve_price(request: OrderRequest, band: dict | None) -> int | None:
    """BUY LO: limit price. BUY ATO/ATC/MTL: ceiling. SELL priceless: floor (securities are reserved by quantity)."""
    if request.order_type not in PRICELESS_ORDER_TYPES:
        return request.limit_price
    bound = (band or {}).get("ceiling" if request.side == OrderSide.BUY else "floor")
    if type(bound) is not int or bound <= 0:
        raise HTTPException(status_code=503, detail={
            "status": "BLOCKED", "reason": "HISTORICAL_REFERENCE_FLOOR_CEILING_REQUIRED",
        })
    return bound


def _require_change_allowed(runtime, session: Session, record: Order, at: datetime) -> None:
    """HOSE (OrderTempo luat_hose.json, huy=false): no amend/cancel of any order during ATO/ATC, and ATO/ATC
    orders stay locked until their auction executes or expires."""
    blocker = runtime.auction_change_blocker(session, record.symbol, record.order_type, at)
    if blocker:
        raise HTTPException(status_code=409, detail={"status": "BLOCKED", "reason": blocker})


def _require_execution_admission(
    runtime, session, source: str, symbol: str, at: datetime, scope_id: UUID, *, order_type: OrderType | None = None,
) -> None:
    blocker = None
    if source == MarketDataSource.SSI:
        blocker = runtime.ssi_order_blocker(
            session, symbol, now=at, simulation_session_id=scope_id,
        )
    elif source == MarketDataSource.SQLITE_HISTORICAL:
        blocker = runtime.historical_order_blocker(
            session, symbol, now=at, simulation_session_id=scope_id, order_type=order_type,
        )
    if blocker:
        raise HTTPException(status_code=503, detail={"status": "BLOCKED", "reason": blocker})


def _restore_priority_sequence(
    session: Session, terminal: TradingTerminal, simulation_session_id: UUID, symbol: str,
) -> None:
    """Preserve time-priority ties after restart using the existing symbol/sequence index."""
    last_sequence = session.scalar(
        select(Order.sequence_number)
        .join(SimulationAccount, SimulationAccount.account_id == Order.account_id)
        .where(Order.symbol == symbol, SimulationAccount.simulation_session_id == simulation_session_id)
        .order_by(Order.sequence_number.desc())
        .limit(1)
    )
    if last_sequence is not None:
        terminal.ensure_sequence_at_least(last_sequence)


def _terminal(session: Session, runtime) -> TradingTerminal:
    validator = OrderValidator(
        ExchangeRuleEngine(session, historical_demo=runtime.source == MarketDataSource.SQLITE_HISTORICAL),
        market_state=runtime.market_state, source=runtime.source,
        allow_historical_unconfirmed=runtime.source == MarketDataSource.SQLITE_HISTORICAL,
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
    *,
    accepted_metadata: dict | None = None,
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
                        **(accepted_metadata or {} if event.event_type == "ACCEPTED" else {}),
                    },
                )
            )
    if managed.status in {OrderStatus.PENDING, OrderStatus.PARTIALLY_FILLED}:
        enqueue_matching_order(session, record, source)
    else:
        finish_matching_order(
            session, record.order_id, source, record.symbol,
            at=events[-1].occurred_at if events else None,
        )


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
        if len(parts) == 3 and parts[1] in {source.value for source in MarketDataSource}:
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
        "current_order_type": current_order_type(order.order_type.value, order.limit_price),
    }


def current_order_type(order_type: str, limit_price: int | None) -> str:
    """An MTL whose remainder was converted keeps its original type and carries the LO price."""
    return "LIMIT" if order_type == OrderType.MTL.value and limit_price is not None else order_type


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
