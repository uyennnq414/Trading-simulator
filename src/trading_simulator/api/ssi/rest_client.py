import json
from collections.abc import Mapping
from decimal import Decimal
from typing import Any
from urllib.parse import urljoin

import httpx

from trading_simulator.api.ssi.authentication import AuthenticationProvider, NoAuthentication
from trading_simulator.api.ssi.exceptions import SSIConfigurationError, SSIRequestError


class SSIRestClient:
    """Reusable REST transport with sanitized errors and observed rate-limit headers."""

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
        self._rate_limit_headers: dict[str, str] = {}

    @property
    def rate_limit_headers(self) -> Mapping[str, str]:
        return dict(self._rate_limit_headers)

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
            self._rate_limit_headers = {
                key: value
                for key, value in response.headers.items()
                if "rate" in key.casefold() or key.casefold() == "retry-after"
            }
            if response.status_code == 204:
                return {"code": 204, "data": []}
            response.raise_for_status()
            return json.loads(
                response.content,
                parse_float=Decimal,
                parse_int=int,
                parse_constant=_reject_json_constant,
            )
        except httpx.HTTPStatusError as exc:
            raise SSIRequestError(
                f"SSI REST request failed ({method} {path}, HTTP {exc.response.status_code})."
            ) from exc
        except (httpx.RequestError, ValueError) as exc:
            raise SSIRequestError(f"SSI REST request failed ({method} {path}).") from exc

    async def aclose(self) -> None:
        await self._client.aclose()


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON numeric constant: {value}")
