from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from types import MappingProxyType

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from trading_simulator.config.constants import MarketDataSource
from trading_simulator.config.settings import ConfigError
from trading_simulator.data.database.models import SystemConfig
from trading_simulator.finance.policies.trading_calendar import (
    CalendarService,
    SettlementCalendar,
)


@dataclass(frozen=True, slots=True)
class SimulationPolicy:
    profile_id: str
    policy_version: str
    effective_from: date
    effective_to: date | None
    initial_cash_vnd: int
    buy_fee_rate: Decimal
    sell_fee_rate: Decimal
    transfer_tax_rate: Decimal
    cancel_fee_vnd: int
    amend_fee_vnd: int
    custody_fee_vnd: int
    minimum_fee_vnd: int
    cash_settlement_business_days: int
    securities_settlement_business_days: int
    automatic_settlement: bool
    allow_unsettled_securities_sale: bool
    allow_unsettled_cash_use: bool
    maximum_loan_ratio: Decimal
    initial_margin_ratio: Decimal
    maintenance_margin_ratio: Decimal
    force_sell_threshold: Decimal
    margin_interest_rate: Decimal
    margin_interest_day_count: int
    advance_fee_rate_per_day: Decimal
    advance_minimum_fee_vnd: int
    advance_beyond_receivable: bool
    margin_eligible_symbols: frozenset[str]
    collateral_groups: Mapping[str, str]
    collateral_haircuts: Mapping[str, Decimal]
    settlement_calendar: SettlementCalendar | None
    market_data_source: str
    allow_negative_cash: bool = False
    allow_short_selling: bool = False
    partial_fills: bool = True
    price_time_priority: bool = True
    rounding_mode: str = ROUND_HALF_UP

    def round_vnd(self, amount: Decimal) -> int:
        return int(amount.quantize(Decimal(1), rounding=self.rounding_mode))

    def fee_vnd(
        self, gross_value_vnd: int, rate: Decimal, *, minimum_fee_vnd: int = 0
    ) -> int:
        if gross_value_vnd < 0 or rate < 0 or minimum_fee_vnd < 0:
            raise ValueError("Fee inputs cannot be negative.")
        if gross_value_vnd == 0:
            return 0
        return max(self.round_vnd(Decimal(gross_value_vnd) * rate), minimum_fee_vnd)

    def advance_fee_vnd(self, amount_vnd: int, days_used: int) -> int:
        if amount_vnd < 0 or days_used < 0:
            raise ValueError("Cash advance inputs cannot be negative.")
        if amount_vnd == 0 or days_used == 0:
            return 0
        fee = self.round_vnd(
            Decimal(amount_vnd) * self.advance_fee_rate_per_day * days_used
        )
        return max(fee, self.advance_minimum_fee_vnd)

    @property
    def settlement_calendar_version(self) -> str | None:
        return (
            self.settlement_calendar.version
            if self.settlement_calendar is not None
            else None
        )

    def settlement_date(self, trade_date: date, business_days: int) -> date | None:
        if business_days < 0:
            raise ValueError("Settlement cycle cannot be negative.")
        calendar = self.settlement_calendar
        return calendar.due_date(trade_date, business_days) if calendar else None


def _default_policy() -> SimulationPolicy:
    return SimulationPolicy(
        profile_id="DEFAULT",
        policy_version="default-v1",
        effective_from=date(1970, 1, 1),
        effective_to=None,
        initial_cash_vnd=1_000_000_000,
        buy_fee_rate=Decimal("0.0015"),
        sell_fee_rate=Decimal("0.0015"),
        transfer_tax_rate=Decimal("0.0010"),
        cancel_fee_vnd=0,
        amend_fee_vnd=0,
        custody_fee_vnd=0,
        minimum_fee_vnd=0,
        cash_settlement_business_days=2,
        securities_settlement_business_days=2,
        automatic_settlement=True,
        allow_unsettled_securities_sale=False,
        allow_unsettled_cash_use=False,
        maximum_loan_ratio=Decimal("0.50"),
        initial_margin_ratio=Decimal("0.50"),
        maintenance_margin_ratio=Decimal("0.35"),
        force_sell_threshold=Decimal("0.30"),
        margin_interest_rate=Decimal("0.12"),
        margin_interest_day_count=365,
        advance_fee_rate_per_day=Decimal("0.0004"),
        advance_minimum_fee_vnd=0,
        advance_beyond_receivable=False,
        margin_eligible_symbols=frozenset(),
        collateral_groups=MappingProxyType({}),
        collateral_haircuts=MappingProxyType(
            {
                "A": Decimal("0.30"),
                "B": Decimal("0.50"),
                "INELIGIBLE": Decimal("1.00"),
                "CASH": Decimal("0.00"),
            }
        ),
        settlement_calendar=None,
        market_data_source=MarketDataSource.FAKE.value,
    )


