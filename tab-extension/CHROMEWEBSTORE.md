# Chrome Web Store Listing — Tranlate (v2.2.0)

Last Updated: 2026-10-24

## Basic Information
- **Name**: Tranlate — Phụ đề Song ngữ Realtime
- **Short Description**: Hiển thị phụ đề song ngữ thời gian thực ngay trong khung video trên mọi website (YouTube, Bilibili, Douyin, TikTok, Coursera, HTML5).
- **Primary Category**: Productivity
- **Secondary Category**: Accessibility
- **Pricing**: Free

## Permissions Justification
- `tabs`: Cần thiết để xác định video tab hiện tại khi người dùng bấm mở phụ đề và đồng bộ phụ đề song ngữ theo đúng tiến trình video đang xem.
- `activeTab`: Cho phép hiển thị giao diện phụ đề song ngữ trực tiếp trong khung video của trang web người dùng đang tương tác.
- `tabCapture`: Cho phép tiếp nhận luồng hình ảnh và âm thanh của riêng tab video được người dùng chọn để nhận diện chữ cứng và giọng nói trên các nền tảng video không có phụ đề rời (Douyin, TikTok).
- `offscreen`: Dùng để xử lý luồng âm thanh và trích xuất hình ảnh video dưới nền mà không làm gián đoạn hay đơ giao diện duyệt web của người dùng.
- `scripting`: Dùng để gắn khung hiển thị phụ đề song ngữ vào video player trên trang web.
- `storage`: Lưu trữ các tùy chọn cá nhân của người dùng như ngôn ngữ nguồn, ngôn ngữ dịch, cỡ chữ và chế độ hiển thị song ngữ.
- `nativeMessaging`: Cho phép tiện ích kết nối tự động với dịch vụ xử lý ngoại tuyến trên máy tính để đọc chữ cứng và dịch nhanh mà không yêu cầu cấu hình thủ công.

## Host Permissions Justification
- `http://127.0.0.1:19876/*`, `http://localhost:19876/*`: Giao tiếp cục bộ với bộ giải mã chữ cứng và âm thanh trên máy.
- `https://clients5.google.com/*`, `https://translate.googleapis.com/*`: Cung cấp dịch vụ dịch thuật phụ đề miễn phí không cần thiết lập API key.
- `https://generativelanguage.googleapis.com/*`: Dịch thuật nâng cao theo ngữ cảnh bằng mô hình Gemini AI khi người dùng cung cấp API key cá nhân.
- `https://openrouter.ai/*`, `https://api.deepseek.com/*`: Tùy chọn kết nối các nhà cung cấp mô hình ngôn ngữ thay thế theo cấu hình của người dùng.
- `https://www.youtube.com/*`, `https://m.youtube.com/*`, `https://www.bilibili.com/*`, `https://*.douyin.com/*`, `https://*.tiktok.com/*`: Trích xuất và tải phụ đề gốc trực tiếp từ trình phát video trên các nền tảng video phổ biến.

## Version History
- **2.2.0 (2026-10-24)**:
  - Hỗ trợ dịch chữ cứng (Hardsub OCR) và âm thanh video trên Douyin, TikTok với 0 cần API key (tự động kích hoạt qua dịch vụ nền).
  - Tự động phát hiện phụ đề chữ đen trên nền sáng (whiteboard/slide bài giảng) và tự nâng khung dịch lên trên phụ đề gốc để tránh che chữ.
  - Sửa lỗi trình quản lý mật khẩu Chrome tự điền mã ghép nối gây lỗi kết nối.
- **2.1.0 (2026-10-24)**:
  - Khắc phục lỗi phụ đề YouTube 2026 (POToken) và hiển thị phụ đề song ngữ trực tiếp trong khung video.
- **2.0.0 (2026-10-24)**:
  - Ra mắt kiến trúc đa tầng (Tier 1: phụ đề gốc có sẵn trễ 0s, Tier 2: live CC, Tier 3: OCR & âm thanh tab).
