import os
import re
import json
import time
import calendar
import requests
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone, timedelta
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

# ==============================================================================
# 🛠️ KHU VỰC CẤU HÌNH HỆ THỐNG
# ==============================================================================
KPI_MESS = int(os.environ.get("KPI_GIA_MESS") or "60000")
THUE_VAT_FB = float(os.environ.get("THUE_VAT_FB") or "10.0")
GIO_BAO_CAO_SANG = 8
GIO_BAO_CAO_TOI = 20
THOI_GIAN_DUY_TRI_PHIEN = 54 * 60
THOI_GIAN_CACHE_GIAY = 90
# Chuẩn báo cáo (chốt 17/12/2026): ngày Việt Nam, KPI giá/mess xét trên chi SAU VAT.
MAU_TOI_THIEU_CHI_SAU_VAT = 200000   # đủ mẫu kết luận KPI nếu chi sau VAT >= mức này...
MAU_TOI_THIEU_MESS = 5               # ...hoặc mess >= mức này
NGUONG_CANH_BAO_SO_DU_NGAY = 3       # cảnh báo khi số dư còn chạy <= 3 ngày
SO_NGAY_DU_PHONG_NAP = 7             # tính tiền cần nạp để chạy thêm 7 ngày
DINH_NGHIA_MESS = "Mess = cuộc trò chuyện bắt đầu (messaging_conversation_started_7d)"

FB_TOKEN = (os.environ.get("FB_ACCESS_TOKEN") or "").strip()
GEMINI_KEY = (os.environ.get("GEMINI_API_KEY") or "").strip()
OPENAI_KEY = (os.environ.get("OPENAI_API_KEY") or "").strip()
TELE_TOKEN = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
if TELE_TOKEN.startswith("bot"):
    TELE_TOKEN = TELE_TOKEN[3:]

CHAT_ID = (os.environ.get("TELEGRAM_CHAT_ID") or "5657736528").strip()
SHEET_WEBHOOK_URL = (os.environ.get("SHEET_WEBHOOK_URL") or "").strip()

AI_UU_TIEN = "gemini"

HTTP = requests.Session()
ADAPTER = requests.adapters.HTTPAdapter(pool_connections=20, pool_maxsize=20, max_retries=2)
HTTP.mount("https://", ADAPTER)
HTTP.mount("http://", ADAPTER)

# --- Tiện ích độ tin cậy: log an toàn, retry/backoff, lỗi FB, pagination ---
class LoiFB(Exception):
    """Lỗi Facebook API (phân biệt với 'không có dữ liệu')."""
    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


def _che_secret(text):
    out = str(text)
    for secret in (FB_TOKEN, TELE_TOKEN, GEMINI_KEY, OPENAI_KEY, SHEET_WEBHOOK_URL):
        if secret and len(secret) > 8:
            out = out.replace(secret, "***")
    out = re.sub(r"(access_token|input_token|api_key|key)=[^&\s]+", r"\1=***", out)
    out = re.sub(r"bot\d+:[A-Za-z0-9_-]+", "bot***", out)
    return out


def log(message):
    try:
        ts = lay_gio_viet_nam().strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts} VN] {_che_secret(message)}", flush=True)


def _thoi_gian_cho_backoff(lan_loi, retry_after=None):
    """Backoff tăng dần 2/5/15/30s, tôn trọng Retry-After (trần 60s)."""
    try:
        if retry_after is not None and float(retry_after) > 0:
            return min(60.0, float(retry_after))
    except (TypeError, ValueError):
        pass
    return [2, 5, 15, 30][min(max(int(lan_loi), 0), 3)]


def _http_get_json(url, params=None, headers=None, timeout=20, so_lan_thu=3):
    """GET JSON có retry/backoff cho 429/5xx và lỗi mạng. Không log URL/token."""
    loi_cuoi = None
    for lan in range(so_lan_thu):
        try:
            r = HTTP.get(url, params=params, headers=headers, timeout=timeout)
            if r.status_code in (429, 500, 502, 503, 504) and lan < so_lan_thu - 1:
                cho = _thoi_gian_cho_backoff(lan, r.headers.get("Retry-After"))
                log(f"HTTP {r.status_code}, thử lại sau {cho:.0f}s (lần {lan + 2}/{so_lan_thu})")
                time.sleep(cho)
                continue
            try:
                return r.json()
            except ValueError:
                raise RuntimeError(f"Phản hồi không phải JSON (HTTP {r.status_code})")
        except requests.RequestException as e:
            loi_cuoi = e
            if lan < so_lan_thu - 1:
                cho = _thoi_gian_cho_backoff(lan)
                log(f"Lỗi mạng khi GET, thử lại sau {cho:.0f}s: {_che_secret(e)}")
                time.sleep(cho)
    raise RuntimeError(f"Lỗi kết nối sau {so_lan_thu} lần thử: {_che_secret(loi_cuoi)}")


def _fb_get_all(url, params=None, timeout=20, max_pages=50):
    """Đọc hết pagination của Graph API; lỗi FB -> LoiFB, không trả [] giả."""
    headers = {"Authorization": f"Bearer {FB_TOKEN}"}
    params = dict(params or {})
    params.pop("access_token", None)
    rows, next_url, page = [], url, 0
    while next_url:
        page += 1
        if page > max_pages:
            raise LoiFB(f"Dữ liệu vượt giới hạn an toàn pagination ({max_pages} trang), dừng để tránh báo cáo thiếu số.")
        resp = _http_get_json(next_url, params=params if page == 1 else None, headers=headers, timeout=timeout)
        if not isinstance(resp, dict):
            raise LoiFB("Facebook trả phản hồi không đúng định dạng.")
        if "error" in resp:
            err = resp.get("error") or {}
            raise LoiFB(f"Lỗi FB API (mã {err.get('code', '?')}): {err.get('message', 'Không rõ')}", code=err.get("code"))
        rows.extend(resp.get("data") or [])
        next_url = ((resp.get("paging") or {}).get("next") or "").strip() or None
        if next_url:
            # Bỏ access_token khỏi URL phân trang, dùng header Authorization.
            parts = urlsplit(next_url)
            query = [(k, v) for k, v in parse_qsl(parts.query) if k != "access_token"]
            next_url = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))
    return rows


def gui_canh_bao_telegram(van_ban):
    if not TELE_TOKEN or not CHAT_ID:
        return False
    try:
        r = HTTP.post(
            f"https://api.telegram.org/bot{TELE_TOKEN}/sendMessage",
            json={"chat_id": CHAT_ID, "text": van_ban[:3800]},
            timeout=10,
        ).json()
        return bool(r.get("ok"))
    except Exception as e:
        log(f"Không gửi được cảnh báo Telegram: {_che_secret(e)}")
        return False


def kiem_tra_han_fb_token():
    """Cảnh báo nếu FB token còn <7 ngày. Lỗi kiểm tra không làm chết bot."""
    if not FB_TOKEN:
        return
    try:
        resp = _http_get_json(
            "https://graph.facebook.com/v21.0/debug_token",
            params={"input_token": FB_TOKEN},
            headers={"Authorization": f"Bearer {FB_TOKEN}"},
            timeout=10, so_lan_thu=1,
        )
        data = (resp or {}).get("data") or {}
        expires_at = data.get("expires_at")
        if not expires_at:
            log("Kiểm tra hạn FB token: không lấy được expires_at (có thể là token không hết hạn).")
            return
        con_lai = expires_at - time.time()
        log(f"Kiểm tra hạn FB token: còn khoảng {con_lai / 86400:.1f} ngày.")
        if con_lai < 7 * 86400:
            gui_canh_bao_telegram(
                f"⚠️ FB_ACCESS_TOKEN sắp hết hạn: còn khoảng {max(con_lai, 0) / 86400:.1f} ngày. "
                "Hãy thay token mới trong GitHub Secrets trước khi bot ngừng báo cáo."
            )
    except Exception as e:
        log(f"Không kiểm tra được hạn FB token (bỏ qua): {_che_secret(e)}")


BO_NHO_BM = {}
BO_NHO_TK = {}
BO_NHO_AUDIT = {}
CACHE_INSIGHTS = {}
DANH_SACH_MODEL_GEMINI = None
TRANG_THAI_LICH = {}
KY_TUY_CHINH = None
DA_BAO_CAO_TRONG_PHIEN = set()
# Phần báo cáo 8h đã gửi trong phiên (tin tổng / từng tài khoản) để retry không gửi trùng.
PHAN_BAO_CAO_DA_GUI = set()

DASHBOARD_MSG_ID = {}
ANCHOR_KEYBOARD_ID = {}
TIN_NHAN_PHU_CAN_XOA = {}

NHAN_THOI_GIAN = {
    "today": "Hôm nay (Realtime)",
    "yesterday": "Hôm qua",
    "last_3d": "3 ngày qua",
    "last_7d": "7 ngày qua",
    "this_month": "Tháng này",
    "last_month": "Tháng trước",
    "last_30d": "30 ngày qua",
}

BAN_PHIM_CO_DINH = {
    "keyboard": [
        [{"text": "💳 Danh Sách Tài Khoản"}, {"text": "📊 Báo Cáo Tổng (4 TK)"}],
        [{"text": "💰 Rà Soát Ngân Sách"}, {"text": "🏦 Công Nợ & Cài Đặt"}],
    ],
    "resize_keyboard": True,
    "is_persistent": True,
}


# ==============================================================================
# 0. CÀI ĐẶT MENU LỆNH TELEGRAM & TIỆN ÍCH ĐỊNH DẠNG
# ==============================================================================
def cai_dat_menu_lenh_telegram():
    url = f"https://api.telegram.org/bot{TELE_TOKEN}/setMyCommands"
    commands = [
        {"command": "menu", "description": "💳 Mở Danh sách Tài khoản & Bật bàn phím"},
        {"command": "sodu", "description": "💰 Kiểm tra Số dư Ngân sách từng Cụm trên Sheet"},
        {"command": "rasoat", "description": "💰 Mở Rà soát Ngân sách"},
        {"command": "baocao", "description": "📊 Mở Báo cáo Tổng (4 TK)"},
        {"command": "sheet", "description": "📥 Điền Cả Tháng (1 -> Nay) vào Google Sheet"},
        {"command": "congno", "description": "🏦 Kiểm tra Công nợ & Cài đặt AI"},
        {"command": "lich", "description": "📅 Mở Bảng Lịch chọn ngày"},
    ]
    try:
        HTTP.post(url, json={"commands": commands}, timeout=5)
    except Exception:
        pass


def lay_gio_viet_nam():
    return datetime.now(timezone(timedelta(hours=7)))


def rut_gon_ten_tk(ten):
    s = ten.replace("Nội Thất", "NT").replace("Nội thất", "NT")
    s = s.replace("Sản Phẩm", "SP").replace("Sản phẩm", "SP")
    s = re.sub(r"\s*-\s*", "-", s)
    return s[:18]


def dinh_dang_tien_gon(so_tien):
    if so_tien >= 1000000:
        return f"{so_tien/1000000:.2f}M".replace(".00M", "M")
    elif so_tien >= 1000:
        return f"{int(so_tien/1000)}k"
    return f"{so_tien}đ"


def lay_nhan_ky_du_lieu(tg):
    if tg == "custom" and KY_TUY_CHINH:
        return KY_TUY_CHINH[2]
    return NHAN_THOI_GIAN.get(tg, tg)

def chi_sau_vat(spend):
    """Chi phí thực trả = chi QC + VAT. KPI giá/mess xét trên số này."""
    return float(spend or 0) * (1 + THUE_VAT_FB / 100.0)


def gia_mess(spend, mess, sau_vat=True):
    if not mess:
        return 0
    return (chi_sau_vat(spend) if sau_vat else float(spend or 0)) / mess


def du_mau_ket_luan(spend, mess):
    return chi_sau_vat(spend) >= MAU_TOI_THIEU_CHI_SAU_VAT or (mess or 0) >= MAU_TOI_THIEU_MESS


def tien_vuot_kpi(spend, mess):
    """Tiền chi vượt KPI (sau VAT). 0 mess + đủ mẫu = toàn bộ chi là vượt."""
    return max(0.0, chi_sau_vat(spend) - KPI_MESS * (mess or 0))


def icon_kpi(spend, mess):
    if not du_mau_ket_luan(spend, mess):
        return "⚪"  # chưa đủ mẫu, không kết luận
    if mess and gia_mess(spend, mess) <= KPI_MESS:
        return "🟢"
    return "🔴" if not mess else "🟡"


def tien_vnd(x):
    return f"{float(x or 0):,.0f}đ"


def bien_dong_pct(moi, cu):
    if not cu:
        return None
    return (float(moi) - float(cu)) / float(cu) * 100.0


def dinh_dang_bien_dong(moi, cu):
    pct = bien_dong_pct(moi, cu)
    if pct is None:
        return "— (kỳ trước 0)"
    return f"{pct:+.1f}%"


def nhan_ky_ngay(since_ymd, until_ymd):
    def _f(d):
        try:
            return datetime.strptime(d, "%Y-%m-%d").strftime("%d/%m/%Y")
        except Exception:
            return d
    if since_ymd == until_ymd:
        return f"{_f(since_ymd)} (giờ VN)"
    return f"{_f(since_ymd)} ➔ {_f(until_ymd)} (giờ VN)"


def khoang_ky_truoc(since_ymd, until_ymd):
    """Kỳ liền trước cùng độ dài + khoảng 7 ngày liền trước kỳ (cho TB7/ngày)."""
    d1 = datetime.strptime(since_ymd, "%Y-%m-%d").date()
    d2 = datetime.strptime(until_ymd, "%Y-%m-%d").date()
    so_ngay = (d2 - d1).days + 1
    truoc_until = d1 - timedelta(days=1)
    truoc_since = truoc_until - timedelta(days=so_ngay - 1)
    tb7_until = d1 - timedelta(days=1)
    tb7_since = tb7_until - timedelta(days=6)
    return ((truoc_since.isoformat(), truoc_until.isoformat()),
            (tb7_since.isoformat(), tb7_until.isoformat()), so_ngay)


def tinh_so_ngay_con_lai(con_lai, chi_tb_ngay):
    """Trả (số ngày còn chạy được | None, ngày dự kiến hết | None, tiền cần nạp cho 7 ngày)."""
    con_lai = float(con_lai or 0)
    chi_tb_ngay = float(chi_tb_ngay or 0)
    if chi_tb_ngay <= 0:
        return None, None, 0
    so_ngay = con_lai / chi_tb_ngay
    ngay_het = (lay_gio_viet_nam().date() + timedelta(days=max(int(so_ngay), 0))).strftime("%d/%m/%Y")
    can_nap = max(0.0, chi_tb_ngay * SO_NGAY_DU_PHONG_NAP - con_lai)
    return so_ngay, ngay_het, can_nap


def dong_so_du_runway(con_lai, chi_tb_ngay):
    so_ngay, ngay_het, can_nap = tinh_so_ngay_con_lai(con_lai, chi_tb_ngay)
    if so_ngay is None:
        return ""
    canh = " ⚠️ SẮP HẾT TIỀN" if so_ngay <= NGUONG_CANH_BAO_SO_DU_NGAY else ""
    txt = f"còn chạy ~{so_ngay:.1f} ngày (hết khoảng {ngay_het}){canh}"
    if can_nap > 0:
        txt += f" | nạp thêm ~{tien_vnd(can_nap)} để chạy {SO_NGAY_DU_PHONG_NAP} ngày"
    return txt



def tach_ten_cum(ten_camp):
    """Cụm = tiền tố trước dấu phân cách, hoặc mã ngắn (<=3 ký tự) đầu tên.
    Tên không theo quy ước -> 'Chưa phân loại', không đoán bừa."""
    s = (ten_camp or "").strip()
    s = re.sub(r"^\d+[\.\)\-\s]+", "", s).strip()
    parts = re.split(r"[\-\|\:\/–—]", s)
    if len(parts) > 1 and 1 <= len(parts[0].strip()) <= 15:
        return parts[0].strip().upper()
    words = s.split()
    if len(words) > 1 and re.fullmatch(r"[A-Za-z0-9]{1,3}", words[0]):
        return words[0].upper()
    return "Chưa phân loại"


def gom_cum_chien_dich(ds_camps_list):
    cum_dict = {}
    for c_info in ds_camps_list:
        ten_cum = tach_ten_cum(c_info["ten"])
        if ten_cum not in cum_dict:
            cum_dict[ten_cum] = {
                "ten_cum": ten_cum, "so_camp": 0, "chi_tieu": 0.0,
                "tin_nhan": 0, "binh_luan": 0, "clicks": 0, "impressions": 0,
                "reach": 0,  # không cộng reach nhiều ad/camp (trùng người)
                "video_3s": 0, "thruplay": 0, "ds_camps": [],
            }
        g = cum_dict[ten_cum]
        g["so_camp"] += 1
        g["chi_tieu"] += c_info["chi_tieu"]
        g["tin_nhan"] += c_info["tin_nhan"]
        g["binh_luan"] += c_info["binh_luan"]
        g["clicks"] += c_info["clicks"]
        g["impressions"] += c_info["impressions"]
        g["video_3s"] += c_info.get("video_3s", 0)
        g["thruplay"] += c_info.get("thruplay", 0)
        g["ds_camps"].append(c_info)
    ds_cum_sorted = sorted(cum_dict.values(), key=lambda x: x["chi_tieu"], reverse=True)
    for idx, item in enumerate(ds_cum_sorted):
        item["cum_idx"] = str(idx)
    return ds_cum_sorted


def xoa_sach_cache():
    BO_NHO_BM.clear()
    BO_NHO_TK.clear()
    BO_NHO_AUDIT.clear()
    CACHE_INSIGHTS.clear()


# ==============================================================================
# 1. CƠ CHẾ GIAO DIỆN ĐƠN TRANG & GIỮ BÀN PHÍM CỐ ĐỊNH 100%
# ==============================================================================
def xoa_tin_nhan_an_toan(chat_id, message_id):
    if not message_id:
        return
    try:
        HTTP.post(
            f"https://api.telegram.org/bot{TELE_TOKEN}/deleteMessage",
            json={"chat_id": chat_id, "message_id": message_id},
            timeout=3,
        )
    except Exception:
        pass


