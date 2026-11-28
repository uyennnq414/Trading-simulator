from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from time import monotonic
from typing import Any
from urllib.parse import urlsplit

from trading_simulator.api.ssi.exceptions import SSIAuthenticationError
from trading_simulator.config.constants import MarketDataSource
from trading_simulator.config.settings import Settings
from trading_simulator.data.normalization.market_event_mapper import map_ssi_sdk_message
from trading_simulator.services.ssi_credential_service import SSICredentials

_EVENT_QUEUE_SIZE = 512
_MAX_OBSERVED_KEYS = 100
_QUOTE_MAX_RECEIPT_AGE_SECONDS = 5.0



class SSIWebSocketClient:
    """One lifespan-owned SSI SDK market-data stream; never imports trading APIs."""

    def __init__(
        self, settings: Settings, credentials: SSICredentials, runtime: Any = None
    ) -> None:
        self._settings = settings
        self._credentials = credentials
        self._runtime = runtime
        self._auth: Any | None = None
        self._streaming: Any | None = None
        self._message_types: tuple[type, ...] = ()
        self._ignored_message_types: tuple[type, ...] = ()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._queue: asyncio.Queue[object] | None = None
        self._task: asyncio.Task[None] | None = None
        self._consumer_task: asyncio.Task[None] | None = None
        self._auth_ready = asyncio.Event()
        self._subscription_lock = asyncio.Lock()
        self._base_symbols: set[str] = set()
        self._viewed_symbol: str | None = None
        self._subscribed_symbols: set[str] = set()
        self._status = "NOT_STARTED"
        self._reason: str | None = "SSI_STREAM_NOT_STARTED"
        self._updated_at: datetime | None = None
        self._reconnect_count = 0
        self._events_received = 0
        self._events_observed = 0
        self._events_sent_to_pipeline = 0
        self._events_blocked = 0
        self._dropped_events = 0
        self._heartbeats_received = 0
        self._last_heartbeat_at: datetime | None = None
        self._last_event_type: str | None = None
        self._last_event_status: str | None = None
        self._last_event_reason: str | None = None
        self._index_subscriptions: tuple[str, ...] = ()
        self._observed_events: OrderedDict[tuple[str, str], dict[str, object]] = OrderedDict()
        self._receipt_times: dict[tuple[str, str], tuple[float, int]] = {}
        self._connection_generation = 0
        self._pending_display: OrderedDict[tuple[str, str], dict[str, object]] = OrderedDict()

    @property
    def status_payload(self) -> dict[str, object]:
        return {
            "websocket_status": self._status,
            "websocket_reason": self._reason,
            "websocket_updated_at": self._updated_at,
            "reconnect_count": self._reconnect_count,
            "subscribed_symbol_count": len(self._subscribed_symbols),
            "subscribed_index_codes": list(self._index_subscriptions),
            "events_received": self._events_received,
            "events_observed": self._events_observed,
            "events_sent_to_pipeline": self._events_sent_to_pipeline,
            "events_blocked": self._events_blocked,
            "dropped_events": self._dropped_events,
            "heartbeats_received": self._heartbeats_received,
            "last_heartbeat_at": self._last_heartbeat_at,
            "last_event_type": self._last_event_type,
            "last_event_status": self._last_event_status,
            "last_event_reason": self._last_event_reason,
            "market_flag_status": "UNKNOWN",
            "quote_simulation_policy": {
                "status": "SIMULATION_ASSUMPTION",
                "price_unit": "VND",
                "quantity_unit": "SHARES",
                "freshness_basis": "MONOTONIC_RECEIPT_AGE",
                "max_receipt_age_seconds": _QUOTE_MAX_RECEIPT_AGE_SECONDS,
                "ordering_basis": "INTERNAL_RECEIPT_ORDER",
                "update_semantics": "UNCONFIRMED",
                "matching_eligible": False,
            },
            "observed_events": [
                self._with_receipt_status(key, value)
                for key, value in reversed(self._observed_events.items())
            ],
        }

    async def start(self, initial_symbols: tuple[str, ...] = ()) -> None:
        """Start one long-running connection task without blocking FastAPI startup."""
        if self._task is not None:
            return
        self._base_symbols = {
            symbol.strip().upper() for symbol in initial_symbols if symbol.strip()
        }
        self._loop = asyncio.get_running_loop()
        self._queue = asyncio.Queue(maxsize=_EVENT_QUEUE_SIZE)
        self._set_status("CONNECTING", "SSI_SDK_CONNECTION_STARTING")
        self._task = asyncio.create_task(self._run(), name="ssi-market-data-stream")

    async def stop(self) -> None:
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._auth = None
        self._streaming = None
        self._set_status("STOPPED", "SSI_STREAM_SHUTDOWN")
        self._auth_ready.set()

    async def set_viewed_symbol(self, symbol: str) -> None:
        """Keep the currently viewed symbol subscribed without accumulating old views."""
        normalized = symbol.strip().upper()
        if not normalized or len(normalized) > 16 or (
            self._runtime is not None and normalized not in self._runtime.ssi_symbols(datetime.now(UTC))
        ):
            return
        async with self._subscription_lock:
            self._viewed_symbol = normalized
            await self._reconcile_symbol_subscriptions_locked()

    async def set_active_symbols(self, symbols: tuple[str, ...] | list[str] | set[str]) -> None:
        """Reconcile held/open-order symbols without duplicating the viewed symbol."""
        normalized = {
            symbol.strip().upper()
            for symbol in symbols
            if isinstance(symbol, str) and symbol.strip() and len(symbol.strip()) <= 16
        }
        if self._runtime is not None:
            normalized.intersection_update(self._runtime.ssi_symbols(datetime.now(UTC)))
        async with self._subscription_lock:
            self._base_symbols = normalized
            await self._reconcile_symbol_subscriptions_locked()

    def latest_symbol_observations(self, symbol: str) -> dict[str, dict[str, object] | None]:
        """O(D) display read for one symbol; Quote receipt freshness uses monotonic time."""
        normalized = symbol.strip().upper()
        result: dict[str, dict[str, object] | None] = {"trade": None, "quote": None, "master": None}
        for event_type, key in (("TRADE", "trade"), ("QUOTE", "quote"), ("MARKET_MASTER", "master")):
            stored = self._observed_events.get((event_type, normalized))
            if stored is None:
                continue
            event = self._with_receipt_status((event_type, normalized), stored)
            fields = event.get("fields")
            if isinstance(fields, dict):
                event["fields"] = dict(fields)
            result[key] = event
        return result

    def _with_receipt_status(
        self, key: tuple[str, str], stored: dict[str, object]
    ) -> dict[str, object]:
        """O(1) lazy freshness gate, without a timer, source timestamp parsing or writes."""
        event = dict(stored)
        receipt = self._receipt_times.get(key)
        age = max(0.0, monotonic() - receipt[0]) if receipt is not None else None
        event["received_age_seconds"] = round(age, 3) if age is not None else None
        event["source_age_seconds"] = None
        if key[0] != "QUOTE":
            event["freshness_status"] = "UNKNOWN"
            event["freshness_reason"] = "SOURCE_TIMESTAMP_TIMEZONE_UNCONFIRMED"
            return event
        if self._status != "CONNECTED":
            status, reason = "UNAVAILABLE", "SSI_STREAM_DISCONNECTED"
        elif receipt is None or receipt[1] != self._connection_generation:
            status, reason = "UNAVAILABLE", "QUOTE_CONNECTION_INVALIDATED"
        elif age is None or age > _QUOTE_MAX_RECEIPT_AGE_SECONDS:
            status, reason = "STALE", "QUOTE_RECEIPT_AGE_EXCEEDS_5_SECONDS"
        elif not any(stored.get("fields", {}).get(side) for side in ("bids", "asks")):
            status, reason = "UNAVAILABLE", "NO_VALID_VISIBLE_DEPTH"
        else:
            status, reason = "FRESH_RECEIPT", "SIMULATION_ASSUMPTION_RECEIPT_ONLY"
        event["freshness_status"] = status
        event["freshness_reason"] = reason
        event["simulation_receipt_eligible"] = status == "FRESH_RECEIPT"
        # Fresh reception alone never admits liquidity or confirms SSI session/security status.
        event["matching_eligible"] = False
        return event

    async def _reconcile_symbol_subscriptions_locked(self) -> None:
        if self._streaming is None:
            return
        desired = set(self._base_symbols)
        if self._viewed_symbol:
            desired.add(self._viewed_symbol)
        if self._runtime is not None:
            desired.intersection_update(self._runtime.ssi_symbols(datetime.now(UTC)))
        obsolete = sorted(self._subscribed_symbols - desired)
        missing = sorted(desired - self._subscribed_symbols)
        try:
            for start in range(0, len(obsolete), _EVENT_QUEUE_SIZE):
                await self._streaming.unsubscribe_symbol(obsolete[start : start + _EVENT_QUEUE_SIZE])
                await self._streaming.unsubscribe_market(obsolete[start : start + _EVENT_QUEUE_SIZE])
            for start in range(0, len(missing), _EVENT_QUEUE_SIZE):
                batch = missing[start : start + _EVENT_QUEUE_SIZE]
                await self._streaming.subscribe_symbol_trade(batch)
                await self._streaming.subscribe_symbol_quote(batch)
                await self._streaming.subscribe_market(batch)
            self._subscribed_symbols = desired
            self._reason = None
        except Exception:
            self._reason = "SSI_SYMBOL_SUBSCRIPTION_RECONCILIATION_FAILED"
            self._updated_at = datetime.now(UTC)

    async def get_access_token(self) -> str:
        """Share the SDK token with REST V3; never create a second SSI auth session."""
        await self._auth_ready.wait()
        auth = self._auth
        if auth is None:
            raise SSIAuthenticationError("SSI SDK market-data authentication is unavailable.")
        try:
            token = await auth.ensure_authenticated()
        except Exception:
            raise SSIAuthenticationError(
                "SSI SDK market-data authentication is unavailable."
            ) from None
        access_token = token if isinstance(token, str) else getattr(token, "access_token", None)
        if not isinstance(access_token, str) or not access_token.strip():
            raise SSIAuthenticationError("SSI SDK did not provide an access token.")
        return access_token

    async def headers(self) -> Mapping[str, str]:
        token = await self.get_access_token()
        return {"Authorization": f"Bearer {token}", "Accept": "application/json"}

    async def aclose(self) -> None:
        """The shared SDK context is owned and closed by this client's lifespan task."""

    @asynccontextmanager
    async def market_data_auth(self):
        """One SDK auth context for REST and Market Data WebSocket, without OTP."""
        from ssi_sdk import AsyncAuth, Config

        config = Config(
            api_url=self._settings.ssi_base_url,
            streaming_url=_sdk_streaming_url(self._settings.ssi_ws_url),
            api_key=self._credentials.api_key,
            api_secret=self._credentials.api_secret,
            auto_reconnect=True,
            log_level="CRITICAL",
        )
        async with AsyncAuth(config) as auth:
            try:
                await auth.authenticate()
            except Exception:
                self._auth_ready.set()
                raise SSIAuthenticationError("SSI_MARKET_DATA_AUTHENTICATION_FAILED") from None
            self._auth = auth
            self._auth_ready.set()
            try:
                yield auth
            finally:
                self._auth = None

    async def _run(self) -> None:
        try:
            try:
                from ssi_sdk import AsyncStream
                from ssi_sdk.models.streaming import (
                    ForeignRoomMessage,
                    HeartbeatMessage,
                    MarketFlagMessage,
                    MarketDataMessage,
                    MarketStatusMessage,
                    QuoteMessage,
                    TradeMessage,
                )
            except ImportError:
                self._set_status("BLOCKED", "SSI_SDK_OR_REQUIRED_MESSAGE_TYPES_UNAVAILABLE")
                self._auth_ready.set()
                return

            self._message_types = (
                TradeMessage,
                QuoteMessage,
                MarketFlagMessage,
                MarketDataMessage,
                MarketStatusMessage,
            )
            self._ignored_message_types = (ForeignRoomMessage, HeartbeatMessage)
            async with self.market_data_auth() as auth:
                async with AsyncStream(auth) as stream:
                    self._streaming = stream.streaming
                    self._streaming.on_connection = self._on_connection
                    self._streaming.on_data = self._on_data
                    self._streaming.on_heartbeat = self._on_heartbeat
                    self._consumer_task = asyncio.create_task(
                        self._consume_messages(), name="ssi-market-data-normalizer"
                    )
                    await self._streaming.connect()
                    await self._subscribe_initial()
                    # SDK reconnect handling restores prior subscriptions on reconnect.
                    await self._streaming.list_subscription()
                    self._set_status("CONNECTED")
                    await self._streaming.wait()
        except asyncio.CancelledError:
            raise
        except SSIAuthenticationError:
            self._set_status("UNAVAILABLE", "SSI_MARKET_DATA_AUTHENTICATION_FAILED")
        except Exception:
            if self._status not in {"BLOCKED", "UNAVAILABLE"}:
                self._set_status("UNAVAILABLE", "SSI_STREAM_CONNECTION_FAILED")
        finally:
            if self._status == "CONNECTED":
                self._set_status("UNAVAILABLE", "SSI_STREAM_ENDED")
            self._auth_ready.set()
            consumer = self._consumer_task
            self._consumer_task = None
            if consumer is not None and not consumer.done():
                consumer.cancel()
                try:
                    await consumer
                except asyncio.CancelledError:
                    pass
            self._streaming = None
            self._auth = None
            await self._flush_display_observations()

    async def _subscribe_initial(self) -> None:
        async with self._subscription_lock:
            symbols = set(self._base_symbols)
            if self._viewed_symbol:
                symbols.add(self._viewed_symbol)
            if self._runtime is not None:
                symbols.intersection_update(self._runtime.ssi_symbols(datetime.now(UTC)))
            ordered_symbols = sorted(symbols)
            for start in range(0, len(ordered_symbols), _EVENT_QUEUE_SIZE):
                batch = ordered_symbols[start : start + _EVENT_QUEUE_SIZE]
                outcomes = await asyncio.gather(
                    self._streaming.subscribe_symbol_trade(batch),
                    self._streaming.subscribe_symbol_quote(batch),
                    self._streaming.subscribe_market(batch),
                    return_exceptions=True,
                )
                if any(isinstance(outcome, Exception) for outcome in outcomes):
                    self._last_event_reason = "SSI_SYMBOL_CHANNEL_SUBSCRIPTION_PARTIAL"
            self._subscribed_symbols = symbols
            try:
                await self._streaming.subscribe_market_flag()
            except Exception:
                # A missing optional flag channel must not stop Trade/Quote reception.
                self._last_event_reason = "SSI_MARKET_FLAG_SUBSCRIPTION_UNAVAILABLE"

    def _on_connection(self, event: object) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        raw_state = getattr(event, "state", "unknown")
        state = str(getattr(raw_state, "value", raw_state)).strip().casefold()
        count = getattr(event, "reconnect_count", self._reconnect_count)
        loop.call_soon_threadsafe(self._record_connection, state, count)

    def _record_connection(self, state: str, reconnect_count: object) -> None:
        if isinstance(reconnect_count, int) and reconnect_count >= 0:
            self._reconnect_count = reconnect_count
        if state in {"connected", "reconnected"}:
            # Each connection boundary invalidates queued frames and previous Quote receipts.
            self._invalidate_quote_receipts()
            self._set_status("CONNECTED")
            if state == "reconnected":
                asyncio.create_task(self._synchronize_subscriptions())
        elif state == "disconnected":
            self._set_status("RECONNECTING", "SSI_SDK_RECONNECTING")
        elif state == "failed":
            self._set_status("UNAVAILABLE", "SSI_SDK_RECONNECT_FAILED")

    async def _synchronize_subscriptions(self) -> None:
        """Reconcile changed view subscriptions after the SDK has restored its topics."""
        if self._streaming is None:
            return
        async with self._subscription_lock:
            await self._reconcile_symbol_subscriptions_locked()

    def _on_data(self, message: object) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        loop.call_soon_threadsafe(
            self._enqueue_message, message, monotonic(), datetime.now(UTC),
            self._connection_generation,
        )

    def _on_heartbeat(self, _: object) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        loop.call_soon_threadsafe(self._record_heartbeat)

    def _record_heartbeat(self) -> None:
        self._heartbeats_received += 1
        self._last_heartbeat_at = datetime.now(UTC)
        self._updated_at = self._last_heartbeat_at

    def _enqueue_message(
        self, message: object, received_monotonic: float,
        received_at_utc: datetime, generation: int,
    ) -> None:
        queue = self._queue
        if queue is None:
            return
        if isinstance(message, self._ignored_message_types):
            return
        if self._message_types and not isinstance(message, self._message_types):
            self._events_blocked += 1
            self._last_event_type = type(message).__name__
            self._last_event_status = "BLOCKED"
            self._last_event_reason = "UNSUPPORTED_SSI_SDK_MESSAGE"
            return
        if queue.full():
            self._invalidate_quote_receipts()
            self._dropped_events += 1
            self._last_event_status = "UNAVAILABLE"
            self._last_event_reason = "SSI_EVENT_QUEUE_FULL"
            self._updated_at = datetime.now(UTC)
            return
        queue.put_nowait((message, received_monotonic, received_at_utc, generation))

    async def _consume_messages(self) -> None:
        queue = self._queue
        if queue is None:
            return
        deadline = None
        while True:
            try:
                item = await asyncio.wait_for(queue.get(), max(0.0, deadline - monotonic())) if deadline is not None else await queue.get()
            except TimeoutError:
                await self._flush_display_observations()
                deadline = monotonic() + 60 if self._pending_display else None
                continue
            message, received_monotonic, received_at_utc, generation = item
            try:
                if generation == self._connection_generation and self._status == "CONNECTED":
                    self._record_observation(message, received_monotonic, received_at_utc, generation)
                    await self._dispatch_normalized(message, received_monotonic, received_at_utc, generation)
            except Exception:
                self._invalidate_quote_receipts()
                self._events_blocked += 1
                self._last_event_status = "UNAVAILABLE"
                self._last_event_reason = "SSI_OBSERVATION_SERIALIZATION_FAILED"
                self._updated_at = datetime.now(UTC)
            finally:
                queue.task_done()
            if self._pending_display and deadline is None:
                deadline = monotonic() + 60
            if len(self._pending_display) >= _EVENT_QUEUE_SIZE:
                await self._flush_display_observations()
                deadline = monotonic() + 60 if self._pending_display else None

    async def _flush_display_observations(self) -> None:
        """Coalesce receipt observations, then write one bounded DB-only batch."""
        if self._runtime is None or not self._pending_display:
            return
        batch = list(self._pending_display.values())[:512]
        try:
            await asyncio.to_thread(self._runtime.persist_ssi_display_observations, batch)
        except Exception:
            self._last_event_reason = "SSI_DISPLAY_CACHE_WRITE_FAILED"
            return
        for event in batch:
            key = (str(event["event_type"]), str(event.get("symbol") or event.get("board") or ""))
            if self._pending_display.get(key) is event:
                self._pending_display.pop(key, None)

    async def _dispatch_normalized(
        self, message: object, received: float, received_at: datetime, generation: int,
    ) -> None:
        mapping = map_ssi_sdk_message(message)
        runtime = self._runtime
        if runtime is None or generation != self._connection_generation or self._status != "CONNECTED":
            return
        if mapping.validated_book_payload is not None and not runtime.read_only:
            deadline = received + _QUOTE_MAX_RECEIPT_AGE_SECONDS
            result = None
            for scope_id in runtime.active_liquidity_sessions(MarketDataSource.SSI, received_at):
                if monotonic() >= deadline:
                    break
                with runtime._session_factory() as session:
                    result = await runtime.ssi_snapshot_pipeline(
                        session, simulation_session_id=scope_id,
                        max_age=timedelta(seconds=_QUOTE_MAX_RECEIPT_AGE_SECONDS),
                        receipt_expires_at=deadline,
                        received_at=received_at, timestamp_raw=mapping.timestamp_raw,
                    ).ingest(mapping.validated_book_payload)
            if result is not None:
                self._last_event_status = result.status.value
                self._last_event_reason = result.reason
            return
        if mapping.event is not None:
            result = await runtime.events.dispatch(mapping.event)
            self._events_sent_to_pipeline += 1
            self._last_event_status = result.status
            self._last_event_reason = result.reason
        else:
            self._last_event_reason = mapping.reason

    def _record_observation(
        self, message: object, received_monotonic: float,
        received_at_utc: datetime, generation: int,
    ) -> None:
        """O(D) per message for D depth slots, bounded by the existing observation buffer."""
        event = _observation_payload(message)
        if event is None:
            self._events_blocked += 1
            self._last_event_type = type(message).__name__
            self._last_event_status = "BLOCKED"
            self._last_event_reason = "UNSUPPORTED_SSI_OBSERVATION_TYPE"
            self._updated_at = datetime.now(UTC)
            return
        self._events_received += 1
        self._events_observed += 1
        self._last_event_type = str(event["event_type"])
        self._last_event_status = "OBSERVED_ONLY"
        self._last_event_reason = "SEPARATED_FROM_SIMULATION_EXECUTION_PIPELINE"
        self._updated_at = datetime.now(UTC)
        key = (
            str(event["event_type"]),
            str(event.get("symbol") or event.get("board") or ""),
        )
        event["received_at_utc"] = received_at_utc.isoformat().replace("+00:00", "Z")
        previous = self._observed_events.get(key)
        if key[0] == "QUOTE":
            # Compare depth, ignoring source time. This is payload equality, not an SSI event ID.
            duplicate = previous is not None and previous.get("fields") == event.get("fields")
            event["depth_update_status"] = "UNCHANGED_DEPTH" if duplicate else "UNCONFIRMED_UPDATE"
            event["liquidity_status"] = "BLOCKED"
            event["liquidity_reason"] = "OBSERVED_SESSION_SECURITY_STATUS_AND_QUOTE_UPDATE_SEMANTICS_REQUIRED"
            event["liquidity_replenished"] = False
        self._receipt_times[key] = (received_monotonic, generation)
        self._observed_events[key] = event
        pending = self._pending_display.get(key)
        keep_pending = False
        if pending and pending.get("timestamp_raw") and event.get("timestamp_raw"):
            try:
                previous_at = datetime.fromisoformat(str(pending["timestamp_raw"]).replace("/", "-"))
                current_at = datetime.fromisoformat(str(event["timestamp_raw"]).replace("/", "-"))
                keep_pending = previous_at.utcoffset() != current_at.utcoffset() or current_at < previous_at
            except ValueError:
                keep_pending = True
        if not keep_pending:
            self._pending_display[key] = event
        while len(self._pending_display) > 512:
            self._pending_display.popitem(last=False)
        self._observed_events.move_to_end(key)
        while len(self._observed_events) > _MAX_OBSERVED_KEYS:
            evicted_key, _ = self._observed_events.popitem(last=False)
            self._receipt_times.pop(evicted_key, None)

    def _invalidate_quote_receipts(self) -> None:
        """O(1) receipt invalidation, O(S) clearing S source readiness entries."""
        self._connection_generation += 1
        if self._runtime is not None:
            self._runtime.reset_ssi_live_evidence()

    def _set_status(self, status: str, reason: str | None = None) -> None:
        if status != "CONNECTED" and self._status == "CONNECTED":
            self._invalidate_quote_receipts()
        self._status = status
        if self._runtime is not None:
            self._runtime.ssi_connected = status == "CONNECTED"
        self._reason = reason
        self._updated_at = datetime.now(UTC)


