from datetime import UTC, datetime
import json
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from trading_simulator.data.database.models import (
    MarketSnapshotAudit, MarketSnapshotState, ScopedMarketSnapshotState,
)


class MarketSnapshotReconciliationRepository:
    """Persist raw snapshot attempts and lock per-symbol sequence watermarks."""

    def __init__(self, session: Session, simulation_session_id: UUID | None = None) -> None:
        self._session = session
        self._scope = simulation_session_id

    def save_display_observations(self, observations: list[dict[str, Any]]) -> int:
        """Append at most 512 observations atomically, O(B) application RAM.

        Caller owns BEGIN IMMEDIATE and commit. Fingerprints identify equal
        payloads for display storage, never source events or liquidity updates.
        """
        batch = {}
        for event in observations[:512]:
            if event.get("source") != "SSI" or event.get("event_type") not in {
                "TRADE", "QUOTE", "MARKET_MASTER", "MARKET_FLAG", "MARKET_STATUS"
            }:
                continue
            symbol = event.get("symbol") or event.get("board")
            if not isinstance(symbol, str) or not 0 < len(symbol) <= 16:
                continue
            fields = event.get("fields") or {}
            if event.get("event_type") == "QUOTE" and not (fields.get("bids") or fields.get("asks")):
                continue
            if event.get("event_type") == "TRADE":
                try:
                    price = Decimal(str(fields.get("price")))
                    quantity = Decimal(str(fields.get("quantity")))
                    if not price.is_finite() or price <= 0 or not quantity.is_finite() or quantity <= 0 or quantity != quantity.to_integral_value():
                        continue
                except (ValueError, InvalidOperation):
                    continue
            received = datetime.fromisoformat(str(event["received_at_utc"]).replace("Z", "+00:00"))
            if received.utcoffset() is None:
                continue
            identity = {key: value for key, value in event.items() if key not in {
                "received_at_utc", "depth_update_status", "liquidity_status", "liquidity_reason",
                "liquidity_replenished", "freshness_status"
            }}
            fingerprint = sha256(json.dumps(identity, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
            batch.setdefault(fingerprint, (symbol, received, event))
        if not batch:
            return 0
        existing = set(self._session.scalars(select(MarketSnapshotAudit.fingerprint).where(
            MarketSnapshotAudit.source == "SSI",
            MarketSnapshotAudit.fingerprint.in_(batch),
        )))
        # One set query for the latest observations of the batch's symbols.
        latest = self._display_rows({item[0] for item in batch.values()})
        watermarks = {(row.get("event_type"), row.get("symbol") or row.get("board")): row for row in latest}
        rows = []
        for fingerprint, (symbol, received, event) in batch.items():
            if fingerprint in existing:
                continue
            previous = watermarks.get((event.get("event_type"), symbol))
            if previous is not None:
                # Compare only timestamps with the same explicit source format.
                # This does not assign a timezone or manufacture a source sequence.
                old_time = previous.get("timestamp_raw")
                new_time = event.get("timestamp_raw")
                if isinstance(old_time, str) and isinstance(new_time, str):
                    try:
                        old_at = datetime.fromisoformat(old_time.replace("/", "-"))
                        new_at = datetime.fromisoformat(new_time.replace("/", "-"))
                    except ValueError:
                        continue
                    if old_at.utcoffset() != new_at.utcoffset() or new_at < old_at:
                        continue
            rows.append({
                "source": "SSI", "fingerprint": fingerprint, "symbol": symbol,
                "status": "OBSERVATION_ONLY", "reason": "DISPLAY_ONLY_NOT_EXECUTION_DATA",
                "raw_payload": event, "created_at": received.astimezone(UTC),
            })
        if rows:
            # Omit scoped execution columns so display-only startup can still use revision 0028.
            self._session.execute(sqlite_insert(MarketSnapshotAudit.__table__), rows)
        return len(rows)

    def latest_display_observations(self, symbol: str) -> list[dict[str, Any]]:
        """One ranked query, at most six result rows and O(1) application RAM.

        Existing symbol/time index narrows the range. Ranking costs O(H log H)
        for H audit rows of this symbol without a dedicated type/time cache index.
        """
        return self._display_rows({symbol.upper()})

    def display_quote_page(self, *, symbols: list[str] | None, limit: int, offset: int) -> list[dict[str, Any]]:
        """Two queries per bounded page, O(page size) application RAM."""
        statement = select(MarketSnapshotAudit.symbol).where(
            MarketSnapshotAudit.source == "SSI",
            MarketSnapshotAudit.status == "OBSERVATION_ONLY",
            MarketSnapshotAudit.raw_payload["event_type"].as_string().in_(("TRADE", "QUOTE")),
        )
        if symbols is not None:
            statement = statement.where(MarketSnapshotAudit.symbol.in_(symbols))
        page = set(self._session.scalars(statement.group_by(MarketSnapshotAudit.symbol).order_by(MarketSnapshotAudit.symbol).limit(min(limit, 500)).offset(offset)))
        return self._display_rows(page)

    def _display_rows(self, symbols: set[str]) -> list[dict[str, Any]]:
        """One set query, at most six payloads per symbol; no per-symbol SQL loop."""
        if not symbols:
            return []
        ranked = select(
            MarketSnapshotAudit.raw_payload.label("payload"),
            func.row_number().over(
                partition_by=(MarketSnapshotAudit.symbol, MarketSnapshotAudit.raw_payload["event_type"].as_string()),
                order_by=(MarketSnapshotAudit.created_at.desc(), MarketSnapshotAudit.audit_id.desc()),
            ).label("rank"),
        ).where(
            MarketSnapshotAudit.source == "SSI",
            MarketSnapshotAudit.symbol.in_(symbols),
            MarketSnapshotAudit.status == "OBSERVATION_ONLY",
        ).subquery()
        return [row for row in self._session.scalars(select(ranked.c.payload).where(ranked.c.rank == 1)) if isinstance(row, dict)]

    def validated_observed_at(self, source: str, fingerprint: str | None) -> datetime | None:
        if not fingerprint:
            return None
        value = self._session.scalar(
            select(MarketSnapshotAudit.observed_at).where(
                MarketSnapshotAudit.source == source,
                MarketSnapshotAudit.simulation_session_id == self._scope,
                MarketSnapshotAudit.fingerprint == fingerprint,
                MarketSnapshotAudit.status == "VALIDATED",
            ).limit(1)
        )
        if value is not None and value.utcoffset() is None:
            return value.replace(tzinfo=UTC)
        return value

    def validated_depth(self, source: str, fingerprint: str) -> dict | None:
        if not fingerprint:
            return None
        return self._session.scalar(select(MarketSnapshotAudit.normalized_payload).where(
            MarketSnapshotAudit.source == source,
            MarketSnapshotAudit.simulation_session_id == self._scope,
            MarketSnapshotAudit.fingerprint == fingerprint,
            MarketSnapshotAudit.status == "VALIDATED",
        ).limit(1))

    def fingerprint_seen(self, source: str, fingerprint: str) -> bool:
        return (
            self._session.scalar(
                select(MarketSnapshotAudit.audit_id)
                .where(
                    MarketSnapshotAudit.source == source,
                    MarketSnapshotAudit.simulation_session_id == self._scope,
                    MarketSnapshotAudit.fingerprint == fingerprint,
                )
                .limit(1)
            )
            is not None
        )

    def add_audit(
        self,
        *,
        source: str,
        fingerprint: str,
        source_event_id: str | None,
        symbol: str | None,
        sequence: int | None,
        observed_at: datetime | None,
        status: str,
        reason: str | None,
        raw_payload: dict[str, Any],
        normalized_payload: dict[str, Any] | None = None,
    ) -> MarketSnapshotAudit:
        audit = MarketSnapshotAudit(
            source=source,
            simulation_session_id=self._scope,
            fingerprint=fingerprint,
            source_event_id=source_event_id,
            symbol=symbol,
            sequence=sequence,
            observed_at=observed_at,
            status=status,
            reason=reason,
            raw_payload=raw_payload,
            normalized_payload=normalized_payload,
        )
        self._session.add(audit)
        self._session.flush()
        return audit

    def lock_state(self, source: str, symbol: str) -> MarketSnapshotState | ScopedMarketSnapshotState:
        model = MarketSnapshotState
        values = {
            "source": source,
            "symbol": symbol,
            "last_sequence": 0,
            "last_fingerprint": "",
        }
        columns = ["source", "symbol"]
        if self._scope is not None:
            model = ScopedMarketSnapshotState
            columns.insert(1, "simulation_session_id")
            values.update(simulation_session_id=self._scope, updated_at=datetime.now(UTC))
        statement = sqlite_insert(model).values(**values).on_conflict_do_nothing(index_elements=columns)
        self._session.execute(statement)
        state = self._session.scalar(
            select(model)
            .filter_by(**{column: values[column] for column in columns})
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if state is None:
            raise RuntimeError("Unable to create or lock the market snapshot state row.")
        return state
