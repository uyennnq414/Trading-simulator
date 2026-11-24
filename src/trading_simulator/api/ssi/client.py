from collections.abc import AsyncIterator, Mapping
from typing import Protocol

from trading_simulator.api.ssi.authentication import (
    DEFAULT_SSI_BASE_URL,
    SSIAccessTokenAuthentication,
)
from trading_simulator.api.ssi.rest_client import SSIRestClient
from trading_simulator.config.settings import Settings
from trading_simulator.models.market import MarketQuote, Security
from trading_simulator.services.ssi_credential_service import SSICredentials


class SSIDataClient(Protocol):
    async def get_security(self, symbol: str) -> Mapping[str, object]:
        """Fetch a provider-specific security payload."""

    async def stream_quotes(self, symbols: list[str]) -> AsyncIterator[Mapping[str, object]]:
        """Yield provider-specific quote payloads."""


class FakeSSIAdapter:
    """In-memory adapter for deterministic local development and tests."""

    def __init__(
        self,
        securities: list[Security] | None = None,
        quotes: list[MarketQuote] | None = None,
    ) -> None:
        self._securities = {item.symbol.upper(): item for item in securities or []}
        self._quotes = {item.symbol.upper(): item for item in quotes or []}

    async def get_security(self, symbol: str) -> Mapping[str, object]:
        item = self._securities.get(symbol.upper())
        if item is None:
            raise KeyError(f"Unknown fake security: {symbol}")
        return item.model_dump(mode="json")

    async def stream_quotes(self, symbols: list[str]) -> AsyncIterator[Mapping[str, object]]:
        for symbol in symbols:
            item = self._quotes.get(symbol.upper())
            if item is not None:
                yield item.model_dump(mode="json")


FakeSSIClient = FakeSSIAdapter


class RealSSIAdapter:
    """Authenticated SSI transport; callers provide endpoint paths for their approved scope."""

    def __init__(self, settings: Settings, credentials: SSICredentials) -> None:
        base_url = settings.ssi_base_url.strip() or DEFAULT_SSI_BASE_URL
        self._authentication = SSIAccessTokenAuthentication(
            credentials.consumer_id,
            credentials.consumer_secret,
            base_url=base_url,
        )
        self._rest = SSIRestClient(base_url, authentication=self._authentication)

    async def test_connection(self) -> None:
        """Verify consumer credentials by obtaining an access token; never return the token."""
        await self._authentication.get_access_token()

    async def get(
        self, path: str, *, params: Mapping[str, object] | None = None
    ) -> object:
        return await self._rest.get(path, params=params)

    async def aclose(self) -> None:
        await self._rest.aclose()
        await self._authentication.aclose()
