# Nghiệp vụ giao dịch và khớp lệnh mô phỏng

Tài liệu chi tiết cho [README](../README.md). Lịch và quy tắc HOSE: [lich_va_quy_tac.md](lich_va_quy_tac.md).

## Quy tắc giao dịch mô phỏng

- **Vốn và loại lệnh:** tài khoản cơ sở với **1.000.000.000 VND ảo**. Lệnh BUY/SELL loại LO, ATO, ATC, MTL (mục **Lệnh ATO, ATC và MTL** bên dưới), lô chẵn 100, chỉ mã VN30 HOSE của ngày đang phát. Phí và thuế bằng 0. Thanh toán T+2 theo lịch đã nạp.
- **Exchange Rule Engine:** bước giá, biên độ, lô, trạng thái mã và khung phiên HOSE lấy từ `config/luat_hose.json` (kế thừa OrderTempo, hiệu lực từ 05/05/2025, không giới hạn theo 6 ngày demo). Lịch giao dịch và lịch thanh toán T+2 lấy từ `config/ngay_nghi.json`. Bộ thu thập dùng chung hai file này (xem [lich_va_quy_tac.md](lich_va_quy_tac.md)).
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

## Lệnh ATO, ATC và MTL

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
- **Thứ tự ưu tiên** (Quyết định 22/QĐ-HĐTV ngày 16/03/2026, Điều 22: ưu tiên giá, sau đó thời gian). Lệnh ATO/ATC mua mang mức ưu tiên giá của giá trần, ATO/ATC bán mang mức ưu tiên giá của giá sàn:

  | Trường hợp | Lệnh được ưu tiên |
  | --- | --- |
  | ATO/ATC và LO mua dưới giá trần / LO bán trên giá sàn | ATO/ATC |
  | LO mua giá trần / LO bán giá sàn nhập trước ATO/ATC | LO |
  | LO mua giá trần / LO bán giá sàn nhập sau ATO/ATC | ATO/ATC |
  | Các lệnh ATO/ATC cùng chiều | Lệnh nhập trước |
  | Các lệnh LO cùng chiều | Giá tốt hơn, sau đó thời gian |
  - LO mua cao hơn (bán thấp hơn) giá khớp được xét khớp.
  - LO bằng giá khớp dùng cơ chế hàng đợi của Hybrid Matching. Khối lượng hiển thị cùng phía tại giá đó trong Quote cuối cùng của phiên định kỳ được coi là hàng đợi phía trước.
- **Thanh khoản dùng chung:** mỗi chiều, mỗi mã, mỗi phiên mô phỏng chỉ có floor(20% × khối lượng khớp định kỳ thực tế / 100) × 100 cổ phiếu. Phần này chia cho mọi lệnh và mọi tài khoản của phiên mô phỏng, không cấp riêng cho từng lệnh. Tham số `thanh_khoan_dinh_ky_pct` nằm trong `luat_hose.json`.
- **Sau phiên định kỳ:**
  - phần ATO/ATC chưa khớp tự hủy và được giải phóng giữ chỗ (trạng thái Hết hạn);
  - LO chưa khớp sau ATO tiếp tục vào phiên liên tục.
  - LO chưa khớp sau ATC hết hiệu lực khi kết thúc ngày giao dịch (15:00 mô phỏng): trạng thái Hết hạn, lý do `END_OF_DAY`, tài sản giữ chỗ được giải phóng. Mọi lệnh còn mở lúc cuối ngày đều xử lý như vậy.
- **Không tái sử dụng Trade định kỳ:** Trade đã được nhận diện là khớp định kỳ chỉ dùng cho khớp định kỳ, không đi vào Trade-based Matching của phiên liên tục. Thanh khoản cấp tạm cho phiên định kỳ mà chưa dùng hết được thu hồi ngay trong cùng giao dịch, nên không bị lệnh khác tiêu thụ sau đó.
- **Không sửa/hủy** bất kỳ lệnh nào trong ATO/ATC, kể cả LO, ở cả frontend và backend. Lệnh ATO/ATC luôn bị khóa.
- **Nguyên tử và idempotent:** với mỗi phiên mô phỏng, các bước sau nằm trong **một giao dịch DB**: dấu "đã xử lý phiên định kỳ" (theo phiên mô phỏng, ngày, mã, ATO/ATC), cấp thanh khoản tạm, toàn bộ execution kèm OMS/Ledger/Portfolio/Settlement, hủy phần ATO/ATC dư và thu hồi thanh khoản thừa.
  - Lỗi ở bất kỳ bước nào làm toàn bộ được hoàn tác.
  - Khi khởi động lại, hệ thống nạp các dấu đã lưu nên không khớp lặp và không chặn nhầm phiên liên tục.
