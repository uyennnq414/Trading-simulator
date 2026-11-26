from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Protocol
from urllib.parse import urlsplit

from trading_simulator.api.ssi.exceptions import (
    SSIAuthenticationError,
    SSIConfigurationError,
    SSIRequestError,
)
from trading_simulator.api.ssi.rest_client import SSIRestClient
from trading_simulator.config.settings import Settings
from trading_simulator.models.market import MarketQuote, Security

SSI_WS_URL = "wss://stream.ssi.com.vn/ws/v3"
_DATA_PREFIX = "/api/v3/data/"
_BOARDS = {"HOSE", "HNX", "UPCOM"}
_TIMEFRAMES = {"1m", "3m", "5m", "15m", "30m", "1h", "1d"}
_INDEX_CODES = {
    "VN-INDEX": "VNINDEX",
    "VNINDEX": "VNINDEX",
    "VN30": "VN30",
    "HNX-INDEX": "HNXINDEX",
    "HNXINDEX": "HNXINDEX",
    "UPCOM-INDEX": "UPCOMINDEX",
    "UPCOMINDEX": "UPCOMINDEX",
}


class SSIDataClient(Protocol):
    async def get_security(self, symbol: str) -> Mapping[str, object]: ...

    async def stream_quotes(self, symbols: list[str]) -> AsyncIterator[Mapping[str, object]]: ...

    async def get_corporate_actions(
        self, *, params: Mapping[str, object] | None = None
    ) -> object: ...


class SSIAuthenticationRuntime(Protocol):
    async def headers(self) -> Mapping[str, str]: ...

    async def get_access_token(self) -> str: ...

    async def aclose(self) -> None: ...


class FakeSSIAdapter:
    """In-memory adapter for deterministic local development; never contacts SSI."""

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

    async def get_corporate_actions(
        self, *, params: Mapping[str, object] | None = None
    ) -> object:
        return []


FakeSSIClient = FakeSSIAdapter


@dataclass(frozen=True, slots=True)
class SSIConnectionStatus:
    rest_status: str
    rest_updated_at: datetime | None
    rest_reason: str | None
    websocket_status: str = "BLOCKED"
    websocket_reason: str = "SSI_WEBSOCKET_HANDSHAKE_UNCONFIRMED"