def don_dep_tin_nhan_phu(chat_id):
    key = str(chat_id)
    ds_phu = TIN_NHAN_PHU_CAN_XOA.get(key, [])
    if ds_phu:
        for mid in ds_phu:
            xoa_tin_nhan_an_toan(chat_id, mid)
        TIN_NHAN_PHU_CAN_XOA[key] = []


def gui_ban_phim_co_dinh(chat_id, loi_nhan="⌨️ Thanh điều hướng 4 luồng đang bật sẵn bên dưới 👇"):
    key_cid = str(chat_id)
    old_anchor = ANCHOR_KEYBOARD_ID.get(key_cid)
    if old_anchor:
        xoa_tin_nhan_an_toan(chat_id, old_anchor)
    try:
        r = HTTP.post(
            f"https://api.telegram.org/bot{TELE_TOKEN}/sendMessage",
            json={
                "chat_id": chat_id,
                "text": loi_nhan,
                "reply_markup": BAN_PHIM_CO_DINH,
            },
            timeout=5,
        ).json()
        if r.get("ok"):
            ANCHOR_KEYBOARD_ID[key_cid] = r["result"]["message_id"]
    except Exception:
        pass


def gui_hoac_sua_menu(chat_id, van_ban, nut_bam=None, msg_id=None, giu_co_dinh=False):
    key_cid = str(chat_id)

    if giu_co_dinh:
        url = f"https://api.telegram.org/bot{TELE_TOKEN}/sendMessage"
        cac_dong = van_ban.split("\n")
        doan, cac_phan = "", []
        for dong in cac_dong:
            if len(doan) + len(dong) + 1 > 3800:
                cac_phan.append(doan)
                doan = dong + "\n"
            else:
                doan += dong + "\n"
        if doan.strip():
            cac_phan.append(doan)

        for idx, p in enumerate(cac_phan):
            payload = {"chat_id": chat_id, "text": p}
            if idx == len(cac_phan) - 1:
                payload["reply_markup"] = {"inline_keyboard": nut_bam} if nut_bam else BAN_PHIM_CO_DINH
            r_gui = HTTP.post(url, json=payload, timeout=10).json()
            if not r_gui.get("ok"):
                raise RuntimeError(f"Telegram từ chối gửi tin: {r_gui.get('description', 'Không rõ')}")
        return

    don_dep_tin_nhan_phu(chat_id)
    target_mid = msg_id or DASHBOARD_MSG_ID.get(key_cid)

    cac_dong = van_ban.split("\n")
    doan, cac_phan = "", []
    for dong in cac_dong:
        if len(doan) + len(dong) + 1 > 3800:
            cac_phan.append(doan)
            doan = dong + "\n"
        else:
            doan += dong + "\n"
    if doan.strip():
        cac_phan.append(doan)
    if not cac_phan:
        cac_phan = [van_ban]

    if len(cac_phan) == 1:
        if target_mid:
            payload = {"chat_id": chat_id, "message_id": target_mid, "text": cac_phan[0]}
            if nut_bam:
                payload["reply_markup"] = {"inline_keyboard": nut_bam}
            try:
                r = HTTP.post(
                    f"https://api.telegram.org/bot{TELE_TOKEN}/editMessageText",
                    json=payload,
                    timeout=8,
                ).json()
                if r.get("ok") or "message is not modified" in str(r.get("description", "")):
                    DASHBOARD_MSG_ID[key_cid] = target_mid
                    return
            except Exception:
                pass
            xoa_tin_nhan_an_toan(chat_id, target_mid)
            DASHBOARD_MSG_ID.pop(key_cid, None)
            gui_ban_phim_co_dinh(chat_id)
        elif key_cid not in ANCHOR_KEYBOARD_ID:
            gui_ban_phim_co_dinh(chat_id)

        payload = {"chat_id": chat_id, "text": cac_phan[0]}
        payload["reply_markup"] = {"inline_keyboard": nut_bam} if nut_bam else BAN_PHIM_CO_DINH
        try:
            r_new = HTTP.post(
                f"https://api.telegram.org/bot{TELE_TOKEN}/sendMessage",
                json=payload,
                timeout=8,
            ).json()
            if r_new.get("ok"):
                DASHBOARD_MSG_ID[key_cid] = r_new["result"]["message_id"]
        except Exception:
            pass
        return

    for idx, p in enumerate(cac_phan):
        la_phan_cuoi = (idx == len(cac_phan) - 1)
        if idx == 0 and target_mid:
            payload = {"chat_id": chat_id, "message_id": target_mid, "text": p}
            if la_phan_cuoi and nut_bam:
                payload["reply_markup"] = {"inline_keyboard": nut_bam}
            try:
                r = HTTP.post(
                    f"https://api.telegram.org/bot{TELE_TOKEN}/editMessageText",
                    json=payload,
                    timeout=8,
                ).json()
                if r.get("ok") or "message is not modified" in str(r.get("description", "")):
                    DASHBOARD_MSG_ID[key_cid] = target_mid
                    continue
            except Exception:
                pass
            xoa_tin_nhan_an_toan(chat_id, target_mid)
            DASHBOARD_MSG_ID.pop(key_cid, None)
            target_mid = None
            gui_ban_phim_co_dinh(chat_id)

        payload = {"chat_id": chat_id, "text": p}
        if la_phan_cuoi and nut_bam:
            payload["reply_markup"] = {"inline_keyboard": nut_bam}
        try:
            r_part = HTTP.post(
                f"https://api.telegram.org/bot{TELE_TOKEN}/sendMessage",
                json=payload,
                timeout=8,
            ).json()
            if r_part.get("ok"):
                new_mid = r_part["result"]["message_id"]
                if idx == 0 and not target_mid:
                    DASHBOARD_MSG_ID[key_cid] = new_mid
                else:
                    TIN_NHAN_PHU_CAN_XOA.setdefault(key_cid, []).append(new_mid)
        except Exception:
            pass


# ==============================================================================
# 2. ĐỒNG BỘ SHEET, LỆNH NẠP TIỀN & KIỂM TRA SỐ DƯ TỪNG CỤM (T & H)
# ==============================================================================
def phan_tich_lenh_kiem_tra_so_du(text_raw):
    """
    Nhận diện lệnh kiểm tra tiền từng Cụm:
    - /sodu, sodu, so du, kt tien, tiền cụm -> Xem tất cả các Cụm tháng hiện tại
    - sodu H, sodu T                       -> Xem chi tiết Cụm H / Cụm T
    - sodu 9/2026                          -> Xem số dư các Cụm tháng 9/2026
    """
    s = text_raw.strip()
    m = re.match(
        r"^(?:/sodu|/tiencum|sodu|so du|số dư|tiền cụm|tien cum|kt tien|kiểm tra tiền)(?:\s+(.+))?$",
        s,
        flags=re.IGNORECASE,
    )
    if not m:
        return None

    now_vn = lay_gio_viet_nam()
    month, year = now_vn.month, now_vn.year
    cluster = ""

    arg_str = (m.group(1) or "").strip()
    if arg_str:
        for tk in arg_str.split():
            m_my = re.match(r"^t?(\d{1,2})[\/\-](\d{2,4})$", tk, flags=re.IGNORECASE)
            if m_my:
                month = int(m_my.group(1))
                year = int(m_my.group(2))
                if year < 100:
                    year += 2000
            else:
                cluster = tk.upper()

    return {"action": "check_balance", "month": month, "year": year, "cluster": cluster}


def lay_du_lieu_so_du_sheet(month=None, year=None, cluster=""):
    """Đọc số dư cụm từ Sheet. Trả dict response hoặc None nếu lỗi/chưa cấu hình."""
    if not SHEET_WEBHOOK_URL:
        return None
    now_vn = lay_gio_viet_nam()
    if not month or not year:
        month, year = now_vn.month, now_vn.year
    try:
        r = HTTP.post(SHEET_WEBHOOK_URL,
                      json={"action": "check_balance", "month": month, "year": year, "cluster": cluster},
                      timeout=30, allow_redirects=True).json()
        return r if r.get("status") == "success" else None
    except Exception as e:
        log(f"Không đọc được số dư Sheet: {_che_secret(e)}")
        return None


def xem_so_du_cac_cum_tren_sheet(month=None, year=None, cluster=""):
    if not SHEET_WEBHOOK_URL:
        return "⚠️ Chưa có SHEET_WEBHOOK_URL trong GitHub Secrets.", []

    now_vn = lay_gio_viet_nam()
    if not month or not year:
        month, year = now_vn.month, now_vn.year

    payload = {"action": "check_balance", "month": month, "year": year, "cluster": cluster}
    try:
        r = HTTP.post(SHEET_WEBHOOK_URL, json=payload, timeout=30, allow_redirects=True).json()
        if r.get("status") != "success":
            return f"⚠️ Lỗi từ Google Sheet: {r.get('message', 'Không rõ')}", []

        ds_cum = r.get("clusters", [])
        tk_tong = r.get("total_tab")

        tieu_de = (
            f"💰 CHI TIẾT NGÂN SÁCH CỤM [{cluster.upper()}] (THÁNG {month:02d}/{year})"
            if cluster
            else f"📊 THỐNG KÊ NGÂN SÁCH TỪNG CỤM (THÁNG {month:02d}/{year})"
        )
        lines = [tieu_de, "━━━━━━━━━━━━━━━━━━━━"]

        nut_cum = []
        hang_nut = []

        if not ds_cum:
            lines.append("ℹ️ Chưa tìm thấy dữ liệu Cụm nào trong tháng này.")
        else:
            ds_cum.sort(key=lambda x: x.get("tongChi", 0), reverse=True)
            for idx, c in enumerate(ds_cum, 1):
                ten_c = c.get("name", "Khác")
                nap = int(c.get("tongNap", 0))
                chay = int(c.get("nganSachChay", 0))
                thue = int(c.get("thue", 0))
                chi = int(c.get("tongChi", 0))
                con_lai = int(c.get("conLai", 0))
                mess = int(c.get("tongMess", 0))
                ls_nap = c.get("lichSuNap", [])

                # Chi TB/ngày ước từ tổng chi tháng tới nay (tháng hiện tại) hoặc cả tháng.
                if month == now_vn.month and year == now_vn.year:
                    so_ngay_da_qua = max(now_vn.day, 1)
                else:
                    so_ngay_da_qua = calendar.monthrange(year, month)[1]
                chi_tb_ngay = chi / so_ngay_da_qua if chi > 0 else 0
                runway = dong_so_du_runway(con_lai, chi_tb_ngay)
                so_ngay_con, _, _ = tinh_so_ngay_con_lai(con_lai, chi_tb_ngay)
                if con_lai < 0:
                    icon_st = "🔴"
                    canh_bao = " (ÂM NGÂN SÁCH!)"
                elif (so_ngay_con is not None and so_ngay_con <= NGUONG_CANH_BAO_SO_DU_NGAY) or (con_lai <= 500000 and chi > 0):
                    icon_st = "🟡"
                    canh_bao = " (Sắp hết tiền!)"
                else:
                    icon_st = "🟢"
                    canh_bao = ""

                lines.append(
                    f"{idx}. {icon_st} CỤM [{ten_c}] ({mess} mess):\n"
                    f"   • Tổng nạp: {nap:,} ₫\n"
                    f"   • Đã chạy: {chay:,} ₫ + Thuế: {thue:,} ₫ ➔ Tổng chi: {chi:,} ₫\n"
                    f"   • 💰 Còn lại: {con_lai:,} ₫{canh_bao}"
                    + (f"\n   • ⏳ {runway}" if runway else "")
                )
                if cluster and ls_nap:
                    lines.append(f"   • 📅 Lịch sử nạp: {', '.join(ls_nap)}")
                elif ls_nap and len(ls_nap) <= 4:
                    lines.append(f"   • 📅 Đã nạp: {', '.join(ls_nap)}")

                if not cluster:
                    hang_nut.append({"text": f"🔍 Soi Cụm {ten_c}", "callback_data": f"SODU_CUM|{ten_c}|{month}|{year}"})
                    if len(hang_nut) == 2:
                        nut_cum.append(hang_nut)
                        hang_nut = []

        if hang_nut:
            nut_cum.append(hang_nut)

        if tk_tong and not cluster:
            t_nap = int(tk_tong.get("tongNap", 0))
            t_chay = int(tk_tong.get("nganSachChay", 0))
            t_thue = int(tk_tong.get("thue", 0))
            t_chi = int(tk_tong.get("tongChi", 0))
            t_con = int(tk_tong.get("conLai", 0))
            lines.append("━━━━━━━━━━━━━━━━━━━━")
            lines.append(
                f"🏦 TỔNG TOÀN BM (TAB TỔNG):\n"
                f"• Tổng nạp các Cụm: {t_nap:,} ₫\n"
                f"• Ngân sách chạy: {t_chay:,} ₫ + Thuế 10%: {t_thue:,} ₫\n"
                f"• Tổng chi phí: {t_chi:,} ₫\n"
                f"💰 TỔNG CÒN LẠI: {t_con:,} ₫"
            )

        lines.append("━━━━━━━━━━━━━━━━━━━━")
        lines.append("💡 Gõ `nap H 2tr` hoặc `nap T 3tr` để nạp thêm tiền.")

        if cluster:
            nut_cum.append([{"text": "📊 Xem Tất Cả Các Cụm", "callback_data": f"CHECK_BALANCE|{month}|{year}"}])
        else:
            nut_cum.append([{"text": "🔄 Làm mới Số dư Sheet", "callback_data": f"CHECK_BALANCE|{month}|{year}"}])

        nut_cum.append([
            {"text": "💰 Về Rà Soát Ngân Sách", "callback_data": "MENU_AUDIT"},
            {"text": "💳 Về DS Tài Khoản", "callback_data": "MENU_ACCOUNTS"},
        ])
        return "\n".join(lines), nut_cum
    except Exception as e:
        return f"⚠️ Lỗi kết nối Google Sheet: {e}", [[{"text": "⬅️ Quay lại", "callback_data": "MENU_AUDIT"}]]


def phan_tich_lenh_nap_tien(text_raw):
    s = text_raw.strip()
    m_cmd = re.match(r"^(?:/nap|/naptien|nap|nạp|nạp tiền|nap tien)\s+(.+)$", s, flags=re.IGNORECASE)
    if not m_cmd:
        return None

    phan_con_lai = m_cmd.group(1).strip()
    tokens = phan_con_lai.split()
    if not tokens:
        return {"error": "⚠️ Cú pháp: `nap [Tên Cụm] [Số tiền]`\nVí dụ: `nap H 2tr` hoặc `nap T 28/10 3tr`"}

    now_vn = lay_gio_viet_nam()
    ngay_ymd = now_vn.strftime("%Y-%m-%d")
    cluster = None
    amount = None
    mode = "add"

    for tk in tokens:
        m_date = re.match(r"^(\d{1,2})[\/\-](\d{1,2})(?:[\/\-](\d{2,4}))?$", tk)
        if m_date and amount is None:
            d1, m1, y1 = m_date.groups()
            y1 = int(y1) if y1 else now_vn.year
            if y1 < 100:
                y1 += 2000
            try:
                dt = datetime(y1, int(m1), int(d1))
                ngay_ymd = dt.strftime("%Y-%m-%d")
                continue
            except ValueError:
                pass

        tk_clean = tk.lower().replace(",", ".")
        m_amt = re.match(r"^([\=\+\-]?)(\d+(?:\.\d+)?)(tr|trieu|triệu|m|củ|cu|k|nghin|nghìn|đ|d)?$", tk_clean)
        if m_amt and (m_amt.group(3) or len(m_amt.group(2).replace(".", "")) >= 4 or tk_clean.startswith("=")):
            prefix, num_str, unit = m_amt.groups()
            if prefix == "=":
                mode = "set"
            sign = -1 if prefix == "-" else 1
            if unit in ["tr", "trieu", "triệu", "m", "củ", "cu"]:
                val = int(float(num_str) * 1000000)
            elif unit in ["k", "nghin", "nghìn"]:
                val = int(float(num_str) * 1000)
            else:
                val = int(float(num_str.replace(".", "")))
            amount = sign * val
            continue

        if cluster is None:
            cluster = tk.upper()

    if not cluster or cluster.lower() in ["tổng", "tong"]:
        return {
            "error": (
                "⚠️ Bạn vui lòng ghi rõ **Tên Cụm** cần nạp nhé (Tab Tổng sẽ tự động cộng từ các Cụm)!\n\n"
                "👉 Ví dụ đúng:\n"
                "• `nap H 2tr` (Nạp 2 triệu vào Cụm H hôm nay)\n"
                "• `nap T 28/10 3tr` (Nạp 3 triệu vào Cụm T ngày 28/10)\n"
                "• `nap H =2tr` (Sửa lại số tiền nạp Cụm H hôm nay thành 2 triệu)"
            )
        }

    if amount is None:
        return {"error": f"⚠️ Chưa rõ số tiền cần nạp cho Cụm [{cluster}].\nVí dụ: `nap {cluster} 2tr`"}

    return {
        "action": "deposit",
        "cluster": cluster,
        "ngay": ngay_ymd,
        "amount": amount,
        "mode": mode,
    }


