# TRADING SIMULATOR

TRADING SIMULATOR là hệ thống mô phỏng giao dịch chứng khoán dựa trên dữ liệu thị trường lịch sử, không hỗ trợ giao dịch realtime hoặc giao dịch bằng tiền thật. Dữ liệu demo là dữ liệu thị trường thực tế đã được thu thập trước từ SSI API (09, 12, 13, 17/11) và NEO WebSocket (10, 11/11), đóng gói sẵn trong 6 ngày: 09, 10, 11, 12, 13/11/2026 (5 phiên liên tiếp) và 17/11/2026. Phạm vi dữ liệu tập trung vào HOSE, phục vụ mô phỏng giao dịch VN30. HNX và UPCoM không nằm trong phạm vi thu thập hiện tại. Giảng viên và người dùng có thể sử dụng trực tiếp dữ liệu demo mà không cần tài khoản API hoặc chạy bộ thu thập dữ liệu. Nếu muốn sử dụng thêm ngày giao dịch ngoài bộ dữ liệu demo, người dùng phải chủ động chạy bộ thu thập dữ liệu tại backend bằng SSI hoặc NEO API. Mỗi lần vận hành chọn một nhà cung cấp chính; một lệnh `collect.bat start` thu đủ 6 nhóm dữ liệu (Master Data, Quote, Trade, Index, OHLCV, Session). Ở chế độ NEO, hai nhóm NEO không có (Trade, OHLCV) được SSI tự bổ sung khi có khóa SSI. Sau khi thu thập, chuẩn hóa và kiểm tra chất lượng thành công, dữ liệu mới đủ điều kiện sẽ tự động được bổ sung vào kho Historical và sử dụng trực tiếp trên Trading Simulator mà không cần chỉnh sửa mã nguồn. Việc mở rộng dữ liệu là tùy chọn, không phải điều kiện bắt buộc để chạy bản demo.

**Trạng thái:** đã kiểm thử trên Linux (chất lượng dữ liệu, độ chính xác tài chính, không dùng dữ liệu tương lai, khôi phục sau sự cố, đồng thời, hiệu năng, hồi quy 66/66) và có bộ kiểm thử tự động `tests/` (46 bài, chạy bằng `test.bat`). Chưa kiểm thử cài đặt trên máy Windows sạch.

Tài liệu chi tiết:

- [docs/nghiep_vu_khop_lenh.md](docs/nghiep_vu_khop_lenh.md): quy tắc giao dịch, Hybrid Matching, ATO/ATC/MTL, Analytics.
- [docs/thu_thap_du_lieu.md](docs/thu_thap_du_lieu.md): bộ thu thập SSI/NEO, điều kiện công bố, giới hạn.
- [docs/lich_va_quy_tac.md](docs/lich_va_quy_tac.md): lịch giao dịch, luật HOSE, T+2, cách nạp lại cấu hình.

---

# PHẦN A. CHẠY BẢN DEMO

## Chạy nhanh (3 bước, Windows)