class RealSSIAdapter:
    """SSI FastConnect V3 read-only market-data adapter."""

    def __init__(
        self,
        settings: Settings,
        *,
        authentication: SSIAuthenticationRuntime,
    ) -> None:
        if authentication is None:
            raise SSIConfigurationError("SSI_SHARED_SDK_AUTH_REQUIRED")
        self._authentication = authentication
        self._rest = SSIRestClient(settings.ssi_base_url, authentication=self._authentication)
        self._rest_status = "NOT_CONNECTED"
        self._rest_updated_at: datetime | None = None
        self._rest_reason: str | None = "REST_NOT_YET_REQUESTED"

    @property
    def connection_status(self) -> SSIConnectionStatus:
        return SSIConnectionStatus(
            rest_status=self._rest_status,
            rest_updated_at=self._rest_updated_at,
            rest_reason=self._rest_reason,
        )

    @property
    def rate_limit_headers(self) -> Mapping[str, str]:
        return self._rest.rate_limit_headers

    async def test_connection(self) -> None:
        """Verify V3 token issuance; never return or log a token."""
        try:
            await self._authentication.get_access_token()
        except SSIAuthenticationError:
            self._record_rest_failure("SSI_TOKEN_REQUEST_FAILED")
            raise
        self._record_rest_success("AUTHENTICATED")

    async def get(
        self, path: str, *, params: Mapping[str, object] | None = None
    ) -> object:
        normalized_path = _validate_read_path(path)
        return await self._request(normalized_path, params or {})

    async def securities_by_board(
        self, *, symbol: str | None = None, board: str | None = None, index: str | None = None
    ) -> object:
        selector = _single_selector(symbol=symbol, board=board, index=index)
        return await self._request("securitiesByBoard", {selector[0]: selector[1]})

    async def index_list(self, *, board: str | None = None) -> object:
        params: dict[str, object] = {}
        if board is not None:
            params["board"] = _board(board)
        return await self._request("indexList", params)

    async def securities_summary(
        self,
        *,
        symbol: str | None = None,
        index: str | None = None,
        start: date,
        end: date,
        page_index: int,
        page_size: int,
    ) -> object:
        selector = _single_selector(symbol=symbol, index=index)
        if end < start:
            raise ValueError("to must be on or after from")
        params: dict[str, object] = {
            selector[0]: selector[1],
            "from": start.strftime("%Y/%m/%d"),
            "to": end.strftime("%Y/%m/%d"),
            "pageIndex": _page_value(page_index, "page_index"),
            "pageSize": _page_value(page_size, "page_size"),
        }
        return await self._request("securitiesSummary", params)

    async def index_summary(
        self,
        *,
        board: str | None = None,
        index: str | None = None,
        trading_date: date,
    ) -> object:
        selector = _single_selector(board=board, index=index)
        params = {selector[0]: selector[1], "tradingDate": trading_date.strftime("%Y/%m/%d")}
        return await self._request("indexSummary", params)

    async def ohlc(
        self,
        symbol: str,
        *,
        start: date,
        end: date,
        time_frame: str,
        page_index: int,
        page_size: int,
    ) -> object:
        normalized_symbol = _symbol(symbol)
        frame = time_frame.strip().lower()
        if frame not in _TIMEFRAMES:
            raise ValueError("Unsupported SSI OHLC timeFrame")
        if end < start:
            raise ValueError("to must be on or after from")
        params = {
            "symbol": normalized_symbol,
            "from": start.strftime("%Y/%m/%d") + " 00:00:00",
            "to": end.strftime("%Y/%m/%d") + " 23:59:59",
            "timeFrame": frame,
            "pageIndex": _page_value(page_index, "page_index"),
            "pageSize": _page_value(page_size, "page_size"),
        }
        return await self._request("ohlc", params)

    async def get_corporate_actions(
        self, *, params: Mapping[str, object] | None = None
    ) -> object:
        """Keep the existing corporate-action read path explicit and dormant by default."""
        return await self.get("/api/v3/data/corporateActions", params=params)

    async def stream_raw_market_data(
        self, subscribe_message: Mapping[str, object]
    ) -> AsyncIterator[object]:
        """Fail closed until SSI WebSocket authentication/handshake is confirmed."""
        raise SSIConfigurationError("SSI_WEBSOCKET_HANDSHAKE_UNCONFIRMED")
        yield subscribe_message

    async def _request(self, endpoint: str, params: Mapping[str, object]) -> object:
        try:
            response = await self._rest.get(_DATA_PREFIX + endpoint, params=params)
        except SSIAuthenticationError:
            self._record_rest_failure("SSI_AUTHENTICATION_FAILED")
            raise
        except SSIRequestError:
            self._record_rest_failure("SSI_REST_REQUEST_FAILED")
            raise
        self._record_rest_success()
        return response

    def _record_rest_success(self, status: str = "CONNECTED") -> None:
        self._rest_status = status
        self._rest_updated_at = datetime.now(UTC)
        self._rest_reason = None

    def _record_rest_failure(self, reason: str) -> None:
        self._rest_status = "UNAVAILABLE"
        self._rest_updated_at = datetime.now(UTC)
        self._rest_reason = reason

    async def aclose(self) -> None:
        await self._rest.aclose()
        await self._authentication.aclose()


def resolve_ssi_index_code(value: str) -> str:
    normalized = value.strip().upper()
    try:
        return _INDEX_CODES[normalized]
    except KeyError as exc:
        raise ValueError("Unsupported SSI index code") from exc


def _single_selector(**selectors: str | None) -> tuple[str, str]:
    supplied = [(key, value) for key, value in selectors.items() if value is not None]
    if len(supplied) != 1:
        raise ValueError("Exactly one SSI selector must be provided")
    key, value = supplied[0]
    normalized = value.strip()
    if not normalized:
        raise ValueError(f"{key} must not be empty")
    if key == "board":
        normalized = _board(normalized)
    elif key == "index":
        normalized = resolve_ssi_index_code(normalized)
    else:
        normalized = _symbol(normalized)
    return key, normalized


def _board(value: str) -> str:
    normalized = value.strip().upper()
    if normalized not in _BOARDS:
        raise ValueError("board must be HOSE, HNX, or UPCOM")
    return normalized


def _symbol(value: str) -> str:
    normalized = value.strip().upper()
    if not normalized or len(normalized) > 16:
        raise ValueError("Invalid symbol")
    return normalized


def _page_value(value: int, name: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"{name} must be an integer")
    # SSI V3 REST pagination is one-based for both pageIndex and pageSize.
    minimum = 1
    if value < minimum:
        raise ValueError(f"{name} must be at least {minimum}")
    return value


def _validate_read_path(path: str) -> str:
    parsed = urlsplit(path)
    normalized = "/" + parsed.path.lstrip("/")
    if (
        parsed.scheme
        or parsed.netloc
        or parsed.query
        or parsed.fragment
        or "%" in parsed.path
        or "\\" in parsed.path
        or any(part in {".", ".."} for part in normalized.split("/"))
        or not normalized.casefold().startswith(_DATA_PREFIX.casefold())
    ):
        raise SSIConfigurationError("SSI adapter permits read-only V3 data endpoints only.")
    return normalized
