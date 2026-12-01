"""Khớp lệnh phiên định kỳ (ATO/ATC): thứ tự ưu tiên, trần 20% khối lượng phiên, lô 100; hàng đợi khớp liên tục."""
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4
from zoneinfo import ZoneInfo

from trading_simulator.config.constants import OrderSide, OrderStatus, OrderType
from trading_simulator.core.trading.matching_engine import PriorityOrderQueue
from trading_simulator.core.trading.oms import ManagedOrder, OrderManagementSystem
from trading_simulator.services.shared_runtime import SharedRuntime

VN = ZoneInfo("Asia/Ho_Chi_Minh")


def _row(side, order_type, price, minute, qty=1000, executed=0):
    return SimpleNamespace(
        order_id=uuid4(), side=side, order_type=order_type, limit_price=price, quantity=qty, executed_quantity=executed,
        priority_timestamp=datetime(2026, 11, 13, 9, minute, tzinfo=VN), sequence_number=minute,
    )


def _alloc(rows, price, volume, cap, ceiling=21800, floor=18900, depth=None):
    runtime = SharedRuntime(lambda: None)
    return runtime._auction_allocations(rows, "ATO", price, volume, cap, depth, ceiling=ceiling, floor=floor)


def test_buy_priority_ceiling_lo_then_ato_then_time():
    lo_ceiling_early = _row("BUY", "LIMIT", 21800, 1)
    ato = _row("BUY", "ATO", None, 2)
    lo_ceiling_late = _row("BUY", "LIMIT", 21800, 3)
    lo_below = _row("BUY", "LIMIT", 21000, 0)      # đặt sớm nhất nhưng giá thấp hơn trần
    order = [oid for oid, _ in _alloc([lo_below, ato, lo_ceiling_late, lo_ceiling_early], 20350, 100000, 100000)]
    assert order == [lo_ceiling_early.order_id, ato.order_id, lo_ceiling_late.order_id, lo_below.order_id]


def test_sell_priority_floor_lo_then_ato_by_time():
    ato_a, ato_b = _row("SELL", "ATO", None, 4), _row("SELL", "ATO", None, 2)
    lo_floor = _row("SELL", "LIMIT", 18900, 1)
    lo_above = _row("SELL", "LIMIT", 19500, 0)
    order = [oid for oid, _ in _alloc([ato_a, ato_b, lo_above, lo_floor], 20350, 100000, 100000)]
    assert order == [lo_floor.order_id, ato_b.order_id, ato_a.order_id, lo_above.order_id]


def test_shared_20pct_cap_round_lots_and_worse_limit_excluded():
    cap = int(38100 * 0.2) // 100 * 100           # 20% khối lượng phiên ATO, làm tròn lô 100
    a = _row("BUY", "ATO", None, 1, qty=5000)
    b = _row("BUY", "LIMIT", 20500, 2, qty=5000)
    worse = _row("BUY", "LIMIT", 20300, 0, qty=1000)   # giá mua thấp hơn giá khớp 20.350: không đủ điều kiện
    result = dict(_alloc([a, b, worse], 20350, 38100, cap))
    assert cap == 7600
    assert result == {a.order_id: 5000, b.order_id: 2600}
    assert all(quantity % 100 == 0 for quantity in result.values())


def test_limit_at_auction_price_waits_behind_visible_queue():
    lo = _row("BUY", "LIMIT", 20350, 1)
    assert _alloc([lo], 20350, 38100, 7600, depth=(((20350, 50000),), ())) == []   # hàng chờ phía trước > KL khớp
    lo2 = _row("BUY", "LIMIT", 20350, 1)
    assert dict(_alloc([lo2], 20350, 38100, 7600, depth=(((20350, 30000),), ()))) == {lo2.order_id: 1000}


def _managed(order_type, price, seq):
    return ManagedOrder(
        order_id=uuid4(), account_id=uuid4(), symbol="ACB", side=OrderSide.BUY, order_type=order_type, quantity=100,
        limit_price=price, status=OrderStatus.PENDING, priority_timestamp=datetime(2026, 11, 13, 2, tzinfo=UTC),
        sequence_number=seq, idempotency_key=uuid4().hex,
    )


def test_continuous_queue_mtl_first_auction_orders_skipped():
    oms = OrderManagementSystem()
    lo = oms.restore_order(_managed(OrderType.LIMIT, 20500, 1))
    mtl = oms.restore_order(_managed(OrderType.MTL, None, 2))
    ato = oms.restore_order(_managed(OrderType.ATO, None, 3))
    converted = oms.restore_order(_managed(OrderType.MTL, 20400, 4))   # MTL đã chuyển thành LO
    queue = PriorityOrderQueue()
    assert queue.enqueue(ato) is False
    for order in (lo, mtl, converted):
        assert queue.enqueue(order) is True
    assert [queue.pop(oms).order_id for _ in range(3)] == [mtl.order_id, lo.order_id, converted.order_id]
