import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Protocol

import httpx

from trading_simulator.api.ssi.exceptions import SSIAuthenticationError

SSI_BASE_URL = "https://api.ssi.com.vn"
SSI_ACCESS_TOKEN_PATH = "/api/v3/auth/token"
SSI_REFRESH_TOKEN_PATH = "/api/v3/auth/refresh"


class AuthenticationProvider(Protocol):
    async def headers(self) -> Mapping[str, str]:
        """Return the authorization headers for a provider request."""


class NoAuthentication:
    async def headers(self) -> Mapping[str, str]:
        return {}


class StaticBearerAuthentication:
    """Bearer-header adapter for deployments with externally provisioned tokens."""

    def __init__(self, token: str) -> None:
        if not token.strip():
            raise ValueError("Bearer token must not be empty")
        self._token = token

    async def headers(self) -> Mapping[str, str]:
        return {"Authorization": f"Bearer {self._token}"}


@dataclass(frozen=True, slots=True, repr=False)
class _TokenSet:
    access_token: str = field(repr=False)
    expires_at: datetime
    refresh_token: str = field(repr=False)
    refresh_expires_at: datetime
    token_type: str


class SSIAccessTokenAuthentication:
    """V3 token lifecycle using SSI-provided expiry timestamps; no duration fallback."""

    def __init__(
        self,
        api_key: str,
        api_secret: str,
        base_url: str = SSI_BASE_URL,
        timeout_seconds: float = 10.0,
    ) -> None:
        if not api_key.strip() or not api_secret.strip():
            raise SSIAuthenticationError("SSI API key and secret are required.")
        if not base_url.strip():
            raise SSIAuthenticationError("SSI_BASE_URL is required.")
        self._token_url = base_url.rstrip("/") + SSI_ACCESS_TOKEN_PATH
        self._refresh_url = base_url.rstrip("/") + SSI_REFRESH_TOKEN_PATH
        self._api_key = api_key
        self._api_secret = api_secret
        self._client = httpx.AsyncClient(timeout=timeout_seconds)
        self._lock = asyncio.Lock()
        self._tokens: _TokenSet | None = None

    async def headers(self) -> Mapping[str, str]:
        token = await self.get_access_token()
        return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    async def get_access_token(self) -> str:
        tokens = self._tokens
        if tokens is not None and datetime.now(UTC) < tokens.expires_at:
            return tokens.access_token
        async with self._lock:
            tokens = self._tokens
            now = datetime.now(UTC)
            if tokens is not None and now < tokens.expires_at:
                return tokens.access_token
            if tokens is not None and now < tokens.refresh_expires_at:
                self._tokens = await self._request_token(
                    self._refresh_url, {"refreshToken": tokens.refresh_token}
                )
            else:
                self._tokens = await self._request_token(
                    self._token_url,
                    {"apiKey": self._api_key, "apiSecret": self._api_secret},
                )
            return self._tokens.access_token

    async def refresh_token(self) -> str:
        async with self._lock:
            tokens = self._tokens
            if tokens is None or datetime.now(UTC) >= tokens.refresh_expires_at:
                raise SSIAuthenticationError("SSI refresh token is unavailable or expired.")
            self._tokens = await self._request_token(
                self._refresh_url, {"refreshToken": tokens.refresh_token}
            )
            return self._tokens.access_token

    async def _request_token(self, url: str, payload: Mapping[str, str]) -> _TokenSet:
        try:
            response = await self._client.post(
                url,
                json=dict(payload),
                headers={"Accept": "application/json", "Content-Type": "application/json"},
            )
            response.raise_for_status()
            body = response.json()
        except httpx.HTTPStatusError as exc:
            raise SSIAuthenticationError(
                f"SSI V3 token request failed with HTTP {exc.response.status_code}.",
                status_code=exc.response.status_code,
            ) from exc
        except (httpx.RequestError, ValueError) as exc:
            raise SSIAuthenticationError("SSI V3 token endpoint could not be reached or decoded.") from exc

        data = _token_payload(body)
        try:
            token_type = str(data["tokenType"]).strip()
            if token_type.casefold() != "bearer":
                raise ValueError
            return _TokenSet(
                access_token=_required_string(data, "accessToken"),
                expires_at=_parse_expiry(data["expiresAt"]),
                refresh_token=_required_string(data, "refreshToken"),
                refresh_expires_at=_parse_expiry(data["refreshExpiresAt"]),
                token_type=token_type,
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise SSIAuthenticationError(
                "SSI V3 token response is missing valid token or expiry fields."
            ) from exc

    async def aclose(self) -> None:
        self._tokens = None
        await self._client.aclose()


def _token_payload(value: object) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise SSIAuthenticationError("SSI V3 token response must be an object.")
    if not all(
        key in value
        for key in ("accessToken", "expiresAt", "refreshToken", "refreshExpiresAt", "tokenType")
    ):
        raise SSIAuthenticationError("SSI V3 token response is missing valid token fields.")
    return value


def _required_string(value: Mapping[str, object], key: str) -> str:
    result = value.get(key)
    if not isinstance(result, str) or not result.strip():
        raise ValueError(key)
    return result.strip()


def _parse_expiry(value: object) -> datetime:
    if isinstance(value, datetime):
        result = value
    elif isinstance(value, str):
        result = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    else:
        raise ValueError("expiry")
    if result.tzinfo is None or result.utcoffset() is None:
        raise ValueError("expiry timestamp must include timezone")
    return result.astimezone(UTC)
