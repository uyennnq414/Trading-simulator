from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from trading_simulator.config.constants import OrderSide, OrderType
from trading_simulator.config.settings import ConfigError
from trading_simulator.core.portfolio.portfolio_valuation import PortfolioValuator
from trading_simulator.core.risk.margin_manager import MarginManager
from trading_simulator.data.database.models import (
    CashBalance,
    Order,
    OrderReservation,
    PortfolioPosition,
    SimulationAccount,
)
from trading_simulator.finance.policies.policy_manager import PolicyManager, SimulationPolicy


class ReservationRejected(ValueError):
    """Raised when an order exceeds available cash, margin, or securities."""


class CashReservationService:
    """Reserve one order's cash, margin, or settled shares inside the caller transaction."""

    def __init__(self, session: Session) -> None:
        self._session = session
        self._policies = PolicyManager(session)
        self._valuator = PortfolioValuator(session)

    def reserve_order(
        self,
        *,
        order_id: UUID,
        account_id: UUID,
        symbol: str,
        side: OrderSide,
        order_type: OrderType,
        quantity: int,
        reserve_price_vnd: int | None,
        idempotency_key: str,
        policy: SimulationPolicy | None = None,
    ) -> OrderReservation:
        """Create an indexed reservation in O(1) row updates plus O(log n) lookups."""
        existing = self._reservation(order_id, lock=True)
        if existing is not None:
            if existing.idempotency_key != idempotency_key:
                raise ConfigError("Order reservation already exists with a different key.")
            if (
                existing.account_id != account_id
                or existing.side != side.value
                or existing.reserve_price_vnd != reserve_price_vnd
                or existing.remaining_quantity != quantity
                or existing.status != "ACTIVE"
            ):
                raise ConfigError(
                    "Order reservation idempotency key was reused with different order data."
                )
            return existing
        if quantity <= 0:
            raise ValueError("Reserved order quantity must be positive.")
        active_policy = policy or self._policies.get_policy()
        reservation = OrderReservation(
            order_id=order_id,
            account_id=account_id,
            side=side.value,
            reserve_price_vnd=reserve_price_vnd,
            remaining_quantity=quantity,
            status="ACTIVE",
            idempotency_key=idempotency_key,
        )
        if side == OrderSide.BUY:
            self._reserve_buy_amount(
                reservation,
                account_id=account_id,
                symbol=symbol,
                order_type=order_type,
                quantity=quantity,
                policy=active_policy,
            )
        else:
            self._reserve_sell_quantity(
                reservation,
                account_id=account_id,
                symbol=symbol,
                quantity=quantity,
                policy=active_policy,
            )
        self._session.add(reservation)
        self._session.flush()
        return reservation

    def amend_order(
        self,
        *,
        order_id: UUID,
        account_id: UUID,
        symbol: str,
        side: OrderSide,
        order_type: OrderType,
        remaining_quantity: int,
        reserve_price_vnd: int | None,
        policy: SimulationPolicy,
    ) -> None:
        """Replace one order's reserve atomically; O(1) row mutations plus indexed lookup."""
        reservation = self._reservation(order_id, lock=True)
        if reservation is None or reservation.status != "ACTIVE":
            raise ConfigError("Active order is missing its buying-power reservation.")
        self._release_amounts(reservation)
        reservation.reserve_price_vnd = reserve_price_vnd
        reservation.remaining_quantity = remaining_quantity
        if remaining_quantity == 0:
            reservation.status = "RELEASED"
            reservation.fee_reserved_vnd = 0
            return
        reservation.status = "ACTIVE"
        if side == OrderSide.BUY:
            self._reserve_buy_amount(
                reservation,
                account_id=account_id,
                symbol=symbol,
                order_type=order_type,
                quantity=remaining_quantity,
                policy=policy,
            )
        else:
            self._reserve_sell_quantity(
                reservation,
                account_id=account_id,
                symbol=symbol,
                quantity=remaining_quantity,
                policy=policy,
            )

    def release_order(self, order_id: UUID) -> None:
        """Release one order's outstanding reservation in O(1) row updates."""
        reservation = self._reservation(order_id, lock=True)
        if reservation is None or reservation.status != "ACTIVE":
            raise ConfigError("Open order is missing its active reservation.")
        order = self._session.get(Order, order_id)
        if (
            order is None
            or reservation.account_id != order.account_id
            or reservation.side != order.side
            or reservation.remaining_quantity != order.quantity - order.executed_quantity
            or (
                reservation.side == OrderSide.SELL.value
                and (
                    reservation.reserved_securities_quantity
                    != reservation.remaining_quantity
                    or reservation.reserved_cash_vnd != 0
                    or reservation.reserved_margin_vnd != 0
                )
            )
            or (
                reservation.side == OrderSide.BUY.value
                and (
                    reservation.reserved_securities_quantity != 0
                    or reservation.reserve_price_vnd is None
                    or reservation.reserved_cash_vnd + reservation.reserved_margin_vnd
                    != reservation.reserve_price_vnd * reservation.remaining_quantity
                    + reservation.fee_reserved_vnd
                )
            )
        ):
            raise ConfigError("Order and reservation projections are inconsistent.")
        self._release_amounts(reservation)
        reservation.remaining_quantity = 0
        reservation.status = "RELEASED"

    def begin_buy_execution(
        self,
        order_id: UUID,
        *,
        execution_quantity: int,
    ) -> OrderReservation:
        """Transfer this order's hold to fill funding before posting: O(1) indexed lookup."""
        if execution_quantity <= 0:
            raise ValueError("BUY execution quantity must be positive.")
        reservation = self._reservation(order_id, lock=True)
        if reservation is None:
            raise ConfigError("BUY execution is missing its active cash reservation.")
        if reservation.status != "ACTIVE" or reservation.side != OrderSide.BUY.value:
            raise ConfigError("BUY execution has no active cash reservation.")
        order = self._session.get(Order, order_id)
        if (
            order is None
            or reservation.account_id != order.account_id
            or reservation.remaining_quantity
            != order.quantity - order.executed_quantity + execution_quantity
            or reservation.reserved_securities_quantity != 0
        ):
            raise ConfigError("BUY order and reservation projections are inconsistent.")
        reserve_price = reservation.reserve_price_vnd
        if reserve_price is None or reserve_price <= 0:
            raise ConfigError("BUY reservation is missing its positive limit price.")
        if (
            reservation.fee_reserved_vnd < 0
            or reservation.reserved_cash_vnd + reservation.reserved_margin_vnd
            != reserve_price * reservation.remaining_quantity
            + reservation.fee_reserved_vnd
        ):
            raise ConfigError("BUY order and reserved funding projections are inconsistent.")
        self._release_amounts(reservation)
        return reservation

    def finish_buy_execution(
        self,
        reservation: OrderReservation,
        *,
        account_id: UUID,
        symbol: str,
        order_type: OrderType,
        remaining_quantity: int,
        actual_fee_vnd: int,
        policy: SimulationPolicy,
    ) -> None:
        reservation.fee_incurred_vnd += actual_fee_vnd
        reservation.remaining_quantity = remaining_quantity
        if remaining_quantity == 0:
            reservation.status = "CONSUMED"
            reservation.fee_reserved_vnd = 0
            return
        reservation.status = "ACTIVE"
        self._reserve_buy_amount(
            reservation,
            account_id=account_id,
            symbol=symbol,
            order_type=order_type,
            quantity=remaining_quantity,
            policy=policy,
        )

    def consume_sell_execution(
        self,
        order_id: UUID,
        *,
        account_id: UUID,
        symbol: str,
        quantity: int,
        remaining_quantity: int,
        actual_fee_vnd: int,
        policy: SimulationPolicy,
    ) -> OrderReservation:
        reservation = self._reservation(order_id, lock=True)
        if reservation is None:
            raise ConfigError("SELL execution is missing its active securities reservation.")
        if (
            reservation.status != "ACTIVE"
            or reservation.side != OrderSide.SELL.value
            or reservation.account_id != account_id
            or reservation.remaining_quantity != remaining_quantity + quantity
            or reservation.reserved_securities_quantity != remaining_quantity + quantity
            or reservation.reserved_cash_vnd != 0
            or reservation.reserved_margin_vnd != 0
        ):
            raise ConfigError("SELL execution exceeds its active securities reservation.")
        position = self._locked_position(account_id, symbol)
        if position is None or position.reserved_quantity < quantity:
            raise ConfigError("SELL reservation is missing its portfolio projection.")
        reserve_price = reservation.reserve_price_vnd
        if reserve_price is None or reserve_price <= 0:
            raise ConfigError("SELL reservation is missing its positive limit price.")
        position.reserved_quantity -= quantity
        reservation.reserved_securities_quantity -= quantity
        reservation.remaining_quantity = remaining_quantity
        reservation.fee_incurred_vnd += actual_fee_vnd
        if remaining_quantity == 0:
            reservation.status = "CONSUMED"
            reservation.fee_reserved_vnd = 0
        else:
            reserve_price = reservation.reserve_price_vnd
            if reserve_price is None or reserve_price <= 0:
                raise ConfigError("SELL fee reservation requires a valid maximum price.")
            reservation.fee_reserved_vnd = policy.fee_vnd(
                reserve_price * remaining_quantity,
                policy.sell_fee_rate,
                minimum_fee_vnd=policy.minimum_fee_vnd,
            )
        return reservation

    def _reserve_buy_amount(
        self,
        reservation: OrderReservation,
        *,
        account_id: UUID,
        symbol: str,
        order_type: OrderType,
        quantity: int,
        policy: SimulationPolicy,
    ) -> None:
        price = reservation.reserve_price_vnd
        if price is None or price <= 0:
            raise ConfigError(
                f"{order_type.value} BUY reservation requires a valid maximum price."
            )
        gross = price * quantity
        fee = policy.fee_vnd(
            gross,
            policy.buy_fee_rate,
            minimum_fee_vnd=policy.minimum_fee_vnd,
        )
        total_due = gross + fee
        account = self._session.get(SimulationAccount, account_id)
        balance = self._locked_balance(account_id)
        if account is None:
            raise ConfigError(f"Unknown simulation account {account_id}.")
        available_cash = (
            balance.balance_vnd - balance.reserved_vnd - balance.order_reserved_vnd
        )
        cash_amount = min(total_due, available_cash)
        margin_amount = total_due - cash_amount
        if margin_amount:
            if account.account_type != "MARGIN" or symbol.upper() not in policy.margin_eligible_symbols:
                raise ReservationRejected(
                    "Insufficient cash; this security/account is not margin eligible."
                )
            marked_positions = self._valuator.marked_positions(account_id, policy)
            collateral = MarginManager.eligible_collateral(
                cash_vnd=balance.balance_vnd,
                positions=marked_positions,
                policy=policy,
            )
            maximum_debt = MarginManager.maximum_debt_vnd(collateral, policy)
            if (
                balance.margin_debt_vnd
                + balance.reserved_margin_vnd
                + balance.order_reserved_margin_vnd
                + margin_amount
                > maximum_debt
            ):
                raise ReservationRejected(
                    "Purchase exceeds configured collateral-backed margin capacity."
                )
        balance.order_reserved_vnd += cash_amount
        balance.order_reserved_margin_vnd += margin_amount
        reservation.reserved_cash_vnd = cash_amount
        reservation.reserved_margin_vnd = margin_amount
        reservation.fee_reserved_vnd = fee
        reservation.reserve_price_vnd = price

    def _reserve_sell_quantity(
        self,
        reservation: OrderReservation,
        *,
        account_id: UUID,
        symbol: str,
        quantity: int,
        policy: SimulationPolicy,
    ) -> None:
        position = self._locked_position(account_id, symbol)
        if position is None:
            raise ReservationRejected("SELL order has no portfolio position to reserve.")
        # Pending buys are not available for sale under the simulator settlement rules.
        sellable = position.quantity
        available = sellable - position.reserved_quantity
        if quantity > available:
            raise ReservationRejected("SELL order exceeds available unreserved securities.")
        price = reservation.reserve_price_vnd
        if price is None or price <= 0:
            raise ConfigError("SELL fee reservation requires a valid maximum price.")
        position.reserved_quantity += quantity
        reservation.reserved_securities_quantity = quantity
        reservation.fee_reserved_vnd = policy.fee_vnd(
            price * quantity,
            policy.sell_fee_rate,
            minimum_fee_vnd=policy.minimum_fee_vnd,
        )

    def _release_amounts(self, reservation: OrderReservation) -> None:
        if reservation.reserved_cash_vnd or reservation.reserved_margin_vnd:
            balance = self._locked_balance(reservation.account_id)
            if (
                balance.order_reserved_vnd < reservation.reserved_cash_vnd
                or balance.order_reserved_margin_vnd < reservation.reserved_margin_vnd
            ):
                raise ConfigError("Order reservation exceeds the account's reserved balances.")
            balance.order_reserved_vnd -= reservation.reserved_cash_vnd
            balance.order_reserved_margin_vnd -= reservation.reserved_margin_vnd
            reservation.reserved_cash_vnd = 0
            reservation.reserved_margin_vnd = 0
        if reservation.reserved_securities_quantity:
            position = self._locked_position(
                reservation.account_id,
                self._order_symbol(reservation.order_id),
            )
            if (
                position is None
                or position.reserved_quantity < reservation.reserved_securities_quantity
            ):
                raise ConfigError("Order reservation exceeds the reserved portfolio position.")
            position.reserved_quantity -= reservation.reserved_securities_quantity
            reservation.reserved_securities_quantity = 0
        reservation.fee_reserved_vnd = 0

    def _order_symbol(self, order_id: UUID) -> str:
        from trading_simulator.data.database.models import Order

        symbol = self._session.scalar(
            select(Order.symbol).where(Order.order_id == order_id)
        )
        if symbol is None:
            raise ConfigError(f"Unknown order {order_id}.")
        return symbol

    def _reservation(self, order_id: UUID, *, lock: bool) -> OrderReservation | None:
        statement = select(OrderReservation).where(OrderReservation.order_id == order_id)
        if lock:
            statement = statement.with_for_update()
        return self._session.scalar(statement)

    def _locked_balance(self, account_id: UUID) -> CashBalance:
        balance = self._session.scalar(
            select(CashBalance)
            .where(CashBalance.account_id == account_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if balance is None:
            raise ConfigError(f"Account {account_id} has no cash balance.")
        if (
            balance.balance_vnd < 0
            or balance.reserved_vnd < 0
            or balance.order_reserved_vnd < 0
            or balance.reserved_vnd + balance.order_reserved_vnd > balance.balance_vnd
            or balance.margin_debt_vnd < 0
            or balance.reserved_margin_vnd < 0
            or balance.order_reserved_margin_vnd < 0
        ):
            raise ConfigError(
                "Cash balance projection violates nonnegative balance constraints."
            )
        return balance

    def _locked_position(self, account_id: UUID, symbol: str) -> PortfolioPosition | None:
        return self._session.scalar(
            select(PortfolioPosition)
            .where(
                PortfolioPosition.account_id == account_id,
                PortfolioPosition.symbol == symbol.upper(),
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
