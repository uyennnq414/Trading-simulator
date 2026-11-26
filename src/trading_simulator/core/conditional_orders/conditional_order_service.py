"""Persistent, session-scoped conditional orders for simulated trading."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import case, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from trading_simulator.config.constants import MarketDataSource, OrderSide, OrderStatus, OrderType
from trading_simulator.config.settings import ConfigError
from trading_simulator.core.exchange.exchange_rule_engine import ExchangeRuleEngine
from trading_simulator.core.exchange.session_engine import SessionEngine
from trading_simulator.core.exchange.trading_restrictions import is_security_tradable
from trading_simulator.core.market.market_state import MarketState
from trading_simulator.core.trading.oms import ManagedOrder, OrderManagementSystem
from trading_simulator.core.trading.order_validator import OrderValidationError, OrderValidator
from trading_simulator.core.trading.trading_terminal import TradingTerminal
from trading_simulator.core.finance.cash_reservation import CashReservationService, ReservationRejected
from trading_simulator.data.database.models import (
    ConditionalOrderEventReceipt, ConditionalOrderRecord, Order, OrderEvent,
    Security, SimulationAccount, SimulationSession,
)
from trading_simulator.data.database.connection import retry_idempotent_transaction_body
from trading_simulator.finance.policies.policy_manager import PolicyManager
from trading_simulator.models.order import OrderRequest
from trading_simulator.services.order_dispatch import enqueue_matching_order


@dataclass(frozen=True, slots=True)
class TradeObservation:
    simulation_session_id: UUID
    symbol: str
    source: str
    source_event_id: str
    observed_at: datetime
    price: Decimal
    quantity: int
    valid: bool
    quarantined: bool = False


@dataclass(frozen=True, slots=True)
class ActivationResult:
    conditional_id: UUID
    status: str
    reason: str | None
    oms_order_id: UUID | None
    source_event_id: str | None
    managed_order: ManagedOrder | None = None


class ConditionalOrderService:
    """Persist conditions and submit triggered requests to the existing OMS.

    A consumer calls process_trade_event for each actual trade event. Work is
    symbol-scoped, O(S) for S active conditions on that symbol, and never scans
    conditions belonging to other symbols or sessions. OCO state and OMS order
    persistence share one transaction. This service never matches or executes.
    """

    def __init__(self, session: Session) -> None:
        self._session = session

    def create(
        self, *, session_id: UUID, account_id: UUID, symbol: str,
        condition_type: str, quantity: int, trigger_price: Decimal | None,
        limit_price: Decimal, order_type: str, idempotency_key: str,
        trailing_rate: Decimal | None = None,
        time_in_force: str = "GTC", expires_at: datetime | None = None,
    ) -> ConditionalOrderRecord:
        """Create one unreserved condition with an indexed idempotency lookup."""
        symbol = self._validate_creation(
            condition_type, symbol, quantity, trigger_price, limit_price,
            trailing_rate, order_type, idempotency_key, time_in_force, expires_at,
        )
        account, market_source = self._active_account_source(
            session_id, account_id, datetime.now(UTC)
        )
        if self._session.get(Security, symbol) is None:
            raise LookupError("Security not found.")
        record = ConditionalOrderRecord(
            conditional_id=uuid4(),
            simulation_session_id=session_id,
            account_id=account.account_id,
            symbol=symbol,
            condition_type=condition_type.upper(),
            trigger_price=trigger_price,
            trailing_rate=trailing_rate,
            highest_price=None,
            quantity=quantity,
            order_type=order_type.upper(),
            limit_price=limit_price,
            time_in_force=time_in_force.upper(),
            expires_at=self._utc(expires_at) if expires_at is not None else None,
            market_data_source=market_source,
            status="ACTIVE",
            idempotency_key=self._key(idempotency_key, "single"),
        )
        stored = self._insert_idempotent((record,))[0]
        return stored

    def create_oco(
        self, *, session_id: UUID, account_id: UUID, symbol: str, quantity: int,
        stop_price: Decimal, stop_limit_price: Decimal, take_profit_price: Decimal,
        take_profit_limit_price: Decimal, order_type: str, idempotency_key: str,
        time_in_force: str = "GTC", expires_at: datetime | None = None,
    ) -> tuple[ConditionalOrderRecord, ConditionalOrderRecord]:
        """Create a stop-loss/take-profit pair atomically with one shared group."""
        symbol = self._validate_creation(
            "STOP_LOSS", symbol, quantity, stop_price, stop_limit_price,
            None, order_type, idempotency_key, time_in_force, expires_at,
        )
        self._validate_creation(
            "TAKE_PROFIT", symbol, quantity, take_profit_price,
            take_profit_limit_price, None, order_type, idempotency_key,
            time_in_force, expires_at,
        )
        account, market_source = self._active_account_source(
            session_id, account_id, datetime.now(UTC)
        )
        if self._session.get(Security, symbol) is None:
            raise LookupError("Security not found.")
        group_id = uuid4()
        shared = dict(
            simulation_session_id=session_id,
            account_id=account.account_id,
            symbol=symbol,
            quantity=quantity,
            order_type=order_type.upper(),
            time_in_force=time_in_force.upper(),
            expires_at=self._utc(expires_at) if expires_at is not None else None,
            market_data_source=market_source,
            status="ACTIVE",
            oco_group_id=group_id,
        )
        rows = (
            ConditionalOrderRecord(
                conditional_id=uuid4(), condition_type="STOP_LOSS",
                trigger_price=stop_price, trailing_rate=None, highest_price=None,
                limit_price=stop_limit_price,
                idempotency_key=self._key(idempotency_key, "stop"), **shared,
            ),
            ConditionalOrderRecord(
                conditional_id=uuid4(), condition_type="TAKE_PROFIT",
                trigger_price=take_profit_price, trailing_rate=None, highest_price=None,
                limit_price=take_profit_limit_price,
                idempotency_key=self._key(idempotency_key, "take"), **shared,
            ),
        )
        stored = self._insert_idempotent(rows)
        return stored[0], stored[1]

    def list_orders(
        self, *, session_id: UUID, account_id: UUID, symbol: str | None = None,
        status: str | None = None, limit: int = 100, offset: int = 0,
        expire_on_read: bool = True,
    ) -> list[ConditionalOrderRecord]:
        """Return a bounded indexed page in O(log N + K), K being page size."""
        if not 1 <= limit <= 500 or offset < 0:
            raise ValueError("limit must be 1..500 and offset must be nonnegative.")
        self._require_scope(session_id, account_id, active_only=False)
        if expire_on_read:
            self._expire_due(session_id=session_id, account_id=account_id)
        statement = select(ConditionalOrderRecord).where(
            ConditionalOrderRecord.simulation_session_id == session_id,
            ConditionalOrderRecord.account_id == account_id,
        )
        if symbol:
            statement = statement.where(ConditionalOrderRecord.symbol == symbol.upper())
        if status:
            displayed_status = ConditionalOrderRecord.status
            if not expire_on_read:
                due = (ConditionalOrderRecord.status == "ACTIVE") & (ConditionalOrderRecord.time_in_force == "GTD") & (ConditionalOrderRecord.expires_at <= datetime.now(UTC))
                displayed_status = case((due, "EXPIRED"), else_=ConditionalOrderRecord.status)
            statement = statement.where(displayed_status == status.upper())
        return list(self._session.scalars(
            statement.order_by(
                ConditionalOrderRecord.created_at.desc(),
                ConditionalOrderRecord.conditional_id.desc(),
            ).limit(limit).offset(offset)
        ))

    def get_order(
        self, *, session_id: UUID, account_id: UUID, conditional_id: UUID,
        expire_on_read: bool = True,
    ) -> ConditionalOrderRecord | None:
        """Load one conditional order using its primary key and verified scope."""
        self._require_scope(session_id, account_id, active_only=False)
        if expire_on_read:
            self._expire_due(
                session_id=session_id, account_id=account_id, conditional_id=conditional_id
            )
        return self._session.scalar(select(ConditionalOrderRecord).where(
            ConditionalOrderRecord.conditional_id == conditional_id,
            ConditionalOrderRecord.simulation_session_id == session_id,
            ConditionalOrderRecord.account_id == account_id,
        ))

    def cancel(
        self, *, session_id: UUID, account_id: UUID, conditional_id: UUID
    ) -> ConditionalOrderRecord | None:
        """Cancel one ACTIVE condition without changing portfolio assets."""
        self._require_scope(session_id, account_id, active_only=False)
        with self._transaction():
            record = self._session.scalar(
                select(ConditionalOrderRecord).where(
                    ConditionalOrderRecord.conditional_id == conditional_id,
                    ConditionalOrderRecord.simulation_session_id == session_id,
                    ConditionalOrderRecord.account_id == account_id,
                ).with_for_update()
            )
            if record is None:
                return None
            if record.status == "ACTIVE":
                record.status = "CANCELLED"
                record.reason = "CANCELLED_BY_USER"
                self._session.flush()
            return record

    def process_trade_event(
        self,
        event: TradeObservation,
        *,
        market_state: MarketState,
    ) -> tuple[ActivationResult, ...]:
        """Retry the durable event lifecycle; receipt and OMS keys make replay idempotent."""
        if self._session.in_transaction():
            return self._process_trade_event_once(event, market_state=market_state)
        return retry_idempotent_transaction_body(
            self._session,
            lambda: self._process_trade_event_once(event, market_state=market_state),
        )

    def _process_trade_event_once(
        self,
        event: TradeObservation,
        *,
        market_state: MarketState,
    ) -> tuple[ActivationResult, ...]:
        """Process one actual trade event for one symbol in event-time order.

        An isolated existing OMS/terminal stages accepted orders transactionally.
        Accepted ManagedOrder values are returned only after this service-owned
        transaction commits; the event consumer can then restore them to its
        normal in-memory matching terminal.
        """
        source, observed_at, symbol = self._validate_event(event)
        if source == MarketDataSource.SSI.value:
            return ()
        owns_transaction = not self._session.in_transaction()
        self._expire_due(
            session_id=event.simulation_session_id, symbol=symbol
        )
        session_row = self._session.get(SimulationSession, event.simulation_session_id)
        if session_row is None or session_row.status != "ACTIVE":
            if owns_transaction:
                self._session.rollback()
            return ()
        business_date = observed_at.astimezone(ZoneInfo("Asia/Ho_Chi_Minh")).date()
        policy = PolicyManager(self._session).get_policy(
            session_row.profile_id or "DEFAULT", as_of=business_date
        )
        if source != policy.market_data_source:
            if owns_transaction:
                self._session.rollback()
            return ()
        security_for_event = self._session.get(Security, symbol)
        if security_for_event is None:
            if owns_transaction:
                self._session.rollback()
            return ()
        exchange_rules = ExchangeRuleEngine(self._session)
        session_status = market_state.session(security_for_event.exchange)
        try:
            deadline = SessionEngine(exchange_rules).matching_deadline(
                security_for_event.exchange, security_for_event.security_type,
                at=observed_at, observed=session_status,
            )
        except ConfigError:
            deadline = None
        if deadline is None:
            if owns_transaction:
                self._session.rollback()
            return ()
        status_rule = exchange_rules.require_rule(
            security_for_event.exchange,
            security_for_event.security_type,
            "STATUS",
            on_date=business_date,
        )
        if not is_security_tradable(
            is_active=security_for_event.is_active,
            security_status=market_state.security_status(symbol),
            rule_value=status_rule.rule_value,
        ):
            if owns_transaction:
                self._session.rollback()
            return ()
        statement = (
            select(ConditionalOrderRecord)
            .where(
                ConditionalOrderRecord.simulation_session_id == event.simulation_session_id,
                ConditionalOrderRecord.symbol == symbol,
                ConditionalOrderRecord.status == "ACTIVE",
                ConditionalOrderRecord.market_data_source == source,
            )
            .order_by(ConditionalOrderRecord.conditional_id)
            .with_for_update()
        )
        results: list[ActivationResult] = []
        active_terminal = self._terminal(source, market_state)
        with self._transaction():
            records = list(self._session.scalars(statement))
            if records:
                try:
                    with self._session.begin_nested():
                        self._session.add(ConditionalOrderEventReceipt(
                            simulation_session_id=event.simulation_session_id,
                            market_data_source=source,
                            symbol=symbol,
                            source_event_id=event.source_event_id,
                            observed_at=observed_at,
                            price=event.price,
                            quantity=event.quantity,
                        ))
                        self._session.flush()
                except IntegrityError:
                    records = []
            sequence_base = (
                self._session.scalar(
                    select(func.coalesce(func.max(Order.sequence_number), 0)).where(
                        Order.symbol == symbol
                    )
                )
                if records
                else 0
            )
            active_terminal.ensure_sequence_at_least(int(sequence_base))
            for record in records:
                if not self._newer_event(record, observed_at, event.source_event_id):
                    continue
                claimed = self._session.execute(
                    update(ConditionalOrderRecord)
                    .where(
                        ConditionalOrderRecord.conditional_id == record.conditional_id,
                        ConditionalOrderRecord.status == "ACTIVE",
                        self._cursor_predicate(observed_at, event.source_event_id),
                    )
                    .values(
                        last_observed_at=observed_at,
                        last_source_event_id=event.source_event_id,
                        updated_at=datetime.now(UTC),
                    )
                )
                if claimed.rowcount != 1:
                    continue
                record.last_observed_at = observed_at
                record.last_source_event_id = event.source_event_id
                hit, highest, trigger = self._trigger(record, event.price)
                if record.condition_type == "TRAILING_STOP":
                    record.highest_price = highest
                    record.trigger_price = trigger
                if not hit:
                    continue
                security = self._session.get(Security, record.symbol)
                if security is None:
                    record.status = "REJECTED"
                    record.reason = "SECURITY_NOT_FOUND"
                    results.append(self._result(record))
                    continue
                try:
                    with self._session.begin_nested():
                        managed = self._submit_to_oms(
                            record, event, security, policy, active_terminal,
                            int(sequence_base),
                        )
                    record.status = "TRIGGERED"
                    record.triggered_at = observed_at
                    record.source_event_id = event.source_event_id
                    record.oms_order_id = managed.order_id
                    record.reason = None
                    self._session.flush()
                    self._cancel_oco_siblings(record, event)
                    results.append(self._result(record, managed))
                except (ValueError, ConfigError, OrderValidationError, ReservationRejected) as exc:
                    record.status = "REJECTED"
                    record.source_event_id = event.source_event_id
                    record.reason = str(exc)[:1000]
                    self._session.flush()
                    results.append(self._result(record))
        if owns_transaction:
            self._session.commit()
        return tuple(results)

    def _submit_to_oms(
        self, record, event, security, policy, terminal, sequence_base: int
    ) -> ManagedOrder:
        if terminal.source.value != event.source.upper():
            raise ConfigError("Trading Terminal source does not match the simulation source.")
        if record.order_type != OrderType.LIMIT.value:
            raise ConfigError("Only configured LIMIT orders are supported by the current OMS path.")
        limit_price = self._integer_price(record.limit_price)
        idem = self._oms_idempotency(record.conditional_id, event.source_event_id)
        request = OrderRequest(
            account_id=record.account_id,
            symbol=record.symbol,
            side=OrderSide.SELL,
            order_type=OrderType.LIMIT,
            quantity=record.quantity,
            limit_price=limit_price,
            idempotency_key=idem,
        )
        terminal.validate_order(
            request,
            exchange=security.exchange,
            security_type=security.security_type,
            security_is_active=security.is_active,
            security_status=None,
            at=self._utc(event.observed_at),
        )
        terminal.ensure_sequence_at_least(sequence_base)
        order_id = uuid4()
        order = Order(
            order_id=order_id,
            account_id=record.account_id,
            symbol=record.symbol,
            side=OrderSide.SELL.value,
            order_type=OrderType.LIMIT.value,
            limit_price=limit_price,
            quantity=record.quantity,
            executed_quantity=0,
            status=OrderStatus.PENDING.value,
            idempotency_key=idem,
            priority_timestamp=self._utc(event.observed_at),
            sequence_number=sequence_base + 1,
        )
        self._session.add(order)
        self._session.flush()
        CashReservationService(self._session).reserve_order(
            order_id=order.order_id,
            account_id=record.account_id,
            symbol=record.symbol,
            side=OrderSide.SELL,
            order_type=OrderType.LIMIT,
            quantity=record.quantity,
            reserve_price_vnd=limit_price,
            idempotency_key=idem,
            policy=policy,
        )
        managed = terminal.place_order(
            request,
            exchange=security.exchange,
            security_type=security.security_type,
            security_is_active=security.is_active,
            security_status=None,
            at=self._utc(event.observed_at),
            order_id=order_id,
        )
        order.sequence_number = managed.sequence_number
        self._session.add(OrderEvent(
            event_id=uuid4(),
            order_id=order.order_id,
            idempotency_key=idem,
            event_type="ACCEPTED",
            occurred_at=self._utc(event.observed_at),
            payload={
                "symbol": record.symbol,
                "side": OrderSide.SELL.value,
                "order_type": OrderType.LIMIT.value,
                "quantity": record.quantity,
                "limit_price": str(limit_price),
                "conditional_order_id": str(record.conditional_id),
                "source_event_id": event.source_event_id,
            },
        ))
        enqueue_matching_order(self._session, order, event.source)
        self._session.flush()
        return managed

    def _cancel_oco_siblings(self, triggered, event: TradeObservation) -> None:
        if triggered.oco_group_id is None:
            return
        siblings = self._session.scalars(
            select(ConditionalOrderRecord).where(
                ConditionalOrderRecord.oco_group_id == triggered.oco_group_id,
                ConditionalOrderRecord.conditional_id != triggered.conditional_id,
                ConditionalOrderRecord.status == "ACTIVE",
            ).with_for_update()
        ).all()
        for sibling in siblings:
            sibling.status = "CANCELLED"
            sibling.reason = f"OCO_SIBLING_TRIGGERED:{triggered.conditional_id}"
            sibling.last_observed_at = self._utc(event.observed_at)
            sibling.last_source_event_id = event.source_event_id

    @staticmethod
    def _trigger(record, observed_price: Decimal):
        if record.condition_type == "STOP_LOSS":
            return observed_price <= record.trigger_price, record.highest_price, record.trigger_price
        if record.condition_type == "TAKE_PROFIT":
            return observed_price >= record.trigger_price, record.highest_price, record.trigger_price
        highest = max(record.highest_price or observed_price, observed_price)
        trigger = highest * (Decimal(1) - record.trailing_rate)
        return observed_price <= trigger, highest, trigger

    def _terminal(self, source: str, market_state: MarketState) -> TradingTerminal:
        return TradingTerminal(
            oms=OrderManagementSystem(),
            validator=OrderValidator(
                ExchangeRuleEngine(self._session), market_state=market_state,
                source=MarketDataSource(source),
            ),
            source=MarketDataSource(source),
        )

    def _active_account_source(self, session_id, account_id, at):
        row = self._session.execute(
            select(SimulationAccount, SimulationSession)
            .join(
                SimulationSession,
                SimulationSession.simulation_session_id
                == SimulationAccount.simulation_session_id,
            )
            .where(
                SimulationAccount.account_id == account_id,
                SimulationAccount.simulation_session_id == session_id,
                SimulationSession.status == "ACTIVE",
                SimulationAccount.is_active.is_(True),
            )
        ).one_or_none()
        if row is None:
            raise LookupError("Active simulation account not found in this session.")
        account, sim_session = row
        policy = PolicyManager(self._session).get_policy(
            sim_session.profile_id or "DEFAULT", as_of=self._utc(at).date()
        )
        return account, MarketDataSource(policy.market_data_source).value

    def _require_scope(self, session_id, account_id, *, active_only: bool) -> None:
        statement = (
            select(SimulationAccount.account_id)
            .join(
                SimulationSession,
                SimulationSession.simulation_session_id
                == SimulationAccount.simulation_session_id,
            )
            .where(
                SimulationAccount.account_id == account_id,
                SimulationAccount.simulation_session_id == session_id,
            )
        )
        statement = statement.where(
            SimulationSession.status == "ACTIVE"
            if active_only
            else SimulationSession.status.in_(("ACTIVE", "ARCHIVED"))
        )
        if self._session.scalar(statement) is None:
            raise LookupError("Session or account is unavailable in this scope.")

    def _insert_idempotent(self, records):
        keys = [record.idempotency_key for record in records]
        try:
            with self._transaction():
                existing = list(self._session.scalars(
                    select(ConditionalOrderRecord).where(
                        ConditionalOrderRecord.idempotency_key.in_(keys)
                    )
                ))
                if existing:
                    by_key = {item.idempotency_key: item for item in existing}
                    if len(by_key) != len(records) or any(
                        not self._same_intent(by_key.get(row.idempotency_key), row)
                        for row in records
                    ):
                        raise ValueError("Conditional-order idempotency key conflicts with a different request.")
                    return tuple(by_key[row.idempotency_key] for row in records)
                self._session.add_all(records)
                self._session.flush()
                return records
        except IntegrityError:
            existing = list(self._session.scalars(
                select(ConditionalOrderRecord).where(
                    ConditionalOrderRecord.idempotency_key.in_(keys)
                )
            ))
            by_key = {item.idempotency_key: item for item in existing}
            if len(by_key) == len(records) and all(
                self._same_intent(by_key.get(row.idempotency_key), row)
                for row in records
            ):
                return tuple(by_key[row.idempotency_key] for row in records)
            raise ValueError("Conditional-order idempotency key conflicts with a different request.")

    @staticmethod
    def _same_intent(existing, requested) -> bool:
        if existing is None:
            return False
        fields = (
            "simulation_session_id", "account_id", "symbol", "condition_type",
            "trigger_price", "trailing_rate", "quantity", "limit_price",
            "market_data_source", "order_type", "time_in_force",
        )
        if any(getattr(existing, key) != getattr(requested, key) for key in fields):
            return False
        if existing.expires_at is None or requested.expires_at is None:
            return existing.expires_at is requested.expires_at
        return ConditionalOrderService._utc(existing.expires_at) == (
            ConditionalOrderService._utc(requested.expires_at)
        )

    @staticmethod
    def _validate_creation(
        condition_type, symbol, quantity, trigger_price, limit_price,
        trailing_rate, order_type, idempotency_key, time_in_force, expires_at,
    ) -> str:
        condition_type = condition_type.upper()
        symbol = symbol.strip().upper()
        if condition_type not in {"STOP_LOSS", "TAKE_PROFIT", "TRAILING_STOP"}:
            raise ValueError("Unsupported condition type.")
        if not symbol or type(quantity) is not int or quantity <= 0:
            raise ValueError("Symbol and positive integer quantity are required.")
        if not idempotency_key.strip() or len(idempotency_key) > 128:
            raise ValueError("Idempotency key must contain 1 to 128 characters.")
        if order_type.upper() != OrderType.LIMIT.value:
            raise ValueError("Current OMS and Exchange validation support LIMIT conditional orders only.")
        time_in_force = time_in_force.upper()
        if time_in_force not in {"GTC", "GTD"}:
            raise ValueError("time_in_force must be GTC or GTD.")
        if time_in_force == "GTD":
            if (
                not isinstance(expires_at, datetime)
                or expires_at.tzinfo is None
                or expires_at.utcoffset() is None
            ):
                raise ValueError("GTD requires an expires_at timestamp with an explicit UTC offset.")
            if expires_at.astimezone(UTC) <= datetime.now(UTC):
                raise ValueError("GTD expires_at must be later than the current UTC time.")
        elif expires_at is not None:
            raise ValueError("GTC must not include expires_at.")
        if not isinstance(limit_price, Decimal) or not limit_price.is_finite() or limit_price <= 0:
            raise ValueError("A positive finite Decimal limit price is required.")
        if limit_price != limit_price.to_integral_value():
            raise ValueError("The current OMS stores limit prices as integer VND.")
        if condition_type == "TRAILING_STOP":
            if trigger_price is not None:
                raise ValueError("Trailing Stop initializes its trigger from the first valid trade event.")
            if (
                trailing_rate is None
                or not isinstance(trailing_rate, Decimal)
                or not trailing_rate.is_finite()
                or not Decimal(0) < trailing_rate < Decimal(1)
            ):
                raise ValueError("Trailing rate must be a finite Decimal strictly between 0 and 1.")
        elif (
            trigger_price is None
            or not isinstance(trigger_price, Decimal)
            or not trigger_price.is_finite()
            or trigger_price <= 0
        ):
            raise ValueError("A positive finite Decimal trigger price is required.")
        return symbol

    def _expire_due(
        self, *, session_id: UUID, account_id: UUID | None = None,
        conditional_id: UUID | None = None, symbol: str | None = None,
    ) -> int:
        """Expire due GTD rows with one scoped UPDATE; O(log N + K) via expiry index."""
        now = datetime.now(UTC)
        statement = (
            update(ConditionalOrderRecord)
            .where(
                ConditionalOrderRecord.simulation_session_id == session_id,
                ConditionalOrderRecord.status == "ACTIVE",
                ConditionalOrderRecord.time_in_force == "GTD",
                ConditionalOrderRecord.expires_at <= now,
            )
            .values(status="EXPIRED", reason="GTD_EXPIRED", updated_at=now)
        )
        if account_id is not None:
            statement = statement.where(ConditionalOrderRecord.account_id == account_id)
        if conditional_id is not None:
            statement = statement.where(
                ConditionalOrderRecord.conditional_id == conditional_id
            )
        if symbol is not None:
            statement = statement.where(ConditionalOrderRecord.symbol == symbol)
        with self._transaction():
            result = self._session.execute(statement)
            return int(result.rowcount or 0)

    @staticmethod
    def _validate_event(event: TradeObservation):
        if not event.valid or event.quarantined:
            raise ValueError("Only valid, non-quarantined trade events can be processed.")
        if not isinstance(event.price, Decimal) or not event.price.is_finite() or event.price <= 0:
            raise ValueError("Trade event price must be a positive finite Decimal.")
        if type(event.quantity) is not int or event.quantity <= 0:
            raise ValueError("Trade event quantity must be a positive integer.")
        if not event.source_event_id or len(event.source_event_id) > 128:
            raise ValueError("Trade event ID must contain 1 to 128 characters.")
        if event.observed_at.tzinfo is None or event.observed_at.utcoffset() is None:
            raise ValueError("Trade event timestamp must include a timezone.")
        source = MarketDataSource(event.source.upper()).value
        return source, event.observed_at.astimezone(UTC), event.symbol.strip().upper()

    @staticmethod
    def _newer_event(record, observed_at, event_id) -> bool:
        if record.last_observed_at is None:
            return True
        last_at = ConditionalOrderService._utc(record.last_observed_at)
        return observed_at >= last_at

    @staticmethod
    def _cursor_predicate(observed_at, event_id):
        return or_(
            ConditionalOrderRecord.last_observed_at.is_(None),
            ConditionalOrderRecord.last_observed_at <= observed_at,
        )

    @staticmethod
    def _key(idempotency_key: str, leg: str) -> str:
        digest = hashlib.sha256(f"{idempotency_key}:{leg}".encode()).hexdigest()
        return f"conditional:{digest}"

    @staticmethod
    def _oms_idempotency(conditional_id: UUID, event_id: str) -> str:
        digest = hashlib.sha256(f"{conditional_id}:{event_id}".encode()).hexdigest()
        return f"conditional-oms:{digest}"

    @staticmethod
    def _integer_price(price: Decimal) -> int:
        if not price.is_finite() or price != price.to_integral_value():
            raise ValueError("Conditional LIMIT price must be an integer VND price.")
        return int(price)

    @staticmethod
    def _utc(value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)

    @staticmethod
    def _result(record, managed=None) -> ActivationResult:
        return ActivationResult(
            conditional_id=record.conditional_id,
            status=record.status,
            reason=record.reason,
            oms_order_id=record.oms_order_id,
            source_event_id=record.source_event_id,
            managed_order=managed,
        )

    def _transaction(self):
        return (
            self._session.begin_nested()
            if self._session.in_transaction()
            else self._session.begin()
        )
