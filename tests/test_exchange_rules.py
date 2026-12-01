"""Quy tắc HOSE đọc từ cấu hình chung: bước giá, lô, biên độ, cửa sổ phiên, giá MTL chuyển thành LO."""
import pytest

from trading_simulator.config.settings import ConfigError
from trading_simulator.core.exchange.exchange_rule_engine import config_hose_rules
from trading_simulator.core.exchange.lot_size import is_valid_lot
from trading_simulator.core.exchange.price_limit import is_within_price_limits
from trading_simulator.core.exchange.tick_size import is_valid_tick
from trading_simulator.data.collector.luat import hose as H

RULES = {rule.rule_type: rule.rule_value for rule in config_hose_rules()}


@pytest.mark.parametrize("price, ok", [
    (9990, True), (9995, False),            # < 10.000: bước 10
    (10000, True), (10050, True), (10010, False),   # 10.000-49.950: bước 50
    (49950, True), (50000, True), (50050, False), (95100, True),  # >= 50.000: bước 100
])
def test_tick_size_bands(price, ok):
    assert is_valid_tick(price, RULES["TICK"]) is ok


def test_lot_size_100_without_odd_lot():
    assert RULES["LOT"]["lot_size"] == 100
    assert is_valid_lot(100, RULES["LOT"]) and is_valid_lot(2500, RULES["LOT"])
    assert not is_valid_lot(150, RULES["LOT"]) and not is_valid_lot(0, RULES["LOT"])


def test_price_band_inclusive_and_validated():
    band = {"floor": 18950, "ceiling": 21750}
    assert is_within_price_limits(18950, band) and is_within_price_limits(21750, band)
    assert not is_within_price_limits(21800, band) and not is_within_price_limits(18900, band)
    with pytest.raises(ConfigError):
        is_within_price_limits(20000, {"floor": 22000, "ceiling": 21000})


def test_ceiling_floor_from_reference_7pct():
    assert RULES["BAND"]["rates_by_status"]["NORMAL"] == "0.07"
    assert H.tran_san_tu_tc(20350) == (21750, 18950)   # trần làm tròn xuống, sàn làm tròn lên theo bước giá
    assert H.tran_san_tu_tc(9500) == (10150, 8840)


def test_session_windows():
    windows = {(w["state"], w["start"]): w for w in RULES["SESSION"]["windows"]}
    ato = windows[("ATO", "09:00")]
    assert ato["end"] == "09:15" and ato["allowed_order_types"] == ["LIMIT", "ATO"]
    assert ato["allowed_actions"] == {"PLACE": True, "AMEND": False, "CANCEL": False, "MATCH": False}
    for start in ("09:15", "13:00"):
        assert windows[("CONTINUOUS", start)]["allowed_order_types"] == ["LIMIT", "MTL"]
        assert windows[("CONTINUOUS", start)]["allowed_actions"]["MATCH"] is True
    atc = windows[("ATC", "14:30")]
    assert atc["end"] == "14:45" and atc["allowed_actions"]["CANCEL"] is False


@pytest.mark.parametrize("last, side, ceiling, floor, expected", [
    (20000, H.MUA, 21400, 18600, 20050),   # +1 bước (50)
    (9990, H.MUA, 10690, 9300, 10000),     # vượt ngưỡng 10.000 đi lên
    (10000, H.BAN, 10700, 9300, 9990),     # đi xuống qua 10.000: bước phía dưới là 10
    (50000, H.BAN, 53500, 46500, 49950),
    (21400, H.MUA, 21400, 18600, 21400),   # không vượt trần
    (18600, H.BAN, 21400, 18600, 18600),   # không thấp hơn sàn
])
def test_mtl_remainder_becomes_limit_one_tick_away(last, side, ceiling, floor, expected):
    assert H.gia_mtl_con_lai(last, side, ceiling, floor) == expected
