import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from hashlib import sha256
from zoneinfo import ZoneInfo

from redis.asyncio import Redis
from sqlalchemy import func, inspect, literal, select, tuple_, union
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session, aliased

from trading_simulator.config.constants import MarketDataSource
from trading_simulator.data.database.models import MarketDisplayCache, MarketIndexSnapshot, MarketQuote, MarketSnapshotAudit, Security


@dataclass(frozen=True, slots=True)
class MarketQuoteRecord:
    symbol: str
    source: str
    observed_at: datetime
    last_price: int | None
    last_quantity: int | None
    reference_price: int | None
    bid_price: int | None
    bid_quantity: int | None
    ask_price: int | None
    ask_quantity: int | None
    change_percent: Decimal | None


@dataclass(frozen=True, slots=True)
class MarketIndexRecord:
    index_code: str
    source: str
    observed_at: datetime
    value: Decimal
    change_points: Decimal | None
    change_percent: Decimal | None


@dataclass(frozen=True, slots=True)
class SecurityCatalogRecord:
    symbol: str
    name: str
    exchange: str
    security_type: str
    is_active: bool
    sector_code: str | None = None
    sector_name: str | None = None


class MarketDataUnavailable(ValueError):
    """Raised when the requested market-data field is absent from the active schema."""


class MarketCache:
    """Source-namespaced Redis cache with exact-key invalidation."""

    def __init__(
        self,
        redis: Redis,
        *,
        source: MarketDataSource | str,
        ttl_seconds: int = 30,
    ) -> None:
        if ttl_seconds <= 0:
            raise ValueError("Cache TTL must be positive")
        try:
            self._source = MarketDataSource(source.upper()).value
        except ValueError as exc:
            raise ValueError(f"Unsupported market data source: {source!r}.") from exc
        self._redis = redis
        self._ttl_seconds = ttl_seconds

    async def get_security(self, symbol: str) -> dict[str, object] | None:
        return await self._get(f"source:{self._source}:security:{symbol.upper()}")

    async def set_security(self, symbol: str, value: dict[str, object]) -> None:
        await self._set(f"source:{self._source}:security:{symbol.upper()}", value)

    async def invalidate_security(self, symbol: str) -> None:
        await self._invalidate(f"source:{self._source}:security:{symbol.upper()}")

    async def get_quote(self, symbol: str) -> dict[str, object] | None:
        return await self._get(f"source:{self._source}:market:quote:{symbol.upper()}")

    async def set_quote(self, symbol: str, value: dict[str, object]) -> None:
        await self._set(f"source:{self._source}:market:quote:{symbol.upper()}", value)

    async def invalidate_quote(self, symbol: str) -> None:
        await self._invalidate(f"source:{self._source}:market:quote:{symbol.upper()}")

    async def get_config(self, config_key: str) -> dict[str, object] | None:
        return await self._get(f"source:{self._source}:config:{config_key}")

    async def set_config(self, config_key: str, value: dict[str, object]) -> None:
        await self._set(f"source:{self._source}:config:{config_key}", value)

    async def invalidate_config(self, config_key: str) -> None:
        await self._invalidate(f"source:{self._source}:config:{config_key}")

    async def _get(self, key: str) -> dict[str, object] | None:
        """One exact-key Redis read: O(1) average."""
        cached = await self._redis.get(key)
        if cached is None:
            return None
        value = json.loads(cached)
        if not isinstance(value, dict):
            raise TypeError(f"Cached value for {key} must be a JSON object")
        return value

    async def _set(self, key: str, value: dict[str, object]) -> None:
        """One exact-key Redis write with TTL: O(1) average."""
        await self._redis.set(key, json.dumps(value, separators=(",", ":")), ex=self._ttl_seconds)

    async def _invalidate(self, key: str) -> None:
        """One exact-key invalidation without a keyspace scan: O(1) average."""
        await self._redis.delete(key)


