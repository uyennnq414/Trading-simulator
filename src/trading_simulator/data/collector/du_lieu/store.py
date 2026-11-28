"""
Lưu dữ liệu theo ngày giao dịch: mỗi ngày một tệp data/YYYY-MM-DD.sqlite.

Bảng:
  quote    : phần ĐỘNG của cổ phiếu (sổ lệnh 3 bước giá, giá khớp, khối lượng, khối ngoại), chỉ lưu khi đổi
  static   : phần TĨNH (tham chiếu, trần, sàn, số CP niêm yết, sự kiện...), chỉ lưu khi đổi
  idx      : chỉ số (VNINDEX, VN30)
  session  : trạng thái phiên (PRE/ATO/LO/ATC/C...)
  raw      : bản gốc JSON của lần đầu thấy mỗi mã mỗi nguồn trong ngày, và các bản ghi bất thường
  event    : nhật ký bộ ghi (bắt đầu, dừng, chế độ, kết nối lại, lỗi, thống kê)
  trade    : từng lệnh khớp từ luồng SSI kèm NHÃN CHIỀU CHỦ ĐỘNG (B mua chủ động / S bán chủ động) — chỉ có
             trực tiếp, SSI không cho lấy lại về sau; dùng kiểm chứng Lee–Ready (K12)

Mọi thời điểm: ts (ISO 8601, +07:00) và ts_ms (mili-giây, để truy vấn nhanh).
Nguồn (src): ws | rest_vn30 | rest_hose | rest_index | rest_status | eod | ssi (bảng trade)
             | ssi_vn30 | ssi_hose | ssi_index (bộ ghi trực tiếp SSI khi không có NEO, thu_thap/thu_ssi.py)
"""

import hashlib
import json
import sqlite3
from datetime import date, datetime
from pathlib import Path

from trading_simulator.data.collector.du_lieu import normalize as N

SCHEMA_VERSION = "1"

_DYN = N.DYNAMIC_COLUMNS
_STATIC = [*N.STATIC_FIELDS, *N.STATIC_INT_FIELDS, "events_json"]
_IDX = ["index_code", "index_time", "value", "change", "pct_change", "total_vol", "total_val", "volume_delta",
        "advances", "declines", "no_change", "ceiling_count", "floor_count", "market_status"]


def _schema() -> str:
    dyn = ", ".join(f"{c} {'TEXT' if c in ('session', 'bid_text1', 'ask_text1') else ('REAL' if c == 'avg_price' else 'INTEGER')}" for c in _DYN)
    st = ", ".join(f"{c} {'INTEGER' if c in N.STATIC_INT_FIELDS else 'TEXT'}" for c in _STATIC)
    ix = ", ".join(f"{c} {'TEXT' if c in ('index_code', 'index_time', 'market_status') else ('REAL' if c in ('value', 'change', 'pct_change') else 'INTEGER')}" for c in _IDX)
    return f"""
    PRAGMA journal_mode=WAL;
    CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
    CREATE TABLE IF NOT EXISTS quote (id INTEGER PRIMARY KEY, ts_ms INTEGER NOT NULL, ts TEXT NOT NULL,
        src TEXT NOT NULL, symbol TEXT NOT NULL, {dyn}, avg_check INTEGER, partial INTEGER DEFAULT 0);
    CREATE INDEX IF NOT EXISTS ix_quote ON quote(symbol, ts_ms);
    CREATE TABLE IF NOT EXISTS static (id INTEGER PRIMARY KEY, ts_ms INTEGER NOT NULL, ts TEXT NOT NULL,
        src TEXT NOT NULL, symbol TEXT NOT NULL, {st});
    CREATE INDEX IF NOT EXISTS ix_static ON static(symbol, ts_ms);
    CREATE TABLE IF NOT EXISTS idx (id INTEGER PRIMARY KEY, ts_ms INTEGER NOT NULL, ts TEXT NOT NULL,
        src TEXT NOT NULL, {ix});
    CREATE TABLE IF NOT EXISTS session (id INTEGER PRIMARY KEY, ts_ms INTEGER NOT NULL, ts TEXT NOT NULL,
        src TEXT NOT NULL, market_code TEXT, status TEXT, raw_status TEXT, session_time TEXT);
    CREATE TABLE IF NOT EXISTS raw (id INTEGER PRIMARY KEY, ts TEXT NOT NULL, src TEXT NOT NULL,
        channel TEXT, item_key TEXT, reason TEXT, payload TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS event (id INTEGER PRIMARY KEY, ts TEXT NOT NULL, kind TEXT NOT NULL, detail TEXT);
    CREATE TABLE IF NOT EXISTS trade (id INTEGER PRIMARY KEY, ts_ms INTEGER NOT NULL, ts TEXT NOT NULL, src TEXT NOT NULL,
        symbol TEXT NOT NULL, t TEXT, price INTEGER, qty INTEGER, side TEXT, total_vol INTEGER);
    CREATE INDEX IF NOT EXISTS ix_trade ON trade(symbol, ts_ms);
    """


