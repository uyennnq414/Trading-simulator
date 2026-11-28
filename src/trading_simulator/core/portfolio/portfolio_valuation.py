from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from trading_simulator.config.settings import ConfigError
from trading_simulator.core.finance.receivable_payable import ReceivablePayableManager
from trading_simulator.data.database.models import (
    CashBalance,
    PortfolioPosition,
    SimulationAccount,
    SimulationSession,
)
from trading_simulator.data.repositories.market_repository import MarketRepository
from trading_simulator.finance.calculations.nav import NAVComponents
from trading_simulator.finance.policies.policy_manager import PolicyManager, SimulationPolicy


HISTORICAL_SOURCE = "SQLITE_HISTORICAL"
MarkSource = Callable[[Sequence[str], datetime], dict[str, tuple[int, datetime]]]
_historical_marks: MarkSource | None = None


def register_historical_mark_source(source: MarkSource | None) -> None:
    """Connect valuation to the historical market state (point-in-time marks).

    Historical prices live in the read-only SQLite archive used by the market
    adapter, not in ``market_quotes``. The runtime registers the adapter here so
    portfolio summaries and snapshots value holdings at the simulated clock.
    """
    global _historical_marks
    _historical_marks = source


@dataclass(frozen=True, slots=True)
class PortfolioPositionValue:
    symbol: str
    settled_quantity: int
    unsettled_quantity: int
    average_cost: Decimal
    mark_price_vnd: int
    market_value_vnd: int
    quote_observed_at: datetime


@dataclass(frozen=True, slots=True)
class PortfolioValuation:
    account_id: UUID
    as_of: datetime
    source: str
    cash_vnd: int
    securities_vnd: int
    receivables_vnd: int
    payables_vnd: int
    margin_debt_vnd: int
    cash_advance_liability_vnd: int
    total_assets_vnd: int
    total_liabilities_vnd: int
    nav_vnd: int
    positions: tuple[PortfolioPositionValue, ...]


class PortfolioValuator:
    """Value account holdings and obligations without float arithmetic or quote N+1."""

    def __init__(
        self,
        session: Session,
        *,
        market_repository: MarketRepository | None = None,
        clock=lambda: datetime.now(UTC),
    ) -> None:
        self._session = session
        self._market = market_repository or MarketRepository(session)
        self._obligations = ReceivablePayableManager(session)
        self._policies = PolicyManager(session)
        self._clock = clock

    def _market_marks(
        self, symbols: Sequence[str], policy: SimulationPolicy, as_of: datetime,
    ) -> dict[str, tuple[int, datetime]]:
        if not symbols:
            return {}
        if policy.market_data_source.upper() == "SSI":
            return self._market.latest_verified_ssi_marks(symbols, as_of=as_of)
        if policy.market_data_source.upper() == HISTORICAL_SOURCE and _historical_marks is not None:
            return _historical_marks(symbols, as_of)
        return {
            quote.symbol: (quote.last_price, quote.observed_at)
            for quote in self._market.latest_quotes(
                source=policy.market_data_source, symbols=symbols, as_of=as_of, limit=len(symbols),
            )
            if type(quote.last_price) is int and quote.last_price > 0
        }

    def value(
        self,
        account_id: UUID,
        *,
        as_of: datetime | None = None,
        policy: SimulationPolicy | None = None,
        positions: Sequence[PortfolioPosition] | None = None,
        market_prices_vnd: Mapping[str, int] | None = None,
        market_price_observed_at: Mapping[str, datetime] | None = None,
    ) -> PortfolioValuation:
        """Portfolio valuation is O(n) in held symbols with one batched quote lookup."""
        valuation_time = as_of or self._clock()
        if valuation_time.tzinfo is None or valuation_time.utcoffset() is None:
            raise ValueError("Portfolio valuation time must include a timezone.")
        valuation_time = valuation_time.astimezone(UTC)
        account = self._session.get(SimulationAccount, account_id)
        if account is None:
            raise ConfigError(f"Unknown simulation account {account_id}.")
        simulation_session = self._session.get(
            SimulationSession, account.simulation_session_id
        )
        if simulation_session is None:
            raise ConfigError(f"Account {account_id} has no simulation session.")
        active_policy = policy or self._policies.get_policy(
            simulation_session.profile_id or "DEFAULT",
            as_of=valuation_time.date(),
        )
        balance = self._session.get(CashBalance, account_id)
        if balance is None:
            raise ConfigError(f"Account {account_id} has no cash balance.")
        held_positions = (
            list(positions)
            if positions is not None
            else list(
                self._session.scalars(
                    select(PortfolioPosition)
                    .where(
                        PortfolioPosition.account_id == account_id,
                        (PortfolioPosition.quantity + PortfolioPosition.pending_quantity) > 0,
                    )
                    .order_by(PortfolioPosition.symbol)
                )
            )
        )
        held_positions = [
            position
            for position in held_positions
            if position.quantity + position.pending_quantity > 0
        ]
        symbols = [position.symbol for position in held_positions]
        marks = self._market_marks(symbols, active_policy, valuation_time) if market_prices_vnd is None else {}
        marked: list[PortfolioPositionValue] = []
        for position in held_positions:
            mark = marks.get(position.symbol)
            close_price = (
                market_prices_vnd.get(position.symbol)
                if market_prices_vnd is not None
                else (mark[0] if mark is not None else None)
            )
            if close_price is None or close_price <= 0:
                raise ConfigError(
                    f"No valid {active_policy.market_data_source} mark exists for "
                    f"{position.symbol}."
                )
            quantity = position.quantity + position.pending_quantity
            marked.append(
                PortfolioPositionValue(
                    symbol=position.symbol,
                    settled_quantity=position.quantity,
                    unsettled_quantity=position.pending_quantity,
                    average_cost=Decimal(position.average_cost),
                    mark_price_vnd=close_price,
                    market_value_vnd=quantity * close_price,
                    quote_observed_at=(
                        mark[1]
                        if mark is not None
                        else (market_price_observed_at or {}).get(position.symbol, valuation_time)
                    ),
                )
            )
        totals = self._obligations.totals(account_id)
        securities_vnd = sum(item.market_value_vnd for item in marked)
        total_assets = balance.balance_vnd + securities_vnd + totals.receivables_vnd
        total_liabilities = (
            totals.payables_vnd
            + balance.margin_debt_vnd
            + totals.cash_advance_liability_vnd
        )
        nav = NAVComponents(
            cash_vnd=balance.balance_vnd,
            securities_vnd=securities_vnd,
            receivables_vnd=totals.receivables_vnd,
            payables_vnd=totals.payables_vnd,
            liabilities_vnd=balance.margin_debt_vnd + totals.cash_advance_liability_vnd,
        ).nav_vnd
        return PortfolioValuation(
            account_id=account_id,
            as_of=valuation_time,
            source=active_policy.market_data_source,
            cash_vnd=balance.balance_vnd,
            securities_vnd=securities_vnd,
            receivables_vnd=totals.receivables_vnd,
            payables_vnd=totals.payables_vnd,
            margin_debt_vnd=balance.margin_debt_vnd,
            cash_advance_liability_vnd=totals.cash_advance_liability_vnd,
            total_assets_vnd=total_assets,
            total_liabilities_vnd=total_liabilities,
            nav_vnd=nav,
            positions=tuple(marked),
        )
