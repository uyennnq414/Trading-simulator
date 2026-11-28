# TRADING SIMULATOR

TRADING SIMULATOR là hệ thống mô phỏng giao dịch chứng khoán dựa trên dữ liệu thị trường lịch sử, không hỗ trợ giao dịch realtime hoặc giao dịch bằng tiền thật. Dữ liệu demo là dữ liệu thị trường thực tế đã được thu thập trước từ SSI API và đóng gói sẵn trong 6 ngày: 04, 06, 09, 11, 13 và 17/11/2026. Phạm vi dữ liệu tập trung vào HOSE, phục vụ mô phỏng giao dịch VN30. HNX và UPCoM không nằm trong phạm vi thu thập hiện tại. Giảng viên và người dùng có thể sử dụng trực tiếp dữ liệu demo mà không cần tài khoản API hoặc chạy bộ thu thập dữ liệu. Nếu muốn sử dụng thêm ngày giao dịch ngoài bộ dữ liệu demo, người dùng phải chủ động chạy bộ thu thập dữ liệu tại backend bằng SSI hoặc NEO API. Chỉ được lựa chọn một trong hai API, không chạy song song. Sau khi thu thập, chuẩn hóa và kiểm tra chất lượng thành công, dữ liệu mới đủ điều kiện sẽ tự động được bổ sung vào kho Historical và sử dụng trực tiếp trên Trading Simulator mà không cần chỉnh sửa mã nguồn. Việc mở rộng dữ liệu là tùy chọn, không phải điều kiện bắt buộc để chạy bản demo.

**Trạng thái:** `IMPLEMENTED_NOT_VERIFIED`. Bản này chưa được chạy kiểm thử, lint, build hay migration sau khi tích hợp bộ thu thập. Bộ thu thập chưa được chạy với tài khoản SSI/NEO thật trong bản tích hợp này.

- **Phần A** dành cho giảng viên và người dùng chạy bản demo (không cần tài khoản API).
- **Phần B** dành cho người bảo trì muốn thu thập và bổ sung ngày giao dịch mới.

---

# PHẦN A. CHẠY BẢN DEMO

## A1. Yêu cầu

- Windows 10/11 (cũng chạy được trên macOS/Linux bằng lệnh `python`).
- Python **3.12.10 trở lên trong nhánh 3.12**.
- Cần mạng (hoặc kho package nội bộ) cho lần cài thư viện đầu tiên. Khi chạy demo thì không cần mạng và không cần tài khoản API.

## A2. Cài đặt

Giải nén ZIP, mở thư mục dự án và chạy **`install.bat`** (nhấn đúp). Có thể dùng lệnh tương đương:

```powershell
python setup.py --initialize-database
```

Setup làm các việc sau:

1. Tạo `.venv` và cài thư viện theo `pyproject.toml` và `requirements-ssi.lock`.
2. Tạo `.env` từ `.env.example` nếu chưa có. Bản demo không cần điền gì.
3. Giải nén 6 ngày demo và các file bổ sung từ `data_sample/historical_demo/` vào `data/market_data/`. File đã có không bị ghi đè.
4. Tạo database nghiệp vụ `data/trading_simulator.db` ở Alembic head, rồi nạp cấu hình (quy tắc sàn, lịch) theo cơ chế insert-only.

Với database đã có, setup giữ nguyên revision và không chạy migration.

## A3. Chạy và dừng

| Việc | Windows | Lệnh tương đương |
| --- | --- | --- |
| Mở ứng dụng | `start.bat` | `.venv\Scripts\python.exe start.py` |
| Mở phiên mới 1 tỷ VND cho một ngày | `start.bat --historical-at 2026-11-13T09:00:00+07:00 --confirm-switch` | như bên trái với `start.py` |
| Chỉ xem, không ghi nghiệp vụ | `start.bat --read-only-startup` | |
| Dừng | `stop.bat` | `.venv\Scripts\python.exe stop.py` |

