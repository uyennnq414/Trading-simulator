from trading_simulator.models.market import MarketQuote


class MarketDataValidator:
    """Validate normalized market quote invariants before persistence."""

    def validate_quote(self, quote: MarketQuote) -> MarketQuote:
        """Validate one normalized record in O(1) time."""
        if not quote.symbol or quote.symbol != quote.symbol.upper():
            raise ValueError("Symbol must be normalized and nonempty.")
        if quote.observed_at.tzinfo is None:
            raise ValueError("Quote timestamp must be timezone-aware.")
        if quote.source not in {"SSI", "FAKE"}:
            raise ValueError("Quote source must be SSI or FAKE.")
        return quote
