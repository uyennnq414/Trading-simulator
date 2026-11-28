# Execution Analytics API

`GET /analytics/sessions/{session_id}/accounts/{account_id}/performance`

Truyền `period_start`, `period_end` có timezone, `limit` và `cursor` nếu có. Kỳ truy vấn theo khoảng nửa mở. Account phải thuộc session; có thể đọc session đang hoạt động và phiên lưu trữ. Cursor chỉ phân trang snapshot. NAV đầu/cuối, Return, MDD và thống kê lệnh lấy trên toàn khoảng.

Response trả chuỗi NAV, trạng thái chất lượng, số snapshot, NAV Change, Portfolio Return, Drawdown, P&L, tỷ trọng, thống kê episode và `execution_metrics`. Các giá trị Decimal serialize dưới dạng chuỗi. Giá trị thiếu là `null`. Chi tiết lệnh phục vụ hiển thị được giới hạn 100 dòng; số tổng hợp dùng toàn bộ tập lệnh đủ điều kiện.

`execution_metrics` dùng ngày tiếp nhận để chọn tập lệnh, lấy trạng thái hiện tại của lệnh và chỉ tính các lần khớp trước cuối kỳ. Lệnh hủy sau khớp một phần vẫn có execution. Số lệnh từ chối phản ánh lệnh REJECTED có bản ghi. Lỗi validation trước khi ghi lệnh chưa được lưu thành lệnh REJECTED.

Ngày giờ nguồn và dữ liệu cache không thay thế bằng chứng giao dịch. Thiếu lịch sử điều chỉnh khối lượng hoặc mốc Slippage thì chỉ tiêu tương ứng không có giá trị.
