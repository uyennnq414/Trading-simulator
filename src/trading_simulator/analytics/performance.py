from dataclasses import dataclass
from decimal import Decimal, localcontext


@dataclass(frozen=True, slots=True)
class PerformanceSummary:
    starting_nav_vnd: int
    ending_nav_vnd: int
    absolute_return_vnd: int
    return_rate: Decimal | None


def performance_summary(nav_series: list[int]) -> PerformanceSummary:
    """Summarize a NAV series in O(n) time and O(1) auxiliary space."""
    if not nav_series:
        raise ValueError("At least one NAV observation is required.")
    start, end = nav_series[0], nav_series[-1]
    change = nav_change_vnd(start, end)
    return PerformanceSummary(
        start,
        end,
        change,
        portfolio_return(start, end),
    )


def nav_change_vnd(beginning_nav: int, ending_nav: int) -> int:
    """Return an exact VND difference in O(1); this is not an investment return."""
    if type(beginning_nav) is not int or type(ending_nav) is not int:
        raise TypeError("NAV values must be integers in VND.")
    return ending_nav - beginning_nav


def portfolio_return(beginning_nav: int, ending_nav: int) -> Decimal | None:
    """Calculate endpoint return in Decimal; beginning NAV must be positive."""
    if type(beginning_nav) is not int or type(ending_nav) is not int:
        raise TypeError("NAV values must be integer VND.")
    if beginning_nav <= 0:
        return None
    with localcontext() as context:
        context.prec = 34
        return Decimal(ending_nav) / Decimal(beginning_nav) - Decimal(1)


def cumulative_return(daily_returns: list[Decimal]) -> Decimal:
    """Compound a validated sequence of daily returns in O(n) time and O(1) space."""
    with localcontext() as context:
        context.prec = 34
        growth = Decimal(1)
        for value in daily_returns:
            if not isinstance(value, Decimal) or not value.is_finite():
                raise ValueError("Daily returns must be finite Decimal values.")
            growth *= Decimal(1) + value
        return growth - Decimal(1)