def day_lenh_nap_tien_len_sheet(lenh_nap):
    if not SHEET_WEBHOOK_URL:
        return False, "⚠️ Chưa có SHEET_WEBHOOK_URL trong GitHub Secrets."
    payload = dict(lenh_nap)
    payload.setdefault("request_id", f"nap-{payload.get('cluster')}-{payload.get('ngay')}-{payload.get('amount')}-{payload.get('mode')}")
    try:
        r = HTTP.post(SHEET_WEBHOOK_URL, json=payload, timeout=30, allow_redirects=True).json()
        if r.get("status") in ("duplicate", "already_processed"):
            return True, "ℹ️ Lệnh nạp này đã được ghi nhận trước đó (trùng request_id), không nạp lại."
        if r.get("status") == "success":
            che_do_txt = "Ghi đè thành" if r.get("mode") == "set" else "Cộng thêm"
            dau = "+" if r.get("amount", 0) >= 0 and r.get("mode") != "set" else ""
            msg = (
                f"✅ ĐÃ GHI NHẬN NẠP TIỀN VÀO SHEET!\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"📦 Cụm nạp: [{r.get('cluster')}] • Ngày: {r.get('ngay_str')}\n"
                f"💵 Thao tác ({che_do_txt}): {dau}{int(r.get('amount', 0)):,} ₫\n"
                f"📝 Ô Nạp tiền ngày {r.get('ngay_str')} ({r.get('cluster')}): {int(r.get('so_moi', 0)):,} ₫\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"📊 THỐNG KÊ RIÊNG CỤM [{r.get('cluster')}]:\n"
                f"• Tổng nạp tháng: {int(r.get('cum_tong_nap', 0)):,} ₫\n"
                f"• Ngân sách còn lại: {int(r.get('cum_con_lai', 0)):,} ₫\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"🏦 TAB TỔNG (TỰ CỘNG TỪ CÁC CỤM):\n"
                f"• Tổng nạp toàn BM: {int(r.get('tong_all_nap', 0)):,} ₫\n"
                f"💰 Tổng ngân sách còn lại: {int(r.get('tong_all_con_lai', 0)):,} ₫"
            )
            return True, msg
        return False, f"⚠️ {r.get('message', 'Lỗi không xác định từ Google Sheet')}"
    except Exception as e:
        log(f"Lỗi nạp tiền lên Sheet (request_id={payload.get('request_id')}): {_che_secret(e)}")
        return False, "⚠️ Lỗi kết nối Google Sheet khi nạp tiền. Kiểm tra Sheet trước khi gõ lại để tránh nạp trùng."


def xac_dinh_khoang_ngay_tu_preset(che_do):
    now_vn = lay_gio_viet_nam()
    hom_nay = now_vn.strftime("%Y-%m-%d")
    hom_qua = (now_vn - timedelta(days=1)).strftime("%Y-%m-%d")

    if che_do == "today":
        return hom_nay, hom_nay
    if che_do == "yesterday":
        return hom_qua, hom_qua
    if che_do == "last_3d":
        return (now_vn - timedelta(days=3)).strftime("%Y-%m-%d"), hom_qua
    if che_do == "last_7d":
        return (now_vn - timedelta(days=7)).strftime("%Y-%m-%d"), hom_qua
    if che_do == "this_month":
        return now_vn.replace(day=1).strftime("%Y-%m-%d"), hom_nay
    if che_do == "last_month":
        dau_thang_nay = now_vn.replace(day=1)
        cuoi_thang_truoc = dau_thang_nay - timedelta(days=1)
        dau_thang_truoc = cuoi_thang_truoc.replace(day=1)
        return dau_thang_truoc.strftime("%Y-%m-%d"), cuoi_thang_truoc.strftime("%Y-%m-%d")
    if che_do == "last_30d":
        return (now_vn - timedelta(days=30)).strftime("%Y-%m-%d"), hom_qua
    if che_do == "custom" and KY_TUY_CHINH:
        return KY_TUY_CHINH[0], KY_TUY_CHINH[1]
    return hom_qua, hom_qua


def _quet_ngay_mot_tk(tk_id, since_ymd, until_ymd):
    url_ins = f"https://graph.facebook.com/v21.0/{tk_id}/insights"
    params = {
        "level": "campaign",
        "time_increment": 1,
        "time_range": json.dumps({"since": since_ymd, "until": until_ymd}),
        "fields": "campaign_name,spend,actions,date_start",
        "limit": 1000,
    }
    return _fb_get_all(url_ins, params=params, timeout=20)



def dong_bo_khoang_ngay_len_sheet(since_ymd, until_ymd):
    """Đồng bộ Sheet theo ngày VN. Gửi cả dòng 0 chi để ghi đè số cũ trong kỳ,
    kèm tổng kỳ vọng + sync_id để Apps Script đối soát. Chỉ tài khoản VND vào tổng VND."""
    global BO_NHO_BM
    if not SHEET_WEBHOOK_URL:
        return False, "⚠️ Chưa có SHEET_WEBHOOK_URL trong GitHub Secrets."
    if not BO_NHO_BM:
        BO_NHO_BM = quet_danh_sach_tai_khoan()

    tk_vnd = [t for t in BO_NHO_BM.values() if t.get("currency", "VND") == "VND"]
    tk_ngoai_te = [t for t in BO_NHO_BM.values() if t.get("currency", "VND") != "VND"]

    # Danh sách ngày trong kỳ (để gửi cả ngày 0 chi)
    d1 = datetime.strptime(since_ymd, "%Y-%m-%d").date()
    d2 = datetime.strptime(until_ymd, "%Y-%m-%d").date()
    ds_ngay = [(d1 + timedelta(days=i)).isoformat() for i in range((d2 - d1).days + 1)]

    tong_theo_ngay = {ngay: {"spend": 0.0, "mess": 0, "cmt": 0} for ngay in ds_ngay}
    cum_theo_ngay = {}
    ds_cum_da_thay = set()

    with ThreadPoolExecutor(max_workers=6) as executor:
        futures = {executor.submit(_quet_ngay_mot_tk, t["id"], since_ymd, until_ymd): t for t in tk_vnd}
        loi_tk, ket_qua_quet = [], []
        for fut in as_completed(futures):
            try:
                ket_qua_quet.append(fut.result())
            except Exception as e:
                loi_tk.append(f"{futures[fut].get('ten', futures[fut].get('id'))}: {_che_secret(e)}")
        if loi_tk:
            log("Không đồng bộ Sheet vì lỗi FB: " + " | ".join(loi_tk))
            return False, "⚠️ Không đồng bộ Sheet vì lỗi Facebook API ở tài khoản:\n• " + "\n• ".join(loi_tk) + "\nSố liệu chưa được ghi để tránh Sheet sai (0đ giả)."
        for rows in ket_qua_quet:
            for row in rows:
                spend = float(row.get("spend", 0) or 0)
                ngay = row.get("date_start")
                if ngay not in tong_theo_ngay:
                    continue
                ten_cum = tach_ten_cum(row.get("campaign_name", ""))
                ds_cum_da_thay.add(ten_cum)
                mess, cmt, _, _, _ = trich_xuat_ket_qua(row.get("actions", []))
                tong_theo_ngay[ngay]["spend"] += spend
                tong_theo_ngay[ngay]["mess"] += mess
                tong_theo_ngay[ngay]["cmt"] += cmt
                key = (ten_cum, ngay)
                cum_theo_ngay.setdefault(key, {"spend": 0.0, "mess": 0, "cmt": 0})
                cum_theo_ngay[key]["spend"] += spend
                cum_theo_ngay[key]["mess"] += mess
                cum_theo_ngay[key]["cmt"] += cmt

    def _item(tab, ngay, val):
        thue = val["spend"] * THUE_VAT_FB / 100.0
        return {"tab_name": tab, "ngay": ngay,
                "spend": round(val["spend"]), "tax": round(thue),
                "total": round(val["spend"] + thue),
                "mess": val["mess"], "cmt": val["cmt"]}

    ds_items = [_item("Tổng", ngay, tong_theo_ngay[ngay]) for ngay in ds_ngay]
    for ten_cum in sorted(ds_cum_da_thay):
        for ngay in ds_ngay:
            ds_items.append(_item(ten_cum, ngay, cum_theo_ngay.get((ten_cum, ngay), {"spend": 0.0, "mess": 0, "cmt": 0})))

    tong_ky_vong = {
        "spend": round(sum(v["spend"] for v in tong_theo_ngay.values())),
        "mess": sum(v["mess"] for v in tong_theo_ngay.values()),
        "cmt": sum(v["cmt"] for v in tong_theo_ngay.values()),
    }
    tong_ky_vong["tax"] = round(tong_ky_vong["spend"] * THUE_VAT_FB / 100.0)
    tong_ky_vong["total"] = tong_ky_vong["spend"] + tong_ky_vong["tax"]
    sync_id = f"sync-{since_ymd}-{until_ymd}-{int(time.time())}"
    payload = {
        "items": ds_items,
        "action": "sync_report",
        "sync_id": sync_id,
        "request_id": sync_id,
        "period": {"since": since_ymd, "until": until_ymd, "timezone": "Asia/Ho_Chi_Minh"},
        "expected_totals": tong_ky_vong,
        "overwrite_zero": True,
        "unclassified_campaigns": sorted(ds_cum_da_thay & {"Chưa phân loại"}),
    }
    canh_bao_nt = ""
    if tk_ngoai_te:
        canh_bao_nt = "\n⚠️ Tài khoản ngoại tệ không cộng vào tổng VND: " + ", ".join(
            f"{t['ten']} ({t.get('currency')})" for t in tk_ngoai_te)
    try:
        r = HTTP.post(SHEET_WEBHOOK_URL, json=payload, timeout=45, allow_redirects=True)
        try:
            js = r.json()
        except Exception:
            js = {}
        if js.get("status") == "success" or (not js and r.status_code == 200):
            doi_soat = js.get("reconciliation") or js.get("doi_soat")
            if isinstance(doi_soat, dict) and doi_soat.get("matched") is True:
                dong_ds = "• Đối soát: Sheet xác nhận khớp tổng kỳ vọng ✅"
            elif isinstance(doi_soat, dict) and doi_soat.get("matched") is False:
                dong_ds = f"• Đối soát: Sheet báo LỆCH {doi_soat.get('diff', '')} ⚠️"
            else:
                dong_ds = "• Đối soát: đã gửi, chưa có xác nhận đối soát từ Sheet (Apps Script chưa trả reconciliation)."
            return True, (
                f"✅ Đã gửi đồng bộ Google Sheet (kỳ {nhan_ky_ngay(since_ymd, until_ymd)}, gồm cả ngày 0 chi để ghi đè số cũ).\n"
                f"• Tổng kỳ vọng: QC {tong_ky_vong['spend']:,}đ + VAT {tong_ky_vong['tax']:,}đ = {tong_ky_vong['total']:,}đ | {tong_ky_vong['mess']} mess\n"
                f"{dong_ds}{canh_bao_nt}"
            )
        return False, f"⚠️ Lỗi từ Google Sheet: {js.get('message', 'HTTP ' + str(r.status_code))}{canh_bao_nt}"
    except Exception as e:
        log(f"Lỗi đồng bộ Sheet: {_che_secret(e)}")
        return False, "⚠️ Lỗi kết nối Google Sheet khi đồng bộ."


# ==============================================================================
# 3. BẢNG LỊCH 7 CỘT & PHÂN TÍCH NGÀY TÙY CHỈNH
# ==============================================================================
def phan_tich_ngay_tuy_chinh(text_in):
    now_vn = lay_gio_viet_nam()
    nam_ht = now_vn.year
    s = re.sub(r"^(/ngay|/rasoat|ngay|ngày)\s*", "", text_in.strip(), flags=re.IGNORECASE).strip()

    m_range = re.match(
        r"^(\d{1,2})[\/\-](\d{1,2})(?:[\/\-](\d{2,4}))?\s*(?:đến|den|to|\-|\~)\s*(\d{1,2})[\/\-](\d{1,2})(?:[\/\-](\d{2,4}))?$",
        s,
    )
    if m_range:
        d1, m1, y1, d2, m2, y2 = m_range.groups()
        y1 = int(y1) if y1 else nam_ht
        y2 = int(y2) if y2 else nam_ht
        if y1 < 100:
            y1 += 2000
        if y2 < 100:
            y2 += 2000
        try:
            dt1 = datetime(y1, int(m1), int(d1))
            dt2 = datetime(y2, int(m2), int(d2))
            if dt1 > dt2:
                dt1, dt2 = dt2, dt1
            return (
                dt1.strftime("%Y-%m-%d"),
                dt2.strftime("%Y-%m-%d"),
                f"{dt1.strftime('%d/%m/%Y')} - {dt2.strftime('%d/%m/%Y')}",
            )
        except ValueError:
            return None

    m_single = re.match(r"^(\d{1,2})[\/\-](\d{1,2})(?:[\/\-](\d{2,4}))?$", s)
    if m_single:
        d1, m1, y1 = m_single.groups()
        y1 = int(y1) if y1 else nam_ht
        if y1 < 100:
            y1 += 2000
        try:
            dt1 = datetime(y1, int(m1), int(d1))
            ymd = dt1.strftime("%Y-%m-%d")
            return ymd, ymd, f"Ngày {dt1.strftime('%d/%m/%Y')}"
        except ValueError:
            return None

    return None


def hien_bang_lich(cid, msg_id=None, target="AUDIT", nam=None, thang=None):
    now_vn = lay_gio_viet_nam()
    if not nam or not thang:
        nam, thang = now_vn.year, now_vn.month

    st = TRANG_THAI_LICH.get(cid, {})
    ngay_bat_dau = st.get("start")

    thang_truoc = thang - 1 if thang > 1 else 12
    nam_truoc = nam if thang > 1 else nam - 1
    thang_sau = thang + 1 if thang < 12 else 1
    nam_sau = nam if thang < 12 else nam + 1

    nut = [
        [
            {"text": f"⏪ T{thang_truoc:02d}/{nam_truoc}", "callback_data": f"CAL_NAV|{target}|{nam_truoc}|{thang_truoc}"},
            {"text": f"🗓 THÁNG {thang:02d}/{nam}", "callback_data": "CAL_IGNORE"},
            {"text": f"T{thang_sau:02d}/{nam_sau} ⏩", "callback_data": f"CAL_NAV|{target}|{nam_sau}|{thang_sau}"},
        ],
        [{"text": t, "callback_data": "CAL_IGNORE"} for t in ["T2", "T3", "T4", "T5", "T6", "T7", "CN"]],
    ]

    cal = calendar.Calendar(firstweekday=0)
    for tuan in cal.monthdayscalendar(nam, thang):
        hang = []
        for ngay in tuan:
            if ngay == 0:
                hang.append({"text": "·", "callback_data": "CAL_IGNORE"})
            else:
                ymd = f"{nam:04d}-{thang:02d}-{ngay:02d}"
                if ngay_bat_dau == ymd:
                    nhan = f"✅{ngay}"
                elif ymd == now_vn.strftime("%Y-%m-%d"):
                    nhan = f"{ngay}📍"
                else:
                    nhan = str(ngay)
                hang.append({"text": nhan, "callback_data": f"CAL_DAY|{target}|{ymd}"})
        nut.append(hang)

    if ngay_bat_dau:
        d_dep = datetime.strptime(ngay_bat_dau, "%Y-%m-%d").strftime("%d/%m/%Y")
        nut.append([{"text": f"🔍 Xem ngay 1 ngày ({d_dep})", "callback_data": f"CAL_SINGLE|{target}|{ngay_bat_dau}"}])
        nut.append([{"text": "🔄 Chọn lại ngày khác", "callback_data": f"CAL_RESET|{target}|{nam}|{thang}"}])
        huong_dan = (
            f"✅ Đã chọn mốc đầu: {d_dep}\n"
            f"👉 Bấm [🔍 Xem ngay 1 ngày] hoặc chạm tiếp vào ngày thứ 2 trên lịch để chọn KHOẢNG NGÀY!"
        )
    else:
        huong_dan = (
            "👉 Chạm vào 1 ngày trên lịch để chọn Ngày bắt đầu.\n"
            "• Xem 1 ngày: Chạm ngày đó ➔ Bấm [🔍 Xem ngay].\n"
            "• Xem nhiều ngày: Chạm ngày đầu ➔ Chạm tiếp ngày cuối."
        )

    nut.append([{"text": "⬅️ Quay lại", "callback_data": "MENU_AUDIT"}])
    gui_hoac_sua_menu(cid, f"📅 BẢNG LỊCH CHỌN NGÀY\n━━━━━━━━━━━━━━━━━━━━\n{huong_dan}", nut, msg_id)


# ==============================================================================
# 4. QUÉT DỮ LIỆU FACEBOOK ĐA LUỒNG & AI BẮT BỆNH THỰC CHIẾN
# ==============================================================================
def trich_xuat_ket_qua(actions_list, video_thruplay_list=None):
    mess, cmt, lead, video_3s, thruplay = 0, 0, 0, 0, 0
    for item in actions_list or []:
        loai = item.get("action_type", "")
        val = int(float(item.get("value", 0)))
        if loai == "onsite_conversion.messaging_conversation_started_7d":
            mess = val
        elif loai == "comment":
            cmt = val
        elif loai in ["lead", "purchase", "onsite_conversion.lead_grouped"]:
            lead += val
        elif loai == "video_view":
            video_3s = val

    for v_item in video_thruplay_list or []:
        thruplay += int(float(v_item.get("value", 0)))

    return mess, cmt, lead, video_3s, thruplay



def quet_danh_sach_tai_khoan():
    url = "https://graph.facebook.com/v21.0/me/adaccounts"
    params = {
        "fields": "id,name,account_status,disable_reason,amount_spent,balance,spend_cap,ad_trust_dsl,currency,timezone_name",
        "limit": 200,
    }
    ds_acc = _fb_get_all(url, params=params, timeout=20)
    ds_tk = {}
    icon_map = {1: "🟢", 2: "🔴", 3: "🟡", 7: "🟠", 9: "⏳"}
    status_text_map = {1: "Hoạt động", 2: "Vô hiệu hóa", 3: "Nợ cước / Lỗi thẻ", 7: "Đang duyệt", 9: "Ân hạn nợ"}
    for idx, acc in enumerate(ds_acc):
        tk_idx = str(idx)
        st_code = acc.get("account_status", 1)
        currency = acc.get("currency", "VND")
        he_so = 1 if currency == "VND" else 100
        ds_tk[tk_idx] = {
            "tk_idx": tk_idx,
            "id": acc.get("id"),
            "ten": acc.get("name") or acc.get("id"),
            "icon": icon_map.get(st_code, "⚪"),
            "status_code": st_code,
            "status_text": status_text_map.get(st_code, f"Mã {st_code}"),
            "disable_reason": acc.get("disable_reason", 0),
            "balance": float(acc.get("balance", 0) or 0) / he_so,
            "amount_spent": float(acc.get("amount_spent", 0) or 0) / he_so,
            "spend_cap": float(acc.get("spend_cap", 0) or 0) / he_so,
            "threshold": int(float(acc.get("ad_trust_dsl", 0) or 0)),
            "currency": currency,
            "timezone_name": acc.get("timezone_name", ""),
        }
    return ds_tk


