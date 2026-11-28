from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import func, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from trading_simulator.config.settings import ConfigError
from trading_simulator.data.database.connection import run_idempotent_transaction
from trading_simulator.data.database.models import (
    CashBalance,
    EventOutbox,
    IdempotencyRecord,
    Order,
    OrderEvent,
    OrderReservation,
    PortfolioPosition,
    ScopedMarketSnapshotState,
    SimulationAccount,
    SimulationOwner,
    SimulationSession,
)
from trading_simulator.finance.policies.policy_manager import PolicyManager
from trading_simulator.services.ledger_posting_service import LedgerPostingService


@dataclass(frozen=True, slots=True)
class SimulationSessionView:
    simulation_session_id: UUID
    owner_id: UUID
    status: str
    account_ids: tuple[UUID, ...]
    initial_cash_vnd: int | None
    profile_id: str | None
    policy_version: str | None
    created_at: datetime
    archived_at: datetime | None


class SimulationSessionService:
    """Create isolated, resettable simulation accounts with an atomic session boundary."""

    def __init__(
        self,
        session: Session,
        *,
        clock=lambda: datetime.now(UTC),
    ) -> None:
        self._session = session
        self._clock = clock
        self._policies = PolicyManager(session)
        self._posting = LedgerPostingService(session, policy_manager=self._policies, clock=clock)

    def reset(
        self,
        owner_id: UUID,
        *,
        idempotency_key: str,
        profile_id: str = "DEFAULT",
    ) -> SimulationSessionView:
        if self._session.in_transaction():
            raise ConfigError("Session reset requires a clean database session.")
        if not idempotency_key.strip() or len(idempotency_key) > 128:
            raise ValueError("Idempotency key must contain 1 to 128 characters.")
        if idempotency_key.startswith("legacy:"):
            raise ValueError("The legacy idempotency-key prefix is reserved.")

        timestamp = self._clock()
        if timestamp.tzinfo is None or timestamp.utcoffset() is None:
            raise ValueError("Session reset time must include a timezone.")

        return run_idempotent_transaction(
            self._session,
            lambda _: self._reset_in_transaction(
                owner_id,
                idempotency_key=idempotency_key,
                profile_id=profile_id,
                timestamp=timestamp,
            ),
        )

    def _reset_in_transaction(
        self,
        owner_id: UUID,
        *,
        idempotency_key: str,
        profile_id: str,
        timestamp: datetime,
    ) -> SimulationSessionView:
        self._lock_owner(owner_id)
        replay = self._session.scalar(
            select(SimulationSession).where(
                SimulationSession.owner_id == owner_id,
                SimulationSession.idempotency_key == idempotency_key,
            )
        )
        if replay is not None:
            if replay.profile_id != profile_id:
                raise ConfigError("SESSION_RESET_KEY_CONFLICT")
            return self._view(replay)
        policy = self._policies.get_policy(
            profile_id, as_of=timestamp.astimezone(UTC).date(),
        )
        if profile_id in {"SSI", "SQLITE_HISTORICAL"} and (
            policy.market_data_source != profile_id or policy.initial_cash_vnd != 1_000_000_000
        ):
            raise ConfigError("DEMO_CASH_POLICY_UNAVAILABLE")
        active = self._session.scalar(
            select(SimulationSession)
            .where(
                SimulationSession.owner_id == owner_id,
                SimulationSession.status == "ACTIVE",
            )
            .with_for_update()
        )
        if active is not None:
            previous_start = active.created_at
            if previous_start.utcoffset() is None:
                previous_start = previous_start.replace(tzinfo=UTC)
            previous_policy = self._policies.get_policy(active.profile_id or "DEFAULT", as_of=previous_start.date())
            archive_at = timestamp
            if previous_policy.market_data_source == "SQLITE_HISTORICAL":
                checkpoint = self._session.get(IdempotencyRecord, f"demo-clock:{active.simulation_session_id}")
                raw_time = (checkpoint.response_payload or {}).get("simulated_at") if checkpoint else None
                last_event = self._session.scalar(select(func.max(OrderEvent.occurred_at)).join(
                    Order, Order.order_id == OrderEvent.order_id,
                ).join(SimulationAccount, SimulationAccount.account_id == Order.account_id).where(
                    SimulationAccount.simulation_session_id == active.simulation_session_id,
                ))
                archive_at = max(
                    previous_start,
                    datetime.fromisoformat(raw_time) if raw_time else previous_start,
                    last_event.replace(tzinfo=last_event.tzinfo or UTC) if last_event else previous_start,
                )
            elif policy.market_data_source == "SQLITE_HISTORICAL":
                archive_at = datetime.now(UTC)
            archive_at = max(previous_start, archive_at)
            self._archive_open_orders(active.simulation_session_id, archive_at)
            active.status = "ARCHIVED"
            active.archived_at = archive_at
            self._session.flush()
        current = SimulationSession(
            simulation_session_id=uuid4(),
            owner_id=owner_id,
            status="ACTIVE",
            idempotency_key=idempotency_key,
            initial_cash_vnd=policy.initial_cash_vnd,
            profile_id=policy.profile_id,
            policy_version=policy.policy_version,
            created_at=timestamp,
        )
        self._session.add(current)
        self._session.flush()
        account_id = self._posting.open_account_in_transaction(
            owner_id,
            simulation_session_id=current.simulation_session_id,
            account_type="CASH",
            profile_id=profile_id,
            opened_at=timestamp,
        )
        return self._view(current, account_ids=(account_id,))

    def close_orders(self, session_id: UUID, *, at: datetime) -> int:
        """End of the historical trading day: every order still open (LO left after ATC included) expires and its
        reserved cash/securities are released (status EXPIRED, reason END_OF_DAY)."""
        def close(_: Session) -> int:
            self._record_clock(session_id, at)
            return self._archive_open_orders(session_id, at, end_of_day=True)
        return run_idempotent_transaction(self._session, close)

    def save_historical_clock(self, session_id: UUID, at: datetime) -> None:
        run_idempotent_transaction(self._session, lambda _: self._record_clock(session_id, at))

    def historical_checkpoint(self, session_id: UUID) -> datetime | None:
        """Restore the greatest durable simulated timestamp, including after a crash."""
        record = self._session.get(IdempotencyRecord, f"demo-clock:{session_id}")
        saved = (record.response_payload or {}).get("simulated_at") if record is not None else None
        depth_at = self._session.scalar(
            select(func.max(ScopedMarketSnapshotState.updated_at)).where(
                ScopedMarketSnapshotState.source == "SQLITE_HISTORICAL",
                ScopedMarketSnapshotState.simulation_session_id == session_id,
            )
        )
        order_at = self._session.scalar(
            select(func.max(OrderEvent.occurred_at))
            .join(Order, Order.order_id == OrderEvent.order_id)
            .join(SimulationAccount, SimulationAccount.account_id == Order.account_id)
            .where(SimulationAccount.simulation_session_id == session_id)
        )
        times = [at.replace(tzinfo=at.tzinfo or UTC) for at in (depth_at, order_at) if at is not None]
        if saved is not None:
            times.append(datetime.fromisoformat(saved))
        return max(times, default=None)

    def _record_clock(self, session_id: UUID, at: datetime) -> None:
        key = f"demo-clock:{session_id}"
        record = self._session.get(IdempotencyRecord, key)
        payload = {"simulated_at": at.astimezone(UTC).isoformat()}
        if record is None:
            self._session.add(IdempotencyRecord(
                idempotency_key=key, operation="HISTORICAL_CLOCK", resource_id=session_id,
                response_payload=payload, created_at=at,
            ))
        elif payload["simulated_at"] > (record.response_payload or {}).get("simulated_at", ""):
            record.response_payload = payload

    def active_for_source(self, source: str, *, owner_id: UUID | None = None) -> SimulationSessionView | None:
        scope = select(SimulationSession).where(
            SimulationSession.status == "ACTIVE",
            self._policies.source_session_filter(self._clock().astimezone(UTC).date(), source),
        )
        if owner_id is not None:
            scope = scope.where(SimulationSession.owner_id == owner_id)
        sessions = list(self._session.scalars(scope.limit(2)))
        if len(sessions) > 1:
            raise ConfigError("ACTIVE_SESSION_OWNER_CONTEXT_REQUIRED")
        return self._view(sessions[0]) if sessions else None

    def _archive_open_orders(self, simulation_session_id: UUID, archived_at: datetime, *, end_of_day: bool = False) -> int:
        """Cancel and release open-order holds in bounded pages; O(N) rows, O(B) memory."""
        cursor: UUID | None = None
        cancelled = 0
        open_statuses = ("PENDING", "PARTIALLY_FILLED")
        orphaned_reservation = self._session.scalar(
            select(OrderReservation.order_id)
            .join(Order, Order.order_id == OrderReservation.order_id)
            .join(SimulationAccount, SimulationAccount.account_id == Order.account_id)
            .where(
                SimulationAccount.simulation_session_id == simulation_session_id,
                OrderReservation.status == "ACTIVE",
                Order.status.not_in(open_statuses),
            )
            .limit(1)
        )
        if orphaned_reservation is not None:
            raise ConfigError(
                f"Terminal order {orphaned_reservation} has an active reservation; archive rolled back."
            )
        while True:
            rows = self._session.execute(
                select(Order, OrderReservation)
                .join(SimulationAccount, SimulationAccount.account_id == Order.account_id)
                .outerjoin(OrderReservation, OrderReservation.order_id == Order.order_id)
                .where(
                    SimulationAccount.simulation_session_id == simulation_session_id,
                    Order.status.in_(open_statuses),
                    *([Order.order_id > cursor] if cursor is not None else []),
                )
                .order_by(Order.order_id)
                .limit(512)
            ).all()
            if not rows:
                break
            cursor = rows[-1][0].order_id
            cash_by_account: dict[UUID, tuple[int, int]] = {}
            securities_by_position: dict[tuple[UUID, str], int] = {}
            for order, reservation in rows:
                outstanding = order.quantity - order.executed_quantity
                if (
                    reservation is None
                    or reservation.status != "ACTIVE"
                    or reservation.account_id != order.account_id
                    or reservation.side != order.side
                    or order.side not in {"BUY", "SELL"}
                    or reservation.remaining_quantity != outstanding
                    or (
                        reservation.side == "SELL"
                        and reservation.reserved_securities_quantity != outstanding
                    )
                    or (
                        reservation.side == "BUY"
                        and (
                            reservation.reserved_securities_quantity != 0
                            or reservation.reserve_price_vnd is None
                            or reservation.reserved_cash_vnd + reservation.reserved_margin_vnd
                            != reservation.reserve_price_vnd * outstanding
                            + reservation.fee_reserved_vnd
                        )
                    )
                    or (
                        reservation.side == "SELL"
                        and (
                            reservation.reserved_cash_vnd != 0
                            or reservation.reserved_margin_vnd != 0
                        )
                    )
                ):
                    raise ConfigError(
                        f"Open order {order.order_id} has an inconsistent active reservation; archive rolled back."
                    )
                cash, margin = cash_by_account.get(order.account_id, (0, 0))
                cash_by_account[order.account_id] = (
                    cash + reservation.reserved_cash_vnd,
                    margin + reservation.reserved_margin_vnd,
                )
                position_key = (order.account_id, order.symbol)
                securities_by_position[position_key] = (
                    securities_by_position.get(position_key, 0)
                    + reservation.reserved_securities_quantity
                )
                reservation.remaining_quantity = 0
                reservation.reserved_cash_vnd = 0
                reservation.reserved_margin_vnd = 0
                reservation.reserved_securities_quantity = 0
                reservation.fee_reserved_vnd = 0
                reservation.status = "RELEASED"
                cancelled_quantity = order.quantity - order.executed_quantity
                order.status = "EXPIRED" if end_of_day else "CANCELED"
                self._session.add(
                    OrderEvent(
                        order_id=order.order_id,
                        idempotency_key=(
                            f"{'end-of-day' if end_of_day else 'session-archive'}:{simulation_session_id}:{order.order_id}"
                        ),
                        event_type="EXPIRED" if end_of_day else "CANCELED",
                        occurred_at=archived_at,
                        payload={
                            "reason": "END_OF_DAY" if end_of_day else "SESSION_ARCHIVED",
                            "cancelled_quantity": cancelled_quantity,
                        },
                    )
                )
                cancelled += 1

            self._session.execute(update(EventOutbox).where(
                EventOutbox.aggregate_type == "ORDER",
                EventOutbox.aggregate_id.in_([order.order_id for order, _ in rows]),
                EventOutbox.event_type.like("MATCHING_PENDING:%"),
                EventOutbox.published_at.is_(None),
            ).values(published_at=archived_at))

            for account_id, (cash, margin) in cash_by_account.items():
                updated = self._session.execute(
                    update(CashBalance)
                    .where(
                        CashBalance.account_id == account_id,
                        CashBalance.order_reserved_vnd >= cash,
                        CashBalance.order_reserved_margin_vnd >= margin,
                    )
                    .values(
                        order_reserved_vnd=CashBalance.order_reserved_vnd - cash,
                        order_reserved_margin_vnd=(
                            CashBalance.order_reserved_margin_vnd - margin
                        ),
                    )
                )
                if updated.rowcount != 1:
                    raise ConfigError(
                        f"Order cash reservation projection is inconsistent for account {account_id}."
                    )
            for (account_id, symbol), quantity in securities_by_position.items():
                if quantity == 0:
                    continue
                updated = self._session.execute(
                    update(PortfolioPosition)
                    .where(
                        PortfolioPosition.account_id == account_id,
                        PortfolioPosition.symbol == symbol,
                        PortfolioPosition.reserved_quantity >= quantity,
                    )
                    .values(
                        reserved_quantity=PortfolioPosition.reserved_quantity - quantity
                    )
                )
                if updated.rowcount != 1:
                    raise ConfigError(
                        f"Order securities reservation projection is inconsistent for {account_id}/{symbol}."
                    )
        return cancelled

    def current(self, owner_id: UUID) -> SimulationSessionView | None:
        current = self._session.scalar(
            select(SimulationSession).where(
                SimulationSession.owner_id == owner_id,
                SimulationSession.status == "ACTIVE",
            )
        )
        return self._view(current) if current is not None else None

    def single_active(self) -> SimulationSessionView | None:
        """Resolve an active session only when the local database has one unambiguous owner.

        The bounded lookup is read-only. If more than one owner has an ACTIVE session,
        callers must provide owner_id rather than guessing which account to display.
        """
        active = list(
            self._session.scalars(
                select(SimulationSession)
                .where(SimulationSession.status == "ACTIVE")
                .order_by(SimulationSession.created_at, SimulationSession.simulation_session_id)
                .limit(2)
            )
        )
        if len(active) > 1:
            raise ConfigError("ACTIVE_SESSION_OWNER_CONTEXT_REQUIRED")
        return self._view(active[0]) if active else None

    def active_ssi_cash(self) -> SimulationSessionView | None:
        """Select one ACTIVE SSI session and its CASH accounts without guessing an owner."""
        today = self._clock().astimezone(UTC).date()
        active = list(self._session.scalars(
            select(SimulationSession).where(
                SimulationSession.status == "ACTIVE",
                self._policies.ssi_session_filter(today),
            ).limit(2)
        ))
        if len(active) > 1:
            raise ConfigError("ACTIVE_SESSION_OWNER_CONTEXT_REQUIRED")
        if not active:
            return None
        current = active[0]
        policy = self._policies.get_policy(current.profile_id or "DEFAULT", as_of=today)
        if policy.market_data_source != "SSI":
            raise ConfigError("SIMULATION_POLICY_UNAVAILABLE")
        accounts = tuple(self._session.scalars(
            select(SimulationAccount.account_id)
            .join(CashBalance, CashBalance.account_id == SimulationAccount.account_id)
            .where(
                SimulationAccount.simulation_session_id == current.simulation_session_id,
                SimulationAccount.account_type == "CASH",
                SimulationAccount.is_active.is_(True),
            )
            .order_by(SimulationAccount.created_at, SimulationAccount.account_id)
        ))
        if not accounts:
            raise ConfigError("ACTIVE_SSI_CASH_ACCOUNT_UNAVAILABLE")
        return self._view(current, account_ids=accounts)

    def ensure_ssi_cash(self) -> bool:
        """Open the initial SSI CASH account once. Never archive an existing session."""
        timestamp = self._clock().astimezone(UTC)

        def ensure(_: Session) -> bool:
            if self.active_ssi_cash() is not None:
                return False
            policy = self._policies.get_policy("SSI", as_of=timestamp.date())
            if policy.market_data_source != "SSI" or policy.initial_cash_vnd != 1_000_000_000:
                raise ConfigError("SSI_STARTUP_POLICY_UNAVAILABLE")
            # A new owner keeps any existing FAKE account and its history intact.
            self._reset_in_transaction(
                uuid4(),
                idempotency_key="startup:ssi-cash:v1",
                profile_id=policy.profile_id,
                timestamp=timestamp,
            )
            return True

        return run_idempotent_transaction(self._session, ensure)

    def history(self, owner_id: UUID, *, limit: int = 100) -> list[SimulationSessionView]:
        sessions = self._session.scalars(
            select(SimulationSession)
            .where(SimulationSession.owner_id == owner_id)
            .order_by(SimulationSession.created_at.desc(), SimulationSession.simulation_session_id)
            .limit(limit)
        )
        return [self._view(item) for item in sessions]

    def _lock_owner(self, owner_id: UUID) -> None:
        values = {"owner_id": owner_id}
        statement = sqlite_insert(SimulationOwner).values(**values)
        self._session.execute(
            statement.on_conflict_do_nothing(index_elements=[SimulationOwner.owner_id])
        )
        owner = self._session.scalar(
            select(SimulationOwner)
            .where(SimulationOwner.owner_id == owner_id)
            .with_for_update()
        )
        if owner is None:
            raise ConfigError("Could not acquire the simulation-owner lock.")

    def _view(
        self,
        session: SimulationSession,
        *,
        account_ids: tuple[UUID, ...] | None = None,
    ) -> SimulationSessionView:
        resolved_account_ids = account_ids
        if resolved_account_ids is None:
            resolved_account_ids = tuple(
                self._session.scalars(
                    select(SimulationAccount.account_id)
                    .where(
                        SimulationAccount.simulation_session_id
                        == session.simulation_session_id
                    )
                    .order_by(SimulationAccount.created_at, SimulationAccount.account_id)
                )
            )
        return SimulationSessionView(
            simulation_session_id=session.simulation_session_id,
            owner_id=session.owner_id,
            status=session.status,
            account_ids=resolved_account_ids,
            initial_cash_vnd=session.initial_cash_vnd,
            profile_id=session.profile_id,
            policy_version=session.policy_version,
            created_at=session.created_at,
            archived_at=session.archived_at,
        )
