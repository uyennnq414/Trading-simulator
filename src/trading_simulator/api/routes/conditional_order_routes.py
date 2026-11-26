from decimal import Decimal
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from trading_simulator.config.settings import ConfigError, get_settings
from trading_simulator.core.conditional_orders.conditional_order_service import (
    ConditionalOrderService,
)
from trading_simulator.data.database.connection import get_db, run_idempotent_transaction

router = APIRouter(prefix="/conditional-orders", tags=["conditional-orders"])
DatabaseSession = Annotated[Session, Depends(get_db)]


class ConditionalOrderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_id: UUID
    account_id: UUID
    symbol: str = Field(min_length=1, max_length=16)
    condition_type: str
    quantity: int = Field(gt=0)
    trigger_price: Decimal | None = Field(default=None, gt=0)
    trailing_rate: Decimal | None = Field(default=None, gt=0, lt=1)
    order_type: str
    limit_price: Decimal = Field(gt=0)
    time_in_force: str = "GTC"
    expires_at: datetime | None = None
    idempotency_key: str = Field(min_length=1, max_length=128)


class OCOOrderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_id: UUID
    account_id: UUID
    symbol: str = Field(min_length=1, max_length=16)
    quantity: int = Field(gt=0)
    stop_price: Decimal = Field(gt=0)
    stop_limit_price: Decimal = Field(gt=0)
    take_profit_price: Decimal = Field(gt=0)
    take_profit_limit_price: Decimal = Field(gt=0)
    order_type: str
    time_in_force: str = "GTC"
    expires_at: datetime | None = None
    idempotency_key: str = Field(min_length=1, max_length=128)


@router.post("")
def create_conditional_order(
    request: ConditionalOrderRequest, session: DatabaseSession, http_request: Request
) -> dict[str, object]:
    _require_conditional_activation(http_request)
    try:
        record = run_idempotent_transaction(
            session,
            lambda tx: ConditionalOrderService(tx).create(**request.model_dump()),
        )
        return _payload(record)
    except LookupError as exc:
        session.rollback()
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ConfigError as exc:
        session.rollback()
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        session.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/oco")
def create_oco_order(
    request: OCOOrderRequest, session: DatabaseSession, http_request: Request
) -> dict[str, object]:
    _require_conditional_activation(http_request)
    try:
        rows = run_idempotent_transaction(
            session,
            lambda tx: ConditionalOrderService(tx).create_oco(**request.model_dump()),
        )
        return {"oco_group_id": rows[0].oco_group_id, "orders": [_payload(row) for row in rows]}
    except LookupError as exc:
        session.rollback()
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ConfigError as exc:
        session.rollback()
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        session.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("")
def list_conditional_orders(
    request: Request,
    session: DatabaseSession,
    session_id: UUID,
    account_id: UUID,
    symbol: str | None = None,
    status: str | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> list[dict[str, object]]:
    try:
        rows = run_idempotent_transaction(
            session,
            lambda tx: _scoped_service(tx, session_id, account_id).list_orders(
                session_id=session_id,
                account_id=account_id,
                symbol=symbol,
                status=status,
                limit=limit,
                offset=offset,
                expire_on_read=not bool(getattr(request.app.state, "read_only_startup", False)),
            ),
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return [_display_payload(row) for row in rows]


@router.get("/{conditional_id}")
def get_conditional_order(
    request: Request,
    conditional_id: UUID,
    session: DatabaseSession,
    session_id: UUID,
    account_id: UUID,
) -> dict[str, object]:
    try:
        row = run_idempotent_transaction(
            session,
            lambda tx: _scoped_service(tx, session_id, account_id).get_order(
                session_id=session_id,
                account_id=account_id,
                conditional_id=conditional_id,
                expire_on_read=not bool(getattr(request.app.state, "read_only_startup", False)),
            ),
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if row is None:
        raise HTTPException(status_code=404, detail="Conditional order not found.")
    return _display_payload(row)


@router.delete("/{conditional_id}")
def cancel_conditional_order(
    conditional_id: UUID,
    session: DatabaseSession,
    session_id: UUID,
    account_id: UUID,
) -> dict[str, object]:
    try:
        row = run_idempotent_transaction(
            session,
            lambda tx: ConditionalOrderService(tx).cancel(
                session_id=session_id,
                account_id=account_id,
                conditional_id=conditional_id,
            ),
        )
    except LookupError as exc:
        session.rollback()
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if row is None:
        raise HTTPException(status_code=404, detail="Conditional order not found.")
    return _payload(row)


def _payload(row) -> dict[str, object]:
    return {
        "conditional_id": row.conditional_id,
        "simulation_session_id": row.simulation_session_id,
        "account_id": row.account_id,
        "symbol": row.symbol,
        "condition_type": row.condition_type,
        "trigger_price": row.trigger_price,
        "trailing_rate": row.trailing_rate,
        "highest_price": row.highest_price,
        "quantity": row.quantity,
        "order_type": row.order_type,
        "limit_price": row.limit_price,
        "time_in_force": row.time_in_force,
        "expires_at": (
            row.expires_at.replace(tzinfo=UTC)
            if row.expires_at is not None and row.expires_at.tzinfo is None
            else row.expires_at.astimezone(UTC)
            if row.expires_at is not None
            else None
        ),
        "market_data_source": row.market_data_source,
        "status": row.status,
        "oco_group_id": row.oco_group_id,
        "last_observed_at": row.last_observed_at,
        "last_source_event_id": row.last_source_event_id,
        "triggered_at": row.triggered_at,
        "source_event_id": row.source_event_id,
        "reason": row.reason,
        "oms_order_id": row.oms_order_id,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


def _require_conditional_activation(request: Request) -> None:
    if bool(getattr(request.app.state, "read_only_startup", False)):
        raise HTTPException(
            status_code=503,
            detail={"status": "BLOCKED", "reason": "READ_ONLY_STARTUP_CONDITIONAL_CREATION_DISABLED"},
        )
    if get_settings().market_data_source.upper() == "SSI":
        raise HTTPException(
            status_code=503,
            detail={"status": "BLOCKED", "reason": "SSI_CONDITIONAL_TRADE_EVENT_CONTRACT_UNCONFIRMED"},
        )


def _scoped_service(session: Session, session_id: UUID, account_id: UUID) -> ConditionalOrderService:
    from trading_simulator.api.routes.portfolio_routes import _require_scope
    _require_scope(session, session_id, account_id, get_settings())
    return ConditionalOrderService(session)


def _display_payload(row) -> dict[str, object]:
    """Read-only expiry presentation; no expiry writes during preview startup."""
    payload = _payload(row)
    expiry = row.expires_at
    if expiry is not None and expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=UTC)
    if row.status == "ACTIVE" and row.time_in_force == "GTD" and expiry is not None and datetime.now(UTC) >= expiry:
        payload["status"] = "EXPIRED"
        payload["reason"] = "GTD_EXPIRED"
    return payload
