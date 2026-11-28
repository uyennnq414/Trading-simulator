"""Offline, insert-only configuration seed; never migrate or rewrite business data.

Run with the project interpreter: python -m trading_simulator.data.ingestion.business_config_seed
The compact manifest retains source provenance; setup only creates dates from
the local Vietnam installation date forward. A missing operational day remains
NEEDS_CALENDAR. Exit 2 means partial coverage/conflicting existing configuration;
independent successful imports remain committed. Exit 1 means the seed could not run.
"""

import argparse
import csv
import io
import json
import sqlite3
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import or_, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from trading_simulator.config.settings import ConfigError, PROJECT_ROOT, get_settings
from trading_simulator.core.exchange.exchange_rule_engine import ExchangeRuleEngine
from trading_simulator.data.database.models import Security, SystemConfig
from trading_simulator.data.ingestion.historical_data_loader import (
    BUSINESS_ZONE, DEMO_DAYS, HistoricalDataLoader,
)
from trading_simulator.finance.policies.trading_calendar import (
    CalendarService, ExchangeTradingCalendarManager, SettlementCalendarManager,
)


_DAY = timedelta(days=1)
_SEED_FOLDER = PROJECT_ROOT / "data_sample" / "exchange_rules"
_MANIFEST = "business_seed_2026.json"
_HISTORICAL_RULES = "hose_historical_demo_2026_11.json"
_CSV_FIELDS = (
    "calendar_type", "exchange", "version", "effective_from", "effective_to",
    "coverage_from", "coverage_to", "date", "status", "closing_time",
    "source_reference", "make_up_day", "day_basis", "source_ids",
)


def _asset(name: str) -> Path:
    path = (_SEED_FOLDER / name).resolve()
    if path.parent != _SEED_FOLDER.resolve() or not path.is_file():
        raise ValueError("Seed asset must be a file in data_sample/exchange_rules.")
    return path


def _date_ranges(days: list[date]) -> list[dict[str, str]]:
    """Compress already sorted dates in O(D) time, O(number of ranges) memory."""
    result: list[dict[str, str]] = []
    for day in days:
        if result and date.fromisoformat(result[-1]["end"]) + _DAY == day:
            result[-1]["end"] = day.isoformat()
        else:
            result.append({"start": day.isoformat(), "end": day.isoformat()})
    return result


def _calendar_rows(spec: dict, operational_from: date) -> list[dict[str, str]]:
    """Expand only the approved operational window; no historical day files."""
    start = max(date.fromisoformat(spec["effective_from"]), operational_from)
    end = date.fromisoformat(spec["effective_to"])
    exceptions = spec.get("exceptions", {})
    result: list[dict[str, str]] = []
    for offset in range(max(0, (end - start).days + 1)):
        day = start + _DAY * offset
        raw = day.isoformat()
        exception = exceptions.get(raw)
        if exception is None:
            status = "OPEN" if day.weekday() in spec["open_weekdays"] else "CLOSED"
            basis = spec["standard_basis"][status]
            source_ids = ";".join(spec["source_ids"])
        else:
            status = exception["status"]
            basis = exception["basis"]
            source_ids = ";".join(exception["source_ids"])
        if status not in {"OPEN", "CLOSED"} or not source_ids:
            raise ValueError("Invalid calendar seed state or provenance.")
        result.append({
            "calendar_type": spec["calendar_type"], "exchange": spec["exchange"],
            "version": spec["version"], "effective_from": spec["effective_from"],
            "effective_to": spec["effective_to"], "coverage_from": spec["effective_from"],
            "coverage_to": spec["effective_to"], "date": raw, "status": status,
            "closing_time": spec.get("closing_time", "") if status == "OPEN" else "",
            "source_reference": spec["source_reference"],
            "make_up_day": "FALSE", "day_basis": basis, "source_ids": source_ids,
        })
    return result