def _observation_payload(message: object) -> dict[str, object] | None:
    message_type = type(message).__name__
    timestamp = getattr(message, "trading_time", None)
    payload: dict[str, object]
    symbol = getattr(message, "symbol", None)
    if message_type == "TradeMessage":
        payload = {
            "event_type": "TRADE",
            "symbol": _safe_text(symbol),
            "timestamp_raw": _safe_text(timestamp),
            "fields": {
                "price": _safe_text(getattr(message, "price", None)),
                "quantity": _safe_text(getattr(message, "quantity", None)),
                "side": _safe_text(getattr(message, "side", None)),
                "total_volume": _safe_text(getattr(message, "total_volume", None)),
                "open": _safe_text(getattr(message, "open", None)),
                "high": _safe_text(getattr(message, "high", None)),
                "low": _safe_text(getattr(message, "low", None)),
                "average": _safe_text(getattr(message, "avg", None)),
            },
        }
    elif message_type == "QuoteMessage":
        bid_prices = getattr(message, "bid_prices", None)
        bid_quantities = getattr(message, "bid_volumes", None)
        ask_prices = getattr(message, "ask_prices", None)
        ask_quantities = getattr(message, "ask_volumes", None)
        payload = {
            "event_type": "QUOTE",
            "symbol": _safe_text(symbol),
            "timestamp_raw": _safe_text(timestamp),
            "depth_semantics": "UNCONFIRMED",
            "unit_status": "SIMULATION_ASSUMPTION",
            "price_unit": "VND",
            "quantity_unit": "SHARES",
            "ordering_basis": "INTERNAL_RECEIPT_ORDER",
            "fields": {
                "bids": sorted(_display_levels(bid_prices, bid_quantities), key=lambda level: Decimal(level["price"]), reverse=True),
                "asks": sorted(_display_levels(ask_prices, ask_quantities), key=lambda level: Decimal(level["price"])),
            },
        }
    elif message_type == "MarketDataMessage":
        payload = {
            "event_type": "MARKET_MASTER",
            "symbol": _safe_text(symbol),
            "board": _safe_text(getattr(message, "board", None)),
            "timestamp_raw": _safe_text(timestamp),
            "fields": {
                "ceiling": _safe_text(getattr(message, "ceiling", None)),
                "floor": _safe_text(getattr(message, "floor", None)),
                "reference_price": _safe_text(getattr(message, "ref_price", None)),
            },
        }
    elif message_type == "MarketStatusMessage":
        payload = {
            "event_type": "MARKET_STATUS",
            "board": _safe_text(getattr(message, "market", None)),
            "status_raw": _safe_text(getattr(message, "status", None)),
            "trading_date_raw": _safe_text(getattr(message, "trading_date", None)),
        }
    elif message_type == "MarketFlagMessage":
        payload = {
            "event_type": "MARKET_FLAG",
            "board": _safe_text(getattr(message, "board", None)),
            "timestamp_raw": _safe_text(timestamp),
            "flag_raw": _safe_text(getattr(message, "flag", None)),
            "market_status": "UNKNOWN",
        }
    else:
        return None
    payload.update(
        {
            "source": "SSI",
            "data_status": "OBSERVED",
            "freshness_status": "UNKNOWN",
            "matching_eligible": False,
        }
    )
    return payload