def canh_bao_tai_khoan(tk_info):
    """Danh sách bất thường cấp tài khoản (trạng thái, disable_reason, spend_cap)."""
    out = []
    if tk_info.get("status_code", 1) != 1:
        out.append(f"{tk_info['ten']}: trạng thái {tk_info.get('status_text')} (disable_reason={tk_info.get('disable_reason', 0)})")
    cap = tk_info.get("spend_cap", 0) or 0
    spent = tk_info.get("amount_spent", 0) or 0
    if cap > 0 and spent >= cap:
        out.append(f"{tk_info['ten']}: đã chạm spend cap ({tien_vnd(spent)}/{tien_vnd(cap)})")
    elif cap > 0 and spent >= 0.9 * cap:
        out.append(f"{tk_info['ten']}: gần chạm spend cap ({spent / cap * 100:.0f}%: {tien_vnd(spent)}/{tien_vnd(cap)})")
    if tk_info.get("currency", "VND") != "VND":
        out.append(f"{tk_info['ten']}: tiền tệ {tk_info.get('currency')} — không cộng vào tổng VND")
    return out



def tai_du_lieu_5_tang(ma_tk, khoang_tg="today", since_date=None, until_date=None, dung_cache=True, currency="VND"):
    """Quét insights theo time_range ngày Việt Nam tường minh (không date_preset).
    Spend giữ thập phân; reach/frequency chỉ giữ cấp ad, không cộng trùng lên cấp gom."""
    if khoang_tg == "custom" and KY_TUY_CHINH and not (since_date and until_date):
        since_date, until_date = KY_TUY_CHINH[0], KY_TUY_CHINH[1]
    if not (since_date and until_date):
        since_date, until_date = xac_dinh_khoang_ngay_tu_preset(khoang_tg)

    cache_key = (ma_tk, since_date, until_date)
    if dung_cache and cache_key in CACHE_INSIGHTS:
        ts, cached_val = CACHE_INSIGHTS[cache_key]
        if time.time() - ts <= THOI_GIAN_CACHE_GIAY:
            return cached_val

    url_camp = f"https://graph.facebook.com/v21.0/{ma_tk}/campaigns"
    url_ins = f"https://graph.facebook.com/v21.0/{ma_tk}/insights"
    params_camp = {"fields": "id,name,effective_status", "limit": 500}
    params_ins = {
        "level": "ad",
        "fields": "campaign_id,campaign_name,adset_id,adset_name,ad_id,ad_name,spend,reach,impressions,frequency,cpm,clicks,ctr,cpc,actions,video_thruplay_watched_actions",
        "limit": 500,
        "time_range": json.dumps({"since": since_date, "until": until_date}),
    }
    with ThreadPoolExecutor(max_workers=2) as ex:
        f_camp = ex.submit(_fb_get_all, url_camp, params_camp, 20)
        f_ins = ex.submit(_fb_get_all, url_ins, params_ins, 25)
        ds_camp_goc = f_camp.result()
        ds_ins = f_ins.result()

    tong_so_camp = len(ds_camp_goc)
    ds_active = [c for c in ds_camp_goc if c.get("effective_status") == "ACTIVE"]
    so_camp_active = len(ds_active)
    trang_thai_camp = {c["id"]: ("🟢 Đang bật" if c.get("effective_status") == "ACTIVE" else "⚪ Đã tắt") for c in ds_camp_goc}

    camps_raw = {}
    tong_tien_tk, tong_mess_tk, tong_cmt_tk = 0.0, 0, 0
    for row in ds_ins:
        spend = float(row.get("spend", 0) or 0)
        if spend <= 0:
            continue
        c_id, c_name = row.get("campaign_id"), row.get("campaign_name", "Không tên")
        g_id, g_name = row.get("adset_id"), row.get("adset_name", "Không tên")
        a_id, a_name = row.get("ad_id"), row.get("ad_name", "Không tên")
        mess, cmt, _, video_3s, thruplay = trich_xuat_ket_qua(
            row.get("actions", []), row.get("video_thruplay_watched_actions", []))
        clicks = int(float(row.get("clicks", 0) or 0))
        impr = int(float(row.get("impressions", 0) or 0))
        reach = int(float(row.get("reach", 0) or 0))
        tong_tien_tk += spend; tong_mess_tk += mess; tong_cmt_tk += cmt

        if c_id not in camps_raw:
            camps_raw[c_id] = {"id": c_id, "ten": c_name,
                "trang_thai": trang_thai_camp.get(c_id, "🟢 Có tiêu tiền"),
                "chi_tieu": 0.0, "tin_nhan": 0, "binh_luan": 0, "clicks": 0,
                "impressions": 0, "reach": 0, "video_3s": 0, "thruplay": 0, "groups_raw": {}}
        c = camps_raw[c_id]
        c["chi_tieu"] += spend; c["tin_nhan"] += mess; c["binh_luan"] += cmt
        c["clicks"] += clicks; c["impressions"] += impr
        c["video_3s"] += video_3s; c["thruplay"] += thruplay

        if g_id not in c["groups_raw"]:
            c["groups_raw"][g_id] = {"id": g_id, "ten": g_name, "chi_tieu": 0.0, "tin_nhan": 0,
                "binh_luan": 0, "clicks": 0, "impressions": 0, "reach": 0,
                "video_3s": 0, "thruplay": 0, "ads_raw": {}}
        g = c["groups_raw"][g_id]
        g["chi_tieu"] += spend; g["tin_nhan"] += mess; g["binh_luan"] += cmt
        g["clicks"] += clicks; g["impressions"] += impr
        g["video_3s"] += video_3s; g["thruplay"] += thruplay

        hook_rate = round((video_3s / impr) * 100, 1) if impr > 0 and video_3s > 0 else 0
        hold_rate = round((thruplay / video_3s) * 100, 1) if video_3s > 0 and thruplay > 0 else 0
        g["ads_raw"][a_id] = {
            "id": a_id, "ten": a_name, "chi_tieu": spend, "tin_nhan": mess,
            "gia_mess": gia_mess(spend, mess), "gia_mess_qc": gia_mess(spend, mess, sau_vat=False),
            "binh_luan": cmt, "clicks": clicks, "impressions": impr, "reach": reach,
            "video_3s": video_3s, "thruplay": thruplay,
            "hook_rate": hook_rate, "hold_rate": hold_rate,
            "ctr": round(float(row.get("ctr", 0) or 0), 2), "cpc": float(row.get("cpc", 0) or 0),
            "cpm": float(row.get("cpm", 0) or 0), "frequency": round(float(row.get("frequency", 0) or 0), 2),
            "cr_click_to_mess": round((mess / clicks) * 100, 1) if clicks > 0 else 0,
        }

    camps_list = sorted(camps_raw.values(), key=lambda x: x["chi_tieu"], reverse=True)
    for c_idx, c_info in enumerate(camps_list):
        c_info["c_idx"] = str(c_idx)
        g_list = sorted(c_info["groups_raw"].values(), key=lambda x: x["chi_tieu"], reverse=True)
        for g_idx, g_info in enumerate(g_list):
            g_info["g_idx"] = str(g_idx)
            a_list = sorted(g_info["ads_raw"].values(), key=lambda x: x["chi_tieu"], reverse=True)
            for a_idx, a_info in enumerate(a_list):
                a_info["a_idx"] = str(a_idx)
            g_info["ads_list"] = a_list
        c_info["groups_list"] = g_list

    ds_active_0_chi = [c.get("name", c.get("id")) for c in ds_active if c.get("id") not in camps_raw]
    ket_qua = {
        "tong_so_camp": tong_so_camp,
        "so_camp_active": so_camp_active,
        "so_camp_co_tieu_tien": len(camps_list),
        "ds_camp_active_0_chi": ds_active_0_chi,
        "tong_tien_tk": tong_tien_tk,
        "tong_mess_tk": tong_mess_tk,
        "tong_cmt_tk": tong_cmt_tk,
        "camps_list": camps_list,
        "cum_list": gom_cum_chien_dich(camps_list),
        "currency": currency,
        "since_date": since_date, "until_date": until_date,
        "thoi_diem_cap_nhat": lay_gio_viet_nam().strftime("%H:%M - %d/%m/%Y"),
    }
    CACHE_INSIGHTS[cache_key] = (time.time(), ket_qua)
    return ket_qua



def tinh_chi_so_phu(item):
    """CTR/CPM/CR/Hook/Hold gom được; frequency chỉ có ở cấp ad (None ở cấp gom)."""
    tien = item["chi_tieu"]; mess = item["tin_nhan"]
    impr = item.get("impressions", 0); clicks = item.get("clicks", 0)
    video_3s = item.get("video_3s", 0); thruplay = item.get("thruplay", 0)
    ctr = item.get("ctr") if "ctr" in item else (round((clicks / impr) * 100, 2) if impr > 0 else 0)
    cpm = item.get("cpm") if "cpm" in item else ((tien / impr) * 1000 if impr > 0 else 0)
    freq = item.get("frequency")  # None nếu cấp gom — không suy từ reach cộng trùng
    cr_mess = item.get("cr_click_to_mess") if "cr_click_to_mess" in item else (round((mess / clicks) * 100, 1) if clicks > 0 else 0)
    hook_rate = item.get("hook_rate") if "hook_rate" in item else (round((video_3s / impr) * 100, 1) if impr > 0 and video_3s > 0 else 0)
    hold_rate = item.get("hold_rate") if "hold_rate" in item else (round((thruplay / video_3s) * 100, 1) if video_3s > 0 and thruplay > 0 else 0)
    return ctr, cpm, freq, cr_mess, hook_rate, hold_rate



def tao_du_lieu_3_tang_cho_ai(du_lieu_tk):
    """Số bot đã tính sẵn cho AI: chi QC, chi sau VAT, giá/mess sau VAT, tiền vượt KPI, đủ mẫu hay chưa.
    Không đưa reach/frequency cấp gom (cộng trùng)."""
    lines = []
    for c_gr in du_lieu_tk.get("cum_list", []):
        spend, mess = c_gr["chi_tieu"], c_gr["tin_nhan"]
        ctr_c, cpm_c, _, cr_c, _, _ = tinh_chi_so_phu(c_gr)
        lines.append(
            f"CỤM [{c_gr['ten_cum']}]: QC {tien_vnd(spend)} | sau VAT {tien_vnd(chi_sau_vat(spend))} | "
            f"{mess} mess | giá/mess QC {tien_vnd(gia_mess(spend, mess, sau_vat=False))} | "
            f"giá/mess sau VAT {tien_vnd(gia_mess(spend, mess))} | vượt KPI {tien_vnd(tien_vuot_kpi(spend, mess))} | "
            f"{'đủ mẫu' if du_mau_ket_luan(spend, mess) else 'CHƯA đủ mẫu'} | {c_gr['binh_luan']} cmt | "
            f"CPM:{int(cpm_c/1000)}k | CTR:{ctr_c}% | CR:{cr_c}%"
        )
        for camp in c_gr.get("ds_camps", []):
            sp, ms = camp["chi_tieu"], camp["tin_nhan"]
            ctr_cp, cpm_cp, _, cr_cp, hook_cp, hold_cp = tinh_chi_so_phu(camp)
            vid_cp = f" | Hook3s:{hook_cp}% | Hold:{hold_cp}%" if hook_cp > 0 else ""
            lines.append(
                f"  - Camp [{camp['ten']}] ({camp['trang_thai']}): sau VAT {tien_vnd(chi_sau_vat(sp))} -> {ms}m "
                f"({tien_vnd(gia_mess(sp, ms))}/m sau VAT, vượt KPI {tien_vnd(tien_vuot_kpi(sp, ms))}, "
                f"{'đủ mẫu' if du_mau_ket_luan(sp, ms) else 'CHƯA đủ mẫu'}) | CPM:{int(cpm_cp/1000)}k | CTR:{ctr_cp}% | CR:{cr_cp}%{vid_cp}"
            )
            for grp in camp.get("groups_list", []):
                sp2, ms2 = grp["chi_tieu"], grp["tin_nhan"]
                ctr_g, cpm_g, _, cr_g, hook_g, hold_g = tinh_chi_so_phu(grp)
                vid_g = f" | Hook3s:{hook_g}%-Hold:{hold_g}%" if hook_g > 0 else ""
                lines.append(
                    f"     + Nhóm [{grp['ten']}]: sau VAT {tien_vnd(chi_sau_vat(sp2))} -> {ms2}m "
                    f"({tien_vnd(gia_mess(sp2, ms2))}/m sau VAT) [CPM:{int(cpm_g/1000)}k | CTR:{ctr_g}% | CR:{cr_g}%{vid_g}]"
                )
    return "\n".join(lines)



def rà_soat_chi_tieu_bm(che_do="this_month", since_date=None, until_date=None, nhan_hien_thi=""):
    global BO_NHO_BM, BO_NHO_AUDIT
    if not BO_NHO_BM:
        BO_NHO_BM = quet_danh_sach_tai_khoan()
    if not (since_date and until_date):
        since_date, until_date = xac_dinh_khoang_ngay_tu_preset(che_do)
    BO_NHO_AUDIT.clear()
    ket_qua_tk = {}
    with ThreadPoolExecutor(max_workers=6) as executor:
        f_map = {executor.submit(tai_du_lieu_5_tang, t["id"], che_do, since_date, until_date, True, t.get("currency", "VND")): idx
                 for idx, t in BO_NHO_BM.items()}
        loi_tk = []
        for fut in as_completed(f_map):
            idx = f_map[fut]
            try:
                ket_qua_tk[idx] = fut.result()
            except Exception as e:
                loi_tk.append(f"{BO_NHO_BM[idx].get('ten', idx)}: {_che_secret(e)}")
        if loi_tk:
            return ("⚠️ Không rà soát được vì lỗi Facebook API:\n• " + "\n• ".join(loi_tk),
                    [[{"text": "⬅️ Quay lại", "callback_data": "MENU_AUDIT"}]])

    tong_chi_bm = tong_mess_bm = tong_cmt_bm = 0
    ds_ket_qua, ds_ngoai_te, ds_bat_thuong = [], [], []
    for tk_idx, tk_info in BO_NHO_BM.items():
        du_lieu_tk = ket_qua_tk[tk_idx]
        spend, mess, cmt = du_lieu_tk["tong_tien_tk"], du_lieu_tk["tong_mess_tk"], du_lieu_tk.get("tong_cmt_tk", 0)
        ds_bat_thuong.extend(canh_bao_tai_khoan(tk_info))
        if du_lieu_tk.get("ds_camp_active_0_chi"):
            ds_bat_thuong.append(f"{tk_info['ten']}: {len(du_lieu_tk['ds_camp_active_0_chi'])} campaign đang bật nhưng 0 chi tiêu trong kỳ")
        if tk_info.get("currency", "VND") != "VND":
            ds_ngoai_te.append((tk_info, spend, mess))
            continue
        tong_chi_bm += spend; tong_mess_bm += mess; tong_cmt_bm += cmt
        if spend > 0:
            BO_NHO_AUDIT[tk_idx] = {"ten_tk": tk_info["ten"], "nhan_hien_thi": nhan_hien_thi, "data": du_lieu_tk}
        ds_ket_qua.append({"tk_idx": tk_idx, "ten": tk_info["ten"], "icon": tk_info["icon"],
                           "spend": spend, "mess": mess, "cmt": cmt, "cum_list": du_lieu_tk["cum_list"]})
    ds_ket_qua.sort(key=lambda x: x["spend"], reverse=True)
    tien_thue = tong_chi_bm * THUE_VAT_FB / 100.0
    lines = [
        f"💰 RÀ SOÁT NGÂN SÁCH ({nhan_hien_thi})",
        f"📅 Kỳ: {nhan_ky_ngay(since_date, until_date)} | Cập nhật: {lay_gio_viet_nam().strftime('%H:%M %d/%m/%Y')}",
        "━━━━━━━━━━━━━━━━━━━━",
        f"🔥 Chi phí QC: {tien_vnd(tong_chi_bm)} | 🧾 VAT ({THUE_VAT_FB}%): +{tien_vnd(tien_thue)}",
        f"💰 TỔNG SAU VAT: {tien_vnd(tong_chi_bm + tien_thue)}",
        f"💬 {tong_mess_bm:,} mess | giá/mess QC {tien_vnd(gia_mess(tong_chi_bm, tong_mess_bm, sau_vat=False))} | sau VAT {tien_vnd(gia_mess(tong_chi_bm, tong_mess_bm))} (KPI sau VAT {KPI_MESS:,}đ) | {tong_cmt_bm:,} cmt",
        "━━━━━━━━━━━━━━━━━━━━",
    ]
    nut_xem_nhom, hang_nut_tk = [], []
    for idx, item in enumerate(ds_ket_qua, 1):
        if item["spend"] > 0:
            lines.append(
                f"{idx}. {item['icon']} {item['ten']}\n"
                f"   • QC {tien_vnd(item['spend'])} ➔ sau VAT {tien_vnd(chi_sau_vat(item['spend']))}\n"
                f"   • {item['mess']} mess | giá/mess sau VAT {tien_vnd(gia_mess(item['spend'], item['mess']))} | vượt KPI {tien_vnd(tien_vuot_kpi(item['spend'], item['mess']))} | {item['cmt']} cmt")
            for c_gr in item["cum_list"]:
                lines.append(
                    f"   {icon_kpi(c_gr['chi_tieu'], c_gr['tin_nhan'])} Cụm [{c_gr['ten_cum']}] ({c_gr['so_camp']}c): "
                    f"sau VAT {dinh_dang_tien_gon(chi_sau_vat(c_gr['chi_tieu']))} ➔ {c_gr['tin_nhan']}m ({dinh_dang_tien_gon(gia_mess(c_gr['chi_tieu'], c_gr['tin_nhan']))}/m sau VAT)")
            hang_nut_tk.append({"text": f"📂 Nhóm & AI: {rut_gon_ten_tk(item['ten'])}", "callback_data": f"AUDIT_TK|{item['tk_idx']}"})
            if len(hang_nut_tk) == 2:
                nut_xem_nhom.append(hang_nut_tk); hang_nut_tk = []
        else:
            lines.append(f"{idx}. {item['icon']} {item['ten']}: 0đ")
    if hang_nut_tk:
        nut_xem_nhom.append(hang_nut_tk)
    for tk_info, spend, mess in ds_ngoai_te:
        lines.append(f"⚠️ {tk_info['ten']} ({tk_info.get('currency')}): chi {spend:,.2f} {tk_info.get('currency')} | {mess} mess — không cộng vào tổng VND")
    if ds_bat_thuong:
        lines.append("━━━━━━━━━━━━━━━━━━━━")
        lines.append("⚠️ BẤT THƯỜNG:")
        lines.extend(f"• {x}" for x in ds_bat_thuong[:8])
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append(f"ℹ️ {DINH_NGHIA_MESS}. ⚪ = chưa đủ mẫu kết luận KPI (chi sau VAT < {MAU_TOI_THIEU_CHI_SAU_VAT:,}đ và mess < {MAU_TOI_THIEU_MESS}).")
    if tong_chi_bm > 0:
        nut_xem_nhom.append([{"text": f"⚡ AI Bắt Bệnh Toàn BM ({nhan_hien_thi})", "callback_data": f"AI_ALL_AUDIT|{che_do}"}])
    nut_xem_nhom.append([
        {"text": f"📊 Đẩy Kỳ Này Lên Sheet ({nhan_hien_thi})", "callback_data": f"SYNC_SHEET|{che_do}"},
        {"text": "💰 Số Dư Các Cụm (Sheet)", "callback_data": "CHECK_BALANCE"}])
    nut_xem_nhom.append([
        {"text": "📅 Mở Bảng Lịch", "callback_data": "CAL_OPEN|AUDIT"},
        {"text": "💰 Đổi mốc Rà soát", "callback_data": "MENU_AUDIT"}])
    return "\n".join(lines), nut_xem_nhom


