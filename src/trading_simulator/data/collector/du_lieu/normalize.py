"""
Chuẩn hóa dữ liệu NEO API thành bản ghi có kiểu rõ ràng.

Căn cứ tài liệu NEO API (mục "Kiểu dữ liệu", "Quy ước đặc biệt", mục 4.6 và 6.2):
- Giá cổ phiếu là VNĐ, số nguyên
- bidPrice1/askPrice1 là CHUỖI, có thể chứa "ATO"/"ATC" -> tách thành giá số + nhãn chữ
- Trường null có thể vắng mặt hoặc bằng null -> None
- indexValue trên WebSocket là chuỗi -> số thực
- Múi giờ Asia/Ho_Chi_Minh

Bản ghi cổ phiếu được tách làm hai phần:
- STATIC: gần như không đổi trong ngày (tên, sàn, tham chiếu, trần, sàn, số CP niêm yết, sự kiện...)
- DYNAMIC: đổi liên tục (sổ lệnh, giá khớp, khối lượng, khối ngoại...)
"""

import json
import math
from datetime import date, datetime, time

from trading_simulator.data.collector.cau_hinh import VN_TZ


def to_number(v) -> float | None:
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return None if (isinstance(v, float) and math.isnan(v)) else float(v)
    if isinstance(v, str):
        s = v.strip().replace(",", "")
        if not s:
            return None
        try:
            return float(s)
        except ValueError:
            return None
    return None


def to_int(v) -> int | None:
    n = to_number(v)
    return None if n is None else int(round(n))


def split_price(v) -> tuple[int | None, str | None]:
    """'29750.0' -> (29750, None); 'ATO' -> (None, 'ATO'); None -> (None, None)."""
    p = to_int(v)
    if p is not None:
        return p, None
    if isinstance(v, str) and v.strip():
        return None, v.strip().upper()
    return None, None


def tick_hose(price: float | None) -> int:
    """Bước giá cổ phiếu HOSE (quy định HOSE 2025; khớp bảng trong tài liệu NEO API)."""
    if price is None or price < 10_000:
        return 10
    if price < 50_000:
        return 50
    return 100


STATIC_FIELDS = {
    "stock_name": "stockName", "exchange_code": "exchangeCode", "market_code": "marketCode",
    "stock_type": "stockType", "trading_date": "tradingDate", "trading_status": "tradingStatus",
    "stock_status": "stockStatus",
}
STATIC_INT_FIELDS = {
    "ref_price": "refPrice", "ceiling_price": "ceilingPrice", "floor_price": "floorPrice",
    "listed_share": "listedShare", "foreign_room": "foreignRoom",
}
DYNAMIC_INT_FIELDS = {
    "bid_vol1": "bidVol1", "bid_price2": "bidPrice2", "bid_vol2": "bidVol2",
    "bid_price3": "bidPrice3", "bid_vol3": "bidVol3",
    "ask_vol1": "askVol1", "ask_price2": "askPrice2", "ask_vol2": "askVol2",
    "ask_price3": "askPrice3", "ask_vol3": "askVol3",
    "last_price": "closePrice", "last_vol": "closeVol",
    "total_vol": "totalTradingVolume", "total_val": "totalTradingValue",
    "open_price": "openPrice", "high_price": "highPrice", "low_price": "lowPrice",
    "total_bid_qtty": "totalBidQTTY", "total_ask_qtty": "totalAskQTTY",
    "f_buy_vol": "foreignBuyVolume", "f_sell_vol": "foreignSellVolume",
    "f_buy_val": "foreignBuyValue", "f_sell_val": "foreignSellValue",
    "f_net_val": "foreignNetValue", "f_remain": "foreignRemain",
}
DYNAMIC_COLUMNS = [
    "session",
    "bid_price1", "bid_text1", "bid_vol1", "bid_price2", "bid_vol2", "bid_price3", "bid_vol3",
    "ask_price1", "ask_text1", "ask_vol1", "ask_price2", "ask_vol2", "ask_price3", "ask_vol3",
    "last_price", "last_vol", "total_vol", "total_val", "avg_price",
    "open_price", "high_price", "low_price", "total_bid_qtty", "total_ask_qtty",
    "f_buy_vol", "f_sell_vol", "f_buy_val", "f_sell_val", "f_net_val", "f_remain",
]
# Các khóa cốt lõi để nhận biết một tin WebSocket là "đầy đủ" hay "chỉ phần thay đổi"
CORE_KEYS = ("bidPrice1", "bidVol1", "askPrice1", "askVol1", "closePrice", "totalTradingVolume")


