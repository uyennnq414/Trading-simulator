from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from trading_simulator.finance.calculations.average_cost import cost_basis_vnd
from trading_simulator.data.repositories.portfolio_repository import PortfolioRepository
from trading_simulator.config.settings import ConfigError, Settings, get_settings
from trading_simulator.core.finance.buying_power import BuyingPowerManager
from trading_simulator.core.finance.cash_manager import CashManager
from trading_simulator.data.database.connection import get_db
from trading_simulator.data.database.models import (
    CashBalance,
    SimulationAccount,
    SimulationSession,
)
from trading_simulator.finance.policies.policy_manager import PolicyManager
from trading_simulator.services.portfolio_service import PortfolioService
from trading_simulator.services.settlement_service import SettlementService

router = APIRouter(prefix="/portfolio/sessions", tags=["portfolio read"])
DatabaseSession = Annotated[Session, Depends(get_db)]
RuntimeSettings = Annotated[Settings, Depends(get_settings)]


@router.get("/{session_id}/accounts/{account_id}/summary")
async def current_summary(
    session_id: UUID,
    account_id: UUID,
    session: DatabaseSession,
    settings: RuntimeSettings,
    request: Request,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> dict[str, object]:
    account, simulation, policy = _require_scope(session, session_id, account_id, settings)
    stream = getattr(request.app.state, "ssi_stream", None)
    if settings.market_data_source.upper() == "SSI" and stream is not None:
        await stream.set_active_symbols(
            request.app.state.shared_runtime.active_ssi_symbols(session)
        )
    session_status = simulation.status
    account_type = account.account_type
    balance = session.get(CashBalance, account_id)
    if balance is None:
        return {
            "session_id": str(session_id),
            "session_status": session_status,
            "account_id": str(account_id),
            "account_type": account_type,
            "source": settings.market_data_source,
            "data_status": "UNAVAILABLE",
            "reason": "CASH_BALANCE_NOT_RECORDED",
            "cash": None,
            "valuation": _unavailable("PORTFOLIO_VALUATION_NOT_AVAILABLE"),
            "positions": [],
            "positions_data_status": "UNAVAILABLE",
            "positions_reason": "CASH_BALANCE_NOT_RECORDED",
            "positions_next_offset": None,
        }

    cash_position = CashManager(session).position(account_id)
    cash_payload = {
        "balance_vnd": cash_position.balance_vnd,
        "reserved_vnd": cash_position.reserved_vnd,
        "order_reserved_vnd": cash_position.order_reserved_vnd,
        "available_cash_vnd": cash_position.available_cash_vnd,
        "margin_debt_vnd": cash_position.margin_debt_vnd,
        "reserved_margin_vnd": cash_position.reserved_margin_vnd,
        "order_reserved_margin_vnd": cash_position.order_reserved_margin_vnd,
        "updated_at": balance.updated_at,
    }
    portfolio = PortfolioService(session)
    positions = portfolio.positions(
        session_id,
        account_id,
        limit=limit + 1,
        offset=offset,
        database_session=session,
    )
    has_more_positions = len(positions) > limit
    positions_page = positions[:limit]
    page_symbols = {position.symbol for position in positions_page}
    position_rows = [
        {
            "symbol": position.symbol,
            "quantity": position.quantity,
            "pending_quantity": position.pending_quantity,
            "pending_delivery_quantity": position.pending_delivery_quantity,
            "reserved_quantity": position.reserved_quantity,
            "average_cost": str(position.average_cost),
            "mark_price_vnd": None,
            "market_value_vnd": None,
            "quote_observed_at": None,
            "data_status": "UNAVAILABLE",
            "reason": "POSITION_MARK_UNAVAILABLE",
        }
        for position in positions_page
    ]
    try:
        historical = getattr(request.app.state, "historical_adapter", None)
        valuation = portfolio.value(
            session_id,
            account_id,
            as_of=historical.now() if historical is not None else datetime.now(UTC),
            database_session=session,
        )
        valuation_payload = {
            "data_status": "AVAILABLE",
            "reason": None,
            "as_of": valuation.as_of,
            "source": valuation.source,
            "total_assets_vnd": valuation.total_assets_vnd,
            "total_liabilities_vnd": valuation.total_liabilities_vnd,
            "nav_vnd": valuation.nav_vnd,
            "cash_vnd": valuation.cash_vnd,
            "securities_vnd": valuation.securities_vnd,
            "receivables_vnd": valuation.receivables_vnd,
            "payables_vnd": valuation.payables_vnd,
            "margin_debt_vnd": valuation.margin_debt_vnd,
            "cash_advance_liability_vnd": valuation.cash_advance_liability_vnd,
        }
        marked_by_symbol = {
            item.symbol: item
            for item in valuation.positions
            if item.symbol in page_symbols
        }
        for row in position_rows:
            marked = marked_by_symbol.get(row["symbol"])
            if marked is not None:
                row.update(
                    {
                        "mark_price_vnd": marked.mark_price_vnd,
                        "market_value_vnd": marked.market_value_vnd,
                        "unrealized_pnl_vnd": marked.market_value_vnd - cost_basis_vnd(
                            marked.settled_quantity + marked.unsettled_quantity, marked.average_cost,
                            rounding_mode=policy.rounding_mode,
                        ),
                        "quote_observed_at": marked.quote_observed_at,
                        "data_status": "AVAILABLE",
                        "reason": None,
                    }
                )
    except (ConfigError, OperationalError, ValueError):
        session.rollback()
        valuation_payload = _unavailable("MARKET_PRICE_OR_PROJECTION_UNAVAILABLE")
    nav_available = valuation_payload["data_status"] == "AVAILABLE"
    return {
        "session_id": str(session_id),
        "session_status": session_status,
        "account_id": str(account_id),
        "account_type": account_type,
        "source": settings.market_data_source,
        "data_status": "AVAILABLE" if nav_available else "PARTIAL",
        "reason": None if nav_available else "PORTFOLIO_VALUATION_NOT_AVAILABLE",
        "cash": cash_payload,
        "valuation": valuation_payload,
        "positions": position_rows,
        "positions_data_status": "AVAILABLE",
        "positions_reason": None,
        "positions_next_offset": offset + len(position_rows) if has_more_positions else None,
    }


@router.get("/{session_id}/accounts/{account_id}/buying-power")
def buying_power_and_reservations(
    session_id: UUID,
    account_id: UUID,
    session: DatabaseSession,
    settings: RuntimeSettings,
    symbol: str | None = Query(default=None, min_length=1, max_length=16),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> dict[str, object]:
    account, _, policy = _require_scope(session, session_id, account_id, settings)
    try:
        power = BuyingPowerManager(session).current(account_id)
        buying_power = {
            "data_status": "AVAILABLE",
            "reason": None,
            "available_cash_vnd": power.available_cash_vnd,
            "available_margin_vnd": power.available_margin_vnd,
            "total_vnd": power.total_vnd,
        }
    except (ConfigError, OperationalError, ValueError):
        session.rollback()
        buying_power = _unavailable("BUYING_POWER_INPUTS_UNAVAILABLE")

    selected = symbol.strip().upper() if symbol is not None else None
    sellable = None
    if selected:
        position = PortfolioRepository(session).get_position(account_id, selected)
        sellable = position.quantity - position.reserved_quantity if position is not None else 0
        if sellable < 0:
            sellable = None

    rows = PortfolioService(session).active_reservations(
        session_id,
        account_id,
        source=policy.market_data_source,
        limit=limit + 1,
        offset=offset,
        database_session=session,
    )
    has_more = len(rows) > limit
    page = rows[:limit]
    reservations = [
        {
            "order_id": str(order.order_id),
            "symbol": order.symbol,
            "side": reservation.side,
            "status": reservation.status,
            "remaining_quantity": reservation.remaining_quantity,
            "reserve_price_vnd": reservation.reserve_price_vnd,
            "reserved_cash_vnd": reservation.reserved_cash_vnd,
            "reserved_margin_vnd": reservation.reserved_margin_vnd,
            "reserved_securities_quantity": reservation.reserved_securities_quantity,
            "fee_reserved_vnd": reservation.fee_reserved_vnd,
            "updated_at": reservation.updated_at,
        }
        for reservation, order in page
    ]
    return {
        "session_id": str(session_id),
        "account_id": str(account_id),
        "source": policy.market_data_source,
        "data_status": "AVAILABLE",
        "reason": None,
        "buying_power": buying_power,
        "selected_symbol": selected,
        "available_securities_quantity": sellable,
        "reservations": reservations,
        "reservation_count": len(reservations),
        "next_offset": offset + len(page) if has_more else None,
    }


@router.get("/{session_id}/accounts/{account_id}/settlements")
def settlement_obligations(
    session_id: UUID,
    account_id: UUID,
    session: DatabaseSession,
    settings: RuntimeSettings,
    status: str | None = Query(default=None, max_length=24),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> dict[str, object]:
    account, _, policy = _require_scope(session, session_id, account_id, settings)
    try:
        rows = SettlementService(session).list_obligations(
            account_id,
            source=policy.market_data_source,
            status=status,
            limit=limit + 1,
            offset=offset,
        )
    except OperationalError:
        return {
            "session_id": str(session_id),
            "account_id": str(account_id),
            "source": policy.market_data_source,
            "data_status": "UNAVAILABLE",
            "reason": "SETTLEMENT_SCHEMA_NOT_AVAILABLE",
            "items": [],
            "next_offset": None,
        }
    has_more = len(rows) > limit
    page = rows[:limit]
    items = [
        {
            "settlement_id": str(row.settlement_id),
            "execution_id": str(row.execution_id),
            "symbol": row.symbol,
            "side": row.side,
            "quantity": row.quantity,
            "gross_value_vnd": row.gross_value_vnd,
            "fee_vnd": row.fee_vnd,
            "tax_vnd": row.tax_vnd,
            "net_value_vnd": row.net_value_vnd,
            "trade_date": row.trade_date,
            "due_date": row.due_date,
            "status": row.status,
            "calendar_version": row.calendar_version,
            "created_at": row.created_at,
            "settled_at": row.settled_at,
            "data_status": "AVAILABLE" if row.due_date else "NEEDS_CALENDAR",
            "reason": None if row.due_date else "SETTLEMENT_DATE_NEEDS_VERIFIED_CALENDAR",
        }
        for row in page
    ]
    return {
        "session_id": str(session_id),
        "account_id": str(account_id),
        "source": policy.market_data_source,
        "data_status": "AVAILABLE",
        "reason": None,
        "items": items,
        "returned_count": len(items),
        "next_offset": offset + len(page) if has_more else None,
    }


def _require_scope(
    session: Session,
    session_id: UUID,
    account_id: UUID,
    settings: Settings,
) -> tuple[SimulationAccount, SimulationSession, object]:
    row = session.execute(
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
    if row is None:
        raise HTTPException(status_code=404, detail="Simulation account was not found.")
    account, simulation = row
    try:
        policy = PolicyManager(session).get_policy(
            simulation.profile_id or "DEFAULT",
            as_of=datetime.now(UTC).date(),
        )
    except ConfigError as exc:
        raise HTTPException(
            status_code=503,
            detail={"status": "UNAVAILABLE", "reason": "SIMULATION_POLICY_UNAVAILABLE"},
        ) from exc
    if policy.market_data_source.upper() != settings.market_data_source.upper():
        raise HTTPException(
            status_code=409,
            detail={"status": "BLOCKED", "reason": "SOURCE_MISMATCH"},
        )
    return account, simulation, policy


def _unavailable(reason: str) -> dict[str, object]:
    return {"data_status": "UNAVAILABLE", "reason": reason}
