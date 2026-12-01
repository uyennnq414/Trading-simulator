"""Dữ liệu dùng chung cho bộ kiểm thử. Chạy từ thư mục gốc dự án: python -m pytest"""
import gzip
import shutil
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DEMO = ROOT / "data_sample" / "historical_demo"


@pytest.fixture(scope="session")
def demo_day_dir(tmp_path_factory) -> Path:
    """Giải nén một ngày demo (13/11/2026, SSI) vào thư mục tạm; không động tới data/ của người dùng."""
    archive = DEMO / "2026-11-13.sqlite.gz"
    if not archive.is_file():
        pytest.skip("Thiếu data_sample/historical_demo/2026-11-13.sqlite.gz")
    target = tmp_path_factory.mktemp("market_data")
    with gzip.open(archive, "rb") as source, (target / "2026-11-13.sqlite").open("wb") as out:
        shutil.copyfileobj(source, out)
    return target