class PersistentMarketDisplayCache:
    """SQLite display cache. Indexed reads, at most 512 data rows per response.

    Data rows have source identities. Request manifests reference those rows so
    overlapping pages/ranges do not duplicate the underlying market data.
    """

    def __init__(self, session: Session) -> None:
        self._session = session

    @staticmethod
    def request_key(kind: str, entity: str, params: dict) -> str:
        return sha256(json.dumps(["SSI", kind, entity, params], sort_keys=True, default=str).encode()).hexdigest()

    def read(self, kind: str, entity: str, params: dict, *, latest: bool = False) -> tuple[dict, datetime] | None:
        """Indexed manifest and batch primary-key reads: O(B log N), O(B) RAM."""
        if kind == "INDEX_SUMMARY" and (latest or params.get("trading_date")):
            statement = select(MarketDisplayCache).where(
                MarketDisplayCache.source == "SSI", MarketDisplayCache.data_kind == kind,
                MarketDisplayCache.entity == entity, MarketDisplayCache.timeframe == "",
            )
            if latest:
                statement = statement.where(MarketDisplayCache.trading_date <= datetime.now(ZoneInfo("Asia/Ho_Chi_Minh")).date())
            else:
                statement = statement.where(MarketDisplayCache.trading_date == date.fromisoformat(str(params["trading_date"])))
            row = self._session.scalar(statement.order_by(MarketDisplayCache.trading_date.desc()).limit(1))
            return (dict(row.payload), row.updated_at) if row else None
        key = self.request_key(kind, entity, params)
        manifest = self._session.get(MarketDisplayCache, ("SSI", "RESPONSE", key, "", ""))
        if manifest is None:
            return self._read_available_range(kind, entity, params)
        refs = manifest.payload.get("refs", [])
        if not refs or len(refs) > 512:
            return None
        rows = self._session.scalars(select(MarketDisplayCache).where(
            MarketDisplayCache.source == "SSI",
            tuple_(MarketDisplayCache.data_kind, MarketDisplayCache.entity, MarketDisplayCache.timeframe, MarketDisplayCache.timestamp_raw).in_([tuple(ref) for ref in refs]),
        ))
        records = {(row.data_kind, row.entity, row.timeframe, row.timestamp_raw): row.payload for row in rows}
        if len(records) != len({tuple(ref) for ref in refs}):
            return None
        body = dict(manifest.payload["body"])
        field = manifest.payload["field"]
        values = [records[tuple(ref)] for ref in refs]
        if field:
            body[field] = values
        else:
            body = dict(values[0])
        return body, manifest.updated_at

    def _read_available_range(self, kind: str, entity: str, params: dict) -> tuple[dict, datetime] | None:
        """Display a bounded first page of already collected rows for a new range.

        Coverage is explicitly partial, since cached rows do not prove that SSI
        has no other records. Subsequent source pages retain exact query manifests.
        """
        if kind not in {"OHLCV", "SECURITIES_SUMMARY"} or params.get("page_index") != 1:
            return None
        statement = select(MarketDisplayCache).where(
            MarketDisplayCache.source == "SSI", MarketDisplayCache.data_kind == kind,
            MarketDisplayCache.entity == entity, MarketDisplayCache.timeframe == str(params.get("time_frame") or ""),
            MarketDisplayCache.trading_date >= date.fromisoformat(str(params["period_start"])),
            MarketDisplayCache.trading_date <= date.fromisoformat(str(params["period_end"])),
        ).order_by(MarketDisplayCache.trading_date, MarketDisplayCache.timestamp_raw).limit(min(int(params["page_size"]), 500))
        rows = list(self._session.scalars(statement))
        if not rows:
            return None
        body = {
            "source": "SSI", "data_status": "AVAILABLE", "reason": None,
            "period_start": str(params["period_start"]), "period_end": str(params["period_end"]),
            "cache_coverage": "PARTIAL", "metadata": {"pageIndex": 1, "pageSize": params["page_size"]},
        }
        if kind == "OHLCV":
            body.update({"symbol": entity, "time_frame": params["time_frame"], "points": [row.payload for row in rows]})
        else:
            body["data"] = [row.payload for row in rows]
        return body, max(row.updated_at for row in rows)

    def write(self, kind: str, entity: str, params: dict, body: dict, started_at: datetime) -> bool:
        """Validate identities then batch upsert data and manifest in caller transaction.

        O(B log N) write time and O(B) RAM. Empty/error responses perform no writes.
        started_at orders overlapping requests, independently of completion time.
        """
        if body.get("data_status") not in (None, "AVAILABLE") or body.get("source") != "SSI":
            return False
        field = {"SECURITIES_SUMMARY": "data", "OHLCV": "points", "SECURITY_CATALOG": "items", "INDEX_LIST": "items"}.get(kind)
        rows = body.get(field) if field else [body]
        if not isinstance(rows, list) or not 0 < len(rows) <= 512:
            return False
        received_at = datetime.now(UTC)
        values = {}
        for row in rows:
            if not isinstance(row, dict):
                return False
            code = entity
            frame = str(params.get("time_frame") or "")
            raw_time = ""
            trading_day = None
            if kind == "SECURITY_CATALOG":
                code = row.get("symbol")
            elif kind == "INDEX_LIST":
                code = row.get("index")
            else:
                raw_time = str(row.get("trading_date") or row.get("tradingDate") or "")
                try:
                    trading_day = date.fromisoformat(raw_time.split(" ")[0].split("T")[0].replace("/", "-"))
                except ValueError:
                    return False
                if kind == "SECURITIES_SUMMARY":
                    code = row.get("symbol")
                # Range filters are kept exact. A fallback belongs only to the
                # latest-index lookup, never to a requested historical day.
                requested = params.get("trading_date")
                if requested and trading_day.isoformat() != str(requested):
                    return False
            if not isinstance(code, str) or not code.strip() or len(code) > 128:
                return False
            if trading_day is not None:
                if trading_day > datetime.now(ZoneInfo("Asia/Ho_Chi_Minh")).date():
                    return False
                if params.get("period_start") and trading_day < date.fromisoformat(str(params["period_start"])):
                    return False
                if params.get("period_end") and trading_day > date.fromisoformat(str(params["period_end"])):
                    return False
            if kind == "SECURITIES_SUMMARY" and code.upper() != entity:
                return False
            price_fields = {"INDEX_SUMMARY": ("value",), "SECURITIES_SUMMARY": ("close",), "OHLCV": ("open", "high", "low", "close")}.get(kind, ())
            try:
                if any(not Decimal(str(row.get(field))).is_finite() or Decimal(str(row.get(field))) <= 0 for field in price_fields):
                    return False
            except ArithmeticError:
                return False
            if kind == "OHLCV" and (type(row.get("volume")) is not int or row["volume"] < 0):
                return False
            ref = (kind, code.upper(), frame, raw_time)
            if ref in values:
                if values[ref]["payload"] != row:
                    return False
                continue
            values[ref] = {
                "source": "SSI", "data_kind": kind, "entity": code.upper(),
                "timeframe": frame, "timestamp_raw": raw_time, "trading_date": trading_day,
                "received_at": received_at, "updated_at": started_at,
                "data_status": "VALID_DISPLAY", "payload": row,
            }
        envelope = {key: value for key, value in body.items() if key != field}
        request_key = self.request_key(kind, entity, params)
        manifest = {
            "source": "SSI", "data_kind": "RESPONSE", "entity": request_key,
            "timeframe": "", "timestamp_raw": "", "trading_date": None,
            "received_at": received_at, "updated_at": started_at, "data_status": "VALID_DISPLAY",
            "payload": {"refs": [list(ref) for ref in values], "body": envelope if field else {}, "field": field,
                        "kind": kind, "entity": entity, "params": params},
        }
        for batch in (list(values.values()), [manifest]):
            statement = sqlite_insert(MarketDisplayCache).values(batch)
            statement = statement.on_conflict_do_update(
                index_elements=["source", "data_kind", "entity", "timeframe", "timestamp_raw"],
                set_={column: getattr(statement.excluded, column) for column in ("trading_date", "received_at", "updated_at", "data_status", "payload")},
                where=statement.excluded.updated_at > MarketDisplayCache.updated_at,
            )
            self._session.execute(statement)
        return True

    def recent_requests(self, limit: int = 128) -> list[dict]:
        """Read a bounded recent demand set for the existing maintenance scheduler."""
        return list(self._session.scalars(select(MarketDisplayCache.payload).where(
            MarketDisplayCache.source == "SSI", MarketDisplayCache.data_kind == "RESPONSE",
        ).order_by(MarketDisplayCache.updated_at.desc()).limit(limit)))

    def latest_security_summaries(self, *, symbols: list[str] | None, limit: int, offset: int, exchange: str | None = None, sector_code: str | None = None) -> list[dict]:
        """One SQL latest-per-symbol query over display-only summary rows, O(P) result RAM."""
        index_codes = select(MarketDisplayCache.entity).where(MarketDisplayCache.source == "SSI", MarketDisplayCache.data_kind == "INDEX_LIST")
        statement = select(
            MarketDisplayCache.entity.label("symbol"), MarketDisplayCache.payload.label("payload"),
            MarketDisplayCache.received_at.label("received_at"),
            func.row_number().over(partition_by=MarketDisplayCache.entity, order_by=(MarketDisplayCache.trading_date.desc(), MarketDisplayCache.updated_at.desc())).label("rank"),
        ).where(MarketDisplayCache.source == "SSI", MarketDisplayCache.data_kind == "SECURITIES_SUMMARY", MarketDisplayCache.entity.not_in(index_codes))
        if symbols is not None:
            statement = statement.where(MarketDisplayCache.entity.in_(symbols))
        ranked = statement.subquery()
        catalog = aliased(MarketDisplayCache)
        page = select(ranked.c.symbol, ranked.c.payload, ranked.c.received_at, catalog.payload).outerjoin(catalog, (catalog.source == "SSI") & (catalog.data_kind == "SECURITY_CATALOG") & (catalog.entity == ranked.c.symbol)).where(ranked.c.rank == 1)
        if exchange:
            page = page.where(catalog.payload["exchange"].as_string() == exchange)
        if sector_code:
            page = page.where(catalog.payload["sector_code"].as_string() == sector_code)
        rows = self._session.execute(page.order_by(ranked.c.symbol).limit(min(limit, 500)).offset(offset))
        return [{"symbol": symbol, "payload": payload, "received_at": received, "catalog": metadata or {}} for symbol, payload, received, metadata in rows]

    def display_symbol_page(self, *, observed_symbols: list[str], symbols: list[str] | None, exchange: str | None, sector_code: str | None, limit: int, offset: int) -> list[tuple[str, dict]]:
        """One SQL union owns pagination across display sources; O(P) application RAM.

        DISTINCT/index scans run in SQLite, never loading historical payloads into
        application memory. P<=500. No query per symbol and no execution eligibility.
        """
        indexes = select(MarketDisplayCache.entity).where(MarketDisplayCache.source == "SSI", MarketDisplayCache.data_kind == "INDEX_LIST")
        selections = [
            select(MarketDisplayCache.entity.label("symbol")).where(MarketDisplayCache.source == "SSI", MarketDisplayCache.data_kind == "SECURITIES_SUMMARY", MarketDisplayCache.entity.not_in(indexes)),
            select(MarketQuote.symbol.label("symbol")).where(MarketQuote.source == "SSI"),
            select(MarketSnapshotAudit.symbol.label("symbol")).where(MarketSnapshotAudit.source == "SSI", MarketSnapshotAudit.status == "OBSERVATION_ONLY", MarketSnapshotAudit.raw_payload["event_type"].as_string().in_(("TRADE", "QUOTE"))),
        ]
        # Stream status exposes a bounded observation buffer, not the full market.
        selections.extend(select(literal(value).label("symbol")) for value in sorted(set(observed_symbols)))
        candidates = union(*selections).subquery()
        catalog = aliased(MarketDisplayCache)
        query = select(candidates.c.symbol, catalog.payload).outerjoin(catalog, (catalog.source == "SSI") & (catalog.data_kind == "SECURITY_CATALOG") & (catalog.entity == candidates.c.symbol)).where(candidates.c.symbol.is_not(None))
        if symbols is not None:
            query = query.where(candidates.c.symbol.in_(symbols))
        if exchange:
            query = query.where(catalog.payload["exchange"].as_string() == exchange)
        if sector_code:
            query = query.where(catalog.payload["sector_code"].as_string() == sector_code)
        return [(symbol, metadata or {}) for symbol, metadata in self._session.execute(query.order_by(candidates.c.symbol).limit(min(limit, 500)).offset(offset))]


class MarketRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def get_security(self, symbol: str) -> Security | None:
        """Primary-key lookup: O(log n) in the database, O(1) if identity-mapped."""
        return self._session.get(Security, symbol.upper())

    def list_securities(self, *, limit: int = 100, offset: int = 0) -> list[Security]:
        statement = select(Security).order_by(Security.symbol).offset(offset).limit(limit)
        return list(self._session.scalars(statement))

    def latest_quote(self, symbol: str, *, source: str) -> MarketQuoteRecord | None:
        """Read only stable quote columns so a later optional schema field is not required."""
        statement = (
            select(*self._quote_columns())
            .where(
                MarketQuote.symbol == symbol.upper(),
                MarketQuote.source == source.upper(),
            )
            .order_by(MarketQuote.observed_at.desc(), MarketQuote.quote_id)
            .limit(1)
        )
        row = self._session.execute(statement).one_or_none()
        return self._quote_record(row) if row is not None else None

    def latest_quotes(
        self,
        *,
        source: str,
        symbols: Sequence[str] | None = None,
        as_of: datetime | None = None,
        exchange: str | None = None,
        sector_code: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[MarketQuoteRecord]:
        """Fetch one latest quote per symbol in one paged query; O(M log M + K)."""
        normalized_symbols = [symbol.strip().upper() for symbol in symbols] if symbols is not None else None
        if normalized_symbols == []:
            return []

        ranked_query = select(
            MarketQuote.quote_id.label("quote_id"),
            func.row_number()
            .over(
                partition_by=MarketQuote.symbol,
                order_by=(MarketQuote.observed_at.desc(), MarketQuote.quote_id),
            )
            .label("row_number"),
        ).where(MarketQuote.source == source.upper())
        if as_of is not None:
            ranked_query = ranked_query.where(MarketQuote.observed_at <= as_of)
        if normalized_symbols is not None:
            ranked_query = ranked_query.where(MarketQuote.symbol.in_(normalized_symbols))

        if exchange is not None or sector_code is not None:
            ranked_query = ranked_query.join(Security, Security.symbol == MarketQuote.symbol)
            if exchange is not None:
                ranked_query = ranked_query.where(Security.exchange == exchange.upper())
            if sector_code is not None:
                columns = self._security_column_names()
                if "sector_code" not in columns:
                    raise MarketDataUnavailable("SECURITY_SECTOR_METADATA_NOT_AVAILABLE")
                ranked_query = ranked_query.where(Security.sector_code == sector_code.upper())

        latest = ranked_query.subquery()
        statement = (
            select(*self._quote_columns())
            .join(latest, latest.c.quote_id == MarketQuote.quote_id)
            .where(latest.c.row_number == 1)
            .order_by(MarketQuote.symbol)
            .offset(offset)
            .limit(limit)
        )
        return [self._quote_record(row) for row in self._session.execute(statement).all()]

    def price_history(
        self,
        symbol: str,
        *,
        source: str,
        start_at: datetime,
        end_at: datetime,
        limit: int = 500,
        offset: int = 0,
    ) -> list[MarketQuoteRecord]:
        """Read a bounded [start, end) series in O(log N + K) using the symbol/source/time key."""
        statement = (
            select(*self._quote_columns())
            .where(
                MarketQuote.symbol == symbol.upper(),
                MarketQuote.source == source.upper(),
                MarketQuote.observed_at >= start_at,
                MarketQuote.observed_at < end_at,
            )
            .order_by(MarketQuote.observed_at, MarketQuote.quote_id)
            .offset(offset)
            .limit(limit)
        )
        return [self._quote_record(row) for row in self._session.execute(statement).all()]

    def latest_index(self, index_code: str, *, source: str) -> MarketIndexRecord | None:
        """Indexed provider index lookup; never reads simulated execution data."""
        statement = (
            select(
                MarketIndexSnapshot.index_code,
                MarketIndexSnapshot.source,
                MarketIndexSnapshot.observed_at,
                MarketIndexSnapshot.value,
                MarketIndexSnapshot.change_points,
                MarketIndexSnapshot.change_percent,
            )
            .where(
                MarketIndexSnapshot.index_code == index_code.upper(),
                MarketIndexSnapshot.source == source.upper(),
            )
            .order_by(MarketIndexSnapshot.observed_at.desc(), MarketIndexSnapshot.snapshot_id)
            .limit(1)
        )
        row = self._session.execute(statement).one_or_none()
        return MarketIndexRecord(*row) if row is not None else None

    def list_security_catalog(
        self,
        *,
        exchange: str | None = None,
        sector_code: str | None = None,
        query: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[SecurityCatalogRecord], bool]:
        """Fetch a bounded security page; return whether sector metadata exists in this DB."""
        columns = self._security_column_names()
        sector_available = {"sector_code", "sector_name"}.issubset(columns)
        if sector_code is not None and not sector_available:
            raise MarketDataUnavailable("SECURITY_SECTOR_METADATA_NOT_AVAILABLE")

        selected = [
            Security.symbol,
            Security.name,
            Security.exchange,
            Security.security_type,
            Security.is_active,
        ]
        if sector_available:
            selected.extend((Security.sector_code, Security.sector_name))
        statement = select(*selected)
        if exchange:
            statement = statement.where(Security.exchange == exchange.upper())
        if sector_code:
            statement = statement.where(Security.sector_code == sector_code.upper())
        if query:
            statement = statement.where(Security.symbol.like(f"{query.strip().upper()}%"))
        statement = statement.order_by(Security.symbol).offset(offset).limit(limit)

        records = []
        for row in self._session.execute(statement).all():
            values = tuple(row)
            sector = values[5:7] if sector_available else (None, None)
            records.append(SecurityCatalogRecord(*values[:5], *sector))
        return records, sector_available

    def get_security_catalog_record(
        self, symbol: str
    ) -> tuple[SecurityCatalogRecord | None, bool]:
        """Read one exact security-master key without loading deferred sector fields."""
        columns = self._security_column_names()
        sector_available = {"sector_code", "sector_name"}.issubset(columns)
        selected = [
            Security.symbol,
            Security.name,
            Security.exchange,
            Security.security_type,
            Security.is_active,
        ]
        if sector_available:
            selected.extend((Security.sector_code, Security.sector_name))
        row = self._session.execute(
            select(*selected).where(Security.symbol == symbol.strip().upper()).limit(1)
        ).one_or_none()
        if row is None:
            return None, sector_available
        values = tuple(row)
        sector = values[5:7] if sector_available else (None, None)
        return SecurityCatalogRecord(*values[:5], *sector), sector_available

    def add_quotes(self, quotes: Sequence[MarketQuote]) -> None:
        self._session.add_all(quotes)

    def _security_column_names(self) -> set[str]:
        return {
            str(column["name"])
            for column in inspect(self._session.get_bind()).get_columns("securities")
        }

    @staticmethod
    def _quote_columns():
        return (
            MarketQuote.symbol,
            MarketQuote.source,
            MarketQuote.observed_at,
            MarketQuote.last_price,
            MarketQuote.last_quantity,
            MarketQuote.reference_price,
            MarketQuote.bid_price,
            MarketQuote.bid_quantity,
            MarketQuote.ask_price,
            MarketQuote.ask_quantity,
            MarketQuote.change_percent,
        )

    @classmethod
    def _quote_record(cls, row) -> MarketQuoteRecord:
        return MarketQuoteRecord(*row)
