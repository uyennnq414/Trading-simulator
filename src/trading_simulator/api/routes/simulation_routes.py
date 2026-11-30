from datetime import UTC, date, datetime, time
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from trading_simulator.config.settings import ConfigError, get_settings
from trading_simulator.data.database.connection import SessionFactory, get_db
from trading_simulator.data.database.models import SimulationAccount, SettlementObligation
from trading_simulator.data.ingestion.historical_data_loader import BUSINESS_ZONE, HISTORICAL_SOURCE
from trading_simulator.finance.policies.trading_calendar import CalendarService
from trading_simulator.services.ledger_posting_service import LedgerPostingService
from trading_simulator.services.simulation_session_service import (
    SimulationSessionService,
    SimulationSessionView,
)
from trading_simulator.data.database.write_gate import serialized_writes

router = APIRouter(prefix="/simulation/sessions", tags=["simulation sessions"])
DatabaseSession = Annotated[Session, Depends(get_db)]


class ResetSimulationSessionRequest(BaseModel):
    owner_id: UUID
    idempotency_key: str = Field(min_length=1, max_length=128)


class ClockCommand(BaseModel):
    action: Literal["play", "pause", "seek", "settlement"]
    speed: Literal[1, 5, 10] = 1
    target: time | None = None  # giờ Việt Nam trong ngày đang phát, chỉ dùng với action "seek"


def _session_payload(session: SimulationSessionView) -> dict[str, object]:
    return {
        "simulation_session_id": session.simulation_session_id,
        "owner_id": session.owner_id,
        "status": session.status,
        "account_ids": session.account_ids,
        "initial_cash_vnd": session.initial_cash_vnd,
        "profile_id": session.profile_id,
        "policy_version": session.policy_version,
        "created_at": session.created_at,
        "archived_at": session.archived_at,
    }


@router.post("/reset", status_code=201)
def reset_simulation_session(
    request: ResetSimulationSessionRequest,
    session: DatabaseSession,
    http_request: Request,
) -> dict[str, object]:
    if get_settings().market_data_source == HISTORICAL_SOURCE:
        raise HTTPException(status_code=409, detail={"status": "BLOCKED", "reason": "USE_CONFIRMED_DEMO_SWITCH"})
    if getattr(http_request.app.state, "read_only_startup", False):
        raise HTTPException(status_code=503, detail={"status": "BLOCKED", "reason": "READ_ONLY_STARTUP"})
    try:
        result = SimulationSessionService(session).reset(
            request.owner_id,
            idempotency_key=request.idempotency_key,
            profile_id="SSI" if get_settings().market_data_source == "SSI" else "DEFAULT",
        )
    except ConfigError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return _session_payload(result)


@router.get("/current")
def get_current_simulation_session(
    session: DatabaseSession,
    request: Request,
    owner_id: UUID | None = None,
) -> dict[str, object]:
    historical = getattr(request.app.state, "historical_adapter", None)
    service = SimulationSessionService(session, clock=historical.now) if historical else SimulationSessionService(session)
    try:
        if historical is not None:
            result = service.active_for_source(HISTORICAL_SOURCE, owner_id=owner_id)
            if result and result.created_at.replace(tzinfo=result.created_at.tzinfo or UTC) != historical.opens_at:
                result = None
        elif owner_id is not None and get_settings().market_data_source == "SSI":
            result = service.active_for_source("SSI", owner_id=owner_id)
        elif owner_id is not None:
            result = service.current(owner_id)
        elif get_settings().market_data_source == "SSI":
            result = service.active_ssi_cash()
        else:
            result = service.single_active()
    except ConfigError as error:
        raise HTTPException(
            status_code=409,
            detail={"status": "BLOCKED", "reason": str(error)},
        ) from error
    if result is None:
        raise HTTPException(
            status_code=404,
            detail={"status": "UNAVAILABLE", "reason": "NO_ACTIVE_SIMULATION_SESSION"},
        )
    return _session_payload(result)


class SwitchCommand(BaseModel):
    day: date
    start: Literal["09:00", "09:15", "13:00"] = "09:00"


