from collections.abc import Sequence
from decimal import Decimal


def downsample_points(points: Sequence[tuple[int, int]], max_points: int) -> tuple[tuple[int, int], ...]:
    """Uniformly downsample chart data in O(n) time and O(k) output space."""
    if max_points < 2:
        raise ValueError("max_points must be at least 2.")
    if len(points) <= max_points:
        return tuple(points)
    last = len(points) - 1
    indexes = {(i * last) // (max_points - 1) for i in range(max_points)}
    return tuple(points[i] for i in sorted(indexes))


def normalize_equity_curve(
    snapshots: Sequence[tuple[str, int | None]],
) -> tuple[dict[str, str | int | None], ...]:
    """Project persisted NAV points to chart coordinates in O(n) time and space."""
    return tuple(
        {"x": timestamp, "y_vnd": nav}
        for timestamp, nav in snapshots
    )


def normalize_drawdown_chart(
    points: Sequence[tuple[str, int | None, Decimal | None]],
) -> tuple[dict[str, str | int | Decimal | None], ...]:
    """Project service-calculated running drawdowns without recalculating them."""
    return tuple(
        {"x": timestamp, "drawdown_vnd": absolute, "drawdown_rate": rate}
        for timestamp, absolute, rate in points
    )
