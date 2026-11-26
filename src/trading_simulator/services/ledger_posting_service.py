from collections.abc import Sequence
from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5
from zoneinfo import ZoneInfo

from sqlalchemy import String, cast, func, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from trading_simulator.config.constants import OrderType
from trading_simulator.config.settings import ConfigError
from trading_simulator.core.finance.cash_reservation import CashReservationService
from trading_simulator.core.portfolio.portfolio_valuation import PortfolioValuator
from trading_simulator.core.risk.margin_manager import MarginAssessment, MarginManager
from trading_simulator.core.risk.risk_monitor import RiskMonitor
from trading_simulator.data.database.models import (
    CashAdvance,
    CashAdvanceAudit,
    CashBalance,
    CashLedgerEntry,
    ExecutionAccounting,
    ExecutionEpisodeLink,
    LedgerJournal,
    LedgerPosting,
    LedgerReversalAudit,
    Order,
    PortfolioPosition,
    PositionEpisode,
    RiskAssessment,
    SecuritiesLedgerEntry,
    SettlementAudit,
    SettlementObligation,
    SimulationAccount,
    SimulationOwner,
    SimulationSession,
    SystemConfig,
)
from trading_simulator.data.database.connection import (
    retry_idempotent_transaction_body,
    run_idempotent_transaction,
)
from trading_simulator.data.database.models import (
    Execution as ExecutionRecord,
)
from trading_simulator.finance.calculations.average_cost import (
    average_cost_after_purchase,
    cost_basis_vnd,
)
from trading_simulator.finance.calculations.profit_loss import realized_profit_loss_vnd
from trading_simulator.finance.ledger.cash_ledger import CashLedger
from trading_simulator.finance.ledger.ledger_entries import (
    CashEntryCommand,
    SecuritiesEntryCommand,
)
from trading_simulator.finance.ledger.securities_ledger import SecuritiesLedger
from trading_simulator.finance.policies.policy_manager import PolicyManager, SimulationPolicy
from trading_simulator.finance.policies.trading_calendar import SettlementCalendarManager
from trading_simulator.models.execution import Execution


