import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from hashlib import sha256
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from trading_simulator.config.constants import MarketDataSource
from trading_simulator.config.settings import ConfigError
from trading_simulator.core.market.liquidity_pool import (
    SharedMarketLiquidityPool,
    SnapshotLevel,
    SSIMarketSnapshot,
)
from trading_simulator.data.database.models import Security
from trading_simulator.data.repositories.market_snapshot_reconciliation_repository import (
    MarketSnapshotReconciliationRepository,
)


class SnapshotStatus(StrEnum):
    VALIDATED = "VALIDATED"
    DUPLICATE = "DUPLICATE"
    STALE = "STALE"
    INVALID = "INVALID"
    INCOMPLETE = "INCOMPLETE"
    QUARANTINED = "QUARANTINED"


@dataclass(frozen=True, slots=True)
class SnapshotIngestionResult:
    audit_id: UUID
    fingerprint: str
    status: SnapshotStatus
    reason: str | None
    needs_reconciliation: bool = False


class SSISnapshotPipeline:
    """Validate, audit, order, and publish canonical SSI full-book snapshots."""

    _SYMBOL_PATTERN = re.compile(r"^[A-Z0-9._-]{1,16}$")

    def __init__(
        self,
        session: Session,
        liquidity_pool: SharedMarketLiquidityPool,
        *,
        max_age: timedelta,
        clock=lambda: datetime.now(UTC),
        after_commit: Callable[[SSIMarketSnapshot], Awaitable[object]] | None = None,
    ) -> None:
        if liquidity_pool.source != MarketDataSource.SSI:
            raise ConfigError("SSI snapshot ingestion requires an SSI-only liquidity pool.")
        if liquidity_pool.database_session is not session:
            raise ConfigError(
                "SSI snapshot audit and shared liquidity must use the same persistent session."
            )
        if max_age <= timedelta(0):
            raise ValueError("Snapshot freshness limit must be positive.")
        self._session = session
        self._repository = MarketSnapshotReconciliationRepository(session)
        self._liquidity_pool = liquidity_pool
        self._max_age = max_age
        self._clock = clock
        self._after_commit = after_commit

    async def consume(
        self, messages: AsyncIterator[object]
    ) -> AsyncIterator[SnapshotIngestionResult]:
        """Stream raw WebSocket messages through the same bounded ingestion path."""
        async for message in messages:
            yield await self.ingest(message)

    async def ingest(self, raw_message: object) -> SnapshotIngestionResult:
        if self._session.in_transaction():
            raise ConfigError("SSI snapshot ingestion requires a clean session.")
        raw_payload, fingerprint = self._fingerprint(raw_message)
        with self._session.begin():
            if self._repository.fingerprint_seen(MarketDataSource.SSI.value, fingerprint):
                audit = self._repository.add_audit(
                    source=MarketDataSource.SSI.value,
                    fingerprint=fingerprint,
                    source_event_id=None,
                    symbol=None,
                    sequence=None,
                    observed_at=None,
                    status=SnapshotStatus.DUPLICATE.value,
                    reason="An identical raw payload was already received.",
                    raw_payload=raw_payload,
                )
                return self._result(audit, SnapshotStatus.DUPLICATE)

            parsed, status, reason, fields = self._parse(raw_message)
            audit = self._repository.add_audit(
                source=MarketDataSource.SSI.value,
                fingerprint=fingerprint,
                source_event_id=fields["source_event_id"],
                symbol=fields["symbol"],
                sequence=fields["sequence"],
                observed_at=fields["observed_at"],
                status=status.value,
                reason=reason,
                raw_payload=raw_payload,
                normalized_payload=self._normalized(parsed) if parsed is not None else None,
            )
            if status != SnapshotStatus.VALIDATED or parsed is None:
                return self._result(audit, status)

            state = self._repository.lock_state(
                MarketDataSource.SSI.value, parsed.symbol.upper()
            )
            if state.last_fingerprint == fingerprint:
                audit.status = SnapshotStatus.DUPLICATE.value
                audit.reason = "This snapshot fingerprint is already the latest accepted quote."
                self._session.flush()
                return self._result(audit, SnapshotStatus.DUPLICATE)
            if parsed.sequence is None:
                raise ConfigError("A validated SSI snapshot must carry an adapter sequence.")
            if parsed.sequence <= state.last_sequence:
                audit.status = SnapshotStatus.STALE.value
                audit.reason = "Sequence watermark is not newer than the last accepted snapshot."
                self._session.flush()
                return self._result(audit, SnapshotStatus.STALE)

            needs_reconciliation = await self._liquidity_pool.apply_validated_ssi_snapshot(
                parsed, fingerprint
            )
            state.last_sequence = parsed.sequence
            state.last_fingerprint = fingerprint
            state.updated_at = self._clock()
            audit.reason = (
                "One or more levels were held for reconciliation because the new quantity "
                "is below reserved plus consumed quantity."
                if needs_reconciliation
                else None
            )
            self._session.flush()
            result = SnapshotIngestionResult(
                audit.audit_id,
                fingerprint,
                SnapshotStatus.VALIDATED,
                audit.reason,
                needs_reconciliation,
            )
        if (
            self._after_commit is not None
            and result.status == SnapshotStatus.VALIDATED
            and not result.needs_reconciliation
        ):
            await self._after_commit(parsed)
        return result

    def _parse(
        self, raw_message: object
    ) -> tuple[
        SSIMarketSnapshot | None,
        SnapshotStatus,
        str | None,
        dict[str, Any],
    ]:
        fields: dict[str, Any] = {
            "source_event_id": None,
            "symbol": None,
            "sequence": None,
            "observed_at": None,
        }
        if not isinstance(raw_message, Mapping):
            return None, SnapshotStatus.INVALID, "SSI message must be a JSON object.", fields

        payload = raw_message
        record_type = payload.get("Rtype", payload.get("rtype"))
        if record_type is None:
            return None, SnapshotStatus.INCOMPLETE, "SSI quote is missing Rtype.", fields
        if str(record_type).upper() != "X":
            return None, SnapshotStatus.INVALID, "SSI message is not a stock-price quote.", fields

        raw_symbol = payload.get("symbol", payload.get("Symbol"))
        if raw_symbol is None:
            return None, SnapshotStatus.INCOMPLETE, "SSI quote is missing Symbol.", fields
        if not isinstance(raw_symbol, str):
            return None, SnapshotStatus.INVALID, "SSI Symbol must be a string.", fields
        symbol = raw_symbol.strip().upper()
        fields["symbol"] = symbol
        if not self._SYMBOL_PATTERN.fullmatch(symbol):
            return None, SnapshotStatus.INVALID, "SSI Symbol has an invalid format.", fields
        if self._session.scalar(select(Security.symbol).where(Security.symbol == symbol)) is None:
            return None, SnapshotStatus.INVALID, "SSI Symbol is absent from the security master.", fields

        source_event_id = payload.get("source_event_id", payload.get("sourceEventId"))
        if source_event_id is not None and not isinstance(source_event_id, str):
            return None, SnapshotStatus.INVALID, "source_event_id must be a string when supplied.", fields
        fields["source_event_id"] = source_event_id

        sequence = payload.get("sequence")
        if sequence is not None and (type(sequence) is not int or sequence <= 0):
            return None, SnapshotStatus.INVALID, "SSI sequence must be a positive integer.", fields
        fields["sequence"] = sequence

        semantics = payload.get("semantics")
        if semantics is not None and not isinstance(semantics, str):
            return None, SnapshotStatus.INVALID, "Snapshot semantics must be a string.", fields

        observed_at = self._parse_timestamp(payload)
        if observed_at is None:
            return (
                None,
                SnapshotStatus.INCOMPLETE,
                "SSI TradingDate/Time requires a verified adapter timestamp parser.",
                fields,
            )
        fields["observed_at"] = observed_at
        now = self._clock()
        if observed_at > now:
            return None, SnapshotStatus.INVALID, "SSI quote timestamp is in the future.", fields
        if now - observed_at > self._max_age:
            return None, SnapshotStatus.STALE, "SSI quote exceeds the configured freshness limit.", fields

        try:
            bids, asks = self._parse_levels(payload)
        except (TypeError, ValueError) as exc:
            return None, SnapshotStatus.INVALID, str(exc), fields
        if bids is None or asks is None:
            return (
                None,
                SnapshotStatus.INCOMPLETE,
                "SSI quote must contain both bid and ask depth fields.",
                fields,
            )
        if sequence is None:
            return (
                None,
                SnapshotStatus.QUARANTINED,
                "SSI message has no verified sequence watermark; ordering cannot be established.",
                fields,
            )
        if semantics is None or semantics.upper() != "FULL_BOOK":
            return (
                None,
                SnapshotStatus.QUARANTINED,
                "SSI message has no verified full-book semantics; no liquidity is admitted.",
                fields,
            )

        return (
            SSIMarketSnapshot(
                symbol=symbol,
                observed_at=observed_at,
                bids=bids,
                asks=asks,
                source_event_id=source_event_id,
                sequence=sequence,
                semantics="FULL_BOOK",
            ),
            SnapshotStatus.VALIDATED,
            None,
            fields,
        )

    @classmethod
    def _parse_levels(
        cls, payload: Mapping[str, object]
    ) -> tuple[tuple[SnapshotLevel, ...] | None, tuple[SnapshotLevel, ...] | None]:
        if "bids" in payload and "asks" in payload:
            return cls._parse_level_list(payload["bids"]), cls._parse_level_list(payload["asks"])

        bid_fields = [f"BidPrice{level}" in payload and f"BidVol{level}" in payload for level in range(1, 11)]
        ask_fields = [f"AskPrice{level}" in payload and f"AskVol{level}" in payload for level in range(1, 11)]
        if not all(bid_fields) or not all(ask_fields):
            return None, None
        bids = cls._parse_flat_levels(payload, "BidPrice", "BidVol")
        asks = cls._parse_flat_levels(payload, "AskPrice", "AskVol")
        return bids, asks

    @classmethod
    def _parse_level_list(cls, raw_levels: object) -> tuple[SnapshotLevel, ...]:
        if not isinstance(raw_levels, list) or len(raw_levels) > 10:
            raise ValueError("SSI depth must be a list of at most ten levels.")
        levels: list[SnapshotLevel] = []
        seen_prices: set[int] = set()
        for raw_level in raw_levels:
            if not isinstance(raw_level, Mapping):
                raise TypeError("Each SSI depth level must be an object.")
            price = cls._integer(raw_level.get("price"), "price", positive=True)
            quantity = cls._integer(raw_level.get("quantity"), "quantity", positive=False)
            if price in seen_prices:
                raise ValueError("SSI depth contains a duplicate price level.")
            seen_prices.add(price)
            levels.append(SnapshotLevel(price=price, quantity=quantity))
        return tuple(levels)

    @classmethod
    def _parse_flat_levels(
        cls, payload: Mapping[str, object], price_prefix: str, volume_prefix: str
    ) -> tuple[SnapshotLevel, ...]:
        levels = []
        seen_prices: set[int] = set()
        for index in range(1, 11):
            raw_price = payload[f"{price_prefix}{index}"]
            raw_quantity = payload[f"{volume_prefix}{index}"]
            if raw_price in (0, "0", None) and raw_quantity in (0, "0", None):
                continue
            price = cls._integer(raw_price, f"{price_prefix}{index}", positive=True)
            quantity = cls._integer(raw_quantity, f"{volume_prefix}{index}", positive=False)
            if price in seen_prices:
                raise ValueError("SSI depth contains a duplicate price level.")
            seen_prices.add(price)
            levels.append(SnapshotLevel(price=price, quantity=quantity))
        return tuple(levels)

    @staticmethod
    def _integer(value: object, name: str, *, positive: bool) -> int:
        if type(value) is int:
            result = value
        elif isinstance(value, str) and value.isdecimal():
            result = int(value)
        else:
            raise ValueError(f"SSI {name} must be an integer in configured VND/share units.")
        if (positive and result <= 0) or (not positive and result < 0):
            raise ValueError(f"SSI {name} is outside the permitted range.")
        return result

    @staticmethod
    def _parse_timestamp(payload: Mapping[str, object]) -> datetime | None:
        value = payload.get("observed_at", payload.get("timestamp"))
        if isinstance(value, datetime):
            observed_at = value
        elif isinstance(value, str):
            try:
                observed_at = datetime.fromisoformat(value)
            except ValueError:
                return None
        else:
            return None
        if observed_at.tzinfo is None or observed_at.utcoffset() is None:
            return None
        return observed_at.astimezone(UTC)

    @staticmethod
    def _fingerprint(raw_message: object) -> tuple[dict[str, Any], str]:
        if isinstance(raw_message, Mapping):
            raw_payload = dict(raw_message)
        else:
            raw_payload = {"raw_type": type(raw_message).__name__}
        try:
            serialized = json.dumps(
                raw_payload,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
                default=SSISnapshotPipeline._json_default,
            )
        except (TypeError, ValueError):
            raw_payload = {
                "raw_type": type(raw_message).__name__,
                "serialization_error": True,
            }
            serialized = json.dumps(raw_payload, sort_keys=True, separators=(",", ":"))
        raw_payload = json.loads(serialized)
        return raw_payload, sha256(serialized.encode("utf-8")).hexdigest()

    @staticmethod
    def _json_default(value: object) -> str:
        if isinstance(value, (datetime, Decimal)):
            return value.isoformat() if isinstance(value, datetime) else str(value)
        raise TypeError(f"Unsupported raw SSI value: {type(value).__name__}")

    @staticmethod
    def _normalized(snapshot: SSIMarketSnapshot) -> dict[str, Any]:
        return {
            "symbol": snapshot.symbol,
            "observed_at": snapshot.observed_at.isoformat(),
            "sequence": snapshot.sequence,
            "semantics": snapshot.semantics,
            "bids": [
                {"price": level.price, "quantity": level.quantity} for level in snapshot.bids
            ],
            "asks": [
                {"price": level.price, "quantity": level.quantity} for level in snapshot.asks
            ],
        }

    @staticmethod
    def _result(audit, status: SnapshotStatus) -> SnapshotIngestionResult:
        return SnapshotIngestionResult(
            audit_id=audit.audit_id,
            fingerprint=audit.fingerprint,
            status=status,
            reason=audit.reason,
        )
