import asyncio
import csv
import hashlib
import heapq
import logging
import json
import re
import sqlite3
from collections import defaultdict
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from itertools import groupby, islice
from pathlib import Path
from time import monotonic
from zoneinfo import ZoneInfo
from trading_simulator.data.database.write_gate import write_gate

DATA_DIRECTORY = Path(__file__).resolve().parents[4] / "data" / "market_data"
BUSINESS_ZONE = ZoneInfo("Asia/Ho_Chi_Minh")
HISTORICAL_SOURCE = "SQLITE_HISTORICAL"
CONSERVATIVE_VISIBLE_DEPTH_SIMULATION = "CONSERVATIVE_VISIBLE_DEPTH_SIMULATION"  # chính sách cũ, không còn dùng
HISTORICAL_LIQUIDITY_POLICY = "VISIBLE_DEPTH_SNAPSHOT_AND_TRADE_THROUGH"
HISTORICAL_QUOTE_UNIT_BASIS = "USER_CONFIRMED_CONVENTION"
INDEX_CODES = ("VNINDEX", "VN30")
BATCH_SIZE = 512
# Six packaged demo days (data/market_data/*.sqlite). Kept for reference and reporting only: playback, display and
# matching no longer gate on this list. Further days are discovered from the published provider directories below.
DEMO_DAYS = tuple(date(2026, 11, day) for day in (9, 10, 11, 12, 13, 17))
# Days published by the optional collector (scripts collect.py), one provider per day. Files appear here only after
# the collector finished writing and the publish checks passed; the copy is atomic and never overwritten.
PUBLISHED_PROVIDERS = ("SSI", "NEO")
_FILE = re.compile(r"(\d{4}-\d{2}-\d{2})(?:_supplement[^/\\]*)?\.sqlite\Z")
_SYMBOL = re.compile(r"[A-Z0-9]{1,16}\Z")
_BAND_FIELDS = ("floor_price", "ref_price", "ceiling_price")
_REST_BAND_FIELDS = dict(zip(_BAND_FIELDS, ("floor", "refPrice", "ceiling")))
_LEGACY = {
    "quote": ("QUOTE", "symbol", "id,ts_ms,ts,src,symbol,session,bid_price1,bid_vol1,bid_price2,bid_vol2,bid_price3,bid_vol3,ask_price1,ask_vol1,ask_price2,ask_vol2,ask_price3,ask_vol3,last_price,last_vol,total_vol,total_val,avg_price,open_price,high_price,low_price,total_bid_qtty,total_ask_qtty,partial,price_unit,quantity_unit"),
    "trade": ("TRADE", "symbol", "id,ts_ms,ts,src,symbol,t,price,qty,total_vol"),
    "static": ("MARKET_MASTER", "symbol", "id,ts_ms,ts,src,symbol,stock_name,exchange_code,stock_type,trading_date,trading_status,stock_status,ref_price,ceiling_price,floor_price"),
    "idx": ("INDEX", "index_code", "id,ts_ms,ts,src,index_code,index_time,value,change,pct_change,total_vol,total_val,market_status"),
    "session": ("MARKET_FLAG", "market_code", "id,ts_ms,ts,src,market_code,status,raw_status,session_time"),
}


_SQLITE_HEADER = b"SQLite format 3\x00"
_REPORTED_BAD_FILES: set[str] = set()


def _sqlite_file(path: Path) -> bool:
    """A damaged or half-written archive (empty, not SQLite) is skipped instead of stopping the API; logged once."""
    try:
        with path.open("rb") as handle:
            ok = handle.read(len(_SQLITE_HEADER)) == _SQLITE_HEADER
    except OSError:
        ok = False
    if not ok and str(path) not in _REPORTED_BAD_FILES:
        _REPORTED_BAD_FILES.add(str(path))
        logging.getLogger(__name__).warning("HISTORICAL_ARCHIVE_UNREADABLE: bỏ qua %s (không phải file SQLite hợp lệ)", path.name)
    return ok


@contextmanager
def read_database(path: Path):
    """Read committed SQLite rows without modifying or converting the source."""
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA temp_store=FILE")
        yield db


def columns(db: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in db.execute("SELECT name FROM pragma_table_info(?)", (table,))}


def _checked_table(db: sqlite3.Connection, table: str, fields: str) -> bool:
    return set(fields.split(",")).issubset(columns(db, table))


def _batches(cursor):
    while rows := cursor.fetchmany(BATCH_SIZE):
        yield from rows


def _receipt_time(event: dict) -> datetime:
    if event.get("received_at"):
        return datetime.fromisoformat(event["received_at"]).astimezone(UTC)
    return datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=event["ts_ms"])


def _ceil_milliseconds(at: datetime) -> int:
    delta = at - datetime(1970, 1, 1, tzinfo=UTC)
    return (delta.days * 86400 + delta.seconds) * 1000 + (delta.microseconds + 999) // 1000


def _projection(db, table, identity, fields, alias=""):
    actual = columns(db, table)
    required = {"id", "ts_ms", "ts", identity}
    if table == "static":
        required |= {"exchange_code", "trading_date", "src"}
    if table == "quote":
        required.add("src")
    if not required <= actual:
        return None
    return ",".join(
        f"{alias}{field}" if field in actual else f"NULL AS {field}" for field in fields.split(",")
    )


def _stock_filters(table, day, at, alias=""):
    if table == "static":
        not_eod = f" AND lower({alias}src) != 'eod'" if at.astimezone(BUSINESS_ZONE).time() < time(15) else ""
        return (
            f" AND {alias}exchange_code='HOSE' AND {alias}trading_date IN (?,?,?){not_eod}",
            (day.isoformat(), day.strftime("%d/%m/%Y"), day.strftime("%Y/%m/%d")),
        )
    if table == "quote" and at.astimezone(BUSINESS_ZONE).time() < time(15):
        return f" AND lower({alias}src) != 'eod'", ()
    return "", ()


def _decimal_text(value) -> str | None:
    try:
        number = Decimal(str(value))
    except (TypeError, ValueError, InvalidOperation):
        return None
    return str(number) if number.is_finite() else None


def _payload_date(value: str) -> date:
    text = value.strip().split("T", 1)[0].split(" ", 1)[0]
    if len(text) == 10 and text[2] == "/" and text[5] == "/":
        return datetime.strptime(text, "%d/%m/%Y").date()
    return date.fromisoformat(text.replace("/", "-"))


def _positive_price(value) -> str | None:
    price = _decimal_text(value)
    return price if price is not None and Decimal(price) > 0 else None


def _quantity(value) -> int | None:
    quantity = _decimal_text(value)
    if quantity is None:
        return None
    number = Decimal(quantity)
    return int(number) if number >= 0 and number == number.to_integral_value() else None


def _depth(row: dict, side: str) -> list[dict]:
    levels = []
    for level in range(1, 4):
        price = _decimal_text(row.get(f"{side}_price{level}"))
        quantity = row.get(f"{side}_vol{level}")
        if price is not None and Decimal(price) > 0 and type(quantity) is int and quantity > 0:
            levels.append({"price": price, "quantity": quantity})
    return sorted(levels, key=lambda item: Decimal(item["price"]), reverse=side == "bid")


