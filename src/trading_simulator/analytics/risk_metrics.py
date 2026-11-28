from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, localcontext


@dataclass(frozen=True, slots=True)
class DrawdownResult:
    value: int | Decimal
    peak_at: datetime
    trough_at: datetime


@dataclass(frozen=True, slots=True)
class MaximumDrawdown:
    vnd: DrawdownResult
    rate: DrawdownResult | None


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
