import asyncio
import base64
import binascii
import json
import time
from collections.abc import Mapping
from typing import Protocol
from urllib.parse import urljoin

import httpx

from trading_simulator.api.ssi.exceptions import SSIAuthenticationError
from trading_simulator.config.settings import ConfigError

DEFAULT_SSI_BASE_URL = "https://fc-data.ssi.com.vn"
SSI_ACCESS_TOKEN_PATH = "/api/v2/Market/AccessToken"
SSI_REFRESH_TOKEN_PATH = "/api/v3/auth/refresh"
TOKEN_LIFETIME_SECONDS = 8 * 60 * 60


class AuthenticationProvider(Protocol):
    async def headers(self) -> Mapping[str, str]:
        """Return headers using the authentication method approved for the SSI account."""


class NoAuthentication:
    async def headers(self) -> Mapping[str, str]:
        return {}


class StaticBearerAuthentication:
    """Bearer-header adapter for deployments that have confirmed token provisioning."""

    def __init__(self, token: str) -> None:
        if not token.strip():
            raise ValueError("Bearer token must not be empty")
        self._token = token

    async def headers(self) -> Mapping[str, str]:
        return {"Authorization": f"Bearer {self._token}"}


class SSIAccessTokenAuthentication:
    """Fetch and cache SSI Market Data access tokens without exposing them to callers."""

    def __init__(
        self,
        consumer_id: str,
        consumer_secret: str,
        base_url: str = "",
        timeout_seconds: float = 10.0,
    ) -> None:
        if not consumer_id.strip() or not consumer_secret.strip():
            raise SSIAuthenticationError("SSI consumer ID and secret are required.")
        api_base = base_url.strip().rstrip("/") or DEFAULT_SSI_BASE_URL
        self._token_url = urljoin(api_base + "/", SSI_ACCESS_TOKEN_PATH.lstrip("/"))
        self._refresh_url = urljoin(api_base + "/", SSI_REFRESH_TOKEN_PATH.lstrip("/"))
        self._consumer_id = consumer_id
        self._consumer_secret = consumer_secret
        self._client = httpx.AsyncClient(timeout=timeout_seconds)
        self._lock = asyncio.Lock()
        self._access_token: str | None = None
        self._token_received_at: float | None = None

    async def headers(self) -> Mapping[str, str]:
        token = await self.get_access_token()
        return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    async def get_access_token(self) -> str:
        if self._access_token and not self.is_token_expired():
            return self._access_token
        async with self._lock:
            if self._access_token and not self.is_token_expired():
                return self._access_token
            if self._access_token:
                return await self._refresh_token_unlocked()
            else:
                self._access_token = await self._request_access_token()
            self._token_received_at = time.time()
            return self._access_token

    def is_token_expired(self) -> bool:
        """Check JWT exp first, then fall back to token-received time plus eight hours."""
        if not self._access_token:
            return True
        expiration = self._jwt_expiration(self._access_token)
        if expiration is not None:
            return time.time() >= expiration
        if self._token_received_at is None:
            return True
        return time.time() >= self._token_received_at + TOKEN_LIFETIME_SECONDS

    async def refresh_token(self) -> str:
        async with self._lock:
            return await self._refresh_token_unlocked()

    async def _refresh_token_unlocked(self) -> str:
        if not self._access_token:
            raise ConfigError("Cannot refresh SSI token before an access token has been issued.")
        current_token = self._access_token
        try:
            refreshed = await self._request_refresh_token(current_token)
        except SSIAuthenticationError as exc:
            if exc.status_code not in {401, 403}:
                raise
            try:
                refreshed = await self._request_refresh_token(current_token)
            except SSIAuthenticationError as retry_error:
                raise ConfigError(
                    "SSI token refresh failed after one retry. Check credentials and confirm "
                    "the SSI refresh contract."
                ) from retry_error
        self._access_token = refreshed
        self._token_received_at = time.time()
        return refreshed

    async def _request_access_token(self) -> str:
        return await self._request_token(
            self._token_url,
            body={
                "consumerID": self._consumer_id,
                "consumerSecret": self._consumer_secret,
            },
            headers={},
        )

    async def _request_refresh_token(self, current_token: str) -> str:
        # TODO(SSI): xác nhận payload/response chính thức trước production
        return await self._request_token(
            self._refresh_url,
            body={},
            headers={"Authorization": f"Bearer {current_token}"},
        )

    async def _request_token(
        self, url: str, *, body: Mapping[str, str], headers: Mapping[str, str]
    ) -> str:
        try:
            response = await self._client.post(
                url,
                json=dict(body),
                headers={"Content-Type": "application/json", **headers},
            )
            response.raise_for_status()
            payload = response.json()
        except httpx.HTTPStatusError as exc:
            raise SSIAuthenticationError(
                f"SSI token request failed with HTTP {exc.response.status_code}.",
                status_code=exc.response.status_code,
            ) from exc
        except (httpx.RequestError, ValueError) as exc:
            raise SSIAuthenticationError("SSI token endpoint could not be reached or decoded.") from exc

        token = self._find_token(payload)
        if token is None:
            raise SSIAuthenticationError("SSI token response did not contain an access token.")
        return token

    @staticmethod
    def _jwt_expiration(token: str) -> float | None:
        parts = token.split(".")
        if len(parts) != 3:
            return None
        payload_part = parts[1]
        padding = "=" * (-len(payload_part) % 4)
        try:
            payload = json.loads(base64.urlsafe_b64decode(payload_part + padding))
        except (ValueError, binascii.Error, UnicodeDecodeError):
            return None
        if not isinstance(payload, dict):
            return None
        expiration = payload.get("exp")
        if isinstance(expiration, bool) or not isinstance(expiration, (int, float)):
            return None
        return float(expiration)

    @classmethod
    def _find_token(cls, payload: object) -> str | None:
        if not isinstance(payload, dict):
            return None
        for key, value in payload.items():
            if (
                str(key).casefold() in {"accesstoken", "access_token"}
                and isinstance(value, str)
                and value.strip()
            ):
                return value.strip()
        for key, value in payload.items():
            if str(key).casefold() in {"data", "result"}:
                nested = cls._find_token(value)
                if nested is not None:
                    return nested
        return None

    async def aclose(self) -> None:
        await self._client.aclose()