def _csv_segment(fields, rows, start: date, end: date, operational_from: date) -> str:
    """Keep forward coverage for T+2 across effective-version boundaries."""
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=fields, lineterminator="\n")
    writer.writeheader()
    version = f"{rows[0]['version']}-{start:%m%d}-{end:%m%d}"
    if len(version) > 32:
        raise ValueError("Segment version exceeds the existing 32-character contract.")
    writer.writerows(
        {**row, "effective_from": start.isoformat(), "effective_to": end.isoformat(),
         "coverage_from": operational_from.isoformat(), "version": version}
        for row in rows
        if date.fromisoformat(row["date"]) >= operational_from
    )
    return stream.getvalue()


def _states(value: dict, kind: str) -> tuple[dict[date, str], dict]:
    opened = "trading_days" if kind == "TRADING" else "settlement_days"
    result = {date.fromisoformat(day): "OPEN" for day in value.get(opened, [])}
    if kind == "TRADING":
        result.update({date.fromisoformat(day): "OPEN" for day in value.get("make_up_days", [])})
    for field in ("holidays", "non_settlement_days"):
        for raw in value.get(field, []):
            day = date.fromisoformat(raw)
            if day in result:
                raise ValueError("Conflicting existing calendar day states.")
            result[day] = "CLOSED"
    return result, value.get("closing_times", {})


def _seed_calendar(engine, spec: dict, *, operational_from: date) -> dict:
    """One config SELECT and one transaction per calendar, never per-day SQL.

    O(D + K log K) preparation/reporting for D dates and K effective versions;
    O(D + K) RAM. Serialization/import is O(G * D) for G uncovered intervals,
    retaining forward coverage for T+2 (G <= K + 1). Each interval uses the
    existing importer (two indexed
    conflict lookups and one INSERT). No history, obligations or accounts are read.
    BEGIN IMMEDIATE serializes overlapping seed runs; imports join the outer
    transaction so a failure rolls back every new interval for this calendar.
    """
    kind, exchange = spec["calendar_type"], spec["exchange"]
    asset_start, end = date.fromisoformat(spec["effective_from"]), date.fromisoformat(spec["effective_to"])
    if end < asset_start or asset_start.year != end.year:
        raise ValueError("An annual seed must have a bounded effective year.")
    start = max(asset_start, operational_from)
    if start > end:
        return {"calendar": f"{kind}/{exchange}", "status": "NEEDS_CALENDAR",
                "reason": "NO_OPERATIONAL_CALENDAR_COVERAGE", "operational_from": operational_from.isoformat()}
    rows = _calendar_rows(spec, operational_from)
    key = ("exchange_trading_calendar:" + exchange if kind == "TRADING"
           else SettlementCalendarManager.STANDARD_CONFIG_KEY)
    expected = {date.fromisoformat(row["date"]): row["status"] for row in rows}
    if len(expected) != len(rows):
        raise ValueError("Calendar seed contains duplicate dates.")
    if set(expected.values()) - {"OPEN", "CLOSED"}:
        raise ValueError("Calendar seed contains an unknown state.")
    expected_closes = {row["date"]: row["closing_time"] for row in rows if row["closing_time"]}
    days = [start + _DAY * offset for offset in range((end - start).days + 1)]
    missing_source = [day for day in days if day not in expected]
    report = {
        "calendar": f"{kind}/{exchange}", "inserted_versions": [],
        "preserved_versions": [], "status": "COMPLETE",
        "operational_from": start.isoformat(),
        "source_missing_dates": _date_ranges(missing_source),
        "existing_missing_dates": [], "existing_conflict_dates": [],
    }
    with engine.begin() as connection:
        # Service-owned Session.begin() joins, but cannot commit this connection.
        with Session(bind=connection, join_transaction_mode="rollback_only", expire_on_commit=False) as session:
            with session.begin():
                existing = list(session.scalars(select(SystemConfig).where(
                    SystemConfig.config_key == key,
                    SystemConfig.effective_from <= end,
                    or_(SystemConfig.effective_to.is_(None), SystemConfig.effective_to >= start),
                ).order_by(SystemConfig.effective_from)))
            gaps = []
            cursor = start
            previous_end = None
            missing_existing: list[date] = []
            conflicting: list[date] = []
            for row in existing:
                lo = max(start, row.effective_from)
                hi = min(end, row.effective_to or end)
                if previous_end is not None and lo <= previous_end:
                    raise ConfigError(f"Overlapping existing calendar versions: {exchange}.")
                previous_end = hi
                if cursor < lo:
                    gaps.append((cursor, lo - _DAY))
                cursor = hi + _DAY
                report["preserved_versions"].append(row.config_version)
                # Inspect existing coverage in memory, without extending or closing it.
                try:
                    states, closes = _states(row.value, kind)
                    coverage_start = date.fromisoformat(row.value["coverage_from"])
                    coverage_end = date.fromisoformat(row.value["coverage_to"])
                    if not row.source_reference or not row.source_reference.strip():
                        raise ValueError("Existing calendar has no source.")
                except (TypeError, ValueError, KeyError, AttributeError):
                    states, closes = {}, {}
                    coverage_start, coverage_end = start, end
                for offset in range((hi - lo).days + 1):
                    day = lo + _DAY * offset
                    state = states.get(day) if coverage_start <= day <= coverage_end else None
                    if state is None:
                        missing_existing.append(day)
                    elif day in expected and state != expected[day]:
                        conflicting.append(day)
                    elif kind == "TRADING" and state == "OPEN":
                        close = closes.get(day.isoformat())
                        wanted = expected_closes.get(day.isoformat())
                        if close is None:
                            missing_existing.append(day)
                        elif wanted and close not in {wanted, wanted + ":00"}:
                            conflicting.append(day)
            if cursor <= end:
                gaps.append((cursor, end))
            for lo, hi in gaps:
                calendar = CalendarService(session, settlement_config_key=key if kind == "SETTLEMENT"
                                           else SettlementCalendarManager.CONFIG_KEY).import_csv_text(
                    _csv_segment(_CSV_FIELDS, rows, lo, hi, start)
                )
                report["inserted_versions"].append(calendar.version)
            report["existing_missing_dates"] = _date_ranges(missing_existing)
            report["existing_conflict_dates"] = _date_ranges(conflicting)
    if missing_source or missing_existing or conflicting:
        report["status"] = "NEEDS_CALENDAR"
    return report


