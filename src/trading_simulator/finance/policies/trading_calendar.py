import csv
import io
from dataclasses import dataclass, field
from functools import lru_cache
from datetime import date, datetime, time, timedelta
from pathlib import Path
from types import MappingProxyType
from typing import Mapping
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from trading_simulator.config.settings import ConfigError
from trading_simulator.data.database.models import SystemConfig


@dataclass(frozen=True, slots=True)
class TradingCalendar:
    exchange: str
    version: str
    effective_from: date
    effective_to: date | None
    coverage_from: date
    coverage_to: date
    holidays: frozenset[date]
    make_up_days: frozenset[date]
    trading_days: frozenset[date]
    source_reference: str
    closing_times: Mapping[date, time]

    def is_trading_day(self, day: date) -> bool | None:
        if not self.coverage_from <= day <= self.coverage_to:
            return None
        if day in self.trading_days or day in self.make_up_days:
            return True
        return False if day in self.holidays else None

    def close_at(self, trading_date: date) -> datetime | None:
        close = self.closing_times.get(trading_date)
        if close is None or self.is_trading_day(trading_date) is not True:
            return None
        return datetime.combine(
            trading_date, close, tzinfo=ZoneInfo("Asia/Ho_Chi_Minh")
        )


@dataclass(frozen=True, slots=True)
class SettlementCalendar:
    version: str
    effective_from: date
    effective_to: date | None
    coverage_from: date
    coverage_to: date
    holidays: frozenset[date]
    make_up_days: frozenset[date]
    non_settlement_days: frozenset[date]
    settlement_days: frozenset[date]
    source_reference: str
    closing_times: Mapping[date, time] = field(default_factory=lambda: MappingProxyType({}))

    def is_settlement_day(self, day: date) -> bool | None:
        if not self.coverage_from <= day <= self.coverage_to:
            return None
        if day in self.settlement_days:
            return True
        return False if day in self.holidays or day in self.non_settlement_days else None

    def due_date(self, trade_date: date, business_days: int) -> date | None:
        """Count only verified payment days after T, stopping at the first gap."""
        if business_days < 0:
            raise ValueError("Settlement cycle cannot be negative.")
        if not self.coverage_from <= trade_date <= self.coverage_to:
            return None
        result = trade_date
        while business_days:
            result += timedelta(days=1)
            open_day = self.is_settlement_day(result)
            if open_day is None:
                return None
            if open_day:
                business_days -= 1
        return result


CONFIG_CALENDAR_EXCHANGE = "HOSE"
CONFIG_CALENDAR_SOURCE = "ORDERTEMPO_CONFIG: data/collector/config/ngay_nghi.json + luat_hose.json"


@lru_cache(maxsize=1)
def _config_days() -> tuple[str, date, date, date, frozenset[date], frozenset[date]]:
    """HOSE/VSDC days from the shared OrderTempo configuration (cau_hinh.py, config/ngay_nghi.json).

    Returns (version, effective_from, coverage_from, coverage_to, open_days, closed_days). Open days are
    weekdays not listed as holidays inside the declared complete years; outside that coverage nothing is
    known, so callers get NEEDS_CALENDAR. Loaded once per process: restart to apply edited JSON.
    """
    from trading_simulator.data.collector import cau_hinh as CH

    try:
        effective_from = CH.hieu_luc_luat()
        coverage = CH.pham_vi_lich()
        version = f"OT-HOSE-{CH.ma_bam_lich()}"
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise ConfigError(f"NEEDS_CALENDAR: shared HOSE calendar configuration unreadable ({type(exc).__name__}).") from exc
    if coverage is None:
        return version, effective_from, effective_from, effective_from - timedelta(days=1), frozenset(), frozenset()
    start, end = coverage
    open_days, closed_days = set(), set()
    day = start
    while day <= end:
        (open_days if CH.la_ngay_giao_dich(day) else closed_days).add(day)
        day += timedelta(days=1)
    return version, effective_from, start, end, frozenset(open_days), frozenset(closed_days)


