from dataclasses import dataclass
from typing import ClassVar

from cryptography.fernet import Fernet, InvalidToken
from pydantic import SecretStr
from sqlalchemy.orm import Session

from trading_simulator.config.settings import ConfigError, Settings
from trading_simulator.data.database.models import SSICredential
from trading_simulator.data.repositories.ssi_credential_repository import SSICredentialRepository


@dataclass(frozen=True, slots=True, repr=False)
class SSICredentials:
    consumer_id: str
    consumer_secret: str
    private_key_path: str

    def __repr__(self) -> str:
        return "<SSICredentials redacted>"


@dataclass(frozen=True, slots=True)
class CredentialFieldStatus:
    configured: bool
    source: str | None
    masked_value: str | None


class SSICredentialService:
    _ENV_FIELDS: ClassVar[dict[str, str]] = {
        "consumer_id": "ssi_consumer_id",
        "consumer_secret": "ssi_consumer_secret",
        "private_key_path": "ssi_private_key_path",
    }
    _CIPHERTEXT_FIELDS: ClassVar[dict[str, str]] = {
        "consumer_id": "consumer_id_ciphertext",
        "consumer_secret": "consumer_secret_ciphertext",
        "private_key_path": "private_key_path_ciphertext",
    }
    _ENV_NAMES: ClassVar[dict[str, str]] = {
        "consumer_id": "SSI_CONSUMER_ID",
        "consumer_secret": "SSI_CONSUMER_SECRET",
        "private_key_path": "SSI_PRIVATE_KEY_PATH",
    }

    def __init__(self, session: Session, settings: Settings) -> None:
        self._repository = SSICredentialRepository(session)
        self._settings = settings

    def resolve(self) -> SSICredentials:
        environment = self._environment_values()
        missing = [field for field, value in environment.items() if not value]
        database_values = self._decrypt_record(self._repository.get(), missing)
        resolved = {field: environment[field] or database_values.get(field) for field in environment}
        unresolved = [field for field, value in resolved.items() if not value]
        if unresolved:
            names = ", ".join(self._ENV_NAMES[field] for field in unresolved)
            raise ConfigError(
                f"SSI credentials are incomplete: {names}. Set them in .env or save them "
                "on /settings; use MARKET_DATA_SOURCE=FAKE for offline operation."
            )
        return SSICredentials(
            consumer_id=resolved["consumer_id"] or "",
            consumer_secret=resolved["consumer_secret"] or "",
            private_key_path=resolved["private_key_path"] or "",
        )

    def describe(self) -> dict[str, CredentialFieldStatus]:
        environment = self._environment_values()
        missing = [field for field, value in environment.items() if not value]
        database_values = self._decrypt_record(self._repository.get(), missing)
        result: dict[str, CredentialFieldStatus] = {}
        for field in self._ENV_FIELDS:
            if environment[field]:
                result[field] = CredentialFieldStatus(
                    configured=True,
                    source="environment",
                    masked_value=self._mask(environment[field] or ""),
                )
            elif database_values.get(field):
                result[field] = CredentialFieldStatus(
                    configured=True,
                    source="database",
                    masked_value=self._mask(database_values[field] or ""),
                )
            else:
                result[field] = CredentialFieldStatus(
                    configured=False,
                    source=None,
                    masked_value=None,
                )
        return result

    def save_from_ui(self, submitted: dict[str, str]) -> dict[str, CredentialFieldStatus]:
        environment = self._environment_values()
        for field, env_value in environment.items():
            if env_value and submitted.get(field, "").strip():
                raise ConfigError(
                    f"{self._ENV_NAMES[field]} is set in .env and cannot be changed in the UI."
                )

        record = self._repository.get()
        fields_needing_existing_values = [
            field
            for field in self._ENV_FIELDS
            if not environment[field] and not submitted.get(field, "").strip()
        ]
        existing = self._decrypt_record(record, fields_needing_existing_values)
        database_values: dict[str, str | None] = {}
        for field in self._ENV_FIELDS:
            if environment[field]:
                database_values[field] = None
            else:
                database_values[field] = (
                    submitted.get(field, "").strip() or existing.get(field)
                )

        missing = [field for field, value in database_values.items() if not environment[field] and not value]
        if missing:
            names = ", ".join(self._ENV_NAMES[field] for field in missing)
            raise ConfigError(f"Enter or configure these SSI fields first: {names}.")

        encryptable = {
            field: value
            for field, value in database_values.items()
            if value is not None
        }
        cipher = self._cipher() if encryptable else None
        ciphertexts = {
            self._CIPHERTEXT_FIELDS[field]: cipher.encrypt(value.encode("utf-8"))
            for field, value in encryptable.items()
            if cipher is not None
        }
        self._repository.save(
            consumer_id_ciphertext=ciphertexts.get("consumer_id_ciphertext"),
            consumer_secret_ciphertext=ciphertexts.get("consumer_secret_ciphertext"),
            private_key_path_ciphertext=ciphertexts.get("private_key_path_ciphertext"),
        )
        return self.describe()

    def _environment_values(self) -> dict[str, str | None]:
        return {
            field: self._secret_value(getattr(self._settings, setting_name))
            for field, setting_name in self._ENV_FIELDS.items()
        }

    @staticmethod
    def _secret_value(secret: SecretStr) -> str | None:
        value = secret.get_secret_value().strip()
        return value or None

    def _decrypt_record(
        self, record: SSICredential | None, fields: list[str]
    ) -> dict[str, str]:
        if record is None or not fields:
            return {}
        ciphertexts = {
            field: getattr(record, self._CIPHERTEXT_FIELDS[field])
            for field in fields
        }
        if not any(ciphertexts.values()):
            return {}
        cipher = self._cipher()
        values: dict[str, str] = {}
        for field in fields:
            ciphertext = ciphertexts[field]
            if ciphertext is None:
                continue
            try:
                values[field] = cipher.decrypt(ciphertext).decode("utf-8")
            except (InvalidToken, UnicodeDecodeError) as exc:
                raise ConfigError(
                    "Saved SSI credentials cannot be decrypted. Verify "
                    "SSI_CREDENTIAL_ENCRYPTION_KEY."
                ) from exc
        return values

    def _cipher(self) -> Fernet:
        key = self._secret_value(self._settings.ssi_credential_encryption_key)
        if not key:
            raise ConfigError(
                "SSI_CREDENTIAL_ENCRYPTION_KEY is required to save or read database credentials. "
                "Generate a Fernet key and keep it outside the database."
            )
        try:
            return Fernet(key.encode("ascii"))
        except (ValueError, UnicodeEncodeError) as exc:
            raise ConfigError("SSI_CREDENTIAL_ENCRYPTION_KEY is not a valid Fernet key.") from exc

    @staticmethod
    def _mask(value: str) -> str:
        return f"****{value[-4:]}"
