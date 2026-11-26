import csv
from collections.abc import Iterator
from pathlib import Path


class HistoricalDataLoader:
    """Stream CSV OHLCV rows without loading an entire history into memory."""

    def rows(self, path: Path) -> Iterator[dict[str, str]]:
        """Yield each row in O(n) time and O(1) auxiliary memory."""
        with path.open("r", encoding="utf-8-sig", newline="") as source:
            yield from csv.DictReader(source)
