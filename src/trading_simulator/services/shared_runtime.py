from __future__ import annotations

import asyncio
import json
import logging
from collections import OrderedDict
from time import monotonic
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from collections.abc import AsyncIterable
from typing import Callable
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import and_, func, inspect, or_, select
from sqlalchemy.orm import Session

from trading_simulator.config.constants import MarketDataSource, OrderSide, OrderStatus, OrderType
from trading_simulator.core.exchange.exchange_rule_engine import ExchangeRuleEngine
from trading_simulator.core.exchange.lot_size import is_valid_lot
from trading_simulator.core.exchange.price_limit import resolve_price_band
from trading_simulator.core.exchange.session_engine import SessionEngine
from trading_simulator.core.exchange.trading_restrictions import is_security_tradable
from trading_simulator.core.market.liquidity_pool import SharedMarketLiquidityPool
from trading_simulator.core.market.liquidity_pool import SSIMarketSnapshot
from trading_simulator.core.market.market_state import MarketState
from trading_simulator.core.market.market_state import SessionStatus
from trading_simulator.core.market.market_watch import MarketWatch
from trading_simulator.core.trading.matching_engine import MatchingEngine
from trading_simulator.core.trading.oms import ManagedOrder, OrderManagementSystem
from trading_simulator.core.trading.order_validator import OrderValidator
from trading_simulator.core.trading.trading_terminal import TradingTerminal
from trading_simulator.data.database.models import (
    EventOutbox,
    MarketEventReceipt,
    Order,
    PortfolioPosition,
    Security,
    SimulationAccount,
    SimulationSession,
)
from trading_simulator.data.ingestion.market_data_collector import MarketDataCollector
from trading_simulator.data.ingestion.market_events import MarketEvent
from trading_simulator.data.repositories.liquidity_repository import LiquidityRepository
from trading_simulator.data.repositories.market_snapshot_repository import MarketSnapshotRepository
from trading_simulator.services.order_dispatch import matching_event_type
from trading_simulator.services.trading_service import TradingService


_OPEN_STATES = {OrderStatus.PENDING.value, OrderStatus.PARTIALLY_FILLED.value}
_TERMINAL_STATES = {
    OrderStatus.FILLED.value,
    OrderStatus.CANCELED.value,
    OrderStatus.REJECTED.value,
    OrderStatus.EXPIRED.value,
}


@dataclass(slots=True)
class SourceRuntime:
    """Long-lived source-isolated in-memory services; DB sessions remain request-local."""

    source: MarketDataSource
    oms: OrderManagementSystem = field(default_factory=OrderManagementSystem)
    matcher: MatchingEngine = field(init=False)
    market_state: MarketState = field(default_factory=MarketState)
    market_watch: MarketWatch = field(init=False)
    _symbol_locks: dict[str, asyncio.Lock] = field(default_factory=dict)
    event_watermarks: dict[tuple[str, str], tuple[datetime, str]] = field(default_factory=dict)
    liquidity_ready: set[str] = field(default_factory=set)

    def __post_init__(self) -> None:
        self.matcher = MatchingEngine(self.source)
        self.market_watch = MarketWatch(self.source)

    def symbol_lock(self, symbol: str) -> asyncio.Lock:
        normalized = symbol.upper()
        return self._symbol_locks.setdefault(normalized, asyncio.Lock())


