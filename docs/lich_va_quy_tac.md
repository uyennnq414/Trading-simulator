# Lịch giao dịch, quy tắc sàn HOSE và lịch thanh toán T+2

Tài liệu chi tiết cho [README](../README.md).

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
  - LO/MTL khớp trong hai phiên liên tục; ATO/ATC/LO trong phiên định kỳ khớp theo Historical Auction Matching ([nghiep_vu_khop_lenh.md](nghiep_vu_khop_lenh.md));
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