def normalize_stock(m: dict) -> tuple[dict, dict]:
    """Trả (static, dynamic) cho một bản ghi cổ phiếu (REST mục 4.6/4.7 hoặc WS stockInfo)."""
    static = {k: (str(m[src]).strip() if m.get(src) is not None else None) for k, src in STATIC_FIELDS.items()}
    static.update({k: to_int(m.get(src)) for k, src in STATIC_INT_FIELDS.items()})
    events = m.get("events")
    static["events_json"] = json.dumps(events, ensure_ascii=False, sort_keys=True) if events else None

    bid1, bid1_txt = split_price(m.get("bidPrice1"))
    ask1, ask1_txt = split_price(m.get("askPrice1"))
    dyn = {"session": (str(m.get("tradingSession")).strip() or None) if m.get("tradingSession") is not None else None,
           "bid_price1": bid1, "bid_text1": bid1_txt,
           "ask_price1": ask1, "ask_text1": ask1_txt, "avg_price": to_number(m.get("averagePrice"))}
    dyn.update({k: to_int(m.get(src)) for k, src in DYNAMIC_INT_FIELDS.items()})
    # REST có thể không có foreignNetValue -> tính từ mua - bán nếu đủ dữ liệu
    if dyn["f_net_val"] is None and dyn["f_buy_val"] is not None and dyn["f_sell_val"] is not None:
        dyn["f_net_val"] = dyn["f_buy_val"] - dyn["f_sell_val"]
    return static, {c: dyn.get(c) for c in DYNAMIC_COLUMNS}


def crosscheck_average(dyn: dict) -> int | None:
    """1 nếu tổng giá trị / tổng khối lượng khớp averagePrice trong 1 bước giá; 0 nếu lệch; None nếu không đủ dữ liệu."""
    vol, val, avg = dyn.get("total_vol"), dyn.get("total_val"), dyn.get("avg_price")
    if not vol or not val or not avg:
        return None
    return int(abs(val / vol - avg) <= tick_hose(avg))


def is_full_message(m: dict) -> bool:
    return all(k in m for k in CORE_KEYS)


def index_timestamp(date_str, time_str, received_at: datetime) -> str | None:
    """Ghép ngày + giờ thị trường ('14:45:10') thành ISO 8601 giờ Việt Nam."""
    if not time_str:
        return None
    s = str(time_str).strip()
    try:  # có thể đã là ISO đầy đủ
        dt = datetime.fromisoformat(s)
        return (dt if dt.tzinfo else dt.replace(tzinfo=VN_TZ)).astimezone(VN_TZ).isoformat()
    except ValueError:
        pass
    try:
        t = time.fromisoformat(s)
    except ValueError:
        return None
    d = received_at.astimezone(VN_TZ).date()
    if date_str:
        try:
            d = date.fromisoformat(str(date_str).strip()[:10])
        except ValueError:
            pass
    return datetime.combine(d, t, tzinfo=VN_TZ).isoformat()


def normalize_index(m: dict, received_at: datetime) -> dict:
    """Chỉ số: REST mục 4.3 hoặc WS marketInfo / marketVolume."""
    return {
        "index_code": m.get("indexCode"),
        "index_time": index_timestamp(m.get("dateString"), m.get("indexTime"), received_at),
        "value": to_number(m.get("indexValue")),
        "change": to_number(m.get("indexChange")),
        "pct_change": to_number(m.get("indexPercentChange")),
        "total_vol": to_int(m.get("totalVolume")),
        "total_val": to_int(m.get("totalValue")),
        "volume_delta": to_int(m.get("volume")),
        "advances": to_int(m.get("advances")),
        "declines": to_int(m.get("declines")),
        "no_change": to_int(m.get("noChange")),
        "ceiling_count": to_int(m.get("numberOfCe")),
        "floor_count": to_int(m.get("numberOfFl")),
        "market_status": m.get("marketStatus"),
    }


def normalize_session(m: dict) -> dict:
    t = m.get("time")
    iso = None
    if t:
        try:
            dt = datetime.fromisoformat(str(t).strip())
            iso = (dt if dt.tzinfo else dt.replace(tzinfo=VN_TZ)).astimezone(VN_TZ).isoformat()
        except ValueError:
            iso = None
    return {"market_code": m.get("marketCode"), "status": m.get("marketStatus"),
            "raw_status": m.get("rawMarketStatus"), "session_time": iso}


def parse_trading_date(v) -> date | None:
    """tradingDate có thể là 'yyyy-MM-dd...' hoặc 'dd/MM/yyyy' (tài liệu: kiểu date là dd/MM/yyyy)."""
    if not v:
        return None
    s = str(v).strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(s[:10], fmt).date()
        except ValueError:
            continue
    return None
