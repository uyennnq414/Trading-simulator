from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from collections.abc import Mapping
import re
from typing import Annotated
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session

from trading_simulator.api.ssi.client import RealSSIAdapter, resolve_ssi_index_code
from trading_simulator.api.ssi.exceptions import SSIAuthenticationError, SSIRequestError
from trading_simulator.config.constants import Exchange
from trading_simulator.config.settings import ConfigError, Settings, get_settings
from trading_simulator.core.exchange.exchange_rule_engine import ExchangeRuleEngine
from trading_simulator.core.exchange.session_engine import SessionEngine
from trading_simulator.data.database.connection import get_db
from trading_simulator.data.ingestion.historical_data_loader import (
    HISTORICAL_LIQUIDITY_POLICY, HISTORICAL_QUOTE_UNIT_BASIS, HISTORICAL_SOURCE, INDEX_CODES,
)
from trading_simulator.data.repositories.market_repository import (
    MarketDataUnavailable,
    MarketRepository,
)

_BUSINESS_ZONE = ZoneInfo("Asia/Ho_Chi_Minh")

router = APIRouter(prefix="/market", tags=["market"])
DatabaseSession = Annotated[Session, Depends(get_db)]
RuntimeSettings = Annotated[Settings, Depends(get_settings)]


def _historical(request: Request):
    return getattr(request.app.state, "historical_adapter", None)


def _live_symbols(request: Request) -> tuple[str, ...]:
    return request.app.state.shared_runtime.ssi_symbols(datetime.now(UTC))


def _require_vn30_symbol(request: Request, symbol: str) -> None:
    allowed = _live_symbols(request)
    if symbol.upper() not in allowed:
        reason = "SYMBOL_OUTSIDE_VN30" if allowed else "VN30_EFFECTIVE_MEMBERSHIP_UNAVAILABLE"
        raise HTTPException(status_code=404, detail={"status": "UNAVAILABLE", "reason": reason})


