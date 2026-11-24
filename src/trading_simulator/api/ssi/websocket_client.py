import json
from collections.abc import AsyncIterator, Mapping

from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from trading_simulator.api.ssi.exceptions import SSIConfigurationError, SSIRequestError


class SSIWebSocketClient:
    """WebSocket transport that yields decoded JSON messages without schema assumptions."""

    def __init__(self, url: str, timeout_seconds: float = 10.0) -> None:
        if not url.strip():
            raise SSIConfigurationError("SSI_WS_URL is required for WebSocket access")
        self._url = url
        self._timeout_seconds = timeout_seconds

    async def receive(self, subscribe_message: Mapping[str, object]) -> AsyncIterator[object]:
        try:
            async with connect(self._url, open_timeout=self._timeout_seconds) as websocket:
                await websocket.send(json.dumps(dict(subscribe_message)))
                async for message in websocket:
                    try:
                        yield json.loads(message)
                    except (json.JSONDecodeError, TypeError) as exc:
                        raise SSIRequestError("SSI WebSocket returned a non-JSON message") from exc
        except WebSocketException as exc:
            raise SSIRequestError("SSI WebSocket connection failed") from exc