- **Điều kiện dữ liệu** xét theo từng mã, từng phiên và từng ngày, không cố định danh sách ngày:
  - 09, 11, 12, 13, 17/11/2026 đủ dữ liệu ATO và ATC cho cả 30 mã VN30;
  - 10/11/2026 có ATO; Trade dừng lúc 14:29:21 nên không có khớp ATC, lệnh ATC ngày này bị từ chối (thiếu dữ liệu phiên định kỳ).

  Mã hoặc ngày thiếu dữ liệu vẫn hiển thị dữ liệu phiên định kỳ, nhưng khóa đặt lệnh trong phiên đó và ghi lý do.

**MTL – Market to Limit (cả 6 ngày, hai phiên liên tục).**

- Không nhập giá. Lệnh khớp ngay từ giá đối ứng tốt nhất, lần lượt qua các mức trong Quote ba bước giá. Phần này dùng chung Quote-based Matching và Shared Liquidity Pool hiện có.
- Không có thanh khoản đối ứng hợp lệ ngay lúc nhận: lệnh bị hủy và giải phóng giữ chỗ.
- Khớp một phần: phần còn lại chuyển thành LO.
  - BUY: giá khớp cuối cùng của chính lệnh + 1 bước giá, tối đa bằng giá trần.
  - SELL: giá khớp cuối cùng − 1 bước giá, tối thiểu bằng giá sàn.
  - Giá được tính bằng `gia_mtl_con_lai()`/`them_buoc()` của OrderTempo, xử lý đúng ngưỡng bước giá 10.000 và 50.000 VND.
- Phần LO tiếp tục tham gia Hybrid Matching. Lệnh giữ nguyên order ID, loại lệnh gốc (MTL), lịch sử khớp và liên kết Ledger.
- **Khôi phục sau restart (schema hiện có, không migration):**
  - `order_type = MTL` lưu loại gốc; `limit_price` lưu giá chuyển đổi, có giá nghĩa là lệnh hiện là LO; sự kiện `MTL_CONVERTED` lưu giá khớp cuối và khối lượng còn lại; execution, Ledger và phần giữ chỗ (`reserve_price_vnd`) giữ nguyên trong DB.
  - Khi khởi động, MTL đã nhận nhưng chưa kịp chốt (sự cố giữa lúc khớp và lúc chuyển) được chốt trước khi phát lại: hủy nếu chưa khớp, hoặc chuyển LO. Nếu bảng giá chưa được nạp lại, trần/sàn lấy theo giá giữ chỗ đã ghi lúc nhận lệnh.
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

## Cách đọc Execution Analytics

- **NAV Change** = NAV cuối − NAV đầu. **Portfolio Return** = NAV cuối / NAV đầu − 1. Cần hai mốc hợp lệ, NAV đầu dương và không có dòng tiền ngoài.
- **Fill Rate** = lượng khớp / lượng tiếp nhận. **Average Fill Price** = tổng giá trị khớp / lượng khớp.
- **Slippage:**
  - BUY = giá khớp bình quân − Best Ask lúc tiếp nhận. SELL = Best Bid lúc tiếp nhận − giá khớp bình quân.
  - Giá trị dương là bất lợi. Bps tính trên tổng giá trị tham chiếu.
- **Latency** đo từ lúc OMS tiếp nhận đến lần khớp đầu, đến trung bình các lần khớp và đến lần khớp đủ.
- **Realized / Unrealized P&L**, Win Rate, Profit Factor lấy từ sổ cái và các lần đóng vị thế. **Drawdown** so với đỉnh NAV đã quan sát.