def _day_candidates(loader: HistoricalDataLoader, day: date, partition: Path, candidates: dict, conflicts: set) -> bool:
    """Collect HOSE equities of the day's dated VN30 basket from the archive's own static rows."""
    symbols, _ = loader.demo_membership(day)
    if not symbols:
        return False
    cutoff = datetime.combine(day, time(15), BUSINESS_ZONE)
    for row in loader.day_rows("static", day, identities=symbols, as_of=cutoff):
        symbol = row["symbol"]
        name = row.get("stock_name")
        if row.get("stock_type") not in ("ST", "EQUITY"):
            if row.get("stock_type"):
                conflicts.add(symbol)
            continue
        if isinstance(name, str) and name.strip():
            candidates[symbol] = {
                "symbol": symbol, "name": name.strip()[:256], "exchange": "HOSE",
                "security_type": "EQUITY", "is_active": True,
                "source_reference": f"SIMULATED_VN30_COHORT:{partition.name}:static:{row['id']}",
            }
    return True


def register_historical_day(session_factory, day: date, loader: HistoricalDataLoader | None = None) -> dict:
    """Insert-only registration of the selected day's VN30 equities (published collector days included).

    Existing Security rows are never updated; a symbol whose archive type is not an equity is skipped.
    No rules or calendars are created here: trading on a day without sourced rules/calendar stays blocked.
    """
    loader = loader or HistoricalDataLoader()
    candidates: dict = {}
    conflicts: set = set()
    for partition_day, partition in loader.legacy_files(day):
        _day_candidates(loader, partition_day, partition, candidates, conflicts)
    for symbol in conflicts:
        candidates.pop(symbol, None)
    if not candidates:
        return {"securities_inserted": 0, "security_conflicts": sorted(conflicts)}
    with session_factory() as session, session.begin():
        inserted = session.execute(
            sqlite_insert(Security.__table__).on_conflict_do_nothing(index_elements=["symbol"]),
            list(candidates.values()),
        ).rowcount
    return {"securities_inserted": inserted, "security_conflicts": sorted(conflicts)}


