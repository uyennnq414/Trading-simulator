from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field

from trading_simulator.config.constants import Exchange


class Security(BaseModel):
    model_config = ConfigDict(frozen=True)

    symbol: str = Field(min_length=1, max_length=16)
    name: str
    exchange: Exchange
    security_type: str = "EQUITY"
    active: bool = True


class MarketQuote(BaseModel):
    model_config = ConfigDict(frozen=True)

    symbol: str
    observed_at: datetime
    last_price: int | None = Field(default=None, ge=0)
    last_quantity: int | None = Field(default=None, ge=0)
    reference_price: int | None = Field(default=None, ge=0)
    bid_price: int | None = Field(default=None, ge=0)
    bid_quantity: int | None = Field(default=None, ge=0)
    ask_price: int | None = Field(default=None, ge=0)
    ask_quantity: int | None = Field(default=None, ge=0)
    change_percent: Decimal | None = None
    source: str = "SSI"
