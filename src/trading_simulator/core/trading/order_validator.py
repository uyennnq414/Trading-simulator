from datetime import datetime
from zoneinfo import ZoneInfo

from trading_simulator.config.constants import PRICELESS_ORDER_TYPES, MarketDataSource, OrderType
from trading_simulator.config.settings import ConfigError
from trading_simulator.core.exchange.exchange_rule_engine import ExchangeRuleEngine
from trading_simulator.core.exchange.lot_size import is_valid_lot
from trading_simulator.core.exchange.price_limit import is_within_price_limits, resolve_price_band
from trading_simulator.core.exchange.session_engine import SessionEngine
from trading_simulator.core.exchange.tick_size import is_valid_tick
from trading_simulator.core.exchange.trading_restrictions import is_security_tradable
from trading_simulator.core.market.market_state import MarketState
from trading_simulator.models.order import OrderRequest


class OrderValidationError(ValueError):
    """Raised when an order violates an active exchange or security rule."""


class OrderValidator:
    """Validate simulator orders against versioned exchange rules, failing closed."""

    def __init__(
        self, rules: ExchangeRuleEngine, *, market_state: MarketState | None = None,
        source: MarketDataSource = MarketDataSource.FAKE,
        allow_historical_unconfirmed: bool = False,
    ) -> None:
        self._rules = rules
        self._sessions = SessionEngine(rules)
        self._market_state = market_state
        self._source = source
        self._allow_historical_unconfirmed = allow_historical_unconfirmed

    def validate(
        self,
        request: OrderRequest,
        *,
        exchange: str,
        security_type: str,
        security_is_active: bool,
        security_status: str | None,
        at: datetime,
        action: str = "PLACE",
    ) -> dict | None:
        """Perform O(b + w) checks for b tick bands and w session windows; return the resolved price band.

        LO needs a price. ATO/ATC/MTL carry no price (HOSE order types inherited from OrderTempo); whether a type
        is accepted at ``at`` comes from the SESSION rule windows (luat_hose.json: phien[].lenh).
        """
        if at.tzinfo is None or at.utcoffset() is None:
            raise ValueError("Order validation time must include a timezone.")
        if action != "CANCEL":
            if security_type.upper() != "EQUITY":
                raise OrderValidationError("Only equities are supported for simulated trading.")
            if request.order_type == OrderType.LIMIT:
                if request.limit_price is None:
                    raise OrderValidationError("LIMIT orders require a limit price.")
            elif request.order_type in PRICELESS_ORDER_TYPES:
                if request.limit_price is not None and action == "PLACE":
                    raise OrderValidationError(f"{request.order_type.value} orders do not take a price.")
            else:
                raise OrderValidationError("Supported order types are LO, ATO, ATC and MTL.")
        observed = self._market_state.session(exchange) if self._market_state else None
        if not self._sessions.allows(
            exchange, security_type, at=at, action=action, order_type=request.order_type.value,
            observed=observed, require_observation=self._market_state is not None,
            allow_schedule_only=self._source == MarketDataSource.SSI,
        ):
            raise OrderValidationError("The scheduled and observed session does not allow this order.")
        if action == "CANCEL":
            return None

        rule_date = at.astimezone(ZoneInfo("Asia/Ho_Chi_Minh")).date()
        rules = self._rules.active_rules(exchange, security_type, on_date=rule_date)
        if not {"TICK", "BAND", "LOT", "STATUS"}.issubset(rules):
            raise ConfigError(f"EXCHANGE_RULES_UNAVAILABLE: {exchange} on {rule_date}.")
        if self._market_state is not None:
            security_status = self._market_state.security_status(request.symbol)
        observation = self._market_state.confirmed_price_band(request.symbol) if self._market_state else None
        historical_unconfirmed = (
            self._source == MarketDataSource.SQLITE_HISTORICAL
            and self._allow_historical_unconfirmed and exchange.upper() == "HOSE"
            and observation is not None and observation.floor is not None and observation.ceiling is not None
        )
        if not is_security_tradable(
            is_active=security_is_active,
            security_status=security_status,
            rule_value=rules["STATUS"].rule_value,
            allow_simulated_unconfirmed=self._source == MarketDataSource.SSI or historical_unconfirmed,
        ):
            raise OrderValidationError("Security status does not permit trading.")
        lot_rule = {**rules["LOT"].rule_value, "allow_odd_lot": False}
        if not is_valid_lot(request.quantity, lot_rule):
            raise OrderValidationError("Order quantity violates the active lot-size rule.")
        if request.limit_price is not None and not is_valid_tick(request.limit_price, rules["TICK"].rule_value):
            raise OrderValidationError("Limit price violates the active tick-size rule.")
        band_rule = resolve_price_band(
            rules["BAND"].rule_value,
            observation,
            at=at,
            security_status=security_status,
            allow_configured_limits=self._source == MarketDataSource.FAKE,
        )
        if request.limit_price is not None and not is_within_price_limits(request.limit_price, band_rule):
            raise OrderValidationError("Limit price is outside the active price limits.")
        return band_rule
