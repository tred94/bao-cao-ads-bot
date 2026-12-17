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

## Chuẩn báo cáo (cải tiến Top 5, 17/12/2026)

- **Ngày Việt Nam**: mọi báo cáo dùng `time_range` theo ngày giờ VN tường minh, không dùng `date_preset` của Facebook. Báo cáo ghi rõ kỳ, giờ VN và thời điểm tạm chốt.
- **KPI sau VAT**: `KPI_GIA_MESS` (mặc định 60.000đ) xét trên chi phí **sau VAT**. Báo cáo hiện cả giá/mess QC và giá/mess sau VAT; màu xanh/vàng/đỏ, tiền vượt KPI và AI đều dùng sau VAT. Tiền vượt KPI = max(0, chi sau VAT − KPI × mess).
- **Mẫu tối thiểu**: chỉ kết luận đạt/vượt KPI khi chi sau VAT ≥ 200.000đ hoặc mess ≥ 5; nhỏ hơn hiện ⚪ "chưa đủ mẫu".
- **Mess** = cuộc trò chuyện bắt đầu (`messaging_conversation_started_7d`).
- **Reach/frequency**: chỉ giữ cấp ad; không cộng reach nhiều ad/campaign lên cấp gom (trùng người).
- **Tiền tệ**: tài khoản khác VND không cộng vào tổng VND, liệt kê riêng. Spend giữ thập phân tới tổng cuối mới làm tròn.
- **So sánh**: báo cáo tổng/8h so kỳ trước và trung bình 7 ngày/ngày (chi sau VAT, mess, giá/mess sau VAT); cần xử lý xếp theo tiền vượt KPI; điểm sáng cần đạt KPI + đủ mẫu, ghi "ổn định TB7" nếu 7 ngày trước cũng đạt.
- **Số dư theo ngày**: số dư cụm (Sheet) chia chi TB/ngày (TB7 sau VAT) ra số ngày còn chạy, ngày dự kiến hết và tiền cần nạp cho 7 ngày; cảnh báo khi còn ≤ 3 ngày.
- **Bất thường**: tài khoản nợ/vô hiệu hóa (`disable_reason`), chạm/gần chạm spend cap, campaign đang bật nhưng 0 chi tiêu trong kỳ. Campaign không theo quy ước tên (tiền tố trước `- | : /` hoặc mã ngắn đầu tên) vào cụm **Chưa phân loại**.
- **Báo cáo 8h / báo cáo tay — đúng mẫu cũ, giá/mess sau VAT**: không còn tin tổng mở đầu; **mỗi tài khoản VND có chi tiêu một tin** theo mẫu cũ: `☀️ BÁO CÁO 8H SÁNG & ĐỒNG BỘ SHEET (Hôm qua)` (today/custom đổi nhãn kỳ), `💳 TK: <tên>`, chi phí QC + thuế, `💰 TỔNG CHI PHÍ` kèm mess và giá/mess **sau VAT**, bảng `📦 TỔNG HỢP THEO CỤM` (cụm 🔷, camp theo màu KPI sau VAT + mẫu tối thiểu), rồi **AI Bắt bệnh thực chiến** 3 phần riêng từng tài khoản (Điểm sáng hiệu quả / Bắt bệnh cụm-camp đắt hoặc 0 mess theo ngưỡng CTR/Hook/CR/CPM / Chốt lệnh hành động Tắt ngay–Tăng vốn–Sửa content). Mọi số tiền cụm/camp và giá/mess trong bảng + AI đều sau VAT; đầu vào AI vẫn là số Top 5 (tiền vượt KPI, so kỳ trước/TB7, mẫu tối thiểu; AI không tự tính lại, nhóm chưa đủ mẫu không kết luận tắt/tăng vốn). Sheet lỗi/chưa đối soát, số dư thấp, tài khoản 0 chi/ngoại tệ chỉ thêm vài dòng cảnh báo ngắn cuối tin tài khoản cuối. AI lỗi ở một tài khoản thì tin đó vẫn gửi bảng số kèm ghi chú AI chưa nhận xét được, tài khoản sau gửi tiếp. Chi phí AI tăng theo số tài khoản có chi tiêu. Retry 8h trong cùng phiên không gửi lại phần đã gửi, DONE chỉ đánh dấu sau khi gửi xong toàn bộ. Chạy tay workflow với `che_do=today|yesterday` gửi báo cáo tương ứng; `menu` mở danh sách tài khoản.

## Đồng bộ Sheet & phần Apps Script cần bổ sung

Mỗi sáng bot đồng bộ lại **3 ngày gần nhất**, gửi cả dòng 0 chi (`overwrite_zero: true`) để ghi đè số cũ bị Facebook cập nhật muộn, kèm `sync_id`/`request_id`, `period` (kèm timezone), `expected_totals` (tổng kỳ vọng) và `unclassified_campaigns`. Payload giữ trường cũ (`items` với `tab_name/ngay/spend/tax/total/mess/cmt`) nên Apps Script cũ vẫn nhận được.

Để đối soát thật, Apps Script cần: (1) ghi đè cả dòng 0 chi trong kỳ; (2) kiểm tra `request_id`/`sync_id` đã xử lý để chống ghi trùng (kể cả lệnh nạp tiền); (3) sau khi ghi, cộng lại tổng trong kỳ và trả `{"status":"success","reconciliation":{"matched":true}}` hoặc `{"matched":false,"diff":...}`. Nếu Apps Script chưa trả `reconciliation`, bot báo rõ "đã gửi, chưa có xác nhận đối soát từ Sheet", không tuyên bố khớp.

Backup trước đợt cải tiến báo cáo: branch `backup/truoc-cai-tien-bao-cao-2026-12-17` (commit `1690872`). Backup trước đợt đổi nhận xét AI về kiểu cũ từng tài khoản: branch `backup/truoc-doi-nhan-xet-cu-2026-12-17` (commit `3468bcf`). Backup trước đợt chỉnh format đúng mẫu cũ (giá/mess sau VAT): branch `backup/truoc-mau-bao-cao-cu-2026-12-17` (commit `8c31c07`).
