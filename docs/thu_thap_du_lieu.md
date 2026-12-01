# Bộ thu thập dữ liệu (SSI hoặc NEO)

Tài liệu chi tiết cho phần B của [README](../README.md). Phần mở rộng dữ liệu là tùy chọn; bản demo không cần.

## Tổng quan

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
  -> cuối ngày (SSI, hoặc NEO có khóa SSI): ssi_lich_su.sqlite (OHLCV, tổng hợp, trần/sàn) có thử lại
  -> kiểm tra chất lượng + tương thích
  -> data/market_data/<PROVIDER>/YYYY-MM-DD.sqlite      đã công bố, chỉ đọc, không ghi đè
     data/market_data/SSI/YYYY-MM-DD_supplement_ssi.sqlite, YYYY-MM-DD.manifest.json
  -> Historical Replay tự nhận ngày mới
     -> Market Watch -> Replay -> Hybrid Matching -> OMS -> Ledger -> Settlement -> Portfolio -> Analytics -> Notifications
```

Dữ liệu thu được không bao giờ đi thẳng vào Matching Engine. Matching chỉ đọc file đã công bố, qua cùng adapter Historical Replay như 6 ngày demo.

## Phạm vi thu thập

- **HOSE:**
  - danh mục mã, bảng giá;
  - tổng hợp ngày và OHLCV ngày (SSI);
  - tham chiếu/trần/sàn và trạng thái mã;
  - trạng thái phiên.
- **VN30:** sổ lệnh ba bước giá và giao dịch khớp.
  - SSI có Trade theo từng lệnh khớp.
  - NEO không có Trade: chế độ NEO lấy Trade từ luồng khớp lệnh SSI nếu `.env` có khóa SSI (xem bảng dưới).
- **Chỉ số:** VNINDEX và VN30.
- **Danh mục VN30 trong ngày:**
  - Lấy từ API đúng ngày: SSI `/api/v3/data/securitiesByBoard?index=VN30`, NEO `/stock/stockDetailByIndex?indexCode=VN30`.
  - Lưu thành dòng `static` nguồn `ssi_vn30`/`rest_vn30` có `trading_date` của ngày, và ghi vào manifest.
  - Không dùng rổ của ngày khác.
- **Ngoài phạm vi:** HNX, UPCoM, chỉ số HNX (đã gỡ khỏi cấu hình tải lịch sử). Không có API đặt lệnh nào trong mã.
- Chỉ lưu trường API thực sự trả về. Không suy diễn hay tự tạo trường thiếu.

## Chọn nhà cung cấp và khóa API

Sửa `.env`. Không đưa `.env` lên Git và không gửi cho người khác.

```ini
DATA_PROVIDER=SSI          # DISABLED (mặc định) | SSI | NEO
SSI_API_KEY=...            # SSI FastConnect Data (chỉ đọc dữ liệu; không cần Private Key/OTP)
SSI_API_SECRET=...
NEO_USERNAME=...           # chỉ khi DATA_PROVIDER=NEO
NEO_PASSWORD=...
```

- **Một nhà cung cấp chính tại một thời điểm.** `collect.bat start` (một lệnh) thu đủ 6 nhóm dữ liệu:

  | Nhóm | `DATA_PROVIDER=SSI` | `DATA_PROVIDER=NEO` + có khóa SSI | `DATA_PROVIDER=NEO`, không khóa SSI |
  | --- | --- | --- | --- |
  | Master Data (mã, tham chiếu, trần, sàn) | SSI | NEO | NEO |
  | Quote (sổ lệnh 3 bước giá) | SSI | NEO | NEO |
  | Trade (từng lệnh khớp) | SSI | SSI (luồng `trade.HOSE@*`, bổ sung) | **Không có** |
  | Index (VNINDEX, VN30) | SSI | NEO | NEO |
  | Session (trạng thái phiên) | SSI | NEO | NEO |
  | OHLCV + tổng hợp ngày | SSI, tự lấy sau phiên | SSI, tự lấy sau phiên (bổ sung) | **Không có** |

  - SSI ở chế độ NEO chỉ lấp hai nhóm NEO không có; Master/Quote/Index/Session vẫn từ NEO. Tắt luồng Trade bổ sung bằng `SSI_STREAM=off`.
  - Đây là cách đã dùng để thu ngày demo 10 và 11/11/2026.
  - `collect.bat status` in dòng `data_groups` cho biết chế độ hiện tại lấy được những nhóm nào.
  - Không có tự chuyển nguồn chính khi lỗi.
- **Khóa dùng chung** `data/collector/.collector.dang_chay` (nhịp tim 20 giây, coi như hết hạn sau 120 giây) chặn hai bộ thu thập chạy cùng lúc, kể cả khác nhà cung cấp.
- **Đổi nhà cung cấp:**
  1. `collect.bat stop` (dừng, ghi nốt dữ liệu, đóng kết nối, nhả khóa).
  2. Sửa `DATA_PROVIDER`.
  3. `collect.bat start`.
- Log có bộ lọc che secret. Khóa API chỉ đọc từ `.env` và không được ghi vào file dữ liệu, manifest hay log.
- Cài thư viện cho NEO: `fastavro` (nhóm `collector` trong `pyproject.toml`). `install.bat` cài sẵn.

## Lệnh

```powershell
collect.bat status                      # nhà cung cấp, khóa, ngày đã thu, ngày đã công bố
collect.bat start                       # chạy tự động mỗi ngày giao dịch (giữ cửa sổ mở)
collect.bat start --background          # chạy nền, log ở logs/collector
collect.bat stop                        # dừng an toàn
collect.bat history                     # SSI: tải bù OHLCV/tổng hợp/trần sàn (biểu đồ 1 tháng)
collect.bat history --overwrite         # như trên, ghi lại file bổ sung đã có
collect.bat history --offline --overwrite  # không gọi SSI: dựng lại file bổ sung từ ssi_lich_su.sqlite đã tải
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

