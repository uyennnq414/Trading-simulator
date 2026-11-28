from dataclasses import dataclass
from uuid import UUID

from sqlalchemy.orm import Session

from trading_simulator.config.settings import ConfigError
from trading_simulator.data.database.models import (
    CashBalance,
    SimulationAccount,
    SimulationSession,
)
from trading_simulator.data.repositories.buying_power_repository import BuyingPowerRepository


@dataclass(frozen=True, slots=True)
class BuyingPower:
    available_cash_vnd: int
    available_margin_vnd: int
    total_vnd: int


class BuyingPowerManager:
    """Expose available cash for an account."""

    def __init__(self, session: Session) -> None:
        self._session = session
        self._repository = BuyingPowerRepository(session)

    def current(self, account_id: UUID) -> BuyingPower:
        """Account and cash primary-key lookups are O(1) average in the identity map."""
        account = self._session.get(SimulationAccount, account_id)
        balance = self._session.get(CashBalance, account_id)
        if account is None or balance is None:
            raise ConfigError(f"Unknown simulation account {account_id}.")
        simulation_session = self._session.get(
            SimulationSession, account.simulation_session_id
        )
        if simulation_session is None:
            raise ConfigError(f"Account {account_id} has no simulation session.")
        available_cash = (
            balance.balance_vnd - balance.reserved_vnd - balance.order_reserved_vnd
        )
        return BuyingPower(
            available_cash_vnd=available_cash,
            available_margin_vnd=0,
            total_vnd=available_cash,
        )

    def reserve_cash(self, account_id: UUID, amount_vnd: int) -> bool:
        """Update one locked balance row in O(1) work, plus indexed database access."""
        return self._repository.reserve_cash(account_id, amount_vnd)

    def release_cash(self, account_id: UUID, amount_vnd: int) -> None:
        self._repository.release_cash(account_id, amount_vnd)

    def consume_reserved_cash(self, account_id: UUID, amount_vnd: int) -> None:
        self._repository.consume_reserved_cash(account_id, amount_vnd)
