from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal

from trading_simulator.config.constants import MarketDataSource
from trading_simulator.models.market import MarketQuote


@dataclass(frozen=True, slots=True)
class MarketTrade:
    price: int
    quantity: int
    source: str


@dataclass(frozen=True, slots=True)
class MarketBreadth:
    advancing: int
    declining: int
    unchanged: int
    breadth: Decimal | None
    advance_ratio: Decimal | None
    decline_ratio: Decimal | None


class MarketWatch:
    """Source-bound in-memory quote view, separate from simulated executions."""

    def __init__(self, source: MarketDataSource | str = MarketDataSource.FAKE) -> None:
        try:
            self.source = MarketDataSource(source.upper())
        except ValueError as exc:
            raise ValueError(f"Unsupported market data source: {source!r}.") from exc
        self._quotes: dict[str, MarketQuote] = {}
        self._reconciliation_symbols: set[str] = set()

    def update_quote(self, quote: MarketQuote) -> None:
        if quote.source.upper() != self.source.value:
            raise ValueError(
                f"Market Watch source is {self.source.value}; received {quote.source}."
            )
        symbol = quote.symbol.upper()
        current = self._quotes.get(symbol)
        if symbol in self._reconciliation_symbols:
            return
        if current is None or quote.observed_at > current.observed_at:
            self._quotes[symbol] = quote.model_copy(update={"symbol": symbol})
        elif quote.observed_at == current.observed_at and quote != current:
            self._reconciliation_symbols.add(symbol)

    def needs_reconciliation(self, symbol: str) -> bool:
        return symbol.upper() in self._reconciliation_symbols

    def mark_reconciliation(self, symbol: str) -> None:
        """Quarantine a symbol after conflicting same-time quote observations: O(1)."""
        self._reconciliation_symbols.add(symbol.upper())

    def get_quote(self, symbol: str) -> MarketQuote | None:
        """Symbol lookup: O(1) average using the normalized-symbol dictionary."""
        return self._quotes.get(symbol.upper())

    def lookup_many(self, symbols: Iterable[str]) -> list[MarketQuote]:
        """Batch in-memory lookup: O(k), where k is the number of requested symbols."""
        return [quote for symbol in symbols if (quote := self.get_quote(symbol)) is not None]

    @staticmethod
    def vwap(trades: Iterable[MarketTrade], *, source: str) -> Decimal | None:
        """VWAP over provider trades: O(n) time and O(1) auxiliary space."""
        value = 0
        volume = 0
        for trade in trades:
            if trade.source.upper() != source.upper():
                continue
            if trade.price <= 0 or trade.quantity <= 0:
                continue
            value += trade.price * trade.quantity
            volume += trade.quantity
        return Decimal(value) / Decimal(volume) if volume else None

    @staticmethod
    def relative_volume(current_volume: int, prior_session_volumes: Sequence[int]) -> Decimal | None:
        """Compare current volume with the supplied prior-session average: O(n) time."""
        if current_volume < 0 or any(volume < 0 for volume in prior_session_volumes):
            raise ValueError("Volume values must be non-negative integers.")
        if not prior_session_volumes:
            return None
        total_prior_volume = sum(prior_session_volumes)
        if total_prior_volume == 0:
            return None
        return (
            Decimal(current_volume)
            * Decimal(len(prior_session_volumes))
            / Decimal(total_prior_volume)
        )

    @staticmethod
    def breadth(quotes: Iterable[MarketQuote]) -> MarketBreadth:
        """Market breadth from quotes with valid last/reference prices: O(n) time."""
        advancing = declining = unchanged = 0
        for quote in quotes:
            if quote.source.upper() not in {"SSI", "FAKE"}:
                continue
            if quote.last_price is None or quote.reference_price is None:
                continue
            if quote.last_price > quote.reference_price:
                advancing += 1
            elif quote.last_price < quote.reference_price:
                declining += 1
            else:
                unchanged += 1
        total = advancing + declining + unchanged
        if total == 0:
            return MarketBreadth(0, 0, 0, None, None, None)
        denominator = Decimal(total)
        return MarketBreadth(
            advancing=advancing,
            declining=declining,
            unchanged=unchanged,
            breadth=Decimal(advancing - declining) / denominator,
            advance_ratio=Decimal(advancing) * 100 / denominator,
            decline_ratio=Decimal(declining) * 100 / denominator,
        )
