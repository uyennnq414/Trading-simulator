"""Ngày thanh toán T+2 theo lịch HOSE, chiều nghĩa vụ chứng khoán, chỉ số hiệu quả (lợi suất, sụt giảm tối đa)."""
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from trading_simulator.analytics.performance import (
    cumulative_return,
    performance_summary,
    portfolio_return,
)
from trading_simulator.analytics.risk_metrics import calculate_maximum_drawdown, maximum_drawdown
from trading_simulator.config.constants import OrderSide
from trading_simulator.core.settlement.securities_obligations import securities_obligation_quantity
from trading_simulator.finance.policies.trading_calendar import config_settlement_calendar


@pytest.mark.parametrize("trade_day, due", [
    (date(2026, 11, 11), date(2026, 11, 13)),   # thứ Tư -> thứ Sáu
    (date(2026, 11, 12), date(2026, 11, 16)),   # thứ Năm -> thứ Hai (bỏ cuối tuần)
    (date(2026, 11, 13), date(2026, 11, 17)),   # thứ Sáu -> thứ Ba
])
def test_t_plus_2_skips_non_trading_days(trade_day, due):
    calendar = config_settlement_calendar(trade_day)
    assert calendar is not None and calendar.due_date(trade_day, 2) == due


def test_t_plus_2_unknown_outside_calendar_coverage():
    calendar = config_settlement_calendar(date(2026, 11, 13))
    assert calendar.due_date(calendar.coverage_to + timedelta(days=1), 2) is None
    with pytest.raises(ValueError):
        calendar.due_date(date(2026, 11, 13), -1)


def test_securities_obligation_sign():
    assert securities_obligation_quantity(OrderSide.SELL, 100) == 100     # giao chứng khoán
    assert securities_obligation_quantity(OrderSide.BUY, 100) == -100     # nhận chứng khoán
    with pytest.raises(ValueError):
        securities_obligation_quantity(OrderSide.BUY, 0)


def test_portfolio_return_and_summary():
    assert portfolio_return(1_000_000_000, 1_050_000_000) == Decimal("0.05")
    assert portfolio_return(0, 10) is None
    summary = performance_summary([1_000_000_000, 990_000_000, 1_020_000_000])
    assert summary.absolute_return_vnd == 20_000_000 and summary.return_rate == Decimal("0.02")
    assert cumulative_return([Decimal("0.1"), Decimal("-0.1")]) == Decimal("-0.01")


def test_maximum_drawdown():
    assert maximum_drawdown([100, 120, 90, 130, 117]) == Decimal(30) / Decimal(120)
    assert maximum_drawdown([]) is None
    t0 = datetime(2026, 11, 13, 2, tzinfo=UTC)
    series = [(t0 + timedelta(minutes=i), nav) for i, nav in enumerate([100, 120, 90, 130, 117])]
    result = calculate_maximum_drawdown(series)
    assert result.vnd.value == 30 and result.vnd.peak_at == series[1][0] and result.vnd.trough_at == series[2][0]
    assert result.rate.value == Decimal(30) / Decimal(120)
