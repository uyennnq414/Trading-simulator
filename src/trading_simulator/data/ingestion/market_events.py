from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from trading_simulator.core.market.market_state import ConfirmedPriceBand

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
    valid_until: datetime | None = None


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


@dataclass(frozen=True, slots=True)
class SecurityStatusEvent:
    source: str
    symbol: str
    source_event_id: str
    observed_at: datetime
    status: str
    price_band: ConfirmedPriceBand | None = None


@dataclass(frozen=True, slots=True)
class MarketMasterEvent:
    source: str
    symbol: str
    exchange: str
    source_event_id: str
    price_band: ConfirmedPriceBand


MarketEvent = QuoteEvent | TradeEvent | MarketStatusEvent | SecurityStatusEvent | MarketMasterEvent
