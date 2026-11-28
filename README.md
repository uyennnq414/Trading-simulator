# Trading Simulator

Mô phỏng giao dịch cổ phiếu Việt Nam bằng vốn ảo và dữ liệu thị trường SSI. Lệnh được xử lý trong bộ khớp mô phỏng nội bộ.

## Bắt đầu từ bản clone

Cần Python **3.12.10 trở lên trong nhánh 3.12**. Dự án phiên bản **0.1.0** sử dụng SSI SDK **3.3.2** và websockets **15.0.1**. Sau khi clone hoặc giải nén, mở terminal tại thư mục chứa `setup.py` rồi chạy:

```bash
python setup.py --initialize-database
```

Script tạo hoặc tái sử dụng `.venv`, cài dependencies theo `pyproject.toml` và `requirements-ssi.lock`, sao chép `.env.example` nếu chưa có `.env` và nạp cấu hình giao dịch theo cơ chế insert-only. Cờ `--initialize-database` chỉ chạy Alembic cho database mới. Với database đã tồn tại, `python setup.py` giữ nguyên revision.

Nếu bản clone có bộ dữ liệu trong `data_sample/historical_demo/`, setup tự giải nén vào `data/market_data/` và nạp cấu hình demo. Để mở phiên lịch sử bằng dữ liệu đó, chạy lệnh sau. Dùng một trong sáu ngày được liệt kê bên dưới và bỏ `--confirm-switch` khi mở lại phiên cùng ngày.

```powershell
python start.py --source SQLITE_HISTORICAL --historical-at "2026-11-13T09:00:00+07:00" --confirm-switch
```

Trong Market Watch, nhấn **Phát** để đồng hồ mô phỏng chạy từ 09:00. Chế độ này dùng SQLite trên máy và chạy được khi chưa có credential SSI. Cài dependencies lần đầu vẫn cần mạng hoặc kho package của bạn.

Giao diện chạy được với `.env` mặc định và hiển thị trạng thái chưa có dữ liệu khi thiếu nguồn thị trường. Để dùng SSI Market Data, điền `SSI_API_KEY` và `SSI_API_SECRET` của bạn trong `.env` trên máy local. SSI Market Data không cần `SSI_PRIVATE_KEY`. Giữ `SIMULATION_MODE=true` và `MARKET_DATA_SOURCE=SSI_REALTIME`. Bảng giá VN30 còn cần file `data/market_data/vn30_constituents.csv` có 30 mã HOSE và nguồn xác nhận cho từng khoảng hiệu lực. CSV dùng cột `symbol,effective_from,effective_to,exchange,source_reference`, với ngày dạng `YYYY-MM-DD`. Không chia sẻ file `.env`, token, dữ liệu SQLite, backup hoặc log.

```bash
python start.py --read-only-startup
```

