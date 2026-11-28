from dataclasses import dataclass
from datetime import datetime
from typing import Any

from trading_simulator.data.ingestion.market_events import MarketEvent


@dataclass(frozen=True, slots=True)
class SSIEventMapping:
    event_type: str
    status: str
    reason: str | None
    source: str
    source_event_id: str | None
    timestamp_raw: str | None
    event: MarketEvent | None = None
    display_data: dict[str, object] | None = None
    validated_book_payload: dict[str, Any] | None = None


def map_market_event(raw: dict[str, Any]) -> dict[str, Any]:
    """Normalize generic field names without inferring SSI event semantics."""
    return {str(key).strip().lower(): value for key, value in raw.items()}


def map_ssi_sdk_message(message: object) -> SSIEventMapping:
    """Keep observed SDK frames out of execution mapping until their contracts are complete."""
    name = type(message).__name__
    timestamp = _raw_timestamp(getattr(message, "trading_time", None))
    reasons = {
        "TradeMessage": ("TRADE", "AUTHORITATIVE_TRADE_EVENT_ID_UNCONFIRMED"),
        "QuoteMessage": ("QUOTE", "PRICE_UNIT_DEPTH_SEQUENCE_UNCONFIRMED"),
        "IndexTickMessage": ("INDEX_TICK", "SDK_INDEX_TICK_VALUE_MAPPING_UNCONFIRMED"),
        "MarketFlagMessage": ("MARKET_FLAG", "SSI_MARKET_FLAG_SEMANTICS_UNCONFIRMED"),
        "MarketStatusMessage": ("MARKET_STATUS", "SSI_SESSION_STATUS_MAPPING_UNCONFIRMED"),
        "MarketDataMessage": ("MARKET_MASTER", "SSI_SECURITY_STATUS_AND_PRICE_BAND_UNCONFIRMED"),
    }
    kind, reason = reasons.get(name, ("UNKNOWN", "UNSUPPORTED_SSI_SDK_MESSAGE"))
    return _blocked(kind, reason, timestamp)


def map_ssi_event(topic: str, raw: object) -> SSIEventMapping:
    """Fail closed and never synthesize event IDs from timestamps or payload fingerprints."""
    payload = raw if isinstance(raw, dict) else {}
    if not topic.strip():
        return _blocked("UNKNOWN", "SSI_TOPIC_REQUIRED", _raw_timestamp(payload.get("t")))
    kind, _ = _topic_kind(topic.strip())
    reasons = {
        "TRADE": "AUTHORITATIVE_TRADE_EVENT_ID_UNCONFIRMED",
        "QUOTE": "PRICE_UNIT_DEPTH_SEQUENCE_UNCONFIRMED",
        "INDEX_TICK": "SDK_INDEX_TICK_VALUE_MAPPING_UNCONFIRMED",
        "INDEX_SUMMARY": "AUTHORITATIVE_INDEX_EVENT_ID_UNCONFIRMED",
        "MARKET": "SSI_MARKET_STATUS_FIELD_SEMANTICS_UNCONFIRMED",
        "MARKET_FLAG": "SSI_MARKET_FLAG_SEMANTICS_UNCONFIRMED",
    }
    return _blocked(
        kind,
        reasons.get(kind, "UNSUPPORTED_SSI_TOPIC"),
        _raw_timestamp(payload.get("t")),
    )


def _topic_kind(topic: str) -> tuple[str, str | None]:
    if topic == "market.flag":
        return "MARKET_FLAG", None
    if topic.startswith("trade.index."):
        return "INDEX_TICK", topic.removeprefix("trade.index.")
    if topic.startswith("indexsummary."):
        return "INDEX_SUMMARY", topic.removeprefix("indexsummary.")
    if topic.startswith("trade.") and topic.endswith("@tick"):
        return "TRADE", topic[len("trade.") : -len("@tick")]
    if topic.startswith("quote.") and topic.endswith("@tick"):
        return "QUOTE", topic[len("quote.") : -len("@tick")]
    if topic.startswith("market."):
        return "MARKET", topic.removeprefix("market.")
    return "UNKNOWN", None


def _raw_timestamp(value: object) -> str | None:
    if isinstance(value, str):
        return value
    if isinstance(value, datetime):
        return value.isoformat()
    return None


def _blocked(kind: str, reason: str, timestamp_raw: str | None = None) -> SSIEventMapping:
    return SSIEventMapping(
        event_type=kind,
        status="BLOCKED",
        reason=reason,
        source="SSI",
        source_event_id=None,
        timestamp_raw=timestamp_raw,
    )