def _config_close() -> time:
    from trading_simulator.data.collector.thu_thap.schedule import MARKET_CLOSE

    return MARKET_CLOSE


def config_trading_calendar(as_of: date) -> TradingCalendar | None:
    """HOSE trading calendar from the shared configuration (the only HOSE calendar source)."""
    version, effective_from, start, end, open_days, closed_days = _config_days()
    if as_of < effective_from:
        return None
    close = _config_close()
    return TradingCalendar(
        exchange=CONFIG_CALENDAR_EXCHANGE, version=version, effective_from=effective_from, effective_to=None,
        coverage_from=start, coverage_to=end, holidays=closed_days, make_up_days=frozenset(),
        trading_days=open_days, source_reference=CONFIG_CALENDAR_SOURCE,
        closing_times=MappingProxyType({day: close for day in open_days}),
    )


def config_settlement_calendar(as_of: date) -> SettlementCalendar | None:
    """VSDC settlement days from the same shared calendar (T+n counts HOSE trading days, as in OrderTempo)."""
    version, effective_from, start, end, open_days, closed_days = _config_days()
    if as_of < effective_from:
        return None
    return SettlementCalendar(
        version=version, effective_from=effective_from, effective_to=None, coverage_from=start, coverage_to=end,
        holidays=frozenset(), make_up_days=frozenset(), non_settlement_days=closed_days,
        settlement_days=open_days, source_reference=CONFIG_CALENDAR_SOURCE,
    )


class ExchangeTradingCalendarManager:
    """Manage separate, effective-dated trading calendars for each exchange.

    HOSE is read from the shared OrderTempo configuration (``config_trading_calendar``); database versions
    for HOSE are kept but no longer consulted. HNX/UPCoM keep their database versions (display only).
    """

    CONFIG_KEY_PREFIX = "exchange_trading_calendar:"

    def __init__(self, session: Session | None) -> None:
        self._session = session

    def active_calendar(self, exchange: str, *, as_of: date) -> TradingCalendar | None:
        if exchange.strip().upper() == CONFIG_CALENDAR_EXCHANGE:
            return config_trading_calendar(as_of)
        key = self.CONFIG_KEY_PREFIX + exchange.strip().upper()
        row = _active_config(self._session, key, as_of)
        if row is None:
            return None
        coverage_from, coverage_to = _coverage(row)
        holidays = _date_set(row, "holidays")
        make_up_days = _date_set(row, "make_up_days")
        trading_days = _date_set(row, "trading_days")
        if holidays & (trading_days | make_up_days):
            raise ConfigError(
                f"Exchange calendar {row.config_version!r} has conflicting day states."
            )
        closing_times = _closing_times(row, trading_days | make_up_days)
        return TradingCalendar(
            exchange=exchange.strip().upper(),
            version=row.config_version,
            effective_from=row.effective_from,
            effective_to=row.effective_to,
            coverage_from=coverage_from,
            coverage_to=coverage_to,
            holidays=holidays,
            make_up_days=make_up_days,
            trading_days=trading_days,
            source_reference=_source_reference(row),
            closing_times=closing_times,
        )

    def publish(
        self,
        *,
        exchange: str,
        version: str,
        effective_from: date,
        effective_to: date | None,
        coverage_from: date,
        coverage_to: date,
        holidays: frozenset[date],
        make_up_days: frozenset[date],
        trading_days: frozenset[date],
        source_reference: str,
        closing_times: Mapping[date, time] | None = None,
    ) -> TradingCalendar:
        exchange_code = exchange.strip().upper()
        if not exchange_code:
            raise ValueError("Exchange code is required.")
        if holidays & (trading_days | make_up_days):
            raise ValueError("Exchange dates cannot be both open and closed.")
        value = _calendar_value(
            coverage_from=coverage_from,
            coverage_to=coverage_to,
            holidays=holidays,
            make_up_days=make_up_days,
            trading_days=trading_days,
            closing_times=closing_times or {},
        )
        _publish_config(
            self._session,
            config_key=self.CONFIG_KEY_PREFIX + exchange_code,
            version=version,
            effective_from=effective_from,
            effective_to=effective_to,
            value=value,
            source_reference=source_reference,
        )
        return TradingCalendar(
            exchange=exchange_code,
            version=version.strip(),
            effective_from=effective_from,
            effective_to=effective_to,
            coverage_from=coverage_from,
            coverage_to=coverage_to,
            holidays=holidays,
            make_up_days=make_up_days,
            trading_days=trading_days,
            source_reference=source_reference.strip(),
            closing_times=MappingProxyType(dict(closing_times or {})),
        )

    def close(self, *, exchange: str, version: str, effective_to: date) -> None:
        _close_config(
            self._session,
            config_key=self.CONFIG_KEY_PREFIX + exchange.strip().upper(),
            version=version,
            effective_to=effective_to,
        )