## Điều kiện công bố

Một ngày chỉ được công bố khi đạt **tất cả** các điều kiện sau:

1. Phiên đã kết thúc (sau 15:05) và đang giữ khóa, tức là không đọc file đang được ghi.
2. Ngày chưa có trong kho Historical (demo hoặc nhà cung cấp khác). Không bao giờ ghi đè, và không ghép hai file ngày của hai nhà cung cấp.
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

## Trading Simulator tự nhận ngày mới

Không cần sửa mã, chạy migration hay thao tác tay:

- **Phát hiện ngày.** Loader quét `data/market_data/` (6 ngày demo), `data/market_data/SSI/` và `data/market_data/NEO/`. Danh sách 6 ngày cố định đã được gỡ khỏi loader, giao diện và `runtime_switch`. File tạm `*.partial` và thư mục `data/collector/` không bao giờ được đọc.
- **Mở ngày mới.** Ngày mới xuất hiện trong **Đổi ngày mô phỏng** và có thể mở bằng `start.bat --historical-at YYYY-MM-DDT09:00:00+07:00 --confirm-switch`.
- **Đăng ký mã.** Khi mở một ngày, backend tự đăng ký (insert-only) các mã VN30 của ngày đó vào danh mục chứng khoán. Hồ sơ đã có không bị sửa.
- **Bảng giá, biên độ, phiên, chỉ số.** Dữ liệu này đọc từ file ngày.
- **OHLCV/Summary.** Đọc từ file bổ sung SSI (45 ngày tới ngày giao dịch) để vẽ biểu đồ 1 tháng. `collect.bat history` ghi file bổ sung cho **mọi** ngày mô phỏng: 6 ngày demo, ngày SSI và ngày NEO đã công bố. Rổ VN30 lấy từ chính file ngày. File đã có thì giữ nguyên, trừ khi thêm `--overwrite`.
  - Nến ngày của cổ phiếu lấy từ nến SSI (`dailyOhlc`). Nếu SSI không trả nến cho mã-ngày đó, nến được dựng từ tổng hợp ngày (`securitiesSummary`: mở, cao, thấp, đóng, KL khớp).
  - SSI trả giá lịch sử **đã điều chỉnh** theo các sự kiện quyền xảy ra sau ngày đó (cổ tức, thưởng, chia tách). Khi dựng file bổ sung, giá được đưa về **giá thực** bằng tham chiếu thực tế của từng ngày (bảng `tran_san`): hệ số(d) = đóng cửa điều chỉnh phiên trước / tham chiếu(d). Kết quả làm tròn tới 10 VND.
  - Khi có nhiều bản nến cho cùng một ngày, loader ưu tiên bản có giá là bội số của 10 VND (giá thực), rồi mới tới bản ghi nhận sớm nhất.
  - Dự án kèm sẵn `data_sample/historical_demo/2026-11-27_supplement_ssi_bundle.sqlite.gz` (rổ VN30 + VNINDEX/VN30, 28/09–27/11/2026, giá thực); `install.bat` giải nén vào `data/market_data/`. Tên file khác file do `collect.py` tạo nên dữ liệu thu sau này vẫn được đọc.
  - Ngày mới thu bằng `collect.bat start` tự có file bổ sung sau bước cuối ngày. Muốn dựng lại cho mọi ngày thì chạy `thu_bieu_do_thang.bat` (tải từ SSI) hoặc `thu_bieu_do_thang.bat offline` (không gọi API).
