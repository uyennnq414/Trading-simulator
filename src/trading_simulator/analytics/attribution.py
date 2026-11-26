from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal


def contribution_by_symbol(start_values: Mapping[str, int], end_values: Mapping[str, int]) -> dict[str, int]:
    """Return mark-to-mark VND contributions in O(n) time over unique symbols."""
    symbols = start_values.keys() | end_values.keys()
    return {symbol: end_values.get(symbol, 0) - start_values.get(symbol, 0) for symbol in symbols}


@dataclass(frozen=True, slots=True)
class ClosedTradeMetrics:
    number_of_closed_trades: int
    win_rate: Decimal | None
    average_profit_vnd: Decimal | None
    average_loss_vnd: Decimal | None
    profit_factor: Decimal | None
    payoff_ratio: Decimal | None
    expectancy_vnd: Decimal | None


def closed_trade_metrics(net_pnl_vnd: Iterable[int]) -> ClosedTradeMetrics:
    """Summarize already-classified closed trades in O(n) time and O(1) memory.

    This function never decides whether an execution closes a trade; callers must
    provide one net P&L value per valid, fully closed trade.
    """
    count = wins = losses = 0
    positive_total = negative_total = 0
    net_total = 0
    for pnl in net_pnl_vnd:
        if type(pnl) is not int:
            raise TypeError("Closed-trade P&L must be integer VND.")
        count += 1
        net_total += pnl
        if pnl > 0:
            wins += 1
            positive_total += pnl
        elif pnl < 0:
            losses += 1
            negative_total += -pnl

    if count == 0:
        return ClosedTradeMetrics(0, None, None, None, None, None, None)
    average_profit = Decimal(positive_total) / wins if wins else None
    average_loss = Decimal(negative_total) / losses if losses else None
    profit_factor = (
        Decimal(positive_total) / Decimal(negative_total)
        if negative_total
        else None
    )
    payoff = (
        average_profit / average_loss
        if average_profit is not None and average_loss
        else None
    )
    return ClosedTradeMetrics(
        number_of_closed_trades=count,
        win_rate=Decimal(wins) / Decimal(count),
        average_profit_vnd=average_profit,
        average_loss_vnd=average_loss,
        profit_factor=profit_factor,
        payoff_ratio=payoff,
        expectancy_vnd=Decimal(net_total) / Decimal(count),
    )


def asset_allocation(
    market_values_vnd: Mapping[str, int],
) -> dict[str, Decimal] | None:
    """Return symbol weights for a nonzero securities market value in O(n)."""
    if any(type(value) is not int or value < 0 for value in market_values_vnd.values()):
        raise ValueError("Market values must be nonnegative integer VND.")
    total = sum(market_values_vnd.values())
    if total == 0:
        return None
    return {
        symbol: Decimal(value) / Decimal(total)
        for symbol, value in market_values_vnd.items()
    }