def tao_bang_chi_tiet_nhom_audit(tk_idx):
    if tk_idx not in BO_NHO_AUDIT:
        return "⚠️ Dữ liệu đã làm mới, vui lòng chọn lại mốc rà soát.", [[{"text": "⬅️ Quay lại", "callback_data": "MENU_AUDIT"}]]

    info = BO_NHO_AUDIT[tk_idx]
    ten_tk, nhan_tg, du_lieu = info["ten_tk"], info["nhan_hien_thi"], info["data"]
    tong_tien_tk = du_lieu["tong_tien_tk"]
    thue_tk = int(tong_tien_tk * (THUE_VAT_FB / 100.0))

    lines = [
        f"📂 CHI TIẾT NHÓM (ADSET) - {ten_tk}",
        f"📅 Kỳ: {nhan_tg}",
        f"💰 QC: {tong_tien_tk:,}đ + Thuế ({THUE_VAT_FB}%): {thue_tk:,}đ ➔ Tổng: {tong_tien_tk + thue_tk:,}đ",
        "━━━━━━━━━━━━━━━━━━━━",
    ]
    for c_idx, camp in enumerate(du_lieu["camps_list"], 1):
        lines.append(f"📌 {c_idx}. {camp['ten']} ({dinh_dang_tien_gon(camp['chi_tieu'])} • {camp['tin_nhan']}m)")
        for g_idx, grp in enumerate(camp["groups_list"], 1):
            gia_g = gia_mess(grp["chi_tieu"], grp["tin_nhan"])
            ctr, cpm, freq, cr_mess, hook_r, hold_r = tinh_chi_so_phu(grp)
            icon_dg = icon_kpi(grp["chi_tieu"], grp["tin_nhan"])
            video_str = f" | 🎬H:{hook_r}%-Hold:{hold_r}%" if hook_r > 0 else ""
            lines.append(
                f"   ↳ {icon_dg} {grp['ten']}: sau VAT {tien_vnd(chi_sau_vat(grp['chi_tieu']))} ➔ {grp['tin_nhan']}m ({dinh_dang_tien_gon(gia_g)}/m sau VAT)\n"
                f"      [CPM:{int(cpm/1000)}k | CTR:{ctr}% | CR:{cr_mess}%{video_str}]"
            )

    lines.append("━━━━━━━━━━━━━━━━━━━━")
    nut_bam = [
        [
            {"text": "✨ Gemini Bắt Bệnh", "callback_data": f"AI_AUDIT|{tk_idx}|gemini"},
            {"text": "🤖 ChatGPT Bắt Bệnh", "callback_data": f"AI_AUDIT|{tk_idx}|chatgpt"},
        ],
        [
            {"text": "⬅️ Menu Rà Soát", "callback_data": "MENU_AUDIT"},
            {"text": "💳 DS Tài Khoản", "callback_data": "MENU_ACCOUNTS"},
        ],
    ]
    return "\n".join(lines), nut_bam



def tao_bang_so_sanh_text(tieu_de, ds_items, tong_tien_cha):
    # Xếp theo tiền vượt KPI (sau VAT) giảm dần; chưa đủ mẫu xếp cuối, không kết luận lỗ.
    def _khoa(x):
        return (0 if du_mau_ket_luan(x["chi_tieu"], x["tin_nhan"]) else 1,
                -tien_vuot_kpi(x["chi_tieu"], x["tin_nhan"]), -x["chi_tieu"])
    ds_sap_xep = sorted(ds_items, key=_khoa)
    lines = [f"📊 {tieu_de}", f"ℹ️ KPI {KPI_MESS:,}đ/mess sau VAT | ⚪ chưa đủ mẫu", "━━━━━━━━━━━━━━━━━━━━"]
    for idx, item in enumerate(ds_sap_xep, 1):
        tien, mess = item["chi_tieu"], item["tin_nhan"]
        gia = gia_mess(tien, mess)
        ctr, cpm, freq, cr_mess, hook_r, hold_r = tinh_chi_so_phu(item)
        icon_dg = icon_kpi(tien, mess)
        if not du_mau_ket_luan(tien, mess):
            kq_str = f"{mess} mess (chưa đủ mẫu)"
        elif mess == 0:
            kq_str = f"0 mess (vượt KPI {tien_vnd(tien_vuot_kpi(tien, mess))})"
        else:
            kq_str = f"{mess} mess ({dinh_dang_tien_gon(gia)}/m sau VAT, vượt KPI {tien_vnd(tien_vuot_kpi(tien, mess))})"
        vid_short = f" | 🎬H:{hook_r}%-Hold:{hold_r}%" if hook_r > 0 else ""
        lines.append(
            f"{idx}. {icon_dg} {item['ten']}\n"
            f"   💵 QC {tien_vnd(tien)} ➔ sau VAT {tien_vnd(chi_sau_vat(tien))} ➔ 💬 {kq_str}\n"
            f"   📈 CTR:{ctr}% | CR:{cr_mess}% | CPM:{int(cpm/1000)}k{vid_short}")
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    return "\n".join(lines)



def tao_bang_gom_cum_text(ten_tk, cum_list, tong_tien_tk):
    lines = [f"📦 TỔNG HỢP THEO CỤM ({ten_tk}) — giá/mess sau VAT, KPI {KPI_MESS:,}đ", "━━━━━━━━━━━━━━━━━━━━"]
    for c_group in cum_list:
        tien, mess = c_group["chi_tieu"], c_group["tin_nhan"]
        lines.append(
            f"{icon_kpi(tien, mess)} CỤM [{c_group['ten_cum']}] ({c_group['so_camp']} camp): sau VAT {tien_vnd(chi_sau_vat(tien))} "
            f"➔ {mess} mess ({dinh_dang_tien_gon(gia_mess(tien, mess))}/m, vượt KPI {tien_vnd(tien_vuot_kpi(tien, mess))})")
        for sub in sorted(c_group["ds_camps"], key=lambda x: -tien_vuot_kpi(x["chi_tieu"], x["tin_nhan"])):
            lines.append(
                f"   {icon_kpi(sub['chi_tieu'], sub['tin_nhan'])} {sub['ten']}: sau VAT {dinh_dang_tien_gon(chi_sau_vat(sub['chi_tieu']))} "
                f"➔ {sub['tin_nhan']}m ({dinh_dang_tien_gon(gia_mess(sub['chi_tieu'], sub['tin_nhan']))}/m)")
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    return "\n".join(lines)


def tim_model_gemini():
    global DANH_SACH_MODEL_GEMINI
    if DANH_SACH_MODEL_GEMINI:
        return DANH_SACH_MODEL_GEMINI
    try:
        res = HTTP.get("https://generativelanguage.googleapis.com/v1beta/models", headers={"x-goog-api-key": GEMINI_KEY}, timeout=8).json()
        ds = [
            m.get("name", "")
            for m in res.get("models", [])
            if "generateContent" in m.get("supportedGenerationMethods", []) and "gemini" in m.get("name", "")
        ]
        if ds:
            DANH_SACH_MODEL_GEMINI = ds
            return ds
    except Exception:
        pass
    DANH_SACH_MODEL_GEMINI = ["models/gemini-2.5-flash-lite", "models/gemini-2.0-flash"]
    return DANH_SACH_MODEL_GEMINI


def goi_gemini_api(prompt_text):
    if not GEMINI_KEY:
        return None
    payload = {"contents": [{"parts": [{"text": prompt_text}]}], "generationConfig": {"temperature": 0.15}}
    for m in tim_model_gemini():
        try:
            r = HTTP.post(
                f"https://generativelanguage.googleapis.com/v1beta/{m}:generateContent",
                headers={"x-goog-api-key": GEMINI_KEY},
                json=payload,
                timeout=20,
            ).json()
            if "candidates" in r:
                return f"✨ [AI BẮT BỆNH THỰC CHIẾN - GEMINI]\n━━━━━━━━━━━━━━━━━━━━\n{r['candidates'][0]['content']['parts'][0]['text']}"
        except Exception:
            continue
    return None


def goi_openai_gpt(prompt_text):
    if not OPENAI_KEY:
        return None
    try:
        res = HTTP.post(
            "https://api.openai.com/v1/chat/completions",
            headers={"Authorization": f"Bearer {OPENAI_KEY}", "Content-Type": "application/json"},
            json={
                "model": "gpt-4o-mini",
                "messages": [
                    {
                        "role": "system",
                        "content": "Bạn là Giám đốc Tối ưu Ads thực chiến. Chỉ nói thẳng vào số liệu, tên chiến dịch/nhóm và lệnh hành động. Cấm tuyệt đối câu chào hỏi hay văn vở lý thuyết.",
                    },
                    {"role": "user", "content": prompt_text},
                ],
                "temperature": 0.15,
            },
            timeout=25,
        ).json()
        if "choices" in res and len(res["choices"]) > 0:
            return f"🤖 [AI BẮT BỆNH THỰC CHIẾN - CHATGPT]\n━━━━━━━━━━━━━━━━━━━━\n{res['choices'][0]['message']['content']}"
    except Exception:
        pass
    return None



def gemini_danh_gia_chuyen_sau(tieu_de, du_lieu_text, chon_ai=None):
    """Nhận xét AI kiểu cũ (thực chiến, 3 phần) nhưng đầu vào là số Top 5:
    ngày VN, KPI sau VAT, tiền vượt KPI, mẫu tối thiểu, không reach/frequency cấp gom."""
    prompt = (
        f"Phân tích dữ liệu Ads thực chiến [{tieu_de}] (chuẩn: ngày Việt Nam, KPI <= {KPI_MESS:,}đ/mess SAU VAT). "
        f"{DINH_NGHIA_MESS}:\n"
        f"{du_lieu_text}\n\n"
        "QUY TẮC BẮT BUỘC:\n"
        "- Chỉ dùng đúng số bot đã cấp ở trên, KHÔNG tự tính lại, không bịa số. Thiếu dữ liệu thì nói thiếu.\n"
        "- Mọi giá/mess, KPI và tiền vượt KPI xét SAU VAT như số đã cấp; cấm quay lại giá/mess chưa VAT để kết luận.\n"
        "- Nhóm ghi CHƯA đủ mẫu: chỉ nói chưa đủ mẫu, cấm kết luận lỗ/đạt KPI, cấm đề xuất tắt/tăng vốn.\n"
        "- Không dùng reach/frequency cấp cụm/campaign (bot không cấp vì cộng trùng người).\n"
        "- CẤM văn vở mở bài/kết bài, CẤM dùng dấu sao (*) hoặc dấu thăng (#).\n"
        "- Đi thẳng vào gạch đầu dòng ngắn gọn, nêu đích danh Tên Cụm/Camp/Nhóm kèm con số cụ thể:\n\n"
        f"🟢 1. ĐIỂM SÁNG HIỆU QUẢ (ĐẠT KPI <= {KPI_MESS:,}đ/m SAU VAT, ĐỦ MẪU):\n"
        "• Chỉ rõ Cụm/Camp/Nhóm nào đang gánh team (nêu tiền sau VAT, số Mess, giá/mess sau VAT, CTR, CR) "
        "➔ Khuyến nghị giữ hoặc tăng bao nhiêu % vốn.\n\n"
        "🔴 2. BẮT BỆNH CỤM / CAMP ĐẮT HOẶC 0 MESS (CHỈ RÕ NGUYÊN NHÂN SỐ LIỆU):\n"
        "• Nêu tên Camp/Nhóm vượt KPI (kèm tiền vượt KPI bot đã tính, xếp tiền vượt lớn trước), chẩn đoán chính xác nguyên nhân dựa trên chỉ số:\n"
        "  + Nếu CTR < 1.2% hoặc Hook3s < 20%: Lỗi 3 giây đầu video / ảnh thumb không hút.\n"
        "  + Nếu CTR cao (> 2%) nhưng CR nhắn tin thấp (< 10%): Khách có bấm vào nhưng kịch bản câu chào tự động chưa chốt được inbox.\n"
        "  + Nếu CPM quá đắt (> 120k): Tệp hẹp hoặc bão hòa nội dung.\n\n"
        "⚡ 3. CHỐT LỆNH HÀNH ĐỘNG NGAY:\n"
        "• TẮT NGAY: [Liệt kê tên Camp/Nhóm cần tắt + tiền vượt KPI tiết kiệm được].\n"
        "• TĂNG VỐN / NHÂN NHÓM: [Liệt kê tên Camp/Nhóm cần dồn ngân sách].\n"
        "• SỬA CONTENT / KỊCH BẢN CHAT: [Ghi 1 dòng ngắn gọn]."
    )
    if (chon_ai or AI_UU_TIEN) == "chatgpt":
        return goi_openai_gpt(prompt) or goi_gemini_api(prompt) or "⚠️ Không kết nối được AI."
    return goi_gemini_api(prompt) or goi_openai_gpt(prompt) or "⚠️ Không kết nối được AI."


# ==============================================================================
# 5. GIAO DIỆN 4 LUỒNG CHÍNH (HIỂN THỊ TRÊN 1 TIN NHẮN DUY NHẤT)
# ==============================================================================
def tao_khung_thoi_gian_chuan(prefix_cmd, tg_hien_tai=None, target_lich="AUDIT"):
    hang_1 = [
        {"text": f"✅{n}" if tg_hien_tai == m else n, "callback_data": f"{prefix_cmd}|{m}"}
        for m, n in [("today", "⚡H.Nay"), ("yesterday", "📅H.Qua"), ("last_3d", "3 Ngày"), ("last_7d", "7 Ngày")]
    ]
    hang_2 = [
        {"text": f"✅{n}" if tg_hien_tai == m else n, "callback_data": f"{prefix_cmd}|{m}"}
        for m, n in [("this_month", "📆 Tháng này"), ("last_month", "⏪ Tháng trước"), ("last_30d", "30 Ngày")]
    ]
    nhan_lich = f"✅ 📅 {KY_TUY_CHINH[2]}" if (tg_hien_tai == "custom" and KY_TUY_CHINH) else "📅 Mở Bảng Lịch Chọn Ngày"
    return [hang_1, hang_2, [{"text": nhan_lich, "callback_data": f"CAL_OPEN|{target_lich}"}]]


def hien_luong_1_ds_tai_khoan(cid, msg_id=None, tg_mac_dinh="today"):
    global BO_NHO_BM
    if not BO_NHO_BM:
        BO_NHO_BM = quet_danh_sach_tai_khoan()
    nut, hang = [], []
    for idx, (tk_idx, tk_info) in enumerate(BO_NHO_BM.items(), 1):
        hang.append({"text": f"{tk_info['icon']} {idx}. {rut_gon_ten_tk(tk_info['ten'])}", "callback_data": f"TK|{tk_idx}|{tg_mac_dinh}"})
        if len(hang) == 2:
            nut.append(hang)
            hang = []
    if hang:
        nut.append(hang)
    nut.append([{"text": "💰 Kiểm Tra Số Dư Từng Cụm (Sheet)", "callback_data": "CHECK_BALANCE"}])
    ds = "\n".join([f"  {idx}. {tk['icon']} {tk['ten']}" for idx, tk in enumerate(BO_NHO_BM.values(), 1)])
    van_ban = (
        f"💳 DANH SÁCH TÀI KHOẢN QUẢNG CÁO\n"
        f"🕒 {lay_gio_viet_nam().strftime('%H:%M - %d/%m/%Y')} | 🧾 VAT: {THUE_VAT_FB}%\n"
        f"━━━━━━━━━━━━━━━━━━━━\n{ds}\n━━━━━━━━━━━━━━━━━━━━\n"
        f"💡 Nạp tiền: `nap H 2tr`, `nap T 3tr` | Xem tiền Cụm: `sodu`, `sodu H`, `sodu T`\n"
        f"👇 Chạm vào Tài khoản để xem số liệu & AI bắt bệnh:"
    )
    gui_hoac_sua_menu(cid, van_ban, nut, msg_id)