- **Quy tắc và lịch.** Lấy từ cấu hình HOSE dùng chung ([lich_va_quy_tac.md](lich_va_quy_tac.md)): quy tắc hiệu lực từ 05/05/2025, lịch đầy đủ cho các năm khai báo trong `nam_day_du` (hiện là 2026). Ngoài phạm vi lịch đầy đủ là `NEEDS_CALENDAR`; không suy diễn ngày nghỉ.

## Giới hạn đã biết (BLOCKED / cần quyết định)

- **Lịch chỉ đầy đủ cho năm 2026.** `ngay_nghi.json` chưa có ngày nghỉ năm 2025 và mới có 01/01/2027. Vì vậy 05/05–31/12/2025 và từ 01/01/2027 là `NEEDS_CALENDAR`: ngày trong khoảng này chỉ để xem, và nghĩa vụ T+2 vượt sang 2027 chờ bổ sung lịch. Bổ sung theo [lich_va_quy_tac.md](lich_va_quy_tac.md), không cần sửa mã.
- **NEO:**
  - NEO không có luồng khớp lệnh (Trade) và API lịch sử OHLCV/tổng hợp ngày. Hai nhóm này lấy từ SSI khi `.env` có khóa SSI. Không có khóa SSI thì ngày NEO chỉ khớp theo bảng giá, không có ATO/ATC và thiếu nến biểu đồ 1 tháng.
  - `collect.bat history` chạy được với `DATA_PROVIDER=SSI` hoặc `NEO` có khóa SSI; lệnh này ghi file bổ sung cho mọi ngày mô phỏng, kể cả ngày NEO.
  - Chưa đối chiếu độc lập đơn vị giữa SSI và NEO. Bộ thu thập chuẩn hóa về VND/cổ phiếu theo `normalize.py` (tài liệu NEO: giá VNĐ số nguyên). Manifest ghi rõ điều này.
- **Trần/sàn tạm của SSI.** Khi SSI chưa công bố masterdata lúc 08:55, bộ thu thập SSI tạm tính trần/sàn ±7% từ giá đóng cửa phiên trước (giữ nguyên hành vi OrderTempo) và hỏi lại masterdata mỗi 2 phút cho tới khi có số chính thức.
- **Chỉ số tạm của SSI.** Điểm chỉ số dùng giá trị sàn tính khi máy chủ gửi. Khi máy chủ không gửi, điểm được ước tính (nguồn `ssi_uoc`) và chỉ dùng để hiển thị.
- **Rổ VN30 thiếu.** Ngày mà API không trả đúng 30 mã VN30 sẽ không được công bố.
- **Quyền dữ liệu.** Dữ liệu SSI/NEO thuộc nhà cung cấp. Chỉ dùng trong phạm vi điều khoản tài khoản API của bạn và không phân phối lại dữ liệu mới thu thập.

## Không đưa lên Git và không đóng gói

Các mục sau đã có trong `.gitignore`:

- `.env`, credentials, thông tin cá nhân;
- `data/` (gồm `data/collector/` và `data/market_data/<PROVIDER>/`), database nghiệp vụ;
- `logs/`, `.local/`, `.venv/`, cache, `*.partial`.

6 ngày demo chỉ được phân phối dưới dạng `data_sample/historical_demo/*.sqlite.gz`.

## Cấu trúc bộ thu thập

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
