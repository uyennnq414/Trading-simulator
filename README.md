# TRADING SIMULATOR

TRADING SIMULATOR là hệ thống mô phỏng giao dịch chứng khoán dựa trên dữ liệu thị trường lịch sử, không hỗ trợ giao dịch realtime hoặc giao dịch bằng tiền thật. Dữ liệu demo là dữ liệu thị trường thực tế đã được thu thập trước từ SSI API (09, 12, 13, 17/11) và NEO WebSocket (10, 11/11), đóng gói sẵn trong 6 ngày: 09, 10, 11, 12, 13/11/2026 (5 phiên liên tiếp) và 17/11/2026. Phạm vi dữ liệu tập trung vào HOSE, phục vụ mô phỏng giao dịch VN30. HNX và UPCoM không nằm trong phạm vi thu thập hiện tại. Giảng viên và người dùng có thể sử dụng trực tiếp dữ liệu demo mà không cần tài khoản API hoặc chạy bộ thu thập dữ liệu. Nếu muốn sử dụng thêm ngày giao dịch ngoài bộ dữ liệu demo, người dùng phải chủ động chạy bộ thu thập dữ liệu tại backend bằng SSI hoặc NEO API. Chỉ được lựa chọn một trong hai API, không chạy song song. Sau khi thu thập, chuẩn hóa và kiểm tra chất lượng thành công, dữ liệu mới đủ điều kiện sẽ tự động được bổ sung vào kho Historical và sử dụng trực tiếp trên Trading Simulator mà không cần chỉnh sửa mã nguồn. Việc mở rộng dữ liệu là tùy chọn, không phải điều kiện bắt buộc để chạy bản demo.

**Trạng thái:** `IMPLEMENTED_NOT_VERIFIED`. Chưa được chạy kiểm thử, lint, build hay migration sau các thay đổi gần nhất.

Tài liệu chi tiết:

- [docs/nghiep_vu_khop_lenh.md](docs/nghiep_vu_khop_lenh.md): quy tắc giao dịch, Hybrid Matching, ATO/ATC/MTL, Analytics.
- [docs/thu_thap_du_lieu.md](docs/thu_thap_du_lieu.md): bộ thu thập SSI/NEO, điều kiện công bố, giới hạn.
- [docs/lich_va_quy_tac.md](docs/lich_va_quy_tac.md): lịch giao dịch, luật HOSE, T+2, cách nạp lại cấu hình.

---

# PHẦN A. CHẠY BẢN DEMO

## Yêu cầu

- Windows 10/11 (macOS/Linux chạy bằng lệnh `python`).
- Python **3.12.10 trở lên trong nhánh 3.12**.
- Cần mạng cho lần cài thư viện đầu tiên. Khi chạy demo thì không cần mạng và không cần tài khoản API.

## Cài đặt

Giải nén ZIP và chạy **`install.bat`** (hoặc `python setup.py --initialize-database`). Setup làm các việc sau:

- tạo `.venv` và cài thư viện;
- tạo `.env` (bản demo không cần điền gì);
- giải nén 6 ngày demo vào `data/market_data/`;
- tạo database và nạp cấu hình.

Database đã có thì được giữ nguyên.

## Chạy và dừng

| Việc | Lệnh |
| --- | --- |
| Mở ứng dụng (ngày mới nhất) | `start.bat` |
| Mở phiên mới 1 tỷ VND cho một ngày | `start.bat --historical-at 2026-11-13T09:00:00+07:00 --confirm-switch` |
| Chỉ xem | `start.bat --read-only-startup` |
| Dừng | Đóng tab trình duyệt (tự tắt sau khoảng 20 giây) hoặc `stop.bat` |