@router.post("/switch")
@serialized_writes
async def switch_historical_day(command: SwitchCommand, request: Request) -> dict:
    """Open a new simulation for ``day`` starting at ``start`` (giờ VN) without restarting the API process."""
    from trading_simulator.app.main import switch_historical_session

    if getattr(request.app.state, "historical_adapter", None) is None or not getattr(
        request.app.state, "historical_switch_allowed", False,
    ):
        raise HTTPException(status_code=409, detail="HISTORICAL_SWITCH_UNAVAILABLE")
    if command.day not in request.app.state.historical_adapter.playback_days:
        raise HTTPException(status_code=422, detail="HISTORICAL_DAY_UNAVAILABLE")
    at = datetime.combine(command.day, time.fromisoformat(command.start), BUSINESS_ZONE)
    try:
        await switch_historical_session(request.app, at)
    except (RuntimeError, ValueError, ConfigError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return request.app.state.historical_adapter.status()


@router.post("/clock")
@serialized_writes
async def historical_clock(command: ClockCommand, request: Request) -> dict:
    historical = getattr(request.app.state, "historical_adapter", None)
    if historical is None:
        raise HTTPException(status_code=404, detail="HISTORICAL_CLOCK_UNAVAILABLE")
    if command.action == "seek":
        if command.target is None:
            raise HTTPException(status_code=422, detail="SEEK_TARGET_REQUIRED")
        try:
            historical.seek(datetime.combine(historical.trading_date, command.target, BUSINESS_ZONE), command.speed)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail="HISTORICAL_CLOCK_TRANSITION_UNAVAILABLE") from exc
        return historical.status()
    if command.action != "settlement":
        try:
            historical.command(command.action, command.speed)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail="HISTORICAL_CLOCK_TRANSITION_UNAVAILABLE") from exc
        return historical.status()
    if historical.state != "COMPLETED" or request.app.state.read_only_startup:
        raise HTTPException(status_code=409, detail="HISTORICAL_SETTLEMENT_UNAVAILABLE")
    with SessionFactory() as session:
        current = SimulationSessionService(session, clock=historical.now).active_for_source(HISTORICAL_SOURCE)
        if current is None or current.created_at.replace(tzinfo=current.created_at.tzinfo or UTC) != historical.opens_at:
            raise HTTPException(status_code=404, detail="HISTORICAL_SESSION_UNAVAILABLE")
        scope = (
            SettlementObligation.profile_id == HISTORICAL_SOURCE,
            SettlementObligation.account_id.in_(select(SimulationAccount.account_id).where(
                SimulationAccount.simulation_session_id == current.simulation_session_id,
            )),
        )
        posting = LedgerPostingService(session, clock=historical.now)
        session.rollback()
        today = historical.now().astimezone(BUSINESS_ZONE).date()
        posting.schedule_pending_settlements(as_of=today, historical_session_id=current.simulation_session_id)
        due = session.scalar(select(func.min(SettlementObligation.due_date)).where(
            *scope, SettlementObligation.status == "PENDING",
        ))
        if due is None:
            unresolved = session.scalar(select(SettlementObligation.settlement_id).where(
                *scope, SettlementObligation.status == "NEEDS_CALENDAR",
            ).limit(1))
            return {**historical.status(), "settled": 0, "settlement_status": "NEEDS_CALENDAR" if unresolved else "NO_PENDING"}
        calendar = CalendarService(session).settlement_calendar(as_of=due)
        configured = calendar.closing_times.get(due) if calendar is not None else None
        target = datetime.combine(due, configured or time(15), BUSINESS_ZONE)
        session.rollback()
        if target > historical.now():
            historical.advance_for_settlement(target)
        settled = posting.settle_due(
            as_of=historical.now().astimezone(BUSINESS_ZONE).date(), historical_session_id=current.simulation_session_id,
        )
        SimulationSessionService(session, clock=historical.now).save_historical_clock(
            current.simulation_session_id, historical.now(),
        )
        return {**historical.status(), "settled": settled, "settlement_status": "SETTLED" if settled else "UNAVAILABLE"}


@router.get("/history")
def get_simulation_session_history(
    owner_id: UUID,
    session: DatabaseSession,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
) -> list[dict[str, object]]:
    return [
        _session_payload(item)
        for item in SimulationSessionService(session).history(owner_id, limit=limit)
    ]