def _raw_depth(levels, *, bid: bool) -> list[dict]:
    if not isinstance(levels, list):
        return []
    valid = []
    for item in levels:
        if not isinstance(item, list) or len(item) != 2:
            continue
        price, quantity = _decimal_text(item[0]), _decimal_text(item[1])
        if price is None or quantity is None:
            continue
        volume = Decimal(quantity)
        if Decimal(price) > 0 and volume > 0 and volume == volume.to_integral_value():
            valid.append({"price": price, "quantity": int(volume)})
    return sorted(valid, key=lambda item: Decimal(item["price"]), reverse=bid)


class HistoricalDataLoader:
    """Read day-partitioned SSI archives and enforce point-in-time visibility."""

    def __init__(self, directory: Path = DATA_DIRECTORY) -> None:
        self.directory = directory

    def rows(self, path: Path) -> Iterator[dict[str, str]]:
        with path.open("r", encoding="utf-8-sig", newline="") as source:
            yield from csv.DictReader(source)

    def directories(self) -> tuple[Path, ...]:
        """Packaged demo directory first, then published provider directories (relative to ``directory``)."""
        return (self.directory, *(self.directory / name for name in PUBLISHED_PROVIDERS))

    def files(self) -> Iterator[tuple[date, Path]]:
        """Day and supplement archives. A file name seen in an earlier directory wins; later duplicates are ignored.

        Only names matching ``YYYY-MM-DD[_supplement*].sqlite`` are read, so temporary publish files
        (``*.sqlite.partial``) and the collector's working directory (``data/collector``) are never opened.
        """
        seen: set[str] = set()
        for directory in self.directories():
            if not directory.is_dir() or directory.is_symlink():
                continue
            for path in sorted(directory.glob("*.sqlite")):
                match = _FILE.fullmatch(path.name)
                if match is None or path.name in seen or not path.is_file() or path.is_symlink():
                    continue
                if not _sqlite_file(path):
                    continue
                try:
                    day = date.fromisoformat(match[1])
                except ValueError:
                    continue
                seen.add(path.name)
                yield day, path

    def _named(self, name: str) -> Path | None:
        for directory in self.directories():
            path = directory / name
            if path.is_file() and not path.is_symlink():
                return path
        return None

    def available_days(self) -> tuple[date, ...]:
        """Every day archive with a matching ``meta.trading_date`` (packaged demo days and published days)."""
        return tuple(sorted({day for day, _ in self.legacy_files()}))

    def membership_intervals(self) -> list[tuple[date, date, str, tuple[str, ...]]]:
        """Read official evidence. An observed topic or a current list has no effective dates."""
        path = self.directory / "vn30_constituents.csv"
        if not path.is_file():
            return []
        groups: dict[tuple[date, date, str], set[str]] = defaultdict(set)
        for row in self.rows(path):
            try:
                start, end = date.fromisoformat(row["effective_from"]), date.fromisoformat(row["effective_to"])
                symbol, reference = row["symbol"].strip().upper(), row["source_reference"].strip()
                if (
                    row["exchange"].strip().upper() != "HOSE" or not reference
                    or not _SYMBOL.fullmatch(symbol) or end < start
                ):
                    raise ValueError
            except (KeyError, TypeError, ValueError, AttributeError) as exc:
                raise ValueError("Danh sách VN30 thiếu mã, HOSE, khoảng hiệu lực hoặc nguồn.") from exc
            key = start, end, reference
            if symbol in groups[key]:
                raise ValueError("Danh sách VN30 có mã trùng trong một khoảng hiệu lực.")
            groups[key].add(symbol)
        result = [(start, end, ref, tuple(sorted(symbols))) for (start, end, ref), symbols in sorted(groups.items())]
        if any(len(group[3]) != 30 for group in result):
            raise ValueError("Mỗi kỳ VN30 cần đúng 30 mã có nguồn.")
        if any(previous[1] >= following[0] for previous, following in zip(result, result[1:])):
            raise ValueError("Khoảng hiệu lực VN30 bị chồng lấn.")
        return result

    def supplement_membership(self) -> list[tuple[date, date, str, tuple[str, ...]]]:
        """Verified dated VN30 membership stored in supplement archives.

        Reads table ``constituents`` (symbol, effective_from, effective_to, exchange,
        source_reference, verified). Only rows with verified=1 and both effective
        dates count; observed lists without dates (verified=0) are ignored.
        """
        stamp = tuple(
            (path.relative_to(self.directory).as_posix(), path.stat().st_mtime_ns)
            for _, path in self.files() if path.stem != _.isoformat()
        )
        return self._supplement_membership(stamp)

    @lru_cache(maxsize=4)
    def _supplement_membership(self, stamp) -> list[tuple[date, date, str, tuple[str, ...]]]:
        groups: dict[tuple[date, date, str], set[str]] = defaultdict(set)
        for name, _ in stamp:
            with read_database(self.directory / name) as db:
                if not _checked_table(db, "constituents", "symbol,effective_from,effective_to,exchange,source_reference,verified"):
                    continue
                for row in db.execute(
                    """SELECT symbol,effective_from,effective_to,source_reference FROM constituents
                       WHERE verified=1 AND exchange='HOSE' AND effective_from<>'' AND effective_to<>''"""
                ):
                    try:
                        start, end = date.fromisoformat(row[1]), date.fromisoformat(row[2])
                    except (TypeError, ValueError):
                        continue
                    symbol = str(row[0]).strip().upper()
                    if _SYMBOL.fullmatch(symbol) and end >= start and str(row[3]).strip():
                        groups[start, end, f"SUPPLEMENT_VERIFIED:{str(row[3]).strip()}"].add(symbol)
        return [
            (start, end, reference, tuple(sorted(symbols)))
            for (start, end, reference), symbols in sorted(groups.items()) if len(symbols) == 30
        ]

    def constituents(self, day: date) -> tuple[str, ...]:
        for start, end, _, symbols in self.supplement_membership():
            if start <= day <= end:
                return symbols
        path = self.directory / "vn30_constituents.csv"
        if not path.is_file():
            return ()
        for start, end, _, symbols in self._dated_membership(path.stat().st_mtime_ns):
            if start <= day <= end:
                return symbols
        return ()

    @lru_cache(maxsize=4)
    def _dated_membership(self, modified_ns):
        return self.membership_intervals()

    @lru_cache(maxsize=16)
    def demo_membership(self, day: date) -> tuple[tuple[str, ...], bool]:
        """VN30 basket recorded in the day archive itself (static rows ssi_vn30/rest_vn30 dated that day).

        Applies to the packaged demo days and to published days alike. A day without exactly 30 dated
        basket symbols has no tradable set (display only). ``verified`` needs separate dated evidence.
        """
        for _, path in self.legacy_files(day):
            with read_database(path) as db:
                if not _checked_table(db, "static", "src,symbol,exchange_code,trading_date"):
                    continue
                rows = db.execute(
                    """SELECT DISTINCT symbol FROM static
                       WHERE exchange_code='HOSE' AND src IN ('ssi_vn30','rest_vn30')
                         AND trading_date IN (?,?,?) ORDER BY symbol LIMIT 31""",
                    (day.isoformat(), day.strftime("%d/%m/%Y"), day.strftime("%Y/%m/%d")),
                )
                symbols = tuple(row[0] for row in rows if isinstance(row[0], str) and _SYMBOL.fullmatch(row[0]))
                if len(symbols) == 30:
                    # The archive is date-specific. A verified, dated supplement list (or a
                    # sourced CSV not labelled as a bare SSI_VN30 observation) confirms it.
                    verified = any(
                        start <= day <= end and official == symbols
                        for start, end, _, official in self.supplement_membership()
                    )
                    csv_path = self.directory / "vn30_constituents.csv"
                    if not verified and csv_path.is_file():
                        verified = any(
                            start <= day <= end and reference.upper() != "SSI_VN30" and official == symbols
                            for start, end, reference, official in self._dated_membership(csv_path.stat().st_mtime_ns)
                        )
                    return symbols, verified
                return (), False
        return (), False

    def legacy_files(self, day: date | None = None) -> Iterator[tuple[date, Path]]:
        for partition, path in self.files():
            if path.stem != partition.isoformat() or (day is not None and day != partition):
                continue
            try:
                with read_database(path) as db:
                    if not _checked_table(db, "meta", "key,value"):
                        continue
                    recorded = db.execute("SELECT value FROM meta WHERE key='trading_date'").fetchone()
                    accepted = recorded is not None and str(recorded[0]) == partition.isoformat()
            except sqlite3.DatabaseError:
                # SQLite header present but the file is damaged: not offered as a trading day.
                if str(path) not in _REPORTED_BAD_FILES:
                    _REPORTED_BAD_FILES.add(str(path))
                    logging.getLogger(__name__).warning("HISTORICAL_ARCHIVE_UNREADABLE: bỏ qua %s (file SQLite hỏng)", path.name)
                continue
            if accepted:
                yield partition, path

    @lru_cache(maxsize=8)
    def auction_runs(self, day: date) -> dict[tuple[str, str], dict]:
        """Identify recorded periodic-auction matches of one day: {(symbol, "ATO"|"ATC"): run}.

        Exchange time (``trade.t``) 09:15:00 / 14:45:00 alone is not proof of an auction print: continuous trades
        can share that second. A run is accepted only when the exchange-timestamped prints, in receipt order,
        form one contiguous block at a single price whose cumulative volume chains without gaps:
        - ATO: the first trades of the day, starting from cumulative volume 0;
        - ATC: starting exactly at the cumulative volume of the last earlier trade of the symbol.
        Anything else is not identified and the symbol has no auction liquidity that session. Bounded by the
        day's trade rows; computed once per day and cached.
        """
        result: dict[tuple[str, str], dict] = {}
        forms = (day.strftime("%Y/%m/%d"), day.isoformat(), day.strftime("%d/%m/%Y"))
        for _, path in self.legacy_files(day):
            with read_database(path) as db:
                if not _checked_table(db, "trade", "id,ts_ms,ts,symbol,t,price,qty,total_vol"):
                    return result
                for code, clock in (("ATO", "09:15:00"), ("ATC", "14:45:00")):
                    stamps = [f"{form} {clock}" for form in forms]
                    slots = ",".join("?" for _ in stamps)
                    rows = db.execute(
                        f"""SELECT id,ts_ms,ts,symbol,price,qty,total_vol FROM trade WHERE t IN ({slots})
                            ORDER BY symbol,ts_ms,id""", stamps,
                    ).fetchall()
                    for symbol, prints in groupby(rows, key=lambda row: row["symbol"]):
                        prints = list(prints)
                        first = prints[0]
                        try:
                            price, start = int(first["price"]), int(first["total_vol"]) - int(first["qty"])
                        except (TypeError, ValueError):
                            continue
                        if code == "ATO":
                            expected = 0
                        else:
                            before = db.execute(
                                "SELECT total_vol FROM trade WHERE symbol=? AND ts_ms<? ORDER BY ts_ms DESC,id DESC LIMIT 1",
                                (symbol, first["ts_ms"]),
                            ).fetchone()
                            expected = int(before["total_vol"]) if before and before["total_vol"] is not None else None
                        if expected is None or start != expected or price <= 0:
                            continue
                        volume, cumulative, last = 0, start, None
                        for row in prints:
                            try:
                                quantity, total = int(row["qty"]), int(row["total_vol"])
                            except (TypeError, ValueError):
                                break
                            if int(row["price"]) != price or quantity <= 0 or total != cumulative + quantity:
                                break
                            volume += quantity
                            cumulative = total
                            last = row
                        if last is None or volume <= 0:
                            continue
                        result[symbol, code] = {
                            "symbol": symbol, "session": code, "price": price, "volume": volume,
                            "first_id": first["id"], "last_id": last["id"], "first_ts": first["ts"], "last_ts": last["ts"],
                            "source_reference": f"archive:{path.name}:trade:{first['id']}-{last['id']}",
                        }
        return result

    @lru_cache(maxsize=16)
    def has_trades(self, day: date) -> bool:
        for _, path in self.legacy_files(day):
            with read_database(path) as db:
                if _checked_table(db, "trade", "id,ts_ms,ts,symbol,t,price,qty"):
                    return db.execute("SELECT 1 FROM trade LIMIT 1").fetchone() is not None
        return False

    def day_rows(self, table: str, day: date, *, identities: tuple[str, ...], as_of: datetime):
        """One indexed seek per identity inside one SQL statement, O(K) results."""
        if not identities:
            return
        _, identity, fields = _LEGACY[table]
        begin = datetime.combine(day, time.min, BUSINESS_ZONE)
        minimum = int(begin.timestamp() * 1000)
        cutoff = int(as_of.timestamp() * 1000)
        cutoff = min(cutoff, int((begin + timedelta(days=1)).timestamp() * 1000) - 1)
        for _, path in self.legacy_files(day):
            with read_database(path) as db:
                projection = _projection(db, table, identity, fields, "m.")
                if projection is None:
                    continue
                values = ",".join("(?)" for _ in identities)
                predicates, params = _stock_filters(table, day, as_of, "d.")
                sql = f"""WITH wanted(value) AS (VALUES {values})
                    SELECT {projection} FROM {table} AS m
                    JOIN wanted ON m.id = (
                        SELECT d.id FROM {table} AS d WHERE d.{identity}=wanted.value
                        AND d.ts_ms >= ? AND d.ts_ms <= ? {predicates}
                        ORDER BY d.ts_ms DESC, d.id DESC LIMIT 1
                    )"""
                yield from (dict(row) for row in db.execute(sql, (*identities, minimum, cutoff, *params)))

    def events(
        self, start: datetime, end: datetime, *, as_of: datetime, kinds: frozenset[str] | None = None,
    ) -> Iterator[dict]:
        """Chronological read across date partitions, with bounded SQLite cursor batches."""
        end = min(end, as_of)
        if start >= end:
            return
        start_ms, end_ms = (int(value.timestamp() * 1000) for value in (start, end))
        for partition, path in self.legacy_files():
            if not start.astimezone(BUSINESS_ZONE).date() <= partition <= end.astimezone(BUSINESS_ZONE).date():
                continue
            symbols, _ = self.demo_membership(partition)
            with read_database(path) as db:
                day_start = datetime.combine(partition, time.min, BUSINESS_ZONE)
                minimum = max(start_ms, int(day_start.timestamp() * 1000))
                maximum = min(end_ms, int((day_start + timedelta(days=1)).timestamp() * 1000))
                streams = []
                for table, (kind, identity, fields) in _LEGACY.items():
                    if kinds is not None and kind not in kinds:
                        continue
                    identities = INDEX_CODES if table == "idx" else ("HOSE",) if table == "session" else symbols
                    projection = _projection(db, table, identity, fields)
                    if not identities or projection is None:
                        continue
                    slots = ",".join("?" for _ in identities)
                    predicates, params = _stock_filters(table, partition, start)
                    stream = db.execute(
                        f"""SELECT {projection}, ? AS event_type FROM {table}
                            WHERE {identity} IN ({slots}) AND ts_ms >= ? AND ts_ms < ? {predicates}
                            ORDER BY ts_ms,id""",
                        (kind, *identities, minimum, maximum, *params),
                    )
                    streams.append(_batches(stream))
                for row in heapq.merge(*streams, key=lambda row: (row["ts_ms"], row["event_type"], row["id"])):
                    event = dict(row)
                    content = {key: value for key, value in event.items() if key not in {"id", "src", "ts", "ts_ms"}}
                    event["payload_fingerprint"] = hashlib.sha256(
                        json.dumps(content, sort_keys=True, separators=(",", ":")).encode()
                    ).hexdigest()
                    yield {**event, "source": HISTORICAL_SOURCE, "matching_eligible": False}

    def latest_supplement(self, day: date, identities: tuple[str, ...], as_of: datetime) -> dict:
        """Seek the latest visible sample by kind and identity, bounded by the simulated clock."""
        path = self._named(f"{day}_supplement.sqlite")
        if path is None or not identities:
            return {}
        with read_database(path) as db:
            if not _checked_table(db, "raw_events", "id,entity,kind,raw_timestamp,received_at,payload"):
                return {}
            values = ",".join("(?)" for _ in identities)
            sql = f"""WITH wanted(entity) AS (VALUES {values}),
                   kinds(kind) AS (VALUES ('QUOTE'),('TRADE'),('MARKET_MASTER'),('MARKET_FLAG'),('INDEX_SUMMARY'))
                SELECT raw_events.* FROM raw_events CROSS JOIN wanted CROSS JOIN kinds
                WHERE id=(
                   SELECT sample.id FROM raw_events AS sample
                   WHERE sample.entity=wanted.entity AND sample.kind=kinds.kind AND sample.received_at<=?
                   ORDER BY sample.received_at DESC,sample.id DESC LIMIT 1
                )"""
            result = {}
            for row in db.execute(sql, (*identities, as_of.astimezone(UTC).isoformat())):
                try:
                    body = json.loads(row["payload"], parse_float=Decimal).get("data")
                except (ValueError, TypeError, AttributeError):
                    continue
                if isinstance(body, dict):
                    result[row["kind"], row["entity"]] = {**dict(row), "data": body}
            return result

    def raw_events(self, start: datetime, end: datetime, *, as_of: datetime) -> Iterator[dict]:
        """Read supplement receipts in recorded order without assigning source timezones."""
        end = min(end, as_of)
        for day, path in self.files():
            if path.stem != f"{day.isoformat()}_supplement" or not start.astimezone(BUSINESS_ZONE).date() <= day <= end.astimezone(BUSINESS_ZONE).date():
                continue
            symbols, _ = self.demo_membership(day)
            with read_database(path) as db:
                parts = "id,received_at,kind,entity,raw_timestamp,channel,connection_id,local_sequence,payload_fingerprint,payload"
                if not _checked_table(db, "raw_events", parts):
                    continue
                rows = db.execute(
                    f"SELECT {parts} FROM raw_events WHERE received_at>=? AND received_at<? ORDER BY received_at,id",
                    (start.astimezone(UTC).isoformat(), end.astimezone(UTC).isoformat()),
                )
                for row in _batches(rows):
                    if row["entity"] in symbols or row["kind"] in {"INDEX", "MARKET_FLAG", "INDEX_SUMMARY"} and row["entity"] in {*INDEX_CODES, "HOSE"}:
                        yield {**dict(row), "source": HISTORICAL_SOURCE, "matching_eligible": False}

    def rest_reference_events(self, day: date, *, before: datetime) -> Iterator[dict]:
        """Read bounded, timestamped reference inputs only. Later REST downloads stay display-only."""
        symbols, _ = self.demo_membership(day)
        if not symbols:
            return
        opened = datetime.combine(day, time.min, BUSINESS_ZONE)
        for partition, path in self.files():
            if path.stem == partition.isoformat():
                continue
            with read_database(path) as db:
                if not _checked_table(db, "securities_summary", "symbol,trading_date,received_at,payload"):
                    continue
                wanted = ",".join("?" for _ in symbols)
                rows = db.execute(
                    f"SELECT symbol,received_at,payload FROM securities_summary WHERE trading_date=? AND symbol IN ({wanted})",
                    (day.isoformat(), *symbols),
                )
                for index, row in enumerate(_batches(rows), start=1):
                    try:
                        at = datetime.fromisoformat(row["received_at"])
                        if at.utcoffset() is None or not opened <= at < before:
                            continue
                        body = json.loads(row["payload"], parse_float=Decimal)
                        if not isinstance(body, dict) or body.get("symbol") != row["symbol"] or _payload_date(body["tradingDate"]) != day:
                            continue
                    except (KeyError, TypeError, AttributeError, ValueError):
                        continue
                    fields = {
                        column: body.get(wire) for column, wire in _REST_BAND_FIELDS.items() if wire in body
                    }
                    if fields:
                        yield {
                            **fields, "symbol": row["symbol"], "trading_date": day.isoformat(),
                            "exchange_code": "HOSE", "src": "rest_reference", "source": HISTORICAL_SOURCE,
                            "received_at": row["received_at"], "ts": row["received_at"], "id": index,
                            "source_reference": f"archive:{path.name}:securities_summary:{row['symbol']}:{day}",
                            "event_type": "MARKET_MASTER",
                        }


