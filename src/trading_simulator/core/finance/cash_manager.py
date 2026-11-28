from dataclasses import dataclass
from uuid import UUID

from sqlalchemy.orm import Session

from trading_simulator.config.settings import ConfigError
from trading_simulator.data.database.models import CashBalance


@dataclass(frozen=True, slots=True)
class CashPosition:
    balance_vnd: int
    reserved_vnd: int
    order_reserved_vnd: int
    margin_debt_vnd: int
    reserved_margin_vnd: int
    order_reserved_margin_vnd: int

    @property
    def available_cash_vnd(self) -> int:
        return self.balance_vnd - self.reserved_vnd - self.order_reserved_vnd


class CashManager:
    """Read the account cash projection; ledger posting remains the write authority."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def position(self, account_id: UUID) -> CashPosition:
        """Primary-key cash lookup: O(1) average in the ORM identity map."""
        balance = self._session.get(CashBalance, account_id)
        if balance is None:
            raise ConfigError(f"Account {account_id} has no cash balance.")
        return CashPosition(
            balance_vnd=balance.balance_vnd,
            reserved_vnd=balance.reserved_vnd,
            order_reserved_vnd=balance.order_reserved_vnd,
            margin_debt_vnd=balance.margin_debt_vnd,
            reserved_margin_vnd=balance.reserved_margin_vnd,
            order_reserved_margin_vnd=balance.order_reserved_margin_vnd,
        )
