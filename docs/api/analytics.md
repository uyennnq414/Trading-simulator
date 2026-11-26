# API hiệu suất Portfolio Snapshot

`GET /analytics/sessions/{session_id}/accounts/{account_id}/performance` trả
snapshot danh mục đã lưu trong khoảng `[period_start, period_end)`. Các trang
snapshot được sắp xếp tăng dần theo `(snapshot_at, snapshot_id)`. Tổng số lượng
và Beginning/Ending NAV đại diện cho toàn khoảng truy vấn, không chỉ trang hiện
tại. Hệ thống không nội suy, thay thế, gộp hoặc tính lại snapshot.

`nav_change_vnd` bằng `ending_nav - beginning_nav`, đơn vị integer VND. Chỉ số
này không phải lợi nhuận đầu tư hoặc Portfolio Return. Nạp/rút tiền có thể làm
NAV thay đổi; endpoint không phân loại dòng tiền hoặc tính return. Timestamp trùng,
timestamp sai và NAV đầu/cuối không hợp lệ làm NAV Change thành unavailable; API
trả reason tương ứng. NAV bằng 0 hoặc âm được chấp nhận nếu khớp giá trị tài
sản/nghĩa vụ đã lưu.

Mỗi request đọc scope, summary, hai mốc và trang snapshot trong cùng một
transaction SQLite. Tính nhất quán được bảo đảm bên trong request đó. Cursor
không đóng băng tập snapshot giữa nhiều HTTP request: nếu snapshot thay đổi giữa
các lần tải trang thì total và summary cũng có thể thay đổi. Cursor chỉ xác định
vị trí trang tiếp theo, không phải token snapshot database hay watermark thời gian
tạo dữ liệu.

Endpoint không đánh giá stale observation hoặc khoảng trống thời gian; các mục
này được ghi `NOT_EVALUATED` trong `data_issues`.
