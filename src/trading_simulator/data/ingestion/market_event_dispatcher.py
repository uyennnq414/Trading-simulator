from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import json
from typing import Any
from uuid import UUID

from sqlalchemy import and_, func, inspect, insert, or_, select

from trading_simulator.core.conditional_orders.conditional_order_service import (
    ConditionalOrderService,
    TradeObservation,
)
from trading_simulator.core.market.market_state import SessionStatus, TradeState
from trading_simulator.data.database.models import (
    ConditionalOrderRecord,
    MarketIndexSnapshot,
    MarketEventReceipt,
    MarketQuote as MarketQuoteRecord,
    MarketSessionStatusObservation,
    Security,
)
from trading_simulator.data.database.connection import retry_idempotent_operation
from trading_simulator.data.ingestion.market_events import (
    IndexEvent,
    MarketEvent,
    MarketStatusEvent,
    QuoteEvent,
    TradeEvent,
)
from trading_simulator.data.validation.market_data_validator import MarketDataValidator
from trading_simulator.services.shared_runtime import SharedRuntime


@dataclass(frozen=True, slots=True)
class DispatchResult:
    event_type: str
    status: str
    source: str
    symbol_or_code: str
    reason: str | None = None


class MarketEventDispatcher:
    """Route explicit normalized market events without converting event types."""

    def __init__(self, runtime: SharedRuntime) -> None:
        self._runtime = runtime

    async def dispatch(self, event: MarketEvent) -> DispatchResult:
        """Retry receipt-protected dispatch after transient SQLite BUSY/LOCKED errors."""
        return await retry_idempotent_operation(lambda: self._dispatch_once(event))

    async def _dispatch_once(self, event: MarketEvent) -> DispatchResult:
        if isinstance(event, QuoteEvent):
            return await self._quote(event)
        if isinstance(event, TradeEvent):
            return await self._trade(event)
        if isinstance(event, IndexEvent):
            return await self._index(event)
        if isinstance(event, MarketStatusEvent):
            return await self._market_status(event)
        raise TypeError("Unsupported market event type.")

    async def _quote(self, event: QuoteEvent) -> DispatchResult:
        at = _utc(event.quote.observed_at)
        quote = event.quote.model_copy(
            update={
                "symbol": event.quote.symbol.strip().upper(),
                "source": event.quote.source.upper(),
                "observed_at": at,
            }
        )
        try:
            runtime = self._runtime.for_source(quote.source)
        except ValueError:
            return DispatchResult("QUOTE", "REJECTED", quote.source, quote.symbol, "INVALID_SOURCE")
        symbol = quote.symbol
        reason = _event_validation(event.source_event_id, at)
        if reason or quote.last_price is None and quote.bid_price is None and quote.ask_price is None:
            return DispatchResult("QUOTE", "REJECTED", runtime.source.value, symbol, reason or "EMPTY_QUOTE")
        try:
            MarketDataValidator().validate_quote(quote)
        except ValueError as exc:
            return DispatchResult("QUOTE", "REJECTED", runtime.source.value, symbol, str(exc))
        async with runtime.symbol_lock(symbol):
            latest_market_at = _latest_symbol_time(runtime, symbol)
            if latest_market_at is not None and at < latest_market_at:
                return DispatchResult("QUOTE", "STALE", runtime.source.value, symbol)
            disposition = _watermark(runtime, "QUOTE", symbol, at, event.source_event_id)
            if disposition:
                return DispatchResult("QUOTE", disposition, runtime.source.value, symbol)
            with self._runtime._session_factory() as session:
                columns = {column["name"] for column in inspect(session.connection()).get_columns("market_quotes")}
                required = {
                    "symbol", "source", "observed_at", "last_price", "last_quantity",
                    "reference_price", "bid_price", "bid_quantity", "ask_price",
                    "ask_quantity", "change_percent",
                }
                if not required.issubset(columns):
                    return DispatchResult("QUOTE", "BLOCKED", runtime.source.value, symbol, "MARKET_QUOTE_SCHEMA_UNAVAILABLE")
                if not inspect(session.connection()).has_table(MarketEventReceipt.__tablename__):
                    return DispatchResult("QUOTE", "BLOCKED", runtime.source.value, symbol, "MARKET_EVENT_RECEIPT_MIGRATION_REQUIRED")
                latest_at = session.scalar(select(func.max(MarketQuoteRecord.observed_at)).where(
                    MarketQuoteRecord.symbol == symbol,
                    MarketQuoteRecord.source == runtime.source.value,
                ))
                if latest_at is not None:
                    latest_at = latest_at.replace(tzinfo=UTC) if latest_at.tzinfo is None else latest_at
                    if at < latest_at:
                        return DispatchResult("QUOTE", "STALE", runtime.source.value, symbol)
                receipt_disposition = _completed_receipt(
                    session,
                    source=runtime.source.value,
                    event_type="QUOTE",
                    scope=symbol,
                    event_id=event.source_event_id,
                    at=at,
                    payload={
                        "source": runtime.source.value,
                        "symbol": symbol,
                        "observed_at": at.isoformat(),
                        "last_price": quote.last_price,
                        "last_quantity": quote.last_quantity,
                        "reference_price": quote.reference_price,
                        "bid_price": quote.bid_price,
                        "bid_quantity": quote.bid_quantity,
                        "ask_price": quote.ask_price,
                        "ask_quantity": quote.ask_quantity,
                        "change_percent": str(quote.change_percent) if quote.change_percent is not None else None,
                    },
                )
                if receipt_disposition:
                    if receipt_disposition == "DUPLICATE":
                        runtime.market_watch.update_quote(quote)
                        runtime.market_state.update_quote_observation(symbol, at)
                        self._runtime.invalidate_liquidity_after(runtime.source, symbol, at)
                        _remember(runtime, "QUOTE", symbol, at, event.source_event_id)
                    return DispatchResult("QUOTE", receipt_disposition, runtime.source.value, symbol)
                stored = session.execute(
                    select(
                        MarketQuoteRecord.last_price,
                        MarketQuoteRecord.last_quantity,
                        MarketQuoteRecord.reference_price,
                        MarketQuoteRecord.bid_price,
                        MarketQuoteRecord.bid_quantity,
                        MarketQuoteRecord.ask_price,
                        MarketQuoteRecord.ask_quantity,
                        MarketQuoteRecord.change_percent,
                    ).where(
                        MarketQuoteRecord.symbol == symbol,
                        MarketQuoteRecord.source == runtime.source.value,
                        MarketQuoteRecord.observed_at == at,
                    )
                ).first()
                if stored is not None:
                    if _same_quote(stored, quote):
                        runtime.market_watch.update_quote(quote.model_copy(update={"symbol": symbol}))
                        runtime.market_state.update_quote_observation(symbol, at)
                        self._runtime.invalidate_liquidity_after(runtime.source, symbol, at)
                        _remember(runtime, "QUOTE", symbol, at, event.source_event_id)
                        session.commit()
                        return DispatchResult("QUOTE", "DUPLICATE", runtime.source.value, symbol)
                    runtime.market_watch.mark_reconciliation(symbol)
                    self._runtime.invalidate_liquidity(runtime.source, symbol)
                    return DispatchResult("QUOTE", "QUARANTINED", runtime.source.value, symbol, "TIMESTAMP_COLLISION")
                values = {
                    "symbol": symbol,
                    "source": runtime.source.value,
                    "observed_at": at,
                    "last_price": quote.last_price,
                    "last_quantity": quote.last_quantity,
                    "reference_price": quote.reference_price,
                    "bid_price": quote.bid_price,
                    "bid_quantity": quote.bid_quantity,
                    "ask_price": quote.ask_price,
                    "ask_quantity": quote.ask_quantity,
                    "change_percent": quote.change_percent,
                }
                if "payload" in columns:
                    values["payload"] = {"source_event_id": event.source_event_id}
                values = {key: value for key, value in values.items() if key in columns}
                session.execute(insert(MarketQuoteRecord.__table__).values(**values))
                session.commit()
            runtime.market_watch.update_quote(quote.model_copy(update={"symbol": symbol}))
            runtime.market_state.update_quote_observation(symbol, at)
            self._runtime.invalidate_liquidity_after(runtime.source, symbol, at)
            _remember(runtime, "QUOTE", symbol, at, event.source_event_id)
        return DispatchResult(
            "QUOTE", "ACCEPTED", runtime.source.value, symbol,
            "LIQUIDITY_REQUIRES_VALIDATED_BOOK",
        )

    async def _trade(self, event: TradeEvent) -> DispatchResult:
        try:
            runtime = self._runtime.for_source(event.source)
        except ValueError:
            return DispatchResult("TRADE", "REJECTED", event.source, event.symbol.upper(), "INVALID_SOURCE")
        symbol = event.symbol.strip().upper()
        if runtime.source.value == "SSI":
            return DispatchResult("TRADE", "BLOCKED", "SSI", symbol, "SSI_TRADE_CONTRACT_UNCONFIRMED")
        at = _utc(event.observed_at)
        reason = _event_validation(event.source_event_id, at)
        if reason:
            return DispatchResult("TRADE", "REJECTED", runtime.source.value, symbol, reason)
        if (
            not event.valid
            or event.quarantined
            or not hasattr(event.price, "is_finite")
            or not event.price.is_finite()
            or event.price <= 0
            or event.quantity <= 0
        ):
            return DispatchResult("TRADE", "REJECTED", runtime.source.value, symbol, "INVALID_OR_QUARANTINED_TRADE")
        async with runtime.symbol_lock(symbol):
            with self._runtime._session_factory() as session:
                inspector = inspect(session.connection())
                if not inspector.has_table(ConditionalOrderRecord.__tablename__):
                    return DispatchResult("TRADE", "BLOCKED", runtime.source.value, symbol, "CONDITIONAL_ORDER_SCHEMA_UNAVAILABLE")
                if not inspector.has_table(MarketEventReceipt.__tablename__):
                    return DispatchResult("TRADE", "BLOCKED", runtime.source.value, symbol, "MARKET_EVENT_RECEIPT_MIGRATION_REQUIRED")
                security_record = session.get(Security, symbol)
                if security_record is None:
                    return DispatchResult("TRADE", "REJECTED", runtime.source.value, symbol, "SECURITY_NOT_FOUND")
                market_status = runtime.market_state.session(security_record.exchange)
                if market_status is None:
                    return DispatchResult("TRADE", "DEFERRED", runtime.source.value, symbol, "MARKET_STATE_UNAVAILABLE")
                if not market_status.confirmed:
                    return DispatchResult("TRADE", "DEFERRED", runtime.source.value, symbol, "FRESH_MARKET_STATUS_REQUIRED")
                payload = {
                    "source": runtime.source.value,
                    "symbol": symbol,
                    "source_event_id": event.source_event_id,
                    "observed_at": at.isoformat(),
                    "price": str(event.price),
                    "quantity": event.quantity,
                    "valid": event.valid,
                    "quarantined": event.quarantined,
                }
                fingerprint = _fingerprint(payload)
                receipt = session.scalar(select(MarketEventReceipt).where(
                    MarketEventReceipt.source == runtime.source.value,
                    MarketEventReceipt.event_type == "TRADE",
                    MarketEventReceipt.scope_key == symbol,
                    MarketEventReceipt.source_event_id == event.source_event_id,
                ))
                if receipt is not None:
                    if receipt.fingerprint != fingerprint:
                        return DispatchResult("TRADE", "QUARANTINED", runtime.source.value, symbol, "EVENT_ID_COLLISION")
                    if receipt.status == "PROCESSED":
                        _remember(runtime, "TRADE", symbol, at, event.source_event_id)
                        return DispatchResult("TRADE", "DUPLICATE", runtime.source.value, symbol)
                    if receipt.status == "QUARANTINED":
                        return DispatchResult("TRADE", "QUARANTINED", runtime.source.value, symbol)
                else:
                    latest_market_at = _latest_symbol_time(runtime, symbol)
                    if latest_market_at is not None and at < latest_market_at:
                        return DispatchResult("TRADE", "STALE", runtime.source.value, symbol)
                    latest_at = session.scalar(select(func.max(MarketEventReceipt.observed_at)).where(
                        MarketEventReceipt.source == runtime.source.value,
                        MarketEventReceipt.event_type == "TRADE",
                        MarketEventReceipt.scope_key == symbol,
                    ))
                    if latest_at is not None:
                        latest_at = latest_at.replace(tzinfo=UTC) if latest_at.tzinfo is None else latest_at
                        if at < latest_at:
                            return DispatchResult("TRADE", "STALE", runtime.source.value, symbol)
                        if at == latest_at:
                            return DispatchResult("TRADE", "QUARANTINED", runtime.source.value, symbol, "DUPLICATE_TIMESTAMP")
                    receipt = MarketEventReceipt(
                        source=runtime.source.value,
                        event_type="TRADE",
                        scope_key=symbol,
                        source_event_id=event.source_event_id,
                        observed_at=at,
                        fingerprint=fingerprint,
                        payload=payload,
                        status="PENDING",
                    )
                    session.add(receipt)
                    session.commit()
                prior_pending = session.scalar(
                    select(MarketEventReceipt.receipt_id)
                    .where(
                        MarketEventReceipt.source == runtime.source.value,
                        MarketEventReceipt.event_type == "TRADE",
                        MarketEventReceipt.scope_key == symbol,
                        MarketEventReceipt.status == "PENDING",
                        MarketEventReceipt.observed_at < at,
                    )
                    .order_by(MarketEventReceipt.observed_at, MarketEventReceipt.receipt_id)
                    .limit(1)
                )
                if prior_pending is not None:
                    return DispatchResult("TRADE", "DEFERRED", runtime.source.value, symbol, "PRIOR_TRADE_EVENT_PENDING")
                if not market_status.matching_allowed:
                    receipt.status = "PROCESSED"
                    receipt.processed_at = datetime.now(UTC)
                    session.commit()
                    _remember(runtime, "TRADE", symbol, at, event.source_event_id)
                    return DispatchResult("TRADE", "IGNORED", runtime.source.value, symbol, "MATCHING_NOT_ALLOWED")
                receipt_id = receipt.receipt_id
                session.commit()
            cursor: UUID | None = None
            activated = 0
            while True:
                with self._runtime._session_factory() as session:
                    statement = (
                        select(ConditionalOrderRecord.simulation_session_id)
                        .where(
                            ConditionalOrderRecord.symbol == symbol,
                            ConditionalOrderRecord.market_data_source == runtime.source.value,
                            ConditionalOrderRecord.status == "ACTIVE",
                            *([ConditionalOrderRecord.simulation_session_id > cursor] if cursor else []),
                        )
                        .distinct()
                        .order_by(ConditionalOrderRecord.simulation_session_id)
                        .limit(512)
                    )
                    session_ids = list(session.scalars(statement))
                    session.commit()
                if not session_ids:
                    break
                cursor = session_ids[-1]
                for simulation_session_id in session_ids:
                    with self._runtime._session_factory() as session:
                        results = ConditionalOrderService(session).process_trade_event(
                            TradeObservation(
                                simulation_session_id=simulation_session_id,
                                symbol=symbol,
                                source=runtime.source.value,
                                source_event_id=event.source_event_id,
                                observed_at=at,
                                price=event.price,
                                quantity=event.quantity,
                                valid=event.valid,
                                quarantined=event.quarantined,
                            ),
                            market_state=runtime.market_state,
                        )
                        for result in results:
                            if result.managed_order is not None:
                                runtime.oms.restore_order(result.managed_order)
                                activated += 1
            _remember(runtime, "TRADE", symbol, at, event.source_event_id)
            runtime.market_state.update_trade(
                symbol,
                TradeState(event.source_event_id, at, event.price, event.quantity),
            )
            self._runtime.invalidate_liquidity_after(runtime.source, symbol, at)
            with self._runtime._session_factory() as session:
                receipt = session.get(MarketEventReceipt, receipt_id)
                if receipt is not None and receipt.status == "PENDING":
                    receipt.status = "PROCESSED"
                    receipt.processed_at = datetime.now(UTC)
                    session.commit()
        matching = await self._runtime.dispatch_symbol(runtime.source, symbol)
        return DispatchResult("TRADE", "ACCEPTED", runtime.source.value, symbol, f"activated={activated}; matching={matching}")

    async def _index(self, event: IndexEvent) -> DispatchResult:
        try:
            runtime = self._runtime.for_source(event.source)
        except ValueError:
            return DispatchResult("INDEX", "REJECTED", event.source, event.index_code.upper(), "INVALID_SOURCE")
        code = event.index_code.strip().upper()
        at = _utc(event.observed_at)
        reason = _event_validation(event.source_event_id, at)
        if reason:
            return DispatchResult("INDEX", "REJECTED", runtime.source.value, code, reason)
        if not hasattr(event.value, "is_finite") or not event.value.is_finite() or event.value <= 0:
            return DispatchResult("INDEX", "REJECTED", runtime.source.value, code, "INVALID_INDEX_VALUE")
        if event.price_type not in {"UNKNOWN", "REALTIME", "OFFICIAL_CLOSE", "POLICY_VALUATION"}:
            return DispatchResult("INDEX", "REJECTED", runtime.source.value, code, "INVALID_PRICE_TYPE")
        if event.price_type == "OFFICIAL_CLOSE" and (
            event.trading_date is None or not event.confirmation_reference
        ):
            return DispatchResult("INDEX", "REJECTED", runtime.source.value, code, "CLOSE_CONFIRMATION_REQUIRED")
        async with runtime.symbol_lock(f"INDEX:{code}"):
            disposition = _watermark(runtime, "INDEX", code, at, event.source_event_id)
            if disposition:
                return DispatchResult("INDEX", disposition, runtime.source.value, code)
            with self._runtime._session_factory() as session:
                columns = {column["name"] for column in inspect(session.connection()).get_columns("market_index_snapshots")}
                if not {"index_code", "source", "observed_at", "value"}.issubset(columns):
                    return DispatchResult("INDEX", "BLOCKED", runtime.source.value, code, "INDEX_SNAPSHOT_SCHEMA_UNAVAILABLE")
                if not inspect(session.connection()).has_table(MarketEventReceipt.__tablename__):
                    return DispatchResult("INDEX", "BLOCKED", runtime.source.value, code, "MARKET_EVENT_RECEIPT_MIGRATION_REQUIRED")
                latest_at = session.scalar(select(func.max(MarketIndexSnapshot.observed_at)).where(
                    MarketIndexSnapshot.index_code == code,
                    MarketIndexSnapshot.source == runtime.source.value,
                ))
                if latest_at is not None:
                    latest_at = latest_at.replace(tzinfo=UTC) if latest_at.tzinfo is None else latest_at
                    if at < latest_at:
                        return DispatchResult("INDEX", "STALE", runtime.source.value, code)
                receipt_disposition = _completed_receipt(
                    session,
                    source=runtime.source.value,
                    event_type="INDEX",
                    scope=code,
                    event_id=event.source_event_id,
                    at=at,
                    payload={
                        "source": runtime.source.value,
                        "index_code": code,
                        "observed_at": at.isoformat(),
                        "value": str(event.value),
                        "trading_date": event.trading_date.isoformat() if event.trading_date else None,
                        "price_type": event.price_type,
                        "confirmation_reference": event.confirmation_reference,
                    },
                )
                if receipt_disposition:
                    return DispatchResult("INDEX", receipt_disposition, runtime.source.value, code)
                existing = session.execute(
                    select(MarketIndexSnapshot.value).where(
                        MarketIndexSnapshot.index_code == code,
                        MarketIndexSnapshot.source == runtime.source.value,
                        MarketIndexSnapshot.observed_at == at,
                    )
                ).scalar_one_or_none()
                if existing is not None:
                    if existing == event.value:
                        _remember(runtime, "INDEX", code, at, event.source_event_id)
                        session.commit()
                        return DispatchResult("INDEX", "DUPLICATE", runtime.source.value, code)
                    return DispatchResult("INDEX", "QUARANTINED", runtime.source.value, code, "TIMESTAMP_COLLISION")
                values = {
                    "index_code": code,
                    "source": runtime.source.value,
                    "observed_at": at,
                    "value": event.value,
                }
                metadata_values = {
                    "trading_date": event.trading_date,
                    "price_type": event.price_type,
                    "confirmation_reference": event.confirmation_reference,
                }
                if (
                    event.trading_date is not None
                    or event.price_type != "UNKNOWN"
                    or event.confirmation_reference is not None
                ):
                    if not set(metadata_values).issubset(columns):
                        return DispatchResult("INDEX", "BLOCKED", runtime.source.value, code, "INDEX_CONFIRMATION_SCHEMA_UNAVAILABLE")
                    values.update(metadata_values)
                session.execute(insert(MarketIndexSnapshot.__table__).values(**values))
                session.commit()
            _remember(runtime, "INDEX", code, at, event.source_event_id)
            return DispatchResult("INDEX", "ACCEPTED", runtime.source.value, code)

    async def _market_status(self, event: MarketStatusEvent) -> DispatchResult:
        try:
            runtime = self._runtime.for_source(event.source)
        except ValueError:
            return DispatchResult("MARKET_STATUS", "REJECTED", event.source, event.exchange.upper(), "INVALID_SOURCE")
        exchange = event.exchange.strip().upper()
        at = _utc(event.observed_at)
        reason = _event_validation(event.source_event_id, at)
        if reason or event.status.upper() not in {"OPEN", "CLOSED"}:
            return DispatchResult("MARKET_STATUS", "REJECTED", runtime.source.value, exchange, reason or "INVALID_STATUS")
        phase = event.market_phase.strip().upper() if event.market_phase else event.status.upper()
        if event.matching_allowed and (phase != "CONTINUOUS" or event.status.upper() != "OPEN"):
            return DispatchResult("MARKET_STATUS", "REJECTED", runtime.source.value, exchange, "INCONSISTENT_MATCHING_STATE")
        async with runtime.symbol_lock(f"EXCHANGE:{exchange}"):
            disposition = _watermark(runtime, "MARKET_STATUS", exchange, at, event.source_event_id)
            if disposition:
                if disposition == "DUPLICATE" and event.matching_allowed:
                    resumed = await self._runtime.resume_pending_trades(
                        runtime.source, exchange
                    )
                    matched = await self._runtime.dispatch_exchange(
                        runtime.source, exchange
                    )
                    return DispatchResult(
                        "MARKET_STATUS",
                        "DUPLICATE",
                        runtime.source.value,
                        exchange,
                        f"trades_resumed={resumed}; symbols_dispatched={matched}",
                    )
                return DispatchResult("MARKET_STATUS", disposition, runtime.source.value, exchange)
            with self._runtime._session_factory() as session:
                inspector = inspect(session.connection())
                if not inspector.has_table(MarketSessionStatusObservation.__tablename__):
                    return DispatchResult("MARKET_STATUS", "BLOCKED", runtime.source.value, exchange, "MARKET_STATUS_SCHEMA_UNAVAILABLE")
                if not inspector.has_table(MarketEventReceipt.__tablename__):
                    return DispatchResult("MARKET_STATUS", "BLOCKED", runtime.source.value, exchange, "MARKET_EVENT_RECEIPT_MIGRATION_REQUIRED")
                payload = {
                    "source": runtime.source.value,
                    "exchange": exchange,
                    "trading_date": event.trading_date.isoformat(),
                    "status": event.status.upper(),
                    "market_phase": phase,
                    "matching_allowed": event.matching_allowed,
                    "source_event_id": event.source_event_id,
                    "observed_at": at.isoformat(),
                }
                fingerprint = _fingerprint(payload)
                receipt = session.scalar(select(MarketEventReceipt).where(
                    MarketEventReceipt.source == runtime.source.value,
                    MarketEventReceipt.event_type == "MARKET_STATUS",
                    MarketEventReceipt.scope_key == exchange,
                    MarketEventReceipt.source_event_id == event.source_event_id,
                ))
                if receipt is not None:
                    if receipt.fingerprint != fingerprint:
                        return DispatchResult("MARKET_STATUS", "QUARANTINED", runtime.source.value, exchange, "EVENT_ID_COLLISION")
                    if receipt.status == "PROCESSED":
                        _remember(runtime, "MARKET_STATUS", exchange, at, event.source_event_id)
                        return DispatchResult("MARKET_STATUS", "DUPLICATE", runtime.source.value, exchange)
                    return DispatchResult("MARKET_STATUS", "QUARANTINED", runtime.source.value, exchange, "RECEIPT_NOT_TERMINAL")
                else:
                    latest_at = session.scalar(select(func.max(MarketEventReceipt.observed_at)).where(
                        MarketEventReceipt.source == runtime.source.value,
                        MarketEventReceipt.event_type == "MARKET_STATUS",
                        MarketEventReceipt.scope_key == exchange,
                    ))
                    if latest_at is not None:
                        latest_at = latest_at.replace(tzinfo=UTC) if latest_at.tzinfo is None else latest_at
                        if at < latest_at:
                            return DispatchResult("MARKET_STATUS", "STALE", runtime.source.value, exchange)
                        if at == latest_at:
                            return DispatchResult("MARKET_STATUS", "QUARANTINED", runtime.source.value, exchange, "DUPLICATE_TIMESTAMP")
                existing = session.scalar(
                    select(MarketSessionStatusObservation).where(
                        MarketSessionStatusObservation.exchange == exchange,
                        MarketSessionStatusObservation.source == runtime.source.value,
                        MarketSessionStatusObservation.trading_date == event.trading_date,
                        MarketSessionStatusObservation.source_event_id == event.source_event_id,
                    )
                )
                if existing is not None:
                    if existing.status == event.status.upper() and existing.observed_at == at:
                        _remember(runtime, "MARKET_STATUS", exchange, at, event.source_event_id)
                        return DispatchResult("MARKET_STATUS", "DUPLICATE", runtime.source.value, exchange)
                    return DispatchResult("MARKET_STATUS", "QUARANTINED", runtime.source.value, exchange, "EVENT_ID_COLLISION")
                session.add(
                    MarketSessionStatusObservation(
                        exchange=exchange,
                        source=runtime.source.value,
                        trading_date=event.trading_date,
                        status=event.status.upper(),
                        observed_at=at,
                        source_event_id=event.source_event_id,
                    )
                )
                if receipt is None:
                    session.add(MarketEventReceipt(
                        source=runtime.source.value,
                        event_type="MARKET_STATUS",
                        scope_key=exchange,
                        source_event_id=event.source_event_id,
                        observed_at=at,
                        fingerprint=fingerprint,
                        payload=payload,
                        status="PROCESSED",
                        processed_at=datetime.now(UTC),
                    ))
                session.commit()
            runtime.market_state.update_session(
                SessionStatus(exchange, phase, event.matching_allowed, at)
            )
            self._runtime.invalidate_all_liquidity(runtime.source)
            _remember(runtime, "MARKET_STATUS", exchange, at, event.source_event_id)
        matched_symbols = 0
        resumed = (
            await self._runtime.resume_pending_trades(runtime.source, exchange)
            if event.matching_allowed
            else 0
        )
        if event.matching_allowed:
            matched_symbols = await self._runtime.dispatch_exchange(runtime.source, exchange)
            return DispatchResult("MARKET_STATUS", "ACCEPTED", runtime.source.value, exchange, f"trades_resumed={resumed}; symbols_dispatched={matched_symbols}")
        return DispatchResult("MARKET_STATUS", "ACCEPTED", runtime.source.value, exchange)


