from functools import lru_cache
from pathlib import Path

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL

from trading_simulator.config.constants import MarketDataSource

PROJECT_ROOT = Path(__file__).resolve().parents[3]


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
    ssi_base_url: str = "https://api.ssi.com.vn"
    ssi_ws_url: str = "wss://stream.ssi.com.vn/ws/v3"
    ssi_api_key: SecretStr = SecretStr("")
    ssi_api_secret: SecretStr = SecretStr("")
    ssi_private_key: SecretStr = SecretStr("")
    log_level: str = "INFO"
    log_file: Path = Path("logs/trading_simulator.log")
    initial_cash: int = Field(default=1_000_000_000, ge=0)
    default_exchange: str = "HOSE"
    simulation_mode: bool = True
    market_data_source: str = "SQLITE_HISTORICAL"  # Historical Replay is the only trading mode
    historical_as_of: str | None = None
    settlement_poll_interval_seconds: int = Field(default=60, ge=1)

    @property
    def database_path(self) -> Path:
        return PROJECT_ROOT / "data" / "trading_simulator.db"

    @property
    def database_url(self) -> str:
        return URL.create("sqlite", database=str(self.database_path)).render_as_string(
            hide_password=False
        )

    @field_validator("default_exchange")
    @classmethod
    def normalize_exchange(cls, value: str) -> str:
        return value.strip().upper()

    @field_validator("market_data_source")
    @classmethod
    def normalize_market_data_source(cls, value: str) -> str:
        normalized = value.strip().upper()
        if normalized == "SSI_REALTIME":
            return MarketDataSource.SSI.value
        if normalized not in {source.value for source in MarketDataSource}:
            raise ValueError("MARKET_DATA_SOURCE must be SSI_REALTIME, SQLITE_HISTORICAL, or legacy FAKE")
        return normalized


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