def _actual_prices(body: dict) -> bool:
    try:
        return all(Decimal(str(body[field])) % 10 == 0 for field in ("open", "high", "low", "close"))
    except (KeyError, ArithmeticError, ValueError):
        return False


class SQLiteMarketDataAdapter:
    """Historical clock and display adapter. Simulation depth is kept separate."""

    def __init__(self, loader: HistoricalDataLoader, as_of: datetime | None = None) -> None:
        self.loader = loader
        available = loader.available_days()
        if not available:
            raise ValueError("Không tìm thấy file ngày giao dịch lịch sử nào trong data/market_data.")
        if as_of is not None and as_of.utcoffset() is None:
            raise ValueError("Mốc lịch sử cần múi giờ.")
        day = as_of.astimezone(BUSINESS_ZONE).date() if as_of else available[-1]
        if day not in available:
            raise ValueError("Ngày được chọn không có trong bộ dữ liệu mô phỏng.")
        self.playback_days = available
        self.trading_date = day
        self.opens_at = datetime.combine(day, time(9), BUSINESS_ZONE).astimezone(UTC)
        self.closes_at = datetime.combine(day, time(15), BUSINESS_ZONE).astimezone(UTC)
        self._as_of = self.opens_at
        self._initial_target = min(max(as_of.astimezone(UTC), self.opens_at), self.closes_at) if as_of else self.opens_at
        self.recovery_checkpoint: datetime | None = None
        self.seek_target: datetime | None = None
        # A new simulation that starts at a later session (09:15, 13:00) holds no order before that time: quotes and
        # trades before it only need to be read, not matched. Session flags and security masters are still applied.
        self.matching_from: datetime | None = None
        self._resume_after_seek = False
        self.state = "READY"
        self.speed = 1
        self.processed = 0
        self.error: str | None = None
        self._anchor = 0.0
        self._anchor_time = self.opens_at
        self._wake = asyncio.Event()
        self._feed = None
        self._pending = None
        self.task = None
        self.on_complete = None
        self.on_matching_event = None
        self.on_recovered = None

    def restore_checkpoint(self, at: datetime) -> None:
        self.recovery_checkpoint = at.astimezone(UTC)
        self._as_of = max(self.opens_at, self.recovery_checkpoint)
        if self._as_of >= self.closes_at:
            self.state = "COMPLETED"
        else:
            self._initial_target = max(self._as_of, self._initial_target)

    def auction_depth(self, event: dict, at: datetime):
        """Quote depth observed during ATO/ATC (session label ATO/ATC allowed, crossed book allowed).

        Used only to estimate the visible queue ahead of an LO at the auction price; never as liquidity."""
        return self.matching_depth(event, at, auction=True)

    def matching_depth(self, event: dict, at: datetime, *, auction: bool = False):
        """Read the approved historical archive's observed depth at scale 1.

        The user has confirmed VND/share prices and share quantities for the demo
        archives. Explicit contradictory metadata still blocks a quote. This applies
        to recorded WebSocket depth only and makes no claim about SSI snapshot/delta.
        """
        if (
            self.trading_date not in self.playback_days
            or event.get("source") != HISTORICAL_SOURCE
            or event.get("src") not in {"ws", "ssi_vn30", "ssi_hose", "rest_hose", "rest_vn30"}
            or event.get("partial") != 0
            or event.get("price_unit") not in (None, "", "VND")
            or event.get("quantity_unit") not in (None, "", "SHARES")
            or event.get("session") not in ((None, "LO", "ATO", "ATC") if auction else (None, "LO"))
        ):
            return None
        try:
            recorded_at = datetime.fromisoformat(event["ts"])
        except (ValueError, TypeError, KeyError):
            return None
        if (recorded_at.utcoffset() is None or recorded_at != at
                or recorded_at.astimezone(BUSINESS_ZONE).date() != self.trading_date):
            return None
        sides = []
        for side in ("bid", "ask"):
            levels = []
            seen_empty = False
            for slot in range(1, 4):
                price = _quantity(event.get(f"{side}_price{slot}"))
                quantity = _quantity(event.get(f"{side}_vol{slot}"))
                if price == quantity == 0:
                    seen_empty = True
                    continue
                if not price or not quantity or seen_empty:
                    return None
                levels.append((price, quantity))
            prices = [price for price, _ in levels]
            if len(set(prices)) != len(prices) or prices != sorted(prices, reverse=side == "bid"):
                return None
            sides.append(tuple(levels))
        bids, asks = sides
        if not auction and bids and asks and bids[0][0] >= asks[0][0]:
            return None
        return bids, asks

    def matching_master(
        self, event: dict, at: datetime,
    ) -> tuple[dict[str, str], dict[str, int | None]] | None:
        """Keep explicit restrictions and daily inputs independent of missing fields."""
        if event.get("exchange_code") != "HOSE" or event.get("src") in (None, "eod"):
            return None
        try:
            if _payload_date(event["trading_date"]) != self.trading_date:
                return None
            recorded_at = datetime.fromisoformat(event["ts"])
            if recorded_at.utcoffset() is None or recorded_at != at:
                return None
        except (ValueError, AttributeError, KeyError, TypeError):
            return None
        statuses = {}
        for field in ("trading_status", "stock_status"):
            value = event.get(field)
            if value is None or (isinstance(value, str) and not value.strip()):
                continue
            if field == "stock_status" and value == "|||||||":
                # The archived composite field has eight empty slots.
                continue
            statuses[field] = value.strip().upper() if isinstance(value, str) else "INVALID_HISTORICAL_STATUS"
        prices = {
            field: _quantity(event[field]) or None for field in _BAND_FIELDS
            if event.get(field) not in (None, "")
        }
        return statuses, prices

    def status(self) -> dict:
        return {"state": self.state, "speed": self.speed, "as_of": self.now(),
                "trading_date": self.trading_date, "days": self.playback_days,
                "processed_events": self.processed, "playback_reason": self.error,
                "seek_target": self.seek_target,
                "trade_history_status": "AVAILABLE" if self.loader.has_trades(self.trading_date) else "UNAVAILABLE"}

    def command(self, action: str, speed: int) -> None:
        if speed not in (1, 5, 10):
            raise ValueError("Tốc độ chỉ có thể là 1, 5 hoặc 10.")
        if self.error is not None:
            raise ValueError("Luồng dữ liệu lịch sử đã dừng do lỗi.")
        if action in {"pause", "play"}:
            # Pause/Phát during a jump ends the jump at the time already reached.
            self.seek_target = None
        if action == "pause" and self.state == "RUNNING" and self.now() < self.closes_at:
            self.state = "PAUSED"
        elif action == "play" and self.state in {"READY", "PAUSED", "RUNNING"}:
            self._anchor, self._anchor_time = monotonic(), self._as_of
            self.state, self.speed = "RUNNING", speed
            if self.task is None or self.task.done():
                self.task = asyncio.create_task(self._play())
        else:
            raise ValueError("Đồng hồ không thể thực hiện thao tác này.")
        self._wake.set()

    def start_at_session(self) -> bool:
        """New simulation opened at a later start time: prepare the clock up to it at once and pause there."""
        target = self._initial_target
        if self.state != "READY" or target <= self.opens_at or target >= self.closes_at:
            return False
        self.matching_from = target
        self.seek(target, 1)
        return True

    def seek(self, at: datetime, speed: int) -> None:
        """Fast-forward to a later time of the same day, processing every event on the way (orders keep matching).

        The clock keeps playing afterwards if it was playing; otherwise it pauses at the target."""
        if speed not in (1, 5, 10):
            raise ValueError("Tốc độ chỉ có thể là 1, 5 hoặc 10.")
        if self.error is not None:
            raise ValueError("Luồng dữ liệu lịch sử đã dừng do lỗi.")
        target = min(at.astimezone(UTC), self.closes_at)
        if self.state not in {"READY", "PAUSED", "RUNNING"} or target <= self.now():
            raise ValueError("Chỉ có thể tua tới một mốc sau mốc hiện tại của ngày đang phát.")
        self._resume_after_seek = self.state == "RUNNING"
        self.seek_target = target
        self._anchor, self._anchor_time = monotonic(), self._as_of
        self.state, self.speed = "RUNNING", speed
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._play())
        self._wake.set()

    def advance_for_settlement(self, at: datetime) -> None:
        if self.state != "COMPLETED" or at <= self.now():
            raise ValueError("Chỉ tiến đến một mốc thanh toán sau khi phiên đã kết thúc.")
        self._as_of = at.astimezone(UTC)

    async def stop(self) -> None:
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
        if self._feed is not None:
            self._feed.close()
            self._feed = None

    def _playback_events(self) -> Iterator[dict]:
        end = self.closes_at + timedelta(milliseconds=1)
        if self.on_matching_event is not None:
            # Keep same-day pre-open restrictions and references; never seed pre-open quotes.
            day_start = datetime.combine(self.trading_date, time.min, BUSINESS_ZONE)
            masters = self.loader.events(
                day_start, self.opens_at, as_of=self.opens_at, kinds=frozenset({"MARKET_MASTER"}),
            )
            references = sorted(self.loader.rest_reference_events(self.trading_date, before=self.closes_at), key=_receipt_time)
            yield from heapq.merge(
                masters, iter(references), self.observed_events(self.opens_at, end, as_of=end), key=_receipt_time,
            )
            return
        yield from self.observed_events(self.opens_at, end, as_of=end)

    async def _play(self) -> None:
        """Replay in receipt order. Delay early frames and drain bounded batches before publishing time."""
        try:
            if self._feed is None:
                self._feed = self._playback_events()
                self._pending = next(self._feed, None)
            while self.state != "COMPLETED":
                if self.state == "PAUSED":
                    self._wake.clear()
                    await self._wake.wait()
                    continue
                desired = max(self._initial_target, self.seek_target or self.opens_at,
                              self._anchor_time + timedelta(seconds=(monotonic() - self._anchor) * self.speed))
                desired = min(desired, self.closes_at)
                processed = 0
                last_read = None
                while self._pending is not None and _receipt_time(self._pending) <= desired and processed < BATCH_SIZE:
                    last_read = _receipt_time(self._pending)
                    if self.recovery_checkpoint is not None and self.on_recovered is not None:
                        await self._resume_pending_matching(_receipt_time(self._pending))
                    if self.on_matching_event is not None and self._pending.get("event_type") in (
                        {"MARKET_FLAG", "MARKET_MASTER"}
                        if self.matching_from is not None and _receipt_time(self._pending) < self.matching_from
                        else {"MARKET_FLAG", "MARKET_MASTER", "QUOTE", "TRADE"}
                    ):
                        await self._apply_matching_event(self._pending)
                        if processed % 16 == 15:
                            # Matching does synchronous DB I/O; yield regularly so API
                            # requests (bảng giá, đặt lệnh) stay responsive during playback.
                            await asyncio.sleep(0)
                    self._pending = next(self._feed, None)
                    processed += 1
                    # Publish progress after every event, not only at the end of the batch: API requests may run
                    # between two events (write gate), and order admission compares the clock with the time of the
                    # depth already applied. Same rule as below: never publish a time whose events are unread.
                    reached = last_read if self._pending is None or _receipt_time(self._pending) > last_read \
                        else last_read - timedelta(microseconds=1)
                    if reached > self._as_of:
                        self._as_of = reached
                self.processed += processed
                if self._pending is not None and _receipt_time(self._pending) <= desired:
                    # Backlog (data denser than the machine can process at this speed):
                    # publish the progress actually reached so the clock, quotes and order
                    # admission keep moving. Never publish a time whose events are unread.
                    if last_read is not None:
                        reached = last_read if _receipt_time(self._pending) > last_read else last_read - timedelta(microseconds=1)
                        if reached > self._as_of:
                            self._as_of = reached
                    await asyncio.sleep(0)
                    continue
                await self._resume_pending_matching(desired + timedelta(microseconds=1))
                self._as_of = desired
                if self._initial_target > self.opens_at:
                    self._anchor, self._anchor_time = monotonic(), desired
                    self._initial_target = self.opens_at
                if self.seek_target is not None and desired >= self.seek_target:
                    # Jump reached: continue in real time from here, or pause there.
                    self.seek_target = None
                    self._anchor, self._anchor_time = monotonic(), desired
                    if not self._resume_after_seek and desired < self.closes_at:
                        self.state = "PAUSED"
                        continue
                if desired >= self.closes_at:
                    if self.on_complete is not None:
                        async with write_gate():
                            await self.on_complete(self.closes_at)
                    self.state = "COMPLETED"
                    break
                next_time = _receipt_time(self._pending) if self._pending is not None else self.closes_at
                # Display freshness may be read between events without scanning the database again.
                delay = max(0.01, (next_time - desired).total_seconds() / self.speed)
                self._wake.clear()
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=min(delay, 1.0))
                except TimeoutError:
                    pass
        except Exception:
            import logging
            logging.getLogger(__name__).exception("Historical playback interrupted")
            self.state = "PAUSED"
            self.error = "HISTORICAL_STREAM_INTERRUPTED"

    async def _apply_matching_event(self, event: dict) -> None:
        """Apply one event; a transient SQLite write lock is retried, not fatal.

        API handlers share the event loop and may hold a write transaction across an
        await. Yielding lets them commit, after which the same event is applied again
        (matching application is idempotent per fingerprint).
        """
        for attempt in range(20):
            try:
                async with write_gate():  # one write unit at a time on the event loop (see write_gate.py)
                    await self.on_matching_event(event, _receipt_time(event))
                return
            except Exception as exc:  # sqlalchemy OperationalError wraps sqlite3's
                if "database is locked" not in str(exc) or attempt == 19:
                    raise
                await asyncio.sleep(0.25)

    async def _resume_pending_matching(self, next_at: datetime) -> None:
        checkpoint = self.recovery_checkpoint
        if checkpoint is None or next_at <= checkpoint or self.on_recovered is None:
            return
        callback = self.on_recovered
        self.on_recovered = None
        async with write_gate():
            await callback(checkpoint)

    def observed_events(self, start: datetime, end: datetime, *, as_of: datetime | None = None) -> Iterator[dict]:
        """Merge two ordered receipt streams without materializing rows or driving execution."""
        cutoff = as_of or self.now()
        events = heapq.merge(
            self.loader.events(start, end, as_of=cutoff),
            self.loader.raw_events(start, end, as_of=cutoff),
            key=_receipt_time,
        )
        mirrored = {"ssi_hose": "ssi", "ssi_vn30": "ssi", "rest_hose": "rest", "rest_vn30": "rest"}
        aliases: dict[tuple[str, str], str] = {}
        timestamp = None
        for event in events:
            at = _receipt_time(event)
            if at != timestamp:
                aliases.clear()
                timestamp = at
            origin = event.get("src")
            if origin in mirrored and event.get("event_type") in {"QUOTE", "MARKET_MASTER"}:
                key = mirrored[origin], event["payload_fingerprint"]
                first = aliases.setdefault(key, origin)
                if first != origin:
                    continue
            yield event

    def now(self) -> datetime:
        return self._as_of.astimezone(UTC)

    def catalog(self) -> list[dict]:
        day, at = self.trading_date, self.now()
        symbols, verified = self.loader.demo_membership(day)
        rows = {row["symbol"]: row for row in self.loader.day_rows("static", day, identities=symbols, as_of=at)}
        return [
            {"symbol": symbol, "exchange": "HOSE", "name": rows.get(symbol, {}).get("stock_name"),
             "security_type": rows.get(symbol, {}).get("stock_type"), "membership_verified": verified}
            for symbol in symbols
        ]

    def quotes(self, symbols: list[str] | None = None) -> list[dict]:
        day, at = self.trading_date, self.now()
        allowed, _ = self.loader.demo_membership(day)
        requested = tuple(symbol for symbol in allowed if symbols is None or symbol in symbols)
        lookup = {}
        for table in ("static", "quote", "trade"):
            lookup[table] = {row["symbol"]: row for row in self.loader.day_rows(table, day, identities=requested, as_of=at)}
        supplements = self.loader.latest_supplement(day, requested, at)
        bands = (
            self._daily_rows("securities_summary", requested, day, day) if at >= self.closes_at else iter(())
        )
        rest_bands = {(symbol, row_day): row for symbol, row_day, row in bands}
        rows = []
        for symbol in requested:
            book = lookup["quote"].get(symbol, {})
            master = lookup["static"].get(symbol, {})
            trade = lookup["trade"].get(symbol, {})
            bids, asks = _depth(book, "bid"), _depth(book, "ask")
            quote_timestamp, trade_timestamp = book.get("ts"), trade.get("t")
            trade_fields = {"price": _positive_price(trade.get("price")), "quantity": _quantity(trade.get("qty")), "total_volume": _quantity(trade.get("total_vol"))}
            market_at = max((_receipt_time(item) for item in (book, trade) if item), default=None)
            received = [_receipt_time(item) for item in (book, master, trade) if item]
            book_raw = supplements.get(("QUOTE", symbol))
            trade_raw = supplements.get(("TRADE", symbol))
            master_raw = supplements.get(("MARKET_MASTER", symbol))
            if book_raw and (not book or datetime.fromisoformat(book_raw["received_at"]) > datetime.fromisoformat(book["ts"])):
                bids = _raw_depth(book_raw["data"].get("bids"), bid=True)
                asks = _raw_depth(book_raw["data"].get("asks"), bid=False)
                quote_timestamp = book_raw["raw_timestamp"]
                book_at = datetime.fromisoformat(book_raw["received_at"])
                market_at = book_at if market_at is None else max(book_at, market_at)
                received.append(book_at)
            if trade_raw and (not trade or datetime.fromisoformat(trade_raw["received_at"]) > datetime.fromisoformat(trade["ts"])):
                payload = trade_raw["data"]
                price = _decimal_text(payload.get("p"))
                if price is not None and Decimal(price) > 0:
                    trade_fields = {"price": price, "quantity": _quantity(payload.get("q")), "total_volume": _quantity(payload.get("v"))}
                    trade_timestamp = trade_raw["raw_timestamp"]
                    trade_at = datetime.fromisoformat(trade_raw["received_at"])
                    market_at = trade_at if market_at is None else max(trade_at, market_at)
                    received.append(trade_at)
            if master_raw and (not master or datetime.fromisoformat(master_raw["received_at"]) > datetime.fromisoformat(master["ts"])):
                payload = master_raw["data"]
                master = {**master, "ref_price": payload.get("ref"), "ceiling_price": payload.get("ce"),
                          "floor_price": payload.get("fl")}
                received.append(datetime.fromisoformat(master_raw["received_at"]))
            if not received:
                continue
            rest = rest_bands.get((symbol, day), {})
            band = {
                name: _positive_price(master.get(source_field)) or _positive_price(rest.get(rest_field))
                for name, source_field, rest_field in (
                    ("reference_price", "ref_price", "refPrice"),
                    ("ceiling", "ceiling_price", "ceiling"),
                    ("floor", "floor_price", "floor"),
                )
            }
            freshness = "STALE" if market_at and at - market_at > timedelta(seconds=5) else "HISTORICAL"
            rows.append({
                "symbol": symbol, "source": HISTORICAL_SOURCE, "exchange": "HOSE",
                "trading_date": day.isoformat(), "observed_at": (market_at or max(received)).isoformat(),
                "last_price": trade_fields["price"] or _positive_price(book.get("last_price")),
                "last_quantity": trade_fields["quantity"] if trade_fields["price"] else _quantity(book.get("last_vol")),
                "session_volume": trade_fields["total_volume"] if trade_fields["total_volume"] is not None else _quantity(book.get("total_vol")),
                **{key: _decimal_text(book.get(key)) for key in ("total_val", "avg_price", "open_price", "high_price", "low_price")},
                "total_bid_qtty": _quantity(book.get("total_bid_qtty")), "total_ask_qtty": _quantity(book.get("total_ask_qtty")),
                **band, "name": master.get("stock_name"), "local_source": book.get("src"),
                "bid_price": bids[0]["price"] if bids else None, "ask_price": asks[0]["price"] if asks else None,
                "bid_quantity": bids[0]["quantity"] if bids else None, "ask_quantity": asks[0]["quantity"] if asks else None,
                "matching_eligible": False, "freshness_status": freshness, "data_basis": "HISTORICAL",
                "ssi_observations": {
                    "quote": {"fields": {"bids": bids, "asks": asks}, "timestamp_raw": quote_timestamp,
                              "received_at_utc": book_raw["received_at"] if book_raw and quote_timestamp == book_raw["raw_timestamp"] else book.get("ts"),
                              "freshness_status": freshness} if book or book_raw else None,
                    "trade": {"fields": trade_fields, "timestamp_raw": trade_timestamp} if trade_fields["price"] else None,
                    "master": {"fields": band} if any(value is not None for value in band.values()) else None,
                },
            })
        return rows

    def index(self, code: str) -> dict | None:
        wire_code = code.replace("-", "").upper()
        if wire_code not in INDEX_CODES:
            return None
        at, day = self.now(), self.trading_date
        row = next(self.loader.day_rows("idx", day, identities=(wire_code,), as_of=at), None)
        summary = self.loader.latest_supplement(day, (wire_code,), at).get(("INDEX_SUMMARY", wire_code))
        if summary is not None and (row is None or datetime.fromisoformat(summary["received_at"]) > datetime.fromisoformat(row["ts"])):
            observed = summary["data"]
            if _decimal_text(observed.get("v")) is not None:
                row = {"value": observed["v"], "change": observed.get("c"), "pct_change": observed.get("cr"),
                       "ts": summary["received_at"]}
        points = _decimal_text(row["value"]) if row is not None else None
        if points is None or Decimal(points) <= 0:
            return None
        return {
            "source": HISTORICAL_SOURCE, "index_code": "VN-INDEX" if wire_code == "VNINDEX" else wire_code,
            "trading_date": day.isoformat(), "value": points,
            "change_points": _decimal_text(row["change"]), "change_percent": _decimal_text(row["pct_change"]),
            "observed_at": row["ts"], "data_basis": "HISTORICAL", "data_status": "AVAILABLE",
        }

    def session(self) -> dict | None:
        recorded = next(self.loader.day_rows("session", self.trading_date, identities=("HOSE",), as_of=self.now()), None)
        raw = self.loader.latest_supplement(self.trading_date, ("HOSE",), self.now()).get(("MARKET_FLAG", "HOSE"))
        if raw is not None and (recorded is None or datetime.fromisoformat(raw["received_at"]) > datetime.fromisoformat(recorded["ts"])):
            return {"status": raw["data"].get("f"), "ts": raw["received_at"]}
        return recorded

    def history(self, symbol: str, start: datetime, end: datetime, *, limit: int, offset: int):
        end = min(end, self.now() + timedelta(microseconds=1), self.closes_at + timedelta(milliseconds=1))
        if start >= end:
            return []
        result = []
        for day, path in self.loader.legacy_files():
            if not start.astimezone(BUSINESS_ZONE).date() <= day <= end.astimezone(BUSINESS_ZONE).date():
                continue
            if symbol not in self.loader.demo_membership(day)[0]:
                continue
            # Receipts are stored in whole milliseconds. Preserve the half-open boundary
            # even when the paused simulation clock has microsecond precision.
            low, high = (_ceil_milliseconds(stamp) for stamp in (start, end))
            with read_database(path) as db:
                if not _checked_table(db, "trade", "id,symbol,ts_ms,ts,t,price,qty"):
                    continue
                # Same admission as matching: whole positive price/quantity inside the day's band (when recorded).
                band = db.execute(
                    "SELECT ceiling_price, floor_price FROM static WHERE symbol=? AND ceiling_price>0 AND floor_price>0 "
                    "ORDER BY ts_ms DESC LIMIT 1", (symbol,),
                ).fetchone() if _checked_table(db, "static", "symbol,ts_ms,ceiling_price,floor_price") else None
                ceiling, floor = (band[0], band[1]) if band else (None, None)
                valid = ("typeof(price)='integer' AND price>0 AND typeof(qty)='integer' AND qty>0 "
                         "AND (? IS NULL OR price BETWEEN ? AND ?)")
                count = db.execute(
                    f"SELECT count(*) FROM trade WHERE symbol=? AND ts_ms>=? AND ts_ms<? AND {valid}",
                    (symbol, low, high, ceiling, floor, ceiling),
                ).fetchone()[0] if offset else 0
                if offset and offset >= count:
                    offset -= count
                    continue
                rows = db.execute(
                    f"""SELECT ts,t,price,qty FROM trade WHERE symbol=? AND ts_ms>=? AND ts_ms<? AND {valid}
                       ORDER BY ts_ms,id LIMIT ? OFFSET ?""",
                    (symbol, low, high, ceiling, floor, ceiling, limit-len(result), offset),
                )
                result.extend({
                    "symbol": symbol, "source": HISTORICAL_SOURCE, "observed_at": row["ts"],
                    "timestamp_raw": row["t"], "last_price": _decimal_text(row["price"]), "last_quantity": row["qty"],
                } for row in rows)
                if len(result) >= limit:
                    break
                offset = 0
        return result

    def _daily_rows(self, table: str, symbols: tuple[str, ...], start: date, end: date):
        if table not in {"ohlcv", "securities_summary"} or not symbols:
            return
        last_visible_day = self.trading_date if self.now() >= self.closes_at else self.trading_date - timedelta(days=1)
        end = min(end, last_visible_day)  # no data after the simulated day is visible
        if start > end:
            return
        intervals = self.loader.membership_intervals() + self.loader.supplement_membership()
        # Daily bars/summaries of a symbol in today's basket stay visible for its own chart history, even on
        # earlier days that have no dated membership evidence (display only; never used for matching).
        current = set(self.loader.demo_membership(self.trading_date)[0])
        streams = []
        with ExitStack() as stack:
            for partition, path in self.loader.files():
                if path.stem == partition.isoformat():
                    continue
                db = stack.enter_context(read_database(path))
                if not _checked_table(db, table, "symbol,trading_date,payload,received_at"):
                    continue
                wanted = ",".join("?" for _ in symbols)
                frame = " AND timeframe='1d'" if table == "ohlcv" else ""
                streams.append(_batches(db.execute(
                    f"""SELECT trading_date,symbol,received_at,payload FROM {table}
                        WHERE symbol IN ({wanted}) AND trading_date BETWEEN ? AND ? {frame}
                        ORDER BY trading_date,symbol,received_at""",
                    (*symbols, start.isoformat(), end.isoformat()),
                )))
            def identity(row):
                return row["trading_date"], row["symbol"]

            for (raw_day, symbol), versions in groupby(heapq.merge(*streams, key=identity), key=identity):
                try:
                    day = date.fromisoformat(raw_day)
                except (TypeError, ValueError):
                    continue
                members, _ = self.loader.demo_membership(day)
                if members:
                    if symbol not in members:
                        continue
                elif symbol not in current and not any(low <= day <= high and symbol in members for low, high, _, members in intervals):
                    continue
                selected = None
                conflict = False
                for row in versions:
                    try:
                        body = json.loads(row["payload"], parse_float=str)
                        if not isinstance(body, dict):
                            continue
                        if str(body.get("symbol", symbol)).strip().upper() != symbol or _payload_date(body["tradingDate"]) != day:
                            continue
                        if table == "ohlcv":
                            if not all(_positive_price(body.get(field)) is not None for field in ("open", "high", "low", "close")):
                                continue
                            if _quantity(body.get("volume")) is None:
                                continue
                    except (KeyError, ValueError, TypeError):
                        continue
                    stamp = row["received_at"]
                    if not isinstance(stamp, str):
                        continue
                    # HOSE prices are whole multiples of 10 VND. A bar with fractional prices was adjusted by the
                    # provider for later corporate actions: rank it after an actual-price bar of the same day.
                    rank = (0 if table != "ohlcv" or _actual_prices(body) else 1, stamp)
                    if selected is None or rank < selected[0]:
                        selected = rank, body
                        conflict = False
                    elif rank == selected[0] and body != selected[1]:
                        conflict = True
                if selected is not None and not conflict:
                    yield symbol, day, selected[1]

    def marks(self, symbols, as_of: datetime) -> dict[str, tuple[int, datetime]]:
        """Point-in-time valuation marks: last recorded Trade, else last Quote price.

        Reads only rows recorded at or before ``as_of`` on the configured trading
        date (bounded by the session close). Prices are VND/share per the demo
        archive convention. Returns {symbol: (price_vnd, observed_at)}.
        """
        wanted = tuple(dict.fromkeys(symbol.upper() for symbol in symbols))
        if not wanted:
            return {}
        cutoff = min(as_of.astimezone(UTC), self.closes_at)
        day = self.trading_date
        result: dict[str, tuple[int, datetime]] = {}
        for table, price_field in (("trade", "price"), ("quote", "last_price")):
            missing = tuple(symbol for symbol in wanted if symbol not in result)
            if not missing:
                break
            for row in self.loader.day_rows(table, day, identities=missing, as_of=cutoff):
                price = _quantity(row.get(price_field))
                try:
                    observed = datetime.fromisoformat(row["ts"])
                except (KeyError, TypeError, ValueError):
                    continue
                if price and observed.utcoffset() is not None:
                    result[row["symbol"]] = (price, observed.astimezone(UTC))
        return result

    def daily(self, table: str, symbol: str, start: date, end: date, *, limit: int, offset: int) -> list[dict]:
        rows = (body for _, _, body in self._daily_rows(table, (symbol,), start, end))
        return list(islice(rows, offset, offset + limit))
