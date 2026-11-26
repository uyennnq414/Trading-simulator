from decimal import Decimal, localcontext


def benchmark_return(beginning_index: Decimal, ending_index: Decimal) -> Decimal:
    """Calculate an exact Decimal endpoint return in O(1) time and memory."""
    if (
        not isinstance(beginning_index, Decimal)
        or not isinstance(ending_index, Decimal)
        or not beginning_index.is_finite()
        or not ending_index.is_finite()
        or beginning_index <= 0
        or ending_index <= 0
    ):
        raise ValueError("Benchmark endpoint values must be finite positive Decimals.")
    with localcontext() as context:
        context.prec = 34
        result = ending_index / beginning_index - Decimal(1)
    if not result.is_finite():
        raise ValueError("Benchmark return is not finite.")
    return result


def relative_return(portfolio_nav: list[int], benchmark_values: list[int]) -> Decimal:
    """Compare endpoint returns in O(1) time; histories must share dates/coverage."""
    if len(portfolio_nav) < 2 or len(benchmark_values) < 2:
        raise ValueError("Portfolio and benchmark need at least two aligned observations.")
    if portfolio_nav[0] <= 0 or benchmark_values[0] <= 0:
        raise ValueError("Initial values must be positive.")
    with localcontext() as context:
        context.prec = 34
        return (Decimal(portfolio_nav[-1]) / portfolio_nav[0] - 1) - (
            Decimal(benchmark_values[-1]) / benchmark_values[0] - 1
        )
