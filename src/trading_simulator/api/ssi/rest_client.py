from collections.abc import Mapping
from typing import Any
from urllib.parse import urljoin

import httpx

from trading_simulator.api.ssi.authentication import AuthenticationProvider, NoAuthentication
from trading_simulator.api.ssi.exceptions import SSIConfigurationError, SSIRequestError


class SSIRestClient:
    """Thin HTTP transport; endpoint paths and payload schemas remain caller-owned."""

    def __init__(
        self,
        base_url: str,
        authentication: AuthenticationProvider | None = None,
        timeout_seconds: float = 10.0,
    ) -> None:
        if not base_url.strip():
            raise SSIConfigurationError("SSI_BASE_URL is required for REST access")
        self._base_url = base_url.rstrip("/") + "/"
        self._authentication = authentication or NoAuthentication()
        self._client = httpx.AsyncClient(timeout=timeout_seconds)

    async def get(self, path: str, *, params: Mapping[str, object] | None = None) -> Any:
        return await self._request("GET", path, params=params)

    async def _request(self, method: str, path: str, **kwargs: object) -> Any:
        headers = await self._authentication.headers()
        try:
            response = await self._client.request(
                method,
                urljoin(self._base_url, path.lstrip("/")),
                headers=dict(headers),
                **kwargs,
            )
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise SSIRequestError(f"SSI REST request failed ({method} {path})") from exc

    async def aclose(self) -> None:
        await self._client.aclose()
