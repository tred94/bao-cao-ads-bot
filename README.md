# Bot Báo Cáo Ads 24/7

Bot Telegram báo cáo Facebook Ads, đồng bộ Google Sheet, chạy trên GitHub Actions.

## Vận hành

- Workflow `Chay Bot Ads 24/7` chạy theo lịch mỗi giờ, `repository_dispatch` loại `thuc_day_bot`, hoặc chạy tay bằng **Actions → Run workflow**. Push code lên `main` không còn tự khởi động bot (tránh trigger trùng); sau khi sửa code hãy Run workflow thủ công.
- Mỗi phiên bot duy trì tối đa 54 phút, phiên mới trong nhóm concurrency `bot-running-group` sẽ thay thế phiên cũ.
- Log có timestamp, heartbeat 5 phút và không in token. Xem log ở step **Khởi chạy Bot**.

## Secrets (Settings → Secrets and variables → Actions)

`FB_ACCESS_TOKEN`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `GEMINI_API_KEY`, `OPENAI_API_KEY`, `SHEET_WEBHOOK_URL`.

Thay FB token: sửa secret `FB_ACCESS_TOKEN`, rồi Run workflow để phiên mới dùng token mới. Bot kiểm tra hạn token lúc khởi động và cảnh báo Telegram nếu còn dưới 7 ngày (khi lấy được `expires_at`).

## Backup / rollback

Bản trước đợt sửa 17/12/2026 nằm ở branch `backup/truoc-sua-2026-12-17-1259470` (commit `1259470`). Muốn quay lại: tạo branch/PR từ branch backup đó hoặc khôi phục `bot.py` và `.github/workflows/main.yml` từ commit backup lên `main`, sau đó Run workflow thủ công.

## Lưu ý lệnh nạp tiền

Mỗi lệnh nạp gửi kèm `request_id` ổn định theo Telegram `update_id` để phía Google Apps Script có thể chống ghi trùng. Apps Script cần kiểm tra `request_id` đã xử lý chưa và trả `{"status": "duplicate"}` nếu trùng; nếu chưa bổ sung phía Apps Script, bot chỉ giảm rủi ro chứ chưa đảm bảo chống trùng tuyệt đối khi bị hủy giữa chừng.