def _digest(values) -> str:
    return hashlib.sha1(json.dumps(values, default=str, ensure_ascii=False).encode()).hexdigest()


class DayStore:
    MAX_ANOMALY_RAW = 200

    def __init__(self, data_dir: Path, trading_date: date):
        data_dir.mkdir(parents=True, exist_ok=True)
        self.path = data_dir / f"{trading_date.isoformat()}.sqlite"
        self.conn = sqlite3.connect(self.path)
        self.conn.executescript(_schema())
        self.conn.execute("INSERT OR IGNORE INTO meta VALUES ('schema_version', ?)", (SCHEMA_VERSION,))
        self.conn.execute("INSERT OR IGNORE INTO meta VALUES ('trading_date', ?)", (trading_date.isoformat(),))
        self.conn.commit()
        self._last_dyn: dict[tuple, str] = {}
        self._last_static: dict[str, str] = {}
        self._static_val: dict[str, dict] = {}
        self._last_idx: dict[tuple, str] = {}
        self._state: dict[tuple, dict] = {}   # trạng thái đầy đủ mới nhất theo (src, symbol), dùng ghép tin thiếu
        self._seen_raw: set[tuple] = set()
        self._anomaly_raw = 0
        self.stats = {"quote": 0, "static": 0, "idx": 0, "session": 0, "duplicate": 0, "partial": 0,
                      "no_symbol": 0, "avg_check_fail": 0, "trade": 0}

    # ---------- cổ phiếu ----------
    def add_stock(self, src: str, m: dict, received: datetime, allow_partial: bool = False) -> bool:
        symbol = str(m.get("symbol") or "").strip().upper()
        ts, ts_ms = received.isoformat(timespec="milliseconds"), int(received.timestamp() * 1000)
        if not symbol:
            self.stats["no_symbol"] += 1
            self._raw(ts, src, "stock", None, "no_symbol", m, anomaly=True)
            return False
        if (src, symbol) not in self._seen_raw:
            self._seen_raw.add((src, symbol))
            self._raw(ts, src, "stock", symbol, "first_of_day", m)

        partial = 0
        if allow_partial and not N.is_full_message(m):
            # Tin chỉ có phần thay đổi: ghép với trạng thái trước (bỏ qua giá trị None trong tin mới)
            base = self._state.get((src, symbol), {})
            m = {**base, **{k: v for k, v in m.items() if v is not None}}
            partial = 1
            self.stats["partial"] += 1
        self._state[(src, symbol)] = m

        static, dyn = N.normalize_stock(m)
        if any(v is not None for k, v in static.items() if k != "events_json") or static["events_json"]:
            # Nguồn khác nhau có bộ trường tĩnh khác nhau (WebSocket không gửi tên công ty): ghép với bản trước của mã
            # để không ghi xen kẽ "có tên"/"không tên" (làm phình bảng static và có lúc tên mới nhất bị rỗng).
            truoc = self._static_val.get(symbol, {})
            static = {k: (v if v is not None else truoc.get(k)) for k, v in static.items()}
            self._static_val[symbol] = static
            st_key = _digest(static)
            if self._last_static.get(symbol) != st_key:
                self._last_static[symbol] = st_key
                cols = ["ts_ms", "ts", "src", "symbol", *_STATIC]
                self.conn.execute(f"INSERT INTO static({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                                  [ts_ms, ts, src, symbol, *[static[c] for c in _STATIC]])
                self.stats["static"] += 1

        dyn_key = _digest([dyn[c] for c in _DYN])
        if self._last_dyn.get((src, symbol)) == dyn_key:
            self.stats["duplicate"] += 1
            return False
        self._last_dyn[(src, symbol)] = dyn_key
        check = N.crosscheck_average(dyn)
        if check == 0:
            self.stats["avg_check_fail"] += 1
            self._raw(ts, src, "stock", symbol, "avg_check_fail", m, anomaly=True)
        cols = ["ts_ms", "ts", "src", "symbol", *_DYN, "avg_check", "partial"]
        self.conn.execute(f"INSERT INTO quote({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                          [ts_ms, ts, src, symbol, *[dyn[c] for c in _DYN], check, partial])
        self.stats["quote"] += 1
        return True

    # ---------- chỉ số ----------
    def add_index(self, src: str, m: dict, received: datetime) -> bool:
        row = N.normalize_index(m, received)
        if not row["index_code"]:
            self._raw(received.isoformat(), src, "index", None, "no_index_code", m, anomaly=True)
            return False
        key = (src, row["index_code"])
        d = _digest([row[c] for c in _IDX])
        if self._last_idx.get(key) == d:
            self.stats["duplicate"] += 1
            return False
        self._last_idx[key] = d
        if (src, "idx:" + row["index_code"]) not in self._seen_raw:
            self._seen_raw.add((src, "idx:" + row["index_code"]))
            self._raw(received.isoformat(), src, "index", row["index_code"], "first_of_day", m)
        cols = ["ts_ms", "ts", "src", *_IDX]
        self.conn.execute(f"INSERT INTO idx({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                          [int(received.timestamp() * 1000), received.isoformat(timespec="milliseconds"), src,
                           *[row[c] for c in _IDX]])
        self.stats["idx"] += 1
        return True

    # ---------- phiên ----------
    def add_session(self, src: str, m: dict, received: datetime) -> bool:
        row = N.normalize_session(m)
        key = (src, "session:" + str(row["market_code"]))
        d = _digest(row)
        if self._last_idx.get(key) == d:
            return False
        self._last_idx[key] = d
        self.conn.execute(
            "INSERT INTO session(ts_ms, ts, src, market_code, status, raw_status, session_time) VALUES (?,?,?,?,?,?,?)",
            [int(received.timestamp() * 1000), received.isoformat(timespec="milliseconds"), src,
             row["market_code"], row["status"], row["raw_status"], row["session_time"]])
        self.stats["session"] += 1
        return True

    # ---------- khớp lệnh SSI (có chiều chủ động) ----------
    def add_trade(self, src: str, m: dict, received: datetime) -> bool:
        """Tin topic `trade` của SSI: s, t, p, q, si (B/S), v. Bỏ tin không có mã hoặc giá."""
        sym = str(m.get("s") or "").strip().upper()
        price, qty = N.to_int(m.get("p")), N.to_int(m.get("q"))
        if not sym or not price:
            return False
        side = str(m.get("si") or "").strip().upper()[:1] or None
        self.conn.execute("INSERT INTO trade(ts_ms, ts, src, symbol, t, price, qty, side, total_vol) "
                          "VALUES (?,?,?,?,?,?,?,?,?)",
                          (int(received.timestamp() * 1000), received.isoformat(timespec="milliseconds"), src, sym,
                           str(m.get("t") or "")[:19], price, qty, side if side in ("B", "S") else None,
                           N.to_int(m.get("v"))))
        self.stats["trade"] += 1
        return True

    # ---------- khác ----------
    def _raw(self, ts, src, channel, key, reason, payload, anomaly=False):
        if anomaly:
            if self._anomaly_raw >= self.MAX_ANOMALY_RAW:
                return
            self._anomaly_raw += 1
        self.conn.execute("INSERT INTO raw(ts, src, channel, item_key, reason, payload) VALUES (?,?,?,?,?,?)",
                          (ts, src, channel, key, reason, json.dumps(payload, ensure_ascii=False, default=str)))

    def log_event(self, ts: datetime, kind: str, detail: str = "") -> None:
        self.conn.execute("INSERT INTO event(ts, kind, detail) VALUES (?,?,?)", (ts.isoformat(), kind, detail))
        self.conn.commit()

    def commit(self) -> None:
        self.conn.commit()

    def close(self) -> None:
        self.conn.commit()
        self.conn.close()
