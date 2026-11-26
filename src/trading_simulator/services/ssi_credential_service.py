from dataclasses import dataclass
from typing import ClassVar

from trading_simulator.config.settings import ConfigError, Settings


@dataclass(frozen=True, slots=True, repr=False)
class SSICredentials:
    api_key: str
    api_secret: str
    private_key: str | None = None

    def __repr__(self) -> str:
        return "<SSICredentials redacted>"


@dataclass(frozen=True, slots=True)
class CredentialFieldStatus:
    configured: bool


class SSICredentialService:
    """Resolve SSI credentials only from process settings loaded from .env."""

    _ENV_FIELDS: ClassVar[dict[str, str]] = {
        "api_key": "ssi_api_key",
        "api_secret": "ssi_api_secret",
        "private_key": "ssi_private_key",
    }

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def resolve(self) -> SSICredentials:
        api_key = self._settings.ssi_api_key.get_secret_value().strip()
        api_secret = self._settings.ssi_api_secret.get_secret_value().strip()
        private_key = self._settings.ssi_private_key.get_secret_value()
        if not api_key or not api_secret:
            raise ConfigError(
                "SSI_API_KEY and SSI_API_SECRET must be configured in .env "
                "when MARKET_DATA_SOURCE=SSI."
            )
        return SSICredentials(
            api_key=api_key,
            api_secret=api_secret,
            private_key=private_key if private_key.strip() else None,
        )

    def describe(self) -> dict[str, CredentialFieldStatus]:
        return {
            field: CredentialFieldStatus(
                configured=bool(
                    getattr(self._settings, setting_name).get_secret_value().strip()
                )
            )
            for field, setting_name in self._ENV_FIELDS.items()
        }
