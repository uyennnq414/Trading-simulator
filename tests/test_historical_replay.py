"""Kiểm thử tái hiện trên dữ liệu demo thật 13/11/2026: nhận diện phiên định kỳ và không nhìn trước tương lai."""
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import pytest

from trading_simulator.data.ingestion.historical_data_loader import (
    HistoricalDataLoader,
    SQLiteMarketDataAdapter,
)

VN = ZoneInfo("Asia/Ho_Chi_Minh")
DAY = date(2026, 11, 13)


@pytest.fixture(scope="module")
def loader(demo_day_dir):
    return HistoricalDataLoader(demo_day_dir)


def test_demo_day_is_available(loader):
    assert DAY in loader.available_days()


def test_auction_runs_identified_for_vn30(loader):
    runs = loader.auction_runs(DAY)
    assert sum(1 for key in runs if key[1] == "ATO") == 30
    assert sum(1 for key in runs if key[1] == "ATC") == 30
    acb = runs[("ACB", "ATO")]
    # ACB 13/11: khớp ATO 20.350, 38.100 cp (các bản ghi liên tục cùng giây 09:15:00 bị loại)
    assert acb["price"] == 20350 and acb["volume"] == 38100


@pytest.mark.parametrize("hhmm", [time(9, 30), time(10, 45), time(13, 30)])
def test_quotes_never_use_data_after_clock(loader, hhmm):
    at = datetime.combine(DAY, hhmm, VN)
    adapter = SQLiteMarketDataAdapter(loader, as_of=at)
    adapter.restore_checkpoint(at)
    quotes = adapter.quotes()
    assert len(quotes) == 30
    for quote in quotes:
        observed = datetime.fromisoformat(quote["observed_at"].replace("Z", "+00:00"))
        assert observed <= at, (quote["symbol"], quote["observed_at"])


def test_replay_is_reproducible(loader):
    at = datetime.combine(DAY, time(10, 0), VN)
    first, second = SQLiteMarketDataAdapter(loader, as_of=at), SQLiteMarketDataAdapter(loader, as_of=at)
    first.restore_checkpoint(at)
    second.restore_checkpoint(at)
    key = lambda q: (q["symbol"], q["last_price"], q["session_volume"], q["bid_price"], q["ask_price"])
    assert [key(q) for q in first.quotes()] == [key(q) for q in second.quotes()]
