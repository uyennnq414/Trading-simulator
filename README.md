# TRADING SIMULATOR

Ứng dụng mô phỏng giao dịch cổ phiếu Việt Nam. Lệnh chỉ được xử lý trong
simulator; hệ thống không gửi lệnh đặt mua/bán thật tới SSI.

## Môi trường

- Windows PowerShell 5.1 hoặc PowerShell 7.
- Git.
- CPython 3.12.10 là phiên bản chuẩn. Script cũng chấp nhận bản vá mới hơn trong
  nhánh 3.12 nếu máy thiếu bản chuẩn. Dự án dùng một môi trường duy nhất tại
  `.venv`, với interpreter `.venv\Scripts\python.exe`.
- SQLite đi cùng Python. Redis là cache tùy chọn; chạy local không cần Docker.

`pyproject.toml` là nguồn khai báo dependency và dải phiên bản. Các phiên bản
đang cài trong `.venv` của workspace khi cập nhật tài liệu:

| Package | Phiên bản local |
|---|---:|
| Trading Simulator | 0.1.0 |
| CPython | 3.12.10 |
| SSI SDK | 3.3.2 |
| FastAPI | 0.165.0 |
| HTTPX | 0.28.1 |
| Pydantic | 2.14.4 |
| pydantic-settings | 2.16.3 |
| SQLAlchemy | 2.1.9 |
| Alembic | 1.20.1 |
| Streamlit | 1.67.0 |
| Plotly | 6.9.0 |
| Pandas | 3.1.1 |
| Uvicorn | 0.54.0 |
| websockets | 15.0.1 |
| Redis client | 6.4.0 |

Hai gói `ssi-sdk==3.3.2` và `websockets==15.0.1` được chốt phiên bản
trong `pyproject.toml`. Khi cài đặt trên Windows, `setup.ps1` dùng
`requirements-ssi.lock` để xác minh SHA-256 của hai wheel này. Các dependency
còn lại dùng dải phiên bản trong `pyproject.toml`.

## Cài đặt bản clone mới

```powershell
git clone <repository-url>
Set-Location trading-simulator
.\setup.ps1 -InitializeDatabase
```

`setup.ps1` kiểm tra Python trong `.venv` có khởi chạy được hay không.
Nếu môi trường thiếu, bị hỏng hoặc dùng phiên bản không tương thích, script tìm
Python phù hợp, lưu thư mục cũ vào `.local/` và tạo lại `.venv`.
Script cài các dependencies trong `pyproject.toml`, gồm nhóm frontend và dev,
từ wheel đã phát hành. Mã nguồn dự án được nạp trực tiếp từ `src/`.
Script tạo `.env` từ `.env.example` khi chưa có file cấu hình.
Tùy chọn `-InitializeDatabase` chỉ dùng để khởi tạo SQLite cho bản clone chưa có
database.

### Xử lý lỗi môi trường

