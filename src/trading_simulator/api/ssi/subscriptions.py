from dataclasses import dataclass
import re

from trading_simulator.api.ssi.exceptions import SSIConfigurationError

_TOPIC = re.compile(
    r"^(trade\.[A-Z0-9._-]+@tick|quote\.[A-Z0-9._-]+@tick|market\.[A-Z0-9._-]+|"
    r"market\.flag|trade\.index\.[A-Z0-9._-]+|indexsummary\.[A-Z0-9._-]+)$"
)


@dataclass(frozen=True, slots=True)
class MarketDataSubscription:
    """Validated subscription intent; wire frame remains blocked pending handshake contract."""

    action: str
    topics: tuple[str, ...]
    channel: str = "DATA"

    def __post_init__(self) -> None:
        if self.action not in {"SUBSCRIBE", "UNSUBSCRIBE"}:
            raise ValueError("action must be SUBSCRIBE or UNSUBSCRIBE")
        if self.channel != "DATA":
            raise ValueError("only DATA channel is supported")
        if not self.topics or any(not _TOPIC.fullmatch(topic) for topic in self.topics):
            raise ValueError("provide only explicit SSI DATA topic names")
        if len(set(self.topics)) != len(self.topics):
            raise ValueError("topic list must not contain duplicates")

    def to_payload(self) -> dict[str, object]:
        raise SSIConfigurationError("SSI_WEBSOCKET_HANDSHAKE_UNCONFIRMED")
