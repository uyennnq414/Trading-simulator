from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from trading_simulator.models.market import MarketQuote


@dataclass(frozen=True, slots=True)
class QuoteEvent:
    source_event_id: str
    quote: MarketQuote


@dataclass(frozen=True, slots=True)
class TradeEvent:
    source: str
    symbol: str
    source_event_id: str
    observed_at: datetime
    price: Decimal
    quantity: int
    valid: bool = True
    quarantined: bool = False


@dataclass(frozen=True, slots=True)
class IndexEvent:
    source: str
    index_code: str
    source_event_id: str
    observed_at: datetime
    value: Decimal
    trading_date: date | None = None
    price_type: str = "UNKNOWN"
    confirmation_reference: str | None = None


@dataclass(frozen=True, slots=True)
class MarketStatusEvent:
    source: str
    exchange: str
    trading_date: date
    status: str
    source_event_id: str
    observed_at: datetime
    market_phase: str | None = None
    matching_allowed: bool = False


MarketEvent = QuoteEvent | TradeEvent | IndexEvent | MarketStatusEvent
