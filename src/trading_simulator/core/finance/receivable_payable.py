from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from trading_simulator.data.database.models import CashAdvance, SettlementObligation


@dataclass(frozen=True, slots=True)
class ReceivablePayableTotals:
    receivables_vnd: int
    payables_vnd: int
    cash_advance_liability_vnd: int


class ReceivablePayableManager:
    """Aggregate unsettled account obligations in bounded indexed queries."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def totals(self, account_id: UUID) -> ReceivablePayableTotals:
        values = self._session.execute(
            select(
                func.coalesce(
                    func.sum(
                        case(
                            (SettlementObligation.side == "SELL", SettlementObligation.net_value_vnd),
                            else_=0,
                        )
                    ),
                    0,
                ),
                func.coalesce(
                    func.sum(
                        case(
                            (SettlementObligation.side == "BUY", SettlementObligation.net_value_vnd),
                            else_=0,
                        )
                    ),
                    0,
                ),
            ).where(
                SettlementObligation.account_id == account_id,
                SettlementObligation.status.notin_(("SETTLED", "REVERSED")),
            )
        ).one()
        advance_liability = self._session.scalar(
            select(
                func.coalesce(
                    func.sum(CashAdvance.amount_vnd + CashAdvance.fee_vnd),
                    0,
                )
            ).where(
                CashAdvance.account_id == account_id,
                CashAdvance.status == "OPEN",
            )
        )
        return ReceivablePayableTotals(
            receivables_vnd=int(values[0]),
            payables_vnd=int(values[1]),
            cash_advance_liability_vnd=int(advance_liability or 0),
        )
