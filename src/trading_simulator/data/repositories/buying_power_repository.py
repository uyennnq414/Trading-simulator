from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from trading_simulator.data.database.models import CashBalance


class InsufficientBuyingPowerError(ValueError):
    """Raised when an atomic cash reservation exceeds the available balance."""


class BuyingPowerRepository:
    """Lock cash projections while reserving or consuming buying power."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def reserve_cash(self, account_id: UUID, amount_vnd: int) -> bool:
        """Reserve spendable cash in O(log n) with a row lock; never permits a negative balance."""
        if amount_vnd <= 0:
            raise ValueError("Cash reservation must be positive.")
        balance = self._locked_balance(account_id)
        if (
            balance.balance_vnd
            - balance.reserved_vnd
            - balance.order_reserved_vnd
            < amount_vnd
        ):
            return False
        balance.reserved_vnd += amount_vnd
        self._session.flush()
        return True

    def release_cash(self, account_id: UUID, amount_vnd: int) -> None:
        """Release a reservation in O(log n) with a row lock."""
        if amount_vnd <= 0:
            raise ValueError("Cash release must be positive.")
        balance = self._locked_balance(account_id)
        if amount_vnd > balance.reserved_vnd:
            raise ValueError("Cash release exceeds the current reservation.")
        balance.reserved_vnd -= amount_vnd
        self._session.flush()

    def consume_reserved_cash(self, account_id: UUID, amount_vnd: int) -> None:
        """Consume reserved cash in O(log n) with a row lock and no negative balance."""
        if amount_vnd <= 0:
            raise ValueError("Cash consumption must be positive.")
        balance = self._locked_balance(account_id)
        if amount_vnd > balance.reserved_vnd or amount_vnd > balance.balance_vnd:
            raise InsufficientBuyingPowerError("Cash consumption exceeds reserved buying power.")
        balance.balance_vnd -= amount_vnd
        balance.reserved_vnd -= amount_vnd
        self._session.flush()

    def _locked_balance(self, account_id: UUID) -> CashBalance:
        balance = self._session.scalar(
            select(CashBalance)
            .where(CashBalance.account_id == account_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if balance is None:
            raise KeyError(f"No cash balance exists for account {account_id}.")
        return balance