def _safe_text(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, (bool, str, int)):
        return str(value)
    if isinstance(value, (float, Decimal)):
        try:
            number = Decimal(str(value))
        except InvalidOperation:
            return None
        return str(number) if number.is_finite() else None
    return None


def _display_levels(prices: object, quantities: object) -> list[dict[str, str]]:
    if not isinstance(prices, (list, tuple)) or not isinstance(quantities, (list, tuple)):
        return []
    if len(prices) != len(quantities):
        return []
    levels: list[dict[str, str]] = []
    for price, quantity in zip(prices, quantities, strict=True):
        price_text = _safe_text(price)
        quantity_text = _safe_text(quantity)
        try:
            invalid_level = (
                price_text is None
                or quantity_text is None
                or Decimal(price_text) <= 0
                or Decimal(quantity_text) <= 0
                or Decimal(quantity_text) != Decimal(quantity_text).to_integral_value()
            )
        except InvalidOperation:
            invalid_level = True
        if not invalid_level and price_text is not None and quantity_text is not None:
            levels.append({"price": price_text, "quantity": quantity_text})
    return levels


def _sdk_streaming_url(value: str) -> str:
    """Use the SDK's documented V3 path when .env contains only its host."""
    candidate = value.strip()
    if not candidate:
        return candidate
    parsed = urlsplit(candidate)
    if (
        parsed.scheme == "wss"
        and parsed.netloc.casefold() == "stream.ssi.com.vn"
        and parsed.path in {"", "/"}
    ):
        return parsed._replace(path="/ws/v3").geturl()
    return candidate