Mở [http://127.0.0.1:8501](http://127.0.0.1:8501).

- Trong Market Watch, nhấn **Phát** để chạy đồng hồ từ 09:00, chọn tốc độ x1/x5/x10.
- Nút **Đổi ngày mô phỏng** mở phiên mới cho ngày khác: phiên mới được mở ngay trong FastAPI đang chạy (không khởi động lại tiến trình), xong sau vài giây. Mục **Vào thẳng phiên** cho chọn đồng hồ bắt đầu từ 09:00 (cả ngày), 09:15 (khớp liên tục sáng) hoặc 13:00 (khớp liên tục chiều). Dữ liệu trước mốc đó chỉ được đọc để lấy trạng thái thị trường, nên phiên sẵn sàng sau vài giây.
- Hàng **Tua nhanh tới** (09:15, 11:30, 13:00, 14:30, 15:00) đưa đồng hồ tới mốc sau trong cùng ngày. Trên đường tua, mọi dữ liệu và lệnh chờ vẫn được xử lý lần lượt nên có thể mất vài phút. Trong lúc tua không đặt được lệnh mới; bấm **Dừng** để dừng tại mốc đã tới.
- Nút **Đến T+2** bật khi ngày giao dịch đã chạy hết tới 15:00. Nút này tiến đồng hồ tới ngày đến hạn thanh toán và tất toán các giao dịch đã khớp.
- Mở lại cùng ngày mà không có `--confirm-switch` thì phiên cũ được tiếp tục.
- **Tự tắt khi đóng trình duyệt:** khi không còn tab nào mở trang trong khoảng 20 giây, FastAPI và Streamlit tự dừng (như chạy `stop.bat`). Tải lại trang hay đổi ngày mô phỏng không làm tắt. Muốn giữ máy chủ chạy, đặt biến môi trường `TRADING_SIMULATOR_AUTO_SHUTDOWN=0` trước khi chạy `start.bat`.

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

## Nâng cấp database cũ

Database tạo từ bản trước revision `0030` cần thực hiện các bước sau:

1. Dừng ứng dụng.
2. Sao lưu `data/trading_simulator.db`.
3. Chạy:

```powershell
$env:PYTHONPATH = (Join-Path (Get-Location) "src")
.\.venv\Scripts\python.exe -m alembic upgrade head
```

Thêm ngày dữ liệu mới không cần migration.

## Xử lý sự cố

- **Cổng 8000/8501 đang được sử dụng:** chạy `stop.bat` rồi mở lại.
- **Không thấy ngày nào:** chạy lại `install.bat`.
- **Nút đặt lệnh bị khóa:** đọc lý do hiển thị cạnh nút, ví dụ đồng hồ chưa phát, ngoài phiên, mã ngoài VN30 hoặc ngày thiếu dữ liệu.
- **Nhật ký:** `.local/` và `logs/`.

---

# PHẦN B. BẢO TRÌ VÀ MỞ RỘNG DỮ LIỆU (TÙY CHỌN)

Bộ thu thập chạy riêng ở backend, độc lập với ứng dụng. Bộ thu thập lỗi không ảnh hưởng tới demo. Chỉ gọi API dữ liệu thị trường của HOSE/VN30.

**1. Chọn một nhà cung cấp** trong `.env`.

```ini
DATA_PROVIDER=SSI          # DISABLED (mặc định) | SSI | NEO — không chạy song song
SSI_API_KEY=...
SSI_API_SECRET=...
NEO_USERNAME=...           # chỉ khi dùng NEO
NEO_PASSWORD=...
```

**2. Chạy bộ thu thập.**

```powershell
collect.bat start --background   # tự thu 08:55–15:05 mỗi ngày giao dịch
collect.bat status               # trạng thái, ngày đã thu, ngày đã công bố
collect.bat stop                 # dừng an toàn (đổi nhà cung cấp: stop, sửa .env, start)
collect.bat history              # SSI: tải bù dữ liệu cho biểu đồ 1 tháng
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

- Ngày NEO chỉ khớp theo bảng giá và không có OHLCV/Summary.
- Ngày thiếu rổ VN30 30 mã không được công bố.
- Dữ liệu SSI/NEO thuộc nhà cung cấp; không phân phối lại.

Chi tiết: [docs/thu_thap_du_lieu.md](docs/thu_thap_du_lieu.md) và [docs/lich_va_quy_tac.md](docs/lich_va_quy_tac.md).

## Cây thư mục

```text
install.bat / start.bat / stop.bat / collect.bat
setup.py / start.py / stop.py / collect.py
src/trading_simulator/
  api/          FastAPI
  app/          Streamlit, ba trang
  core/         quy tắc, OMS, khớp lệnh, sức mua
  data/         Historical Replay, bộ thu thập (collector/), SQLite, migrations
  finance/      Ledger, lịch
  services/     runtime, settlement, analytics
data_sample/    6 ngày demo (.gz), seed quy tắc
docs/           tài liệu chi tiết
```