def hien_luong_2_bao_cao_tong(cid, msg_id=None):
    van_ban = (
        "📊 BÁO CÁO TỔNG & AI BẮT BỆNH (4 TÀI KHOẢN)\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Chọn khung thời gian để xuất báo cáo thực chiến và tự động đồng bộ vào Google Sheet:"
    )
    nut = tao_khung_thoi_gian_chuan("QuickReport", None, "REPORT")
    nut.append([
        {"text": "📥 Điền Cả Tháng Vào Sheet", "callback_data": "SYNC_SHEET|this_month"},
        {"text": "💰 Số Dư Các Cụm", "callback_data": "CHECK_BALANCE"},
    ])
    gui_hoac_sua_menu(cid, van_ban, nut, msg_id)


def hien_luong_3_ra_soat_ngan_sach(cid, msg_id=None):
    van_ban = (
        "💰 RÀ SOÁT NGÂN SÁCH (TÀI KHOẢN / CỤM / NHÓM)\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"Chọn khung thời gian hoặc mở Bảng Lịch để kiểm toán: Tổng chi phí = Chi phí QC + Thuế VAT ({THUE_VAT_FB}%):"
    )
    nut = tao_khung_thoi_gian_chuan("AUDIT", None, "AUDIT")
    nut.append([
        {"text": "📥 Điền Cả Tháng Vào Sheet", "callback_data": "SYNC_SHEET|this_month"},
        {"text": "💰 Số Dư Các Cụm (Sheet)", "callback_data": "CHECK_BALANCE"},
    ])
    gui_hoac_sua_menu(cid, van_ban, nut, msg_id)


def hien_luong_4_cong_no_va_cai_dat(cid, msg_id=None):
    global BO_NHO_BM
    BO_NHO_BM = quet_danh_sach_tai_khoan()
    tong_no = sum(acc["balance"] for acc in BO_NHO_BM.values() if acc.get("currency", "VND") == "VND")
    thue = tong_no * THUE_VAT_FB / 100.0
    lines = [
        "🏦 CÔNG NỢ, THẺ & ĐỒNG BỘ GOOGLE SHEET",
        f"🔥 Dư nợ QC (VND): {tien_vnd(tong_no)} + VAT ({THUE_VAT_FB}%): {tien_vnd(thue)}",
        f"💰 TỔNG CẦN THANH TOÁN (VND): {tien_vnd(tong_no + thue)}",
        "━━━━━━━━━━━━━━━━━━━━",
    ]
    for idx, acc in enumerate(BO_NHO_BM.values(), 1):
        don_vi = "đ" if acc.get("currency", "VND") == "VND" else f" {acc.get('currency')}"
        lines.append(f"{idx}. {acc['icon']} {acc['ten']}: Nợ {acc['balance']:,.0f}{don_vi} | Tổng tiêu: {acc['amount_spent']:,.0f}{don_vi} | {acc.get('status_text', '')}")
        for cb in canh_bao_tai_khoan(acc):
            lines.append(f"   ⚠️ {cb}")

    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("💡 Nạp tiền Cụm: `nap H 2tr`, `nap T 3tr` | Kiểm tra tiền Cụm: `sodu`, `sodu H`, `sodu T`")

    nut = [
        [{"text": "💰 Kiểm Tra Số Dư Từng Cụm (Sheet)", "callback_data": "CHECK_BALANCE"}],
        [{"text": "📥 Điền Cả Tháng Này Vào Sheet (1 -> Nay)", "callback_data": "SYNC_SHEET|this_month"}],
        [
            {"text": "📊 Đẩy Hôm Qua Lên Sheet", "callback_data": "SYNC_SHEET|yesterday"},
            {"text": "📊 Đẩy Hôm Nay Lên Sheet", "callback_data": "SYNC_SHEET|today"},
        ],
        [
            {"text": "✅ Ưu tiên Gemini" if AI_UU_TIEN == "gemini" else "✨ Ưu tiên Gemini", "callback_data": "SET_AI|gemini"},
            {"text": "✅ Ưu tiên ChatGPT" if AI_UU_TIEN == "chatgpt" else "🤖 Ưu tiên ChatGPT", "callback_data": "SET_AI|chatgpt"},
        ],
        [{"text": "🔄 Làm mới dữ liệu", "callback_data": "REFRESH_ALL"}],
    ]
    gui_hoac_sua_menu(cid, "\n".join(lines), nut, msg_id)


def hien_menu_chon_luong_cho_ngay_tuy_chinh(cid, msg_id=None):
    nhan_d = KY_TUY_CHINH[2] if KY_TUY_CHINH else "Ngày tùy chỉnh"
    nut = [
        [{"text": f"💰 1. Rà Soát Ngân Sách ({nhan_d})", "callback_data": "AUDIT|custom"}],
        [{"text": f"📥 2. Điền Kỳ [{nhan_d}] Vào Google Sheet", "callback_data": "SYNC_SHEET|custom"}],
        [{"text": f"📊 3. Báo Cáo Tổng + AI ({nhan_d})", "callback_data": "QuickReport|custom"}],
    ]
    gui_hoac_sua_menu(cid, f"📅 ĐÃ CHỌN KỲ: {nhan_d}\n━━━━━━━━━━━━━━━━━━━━\nChọn thao tác bạn muốn thực hiện:", nut, msg_id)


def hien_man_hinh_tai_khoan(cid, tk_idx, tg="today", msg_id=None, can_tai_lai=True):
    global BO_NHO_BM
    if not BO_NHO_BM:
        BO_NHO_BM = quet_danh_sach_tai_khoan()
    tk_info = BO_NHO_BM[tk_idx]
    du_lieu = tai_du_lieu_5_tang(tk_info["id"], tg, currency=tk_info.get("currency", "VND")) if (can_tai_lai or tk_idx not in BO_NHO_TK) else BO_NHO_TK[tk_idx]["data"]
    BO_NHO_TK[tk_idx] = {"tk_idx": tk_idx, "ten_tk": tk_info["ten"], "tg": tg, "data": du_lieu}

    tong_t = du_lieu["tong_tien_tk"]
    thue = tong_t * THUE_VAT_FB / 100.0
    canh_bao = canh_bao_tai_khoan(tk_info)
    if du_lieu.get("ds_camp_active_0_chi"):
        canh_bao.append(f"{len(du_lieu['ds_camp_active_0_chi'])} campaign đang bật nhưng 0 chi tiêu trong kỳ: "
                        + ", ".join(du_lieu["ds_camp_active_0_chi"][:3]))
    tom_tat = (
        f"💳 {tk_info['ten']} ({lay_nhan_ky_du_lieu(tg)})\n"
        f"📅 Kỳ: {nhan_ky_ngay(du_lieu['since_date'], du_lieu['until_date'])} | Cập nhật: {du_lieu['thoi_diem_cap_nhat']}\n"
        f"🔥 QC: {tien_vnd(tong_t)} | 🧾 VAT ({THUE_VAT_FB}%): +{tien_vnd(thue)} ➔ sau VAT {tien_vnd(tong_t + thue)}\n"
        f"💬 {du_lieu['tong_mess_tk']} mess | giá/mess QC {tien_vnd(gia_mess(tong_t, du_lieu['tong_mess_tk'], sau_vat=False))} | "
        f"sau VAT {tien_vnd(gia_mess(tong_t, du_lieu['tong_mess_tk']))} (KPI sau VAT {KPI_MESS:,}đ)\n"
        + ("⚠️ " + "\n⚠️ ".join(canh_bao) + "\n" if canh_bao else "")
        + f"\n{tao_bang_gom_cum_text(tk_info['ten'], du_lieu['cum_list'], tong_t)}"
    )
    nut = tao_khung_thoi_gian_chuan(f"TK|{tk_idx}", tg, f"TK_{tk_idx}")
    if du_lieu["so_camp_co_tieu_tien"] > 0:
        hang_c = []
        for c_gr in du_lieu["cum_list"]:
            hang_c.append({
                "text": f"📦 {c_gr['ten_cum']} ({dinh_dang_tien_gon(c_gr['chi_tieu'])}•{c_gr['tin_nhan']}m)",
                "callback_data": f"CUM|{tk_idx}|{c_gr['cum_idx']}",
            })
            if len(hang_c) == 2:
                nut.append(hang_c)
                hang_c = []
        if hang_c:
            nut.append(hang_c)

        nut.append([
            {"text": "✨ Gemini Bắt Bệnh TK Này", "callback_data": f"AI_TK|{tk_idx}|gemini"},
            {"text": "🤖 ChatGPT Bắt Bệnh TK Này", "callback_data": f"AI_TK|{tk_idx}|chatgpt"},
        ])
    nut.append([{"text": "💳 Đổi Tài Khoản", "callback_data": "MENU_ACCOUNTS"}])
    gui_hoac_sua_menu(cid, tom_tat, nut, msg_id)



def tong_hop_bm_tu_ket_qua(ket_qua_tk):
    """Gom kết quả từng tài khoản thành tổng BM (chỉ VND), theo cụm và campaign."""
    tong = {"spend": 0.0, "mess": 0, "cmt": 0, "cum": {}, "camps": [],
            "ngoai_te": [], "bat_thuong": [], "active_0_chi": 0}
    for tk_idx, tk_info in BO_NHO_BM.items():
        du_lieu = ket_qua_tk.get(tk_idx)
        if du_lieu is None:
            continue
        tong["bat_thuong"].extend(canh_bao_tai_khoan(tk_info))
        n0 = len(du_lieu.get("ds_camp_active_0_chi", []))
        if n0:
            tong["active_0_chi"] += n0
            tong["bat_thuong"].append(f"{tk_info['ten']}: {n0} campaign đang bật nhưng 0 chi tiêu trong kỳ")
        if tk_info.get("currency", "VND") != "VND":
            tong["ngoai_te"].append((tk_info, du_lieu["tong_tien_tk"], du_lieu["tong_mess_tk"]))
            continue
        tong["spend"] += du_lieu["tong_tien_tk"]
        tong["mess"] += du_lieu["tong_mess_tk"]
        tong["cmt"] += du_lieu.get("tong_cmt_tk", 0)
        for c_gr in du_lieu["cum_list"]:
            g = tong["cum"].setdefault(c_gr["ten_cum"], {"ten_cum": c_gr["ten_cum"], "chi_tieu": 0.0, "tin_nhan": 0, "binh_luan": 0})
            g["chi_tieu"] += c_gr["chi_tieu"]; g["tin_nhan"] += c_gr["tin_nhan"]; g["binh_luan"] += c_gr["binh_luan"]
        for camp in du_lieu["camps_list"]:
            tong["camps"].append({**camp, "ten_tk": tk_info["ten"]})
    return tong


def tai_tong_hop_bm(since_ymd, until_ymd):
    """Quét toàn BM một kỳ (dùng cache insights) để so sánh kỳ trước/TB7."""
    ket_qua_tk = {}
    with ThreadPoolExecutor(max_workers=6) as executor:
        f_map = {executor.submit(tai_du_lieu_5_tang, t["id"], "custom", since_ymd, until_ymd, True, t.get("currency", "VND")): idx
                 for idx, t in BO_NHO_BM.items()}
        for fut in as_completed(f_map):
            ket_qua_tk[f_map[fut]] = fut.result()
    return tong_hop_bm_tu_ket_qua(ket_qua_tk)


def dong_so_sanh_ky(nhan, hien, truoc, so_ngay_truoc=1):
    """Một dòng so sánh chi sau VAT/mess/giá mess sau VAT. truoc là tổng của so_ngay_truoc ngày -> quy về /ngày nếu >1."""
    if truoc is None:
        return f"• {nhan}: chưa lấy được dữ liệu so sánh"
    chi_h = chi_sau_vat(hien["spend"]); mess_h = hien["mess"]
    chi_t = chi_sau_vat(truoc["spend"]) / so_ngay_truoc
    mess_t = truoc["mess"] / so_ngay_truoc
    gia_h = gia_mess(hien["spend"], mess_h)
    gia_t = gia_mess(truoc["spend"], truoc["mess"])
    return (f"• {nhan}: chi sau VAT {dinh_dang_bien_dong(chi_h, chi_t)} | mess {dinh_dang_bien_dong(mess_h, mess_t)} | "
            f"giá/mess sau VAT {dinh_dang_bien_dong(gia_h, gia_t)}")


def xep_hang_cum(tong_hien, tong_tb7=None):
    """(cần xử lý xếp theo tiền vượt KPI, điểm sáng đạt KPI+đủ mẫu+ổn định TB7)."""
    cum_tb7 = (tong_tb7 or {}).get("cum", {})
    can_xu_ly, diem_sang = [], []
    for g in tong_hien["cum"].values():
        spend, mess = g["chi_tieu"], g["tin_nhan"]
        if not du_mau_ket_luan(spend, mess):
            continue
        vuot = tien_vuot_kpi(spend, mess)
        if vuot > 0:
            can_xu_ly.append({**g, "vuot_kpi": vuot})
        elif mess > 0 and gia_mess(spend, mess) <= KPI_MESS:
            g7 = cum_tb7.get(g["ten_cum"])
            on_dinh = bool(g7 and g7["tin_nhan"] >= MAU_TOI_THIEU_MESS
                           and gia_mess(g7["chi_tieu"], g7["tin_nhan"]) <= KPI_MESS)
            diem_sang.append({**g, "on_dinh_tb7": on_dinh})
    can_xu_ly.sort(key=lambda x: -x["vuot_kpi"])
    diem_sang.sort(key=lambda x: (not x["on_dinh_tb7"], -x["tin_nhan"]))
    return can_xu_ly, diem_sang


def dong_so_du_thap(tong_tb7, tong_hien=None):
    """Số dư cụm từ Sheet + chi TB/ngày (TB7 sau VAT, fallback kỳ hiện tại) -> còn mấy ngày."""
    du_lieu_sd = lay_du_lieu_so_du_sheet()
    if not du_lieu_sd:
        return ["• Số dư cụm: chưa đọc được từ Sheet"]
    lines = []
    for c in du_lieu_sd.get("clusters", []):
        ten = str(c.get("name", "")).upper()
        con_lai = float(c.get("conLai", 0) or 0)
        g7 = (tong_tb7 or {}).get("cum", {}).get(ten)
        if g7 and g7["chi_tieu"] > 0:
            chi_tb = chi_sau_vat(g7["chi_tieu"]) / 7
        elif tong_hien and tong_hien["cum"].get(ten, {}).get("chi_tieu", 0) > 0:
            chi_tb = chi_sau_vat(tong_hien["cum"][ten]["chi_tieu"])
        else:
            chi_tb = 0
        runway = dong_so_du_runway(con_lai, chi_tb)
        so_ngay, _, _ = tinh_so_ngay_con_lai(con_lai, chi_tb)
        if con_lai < 0 or (so_ngay is not None and so_ngay <= NGUONG_CANH_BAO_SO_DU_NGAY) or not runway:
            lines.append(f"• Cụm [{ten}]: còn {tien_vnd(con_lai)}" + (f", {runway}" if runway else " (chưa có chi TB để ước ngày)"))
    return lines or ["• Số dư cụm: tất cả còn trên ngưỡng cảnh báo 3 ngày"]


# ==============================================================================
# 6. BÁO CÁO ĐỊNH KỲ 8H SÁNG & BÁO CÁO TỔNG KÈM AI THỰC CHIẾN
# ==============================================================================