class SettlementCalendarManager:
    """Manage the VSDC calendar independently of HOSE/HNX trading calendars."""

    CONFIG_KEY = "settlement_calendar:VSDC"
    STANDARD_CONFIG_KEY = "settlement_calendar:VSDC:STANDARD"

    def __init__(self, session: Session | None, *, config_key: str = CONFIG_KEY) -> None:
        self._session = session
        self._config_key = config_key

    def active_calendar(self, *, as_of: date) -> SettlementCalendar | None:
        if self._config_key in (self.CONFIG_KEY, self.STANDARD_CONFIG_KEY):
            # One calendar source for trading and settlement: the shared configuration. Database VSDC
            # versions are kept for audit only.
            return config_settlement_calendar(as_of)
        baseline = _active_config(self._session, self.STANDARD_CONFIG_KEY, as_of)
        if self._config_key != self.CONFIG_KEY:
            return _settlement_from_row(baseline) if baseline is not None else None
        if baseline is None:
            row = _active_config(self._session, self.CONFIG_KEY, as_of)
            return _settlement_from_row(row) if row is not None else None
        calendar = _settlement_from_row(baseline)
        # Explicit VSDC versions override only their declared dates. A sparse
        # historical version must never hide the approved standard calendar.
        rows = self._session.scalars(select(SystemConfig).where(
            SystemConfig.config_key == self.CONFIG_KEY,
            SystemConfig.effective_from <= calendar.coverage_to,
            or_(SystemConfig.effective_to.is_(None),
                SystemConfig.effective_to >= calendar.coverage_from),
        ))
        opened = set(calendar.settlement_days)
        closed = set(calendar.holidays | calendar.non_settlement_days)
        make_ups = set(calendar.make_up_days)
        closes = dict(calendar.closing_times)
        overridden: set[date] = set()
        for row in rows:
            official = _settlement_from_row(row)
            make_ups.update(official.make_up_days)
            for day in official.settlement_days | official.holidays | official.non_settlement_days:
                if not (calendar.coverage_from <= day <= calendar.coverage_to
                        and row.effective_from <= day
                        and (row.effective_to is None or day <= row.effective_to)):
                    continue
                if day in overridden:
                    raise ConfigError(f"Overlapping official settlement dates on {day}.")
                overridden.add(day)
                if day in official.settlement_days:
                    closed.discard(day)
                    opened.add(day)
                    if day in official.closing_times:
                        closes[day] = official.closing_times[day]
                else:
                    opened.discard(day)
                    closed.add(day)
                    closes.pop(day, None)
        return SettlementCalendar(
            version=calendar.version,
            effective_from=calendar.effective_from,
            effective_to=calendar.effective_to,
            coverage_from=calendar.coverage_from,
            coverage_to=calendar.coverage_to,
            holidays=frozenset(),
            make_up_days=frozenset(make_ups),
            non_settlement_days=frozenset(closed),
            settlement_days=frozenset(opened),
            source_reference=calendar.source_reference,
            closing_times=MappingProxyType(closes),
        )

    def publish(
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
        closing_times: Mapping[date, time] | None = None,
        day_provenance: Mapping[date, dict[str, str]] | None = None,
    ) -> SettlementCalendar:
        if settlement_days & (holidays | non_settlement_days):
            raise ValueError("Settlement dates cannot be both open and closed.")
        value = _calendar_value(
            coverage_from=coverage_from,
            coverage_to=coverage_to,
            holidays=holidays,
            make_up_days=make_up_days,
            non_settlement_days=non_settlement_days,
            settlement_days=settlement_days,
            closing_times=closing_times or {},
            day_provenance=day_provenance or {},
        )
        _publish_config(
            self._session,
            config_key=self._config_key,
            version=version,
            effective_from=effective_from,
            effective_to=effective_to,
            value=value,
            source_reference=source_reference,
        )
        return SettlementCalendar(
            version.strip(), effective_from, effective_to, coverage_from, coverage_to,
            holidays, make_up_days, non_settlement_days, settlement_days,
            source_reference.strip(), MappingProxyType(dict(closing_times or {})),
        )

    def close(self, *, version: str, effective_to: date) -> None:
        _close_config(
            self._session,
            config_key=self._config_key,
            version=version,
            effective_to=effective_to,
        )


