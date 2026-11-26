"""Corporate-action feed is wired to SSI but ingestion/posting stays explicitly blocked."""

from collections.abc import Mapping
from typing import Protocol

from trading_simulator.config.settings import ConfigError

CORPORATE_ACTIONS_STATUS = "BLOCKED"
SSI_CORPORATE_ACTIONS_ENDPOINT = "/api/v3/data/corporateActions"


class CorporateActionDataSource(Protocol):
    async def get_corporate_actions(
        self, *, params: Mapping[str, object] | None = None
    ) -> object:
        """Return provider payload without interpreting or persisting it."""


class CorporateActionManager:
    """Manual raw-feed connector; no scheduler, processing, ledger, or balance writes."""

    status = CORPORATE_ACTIONS_STATUS

    def __init__(self, source: CorporateActionDataSource) -> None:
        self._source = source

    async def fetch_raw(self, *, params: Mapping[str, object] | None = None) -> object:
        """Fetch source payload only when explicitly requested; never called at startup."""
        return await self._source.get_corporate_actions(params=params)

    def process(self, _payload: object) -> None:
        """Prevent inferred corporate-action accounting until schema/rules are approved."""
        raise ConfigError(
            "Corporate Actions processing is BLOCKED pending verified SSI payload and terms."
        )