Mở [Trading Simulator](http://127.0.0.1:8501). FastAPI lắng nghe tại [127.0.0.1:8000](http://127.0.0.1:8000).

- Không truyền `--historical-at` thì ứng dụng mở **ngày mới nhất** trong kho Historical.
- Historical Replay là chế độ giao dịch duy nhất. `start.py` luôn đặt `MARKET_DATA_SOURCE=SQLITE_HISTORICAL`, kể cả khi `.env` cũ còn `SSI_REALTIME`. Backend không mở kết nối SSI/NEO.
- Để tiếp tục phiên đang mở sau khi khởi động lại, chọn cùng ngày và bỏ `--confirm-switch`. Đồng hồ được phục hồi theo mốc đã lưu.
- Trong Market Watch, nút **Đổi ngày mô phỏng** mở phiên mới cho ngày đã chọn. Nút này tự chạy `stop.py` rồi `start.py` (khoảng 10–20 giây). Danh sách ngày gồm 6 ngày demo và mọi ngày đã được bộ thu thập công bố (Phần B).

## A4. Dữ liệu demo

| Ngày | Dữ liệu | Khớp lệnh |
| --- | --- | --- |
| 04/11/2026 | Quote REST/EOD, không có bảng Trade | Chỉ theo bảng giá (quote-only) |
| 06, 11/11/2026 | Quote REST và WebSocket, có Trade | Bảng giá + giao dịch |
| 09, 13, 17/11/2026 | Quote luồng SSI HOSE/VN30, có Trade | Bảng giá + giao dịch |

- Phạm vi gồm 30 mã VN30 trên HOSE và hai chỉ số VNINDEX, VN30. Danh mục VN30 của mỗi ngày lấy từ chính file ngày đó. File `2026-11-27_supplement.sqlite` chứa danh mục VN30 đã xác minh (hiệu lực 26/11/2025–26/11/2026).
- OHLCV ngày và Securities Summary của demo đọc từ `2026-11-17_supplement_demo.sqlite`.
- Tab HNX và UPCoM vẫn giữ trên bảng giá nhưng hiển thị "chưa có dữ liệu", vì hai sàn này không thuộc phạm vi thu thập.
- **Đơn vị.** Theo quy ước người dùng đã xác nhận cho kho demo: giá là VND/cổ phiếu, khối lượng là số cổ phiếu, hệ số quy đổi bằng 1.

## A5. Ba trang và 11 module

| Trang | Module |
| --- | --- |
| Market Watch | 01 Market Watch, 02 Trading Terminal (mục lệnh), 03 OMS, 04 Matching Engine, 17 Exchange Rule Engine, 18 Trading Session Engine, 20 Trading Restriction |
| Portfolio | 05 Portfolio Management, 06 Buying Power & Cash, 10 Settlement & Clearing |
| Execution Analytics | 12 Execution Analytics |

**Market Watch** gồm các phần sau:

- Thanh điều khiển: ngày, trạng thái phiên, tốc độ x1/x5/x10, Phát/Dừng/Làm mới/Đến T+2, Đổi ngày mô phỏng.
- Thẻ chỉ số VN-Index, VN30.
- Bảng giá VN30 · HOSE · HNX · UPCoM: trần/sàn/TC, ba bước giá mua/bán, khớp lệnh, tổng KL, cao/thấp. Bảng tự làm mới mỗi 3 giây.
- Nhấn một mã để mở popup gồm thông tin giá, nến 1 phút trong ngày, nến ngày một tháng, độ sâu ba bước giá, lịch sử khớp và nút **Đặt lệnh**.
- Dưới bảng giá có sổ lệnh (Sửa/Hủy/Ẩn/Hiện lại), quy tắc sàn và tổng hợp cuối ngày.

Cả ba trang có chuông thông báo và toast (5 giây) cho các sự kiện sau:

- đặt lệnh;
- khớp toàn bộ hoặc khớp một phần;
- sửa, hủy, ẩn lệnh;
- lệnh bị từ chối;
- tự hủy khi đóng phiên;
- hoàn tất T+2.

## A6. Quy tắc giao dịch mô phỏng

- **Vốn và loại lệnh:** tài khoản cơ sở với **1.000.000.000 VND ảo**. Lệnh BUY/SELL loại LO, ATO, ATC, MTL (mục A6b), lô chẵn 100, chỉ mã VN30 HOSE của ngày đang phát. Phí và thuế bằng 0. Thanh toán T+2 theo lịch đã nạp.
- **Exchange Rule Engine:** bước giá, biên độ, lô, trạng thái mã và khung phiên HOSE lấy từ `config/luat_hose.json` (kế thừa OrderTempo, hiệu lực từ 05/05/2025, không giới hạn theo 6 ngày demo). Lịch giao dịch và lịch thanh toán T+2 lấy từ `config/ngay_nghi.json`. Bộ thu thập dùng chung hai file này (xem B11).
- **Khớp lệnh Hybrid `VISIBLE_DEPTH_SNAPSHOT_AND_TRADE_THROUGH`:**
  - Lệnh ăn ngay khớp theo ba bước giá quan sát. Lượng khả dụng ở một mức bằng lượng hiển thị, trừ phần đang giữ chỗ, trừ phần phiên đã khớp ở mức đó trong 60 giây gần nhất.
  - Lệnh chờ khớp khi dữ liệu có giao dịch chạm hoặc xuyên giá đặt. Nếu chạm đúng giá, phải tiêu hết hàng đợi phía trước.
  - Khối lượng làm tròn xuống lô 100. Quote phải còn hiệu lực trong 5 giây mô phỏng. Ưu tiên giá–thời gian được giữ.
  - Ngày không có Trade chỉ khớp theo bảng giá.
  - Đây là mô phỏng trên dữ liệu quan sát: thị trường ghi lại không phản ứng với lệnh của người dùng.
- **Sửa/hủy:**
  - Hủy chỉ giải phóng phần còn giữ chỗ.
  - Sửa giữ thứ tự ưu tiên khi giữ nguyên giá và giảm khối lượng.
  - Hủy, sửa và khớp của cùng mã được tuần tự hóa (khóa theo mã, `BEGIN IMMEDIATE`).
- **Không dùng dữ liệu tương lai:** mọi truy vấn bị giới hạn bởi đồng hồ mô phỏng. OHLCV/Summary của ngày đang phát chỉ hiện sau 15:00.
- **Thiếu dữ liệu bắt buộc thì không khớp.** Khi một ngày thiếu quy tắc/lịch có nguồn, tham chiếu/trần/sàn, phiên liên tục hoặc độ sâu hợp lệ, nút đặt lệnh bị khóa và hiển thị lý do. Dữ liệu vẫn xem được.

## A6b. Lệnh ATO, ATC và MTL

| Phiên (giờ mô phỏng) | Loại lệnh nhận | Sửa/hủy |
| --- | --- | --- |
| ATO 09:00–09:15 | LO, ATO | Không (mọi lệnh) |
| Liên tục 09:15–11:30, 13:00–14:30 | LO, MTL | Có (lệnh LO) |
| ATC 14:30–14:45 | LO, ATC | Không (mọi lệnh) |

Danh sách lấy từ `luat_hose.json` (`phien[].lenh`, `phien[].huy`, kế thừa OrderTempo). Hộp đặt lệnh chỉ hiện các loại hợp lệ của phiên đang phát; ATO/ATC/MTL không có ô giá. Backend kiểm tra lại toàn bộ.

**Giữ chỗ tài sản (Buying Power).**

- Lệnh BUY LO giữ chỗ theo giá đặt × khối lượng. Lệnh BUY ATO/ATC/MTL giữ chỗ theo **giá trần** × khối lượng; hộp đặt lệnh hiển thị số tiền này.
- Lệnh SELL giữ chỗ chứng khoán khả dụng theo khối lượng đặt.
- Mỗi lần khớp ghi nghĩa vụ thanh toán theo giá và khối lượng thực tế, rồi tính lại phần giữ chỗ còn lại.
- Phần MTL chuyển thành LO được giữ chỗ lại theo giá LO mới × khối lượng chưa khớp. Phần bị hủy hoặc dư được giải phóng.
- Thiếu trần/sàn chính thức, thiếu sức mua hoặc thiếu chứng khoán khả dụng thì không nhận lệnh.

**ATO/ATC – Historical Auction Matching.**

- **Khi nào thực thi:** lệnh được nhận và giữ chỗ ngay khi đặt. Lệnh chỉ thực thi khi đồng hồ mô phỏng tới lần khớp định kỳ thực tế cuối cùng của mã, lúc 09:15 hoặc 14:45.
- **Nhận diện khớp định kỳ:** không mặc định mọi Trade tại 09:15/14:45 là khớp định kỳ. Một chuỗi Trade chỉ được nhận là khớp định kỳ khi đủ các điều kiện:
  - có giờ sàn đúng 09:15:00 hoặc 14:45:00;
  - liên tiếp theo thứ tự nhận và cùng một giá;
  - khối lượng lũy kế nối liền: ATO bắt đầu từ 0 (lần khớp đầu tiên trong ngày), ATC bắt đầu đúng tại khối lượng lũy kế của Trade liền trước.

  Giá khớp định kỳ là giá của chuỗi này. Hệ thống không tự tính lại giá đấu giá từ ba bước giá.
- **Thứ tự ưu tiên:** ATO/ATC trước (theo thời gian), sau đó LO theo giá tốt hơn rồi theo thời gian.
  - LO mua cao hơn (bán thấp hơn) giá khớp được xét khớp.
  - LO bằng giá khớp dùng cơ chế hàng đợi của Hybrid Matching. Khối lượng hiển thị cùng phía tại giá đó trong Quote cuối cùng của phiên định kỳ được coi là hàng đợi phía trước.
- **Thanh khoản dùng chung:** mỗi chiều, mỗi mã, mỗi phiên mô phỏng chỉ có floor(20% × khối lượng khớp định kỳ thực tế / 100) × 100 cổ phiếu. Phần này chia cho mọi lệnh và mọi tài khoản của phiên mô phỏng, không cấp riêng cho từng lệnh. Tham số `thanh_khoan_dinh_ky_pct` nằm trong `luat_hose.json`.
- **Sau phiên định kỳ:**
  - phần ATO/ATC chưa khớp tự hủy và được giải phóng giữ chỗ (trạng thái Hết hạn);
  - LO còn lại tiếp tục vào phiên liên tục (sau ATO) hoặc chờ đến khi đóng phiên (sau ATC).
- **Không sửa/hủy** bất kỳ lệnh nào trong ATO/ATC, kể cả LO, ở cả frontend và backend. Lệnh ATO/ATC luôn bị khóa.
- **Mỗi lần thực thi được đánh dấu** theo phiên mô phỏng, mã và phiên định kỳ, nên không khớp lặp khi khởi động lại.
- **Điều kiện dữ liệu** xét theo từng mã, từng phiên và từng ngày, không cố định danh sách ngày:
  - 09, 11, 13, 17/11/2026 đủ dữ liệu cho cả 30 mã VN30;
  - 06/11/2026 chỉ có Trade của ACB và BID;
  - 04/11/2026 không có Trade.

  Mã hoặc ngày thiếu dữ liệu vẫn hiển thị dữ liệu phiên định kỳ, nhưng khóa đặt lệnh trong phiên đó và ghi lý do.

**MTL – Market to Limit (cả 6 ngày, hai phiên liên tục).**

- Không nhập giá. Lệnh khớp ngay từ giá đối ứng tốt nhất, lần lượt qua các mức trong Quote ba bước giá. Phần này dùng chung Quote-based Matching và Shared Liquidity Pool hiện có.
- Không có thanh khoản đối ứng hợp lệ ngay lúc nhận: lệnh bị hủy và giải phóng giữ chỗ.
- Khớp một phần: phần còn lại chuyển thành LO.
  - BUY: giá khớp cuối cùng của chính lệnh + 1 bước giá, tối đa bằng giá trần.
  - SELL: giá khớp cuối cùng − 1 bước giá, tối thiểu bằng giá sàn.
  - Giá được tính bằng `gia_mtl_con_lai()`/`them_buoc()` của OrderTempo, xử lý đúng ngưỡng bước giá 10.000 và 50.000 VND.
- Phần LO tiếp tục tham gia Hybrid Matching. Lệnh giữ nguyên order ID, loại lệnh gốc (MTL), lịch sử khớp và liên kết Ledger.
- Chuyển đổi được ghi thành sự kiện `MTL_CONVERTED`. Sổ lệnh hiển thị "MTL→LO <giá>".

**Sổ lệnh và thông báo.**

- Sổ lệnh hiển thị loại lệnh gốc/hiện tại, giá chuyển đổi MTL, khối lượng đã khớp và còn lại. Nút Sửa/Hủy bị khóa kèm lý do trong ATO/ATC.
- Chuông và toast có thêm các thông báo: khớp định kỳ, chuyển MTL thành LO, hủy MTL do không có đối ứng, hủy phần ATO/ATC chưa khớp.

**Analytics.**

- MTL chuyển thành LO vẫn là một lệnh gốc.
- Slippage của MTL dùng Best Ask/Bid hợp lệ lúc tiếp nhận. Slippage của ATO/ATC là N/A vì không có benchmark phù hợp.
- Độ trễ khớp tính theo đồng hồ mô phỏng, gồm cả thời gian chờ khớp định kỳ.
- NAV, giá vốn, P&L, Ledger, T+2, phí và thuế không đổi.

**Giới hạn dữ liệu.**

- Dữ liệu chỉ có ba bước giá (không phải Level 2 đầy đủ) và không tách sổ lệnh ATO/ATC của thị trường. Vì vậy:
  - mức 20% chỉ là giả định thanh khoản;
  - hàng đợi phía trước là ước tính từ khối lượng hiển thị;
  - thị trường ghi lại không phản ứng với lệnh của người dùng.
- Việc một mã có dữ liệu khớp định kỳ hay không được biết từ file ngày đã thu thập (chỉ dùng để quyết định khóa/mở đặt lệnh). Giá và khối lượng khớp chỉ được dùng khi đồng hồ tới lần khớp định kỳ cuối cùng.

## A7. Cách đọc Execution Analytics

- **NAV Change** = NAV cuối − NAV đầu. **Portfolio Return** = NAV cuối / NAV đầu − 1. Cần hai mốc hợp lệ, NAV đầu dương và không có dòng tiền ngoài.
- **Fill Rate** = lượng khớp / lượng tiếp nhận. **Average Fill Price** = tổng giá trị khớp / lượng khớp.
- **Slippage:**
  - BUY = giá khớp bình quân − Best Ask lúc tiếp nhận. SELL = Best Bid lúc tiếp nhận − giá khớp bình quân.
  - Giá trị dương là bất lợi. Bps tính trên tổng giá trị tham chiếu.
- **Latency** đo từ lúc OMS tiếp nhận đến lần khớp đầu, đến trung bình các lần khớp và đến lần khớp đủ.
- **Realized / Unrealized P&L**, Win Rate, Profit Factor lấy từ sổ cái và các lần đóng vị thế. **Drawdown** so với đỉnh NAV đã quan sát.

## A8. Nâng cấp database cũ lên `0030`

Revision `0030_order_view_notification_state` chỉ thêm hai bảng hiển thị (ẩn lệnh, trạng thái thông báo). Bản cài mới tự lên 0030. Với database đã có:

1. Dừng ứng dụng.
2. Sao lưu `data/trading_simulator.db`.
3. Chạy:

```powershell
$env:PYTHONPATH = (Join-Path (Get-Location) "src")
.\.venv\Scripts\python.exe -m alembic upgrade head
```

Thêm ngày dữ liệu mới **không** cần migration.

## A9. Xử lý sự cố

- **"Cổng 8000/8501 đang được sử dụng":** chạy `stop.bat` rồi mở lại.
- **Không thấy ngày nào:** chạy lại `install.bat` để giải nén dữ liệu demo vào `data/market_data/`.
- **Nút đặt lệnh bị khóa:** đọc lý do hiển thị cạnh nút. Ví dụ: đồng hồ chưa phát, ngoài phiên liên tục, mã ngoài VN30, hoặc ngày thiếu quy tắc/lịch có nguồn.
- **Nhật ký:**
  - `.local/` lưu console backend/frontend và nhật ký đổi ngày.
  - `logs/` lưu log ứng dụng.

---

# PHẦN B. BẢO TRÌ VÀ MỞ RỘNG DỮ LIỆU

## B1. Tổng quan

Bộ thu thập là phần tùy chọn, chạy riêng ở backend bằng lệnh `collect.py`. Nó độc lập với FastAPI và Streamlit: tắt bộ thu thập hoặc bộ thu thập lỗi không ảnh hưởng tới demo.

Mã nguồn nằm trong `src/trading_simulator/data/collector/`. Đây là mã thu thập OrderTempo được tái sử dụng nguyên vẹn, gồm:

- kết nối, đăng nhập, REST, WebSocket;
- lịch 08:55–15:05;
- khử trùng lặp, kết nối lại, thử lại;
- chuẩn hóa;
- `DayStore` ghi SQLite theo ngày;
- báo cáo chất lượng;
- khóa nhịp tim;
- tải lịch sử SSI.

Phần thêm mới chỉ là lớp điều phối `pipeline.py` và CLI `collect.py`. Lớp này lo chọn nhà cung cấp, khóa dùng chung, vòng lặp hằng ngày, cuối ngày, kiểm tra tương thích, công bố và chuyển lịch sử SSI sang file bổ sung.

Luồng dữ liệu:

```text
SSI hoặc NEO (chỉ API dữ liệu thị trường)
  -> data/collector/<PROVIDER>/YYYY-MM-DD.sqlite        đang ghi, Trading Simulator KHÔNG đọc
  -> cuối ngày (SSI): ssi_lich_su.sqlite (OHLCV, tổng hợp, trần/sàn) có thử lại
  -> kiểm tra chất lượng + tương thích
  -> data/market_data/<PROVIDER>/YYYY-MM-DD.sqlite      đã công bố, chỉ đọc, không ghi đè
     data/market_data/SSI/YYYY-MM-DD_supplement_ssi.sqlite, YYYY-MM-DD.manifest.json
  -> Historical Replay tự nhận ngày mới
     -> Market Watch -> Replay -> Hybrid Matching -> OMS -> Ledger -> Settlement -> Portfolio -> Analytics -> Notifications
```

Dữ liệu thu được không bao giờ đi thẳng vào Matching Engine. Matching chỉ đọc file đã công bố, qua cùng adapter Historical Replay như 6 ngày demo.

## B2. Phạm vi thu thập

- **HOSE:**
  - danh mục mã, bảng giá;
  - tổng hợp ngày và OHLCV ngày (SSI);
  - tham chiếu/trần/sàn và trạng thái mã;
  - trạng thái phiên.
- **VN30:** sổ lệnh ba bước giá và giao dịch khớp.
  - SSI có Trade theo từng lệnh khớp.
  - NEO chỉ có Quote, nên ngày NEO khớp theo bảng giá.
- **Chỉ số:** VNINDEX và VN30.
- **Danh mục VN30 trong ngày:**
  - Lấy từ API đúng ngày: SSI `/api/v3/data/securitiesByBoard?index=VN30`, NEO `/stock/stockDetailByIndex?indexCode=VN30`.
  - Lưu thành dòng `static` nguồn `ssi_vn30`/`rest_vn30` có `trading_date` của ngày, và ghi vào manifest.
  - Không dùng rổ của ngày khác.
- **Ngoài phạm vi:** HNX, UPCoM, chỉ số HNX (đã gỡ khỏi cấu hình tải lịch sử). Không có API đặt lệnh nào trong mã.
- Chỉ lưu trường API thực sự trả về. Không suy diễn hay tự tạo trường thiếu.

## B3. Chọn nhà cung cấp và khóa API

Sửa `.env`. Không đưa `.env` lên Git và không gửi cho người khác.

```ini
DATA_PROVIDER=SSI          # DISABLED (mặc định) | SSI | NEO
SSI_API_KEY=...            # SSI FastConnect Data (chỉ đọc dữ liệu; không cần Private Key/OTP)
SSI_API_SECRET=...
NEO_USERNAME=...           # chỉ khi DATA_PROVIDER=NEO
NEO_PASSWORD=...
```

- **Một nhà cung cấp tại một thời điểm.** Chỉ nhà cung cấp đã chọn được xác thực và kết nối.
  - Chế độ NEO chạy với `RunOptions(ssi=False)`, không mở luồng SSI song song.
  - Không có tự chuyển nguồn khi lỗi.
- **Khóa dùng chung** `data/collector/.collector.dang_chay` (nhịp tim 20 giây, coi như hết hạn sau 120 giây) chặn hai bộ thu thập chạy cùng lúc, kể cả khác nhà cung cấp.
- **Đổi nhà cung cấp:**
  1. `collect.bat stop` (dừng, ghi nốt dữ liệu, đóng kết nối, nhả khóa).
  2. Sửa `DATA_PROVIDER`.
  3. `collect.bat start`.
- Log có bộ lọc che secret. Khóa API chỉ đọc từ `.env` và không được ghi vào file dữ liệu, manifest hay log.
- Cài thư viện cho NEO: `fastavro` (nhóm `collector` trong `pyproject.toml`). `install.bat` cài sẵn.

## B4. Lệnh

```powershell
collect.bat status                      # nhà cung cấp, khóa, ngày đã thu, ngày đã công bố
collect.bat start                       # chạy tự động mỗi ngày giao dịch (giữ cửa sổ mở)
collect.bat start --background          # chạy nền, log ở logs/collector
collect.bat stop                        # dừng an toàn
collect.bat history                     # SSI: tải bù OHLCV/tổng hợp/trần sàn (biểu đồ 1 tháng)
collect.bat check 2026-11-25            # kiểm tra chất lượng + tương thích, không công bố
collect.bat publish 2026-11-25          # kiểm tra rồi công bố (dùng khi công bố tự động bị từ chối)
```

Có thể thay `collect.bat` bằng `.venv\Scripts\python.exe collect.py`. Với `check` và `publish`, `--provider SSI|NEO` cho phép xử lý thư mục của nhà cung cấp đã dùng trước đó. Hai lệnh này không kết nối API.

**Lịch chạy của `start`.** Lệnh chạy liên tục cho tới khi `stop`:

1. Ngày giao dịch (thứ Hai–thứ Sáu, trừ ngày nghỉ trong `config/ngay_nghi.json` của bộ thu thập): thu 08:55–15:05.
2. Nếu bộ thu thập dừng sớm do lỗi mạng hoặc máy chủ, nó kết nối lại sau 60 giây, tối đa 20 lần mỗi ngày. Dữ liệu được ghi tiếp vào cùng file và khử trùng lặp.
3. Sau phiên với SSI: tải số liệu cuối ngày, thử lại tối đa 6 lần cách nhau 10 phút tới khi đủ 30 mã VN30.
4. Công bố.
5. Chờ ngày giao dịch tiếp theo.

Mở `start` sau 15:05 thì nó chỉ hoàn tất cuối ngày và công bố cho ngày hôm đó (phục hồi), không thu thêm. Trên Windows có thể đặt Task Scheduler chạy `collect.bat start --background` lúc đăng nhập. Khóa dùng chung bảo đảm không có tiến trình thứ hai.

## B5. Điều kiện công bố

Một ngày chỉ được công bố khi đạt **tất cả** các điều kiện sau:

1. Phiên đã kết thúc (sau 15:05) và đang giữ khóa, tức là không đọc file đang được ghi.
2. Ngày chưa có trong kho Historical (demo hoặc nhà cung cấp khác). Không bao giờ ghi đè, và không trộn thanh khoản SSI với NEO trong một ngày.
3. Báo cáo chất lượng `quality.py` của OrderTempo đạt:
   - có dữ liệu VN30 tốc độ cao;
   - độ phủ phiên liên tục ≥ 95%;
   - lệch kiểm tra chéo giá trung bình ≤ 1%.
4. Kiểm tra tương thích đạt:
   - `meta.trading_date` khớp tên file;
   - đúng 30 mã VN30 có căn cứ trong ngày;
   - đủ tham chiếu/trần/sàn và bảng giá cho 30 mã;
   - có VNINDEX và VN30;
   - có trạng thái phiên HOSE.

Khi đạt, bộ thu thập làm các bước sau:

1. Tạo bản sao nhất quán (SQLite backup, journal DELETE). Bảng `meta` của bản sao được thêm `source_provider` và `published_at`.
2. Ghi bản sao dưới tên tạm `*.partial`.
3. Đặt file vào chỗ bằng link cứng hoặc rename. Thao tác này không ghi đè.
4. Đặt file chỉ đọc.
5. Ghi `YYYY-MM-DD.manifest.json`. Manifest gồm:
   - nguồn, sha256;
   - chỉ số chất lượng, đường dẫn tương đối của báo cáo;
   - rổ VN30 và căn cứ;
   - chế độ khớp (`QUOTE_AND_TRADE` hoặc `QUOTE_ONLY`) và ghi chú đơn vị.

Không đạt thì ngày đó ở lại `data/collector/<PROVIDER>/` kèm lý do trong log hoặc trong kết quả `check`. Trading Simulator không thấy ngày này. Báo cáo chất lượng nằm ở `data/collector/<PROVIDER>/reports/`.

## B6. Trading Simulator tự nhận ngày mới

Không cần sửa mã, chạy migration hay thao tác tay:

- **Phát hiện ngày.** Loader quét `data/market_data/` (6 ngày demo), `data/market_data/SSI/` và `data/market_data/NEO/`. Danh sách 6 ngày cố định đã được gỡ khỏi loader, giao diện và `runtime_switch`. File tạm `*.partial` và thư mục `data/collector/` không bao giờ được đọc.
- **Mở ngày mới.** Ngày mới xuất hiện trong **Đổi ngày mô phỏng** và có thể mở bằng `start.bat --historical-at YYYY-MM-DDT09:00:00+07:00 --confirm-switch`.
- **Đăng ký mã.** Khi mở một ngày, backend tự đăng ký (insert-only) các mã VN30 của ngày đó vào danh mục chứng khoán. Hồ sơ đã có không bị sửa.
- **Bảng giá, biên độ, phiên, chỉ số.** Dữ liệu này đọc từ file ngày.
- **OHLCV/Summary.** Đọc từ file bổ sung SSI (45 ngày tới ngày giao dịch) để vẽ biểu đồ 1 tháng.
- **Quy tắc và lịch.** Lấy từ cấu hình HOSE dùng chung (B11): quy tắc hiệu lực từ 05/05/2025, lịch đầy đủ cho các năm khai báo trong `nam_day_du` (hiện là 2026). Ngoài phạm vi lịch đầy đủ là `NEEDS_CALENDAR`; không suy diễn ngày nghỉ.

## B7. Giới hạn đã biết (BLOCKED / cần quyết định)

- **Lịch chỉ đầy đủ cho năm 2026.** `ngay_nghi.json` chưa có ngày nghỉ năm 2025 và mới có 01/01/2027. Vì vậy 05/05–31/12/2025 và từ 01/01/2027 là `NEEDS_CALENDAR`: ngày trong khoảng này chỉ để xem, và nghĩa vụ T+2 vượt sang 2027 chờ bổ sung lịch. Bổ sung theo B11, không cần sửa mã.
- **NEO:**
  - Bộ thu thập NEO không có luồng khớp lệnh (Trade), nên khớp chỉ theo bảng giá.
  - NEO không có API lịch sử OHLCV/tổng hợp ngày trong mã đã tích hợp. `collect.bat history` báo BLOCKED với NEO, và ngày NEO không có file bổ sung OHLCV/Summary.
  - Chưa đối chiếu độc lập đơn vị giữa SSI và NEO. Bộ thu thập chuẩn hóa về VND/cổ phiếu theo `normalize.py` (tài liệu NEO: giá VNĐ số nguyên). Manifest ghi rõ điều này.
- **Trần/sàn tạm của SSI.** Khi SSI chưa công bố masterdata lúc 08:55, bộ thu thập SSI tạm tính trần/sàn ±7% từ giá đóng cửa phiên trước (giữ nguyên hành vi OrderTempo) và hỏi lại masterdata mỗi 2 phút cho tới khi có số chính thức.
- **Chỉ số tạm của SSI.** Điểm chỉ số dùng giá trị sàn tính khi máy chủ gửi. Khi máy chủ không gửi, điểm được ước tính (nguồn `ssi_uoc`) và chỉ dùng để hiển thị.
- **Rổ VN30 thiếu.** Ngày mà API không trả đúng 30 mã VN30 sẽ không được công bố.
- **Quyền dữ liệu.** Dữ liệu SSI/NEO thuộc nhà cung cấp. Chỉ dùng trong phạm vi điều khoản tài khoản API của bạn và không phân phối lại dữ liệu mới thu thập.

## B8. Không đưa lên Git và không đóng gói

Các mục sau đã có trong `.gitignore`:

- `.env`, credentials, thông tin cá nhân;
- `data/` (gồm `data/collector/` và `data/market_data/<PROVIDER>/`), database nghiệp vụ;
- `logs/`, `.local/`, `.venv/`, cache, `*.partial`.

6 ngày demo chỉ được phân phối dưới dạng `data_sample/historical_demo/*.sqlite.gz`.

## B9. Cấu trúc bộ thu thập

```text
collect.py / collect.bat                 CLI (start, stop, status, history, check, publish)
src/trading_simulator/data/collector/
  pipeline.py                            điều phối: nhà cung cấp, khóa, lịch ngày, cuối ngày, công bố, file bổ sung
  cau_hinh.py, config/                   ngày nghỉ, tham số lịch sử (chỉ VNINDEX/VN30), bước giá/biên độ nội bộ
  ket_noi/neo/, ket_noi/ssi/             đăng nhập, REST, WebSocket, giới hạn tốc độ, che secret trong log
  thu_thap/                              collector.py (NEO), thu_ssi.py (SSI), schedule.py, khoa.py, tai_lich_su.py
  du_lieu/                               normalize.py, store.py (DayStore), quality.py, lich_su.py, phien_ssi.py
  luat/hose.py                           bước giá/biên độ chỉ dùng trong bộ thu thập (sửa/kiểm dữ liệu)
```

Phần đã bỏ khỏi OrderTempo: upload GitHub, công cụ kiểm thử NEO, CLI cũ, các quy tắc vốn/phí/giao dịch và logic mô phỏng cũ. Khớp lệnh, phí, vốn và T+2 chỉ do Trading Simulator xử lý.

## B10. Cây thư mục dự án

```text
install.bat / start.bat / stop.bat / collect.bat
setup.py / start.py / stop.py / collect.py
src/trading_simulator/
  api/                 FastAPI
  app/                 Streamlit, ba trang, thành phần dùng chung
  config/              cấu hình
  core/                quy tắc, thị trường, OMS, khớp, danh mục và sức mua
  data/                ingestion (Historical Replay), collector, repository, SQLite và migrations
  finance/             Ledger, công thức và lịch có hiệu lực
  services/            runtime, outbox, settlement, phiên và analytics
  analytics/           thống kê thực thi và trực quan hóa
data_sample/           6 ngày demo (.gz), seed quy tắc và lịch có nguồn
docs/api/              contract Analytics
```

## B11. Lịch giao dịch, quy tắc sàn HOSE và lịch thanh toán T+2

Bộ thu thập, Trading Session Engine, Exchange Rule Engine và Settlement T+2 dùng **một nguồn cấu hình** kế thừa từ OrderTempo (`cau_hinh.py`). Cả hai file nằm trong `src/trading_simulator/data/collector/config/`:

| File | Nội dung | Ai dùng |
| --- | --- | --- |
| `ngay_nghi.json` | `ngay`: ngày nghỉ lễ HOSE; `nam_day_du`: các năm đã có đủ lịch | Lịch chạy bộ thu thập (`la_ngay_giao_dich`), lịch giao dịch HOSE (phiên, giờ đóng cửa 15:00), lịch thanh toán T+2 |
| `luat_hose.json` | `hieu_luc_tu` (05/05/2025), `phien`, `buoc_gia`, `lo`, `bien_do_pct`, `trang_thai_ma`, `nguon` | Exchange Rule Engine (TICK, LOT, BAND, STATUS, SESSION), kiểm tra dữ liệu khi thu thập |

**Quy tắc tính lịch.**

- Ngày giao dịch là thứ Hai–thứ Sáu không có trong `ngay`.
- Ngày thanh toán T+n đếm n ngày giao dịch sau T, giống `ngay_giao_dich_tiep` của OrderTempo.
- Lịch chỉ được coi là đầy đủ trong các năm **liên tiếp** khai báo ở `nam_day_du`, và không sớm hơn `hieu_luc_tu`. Ngày ngoài phạm vi đó là `NEEDS_CALENDAR`:
  - Trading Session Engine không mở phiên, nên không đặt lệnh và không khớp;
  - nghĩa vụ T+2 cần đi qua ngày đó ở trạng thái chờ lịch.

**Chỉ kế thừa phần thuộc phạm vi Trading Simulator.**

- Kế thừa: bước giá, lô 100, biên độ 7%, khung giờ phiên, loại lệnh theo phiên (`lenh`), quyền sửa/hủy (`huy`), trạng thái mã bị chặn, `gia_mtl_con_lai()`/`them_buoc()`.
- Nghiệp vụ hiện tại giữ nguyên:
  - LO/MTL khớp trong hai phiên liên tục; ATO/ATC/LO trong phiên định kỳ khớp theo Historical Auction Matching (A6b);
  - Hybrid Matching;
  - phí và thuế bằng 0;
  - sức mua, Portfolio, chu kỳ thanh toán T+2 và giờ hoàn tất 15:00.
- Không kế thừa: thuế bán, khối lượng tối đa, giờ chứng khoán về và quy tắc vốn của OrderTempo.

**Bổ sung lịch năm mới** (ví dụ 2027), không sửa mã nguồn:

1. Mở `src/trading_simulator/data/collector/config/ngay_nghi.json`.
2. Thêm mọi ngày nghỉ giao dịch của năm vào `ngay` (dạng `YYYY-MM-DD`) theo thông báo chính thức của HOSE/VSDC.
3. Thêm năm vào `nam_day_du`, ví dụ `[2026, 2027]`. Để mở lịch cho 05/05–31/12/2025, thêm các ngày nghỉ 2025 vào `ngay` và `2025` vào `nam_day_du`.
4. Khi quy định HOSE thay đổi, sửa `luat_hose.json` (bước giá, lô, biên độ, khung phiên). Phiên bản cấu hình (`OT-HOSE-<mã băm>`) đổi theo nội dung file.

**Nạp lại cấu hình.** Cấu hình được đọc một lần khi tiến trình khởi động.

1. Chạy `stop.bat` rồi `start.bat` cho ứng dụng.
2. Nếu bộ thu thập đang chạy: `collect.bat stop` rồi `collect.bat start`.
3. Không cần migration và không cần chạy lại seed.

Các phiên bản lịch/quy tắc HOSE và VSDC trước đây trong database (`HOSE-DEMO-*`, `VN-EQUITY-6.3`, `CAL26R3`, `DEMO-VSDC26`) được giữ nguyên để đối chiếu nhưng không còn được dùng cho HOSE/VSDC. Lịch HNX/UPCoM vẫn đọc từ database và chỉ phục vụ hiển thị. Nghĩa vụ T+2 đã ghi trước đây giữ nguyên ngày đến hạn.