def _seed_historical_demo(engine, manifest: dict) -> dict:
    """Import the bounded VN30 demo and preserve pre-existing security records/calendars."""
    loader = HistoricalDataLoader()
    candidates = {}
    conflicts = set()
    available_days = set()
    for day, partition in loader.legacy_files():
        if day not in DEMO_DAYS:
            continue
        if _day_candidates(loader, day, partition, candidates, conflicts):
            available_days.add(day)
    if not candidates:
        raise ValueError("No dated HOSE VN30 simulation equities were found.")
    for symbol in conflicts:
        candidates.pop(symbol, None)

    with engine.begin() as connection:
        with Session(bind=connection, join_transaction_mode="rollback_only") as session:
            rules = ExchangeRuleEngine(session).import_json_file(_asset(_HISTORICAL_RULES))
            with session.begin():
                inserted = session.execute(
                    sqlite_insert(Security.__table__).on_conflict_do_nothing(index_elements=["symbol"]),
                    list(candidates.values()),
                ).rowcount if candidates else 0
                preserved = set(session.scalars(select(Security.symbol).where(
                    Security.symbol.in_(candidates),
                    Security.is_active.is_(True), Security.exchange == "HOSE", Security.security_type == "EQUITY",
                )))
            with session.begin():
                calendar = CalendarService(session)
                no_trading = [day.isoformat() for day in DEMO_DAYS if not (
                    (record := calendar.trading_calendar("HOSE", as_of=day)) is not None
                    and record.close_at(day) is not None
                )]
                due = {day.isoformat(): calendar.settlement_date(day, 2) for day in DEMO_DAYS}
                has_trading_version = session.scalar(select(SystemConfig.config_id).where(
                    SystemConfig.config_key == "exchange_trading_calendar:HOSE",
                    SystemConfig.effective_from <= DEMO_DAYS[-1],
                    or_(SystemConfig.effective_to.is_(None), SystemConfig.effective_to >= DEMO_DAYS[0]),
                ).limit(1)) is not None
                has_standard_version = session.scalar(select(SystemConfig.config_id).where(
                    SystemConfig.config_key == SettlementCalendarManager.STANDARD_CONFIG_KEY,
                    SystemConfig.effective_from <= DEMO_DAYS[-1],
                    or_(SystemConfig.effective_to.is_(None), SystemConfig.effective_to >= DEMO_DAYS[0]),
                ).limit(1)) is not None
            if not has_trading_version:
                ExchangeTradingCalendarManager(session).publish(
                    exchange="HOSE", version="HOSE-DEMO-CAL-2026-11",
                    effective_from=DEMO_DAYS[0], effective_to=date(2026, 11, 19),
                    coverage_from=DEMO_DAYS[0], coverage_to=date(2026, 11, 19),
                    holidays=frozenset(), make_up_days=frozenset(), trading_days=frozenset(available_days),
                    closing_times={day: time(15) for day in available_days},
                    source_reference="SIMULATED_RULE_POLICY: DATED_HOSE_DEMO_ARCHIVES",
                )
                no_trading = [day.isoformat() for day in DEMO_DAYS if day not in available_days]
            if not has_standard_version:
                base = next(
                    spec for spec in manifest["calendars"] if spec["calendar_type"] == "SETTLEMENT"
                )
                start, end = DEMO_DAYS[0], date(2026, 11, 19)
                spec = {
                    **base, "version": "DEMO-VSDC26",
                    "effective_from": start.isoformat(), "effective_to": end.isoformat(),
                }
                rows = _calendar_rows(spec, start)
                CalendarService(
                    session, settlement_config_key=SettlementCalendarManager.STANDARD_CONFIG_KEY,
                ).import_csv_text(_csv_segment(_CSV_FIELDS, rows, start, end, start))
                with session.begin():
                    due = {day.isoformat(): CalendarService(session).settlement_date(day, 2) for day in DEMO_DAYS}
    return {
        "rules_inserted": rules, "securities_inserted": inserted, "securities_available": len(preserved),
        "security_conflicts": sorted((set(candidates) - preserved) | conflicts),
        "missing_trading_dates": no_trading, "settlement_due_dates": due,
    }


