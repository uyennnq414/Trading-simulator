from functools import lru_cache
from pathlib import Path

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class ConfigError(RuntimeError):
    """Raised when required runtime configuration is absent or unusable."""


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    app_env: str = "development"
    app_debug: bool = True
    app_host: str = "127.0.0.1"
    app_port: int = Field(default=8000, ge=1, le=65535)
    ssi_base_url: str = ""
    ssi_ws_url: str = ""
    ssi_consumer_id: SecretStr = SecretStr("")
    ssi_consumer_secret: SecretStr = SecretStr("")
    ssi_private_key_path: SecretStr = SecretStr("")
    ssi_credential_encryption_key: SecretStr = SecretStr("")
    ssi_api_key: SecretStr = SecretStr("")
    ssi_api_secret: SecretStr = SecretStr("")
    database_url: str = "sqlite:///./trading_simulator.db"
    log_level: str = "INFO"
    log_file: Path = Path("logs/trading_simulator.log")
    initial_cash: int = Field(default=1_000_000_000, ge=0)
    default_exchange: str = "HOSE"
    simulation_mode: bool = True
    market_data_source: str = "FAKE"
    historical_data_path: Path = Path("data_sample/historical")
    redis_url: str | None = None

    @field_validator("default_exchange")
    @classmethod
    def normalize_exchange(cls, value: str) -> str:
        return value.strip().upper()

    @field_validator("market_data_source")
    @classmethod
    def normalize_market_data_source(cls, value: str) -> str:
        normalized = value.strip().upper()
        if normalized not in {"FAKE", "SSI"}:
            raise ValueError("MARKET_DATA_SOURCE must be FAKE or SSI")
        return normalized


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