def _settlement_from_row(row: SystemConfig) -> SettlementCalendar:
    """Decode one immutable calendar version without inventing missing days."""
    holidays = _date_set(row, "holidays")
    make_up_days = _date_set(row, "make_up_days")
    non_settlement_days = _date_set(row, "non_settlement_days")
    settlement_days = _date_set(row, "settlement_days")
    if settlement_days & (holidays | non_settlement_days):
        raise ConfigError(
            f"Settlement calendar {row.config_version!r} has conflicting day states."
        )
    coverage_from, coverage_to = _coverage(row)
    return SettlementCalendar(
        version=row.config_version,
        effective_from=row.effective_from,
        effective_to=row.effective_to,
        coverage_from=coverage_from,
        coverage_to=coverage_to,
        holidays=holidays,
        make_up_days=make_up_days,
        non_settlement_days=non_settlement_days,
        settlement_days=settlement_days,
        source_reference=_source_reference(row),
        closing_times=_closing_times(row, settlement_days),
    )

def _active_config(session: Session | None, key: str, as_of: date) -> SystemConfig | None:
    if session is None:
        return None
    rows = list(
        session.scalars(
            select(SystemConfig)
            .where(
                SystemConfig.config_key == key,
                func.length(func.trim(SystemConfig.source_reference)) > 0,
                SystemConfig.effective_from <= as_of,
                or_(
                    SystemConfig.effective_to.is_(None),
                    SystemConfig.effective_to >= as_of,
                ),
            )
            .limit(2)
        )
    )
    if len(rows) > 1:
        raise ConfigError(f"Overlapping active calendar versions exist for {key!r} on {as_of}.")
    return rows[0] if rows else None


def _publish_config(
    session: Session | None,
    *,
    config_key: str,
    version: str,
    effective_from: date,
    effective_to: date | None,
    value: dict[str, object],
    source_reference: str,
) -> None:
    if session is None:
        raise ConfigError("A database session is required to publish a calendar.")
    normalized_version = version.strip()
    normalized_source = source_reference.strip()
    if not normalized_version or len(normalized_version) > 32:
        raise ValueError("Calendar version must contain 1 to 32 characters.")
    if not normalized_source:
        raise ValueError("An official calendar source reference is required.")
    if effective_to is not None and effective_to < effective_from:
        raise ValueError("Calendar effective_to must not precede effective_from.")
    if session.in_transaction():
        raise ConfigError("Publishing a calendar requires a clean session.")

    with session.begin():
        existing = session.scalar(select(SystemConfig).where(
            SystemConfig.config_key == config_key,
            SystemConfig.config_version == normalized_version,
        ))
        if existing is not None:
            if (
                existing.effective_from == effective_from
                and existing.effective_to == effective_to
                and existing.value == value
                and existing.source_reference == normalized_source
            ):
                return
            raise ConfigError(f"Calendar version {normalized_version!r} already has different data.")
        overlap_conditions = [
            SystemConfig.config_key == config_key,
            or_(
                SystemConfig.effective_to.is_(None),
                SystemConfig.effective_to >= effective_from,
            ),
        ]
        if effective_to is not None:
            overlap_conditions.append(SystemConfig.effective_from <= effective_to)
        overlap = session.scalar(
            select(SystemConfig.config_id)
            .where(*overlap_conditions)
            .limit(1)
        )
        if overlap is not None:
            raise ConfigError(f"Calendar effective dates overlap an existing version for {config_key}.")
        session.add(
            SystemConfig(
                config_key=config_key,
                config_version=normalized_version,
                value=value,
                effective_from=effective_from,
                effective_to=effective_to,
                source_reference=normalized_source,
            )
        )


