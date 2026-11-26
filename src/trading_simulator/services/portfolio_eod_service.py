"""Bounded, fail-closed EOD snapshot coordination for the existing scheduler."""

from datetime import UTC, date, datetime
from hashlib import sha256
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import exists, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from trading_simulator.core.portfolio.portfolio_snapshot import PortfolioSnapshotManager
from trading_simulator.data.database.models import (
    EODSnapshotRun,
    CashLedgerEntry,
    CashAdvance,
    CashAdvanceAudit,
    CashBalance,
    LedgerJournal,
    MarketClosePrice,
    MarketSessionStatusObservation,
    PortfolioPosition,
    PortfolioSnapshot,
    PortfolioSnapshotQualityAudit,
    Security,
    SecuritiesLedgerEntry,
    SettlementAudit,
    SettlementObligation,
    SimulationAccount,
    SimulationSession,
)
from trading_simulator.finance.policies.policy_manager import PolicyManager
from trading_simulator.finance.policies.trading_calendar import CalendarService

_VN = ZoneInfo("Asia/Ho_Chi_Minh")
_EXCHANGES = ("HOSE", "HNX", "UPCOM")
_BATCH = 512


class PortfolioEODService:
    """Create a snapshot only when calendar, close, and accounting inputs are proven.

    Candidate/price/status reads are bounded by account or symbol batch. Work is
    O(A + S log S) for A accounts and S positions in one batch; RAM is O(B).
    """

    def __init__(self, session: Session, *, page_size: int = _BATCH) -> None:
        if page_size < 1:
            raise ValueError("EOD page size must be positive.")
        self._session = session
        self._page_size = min(page_size, _BATCH)
        self._calendars = CalendarService(session)
        self._policies = PolicyManager(session)
        self._calendar_cache: dict[date, dict[str, object | None]] = {}
        self._policy_cache: dict[tuple[str, date], object] = {}
        self._status_cache: dict[tuple[str, date], dict[str, str]] = {}

    def run_once(self, *, now: datetime) -> int:
        """Attempt one bounded batch for the current Vietnam business date."""
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("EOD scheduler time must be timezone-aware.")
        now = now.astimezone(UTC)
        trading_date = now.astimezone(_VN).date()
        accounts = self._session.execute(
            select(
                SimulationAccount.account_id,
                SimulationAccount.simulation_session_id,
                SimulationSession.profile_id,
                SimulationSession.created_at,
                SimulationSession.archived_at,
            )
            .join(
                SimulationSession,
                SimulationSession.simulation_session_id
                == SimulationAccount.simulation_session_id,
            )
            .where(
                SimulationAccount.is_active.is_(True),
                ~select(EODSnapshotRun.run_id)
                .where(
                    EODSnapshotRun.account_id == SimulationAccount.account_id,
                    EODSnapshotRun.trading_date == trading_date,
                )
                .exists(),
            )
            .order_by(SimulationAccount.account_id)
            .limit(self._page_size)
        ).all()
        self._session.commit()
        completed = 0
        jobs: dict[tuple[UUID, UUID, date], tuple[str | None, datetime, datetime | None]] = {}
        pending = self._session.execute(
            select(
                EODSnapshotRun.simulation_session_id,
                EODSnapshotRun.account_id,
                EODSnapshotRun.trading_date,
                SimulationSession.profile_id,
                SimulationSession.created_at,
                SimulationSession.archived_at,
            )
            .join(
                SimulationSession,
                SimulationSession.simulation_session_id
                == EODSnapshotRun.simulation_session_id,
            )
            .where(EODSnapshotRun.status == "EOD_PENDING")
            .order_by(
                EODSnapshotRun.last_attempt_at,
                EODSnapshotRun.trading_date,
                EODSnapshotRun.run_id,
            )
            .limit(self._page_size)
        ).all()
        for session_id, account_id, day, profile_id, created_at, archived_at in pending:
            jobs[(session_id, account_id, day)] = (profile_id, created_at, archived_at)
        for account_id, session_id, profile_id, created_at, archived_at in accounts:
            jobs.setdefault(
                (session_id, account_id, trading_date), (profile_id, created_at, archived_at)
            )
        self._session.commit()
        for (session_id, account_id, day), state in list(jobs.items())[: self._page_size]:
            profile_id, session_created_at, session_archived_at = state
            policy_key = (profile_id or "DEFAULT", day)
            policy = self._policy_cache.get(policy_key)
            if policy is None:
                policy = self._policies.get_policy(policy_key[0], as_of=day)
                self._policy_cache[policy_key] = policy
            source = policy.market_data_source.upper()
            if day != trading_date:
                self._set_unavailable_for_historical_pending(
                    session_id,
                    account_id,
                    source,
                    day,
                    "HISTORICAL_POINT_IN_TIME_STATE_UNAVAILABLE",
                )
                continue
            self._ensure_run(session_id, account_id, source, day)
            run = self._session.scalar(
                select(EODSnapshotRun).where(
                    EODSnapshotRun.simulation_session_id == session_id,
                    EODSnapshotRun.account_id == account_id,
                    EODSnapshotRun.source == source,
                    EODSnapshotRun.trading_date == day,
                )
            )
            if run is None or run.status in {"COMPLETE", "NOT_APPLICABLE"}:
                self._session.commit()
                continue
            run.last_attempt_at = now
            self._session.commit()
            reason, cutoff = self._readiness(
                account_id,
                source,
                day,
                now,
                session_created_at=session_created_at,
                session_archived_at=session_archived_at,
            )
            if reason:
                run.status = (
                    "NOT_APPLICABLE"
                    if reason in {
                        "NOT_A_TRADING_DATE",
                        "SESSION_NOT_PRESENT_AT_CUTOFF",
                        "SESSION_ARCHIVED_BEFORE_CUTOFF",
                    }
                    else "EOD_PENDING"
                )
                run.reason = reason
                self._session.commit()
                continue
            try:
                with self._session.begin_nested():
                    locked_run = self._session.scalar(
                        select(EODSnapshotRun)
                        .where(EODSnapshotRun.run_id == run.run_id)
                        .with_for_update()
                    )
                    if locked_run is None or locked_run.status == "COMPLETE":
                        continue
                    held_symbols = self._session.scalars(
                        select(PortfolioPosition.symbol).where(
                            PortfolioPosition.account_id == account_id,
                            (PortfolioPosition.quantity + PortfolioPosition.pending_quantity) > 0,
                        )
                    ).all()
                    price_rows = self._session.execute(
                        select(
                            MarketClosePrice.symbol,
                            MarketClosePrice.close_price_vnd,
                            MarketClosePrice.observed_at,
                        ).where(
                            MarketClosePrice.source == source,
                            MarketClosePrice.trading_date == day,
                            MarketClosePrice.price_basis == "OFFICIAL_CLOSE",
                            MarketClosePrice.price_type == "OFFICIAL_CLOSE",
                            func.length(func.trim(MarketClosePrice.confirmation_reference)) > 0,
                            MarketClosePrice.observed_at <= now,
                            MarketClosePrice.symbol.in_(held_symbols),
                        )
                    ).all()
                    prices = {symbol: price for symbol, price, _ in price_rows}
                    price_times = {symbol: observed for symbol, _, observed in price_rows}
                    snapshot = PortfolioSnapshotManager(self._session).create(
                        account_id,
                        idempotency_key=f"eod:{session_id}:{source}:{day.isoformat()}",
                        as_of=cutoff,
                        snapshot_type="EOD",
                        trading_date=day,
                        source=source,
                        official_close_prices=prices,
                        official_close_observed_at=price_times,
                    )
                    locked_run.status = "COMPLETE"
                    locked_run.reason = None
                    locked_run.snapshot_id = snapshot.snapshot_id
                    completed += 1
            except Exception as exc:
                self._session.rollback()
                self._mark_pending(run.run_id, _reason_from_error(exc))
        self._session.commit()
        return completed

    def correct_snapshot(
        self,
        snapshot_id: UUID,
        *,
        reason: str,
        idempotency_key: str,
        now: datetime,
    ) -> PortfolioSnapshot:
        """Atomically invalidate and replace an EOD snapshot when history is provable."""
        normalized_reason = reason.strip()
        key = idempotency_key.strip()
        if not normalized_reason or not key or len(key) > 128:
            raise ValueError("EOD correction requires a reason and an idempotency key.")
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("EOD correction time must include a timezone.")
        corrected_at = now.astimezone(UTC)

        prior_audit = self._session.scalar(
            select(PortfolioSnapshotQualityAudit).where(
                PortfolioSnapshotQualityAudit.idempotency_key == key
            )
        )
        if prior_audit is not None:
            replacement = self._session.scalar(
                select(PortfolioSnapshot).where(
                    PortfolioSnapshot.correction_audit_id == prior_audit.audit_id
                )
            )
            if (
                prior_audit.snapshot_id != snapshot_id
                or prior_audit.reason != normalized_reason
                or replacement is None
            ):
                raise ValueError("EOD correction idempotency key conflicts with an earlier request.")
            return replacement

        original = self._session.scalar(
            select(PortfolioSnapshot)
            .where(PortfolioSnapshot.snapshot_id == snapshot_id)
            .with_for_update()
        )
        if (
            original is None
            or original.snapshot_type != "EOD"
            or original.quality_status != "VALID"
            or original.trading_date is None
        ):
            raise ValueError("Only a VALID EOD snapshot can be corrected.")
        account_state = self._session.execute(
            select(
                SimulationAccount.simulation_session_id,
                SimulationSession.profile_id,
                SimulationSession.created_at,
                SimulationSession.archived_at,
            )
            .join(
                SimulationSession,
                SimulationSession.simulation_session_id
                == SimulationAccount.simulation_session_id,
            )
            .where(SimulationAccount.account_id == original.account_id)
        ).one_or_none()
        if account_state is None:
            raise ValueError("The EOD snapshot account/session scope is unavailable.")
        session_id, profile_id, session_created_at, session_archived_at = account_state
        policy = self._policies.get_policy(profile_id or "DEFAULT", as_of=original.trading_date)
        source = policy.market_data_source.upper()
        if source != original.source.upper():
            raise ValueError("The original EOD source no longer matches the effective simulation source.")
        readiness, cutoff = self._readiness(
            original.account_id,
            source,
            original.trading_date,
            corrected_at,
            session_created_at=session_created_at,
            session_archived_at=session_archived_at,
        )
        if readiness is not None or cutoff is None or _as_utc(original.snapshot_at) != cutoff:
            raise ValueError(readiness or "HISTORICAL_EOD_CUTOFF_NOT_REPRODUCIBLE")

        transaction = (
            self._session.begin_nested()
            if self._session.in_transaction()
            else self._session.begin()
        )
        with transaction:
            locked_original = self._session.scalar(
                select(PortfolioSnapshot)
                .where(PortfolioSnapshot.snapshot_id == snapshot_id)
                .with_for_update()
            )
            if locked_original is None or locked_original.quality_status != "VALID":
                raise ValueError("EOD snapshot was already corrected concurrently.")
            locked_original.quality_status = "INVALID"
            self._session.flush()
            self._status_cache.pop((source, original.trading_date), None)
            recheck, rechecked_cutoff = self._readiness(
                original.account_id,
                source,
                original.trading_date,
                corrected_at,
                session_created_at=session_created_at,
                session_archived_at=session_archived_at,
            )
            if recheck is not None or rechecked_cutoff != cutoff:
                raise ValueError(recheck or "HISTORICAL_EOD_CUTOFF_CHANGED")
            held_symbols = self._session.scalars(
                select(PortfolioPosition.symbol).where(
                    PortfolioPosition.account_id == original.account_id,
                    (PortfolioPosition.quantity + PortfolioPosition.pending_quantity) > 0,
                )
            ).all()
            price_rows = self._session.execute(
                select(
                    MarketClosePrice.symbol,
                    MarketClosePrice.close_price_vnd,
                    MarketClosePrice.observed_at,
                ).where(
                    MarketClosePrice.source == source,
                    MarketClosePrice.trading_date == original.trading_date,
                    MarketClosePrice.symbol.in_(held_symbols),
                    MarketClosePrice.price_basis == "OFFICIAL_CLOSE",
                    MarketClosePrice.price_type == "OFFICIAL_CLOSE",
                    func.length(func.trim(MarketClosePrice.confirmation_reference)) > 0,
                    MarketClosePrice.observed_at <= corrected_at,
                )
            ).all()
            prices = {symbol: price for symbol, price, _ in price_rows}
            if set(prices) != set(held_symbols):
                raise ValueError("OFFICIAL_CLOSE_DATA_UNAVAILABLE")
            price_times = {symbol: observed_at for symbol, _, observed_at in price_rows}
            audit = PortfolioSnapshotQualityAudit(
                snapshot_id=snapshot_id,
                reason=normalized_reason,
                idempotency_key=key,
            )
            self._session.add(audit)
            self._session.flush()
            replacement = PortfolioSnapshotManager(self._session).create(
                original.account_id,
                idempotency_key="eod-correction:" + sha256(key.encode("utf-8")).hexdigest(),
                as_of=cutoff,
                snapshot_type="EOD",
                trading_date=original.trading_date,
                source=source,
                official_close_prices=prices,
                official_close_observed_at=price_times,
                supersedes_snapshot_id=snapshot_id,
                correction_reason=normalized_reason,
                corrected_at=corrected_at,
                correction_audit_id=audit.audit_id,
            )
            run = self._session.scalar(
                select(EODSnapshotRun).where(
                    EODSnapshotRun.simulation_session_id == session_id,
                    EODSnapshotRun.account_id == original.account_id,
                    EODSnapshotRun.source == source,
                    EODSnapshotRun.trading_date == original.trading_date,
                )
            )
            if run is not None:
                run.snapshot_id = replacement.snapshot_id
                run.status = "COMPLETE"
                run.reason = None
            self._session.flush()
        self._session.commit()
        return replacement

    def _ensure_run(
        self, session_id: UUID, account_id: UUID, source: str, trading_date: date
    ) -> None:
        exists = self._session.scalar(
            select(EODSnapshotRun.run_id).where(
                EODSnapshotRun.simulation_session_id == session_id,
                EODSnapshotRun.account_id == account_id,
                EODSnapshotRun.source == source,
                EODSnapshotRun.trading_date == trading_date,
            )
        )
        self._session.commit()
        if exists is not None:
            return
        try:
            with self._session.begin():
                self._session.add(
                    EODSnapshotRun(
                        simulation_session_id=session_id,
                        account_id=account_id,
                        source=source,
                        trading_date=trading_date,
                        status="EOD_PENDING",
                        reason="CHECKING_PREREQUISITES",
                    )
                )
        except IntegrityError:
            self._session.rollback()

    def _readiness(
        self,
        account_id: UUID,
        source: str,
        trading_date: date,
        now: datetime,
        *,
        session_created_at: datetime,
        session_archived_at: datetime | None,
    ) -> tuple[str | None, datetime | None]:
        calendars = self._calendar_cache.get(trading_date)
        if calendars is None:
            calendars = {
                exchange: self._calendars.trading_calendar(exchange, as_of=trading_date)
                for exchange in _EXCHANGES
            }
            self._calendar_cache[trading_date] = calendars
        if any(calendar is None for calendar in calendars.values()):
            return "NEEDS_CALENDAR", None
        open_calendars = [
            calendar
            for calendar in calendars.values()
            if calendar.is_trading_day(trading_date) is True
        ]
        if any(calendar.is_trading_day(trading_date) is None for calendar in calendars.values()):
            return "NEEDS_CALENDAR", None
        if not open_calendars:
            return "NOT_A_TRADING_DATE", None
        closes = [calendar.close_at(trading_date) for calendar in open_calendars]
        if any(close is None for close in closes):
            return "NEEDS_CALENDAR_CLOSE_TIME", None
        cutoff_local = max(closes)
        assert cutoff_local is not None
        cutoff = cutoff_local.astimezone(UTC)
        if now < cutoff:
            return "TRADING_SESSIONS_NOT_ENDED", cutoff
        status_rows = (
            select(
                MarketSessionStatusObservation.exchange,
                MarketSessionStatusObservation.status,
                func.row_number()
                .over(
                    partition_by=MarketSessionStatusObservation.exchange,
                    order_by=(
                        MarketSessionStatusObservation.observed_at.desc(),
                        MarketSessionStatusObservation.observation_id.desc(),
                    ),
                )
                .label("rank"),
            )
            .where(
                MarketSessionStatusObservation.exchange.in_(
                    [calendar.exchange for calendar in open_calendars]
                ),
                MarketSessionStatusObservation.source == source,
                MarketSessionStatusObservation.trading_date == trading_date,
                MarketSessionStatusObservation.observed_at <= now,
                or_(*(
                    (MarketSessionStatusObservation.exchange == calendar.exchange)
                    & (MarketSessionStatusObservation.observed_at >= close.astimezone(UTC))
                    for calendar, close in zip(open_calendars, closes, strict=True)
                )),
            )
            .subquery()
        )
        status_key = (source, trading_date)
        latest_status = self._status_cache.get(status_key)
        if latest_status is None:
            latest_status = dict(
                self._session.execute(
                    select(status_rows.c.exchange, status_rows.c.status).where(
                        status_rows.c.rank == 1
                    )
                ).all()
            )
            self._status_cache[status_key] = latest_status
        if (
            {exchange for exchange in latest_status}
            != {calendar.exchange for calendar in open_calendars}
            or any(status != "CLOSED" for status in latest_status.values())
        ):
            return "MARKET_CLOSE_NOT_CONFIRMED", cutoff
        if _as_utc(session_created_at) > cutoff:
            return "SESSION_NOT_PRESENT_AT_CUTOFF", cutoff
        if session_archived_at is not None and _as_utc(session_archived_at) <= cutoff:
            return "SESSION_ARCHIVED_BEFORE_CUTOFF", cutoff
        later_accounting = self._session.execute(
            select(
                exists().where(
                    LedgerJournal.account_id == account_id,
                    LedgerJournal.created_at > cutoff,
                ),
                exists().where(
                    CashLedgerEntry.account_id == account_id,
                    CashLedgerEntry.created_at > cutoff,
                ),
                exists().where(
                    SecuritiesLedgerEntry.account_id == account_id,
                    SecuritiesLedgerEntry.created_at > cutoff,
                ),
                exists().where(
                    PortfolioPosition.account_id == account_id,
                    PortfolioPosition.updated_at > cutoff,
                ),
                exists().where(
                    CashBalance.account_id == account_id,
                    CashBalance.updated_at > cutoff,
                ),
                exists().where(
                    SettlementObligation.account_id == account_id,
                    SettlementObligation.created_at > cutoff,
                ),
                exists().where(
                    SettlementAudit.settlement_id.in_(
                        select(SettlementObligation.settlement_id).where(
                            SettlementObligation.account_id == account_id
                        )
                    ),
                    SettlementAudit.occurred_at > cutoff,
                ),
                exists().where(
                    CashAdvance.account_id == account_id,
                    CashAdvance.credited_at > cutoff,
                ),
                exists().where(
                    CashAdvance.settlement_id.in_(
                        select(SettlementObligation.settlement_id).where(
                            SettlementObligation.account_id == account_id
                        )
                    ),
                    CashAdvance.settled_at > cutoff,
                ),
                exists().where(
                    CashAdvanceAudit.advance_id.in_(
                        select(CashAdvance.advance_id).where(
                            CashAdvance.account_id == account_id
                        )
                    ),
                    CashAdvanceAudit.occurred_at > cutoff,
                ),
            )
        ).one()
        if any(later_accounting):
            return "ACCOUNTING_CHANGED_AFTER_CUTOFF", cutoff
        security_rows = self._session.execute(
            select(PortfolioPosition.symbol, Security.exchange)
            .join(Security, Security.symbol == PortfolioPosition.symbol)
            .where(
                PortfolioPosition.account_id == account_id,
                (PortfolioPosition.quantity + PortfolioPosition.pending_quantity) > 0,
            )
        ).all()
        held_symbols = {symbol for symbol, _ in security_rows}
        if not held_symbols:
            return None, cutoff
        relevant_exchanges = {exchange for _, exchange in security_rows}
        if relevant_exchanges - {calendar.exchange for calendar in open_calendars}:
            return "NEEDS_CALENDAR", cutoff
        price_rows = self._session.execute(
            select(
                MarketClosePrice.symbol,
                MarketClosePrice.price_basis,
                MarketClosePrice.close_price_vnd,
                MarketClosePrice.price_type,
                MarketClosePrice.confirmation_reference,
            )
            .where(
                MarketClosePrice.source == source,
                MarketClosePrice.trading_date == trading_date,
                MarketClosePrice.symbol.in_(held_symbols),
                MarketClosePrice.observed_at <= now,
            )
        ).all()
        prices = {
            symbol: (basis, price, price_type, confirmation)
            for symbol, basis, price, price_type, confirmation in price_rows
        }
        if set(prices) != held_symbols:
            return "OFFICIAL_CLOSE_DATA_UNAVAILABLE", cutoff
        if any(
            basis != "OFFICIAL_CLOSE"
            or price_type != "OFFICIAL_CLOSE"
            or price <= 0
            or not confirmation
            or not confirmation.strip()
            for basis, price, price_type, confirmation in prices.values()
        ):
            return "VALID_VALUATION_POLICY_UNAVAILABLE", cutoff
        return None, cutoff

    def _mark_pending(self, run_id: UUID, reason: str) -> None:
        with self._session.begin_nested():
            run = self._session.scalar(
                select(EODSnapshotRun).where(EODSnapshotRun.run_id == run_id)
            )
            if run is not None and run.status != "COMPLETE":
                run.status, run.reason = "EOD_PENDING", reason

    def _set_unavailable_for_historical_pending(
        self,
        session_id: UUID,
        account_id: UUID,
        source: str,
        trading_date: date,
        reason: str,
    ) -> None:
        with self._session.begin_nested():
            run = self._session.scalar(
                select(EODSnapshotRun)
                .where(
                    EODSnapshotRun.simulation_session_id == session_id,
                    EODSnapshotRun.account_id == account_id,
                    EODSnapshotRun.source == source,
                    EODSnapshotRun.trading_date == trading_date,
                    EODSnapshotRun.status == "EOD_PENDING",
                )
                .limit(1)
            )
            if run is not None:
                run.status = "UNAVAILABLE"
                run.reason = reason


def _reason_from_error(exc: Exception) -> str:
    message = str(exc).lower()
    if "no valid" in message or "mark exists" in message:
        return "OFFICIAL_CLOSE_DATA_UNAVAILABLE"
    return "EOD_SNAPSHOT_CREATION_FAILED"


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