Mở [Trading Simulator](http://127.0.0.1:8501). FastAPI lắng nghe tại [127.0.0.1:8000](http://127.0.0.1:8000). Chế độ xem đọc cache thị trường SSI và khóa ghi nghiệp vụ.

Khi cần khởi tạo tài khoản cơ sở SSI đầu tiên, dừng chế độ xem rồi chạy `python start.py --initialize-ssi-session`. Tài khoản nhận **1.000.000.000 VND ảo**. Script tái sử dụng phiên tài khoản cơ sở SSI hợp lệ đã có. Các lần sau chạy `python start.py` để dùng phiên hiện tại. Backend cần revision `0029_scoped_liquidity` để ghi nghiệp vụ. Dừng hệ thống bằng `python stop.py`.

## Giao diện và thay đổi trong bản này

**Loại tài khoản:** tài khoản cơ sở (giao dịch tiền mặt, không ký quỹ). Trong database và API, loại tài khoản vẫn mang mã kỹ thuật `CASH`; giao diện hiển thị là "Tài khoản cơ sở".

**Market Watch** mở mặc định, theo bố cục bảng giá công ty chứng khoán, nền trắng, nhấn màu xanh:

1. Thanh điều khiển: ngày mô phỏng, trạng thái phiên, tốc độ x1/x5/x10, Phát/Dừng/Làm mới/Đến T+2 và nút **Đổi ngày / nguồn dữ liệu**. Nút này mở phiên mới (1 tỷ VND ảo) cho ngày hoặc nguồn đã chọn bằng cách tự chạy `stop.py` và `start.py`; không cần mở terminal. Trang tự kết nối lại sau khoảng 10–20 giây.
2. Thẻ chỉ số VN-Index, VN30 (HNX-Index, UPCoM-Index hiển thị "chưa có dữ liệu" vì bộ demo chưa có hai sàn này) và trạng thái phiên.
3. Bảng giá với các tab **VN30 · HOSE · HNX · UPCoM**: Trần, Sàn, TC, ba bước giá mua, khớp lệnh (giá, KL, +/-, %), ba bước giá bán, tổng KL, cao, thấp. Giá hiển thị theo nghìn VND, tô màu trần/sàn/tham chiếu/tăng/giảm. Bảng tự làm mới mỗi 3 giây.
4. **Nhấn vào một mã** để mở popup: giá, trần/sàn/tham chiếu, mở cửa, trung bình, cao/thấp, tổng KL; biểu đồ nến 1 phút trong ngày và nến ngày trong một tháng; độ sâu ba bước giá; lịch sử khớp 10 phút gần nhất.
5. Nút **Đặt lệnh** trong popup mở hộp MUA/BÁN (LO, lô 100, phí và thuế 0, thanh toán T+2), có gợi ý giá tốt nhất, sức mua hoặc KL có thể bán. Nút bị vô hiệu hóa kèm lý do khi mã ngoài danh mục mô phỏng VN30, ngày không thuộc sáu ngày hỗ trợ, ứng dụng ở chế độ chỉ xem hoặc chưa có phiên mô phỏng.
6. Dưới bảng giá: sổ lệnh, sức mua và lịch sử khớp (sửa/hủy lệnh), quy tắc sàn, tổng hợp cuối ngày.

Portfolio và Execution Analytics dùng cùng phong cách thẻ trắng, nhấn xanh. Khoảng ngày mặc định bám theo ngày mô phỏng.

**Sửa/hủy/ẩn lệnh (sổ lệnh dưới bảng giá).**

- Lệnh đang mở có nút **Sửa** và **Hủy** (lệnh khớp một phần: **Hủy phần còn lại**). Hủy chỉ giải phóng phần tiền/chứng khoán còn giữ chỗ; phần đã khớp, sổ cái và nghĩa vụ T+2 giữ nguyên. Lệnh đã hủy không còn tham gia khớp theo bảng giá lẫn khớp theo giao dịch.
- Hủy/sửa và khớp lệnh của cùng một mã được tuần tự hóa (khóa theo mã + transaction `BEGIN IMMEDIATE`; bước ghi khớp kiểm tra lại trạng thái lệnh), nên không thể khớp sau khi hủy đã thành công.
- Sửa lệnh: giữ thứ tự ưu tiên khi giữ nguyên giá và giảm khối lượng; đổi giá hoặc tăng khối lượng thì xếp lại theo thời điểm sửa. Giữ chỗ được tính lại theo OMS.
- Lệnh đã kết thúc có nút **Ẩn**. Bộ lọc **Đang hiển thị / Lịch sử đầy đủ / Đã ẩn** để xem lại; **Hiện lại** để bỏ ẩn. Ẩn lệnh không xóa dữ liệu nghiệp vụ.
- Sửa lỗi: hủy/sửa lệnh ở nguồn SQLite lịch sử trước đây luôn báo lỗi nguồn dữ liệu.

**Thông báo lệnh.** Chuông trên thanh đầu trang (cả ba trang) hiển thị số chưa đọc, lịch sử, đánh dấu đã đọc và xóa khỏi danh sách. Toast góc trên bên phải tự đóng sau 5 giây (có nút đóng) khi đặt lệnh, khớp toàn bộ/một phần, sửa, hủy, ẩn, bị từ chối, tự hủy khi đóng phiên và hoàn tất T+2. Thông báo được dựng từ dữ liệu đã commit (sự kiện OMS, execution, bản ghi lệnh bị từ chối, nghĩa vụ thanh toán) với khóa ổn định, nên không trùng khi tải lại/kết nối lại/thử lại và không bỏ sót lần khớp nào. Thời gian là đồng hồ mô phỏng (lịch sử) hoặc thời gian thực (SSI). Thông báo tách theo tài khoản, phiên và nguồn. Xóa thông báo chỉ ẩn khỏi danh sách.

**Nâng cấp database lên `0030_order_view_notification_state`.** Revision này chỉ thêm hai bảng `order_view_states` và `notification_states`, không sửa bảng cũ. Bản cài mới (`setup.py --initialize-database`) tự lên 0030. Với database đã có, dừng ứng dụng, sao lưu `data/trading_simulator.db`, rồi chạy (Windows):

```powershell
$env:PYTHONPATH = (Join-Path (Get-Location) "src")
.\.venv\Scripts\python.exe -m alembic upgrade head
```

Chưa nâng cấp thì giao dịch vẫn chạy trên 0029, nhưng ẩn lệnh và trạng thái đã đọc/đã xóa chưa dùng được.

**Danh mục VN30 đã xác minh.** File `data_sample/historical_demo/2026-11-27_supplement.sqlite.gz` chứa bảng `constituents` với 30 mã VN30 `verified=1`, hiệu lực 26/11/2025–26/11/2026. Setup giải nén file vào `data/market_data/`; adapter dùng danh sách này để xác nhận danh mục mô phỏng của sáu ngày demo. File cũng chứa tick chỉ số và cờ thị trường sáng 27/11/2026 (ngoài sáu ngày demo nên không dùng để phát lại). File này **không** chứa dữ liệu HNX/UPCOM hay OHLCV.

**Sửa lỗi nghiệp vụ trong bản này**

- Lệnh BUY khớp nhưng không hạch toán được ("BUY order and reservation projections are inconsistent"): bước hạch toán đọc lại lệnh trước khi trạng thái khớp được ghi xuống database. Đã ghi trạng thái lệnh trước khi hạch toán.
- Portfolio Historical không định giá được: `PortfolioValuator` nay lấy giá Trade gần nhất (thiếu Trade thì lấy giá Quote) tại mốc đồng hồ mô phỏng từ adapter SQLite, không sao chép Quote sang database nghiệp vụ. NAV, giá trị thị trường, P&L chưa thực hiện, snapshot, Equity Curve, MDD và tỷ trọng tính được.
- Slippage Historical: OMS lưu Best Ask (BUY) / Best Bid (SELL) của độ sâu đã xác nhận còn hiệu lực 5 giây lúc tiếp nhận lệnh.
- Portfolio Return: vốn khởi tạo ghi cùng mốc NAV đầu kỳ không còn bị tính là dòng tiền ngoài.
- Snapshot trùng thời điểm khi nhiều lệnh khớp cùng một mốc dữ liệu làm NAV Change/MDD không tính được: thời điểm snapshot nay tăng dần 1 micro giây theo thứ tự xử lý.
- Thêm Giá khớp bình quân tổng hợp (tổng giá trị khớp / tổng KL khớp). Total P&L được ghi rõ là "Tổng P&L trong kỳ" = lãi/lỗ đã thực hiện + thay đổi lãi/lỗ chưa thực hiện giữa mốc NAV đầu và cuối kỳ.
- Luồng phát lại không còn dừng hẳn khi SQLite tạm khóa ghi; web vẫn phản hồi trong lúc phát.

**Giới hạn còn lại**

- Bộ dữ liệu demo chỉ có 30 mã HOSE thuộc VN30; tab HNX/UPCoM hiển thị trạng thái chưa có dữ liệu cho tới khi bổ sung file dữ liệu tương ứng.
- OHLCV ngày chỉ có cho sáu ngày demo (04–17/11/2026), không đủ 32 phiên từ 04/10.
- Khớp lệnh dựa trên ba bước giá quan sát và giao dịch đã ghi nhận, không phải toàn bộ sổ lệnh thật; lệnh chờ chỉ khớp khi dữ liệu có giao dịch chạm hoặc xuyên giá đặt.
- Tốc độ phát gồm x1, x5, x10. Ở ngày nhiều dữ liệu, tốc độ thực có thể thấp hơn danh nghĩa trên máy yếu; đồng hồ vẫn hiển thị đúng tiến độ đã xử lý.

## Phạm vi

| Trang | Module |
| --- | --- |
| Market Watch | 01 Market Watch, 02 Trading Terminal trong mục lệnh, 03 OMS, 04 Matching Engine, 17 Exchange Rule Engine, 18 Trading Session Engine, 20 Trading Restriction |
| Portfolio | 05 Portfolio Management, 06 Buying Power & Cash, 10 Settlement & Clearing |
| Execution Analytics | 12 Execution Analytics |

Lệnh mới là BUY hoặc SELL theo giá giới hạn LO, lô chẵn 100 cổ phiếu, trong phiên liên tục. BUY giữ tiền theo giá LO × khối lượng còn lại. SELL giữ chứng khoán đã về có thể bán. Tiền bán và chứng khoán mua chờ thanh toán chưa được tính vào tài sản khả dụng. Giao dịch mới có phí và thuế bằng 0. Bút toán, giá vốn và chi phí cũ giữ nguyên. Reset tạo phiên và tài khoản mới, lưu trữ phiên trước và giữ nghĩa vụ đã phát sinh.

**Khớp lệnh mô phỏng.** Xem chính sách `VISIBLE_DEPTH_SNAPSHOT_AND_TRADE_THROUGH` ở mục Demo VN30. BUY xét mức Ask từ thấp lên cao. SELL xét Bid từ cao xuống thấp. Lệnh cùng nguồn chia sẻ ngân sách thanh khoản theo mã, chiều và giá. Bộ khớp giữ ưu tiên giá–thời gian, hỗ trợ khớp từng phần qua nhiều mức và xác nhận tiêu thụ sau commit. Quote trùng và reconnect không tái cấp lượng đã tiêu thụ. Quote chỉ dùng được khi có căn cứ về đơn vị, định danh, thời gian và cách cập nhật độ sâu. Tuổi nhận tối đa 5 giây theo monotonic clock, độc lập với thời gian nguồn. Độ sâu quan sát không đại diện cho toàn bộ sổ lệnh thật. SDK hiện chưa đủ căn cứ để dùng Quote SSI thực tế cho Matching. Quote và Trade quan sát vẫn có thể hiển thị.

**Phiên và trạng thái mã.** Khi SSI xác nhận được trạng thái, trạng thái đó và lịch đều phải cho phép khớp. Khi thiếu trạng thái, điều kiện mô phỏng theo lịch hoặc theo mã chỉ được xét nếu đã có dữ liệu giao dịch đủ chuẩn, không có bằng chứng chặn và mã được xác nhận là cổ phiếu. Website phân biệt phiên dự kiến với trạng thái quan sát. Ngoài giờ có thể xem dữ liệu phiên gần nhất trong cache.

**T+2 mô phỏng.** Ngày đến hạn là ngày thanh toán hợp lệ thứ hai sau ngày giao dịch, theo lịch VSDC đã nạp. Khi thiếu ngày cần thiết, nghĩa vụ chờ bổ sung lịch. Với nghĩa vụ mới, ưu tiên giờ hoàn tất đã cấu hình. Nếu thiếu, simulator dùng **15:00 Asia/Ho_Chi_Minh** vào ngày đến hạn. Đây là giờ mô phỏng. Nghĩa vụ lịch sử giữ chính sách khi phát sinh. Cập nhật vùng ngày cần dùng bằng CSV có nguồn thông qua chức năng import lịch hiện có trong `finance/policies/trading_calendar.py`. Không cần nạp lại lịch quá khứ để vận hành từ ngày hiện tại.

**Định giá.** NAV = tài sản − nghĩa vụ. Vị thế kinh tế gồm chứng khoán đã mua chờ về và loại chứng khoán đã bán chờ giao. Giá vốn bình quân gia quyền cập nhật khi khớp. Snapshot được ghi theo sự kiện hoặc kiểm tra mỗi 60 giây cho tài khoản hoạt động, chỉ ghi định kỳ khi trạng thái thay đổi. Giá định giá dùng Trade hợp lệ đúng nguồn. Thiếu giá thì NAV có thể chưa khả dụng. Nếu mã có cổ tức, chia tách hoặc quyền mua, NAV và P&L có thể chưa phản ánh quyền kinh tế đó.

## Cách đọc Execution Analytics

- **NAV Change** = NAV cuối − NAV đầu. **Portfolio Return** = NAV cuối / NAV đầu − 1. Return cần hai mốc hợp lệ, NAV đầu dương và không có dòng tiền ngoài giữa hai mốc.
- **Fill Rate** = lượng đã khớp / lượng được tiếp nhận, gồm lượng tăng thêm qua sửa lệnh. **Average Fill Price** = tổng giá trị khớp / lượng đã khớp.
- **Slippage.** BUY dùng giá khớp bình quân trừ Best Ask lúc tiếp nhận. SELL dùng Best Bid lúc tiếp nhận trừ giá khớp bình quân. Slippage VND nhân với lượng khớp. Bps tổng hợp chia tổng Slippage VND cho tổng giá trị tham chiếu của lượng khớp rồi nhân 10.000. Dương là bất lợi. Thiếu mốc tham chiếu thì chưa tính được.
- **Latency** đo từ OMS tiếp nhận đến lần khớp đầu, trung bình các lần khớp hoặc lần khớp đủ. Các mốc này thuộc simulator.
- **Realized P&L** của giao dịch mới = doanh thu bán − giá vốn đã bán. **Unrealized P&L** = giá thị trường − giá vốn còn lại. Bút toán đảo được ghi nhận ở kỳ hạch toán đảo. Win Rate và Profit Factor lấy từ các lần đóng vị thế có đủ lịch sử.
- **Drawdown** đo mức giảm so với đỉnh NAV đã quan sát. Tỷ lệ chỉ tính khi đỉnh dương. Tỷ trọng tiền và từng cổ phiếu dùng snapshot cuối kỳ đủ dữ liệu.

## Cây thư mục

```text
setup.py / start.py / stop.py
src/trading_simulator/
  api/                 FastAPI và adapter SSI
  app/                 Streamlit, ba trang, thành phần dùng chung
  config/              cấu hình
  core/                quy tắc, thị trường, OMS, khớp, danh mục và sức mua
  data/                chuẩn hóa, repository, SQLite và migrations
  finance/             Ledger, công thức và lịch có hiệu lực
  services/            runtime, outbox, settlement, phiên và analytics
  analytics/           thống kê thực thi và trực quan hóa
data_sample/           seed quy tắc và dữ liệu lịch có nguồn
docs/api/              contract Analytics
```

**Trạng thái** `IMPLEMENTED_NOT_VERIFIED`. Các trạng thái SSI có thể chỉ là quan sát. Kiểm tra revision, phạm vi lịch thanh toán và nguồn dữ liệu trước khi chạy chế độ ghi mô phỏng.

## Demo VN30 từ SQLite

Bản phân phối có dữ liệu chứa sáu file thị trường theo ngày và một file OHLCV/Securities Summary bổ sung. Các file `.sqlite.gz` trong `data_sample/historical_demo/` chỉ chứa dữ liệu thị trường cần cho demo HOSE và hai chỉ số VNINDEX/VN30. Danh mục demo lấy theo từng ngày ghi nhận. Nếu dùng nguồn dữ liệu khác, đặt các file `YYYY-MM-DD.sqlite` và file bổ sung `YYYY-MM-DD_supplement*.sqlite` vào `data/market_data/`, rồi chạy seed lịch sử ở mục **Cấu hình demo**.

Bộ mô phỏng dùng VN30 trên HOSE và hai chỉ số VNINDEX/VN30. Sáu ngày hỗ trợ là **04, 06, 09, 11, 13 và 17/11/2026**. Adapter mở file nguồn ở chế độ chỉ đọc. Mỗi ngày lấy danh mục 30 mã từ phần dữ liệu VN30 cùng ngày. Danh mục quan sát được gắn trạng thái chưa xác minh thành phần chính thức khi thiếu nguồn có hiệu lực.

- **04/11** có Quote REST/EOD và thiếu bảng Trade. Bảng giá vẫn hiển thị được theo mốc. Lịch sử Trade ngày này trống. Các giá trị Quote tổng hợp không tạo giao dịch giả.
- **06 và 11/11** có Quote từ nhiều luồng REST và WS cùng với bảng Trade.
- **09, 13 và 17/11** có Quote từ các luồng SSI HOSE/VN30 và có bảng Trade. Những trường trạng thái mã bị trống giữ nguyên trạng thái chưa xác nhận.
- OHLCV ngày và Securities Summary đọc từ file bổ sung, kể cả bản có hậu tố. Chỉ dùng khoảng **04/10–17/11/2026**. Dữ liệu ngày đang phát chỉ xuất hiện từ 15:00. Tham chiếu, trần, sàn ưu tiên bản ghi static đúng ngày và đúng mốc. REST chỉ bổ sung trường API thực sự có.
- Cửa sổ phát là **09:00–15:00 giờ Việt Nam**. Trong Market Watch, chọn phát hoặc tạm dừng và tốc độ x1/x5/x10. Nút làm mới đọc đến mốc hiện tại. Lịch sử Trade, chỉ số và biểu đồ dùng dữ liệu thực có sẵn.

Từ thư mục gốc, chạy:

```bash
python start.py --source SQLITE_HISTORICAL --historical-at 2026-11-13T09:00:00+07:00 --read-only-startup
```

Lệnh trên dùng để xem demo. Để bắt đầu **phiên tài khoản cơ sở mới với 1 tỷ VND ảo**, dừng ứng dụng bằng `python stop.py` và chạy:

```bash
python start.py --source SQLITE_HISTORICAL --historical-at 2026-11-13T09:00:00+07:00 --confirm-switch
```

`--confirm-switch` mở phiên lịch sử mới. Ứng dụng ưu tiên chủ của phiên lịch sử đang hoạt động. Nếu chưa có phiên lịch sử và có nhiều chủ phiên ở các nguồn khác, ứng dụng tạo một phiên lịch sử riêng và giữ nguyên các phiên đó. Nếu có nhiều chủ phiên lịch sử đang hoạt động, ứng dụng mở ở chế độ xem. Khi thay một phiên xác định được chủ, ứng dụng hủy phần lệnh đang chờ, giải phóng giữ chỗ, lưu trữ phiên cũ và giữ lịch sử cùng nghĩa vụ đã phát sinh. Dùng `--historical-at` để chọn một trong sáu ngày. Nếu truyền giờ sau 09:00, lần phát đầu đọc tuần tự từ 09:00 đến mốc đã chọn. Chế độ SQLite dùng đồng hồ riêng và không kết nối SSI.

Để tiếp tục phiên lịch sử đang hoạt động sau khởi động lại, chọn cùng ngày bằng `--historical-at` và bỏ cả hai cờ `--confirm-switch` và `--read-only-startup`. Đồng hồ phục hồi theo mốc đã lưu. Lệnh đang chờ dùng ngân sách thanh khoản đã lưu của phiên đó.

Nếu cần chuyển về nguồn SSI, dừng tiến trình trước rồi chạy `python start.py --source SSI_REALTIME --confirm-switch`. Dùng `--read-only-startup` thay `--confirm-switch` để xem dữ liệu SSI mà không mở phiên mới. Khi SSI mất kết nối, nguồn vẫn là SSI và chỉ hiển thị cache còn lưu trong phạm vi cho phép.

**Chính sách khớp lệnh lịch sử `VISIBLE_DEPTH_SNAPSHOT_AND_TRADE_THROUGH` (phương án C).**

- *Lệnh ăn ngay theo bảng giá (A).* Mỗi Quote đủ điều kiện được coi là ảnh chụp ba bước giá mỗi bên. Khối lượng khả dụng ở một mức = khối lượng đang hiển thị − phần đang giữ chỗ − phần chính phiên mô phỏng đã khớp ở mức đó trong 60 giây mô phỏng gần nhất (dữ liệu ghi lại không phản ánh lệnh của người dùng, nên không mua lặp lại cùng một khối lượng). Mức giá mới xuất hiện được cấp thanh khoản; mức giá biến mất về 0. BUY xét Ask từ thấp lên cao, SELL xét Bid từ cao xuống thấp, có thể khớp nhiều mức và khớp từng phần.
- *Lệnh chờ theo giao dịch thực tế (B).* Khi dữ liệu có giao dịch ở giá P: lệnh BUY giới hạn L ≥ P (SELL: L ≤ P) đang chờ được khớp tại chính giá L, tối đa bằng khối lượng giao dịch. Nếu P = L, khối lượng đang hiển thị cùng phía tại giá L (hàng đợi phía trước, lấy từ Quote gần nhất và chỉ giảm theo Quote sau) phải được tiêu hết trước; nếu giao dịch xuyên qua giá L, hàng đợi coi như đã hết. Thanh khoản này chỉ tồn tại đến Quote kế tiếp.
- Khối lượng khớp làm tròn xuống lô 100; chỉ khớp trong phiên liên tục, trong 5 giây mô phỏng kể từ quan sát hợp lệ gần nhất; giá phải đúng bước giá và trong biên độ. Ưu tiên giá–thời gian giữa các lệnh của phiên mô phỏng được giữ nguyên.
- Đây vẫn là mô phỏng dựa trên dữ liệu quan sát: không có toàn bộ sổ lệnh, thị trường ghi lại không phản ứng với lệnh của người dùng.

**Đơn vị dữ liệu lịch sử.** Theo quy ước do người dùng xác nhận, giá là VND/cổ phiếu, khối lượng Bid/Ask và Trade là số cổ phiếu, hệ số quy đổi bằng 1. Ví dụ, `bid_vol = 800` là 800 cổ phiếu. Cơ sở đơn vị này chỉ áp dụng cho kho demo và độc lập với tài liệu SSI. Luồng SSI realtime giữ nguyên các điều kiện xác nhận.

**Điều kiện khớp lệnh lịch sử.** Mã phải thuộc danh mục mô phỏng VN30 HOSE cùng ngày, có hồ sơ cổ phiếu hoạt động trong danh mục nghiệp vụ, bộ quy tắc có hiệu lực, phiên liên tục đã xác nhận và đủ căn cứ về giá tham chiếu, trần, sàn. Khi thiếu trạng thái mã, hệ thống có thể cho phép theo `SIMULATED_ELIGIBILITY_UNCONFIRMED` nếu các điều kiện kia đều đạt và chưa ghi nhận hạn chế. Trạng thái đình chỉ, hạn chế, mã trạng thái chưa hiểu hoặc bằng chứng xung đột vẫn khóa khớp. Quote cuối ngày và Quote ngoài cửa sổ hợp lệ chỉ dùng để hiển thị.

**Cấu hình demo.** Sau khi database ở revision `0029_scoped_liquidity`, từ thư mục dự án chạy lệnh sau bằng Python của `.venv`.

```powershell
$env:PYTHONPATH = (Join-Path (Get-Location) "src")
.\.venv\Scripts\python.exe -m trading_simulator.data.ingestion.business_config_seed --historical-demo
```

Seed giữ nguyên hồ sơ chứng khoán đã có và nạp các mã HOSE thuộc danh mục mô phỏng VN30 từ static. Bộ quy tắc `HOSE-DEMO-2026-11` gắn nhãn `SIMULATED_RULE_POLICY` và chỉ dùng trong mô phỏng lịch sử. Lịch HOSE/VSDC đủ dữ liệu được tái sử dụng, bao gồm T+2 ngày 19/11 cho giao dịch 17/11.

Quote REST trong phiên và Quote WebSocket có thể cấp ngân sách ban đầu nếu độ sâu, timestamp, phiên và giá đều đạt điều kiện. Chỉ dùng tham chiếu, trần và sàn có bằng chứng đúng mã, đúng ngày, đã có tại thời điểm mô phỏng. Bản REST tải sau phiên chỉ phục vụ hiển thị. Biên độ ±7% chỉ dùng làm giới hạn mô phỏng khi có tham chiếu và trạng thái bình thường được ghi nhận. Mã thiếu trạng thái vẫn cần cặp trần/sàn thực tế để đủ điều kiện.

Mở [Trading Simulator](http://127.0.0.1:8501). Dừng bằng `python stop.py`.
