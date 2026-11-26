"""Hướng dẫn sử dụng các chức năng mô phỏng."""

import streamlit as st

from html import escape

from trading_simulator.app.frontend_common import (
    ApiResponse,
    card,
    display_status,
    format_vi_integer,
    render_api_response_error,
    render_page_intro,
    section_title,
    selected_scope,
)


def render() -> None:
    render_page_intro("Learning", "Tìm hiểu cách theo dõi thị trường và sử dụng tài khoản mô phỏng.")
    guide_col, account_col = st.columns([1.55, 1], gap="medium")
    with account_col, card("lg_account"):
        _render_account_explanations()
    with guide_col, card("lg_guide"):
        section_title("Hướng dẫn sử dụng", "book")
        _render_guides()
    with card("lg_features"):
        section_title("Khám phá 17 chức năng", "bulb")
        st.caption("Các mục dưới đây dẫn đến phần hiển thị liên quan. Khả năng sử dụng phụ thuộc dữ liệu và chế độ vận hành.")
        groups = (
            ("Market Watch", "Giá, chỉ số và dữ liệu phiên gần nhất.", "Market Watch"),
            ("Trading Terminal", "Theo dõi mã và biểu mẫu lệnh mô phỏng.", "Trading Terminal"),
            ("Personal Order Book", "Danh sách và trạng thái các lệnh đã ghi nhận.", "Trading Terminal"),
            ("Matching Engine", "Khớp lệnh mô phỏng tạm thời chưa khả dụng.", "Trading Terminal"),
            ("Portfolio Management", "NAV và danh mục của tài khoản đã chọn.", "Portfolio"),
            ("Buying Power & Cash", "Tiền khả dụng, sức mua và tài sản giữ chỗ.", "Portfolio"),
            ("Margin Management", "Thông tin ký quỹ theo dữ liệu tài khoản.", "Portfolio"),
            ("Risk Monitor", "Cảnh báo rủi ro và nghĩa vụ bổ sung ký quỹ.", "Portfolio"),
            ("Execution Cost", "Chi phí đã ghi nhận khi có dữ liệu giao dịch.", "Analytics"),
            ("Settlement & Clearing", "Nghĩa vụ tiền và chứng khoán chờ thanh toán.", "Portfolio"),
            ("Corporate Actions", "Tính năng tạm thời chưa khả dụng.", "Learning"),
            ("Performance Analytics", "Hiệu suất, lãi lỗ và phân bổ danh mục.", "Analytics"),
            ("Learning & Explanation", "Hướng dẫn sử dụng và giải thích các chỉ tiêu.", "Learning"),
            ("Exchange Rules", "Chỉ hỗ trợ cổ phiếu, lệnh giới hạn và lô chẵn 100 cổ phiếu trong phạm vi hiện tại.", "Learning"),
            ("Session & Auction", "Xem riêng lịch phiên dự kiến và dữ liệu quan sát. Đấu giá chưa được bật.", "Market Watch"),
            ("Trading Restrictions", "Điều kiện giao dịch phụ thuộc trạng thái phiên và mã.", "Trading Terminal"),
            ("Conditional Orders", "Stop Loss, Take Profit, Trailing Stop và OCO tạm thời chưa khả dụng.", "Trading Terminal"),
        )
        for start in range(0, len(groups), 3):
            columns = st.columns(3)
            for column, (title, description, destination) in zip(columns, groups[start : start + 3]):
                column.markdown(
                    f"<div class='ts-feature'><b>{escape(title)}</b><p>{escape(description)}</p>"
                    f"<span>Xem tại {escape(destination)}</span></div>",
                    unsafe_allow_html=True,
                )