def _close_config(
    session: Session | None,
    *,
    config_key: str,
    version: str,
    effective_to: date,
) -> None:
    if session is None:
        raise ConfigError("A database session is required to update a calendar.")
    if session.in_transaction():
        raise ConfigError("Closing a calendar requires a clean session.")
    with session.begin():
        row = session.scalar(
            select(SystemConfig)
            .where(
                SystemConfig.config_key == config_key,
                SystemConfig.config_version == version,
            )
            .with_for_update()
        )
        if row is None:
            raise KeyError(f"Unknown calendar version {version!r}.")
        if effective_to < row.effective_from:
            raise ValueError("Calendar effective_to must not precede effective_from.")
        if row.effective_to is not None and row.effective_to != effective_to:
            raise ConfigError("A closed calendar version cannot be changed.")
        row.effective_to = effective_to


def _calendar_value(
    *,
    coverage_from: date,
    coverage_to: date,
    holidays: frozenset[date],
    make_up_days: frozenset[date],
    non_settlement_days: frozenset[date] = frozenset(),
    trading_days: frozenset[date] = frozenset(),
    settlement_days: frozenset[date] = frozenset(),
    closing_times: Mapping[date, time] = MappingProxyType({}),
    day_provenance: Mapping[date, dict[str, str]] = MappingProxyType({}),
) -> dict[str, object]:
    if type(coverage_from) is not date or type(coverage_to) is not date:
        raise ValueError("Calendar coverage bounds must be dates.")
    if coverage_to < coverage_from:
        raise ValueError("Calendar coverage_to must not precede coverage_from.")
    all_dates = (
        holidays
        | make_up_days
        | non_settlement_days
        | trading_days
        | settlement_days
    )
    if any(type(day) is not date for day in all_dates):
        raise ValueError("Calendar event dates must be date values.")
    if any(day < coverage_from or day > coverage_to for day in all_dates):
        raise ValueError("Calendar event dates must fall within the coverage range.")
    if any(
        type(day) is not date or not isinstance(close, time) or close.tzinfo is not None
        or day < coverage_from or day > coverage_to
        for day, close in closing_times.items()
    ):
        raise ValueError("Calendar closing times must be keyed by dates within coverage.")
    if set(closing_times) - (trading_days | make_up_days | settlement_days):
        raise ValueError("Closing times may only be specified for OPEN dates.")
    if set(closing_times) & (holidays | non_settlement_days):
        raise ValueError("Closed dates cannot have closing times.")
    if set(day_provenance) - all_dates:
        raise ValueError("Calendar provenance must refer to declared dates.")
    value = {
        "coverage_from": coverage_from.isoformat(),
        "coverage_to": coverage_to.isoformat(),
        "holidays": sorted(day.isoformat() for day in holidays),
        "make_up_days": sorted(day.isoformat() for day in make_up_days),
        "non_settlement_days": sorted(day.isoformat() for day in non_settlement_days),
        "trading_days": sorted(day.isoformat() for day in trading_days),
        "settlement_days": sorted(day.isoformat() for day in settlement_days),
        "closing_times": {
            day.isoformat(): close.isoformat()
            for day, close in sorted(closing_times.items())
        },
    }
    if day_provenance:
        value["day_provenance"] = {
            day.isoformat(): dict(details) for day, details in sorted(day_provenance.items())
        }
    return value