def chay_bao_cao_tu_dong(khoang_tg="yesterday", la_tu_dong_dinh_ky=False, since_date=None, until_date=None, nhan_tuy_chinh=None, msg_id=None):
    """Báo cáo: tin tổng Top 5 (tổng BM VND, so kỳ trước/TB7, tiền vượt KPI, điểm sáng,
    số dư theo ngày, bất thường, trạng thái Sheet) rồi từng tài khoản một tin kèm
    nhận xét AI kiểu cũ riêng tài khoản. Sheet lỗi vẫn gửi Telegram.
    Báo cáo 8h đồng bộ lại 3 ngày gần nhất; DONE do caller đánh dấu sau khi hàm này gửi xong toàn bộ."""
    global BO_NHO_BM
    BO_NHO_BM = quet_danh_sach_tai_khoan()
    if not (since_date and until_date):
        since_date, until_date = xac_dinh_khoang_ngay_tu_preset(khoang_tg)
    ten_ky = nhan_tuy_chinh or lay_nhan_ky_du_lieu(khoang_tg)
    tieu_de = (f"☀️ BÁO CÁO ADS 8H SÁNG ({ten_ky})" if la_tu_dong_dinh_ky
               else f"📊 BÁO CÁO TỔNG & AI THỰC CHIẾN ({ten_ky})")

    if la_tu_dong_dinh_ky:
        sync_since = (datetime.strptime(until_date, "%Y-%m-%d").date() - timedelta(days=2)).isoformat()
    else:
        sync_since = since_date

    ket_qua_tk = {}
    with ThreadPoolExecutor(max_workers=6) as executor:
        f_sheet = executor.submit(dong_bo_khoang_ngay_len_sheet, sync_since, until_date)
        f_map = {executor.submit(tai_du_lieu_5_tang, t["id"], khoang_tg, since_date, until_date, True, t.get("currency", "VND")): idx
                 for idx, t in BO_NHO_BM.items()}
        loi_tk = []
        for fut in as_completed(f_map):
            idx = f_map[fut]
            try:
                ket_qua_tk[idx] = fut.result()
            except Exception as e:
                loi_tk.append(f"{BO_NHO_BM[idx].get('ten', idx)}: {_che_secret(e)}")
        if loi_tk:
            raise LoiFB("Lỗi Facebook API ở tài khoản: " + " | ".join(loi_tk))
        try:
            ok_sheet, msg_sheet = f_sheet.result()
        except Exception as e:
            ok_sheet, msg_sheet = False, f"⚠️ Sheet chưa đồng bộ: {_che_secret(e)}"
    if not ok_sheet:
        msg_sheet = "📥 Sheet: CHƯA đồng bộ. " + msg_sheet

    tong_hien = tong_hop_bm_tu_ket_qua(ket_qua_tk)
    (truoc_since, truoc_until), (tb7_since, tb7_until), so_ngay_ky = khoang_ky_truoc(since_date, until_date)
    tong_truoc = tong_tb7 = None
    loi_so_sanh = ""
    if so_ngay_ky <= 31:
        try:
            tong_truoc = tai_tong_hop_bm(truoc_since, truoc_until)
            tong_tb7 = tai_tong_hop_bm(tb7_since, tb7_until)
        except Exception as e:
            loi_so_sanh = f"⚠️ Chưa lấy được dữ liệu so sánh kỳ trước/TB7: {_che_secret(e)}"
            log(loi_so_sanh)
    can_xu_ly, diem_sang = xep_hang_cum(tong_hien, tong_tb7)

    spend, mess = tong_hien["spend"], tong_hien["mess"]
    lines = [
        tieu_de,
        f"📅 Kỳ: {nhan_ky_ngay(since_date, until_date)} | Số tạm chốt lúc {lay_gio_viet_nam().strftime('%H:%M %d/%m/%Y')}",
        "━━━━━━━━━━━━━━━━━━━━",
        "🏦 TỔNG BM (VND)",
        f"• QC {tien_vnd(spend)} + VAT {tien_vnd(spend * THUE_VAT_FB / 100.0)} ➔ sau VAT {tien_vnd(chi_sau_vat(spend))}",
        f"• {mess:,} mess | giá/mess QC {tien_vnd(gia_mess(spend, mess, sau_vat=False))} | sau VAT {tien_vnd(gia_mess(spend, mess))} "
        f"(KPI sau VAT {KPI_MESS:,}đ) | {tong_hien['cmt']:,} cmt | vượt KPI tổng {tien_vnd(tien_vuot_kpi(spend, mess))}",
    ]
    if tong_truoc is not None:
        # Kỳ hiện tại quy về /ngày khi kỳ >1 ngày để so công bằng với TB7/ngày.
        hien_ngay = {"spend": spend / so_ngay_ky, "mess": mess / so_ngay_ky}
        lines.append(dong_so_sanh_ky("So kỳ trước", hien_ngay, {"spend": tong_truoc["spend"] / so_ngay_ky, "mess": tong_truoc["mess"] / so_ngay_ky}))
        lines.append(dong_so_sanh_ky("So TB 7 ngày/ngày", hien_ngay, tong_tb7, so_ngay_truoc=7))
    elif loi_so_sanh:
        lines.append(loi_so_sanh)

    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("🔴 CẦN XỬ LÝ (theo tiền vượt KPI, đủ mẫu)")
    if can_xu_ly:
        for g in can_xu_ly[:5]:
            lines.append(f"• Cụm [{g['ten_cum']}]: sau VAT {tien_vnd(chi_sau_vat(g['chi_tieu']))}, {g['tin_nhan']} mess, "
                         f"giá/mess sau VAT {tien_vnd(gia_mess(g['chi_tieu'], g['tin_nhan']))}, vượt KPI {tien_vnd(g['vuot_kpi'])}")
    else:
        lines.append("• Không cụm nào vượt KPI ở mẫu đủ lớn.")
    lines.append("🟢 ĐIỂM SÁNG / ỨNG VIÊN TĂNG VỐN")
    if diem_sang:
        for g in diem_sang[:3]:
            on_dinh = ", ổn định TB7" if g["on_dinh_tb7"] else ""
            lines.append(f"• Cụm [{g['ten_cum']}]: {g['tin_nhan']} mess, giá/mess sau VAT {tien_vnd(gia_mess(g['chi_tieu'], g['tin_nhan']))}{on_dinh}")
    else:
        lines.append("• Chưa cụm nào đạt KPI với mẫu đủ lớn.")
    lines.append("💰 SỐ DƯ THẤP (theo ngày chạy còn lại)")
    lines.extend(dong_so_du_thap(tong_tb7, tong_hien))
    if tong_hien["bat_thuong"] or tong_hien["ngoai_te"]:
        lines.append("⚠️ BẤT THƯỜNG")
        lines.extend(f"• {x}" for x in tong_hien["bat_thuong"][:8])
        for tk_info, sp, ms in tong_hien["ngoai_te"]:
            lines.append(f"• {tk_info['ten']} ({tk_info.get('currency')}): chi {sp:,.2f} {tk_info.get('currency')}, {ms} mess — không cộng tổng VND")
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append(msg_sheet)
    lines.append(f"ℹ️ {DINH_NGHIA_MESS}. ⚪/chưa đủ mẫu: chi sau VAT < {MAU_TOI_THIEU_CHI_SAU_VAT:,}đ và mess < {MAU_TOI_THIEU_MESS}.")

    # Nhận xét AI kiểu cũ: riêng từng tài khoản (8h và báo cáo tay today/yesterday/custom).
    # Tin tổng Top 5 ở trên không kèm AI toàn BM nữa; mỗi tài khoản VND có chi tiêu
    # nhận một tin riêng gồm số liệu + bảng cụm + AI bắt bệnh riêng tài khoản đó.
    ds_tk_co_chi = [idx for idx in BO_NHO_BM
                    if BO_NHO_BM[idx].get("currency", "VND") == "VND"
                    and ket_qua_tk[idx]["tong_tien_tk"] > 0]
    ds_tk_0_chi = [BO_NHO_BM[idx]["ten"] for idx in BO_NHO_BM
                   if BO_NHO_BM[idx].get("currency", "VND") == "VND"
                   and ket_qua_tk[idx]["tong_tien_tk"] <= 0]
    if ds_tk_0_chi:
        lines.append("• Tài khoản 0 chi tiêu trong kỳ: " + ", ".join(ds_tk_0_chi))
    if ds_tk_co_chi:
        lines.append(f"👇 Nhận xét AI riêng từng tài khoản ({len(ds_tk_co_chi)} tài khoản) ở các tin tiếp theo.")

    nut = [
        [{"text": "💳 Chi Tiết Tài Khoản", "callback_data": "MENU_ACCOUNTS"},
         {"text": "💰 Rà Soát Ngân Sách", "callback_data": "MENU_AUDIT"}],
        [{"text": "💰 Số Dư Các Cụm", "callback_data": "CHECK_BALANCE"},
         {"text": "📊 Báo Cáo Tổng", "callback_data": "MENU_REPORT"}],
    ]

    def _gui_phan(khoa_phan, van_ban, nut_phan=None, msg_id_phan=None):
        # Retry báo cáo 8h trong cùng phiên: phần đã gửi thành công không gửi lại.
        khoa = (since_date, until_date, khoa_phan)
        if la_tu_dong_dinh_ky and khoa in PHAN_BAO_CAO_DA_GUI:
            return
        if la_tu_dong_dinh_ky:
            gui_hoac_sua_menu(CHAT_ID, van_ban, nut_phan, giu_co_dinh=True)
        elif msg_id_phan:
            gui_hoac_sua_menu(CHAT_ID, van_ban, nut_phan, msg_id_phan)
        else:
            gui_hoac_sua_menu(CHAT_ID, van_ban, nut_phan, giu_co_dinh=True)
        if la_tu_dong_dinh_ky:
            PHAN_BAO_CAO_DA_GUI.add(khoa)

    # Tin tổng mở đầu; nút bấm để ở tin cuối cùng (tin tài khoản cuối hoặc tin tổng nếu không có).
    _gui_phan("tong", "\n".join(lines),
              nut_phan=None if ds_tk_co_chi else nut,
              msg_id_phan=None if la_tu_dong_dinh_ky else msg_id)

    for thu_tu, idx in enumerate(ds_tk_co_chi, 1):
        if la_tu_dong_dinh_ky and (since_date, until_date, f"tk:{idx}") in PHAN_BAO_CAO_DA_GUI:
            continue  # retry: đã gửi tin tài khoản này, không gọi AI lại
        tk_info, du_lieu = BO_NHO_BM[idx], ket_qua_tk[idx]
        tong_qc, tong_mess = du_lieu["tong_tien_tk"], du_lieu["tong_mess_tk"]
        canh_bao = canh_bao_tai_khoan(tk_info)
        if du_lieu.get("ds_camp_active_0_chi"):
            canh_bao.append(f"{len(du_lieu['ds_camp_active_0_chi'])} campaign đang bật nhưng 0 chi tiêu trong kỳ: "
                            + ", ".join(du_lieu["ds_camp_active_0_chi"][:3]))
        mo_dau = (
            f"{tieu_de}\n"
            f"💳 TK {thu_tu}/{len(ds_tk_co_chi)}: {tk_info['ten']}\n"
            f"📅 Kỳ: {nhan_ky_ngay(since_date, until_date)}\n"
            f"🔥 Chi phí QC: {tien_vnd(tong_qc)} | 🧾 Thuế ({THUE_VAT_FB}%): +{tien_vnd(tong_qc * THUE_VAT_FB / 100.0)}\n"
            f"💰 TỔNG SAU VAT: {tien_vnd(chi_sau_vat(tong_qc))} | 💬 {tong_mess} mess "
            f"(giá/mess QC {tien_vnd(gia_mess(tong_qc, tong_mess, sau_vat=False))} | "
            f"sau VAT {tien_vnd(gia_mess(tong_qc, tong_mess))}, KPI sau VAT {KPI_MESS:,}đ, "
            f"vượt KPI {tien_vnd(tien_vuot_kpi(tong_qc, tong_mess))})\n"
            + ("⚠️ " + "\n⚠️ ".join(canh_bao) + "\n" if canh_bao else "")
        )
        bang_gon = tao_bang_gom_cum_text(tk_info["ten"], du_lieu["cum_list"], tong_qc)
        try:
            nhan_xet_tk = gemini_danh_gia_chuyen_sau(
                f"{tk_info['ten']} ({ten_ky})", tao_du_lieu_3_tang_cho_ai(du_lieu))
            if not nhan_xet_tk or "Không kết nối được AI" in nhan_xet_tk:
                nhan_xet_tk = "⚠️ AI chưa nhận xét được cho tài khoản này (không kết nối được AI)."
        except Exception as e:
            log(f"AI nhận xét lỗi ở tài khoản {tk_info['ten']}: {_che_secret(e)}")
            nhan_xet_tk = "⚠️ AI chưa nhận xét được cho tài khoản này."
        _gui_phan(f"tk:{idx}", mo_dau + "\n" + bang_gon + "\n\n" + nhan_xet_tk,
                  nut_phan=nut if thu_tu == len(ds_tk_co_chi) else None)


def da_bao_cao_xuyen_phien(ma_ngay_gio):
    if ma_ngay_gio in DA_BAO_CAO_TRONG_PHIEN:
        return True
    try:
        r = HTTP.get(f"https://api.telegram.org/bot{TELE_TOKEN}/getMyShortDescription", timeout=5).json()
        if f"[DONE:{ma_ngay_gio}]" in r.get("result", {}).get("short_description", ""):
            DA_BAO_CAO_TRONG_PHIEN.add(ma_ngay_gio)
            return True
    except Exception:
        pass
    return False


def danh_dau_da_bao_cao_xuyen_phien(ma_ngay_gio):
    DA_BAO_CAO_TRONG_PHIEN.add(ma_ngay_gio)
    try:
        HTTP.post(
            f"https://api.telegram.org/bot{TELE_TOKEN}/setMyShortDescription",
            json={"short_description": f"Trợ lý Ads 24/7 [DONE:{ma_ngay_gio}]"},
            timeout=5,
        )
    except Exception:
        pass


_LAN_THU_BAO_CAO_CUOI = {}


def kiem_tra_den_gio_bao_cao_tu_dong():
    now_vn = lay_gio_viet_nam()
    ma_ngay_gio = now_vn.strftime("%Y-%m-%d_%H")
    if now_vn.hour == GIO_BAO_CAO_SANG and now_vn.minute <= 20:
        if da_bao_cao_xuyen_phien(ma_ngay_gio):
            return
        lan_cuoi = _LAN_THU_BAO_CAO_CUOI.get(ma_ngay_gio, 0)
        if time.time() - lan_cuoi < 300:
            return
        _LAN_THU_BAO_CAO_CUOI[ma_ngay_gio] = time.time()
        try:
            chay_bao_cao_tu_dong("yesterday", la_tu_dong_dinh_ky=True)
        except Exception as e:
            log(f"Báo cáo 8h thất bại, sẽ thử lại sau 5 phút: {_che_secret(e)}")
            gui_canh_bao_telegram(f"⚠️ Báo cáo 8h sáng chưa gửi được: {_che_secret(e)}\nBot sẽ thử lại trong khung 8:00-8:20.")
            return
        danh_dau_da_bao_cao_xuyen_phien(ma_ngay_gio)
        log(f"Đã gửi báo cáo 8h và đánh dấu DONE {ma_ngay_gio}.")


def xu_ly_ket_qua_chon_lich(cid, msg_id, target):
    since_d, until_d, nhan_d = KY_TUY_CHINH
    if target == "AUDIT":
        gui_hoac_sua_menu(cid, f"⏳ Đang rà soát ngân sách [{nhan_d}]...", None, msg_id)
        bc, nut = rà_soat_chi_tieu_bm("custom", since_d, until_d, nhan_d)
        gui_hoac_sua_menu(cid, bc, nut, msg_id)
    elif target == "REPORT":
        gui_hoac_sua_menu(cid, f"⏳ Đang xuất Báo Cáo Tổng & đồng bộ Sheet [{nhan_d}]...", None, msg_id)
        chay_bao_cao_tu_dong("custom", False, since_d, until_d, nhan_d, msg_id=msg_id)
    elif target.startswith("TK_"):
        tk_idx = target.split("_")[1]
        hien_man_hinh_tai_khoan(cid, tk_idx, "custom", msg_id)
    else:
        hien_menu_chon_luong_cho_ngay_tuy_chinh(cid, msg_id)