def main() -> int:
    """No network, schema DDL, UPDATE or DELETE; output contains config metadata only."""
    try:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--historical-demo", action="store_true", help="Seed the six offline HOSE simulation dates.")
        args = parser.parse_args()
        manifest = json.loads(_asset(_MANIFEST).read_text(encoding="utf-8"))
        database = get_settings().database_path.resolve()
        if not database.is_file():
            print("BLOCKED: DATABASE_NOT_INITIALIZED; seed does not create or migrate SQLite.")
            return 1
        with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as connection:
            revisions = [row[0] for row in connection.execute("SELECT version_num FROM alembic_version")]
        supported = {"0029_scoped_liquidity", "0030_order_view_notification_state"} if args.historical_demo else {
            manifest["required_revision"], "0028_market_display_cache", "0029_scoped_liquidity", "0030_order_view_notification_state",
        }
        if len(revisions) != 1 or revisions[0] not in supported:
            print("BLOCKED: DATABASE_REVISION_MISMATCH; no data changed.")
            return 1

        # Delay engine creation until the existing file and revision are confirmed.
        from trading_simulator.data.database.connection import engine

        if args.historical_demo:
            result = _seed_historical_demo(engine, manifest)
            print(json.dumps(result, default=str, ensure_ascii=True))
            return 2 if result["missing_trading_dates"] or not all(result["settlement_due_dates"].values()) else 0

        operational_from = datetime.now(ZoneInfo("Asia/Ho_Chi_Minh")).date()
        report = {"seed_version": manifest["version"],
                  "operational_from": operational_from.isoformat(),
                  "rules": {}, "calendars": []}
        incomplete = False
        try:
            with Session(engine) as session:
                added = ExchangeRuleEngine(session).import_json_file(_asset(manifest["rules_file"]))
            report["rules"] = {"status": "COMPLETE", "inserted": added, "total": 15}
        except (ConfigError, ValueError) as exc:
            incomplete = True
            report["rules"] = {"status": "BLOCKED", "reason": str(exc)}
        for spec in manifest["calendars"]:
            try:
                result = _seed_calendar(engine, spec, operational_from=operational_from)
            except (ConfigError, ValueError) as exc:
                result = {"calendar": f"{spec['calendar_type']}/{spec['exchange']}",
                          "status": "BLOCKED", "reason": str(exc)}
            report["calendars"].append(result)
            incomplete |= result["status"] != "COMPLETE"
        report["status"] = "PARTIAL" if incomplete else "COMPLETE"
        report["settlement_completion_time"] = "UNAVAILABLE_NOT_SEEDED"
        print(json.dumps(report, ensure_ascii=True, indent=2))
        return 2 if incomplete else 0
    except Exception as exc:
        # Avoid exception payloads from DB/environment libraries in user-facing output.
        print(f"BLOCKED: SEED_FAILED ({type(exc).__name__}); existing configuration is preserved.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
