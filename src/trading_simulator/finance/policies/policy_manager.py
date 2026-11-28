from dataclasses import dataclass, replace
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import func, literal, or_, select
from sqlalchemy.orm import Session

from trading_simulator.config.constants import MarketDataSource
from trading_simulator.config.settings import ConfigError
from trading_simulator.data.database.models import SimulationSession, SystemConfig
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
    cash_settlement_business_days: int
    securities_settlement_business_days: int
    automatic_settlement: bool
    allow_unsettled_securities_sale: bool
    allow_unsettled_cash_use: bool
    settlement_calendar: SettlementCalendar | None
    market_data_source: str
    allow_negative_cash: bool = False
    allow_short_selling: bool = False
    partial_fills: bool = True
    price_time_priority: bool = True
    rounding_mode: str = ROUND_HALF_UP

    def round_vnd(self, amount: Decimal) -> int:
        return int(amount.quantize(Decimal(1), rounding=self.rounding_mode))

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
        cash_settlement_business_days=2,
        securities_settlement_business_days=2,
        automatic_settlement=True,
        allow_unsettled_securities_sale=False,
        allow_unsettled_cash_use=False,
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
            return self._built_in_policy(normalized_profile)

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
            policy = self._built_in_policy(normalized_profile)
        else:
            policy = self._from_config(matches[0])
        calendar = self._calendar_service.settlement_calendar(as_of=effective_date)
        return replace(
            policy,
            settlement_calendar=calendar or policy.settlement_calendar,
        )

    def _built_in_policy(self, profile_id: str) -> SimulationPolicy:
        if profile_id == "DEFAULT":
            policy = self._default_policy
        elif profile_id == "SSI":
            # Same simulator rules. Keep the SSI profile separate from existing FAKE sessions.
            policy = replace(
                _default_policy(),
                profile_id="SSI",
                policy_version="ssi-default-v1",
                market_data_source=MarketDataSource.SSI.value,
            )
        elif profile_id == MarketDataSource.SQLITE_HISTORICAL.value:
            policy = replace(
                _default_policy(),
                profile_id=profile_id,
                policy_version="historical-v1",
                market_data_source=profile_id,
            )
        else:
            raise ConfigError(f"No effective simulation policy for {profile_id!r}.")
        self._validate_policy(policy)
        return policy

    @staticmethod
    def source_session_filter(as_of: date, source: str):
        """Filter sessions by source, including the built-in profiles."""
        profile = func.coalesce(SimulationSession.profile_id, "DEFAULT")
        effective = select(1).select_from(SystemConfig).where(
            SystemConfig.config_key == literal("simulation_profile:") + profile,
            SystemConfig.effective_from <= as_of,
            or_(SystemConfig.effective_to.is_(None), SystemConfig.effective_to >= as_of),
        ).correlate(SimulationSession)
        return or_(
            effective.where(func.upper(SystemConfig.value["market_data_source"].as_string()) == source).exists(),
            (profile == ("DEFAULT" if source == "FAKE" else source)) & ~effective.exists(),
        )

    @staticmethod
    def ssi_session_filter(as_of: date):
        return PolicyManager.source_session_filter(as_of, MarketDataSource.SSI.value)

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
            policy = SimulationPolicy(
                profile_id=row.config_key.split(":", maxsplit=1)[1],
                policy_version=row.config_version,
                effective_from=row.effective_from,
                effective_to=row.effective_to,
                initial_cash_vnd=PolicyManager._integer(value["initial_cash_vnd"]),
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
        if min(
            policy.initial_cash_vnd,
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