def _render_guides() -> None:
    with st.expander("Bắt đầu", expanded=True):
        st.markdown("""
- Chọn phiên và tài khoản mô phỏng trong thanh bên để xem danh mục.
- Số vốn ban đầu theo chính sách mặc định là 1 tỷ đồng. Số dư thực tế của từng phiên được hiển thị trên Portfolio.
- Thông tin ngày giờ và nguồn dữ liệu được trình bày cùng số liệu thị trường.
""")
    with st.expander("Market Watch"):
        st.markdown("""
Xem chỉ số, bảng giá và biểu đồ. Tìm mã chứng khoán để xem giá và độ sâu mua bán.
Dữ liệu phiên gần nhất được ghi rõ để bạn biết thời điểm dữ liệu được cập nhật.
""")
    with st.expander("Trading Terminal"):
        st.markdown("""
Theo dõi giá, sức mua, lệnh và lịch sử khớp. Lệnh giới hạn cho phép chọn giá.
Stop Loss, Take Profit, Trailing Stop và OCO là các cách thiết lập điều kiện cho lệnh mô phỏng.
Những chức năng chưa đủ điều kiện sử dụng sẽ có thông báo trên màn hình.
""")
    with st.expander("Portfolio và thanh toán"):
        st.markdown("""
NAV thể hiện giá trị tài sản ròng. Xem tiền khả dụng, chứng khoán nắm giữ và nghĩa vụ đang chờ thanh toán.
T+2 là ngày thanh toán dự kiến theo lịch có hiệu lực. Ngày đến hạn và thời điểm hoàn tất có thể khác nhau.
""")
    with st.expander("Analytics"):
        st.markdown("""
- **NAV Change** là chênh lệch NAV giữa hai mốc. Nạp hoặc rút vốn cũng làm NAV thay đổi.
- **Portfolio Return** thể hiện hiệu suất danh mục theo dữ liệu đủ điều kiện.
- **Maximum Drawdown** thể hiện mức giảm lớn nhất từ đỉnh NAV trong kỳ.
- **Volatility** mô tả biến động của chuỗi lợi suất. **Calmar Ratio** so sánh lợi suất năm hóa với mức giảm lớn nhất.
- **P&L** cho biết lãi lỗ đã thực hiện và chưa thực hiện khi có đủ dữ liệu.
- Biểu đồ phân bổ, so sánh chỉ số và chi phí giúp xem các chỉ tiêu theo từng góc nhìn.

Khi dữ liệu chưa đầy đủ, giá trị tương ứng được để trống kèm thông báo.
""")
    with st.expander("Cảnh báo margin và câu hỏi thường gặp"):
        st.markdown("""
Cảnh báo margin giúp giải thích tỷ lệ an toàn, nghĩa vụ bổ sung ký quỹ và rủi ro đối với tài sản.

**Chưa thấy dữ liệu?** Chọn tài khoản và khoảng thời gian, sau đó tải lại. Một số dữ liệu chỉ xuất hiện khi đã phát sinh trong phiên.

**Tính năng chưa khả dụng?** Một số chức năng mô phỏng đang tạm thời giới hạn. Bạn vẫn có thể xem thông tin hiện có.

**Không kết nối được?** Kiểm tra ứng dụng và thử làm mới trang.
""")


def _render_account_explanations() -> None:
    section_title("Giải thích dữ liệu tài khoản", "bulb")
    _, session_id, account_id, verified = selected_scope()
    topics = {"buying-power": "Tiền và sức mua", "analytics": "Chỉ tiêu Analytics", "order": "Lệnh gần nhất", "execution": "Giao dịch gần nhất", "settlement": "Nghĩa vụ thanh toán", "snapshot": "NAV đã ghi nhận", "position": "Vị thế chứng khoán", "risk": "Cảnh báo đã ghi nhận"}
    topic = st.selectbox("Nội dung", list(topics), format_func=topics.get, key="learning_topic")
    symbol = st.text_input("Mã chứng khoán", key="learning_symbol").strip().upper() if topic == "position" else ""
    refresh = st.button("Làm mới giải thích", key="learning_refresh", disabled=not verified)
    if not verified:
        st.info("Chọn tài khoản mô phỏng để xem giải thích từ dữ liệu thực tế.")
        return
    signature = (session_id, account_id, topic, symbol)
    if refresh or st.session_state.get("learning_signature") != signature:
        st.session_state["learning_signature"] = signature
        st.session_state["learning_result"] = st.session_state["_frontend_api_client"].get(
            f"/analytics/sessions/{session_id}/accounts/{account_id}/explanations/{topic}", params={"symbol": symbol} if symbol else None
        ) if topic != "position" or symbol else None
    result = st.session_state.get("learning_result")
    if not isinstance(result, ApiResponse):
        st.caption("Chọn mã để xem giải thích vị thế.")
    elif not result.ok:
        render_api_response_error(result)
    else:
        rows = result.data.get("items") or []
        if not rows:
            st.info("Chưa có dữ liệu đã ghi nhận cho nội dung này.")
        for row in rows:
            with st.container(border=True):
                st.markdown(f"**{row.get('title') or 'Giải thích'}**")
                if row.get("status") == "AVAILABLE":
                    content = str(row.get("content") or "")
                    for term in ("projection", "Projection", "Cash Projection"):
                        content = content.replace(term, "số dư đã ghi nhận")
                    for technical, public in {"DISABLED": "chưa bật", "EDUCATIONAL_ONLY": "chỉ cảnh báo và hướng dẫn", "UNAVAILABLE": "chưa có dữ liệu", "BLOCKED": "tạm thời chưa khả dụng", "Force Sell Execution": "Bán cưỡng chế"}.items():
                        content = content.replace(technical, public)
                    st.write(content)
                else:
                    st.caption(display_status(row.get("status")))
                labels = {"cash_balance_vnd": "Tiền mặt", "available_cash_vnd": "Tiền khả dụng", "reserved_cash_vnd": "Tiền giữ chỗ", "buying_power_vnd": "Sức mua", "nav_vnd": "NAV", "quantity": "Khối lượng", "executed_quantity": "Đã khớp"}
                for field, label in labels.items():
                    if field in (row.get("metrics") or {}):
                        st.caption(f"{label}: {format_vi_integer(row['metrics'][field])}")
