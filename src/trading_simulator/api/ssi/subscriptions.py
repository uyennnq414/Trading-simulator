from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class MarketDataSubscription:
    topic: str
    symbols: tuple[str, ...]

    def __post_init__(self) -> None:
        if not self.topic.strip():
            raise ValueError("Subscription topic must not be empty")
        if not self.symbols or any(not symbol.strip() for symbol in self.symbols):
            raise ValueError("Subscription must contain non-empty symbols")

    def to_payload(self) -> dict[str, object]:
        return {"topic": self.topic, "symbols": list(self.symbols)}
