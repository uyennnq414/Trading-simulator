from __future__ import annotations

import asyncio
import json
import logging
from collections import OrderedDict
from collections.abc import AsyncIterable, Iterator
from time import monotonic
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from hashlib import sha256
from typing import Callable
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import and_, func, inspect, or_, select
from sqlalchemy.orm import Session

from trading_simulator.config.constants import (
    AUCTION_ORDER_TYPES, MarketDataSource, OrderSide, OrderStatus, OrderType,
)
from trading_simulator.config.settings import ConfigError
from trading_simulator.core.exchange.exchange_rule_engine import ExchangeRuleEngine, SIMULATED_RULE_POLICY
from trading_simulator.core.exchange.lot_size import is_valid_lot
from trading_simulator.core.exchange.price_limit import is_within_price_limits, resolve_price_band
from trading_simulator.core.exchange.session_engine import SessionEngine
from trading_simulator.core.exchange.tick_size import is_valid_tick
from trading_simulator.core.exchange.trading_restrictions import is_security_tradable
from trading_simulator.core.market.liquidity_pool import SharedMarketLiquidityPool
from trading_simulator.core.market.liquidity_pool import SSIMarketSnapshot
from trading_simulator.core.market.market_state import ConfirmedPriceBand, MarketState
from trading_simulator.core.market.market_state import SessionStatus
from trading_simulator.core.market.market_watch import MarketWatch
from trading_simulator.core.trading.matching_engine import MatchingEngine
from trading_simulator.core.trading.oms import ManagedOrder, OrderManagementSystem
from trading_simulator.core.trading.order_validator import OrderValidator
from trading_simulator.core.trading.trading_terminal import TradingTerminal
from trading_simulator.data.database.models import (
    EventOutbox,
    Execution as ExecutionRecord,
    IdempotencyRecord,
    MarketEventReceipt,
    Order,
    OrderEvent,
    OrderReservation,
    PortfolioPosition,
    ScopedMarketSnapshotState,
    Security,
    SimulationAccount,
    SimulationSession,
)
from trading_simulator.data.database.connection import run_idempotent_transaction
from trading_simulator.core.portfolio.portfolio_valuation import register_historical_mark_source
from trading_simulator.data.ingestion.historical_data_loader import SQLiteMarketDataAdapter
from trading_simulator.data.ingestion.market_data_collector import MarketDataCollector
from trading_simulator.data.ingestion.market_events import MarketEvent
from trading_simulator.data.repositories.liquidity_repository import LiquidityRepository
from trading_simulator.data.repositories.market_snapshot_repository import MarketSnapshotRepository
from trading_simulator.finance.policies.policy_manager import PolicyManager
from trading_simulator.services.ledger_posting_service import LedgerPostingService
from trading_simulator.services.order_dispatch import finish_matching_order, matching_event_type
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

    def __init__(
        self, session_factory: Callable[[], Session], *, read_only: bool = False,
        vn30: Callable[[date], tuple[str, ...]] | None = None,
    ) -> None:
        self._session_factory = session_factory
        self.read_only = read_only
        self._vn30 = vn30
        self.ssi_connected = False
        self._ssi_books: dict[
            str, dict[UUID, tuple[SSIMarketSnapshot, datetime | None, str | None, float]],
        ] = {}
        self._ssi_epoch = 0
        self.historical: SQLiteMarketDataAdapter | None = None
        self._historical_execution_symbols: frozenset[str] = frozenset()
        self._historical_config_blocker: str | None = None
        self.historical_rule_basis: str | None = None
        self._historical_books: dict[str, dict[UUID, datetime]] = {}
        # Best bid/ask of the depth view that made a symbol ready, per scope; used as
        # the slippage reference captured when OMS accepts a historical order.
        self._historical_top: dict[str, dict[UUID, dict]] = {}
        # Phương án C: latest accepted 3-level depth per symbol and the estimated
        # visible quantity queued ahead of each resting order at its own price.
        self._historical_depth: dict[str, tuple[tuple[tuple[int, int], ...], tuple[tuple[int, int], ...]]] = {}
        self._queue_ahead: dict[UUID, int] = {}
        self._historical_applied_depth: dict[str, dict[UUID, str]] = {}
        self._historical_replay_fingerprints: dict[str, str] = {}
        self._historical_status_fields: dict[str, dict[str, tuple[datetime, str]]] = {}
        self._historical_price_fields: dict[str, dict[str, tuple[int, datetime, int | None, str]]] = {}
        self._historical_band_conflicts: set[str] = set()
        self._historical_flag_conflict: datetime | None = None
        # Historical periodic auctions (ATO/ATC): scheduled windows of the configured day, the last quote depth
        # seen inside each window (queue-ahead estimate only) and the auctions already executed.
        self._auction_windows: dict[str, tuple[datetime, datetime]] = {}
        self._auction_quotes: dict[tuple[str, str], tuple[tuple, tuple]] = {}
        self._auction_done: set[tuple[str, str]] = set()
        # Historical replay asks for the active simulations several times per event; at fast-forward speed that query
        # dominated. Session open/close is rare, so a short-lived answer per (source, day) is enough.
        self._active_sessions_cache: dict[tuple[str, date], tuple[float, tuple[UUID, ...]]] = {}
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

    def ssi_symbols(self, at: datetime) -> tuple[str, ...]:
        if self._vn30 is None:
            return ()
        try:
            return self._vn30(at.astimezone(ZoneInfo("Asia/Ho_Chi_Minh")).date())
        except (OSError, ValueError):
            return ()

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
                PolicyManager.ssi_session_filter(datetime.now(UTC).date()),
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
        def read_symbols(database: Session) -> tuple[str, ...]:
            queries = [position_symbols]
            return tuple(sorted(database.scalars(order_symbols.union(*queries))))

        if session is not None:
            return read_symbols(session)
        with self._session_factory() as session:
            return read_symbols(session)

    def liquidity_pool(
        self, session: Session, source: MarketDataSource | str, simulation_session_id: UUID,
    ) -> SharedMarketLiquidityPool:
        """Share persistent depth only among accounts of the same source and simulation."""
        normalized = source if isinstance(source, MarketDataSource) else MarketDataSource(source.upper())
        return SharedMarketLiquidityPool(
            normalized,
            snapshot_repository=MarketSnapshotRepository(session),
            liquidity_repository=LiquidityRepository(session, simulation_session_id, normalized),
        )

    def active_liquidity_sessions(self, source: MarketDataSource, at: datetime) -> Iterator[UUID]:
        """Yield active simulation IDs in bounded pages without retaining a DB lock."""
        if source == MarketDataSource.SQLITE_HISTORICAL:
            key = source.value, at.astimezone(ZoneInfo("Asia/Ho_Chi_Minh")).date()
            cached = self._active_sessions_cache.get(key)
            if cached is None or monotonic() - cached[0] > 0.5:
                cached = monotonic(), tuple(self._query_active_sessions(source, at))
                self._active_sessions_cache = {key: cached}
            yield from cached[1]
            return
        yield from self._query_active_sessions(source, at)

    def _query_active_sessions(self, source: MarketDataSource, at: datetime) -> Iterator[UUID]:
        cursor = None
        while True:
            with self._session_factory() as session:
                ids = tuple(session.scalars(
                    select(SimulationSession.simulation_session_id)
                    .where(
                        SimulationSession.status == "ACTIVE",
                        PolicyManager.source_session_filter(
                            at.astimezone(ZoneInfo("Asia/Ho_Chi_Minh")).date(), source.value,
                        ),
                        *([SimulationSession.simulation_session_id > cursor] if cursor is not None else []),
                    )
                    .order_by(SimulationSession.simulation_session_id)
                    .limit(512)
                ))
            yield from ids
            if len(ids) < 512:
                break
            cursor = ids[-1]

    def ssi_snapshot_pipeline(
        self, session: Session, *, simulation_session_id: UUID,
        max_age: timedelta, receipt_expires_at: float | None = None,
        received_at: datetime | None = None, timestamp_raw: str | None = None,
    ):
        """Build the verified SSI depth pipeline with post-commit matching."""
        from trading_simulator.data.ingestion.ssi_snapshot_pipeline import SSISnapshotPipeline

        epoch = self._ssi_epoch
        receipt_deadline = (
            receipt_expires_at if receipt_expires_at is not None
            else monotonic() + min(5.0, max_age.total_seconds())
        )

        def may_admit() -> bool:
            return (
                self.ssi_connected and not self.read_only and self._ssi_epoch == epoch
                and monotonic() < receipt_deadline
                and session.scalar(select(SimulationSession.simulation_session_id).where(
                    SimulationSession.simulation_session_id == simulation_session_id,
                    SimulationSession.status == "ACTIVE",
                    PolicyManager.ssi_session_filter(datetime.now(ZoneInfo("Asia/Ho_Chi_Minh")).date()),
                )) is not None
            )

        async def publish(snapshot: SSIMarketSnapshot) -> None:
            if self.ssi_connected and not self.read_only and self._ssi_epoch == epoch and monotonic() < receipt_deadline:
                await self.accept_validated_ssi_snapshot(
                    snapshot, simulation_session_id=simulation_session_id, receipt_expires_at=receipt_deadline,
                    received_at=received_at, timestamp_raw=timestamp_raw,
                )

        return SSISnapshotPipeline(
            session,
            self.liquidity_pool(session, MarketDataSource.SSI, simulation_session_id),
            max_age=max_age,
            after_commit=publish,
            on_reconciliation=lambda symbol: self.invalidate_liquidity(
                MarketDataSource.SSI, symbol, simulation_session_id=simulation_session_id,
            ),
            may_admit=may_admit,
        )

    async def accept_validated_ssi_snapshot(
        self, snapshot: SSIMarketSnapshot, *, simulation_session_id: UUID, receipt_expires_at: float,
        received_at: datetime | None = None, timestamp_raw: str | None = None,
    ) -> str:
        """Enable a symbol only after its verified SSI depth commits."""
        runtime = self.for_source(MarketDataSource.SSI)
        key = snapshot.symbol.upper()
        event_id = snapshot.source_event_id or ""
        timestamp = snapshot.observed_at.astimezone(UTC)
        if self.read_only or not self.ssi_connected:
            return "SSI_EXECUTION_NOT_READY"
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
            self.invalidate_liquidity(MarketDataSource.SSI, key)
            runtime.market_watch.mark_reconciliation(key)
            return "STALE_RUNTIME_EVENT"
        runtime.event_watermarks[("BOOK", key)] = (timestamp, event_id)
        runtime.liquidity_ready.add(key)
        self._ssi_books.setdefault(key, {})[simulation_session_id] = (
            snapshot, received_at, timestamp_raw, receipt_expires_at,
        )
        return await self.dispatch_after_commit(
            MarketDataSource.SSI, key, simulation_session_id=simulation_session_id,
        )

    def reset_ssi_live_evidence(self) -> None:
        self._ssi_epoch += 1
        runtime = self.for_source(MarketDataSource.SSI)
        runtime.liquidity_ready.clear()
        runtime.market_state.invalidate_live_status()
        self._ssi_books.clear()

    def slippage_reference(
        self, source: MarketDataSource, symbol: str, side: OrderSide, at: datetime,
        *, simulation_session_id: UUID,
    ) -> dict | None:
        if source == MarketDataSource.SQLITE_HISTORICAL:
            return self._historical_slippage_reference(symbol, side, at, simulation_session_id)
        if source != MarketDataSource.SSI:
            return None
        evidence = self._ssi_evidence(symbol, at, simulation_session_id)
        if evidence is None:
            return None
        snapshot, received_at, timestamp_raw, _ = evidence
        if received_at is None or not snapshot.observed_at <= received_at <= at:
            return None
        levels = snapshot.asks if side == OrderSide.BUY else snapshot.bids
        prices = [level.price for level in levels if level.price > 0 and level.quantity > 0]
        if not prices:
            return None
        return {
            "price_vnd": min(prices) if side == OrderSide.BUY else max(prices),
            "type": "BEST_ASK" if side == OrderSide.BUY else "BEST_BID",
            "observed_at": snapshot.observed_at.isoformat(),
            "received_at": received_at.isoformat(),
            "timestamp_raw": timestamp_raw,
            "source_event_id": snapshot.source_event_id,
            "fingerprint": snapshot.fingerprint,
            "connection_generation": self._ssi_epoch,
            "sequence": snapshot.sequence,
            "source": source.value,
        }

    def _historical_slippage_reference(
        self, symbol: str, side: OrderSide, at: datetime, simulation_session_id: UUID,
    ) -> dict | None:
        """Best Ask (BUY) / Best Bid (SELL) of the fresh confirmed depth at acceptance."""
        key = symbol.upper()
        ready_at = self._historical_books.get(key, {}).get(simulation_session_id)
        top = self._historical_top.get(key, {}).get(simulation_session_id)
        if ready_at is None or top is None or top["observed_at"] != ready_at:
            return None
        if not timedelta(0) <= at - ready_at < timedelta(seconds=5):
            return None
        price = top["best_ask"] if side == OrderSide.BUY else top["best_bid"]
        if not price:
            return None
        return {
            "price_vnd": price,
            "type": "BEST_ASK" if side == OrderSide.BUY else "BEST_BID",
            "observed_at": ready_at.isoformat(),
            "received_at": ready_at.isoformat(),
            "timestamp_raw": None,
            "source_event_id": top["row_id"],
            "fingerprint": top["fingerprint"],
            "connection_generation": None,
            "sequence": None,
            "source": MarketDataSource.SQLITE_HISTORICAL.value,
        }

    def _ssi_evidence(self, symbol: str, at: datetime, simulation_session_id: UUID | None):
        books = self._ssi_books.get(symbol.upper(), {})
        candidates = books.values() if simulation_session_id is None else (books.get(simulation_session_id),)
        receipt_now = monotonic()
        return next((book for book in candidates if book is not None
                     and timedelta(0) <= at - book[0].observed_at < timedelta(seconds=5)
                     and receipt_now < book[3]), None)

    def matching_blocker(
        self, source: MarketDataSource | str, symbol: str, *, now: datetime,
        simulation_session_id: UUID | None = None,
    ) -> str | None:
        if self.read_only:
            return "READ_ONLY_STARTUP"
        runtime = self.for_source(source)
        if runtime.source == MarketDataSource.SQLITE_HISTORICAL:
            if self.historical is None or self.historical.state != "RUNNING":
                return "HISTORICAL_CLOCK_NOT_RUNNING"
            key = symbol.upper()
            observed = self._historical_books.get(key, {}).get(simulation_session_id)
            if observed is None or not timedelta(0) <= now - observed < timedelta(seconds=5):
                return "HISTORICAL_FRESH_CONFIRMED_DEPTH_REQUIRED"
            return None
        if runtime.source != MarketDataSource.SSI:
            return None
        if not self.ssi_connected:
            return "SSI_STREAM_NOT_CONNECTED"
        if self._ssi_evidence(symbol, now, simulation_session_id) is None:
            return "SSI_FRESH_VALIDATED_BOOK_REQUIRED"
        return None

    def configure_historical(self, adapter: SQLiteMarketDataAdapter) -> None:
        """Bound matching work to the configured historical date and its known equities."""
        self.historical = adapter
        register_historical_mark_source(adapter.marks)
        symbols = adapter.loader.demo_membership(adapter.trading_date)[0]
        with self._session_factory() as session:
            try:
                rules = ExchangeRuleEngine(session, historical_demo=True).active_rules(
                    "HOSE", "EQUITY", on_date=adapter.trading_date,
                )
            except ConfigError:
                self._historical_config_blocker = "HISTORICAL_EXCHANGE_RULES_UNAVAILABLE"
                return
            if not {"TICK", "BAND", "LOT", "STATUS", "SESSION"}.issubset(rules):
                self._historical_config_blocker = "HISTORICAL_EXCHANGE_RULES_UNAVAILABLE"
                return
            if any((rule.source_reference or "").startswith(f"{SIMULATED_RULE_POLICY}:") for rule in rules.values()):
                self.historical_rule_basis = SIMULATED_RULE_POLICY
            zone = ZoneInfo("Asia/Ho_Chi_Minh")
            for window in rules["SESSION"].rule_value.get("windows", []):
                if window.get("state") in {"ATO", "ATC"}:
                    self._auction_windows[window["state"]] = tuple(
                        datetime.combine(adapter.trading_date, time.fromisoformat(window[key]), zone).astimezone(UTC)
                        for key in ("start", "end")
                    )
            self._historical_execution_symbols = frozenset(session.scalars(
                select(Security.symbol).where(
                    Security.symbol.in_(symbols), Security.exchange == "HOSE",
                    Security.security_type == "EQUITY", Security.is_active.is_(True),
                )
            ))
        self.restore_auction_state()
        if self._historical_execution_symbols:
            adapter.on_matching_event = self.process_historical_matching_event
            adapter.on_recovered = self.recover_historical_matching

    def auction_code(self, at: datetime) -> str | None:
        """'ATO' or 'ATC' when ``at`` is inside that scheduled periodic-auction window of the configured day."""
        for code, (start, end) in self._auction_windows.items():
            if start <= at < end:
                return code
        return None

    def auction_pending(self, symbol: str, at: datetime, *, grace: timedelta = timedelta(minutes=2)) -> str | None:
        """Auction whose window ended but whose recorded match has not been processed yet (bounded grace)."""
        if self.historical is None:
            return None
        runs = self.historical.loader.auction_runs(self.historical.trading_date)
        for code, (start, end) in self._auction_windows.items():
            key = (symbol.upper(), code)
            if end <= at < end + grace and key in runs and key not in self._auction_done:
                return code
        return None

    def auction_change_blocker(self, session: Session, symbol: str, order_type: str, at: datetime) -> str | None:
        """No amend/cancel of any order during ATO/ATC (OrderTempo luat_hose.json huy=false); ATO/ATC orders stay
        locked until their auction executes or expires; nothing changes while a finished auction awaits execution."""
        if self.historical is None:
            return None
        if order_type in {item.value for item in AUCTION_ORDER_TYPES}:
            return "AUCTION_ORDER_LOCKED"
        if self.auction_code(at) is not None:
            return "AUCTION_CHANGE_NOT_ALLOWED"
        if self.auction_pending(symbol, at) is not None:
            return "AUCTION_EXECUTION_PENDING"
        return None

    def historical_order_blocker(
        self, session: Session, symbol: str, *, now: datetime, simulation_session_id: UUID,
        order_type: OrderType | None = None,
    ) -> str | None:
        if self._historical_config_blocker is not None:
            return self._historical_config_blocker
        if symbol.upper() not in self._historical_execution_symbols:
            return "HISTORICAL_VN30_DEMO_SECURITY_REQUIRED"
        if self.historical is not None and self.historical.seek_target is not None:
            # No new orders while the clock fast-forwards (or prepares the chosen start session).
            return "HISTORICAL_CLOCK_SEEKING"
        code = self.auction_code(now)
        if code is not None:
            # Periodic auction: accept and reserve now, execute at the recorded auction match. The symbol needs an
            # identified auction match for this session (per symbol, session and day; never assumed).
            if self.read_only:
                return "READ_ONLY_STARTUP"
            if self.historical is None or self.historical.state != "RUNNING":
                return "HISTORICAL_CLOCK_NOT_RUNNING"
            if (symbol.upper(), code) not in self.historical.loader.auction_runs(self.historical.trading_date):
                return "HISTORICAL_AUCTION_DATA_UNAVAILABLE"
            if (symbol.upper(), code) in self._auction_done:
                return "HISTORICAL_AUCTION_CLOSED"
            try:
                self._historical_rules(session, symbol, now, auction=True)
            except ConfigError as exc:
                return str(exc)
            return None
        if order_type in AUCTION_ORDER_TYPES:
            return "AUCTION_SESSION_REQUIRED"
        if self.auction_pending(symbol, now) is not None:
            return "AUCTION_EXECUTION_PENDING"
        blocker = self.matching_blocker(
            MarketDataSource.SQLITE_HISTORICAL, symbol, now=now, simulation_session_id=simulation_session_id,
        )
        if blocker:
            return blocker
        try:
            self._historical_rules(session, symbol, now)
        except ConfigError as exc:
            return str(exc)
        return None

    def _historical_rules(self, session: Session, symbol: str, at: datetime, *, auction: bool = False):
        runtime = self.for_source(MarketDataSource.SQLITE_HISTORICAL)
        rule_engine = ExchangeRuleEngine(session, historical_demo=True)
        day = at.astimezone(ZoneInfo("Asia/Ho_Chi_Minh")).date()
        security = session.get(Security, symbol)
        if (
            security is None or security.exchange != "HOSE" or security.security_type != "EQUITY"
            or self.historical is None or day != self.historical.trading_date
            or symbol not in self.historical.loader.demo_membership(day)[0]
        ):
            raise ConfigError("HISTORICAL_VN30_DEMO_SECURITY_REQUIRED")
        rules = rule_engine.active_rules("HOSE", "EQUITY", on_date=day)
        if not {"TICK", "BAND", "LOT", "STATUS", "SESSION"}.issubset(rules):
            raise ConfigError("EXCHANGE_RULES_UNAVAILABLE")
        status = runtime.market_state.security_status(symbol)
        if status == "HISTORICAL_CONFLICTING_SECURITY_STATUS":
            raise ConfigError(status)
        if not is_security_tradable(
            is_active=security.is_active, security_status=status, rule_value=rules["STATUS"].rule_value,
            allow_simulated_unconfirmed=True,
        ):
            raise ConfigError("HISTORICAL_SECURITY_STATUS_NOT_CONFIRMED")
        deadline = None if auction else SessionEngine(rule_engine).matching_deadline(
            "HOSE", "EQUITY", at=at, observed=runtime.market_state.session("HOSE"),
        )
        if (deadline is None and not auction) or self._historical_flag_conflict is not None:
            raise ConfigError("HISTORICAL_CONTINUOUS_SESSION_NOT_CONFIRMED")
        lot_rule = {**rules["LOT"].rule_value, "allow_odd_lot": False}
        if lot_rule.get("lot_size") != 100 or not is_valid_lot(100, lot_rule):
            raise ConfigError("HISTORICAL_ROUND_LOT_RULE_UNAVAILABLE")
        observation = runtime.market_state.confirmed_price_band(symbol)
        if (symbol in self._historical_band_conflicts or observation is None
                or (status is None and (observation.floor is None or observation.ceiling is None))):
            raise ConfigError("HISTORICAL_REFERENCE_FLOOR_CEILING_REQUIRED")
        band = resolve_price_band(rules["BAND"].rule_value, observation, at=at, security_status=status)
        return rules, band, deadline

    async def process_historical_matching_event(self, event: dict, at: datetime) -> None:
        """Admit confirmed recorded observations only, in simulated receipt order."""
        historical = self.historical
        if self.read_only or historical is None or historical.state != "RUNNING":
            return
        if event.get("source") != MarketDataSource.SQLITE_HISTORICAL:
            return
        runtime = self.for_source(MarketDataSource.SQLITE_HISTORICAL)
        kind, symbol = event["event_type"], event.get("symbol")
        if kind == "MARKET_FLAG":
            self._apply_historical_flag(runtime.market_state, event, at)
            return
        if symbol not in self._historical_execution_symbols:
            return
        if kind == "MARKET_MASTER":
            master = historical.matching_master(event, at)
            if master is not None:
                self._apply_historical_master(runtime.market_state, symbol, at, event, master, historical.trading_date)
            return
        if kind == "TRADE":
            await self._process_historical_trade(runtime, historical, event, at)
            return
        code = self.auction_code(at)
        if code is not None:
            # Last quote inside ATO/ATC: only used to estimate the visible queue ahead of an LO at the auction price.
            auction_depth = historical.auction_depth(event, at)
            if auction_depth is not None:
                self._auction_quotes[symbol, code] = auction_depth
        depth = historical.matching_depth(event, at)
        if depth is None:
            # An unverified newer view invalidates readiness without releasing any budget.
            self._historical_books.pop(symbol, None)
            self._historical_replay_fingerprints.pop(symbol, None)
            return
        fingerprint = sha256(json.dumps(depth, separators=(",", ":")).encode()).hexdigest()
        if historical.recovery_checkpoint is not None and at <= historical.recovery_checkpoint:
            # Verify the old view without modifying its durable quantity or readiness.
            self._historical_replay_fingerprints[symbol] = fingerprint
            return
        market = runtime.market_state.session("HOSE")
        if (market is None or not market.matching_allowed or self._historical_flag_conflict is not None
                or runtime.market_state.confirmed_price_band(symbol) is None
                or symbol in self._historical_band_conflicts):
            self._historical_books.pop(symbol, None)
            return
        with self._session_factory() as session:
            try:
                rules, band, _ = self._historical_rules(session, symbol, at)
                valid_prices = all(
                    is_valid_tick(price, rules["TICK"].rule_value) and is_within_price_limits(price, band)
                    for side in depth for price, _ in side
                )
            except ConfigError:
                valid_prices = False
        if not valid_prices:
            self._historical_books.pop(symbol, None)
            return
        self._historical_depth[symbol] = (tuple(depth[0]), tuple(depth[1]))
        for scope_id in self.active_liquidity_sessions(runtime.source, at):
            if self._historical_applied_depth.get(symbol, {}).get(scope_id) == fingerprint:
                continue
            with self._session_factory() as session:
                def apply(tx: Session) -> bool:
                    scope = tx.get(SimulationSession, scope_id)
                    if scope is None or scope.status != "ACTIVE":
                        return False
                    if scope.created_at.replace(tzinfo=scope.created_at.tzinfo or UTC) != historical.opens_at:
                        return False
                    return LiquidityRepository(tx, scope_id, runtime.source).apply_visible_depth_snapshot(
                        symbol=symbol, bids=depth[0], asks=depth[1], observed_at=at,
                        row_id=event["id"], fingerprint=fingerprint,
                    )
                if run_idempotent_transaction(session, apply):
                    self._historical_applied_depth.setdefault(symbol, {})[scope_id] = fingerprint
                    self._historical_books.setdefault(symbol, {})[scope_id] = at
                    self._historical_top.setdefault(symbol, {})[scope_id] = {
                        "best_bid": depth[0][0][0] if depth[0] else None,
                        "best_ask": depth[1][0][0] if depth[1] else None,
                        "observed_at": at, "row_id": event.get("id"), "fingerprint": fingerprint,
                    }
                    await self.dispatch_after_commit(
                        runtime.source, symbol, simulation_session_id=scope_id, historical_at=at,
                    )

    def forget_order_queue(self, order_id: UUID) -> None:
        """Drop trade-based queue tracking after cancel or a priority-losing amendment."""
        self._queue_ahead.pop(order_id, None)

    async def _process_historical_trade(self, runtime, historical, event: dict, at: datetime) -> None:
        """Phương án C, phần B: a recorded trade can fill resting limit orders.

        BUY limit L is reachable by a trade printed at P <= L (SELL symmetric). When
        P == L the visible quantity queued ahead at L (from the last quote) is used up
        first; when the trade is through the limit the queue is considered cleared.
        Fills are offered as temporary liquidity at the order's own price, rounded
        down to 100-share lots, then the normal matcher, OMS and ledger run.
        """
        symbol = event.get("symbol")
        run = self._auction_run_for(historical, symbol, event)
        if run is not None:
            # Identified ATO/ATC match prints: execute the auction once, at the last print of the run (all of the
            # auction volume has been received by then); these prints never feed continuous trade-through matching.
            if event.get("id") == run["last_id"] and (symbol, run["session"]) not in self._auction_done:
                await self._execute_auction(runtime, historical, run, at)
            return
        try:
            recorded_at = datetime.fromisoformat(event["ts"])
            price, quantity = int(event["price"]), int(event["qty"])
        except (KeyError, TypeError, ValueError):
            return
        if recorded_at.utcoffset() is None or recorded_at != at or price <= 0 or quantity <= 0:
            return
        if recorded_at.astimezone(ZoneInfo("Asia/Ho_Chi_Minh")).date() != historical.trading_date:
            return
        market = runtime.market_state.session("HOSE")
        if (market is None or not market.matching_allowed or self._historical_flag_conflict is not None
                or runtime.market_state.confirmed_price_band(symbol) is None
                or symbol in self._historical_band_conflicts):
            return
        bids, asks = self._historical_depth.get(symbol, ((), ()))
        visible_bid = dict(bids)
        visible_ask = dict(asks)
        for scope_id in self.active_liquidity_sessions(runtime.source, at):
            with self._session_factory() as session:
                rows = session.execute(
                    select(Order.order_id, Order.side, Order.limit_price, Order.quantity,
                           Order.executed_quantity, Order.priority_timestamp)
                    .join(SimulationAccount, SimulationAccount.account_id == Order.account_id)
                    .where(
                        SimulationAccount.simulation_session_id == scope_id,
                        Order.symbol == symbol,
                        Order.status.in_(_OPEN_STATES),
                        or_(Order.order_type == OrderType.LIMIT.value,
                            and_(Order.order_type == OrderType.MTL.value, Order.limit_price.is_not(None))),
                        Order.priority_timestamp <= at,
                    )
                ).all()
                session.rollback()
            if not rows:
                continue
            grants: dict[tuple[OrderSide, int], int] = {}
            for side in (OrderSide.BUY, OrderSide.SELL):
                eligible = [
                    row for row in rows if row.side == side.value and row.limit_price is not None
                    and (row.limit_price >= price if side == OrderSide.BUY else row.limit_price <= price)
                ]
                eligible.sort(key=lambda row: (
                    -row.limit_price if side == OrderSide.BUY else row.limit_price, row.priority_timestamp,
                ))
                left = quantity
                same_side_visible = visible_bid if side == OrderSide.BUY else visible_ask
                for row in eligible:
                    if left <= 0:
                        break
                    if row.limit_price == price:
                        ahead = self._queue_ahead.get(row.order_id)
                        if ahead is None:
                            ahead = int(same_side_visible.get(price, 0))
                        used = min(ahead, left)
                        ahead -= used
                        left -= used
                        self._queue_ahead[row.order_id] = ahead
                        if ahead > 0 or left <= 0:
                            continue
                    else:
                        self._queue_ahead[row.order_id] = 0
                    remaining = row.quantity - row.executed_quantity
                    fill = (min(remaining, left) // 100) * 100
                    if fill <= 0:
                        continue
                    counter = OrderSide.SELL if side == OrderSide.BUY else OrderSide.BUY
                    grants[(counter, row.limit_price)] = grants.get((counter, row.limit_price), 0) + fill
                    left -= fill
            if not grants:
                continue
            with self._session_factory() as session:
                def grant(tx: Session) -> bool:
                    scope = tx.get(SimulationSession, scope_id)
                    if scope is None or scope.status != "ACTIVE":
                        return False
                    repository = LiquidityRepository(tx, scope_id, runtime.source)
                    for (counter, level_price), amount in grants.items():
                        repository.grant_trade_liquidity(
                            symbol=symbol, side=counter, price=level_price, quantity=amount, observed_at=at,
                        )
                    return True
                if run_idempotent_transaction(session, grant):
                    # Matching window for this trade-derived liquidity (same 5 s rule).
                    self._historical_books.setdefault(symbol, {})[scope_id] = at
                    await self.dispatch_after_commit(
                        runtime.source, symbol, simulation_session_id=scope_id, historical_at=at,
                    )

    def _auction_run_for(self, historical, symbol: str | None, event: dict) -> dict | None:
        if not symbol:
            return None
        runs = historical.loader.auction_runs(historical.trading_date)
        row_id = event.get("id")
        for code in ("ATO", "ATC"):
            run = runs.get((symbol, code))
            if run is not None and isinstance(row_id, int) and run["first_id"] <= row_id <= run["last_id"]:
                return run
        return None

    def _auction_allocations(
        self, rows, code: str, price: int, volume: int, cap: int, depth,
        ceiling: int | None = None, floor: int | None = None,
    ) -> list[tuple[UUID, int]]:
        """HOSE periodic-auction priority (Quyết định 22/QĐ-HĐTV ngày 16/03/2026, Điều 22: price then time).

        A buy ATO/ATC takes the price priority of the ceiling and a sell ATO/ATC that of the floor, then time:
        ATO/ATC rank ahead of LO buy below ceiling / LO sell above floor; an LO buy at ceiling (sell at floor)
        entered earlier ranks ahead of a later ATO/ATC, one entered later ranks behind; ATO/ATC of the same side
        rank by entry time; LO rank by price then time.

        LO better than the auction price fills from the shared cap. LO at the auction price first waits for the
        visible same-side quantity at that price in the last auction-window quote (the Hybrid queue-ahead rule,
        state kept in ``_queue_ahead``). Fills are 100-share lots, bounded by the shared cap and by the recorded
        auction volume. O(n log n) for n open orders of the symbol in one simulation.
        """
        bids, asks = depth if depth else ((), ())
        visible = {OrderSide.BUY: dict(bids), OrderSide.SELL: dict(asks)}
        result: list[tuple[UUID, int]] = []
        for side in (OrderSide.BUY, OrderSide.SELL):
            buy = side == OrderSide.BUY
            eligible = [
                row for row in rows if row.side == side.value and (
                    row.order_type == code or (row.limit_price is not None and (
                        row.limit_price >= price if buy else row.limit_price <= price)))
            ]
            top = (ceiling if buy else floor)
            if top is None:
                top = 10**18 if buy else 0  # no official band loaded: ATO/ATC keep the best price level

            def effective(row) -> int:
                level = top if row.order_type == code else row.limit_price
                return -level if buy else level

            eligible.sort(key=lambda row: (effective(row), row.priority_timestamp, row.sequence_number))
            cap_left, market_left = cap, volume
            for row in eligible:
                if cap_left <= 0 or market_left <= 0:
                    break
                if row.order_type != code and row.limit_price == price:
                    ahead = self._queue_ahead.get(row.order_id)
                    if ahead is None:
                        ahead = int(visible[side].get(price, 0))
                    used = min(ahead, market_left)
                    ahead -= used
                    market_left -= used
                    self._queue_ahead[row.order_id] = ahead
                    if ahead > 0:
                        continue
                elif row.order_type != code:
                    self._queue_ahead[row.order_id] = 0
                fill = min(row.quantity - row.executed_quantity, cap_left, market_left) // 100 * 100
                if fill <= 0:
                    continue
                result.append((row.order_id, fill))
                cap_left -= fill
                market_left -= fill
        return result

    async def _execute_auction(self, runtime, historical, run: dict, at: datetime) -> None:
        """Historical Auction Matching at the end of ATO/ATC, per simulation scope (accounts never share)."""
        symbol, code, price, volume = run["symbol"], run["session"], run["price"], run["volume"]
        self._auction_done.add((symbol, code))
        start, end = self._auction_windows.get(code, (None, None))
        if start is None:
            return
        valid = True
        with self._session_factory() as session:
            try:
                rules, band, _ = self._historical_rules(session, symbol, at, auction=True)
                tick_rule = rules["TICK"].rule_value
                share = Decimal(str(rules["SESSION"].rule_value.get("auction_liquidity_share", "0.2")))
                valid = is_valid_tick(price, tick_rule) and is_within_price_limits(price, band)
            except (ConfigError, ArithmeticError, ValueError):
                valid, rules, band, tick_rule, share = False, None, None, None, Decimal(0)
            session.rollback()
        # Shared auction liquidity: floor(share x recorded auction volume / 100) x 100, per side and simulation.
        cap = int(Decimal(volume) * share) // 100 * 100 if valid else 0
        depth = self._auction_quotes.get((symbol, code))
        for scope_id in self.active_liquidity_sessions(runtime.source, at):
            with self._session_factory() as session:
                filters = [
                    SimulationAccount.simulation_session_id == scope_id, Order.symbol == symbol,
                    Order.status.in_(_OPEN_STATES), Order.priority_timestamp < end,
                ]
                if code == "ATO":
                    filters.append(Order.priority_timestamp >= start)
                rows = session.execute(
                    select(Order.order_id, Order.side, Order.order_type, Order.limit_price, Order.quantity,
                           Order.executed_quantity, Order.priority_timestamp, Order.sequence_number)
                    .join(SimulationAccount, SimulationAccount.account_id == Order.account_id)
                    .where(*filters, or_(
                        Order.order_type.in_((code, OrderType.LIMIT.value)),
                        and_(Order.order_type == OrderType.MTL.value, Order.limit_price.is_not(None)),
                    ))
                ).all()
                session.rollback()
            if not rows:
                continue
            claim_key = f"auction:{scope_id}:{historical.trading_date.isoformat()}:{symbol}:{code}"
            bound = lambda key: band.get(key) if band and type(band.get(key)) is int else None  # noqa: E731
            allocations = self._auction_allocations(
                rows, code, price, volume, cap, depth, ceiling=bound("ceiling"), floor=bound("floor"),
            ) if cap > 0 else []
            await self._settle_auction_scope(
                runtime, run, scope_id, claim_key, rows, allocations, cap, price, rules, band, code, end, at,
            )

    async def _settle_auction_scope(
        self, runtime, run: dict, scope_id: UUID, claim_key: str, rows, allocations, cap: int, price: int,
        rules, band, code: str, end: datetime, at: datetime,
    ) -> None:
        """One atomic DB transaction per simulation scope: processed-auction marker, temporary auction liquidity,
        executions with OMS/Ledger/Portfolio/Settlement postings, expiry of unfilled ATO/ATC, and removal of any
        auction liquidity left unconsumed. A restart that replays the auction prints finds the marker and skips;
        a failure rolls everything back together (nothing half-applied)."""
        symbol = run["symbol"]
        sides = {row.order_id: OrderSide(row.side) for row in rows}
        granted: dict[OrderSide, int] = {}
        for order_id, quantity in allocations:
            counter = OrderSide.SELL if sides[order_id] == OrderSide.BUY else OrderSide.BUY
            granted[counter] = granted.get(counter, 0) + quantity
        expired: list[UUID] = []
        async with runtime.symbol_lock(symbol):
            with self._session_factory() as session:
                oms = OrderManagementSystem()
                for order in session.scalars(select(Order).where(Order.order_id.in_([row.order_id for row in rows]))):
                    if order.status in _OPEN_STATES:
                        oms.restore_order(_managed_order(order))
                session.commit()
                repository = LiquidityRepository(session, scope_id, runtime.source)

                def prepare() -> bool:
                    if session.get(IdempotencyRecord, claim_key) is not None:
                        return False  # already processed for this scope (replay after restart)
                    scope = session.get(SimulationSession, scope_id)
                    if scope is None or scope.status != "ACTIVE":
                        return False
                    session.add(IdempotencyRecord(
                        idempotency_key=claim_key, operation="HISTORICAL_AUCTION", resource_id=scope_id, created_at=at,
                        response_payload={"symbol": symbol, "session": code, "price": price, "volume": run["volume"],
                                          "shared_cap": cap, "source_reference": run["source_reference"]},
                    ))
                    for counter, quantity in granted.items():
                        repository.grant_trade_liquidity(
                            symbol=symbol, side=counter, price=price, quantity=quantity, observed_at=at,
                        )
                    return True

                def finish(executions) -> None:
                    used: dict[OrderSide, int] = {}
                    for execution in executions:
                        counter = OrderSide.SELL if sides[execution.order_id] == OrderSide.BUY else OrderSide.BUY
                        used[counter] = used.get(counter, 0) + execution.quantity
                    for counter, quantity in granted.items():
                        leftover = quantity - used.get(counter, 0)
                        if leftover > 0:
                            # Auction prints are never reused: unconsumed auction liquidity does not stay in the pool.
                            repository.revoke_trade_liquidity(symbol=symbol, side=counter, price=price, quantity=leftover)
                    expired.clear()
                    expired.extend(self._expire_auction_orders_tx(session, runtime, symbol, scope_id, code, end, at))

                liquidity = self.liquidity_pool(session, runtime.source, scope_id)
                terminal = TradingTerminal(oms=oms, validator=OrderValidator(ExchangeRuleEngine(session)), source=runtime.source)
                trader = TradingService(session, terminal, posting_service=LedgerPostingService(session, clock=lambda: at))
                try:
                    await trader.execute_auction(
                        allocations, price=price, liquidity=liquidity,
                        tick_rule=rules["TICK"].rule_value if rules else {}, band_rule=band or {},
                        lot_size=100, clock=lambda: at, prepare=prepare, finish=finish,
                    )
                except Exception:
                    expired.clear()
                    self._auction_done.discard((symbol, code))  # nothing committed: a replay may process it again
                    logging.getLogger(__name__).exception("Historical auction processing failed for %s %s", symbol, code)
            for row in rows:
                runtime.oms.discard_order(row.order_id)

    def _expire_auction_orders_tx(
        self, tx: Session, runtime, symbol: str, scope_id: UUID, code: str, end: datetime, at: datetime,
    ) -> list[UUID]:
        """Inside the auction transaction: unfilled ATO/ATC orders expire and release their reserved assets.
        LO orders stay: after ATO they continue in the continuous session, after ATC they expire at end of day."""
        from trading_simulator.core.finance.cash_reservation import CashReservationService

        orders = tx.scalars(
            select(Order).join(SimulationAccount, SimulationAccount.account_id == Order.account_id)
            .where(SimulationAccount.simulation_session_id == scope_id, Order.symbol == symbol,
                   Order.order_type == code, Order.status.in_(_OPEN_STATES), Order.priority_timestamp < end)
        ).all()
        expired = []
        for order in orders:
            remaining = order.quantity - order.executed_quantity
            CashReservationService(tx).release_order(order.order_id)
            order.status = OrderStatus.EXPIRED.value
            tx.add(OrderEvent(
                order_id=order.order_id, idempotency_key=f"auction-expire:{order.order_id}",
                event_type="EXPIRED", occurred_at=at,
                payload={"reason": f"{code}_UNFILLED_AFTER_AUCTION", "cancelled_quantity": remaining},
            ))
            finish_matching_order(tx, order.order_id, runtime.source, symbol, at=at)
            expired.append(order.order_id)
        tx.flush()
        return expired

    def restore_auction_state(self) -> None:
        """After a restart that resumes an active simulation past an auction window: auctions with a durable
        marker of an ACTIVE scope for the configured day are already processed. A new simulation of the same day
        (clock back at 09:00) or markers of archived scopes never close an auction."""
        if self.historical is None:
            return
        day = self.historical.trading_date.isoformat()
        now = self.historical.now()
        passed = {code for code, (_, end) in self._auction_windows.items() if now >= end}
        if not passed:
            return
        with self._session_factory() as session:
            active = {str(scope) for scope in session.scalars(
                select(SimulationSession.simulation_session_id).where(SimulationSession.status == "ACTIVE"))}
            for key in session.scalars(select(IdempotencyRecord.idempotency_key).where(
                IdempotencyRecord.operation == "HISTORICAL_AUCTION",
                IdempotencyRecord.idempotency_key.like(f"auction:%:{day}:%"),
            )):
                parts = key.split(":")
                if len(parts) == 5 and parts[1] in active and parts[4] in passed:
                    self._auction_done.add((parts[3], parts[4]))
            session.rollback()

    async def finalize_pending_mtl(self, source: MarketDataSource | str) -> int:
        """After a restart: an MTL accepted but not finalized (crash between its immediate match and conversion)
        is finalized before any new market event, so it never rests as an unpriced market order."""
        with self._session_factory() as session:
            pending = session.execute(
                select(Order.symbol, SimulationAccount.simulation_session_id).distinct()
                .join(SimulationAccount, SimulationAccount.account_id == Order.account_id)
                .where(Order.order_type == OrderType.MTL.value, Order.limit_price.is_(None),
                       Order.status.in_(_OPEN_STATES))
            ).all()
            session.rollback()
        changed = 0
        for symbol, scope_id in pending:
            changed += await self.finalize_mtl_orders(source, symbol, simulation_session_id=scope_id)
        return changed

    async def finalize_mtl_orders(
        self, source: MarketDataSource | str, symbol: str, *, simulation_session_id: UUID,
    ) -> int:
        """MTL after its immediate match: unfilled -> cancel and release; partly filled -> remainder becomes LO at
        the order's own last fill price +/- one tick (OrderTempo gia_mtl_con_lai/them_buoc), within ceiling/floor,
        with the reservation recomputed at the LO price. O(k) for k unpriced MTL orders of the symbol and scope."""
        from trading_simulator.core.finance.cash_reservation import CashReservationService
        from trading_simulator.data.collector.luat import hose as H

        runtime = self.for_source(source)
        normalized = symbol.strip().upper()
        at = self.historical.now() if runtime.source == MarketDataSource.SQLITE_HISTORICAL and self.historical else datetime.now(UTC)
        changed = 0
        async with runtime.symbol_lock(normalized):
            with self._session_factory() as session:
                def finalize(tx: Session) -> list[UUID]:
                    orders = tx.scalars(
                        select(Order).join(SimulationAccount, SimulationAccount.account_id == Order.account_id)
                        .where(SimulationAccount.simulation_session_id == simulation_session_id,
                               Order.symbol == normalized, Order.order_type == OrderType.MTL.value,
                               Order.limit_price.is_(None), Order.status.in_(_OPEN_STATES))
                        .with_for_update()
                    ).all()
                    done = []
                    for order in orders:
                        remaining = order.quantity - order.executed_quantity
                        if order.executed_quantity == 0:
                            CashReservationService(tx).release_order(order.order_id)
                            order.status = OrderStatus.CANCELED.value
                            tx.add(OrderEvent(
                                order_id=order.order_id, idempotency_key=f"mtl-cancel:{order.order_id}",
                                event_type="CANCELED", occurred_at=at,
                                payload={"reason": "MTL_NO_CONTRA_LIQUIDITY", "cancelled_quantity": remaining},
                            ))
                            finish_matching_order(tx, order.order_id, runtime.source, normalized, at=at)
                            done.append(order.order_id)
                            continue
                        # The immediate match walks contra levels best-first and records every fill at the same
                        # clock time, so the order's own last fill is the furthest level reached at the latest time:
                        # the highest price for a BUY, the lowest for a SELL (execution IDs are random UUIDs).
                        last_time = tx.scalar(
                            select(func.max(ExecutionRecord.executed_at)).where(ExecutionRecord.order_id == order.order_id)
                        )
                        furthest = func.max if order.side == OrderSide.BUY.value else func.min
                        last_price = tx.scalar(
                            select(furthest(ExecutionRecord.price)).where(
                                ExecutionRecord.order_id == order.order_id, ExecutionRecord.executed_at == last_time)
                        )
                        band = runtime.market_state.confirmed_price_band(normalized)
                        ceiling = band.ceiling if band is not None else None
                        floor = band.floor if band is not None else None
                        reserved_at = tx.scalar(select(OrderReservation.reserve_price_vnd).where(
                            OrderReservation.order_id == order.order_id))
                        # After a restart the band may not be replayed yet: the reservation holds the day's ceiling
                        # (BUY) / floor (SELL) captured at acceptance.
                        if order.side == OrderSide.BUY.value and ceiling is None:
                            ceiling = reserved_at
                        if order.side == OrderSide.SELL.value and floor is None:
                            floor = reserved_at
                        side = H.MUA if order.side == OrderSide.BUY.value else H.BAN
                        new_price = H.gia_mtl_con_lai(int(last_price), side, ceiling, floor)
                        account = tx.get(SimulationAccount, order.account_id)
                        simulation = tx.get(SimulationSession, account.simulation_session_id)
                        policy = PolicyManager(tx).get_policy(
                            simulation.profile_id or "DEFAULT", as_of=at.astimezone(ZoneInfo("Asia/Ho_Chi_Minh")).date(),
                        )
                        CashReservationService(tx).amend_order(
                            order_id=order.order_id, account_id=order.account_id, symbol=normalized,
                            side=OrderSide(order.side), order_type=OrderType.MTL, remaining_quantity=remaining,
                            reserve_price_vnd=new_price, policy=policy,
                        )
                        order.limit_price = new_price
                        tx.add(OrderEvent(
                            order_id=order.order_id, idempotency_key=f"mtl-convert:{order.order_id}",
                            event_type="MTL_CONVERTED", occurred_at=at,
                            payload={"limit_price": str(new_price), "last_fill_price": str(last_price),
                                     "remaining_quantity": remaining, "from_type": "MTL", "to_type": "LIMIT"},
                        ))
                        done.append(order.order_id)
                    return done
                finished = run_idempotent_transaction(session, finalize)
            for order_id in finished:
                runtime.oms.discard_order(order_id)
                self._queue_ahead.pop(order_id, None)
                changed += 1
        return changed

    def _apply_historical_flag(self, state: MarketState, event: dict, at: datetime) -> None:
        if event.get("market_code") != "HOSE" or event.get("src") not in {"ssi", "ws", "rest_status"}:
            return
        try:
            recorded_at = datetime.fromisoformat(event["ts"])
            if recorded_at.utcoffset() is None or recorded_at != at:
                return
        except (TypeError, ValueError, KeyError):
            return
        flag = event.get("status")
        phase = "CONTINUOUS" if flag == "LO" else str(flag or "UNKNOWN")
        previous = state.session("HOSE")
        if previous is not None and previous.observed_at == at and previous.state != phase:
            self._historical_flag_conflict = at
        elif self._historical_flag_conflict is not None and at > self._historical_flag_conflict:
            self._historical_flag_conflict = None
        state.update_session(SessionStatus("HOSE", phase, flag == "LO", at))
        if flag != "LO" or self._historical_flag_conflict is not None:
            self._historical_books.clear()
            self._historical_replay_fingerprints.clear()

    def _apply_historical_master(
        self, state: MarketState, symbol: str, at: datetime, event: dict,
        master: tuple[dict[str, str], dict[str, int | None]], trading_date: date,
    ) -> None:
        statuses, prices = master
        invalidate = False
        if statuses:
            fields = self._historical_status_fields.setdefault(symbol, {})
            conflict = "HISTORICAL_CONFLICTING_SECURITY_STATUS"
            for field, value in statuses.items():
                previous = fields.get(field)
                if previous is None or at > previous[0]:
                    fields[field] = at, value
                elif at == previous[0] and value != previous[1]:
                    fields[field] = at, conflict
            values = {value for _, value in fields.values()}
            status = next(iter(values)) if len(values) == 1 else conflict
            invalidate = state.security_status(symbol) != status
            if invalidate:
                state.update_security_status(symbol, status)
        if prices:
            fields = self._historical_price_fields.setdefault(symbol, {})
            priority = 0 if event.get("src") == "rest_reference" else 1
            source = event.get("source_reference") or f"archive:{trading_date}:static:{event['id']}"
            for field, value in prices.items():
                previous = fields.get(field)
                if previous is None or (priority, at) > previous[:2]:
                    fields[field] = priority, at, value, source
                elif (priority, at) == previous[:2] and value != previous[2]:
                    fields[field] = priority, at, None, source
            previous_band = state.confirmed_price_band(symbol)
            previous_prices = (
                (previous_band.floor, previous_band.reference_price, previous_band.ceiling)
                if previous_band is not None else None
            )
            floor, reference, ceiling = (
                fields[key][2] if key in fields else None for key in ("floor_price", "ref_price", "ceiling_price")
            )
            was_blocked = symbol in self._historical_band_conflicts
            if any(entry[2] is None for entry in fields.values()) or (
                reference is not None and ((floor is not None and floor > reference)
                                           or (ceiling is not None and ceiling < reference))
            ):
                self._historical_band_conflicts.add(symbol)
                invalidate = True
            elif reference is not None:
                self._historical_band_conflicts.discard(symbol)
                evidence = "|".join(dict.fromkeys(entry[3] for entry in fields.values()))
                state.update_confirmed_price_band(
                    symbol, ConfirmedPriceBand(
                        trading_date, at, reference, evidence, floor, ceiling,
                    ),
                    replace_same_time=True, allow_partial=True,
                )
                invalidate = invalidate or previous_prices != (floor, reference, ceiling) or was_blocked
        if invalidate:
            self._historical_books.pop(symbol, None)
            self._historical_replay_fingerprints.pop(symbol, None)

    async def recover_historical_matching(self, checkpoint: datetime) -> None:
        """Resume pending dispatch from matching persisted evidence, with no new grant."""
        fingerprints = self._historical_replay_fingerprints
        self._historical_replay_fingerprints = {}
        if not fingerprints or self.read_only:
            return
        source = MarketDataSource.SQLITE_HISTORICAL
        for scope_id in self.active_liquidity_sessions(source, checkpoint):
            with self._session_factory() as session:
                states = session.scalars(
                    select(ScopedMarketSnapshotState).where(
                        ScopedMarketSnapshotState.source == source.value,
                        ScopedMarketSnapshotState.simulation_session_id == scope_id,
                        ScopedMarketSnapshotState.symbol.in_(fingerprints),
                        ScopedMarketSnapshotState.last_observed_at > checkpoint - timedelta(seconds=5),
                        ScopedMarketSnapshotState.last_observed_at <= checkpoint,
                    )
                )
                ready = []
                for state in states:
                    if state.last_fingerprint != fingerprints[state.symbol]:
                        continue
                    try:
                        self._historical_rules(session, state.symbol, checkpoint)
                    except ConfigError:
                        continue
                    ready.append((state.symbol, state.last_observed_at.replace(tzinfo=UTC), state.last_fingerprint))
            for symbol, observed_at, fingerprint in ready:
                self._historical_books.setdefault(symbol, {})[scope_id] = observed_at
                self._historical_applied_depth.setdefault(symbol, {})[scope_id] = fingerprint
                await self.dispatch_after_commit(
                    source, symbol, simulation_session_id=scope_id, historical_at=checkpoint,
                )

    def ssi_order_blocker(
        self, session: Session, symbol: str, *, now: datetime, for_matching: bool = True,
        simulation_session_id: UUID | None = None,
    ) -> str | None:
        """The same per-symbol check protects admission and order dispatch."""
        if self._vn30 is not None and symbol.upper() not in self.ssi_symbols(now):
            return "VN30_EFFECTIVE_MEMBERSHIP_UNAVAILABLE"
        blocker = self.matching_blocker(
            MarketDataSource.SSI, symbol, now=now, simulation_session_id=simulation_session_id,
        )
        if blocker and (for_matching or blocker != "SSI_FRESH_VALIDATED_BOOK_REQUIRED"):
            return blocker
        runtime = self.for_source(MarketDataSource.SSI)
        security = session.get(Security, symbol.upper())
        if security is None or not security.is_active or security.security_type != "EQUITY":
            return "SSI_SECURITY_MASTER_UNAVAILABLE"
        engine = ExchangeRuleEngine(session)
        local_date = now.astimezone(ZoneInfo("Asia/Ho_Chi_Minh")).date()
        rules = engine.active_rules(security.exchange, "EQUITY", on_date=local_date)
        if not {"TICK", "BAND", "LOT", "STATUS", "SESSION"}.issubset(rules):
            return "EXCHANGE_RULES_UNAVAILABLE"
        status = runtime.market_state.security_status(symbol)
        evidence = runtime.event_watermarks.get(("SECURITY_STATUS", symbol.upper()))
        market_status = runtime.market_state.session(security.exchange)
        if blocker and (status is None or market_status is None):
            return blocker
        if status is not None and (
            evidence is None or evidence[0] > now
            or evidence[0].astimezone(ZoneInfo("Asia/Ho_Chi_Minh")).date() != local_date
        ):
            return "SSI_SECURITY_STATUS_UNAVAILABLE"
        if not is_security_tradable(
            is_active=security.is_active, security_status=status, rule_value=rules["STATUS"].rule_value,
            allow_simulated_unconfirmed=status is None and blocker is None,
        ):
            return "SSI_SECURITY_STATUS_UNAVAILABLE"
        session_engine = SessionEngine(engine)
        deadline = session_engine.matching_deadline(
            security.exchange, "EQUITY", at=now, observed=market_status,
            allow_schedule_only=blocker is None,
        )
        if deadline is None:
            return "SSI_CONTINUOUS_SESSION_NOT_CONFIRMED"
        if blocker is None:
            book = self._ssi_evidence(symbol, now, simulation_session_id)
            if book is None or session_engine.matching_deadline(
                security.exchange, "EQUITY", at=book[0].observed_at, observed=None, allow_schedule_only=True,
            ) != deadline:
                return "SSI_QUOTE_OUTSIDE_CURRENT_SESSION"
        try:
            resolve_price_band(rules["BAND"].rule_value, runtime.market_state.confirmed_price_band(symbol), at=now, security_status=status)
        except ConfigError:
            return "SSI_CONFIRMED_PRICE_BAND_REQUIRED"
        return None

    def invalidate_liquidity(
        self, source: MarketDataSource | str, symbol: str, *, simulation_session_id: UUID | None = None,
    ) -> None:
        """Require a new validated book after another market event changes the view."""
        runtime = self.for_source(source)
        key = symbol.upper()
        if runtime.source == MarketDataSource.SSI:
            books = self._ssi_books.get(key)
            if simulation_session_id is not None and books is not None:
                books.pop(simulation_session_id, None)
                if books:
                    return
            self._ssi_books.pop(key, None)
        runtime.liquidity_ready.discard(key)

    def invalidate_liquidity_after(
        self, source: MarketDataSource | str, symbol: str, observed_at: datetime
    ) -> None:
        """Invalidate only when an event is at least as new as the validated book."""
        runtime = self.for_source(source)
        book = runtime.event_watermarks.get(("BOOK", symbol.upper()))
        if book is None or observed_at >= book[0]:
            self.invalidate_liquidity(source, symbol)

    def invalidate_all_liquidity(self, source: MarketDataSource | str) -> None:
        """Fail closed for a source when its observed trading session changes."""
        runtime = self.for_source(source)
        runtime.liquidity_ready.clear()
        if runtime.source == MarketDataSource.SSI:
            self._ssi_books.clear()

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

    async def dispatch_symbol(
        self, source: MarketDataSource | str, symbol: str, *, simulation_session_id: UUID | None = None,
        historical_at: datetime | None = None,
    ) -> str:
        """Resume a symbol's bounded outbox stream through the existing matcher."""
        runtime = self.for_source(source)
        historical = runtime.source == MarketDataSource.SQLITE_HISTORICAL
        if historical and self.historical is None:
            return "HISTORICAL_CLOCK_NOT_AVAILABLE"

        def clock() -> datetime:
            if historical:
                return historical_at if historical_at is not None else self.historical.now()
            return datetime.now(UTC)

        normalized_symbol = symbol.strip().upper()
        if not normalized_symbol:
            return "INVALID_SYMBOL"
        if simulation_session_id is None:
            blocker = self.matching_blocker(source, normalized_symbol, now=clock())
            if blocker:
                return blocker
            session_ids = (
                tuple(self._ssi_books.get(normalized_symbol, {})) if runtime.source == MarketDataSource.SSI
                else self.active_liquidity_sessions(runtime.source, clock())
            )
            result = "DEFERRED_NO_ACTIVE_SESSION"
            for scope_id in session_ids:
                result = await self.dispatch_symbol(
                    source, normalized_symbol, simulation_session_id=scope_id, historical_at=historical_at,
                )
            return result
        async with runtime.symbol_lock(normalized_symbol):
            dispatch_at = clock()
            blocker = self.matching_blocker(
                source, normalized_symbol, now=dispatch_at, simulation_session_id=simulation_session_id,
            )
            if blocker:
                return blocker
            first_by_side: dict[OrderSide, UUID] = {}
            oms = OrderManagementSystem()
            cursor: UUID | None = None
            event_type = matching_event_type(runtime.source, normalized_symbol)
            with self._session_factory() as session:
                if runtime.source == MarketDataSource.SSI:
                    blocker = self.ssi_order_blocker(
                        session, normalized_symbol, now=dispatch_at, simulation_session_id=simulation_session_id,
                    )
                    if blocker:
                        return blocker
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
                            SimulationAccount.simulation_session_id == simulation_session_id,
                            Order.priority_timestamp <= dispatch_at,
                            PolicyManager.source_session_filter(
                                dispatch_at.astimezone(ZoneInfo("Asia/Ho_Chi_Minh")).date(), runtime.source.value,
                            ),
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
                            outbox.published_at = dispatch_at
                            runtime.oms.discard_order(order.order_id)
                            continue
                        if order.status not in _OPEN_STATES:
                            continue
                        managed = oms.restore_order(_managed_order(order))
                        first_by_side.setdefault(managed.side, managed.order_id)
                    session.commit()
                    if len(rows) < 512:
                        break

                if not first_by_side:
                    return "DEFERRED_NO_OPEN_ORDERS"
                now = clock()
                if historical:
                    if self.auction_code(now) is not None or self.auction_pending(normalized_symbol, now) is not None:
                        return "DEFERRED_AUCTION"
                    blocker = self.matching_blocker(source, normalized_symbol, now=now, simulation_session_id=simulation_session_id)
                    if blocker:
                        return blocker
                    try:
                        active_rules, band, deadline = self._historical_rules(session, normalized_symbol, now)
                    except ConfigError as exc:
                        return str(exc)
                    exchange, lot_size = "HOSE", 100
                    deadline = min(
                        deadline, self._historical_books[normalized_symbol][simulation_session_id] + timedelta(seconds=5),
                    )
                else:
                    if normalized_symbol not in runtime.liquidity_ready:
                        return "DEFERRED_NO_VALIDATED_LIQUIDITY"
                    security = session.get(Security, normalized_symbol)
                    if security is None or security.security_type.upper() != "EQUITY":
                        return "DEFERRED_UNSUPPORTED_SECURITY"
                    exchange = security.exchange
                    rule_engine = ExchangeRuleEngine(session)
                    deadline = SessionEngine(rule_engine).matching_deadline(
                        exchange, security.security_type, at=now, observed=runtime.market_state.session(exchange),
                        allow_schedule_only=runtime.source == MarketDataSource.SSI,
                    )
                    if deadline is None:
                        return "DEFERRED_NON_CONTINUOUS"
                    if runtime.source == MarketDataSource.SSI:
                        book = self._ssi_evidence(normalized_symbol, now, simulation_session_id)
                        if book is None:
                            return "SSI_FRESH_VALIDATED_BOOK_REQUIRED"
                        deadline = min(deadline, book[0].observed_at + timedelta(seconds=5))
                    active_rules = rule_engine.active_rules(
                        exchange, security.security_type, on_date=now.astimezone(ZoneInfo("Asia/Ho_Chi_Minh")).date(),
                    )
                    if not {"TICK", "BAND", "LOT", "STATUS"}.issubset(active_rules):
                        return "DEFERRED_EXCHANGE_RULES"
                    security_status = runtime.market_state.security_status(normalized_symbol)
                    if not is_security_tradable(
                        is_active=security.is_active, security_status=security_status,
                        rule_value=active_rules["STATUS"].rule_value,
                        allow_simulated_unconfirmed=runtime.source == MarketDataSource.SSI,
                    ):
                        return "DEFERRED_SECURITY_STATUS"
                    lot_rule = {**active_rules["LOT"].rule_value, "allow_odd_lot": False}
                    lot_size = lot_rule.get("lot_size")
                    if type(lot_size) is not int or not is_valid_lot(lot_size, lot_rule):
                        return "DEFERRED_EXCHANGE_RULES"
                    band = resolve_price_band(
                        active_rules["BAND"].rule_value, runtime.market_state.confirmed_price_band(normalized_symbol),
                        at=now, security_status=security_status, allow_configured_limits=runtime.source == MarketDataSource.FAKE,
                    )
                # Finish read-side work before ExecutionRecorder starts its own transaction.
                session.commit()
                liquidity = self.liquidity_pool(session, runtime.source, simulation_session_id)
                terminal = TradingTerminal(
                    oms=oms,
                    validator=OrderValidator(ExchangeRuleEngine(session)),
                    source=runtime.source,
                )
                trader = TradingService(session, terminal, posting_service=LedgerPostingService(session, clock=clock))
                for side in (OrderSide.BUY, OrderSide.SELL):
                    order_id = first_by_side.get(side)
                    if order_id is None:
                        continue
                    managed = oms.get_order(order_id)
                    if managed is None or managed.status.value not in _OPEN_STATES:
                        continue
                    await trader.match_order(
                        order_id,
                        exchange=exchange,
                        liquidity=liquidity,
                        market_state=runtime.market_state,
                        tick_rule=active_rules["TICK"].rule_value,
                        band_rule=band,
                        matching_until=deadline,
                        lot_size=lot_size,
                        clock=clock,
                        ssi_book_eligible=(
                            lambda at: self.matching_blocker(
                                runtime.source, normalized_symbol, now=at, simulation_session_id=simulation_session_id,
                            ) is None
                        ) if runtime.source != MarketDataSource.FAKE else None,
                    )
                return "DISPATCHED"

    async def dispatch_after_commit(
        self, source: MarketDataSource | str, symbol: str, *, simulation_session_id: UUID | None = None,
        historical_at: datetime | None = None,
    ) -> str:
        """Attempt matching after durable commit; failures leave the outbox pending."""
        try:
            return await self.dispatch_symbol(
                source, symbol, simulation_session_id=simulation_session_id, historical_at=historical_at,
            )
        except Exception:
            import logging
            logging.getLogger(__name__).exception("Matching dispatch failed for %s; outbox kept pending", symbol)
            return "PENDING_RETRY"

    async def dispatch_exchange(self, source: MarketDataSource | str, exchange: str) -> int:
        """Resume pending symbols for one exchange in indexed pages of at most 512."""
        runtime = self.for_source(source)
        if self.read_only or (runtime.source == MarketDataSource.SSI and not runtime.liquidity_ready):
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