def _coverage(row: SystemConfig) -> tuple[date, date]:
    try:
        value = row.value
        start = value["coverage_from"]
        end = value["coverage_to"]
        if not isinstance(start, str) or not isinstance(end, str):
            raise TypeError("Calendar coverage bounds must be ISO date strings.")
        coverage_from = date.fromisoformat(start)
        coverage_to = date.fromisoformat(end)
    except (KeyError, TypeError, ValueError) as exc:
        raise ConfigError(f"Calendar {row.config_version!r} has invalid coverage bounds.") from exc
    if coverage_to < coverage_from:
        raise ConfigError(f"Calendar {row.config_version!r} has inverted coverage bounds.")
    return coverage_from, coverage_to


def _date_set(row: SystemConfig, field: str) -> frozenset[date]:
    values = row.value.get(field, [])
    if not isinstance(values, list):
        raise ConfigError(f"Calendar {row.config_version!r} has an invalid {field} list.")
    try:
        parsed = frozenset(date.fromisoformat(value) for value in values)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"Calendar {row.config_version!r} has invalid dates in {field}.") from exc
    if len(parsed) != len(values):
        raise ConfigError(f"Calendar {row.config_version!r} has duplicate dates in {field}.")
    coverage_from, coverage_to = _coverage(row)
    if any(day < coverage_from or day > coverage_to for day in parsed):
        raise ConfigError(f"Calendar {row.config_version!r} has {field} outside its coverage.")
    return parsed


def _closing_times(row: SystemConfig, open_days: frozenset[date]) -> Mapping[date, time]:
    raw = row.value.get("closing_times", {})
    if not isinstance(raw, dict):
        raise ConfigError(f"Calendar {row.config_version!r} has invalid closing_times.")
    result: dict[date, time] = {}
    for raw_day, raw_time in raw.items():
        try:
            day = date.fromisoformat(raw_day)
            close = time.fromisoformat(raw_time)
        except (TypeError, ValueError) as exc:
            raise ConfigError(
                f"Calendar {row.config_version!r} has an invalid closing-time row."
            ) from exc
        if close.tzinfo is not None:
            raise ConfigError(f"Calendar {row.config_version!r} requires local closing times.")
        result[day] = close
    coverage_from, coverage_to = _coverage(row)
    if (
        any(day < coverage_from or day > coverage_to for day in result)
        or set(result) - open_days
    ):
        raise ConfigError(f"Calendar {row.config_version!r} has closing times outside OPEN dates.")
    return MappingProxyType(result)


