from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from trading_simulator.config.settings import ConfigError
from trading_simulator.data.database.connection import get_db
from trading_simulator.services.simulation_session_service import (
    SimulationSessionService,
    SimulationSessionView,
)

router = APIRouter(prefix="/simulation/sessions", tags=["simulation sessions"])
DatabaseSession = Annotated[Session, Depends(get_db)]


class ResetSimulationSessionRequest(BaseModel):
    owner_id: UUID
    idempotency_key: str = Field(min_length=1, max_length=128)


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
) -> dict[str, object]:
    try:
        result = SimulationSessionService(session).reset(
            request.owner_id,
            idempotency_key=request.idempotency_key,
        )
    except ConfigError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return _session_payload(result)


@router.get("/current")
def get_current_simulation_session(
    session: DatabaseSession,
    owner_id: UUID | None = None,
) -> dict[str, object]:
    service = SimulationSessionService(session)
    try:
        result = service.current(owner_id) if owner_id is not None else service.single_active()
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