def _event_validation(event_id: str, at: datetime) -> str | None:
    if not event_id.strip() or len(event_id) > 128:
        return "INVALID_SOURCE_EVENT_ID"
    if at.tzinfo is None or at.utcoffset() is None:
        return "INVALID_TIMESTAMP"
    return None


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        return value
    return value.astimezone(UTC)


def _watermark(runtime, event_type: str, key: str, at: datetime, event_id: str) -> str | None:
    current = runtime.event_watermarks.get((event_type, key))
    if current is None:
        return None
    current_at, current_id = current
    if at < current_at:
        return "STALE"
    if at == current_at:
        return "DUPLICATE" if event_id == current_id else "QUARANTINED"
    return None


def _remember(runtime, event_type: str, key: str, at: datetime, event_id: str) -> None:
    runtime.event_watermarks[(event_type, key)] = (at, event_id)


def _latest_symbol_time(runtime, symbol: str) -> datetime | None:
    values = [
        runtime.event_watermarks[key][0]
        for key in (("QUOTE", symbol), ("TRADE", symbol), ("BOOK", symbol))
        if key in runtime.event_watermarks
    ]
    return max(values) if values else None


def _fingerprint(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _completed_receipt(
    session,
    *,
    source: str,
    event_type: str,
    scope: str,
    event_id: str,
    at: datetime,
    payload: dict[str, Any],
) -> str | None:
    """Claim a synchronous market event in its owning DB transaction."""
    fingerprint = _fingerprint(payload)
    existing = session.scalar(
        select(MarketEventReceipt).where(
            MarketEventReceipt.source == source,
            MarketEventReceipt.event_type == event_type,
            MarketEventReceipt.scope_key == scope,
            MarketEventReceipt.source_event_id == event_id,
        )
    )
    if existing is not None:
        if existing.fingerprint != fingerprint:
            return "QUARANTINED"
        return "DUPLICATE" if existing.status == "PROCESSED" else "DEFERRED"
    latest_at = session.scalar(
        select(func.max(MarketEventReceipt.observed_at)).where(
            MarketEventReceipt.source == source,
            MarketEventReceipt.event_type == event_type,
            MarketEventReceipt.scope_key == scope,
        )
    )
    if latest_at is not None:
        latest_at = latest_at.replace(tzinfo=UTC) if latest_at.tzinfo is None else latest_at
        if at < latest_at:
            return "STALE"
    session.add(
        MarketEventReceipt(
            source=source,
            event_type=event_type,
            scope_key=scope,
            source_event_id=event_id,
            observed_at=at,
            fingerprint=fingerprint,
            payload=payload,
            status="PROCESSED",
            processed_at=datetime.now(UTC),
        )
    )
    return None


def _same_quote(stored: Any, quote: Any) -> bool:
    return all(
        getattr(stored, name) == getattr(quote, name)
        for name in (
            "last_price",
            "last_quantity",
            "reference_price",
            "bid_price",
            "bid_quantity",
            "ask_price",
            "ask_quantity",
            "change_percent",
        )
    )
