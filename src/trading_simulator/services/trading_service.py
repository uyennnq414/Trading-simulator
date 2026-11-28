from collections.abc import Callable
from datetime import UTC, date, datetime
from uuid import UUID

from sqlalchemy.orm import Session

from trading_simulator.core.market.liquidity_pool import SharedMarketLiquidityPool
from trading_simulator.core.market.market_state import MarketState
from trading_simulator.core.trading.execution import ExecutionRecorder
from trading_simulator.core.trading.trading_terminal import TradingTerminal
from trading_simulator.models.execution import Execution
from trading_simulator.services.ledger_posting_service import LedgerPostingService
from trading_simulator.services.settlement_service import SettlementService


class TradingService:
    """Bind execution posting to matching and expose settlement orchestration."""

    def __init__(
        self,
        session: Session,
        terminal: TradingTerminal,
        *,
        posting_service: LedgerPostingService | None = None,
    ) -> None:
        self._terminal = terminal
        self._recorder = ExecutionRecorder(session)
        self._posting = posting_service or LedgerPostingService(session)
        self._posting.bind(self._recorder)
        self._settlement = SettlementService(session, posting_service=self._posting)

    async def match_order(
        self,
        order_id: UUID,
        *,
        exchange: str,
        liquidity: SharedMarketLiquidityPool,
        market_state: MarketState,
        tick_rule: dict[str, object],
        band_rule: dict[str, object],
        matching_until: datetime | None = None,
        lot_size: int = 1,
        ssi_book_eligible: Callable[[datetime], bool] | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> list[Execution]:
        return await self._terminal.match_order(
            order_id,
            exchange=exchange,
            liquidity=liquidity,
            market_state=market_state,
            execution_recorder=self._recorder,
            tick_rule=tick_rule,
            band_rule=band_rule,
            matching_until=matching_until,
            lot_size=lot_size,
            ssi_book_eligible=ssi_book_eligible,
            clock=clock,
        )

    async def execute_auction(
        self,
        allocations: list[tuple[UUID, int]],
        *,
        price: int,
        liquidity: SharedMarketLiquidityPool,
        tick_rule: dict[str, object],
        band_rule: dict[str, object],
        lot_size: int,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        prepare: Callable[[], bool] | None = None,
        finish: Callable[[list[Execution]], None] | None = None,
    ) -> list[Execution]:
        """Historical ATO/ATC fills with the same OMS, liquidity, execution and ledger path as matching."""
        return await self._terminal.execute_allocations(
            allocations, price=price, liquidity=liquidity, execution_recorder=self._recorder,
            tick_rule=tick_rule, band_rule=band_rule, lot_size=lot_size, clock=clock,
            prepare=prepare, finish=finish,
        )

    def settle_due(self, *, as_of: date, page_size: int = 100) -> int:
        """Settle an indexed, bounded batch using the shared ledger posting service."""
        return self._settlement.settle_due(as_of=as_of, page_size=page_size)
