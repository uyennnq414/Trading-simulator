"""Giá vốn bình quân, giá trị thị trường, NAV, lãi/lỗ đã thực hiện (đơn vị VND nguyên)."""
from decimal import ROUND_HALF_UP, Decimal

import pytest

from trading_simulator.finance.calculations.average_cost import (
    average_cost_after_purchase,
    average_cost_for_position,
    cost_basis_vnd,
)
from trading_simulator.finance.calculations.nav import NAVComponents
from trading_simulator.finance.calculations.profit_loss import realized_profit_loss_vnd
from trading_simulator.finance.calculations.valuation import market_value_vnd


def test_average_cost_weighted_by_quantity():
    # 1.000 cp giá 20.000 rồi mua thêm 500 cp giá 23.000 -> (20.000.000 + 11.500.000) / 1.500 = 21.000
    avg = average_cost_after_purchase(
        current_quantity=1000, current_average_cost=Decimal(20000),
        purchase_quantity=500, purchase_value_vnd=11_500_000, rounding_mode=ROUND_HALF_UP,
    )
    assert avg == Decimal(21000)


def test_average_cost_first_purchase_and_residual_kept():
    avg = average_cost_after_purchase(
        current_quantity=0, current_average_cost=Decimal(0),
        purchase_quantity=300, purchase_value_vnd=10_000_000, rounding_mode=ROUND_HALF_UP,
    )
    # 10.000.000 / 300 không chia hết: giữ phần lẻ, nhân lại ra đúng tổng giá vốn
    assert avg > Decimal("33333.33") and cost_basis_vnd(300, avg, rounding_mode=ROUND_HALF_UP) == 10_000_000


def test_closed_position_has_zero_cost_and_rejects_residual():
    assert average_cost_for_position(0, 0, rounding_mode=ROUND_HALF_UP) == 0
    with pytest.raises(ValueError):
        average_cost_for_position(0, 5, rounding_mode=ROUND_HALF_UP)


@pytest.mark.parametrize("kwargs", [
    {"current_quantity": -1, "current_average_cost": Decimal(1), "purchase_quantity": 1, "purchase_value_vnd": 1},
    {"current_quantity": 0, "current_average_cost": Decimal(0), "purchase_quantity": 0, "purchase_value_vnd": 1},
    {"current_quantity": 0, "current_average_cost": Decimal(0), "purchase_quantity": 1, "purchase_value_vnd": -1},
])
def test_average_cost_rejects_invalid_inputs(kwargs):
    with pytest.raises(ValueError):
        average_cost_after_purchase(rounding_mode=ROUND_HALF_UP, **kwargs)


def test_market_value_sums_quantity_times_mark():
    assert market_value_vnd({"ACB": (1000, 20350), "FPT": (200, 95000)}) == 20_350_000 + 19_000_000
    assert market_value_vnd({}) == 0
    with pytest.raises(ValueError):
        market_value_vnd({"ACB": (-100, 20000)})


def test_nav_formula():
    nav = NAVComponents(cash_vnd=900_000_000, securities_vnd=120_000_000, receivables_vnd=5_000_000,
                        payables_vnd=20_000_000, liabilities_vnd=0)
    assert nav.nav_vnd == 900_000_000 + 120_000_000 + 5_000_000 - 20_000_000
    with pytest.raises(ValueError):
        NAVComponents(cash_vnd=-1, securities_vnd=0)


def test_realized_profit_loss_after_fee_and_tax():
    # bán 1.000 cp giá 22.000, giá vốn 21.000/cp, phí 0,15%, thuế 0,1%
    gross, fee, tax = 22_000_000, 33_000, 22_000
    assert realized_profit_loss_vnd(gross_value_vnd=gross, fee_vnd=fee, tax_vnd=tax,
                                    cost_basis_vnd=21_000_000) == 945_000
    # bản demo không tính phí/thuế: lãi = giá trị bán - giá vốn
    assert realized_profit_loss_vnd(gross_value_vnd=gross, fee_vnd=0, tax_vnd=0, cost_basis_vnd=23_000_000) == -1_000_000
    with pytest.raises(ValueError):
        realized_profit_loss_vnd(gross_value_vnd=1, fee_vnd=-1, tax_vnd=0, cost_basis_vnd=0)
