from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, localcontext
from itertools import pairwise


@dataclass(frozen=True, slots=True)
class DrawdownResult:
    value: int | Decimal
    peak_at: datetime
    trough_at: datetime


@dataclass(frozen=True, slots=True)
class MaximumDrawdown:
    vnd: DrawdownResult
    rate: DrawdownResult | None


@dataclass(frozen=True, slots=True)
class RiskMetricResult:
    value: Decimal | None
    status: str
    reason: str | None = None


with localcontext() as _decimal_context:
    _decimal_context.prec = 34
    _ANNUALIZATION = Decimal(252).sqrt()
_MIN_DAILY_RETURNS = 30


def calculate_maximum_drawdown(
    observations: Iterable[tuple[datetime, int]],
) -> MaximumDrawdown | None:
    """Calculate MDD in O(n) time and O(1) auxiliary memory.

    Input must be the complete, validated sequence in (timestamp, id) order.
    Equal peaks and equal maxima keep their first occurrence.
    """
    iterator = iter(observations)
    try:
        first_at, first_nav = next(iterator)
    except StopIteration:
        return None

    peak_nav = first_nav
    peak_at = first_at
    max_vnd = 0
    vnd_peak_at = first_at
    vnd_trough_at = first_at
    rate_peak_at: datetime | None = first_at if first_nav > 0 else None
    rate_trough_at: datetime | None = first_at if first_nav > 0 else None
    max_rate = Decimal(0)
    has_positive_peak = first_nav > 0

    for current_at, current_nav in iterator:
        if current_nav > peak_nav:
            peak_nav = current_nav
            peak_at = current_at
        absolute_drawdown = peak_nav - current_nav
        if absolute_drawdown > max_vnd:
            max_vnd = absolute_drawdown
            vnd_peak_at = peak_at
            vnd_trough_at = current_at
        if peak_nav > 0:
            with localcontext() as context:
                context.prec = 34
                rate = Decimal(absolute_drawdown) / Decimal(peak_nav)
            if not has_positive_peak or rate > max_rate:
                max_rate = rate
                rate_peak_at = peak_at
                rate_trough_at = current_at
            has_positive_peak = True

    return MaximumDrawdown(
        vnd=DrawdownResult(max_vnd, vnd_peak_at, vnd_trough_at),
        rate=(
            DrawdownResult(max_rate, rate_peak_at, rate_trough_at)
            if has_positive_peak and rate_peak_at is not None and rate_trough_at is not None
            else None
        ),
    )


def maximum_drawdown(nav_series: list[int]) -> Decimal | None:
    """Return maximum drawdown rate in O(n) time and O(1) auxiliary space."""
    if not nav_series:
        return None
    peak = nav_series[0]
    max_drawdown = Decimal(0)
    has_positive_peak = peak > 0
    for nav in nav_series[1:]:
        peak = max(peak, nav)
        if peak > 0:
            max_drawdown = max(
                max_drawdown, Decimal(peak - nav) / Decimal(peak)
            )
            has_positive_peak = True
    return max_drawdown if has_positive_peak else None


def period_returns(nav_series: list[int]) -> tuple[Decimal, ...]:
    """Calculate adjacent returns in O(n) time and O(n) output space."""
    with localcontext() as context:
        context.prec = 34
        returns: list[Decimal] = []
        for previous, current in pairwise(nav_series):
            if previous <= 0:
                raise ValueError("Previous NAV must be positive to calculate return.")
            returns.append(Decimal(current - previous) / Decimal(previous))
        return tuple(returns)


def annualized_volatility(daily_returns: Sequence[Decimal]) -> RiskMetricResult:
    """Sample daily return deviation times sqrt(252); O(n) time, O(1) memory."""
    values = _validated_returns(daily_returns)
    if isinstance(values, RiskMetricResult):
        return values
    if len(values) < _MIN_DAILY_RETURNS:
        return _unavailable("INSUFFICIENT_DAILY_RETURNS")
    with localcontext() as context:
        context.prec = 34
        mean, sample_deviation = _mean_and_sample_deviation(values)
        volatility = sample_deviation * _ANNUALIZATION
    del mean
    return _available(volatility)


def annualized_return(portfolio_return: Decimal | None, daily_return_count: int) -> RiskMetricResult:
    """Annualize a continuous daily series after 252 observations using Decimal."""
    if portfolio_return is None:
        return _unavailable("PORTFOLIO_RETURN_UNAVAILABLE")
    if daily_return_count < 252:
        return _unavailable("INSUFFICIENT_DAILY_RETURNS")
    if not portfolio_return.is_finite():
        return _unavailable("INVALID_RETURN_SERIES")
    base = Decimal(1) + portfolio_return
    if base < 0:
        return _unavailable("INVALID_ANNUALIZATION_BASE")
    with localcontext() as context:
        context.prec = 34
        if base == 0:
            return _available(Decimal(-1))
        exponent = Decimal(252) / Decimal(daily_return_count)
        try:
            result = base.__pow__(exponent) - Decimal(1)
        except (ArithmeticError, ValueError):
            return _unavailable("ANNUALIZATION_FAILED")
    return _available(result)


def calmar_ratio(
    annualized_return: Decimal | None, maximum_drawdown_rate: Decimal | None
) -> RiskMetricResult:
    """Divide annualized return by MDD rate when both inputs are available."""
    if annualized_return is None:
        return _unavailable("ANNUALIZED_RETURN_UNAVAILABLE")
    if maximum_drawdown_rate is None:
        return _unavailable("MAXIMUM_DRAWDOWN_RATE_UNAVAILABLE")
    if maximum_drawdown_rate == 0:
        return _unavailable("ZERO_DENOMINATOR")
    if not annualized_return.is_finite() or not maximum_drawdown_rate.is_finite():
        return _unavailable("INVALID_INPUT")
    return _available(annualized_return / maximum_drawdown_rate)


def _validated_returns(values: Sequence[Decimal]) -> Sequence[Decimal] | RiskMetricResult:
    if any(not isinstance(value, Decimal) or not value.is_finite() for value in values):
        return _unavailable("INVALID_RETURN_SERIES")
    return values


def _mean_and_sample_deviation(values: Sequence[Decimal]) -> tuple[Decimal, Decimal]:
    count = Decimal(len(values))
    mean = sum(values, Decimal(0)) / count
    squared_deviation = sum(((value - mean) ** 2 for value in values), Decimal(0))
    return mean, (squared_deviation / Decimal(len(values) - 1)).sqrt()


def _available(value: Decimal) -> RiskMetricResult:
    if not value.is_finite():
        return _unavailable("INVALID_RESULT")
    return RiskMetricResult(value=value, status="AVAILABLE")


def _unavailable(reason: str) -> RiskMetricResult:
    return RiskMetricResult(value=None, status="UNAVAILABLE", reason=reason)


