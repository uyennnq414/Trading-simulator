from datetime import datetime
from decimal import Decimal, localcontext
from uuid import UUID

from sqlalchemy import Integer, String, case, cast, exists, func, select
from sqlalchemy.orm import Session

from trading_simulator.data.database.models import (
    EventOutbox, Execution, ExecutionAccounting, IdempotencyRecord, Order, OrderEvent,
)


def execution_metrics(session: Session, account_id: UUID, source: str, start: datetime, end: datetime) -> dict:
    """Aggregate the order cohort accepted in [start, end) and its fills before end.

    One grouped query uses account/order keys. The Python side keeps a 512-row
    driver buffer, totals, and at most 100 displayed orders.
    """
    durable_scope = exists().where(
        EventOutbox.aggregate_type == "ORDER",
        EventOutbox.aggregate_id == Order.order_id,
        EventOutbox.event_type.like(f"MATCHING_PENDING:{source}:%"),
    )
    accepted_scope = exists().where(
        OrderEvent.order_id == Order.order_id,
        OrderEvent.event_type == "ACCEPTED",
        OrderEvent.payload["source"].as_string() == source,
    )
    orders = select(Order.order_id, Order.symbol, Order.side, Order.status).where(
        Order.account_id == account_id, Order.created_at >= start, Order.created_at < end,
        durable_scope | accepted_scope,
    ).cte()
    initial = OrderEvent.event_type == "ACCEPTED"
    amended = OrderEvent.event_type == "AMENDED"
    quantity = OrderEvent.payload["quantity"].as_integer()
    quantity_is_integer = func.json_type(OrderEvent.payload, "$.quantity") == "integer"
    previous_is_integer = func.json_type(OrderEvent.payload, "$.old_quantity") == "integer"
    previous = OrderEvent.payload["old_quantity"].as_integer()
    accepted = func.coalesce(OrderEvent.payload["accepted_at"].as_string(), OrderEvent.occurred_at)
    accepted_events = select(
        OrderEvent.order_id,
        func.sum(case((initial, 1), else_=0)).label("accepted_count"),
        func.max(case((initial, accepted))).label("accepted_at"),
        func.max(case((initial, OrderEvent.payload["slippage_reference"]["price_vnd"].as_integer()))).label("reference"),
        func.max(case((initial, OrderEvent.payload["slippage_reference"]["type"].as_string()))).label("reference_type"),
        func.sum(case((initial, quantity), (amended & (quantity > previous), quantity - previous), else_=0)).label("requested"),
        func.sum(case((initial, quantity), (amended, quantity - previous), else_=0)).label("net_quantity"),
        func.sum(case(
            (initial & ~(func.coalesce(quantity_is_integer, False) & (quantity > 0)), 1),
            (amended & ~(
                func.coalesce(quantity_is_integer, False) & (quantity > 0)
                & func.coalesce(previous_is_integer, False) & (previous > 0)
            ), 1),
            else_=0,
        )).label("invalid"),
    ).join(orders, orders.c.order_id == OrderEvent.order_id).where(
        initial | amended, OrderEvent.occurred_at < end,
    ).group_by(OrderEvent.order_id).cte()
    # SQLite's time functions are used for elapsed time only. Money stays integer/Decimal.
    def milliseconds(value):
        return func.unixepoch(value) * 1000 + cast(func.substr(cast(value, String), 21, 3), Integer)

    epoch_ms = milliseconds(Execution.executed_at)
    fills = select(
        Execution.order_id,
        func.count().label("execution_count"),
        func.sum(Execution.quantity).label("filled"),
        func.sum(Execution.price * Execution.quantity).label("value"),
        func.min(epoch_ms).label("first_ms"),
        func.max(epoch_ms).label("last_ms"),
        func.sum(epoch_ms).label("sum_ms"),
        func.count(epoch_ms).label("timed"),
    ).join(orders, orders.c.order_id == Execution.order_id).outerjoin(
        ExecutionAccounting, ExecutionAccounting.execution_id == Execution.execution_id,
    ).where(
        Execution.account_id == account_id, Execution.executed_at < end,
        ExecutionAccounting.reversed_by_journal_id.is_(None),
        (ExecutionAccounting.source == source) | ExecutionAccounting.execution_id.is_(None),
    ).group_by(Execution.order_id).cte()
    rows = session.execute(select(
        *orders.c,
        accepted_events.c.accepted_count, accepted_events.c.requested, accepted_events.c.net_quantity,
        accepted_events.c.invalid, milliseconds(accepted_events.c.accepted_at).label("accepted_ms"),
        accepted_events.c.reference, accepted_events.c.reference_type,
        fills.c.execution_count, fills.c.filled, fills.c.value, fills.c.first_ms,
        fills.c.last_ms, fills.c.sum_ms, fills.c.timed,
    ).outerjoin(accepted_events, accepted_events.c.order_id == orders.c.order_id).outerjoin(
        fills, fills.c.order_id == orders.c.order_id,
    ).order_by(orders.c.order_id).execution_options(yield_per=512))
    rejected_attempts = session.scalar(select(func.count()).select_from(IdempotencyRecord).where(
        IdempotencyRecord.operation == "ORDER_REJECTED",
        IdempotencyRecord.resource_id == account_id,
        IdempotencyRecord.created_at >= start, IdempotencyRecord.created_at < end,
        IdempotencyRecord.response_payload["source"].as_string() == source,
    )) or 0
    counts = dict.fromkeys(("NEW", "PENDING", "PARTIALLY_FILLED", "FILLED", "CANCEL_REQUESTED", "CANCELED", "REJECTED", "EXPIRED"), 0)
    counts["REJECTED"] = rejected_attempts
    accepted_count = requested = filled = execution_count = total_fill_value = 0
    reference_count = missing_reference = slippage = reference_value = 0
    latency_sum = first_total = first_count = full_total = full_count = 0
    unfilled = filled_orders = partial_orders = 0
    valid_quantity = valid_latency = True
    details = []
    with localcontext() as context:
        context.prec = 34
        for row in rows:
            counts[row.status] = counts.get(row.status, 0) + 1
            if row.status == "REJECTED":
                continue
            accepted_count += row.accepted_count == 1
            quantity_ok = row.accepted_count == 1 and not row.invalid and (row.net_quantity or 0) > 0
            requested += (row.requested or 0) if quantity_ok else 0
            valid_quantity &= quantity_ok
            qty, value, count = row.filled or 0, row.value or 0, row.execution_count or 0
            if not qty:
                unfilled += 1
            elif row.net_quantity is not None and qty == row.net_quantity:
                filled_orders += 1
            else:
                partial_orders += 1
            filled += qty
            total_fill_value += value
            execution_count += count
            reference = row.reference
            reference_ok = type(reference) is int and reference > 0 and row.reference_type == (
                "BEST_ASK" if row.side == "BUY" else "BEST_BID"
            )
            reference_count += reference_ok
            missing_reference += not reference_ok
            order_slippage = None
            if qty and reference_ok:
                ref_value = reference * qty
                order_slippage = value - ref_value if row.side == "BUY" else ref_value - value
                slippage += order_slippage
                reference_value += ref_value
            first = full = average = None
            if count:
                timing_ok = row.accepted_count == 1 and row.accepted_ms is not None and row.timed == count and row.first_ms >= row.accepted_ms
                valid_latency &= timing_ok
                if timing_ok:
                    first = row.first_ms - row.accepted_ms
                    total = row.sum_ms - row.accepted_ms * count
                    average = Decimal(total) / count
                    first_total += first
                    first_count += 1
                    latency_sum += total
                    if row.status == "FILLED" and qty == row.net_quantity:
                        full = row.last_ms - row.accepted_ms
                        full_total += full
                        full_count += 1
            if len(details) < 100:
                details.append({
                    "order_id": str(row.order_id), "symbol": row.symbol, "side": row.side,
                    "status": row.status, "filled_quantity": qty,
                    "average_fill_price_vnd": str(Decimal(value) / qty) if qty else None,
                    "first_fill_ms": first, "average_fill_ms": str(average) if average is not None else None,
                    "full_fill_ms": full, "slippage_vnd": order_slippage,
                    "slippage_bps": str(Decimal(order_slippage) / (reference * qty) * 10000) if order_slippage is not None else None,
                })
        return {
            "accepted_count": accepted_count, "statuses": counts, "execution_count": execution_count,
            "total_order_count": sum(counts.values()),
            "rejected_count": counts["REJECTED"],
            "rejection_rate": str(Decimal(counts["REJECTED"]) / sum(counts.values())) if sum(counts.values()) else None,
            "unfilled_count": unfilled, "filled_count": filled_orders, "partially_filled_count": partial_orders,
            "cancelled_count": counts["CANCELED"],
            "displayed_order_count": len(details),
            "fill_rate": str(Decimal(filled) / requested) if valid_quantity and 0 < requested and filled <= requested else None,
            "fill_rate_reason": "ORDER_HISTORY_INCOMPLETE" if not valid_quantity else (
                "NO_ACCEPTED_QUANTITY" if not requested else "INCONSISTENT_FILL_QUANTITY" if filled > requested else None
            ),
            "first_fill_ms": str(Decimal(first_total) / first_count) if valid_latency and first_count else None,
            "average_fill_ms": str(Decimal(latency_sum) / execution_count) if valid_latency and execution_count else None,
            "full_fill_ms": str(Decimal(full_total) / full_count) if valid_latency and full_count else None,
            # Cohort-level volume-weighted average: total fill value / total filled quantity.
            "average_fill_price_vnd": str(Decimal(total_fill_value) / filled) if filled else None,
            "slippage_vnd": slippage if reference_value else None,
            "slippage_bps": str(Decimal(slippage) / reference_value * 10000) if reference_value else None,
            "orders_with_reference": reference_count, "orders_without_reference": missing_reference,
            "orders": details,
        }
