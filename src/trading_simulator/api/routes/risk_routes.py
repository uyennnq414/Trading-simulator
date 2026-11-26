from decimal import Decimal
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from trading_simulator.core.portfolio.portfolio_valuation import PortfolioValuator
from trading_simulator.core.risk.force_sell import ForceSellEducation
from trading_simulator.core.risk.risk_monitor import RiskMonitor
from trading_simulator.data.database.connection import get_db
from trading_simulator.data.database.models import (
    CashBalance,
    PortfolioPosition,
    SimulationAccount,
    SimulationSession,
)
from trading_simulator.finance.policies.policy_manager import PolicyManager
from trading_simulator.config.settings import get_settings

router = APIRouter(prefix="/risk", tags=["risk education"])
DatabaseSession = Annotated[Session, Depends(get_db)]


class DownsideScenarioRequest(BaseModel):
    declines_percent: list[Decimal] = Field(min_length=1, max_length=10)


def _margin_inputs(session: Session, session_id: UUID, account_id: UUID):
    scope = session.execute(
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
    if scope is None:
        raise HTTPException(status_code=404, detail="Simulation account was not found.")
    account, simulation = scope
    policy = PolicyManager(session).get_policy(simulation.profile_id or "DEFAULT")
    if policy.market_data_source.upper() != get_settings().market_data_source.upper():
        raise HTTPException(status_code=409, detail={"status": "BLOCKED", "reason": "SOURCE_MISMATCH"})
    balance = session.get(CashBalance, account_id)
    if balance is None:
        raise HTTPException(status_code=404, detail="Simulation account was not found.")
    if account.account_type != "MARGIN":
        raise HTTPException(status_code=422, detail="Margin education requires a margin account.")
    positions = PortfolioValuator(session).marked_positions(account_id, policy)
    held_symbols = set(session.scalars(
        select(PortfolioPosition.symbol).where(
            PortfolioPosition.account_id == account_id,
            PortfolioPosition.quantity > 0,
        )
    ))
    if held_symbols - {symbol for symbol, _, _ in positions}:
        raise HTTPException(
            status_code=409,
            detail="A current configured-source quote is missing; risk scenario is unavailable.",
        )
    debt = balance.margin_debt_vnd + balance.reserved_margin_vnd + balance.order_reserved_margin_vnd
    return balance.balance_vnd, debt, positions, policy


@router.get("/accounts/{account_id}/margin")
def margin_warning(
    account_id: UUID,
    session: DatabaseSession,
    session_id: UUID = Query(...),
) -> dict[str, object]:
    """Read margin status and return education-only warnings; never writes account state."""
    cash, debt, positions, policy = _margin_inputs(session, session_id, account_id)
    assessment = RiskMonitor.assess_margin(
        cash_vnd=cash, debt_vnd=debt, positions=positions, policy=policy
    )
    warning = ForceSellEducation.warning(assessment, policy)
    return {
        "account_id": str(account_id),
        "ratio": str(warning.ratio),
        "status": warning.status.value,
        "warning_status": warning.warning_status,
        "force_sell_execution_status": warning.force_sell_execution_status,
        "maintenance_threshold": str(warning.configured_maintenance_ratio),
        "force_sell_education_threshold": str(warning.configured_force_sell_threshold),
        "title": warning.title,
        "explanation": warning.explanation,
        "policy_version": policy.policy_version,
    }


@router.post("/accounts/{account_id}/margin/scenarios")
def margin_scenarios(
    account_id: UUID,
    request: DownsideScenarioRequest,
    session: DatabaseSession,
    session_id: UUID = Query(...),
) -> list[dict[str, object]]:
    """Return hypothetical price-drop outcomes in O(S×P) for S cases and P holdings."""
    cash, debt, positions, policy = _margin_inputs(session, session_id, account_id)
    results = []
    for decline in request.declines_percent:
        try:
            scenario = ForceSellEducation.downside_scenario(
                cash_vnd=cash,
                debt_vnd=debt,
                positions=positions,
                decline_percent=decline,
                policy=policy,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        warning = ForceSellEducation.warning(scenario.assessment, policy)
        results.append({
            "decline_percent": str(scenario.decline_percent),
            "market_value_before_vnd": scenario.market_value_before_vnd,
            "market_value_after_vnd": scenario.market_value_after_vnd,
            "market_value_change_vnd": scenario.market_value_change_vnd,
            "eligible_collateral_vnd": scenario.assessment.eligible_collateral_vnd,
            "margin_ratio": str(scenario.assessment.ratio),
            "status": scenario.assessment.status.value,
            "warning_status": "EDUCATIONAL_ONLY",
            "force_sell_execution_status": "DISABLED",
            "title": warning.title,
            "explanation": warning.explanation,
        })
    return results