1. **Cài Python 3.12** (bản 3.12.10 trở lên) từ [python.org/downloads](https://www.python.org/downloads/). Khi cài, tick **"Add python.exe to PATH"**. Chỉ làm một lần.
2. **Lấy mã nguồn** bằng một trong hai cách:
   - Git: `git clone https://github.com/uyennnq414/Trading-simulator.git`
   - Hoặc trên GitHub chọn **Code → Download ZIP** rồi giải nén.
3. **Bấm đúp `install.bat`**, chờ tới khi thấy "Cài đặt hoàn tất", rồi **bấm đúp `start.bat`**. Trình duyệt tự mở [http://127.0.0.1:8501](http://127.0.0.1:8501).

Xong. Lần chạy đầu ứng dụng **tự mở một phiên mô phỏng 1.000.000.000 VND ảo** cho ngày mới nhất; không cần tài khoản API, không cần sửa file `.env`, không cần mạng (trừ lúc `install.bat` tải thư viện).

Dùng thử: ở Market Watch nhấn **Phát** (hoặc **Đổi ngày mô phỏng → Vào thẳng phiên 09:15**), chọn một mã trên bảng giá → **Đặt lệnh**; xem kết quả ở **Portfolio** và **Execution Analytics**. Nút **Giới thiệu & phương pháp** ở thanh bên giải thích dữ liệu, cách tính và giới hạn.

> Dùng cửa sổ lệnh thay vì bấm đúp: trong **Command Prompt** gõ `install.bat`, `start.bat`; trong **PowerShell** phải thêm `.\` ở đầu (`.\install.bat`, `.\start.bat`). macOS/Linux: `python3 setup.py --initialize-database` rồi `python3 start.py`.

## `install.bat` tự làm những gì

- kiểm tra Python 3.12, tạo môi trường `.venv` và cài thư viện (khóa phiên bản trong `requirements-ssi.lock`);
- tạo `.env` từ `.env.example` (bản demo không cần điền gì);
- giải nén 6 ngày demo và dữ liệu biểu đồ 1 tháng vào `data/market_data/`; gỡ ngày demo cũ 04/11, 06/11 nếu còn từ bản trước;
- tạo database và nạp cấu hình; database đã có thì **giữ nguyên dữ liệu**, nếu ở phiên bản cũ thì **tự sao lưu** vào `data/backup/` rồi nâng cấp.

Chạy lại `install.bat` bao nhiêu lần cũng được; dùng khi cập nhật mã nguồn mới.

## Mở, dừng, cập nhật

| Việc | Cách làm |
| --- | --- |
| Mở ứng dụng | `start.bat`. Mở lại đúng **ngày và phiên đang dùng** lần trước (lần đầu: ngày mới nhất, tự tạo phiên) |
| Đổi ngày / chọn phiên sáng, chiều | Trên giao diện: **Đổi ngày mô phỏng** (vài giây, không cần khởi động lại) |
| Dừng | Đóng tab trình duyệt (tự tắt sau khoảng 20 giây) hoặc `stop.bat` |
| Cập nhật bản mới | `stop.bat` → `git pull` (hoặc tải ZIP mới, chép `.env` cũ sang) → `install.bat` → `start.bat` |
| Mở một ngày cụ thể từ dòng lệnh (tùy chọn) | `start.bat --historical-at 2026-11-13T09:00:00+07:00 --confirm-switch` |
| Chỉ xem, không ghi dữ liệu (tùy chọn) | `start.bat --read-only-startup` |

Ghi chú:

- Sau khi mở lại một phiên đang dở, hệ thống cần khoảng 20 giây đến vài phút để dựng lại trạng thái thị trường tới mốc cũ; trong lúc đó lệnh mới có thể báo "sổ lệnh chưa được cập nhật", thử lại sau ít giây.
- Đổi ngày mô phỏng mở phiên mới 1 tỷ VND; phiên cũ được lưu trữ (lệnh chờ bị hủy, lịch sử giữ nguyên) trong cơ sở dữ liệu. Giao diện tự nạp phiên và tài khoản đang hoạt động: chỉ cần **Đổi ngày mô phỏng**, không có bước chọn hay gõ mã phiên/tài khoản.
- **Tự tắt khi đóng trình duyệt:** muốn giữ máy chủ chạy (ví dụ để demo nhiều lần), đặt `TRADING_SIMULATOR_AUTO_SHUTDOWN=0` trước khi chạy `start.bat`.

## Sử dụng trên giao diện

- **Phát / Dừng**, tốc độ x1/x5/x10; **Tua nhanh tới** 09:15, 11:30, 13:00, 14:30, 15:00 (xử lý lần lượt mọi dữ liệu và lệnh chờ trên đường đi nên có thể mất vài phút; trong lúc tua không đặt lệnh mới).
- **Vào thẳng phiên** (trong Đổi ngày mô phỏng): 09:00 cả ngày, 09:15 khớp liên tục sáng, 13:00 khớp liên tục chiều; sẵn sàng sau vài giây.
- **Đến T+2**: bật khi ngày đã chạy hết tới 15:00; tiến đồng hồ tới ngày thanh toán và tất toán các giao dịch đã khớp.
- Góc trên phải: **Dữ liệu tới** (mốc dữ liệu mới nhất đang dùng) và trạng thái **Đã kết nối / Đang chờ dữ liệu / Mất kết nối**.

## Dữ liệu demo

| Ngày | Nguồn | Dữ liệu | Khớp lệnh |
| --- | --- | --- | --- |
| 09, 13, 17/11/2026 | SSI | Quote và Trade đủ 30 mã VN30 | Bảng giá + giao dịch + ATO/ATC |
| 10/11/2026 | NEO WebSocket (bảng giá, chỉ số, trạng thái phiên); Trade ghi kèm từ luồng khớp lệnh SSI | Quote và Trade dày, khoảng 400 mã HOSE; bắt đầu ghi 09:01:51; Trade dừng lúc 14:29:21 | Bảng giá + giao dịch + ATO; **không có ATC** (không ghi được Trade phiên đóng cửa) |
| 11/11/2026 | NEO WebSocket (bảng giá, chỉ số, trạng thái phiên); Trade ghi kèm từ luồng khớp lệnh SSI | Quote và Trade đủ 30 mã VN30 | Bảng giá + giao dịch + ATO/ATC |
| 12/11/2026 | SSI | Quote và Trade dày, khoảng 390 mã HOSE | Bảng giá + giao dịch + ATO/ATC |

Cả 6 ngày đạt kiểm tra chất lượng khi thu thập: độ phủ bảng giá 100%, khoảng hở dài nhất từ 2 đến 19 giây.

Ngày 10 và 12/11 ghi dày hơn nhiều lần (nhiều cập nhật bảng giá mỗi giây), nên tua nhanh và phát x10 trên hai ngày này chậm hơn các ngày khác. Chỉ 30 mã VN30 được giao dịch; các mã HOSE khác chỉ có trong file dữ liệu.

Phạm vi gồm 30 mã VN30 trên HOSE và hai chỉ số VNINDEX, VN30. Tab HNX/UPCoM vẫn giữ trên bảng giá nhưng hiển thị "chưa có dữ liệu".

## Ba trang và 11 module

| Trang | Module |
| --- | --- |
| Market Watch | 01 Market Watch, 02 Trading Terminal, 03 OMS, 04 Matching Engine, 17 Exchange Rule Engine, 18 Trading Session Engine, 20 Trading Restriction |
| Portfolio | 05 Portfolio Management, 06 Buying Power & Cash, 10 Settlement & Clearing |
| Execution Analytics | 12 Execution Analytics |

Market Watch có các phần sau:

- bảng giá kiểu công ty chứng khoán;
- popup chi tiết mã kèm biểu đồ và nút **Đặt lệnh**;
- sổ lệnh với Sửa/Hủy/Ẩn;
- tab **Xếp hạng & phân tích thị trường**: độ rộng thị trường, xếp hạng % thay đổi 30 mã, top tăng/giảm/giá trị khớp, nhận định ngắn.

Portfolio có thêm khu **Phân tích & cảnh báo danh mục**: nhận định lãi/lỗ, đóng góp lãi/lỗ theo mã, cảnh báo tập trung (> 25% NAV), lỗ sâu (> 5% giá vốn), sức mua thấp, chờ thanh toán T+2, lệnh LO sắp hết hiệu lực.

Cả ba trang có chuông thông báo và toast. Thanh bên có mô tả mục tiêu, đối tượng và nút **Giới thiệu & phương pháp** (dữ liệu, phương pháp tính, giới hạn). Thanh trên cùng hiển thị trạng thái **Đã kết nối / Mất kết nối** và **Dữ liệu tới** (mốc dữ liệu mới nhất); khi mất kết nối, mọi trang hiện cảnh báo, khóa nút thao tác và không hiển thị số liệu cũ như số thật.

## Quy tắc giao dịch (tóm tắt)

- Tài khoản cơ sở **1.000.000.000 VND ảo**. Chỉ giao dịch mã VN30 HOSE của ngày đang phát, lô 100, phí và thuế bằng 0, thanh toán T+2.
- Loại lệnh theo phiên:

| Phiên | Lệnh nhận | Sửa/hủy |
| --- | --- | --- |
| ATO 09:00–09:15 | LO, ATO | Không |
| Liên tục 09:15–11:30, 13:00–14:30 | LO, MTL | Có (lệnh LO) |
| ATC 14:30–14:45 | LO, ATC | Không |

- Lệnh BUY LO giữ chỗ tiền theo giá đặt. BUY ATO/ATC/MTL giữ chỗ theo giá trần, phần dư được giải phóng sau khi khớp.
- ATO/ATC khớp tại giá khớp định kỳ thực tế. Phần chưa khớp tự hủy.
- LO chưa khớp sau ATO tiếp tục vào phiên liên tục. Mọi lệnh còn mở lúc kết thúc ngày, kể cả LO sau ATC, hết hiệu lực và được giải phóng giữ chỗ.
- Phiên định kỳ ưu tiên giá rồi thời gian (Quyết định 22/QĐ-HĐTV ngày 16/03/2026, Điều 22). ATO/ATC mang mức giá trần (mua) hoặc giá sàn (bán), nên LO giá trần/sàn nhập trước được khớp trước ATO/ATC nhập sau.
- MTL khớp ngay từ giá đối ứng tốt nhất; phần còn lại chuyển thành LO.
- Thiếu dữ liệu bắt buộc thì nút đặt lệnh bị khóa kèm lý do; dữ liệu vẫn xem được.
- Đây là mô phỏng trên dữ liệu đã ghi lại: thị trường không phản ứng với lệnh của người dùng.

Chi tiết cơ chế khớp, giả định thanh khoản và công thức Analytics: [docs/nghiep_vu_khop_lenh.md](docs/nghiep_vu_khop_lenh.md).

## Cấu hình (`.env`)

`install.bat` tự tạo `.env` từ [.env.example](.env.example). Bản demo **không cần sửa gì**. File `.env` không được đưa lên Git; không ghi khóa API vào mã nguồn hay log.

| Biến | Mặc định | Ý nghĩa |
| --- | --- | --- |
| `MARKET_DATA_SOURCE` | `SQLITE_HISTORICAL` | Nguồn dữ liệu giao dịch. Chỉ hỗ trợ Historical Replay (`start.py` luôn đặt giá trị này) |
| `TRADING_SIMULATOR_API_URL` | `http://127.0.0.1:8000` | Địa chỉ FastAPI mà giao diện Streamlit gọi tới |
| `TRADING_SIMULATOR_API_TIMEOUT` | `8` | Thời hạn chờ mỗi yêu cầu của giao diện (giây); tăng nếu máy chậm |
| `APP_HOST`, `APP_PORT` | `127.0.0.1`, `8000` | Địa chỉ FastAPI (chỉ nghe trên máy cục bộ) |
| `APP_ENV`, `APP_DEBUG` | `development`, `true` | Chế độ chạy |
| `LOG_LEVEL`, `LOG_FILE` | `INFO`, `logs/trading_simulator.log` | Mức và nơi ghi nhật ký backend (xoay vòng 10 MB × 5 file) |
| `INITIAL_CASH` | `1000000000` | Vốn ảo của mỗi phiên mô phỏng (VND) |
| `DEFAULT_EXCHANGE` | `HOSE` | Sàn mặc định |
| `SIMULATION_MODE` | `true` | Luôn là mô phỏng; không có giao dịch thật |
| `SETTLEMENT_POLL_INTERVAL_SECONDS` | `60` | Chu kỳ kiểm tra nghĩa vụ T+2 đến hạn |
| `DATA_PROVIDER` | `DISABLED` | Bộ thu thập tùy chọn: `DISABLED`, `SSI` hoặc `NEO` (một nhà cung cấp chính tại một thời điểm) |
| `SSI_API_KEY`, `SSI_API_SECRET` | trống | Khóa SSI FastConnect **Data** (chỉ đọc dữ liệu thị trường). Cần cho chế độ SSI; ở chế độ NEO dùng để bổ sung Trade và OHLCV |
| `SSI_BASE_URL`, `SSI_WS_URL`, `SSI_RPS` | xem file mẫu | Địa chỉ và giới hạn tốc độ gọi SSI |
| `NEO_USERNAME`, `NEO_PASSWORD`, `NEO_MODE`, `NEO_RPS` | trống / `auto` / `4` | Chỉ cần khi `DATA_PROVIDER=NEO` |

Hệ thống chỉ gọi API dữ liệu thị trường; không có mã nào gọi API đặt lệnh thật.

## Cấu trúc dữ liệu

**1. Dữ liệu thị trường lịch sử (chỉ đọc):** mỗi ngày một file SQLite `data/market_data/YYYY-MM-DD.sqlite`, do `install.bat` giải nén từ `data_sample/historical_demo/*.sqlite.gz`. Ngày thu thêm được công bố vào `data/market_data/SSI/` hoặc `data/market_data/NEO/`. Giá tính bằng VND nguyên, thời gian lưu kèm múi giờ (`ts`) và mili giây UTC (`ts_ms`).

| Bảng | Nội dung | Cột chính |
| --- | --- | --- |
| `meta` | Thông tin file | `schema_version`, `trading_date` |
| `quote` | Bảng giá 3 bước giá mua/bán theo thời gian | `ts_ms`, `symbol`, `session`, `bid_price1..3`, `bid_vol1..3`, `ask_price1..3`, `ask_vol1..3`, `last_price`, `total_vol` |
| `trade` | Từng lệnh khớp trên sàn | `ts_ms`, `symbol`, `t` (giờ sàn), `price`, `qty`, `total_vol`, `side` |
| `static` | Thông tin mã trong ngày | `symbol`, `ref_price`, `ceiling_price`, `floor_price`, `trading_status`, `stock_status` |
| `idx` | Chỉ số VNINDEX, VN30 | `index_code`, `value`, `change`, `pct_change`, `total_vol`, `total_val` |
| `session` | Trạng thái phiên của sàn | `market_code`, `status`, `session_time` |

File `*_supplement*.sqlite` bổ sung danh sách VN30 và dữ liệu ngày cho biểu đồ 1 tháng (`ohlcv`: giá mở/cao/thấp/đóng, khối lượng; `securities_summary`: tham chiếu, trần, sàn, khối lượng và giá trị khớp).

**2. Database nghiệp vụ:** `data/trading_simulator.db` (SQLite, tạo và nâng cấp bằng Alembic, migration trong `src/trading_simulator/data/database/migrations/`). Không đưa lên Git. Các nhóm bảng chính:

| Nhóm | Bảng |
| --- | --- |
| Phiên và tài khoản | `simulation_owners`, `simulation_sessions`, `simulation_accounts` |
| Lệnh và khớp | `orders`, `order_events`, `order_reservations`, `executions`, `liquidity_reservations`, `liquidity_consumptions` |
| Tiền và chứng khoán | `cash_balances`, `cash_ledger_entries`, `portfolio_positions`, `securities_ledger_entries`, `ledger_journals`, `ledger_postings` |
| Thanh toán T+2 | `settlement_obligations`, `settlement_audits` |
| Định giá và phân tích | `portfolio_snapshots`, `market_close_prices`, `position_episodes`, `execution_accounting` |
| Cấu hình quy tắc | `exchange_rule_configs`, `system_configs`, `module_configs`, `config_version_history` |
| Giao diện | `notification_states`, `order_view_states`, `audit_logs` |

**3. Cấu hình quy tắc (đọc khi chạy):** `src/trading_simulator/data/collector/config/luat_hose.json` (bước giá, lô, biên độ, giờ phiên, loại lệnh) và `ngay_nghi.json` (lịch nghỉ, dùng tính T+2).

## Kiểm thử tự động

Bấm đúp `test.bat` (hoặc `.venv\Scripts\python -m pytest`). `install.bat` đã cài sẵn pytest. Bộ kiểm thử chạy dưới 5 giây và không đụng tới dữ liệu đang dùng (ngày demo được giải nén vào thư mục tạm).

| File | Nội dung kiểm thử |
| --- | --- |
| `tests/test_finance_calculations.py` | Giá vốn bình quân, giá vốn còn lại, giá trị thị trường, NAV, lãi/lỗ đã thực hiện sau phí/thuế |
| `tests/test_exchange_rules.py` | Bước giá theo vùng giá, lô 100, biên độ ±7% và làm tròn trần/sàn, cửa sổ phiên, giá MTL chuyển thành LO |
| `tests/test_settlement_and_analytics.py` | Ngày thanh toán T+2 bỏ qua ngày nghỉ, chiều nghĩa vụ chứng khoán, lợi suất, lợi suất lũy kế, sụt giảm tối đa |
| `tests/test_auction_and_queue.py` | Khớp ATO/ATC: thứ tự ưu tiên giá rồi thời gian, trần 20% khối lượng phiên, lô 100; hàng đợi khớp liên tục |
| `tests/test_historical_replay.py` | Tái hiện trên dữ liệu thật 13/11/2026: nhận diện 30 lệnh khớp ATO và 30 ATC, bảng giá không dùng dữ liệu sau đồng hồ, chạy lại cho cùng kết quả |

## Nhật ký và chẩn đoán lỗi

| Nơi ghi | Nội dung |
| --- | --- |
| `logs/trading_simulator.log` | Backend: mọi phản hồi lỗi kèm mã HTTP, phương thức, đường dẫn và mã lý do (ví dụ `HTTP 409 POST /trading/orders reason=...`); lỗi không lường trước kèm traceback; file dữ liệu hỏng bị bỏ qua; lỗi phát lại, thanh toán, khôi phục |
| `.local/backend-console*.log` | Cửa sổ FastAPI (uvicorn), gồm lỗi khi khởi động |
| `.local/frontend-console-error.log` | Giao diện: mỗi lần gọi API thất bại (`CONNECT_ERROR`, `TIMEOUT`, `HTTP 4xx/5xx`) kèm đường dẫn; lỗi hiển thị trang kèm traceback |
| Giao diện | Thanh trên cùng báo **Mất kết nối** hoặc **Đang chờ dữ liệu**; lỗi nghiệp vụ được dịch sang tiếng Việt kèm mã kỹ thuật |

Log không ghi thân yêu cầu, tham số truy vấn hay khóa API.

## Giới hạn đã biết

- **Chỉ mô phỏng trên dữ liệu lịch sử.** Không giao dịch realtime, không tiền thật, không gửi lệnh tới sàn.
- **Thị trường không phản ứng với lệnh của người dùng.** Lệnh mô phỏng khớp dựa trên bảng giá và giao dịch đã ghi lại. Hàng đợi phía trước là ước tính từ khối lượng hiển thị. Phiên ATO/ATC chỉ được khớp tối đa 20% khối lượng khớp định kỳ thực tế.
- **Phạm vi:** 30 mã VN30 trên HOSE và hai chỉ số VNINDEX, VN30. HNX, UPCoM, chứng quyền, phái sinh chưa có dữ liệu.
- **Tài khoản:** chỉ tài khoản cơ sở. Không ký quỹ (margin), không bán khống, không lô lẻ. Phí và thuế bằng 0 (hàm lãi/lỗ đã hỗ trợ phí/thuế nhưng chính sách demo đặt bằng 0).
- **Dữ liệu demo:** 6 ngày (09–13/11 và 17/11/2026). Ngày 10/11 không có ATC vì luồng khớp lệnh dừng lúc 14:29:21. Ngày 10 và 12/11 ghi rất dày nên tua và phát nhanh chậm hơn.
- **Sổ lệnh phải "tươi":** nếu bảng giá của mã không cập nhật trong 5 giây, nút đặt lệnh tạm khóa kèm lý do.
- **Lịch giao dịch** chỉ có đầy đủ cho năm 2026. Ngày ngoài lịch chỉ xem, không đặt lệnh.
- **Biểu đồ 1 tháng** dùng giá ngày từ SSI đã điều chỉnh quyền và được quy đổi về giá thực bằng hệ số ước tính từ giá tham chiếu. Có thể lệch vài bước giá quanh ngày giao dịch không hưởng quyền.
- **Ứng dụng một người dùng, chạy trên máy cục bộ:** không có đăng nhập. Mỗi lúc chỉ có một phiên mô phỏng đang hoạt động; đổi ngày sẽ mở phiên mới. Phiên cũ vẫn lưu trong database nhưng không xem lại trên giao diện.
- **Nền tảng:** đã kiểm thử trên Linux; chưa kiểm thử cài đặt trên máy Windows sạch.

## Xử lý sự cố

| Hiện tượng | Cách xử lý |
| --- | --- |
| `install.bat` báo không tìm thấy Python 3.12 | Cài Python 3.12.10+ từ python.org, tick "Add python.exe to PATH", mở lại cửa sổ rồi chạy lại `install.bat` |
| PowerShell báo `install.bat is not recognized` | Gõ `.\install.bat` (thêm `.\`), hoặc bấm đúp file trong File Explorer |
| `start.bat` báo cổng 8000/8501 đang được sử dụng | Chạy `stop.bat`. Nếu vẫn báo: `netstat -ano \| findstr ":8000 :8501"`, rồi `taskkill /PID <số ở cột cuối> /T /F` |
| Giao diện báo **Mất kết nối dữ liệu** | Cửa sổ máy chủ đã tắt hoặc lỗi: chạy lại `start.bat`, bấm **Thử kết nối lại** |
| Hiện **Đang chờ dữ liệu từ máy chủ…** | Máy chủ đang bận (tua, nạp phiên, máy chậm). Không cần làm gì: trang tự cập nhật và tự thử lại. Máy quá chậm thì đặt `TRADING_SIMULATOR_API_TIMEOUT=20` (giây, mặc định 8) trong `.env` rồi chạy lại `start.bat` |
| Nút đặt lệnh bị khóa | Đọc lý do hiển thị cạnh nút (đồng hồ chưa phát, ngoài phiên, mã ngoài VN30, đang tua, sổ lệnh chưa cập nhật...) |
| Không thấy ngày nào / thiếu biểu đồ 1 tháng | Chạy lại `install.bat` |
| Không thấy file `.env` | Windows ẩn file bắt đầu bằng dấu chấm: bật View → Show → Hidden items (bản demo không cần sửa `.env`) |
| Cần gửi lỗi cho người hỗ trợ | Gửi các file trong `.local/` và `logs/` (không chứa khóa API); xem mục **Nhật ký và chẩn đoán lỗi** |

---

# PHẦN B. BẢO TRÌ VÀ MỞ RỘNG DỮ LIỆU (TÙY CHỌN)

Bộ thu thập chạy riêng ở backend, độc lập với ứng dụng. Bộ thu thập lỗi không ảnh hưởng tới demo. Chỉ gọi API dữ liệu thị trường của HOSE/VN30.

**1. Chọn một nhà cung cấp chính** trong `.env`.

```ini
DATA_PROVIDER=SSI          # DISABLED (mặc định) | SSI | NEO
SSI_API_KEY=...            # chế độ SSI; ở chế độ NEO dùng để bổ sung Trade + OHLCV
SSI_API_SECRET=...
NEO_USERNAME=...           # chỉ khi dùng NEO
NEO_PASSWORD=...
```

| Nhóm dữ liệu | `SSI` | `NEO` + khóa SSI | `NEO`, không khóa SSI |
| --- | --- | --- | --- |
| Master Data, Quote, Index, Session | SSI | NEO | NEO |
| Trade | SSI | SSI (bổ sung) | không có |
| OHLCV + tổng hợp ngày | SSI | SSI (bổ sung) | không có |

Một lệnh `collect.bat start` lấy đủ cả 6 nhóm ở hai cột đầu; OHLCV được tự tải sau phiên, trước khi công bố. `collect.bat status` in dòng `data_groups` cho biết chế độ hiện tại lấy được những nhóm nào.

**2. Chạy bộ thu thập.**

```powershell
collect.bat start --background   # tự thu 08:55–15:05 mỗi ngày giao dịch
collect.bat status               # trạng thái, ngày đã thu, ngày đã công bố
collect.bat stop                 # dừng an toàn (đổi nhà cung cấp: stop, sửa .env, start)
collect.bat history              # SSI: tải bù dữ liệu cho biểu đồ 1 tháng (hoặc bấm đúp thu_bieu_do_thang.bat)
collect.bat check 2026-11-25     # kiểm tra một ngày, không công bố
collect.bat publish 2026-11-25   # kiểm tra rồi công bố
```

**3. Dữ liệu mới tự vào kho Historical.**

- Sau phiên, ngày đạt kiểm tra chất lượng được công bố vào `data/market_data/<SSI|NEO>/`.
- File công bố chỉ đọc và không bao giờ bị ghi đè.
- Ngày mới tự xuất hiện trong **Đổi ngày mô phỏng**, không cần sửa mã hay chạy migration.

**4. Bổ sung lịch năm mới.**

1. Thêm ngày nghỉ của năm vào `src/trading_simulator/data/collector/config/ngay_nghi.json`.
2. Thêm năm đó vào `nam_day_du`.
3. Khởi động lại ứng dụng và bộ thu thập.

Hiện lịch đầy đủ cho năm 2026. Ngày ngoài phạm vi lịch là `NEEDS_CALENDAR`: chỉ xem, không đặt lệnh.

**Giới hạn chính:**

- NEO không cung cấp Trade và OHLCV; hai nhóm này luôn đến từ SSI. Chạy NEO không có khóa SSI thì ngày đó chỉ khớp theo bảng giá, không có ATO/ATC và thiếu nến biểu đồ 1 tháng.
- Nếu SSI chậm ra số liệu cuối ngày quá số lần thử lại, ngày vẫn được công bố nhưng thiếu nến ngày đó: chạy `collect.bat history`.
- Ngày thiếu rổ VN30 30 mã không được công bố.
- Dữ liệu SSI/NEO thuộc nhà cung cấp; không phân phối lại.

Chi tiết: [docs/thu_thap_du_lieu.md](docs/thu_thap_du_lieu.md) và [docs/lich_va_quy_tac.md](docs/lich_va_quy_tac.md).

## Cây thư mục

```text
install.bat / start.bat / stop.bat / collect.bat / test.bat
setup.py / start.py / stop.py / collect.py
.env.example    mẫu cấu hình (không chứa khóa thật)
src/trading_simulator/
  data/         LỚP DỮ LIỆU: Historical Replay (ingestion/), bộ thu thập SSI/NEO (collector/), SQLite, migrations
  api/ssi/      kết nối SSI (chỉ API dữ liệu thị trường)
  core/         LỚP NGHIỆP VỤ: quy tắc sàn, OMS, khớp lệnh, sức mua, T+2
  finance/      LỚP TÀI CHÍNH: giá vốn, NAV, lãi/lỗ, Ledger, lịch thanh toán
  analytics/    chỉ số hiệu quả, sụt giảm, Execution Analytics
  services/     điều phối runtime, thanh toán, ghi sổ
  api/routes/   FastAPI (giao diện chỉ gọi qua HTTP)
  app/          LỚP GIAO DIỆN: Streamlit, ba trang (pages/); app/main.py khởi động FastAPI
tests/          kiểm thử tự động (pytest)
data_sample/    6 ngày demo (.gz), seed quy tắc
docs/           tài liệu chi tiết
```
