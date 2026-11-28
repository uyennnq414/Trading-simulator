from datetime import UTC, datetime, time
from typing import Any
from zoneinfo import ZoneInfo

from trading_simulator.config.settings import ConfigError
from trading_simulator.core.exchange.exchange_rule_engine import ExchangeRuleEngine
from trading_simulator.core.market.market_state import SessionStatus
from trading_simulator.finance.policies.trading_calendar import CalendarService

_BUSINESS_ZONE = ZoneInfo("Asia/Ho_Chi_Minh")
_AUCTION_STATES = frozenset({"ATO", "ATC"})


class SessionEngine:
    """Resolve session state/actions only from effective, versioned exchange configuration."""

    def __init__(self, rules: ExchangeRuleEngine) -> None:
        self._rules = rules
        self._calendars = CalendarService(rules.database_session)

    def session_window(
        self, exchange: str, security_type: str, at: datetime
    ) -> dict[str, Any] | None:
        planned = self._scheduled_window(exchange, security_type, at)
        return planned[0] if planned is not None else None

    def _scheduled_window(
        self, exchange: str, security_type: str, at: datetime
    ) -> tuple[dict[str, Any], datetime] | None:
        if at.tzinfo is None or at.utcoffset() is None:
            raise ValueError("Session evaluation time must include a timezone.")
        business_date = at.astimezone(_BUSINESS_ZONE).date()
        calendar = self._calendars.trading_calendar(exchange, as_of=business_date)
        if calendar is None:
            raise ConfigError(
                f"NEEDS_CALENDAR: {exchange.upper()} on {business_date}."
            )
        is_trading_day = calendar.is_trading_day(business_date)
        if is_trading_day is None:
            raise ConfigError(
                f"NEEDS_CALENDAR: unverified {exchange.upper()} day {business_date}."
            )
        if not is_trading_day:
            return None
        close_at = calendar.close_at(business_date)
        if close_at is None:
            raise ConfigError(f"NEEDS_CALENDAR: {exchange.upper()} close on {business_date}.")
        if at >= close_at:
            return None
        rule = self._rules.require_rule(
            exchange, security_type, "SESSION", on_date=business_date
        )
        zone_name = rule.rule_value.get("timezone")
        windows = rule.rule_value.get("windows")
        if zone_name != _BUSINESS_ZONE.key or not isinstance(windows, list):
            raise ConfigError("SESSION rule requires Vietnam local time and a windows list.")
        local_time = at.astimezone(_BUSINESS_ZONE).time()
        matching = [window for window in windows if self._contains(window, local_time)]
        if len(matching) > 1:
            raise ConfigError("SESSION windows overlap at the requested time.")
        if not matching:
            return None
        window = matching[0]
        end = datetime.combine(business_date, time.fromisoformat(window["end"]), _BUSINESS_ZONE)
        return window, min(end, close_at).astimezone(UTC)

    def matching_deadline(
        self, exchange: str, security_type: str, *, at: datetime,
        observed: SessionStatus | None, allow_schedule_only: bool = False,
    ) -> datetime | None:
        """Require a confirmed market observation in the same scheduled continuous window."""
        scheduled = self._scheduled_window(exchange, security_type, at)
        if scheduled is None:
            return None
        window, deadline = scheduled
        return deadline if self._matching_window(
            window, exchange, security_type, at=at, observed=observed, allow_schedule_only=allow_schedule_only,
        ) else None

    @classmethod
    def is_matching_window(
        cls, window: dict[str, Any] | None, *, at: datetime,
        observed: SessionStatus | None, allow_schedule_only: bool = False,
    ) -> bool:
        if window is None:
            return False
        actions = window.get("allowed_actions")
        return (
            isinstance(actions, dict)
            and actions.get("MATCH") is True
            and (
                cls._confirmed_continuous(window, at, observed)
                or (allow_schedule_only and observed is None and window.get("state") == "CONTINUOUS")
            )
        )

    def allows(
        self,
        exchange: str,
        security_type: str,
        *,
        at: datetime,
        action: str,
        order_type: str | None = None,
        observed: SessionStatus | None = None,
        require_observation: bool = False,
        allow_schedule_only: bool = False,
    ) -> bool:
        window = self.session_window(exchange, security_type, at)
        if window is None:
            return False
        allowed_types = window.get("allowed_order_types", [])
        if order_type is not None and order_type not in allowed_types:
            return False
        permission = window.get("allowed_actions")
        if not isinstance(permission, dict):
            raise ConfigError("Each SESSION window requires an 'allowed_actions' object.")
        allowed = permission.get(action)
        if not isinstance(allowed, bool):
            raise ConfigError(f"SESSION window must define boolean action '{action}'.")
        if action in {"PLACE", "AMEND", "MATCH"} and require_observation:
            if window.get("state") in _AUCTION_STATES:
                # Periodic auction: orders are only accepted once the observed market flag confirms the same auction.
                return allowed and action == "PLACE" and self._confirmed_auction(window, at, observed)
            return allowed and self._matching_window(
                window, exchange, security_type, at=at, observed=observed, allow_schedule_only=allow_schedule_only,
            )
        return allowed

    def _matching_window(
        self, window: dict[str, Any], exchange: str, security_type: str, *,
        at: datetime, observed: SessionStatus | None, allow_schedule_only: bool,
    ) -> bool:
        if self.is_matching_window(window, at=at, observed=observed, allow_schedule_only=allow_schedule_only):
            return True
        if (
            not self._rules.historical_demo or window.get("state") != "CONTINUOUS"
            or window.get("allowed_actions", {}).get("MATCH") is not True
            or observed is None or not observed.confirmed or not observed.matching_allowed
            or observed.state != "CONTINUOUS" or observed.observed_at.utcoffset() is None
            or observed.observed_at > at
        ):
            return False
        # A recorded LO flag may lead the scheduled start. Never carry a morning
        # flag into the afternoon or start matching before the planned window opens.
        local = at.astimezone(_BUSINESS_ZONE)
        flag = observed.observed_at.astimezone(_BUSINESS_ZONE)
        if flag.date() != local.date():
            return False
        rules = self._rules.require_rule(exchange, security_type, "SESSION", on_date=local.date())
        earliest = max(
            (item["end"] for item in rules.rule_value["windows"]
             if item["state"] == "CONTINUOUS" and item["end"] <= window["start"]),
            default="00:00",
        )
        return time.fromisoformat(earliest) <= flag.time() < time.fromisoformat(window["start"])

    def auction_window(self, exchange: str, security_type: str, at: datetime) -> dict[str, Any] | None:
        """Scheduled ATO/ATC window containing ``at`` (None outside periodic auctions)."""
        window = self.session_window(exchange, security_type, at)
        return window if window is not None and window.get("state") in _AUCTION_STATES else None

    @classmethod
    def _confirmed_auction(
        cls, window: dict[str, Any], at: datetime, observed: SessionStatus | None,
    ) -> bool:
        if (
            observed is None or not observed.confirmed or observed.state.upper() != window.get("state")
            or observed.observed_at.utcoffset() is None or observed.observed_at > at
        ):
            return False
        observed_local = observed.observed_at.astimezone(_BUSINESS_ZONE)
        return observed_local.date() == at.astimezone(_BUSINESS_ZONE).date() and cls._contains(
            window, observed_local.time()
        )

    @classmethod
    def _confirmed_continuous(
        cls, window: dict[str, Any], at: datetime, observed: SessionStatus | None,
    ) -> bool:
        if (
            window.get("state") != "CONTINUOUS"
            or observed is None
            or not observed.confirmed
            or not observed.matching_allowed
            or observed.state.upper() != "CONTINUOUS"
            or observed.observed_at.utcoffset() is None
            or observed.observed_at > at
        ):
            return False
        observed_local = observed.observed_at.astimezone(_BUSINESS_ZONE)
        return observed_local.date() == at.astimezone(_BUSINESS_ZONE).date() and cls._contains(
            window, observed_local.time()
        )

    @staticmethod
    def _contains(window: Any, local_time: time) -> bool:
        if not isinstance(window, dict):
            raise ConfigError("Each SESSION window must be an object.")
        start = window.get("start")
        end = window.get("end")
        if not isinstance(start, str) or not isinstance(end, str):
            raise ConfigError("SESSION window requires 'start' and 'end' times.")
        try:
            start_time = time.fromisoformat(start)
            end_time = time.fromisoformat(end)
        except ValueError as exc:
            raise ConfigError("SESSION window times must use ISO local time.") from exc
        if start_time.tzinfo is not None or end_time.tzinfo is not None or start_time >= end_time:
            raise ConfigError("SESSION windows require local times in order within one day.")
        return start_time <= local_time < end_time