class CalendarService:
    """Central database-backed calendar facade shared by trading and settlement logic."""

    _CSV_FIELDS = frozenset({
        "calendar_type", "exchange", "version", "effective_from", "effective_to",
        "coverage_from", "coverage_to", "date", "status", "closing_time",
        "source_reference",
    })

    def __init__(
        self, session: Session | None, *, settlement_config_key: str = SettlementCalendarManager.CONFIG_KEY
    ) -> None:
        self._trading = ExchangeTradingCalendarManager(session)
        self._settlement = SettlementCalendarManager(session, config_key=settlement_config_key)

    def trading_calendar(self, exchange: str, *, as_of: date) -> TradingCalendar | None:
        return self._trading.active_calendar(exchange, as_of=as_of)

    def settlement_calendar(self, *, as_of: date) -> SettlementCalendar | None:
        return self._settlement.active_calendar(as_of=as_of)

    def is_trading_day(self, exchange: str, day: date) -> bool | None:
        calendar = self.trading_calendar(exchange, as_of=day)
        return calendar.is_trading_day(day) if calendar is not None else None

    def is_settlement_day(self, day: date) -> bool | None:
        calendar = self.settlement_calendar(as_of=day)
        return calendar.is_settlement_day(day) if calendar is not None else None

    def settlement_date(self, trade_date: date, business_days: int) -> date | None:
        if business_days < 0:
            raise ValueError("Settlement cycle cannot be negative.")
        calendar = self.settlement_calendar(as_of=trade_date)
        return calendar.due_date(trade_date, business_days) if calendar else None

    def iter_trading_dates(self, start: date, end: date):
        """Yield union exchange-open dates from one bounded config query.

        Raises ConfigError when any exchange calendar/version coverage is missing;
        it never infers weekdays. Runtime is O(D * E), memory O(C), where D is
        covered dates, E is the three exchanges and C is the loaded calendar rows.
        """
        if end < start:
            raise ValueError("Calendar date range is inverted.")
        exchanges = ("HOSE", "HNX", "UPCOM")
        keys = [ExchangeTradingCalendarManager.CONFIG_KEY_PREFIX + code for code in exchanges
                if code != CONFIG_CALENDAR_EXCHANGE]
        rows = list(
            self._trading._session.scalars(
                select(SystemConfig).where(
                    SystemConfig.config_key.in_(keys),
                    func.length(func.trim(SystemConfig.source_reference)) > 0,
                    SystemConfig.effective_from <= end,
                    or_(SystemConfig.effective_to.is_(None), SystemConfig.effective_to >= start),
                )
            )
        ) if self._trading._session is not None else []
        prepared: dict[str, list[tuple[SystemConfig, date, date, frozenset[date], frozenset[date], frozenset[date]]]] = {
            code: [] for code in exchanges
        }
        for row in rows:
            code = row.config_key.removeprefix(ExchangeTradingCalendarManager.CONFIG_KEY_PREFIX)
            coverage_start, coverage_end = _coverage(row)
            prepared[code].append(
                (
                    row,
                    coverage_start,
                    coverage_end,
                    _date_set(row, "trading_days"),
                    _date_set(row, "make_up_days"),
                    _date_set(row, "holidays"),
                )
            )
        for day_offset in range((end - start).days + 1):
            day = start + timedelta(days=day_offset)
            open_on_any_exchange = False
            for exchange in exchanges:
                if exchange == CONFIG_CALENDAR_EXCHANGE:
                    shared = config_trading_calendar(day)
                    state = shared.is_trading_day(day) if shared is not None else None
                    if state is None:
                        raise ConfigError(f"NEEDS_CALENDAR: {exchange} on {day}.")
                    open_on_any_exchange = open_on_any_exchange or state
                    continue
                active = [
                    config for config in prepared[exchange]
                    if config[0].effective_from <= day
                    and (config[0].effective_to is None or config[0].effective_to >= day)
                ]
                if len(active) != 1:
                    raise ConfigError(f"NEEDS_CALENDAR: {exchange} on {day}.")
                _, coverage_start, coverage_end, trading_days, make_up_days, holidays = active[0]
                if not coverage_start <= day <= coverage_end:
                    raise ConfigError(f"NEEDS_CALENDAR: {exchange} coverage on {day}.")
                if day in trading_days or day in make_up_days:
                    open_on_any_exchange = True
                elif day not in holidays:
                    raise ConfigError(f"NEEDS_CALENDAR: {exchange} day state on {day}.")
            if open_on_any_exchange:
                yield day

    def publish_settlement_calendar(self, **calendar: object) -> SettlementCalendar:
        return self._settlement.publish(**calendar)

    def close_settlement_calendar(self, *, version: str, effective_to: date) -> None:
        self._settlement.close(version=version, effective_to=effective_to)

    def import_csv_file(self, path: str | Path) -> TradingCalendar | SettlementCalendar:
        """Import explicit dates for one official version; missing dates stay unknown."""
        content = Path(path).read_text(encoding="utf-8-sig")
        return self.import_csv_text(content)

    def import_csv_text(self, content: str) -> TradingCalendar | SettlementCalendar:
        """Use the same CSV contract for a file or an in-memory seed segment."""
        reader = csv.DictReader(io.StringIO(content))
        if reader.fieldnames is None or not self._CSV_FIELDS.issubset(reader.fieldnames):
            raise ValueError(f"Calendar CSV requires columns: {', '.join(sorted(self._CSV_FIELDS))}.")
        rows = list(reader)
        if not rows:
            raise ValueError("Calendar CSV contains no day rows.")
        metadata_fields = (
            "calendar_type", "exchange", "version", "effective_from", "effective_to",
            "coverage_from", "coverage_to", "source_reference",
        )
        first = {key: (rows[0].get(key) or "").strip() for key in metadata_fields}
        if any(
            {key: (row.get(key) or "").strip() for key in metadata_fields} != first
            for row in rows
        ):
            raise ValueError("One CSV import must contain exactly one calendar version.")
        kind = first["calendar_type"].upper()
        exchange = first["exchange"].upper()
        effective_from = date.fromisoformat(first["effective_from"])
        effective_to = date.fromisoformat(first["effective_to"]) if first["effective_to"] else None
        coverage_from = date.fromisoformat(first["coverage_from"])
        coverage_to = date.fromisoformat(first["coverage_to"])
        if not first["source_reference"]:
            raise ValueError("An official calendar source reference is required.")
        states: dict[date, tuple[str, time | None]] = {}
        make_up_days: set[date] = set()
        provenance: dict[date, dict[str, str]] = {}
        for row in rows:
            day = date.fromisoformat((row.get("date") or "").strip())
            status = (row.get("status") or "").strip().upper()
            if status not in {"OPEN", "CLOSED"}:
                raise ValueError("Calendar status must be OPEN or CLOSED.")
            raw_close = (row.get("closing_time") or "").strip()
            close = time.fromisoformat(raw_close) if raw_close else None
            if status == "OPEN" and kind == "TRADING" and close is None:
                raise ValueError(f"OPEN trading date {day} requires closing_time.")
            if status == "CLOSED" and close is not None:
                raise ValueError(f"CLOSED date {day} must not specify closing_time.")
            if day in states:
                raise ValueError(f"Duplicate calendar date {day}.")
            states[day] = (status, close)
            basis = (row.get("day_basis") or "").strip()
            sources = (row.get("source_ids") or "").strip()
            if basis or sources:
                if not basis or not sources:
                    raise ValueError("Calendar day provenance requires both basis and source_ids.")
                provenance[day] = {"basis": basis, "source_ids": sources}
            make_up = (row.get("make_up_day") or "").strip().upper()
            if make_up not in {"", "TRUE", "FALSE"}:
                raise ValueError("make_up_day must be TRUE, FALSE or blank.")
            if make_up == "TRUE":
                if kind == "TRADING" and status == "CLOSED":
                    raise ValueError("A trading make-up day must be explicitly OPEN.")
                make_up_days.add(day)
        open_days = frozenset(day for day, (state, _) in states.items() if state == "OPEN")
        closed_days = frozenset(states) - open_days
        closes = {day: close for day, (state, close) in states.items()
                  if state == "OPEN" and close is not None}
        if kind == "TRADING" and exchange in {"HOSE", "HNX", "UPCOM"}:
            return self._trading.publish(
                exchange=exchange,
                version=first["version"],
                effective_from=effective_from,
                effective_to=effective_to,
                coverage_from=coverage_from,
                coverage_to=coverage_to,
                holidays=closed_days,
                make_up_days=frozenset(make_up_days),
                trading_days=open_days,
                closing_times=closes,
                source_reference=first["source_reference"],
            )
        if kind == "SETTLEMENT" and exchange == "VSDC":
            return self._settlement.publish(
                version=first["version"],
                effective_from=effective_from,
                effective_to=effective_to,
                coverage_from=coverage_from,
                coverage_to=coverage_to,
                holidays=frozenset(),
                make_up_days=frozenset(make_up_days),
                non_settlement_days=closed_days,
                settlement_days=open_days,
                source_reference=first["source_reference"],
                closing_times=closes,
                day_provenance=provenance,
            )
        raise ValueError("calendar_type/exchange must be TRADING with HOSE/HNX/UPCOM or SETTLEMENT with VSDC.")


def _source_reference(row: SystemConfig) -> str:
    if not row.source_reference or not row.source_reference.strip():
        raise ConfigError(f"Calendar {row.config_version!r} has no official source reference.")
    return row.source_reference