class LedgerPostingService:
    """Post execution and settlement journals atomically with append-only ledgers."""

    def __init__(
        self,
        session: Session,
        *,
        policy_manager: PolicyManager | None = None,
        clock=lambda: datetime.now(UTC),
    ) -> None:
        self._session = session
        self._policies = policy_manager or PolicyManager(session)
        self._clock = clock
        self._cash_ledger = CashLedger(session)
        self._securities_ledger = SecuritiesLedger(session)

    def bind(self, execution_recorder) -> None:
        """Register this service as the recorder's same-transaction posting stage."""
        execution_recorder.set_ledger_stager(self.stage_execution)

    def open_account(
        self,
        owner_id: UUID,
        *,
        simulation_session_id: UUID,
        account_type: str = "CASH",
        profile_id: str = "DEFAULT",
        opened_at: datetime | None = None,
    ) -> UUID:
        if self._session.in_transaction():
            raise ConfigError("Account opening requires a clean database session.")
        with self._session.begin():
            return self.open_account_in_transaction(
                owner_id,
                simulation_session_id=simulation_session_id,
                account_type=account_type,
                profile_id=profile_id,
                opened_at=opened_at,
            )

    def open_account_in_transaction(
        self,
        owner_id: UUID,
        *,
        simulation_session_id: UUID,
        account_type: str = "CASH",
        profile_id: str = "DEFAULT",
        opened_at: datetime | None = None,
    ) -> UUID:
        if not self._session.in_transaction():
            raise ConfigError("Account opening requires an active database transaction.")
        normalized_type = account_type.upper()
        if normalized_type not in {"CASH", "MARGIN"}:
            raise ValueError("Account type must be CASH or MARGIN.")
        timestamp = opened_at or self._clock()
        if timestamp.tzinfo is None or timestamp.utcoffset() is None:
            raise ValueError("Account opening time must include a timezone.")
        owner = self._session.scalar(
            select(SimulationOwner)
            .where(SimulationOwner.owner_id == owner_id)
            .with_for_update()
        )
        simulation_session = self._session.scalar(
            select(SimulationSession)
            .where(
                SimulationSession.simulation_session_id == simulation_session_id,
                SimulationSession.owner_id == owner_id,
            )
            .with_for_update()
        )
        if (
            owner is None
            or simulation_session is None
            or simulation_session.status != "ACTIVE"
        ):
            raise ConfigError("New accounts must belong to the owner's active simulation session.")

        account_id = uuid4()
        policy = self._policies.get_policy(profile_id, as_of=timestamp.date())
        self._session.add(
            SimulationAccount(
                account_id=account_id,
                owner_id=owner_id,
                simulation_session_id=simulation_session_id,
                account_type=normalized_type,
            )
        )
        self._session.flush()
        self._session.add(
            CashBalance(
                account_id=account_id,
                balance_vnd=policy.initial_cash_vnd,
                reserved_vnd=0,
                margin_debt_vnd=0,
                reserved_margin_vnd=0,
            )
        )
        self._cash_ledger.append(
            CashEntryCommand(
                account_id=account_id,
                amount_vnd=policy.initial_cash_vnd,
                entry_type="INITIAL_CAPITAL",
                idempotency_key=f"initial-capital:{account_id}:{policy.policy_version}",
            )
        )
        self._append_journal(
            account_id=account_id,
            reference_type="ACCOUNT_OPENING",
            reference_id=account_id,
            idempotency_key=f"account-opening:{account_id}:{policy.policy_version}",
            profile_id=policy.profile_id,
            policy_version=policy.policy_version,
            lines=(
                ("CASH", policy.initial_cash_vnd, 0),
                ("PAID_IN_CAPITAL", 0, policy.initial_cash_vnd),
            ),
        )
        return account_id

    def stage_execution(
        self, session: Session, execution: Execution, *, source: str | None = None
    ) -> None:
        """Stage a fill's fees, obligations, positions, and journal in the caller's transaction."""
        if session is not self._session or not session.in_transaction():
            raise ConfigError("Execution posting must share the recorder's database transaction.")
        if execution.executed_at.tzinfo is None or execution.executed_at.utcoffset() is None:
            raise ConfigError("Execution timestamp must include a timezone.")
        existing = session.scalar(
            select(SettlementObligation).where(
                SettlementObligation.execution_id == execution.execution_id
            )
        )
        if existing is not None:
            journal = session.scalar(
                select(LedgerJournal).where(
                    LedgerJournal.idempotency_key == f"execution:{execution.execution_id}"
                )
            )
            accounting = session.get(ExecutionAccounting, execution.execution_id)
            if journal is None or accounting is None or existing.account_id != execution.account_id:
                raise ConfigError("Execution posting exists in an inconsistent state.")
            return

        persisted_execution = session.get(ExecutionRecord, execution.execution_id)
        if persisted_execution is None:
            raise ConfigError("Execution must be persisted before ledger posting.")
        order = session.scalar(
            select(Order)
            .where(Order.order_id == execution.order_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        account = session.scalar(
            select(SimulationAccount)
            .where(SimulationAccount.account_id == execution.account_id)
            .with_for_update()
        )
        balance = self._locked_balance(execution.account_id)
        if order is None or account is None:
            raise ConfigError("Execution is missing its persisted order or account.")
        simulation_session = session.get(
            SimulationSession,
            account.simulation_session_id,
        )
        if simulation_session is None or simulation_session.status != "ACTIVE":
            raise ConfigError("Cannot post executions for an archived simulation session.")
        if order.account_id != execution.account_id or order.symbol != execution.symbol.upper():
            raise ConfigError("Execution does not match its persisted order and account.")

        trade_time = execution.executed_at.astimezone(UTC)
        trade_date = trade_time.astimezone(ZoneInfo("Asia/Ho_Chi_Minh")).date()
        policy = self._policies.get_policy(
            simulation_session.profile_id or "DEFAULT",
            as_of=trade_date,
        )
        if source is not None and policy.market_data_source.upper() != source.upper():
            raise ConfigError(
                "Execution market-data source does not match the account's effective policy."
            )
        persisted_execution.profile_id = policy.profile_id
        persisted_execution.policy_version = policy.policy_version

        gross = execution.price * execution.quantity
        side = order.side.upper()
        realized_pnl = 0
        economic_quantity_before = 0
        if side == "BUY":
            reservation_service = CashReservationService(session)
            order_reservation = reservation_service.begin_buy_execution(
                order.order_id,
                execution_quantity=execution.quantity,
            )
            fee = policy.fee_vnd(
                gross,
                policy.buy_fee_rate,
                minimum_fee_vnd=policy.minimum_fee_vnd,
            )
            tax = 0
            cash_funded, margin_funded = self._reserve_purchase_funding(
                account=account,
                balance=balance,
                symbol=execution.symbol.upper(),
                total_due=gross + fee,
                policy=policy,
            )
            reservation_service.finish_buy_execution(
                order_reservation,
                account_id=execution.account_id,
                symbol=execution.symbol.upper(),
                order_type=OrderType(order.order_type),
                remaining_quantity=order.quantity - order.executed_quantity,
                actual_fee_vnd=fee,
                policy=policy,
            )
            position = self._get_or_create_position(
                execution.account_id, execution.symbol.upper()
            )
            economic_quantity_before = position.quantity + position.pending_quantity
            position.average_cost = average_cost_after_purchase(
                current_quantity=economic_quantity_before,
                current_average_cost=Decimal(position.average_cost),
                purchase_quantity=execution.quantity,
                purchase_value_vnd=gross + fee,
                rounding_mode=policy.rounding_mode,
                precision=34,
            )
            position.pending_quantity += execution.quantity
            self._securities_ledger.append(
                SecuritiesEntryCommand(
                    account_id=execution.account_id,
                    symbol=execution.symbol,
                    quantity=execution.quantity,
                    entry_type="BUY_PENDING",
                    idempotency_key=f"execution:{execution.execution_id}:securities",
                    reference_id=execution.execution_id,
                )
            )
            lines = [("SECURITIES_PENDING", gross, 0)]
            self._line(lines, "TRADING_FEE_EXPENSE", fee, 0)
            lines.append(("TRADE_PAYABLE", 0, gross + fee))
            net = gross + fee
        elif side == "SELL":
            fee = policy.fee_vnd(
                gross,
                policy.sell_fee_rate,
                minimum_fee_vnd=policy.minimum_fee_vnd,
            )
            tax = policy.fee_vnd(gross, policy.transfer_tax_rate)
            position = self._locked_position(execution.account_id, execution.symbol.upper())
            if position is None:
                raise ConfigError("Sell execution has no portfolio position.")
            CashReservationService(session).consume_sell_execution(
                order.order_id,
                account_id=execution.account_id,
                symbol=execution.symbol.upper(),
                quantity=execution.quantity,
                remaining_quantity=order.quantity - order.executed_quantity,
                actual_fee_vnd=fee,
                policy=policy,
            )
            remaining_quantity = position.quantity - execution.quantity
            economic_quantity_before = position.quantity + position.pending_quantity
            if (
                execution.quantity > position.quantity
                or position.reserved_quantity > remaining_quantity
            ):
                raise ConfigError(
                    "SELL execution exceeds settled, unreserved securities quantity."
                )
            cost_basis = cost_basis_vnd(
                execution.quantity,
                Decimal(position.average_cost),
                rounding_mode=policy.rounding_mode,
            )
            position.quantity -= execution.quantity
            position.pending_delivery_quantity += execution.quantity
            if position.quantity + position.pending_quantity == 0:
                position.average_cost = Decimal(0)
            self._securities_ledger.append(
                SecuritiesEntryCommand(
                    account_id=execution.account_id,
                    symbol=execution.symbol,
                    quantity=-execution.quantity,
                    entry_type="SELL_TRADE",
                    idempotency_key=f"execution:{execution.execution_id}:securities",
                    reference_id=execution.execution_id,
                )
            )
            net = gross - fee - tax
            if net < 0:
                raise ConfigError("Execution fees and tax exceed sale proceeds.")
            lines = [("TRADE_RECEIVABLE", gross, 0)]
            self._line(lines, "SECURITIES_AVAILABLE", 0, cost_basis)
            self._line(lines, "TRADING_FEE_EXPENSE", fee, 0)
            self._line(lines, "TRADING_FEE_PAYABLE", 0, fee)
            self._line(lines, "TRANSFER_TAX_EXPENSE", tax, 0)
            self._line(lines, "TRANSFER_TAX_PAYABLE", 0, tax)
            realized_pnl = realized_profit_loss_vnd(
                gross_value_vnd=gross,
                fee_vnd=fee,
                tax_vnd=tax,
                cost_basis_vnd=cost_basis,
            )
            realized_before_fees = gross - cost_basis
            if realized_before_fees > 0:
                lines.append(("REALIZED_GAIN", 0, realized_before_fees))
            elif realized_before_fees < 0:
                lines.append(("REALIZED_LOSS", -realized_before_fees, 0))
            cash_funded = 0
            margin_funded = 0
        else:
            raise ConfigError(f"Unsupported persisted order side {order.side!r}.")

        journal_id = self._append_journal(
            account_id=execution.account_id,
            reference_type="EXECUTION",
            reference_id=execution.execution_id,
            idempotency_key=f"execution:{execution.execution_id}",
            profile_id=policy.profile_id,
            policy_version=policy.policy_version,
            lines=tuple(lines),
        )
        cash_due_date = policy.settlement_date(
            trade_date, policy.cash_settlement_business_days
        )
        if side == "BUY":
            securities_due_date = policy.settlement_date(
                trade_date, policy.securities_settlement_business_days
            )
            due_date = (
                max(cash_due_date, securities_due_date)
                if cash_due_date is not None and securities_due_date is not None
                else None
            )
        else:
            due_date = cash_due_date
        obligation = SettlementObligation(
            execution_id=execution.execution_id,
            account_id=execution.account_id,
            symbol=execution.symbol.upper(),
            side=side,
            quantity=execution.quantity,
            gross_value_vnd=gross,
            fee_vnd=fee,
            tax_vnd=tax,
            net_value_vnd=net,
            realized_pnl_vnd=realized_pnl,
            cost_basis_recorded_at_execution=(side == "BUY"),
            cash_funded_vnd=cash_funded,
            margin_funded_vnd=margin_funded,
            trade_date=trade_date,
            due_date=due_date,
            calendar_version=policy.settlement_calendar_version,
            status="PENDING" if due_date is not None else "NEEDS_CALENDAR",
            idempotency_key=f"settlement:{execution.execution_id}",
            profile_id=policy.profile_id,
            policy_version=policy.policy_version,
        )
        session.add(obligation)
        session.flush()
        economic_quantity_after = position.quantity + position.pending_quantity
        remaining_cost_vnd = cost_basis_vnd(
            economic_quantity_after,
            Decimal(position.average_cost),
            rounding_mode=policy.rounding_mode,
        )
        session.add(
            ExecutionAccounting(
                execution_id=execution.execution_id,
                simulation_session_id=account.simulation_session_id,
                account_id=execution.account_id,
                source=policy.market_data_source.upper(),
                symbol=execution.symbol.upper(),
                side=side,
                quantity=execution.quantity,
                gross_value_vnd=gross,
                buy_fee_vnd=fee if side == "BUY" else 0,
                sell_fee_vnd=fee if side == "SELL" else 0,
                sell_tax_vnd=tax,
                cogs_vnd=cost_basis if side == "SELL" else 0,
                realized_pnl_vnd=realized_pnl,
                remaining_cost_vnd=remaining_cost_vnd,
                economic_quantity_after=economic_quantity_after,
                journal_id=journal_id,
                executed_at=trade_time,
            )
        )
        episode = session.scalar(
            select(PositionEpisode)
            .where(
                PositionEpisode.simulation_session_id == account.simulation_session_id,
                PositionEpisode.account_id == execution.account_id,
                PositionEpisode.source == policy.market_data_source.upper(),
                PositionEpisode.symbol == execution.symbol.upper(),
                PositionEpisode.status == "OPEN",
            )
            .with_for_update()
        )
        if episode is None:
            episode = PositionEpisode(
                simulation_session_id=account.simulation_session_id,
                account_id=execution.account_id,
                source=policy.market_data_source.upper(),
                symbol=execution.symbol.upper(),
                status="OPEN" if economic_quantity_after > 0 else "CLOSED",
                history_complete=(economic_quantity_before == 0),
                opened_at=trade_time,
                closed_at=trade_time if economic_quantity_after == 0 else None,
                opening_execution_id=execution.execution_id,
                closing_execution_id=execution.execution_id if economic_quantity_after == 0 else None,
                economic_quantity=economic_quantity_after,
                realized_pnl_vnd=realized_pnl,
            )
            session.add(episode)
            session.flush()
        else:
            episode.economic_quantity = economic_quantity_after
            episode.realized_pnl_vnd += realized_pnl
            if economic_quantity_after == 0:
                episode.status = "CLOSED"
                episode.closed_at = trade_time
                episode.closing_execution_id = execution.execution_id
                episode.outcome = (
                    "WIN" if episode.realized_pnl_vnd > 0
                    else "LOSS" if episode.realized_pnl_vnd < 0
                    else "BREAKEVEN"
                )
        session.add(ExecutionEpisodeLink(
            execution_id=execution.execution_id,
            episode_id=episode.episode_id,
        ))
        event_type = "SCHEDULED" if due_date is not None else "NEEDS_CALENDAR"
        session.add(
            SettlementAudit(
                settlement_id=obligation.settlement_id,
                event_type=event_type,
                attempt_number=0,
                reason=None
                if due_date is not None
                else (
                    "No verified VSDC settlement-calendar coverage is available "
                    "for the trade and due dates."
                ),
                calendar_version=policy.settlement_calendar_version,
                idempotency_key=f"settlement:{obligation.settlement_id}:{event_type}",
                occurred_at=self._clock(),
            )
        )
        session.flush()

    def schedule_pending_settlements(self, *, as_of: date, page_size: int = 100) -> int:
        """Schedule one bounded page; per-obligation writes are O(log N) each."""
        if self._session.in_transaction():
            raise ConfigError("Settlement scheduling requires a clean database session.")
        if page_size <= 0:
            raise ValueError("Settlement page size must be positive.")
        candidates = self._session.execute(
                select(
                    SettlementObligation.settlement_id,
                    SettlementObligation.profile_id,
                    SettlementObligation.trade_date,
                    SettlementObligation.side,
                )
                .where(
                    SettlementObligation.status == "NEEDS_CALENDAR",
                    SettlementObligation.trade_date <= as_of,
                )
                .order_by(
                    SettlementObligation.trade_date,
                    SettlementObligation.settlement_id,
                )
                .limit(page_size)
            ).all()
        self._session.commit()
        policies: dict[tuple[str, date], SimulationPolicy] = {}
        for _, profile_id, trade_date, _ in candidates:
            key = (profile_id, trade_date)
            if key not in policies:
                policies[key] = self._policies.get_policy(profile_id, as_of=trade_date)
        self._session.commit()

        scheduled = 0
        for settlement_id, profile_id, trade_date, side in candidates:
            policy = policies[(profile_id, trade_date)]
            cash_due = policy.settlement_date(
                trade_date, policy.cash_settlement_business_days
            )
            securities_due = (
                policy.settlement_date(
                    trade_date, policy.securities_settlement_business_days
                )
                if side == "BUY"
                else cash_due
            )
            if cash_due is None or securities_due is None:
                continue
            due_date = max(cash_due, securities_due)
            def schedule_one() -> bool:
                with self._session.begin():
                    claimed = self._session.execute(
                        update(SettlementObligation)
                        .where(
                            SettlementObligation.settlement_id == settlement_id,
                            SettlementObligation.status == "NEEDS_CALENDAR",
                            SettlementObligation.trade_date <= as_of,
                        )
                        .values(
                            due_date=due_date,
                            status="PENDING",
                            calendar_version=policy.settlement_calendar_version,
                        )
                    )
                    if claimed.rowcount != 1:
                        return False
                    self._session.add(
                        SettlementAudit(
                            settlement_id=settlement_id,
                            event_type="SCHEDULED",
                            attempt_number=0,
                            calendar_version=policy.settlement_calendar_version,
                            idempotency_key=(
                                f"settlement:{settlement_id}:scheduled:"
                                f"{policy.settlement_calendar_version}"
                            ),
                            occurred_at=self._clock(),
                        )
                    )
                    return True

            if retry_idempotent_transaction_body(self._session, schedule_one):
                scheduled += 1
        return scheduled

    def settle_due(self, *, as_of: date, page_size: int = 100) -> int:
        """Settle a bounded candidate page in atomic per-obligation transactions.

        Start with the indexed due-date range and examine C candidate rows to find
        a page of B confirmed obligations. Materialize only B. Policy queries are O(D)
        for D distinct (profile, trade date) pairs in the page.
        """
        if self._session.in_transaction():
            raise ConfigError("Settlement requires a clean database session.")
        if page_size <= 0:
            raise ValueError("Settlement page size must be positive.")
        now = self._clock()
        if now.utcoffset() is None:
            raise ConfigError("Settlement timestamp must include a timezone.")
        local_now = now.astimezone(ZoneInfo("Asia/Ho_Chi_Minh"))
        # Filter before pagination so unconfirmed obligations cannot starve the page.
        close_path = '$.closing_times."' + cast(SettlementObligation.due_date, String) + '"'
        confirmed_time = func.json_extract(SystemConfig.value, close_path)
        confirmed_completion = select(1).select_from(SystemConfig).where(
            SystemConfig.config_key == SettlementCalendarManager.CONFIG_KEY,
            SystemConfig.effective_from <= SettlementObligation.due_date,
            SystemConfig.effective_to.is_(None)
            | (SystemConfig.effective_to >= SettlementObligation.due_date),
            func.length(func.trim(SystemConfig.source_reference)) > 0,
            func.time(confirmed_time).is_not(None),
            (SettlementObligation.due_date < local_now.date())
            | (confirmed_time <= local_now.time().isoformat(timespec="microseconds")),
        ).correlate(SettlementObligation).exists()
        candidates = self._session.execute(
                select(
                    SettlementObligation.settlement_id,
                    SettlementObligation.profile_id,
                    SettlementObligation.trade_date,
                    SettlementObligation.calendar_version,
                    SettlementObligation.due_date,
                )
                .where(
                    SettlementObligation.status == "PENDING",
                    SettlementObligation.due_date <= min(as_of, local_now.date()),
                    confirmed_completion,
                )
                .order_by(
                    SettlementObligation.due_date,
                    SettlementObligation.settlement_id,
                )
                .limit(page_size)
            ).all()
        self._session.commit()

        policies: dict[tuple[str, date], SimulationPolicy | ConfigError] = {}
        for _, profile_id, trade_date, _, _ in candidates:
            key = (profile_id, trade_date)
            if key in policies:
                continue
            try:
                policies[key] = self._policies.get_policy(profile_id, as_of=trade_date)
            except ConfigError as exc:
                policies[key] = exc
        advances_by_settlement: dict[UUID, list[CashAdvance]] = {}
        if candidates:
            settlement_ids = [candidate[0] for candidate in candidates]
            advances = list(
                self._session.scalars(
                    select(CashAdvance)
                    .where(
                        CashAdvance.settlement_id.in_(settlement_ids),
                        CashAdvance.status == "OPEN",
                    )
                    .order_by(CashAdvance.settlement_id, CashAdvance.credited_at)
                )
            )
            for advance in advances:
                advances_by_settlement.setdefault(advance.settlement_id, []).append(advance)
        self._session.commit()

        settled = 0
        for settlement_id, profile_id, trade_date, calendar_version, due_date in candidates:
            policy_or_error = policies[(profile_id, trade_date)]
            if isinstance(policy_or_error, ConfigError):
                self._record_settlement_failure(
                    settlement_id,
                    calendar_version,
                    f"{type(policy_or_error).__name__}: {policy_or_error}",
                )
                continue
            policy = policy_or_error
            if not policy.automatic_settlement:
                continue
            try:
                def settle_one_transaction(_: Session) -> bool:
                    claimed = self._session.execute(
                        update(SettlementObligation)
                        .where(
                            SettlementObligation.settlement_id == settlement_id,
                            SettlementObligation.status == "PENDING",
                            SettlementObligation.due_date == due_date,
                            SettlementObligation.calendar_version == calendar_version,
                            confirmed_completion,
                        )
                        .values(status="PROCESSING")
                    )
                    if claimed.rowcount != 1:
                        return False
                    obligation = self._session.scalar(
                        select(SettlementObligation)
                        .where(SettlementObligation.settlement_id == settlement_id)
                        .execution_options(populate_existing=True)
                    )
                    if obligation is None:
                        raise ConfigError("Claimed settlement obligation disappeared.")
                    obligation.attempt_count += 1
                    attempt_number = obligation.attempt_count
                    self._settle_one(
                        obligation,
                        policy,
                        advances_by_settlement.get(settlement_id, []),
                    )
                    self._validate_settlement_consistency(obligation)
                    self._session.add(
                        SettlementAudit(
                            settlement_id=settlement_id,
                            event_type="SETTLED",
                            attempt_number=attempt_number,
                            calendar_version=calendar_version,
                            idempotency_key=(
                                f"settlement:{settlement_id}:attempt:"
                                f"{attempt_number}:settled"
                            ),
                            occurred_at=self._clock(),
                        )
                    )
                    return True

                if run_idempotent_transaction(
                    self._session, settle_one_transaction
                ):
                    settled += 1
            except (ConfigError, ValueError, SQLAlchemyError) as exc:
                self._session.rollback()
                self._record_settlement_failure(
                    settlement_id,
                    calendar_version,
                    f"{type(exc).__name__}: {exc}",
                )
        return settled

    def _record_settlement_failure(
        self, settlement_id: UUID, calendar_version: str | None, reason: str
    ) -> None:
        """Append one retry audit after the failed obligation transaction rolled back."""
        def record_once() -> None:
            with self._session.begin():
                obligation = self._session.scalar(
                    select(SettlementObligation)
                    .where(
                        SettlementObligation.settlement_id == settlement_id,
                        SettlementObligation.status == "PENDING",
                    )
                    .execution_options(populate_existing=True)
                )
                if obligation is None:
                    return
                obligation.attempt_count += 1
                attempt_number = obligation.attempt_count
                self._session.add(
                    SettlementAudit(
                        settlement_id=settlement_id,
                        event_type="RETRYABLE_FAILURE",
                        attempt_number=attempt_number,
                        reason=reason[:2000],
                        calendar_version=calendar_version,
                        idempotency_key=(
                            f"settlement:{settlement_id}:attempt:{attempt_number}:failed"
                        ),
                        occurred_at=self._clock(),
                    )
                )

        retry_idempotent_transaction_body(self._session, record_once)

    def advance_sale_receivable(
        self,
        settlement_id: UUID,
        amount_vnd: int,
        *,
        idempotency_key: str,
        credited_at: datetime | None = None,
    ) -> UUID:
        """Reject legacy cash advances; sale receivables are unavailable until settlement."""
        raise ConfigError(
            "Sale receivables cannot be advanced before settlement in the simulator."
        )
    def reverse_unsettled_execution(
        self, execution_id: UUID, *, reason: str, evidence_reference: str
    ) -> UUID:
        """Retry the complete projection-aware reversal on recoverable SQLite locks."""
        return retry_idempotent_transaction_body(
            self._session,
            lambda: self._reverse_unsettled_execution_once(
                execution_id,
                reason=reason,
                evidence_reference=evidence_reference,
            ),
        )

    def _reverse_unsettled_execution_once(
        self, execution_id: UUID, *, reason: str, evidence_reference: str
    ) -> UUID:
        """Append a reversal journal and restore projections before T+2 settlement."""
        normalized_reason = reason.strip()
        normalized_evidence = evidence_reference.strip()
        if not normalized_reason:
            raise ValueError("A reversal reason is required.")
        if not normalized_evidence:
            raise ValueError("A reference supporting the identified error is required.")
        if self._session.in_transaction():
            raise ConfigError("Execution reversal requires a clean database session.")
        with self._session.begin():
            obligation = self._session.scalar(
                select(SettlementObligation)
                .where(SettlementObligation.execution_id == execution_id)
                .with_for_update()
            )
            if obligation is None:
                raise KeyError(f"No settlement obligation exists for execution {execution_id}.")
            if obligation.status == "REVERSED":
                existing_journal = self._session.scalar(
                    select(LedgerJournal).where(
                        LedgerJournal.reversal_of
                        == self._journal_id("EXECUTION", execution_id)
                    )
                )
                audit = self._session.scalar(
                    select(LedgerReversalAudit).where(
                        LedgerReversalAudit.original_journal_entry_id
                        == self._journal_id("EXECUTION", execution_id)
                    )
                )
                if existing_journal is None or audit is None:
                    raise ConfigError("Reversed execution is missing its reversal journal.")
                if (audit.reason != normalized_reason
                        or audit.evidence_reference != normalized_evidence):
                    raise ConfigError("Repeated reversal request has a different reason.")
                return existing_journal.journal_id
            if obligation.status == "SETTLED":
                raise ConfigError(
                    "Settled executions require a separately approved settlement reversal workflow."
                )

            execution = self._session.get(ExecutionRecord, execution_id)
            if execution is None:
                raise ConfigError("Execution reversal is missing its source execution.")
            dependent_execution = self._session.scalar(
                select(ExecutionRecord.execution_id)
                .where(
                    ExecutionRecord.account_id == execution.account_id,
                    ExecutionRecord.symbol == execution.symbol,
                    ExecutionRecord.execution_id != execution_id,
                    ExecutionRecord.executed_at >= execution.executed_at,
                )
                .limit(1)
            )
            if dependent_execution is not None:
                raise ConfigError(
                    "Execution reversal is blocked while same-symbol dependent executions remain."
                )

            original_id = self._journal_id("EXECUTION", execution_id)
            original = self._session.get(LedgerJournal, original_id)
            if original is None:
                raise ConfigError("Execution is missing its original ledger journal.")
            if original.status != "POSTED":
                raise ConfigError("Only POSTED ledger journals can be reversed.")
            original_lines = list(
                self._session.scalars(
                    select(LedgerPosting).where(LedgerPosting.journal_id == original_id)
                )
            )
            if not original_lines or sum(line.debit_vnd for line in original_lines) != sum(
                line.credit_vnd for line in original_lines
            ):
                raise ConfigError("Execution reversal requires a balanced original journal.")
            reversed_cost_vnd = sum(
                line.credit_vnd
                for line in original_lines
                if line.account_code == "SECURITIES_AVAILABLE"
            )
            reversal_id = self._append_journal(
                account_id=obligation.account_id,
                reference_type="EXECUTION_REVERSAL",
                reference_id=execution_id,
                idempotency_key=f"execution-reversal:{execution_id}",
                profile_id=original.profile_id,
                policy_version=original.policy_version,
                lines=tuple(
                    (line.account_code, line.credit_vnd, line.debit_vnd)
                    for line in original_lines
                ),
                reversal_of=original_id,
                reversal_reason=normalized_reason,
            )
            self._session.add(
                LedgerReversalAudit(
                    original_journal_entry_id=original_id,
                    reversal_journal_id=reversal_id,
                    reason=normalized_reason,
                    evidence_reference=normalized_evidence,
                    idempotency_key=f"execution-reversal-audit:{execution_id}",
                )
            )

            balance = self._locked_balance(obligation.account_id)
            position = self._locked_position(obligation.account_id, obligation.symbol)
            if position is None:
                raise ConfigError("Execution reversal is missing its portfolio projection.")
            if obligation.side == "BUY" and obligation.cost_basis_recorded_at_execution:
                if (
                    balance.reserved_vnd < obligation.cash_funded_vnd
                    or balance.reserved_margin_vnd < obligation.margin_funded_vnd
                    or position.pending_quantity < obligation.quantity
                ):
                    raise ConfigError("Buy reversal exceeds its reserved or pending quantities.")
                balance.reserved_vnd -= obligation.cash_funded_vnd
                balance.reserved_margin_vnd -= obligation.margin_funded_vnd
            elif obligation.side == "SELL":
                if position.pending_delivery_quantity < obligation.quantity:
                    raise ConfigError(
                        "Sell reversal exceeds its pending delivery quantity."
                    )
                position.quantity += obligation.quantity
                position.pending_delivery_quantity -= obligation.quantity
            position.pending_quantity -= (
                obligation.quantity if obligation.side == "BUY" else 0
            )
            from decimal import localcontext

            economic_quantity = position.quantity + position.pending_quantity
            if obligation.side == "BUY":
                cost_removed = obligation.gross_value_vnd + obligation.fee_vnd
                with localcontext() as context:
                    context.prec = 34
                    remaining_cost = (
                        Decimal(position.average_cost)
                        * Decimal(economic_quantity + obligation.quantity)
                        - Decimal(cost_removed)
                    )
                    if remaining_cost < 0:
                        raise ConfigError("Buy reversal would make remaining cost basis negative.")
                    position.average_cost = (
                        remaining_cost / Decimal(economic_quantity)
                        if economic_quantity
                        else Decimal(0)
                    )
            else:
                restored_quantity = economic_quantity + obligation.quantity
                with localcontext() as context:
                    context.prec = 34
                    restored_cost = (
                        Decimal(position.average_cost) * Decimal(economic_quantity)
                        + Decimal(reversed_cost_vnd)
                    )
                    position.average_cost = restored_cost / Decimal(restored_quantity)

            original_security = self._session.scalar(
                select(SecuritiesLedgerEntry).where(
                    SecuritiesLedgerEntry.idempotency_key
                    == f"execution:{execution_id}:securities"
                )
            )
            if original_security is None:
                raise ConfigError("Execution reversal is missing its securities ledger entry.")
            self._securities_ledger.reverse(
                original_security.entry_id,
                idempotency_key=f"execution-reversal:{execution_id}:securities",
            )
            accounting = self._session.get(ExecutionAccounting, execution_id)
            if accounting is not None:
                accounting.reversed_by_journal_id = reversal_id
            episode_link = self._session.get(ExecutionEpisodeLink, execution_id)
            if episode_link is not None:
                episode = self._session.scalar(
                    select(PositionEpisode)
                    .where(PositionEpisode.episode_id == episode_link.episode_id)
                    .with_for_update()
                )
                episode_link.reversed_by_journal_id = reversal_id
                if episode is not None:
                    episode.economic_quantity = position.quantity + position.pending_quantity
                    if obligation.side == "SELL":
                        episode.realized_pnl_vnd -= obligation.realized_pnl_vnd
                        episode.status = "OPEN"
                        episode.closed_at = None
                        episode.closing_execution_id = None
                        episode.outcome = None
                    elif episode.opening_execution_id == execution_id and episode.economic_quantity == 0:
                        episode.status = "VOIDED"
                        episode.reversal_reference = reversal_id
                        episode.outcome = None
            obligation.status = "REVERSED"
            self._session.flush()
            return reversal_id

    def reverse_posted_journal(
        self,
        original_journal_entry_id: UUID,
        *,
        reason: str,
        evidence_reference: str,
        idempotency_key: str,
    ) -> UUID:
        """Retry the complete append-only journal reversal on recoverable SQLite locks."""
        return retry_idempotent_transaction_body(
            self._session,
            lambda: self._reverse_posted_journal_once(
                original_journal_entry_id,
                reason=reason,
                evidence_reference=evidence_reference,
                idempotency_key=idempotency_key,
            ),
        )

    def _reverse_posted_journal_once(
        self,
        original_journal_entry_id: UUID,
        *,
        reason: str,
        evidence_reference: str,
        idempotency_key: str,
    ) -> UUID:
        """Append an exact, balanced reversal of one posted journal in O(L) for L lines.

        This method changes only the general-ledger journal. It does not mutate cash or
        securities projections, subledgers, settlements, or dependent transactions.
        """
        normalized_reason = reason.strip()
        normalized_evidence = evidence_reference.strip()
        normalized_key = idempotency_key.strip()
        if not normalized_reason:
            raise ValueError("A reversal reason is required.")
        if not normalized_key:
            raise ValueError("A reversal idempotency key is required.")
        if not normalized_evidence:
            raise ValueError("A reference supporting the identified error is required.")
        if self._session.in_transaction():
            raise ConfigError("Journal reversal requires a clean database session.")

        with self._session.begin():
            repeated = self._session.scalar(
                select(LedgerReversalAudit).where(
                    LedgerReversalAudit.idempotency_key == normalized_key
                )
            )
            if repeated is not None:
                if (repeated.original_journal_entry_id != original_journal_entry_id
                        or repeated.reason != normalized_reason
                        or repeated.evidence_reference != normalized_evidence):
                    raise ConfigError("Reversal idempotency key was reused with different data.")
                return repeated.reversal_journal_id

            original = self._session.scalar(
                select(LedgerJournal)
                .where(LedgerJournal.journal_id == original_journal_entry_id)
                .with_for_update()
            )
            if original is None:
                raise KeyError(f"Unknown ledger journal {original_journal_entry_id}.")
            if original.status != "POSTED":
                raise ConfigError("Only POSTED ledger journals can be reversed.")
            if original.reversal_of is not None:
                raise ConfigError("A reversal journal cannot itself be reversed automatically.")
            if original.reference_type != "LEDGER_ONLY":
                raise ConfigError(
                    "This journal is linked to business projections; use a projection-aware "
                    "reversal workflow to keep Ledger, Cash, Securities, and NAV consistent."
                )

            existing = self._session.scalar(
                select(LedgerJournal.journal_id).where(
                    LedgerJournal.reversal_of == original_journal_entry_id
                )
            )
            if existing is not None:
                raise ConfigError("Ledger journal has already been reversed.")

            original_lines = list(self._session.scalars(
                select(LedgerPosting)
                .where(LedgerPosting.journal_id == original_journal_entry_id)
                .order_by(LedgerPosting.posting_id)
            ))
            debit_total = sum(Decimal(line.debit_vnd) for line in original_lines)
            credit_total = sum(Decimal(line.credit_vnd) for line in original_lines)
            if not original_lines or debit_total <= 0 or debit_total != credit_total:
                raise ConfigError("Only a nonempty balanced posted journal can be reversed.")

            reversal_id = self._append_journal(
                account_id=original.account_id,
                reference_type="LEDGER_REVERSAL",
                reference_id=original_journal_entry_id,
                idempotency_key=normalized_key,
                profile_id=original.profile_id,
                policy_version=original.policy_version,
                lines=tuple(
                    (line.account_code, line.credit_vnd, line.debit_vnd)
                    for line in original_lines
                ),
                reversal_of=original_journal_entry_id,
                reversal_reason=normalized_reason,
            )
            self._session.add(
                LedgerReversalAudit(
                    original_journal_entry_id=original_journal_entry_id,
                    reversal_journal_id=reversal_id,
                    reason=normalized_reason,
                    evidence_reference=normalized_evidence,
                    idempotency_key=normalized_key,
                )
            )
            self._session.flush()
            return reversal_id

    def assess_margin(self, account_id: UUID, *, as_of: date | None = None) -> MarginAssessment:
        if self._session.in_transaction():
            raise ConfigError("Margin assessment requires a clean database session.")
        with self._session.begin():
            account = self._session.get(SimulationAccount, account_id)
            balance = self._session.get(CashBalance, account_id)
            if account is None or balance is None:
                raise KeyError(f"Unknown simulation account {account_id}.")
            if account.account_type != "MARGIN":
                raise ConfigError("Margin assessment is only valid for a margin account.")
            policy = self._policy_for_account(account, as_of or date.today())
            collateral = MarginManager.eligible_collateral(
                cash_vnd=balance.balance_vnd,
                positions=self._marked_positions(account_id, policy),
                policy=policy,
            )
            return MarginManager.assess(
                collateral,
                balance.margin_debt_vnd
                + balance.reserved_margin_vnd
                + balance.order_reserved_margin_vnd,
                policy,
            )

    def accrue_margin_interest(self, account_id: UUID, *, accrual_date: date) -> int:
        if self._session.in_transaction():
            raise ConfigError("Margin interest accrual requires a clean database session.")
        return retry_idempotent_transaction_body(
            self._session,
            lambda: self._accrue_margin_interest_once(account_id, accrual_date),
        )

    def _accrue_margin_interest_once(self, account_id: UUID, accrual_date: date) -> int:
        with self._session.begin():
            account = self._session.scalar(
                select(SimulationAccount)
                .where(SimulationAccount.account_id == account_id)
                .with_for_update()
            )
            balance = self._locked_balance(account_id)
            if account is None or account.account_type != "MARGIN":
                raise ConfigError("Margin interest is only valid for a margin account.")
            policy = self._policy_for_account(account, accrual_date)
            interest = MarginManager.daily_interest_vnd(balance.margin_debt_vnd, policy)
            if interest == 0:
                return 0
            reference_id = uuid5(NAMESPACE_URL, f"margin-interest:{account_id}:{accrual_date}")
            idempotency_key = f"margin-interest:{account_id}:{accrual_date}"
            existing = self._session.scalar(
                select(LedgerJournal).where(LedgerJournal.idempotency_key == idempotency_key)
            )
            if existing is not None:
                return int(
                    self._session.scalar(
                        select(func.sum(LedgerPosting.debit_vnd)).where(
                            LedgerPosting.journal_id == existing.journal_id,
                            LedgerPosting.account_code == "MARGIN_INTEREST_EXPENSE",
                        )
                    )
                    or 0
                )
            self._append_journal(
                account_id=account_id,
                reference_type="MARGIN_INTEREST",
                reference_id=reference_id,
                idempotency_key=idempotency_key,
                profile_id=policy.profile_id,
                policy_version=policy.policy_version,
                lines=(
                    ("MARGIN_INTEREST_EXPENSE", interest, 0),
                    ("MARGIN_DEBT", 0, interest),
                ),
            )
            balance.margin_debt_vnd += interest
            self._record_margin_risk_assessment(
                account_id=account_id,
                reference_type="MARGIN_INTEREST",
                reference_id=reference_id,
                policy=policy,
            )
            return interest

    def _settle_one(
        self,
        obligation: SettlementObligation,
        policy: SimulationPolicy,
        advances: Sequence[CashAdvance] = (),
    ) -> None:
        balance = self._locked_balance(obligation.account_id)
        settled_at = self._clock()
        if settled_at.tzinfo is None or settled_at.utcoffset() is None:
            raise ConfigError("Settlement timestamp must include a timezone.")
        if obligation.side == "BUY":
            if advances:
                raise ConfigError("Cash advances are only valid against sale receivables.")
            if (
                balance.reserved_vnd < obligation.cash_funded_vnd
                or balance.balance_vnd < obligation.cash_funded_vnd
                or balance.reserved_margin_vnd < obligation.margin_funded_vnd
            ):
                raise ConfigError("Buy settlement exceeds reserved cash or margin funding.")
            balance.balance_vnd -= obligation.cash_funded_vnd
            balance.reserved_vnd -= obligation.cash_funded_vnd
            balance.reserved_margin_vnd -= obligation.margin_funded_vnd
            balance.margin_debt_vnd += obligation.margin_funded_vnd
            self._cash_ledger.append(
                CashEntryCommand(
                    account_id=obligation.account_id,
                    amount_vnd=-obligation.cash_funded_vnd,
                    entry_type="BUY_SETTLEMENT",
                    idempotency_key=f"settlement:{obligation.settlement_id}:cash",
                    reference_id=obligation.settlement_id,
                )
            ) if obligation.cash_funded_vnd else None
            position = self._locked_position(obligation.account_id, obligation.symbol)
            if position is None or position.pending_quantity < obligation.quantity:
                raise ConfigError("Buy settlement is missing its pending securities quantity.")
            position.pending_quantity -= obligation.quantity
            position.quantity += obligation.quantity
            if not obligation.cost_basis_recorded_at_execution:
                # Preserve pre-4.5B pending obligations using their historical settlement-time basis.
                old_quantity = position.quantity - obligation.quantity
                position.average_cost = average_cost_after_purchase(
                    current_quantity=old_quantity,
                    current_average_cost=Decimal(position.average_cost),
                    purchase_quantity=obligation.quantity,
                    purchase_value_vnd=obligation.gross_value_vnd + obligation.fee_vnd,
                    rounding_mode=policy.rounding_mode,
                    precision=34,
                )
                obligation.cost_basis_recorded_at_execution = True
            lines = [("TRADE_PAYABLE", obligation.gross_value_vnd + obligation.fee_vnd, 0)]
            self._line(lines, "CASH", 0, obligation.cash_funded_vnd)
            self._line(lines, "MARGIN_DEBT", 0, obligation.margin_funded_vnd)
            self._securities_ledger.append(
                SecuritiesEntryCommand(
                    account_id=obligation.account_id,
                    symbol=obligation.symbol,
                    quantity=-obligation.quantity,
                    entry_type="BUY_PENDING_SETTLEMENT",
                    idempotency_key=f"settlement:{obligation.settlement_id}:pending",
                    reference_id=obligation.settlement_id,
                )
            )
            self._securities_ledger.append(
                SecuritiesEntryCommand(
                    account_id=obligation.account_id,
                    symbol=obligation.symbol,
                    quantity=obligation.quantity,
                    entry_type="BUY_AVAILABLE_SETTLEMENT",
                    idempotency_key=f"settlement:{obligation.settlement_id}:available",
                    reference_id=obligation.settlement_id,
                )
            )
        else:
            timezone = ZoneInfo("Asia/Ho_Chi_Minh")
            settlement_date = settled_at.astimezone(timezone).date()
            position = self._locked_position(obligation.account_id, obligation.symbol)
            if (
                position is None
                or position.pending_delivery_quantity < obligation.quantity
            ):
                raise ConfigError(
                    "Sell settlement is missing its pending delivery quantity."
                )
            position.pending_delivery_quantity -= obligation.quantity
            advance_principal = 0
            advance_fee = 0
            for advance in advances:
                credit_date = advance.credited_at.astimezone(timezone).date()
                if credit_date > settlement_date:
                    raise ConfigError("Cash advance credit date is after settlement.")
                days_used = max(1, (settlement_date - credit_date).days)
                advance.days_used = days_used
                advance.fee_vnd = policy.advance_fee_vnd(advance.amount_vnd, days_used)
                advance_principal += advance.amount_vnd
                advance_fee += advance.fee_vnd
                advance.status = "SETTLED"
                advance.settled_at = settled_at
            cash_delta = obligation.net_value_vnd - advance_principal - advance_fee
            if (
                cash_delta < 0
                and balance.balance_vnd
                - balance.reserved_vnd
                - balance.order_reserved_vnd
                < -cash_delta
            ):
                raise ConfigError(
                    "Available cash cannot cover the cash-advance fee at settlement."
                )
            balance.balance_vnd += cash_delta
            self._cash_ledger.append(
                CashEntryCommand(
                    account_id=obligation.account_id,
                    amount_vnd=cash_delta,
                    entry_type="SELL_SETTLEMENT",
                    idempotency_key=f"settlement:{obligation.settlement_id}:cash",
                    reference_id=obligation.settlement_id,
                )
            )
            lines: list[tuple[str, int, int]] = []
            self._line(lines, "CASH", max(cash_delta, 0), max(-cash_delta, 0))
            self._line(lines, "TRADING_FEE_PAYABLE", obligation.fee_vnd, 0)
            self._line(lines, "TRANSFER_TAX_PAYABLE", obligation.tax_vnd, 0)
            self._line(lines, "CASH_ADVANCE_LIABILITY", advance_principal, 0)
            self._line(lines, "CASH_ADVANCE_FEE_EXPENSE", advance_fee, 0)
            lines.append(("TRADE_RECEIVABLE", 0, obligation.gross_value_vnd))

        self._append_journal(
            account_id=obligation.account_id,
            reference_type="SETTLEMENT",
            reference_id=obligation.settlement_id,
            idempotency_key=f"settlement:{obligation.settlement_id}",
            profile_id=obligation.profile_id,
            policy_version=obligation.policy_version,
            lines=tuple(lines),
        )
        obligation.status = "SETTLED"
        obligation.settled_at = settled_at
        for advance in advances:
            self._session.add(
                CashAdvanceAudit(
                    advance_id=advance.advance_id,
                    event_type="RECOVERED",
                    details={
                        "amount_vnd": advance.amount_vnd,
                        "fee_vnd": advance.fee_vnd,
                        "days_used": advance.days_used,
                        "settlement_id": str(obligation.settlement_id),
                    },
                    idempotency_key=f"cash-advance:{advance.advance_id}:recovered",
                    occurred_at=settled_at,
                )
            )
        self._record_margin_risk_assessment(
            account_id=obligation.account_id,
            reference_type="SETTLEMENT",
            reference_id=obligation.settlement_id,
            policy=policy,
        )

    def _validate_settlement_consistency(self, obligation: SettlementObligation) -> None:
        if obligation.status != "SETTLED" or obligation.settled_at is None:
            raise ConfigError("Settlement projection did not reach its completed state.")
        journal = self._session.scalar(
            select(LedgerJournal).where(
                LedgerJournal.idempotency_key == f"settlement:{obligation.settlement_id}"
            )
        )
        if journal is None:
            raise ConfigError("Settlement ledger journal is missing.")
        totals = self._session.execute(
            select(
                func.coalesce(func.sum(LedgerPosting.debit_vnd), 0),
                func.coalesce(func.sum(LedgerPosting.credit_vnd), 0),
            ).where(LedgerPosting.journal_id == journal.journal_id)
        ).one()
        if totals[0] <= 0 or totals[0] != totals[1]:
            raise ConfigError("Settlement ledger journal is not balanced.")
        requires_cash_entry = (
            obligation.side == "SELL" or obligation.cash_funded_vnd > 0
        )
        cash_entry = self._session.scalar(
            select(CashLedgerEntry.entry_id).where(
                CashLedgerEntry.idempotency_key
                == f"settlement:{obligation.settlement_id}:cash"
            )
        )
        if requires_cash_entry and cash_entry is None:
            raise ConfigError("Settlement cash-ledger entry is missing.")
        position = self._session.scalar(
            select(PortfolioPosition).where(
                PortfolioPosition.account_id == obligation.account_id,
                PortfolioPosition.symbol == obligation.symbol,
            )
        )
        if (
            position is None
            or position.quantity < 0
            or position.pending_quantity < 0
            or position.pending_delivery_quantity < 0
        ):
            raise ConfigError("Settlement portfolio projection is missing or invalid.")
        if obligation.side == "BUY":
            required_entries = (
                f"settlement:{obligation.settlement_id}:pending",
                f"settlement:{obligation.settlement_id}:available",
            )
            persisted_keys = set(
                self._session.scalars(
                    select(SecuritiesLedgerEntry.idempotency_key).where(
                        SecuritiesLedgerEntry.idempotency_key.in_(required_entries)
                    )
                )
            )
            if persisted_keys != set(required_entries):
                raise ConfigError("Settlement securities-ledger entries are incomplete.")

    def _record_margin_risk_assessment(
        self,
        *,
        account_id: UUID,
        reference_type: str,
        reference_id: UUID,
        policy: SimulationPolicy,
    ) -> None:
        account = self._session.get(SimulationAccount, account_id)
        if account is None or account.account_type != "MARGIN":
            return
        balance = self._locked_balance(account_id)
        assessment = RiskMonitor.assess_margin(
            cash_vnd=balance.balance_vnd,
            debt_vnd=(
                balance.margin_debt_vnd
                + balance.reserved_margin_vnd
                + balance.order_reserved_margin_vnd
            ),
            positions=self._marked_positions(account_id, policy),
            policy=policy,
        )
        assessed_at = self._clock()
        if assessed_at.tzinfo is None or assessed_at.utcoffset() is None:
            raise ConfigError("Risk assessment timestamp must include a timezone.")
        self._session.add(
            RiskAssessment(
                account_id=account_id,
                reference_type=reference_type,
                reference_id=reference_id,
                eligible_collateral_vnd=assessment.eligible_collateral_vnd,
                debt_vnd=assessment.debt_vnd,
                margin_ratio=assessment.ratio,
                status=assessment.status.value,
                assessed_at=assessed_at,
                profile_id=policy.profile_id,
                policy_version=policy.policy_version,
            )
        )
        self._session.flush()

    def _policy_for_account(
        self, account: SimulationAccount, as_of: date
    ) -> SimulationPolicy:
        simulation_session = self._session.get(
            SimulationSession, account.simulation_session_id
        )
        if simulation_session is None:
            raise ConfigError(f"Account {account.account_id} has no simulation session.")
        return self._policies.get_policy(
            simulation_session.profile_id or "DEFAULT",
            as_of=as_of,
        )

    def _reserve_purchase_funding(
        self,
        *,
        account: SimulationAccount,
        balance: CashBalance,
        symbol: str,
        total_due: int,
        policy: SimulationPolicy,
    ) -> tuple[int, int]:
        available_cash = (
            balance.balance_vnd - balance.reserved_vnd - balance.order_reserved_vnd
        )
        cash_funded = min(total_due, available_cash)
        margin_funded = total_due - cash_funded
        if margin_funded:
            if account.account_type != "MARGIN" or symbol not in policy.margin_eligible_symbols:
                raise ConfigError("Insufficient cash; this security/account is not margin eligible.")
            collateral = MarginManager.eligible_collateral(
                cash_vnd=balance.balance_vnd,
                positions=self._marked_positions(account.account_id, policy),
                policy=policy,
            )
            maximum_debt = MarginManager.maximum_debt_vnd(collateral, policy)
            if (
                balance.margin_debt_vnd
                + balance.reserved_margin_vnd
                + balance.order_reserved_margin_vnd
                + margin_funded
                > maximum_debt
            ):
                raise ConfigError("Purchase exceeds configured collateral-backed margin capacity.")
        balance.reserved_vnd += cash_funded
        balance.reserved_margin_vnd += margin_funded
        return cash_funded, margin_funded

    def _marked_positions(
        self, account_id: UUID, policy: SimulationPolicy
    ) -> tuple[tuple[str, int, int], ...]:
        return PortfolioValuator(self._session).marked_positions(account_id, policy)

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
            raise ConfigError("Cash balance projection violates nonnegative balance constraints.")
        return balance

    def _locked_position(self, account_id: UUID, symbol: str) -> PortfolioPosition | None:
        return self._session.scalar(
            select(PortfolioPosition)
            .where(
                PortfolioPosition.account_id == account_id,
                PortfolioPosition.symbol == symbol,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )

    def _get_or_create_position(self, account_id: UUID, symbol: str) -> PortfolioPosition:
        position = self._locked_position(account_id, symbol)
        if position is None:
            position = PortfolioPosition(
                account_id=account_id,
                symbol=symbol,
                quantity=0,
                pending_quantity=0,
                average_cost=Decimal(0),
            )
            self._session.add(position)
            self._session.flush()
        return position

    def _append_journal(
        self,
        *,
        account_id: UUID,
        reference_type: str,
        reference_id: UUID,
        idempotency_key: str,
        profile_id: str,
        policy_version: str,
        lines: Sequence[tuple[str, int, int]],
        reversal_of: UUID | None = None,
        reversal_reason: str | None = None,
    ) -> UUID:
        debit_total = sum((Decimal(debit) for _, debit, _ in lines), Decimal(0))
        credit_total = sum((Decimal(credit) for _, _, credit in lines), Decimal(0))
        if not lines or debit_total <= 0 or debit_total != credit_total:
            raise ConfigError(
                f"Unbalanced ledger journal {reference_type}:{reference_id} "
                f"(debit={debit_total}, credit={credit_total})."
            )
        journal = LedgerJournal(
            account_id=account_id,
            reference_type=reference_type,
            reference_id=reference_id,
            idempotency_key=idempotency_key,
            profile_id=profile_id,
            policy_version=policy_version,
            reversal_of=reversal_of,
            reversal_reason=reversal_reason,
        )
        self._session.add(journal)
        self._session.flush()
        self._session.add_all(
            [
                LedgerPosting(
                    journal_id=journal.journal_id,
                    account_code=account_code,
                    debit_vnd=debit,
                    credit_vnd=credit,
                )
                for account_code, debit, credit in lines
                if debit or credit
            ]
        )
        self._session.flush()
        return journal.journal_id

    def _journal_id(self, reference_type: str, reference_id: UUID) -> UUID:
        journal_id = self._session.scalar(
            select(LedgerJournal.journal_id).where(
                LedgerJournal.reference_type == reference_type,
                LedgerJournal.reference_id == reference_id,
            )
        )
        if journal_id is None:
            raise ConfigError("Required original ledger journal does not exist.")
        return journal_id

    @staticmethod
    def _line(lines: list[tuple[str, int, int]], account_code: str, debit: int, credit: int) -> None:
        if debit or credit:
            lines.append((account_code, debit, credit))


