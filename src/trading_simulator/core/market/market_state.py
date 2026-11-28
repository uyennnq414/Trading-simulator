from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal


@dataclass(frozen=True, slots=True)
class SessionStatus:
    exchange: str
    state: str
    matching_allowed: bool
    observed_at: datetime
    confirmed: bool = True


@dataclass(frozen=True, slots=True)
class TradeState:
    source_event_id: str
    observed_at: datetime
    price: Decimal
    quantity: int


@dataclass(frozen=True, slots=True)
class ConfirmedPriceBand:
    """Verified daily input from the configured source, in integer VND."""

    trading_date: date
    observed_at: datetime
    reference_price: int
    confirmation_reference: str
    floor: int | None = None
    ceiling: int | None = None


class MarketState:
    """O(1) in-memory lookup for the latest session/security status observations."""

    def __init__(self) -> None:
        self._sessions: dict[str, SessionStatus] = {}
        self._security_status: dict[str, str] = {}
        self._trades: dict[str, TradeState] = {}
        self._quote_observed_at: dict[str, datetime] = {}
        self._price_bands: dict[str, ConfirmedPriceBand] = {}

    def update_session(self, status: SessionStatus) -> None:
        key = status.exchange.upper()
        current = self._sessions.get(key)
        if current is None or status.observed_at > current.observed_at:
            self._sessions[key] = status

    def session(self, exchange: str) -> SessionStatus | None:
        return self._sessions.get(exchange.upper())

    def invalidate_live_status(self) -> None:
        """Require new SSI session and security evidence after a connection boundary."""
        self._sessions.clear()
        self._security_status.clear()
        self._price_bands.clear()

    def update_security_status(self, symbol: str, status: str) -> None:
        self._security_status[symbol.upper()] = status

    def security_status(self, symbol: str) -> str | None:
        return self._security_status.get(symbol.upper())

    def update_confirmed_price_band(
        self, symbol: str, band: ConfirmedPriceBand, *, replace_same_time: bool = False,
        allow_partial: bool = False,
    ) -> None:
        """Accept only confirmed data from the source's verified adapter."""
        if band.observed_at.utcoffset() is None or not band.confirmation_reference.strip():
            raise ValueError("Price-band evidence requires a timestamp and confirmation.")
        if type(band.reference_price) is not int or band.reference_price <= 0:
            raise ValueError("Price-band reference must be a positive integer in VND.")
        if not allow_partial and (band.floor is None) != (band.ceiling is None):
            raise ValueError("Confirmed price band requires both floor and ceiling.")
        if (
            (band.floor is not None and (type(band.floor) is not int or not 0 < band.floor <= band.reference_price))
            or (band.ceiling is not None and (type(band.ceiling) is not int or band.ceiling < band.reference_price))
        ):
            raise ValueError("Confirmed price band requires a valid floor and ceiling.")
        key = symbol.upper()
        current = self._price_bands.get(key)
        if (current is None or band.observed_at > current.observed_at
                or replace_same_time and band.observed_at == current.observed_at):
            self._price_bands[key] = band

    def confirmed_price_band(self, symbol: str) -> ConfirmedPriceBand | None:
        return self._price_bands.get(symbol.upper())

    def update_trade(self, symbol: str, trade: TradeState) -> bool:
        """Keep the latest explicit trade event; O(1) average per-symbol update."""
        key = symbol.upper()
        current = self._trades.get(key)
        if current is not None and trade.observed_at <= current.observed_at:
            return False
        self._trades[key] = trade
        return True

    def trade(self, symbol: str) -> TradeState | None:
        """Look up the latest explicit trade without converting quote data."""
        return self._trades.get(symbol.upper())

    def update_quote_observation(self, symbol: str, observed_at: datetime) -> bool:
        """Track quote freshness without promoting the quote to a trade or book."""
        key = symbol.upper()
        current = self._quote_observed_at.get(key)
        if current is not None and observed_at <= current:
            return False
        self._quote_observed_at[key] = observed_at
        return True

    def quote_observed_at(self, symbol: str) -> datetime | None:
        return self._quote_observed_at.get(symbol.upper())
