from enum import StrEnum


class Exchange(StrEnum):
    HOSE = "HOSE"
    HNX = "HNX"
    UPCOM = "UPCOM"


class MarketDataSource(StrEnum):
    SSI = "SSI"
    FAKE = "FAKE"
    SQLITE_HISTORICAL = "SQLITE_HISTORICAL"


class OrderSide(StrEnum):
    BUY = "BUY"
    SELL = "SELL"


class OrderType(StrEnum):
    LIMIT = "LIMIT"
    MARKET = "MARKET"
    ATO = "ATO"  # HOSE opening-auction order (no price; reserved at ceiling)
    ATC = "ATC"  # HOSE closing-auction order (no price; reserved at ceiling)
    MTL = "MTL"  # HOSE market-to-limit; limit_price is set when the remainder becomes LO


PRICELESS_ORDER_TYPES = frozenset({OrderType.ATO, OrderType.ATC, OrderType.MTL})
AUCTION_ORDER_TYPES = frozenset({OrderType.ATO, OrderType.ATC})


class OrderStatus(StrEnum):
    NEW = "NEW"
    PENDING = "PENDING"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCEL_REQUESTED = "CANCEL_REQUESTED"
    CANCELED = "CANCELED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"