- **Không tìm thấy Python tương thích.** Cài [Python 3.12.10 cho Windows](https://www.python.org/downloads/release/python-31210/).
  Bật Python Launcher hoặc thêm Python vào PATH trong trình cài. Mở lại
  PowerShell và chạy `.\setup.ps1` từ thư mục dự án.
- **`No Python at ...` hoặc thiếu package.** Chạy `.\setup.ps1`. Dùng
  `.\setup.ps1 -RecreateVenv` nếu muốn tạo lại môi trường kể cả khi interpreter
  cũ vẫn chạy. Có thể chọn Python đã cài bằng `-PythonPath` cùng đường dẫn đến
  `python.exe`. Trên VS Code, chọn `.venv\Scripts\python.exe` bằng
  **Python: Select Interpreter**.
- **Pip báo sai hash hoặc thiếu wheel.** Kiểm tra kết nối PyPI và chạy lại
  `.\setup.ps1` để dùng các phiên bản đã chốt.

## Cấu hình SSI

Điền credential SSI riêng trong `.env` tại clone local:

```ini
SSI_BASE_URL=https://api.ssi.com.vn
SSI_WS_URL=wss://stream.ssi.com.vn/ws/v3
SSI_API_KEY=<API_KEY_CUA_BAN>
SSI_API_SECRET=<API_SECRET_CUA_BAN>
SSI_PRIVATE_KEY=

MARKET_DATA_SOURCE=SSI
SIMULATION_MODE=true
AUCTION_ENABLED=false
```

Không đưa credential hoặc private key vào Streamlit, log, báo cáo hay Git. Luồng
FastConnect V3 hiện dùng API Key/Secret để cấp token; không gửi OTP hoặc ký
request token bằng Private Key. Trang `/settings` chỉ hiển thị trạng thái đã
cấu hình và kiểm tra cấp token; trang không lưu credential vào SQLite.

REST dùng `https://api.ssi.com.vn`, `POST /api/v3/auth/token` với `apiKey` và
`apiSecret`, và `POST /api/v3/auth/refresh` với `refreshToken`. Access token
được gửi qua `Authorization: Bearer`. Thời hạn lấy từ `expiresAt` và
`refreshExpiresAt`; không có fallback thời hạn cố định. Adapter chỉ cho phép
GET trong `/api/v3/data/`, không gọi Trading API hoặc FCO API.

## Chạy ứng dụng

Khởi động FastAPI và Streamlit trong hai terminal riêng bằng:

```powershell
.\start.ps1
```

Mỗi process mở một cửa sổ terminal mới. Dừng đúng các process đã khởi chạy bằng:

```powershell
.\stop.ps1
```

- Streamlit: <http://127.0.0.1:8501>
- FastAPI: <http://127.0.0.1:8000>
- Swagger: <http://127.0.0.1:8000/docs>
- Health: <http://127.0.0.1:8000/health>
- SSI Settings: <http://127.0.0.1:8000/settings>

Giao diện Streamlit gồm Market Watch, Trading Terminal, Portfolio, Analytics và
Learning. Mở mục **Thiết lập phiên mô phỏng** trong sidebar để chọn session và
account. Dữ liệu thị trường và các chỉ tiêu chưa có được hiển thị UNAVAILABLE.

SQLite local nằm tại `data/trading_simulator.db`. Persistent Market Data Cache
sử dụng revision `0028_market_display_cache`. Không chạy migration trên database đã có dữ liệu bằng script
setup. Bản clone mới chỉ tạo database từ Alembic head khi người dùng gọi
`setup.ps1 -InitializeDatabase`.

## Quy tắc sàn và lịch phiên

Bộ quy tắc mô phỏng `VN-EQUITY-6.3` có hiệu lực trong dự án từ 25/11/2026.
Chỉ hỗ trợ cổ phiếu, LIMIT (LO) và lô chẵn 100 cổ phiếu. Cửa sổ phiên
dùng giờ Việt Nam `Asia/Ho_Chi_Minh` theo khoảng `[start, end)`. OMS kiểm tra
bước giá, khối lượng, biên độ và trạng thái mã trước khi nhận lệnh. Khớp lệnh
yêu cầu cả phiên Continuous theo lịch và trạng thái phiên đã xác nhận.
ATO, ATC, PLO và thỏa thuận đang `DISABLED` trong simulator.
Trần/sàn chính thức đã xác nhận được ưu tiên. Khi chỉ có giá tham chiếu đã
xác nhận, OMS đối chiếu giá đặt hợp lệ theo bước giá với biên độ dành riêng
cho trạng thái đã biết. API `/market/sessions` hiển thị riêng phiên dự kiến
và trạng thái quan sát.

Nguồn quy định theo [HOSE](https://staticfile.hsx.vn/Uploads/UploadDocuments/2453338/HTGD_Quy%20dinh%20can%20biet%20khi%20GDCK%20tren%20HOSE_T2.2026.pdf)
và [HNX/UPCoM](https://www.hnx.vn/vi-vn/hoi-dap.html).

### Vận hành realtime và lịch thanh toán

Simulator tích lũy Market Data, Execution, Portfolio và EOD Snapshot từ khi
bắt đầu vận hành. Không dựng dữ liệu thị trường hoặc NAV quá khứ. EOD chỉ được
tạo khi có trạng thái đóng cửa, giá `OFFICIAL_CLOSE` và trạng thái tài sản/nghĩa
vụ đúng thời điểm. `EOD_PENDING` từ ngày cũ thiếu dữ liệu tại thời điểm đó
được ghi `UNAVAILABLE`; không dùng số dư hiện tại để tái dựng.

Giá, trần/sàn/tham chiếu, trạng thái phiên và trạng thái mã ưu tiên dữ liệu
SSI realtime **khi contract của từng trường đã xác nhận**. Lịch ngày/giờ
chỉ mô tả phiên dự kiến; không xác nhận SSI đang mở hoặc mã đang giao dịch.
Quote sử dụng giả định mô phỏng về đơn vị giá/khối lượng và freshness tại thời
điểm tiếp nhận theo policy 6.5.1. Semantics cập nhật depth, trạng thái phiên/mã
và Trade event identity vẫn thiếu căn cứ. Matching và Conditional Orders vẫn `BLOCKED` ở nguồn SSI,
không suy diễn từ Quote và không fallback sang FAKE. Chi tiết ở phần Market
Watch bên dưới.

Calendar Service cần dữ liệu từ **ngày phát sinh lệnh mô phỏng đến ngày T+2
dự kiến**, không cần hoàn thiện lịch quá khứ năm 2026 không liên quan. Lịch
thanh toán cổ phiếu dự kiến theo quyết định trong dự án: thứ Hai–thứ Sáu
`OPEN`, cuối tuần và ngày nghỉ VSDC được công bố `CLOSED`; ngày làm bù 10/01,
22/08 vẫn `CLOSED`. Dòng VSDC xác nhận trực tiếp ưu tiên hơn quy tắc chuẩn.
Seed sinh `day_basis` và `source_ids` cho từng ngày vận hành từ
`business_seed_2026.json`; manifest này ghi văn bản tương ứng, gồm
[lịch năm](https://vsdc.vn/vi/ad/189388),
[Tết Dương lịch](https://vsdc.vn/vi/ad/190545),
[điều chỉnh tháng 7](https://vsdc.vn/vi/ad/198399),
[Quốc khánh](https://vsdc.vn/vi/ad/198931) và
[24/11](https://vsdc.vn/vi/ad1/202680).
Ngày T+2 **không** xác nhận settlement hoàn tất; chưa có giờ hoàn tất được
seed, nên scheduler vẫn giữ nghĩa vụ chờ xử lý nếu thiếu căn cứ giờ.

15 quy tắc giao dịch trong `equity_6_3.json` giữ phiên bản
`VN-EQUITY-6.3`, hiệu lực từ 25/11/2026. `setup.ps1` gọi seed tự động khi
database revision 0027 tồn tại; bản clone mới dùng
`.\setup.ps1 -InitializeDatabase`. Seed chỉ kích hoạt khoảng từ **ngày chạy
setup theo giờ Việt Nam** đến hết phạm vi dữ liệu đã đóng gói; không nhập lịch quá khứ
trên clone mới. Chạy lại giữ nguyên phiên bản đã có. Database hiện tại đã
nhập một số lịch 2026 trước điều chỉnh này; các bản ghi và nghĩa vụ đó được
giữ nguyên. HOSE ngày 24/11/2026 vẫn `NEEDS_CALENDAR` nếu truy vấn quá khứ:
thiếu thông báo gốc của HOSE, không cần bổ sung để vận hành từ 25/11.

Bản clone chỉ cần hai tệp seed: `data_sample/exchange_rules/equity_6_3.json`
và `data_sample/exchange_rules/business_seed_2026.json`. Manifest tạo các
ngày 25/11–31/12/2026 khi chạy setup; các CSV lịch ngày cũ và lịch sử thị
trường không được phân phối. SQLite, backup và `.env` vẫn nằm trong thư mục
local bị Git bỏ qua. Không xóa dữ liệu đã nhập trong SQLite hiện tại.

Khi T+2 có thể vượt 31/12/2026, cần bổ sung lịch 2027 **trước** giao dịch
liên quan: dùng quy tắc tuần đã chốt cùng thông báo nghỉ/ngoại lệ VSDC mới,
ghi `source_ids`, phiên bản và ngày hiệu lực, mở rộng seed runner cho bộ năm
mới. Nếu chưa có đủ lịch tới ngày đến hạn, trả `NEEDS_CALENDAR`; không tự dùng
thứ trong tuần để thay dữ liệu chưa được nhập. Lịch sàn 2027 chỉ bổ sung cho
ngày hệ thống thực sự vận hành; thời gian đóng cửa dự kiến không thay Market
Status thực tế. Để nạp lại cấu hình đã có trên database revision 0027:

```powershell
& .\.venv\Scripts\python.exe -B -m trading_simulator.data.ingestion.business_config_seed
```

## Market Watch và giới hạn SSI hiện tại

Cache quan sát SSI dùng bảng `market_snapshot_audit` hiện hữu, với trạng thái
`OBSERVATION_ONLY`. Consumer WebSocket gom dữ liệu mới nhất theo loại/mã và ghi
batch tối đa 512, sau tối đa 60 giây chờ kể từ khi có dữ liệu. Timestamp nguồn
giữ nguyên trong payload, thời điểm nhận lưu UTC riêng. Bản trùng payload được
bỏ qua trong transaction SQLite. Cache này độc lập với lệnh, thanh khoản thực
thi, Ledger và số dư, được phép ghi trong Chế độ xem.

API bảng giá và chi tiết mã đọc dữ liệu quan sát đã lưu khi cần, gắn nhãn dữ
liệu phiên gần nhất. Cache cá nhân nằm trong database local đã bị Git bỏ qua.
Lịch sử audit được giữ nguyên. Migration `0028_market_display_cache` bổ sung
bảng `market_display_cache` cho Index Summary, Securities Summary, OHLCV,
catalog và danh sách chỉ số. Bản ghi dữ liệu có khóa nguồn/loại/mã/khung thời
gian/thời điểm nguồn. Các trang truy vấn giữ danh sách tham chiếu đến bản ghi,
giúp tái sử dụng dữ liệu giữa các khoảng ngày chồng nhau. Giá và giá trị tài
chính giữ dạng chuỗi Decimal trong JSON. Ngày giao dịch, timestamp nguồn và
thời điểm nhận được lưu riêng.

API đọc SQLite trước. Khi cache cần cập nhật, SSI được truy vấn sau khi trả
phản hồi bằng BackgroundTasks của request, dùng chung SDK Auth và HTTP client.
HTTP 204, lỗi kết nối, dữ liệu rỗng hoặc sai định danh không ghi đè cache.
Upsert chỉ nhận request mới hơn theo thời điểm bắt đầu truy vấn, giúp request
cũ hoàn tất muộn không ghi đè request mới. SSI chưa cung cấp timestamp phiên
bản cho từng bản ghi REST, nên thứ tự phiên bản trong cùng một bar dựa trên
thời điểm truy vấn. Đây là quy tắc cache kỹ thuật, không xác nhận semantics sàn.

Một chu kỳ DataScheduler hiện hữu chạy theo cấu hình 60 giây, dùng chung
chu kỳ với maintenance thanh toán. Trong Chế độ xem, chỉ phần cache thị trường
được chạy. Khi restart hoặc SSI công bố phiên mới, bốn chỉ số được đồng bộ
phiên gần nhất. Dữ liệu OHLCV/Summary đồng bộ theo tối đa 128 yêu cầu đã lưu
gần đây, gộp theo mã/khung thời gian. Ngày thực tế được tìm từ Summary trong
khoảng tra cứu 60 ngày hiện có rồi chỉ tải phiên đó. Không tải lại toàn bộ lịch
sử hoặc gọi từng mã toàn thị trường. Mỗi trang tối đa 500 bản ghi, mỗi batch
cache tối đa 512. Dữ liệu nguồn chỉ lưu một bản cho mỗi khóa, không xóa cache
khi restart hay disconnect. Chưa tự xóa lịch sử cache vì chưa có thời hạn lưu
được chốt.

Chỉ số hiện tại hiển thị phiên hợp lệ gần nhất. Truy vấn chỉ số theo ngày cụ
thể phải khớp đúng ngày, thiếu dữ liệu trả trạng thái chưa có dữ liệu. Toàn bộ
cache này chỉ phục vụ hiển thị. Các trạng thái khóa giao dịch vẫn có hiệu lực.

### Kích hoạt cache SQLite lâu dài

Database local của phiên vận hành đã xác nhận revision 0028, integrity hợp lệ
và cache hoạt động. Với bản clone hoặc database còn ở revision cũ, dừng ứng
dụng và tạo backup bằng SQLite Backup API trước khi nâng cấp:

```powershell
.\stop.ps1
$env:PYTHONPATH = Join-Path (Get-Location) "src"
@'
import sqlite3
from pathlib import Path
from datetime import datetime, UTC
from sqlalchemy.engine import make_url
from trading_simulator.config.settings import get_settings

database = make_url(get_settings().database_url).database
Path(".local").mkdir(exist_ok=True)
backup = Path(".local") / ("pre_0028_" + datetime.now(UTC).strftime("%Y%m%d_%H%M%S") + ".db.bak")
source = sqlite3.connect(Path(database).resolve().as_uri() + "?mode=ro", uri=True)
target = sqlite3.connect(backup)
try:
    source.backup(target)
finally:
    target.close()
    source.close()
print(backup)
'@ | & .\.venv\Scripts\python.exe -B -
.\.venv\Scripts\python.exe -m alembic upgrade head
.\start.ps1 -ReadOnlyStartup
```

Head sau nâng cấp là `0028_market_display_cache`. Nếu thiếu bảng này, ứng dụng
vẫn dùng luồng SSI hiện có nhưng cache REST lâu dài chưa hoạt động. Sau nâng
cấp cần restart để runtime nhận schema mới. Mở Market Watch để xem dữ liệu
đã lưu và đăng ký nhu cầu hiển thị. Dữ liệu chưa từng thu thập cần lần đồng bộ
SSI đầu tiên. Database, WAL/SHM và backup nằm trong đường dẫn bị Git bỏ qua.

Luồng hiển thị thị trường hoạt động độc lập với luồng khớp lệnh mô phỏng.
Market Watch có danh sách mã theo sàn/ngành, danh sách chỉ số, tổng hợp giá
theo phiên và biểu đồ nến kèm khối lượng. Trading Terminal dùng lại biểu đồ
lịch sử theo mã đang xem. Các truy vấn tải theo lựa chọn và từng trang, không
tự gọi riêng từng mã toàn thị trường hoặc tải toàn bộ lịch sử.

WebSocket nhận Trade, Quote, thông tin trần/sàn/tham chiếu và cờ phiên nếu SSI
phát dữ liệu. Dữ liệu quan sát được giữ trong bộ đệm có giới hạn và hiển thị
kèm thời điểm cập nhật. Các thẻ chỉ số hiện tại tra cứu phiên gần nhất trong
khoảng hỗ trợ. Bộ lọc lịch sử trả đúng ngày đã chọn, thiếu ngày thì báo rõ.
Mỗi nhóm dữ liệu có thể chưa khả dụng độc lập. Dữ liệu chưa đủ định danh,
đơn vị hoặc quy ước thời gian được giữ cho hiển thị, chưa ghi vào bảng nghiệp vụ.

Market Watch gọi API backend để tải Security Catalog/ICB, index list, index
summary theo `tradingDate`, securities summary và OHLCV. Mapping index SSI:

| Mã nội bộ | SSI index code |
|---|---|
| VN-INDEX | VNINDEX |
| VN30 | VN30 |
| HNX-INDEX | HNXINDEX |
| UPCOM-INDEX | UPCOMINDEX |

OHLCV chỉ để hiển thị; không tạo Trade Event, Matching liquidity hoặc lệnh.
`pageIndex` bắt đầu từ 1; `pageNumber` không được dùng. OHLC REST gửi `from/to`
dưới dạng `YYYY/MM/DD HH:mm:ss`. HTTP 204 được hiểu là không có dữ liệu, không
phải giá 0. Khi tra cứu phiên gần nhất, backend kiểm tra `tradingDate` trên các
trang trả về thay vì giả định trang đầu mới nhất. `securitiesSummary` theo index
trả dữ liệu chuỗi index, không phải danh sách cổ phiếu thành phần.

WebSocket Market Data dùng `AsyncAuth`, `AsyncStream` và `Config` của SSI SDK.
Backend dùng một kết nối chung trong FastAPI lifespan; SDK Auth được chia sẻ cho
REST và WebSocket để dùng chung token, expiry và refresh. Backend đăng ký Trade,
Quote, index ticks, Market Flag và chỉ đăng ký mã đang có vị thế/lệnh mô phỏng
hoặc mã đang xem.
SDK tự reconnect và phục hồi subscription; backend không tự gửi handshake.
`client_id` và Private Key không được bịa hoặc yêu cầu cho luồng Market Data.

Các message WebSocket được giữ trong bộ nhớ giới hạn để hiển thị, tách khỏi
simulation/execution pipeline. `timestamp_raw` giữ nguyên chuỗi SSI;
`received_at_utc` là thời điểm backend nhận. Timestamp SSI giữ nguyên timezone
chưa xác định. Quote dùng freshness theo receipt tối đa 5 giây, gắn nhãn giả
định mô phỏng. Backend không tạo SSI event ID/sequence và không suy diễn
Market Flag từ Trade. Quote lọc slot giá hoặc khối lượng bằng 0 khi hiển thị,
nhưng không coi dữ liệu là full-book snapshot. Index Tick chỉ hiển thị raw fields;
không dùng `IndexTick.value` làm điểm chỉ số. Matching, Conditional Orders và EOD
tiếp tục BLOCKED khi thiếu contract; không fallback sang FAKE. Force Sell
Execution và Auction vẫn DISABLED.

### Visible Depth Simulation

Matching Engine xử lý các mức thanh khoản đã được adapter hợp lệ đưa vào pool
theo giá tốt nhất trước, rồi thời điểm ưu tiên của lệnh; một lệnh LIMIT có thể
khớp một phần hoặc qua nhiều mức giá. Liquidity Pool được chia sẻ theo nguồn,
không theo account. Mỗi mức chỉ dùng khối lượng còn khả dụng; không cộng khối
lượng từ các Quote khác nhau. Quote trùng không tái cấp phần đã tiêu thụ. Khi
semantics cập nhật Quote chưa được xác nhận, Quote mới không được dùng để tự
bổ sung hoặc khôi phục thanh khoản đã tiêu thụ.

Policy 6.5.1 gắn nhãn **SIMULATION_ASSUMPTION** cho Quote Price là VND và Quote
Volume là số cổ phiếu. Đây là giả định của simulator, chưa được SSI xác nhận.
Chỉ giữ level có giá dương hữu hạn và số cổ phiếu nguyên dương. Timestamp SSI
được giữ nguyên, `received_at_utc` lưu riêng tại callback tiếp nhận.

Tuổi Quote được đo bằng monotonic clock từ callback nhận dữ liệu, trước khi
chờ queue. Tuổi tối đa 5 giây và kết nối phải đang CONNECTED. API đánh giá lại
khi đọc, trả `FRESH_RECEIPT`, `STALE` hoặc `UNAVAILABLE`. `FRESH_RECEIPT` chỉ
xác nhận receipt theo policy mô phỏng. Quote mới, kể cả depth giống hệt, cập
nhật thời điểm nhận nhưng không tái cấp thanh khoản. Queue xử lý tuần tự theo
thứ tự tiếp nhận nội bộ. Connection generation chỉ dùng để vô hiệu hóa dữ liệu
trước reconnect, không phải SSI sequence. Mất kết nối, reconnect hoặc tràn queue
vô hiệu hóa receipt và readiness cũ. Dữ liệu hiển thị trước reconnect vẫn được
giữ để đọc nhưng không đủ điều kiện sử dụng. Không cần timer hoặc polling mới.

ReadOnlyStartup tiếp tục được giữ. Matching trả `BLOCKED` với reason
`SSI_VISIBLE_DEPTH_OBSERVED_SESSION_SECURITY_STATUS_AND_UPDATE_SEMANTICS_REQUIRED`.
Cần có OBSERVED_SESSION Continuous, trạng thái mã cho phép giao dịch và căn cứ
sử dụng/cập nhật Quote trước khi cấp thanh khoản. `PLANNED_SESSION` từ lịch và
`OBSERVED_SESSION` được trả riêng qua API, lịch không xác nhận trạng thái SSI.
Trong giai đoạn này Quote quan sát không ghi vào execution pool, không cộng
dồn depth hoặc bổ sung phần đã tiêu thụ. Giá vốn, phí, thuế, NAV và T+2 tiếp tục
đi qua các service hiện hữu khi execution được phép.
Không tạo event ID/sequence, không giả định snapshot/delta, không dùng REST,
Trade hoặc FAKE thay thanh khoản SSI. Chỉ LIMIT trong Continuous thuộc phạm
vi; Auction và Force Sell Execution tiếp tục `DISABLED`.

REST catalog được chuẩn hóa để hiển thị ICB, nhưng chưa ghi vào Security master:
response hiện không cung cấp đủ `security_type` và trạng thái active để tạo mới
bản ghi mà không đặt giá trị mặc định. Index summary REST cũng chưa ghi vào
`market_index_snapshots`, vì contract trả `tradingDate` nhưng không cung cấp
`observed_at` cần cho model hiện hữu. Không nội suy timestamp hoặc tự phân loại
giá đóng cửa.

SSI không fallback sang FAKE. Nếu dữ liệu không có hoặc contract chưa đủ, API/UI
trả `UNAVAILABLE` hoặc `BLOCKED` kèm lý do. Kiểm tra token hiển thị trạng thái
`AUTHENTICATED`; trạng thái SSI REST market-data chỉ chuyển sang `CONNECTED` sau
khi request dữ liệu thành công. WebSocket hiển thị trạng thái kết nối và heartbeat
của stream được quản lý trong FastAPI lifespan; message bị chặn kèm reason được
hiển thị mà không lộ payload hoặc token.

## Các trang Streamlit

- **Market Watch:** catalog, ICB, bốn index, securities summary và OHLCV theo API.
- **Trading Terminal:** lệnh mô phỏng theo contract backend; không gửi lệnh SSI.
- **Portfolio:** số dư, NAV, holdings, nghĩa vụ và cảnh báo theo API.
- **Analytics:** kết quả Analytics backend; metric thiếu dữ liệu giữ `UNAVAILABLE`.
- **Hướng dẫn:** thuật ngữ và tình trạng các tính năng.

Frontend chỉ gọi FastAPI, dùng chung HTTPX client theo browser session, không đọc
SQLite và không polling market tick liên tục. Khi mở trang, hệ thống tự đọc phiên
mô phỏng hiện có và dữ liệu cần hiển thị. Market Watch ưu tiên cache SQLite; dữ
liệu SSI mới được đồng bộ qua runtime hiện hữu, không thay cache bằng response
rỗng. Ngày giao dịch thực tế được giữ riêng với thời điểm nhận dữ liệu.

### Kết nối dữ liệu của 17 chức năng

Market Watch tự nạp bảng giá, chỉ số và danh sách chứng khoán đã lưu. Bảng giá có
bộ lọc sàn/mã/ICB và phân trang; khi chưa có Trade/Quote, giá tổng hợp phiên đã
lưu được hiển thị rõ là dữ liệu phiên gần nhất, chỉ dùng hiển thị. Biểu đồ tự tải
cho mã đang chọn, không quét hoặc gọi REST riêng từng mã toàn thị trường.

Portfolio và Trading Terminal tự nạp số dư, vị thế, sức mua, reservation, nghĩa
vụ thanh toán, lệnh và execution qua API theo session/account. Phí và thuế trong
lịch sử khớp lấy từ nghĩa vụ đã ghi nhận; không tính lại phí. Biểu mẫu sửa/hủy
lệnh và Stop Loss/Take Profit/Trailing Stop/OCO tuân thủ khóa vận hành hiện có.

Analytics tự nạp chỉ tiêu và 10 biểu đồ từ performance API. Learning có giải
thích theo dữ liệu đã ghi nhận thông qua Explanation Engine; không ghi lịch sử
học tập. Quy tắc sàn, phiên dự kiến và trạng thái mã được trình bày riêng với
trạng thái thị trường quan sát. Corporate Actions mới có vùng hiển thị trạng
thái, chưa có API dữ liệu được phép kích hoạt.

Tài khoản phải dùng cùng nguồn với cấu hình. Nếu phiên hiện có sử dụng nguồn
khác SSI, ứng dụng thông báo và không tự đổi policy, tạo phiên hoặc ghép dữ liệu.
Trạng thái trống khác số 0 được backend xác nhận. Chế độ xem giữ Matching,
Conditional Orders, EOD và Corporate Actions bị khóa; Auction và Force Sell
Execution không được bật. Không được hiểu giao diện đã nối API là nghiệp vụ
thực thi đã được mở khóa.

## An toàn Git và dữ liệu local

`.env`, `.venv`, `/data`, `/logs`, backup SQLite, WAL/SHM, private-key files và
`.local` đã được đưa vào `.gitignore`. `.env.example` chỉ chứa placeholder.
Không commit database, backup, log, private key hoặc tiến trình runtime. Không
commit/push hoặc viết lại Git history tự động.

`owner_id` là mã scope của session, không phải cơ chế đăng nhập. Chỉ chạy API
trong môi trường local đáng tin cậy. `SOURCE_MISMATCH` báo nguồn account khác
nguồn cấu hình; ứng dụng không tự chuyển source. `NEEDS_CALENDAR` báo chưa có
lịch settlement được xác nhận. Với HTTP 500, xem traceback ở terminal backend;
không sửa hoặc xóa dữ liệu để làm lỗi biến mất.