# ==============================================================================
# 7. VÒNG LẶP TRỰC CHIẾN 24/7 SIÊU TỐC
# ==============================================================================
def xu_ly_mot_update(update):
    global AI_UU_TIEN, KY_TUY_CHINH

    log(f"Nhận update_id={update.get('update_id')}")
    if "message" in update and "text" in update["message"]:
        msg_obj = update["message"]
        cid = msg_obj["chat"]["id"]
        if str(cid) != str(CHAT_ID):
            return
        user_msg_id = msg_obj["message_id"]
        text_raw = msg_obj["text"].strip()
        text_in = text_raw.lower()

        xoa_tin_nhan_an_toan(cid, user_msg_id)
        active_mid = DASHBOARD_MSG_ID.get(str(cid))

        if text_in in ["/start", "/menu", "menu"]:
            gui_ban_phim_co_dinh(cid)

        # 1. KIỂM TRA LỆNH XEM SỐ DƯ TỪNG CỤM (VD: /sodu, sodu, sodu H, sodu T)
        lenh_sodu = phan_tich_lenh_kiem_tra_so_du(text_raw)
        if lenh_sodu:
            gui_hoac_sua_menu(cid, "⏳ Đang đọc bảng Thống Kê Ngân Sách từng Cụm từ Google Sheet...", None, active_mid)
            van_ban_sd, nut_sd = xem_so_du_cac_cum_tren_sheet(
                lenh_sodu["month"], lenh_sodu["year"], lenh_sodu["cluster"]
            )
            gui_hoac_sua_menu(cid, van_ban_sd, nut_sd, DASHBOARD_MSG_ID.get(str(cid)))
            return
        # 2. KIỂM TRA LỆNH NẠP TIỀN CHO CỤM (VD: nap H 2tr, nap T 3tr)
        lenh_nap = phan_tich_lenh_nap_tien(text_raw)
        if lenh_nap and "error" not in lenh_nap:
            lenh_nap["request_id"] = f"tg-{cid}-{update.get('update_id')}"
        if lenh_nap:
            nut_back_nap = [
                [{"text": "💰 Xem Số Dư Tất Cả Các Cụm", "callback_data": "CHECK_BALANCE"}],
                [{"text": "💰 Về Rà Soát Ngân Sách", "callback_data": "MENU_AUDIT"}],
            ]
            if "error" in lenh_nap:
                gui_hoac_sua_menu(cid, lenh_nap["error"], nut_back_nap, active_mid)
            else:
                gui_hoac_sua_menu(
                    cid,
                    f"⏳ Đang nạp {lenh_nap['amount']:,}đ vào Cụm [{lenh_nap['cluster']}] và cộng sang Tab Tổng...",
                    None,
                    active_mid,
                )
                _, msg_kq_nap = day_lenh_nap_tien_len_sheet(lenh_nap)
                gui_hoac_sua_menu(cid, msg_kq_nap, nut_back_nap, DASHBOARD_MSG_ID.get(str(cid)))
            return
        # 3. KIỂM TRA NGÀY TÙY CHỈNH
        kq_ngay = phan_tich_ngay_tuy_chinh(text_raw)
        if kq_ngay:
            KY_TUY_CHINH = kq_ngay
            hien_menu_chon_luong_cho_ngay_tuy_chinh(cid, active_mid)
            return
        # 4. CÁC LUỒNG MENU CHÍNH
        if text_in in ["/start", "/menu", "menu", "💳 danh sách tài khoản"]:
            hien_luong_1_ds_tai_khoan(cid, active_mid)
        elif text_in in ["/baocao", "📊 báo cáo tổng (4 tk)"]:
            hien_luong_2_bao_cao_tong(cid, active_mid)
        elif text_in in ["/rasoat", "💰 rà soát ngân sách"]:
            hien_luong_3_ra_soat_ngan_sach(cid, active_mid)
        elif text_in in ["/congno", "🏦 công nợ & cài đặt"]:
            hien_luong_4_cong_no_va_cai_dat(cid, active_mid)
        elif text_in in ["/sheet"]:
            s_d, u_d = xac_dinh_khoang_ngay_tu_preset("this_month")
            gui_hoac_sua_menu(cid, f"⏳ Đang đồng bộ đa luồng ({s_d} ➔ {u_d}) vào Google Sheet...", None, active_mid)
            _, msg_sh = dong_bo_khoang_ngay_len_sheet(s_d, u_d)
            nut_sh = [
                [{"text": "💰 Xem Số Dư Các Cụm", "callback_data": "CHECK_BALANCE"}],
                [{"text": "💰 Về Rà Soát Ngân Sách", "callback_data": "MENU_AUDIT"}],
            ]
            gui_hoac_sua_menu(cid, msg_sh, nut_sh, DASHBOARD_MSG_ID.get(str(cid)))
        elif text_in in ["/lich"]:
            TRANG_THAI_LICH[cid] = {"start": None}
            hien_bang_lich(cid, active_mid, target="CUSTOM_HUB")
        else:
            gui_ban_phim_co_dinh(cid)
            hien_luong_1_ds_tai_khoan(cid, active_mid)

    elif "callback_query" in update:
        cb = update["callback_query"]
        cid = cb["message"]["chat"]["id"]
        if str(cid) != str(CHAT_ID):
            return
        msg_id = cb["message"]["message_id"]
        DASHBOARD_MSG_ID[str(cid)] = msg_id
        parts = cb["data"].strip().split("|")
        lenh = parts[0]

        try:
            HTTP.post(
                f"https://api.telegram.org/bot{TELE_TOKEN}/answerCallbackQuery",
                json={"callback_query_id": cb["id"]},
                timeout=3,
            )
        except Exception:
            pass

        if lenh == "CAL_IGNORE":
            return
        elif lenh == "CHECK_BALANCE":
            now_vn = lay_gio_viet_nam()
            m_b = int(parts[1]) if len(parts) > 1 else now_vn.month
            y_b = int(parts[2]) if len(parts) > 2 else now_vn.year
            gui_hoac_sua_menu(cid, f"⏳ Đang đọc Số dư Ngân sách các Cụm (Tháng {m_b:02d}/{y_b})...", None, msg_id)
            van_ban_sd, nut_sd = xem_so_du_cac_cum_tren_sheet(m_b, y_b)
            gui_hoac_sua_menu(cid, van_ban_sd, nut_sd, msg_id)

        elif lenh == "SODU_CUM":
            ten_c, m_b, y_b = parts[1], int(parts[2]), int(parts[3])
            gui_hoac_sua_menu(cid, f"⏳ Đang đọc chi tiết Cụm [{ten_c}]...", None, msg_id)
            van_ban_sd, nut_sd = xem_so_du_cac_cum_tren_sheet(m_b, y_b, cluster=ten_c)
            gui_hoac_sua_menu(cid, van_ban_sd, nut_sd, msg_id)

        elif lenh == "SET_AI":
            AI_UU_TIEN = parts[1]
            hien_luong_4_cong_no_va_cai_dat(cid, msg_id)
        elif lenh == "REFRESH_ALL":
            xoa_sach_cache()
            hien_luong_1_ds_tai_khoan(cid, msg_id)
        elif lenh == "CAL_OPEN":
            TRANG_THAI_LICH[cid] = {"start": None}
            hien_bang_lich(cid, msg_id, parts[1])
        elif lenh == "CAL_NAV":
            hien_bang_lich(cid, msg_id, parts[1], int(parts[2]), int(parts[3]))
        elif lenh == "CAL_RESET":
            TRANG_THAI_LICH[cid] = {"start": None}
            hien_bang_lich(cid, msg_id, parts[1], int(parts[2]), int(parts[3]))
        elif lenh == "CAL_SINGLE":
            KY_TUY_CHINH = (parts[2], parts[2], f"Ngày {datetime.strptime(parts[2], '%Y-%m-%d').strftime('%d/%m/%Y')}")
            TRANG_THAI_LICH[cid] = {"start": None}
            xu_ly_ket_qua_chon_lich(cid, msg_id, parts[1])
        elif lenh == "CAL_DAY":
            st = TRANG_THAI_LICH.setdefault(cid, {})
            if not st.get("start"):
                st["start"] = parts[2]
                dt = datetime.strptime(parts[2], "%Y-%m-%d")
                hien_bang_lich(cid, msg_id, parts[1], dt.year, dt.month)
            else:
                dt1, dt2 = sorted([datetime.strptime(st["start"], "%Y-%m-%d"), datetime.strptime(parts[2], "%Y-%m-%d")])
                KY_TUY_CHINH = (
                    dt1.strftime("%Y-%m-%d"),
                    dt2.strftime("%Y-%m-%d"),
                    f"{dt1.strftime('%d/%m/%Y')} - {dt2.strftime('%d/%m/%Y')}",
                )
                st["start"] = None
                xu_ly_ket_qua_chon_lich(cid, msg_id, parts[1])

        elif lenh in ["HOME", "MENU_ACCOUNTS"]:
            hien_luong_1_ds_tai_khoan(cid, msg_id)
        elif lenh == "MENU_REPORT":
            hien_luong_2_bao_cao_tong(cid, msg_id)
        elif lenh == "MENU_AUDIT":
            hien_luong_3_ra_soat_ngan_sach(cid, msg_id)
        elif lenh == "AUDIT":
            che_do_a = parts[1]
            ten_ky_a = lay_nhan_ky_du_lieu(che_do_a)
            gui_hoac_sua_menu(cid, f"⏳ Đang rà soát đa luồng [{ten_ky_a}]...", None, msg_id)
            if che_do_a == "custom" and KY_TUY_CHINH:
                bc, nut = rà_soat_chi_tieu_bm("custom", KY_TUY_CHINH[0], KY_TUY_CHINH[1], ten_ky_a)
            else:
                bc, nut = rà_soat_chi_tieu_bm(che_do_a, nhan_hien_thi=ten_ky_a)
            gui_hoac_sua_menu(cid, bc, nut, msg_id)

        elif lenh == "AUDIT_TK":
            van_ban_nhom, nut_nhom = tao_bang_chi_tiet_nhom_audit(parts[1])
            gui_hoac_sua_menu(cid, van_ban_nhom, nut_nhom, msg_id)

        elif lenh == "AI_AUDIT":
            tk_idx = parts[1]
            chon_ai = parts[2] if len(parts) > 2 else None
            if tk_idx not in BO_NHO_AUDIT:
                hien_luong_3_ra_soat_ngan_sach(cid, msg_id)
                return
            info_a = BO_NHO_AUDIT[tk_idx]
            van_ban_nhom, nut_nhom = tao_bang_chi_tiet_nhom_audit(tk_idx)
            gui_hoac_sua_menu(cid, van_ban_nhom + "\n\n⏳ AI đang bóc tách số liệu từng Nhóm...", None, msg_id)
            du_lieu_3_tang = tao_du_lieu_3_tang_cho_ai(info_a["data"])
            nhan_xet = gemini_danh_gia_chuyen_sau(f"{info_a['ten_tk']} ({info_a['nhan_hien_thi']})", du_lieu_3_tang, chon_ai=chon_ai)
            gui_hoac_sua_menu(cid, van_ban_nhom + "\n\n" + nhan_xet, nut_nhom, msg_id)

        elif lenh == "AI_ALL_AUDIT":
            che_do_a = parts[1]
            ten_ky_a = lay_nhan_ky_du_lieu(che_do_a)
            gui_hoac_sua_menu(cid, f"⏳ AI đang tổng hợp & bắt bệnh toàn bộ BM ({ten_ky_a})...", None, msg_id)
            ds_text_ai = []
            for tk_idx, info_a in BO_NHO_AUDIT.items():
                ds_text_ai.append(f"=== TK: {info_a['ten_tk']} ===\n" + tao_du_lieu_3_tang_cho_ai(info_a["data"]))
            nhan_xet_all = gemini_danh_gia_chuyen_sau(f"Toàn bộ BM ({ten_ky_a})", "\n\n".join(ds_text_ai))
            nut_back = [
                [
                    {"text": "✨ Đổi sang Gemini", "callback_data": f"AI_ALL_AUDIT_MODEL|{che_do_a}|gemini"},
                    {"text": "🤖 Đổi sang ChatGPT", "callback_data": f"AI_ALL_AUDIT_MODEL|{che_do_a}|chatgpt"},
                ],
                [{"text": f"⬅️ Quay lại Bảng Rà Soát ({ten_ky_a})", "callback_data": f"AUDIT|{che_do_a}"}],
            ]
            gui_hoac_sua_menu(cid, nhan_xet_all, nut_back, msg_id)

        elif lenh == "AI_ALL_AUDIT_MODEL":
            che_do_a, chon_ai = parts[1], parts[2]
            ten_ky_a = lay_nhan_ky_du_lieu(che_do_a)
            gui_hoac_sua_menu(cid, f"⏳ Đang chuyển sang {chon_ai.upper()} phân tích toàn BM ({ten_ky_a})...", None, msg_id)
            ds_text_ai = [f"=== TK: {info_a['ten_tk']} ===\n" + tao_du_lieu_3_tang_cho_ai(info_a["data"]) for info_a in BO_NHO_AUDIT.values()]
            nhan_xet_all = gemini_danh_gia_chuyen_sau(f"Toàn bộ BM ({ten_ky_a})", "\n\n".join(ds_text_ai), chon_ai=chon_ai)
            nut_back = [
                [
                    {"text": "✨ Đổi sang Gemini", "callback_data": f"AI_ALL_AUDIT_MODEL|{che_do_a}|gemini"},
                    {"text": "🤖 Đổi sang ChatGPT", "callback_data": f"AI_ALL_AUDIT_MODEL|{che_do_a}|chatgpt"},
                ],
                [{"text": f"⬅️ Quay lại Bảng Rà Soát ({ten_ky_a})", "callback_data": f"AUDIT|{che_do_a}"}],
            ]
            gui_hoac_sua_menu(cid, nhan_xet_all, nut_back, msg_id)

        elif lenh == "AI_TK":
            tk_idx = parts[1]
            chon_ai = parts[2] if len(parts) > 2 else None
            if tk_idx not in BO_NHO_TK:
                hien_man_hinh_tai_khoan(cid, tk_idx, "today", msg_id)
                return
            tk_cache = BO_NHO_TK[tk_idx]
            ten_ky_tk = lay_nhan_ky_du_lieu(tk_cache["tg"])
            gui_hoac_sua_menu(cid, f"⏳ AI đang bắt bệnh thực chiến cho {tk_cache['ten_tk']} ({ten_ky_tk})...", None, msg_id)
            du_lieu_3_tang = tao_du_lieu_3_tang_cho_ai(tk_cache["data"])
            nhan_xet = gemini_danh_gia_chuyen_sau(f"{tk_cache['ten_tk']} ({ten_ky_tk})", du_lieu_3_tang, chon_ai=chon_ai)
            nut_back = [
                [
                    {"text": "✨ Đổi sang Gemini", "callback_data": f"AI_TK|{tk_idx}|gemini"},
                    {"text": "🤖 Đổi sang ChatGPT", "callback_data": f"AI_TK|{tk_idx}|chatgpt"},
                ],
                [{"text": "⬅️ Quay lại Tài khoản", "callback_data": f"TK|{tk_idx}|{tk_cache['tg']}"}],
            ]
            gui_hoac_sua_menu(cid, nhan_xet, nut_back, msg_id)

        elif lenh == "SYNC_SHEET":
            che_do_s = parts[1]
            s_d, u_d = xac_dinh_khoang_ngay_tu_preset(che_do_s)
            gui_hoac_sua_menu(cid, f"⏳ Đang đồng bộ đa luồng ({s_d} ➔ {u_d}) vào Google Sheet...", None, msg_id)
            _, msg_sh = dong_bo_khoang_ngay_len_sheet(s_d, u_d)
            nut_sh = [
                [{"text": "💰 Xem Số Dư Các Cụm", "callback_data": "CHECK_BALANCE"}],
                [{"text": "💰 Về Rà Soát Ngân Sách", "callback_data": "MENU_AUDIT"}],
            ]
            gui_hoac_sua_menu(cid, msg_sh, nut_sh, msg_id)

        elif lenh == "QuickReport":
            ky_bc = parts[1]
            gui_hoac_sua_menu(cid, "⏳ Đang quét đa luồng Báo Cáo Tổng & đồng bộ Google Sheet...", None, msg_id)
            chay_bao_cao_tu_dong(ky_bc, la_tu_dong_dinh_ky=False, msg_id=msg_id)

        elif lenh == "TK":
            hien_man_hinh_tai_khoan(cid, parts[1], parts[2], msg_id)

        elif lenh == "CUM":
            tk_idx, cum_idx = parts[1], parts[2]
            if tk_idx not in BO_NHO_TK:
                hien_man_hinh_tai_khoan(cid, tk_idx, "today", msg_id)
                return
            tk_cache = BO_NHO_TK[tk_idx]
            c_group = tk_cache["data"]["cum_list"][int(cum_idx)]
            gui_hoac_sua_menu(
                cid,
                tao_bang_so_sanh_text(f"CỤM [{c_group['ten_cum']}] ({tk_cache['ten_tk']})", c_group["ds_camps"], c_group["chi_tieu"]),
                [[{"text": "⬅️ Về Tài khoản", "callback_data": f"TK|{tk_idx}|{tk_cache['tg']}"}]],
                msg_id,
            )



def xu_ly_cac_update(updates, offset, ham_xu_ly=None):
    """Xử lý từng update riêng: một update lỗi không bỏ cả batch.

    Offset chỉ xác nhận sau khi update đã xử lý xong, hoặc đã báo lỗi
    cho người dùng (tránh kẹt vô hạn ở một update độc)."""
    ham = ham_xu_ly or xu_ly_mot_update
    for update in updates or []:
        uid = update.get("update_id")
        try:
            ham(update)
        except Exception as e:
            log(f"Lỗi xử lý update_id={uid}: {_che_secret(e)}")
            gui_canh_bao_telegram(f"⚠️ Bot gặp lỗi khi xử lý lệnh: {_che_secret(e)}")
        finally:
            if isinstance(uid, int):
                offset = max(offset, uid + 1)
    return offset


def chay_vong_lap_truc_chien_247(offset_ban_dau=0):
    offset = offset_ban_dau
    thoi_diem_bat_dau = time.time()
    heartbeat_cuoi = 0.0
    loi_lien_tiep = 0
    log("🟢 Bot đang trực chiến 24/7 (Chuẩn Cụm T & H)...")

    while time.time() - thoi_diem_bat_dau < THOI_GIAN_DUY_TRI_PHIEN:
        if time.time() - heartbeat_cuoi >= 300:
            heartbeat_cuoi = time.time()
            log(f"Heartbeat: bot còn sống, offset={offset}, đã chạy {int(time.time() - thoi_diem_bat_dau)}s.")
        try:
            kiem_tra_den_gio_bao_cao_tu_dong()
        except Exception as e:
            log(f"Lỗi kiểm tra giờ báo cáo: {_che_secret(e)}")
        try:
            r = HTTP.get(
                f"https://api.telegram.org/bot{TELE_TOKEN}/getUpdates",
                params={"offset": offset, "timeout": 20},
                timeout=25,
            )
            try:
                res = r.json()
            except ValueError:
                res = {}
            if not res.get("ok"):
                code = res.get("error_code") or r.status_code
                retry_after = ((res.get("parameters") or {}).get("retry_after")
                               or r.headers.get("Retry-After"))
                cho = _thoi_gian_cho_backoff(loi_lien_tiep, retry_after)
                log(f"getUpdates lỗi mã {code}: {res.get('description', '')} — chờ {cho:.0f}s rồi thử lại.")
                loi_lien_tiep += 1
                time.sleep(cho)
                continue
            loi_lien_tiep = 0
            offset = xu_ly_cac_update(res.get("result", []), offset)
        except requests.RequestException as e:
            cho = _thoi_gian_cho_backoff(loi_lien_tiep)
            log(f"Lỗi mạng getUpdates: {_che_secret(e)} — chờ {cho:.0f}s rồi thử lại.")
            loi_lien_tiep += 1
            time.sleep(cho)
        except Exception as e:
            cho = _thoi_gian_cho_backoff(loi_lien_tiep)
            log(f"Lỗi vòng lặp: {_che_secret(e)} — chờ {cho:.0f}s rồi thử lại.")
            loi_lien_tiep += 1
            time.sleep(cho)
    log("Hết phiên duy trì, bot dừng để phiên kế tiếp thay thế.")


def khoi_dong():
    """Khởi tạo không nuốt lệnh chờ; lỗi cấu hình/token báo rõ, vẫn vào polling."""
    thieu = [ten for ten, val in (("FB_ACCESS_TOKEN", FB_TOKEN),
                                  ("TELEGRAM_BOT_TOKEN", TELE_TOKEN),
                                  ("TELEGRAM_CHAT_ID", CHAT_ID)) if not val]
    if thieu:
        log(f"Thiếu biến môi trường bắt buộc: {', '.join(thieu)}")
        if TELE_TOKEN and CHAT_ID:
            gui_canh_bao_telegram(f"⚠️ Bot thiếu cấu hình: {', '.join(thieu)}. Kiểm tra GitHub Secrets.")
    if not TELE_TOKEN:
        log("Không có TELEGRAM_BOT_TOKEN, không thể polling Telegram.")
        return False
    try:
        cai_dat_menu_lenh_telegram()
    except Exception as e:
        log(f"Không cài được menu Telegram (bỏ qua): {_che_secret(e)}")
    kiem_tra_han_fb_token()
    if os.environ.get("EVENT_NAME") == "workflow_dispatch":
        che_do_input = (os.environ.get("CHE_DO_INPUT") or "menu").strip().lower()
        try:
            gui_ban_phim_co_dinh(CHAT_ID)
            if che_do_input in ("today", "yesterday"):
                chay_bao_cao_tu_dong(che_do_input, la_tu_dong_dinh_ky=False)
            else:
                hien_luong_1_ds_tai_khoan(CHAT_ID)
        except Exception as e:
            log(f"Lỗi khởi tạo màn hình tài khoản: {_che_secret(e)}")
            gui_canh_bao_telegram(f"⚠️ Bot khởi động nhưng chưa đọc được dữ liệu Facebook: {_che_secret(e)}\nBot vẫn đang chờ lệnh, hãy kiểm tra FB_ACCESS_TOKEN.")
    return True


if __name__ == "__main__":
    if khoi_dong():
        chay_vong_lap_truc_chien_247(0)