class SharedRuntime:
    """FastAPI-lifespan runtime, with separate SSI and FAKE state and order books."""

    def __init__(self, session_factory: Callable[[], Session]) -> None:
        self._session_factory = session_factory
        self._sources = {
            source: SourceRuntime(source)
            for source in MarketDataSource
        }
        from trading_simulator.data.ingestion.market_event_dispatcher import (
            MarketEventDispatcher,
        )

        self.events = MarketEventDispatcher(self)
        self.market_data_collector = MarketDataCollector()
        self._display_cache_available: bool | None = None
        self._display_refreshes: dict[str, asyncio.Future] = {}
        self._display_refresh_attempts: OrderedDict[str, float] = OrderedDict()

    @property
    def market_display_cache_available(self) -> bool:
        return self._display_cache_available is True

    def _read_market_display_cache(self, kind: str, entity: str, params: dict, latest: bool):
        from trading_simulator.data.repositories.market_repository import PersistentMarketDisplayCache

        with self._session_factory() as session:
            if self._display_cache_available is None:
                self._display_cache_available = inspect(session.get_bind()).has_table("market_display_cache")
            if not self._display_cache_available:
                return None
            return PersistentMarketDisplayCache(session).read(kind, entity, params, latest=latest)

    def _write_market_display_cache(self, kind: str, entity: str, params: dict, body: dict, started_at: datetime) -> None:
        from trading_simulator.data.database.connection import run_idempotent_transaction
        from trading_simulator.data.repositories.market_repository import PersistentMarketDisplayCache

        if not self._display_cache_available:
            return
        # Preserve financial decimals as text and keep JSON serializable across restart.
        safe_body = json.loads(json.dumps(body, default=str))
        with self._session_factory() as session:
            run_idempotent_transaction(session, lambda tx: PersistentMarketDisplayCache(tx).write(kind, entity, params, safe_body, started_at))

    async def market_display_response(self, background, kind: str, entity: str, params: dict, fetch, *, latest: bool = False) -> dict:
        """Read SQLite first, refresh after response; one in-flight fetch per query.

        No network in DB transactions. O(B) RAM for a bounded response. Refresh
        failures retain the cached body; no trading service is invoked here.
        """
        from trading_simulator.data.repositories.market_repository import PersistentMarketDisplayCache

        safe_params = json.loads(json.dumps(params, default=str))
        key = PersistentMarketDisplayCache.request_key(kind, entity, safe_params)
        cached = await asyncio.to_thread(self._read_market_display_cache, kind, entity, safe_params, latest)

        async def refresh():
            pending = self._display_refreshes.get(key)
            if pending is not None:
                return await asyncio.shield(pending)
            future = asyncio.get_running_loop().create_future()
            self._display_refreshes[key] = future
            self._display_refresh_attempts[key] = monotonic()
            self._display_refresh_attempts.move_to_end(key)
            while len(self._display_refresh_attempts) > 512:
                self._display_refresh_attempts.popitem(last=False)
            started_at = datetime.now(UTC)
            try:
                body = await fetch()
                try:
                    await asyncio.to_thread(self._write_market_display_cache, kind, entity, safe_params, body, started_at)
                except Exception:
                    logging.getLogger(__name__).warning("SSI display cache write unavailable")
                future.set_result(body)
                return body
            except BaseException:
                # Waiters receive an empty result; the originating request keeps
                # its normal error handling and cached callers retain their data.
                if not future.done():
                    future.set_result(None)
                raise
            finally:
                self._display_refreshes.pop(key, None)

        if cached is not None:
            body, refreshed_at = cached
            refreshed_at = refreshed_at.replace(tzinfo=UTC) if refreshed_at.tzinfo is None else refreshed_at
            last_attempt = self._display_refresh_attempts.get(key)
            needs_refresh = body.get("cache_coverage") == "PARTIAL" or (datetime.now(UTC) - refreshed_at).total_seconds() >= 60
            if needs_refresh and (last_attempt is None or monotonic() - last_attempt >= 60):
                async def refresh_safely():
                    try:
                        await refresh()
                    except Exception:
                        logging.getLogger(__name__).warning("SSI display cache refresh unavailable")
                background.add_task(refresh_safely)
            return {**body, "cache_status": "CACHED", "cache_updated_at": refreshed_at.isoformat(), "data_basis": "LAST_AVAILABLE"}
        body = await refresh()
        if body is None:
            return {"source": "SSI", "data_status": "UNAVAILABLE", "reason": "SSI_DISPLAY_REFRESH_UNAVAILABLE"}
        return body

    def market_display_demands(self) -> list[dict]:
        from trading_simulator.data.repositories.market_repository import PersistentMarketDisplayCache

        with self._session_factory() as session:
            if not inspect(session.get_bind()).has_table("market_display_cache"):
                return []
            self._display_cache_available = True
            return PersistentMarketDisplayCache(session).recent_requests()

    async def collect_market_events(self, events: AsyncIterable[MarketEvent]) -> int:
        """Feed normalized typed events into the shared dispatcher: O(n) time, O(1) collector memory."""
        return await self.market_data_collector.collect_normalized(events, self.events)

    def for_source(self, source: MarketDataSource | str) -> SourceRuntime:
        try:
            key = source if isinstance(source, MarketDataSource) else MarketDataSource(source.upper())
        except ValueError as exc:
            raise ValueError("Unsupported market data source.") from exc
        return self._sources[key]

    def persist_ssi_display_observations(self, batch: list[dict[str, object]]) -> int:
        """Market-only transaction, including in read-only trading startup. O(B) RAM."""
        from trading_simulator.data.database.connection import run_idempotent_transaction
        from trading_simulator.data.repositories.market_snapshot_reconciliation_repository import MarketSnapshotReconciliationRepository

        with self._session_factory() as session:
            return run_idempotent_transaction(
                session,
                lambda tx: MarketSnapshotReconciliationRepository(tx).save_display_observations(batch),
            )

    def active_ssi_symbols(self, session: Session | None = None) -> tuple[str, ...]:
        """Return held/open-order symbols from active sessions in one bounded DB query."""
        active_accounts = (
            select(SimulationAccount.account_id)
            .join(
                SimulationSession,
                SimulationSession.simulation_session_id
                == SimulationAccount.simulation_session_id,
            )
            .where(
                SimulationSession.status == "ACTIVE",
                SimulationAccount.is_active.is_(True),
            )
        )
        order_symbols = select(Order.symbol).where(
            Order.account_id.in_(active_accounts),
            Order.status.in_(_OPEN_STATES),
        )
        position_symbols = select(PortfolioPosition.symbol).where(
            PortfolioPosition.account_id.in_(active_accounts),
            (PortfolioPosition.quantity > 0) | (PortfolioPosition.pending_quantity > 0),
        )
        symbols_query = order_symbols.union(position_symbols)
        if session is not None:
            return tuple(sorted(set(session.scalars(symbols_query).all())))
        with self._session_factory() as session:
            return tuple(sorted(set(session.scalars(symbols_query).all())))

    def liquidity_pool(self, session: Session, source: MarketDataSource | str) -> SharedMarketLiquidityPool:
        """Create a session-bound view over the shared persistent source pool."""
        normalized = source if isinstance(source, MarketDataSource) else MarketDataSource(source.upper())
        return SharedMarketLiquidityPool(
            normalized,
            snapshot_repository=MarketSnapshotRepository(session),
            liquidity_repository=LiquidityRepository(session),
        )

    def ssi_snapshot_pipeline(
        self, session: Session, *, max_age: timedelta
    ):
        """Build the existing strict SSI full-book pipeline with post-commit matching."""
        from trading_simulator.data.ingestion.ssi_snapshot_pipeline import SSISnapshotPipeline

        return SSISnapshotPipeline(
            session,
            self.liquidity_pool(session, MarketDataSource.SSI),
            max_age=max_age,
            after_commit=self.accept_validated_ssi_snapshot,
        )

    async def accept_validated_ssi_snapshot(self, snapshot: SSIMarketSnapshot) -> str:
        """Enable a symbol only after its existing SSI full-book validator commits."""
        runtime = self.for_source(MarketDataSource.SSI)
        key = snapshot.symbol.upper()
        event_id = snapshot.source_event_id or ""
        timestamp = snapshot.observed_at.astimezone(UTC)
        latest_symbol_at = max(
            (
                runtime.event_watermarks[watermark_key][0]
                for watermark_key in (
                    ("QUOTE", key),
                    ("TRADE", key),
                    ("BOOK", key),
                )
                if watermark_key in runtime.event_watermarks
            ),
            default=None,
        )
        if latest_symbol_at is not None and timestamp < latest_symbol_at:
            runtime.liquidity_ready.discard(key)
            runtime.market_watch.mark_reconciliation(key)
            return "STALE_RUNTIME_EVENT"
        runtime.event_watermarks[("BOOK", key)] = (timestamp, event_id)
        runtime.liquidity_ready.add(key)
        return await self.dispatch_after_commit(MarketDataSource.SSI, key)

    def invalidate_liquidity(self, source: MarketDataSource | str, symbol: str) -> None:
        """Require a new validated book after another market event changes the view."""
        self.for_source(source).liquidity_ready.discard(symbol.upper())

    def invalidate_liquidity_after(
        self, source: MarketDataSource | str, symbol: str, observed_at: datetime
    ) -> None:
        """Invalidate only when an event is at least as new as the validated book."""
        runtime = self.for_source(source)
        book = runtime.event_watermarks.get(("BOOK", symbol.upper()))
        if book is None or observed_at >= book[0]:
            runtime.liquidity_ready.discard(symbol.upper())

    def invalidate_all_liquidity(self, source: MarketDataSource | str) -> None:
        """Fail closed for a source when its observed trading session changes."""
        self.for_source(source).liquidity_ready.clear()

    def restore_market_state(self) -> int:
        """Restore latest explicit status per source/exchange but require a fresh open event."""
        restored = 0
        with self._session_factory() as session:
            if not inspect(session.connection()).has_table(MarketEventReceipt.__tablename__):
                return 0
            ranked = (
                select(
                    MarketEventReceipt.source.label("source"),
                    MarketEventReceipt.scope_key.label("exchange"),
                    MarketEventReceipt.observed_at.label("observed_at"),
                    MarketEventReceipt.payload.label("payload"),
                    func.row_number()
                    .over(
                        partition_by=(MarketEventReceipt.source, MarketEventReceipt.scope_key),
                        order_by=(MarketEventReceipt.observed_at.desc(), MarketEventReceipt.receipt_id.desc()),
                    )
                    .label("row_number"),
                )
                .where(
                    MarketEventReceipt.event_type == "MARKET_STATUS",
                    MarketEventReceipt.status == "PROCESSED",
                )
                .subquery()
            )
            rows = session.execute(
                select(ranked.c.source, ranked.c.exchange, ranked.c.observed_at, ranked.c.payload)
                .where(ranked.c.row_number == 1)
            ).all()
            for source, exchange, observed_at, payload in rows:
                timestamp = observed_at.replace(tzinfo=UTC) if observed_at.tzinfo is None else observed_at
                self.for_source(source).market_state.update_session(
                    SessionStatus(
                        exchange=exchange,
                        state=str(payload.get("market_phase") or payload.get("status") or "UNKNOWN"),
                        matching_allowed=False,
                        observed_at=timestamp,
                        confirmed=False,
                    )
                )
                restored += 1
        return restored

    async def resume_pending_trades(self, source: MarketDataSource | str, exchange: str) -> int:
        """Resume durable trade receipts when a fresh compatible session status arrives."""
        from trading_simulator.data.ingestion.market_events import TradeEvent

        runtime = self.for_source(source)
        if runtime.source == MarketDataSource.SSI:
            return 0
        resumed = 0
        cursor_at: datetime | None = None
        cursor_id: UUID | None = None
        with self._session_factory() as session:
            while True:
                statement = (
                    select(MarketEventReceipt)
                    .join(Security, Security.symbol == MarketEventReceipt.scope_key)
                    .where(
                        MarketEventReceipt.source == runtime.source.value,
                        MarketEventReceipt.event_type == "TRADE",
                        MarketEventReceipt.status == "PENDING",
                        Security.exchange == exchange.upper(),
                        *(
                            [
                                or_(
                                    MarketEventReceipt.observed_at > cursor_at,
                                    and_(
                                        MarketEventReceipt.observed_at == cursor_at,
                                        MarketEventReceipt.receipt_id > cursor_id,
                                    ),
                                )
                            ]
                            if cursor_at is not None and cursor_id is not None
                            else []
                        ),
                    )
                    .order_by(MarketEventReceipt.observed_at, MarketEventReceipt.receipt_id)
                    .limit(512)
                )
                rows = list(session.scalars(statement))
                if not rows:
                    break
                cursor_at = rows[-1].observed_at
                cursor_id = rows[-1].receipt_id
                events = [
                    TradeEvent(
                        source=row.source,
                        symbol=row.scope_key,
                        source_event_id=row.source_event_id,
                        observed_at=(row.observed_at.replace(tzinfo=UTC) if row.observed_at.tzinfo is None else row.observed_at),
                        price=Decimal(row.payload["price"]),
                        quantity=int(row.payload["quantity"]),
                    )
                    for row in rows
                ]
                session.commit()
                for event in events:
                    await self.events.dispatch(event)
                    resumed += 1
                if len(rows) < 512:
                    break
        return resumed

    async def recover_pending_orders(self, *, batch_size: int = 512) -> int:
        """Restore durable pending orders in bounded pages after process restart."""
        if not 1 <= batch_size <= 512:
            raise ValueError("Recovery batch_size must be between 1 and 512.")
        restored = 0
        for source in MarketDataSource:
            cursor: UUID | None = None
            while True:
                with self._session_factory() as session:
                    statement = (
                        select(EventOutbox, Order, SimulationSession.status, SimulationAccount.is_active)
                        .join(Order, EventOutbox.aggregate_id == Order.order_id)
                        .join(SimulationAccount, SimulationAccount.account_id == Order.account_id)
                        .join(
                            SimulationSession,
                            SimulationSession.simulation_session_id
                            == SimulationAccount.simulation_session_id,
                        )
                        .where(
                            EventOutbox.aggregate_type == "ORDER",
                            EventOutbox.event_type.like(f"MATCHING_PENDING:{source.value}:%"),
                            EventOutbox.published_at.is_(None),
                            *([EventOutbox.event_id > cursor] if cursor is not None else []),
                        )
                        .order_by(EventOutbox.event_id)
                        .limit(batch_size)
                    )
                    rows = session.execute(statement).all()
                    if not rows:
                        break
                    for outbox, order, session_status, account_is_active in rows:
                        cursor = outbox.event_id
                        if order.status in _TERMINAL_STATES or session_status != "ACTIVE" or not account_is_active:
                            outbox.published_at = datetime.now(UTC)
                            continue
                        self.for_source(source).oms.restore_order(_managed_order(order))
                        restored += 1
                    session.commit()
                    if len(rows) < batch_size:
                        break
        return restored

    async def dispatch_symbol(self, source: MarketDataSource | str, symbol: str) -> str:
        """Resume a symbol's bounded outbox stream through the existing matcher."""
        runtime = self.for_source(source)
        if runtime.source == MarketDataSource.SSI:
            return "BLOCKED_SSI_VISIBLE_DEPTH_OBSERVED_SESSION_SECURITY_STATUS_AND_UPDATE_SEMANTICS_REQUIRED"
        normalized_symbol = symbol.strip().upper()
        if not normalized_symbol:
            return "INVALID_SYMBOL"
        async with runtime.symbol_lock(normalized_symbol):
            first_by_side: dict[OrderSide, UUID] = {}
            cursor: UUID | None = None
            event_type = matching_event_type(runtime.source, normalized_symbol)
            with self._session_factory() as session:
                while True:
                    statement = (
                        select(EventOutbox, Order, SimulationSession.status, SimulationAccount.is_active)
                        .join(Order, EventOutbox.aggregate_id == Order.order_id)
                        .join(SimulationAccount, SimulationAccount.account_id == Order.account_id)
                        .join(
                            SimulationSession,
                            SimulationSession.simulation_session_id
                            == SimulationAccount.simulation_session_id,
                        )
                        .where(
                            EventOutbox.aggregate_type == "ORDER",
                            EventOutbox.event_type == event_type,
                            EventOutbox.published_at.is_(None),
                            *([EventOutbox.event_id > cursor] if cursor is not None else []),
                        )
                        .order_by(EventOutbox.event_id)
                        .limit(512)
                    )
                    rows = session.execute(statement).all()
                    if not rows:
                        break
                    for outbox, order, session_status, account_is_active in rows:
                        cursor = outbox.event_id
                        if order.status in _TERMINAL_STATES or session_status != "ACTIVE" or not account_is_active:
                            outbox.published_at = datetime.now(UTC)
                            runtime.oms.discard_order(order.order_id)
                            continue
                        if order.status not in _OPEN_STATES:
                            continue
                        managed = runtime.oms.restore_order(_managed_order(order))
                        first_by_side.setdefault(managed.side, managed.order_id)
                    session.commit()
                    if len(rows) < 512:
                        break

                if normalized_symbol not in runtime.liquidity_ready:
                    return "DEFERRED_NO_VALIDATED_LIQUIDITY"
                security = session.get(Security, normalized_symbol)
                if security is None:
                    return "DEFERRED_SECURITY_NOT_FOUND"
                if security.security_type.upper() != "EQUITY":
                    return "DEFERRED_UNSUPPORTED_SECURITY_TYPE"
                market_status = runtime.market_state.session(security.exchange)
                now = datetime.now(UTC)
                rule_engine = ExchangeRuleEngine(session)
                deadline = SessionEngine(rule_engine).matching_deadline(
                    security.exchange, security.security_type, at=now, observed=market_status,
                )
                if deadline is None:
                    return "DEFERRED_NON_CONTINUOUS"
                active_rules = rule_engine.active_rules(
                    security.exchange,
                    security.security_type,
                    on_date=now.astimezone(ZoneInfo("Asia/Ho_Chi_Minh")).date(),
                )
                if not {"TICK", "BAND", "LOT", "STATUS"}.issubset(active_rules):
                    return "DEFERRED_EXCHANGE_RULES"
                security_status = runtime.market_state.security_status(normalized_symbol)
                if not is_security_tradable(
                    is_active=security.is_active, security_status=security_status,
                    rule_value=active_rules["STATUS"].rule_value,
                ):
                    return "DEFERRED_SECURITY_STATUS"
                lot_rule = {**active_rules["LOT"].rule_value, "allow_odd_lot": False}
                lot_size = lot_rule.get("lot_size")
                if type(lot_size) is not int or not is_valid_lot(lot_size, lot_rule):
                    return "DEFERRED_EXCHANGE_RULES"
                band = resolve_price_band(
                    active_rules["BAND"].rule_value,
                    runtime.market_state.confirmed_price_band(normalized_symbol),
                    at=now, security_status=security_status, allow_configured_limits=True,
                )
                # Finish read-side work before ExecutionRecorder starts its own transaction.
                session.commit()
                liquidity = self.liquidity_pool(session, runtime.source)
                terminal = TradingTerminal(
                    oms=runtime.oms,
                    matcher=runtime.matcher,
                    validator=OrderValidator(ExchangeRuleEngine(session)),
                    source=runtime.source,
                )
                trader = TradingService(session, terminal)
                for side in (OrderSide.BUY, OrderSide.SELL):
                    order_id = first_by_side.get(side)
                    if order_id is None:
                        continue
                    managed = runtime.oms.get_order(order_id)
                    if managed is None or managed.status.value not in _OPEN_STATES:
                        continue
                    await trader.match_order(
                        order_id,
                        exchange=security.exchange,
                        liquidity=liquidity,
                        market_state=runtime.market_state,
                        tick_rule=active_rules["TICK"].rule_value,
                        band_rule=band,
                        matching_until=deadline,
                        lot_size=lot_size,
                    )
                return "DISPATCHED"

    async def dispatch_after_commit(
        self, source: MarketDataSource | str, symbol: str
    ) -> str:
        """Attempt matching after durable commit; failures leave the outbox pending."""
        try:
            return await self.dispatch_symbol(source, symbol)
        except Exception:
            return "PENDING_RETRY"

    async def dispatch_exchange(self, source: MarketDataSource | str, exchange: str) -> int:
        """Resume pending symbols for one exchange in indexed pages of at most 512."""
        runtime = self.for_source(source)
        if runtime.source == MarketDataSource.SSI:
            return 0
        cursor: UUID | None = None
        dispatched = 0
        with self._session_factory() as session:
            while True:
                statement = (
                    select(EventOutbox.event_id, Security.symbol)
                    .join(Order, EventOutbox.aggregate_id == Order.order_id)
                    .join(Security, Security.symbol == Order.symbol)
                    .join(SimulationAccount, SimulationAccount.account_id == Order.account_id)
                    .join(
                        SimulationSession,
                        SimulationSession.simulation_session_id
                        == SimulationAccount.simulation_session_id,
                    )
                    .where(
                        EventOutbox.aggregate_type == "ORDER",
                        EventOutbox.event_type.like(f"MATCHING_PENDING:{runtime.source.value}:%"),
                        EventOutbox.published_at.is_(None),
                        Security.exchange == exchange.upper(),
                        *([EventOutbox.event_id > cursor] if cursor is not None else []),
                    )
                    .order_by(EventOutbox.event_id)
                    .limit(512)
                )
                rows = session.execute(statement).all()
                if not rows:
                    break
                cursor = rows[-1][0]
                symbols = tuple(dict.fromkeys(row[1] for row in rows))
                session.commit()
                for symbol in symbols:
                    await self.dispatch_symbol(runtime.source, symbol)
                    dispatched += 1
                if len(rows) < 512:
                    break
        return dispatched


def _managed_order(order: Order) -> ManagedOrder:
    priority_timestamp = order.priority_timestamp
    if priority_timestamp.tzinfo is None:
        priority_timestamp = priority_timestamp.replace(tzinfo=UTC)
    return ManagedOrder(
        order_id=order.order_id,
        account_id=order.account_id,
        symbol=order.symbol,
        side=OrderSide(order.side),
        order_type=OrderType(order.order_type),
        quantity=order.quantity,
        limit_price=order.limit_price,
        status=OrderStatus(order.status),
        priority_timestamp=priority_timestamp,
        sequence_number=order.sequence_number,
        idempotency_key=order.idempotency_key,
        executed_quantity=order.executed_quantity,
    )