class PolicyManager:
    """Resolve effective-dated simulation policies and own financial rounding rules."""

    def __init__(
        self,
        session: Session | None = None,
        *,
        default_policy: SimulationPolicy | None = None,
    ) -> None:
        self._session = session
        self._default_policy = default_policy or _default_policy()
        self._calendar_service = CalendarService(session)

    def get_policy(self, profile_id: str = "DEFAULT", *, as_of: date | None = None) -> SimulationPolicy:
        normalized_profile = profile_id.strip().upper()
        effective_date = as_of or date.today()
        if self._session is None:
            if normalized_profile != "DEFAULT":
                raise ConfigError(f"Unknown simulation profile {normalized_profile!r}.")
            self._validate_policy(self._default_policy)
            return self._default_policy

        statement = (
            select(SystemConfig)
            .where(
                SystemConfig.config_key == f"simulation_profile:{normalized_profile}",
                SystemConfig.effective_from <= effective_date,
                or_(
                    SystemConfig.effective_to.is_(None),
                    SystemConfig.effective_to >= effective_date,
                ),
            )
            .order_by(SystemConfig.effective_from.desc())
            .limit(2)
        )
        matches = list(self._session.scalars(statement))
        if len(matches) > 1:
            raise ConfigError(
                f"Multiple active policy versions exist for profile {normalized_profile!r}."
            )
        if not matches:
            if normalized_profile != "DEFAULT":
                raise ConfigError(f"No effective simulation policy for {normalized_profile!r}.")
            policy = self._default_policy
        else:
            policy = self._from_config(matches[0])
        calendar = self._calendar_service.settlement_calendar(as_of=effective_date)
        return replace(
            policy,
            settlement_calendar=calendar or policy.settlement_calendar,
        )

    def publish_settlement_calendar(
        self,
        *,
        version: str,
        effective_from: date,
        effective_to: date | None,
        coverage_from: date,
        coverage_to: date,
        holidays: frozenset[date],
        make_up_days: frozenset[date],
        non_settlement_days: frozenset[date],
        settlement_days: frozenset[date],
        source_reference: str,
    ) -> SettlementCalendar:
        return self._calendar_service.publish_settlement_calendar(
            version=version,
            effective_from=effective_from,
            effective_to=effective_to,
            coverage_from=coverage_from,
            coverage_to=coverage_to,
            holidays=holidays,
            make_up_days=make_up_days,
            non_settlement_days=non_settlement_days,
            settlement_days=settlement_days,
            source_reference=source_reference,
        )

    def close_settlement_calendar(self, *, version: str, effective_to: date) -> None:
        self._calendar_service.close_settlement_calendar(
            version=version, effective_to=effective_to
        )

    @staticmethod
    def _from_config(row: SystemConfig) -> SimulationPolicy:
        value = row.value
        try:
            groups = {
                str(symbol).upper(): str(group).upper()
                for symbol, group in value.get("collateral_groups", {}).items()
            }
            haircuts = {
                str(group).upper(): PolicyManager._decimal(haircut)
                for group, haircut in value.get("collateral_haircuts", {}).items()
            }
            if not haircuts:
                haircuts = dict(_default_policy().collateral_haircuts)
            policy = SimulationPolicy(
                profile_id=row.config_key.split(":", maxsplit=1)[1],
                policy_version=row.config_version,
                effective_from=row.effective_from,
                effective_to=row.effective_to,
                initial_cash_vnd=PolicyManager._integer(value["initial_cash_vnd"]),
                buy_fee_rate=PolicyManager._decimal(value["buy_fee_rate"]),
                sell_fee_rate=PolicyManager._decimal(value["sell_fee_rate"]),
                transfer_tax_rate=PolicyManager._decimal(value["transfer_tax_rate"]),
                cancel_fee_vnd=PolicyManager._integer(value["cancel_fee_vnd"]),
                amend_fee_vnd=PolicyManager._integer(value["amend_fee_vnd"]),
                custody_fee_vnd=PolicyManager._integer(value["custody_fee_vnd"]),
                minimum_fee_vnd=PolicyManager._integer(value["minimum_fee_vnd"]),
                cash_settlement_business_days=PolicyManager._integer(
                    value["cash_settlement_business_days"]
                ),
                securities_settlement_business_days=PolicyManager._integer(
                    value["securities_settlement_business_days"]
                ),
                automatic_settlement=PolicyManager._boolean(value["automatic_settlement"]),
                allow_unsettled_securities_sale=PolicyManager._boolean(
                    value["allow_unsettled_securities_sale"]
                ),
                allow_unsettled_cash_use=PolicyManager._boolean(value["allow_unsettled_cash_use"]),
                maximum_loan_ratio=PolicyManager._decimal(value["maximum_loan_ratio"]),
                initial_margin_ratio=PolicyManager._decimal(value["initial_margin_ratio"]),
                maintenance_margin_ratio=PolicyManager._decimal(
                    value["maintenance_margin_ratio"]
                ),
                force_sell_threshold=PolicyManager._decimal(value["force_sell_threshold"]),
                margin_interest_rate=PolicyManager._decimal(value["margin_interest_rate"]),
                margin_interest_day_count=PolicyManager._integer(
                    value["margin_interest_day_count"]
                ),
                advance_fee_rate_per_day=PolicyManager._decimal(
                    value["advance_fee_rate_per_day"]
                ),
                advance_minimum_fee_vnd=PolicyManager._integer(
                    value["advance_minimum_fee_vnd"]
                ),
                advance_beyond_receivable=PolicyManager._boolean(
                    value["advance_beyond_receivable"]
                ),
                margin_eligible_symbols=frozenset(
                    str(symbol).upper() for symbol in value.get("margin_eligible_symbols", [])
                ),
                collateral_groups=MappingProxyType(groups),
                collateral_haircuts=MappingProxyType(haircuts),
                settlement_calendar=None,
                market_data_source=PolicyManager._string(value["market_data_source"]).upper(),
                allow_negative_cash=PolicyManager._boolean(
                    value.get("allow_negative_cash", False)
                ),
                allow_short_selling=PolicyManager._boolean(
                    value.get("allow_short_selling", False)
                ),
                partial_fills=PolicyManager._boolean(value.get("partial_fills", True)),
                price_time_priority=PolicyManager._boolean(
                    value.get("price_time_priority", True)
                ),
                rounding_mode=PolicyManager._string(
                    value.get("rounding_mode", ROUND_HALF_UP)
                ),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ConfigError(
                f"Simulation policy {row.config_key!r}/{row.config_version!r} is invalid."
            ) from exc
        PolicyManager._validate_policy(policy)
        return policy

    @staticmethod
    def _decimal(value: object) -> Decimal:
        if type(value) not in {str, int}:
            raise TypeError("Policy decimal values must be stored as strings or integers.")
        return Decimal(str(value))

    @staticmethod
    def _integer(value: object) -> int:
        if type(value) is not int:
            raise TypeError("Policy integer values must be JSON integers.")
        return value

    @staticmethod
    def _boolean(value: object) -> bool:
        if type(value) is not bool:
            raise TypeError("Policy boolean values must be JSON booleans.")
        return value

    @staticmethod
    def _string(value: object) -> str:
        if not isinstance(value, str):
            raise TypeError("Policy string values must be strings.")
        return value

    @staticmethod
    def _validate_policy(policy: SimulationPolicy) -> None:
        rates = (
            policy.buy_fee_rate,
            policy.sell_fee_rate,
            policy.transfer_tax_rate,
            policy.maximum_loan_ratio,
            policy.initial_margin_ratio,
            policy.maintenance_margin_ratio,
            policy.force_sell_threshold,
            policy.margin_interest_rate,
            policy.advance_fee_rate_per_day,
        )
        if any(rate < 0 for rate in rates):
            raise ConfigError("Simulation policy rates cannot be negative.")
        if policy.maximum_loan_ratio > 1:
            raise ConfigError("Maximum loan ratio cannot exceed 100%.")
        if not (
            Decimal(0)
            <= policy.force_sell_threshold
            <= policy.maintenance_margin_ratio
            <= policy.initial_margin_ratio
            <= Decimal(1)
        ):
            raise ConfigError("Simulation margin thresholds are inconsistent.")
        if policy.margin_interest_day_count <= 0:
            raise ConfigError("Simulation margin interest day-count must be positive.")
        if min(
            policy.initial_cash_vnd,
            policy.cancel_fee_vnd,
            policy.amend_fee_vnd,
            policy.custody_fee_vnd,
            policy.minimum_fee_vnd,
            policy.advance_minimum_fee_vnd,
            policy.cash_settlement_business_days,
            policy.securities_settlement_business_days,
        ) < 0:
            raise ConfigError("Simulation policy amounts and settlement cycles cannot be negative.")
        if (
            policy.cash_settlement_business_days != 2
            or policy.securities_settlement_business_days != 2
        ):
            raise ConfigError("Settlement policy must use the configured T+2 business-day cycle.")
        if policy.allow_unsettled_securities_sale or policy.allow_unsettled_cash_use:
            raise ConfigError(
                "Simulation policy cannot allow unsettled securities sales or cash use."
            )
        if policy.rounding_mode != ROUND_HALF_UP:
            raise ConfigError("Simulation policy rounding mode must be ROUND_HALF_UP.")
        if policy.market_data_source not in {source.value for source in MarketDataSource}:
            raise ConfigError("Simulation policy market data source is invalid.")
        if any(group not in {"A", "B", "INELIGIBLE"} for group in policy.collateral_groups.values()):
            raise ConfigError("Collateral groups must be A, B, or INELIGIBLE.")
        if any(
            haircut < 0 or haircut > 1
            for haircut in policy.collateral_haircuts.values()
        ):
            raise ConfigError("Collateral haircuts must be between zero and one.")
        if set(policy.collateral_haircuts) != {"A", "B", "INELIGIBLE", "CASH"}:
            raise ConfigError("Simulation policy must define all collateral haircuts.")

