from trading_simulator.config.settings import ConfigError, get_settings


class AuctionEngine:
    """Auction matching remains unavailable until official rules are verified."""

    def calculate(self, *_: object, **__: object) -> None:
        if get_settings().auction_enabled:
            raise ConfigError(
                "AUCTION_ENABLED cannot enable matching before official rules are verified."
            )
        raise ConfigError(
            "Auction matching is disabled pending verified selection, allocation, and sequence rules."
        )