@router.get("/quotes")
async def list_quotes(
    request: Request,
    session: DatabaseSession,
    settings: RuntimeSettings,
    symbols: str | None = None,
    exchange: str | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> list[dict[str, object]]:
    if exchange:
        _validate_exchange(exchange)
    requested_symbols = (
        [symbol.strip().upper() for symbol in symbols.split(",") if symbol.strip()]
        if symbols is not None
        else None
    )
    historical = _historical(request)
    if historical is not None:
        return historical.quotes(requested_symbols)[offset:offset + limit] if exchange in (None, "HOSE") else []
    if settings.market_data_source == "SSI":
        allowed = _live_symbols(request)
        if exchange not in (None, "HOSE") or not allowed:
            return []
        requested_symbols = [
            symbol for symbol in allowed if requested_symbols is None or symbol in requested_symbols
        ]
        if not requested_symbols:
            return []
    if settings.market_data_source == "SSI" and request.app.state.shared_runtime.market_display_cache_available:
        return _cached_ssi_quote_page(request, session, symbols=requested_symbols, exchange=exchange, limit=limit, offset=offset)
    repository = MarketRepository(session)
    try:
        quotes = repository.latest_quotes(
            source=settings.market_data_source,
            symbols=requested_symbols,
            exchange=exchange,
            limit=limit,
            offset=offset,
        )
    except MarketDataUnavailable as exc:
        raise HTTPException(
            status_code=503,
            detail={"status": "UNAVAILABLE", "reason": str(exc)},
        ) from exc
    runtime = request.app.state.shared_runtime.for_source(settings.market_data_source)
    live_by_symbol = {}
    stream = getattr(request.app.state, "ssi_stream", None)
    if settings.market_data_source == "SSI" and stream is not None:
        if stream.status_payload.get("websocket_status") == "CONNECTED":
            live_by_symbol = {
                quote.symbol: quote
                for quote in runtime.market_watch.lookup_many(row.symbol for row in quotes)
            }

    payload = []
    for stored in quotes:
        if settings.market_data_source == "SSI" and stream is not None:
            observations = stream.latest_symbol_observations(stored.symbol)
            trade = observations.get("trade") or {}
            age = trade.get("received_age_seconds")
            if stream.status_payload.get("websocket_status") == "CONNECTED" and isinstance(age, (int, float)) and age <= 5:
                observed_row = _ssi_observation_quote(stored.symbol, observations)
                if observed_row is not None:
                    payload.append(observed_row)
                    continue
        live = live_by_symbol.get(stored.symbol)
        if live is not None and _quote_time_utc(live.observed_at) >= _quote_time_utc(stored.observed_at):
            row_payload = _quote_payload(live)
            channel = "SSI_WEBSOCKET"
        else:
            row_payload = _quote_payload(stored)
            channel = "SQLITE"
        row_payload.update(_quote_display_metadata(row_payload["observed_at"], channel=channel))
        row_payload["updated_at"] = row_payload["observed_at"]
        row_payload["data_status"] = "AVAILABLE"
        row_payload["matching_eligible"] = False
        payload.append(row_payload)
    if settings.market_data_source == "SSI" and stream is not None:
        present = {str(row["symbol"]) for row in payload}
        observed_symbols = sorted({
            str(event.get("symbol"))
            for event in stream.status_payload.get("observed_events", [])
            if event.get("symbol") and event.get("event_type") in {"TRADE", "QUOTE"}
        })
        # The existing SQLite page owns pagination when it has data. With an empty
        # local store, paginate the bounded display buffer, never the whole market.
        if not payload and not exchange:
            candidates = [symbol for symbol in observed_symbols if not requested_symbols or symbol in requested_symbols]
            for symbol in candidates[offset : offset + limit]:
                observations = stream.latest_symbol_observations(symbol)
                row = _ssi_observation_quote(symbol, observations)
                if row is not None and symbol not in present:
                    payload.append(row)
    if not payload and settings.market_data_source == "SSI" and not exchange:
        from trading_simulator.data.repositories.market_snapshot_reconciliation_repository import MarketSnapshotReconciliationRepository

        cached_events = MarketSnapshotReconciliationRepository(session).display_quote_page(
            symbols=requested_symbols, limit=limit, offset=offset
        )
        by_symbol = {}
        for event in cached_events:
            key = {"TRADE": "trade", "QUOTE": "quote", "MARKET_MASTER": "master"}.get(event.get("event_type"))
            if key is not None and event.get("symbol"):
                by_symbol.setdefault(event["symbol"], {})[key] = {**event, "freshness_status": "LAST_AVAILABLE", "matching_eligible": False}
        for symbol, observations in sorted(by_symbol.items()):
            row = _ssi_observation_quote(symbol, observations)
            if row is not None:
                row.update({"data_basis": "LAST_AVAILABLE", "freshness_status": "LAST_AVAILABLE"})
                payload.append(row)
    if not payload and settings.market_data_source == "SSI" and request.app.state.shared_runtime.market_display_cache_available:
        from trading_simulator.data.repositories.market_repository import PersistentMarketDisplayCache
        for item in PersistentMarketDisplayCache(session).latest_security_summaries(symbols=requested_symbols, limit=limit, offset=offset, exchange=exchange):
            summary = item["payload"]
            payload.append({
                "symbol": item["symbol"], "source": "SSI", "data_status": "AVAILABLE",
                "exchange": item["catalog"].get("exchange"), "name": item["catalog"].get("name"),
                "last_price": summary.get("close"), "last_quantity": None,
                "session_volume": summary.get("totalMatch"), "reference_price": None,
                "change_percent": summary.get("priceChangePercentage"),
                "trading_date": _ssi_date(summary.get("tradingDate")).isoformat(),
                "observed_at": None, "updated_at": item["received_at"],
                "data_basis": "LAST_AVAILABLE", "freshness_status": "LAST_AVAILABLE",
                "observation_channel": "SSI_PERSISTENT_SUMMARY_CACHE", "matching_eligible": False,
            })
    return payload


def _cached_ssi_quote_page(request: Request, session: Session, *, symbols: list[str] | None, exchange: str | None, limit: int, offset: int) -> list[dict[str, object]]:
    """Read one shared symbol page, then batch-enrich it; O(P*D) RAM, no N+1.

    P<=500, D is observed depth. Stored trade/quote and REST summary remain
    separate observations. This read never reserves or supplies execution liquidity.
    """
    from trading_simulator.data.repositories.market_repository import PersistentMarketDisplayCache
    from trading_simulator.data.repositories.market_snapshot_reconciliation_repository import MarketSnapshotReconciliationRepository

    stream = getattr(request.app.state, "ssi_stream", None)
    observed = stream.status_payload.get("observed_events", []) if stream is not None else []
    cache = PersistentMarketDisplayCache(session)
    candidates = cache.display_symbol_page(observed_symbols=[str(event["symbol"]) for event in observed if event.get("symbol") and event.get("event_type") in {"TRADE", "QUOTE", "MARKET_MASTER"}], symbols=symbols, exchange=exchange, limit=limit, offset=offset)
    if not candidates:
        return []
    page_symbols = [symbol for symbol, _ in candidates]
    stored = MarketSnapshotReconciliationRepository(session)._display_rows(set(page_symbols))
    observations = {}
    for event in stored:
        kind = {"TRADE": "trade", "QUOTE": "quote", "MARKET_MASTER": "master"}.get(event.get("event_type"))
        if kind and event.get("symbol"):
            observations.setdefault(event["symbol"], {})[kind] = {**event, "freshness_status": "LAST_AVAILABLE"}
    summaries = {item["symbol"]: item for item in cache.latest_security_summaries(symbols=page_symbols, limit=limit, offset=0)}
    normalized = {row.symbol: row for row in MarketRepository(session).latest_quotes(source="SSI", symbols=page_symbols, limit=limit, offset=0)}
    rows = []
    for symbol, metadata in candidates:
        latest = dict(observations.get(symbol) or {})
        if stream is not None:
            for kind, event in stream.latest_symbol_observations(symbol).items():
                if kind not in {"trade", "quote", "master"} or not isinstance(event, dict):
                    continue
                current = latest.get(kind) or {}
                # Receipt timestamps have confirmed UTC semantics; SSI raw time
                # remains untouched and is never used as an invented sequence.
                try:
                    incoming_time = datetime.fromisoformat(str(event.get("received_at_utc") or "").replace("Z", "+00:00"))
                    stored_time = datetime.fromisoformat(str(current["received_at_utc"]).replace("Z", "+00:00")) if current.get("received_at_utc") else None
                    newer = incoming_time.utcoffset() is not None and (stored_time is None or stored_time.utcoffset() is not None and incoming_time > stored_time)
                except ValueError:
                    newer = False
                if newer:
                    latest[kind] = event
        row = _ssi_observation_quote(symbol, latest)
        if row is not None:
            row["data_basis"] = "LAST_AVAILABLE" if all(event.get("freshness_status") == "LAST_AVAILABLE" for event in latest.values()) else "WEBSOCKET_OBSERVATION_ONLY"
            if latest.get("trade") is None and latest.get("quote") is None and symbol in summaries:
                item = summaries[symbol]
                summary = item["payload"]
                row.update({
                    "last_price": summary.get("close"),
                    "trading_date": _ssi_date(summary.get("tradingDate")).isoformat(),
                    "updated_at": item["received_at"],
                    "data_basis": "LAST_AVAILABLE",
                })
        elif symbol in normalized:
            row = _quote_payload(normalized[symbol])
            row.update(_quote_display_metadata(row["observed_at"], channel="SQLITE"))
        elif symbol in summaries:
            item = summaries[symbol]
            data = item["payload"]
            row = {"symbol": symbol, "last_price": data.get("close"), "session_volume": data.get("totalMatch"), "change_percent": data.get("priceChangePercentage"), "trading_date": _ssi_date(data.get("tradingDate")).isoformat(), "updated_at": item["received_at"], "data_basis": "LAST_AVAILABLE", "freshness_status": "LAST_AVAILABLE"}
        if row is not None:
            row.update({"source": "SSI", "data_status": "AVAILABLE", "exchange": metadata.get("exchange") or row.get("board"), "matching_eligible": False})
            rows.append(row)
    return rows


def _ssi_observation_date(event: dict) -> date | None:
    raw = event.get("timestamp_raw")
    if not isinstance(raw, str):
        return None
    value = raw.strip()
    if not re.fullmatch(r"\d{4}[-/]\d{2}[-/]\d{2}(?:[T ].+)?", value):
        return None
    try:
        return _ssi_date(value[:10])
    except ValueError:
        return None


def _ssi_observation_quote(symbol: str, observations: dict) -> dict[str, object] | None:
    """O(D) read-only display projection, retaining source time without assigning a timezone."""
    trade = observations.get("trade") or {}
    quote = observations.get("quote") or {}
    master = observations.get("master") or {}
    if not trade and not quote and not master:
        return None
    fields = trade.get("fields") or {}
    depth = quote.get("fields") or {}
    bids, asks = depth.get("bids") or [], depth.get("asks") or []
    bands = master.get("fields") or {}
    event = trade or quote or master
    trade_date = _ssi_observation_date(trade)
    master_date = _ssi_observation_date(master)
    price_change = change_percent = spread = None
    try:
        current = Decimal(str(fields.get("price")))
        reference = Decimal(str(bands.get("reference_price")))
        if trade_date is not None and trade_date == master_date and current.is_finite() and reference.is_finite() and current > 0 and reference > 0:
            price_change = str(current - reference)
            change_percent = str((current - reference) / reference * 100)
    except (TypeError, ValueError, InvalidOperation):
        pass
    if bids and asks:
        try:
            bid, ask = Decimal(bids[0]["price"]), Decimal(asks[0]["price"])
            if bid.is_finite() and ask.is_finite() and 0 < bid <= ask:
                spread = str(ask - bid)
        except (InvalidOperation, TypeError, KeyError):
            pass
    return {
        "symbol": symbol, "source": "SSI", "data_status": "AVAILABLE",
        "last_price": fields.get("price"), "last_quantity": fields.get("quantity"),
        "session_volume": fields.get("total_volume"),
        "reference_price": bands.get("reference_price"),
        "price_change": price_change, "change_percent": change_percent, "bid_ask_spread": spread,
        "ceiling": bands.get("ceiling"), "floor": bands.get("floor"),
        "board": master.get("board"),
        "trading_date": trade_date.isoformat() if trade_date is not None else None,
        "bid_price": bids[0]["price"] if bids else None,
        "bid_quantity": bids[0]["quantity"] if bids else None,
        "ask_price": asks[0]["price"] if asks else None,
        "ask_quantity": asks[0]["quantity"] if asks else None,
        "observed_at": None, "timestamp_raw": event.get("timestamp_raw"),
        "received_at_utc": event.get("received_at_utc"),
        "updated_at": event.get("received_at_utc"),
        "data_basis": "WEBSOCKET_OBSERVATION_ONLY",
        "observation_channel": "SSI_WEBSOCKET_OBSERVATION",
        "freshness_status": event.get("freshness_status", "UNKNOWN"),
        "age_seconds": event.get("received_age_seconds"),
        "matching_eligible": False,
        "ssi_observations": observations,
    }


@router.get("/quotes/{symbol}")
async def get_quote(
    symbol: str,
    request: Request,
    session: DatabaseSession,
    settings: RuntimeSettings,
    background_tasks: BackgroundTasks,
) -> dict[str, object]:
    normalized_symbol = symbol.strip().upper()
    historical = _historical(request)
    if historical is not None:
        quotes = historical.quotes([normalized_symbol])
        if quotes:
            return {**quotes[0], "data_status": "AVAILABLE", **_runtime_capability_payload(request)}
        raise HTTPException(status_code=404, detail={"status": "UNAVAILABLE", "reason": (
            "NO_HISTORICAL_QUOTE" if historical.loader.demo_membership(historical.trading_date)[0]
            else "VN30_EFFECTIVE_MEMBERSHIP_UNAVAILABLE"
        )})
    if settings.market_data_source == "SSI":
        _require_vn30_symbol(request, normalized_symbol)
    runtime_owner = request.app.state.shared_runtime
    stream = getattr(request.app.state, "ssi_stream", None)
    observations: dict[str, dict[str, object] | None] = {"trade": None, "quote": None}
    if settings.market_data_source == "SSI":
        from trading_simulator.data.repositories.market_snapshot_reconciliation_repository import MarketSnapshotReconciliationRepository

        cached = MarketSnapshotReconciliationRepository(session).latest_display_observations(normalized_symbol)
        for event in cached:
            key = {"TRADE": "trade", "QUOTE": "quote", "MARKET_MASTER": "master"}.get(event.get("event_type"))
            if key is not None:
                observations[key] = {**event, "freshness_status": "LAST_AVAILABLE", "matching_eligible": False}
        cached_quote = _ssi_observation_quote(normalized_symbol, observations)
        if cached_quote is not None:
            cached_quote.update({"data_basis": "LAST_AVAILABLE", "freshness_status": "LAST_AVAILABLE", "observation_channel": "SSI_PERSISTENT_OBSERVATION_CACHE"})
            if stream is not None:
                live = stream.latest_symbol_observations(normalized_symbol)
                merged = {**observations, **{key: value for key, value in live.items() if value is not None}}
                if any(live.values()):
                    cached_quote = _ssi_observation_quote(normalized_symbol, merged) or cached_quote
                background_tasks.add_task(stream.set_viewed_symbol, normalized_symbol)
            cached_quote.update(_runtime_capability_payload(request, session=session, symbol=normalized_symbol))
            return cached_quote
    if settings.market_data_source == "SSI" and stream is not None:
        await stream.set_active_symbols(runtime_owner.active_ssi_symbols(session))
        await stream.set_viewed_symbol(normalized_symbol)
        observations = stream.latest_symbol_observations(normalized_symbol)

    def with_observations(payload: dict[str, object]) -> dict[str, object]:
        if settings.market_data_source == "SSI":
            payload["ssi_observations"] = observations
            payload.update(_runtime_capability_payload(request, session=session, symbol=normalized_symbol))
        return payload

    quote = MarketRepository(session).latest_quote(
        normalized_symbol, source=settings.market_data_source
    )
    runtime = request.app.state.shared_runtime.for_source(settings.market_data_source)
    if quote is not None and settings.market_data_source == "SSI" and stream is not None:
        if stream.status_payload.get("websocket_status") == "CONNECTED":
            live = runtime.market_watch.get_quote(normalized_symbol)
            if live is not None and _quote_time_utc(live.observed_at) >= _quote_time_utc(quote.observed_at):
                result = _quote_payload(live)
                result.update(_quote_display_metadata(result["observed_at"], channel="SSI_WEBSOCKET"))
                result["updated_at"] = _quote_time_utc(live.observed_at)
                result["data_status"] = "AVAILABLE"
                result["matching_eligible"] = False
                return with_observations(result)
    if quote is not None:
        result = _quote_payload(quote)
        result.update(_quote_display_metadata(result["observed_at"], channel="SQLITE"))
        result["updated_at"] = _quote_time_utc(quote.observed_at)
        result["data_status"] = "AVAILABLE"
        result["matching_eligible"] = False
        return with_observations(result)
    if settings.market_data_source == "SSI":
        observed_quote = _ssi_observation_quote(normalized_symbol, observations)
        if observed_quote is not None and observations.get("trade"):
            return with_observations(observed_quote)
        try:
            return with_observations(await _latest_ssi_summary_close(request, normalized_symbol))
        except HTTPException as exc:
            if not any(observations.values()):
                raise
            return with_observations(
                {
                    "data_status": "PARTIAL",
                    "symbol": normalized_symbol,
                    "source": "SSI",
                    "last_price": None,
                    "trading_date": None,
                    "data_basis": "WEBSOCKET_OBSERVATION_ONLY",
                    "observation_channel": "SSI_WEBSOCKET_OBSERVATION",
                    "freshness_status": "UNKNOWN",
                    "matching_eligible": False,
                    "reason": _unavailable_reason(exc.detail),
                }
            )
    raise HTTPException(
        status_code=404,
        detail={"status": "UNAVAILABLE", "reason": "NO_QUOTE_FOR_SYMBOL_AND_SOURCE"},
    )


async def _latest_ssi_summary_close(
    request: Request, symbol: str, *, index: bool = False, end_date: date | None = None
) -> dict[str, object]:
    """Read one symbol's latest summary row when no local quote exists.

    The published REST contract documents scalar symbol/index selectors, not board
    or multi-symbol queries. This is display-only history and never enters matching
    or conditional-order pipelines. Pages are scanned by tradingDate; the first page
    is not assumed to contain the newest record. O(N) time and O(page_size) memory.
    """
    adapter = _ssi_adapter(request)
    fetched_at = datetime.now(UTC)
    period_end = end_date or fetched_at.astimezone(_BUSINESS_ZONE).date()
    period_start = period_end - timedelta(days=60)
    page_size = 100
    latest: tuple[date, dict[str, object], str] | None = None
    page_index = 1
    try:
        raw = await adapter.securities_summary(
            **({"index": symbol} if index else {"symbol": symbol}),
            start=period_start,
            end=period_end,
            page_index=page_index,
            page_size=page_size,
        )
        data, metadata = _ssi_response(raw)
        page_count = _positive_page_count(metadata)
        while True:
            rows = data if isinstance(data, list) else []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                try:
                    trading_date = _ssi_date(row.get("tradingDate"))
                    close = _decimal_text(row.get("close"), "close")
                    expected_symbol = resolve_ssi_index_code(symbol) if index else symbol.upper()
                    if str(row.get("symbol", "")).upper() != expected_symbol or Decimal(close) <= 0:
                        continue
                except ValueError:
                    continue
                if period_start <= trading_date <= period_end and (
                    latest is None or trading_date > latest[0]
                ):
                    latest = (trading_date, row, close)
            if page_index >= page_count:
                break
            page_index += 1
            raw = await adapter.securities_summary(
                **({"index": symbol} if index else {"symbol": symbol}),
                start=period_start,
                end=period_end,
                page_index=page_index,
                page_size=page_size,
            )
            data, _ = _ssi_response(raw)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except (SSIAuthenticationError, SSIRequestError) as exc:
        raise _ssi_http_error(exc) from exc

    if latest is None:
        raise HTTPException(
            status_code=404,
            detail={"status": "UNAVAILABLE", "reason": "NO_SSI_SECURITIES_SUMMARY_FOR_RECENT_PERIOD"},
        )

    trading_date, row, close = latest
    return {
        "data_status": "AVAILABLE",
        "symbol": symbol,
        "source": "SSI",
        "observed_at": None,
        "updated_at": fetched_at,
        "trading_date": trading_date.isoformat(),
        "last_price": close,
        "last_quantity": None,
        "reference_price": None,
        "bid_price": None,
        "bid_quantity": None,
        "ask_price": None,
        "ask_quantity": None,
        "change_percent": None,
        "session_volume": None,
        "data_basis": "LAST_AVAILABLE",
        "observation_channel": "SSI_REST_SECURITIES_SUMMARY",
        "freshness_status": "LAST_AVAILABLE",
        "price_unit_status": "UNCONFIRMED_BY_SSI_REST_SCHEMA",
        "price_type": "SUMMARY_CLOSE_UNCONFIRMED",
        "matching_eligible": False,
        "reason": "DISPLAY_ONLY_NOT_AN_OFFICIAL_CLOSE_OR_TRADE_EVENT",
    }


@router.get("/history/{symbol}")
def get_price_history(
    symbol: str,
    request: Request,
    session: DatabaseSession,
    settings: RuntimeSettings,
    period_start: datetime,
    period_end: datetime,
    source: str | None = None,
    limit: int = Query(default=500, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> dict[str, object]:
    selected_source = _source(source, settings.market_data_source)
    start_at = _utc_timestamp(period_start, "period_start")
    end_at = _utc_timestamp(period_end, "period_end")
    if end_at <= start_at:
        raise HTTPException(status_code=422, detail="period_end must be later than period_start.")

    historical = _historical(request)
    if historical is not None:
        rows = historical.history(symbol.strip().upper(), start_at, end_at, limit=limit+1, offset=offset)
    else:
        if selected_source == "SSI":
            _require_vn30_symbol(request, symbol)
        rows = MarketRepository(session).price_history(
            symbol, source=selected_source, start_at=start_at, end_at=end_at,
            limit=limit + 1, offset=offset,
        )
    has_more = len(rows) > limit
    page = rows[:limit]
    return {
        "symbol": symbol.upper(),
        "source": selected_source,
        "period_start": start_at,
        "period_end": end_at,
        "data_status": "AVAILABLE" if page else "UNAVAILABLE",
        "reason": None if page else "NO_MARKET_HISTORY_IN_PERIOD",
        "returned_count": len(page),
        "points": page if historical is not None else [_quote_payload(row) for row in page],
        "next_offset": offset + len(page) if has_more else None,
    }


async def _fetch_security_catalog(
    request: Request,
    session: DatabaseSession,
    settings: RuntimeSettings,
    exchange: str | None = None,
    query: str | None = Query(default=None, max_length=16),
    index: str | None = Query(default=None, max_length=32),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> dict[str, object]:
    if exchange:
        _validate_exchange(exchange)
    if settings.market_data_source == "SSI":
        adapter = _ssi_adapter(request)
        selectors = [value is not None for value in (query, exchange, index)]
        if sum(selectors) != 1:
            raise HTTPException(
                status_code=422,
                detail={
                    "status": "BLOCKED",
                    "reason": "SSI_SECURITIES_BY_BOARD_REQUIRES_EXACTLY_ONE_SELECTOR",
                },
            )
        try:
            raw = await adapter.securities_by_board(
                symbol=query,
                board=exchange,
                index=index,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except (SSIAuthenticationError, SSIRequestError) as exc:
            raise _ssi_http_error(exc) from exc
        # securitiesByBoard is observed to return a direct array. Keep the
        # existing envelope path and validate every catalogue row below.
        data, metadata = (raw, None) if isinstance(raw, list) else _ssi_response(raw)
        if isinstance(data, dict):
            data = [data]
        if not isinstance(data, list):
            raise HTTPException(
                status_code=502,
                detail={"status": "UNAVAILABLE", "reason": "SSI_SECURITY_CATALOG_SCHEMA_INVALID"},
            )
        items = []
        allowed = frozenset(_live_symbols(request))
        excluded_count = 0
        for item in data:
            try:
                if not isinstance(item, dict):
                    raise ValueError("Invalid catalogue row")
                security = _ssi_security(item)
                if security["exchange"] == "HOSE" and security["symbol"] in allowed:
                    items.append(security)
            except (KeyError, TypeError, ValueError, HTTPException):
                # Do not invent missing instrument fields. An incomplete row
                # cannot invalidate unrelated, fully validated instruments.
                excluded_count += 1
        page = items[offset : offset + limit]
        next_offset = offset + len(page) if offset + len(page) < len(items) else None
        return {
            "source": "SSI",
            "data_status": "AVAILABLE" if page else "UNAVAILABLE",
            "reason": None if page else "NO_SECURITIES_MATCH_FILTERS",
            "items": page,
            "returned_count": len(page),
            "excluded_count": excluded_count,
            "next_offset": next_offset,
            "pagination_metadata": _wire_safe(metadata),
        }
    try:
        rows = MarketRepository(session).list_security_catalog(
            exchange=exchange,
            query=query,
            limit=limit + 1,
            offset=offset,
        )
    except MarketDataUnavailable as exc:
        return {
            "source": settings.market_data_source,
            "data_status": "UNAVAILABLE",
            "reason": str(exc),
            "items": [],
            "next_offset": None,
        }
    has_more = len(rows) > limit
    page = rows[:limit]
    return {
        "source": settings.market_data_source,
        "data_status": "AVAILABLE" if page else "UNAVAILABLE",
        "reason": None if page else "NO_SECURITIES_MATCH_FILTERS",
        "items": [
            {
                "symbol": row.symbol,
                "name": row.name,
                "exchange": row.exchange,
                "security_type": row.security_type,
                "is_active": row.is_active,
            }
            for row in page
        ],
        "returned_count": len(page),
        "next_offset": offset + len(page) if has_more else None,
    }


@router.get("/sessions")
def list_market_sessions(
    request: Request, settings: RuntimeSettings, session: DatabaseSession,
) -> dict[str, object]:
    historical = _historical(request)
    if historical is not None:
        observed = historical.session()
        return {
            "source": HISTORICAL_SOURCE, **historical.status(),
            "data_status": "AVAILABLE" if observed else "UNAVAILABLE",
            "reason": None if observed else "NO_HISTORICAL_SESSION_OBSERVATION",
            "sessions": [{
                "exchange": "HOSE", "state": observed["status"] if observed else None,
                "observed_at": observed["ts"] if observed else None,
                "data_status": "AVAILABLE" if observed else "UNAVAILABLE", "matching_allowed": False,
            }],
        }
    runtime = request.app.state.shared_runtime.for_source(settings.market_data_source)
    engine = SessionEngine(ExchangeRuleEngine(session))
    now = datetime.now(UTC)
    items = []
    for exchange in Exchange:
        observed = runtime.market_state.session(exchange.value)
        evidence = _session_payload(observed)
        try:
            window = engine.session_window(exchange.value, "EQUITY", now)
        except ConfigError as exc:
            window = None
            scheduled_state = None
            calendar_reason = (
                "NEEDS_CALENDAR" if str(exc).startswith("NEEDS_CALENDAR:")
                else "SESSION_RULES_UNAVAILABLE"
            )
        else:
            scheduled_state = window["state"] if window else "OUTSIDE_CONFIGURED_WINDOW"
            calendar_reason = None
        items.append({
            "exchange": exchange.value,
            **evidence,
            "scheduled_state": scheduled_state,
            "planned_session": {
                "basis": "PLANNED_SESSION",
                "state": scheduled_state,
                "reason": calendar_reason,
            },
            "observed_session": {"basis": "OBSERVED_SESSION", **evidence},
            "calendar_reason": calendar_reason,
            "matching_allowed": engine.is_matching_window(window, at=now, observed=observed),
        })
    available = any(item["data_status"] == "AVAILABLE" for item in items)
    return {
        "source": settings.market_data_source,
        "data_status": "AVAILABLE" if available else "UNAVAILABLE",
        "reason": None if available else "NO_MARKET_STATUS_OBSERVATION",
        "sessions": items,
        "display_observations": [
            event for event in _ssi_stream_payload(request).get("observed_events", [])
            if event.get("event_type") in {"MARKET_FLAG", "MARKET_STATUS"}
        ] if settings.market_data_source == "SSI" else [],
    }


@router.get("/securities/{symbol}/status")
def get_security_status(
    symbol: str,
    request: Request,
    session: DatabaseSession,
    settings: RuntimeSettings,
) -> dict[str, object]:
    historical = _historical(request)
    if historical is not None:
        allowed, _ = historical.loader.demo_membership(historical.trading_date)
        key = symbol.strip().upper()
        if key not in allowed:
            raise HTTPException(status_code=404, detail={"status": "UNAVAILABLE", "reason": "VN30_EFFECTIVE_MEMBERSHIP_UNAVAILABLE"})
        master = next(historical.loader.day_rows(
            "static", historical.trading_date, identities=(key,), as_of=historical.now(),
        ), {})
        return {"symbol": key, "exchange": "HOSE", "source": HISTORICAL_SOURCE,
                "market_status": None, "market_status_data_status": "UNAVAILABLE",
                "market_status_reason": "HISTORICAL_TRADABILITY_UNCONFIRMED",
                "source_observation": master.get("trading_status") or master.get("stock_status")}
    if settings.market_data_source == "SSI":
        _require_vn30_symbol(request, symbol)
    security = MarketRepository(session).get_security_catalog_record(symbol)
    if security is None:
        raise HTTPException(status_code=404, detail="Security was not found.")
    runtime = request.app.state.shared_runtime.for_source(settings.market_data_source)
    market_status = runtime.market_state.security_status(symbol)
    market_session = runtime.market_state.session(security.exchange)
    return {
        "symbol": security.symbol,
        "exchange": security.exchange,
        "source": settings.market_data_source,
        "security_master_status": "ACTIVE" if security.is_active else "INACTIVE",
        "market_status": market_status,
        "market_status_data_status": "AVAILABLE" if market_status else "UNAVAILABLE",
        "market_status_reason": None if market_status else "NO_SECURITY_STATUS_OBSERVATION",
        "session": _session_payload(market_session),
    }


@router.get("/rules")
def get_exchange_rules(
    session: DatabaseSession, request: Request, exchange: str = "HOSE", on_date: date | None = None,
) -> dict[str, object]:
    """Read the existing versioned rule engine, without changing trading state."""
    _validate_exchange(exchange)
    selected_day = on_date or datetime.now(_BUSINESS_ZONE).date()
    try:
        rules = ExchangeRuleEngine(session, historical_demo=_historical(request) is not None).active_rules(
            exchange, "EQUITY", on_date=selected_day,
        )
    except ConfigError as exc:
        raise HTTPException(status_code=409, detail={"status": "UNAVAILABLE", "reason": "EXCHANGE_RULES_UNAVAILABLE"}) from exc
    return {
        "exchange": exchange, "on_date": selected_day.isoformat(),
        "data_status": "AVAILABLE" if rules else "UNAVAILABLE",
        "rules": {kind: {"value": rule.rule_value, "effective_from": rule.effective_from, "effective_to": rule.effective_to} for kind, rule in rules.items()},
    }


async def _fetch_index(
    index_code: str,
    request: Request,
    session: DatabaseSession,
    settings: RuntimeSettings,
    trading_date: date | None = None,
    allow_fallback: bool = True,
) -> dict[str, object]:
    if settings.market_data_source == "SSI":
        if trading_date is None:
            trading_date = datetime.now(UTC).astimezone(_BUSINESS_ZONE).date()
        adapter = _ssi_adapter(request)
        try:
            raw = await adapter.index_summary(index=index_code, trading_date=trading_date)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except (SSIAuthenticationError, SSIRequestError) as exc:
            raise _ssi_http_error(exc) from exc
        data, metadata = _ssi_response(raw)
        rows = data if isinstance(data, list) else [data]
        if not rows:
            try:
                if not allow_fallback:
                    raise HTTPException(status_code=404, detail="NO_DATA_FOR_SELECTED_DATE")
                recent = await _latest_ssi_summary_close(
                    request, index_code, index=True, end_date=trading_date
                )
            except HTTPException:
                recent = None
            if recent is not None:
                return {
                    "data_status": "AVAILABLE", "reason": None,
                    "index_code": _internal_index_code(index_code), "source": "SSI",
                    "trading_date": recent["trading_date"], "observed_at": None,
                    "updated_at": recent["updated_at"], "data_basis": "LAST_AVAILABLE",
                    "value": recent["last_price"], "change_points": None,
                    "change_percent": None,
                }
            return {
                "data_status": "UNAVAILABLE",
                "reason": "SSI_INDEX_SUMMARY_NO_CONTENT_FOR_DATE",
                "index_code": _internal_index_code(index_code),
                "source": "SSI",
                "trading_date": trading_date.isoformat(),
                "observed_at": None,
                "updated_at": datetime.now(UTC),
                "data_basis": "SSI_REST_INDEX_SUMMARY",
                "value": None,
                "change_points": None,
                "change_percent": None,
            }
        if len(rows) != 1 or not isinstance(rows[0], dict):
            raise HTTPException(
                status_code=502,
                detail={"status": "UNAVAILABLE", "reason": "SSI_INDEX_SUMMARY_SCHEMA_INVALID"},
            )
        row = rows[0]
        actual_day = _ssi_date(row["tradingDate"]) if row.get("tradingDate") else trading_date
        if actual_day != trading_date:
            raise HTTPException(status_code=502, detail={"status": "UNAVAILABLE", "reason": "SSI_INDEX_TRADING_DATE_MISMATCH"})
        return {
            "index_code": _internal_index_code(index_code),
            "source": "SSI",
            "trading_date": trading_date.isoformat(),
            "observed_at": None,
            "updated_at": datetime.now(UTC),
            "data_basis": "SSI_REST_INDEX_SUMMARY",
            "value": _decimal_text(row.get("indexValue"), "indexValue"),
            "change_points": _decimal_text(row.get("indexChange"), "indexChange", optional=True),
            "change_percent": _decimal_text(
                row.get("indexChangePercentage"), "indexChangePercentage", optional=True
            ),
            "pagination_metadata": _wire_safe(metadata),
        }
    snapshot = MarketRepository(session).latest_index(
        index_code, source=settings.market_data_source
    )
    if snapshot is None:
        raise HTTPException(
            status_code=404,
            detail={"status": "UNAVAILABLE", "reason": "NO_INDEX_SNAPSHOT_FOR_SOURCE"},
        )
    return {
        "index_code": snapshot.index_code,
        "source": snapshot.source,
        "observed_at": snapshot.observed_at,
        "value": str(snapshot.value),
        "change_points": str(snapshot.change_points) if snapshot.change_points is not None else None,
        "change_percent": str(snapshot.change_percent) if snapshot.change_percent is not None else None,
    }


@router.get("/ssi/status")
def get_ssi_status(
    request: Request, settings: RuntimeSettings, session: DatabaseSession,
    symbol: str | None = Query(default=None, max_length=16),
    session_id: UUID | None = Query(default=None),
) -> dict[str, object]:
    if settings.market_data_source != "SSI":
        return {
            "source": settings.market_data_source,
            "rest_status": "NOT_SELECTED",
            "rest_reason": "MARKET_DATA_SOURCE_IS_NOT_SSI",
            "websocket_status": "BLOCKED",
            "websocket_reason": "SSI_SOURCE_NOT_SELECTED",
            "updated_at": None,
            **_runtime_capability_payload(request, session=session, symbol=symbol, session_id=session_id),
        }
    adapter = getattr(request.app.state, "ssi_adapter", None)
    if not isinstance(adapter, RealSSIAdapter):
        return {
            "source": "SSI",
            "rest_status": "UNAVAILABLE",
            "rest_reason": "SSI_CREDENTIALS_OR_ADAPTER_UNAVAILABLE",
            "updated_at": None,
            **_ssi_stream_payload(request),
            **_runtime_capability_payload(request),
        }
    status = adapter.connection_status
    return {
        "source": "SSI",
        "rest_status": status.rest_status,
        "rest_reason": status.rest_reason,
        "updated_at": status.rest_updated_at,
        "rate_limit_headers": dict(adapter.rate_limit_headers),
        **_ssi_stream_payload(request),
        **_runtime_capability_payload(request, session=session, symbol=symbol, session_id=session_id),
    }


async def _fetch_ssi_index_list(
    request: Request,
    settings: RuntimeSettings,
    board: str | None = None,
) -> dict[str, object]:
    if settings.market_data_source != "SSI":
        raise HTTPException(
            status_code=409,
            detail={"status": "BLOCKED", "reason": "SSI_SOURCE_NOT_SELECTED"},
        )
    if board:
        _validate_exchange(board)
    try:
        raw = await _ssi_adapter(request).index_list(board=board)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except (SSIAuthenticationError, SSIRequestError) as exc:
        raise _ssi_http_error(exc) from exc
    data, metadata = _ssi_index_list_response(raw)
    rows = data if isinstance(data, list) else [data] if isinstance(data, dict) else []
    if not rows:
        return {"source": "SSI", "data_status": "UNAVAILABLE", "reason": "NO_INDEX_LIST", "items": [], "metadata": _wire_safe(metadata)}
    items = []
    seen = {}
    for row in rows:
        if not isinstance(row, Mapping):
            raise HTTPException(
                status_code=502,
                detail={"status": "UNAVAILABLE", "reason": "SSI_INDEX_LIST_ROW_INVALID"},
            )
        index = _required_ssi_text(row.get("index"), "index")
        index_name = _required_ssi_text(row.get("indexName"), "indexName")
        board_value = _required_ssi_text(row.get("board"), "board").upper()
        if board_value not in {exchange.value for exchange in Exchange}:
            raise HTTPException(
                status_code=502,
                detail={"status": "UNAVAILABLE", "reason": "SSI_INDEX_LIST_BOARD_INVALID"},
            )
        item = {"index": index, "index_name": index_name, "board": board_value}
        if index in seen:
            if seen[index] != item:
                raise HTTPException(status_code=502, detail={"status": "UNAVAILABLE", "reason": "SSI_INDEX_LIST_IDENTITY_CONFLICT"})
            continue
        seen[index] = item
        items.append(item)
    return {"source": "SSI", "data_status": "AVAILABLE", "reason": None, "items": items, "metadata": _wire_safe(metadata)}


async def _fetch_ssi_securities_summary(
    request: Request,
    settings: RuntimeSettings,
    period_start: date,
    period_end: date,
    page_index: int = Query(..., ge=1),
    page_size: int = Query(..., ge=1),
    symbol: str | None = None,
    index: str | None = None,
) -> dict[str, object]:
    if settings.market_data_source != "SSI":
        raise HTTPException(status_code=409, detail={"status": "BLOCKED", "reason": "SSI_SOURCE_NOT_SELECTED"})
    try:
        raw = await _ssi_adapter(request).securities_summary(
            symbol=symbol,
            index=index,
            start=period_start,
            end=period_end,
            page_index=page_index,
            page_size=page_size,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except (SSIAuthenticationError, SSIRequestError) as exc:
        raise _ssi_http_error(exc) from exc
    data, metadata = _ssi_response(raw)
    return {
        "source": "SSI",
        "data_status": "AVAILABLE" if data else "UNAVAILABLE",
        "reason": None if data else "NO_SECURITIES_SUMMARY_FOR_PERIOD",
        "period_start": period_start.isoformat(),
        "period_end": period_end.isoformat(),
        "data": _wire_safe(data),
        "metadata": _wire_safe(metadata),
    }


async def _fetch_ssi_ohlc(
    symbol: str,
    request: Request,
    settings: RuntimeSettings,
    period_start: date,
    period_end: date,
    time_frame: str = Query(...),
    page_index: int = Query(..., ge=1),
    page_size: int = Query(..., ge=1),
) -> dict[str, object]:
    if settings.market_data_source != "SSI":
        raise HTTPException(status_code=409, detail={"status": "BLOCKED", "reason": "SSI_SOURCE_NOT_SELECTED"})
    try:
        raw = await _ssi_adapter(request).ohlc(
            symbol,
            start=period_start,
            end=period_end,
            time_frame=time_frame,
            page_index=page_index,
            page_size=page_size,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except (SSIAuthenticationError, SSIRequestError) as exc:
        raise _ssi_http_error(exc) from exc
    data, metadata = _ssi_response(raw)
    rows = data if isinstance(data, list) else []
    points: list[dict[str, object]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            point = {
                "trading_date": row["tradingDate"],
                "timestamp_raw": row["tradingDate"],
                "open": _decimal_text(row["open"], "open"),
                "high": _decimal_text(row["high"], "high"),
                "low": _decimal_text(row["low"], "low"),
                "close": _decimal_text(row["close"], "close"),
                "volume": _integer_value(row["volume"], "volume"),
                "value": _decimal_text(row["value"], "value"),
            }
        except (KeyError, ValueError) as exc:
            raise HTTPException(
                status_code=502,
                detail={"status": "UNAVAILABLE", "reason": "SSI_OHLC_SCHEMA_INVALID"},
            ) from exc
        points.append(point)
    return {
        "symbol": symbol.strip().upper(),
        "source": "SSI",
        "time_frame": time_frame,
        "data_basis": "HISTORICAL_OHLCV",
        "period_start": period_start.isoformat(),
        "period_end": period_end.isoformat(),
        "data_status": "AVAILABLE" if points else "UNAVAILABLE",
        "reason": None if points else "NO_SSI_OHLC_FOR_PERIOD",
        "points": points,
        "metadata": _wire_safe(metadata),
    }


@router.get("/index/{index_code}")
async def get_index(index_code: str, request: Request, session: DatabaseSession, settings: RuntimeSettings, background_tasks: BackgroundTasks, trading_date: date | None = None) -> dict[str, object]:
    historical = _historical(request)
    if historical is not None:
        if trading_date is not None and trading_date != historical.trading_date:
            return {"source": HISTORICAL_SOURCE, "data_status": "UNAVAILABLE", "reason": "DATE_OUTSIDE_HISTORICAL_CLOCK"}
        return historical.index(index_code) or {"source": HISTORICAL_SOURCE, "data_status": "UNAVAILABLE", "reason": "NO_INDEX_DATA"}
    if settings.market_data_source == "SSI" and index_code.replace("-", "").upper() not in INDEX_CODES:
        raise HTTPException(status_code=404, detail={"status": "UNAVAILABLE", "reason": "INDEX_OUTSIDE_SCOPE"})
    if settings.market_data_source != "SSI":
        return await _fetch_index(index_code, request, session, settings, trading_date)
    try:
        entity = resolve_ssi_index_code(index_code)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Invalid index code") from exc
    return await request.app.state.shared_runtime.market_display_response(
        background_tasks, "INDEX_SUMMARY", entity, {"trading_date": trading_date},
        lambda: _fetch_index(index_code, request, session, settings, trading_date, allow_fallback=trading_date is None),
        latest=trading_date is None,
    )


@router.get("/securities")
async def list_security_catalog(request: Request, session: DatabaseSession, settings: RuntimeSettings, background_tasks: BackgroundTasks,
                                exchange: str | None = None, query: str | None = Query(default=None, max_length=16),
    index: str | None = Query(default=None, max_length=32), limit: int = Query(default=100, ge=1, le=500), offset: int = Query(default=0, ge=0)) -> dict[str, object]:
    historical = _historical(request)
    if historical is not None:
        items = [
            item for item in historical.catalog()
            if exchange in (None, "HOSE") and index in (None, "VN30")
            and (not query or item["symbol"].startswith(query.strip().upper()))
        ]
        page = items[offset:offset+limit]
        return {"source": HISTORICAL_SOURCE, "data_status": "AVAILABLE" if page else "UNAVAILABLE",
                "reason": None if page else "NO_HISTORICAL_VN30_CATALOG",
                "items": page, "next_offset": offset+limit if len(items) > offset+limit else None}
    if settings.market_data_source == "SSI":
        if query:
            _require_vn30_symbol(request, query)
        if exchange not in (None, "HOSE") or index not in (None, "VN30"):
            return {"source": "SSI", "data_status": "UNAVAILABLE", "reason": "OUTSIDE_VN30_SCOPE", "items": []}
        if not _live_symbols(request):
            return {"source": "SSI", "data_status": "UNAVAILABLE", "reason": "VN30_EFFECTIVE_MEMBERSHIP_UNAVAILABLE", "items": []}
    params = {"exchange": exchange, "query": query, "index": index, "limit": limit, "offset": offset}
    async def fetch():
        return await _fetch_security_catalog(request, session, settings, **params)
    if settings.market_data_source != "SSI":
        return await fetch()
    if sum(value is not None for value in (query, exchange, index)) != 1:
        raise HTTPException(status_code=422, detail="Choose exactly one security selector")
    entity = str(query or exchange or index).upper()
    response = await request.app.state.shared_runtime.market_display_response(
        background_tasks, "SECURITY_CATALOG", entity, params, fetch,
    )
    allowed = frozenset(_live_symbols(request))
    public = {key: value for key, value in response.items() if not key.startswith("sector_")}
    if isinstance(public.get("items"), list):
        public["items"] = [
            {key: value for key, value in item.items() if not key.startswith("sector_")}
            for item in public["items"]
            if isinstance(item, dict) and item.get("exchange") == "HOSE" and item.get("symbol") in allowed
        ]
    return public


@router.get("/ssi/index-list")
async def get_ssi_index_list(request: Request, settings: RuntimeSettings, background_tasks: BackgroundTasks, board: str | None = None) -> dict[str, object]:
    if settings.market_data_source != "SSI":
        return await _fetch_ssi_index_list(request, settings, board)
    if board and board.upper() != "HOSE":
        return {"source": "SSI", "data_status": "UNAVAILABLE", "reason": "INDEX_OUTSIDE_SCOPE", "items": []}
    response = await request.app.state.shared_runtime.market_display_response(
        background_tasks, "INDEX_LIST", "HOSE", {"board": "HOSE"},
        lambda: _fetch_ssi_index_list(request, settings, "HOSE"),
    )
    items = [item for item in response.get("items", []) if isinstance(item, dict)
             and str(item.get("index", "")).replace("-", "").upper() in INDEX_CODES]
    return {**response, "items": items, "data_status": "AVAILABLE" if items else "UNAVAILABLE"}


@router.get("/ssi/securities-summary")
async def get_ssi_securities_summary(request: Request, settings: RuntimeSettings, background_tasks: BackgroundTasks,
    period_start: date, period_end: date, page_index: int = Query(..., ge=1), page_size: int = Query(..., ge=1, le=500),
    symbol: str | None = None, index: str | None = None) -> dict[str, object]:
    if bool(symbol) == bool(index) or period_end < period_start:
        raise HTTPException(status_code=422, detail="Invalid selector or date range")
    historical = _historical(request)
    if historical is not None:
        rows = historical.daily("securities_summary", symbol.strip().upper(), period_start, period_end,
                                limit=page_size, offset=(page_index-1)*page_size) if symbol else []
        return {"source": HISTORICAL_SOURCE, "data_status": "AVAILABLE" if rows else "UNAVAILABLE",
                "reason": None if rows else "NO_HISTORICAL_SUMMARY", "data": rows}
    if settings.market_data_source == "SSI":
        if symbol:
            _require_vn30_symbol(request, symbol.strip())
        elif index.replace("-", "").upper() not in INDEX_CODES:
            raise HTTPException(status_code=404, detail={"status": "UNAVAILABLE", "reason": "INDEX_OUTSIDE_SCOPE"})
    params = {"period_start": period_start, "period_end": period_end, "page_index": page_index, "page_size": page_size, "symbol": symbol, "index": index}
    async def fetch():
        return await _fetch_ssi_securities_summary(request, settings, **params)
    if settings.market_data_source != "SSI":
        return await fetch()
    try:
        entity = resolve_ssi_index_code(index) if index else symbol.strip().upper()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Invalid index code") from exc
    return await request.app.state.shared_runtime.market_display_response(background_tasks, "SECURITIES_SUMMARY", entity, params, fetch)


@router.get("/ssi/ohlc/{symbol}")
async def get_ssi_ohlc(symbol: str, request: Request, settings: RuntimeSettings, background_tasks: BackgroundTasks,
    period_start: date, period_end: date, time_frame: str = Query(...), page_index: int = Query(..., ge=1), page_size: int = Query(..., ge=1, le=500)) -> dict[str, object]:
    if period_end < period_start or time_frame not in {"1m", "3m", "5m", "15m", "30m", "1h", "1d"}:
        raise HTTPException(status_code=422, detail="Invalid date range or timeframe")
    historical = _historical(request)
    if historical is not None:
        rows = historical.daily("ohlcv", symbol.strip().upper(), period_start, period_end,
                                limit=page_size, offset=(page_index-1)*page_size) if time_frame == "1d" else []
        points = [
            {"trading_date": row["tradingDate"], "timestamp_raw": row["tradingDate"],
             **{key: row.get(key) for key in ("open", "high", "low", "close", "volume", "value")}}
            for row in rows
        ]
        return {"source": HISTORICAL_SOURCE, "symbol": symbol.upper(), "time_frame": time_frame,
                "data_status": "AVAILABLE" if points else "UNAVAILABLE", "points": points,
                "reason": None if points else "NO_HISTORICAL_OHLCV"}
    if settings.market_data_source == "SSI":
        _require_vn30_symbol(request, symbol.strip())
    params = {"period_start": period_start, "period_end": period_end, "time_frame": time_frame, "page_index": page_index, "page_size": page_size}
    async def fetch():
        return await _fetch_ssi_ohlc(symbol, request, settings, **params)
    if settings.market_data_source != "SSI":
        return await fetch()
    stream = getattr(request.app.state, "ssi_stream", None)
    if stream is not None:
        background_tasks.add_task(stream.set_viewed_symbol, symbol)
    return await request.app.state.shared_runtime.market_display_response(background_tasks, "OHLCV", symbol.strip().upper(), params, fetch)


async def synchronize_market_display(app) -> None:
    """Existing 60-second maintenance cycle; bounded demand, independent failures.

    No all-market symbol loop. Only previously requested symbols/frames and four
    displayed indices are refreshed, using the latest summary's actual session date.
    """
    import asyncio
    import logging
    from trading_simulator.data.database.connection import SessionFactory

    settings = get_settings()
    if settings.market_data_source != "SSI":
        return
    runtime = app.state.shared_runtime
    demands = await asyncio.to_thread(runtime.market_display_demands)
    if not runtime.market_display_cache_available:
        return
    request = Request({"type": "http", "app": app})
    for code in INDEX_CODES:
        try:
            tasks = BackgroundTasks()
            with SessionFactory() as session:
                await get_index(code, request, session, settings, tasks)
            await tasks()
        except Exception:
            logging.getLogger(__name__).warning("SSI latest index display refresh unavailable")
    seen = set()
    latest_dates = {}
    allowed = frozenset(_live_symbols(request))
    for demand in demands:
        kind, entity, params = demand.get("kind"), demand.get("entity"), demand.get("params") or {}
        signature = (kind, entity, params.get("time_frame"))
        if signature in seen or kind not in {"OHLCV", "SECURITIES_SUMMARY"}:
            continue
        if (params.get("index") and entity not in INDEX_CODES) or (not params.get("index") and entity not in allowed):
            continue
        seen.add(signature)
        try:
            # Scalar queries are limited to recent, explicit UI demand. Summary
            # pagination chooses the actual latest date, not an assumed first page.
            date_key = (entity, bool(params.get("index")))
            if date_key not in latest_dates:
                latest = await _latest_ssi_summary_close(request, entity, index=date_key[1])
                latest_dates[date_key] = date.fromisoformat(latest["trading_date"])
            day = latest_dates[date_key]
            tasks = BackgroundTasks()
            if kind == "OHLCV":
                refresh_params = {"period_start": day, "period_end": day, "time_frame": params["time_frame"], "page_index": 1, "page_size": 500}
                await runtime.market_display_response(tasks, kind, entity, refresh_params,
                    lambda: _fetch_ssi_ohlc(entity, request, settings, **refresh_params))
            else:
                await get_ssi_securities_summary(request, settings, tasks, day, day, 1, 500, params.get("symbol"), params.get("index"))
            await tasks()
        except Exception:
            logging.getLogger(__name__).warning("SSI recent demanded display data unavailable")


def _quote_payload(quote) -> dict[str, object]:
    return {
        "symbol": quote.symbol,
        "source": quote.source,
        "observed_at": _quote_time_utc(quote.observed_at),
        "last_price": quote.last_price,
        "last_quantity": quote.last_quantity,
        "reference_price": quote.reference_price,
        "bid_price": quote.bid_price,
        "bid_quantity": quote.bid_quantity,
        "ask_price": quote.ask_price,
        "ask_quantity": quote.ask_quantity,
        "change_percent": str(quote.change_percent) if quote.change_percent is not None else None,
    }


def _quote_time_utc(value: datetime) -> datetime:
    """SQLite may return naive timestamps for timezone-aware columns; stored values are UTC."""
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _quote_display_metadata(observed_at: object, *, channel: str) -> dict[str, object]:
    """Report quote age without inventing a freshness threshold or claiming REALTIME."""
    if not isinstance(observed_at, datetime):
        return {
            "data_basis": "LAST_AVAILABLE",
            "observation_channel": channel,
            "freshness_status": "INVALID_TIMESTAMP",
            "age_seconds": None,
        }
    observed = _quote_time_utc(observed_at)
    age_seconds = int((datetime.now(UTC) - observed).total_seconds())
    if age_seconds < 0:
        return {
            "data_basis": "LAST_AVAILABLE",
            "observation_channel": channel,
            "freshness_status": "FUTURE_TIMESTAMP",
            "age_seconds": age_seconds,
        }
    return {
        "data_basis": "LAST_AVAILABLE",
        "observation_channel": channel,
        "freshness_status": "UNVERIFIED_MAX_AGE_NOT_CONFIGURED",
        "age_seconds": age_seconds,
    }


def _session_payload(status) -> dict[str, object]:
    if status is None:
        return {
            "state": None,
            "matching_allowed": None,
            "observed_at": None,
            "confirmed": False,
            "data_status": "UNAVAILABLE",
            "reason": "NO_MARKET_STATUS_OBSERVATION",
        }
    return {
        "state": status.state,
        "matching_allowed": status.matching_allowed,
        "observed_at": status.observed_at,
        "confirmed": status.confirmed,
        "data_status": "AVAILABLE",
        "reason": None,
    }


def _validate_exchange(exchange: str) -> None:
    if exchange.upper() not in {item.value for item in Exchange}:
        raise HTTPException(status_code=422, detail="Unsupported exchange filter.")


def _ssi_adapter(request: Request) -> RealSSIAdapter:
    adapter = getattr(request.app.state, "ssi_adapter", None)
    if not isinstance(adapter, RealSSIAdapter):
        raise HTTPException(
            status_code=503,
            detail={"status": "UNAVAILABLE", "reason": "SSI_ADAPTER_NOT_CONFIGURED"},
        )
    return adapter


def _ssi_stream_payload(request: Request) -> dict[str, object]:
    stream = getattr(request.app.state, "ssi_stream", None)
    if stream is None:
        return {
            "websocket_status": "BLOCKED",
            "websocket_reason": "SSI_STREAM_NOT_STARTED",
            "websocket_updated_at": None,
            "events_received": 0,
            "events_observed": 0,
            "events_sent_to_pipeline": 0,
            "events_blocked": 0,
            "dropped_events": 0,
            "market_flag_status": "UNKNOWN",
            "observed_events": [],
        }
    return stream.status_payload


def _order_types_now(runtime, historical) -> list[str]:
    """LO always; ATO in ATO, ATC in ATC, MTL in continuous windows (luat_hose.json phien[].lenh)."""
    if historical is None or runtime is None:
        return ["LIMIT"]
    code = runtime.auction_code(historical.now())
    if code is not None:
        return ["LIMIT", code]
    local = historical.now().astimezone(ZoneInfo("Asia/Ho_Chi_Minh")).time()
    continuous = time(9, 15) <= local < time(11, 30) or time(13, 0) <= local < time(14, 30)
    return ["LIMIT", "MTL"] if continuous else ["LIMIT"]


def _runtime_capability_payload(
    request: Request, *, session: Session | None = None, symbol: str | None = None,
    session_id: UUID | None = None,
) -> dict[str, object]:
    read_only = bool(getattr(request.app.state, "read_only_startup", False))
    runtime = getattr(request.app.state, "shared_runtime", None)
    historical = _historical(request)
    reason = (
        "SCHEMA_UPGRADE_REQUIRED" if not getattr(request.app.state, "schema_ready", True)
        else "READ_ONLY_STARTUP" if read_only
        else "HISTORICAL_FRESH_CONFIRMED_DEPTH_REQUIRED" if historical is not None
        else "SSI_VALIDATED_SYMBOL_REQUIRED"
    )
    admission_reason = reason
    session_basis = security_basis = None
    now = datetime.now(UTC)
    if not read_only and symbol and session is not None and runtime is not None:
        try:
            normalized = symbol.strip().upper()
            if historical is not None and session_id is not None:
                reason = admission_reason = runtime.historical_order_blocker(
                    session, normalized, now=historical.now(), simulation_session_id=session_id,
                )
            elif historical is None:
                reason = admission_reason = runtime.ssi_order_blocker(
                    session, normalized, now=now, simulation_session_id=session_id,
                )
            if reason is None:
                from trading_simulator.data.database.models import Security

                security = session.get(Security, normalized)
                state = runtime.for_source(HISTORICAL_SOURCE if historical is not None else "SSI").market_state
                if security is not None:
                    session_basis = (
                        "OBSERVED_SESSION" if state.session(security.exchange) is not None
                        else "SIMULATED_SESSION_BY_SCHEDULE"
                    )
                    security_basis = (
                        "OBSERVED_SECURITY_STATUS" if state.security_status(normalized) is not None
                        else "SIMULATED_ELIGIBILITY_UNCONFIRMED"
                    )
        except ConfigError as exc:
            reason = admission_reason = "NEEDS_CALENDAR" if str(exc).startswith("NEEDS_CALENDAR:") else "EXCHANGE_RULES_UNAVAILABLE"
    return {
        "runtime_mode": "READ_ONLY_STARTUP"
        if read_only
        else "STANDARD",
        "matching_status": "AVAILABLE" if reason is None else "BLOCKED",
        "matching_reason": reason,
        "order_entry_status": "AVAILABLE" if admission_reason is None else "BLOCKED",
        "order_entry_reason": admission_reason,
        "simulation_session_basis": session_basis,
        "simulation_security_basis": security_basis,
        "liquidity_policy": HISTORICAL_LIQUIDITY_POLICY if historical is not None else None,
        # Periodic auction in progress at the simulated time (ATO/ATC) and the order types the session accepts.
        "auction_session": runtime.auction_code(historical.now()) if historical is not None and runtime is not None else None,
        "order_types": _order_types_now(runtime, historical),
        "rule_policy_basis": runtime.historical_rule_basis if historical is not None and runtime is not None else None,
        "quote_unit_status": HISTORICAL_QUOTE_UNIT_BASIS if historical is not None else "SIMULATION_ASSUMPTION",
        "quote_price_unit": "VND",
        "quote_quantity_unit": "SHARES",
        "quote_freshness_basis": "SIMULATION_RECEIPT_AGE" if historical is not None else "MONOTONIC_RECEIPT_AGE",
        "quote_max_receipt_age_seconds": 5,
    }


def _ssi_http_error(exc: Exception) -> HTTPException:
    reason = str(exc)
    if not reason.startswith("SSI_"):
        reason = "SSI_MARKET_DATA_REQUEST_FAILED"
    return HTTPException(
        status_code=503,
        detail={"status": "UNAVAILABLE", "reason": reason},
    )


def _ssi_response(response: object) -> tuple[object, object | None]:
    if (
        isinstance(response, Mapping)
        and "data" not in response
        and str(response.get("code", "")).strip() == "204"
        and isinstance(response.get("msg"), str)
        and response["msg"].strip().casefold() == "no content"
    ):
        return [], None
    if not isinstance(response, Mapping) or "data" not in response:
        raise HTTPException(
            status_code=502,
            detail={
                "status": "UNAVAILABLE",
                "reason": "SSI_RESPONSE_ENVELOPE_INVALID",
                "response_schema": _safe_response_shape(response),
            },
        )
    metadata = response.get("metadata")
    if not isinstance(metadata, Mapping):
        pagination_fields = ("pageIndex", "pageSize", "pagesCount", "itemsCount")
        metadata = {
            key: response[key] for key in pagination_fields if key in response
        }
    return response.get("data"), metadata


def _safe_response_shape(response: object) -> dict[str, object]:
    """Describe SSI JSON structure without returning any response values."""
    if isinstance(response, Mapping):
        shape: dict[str, object] = {
            "type": "object",
            "fields": _safe_field_names(response),
        }
        if "code" in response:
            code = response["code"]
            if isinstance(code, (str, int)) and not isinstance(code, bool):
                shape["error_code"] = str(code)[:32]
        if isinstance(response.get("msg"), str):
            shape["message"] = _safe_remote_message(response["msg"])
        for name in ("data", "result", "results", "payload", "response"):
            if name not in response:
                continue
            nested = response[name]
            nested_shape: dict[str, object] = {"type": type(nested).__name__}
            if isinstance(nested, Mapping):
                nested_shape["fields"] = _safe_field_names(nested)
            elif isinstance(nested, list) and nested and isinstance(nested[0], Mapping):
                nested_shape["first_item_fields"] = _safe_field_names(nested[0])
            shape[name] = nested_shape
        return shape
    if isinstance(response, list):
        return {
            "type": "array",
            "first_item_type": type(response[0]).__name__ if response else None,
            "first_item_fields": (
                _safe_field_names(response[0])
                if response and isinstance(response[0], Mapping)
                else []
            ),
        }
    return {"type": type(response).__name__}


def _safe_remote_message(value: str) -> str:
    """Keep useful SSI error text while removing credential-like or personal values."""
    message = value[:512]
    message = re.sub(r"(?i)bearer\s+[^\s,;]+", "Bearer [REDACTED]", message)
    message = re.sub(
        r"(?i)(api[_ -]?(?:key|secret)|private[_ -]?key|access[_ -]?token|refresh[_ -]?token|authorization|token|secret|password)(\s*[=:]\s*)[^\s,;]+",
        r"\1\2[REDACTED]",
        message,
    )
    message = re.sub(r"\beyJ[A-Za-z0-9_-]{12,}\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b", "[REDACTED]", message)
    message = re.sub(r"\b[A-Za-z0-9_+/=-]{48,}\b", "[REDACTED]", message)
    message = re.sub(r"\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b", "[REDACTED_EMAIL]", message)
    return message[:200]


def _safe_field_names(value: Mapping[object, object]) -> list[str]:
    sensitive_fragments = ("key", "secret", "token", "authorization", "credential", "private")
    return sorted(
        str(field)
        for field in value
        if not any(fragment in str(field).casefold() for fragment in sensitive_fragments)
    )[:32]


def _ssi_index_list_response(response: object) -> tuple[object, object | None]:
    """Accept the documented V3 envelope or a validated direct index-list payload."""
    if isinstance(response, Mapping) and "data" in response:
        return _ssi_response(response)
    if isinstance(response, list):
        return response, None
    if isinstance(response, Mapping) and {"index", "indexName", "board"}.issubset(response):
        return [response], None
    top_level_keys = response.keys() if isinstance(response, Mapping) else ()
    fields = sorted(
        str(key)
        for key in top_level_keys
        if str(key).casefold() not in {"apikey", "apisecret", "access_token", "refreshtoken"}
    )[:32]
    raise HTTPException(
        status_code=502,
        detail={
            "status": "UNAVAILABLE",
            "reason": "SSI_INDEX_LIST_RESPONSE_SCHEMA_UNSUPPORTED",
            "response_type": type(response).__name__,
            "top_level_fields": fields if isinstance(response, Mapping) else [],
        },
    )


def _required_ssi_text(value: object, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise HTTPException(
            status_code=502,
            detail={"status": "UNAVAILABLE", "reason": f"SSI_INDEX_LIST_{field_name.upper()}_INVALID"},
        )
    return value.strip()


def _unavailable_reason(detail: object) -> str:
    if isinstance(detail, Mapping):
        reason = detail.get("reason")
        if isinstance(reason, str) and reason:
            return reason
    return "SSI_LATEST_DATA_UNAVAILABLE"


def _positive_page_count(metadata: object) -> int:
    if not isinstance(metadata, Mapping):
        return 1
    value = metadata.get("pagesCount")
    try:
        count = int(value)
    except (TypeError, ValueError, OverflowError):
        return 1
    return count if count > 0 else 1


def _ssi_security(row: dict[str, object]) -> dict[str, object]:
    symbol = row.get("symbol")
    name = row.get("symbolNameVi")
    board = row.get("board")
    if not all(isinstance(value, str) and value.strip() for value in (symbol, name, board)):
        raise ValueError("SSI security fields are incomplete")
    exchange = board.strip().upper()
    _validate_exchange(exchange)
    lot_size = _integer_value(row.get("lotSize"), "lotSize")
    name_en = row.get("symbolNameEn")
    return {
        "symbol": symbol.strip().upper(),
        "name": name.strip(),
        "name_en": name_en.strip() if isinstance(name_en, str) else None,
        "exchange": exchange,
        "lot_size": lot_size,
        "security_type": None,
        "is_active": None,
        "source": "SSI",
    }


def _internal_index_code(value: str) -> str:
    code = resolve_ssi_index_code(value)
    return {"VNINDEX": "VN-INDEX", "VN30": "VN30", "HNXINDEX": "HNX-INDEX", "UPCOMINDEX": "UPCOM-INDEX"}[code]


def _ssi_date(value: object) -> date:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("SSI_TRADING_DATE_INVALID")
    try:
        return date.fromisoformat(value.strip().replace("/", "-"))
    except ValueError:
        raise ValueError("SSI_TRADING_DATE_INVALID") from None


def _decimal_text(value: object, name: str, *, optional: bool = False) -> str | None:
    if value is None and optional:
        return None
    if isinstance(value, bool) or value is None:
        raise ValueError(f"SSI_{name.upper()}_INVALID")
    try:
        parsed = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError(f"SSI_{name.upper()}_INVALID") from None
    if not parsed.is_finite():
        raise ValueError(f"SSI_{name.upper()}_INVALID")
    return str(parsed)


def _integer_value(value: object, name: str) -> int:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"SSI_{name.upper()}_INVALID")
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"SSI_{name.upper()}_INVALID") from None
    if parsed < 0 or (not isinstance(value, int) and str(parsed) != str(value).strip()):
        raise ValueError(f"SSI_{name.upper()}_INVALID")
    return parsed


def _wire_safe(value: object) -> object:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(key): _wire_safe(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_wire_safe(item) for item in value]
    if isinstance(value, tuple):
        return [_wire_safe(item) for item in value]
    return value


def _source(requested: str | None, configured: str) -> str:
    selected = (requested or configured).upper()
    selected = "SSI" if selected == "SSI_REALTIME" else selected
    if selected not in {"SSI", "FAKE", HISTORICAL_SOURCE}:
        raise HTTPException(status_code=422, detail="Unsupported market data source.")
    if selected != configured.upper():
        raise HTTPException(
            status_code=409,
            detail={
                "status": "BLOCKED",
                "reason": "SOURCE_MISMATCH",
                "configured_source": configured.upper(),
            },
        )
    return selected


def _utc_timestamp(value: datetime, name: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise HTTPException(status_code=422, detail=f"{name} must include a timezone.")
    return value.astimezone(UTC)
