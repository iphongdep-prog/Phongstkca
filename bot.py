import base64
import asyncio
import contextvars
import functools
import html as _html
import io
import ipaddress
import json
import logging
import os
import random
import re
import secrets
import signal
import string
import time
import threading
import urllib.request
import urllib.parse
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timedelta

import pytz
from dotenv import load_dotenv
from flask import Flask, request, jsonify
from flask_cors import CORS
from PIL import Image, ImageDraw, ImageFont
from psycopg.rows import tuple_row
from psycopg_pool import ConnectionPool

load_dotenv()

from telegram import (  # noqa: E402
    Bot,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
    WebAppInfo,
)
from telegram.ext import (  # noqa: E402
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)
from telegram.error import InvalidToken, NetworkError, RetryAfter, TelegramError, TimedOut  # noqa: E402

# ============================================================
# 1b. HẠ TẦNG ĐA BOT (BOT MẸ + NHIỀU BOT CON TRONG CÙNG 1 TIẾN TRÌNH)
#
# Nguyên tắc cô lập dữ liệu:
#   • Mỗi bot con có 1 SCHEMA PostgreSQL riêng (bot_<id>) -> bảng users, code_stock,
#     transactions, settings... hoàn toàn tách biệt. Lệnh reset/wipe/zerobal... của bot
#     này chỉ tác động bot đó.
#   • Mỗi bot con có BỘ NHỚ RAM riêng (anti-spam, captcha, trạng thái nhập của admin...).
#   • Mỗi bot con có cấu hình riêng (admin chính = chủ bot, giá code, link game...).
#   • "Bot đang xử lý" được lưu trong ContextVar CUR, nên toàn bộ code cũ
#     (db_query, ADMIN_IDS, cur_code_price()...) tự động trỏ đúng bot mà không phải sửa từng chỗ.
# ============================================================
MOTHER_SCHEMA = "mother"
CUR = contextvars.ContextVar("cur_bot", default=None)


class BotCtx:
    """Mọi thứ thuộc về MỘT bot (bot mẹ hoặc 1 bot con)."""

    def __init__(self, bot_id, schema, token, owner_id, kind="child"):
        self.bot_id = bot_id
        self.schema = schema
        self.token = token
        self.owner_id = owner_id      # admin chính của bot (chủ bot con / admin bot mẹ)
        self.kind = kind
        self.mem = {}                 # trạng thái RAM riêng của bot
        self.cfg = {}                 # cấu hình riêng (giá code, link game, ...)
        self.app = None
        self.username = ""


def cur_ctx() -> "BotCtx":
    c = CUR.get()
    if c is None:
        raise RuntimeError("Không xác định được bot đang xử lý (thiếu ngữ cảnh bot).")
    return c


def current_schema() -> str:
    c = CUR.get()
    return c.schema if c else MOTHER_SCHEMA


def _bot_mem(name: str, factory=dict):
    mem = cur_ctx().mem
    if name not in mem:
        mem[name] = factory()
    return mem[name]


class _Scoped:
    """Đối tượng (dict/set/list) mà MỖI BOT có 1 bản riêng.

    Code cũ vẫn dùng như biến toàn cục bình thường: ADMIN_IDS, admin_input_states, ...
    """

    def __init__(self, name, factory):
        self._name = name
        self._factory = factory

    def _obj(self):
        return _bot_mem(self._name, self._factory)

    def __getitem__(self, k):
        return self._obj()[k]

    def __setitem__(self, k, v):
        self._obj()[k] = v

    def __delitem__(self, k):
        del self._obj()[k]

    def __contains__(self, k):
        return k in self._obj()

    def __iter__(self):
        return iter(self._obj())

    def __len__(self):
        return len(self._obj())

    def __bool__(self):
        return bool(self._obj())

    def __getattr__(self, n):
        return getattr(self._obj(), n)


# ---- cấu hình riêng từng bot -------------------------------------------------
def main_admin_id() -> int:
    """Admin chính của bot đang xử lý (bot con: chủ bot; bot mẹ: admin bot mẹ)."""
    return cur_ctx().owner_id


def cur_token() -> str:
    return cur_ctx().token


def cur_code_price() -> int:
    return cur_ctx().cfg.get("code_price") or DEFAULT_CODE_PRICE


def cur_ref_reward() -> int:
    """Tiền thưởng cho người mời / 1 bạn bè xác minh thành công (mỗi bot 1 giá trị riêng)."""
    return cur_ctx().cfg.get("ref_reward") or DEFAULT_REFERRAL_REWARD


def cur_game_code_url() -> str:
    return cur_ctx().cfg.get("game_code_url") or DEFAULT_GAME_CODE_URL


def cur_game_room_url() -> str:
    return cur_ctx().cfg.get("game_room_url") or DEFAULT_GAME_ROOM_URL


def cur_support_group() -> str:
    return cur_ctx().cfg.get("support_group") or DEFAULT_SUPPORT_GROUP


def cur_admin_contact() -> str:
    """Liên hệ admin (HTML) hiển thị ở mục Nhóm Hỗ Trợ.

    Ưu tiên @admin hỗ trợ do chủ bot tự đặt (/setsupportadmin); chưa đặt thì dùng chủ bot.
    """
    c = cur_ctx()
    custom = (c.cfg.get("support_admin") or "").strip()
    if custom:
        if custom.lower().startswith("tg://"):
            return f'<a href="{_html.escape(custom)}">Liên hệ admin</a>'
        return _html.escape(custom)
    un = (c.cfg.get("owner_username") or "").strip().lstrip("@")
    if un:
        return f"https://t.me/{_html.escape(un)}"
    return f'<a href="tg://user?id={int(c.owner_id)}">Liên hệ admin</a>'


def new_miniapp_token() -> str:
    """Token MiniApp có gắn ID bot ở đầu để server Flask biết token thuộc bot nào."""
    return f"{cur_ctx().bot_id}x{secrets.token_urlsafe(12)}"


# ---- Flask: gắn đúng bot theo token MiniApp ------------------------------------
def _bot_scope(required: bool = True):
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*a, **k):
            tok = None
            if request.method == "POST":
                d = request.get_json(silent=True)
                if isinstance(d, dict):
                    tok = d.get("token")
            tok = tok or request.args.get("token") or request.args.get("t")
            ctx = MANAGER.ctx_from_token(tok)
            if ctx is None:
                if required:
                    return jsonify({
                        "ok": False, "status": "blocked", "error": "token_invalid",
                        "reason": "Phiên không hợp lệ hoặc bot đã bị tắt.",
                        "message": "Phiên xác minh không hợp lệ hoặc bot đã bị tắt. Hãy quay lại bot và bấm lại nút xác minh.",
                    }), 403
                return fn(*a, **k)
            t = CUR.set(ctx)
            try:
                return fn(*a, **k)
            finally:
                CUR.reset(t)
        return wrapper
    return deco


def _scoped_cb(cb, ctx):
    """Bọc handler: mọi lệnh/nút của bot nào thì chạy trong ngữ cảnh bot đó."""
    @functools.wraps(cb)
    async def wrapper(*a, **k):
        t = CUR.set(ctx)
        try:
            return await cb(*a, **k)
        finally:
            CUR.reset(t)
    return wrapper


_SCHEMA_RE = re.compile(r"^[a-z_][a-z0-9_]{0,40}$")


class _ScopedPool:
    """Bọc ConnectionPool: mỗi lần lấy kết nối đều đặt search_path = schema của bot hiện tại."""

    def __init__(self, pool):
        self._pool = pool

    @contextmanager
    def connection(self):
        schema = current_schema()
        if not _SCHEMA_RE.match(schema):
            raise RuntimeError(f"Tên schema không hợp lệ: {schema!r}")
        with self._pool.connection() as conn:
            conn.execute(f'SET search_path TO "{schema}"')
            yield conn


# ============================================================
# 2. CẤU HÌNH
# ============================================================
MOTHER_TOKEN = os.getenv("BOT_TOKEN", "").strip()  # Đặt token mới trong BOT_TOKEN (Railway Variables/.env).
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
MINI_APP_URL = os.getenv(
    "MINI_APP_URL", "https://iphongdep-prog.github.io/Phongstkca/"
).strip()

# Admin của BOT MẸ (xem/cấm người dùng, kiểm tra mọi bot con). Thêm ID khác: MOTHER_ADMIN_IDS="9220244280,123"
MOTHER_ADMIN_IDS = [9220244280] + [
    int(x) for x in os.getenv("MOTHER_ADMIN_IDS", "").replace(" ", "").split(",")
    if x.isdigit() and int(x) != 9220244280
]
# NHÓM HỆ THỐNG BẮT BUỘC (cố định): người dùng bot mẹ, người TẠO bot con và người dùng của MỌI bot con
# đều phải tham gia các nhóm này. Chỉ cần thêm BOT MẸ làm admin các nhóm này (bot con KHÔNG cần) vì
# việc kiểm tra thành viên luôn do bot mẹ thực hiện. Muốn đổi/thêm nhóm: sửa danh sách bên dưới.
SYSTEM_GROUPS = [
    ("@hocvienbaogame", "https://t.me/hocvienbaogame"),
    ("@thongbaocvx", "https://t.me/thongbaocvx"),
]
MOTHER_BOT = None   # đối tượng Bot của bot mẹ, gán lúc khởi động (amain)

# Với MỖI bot con: admin chính = chủ bot (người thêm token). Danh sách admin được nạp từ PostgreSQL
# (schema riêng của bot) khi bot con khởi động.
ADMIN_IDS = _Scoped("admin_ids", list)
TIMEZONE = pytz.timezone("Asia/Ho_Chi_Minh")

OPTIONAL_DISPLAY_CHANNELS = []
DEFAULT_SUPPORT_GROUP = "https://t.me/BanhMyQuayHu"

DEFAULT_GAME_CODE_URL = "https://t.me/cavoixanh_cvxbot"
DEFAULT_GAME_ROOM_URL = "https://t.me/cavoixanh_room"

DEFAULT_CODE_PRICE = 2000
# True: khóa rút code TẤT CẢ tài khoản dùng chung IP. False: chỉ khóa tài khoản mới phát sinh trùng.
LOCK_ALL_ON_DUP_IP = True
MIN_WITHDRAW = 20000
MAX_WITHDRAW = 10000
DEFAULT_REFERRAL_REWARD = 10000   # thưởng mặc định / 1 lượt mời; admin mỗi bot tự đổi bằng /setref

# Bot STK: hạn mức rút mặc định (admin mỗi bot STK tự đổi bằng /setminwd, /setmaxwd)
DEFAULT_STK_MIN_WITHDRAW = MIN_WITHDRAW   # 20.000đ
DEFAULT_STK_MAX_WITHDRAW = 5_000_000      # 5.000.000đ / 1 lệnh
STK_ABS_MAX_WITHDRAW = 2_000_000_000      # trần an toàn
STK_FLOW_TTL = 300                        # giây; quá hạn thì tự thoát bước nhập STK / số tiền rút

# (số người, trong bao nhiêu giây, số giây khóa; None = khóa vĩnh viễn)
# Luật xếp theo thứ tự ưu tiên, dính luật nào trước thì áp luật đó.
FAST_INVITE_RULES = [
    (2, 5, None),
    (3, 30, None),
    (2, 10, 120),
]
temp_locked_refs = _Scoped("temp_locked_refs", set)

SPAM_WINDOW_SECONDS = 4
SPAM_MAX_MESSAGES = 10
TEMP_BAN_MINUTES = 2

MINIAPP_CAPTCHA_TTL_MINUTES = 10
BIO_FLAG = "@lienminhvietnam"

MENU_ICON_IDS = {
    # Các ID dưới đây lấy từ danh sách Premium Emoji người dùng cung cấp.
    "account": "5278467510604160626",   # 💰
    "invite": "5231005931550030290",    # 💸
    "withdraw": "5409048419211682843",  # 💵
    "top": "5415655814079723871",       # 🔝
    "support": "5213179235996294999",   # 📞
    "history": "5204242830687494041",   # 🧾
    "game": "5361741454685256344",      # 🎮
    "bank": "5238132025323444613",      # 🏦
    "admin": "5341715473882955310",     # ⚙️
}

JOIN_BTN_EMOJI_IDS = [
    "5197226061011623665", "5237968923940364244", "5195357093107868151",
    "5197673179992038546", "5237981615568723131", "5237899560218534031",
    "5240086364292129541", "5235640209852343235", "5235762367312173706",
    "5235650728227251200", "5235871588330512091", "5240141073585544010",
    "5456164124549454257", "5240457247603039842", "5461124828956203070",
    "5460621222565910361", "5240072895274688214", "5240249594524214417",
    "5242500342070909767", "5237721297600912488", "5240076365608264313",
]
CONFIRM_JOIN_EMOJI_ID = "5237968923940364244"

_EMOJI_DEFS = {
    "CHECK": ("5206607081334906820", "✔️"),
    "CHECK2": ("6156849229567365992", "✅"),
    "CROSS": ("5210952531676504517", "❌"),
    "WARN": ("5420323339723881652", "⚠️"),
    "EXCL": ("5373059848856421989", "❗️"),
    "INFO": ("5334544901428229844", "ℹ️"),
    "REFRESH": ("5375338737028841420", "🔄"),
    "REFRESH2": ("5226702984204797593", "🔄"),
    "HOURGLASS": ("5386367538735104399", "⌛"),
    "GEAR": ("5341715473882955310", "⚙️"),
    "SHIELD": ("5197288647275071607", "🛡"),
    "TOP": ("5415655814079723871", "🔝"),
    "TOP2": ("5463071033256848094", "🔝"),
    "UP": ("5463122435425448565", "⬆️"),
    "DOWN": ("5406745015365943482", "⬇️"),
    "RIGHT": ("5429651785352501917", "↗️"),
    "ARROW_LEFT_RIGHT": ("5271837459783638319", "↔️"),
    "PLUS": ("5397916757333654639", "➕"),
    "MONEY": ("5278467510604160626", "💰"),
    "MONEY2": ("5224257782013769471", "💰"),
    "MONEY_FLY": ("5231005931550030290", "💸"),
    "MONEY_FACE": ("5427107837568360763", "🤑"),
    "COIN": ("5402186569006210455", "💱"),
    "CARD": ("5240066289614987080", "💳"),
    "CARD2": ("5445353829304387411", "💳"),
    "BANK": ("5332455502917949981", "🏦"),
    "BAG": ("5294167145079395967", "🛍"),
    "BAG2": ("5406683434124859552", "🛍"),
    "CROWN": ("5217822164362739968", "👑"),
    "CROWN2": ("5433758796289685818", "👑"),
    "GOLD_MEDAL": ("5440539497383087970", "🥇"),
    "SILVER_MEDAL": ("5447203607294265305", "🥈"),
    "BRONZE_MEDAL": ("5453902265922376865", "🥉"),
    "STAR": ("6229012024534242176", "🌟"),
    "STAR2": ("5267500801240092311", "⭐"),
    "FIRE": ("6309824960944673394", "🔥"),
    "ROCKET": ("5195033767969839232", "🚀"),
    "TARGET": ("5256131095094652290", "🎯"),
    "PHONE": ("5285238101344544669", "📞"),
    "MAIL": ("5253742260054409879", "✉️"),
    "INBOX": ("5443127283898405358", "📥"),
    "OUTBOX": ("5445355530111437729", "📤"),
    "SPEAKER": ("5388632425314140043", "🔈"),
    "CLIP": ("5305265301917549162", "📎"),
    "GLOBE": ("5447410659077661506", "🌐"),
    "DEV": ("6066579956287148786", "👨‍💻"),
    "LIKE": ("6192940307907088992", "👍"),
    "LOVE_FACE": ("5240410604258206563", "🥰"),
    "LOVE_FACE2": ("6318677150534734288", "🥰"),
    "HEART": ("6273945156341209192", "😍"),
    "SMILE": ("6138749335438889769", "😀"),
    "GRIN": ("5377812805695053090", "😃"),
    "LAUGH": ("6138433913040671508", "😂"),
    "LAUGH2": ("5463121572137022242", "😂"),
    "LAUGH_SQUINT": ("5375135722514685501", "😆"),
    "BLUSH": ("5238015713314086319", "☺️"),
    "STUCK_OUT": ("6273634436932179409", "😝"),
    "TONGUE": ("6192771593001767805", "👅"),
    "SCREAM": ("5253478445983222118", "😱"),
    "SCREAM2": ("6273875491971667684", "😱"),
    "BANDAGE": ("6199453007336184702", "😞"),
    "FIST": ("5375161616872520280", "🤜"),
    "DANCER": ("5373112999076699207", "💃"),
    "LIPS": ("5395444514028529554", "🫦"),
    "WOLF": ("6309898817202295364", "🐺"),
    "BANANA": ("6075743256128263137", "🥐"),
    "CLOVER": ("6307395821931335527", "🍀"),
    "MUSIC": ("6235381315005325678", "🎶"),
    "CAR": ("6280407793631498213", "🚗"),
    "CAR2": ("5282927142651319521", "🚗"),
    "PLANE": ("5456216132308462012", "✈️"),
    "TEST_TUBE": ("5294451377425106537", "🧪"),
    "SNOW": ("5449449325434266744", "❄️"),
    "COPYRIGHT": ("5323442290708985472", "©"),
    "NUM_4": ("5382054253403577563", "4️⃣"),
    "NUM_5": ("5391197405553107640", "5️⃣"),
    "NUM_6": ("5390966190283694453", "6️⃣"),
    "NUM_7": ("5382132232829804982", "7️⃣"),
    "NUM_8": ("5391038994274329680", "8️⃣"),
    "NUM_9": ("5391234698754138414", "9️⃣"),
    "ABC_01": ("5357372145800334358", "🔠"),
    "ABC_02": ("5357051925923648418", "🔠"),
    "ABC_03": ("5359451970828520680", "🔠"),
    "ABC_04": ("5359648590136361323", "🔠"),
    "ABC_05": ("5361794927028096622", "🔠"),
    "ABC_06": ("5359293061333535340", "🔠"),
    "ABC_07": ("5361583129305829231", "🔠"),
    "ABC_08": ("5359299520964348572", "🔠"),
    "ABC_09": ("5359552223955145217", "🔠"),
    "ABC_10": ("5361888806423251732", "🔠"),
    "ABC_11": ("5359549406456598104", "🔠"),
    "ABC_12": ("5359354676934364278", "🔠"),
    "ABC_13": ("5361625615122319358", "🔠"),
    "ABC_14": ("5359808152466378462", "🔠"),
    "ABC_15": ("5375319963726793021", "🔠"),
    "ABC_16": ("5361767233078973238", "🔠"),
    "ABC_17": ("5361871785467857730", "🔠"),
    "ABC_18": ("5364023048687078741", "🔠"),
    "ABC_19": ("5364149466754468020", "🔠"),
    "GAME_STAR": ("6102831593389299866", "🌟"),
    "GAME_STARSTRUCK": ("6167959932004997710", "🤩"),
    "GAME_CAR": ("6280407793631498213", "🚗"),
    "GAME_TONGUE": ("6192771593001767805", "👅"),
    "GAME_STORM": ("6260461407163126795", "⛈"),
    "GAME_BELL": ("5440833702642857683", "🔔"),
}
E = {k: f'<tg-emoji emoji-id="{v[0]}">{v[1]}</tg-emoji>' for k, v in _EMOJI_DEFS.items()}
EP = {k: v[1] for k, v in _EMOJI_DEFS.items()}

AI = {
    "TRASH": ("5445267414562389170", "🗑"),
    "HOURGLASS": ("5386367538735104399", "⌛"),
    "ALERT": ("5395695537687123235", "🚨"),
    "EDIT": ("5395444784611480792", "✏️"),
    "MAIL": ("5253742260054409879", "✉️"),
    "PLUS": ("5397916757333654639", "➕"),
    "PIN": ("5391032818111363540", "📍"),
    "REFRESH": ("5375338737028841420", "🔄"),
    "TOP": ("5415655814079723871", "🔝"),
    "LINK": ("5271604874419647061", "🔗"),
    "PC": ("5282843764451195532", "🖥"),
    "SHIELD": ("5251203410396458957", "🛡"),
    "NEXT": ("5416117059207572332", "➡️"),
    "MONEY_FLY": ("5231005931550030290", "💸"),
    "PIN2": ("5397782960512444700", "📌"),
    "CAR": ("6280407793631498213", "🚗"),
    "GRIN": ("6111737246732262016", "😃"),
    "VN": ("6190651897792174993", "🇻🇳"),
    "BATTERY": ("5307905813451397794", "🔋"),
    "CARD": ("5445353829304387411", "💳"),
    "PICK": ("5197371802136892976", "⛏"),
    "INBOX": ("5443127283898405358", "📥"),
    "MONEY": ("5278467510604160626", "💰"),
    "SHIELD2": ("5197288647275071607", "🛡"),
    "BANK": ("5332455502917949981", "🏦"),
    "UPRIGHT": ("5429651785352501917", "↗️"),
    "CART": ("5312361253610475399", "🛒"),
    "SCALE": ("5400250414929041085", "⚖️"),
    "LAPTOP": ("5193177581888755275", "💻"),
    "IMAGE": ("5262517101578443800", "🖼"),
    "BULB": ("5262844652964303985", "💡"),
    "MONEY2": ("5287231198098117669", "💰"),
    "TARGET": ("5256131095094652290", "🎯"),
    "PHONE": ("5285238101344544669", "📞"),
    "DICE": ("5280816565657300091", "🎲"),
    "UNLOCK": ("5291873529464122510", "🔓"),
    "LOVE1": ("5197387964098813812", "🥰"),
    "BLUSH": ("5238015713314086319", "☺️"),
    "HAND": ("5237759703198474072", "🖐"),
    "POOP": ("5235622845299565321", "💩"),
    "CAR2": ("5240037474679398914", "🚘"),
    "CROSS": ("5238037944064811339", "❌"),
    "FLUSHED": ("5238083517962793068", "😳"),
    "SMIRK": ("5237903859480796749", "😏"),
    "RUN": ("5237981615568723131", "🏃‍♀️"),
    "CARD2": ("5240066289614987080", "💳"),
    "SCREAM": ("5235640209852343235", "😱"),
    "STARSTRUCK": ("5195357093107868151", "🤩"),
    "CONFUSED": ("5197226061011623665", "😕"),
    "BANANA": ("5237784970491074950", "🍌"),
    "NERD": ("5240209101572545926", "🤓"),
    "KEYBOARD": ("5237843923212181104", "⌨️"),
    "ANGRY": ("5240408207666455054", "😡"),
    "GUN": ("5235762367312173706", "🔫"),
    "CARD3": ("5237971457971067970", "💳"),
    "FEAR": ("5242500342070909767", "😨"),
    "CRY": ("5460630100263312018", "😭"),
    "ZANY": ("5240076365608264313", "🤪"),
    "LOVE2": ("5240076833759699366", "🥰"),
    "TONGUE": ("5239944638961294456", "👅"),
    "CRY2": ("5460741258311900209", "😭"),
    "MONEY_FLY2": ("5240290577102152084", "💸"),
    "ANGUISH": ("5237721297600912488", "😧"),
    "BURGER": ("5239948040575393823", "🍔"),
    "DOG": ("5242395424609803673", "🐶"),
    "SHUSH": ("6226686020570584326", "🤫"),
    "ROCK": ("6163685838250054493", "🤘"),
    "STAR": ("6195233300752111114", "🌟"),
    "TOP2": ("6163696502653850661", "🔝"),
    "CLOVER": ("6161347086823461532", "🍀"),
    "BOOM": ("6161101981629814014", "💥"),
    "MEDAL": ("6165926565638051547", "🎖"),
    "CURSE": ("6168156972219635148", "🤬"),
    "LOVE3": ("6190600074716779111", "🥰"),
    "LOVE4": ("6167691994765202199", "🥰"),
    "LOVE5": ("6167904514041976028", "🥰"),
    "LOVE6": ("6170039056953513698", "🥰"),
    "LOVE7": ("6170126953459228118", "🥰"),
    "PEACH": ("6165529117954413678", "🍑"),
    "NERD2": ("6167810935294530083", "🤓"),
    "DANCE": ("6186015776948885249", "🕺"),
    "TULIP": ("6197378228894568973", "🌷"),
    "DRAGON": ("6188171511229060434", "🐉"),
    "WAVE": ("6190629722876023613", "👋"),
    "HEART_EYES": ("6192639363843626187", "😍"),
    "ANGEL": ("6195191910152279859", "😇"),
    "TRAM": ("6208671312823456804", "🚊"),
    "RAISED_BROW": ("6208304964998010180", "🤨"),
    "LOVE8": ("6208631494181655806", "🥰"),
    "GLOBE": ("5447410659077661506", "🌐"),
}

# Bổ sung các emoji có trong AI nhưng thiếu trong E (vd IMAGE, ALERT) -> tránh KeyError làm /stats lỗi
for _k, (_eid, _ch) in AI.items():
    E.setdefault(_k, f'<tg-emoji emoji-id="{_eid}">{_ch}</tg-emoji>')
    EP.setdefault(_k, _ch)


def ai(key: str) -> str:
    eid, ch = AI[key]
    return f'<tg-emoji emoji-id="{eid}">{ch}</tg-emoji>'


def abtn(text: str, icon_key: str, **kwargs) -> InlineKeyboardButton:
    api = dict(kwargs.pop("api_kwargs", None) or {})
    api["icon_custom_emoji_id"] = AI[icon_key][0]
    return InlineKeyboardButton(text, api_kwargs=api, **kwargs)


def ibtn(text: str, emoji_id: str, **kwargs) -> InlineKeyboardButton:
    api = dict(kwargs.pop("api_kwargs", None) or {})
    api["icon_custom_emoji_id"] = emoji_id
    return InlineKeyboardButton(text, api_kwargs=api, **kwargs)


user_msg_tracker = _Scoped("user_msg_tracker", lambda: defaultdict(list))
temp_bans = _Scoped("temp_bans", dict)
user_withdraw_state = _Scoped("user_withdraw_state", dict)
user_stk_state = _Scoped("user_stk_state", dict)
withdraw_admin_state = _Scoped("withdraw_admin_state", dict)
pending_captcha_users = _Scoped("pending_captcha_users", dict)
pending_miniapp_captcha = _Scoped("pending_miniapp_captcha", dict)
pending_miniapp_ip = _Scoped("pending_miniapp_ip", dict)  # user_id -> ip lấy từ server khi mở MiniApp xác minh IP
admin_input_states = _Scoped("admin_input_states", dict)

_err_notice_ts = _Scoped("err_notice_ts", dict)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

db_pool = None


_pool_lock = threading.Lock()


def get_pool():
    global db_pool
    if db_pool is None:
        with _pool_lock:
            if db_pool is None:
                if not DATABASE_URL:
                    raise RuntimeError("Chưa cấu hình DATABASE_URL.")
                pool_kwargs = dict(
                    min_size=2,
                    max_size=int(os.getenv("DB_POOL_MAX", "20")),
                    max_idle=300,
                    max_lifetime=1800,
                    timeout=30,
                    kwargs={
                        "row_factory": tuple_row, "prepare_threshold": None,
                        "keepalives": 1, "keepalives_idle": 30,
                        "keepalives_interval": 10, "keepalives_count": 5,
                    },
                    open=True,
                )
                chk = getattr(ConnectionPool, "check_connection", None)  # psycopg_pool >= 3.2
                if chk is not None:
                    pool_kwargs["check"] = chk
                db_pool = _ScopedPool(ConnectionPool(DATABASE_URL, **pool_kwargs))
    return db_pool


def _db_query_sync(
    query, params=(), fetchone=False, fetchall=False, commit=False
):
    pool = get_pool()
    with pool.connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute(query, params)
            if fetchone:
                return cursor.fetchone()
            if fetchall:
                return cursor.fetchall()
            if commit:
                conn.commit()
            return None


async def db_query(
    query, params=(), fetchone=False, fetchall=False, commit=False
):
    return await asyncio.to_thread(
        _db_query_sync, query, params, fetchone, fetchall, commit
    )


def _db_transaction_sync(callback):
    pool = get_pool()
    with pool.connection() as conn:
        with conn.cursor() as cursor:
            result = callback(cursor)
            conn.commit()
            return result


async def db_transaction(callback):
    return await asyncio.to_thread(_db_transaction_sync, callback)


def _init_db_sync():
    pool = get_pool()
    with pool.connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    user_id BIGINT PRIMARY KEY,
                    username TEXT,
                    balance BIGINT NOT NULL DEFAULT 0,
                    bank_info TEXT,
                    referrer_id BIGINT,
                    is_banned INTEGER NOT NULL DEFAULT 0,
                    is_withdraw_banned INTEGER NOT NULL DEFAULT 0,
                    joined_at TEXT,
                    phone_number TEXT
                )
            """)
            cursor.execute(
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS ip_address TEXT;"
            )
            cursor.execute(
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS skip_ip INTEGER DEFAULT 0;"
            )
            cursor.execute(
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS captcha_verified INTEGER DEFAULT 0;"
            )
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS transactions (
                    id BIGSERIAL PRIMARY KEY,
                    user_id BIGINT NOT NULL,
                    type TEXT NOT NULL,
                    amount BIGINT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    details TEXT
                )
            """)
            cursor.execute(
                "CREATE TABLE IF NOT EXISTS groups (chat_id BIGINT PRIMARY KEY)"
            )
            cursor.execute(
                "CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS code_stock (
                    id BIGSERIAL PRIMARY KEY,
                    type_code INTEGER NOT NULL DEFAULT 1,
                    code_val TEXT NOT NULL,
                    is_used INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS code_deleted_log (
                    id BIGSERIAL PRIMARY KEY,
                    code_val TEXT NOT NULL,
                    deleted_at TEXT NOT NULL
                )
            """)
            default_settings = [
                ("maintenance", "0"),
                ("verify_phone", "1"),
                ("verify_ip", "1"),
                ("lock_dup_ip", "1"),   # 1: trùng IP (CÙNG BOT) -> khóa rút code | 0: chỉ báo admin, không khóa
                ("verify_channel", "1"),
                ("verify_captcha", "1"),
                ("allow_withdraw", "1"),
                ("auto_buy_code", "1"),
            ]
            for key, val in default_settings:
                cursor.execute(
                    "INSERT INTO settings (key, value) VALUES (%s, %s) ON CONFLICT (key) DO NOTHING",
                    (key, val),
                )
            # Đã xoá tính năng Captcha/Camera MiniApp + CCCAM -> dọn cài đặt cũ
            cursor.execute(
                "DELETE FROM settings WHERE key IN ('verify_camera','verify_miniapp_captcha','verify_cccam','verify_vpn')"
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_transactions_user ON transactions(user_id, id DESC)"
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_transactions_withdraw ON transactions(type, status, id)"
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_users_referrer ON users(referrer_id)"
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_code_stock ON code_stock(type_code, is_used)"
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_code_stock_val ON code_stock(code_val)"
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_users_phone ON users(phone_number)"
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_users_ip ON users(ip_address)"
            )
            # IP được lưu ở bảng riêng, KHÔNG lưu vào thông tin tài khoản (users)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS ip_logs (
                    id BIGSERIAL PRIMARY KEY,
                    user_id BIGINT NOT NULL,
                    ip_address TEXT NOT NULL,
                    first_seen TEXT NOT NULL,
                    last_seen TEXT NOT NULL,
                    UNIQUE (user_id, ip_address)
                )
            """)
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_ip_logs_ip ON ip_logs(ip_address)"
            )
            # Chuyển IP cũ (đang nằm trong users) sang ip_logs rồi xóa khỏi users
            _now = get_now_str()
            cursor.execute(
                "INSERT INTO ip_logs (user_id, ip_address, first_seen, last_seen) "
                "SELECT user_id, REGEXP_REPLACE(LOWER(TRIM(ip_address)), '^::ffff:', ''), %s, %s "
                "FROM users WHERE ip_address IS NOT NULL AND TRIM(ip_address)<>'' "
                "ON CONFLICT (user_id, ip_address) DO NOTHING",
                (_now, _now),
            )
            cursor.execute(
                "UPDATE users SET ip_address=NULL WHERE ip_address IS NOT NULL"
            )

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS required_channels (
                    id BIGSERIAL PRIMARY KEY,
                    chat_ref TEXT NOT NULL UNIQUE,
                    title TEXT,
                    invite_url TEXT,
                    added_at TEXT
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS miniapp_tokens (
                    token TEXT PRIMARY KEY,
                    user_id BIGINT NOT NULL,
                    created_ts BIGINT NOT NULL
                )
            """)
            # Lưu người mời tạm thời khi user bị chặn ở bước "tham gia nhóm hệ thống".
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS pending_refs (
                    user_id BIGINT PRIMARY KEY,
                    referrer_id BIGINT NOT NULL,
                    created_at BIGINT NOT NULL
                )
            """)
            # Tài khoản nhận tiền riêng cho từng user trong từng bot con.
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS withdraw_accounts (
                    user_id BIGINT PRIMARY KEY,
                    bank_code TEXT NOT NULL,
                    account_number TEXT NOT NULL,
                    account_name TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
            """)
            # Mỗi người chỉ có tối đa 1 lệnh rút STK đang chờ duyệt.
            cursor.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_pending_stk_withdraw_user "
                "ON transactions(user_id) WHERE type='Rút Tiền STK' AND status='Chờ duyệt'"
            )
        conn.commit()
        logger.info("Database PostgreSQL đã sẵn sàng.")


async def init_db():
    await asyncio.to_thread(_init_db_sync)


def get_now_str():
    return datetime.now(TIMEZONE).strftime("%Y-%m-%d %H:%M:%S")


def user_id_is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


def is_admin(update: Update):
    return bool(update.effective_user and update.effective_user.id in ADMIN_IDS)


# ============================================================
# IP: lưu ở bảng ip_logs (không lưu vào users), tự khóa rút code khi trùng
# ============================================================
IP_SUB = (
    "(SELECT l.ip_address FROM ip_logs l WHERE l.user_id = users.user_id "
    "ORDER BY l.last_seen DESC LIMIT 1)"
)


def normalize_ip(raw) -> str:
    ip = str(raw or "").strip()
    if "," in ip:
        ip = ip.split(",")[0].strip()
    ip = ip.lower()
    if ip.startswith("::ffff:"):
        ip = ip[7:]
    return ip


TRUSTED_PROXY_HOPS = int(os.getenv("TRUSTED_PROXY_HOPS", "1"))
BEHIND_CLOUDFLARE = os.getenv("BEHIND_CLOUDFLARE", "0") == "1"


def _valid_ip(raw) -> str:
    ip = normalize_ip(raw)
    try:
        ipaddress.ip_address(ip)
        return ip
    except ValueError:
        return ""


def get_request_ip(req, client_ip=None) -> str:
    """Lấy IP thật từ phía server. KHÔNG bao giờ tin IP do client (JS) gửi lên.

    - TRUSTED_PROXY_HOPS = số proxy tin cậy đứng trước Flask (Railway = 1).
      Lấy phần tử tính từ PHẢI của X-Forwarded-For nên client không giả được.
    - Chỉ tin CF-Connecting-IP khi đặt BEHIND_CLOUDFLARE=1.
    Kiểm tra bằng cách mở  https://<domain>/api/whoami
    """
    if BEHIND_CLOUDFLARE:
        ip = _valid_ip(req.headers.get("CF-Connecting-IP"))
        if ip:
            return ip
    parts = [p.strip() for p in req.headers.get("X-Forwarded-For", "").split(",") if p.strip()]
    if parts:
        ip = _valid_ip(parts[max(len(parts) - TRUSTED_PROXY_HOPS, 0)])
        if ip:
            return ip
    ip = _valid_ip(req.headers.get("X-Real-IP"))
    if ip:
        return ip
    return _valid_ip(req.remote_addr)


def _send_tg_sync(chat_id, text: str) -> bool:
    try:
        data = urllib.parse.urlencode({
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": "true",
        }).encode("utf-8")
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{cur_token()}/sendMessage", data=data
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            resp.read()
        return True
    except Exception as exc:
        logger.warning("Không gửi được tin nhắn tới %s: %s", chat_id, exc)
        return False


def _register_ip_sync(user_id: int, raw_ip, notify_user: bool = False):
    """Ghi IP vào ip_logs, phát hiện trùng, tự khóa rút code, báo admin.

    Trả về dict {ip, duplicate, locked_ids, members} hoặc None nếu IP rỗng.
    """
    ip = normalize_ip(raw_ip)
    if not ip:
        return None
    now = get_now_str()
    # Mọi truy vấn dưới đây chạy trong SCHEMA CỦA BOT ĐANG XỬ LÝ (bot_<id>) nên IP chỉ so sánh
    # với người dùng CÙNG BOT. Cùng 1 IP ở bot khác = KHÔNG tính là trùng.
    lock_enabled = get_verify_setting_sync("lock_dup_ip", default=True)
    pool = get_pool()
    with pool.connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO ip_logs (user_id, ip_address, first_seen, last_seen) "
                "VALUES (%s, %s, %s, %s) "
                "ON CONFLICT (user_id, ip_address) DO UPDATE SET last_seen=EXCLUDED.last_seen "
                "RETURNING (xmax = 0)",
                (user_id, ip, now, now),
            )
            _ins = cur.fetchone()
            is_new_pair = bool(_ins and _ins[0])
            cur.execute(
                "SELECT u.user_id, u.username, u.is_withdraw_banned, u.skip_ip "
                "FROM ip_logs l JOIN users u ON u.user_id = l.user_id "
                "WHERE l.ip_address=%s ORDER BY u.joined_at ASC",
                (ip,),
            )
            group = cur.fetchall()
        conn.commit()

    result = {"ip": ip, "duplicate": False, "locked_ids": [], "members": []}
    members = [
        g for g in group if g[0] not in ADMIN_IDS and (g[3] or 0) != 1
    ]
    me = next((g for g in members if g[0] == user_id), None)
    if me is None or len(members) < 2:
        return result

    result["duplicate"] = True
    result["members"] = [(g[0], g[1]) for g in members]

    if not lock_enabled:
        # Tính năng "Khóa khi trùng IP" đang TẮT: không khóa ai, chỉ báo admin (1 lần cho mỗi cặp user-IP mới).
        if is_new_pair:
            listing = ""
            for uid, uname, wd, _skip in members:
                name = f"@{_html.escape(uname)}" if uname else "N/A"
                mark = " ⬅️ <b>vừa xác minh</b>" if uid == user_id else ""
                listing += f"• {name} | <code>{uid}</code>{mark}\n"
            text = (
                f"{E['WARN']} <b>PHÁT HIỆN TRÙNG IP - KHÔNG KHÓA (đang TẮT)</b>\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"{E['GLOBE']} IP: <code>{_html.escape(ip)}</code>\n"
                f"{E['CROWN']} Tổng tài khoản trùng: <b>{len(members)}</b>\n"
                f"━━━━━━━━━━━━━━━━━━\n{listing}\n"
                f"{E['INFO']} Bật khóa tự động trong <code>/settings</code> → <b>Khóa khi trùng IP</b>."
            )
            for admin_id in list(ADMIN_IDS):
                if can_use_cmd(admin_id, "checkip")[0]:
                    _send_tg_sync(admin_id, text)
        return result

    targets = members if LOCK_ALL_ON_DUP_IP else [me]
    newly_locked = [g for g in targets if not g[2]]
    result["locked_ids"] = [g[0] for g in targets]

    if newly_locked:
        with pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE users SET is_withdraw_banned=1 WHERE user_id = ANY(%s)",
                    ([g[0] for g in newly_locked],),
                )
            conn.commit()

        locked_set = {g[0] for g in newly_locked}
        listing = ""
        for uid, uname, _wd, _skip in members:
            tag = "🔒 vừa khóa rút" if uid in locked_set else (
                "🔒 đã khóa từ trước" if uid in result["locked_ids"] else "🟢 không khóa"
            )
            name = f"@{_html.escape(uname)}" if uname else "N/A"
            mark = " ⬅️ <b>vừa xác minh</b>" if uid == user_id else ""
            listing += f"• {name} | <code>{uid}</code> | {tag}{mark}\n"
        text = (
            f"{E['ALERT'] if 'ALERT' in E else E['WARN']} <b>PHÁT HIỆN TRÙNG IP - ĐÃ TỰ ĐỘNG KHÓA RÚT CODE</b>\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"{E['GLOBE']} IP: <code>{_html.escape(ip)}</code>\n"
            f"{E['CROWN']} Tổng tài khoản trùng: <b>{len(members)}</b>\n"
            f"{E['TARGET']} Tài khoản kích hoạt: <code>{user_id}</code>\n"
            f"━━━━━━━━━━━━━━━━━━\n{listing}\n"
            f"{E['INFO']} Mở lại: <code>/unbanwd ID</code> • Miễn kiểm tra IP: <code>/skipip ID</code> • Xem chi tiết: <code>/checkip {_html.escape(ip)}</code>"
        )
        for admin_id in list(ADMIN_IDS):
            if can_use_cmd(admin_id, "checkip")[0]:
                _send_tg_sync(admin_id, text)

    # Âm thầm: KHÔNG báo gì cho người dùng, chỉ báo về admin (ở trên).
    return result


async def register_user_ip(user_id: int, raw_ip):
    return await asyncio.to_thread(_register_ip_sync, user_id, raw_ip, False)


async def get_user_ips(user_id: int):
    rows = await db_query(
        "SELECT ip_address FROM ip_logs WHERE user_id=%s ORDER BY last_seen DESC",
        (user_id,),
        fetchall=True,
    )
    return [r[0] for r in (rows or [])]


# ============================================================
# MINI APP XÁC MINH IP (đã bỏ chặn VPN/Proxy)
# ============================================================
STATE_TTL = 3600

miniapp_state = {}         # token -> trạng thái xác minh PHÍA SERVER
_miniapp_state_lock = threading.Lock()


def get_miniapp_state(token):
    if not token:
        return None
    key = str(token)
    with _miniapp_state_lock:
        st = miniapp_state.get(key)
        if st and time.time() - st["ts"] > STATE_TTL:
            miniapp_state.pop(key, None)
            return None
        return st


def get_verify_setting_sync(key: str, default=False) -> bool:
    """Đọc cài đặt bật/tắt từ PostgreSQL trong luồng Flask đồng bộ."""
    try:
        row = _db_query_sync(
            "SELECT value FROM settings WHERE key=%s", (key,), fetchone=True
        )
        return bool(row and str(row[0]) == "1")
    except Exception:
        logger.exception("Không đọc được cài đặt %s", key)
        return default


def process_miniapp_start(token, req, tz_offset=None, webrtc=None):
    """Bước 1 của MiniApp: server tự lấy IP và ghi nhận (không chặn VPN/Proxy)."""
    uid = _find_user_by_token_sync(token) if token else None
    if not uid:
        return {
            "ok": False,
            "error": "token_invalid",
            "message": "Phiên xác minh không hợp lệ hoặc đã hết hạn. Hãy quay lại bot và bấm lại nút xác minh.",
        }
    ip = get_request_ip(req)
    if not ip:
        return {"ok": False, "error": "no_ip", "message": "Không xác định được địa chỉ IP của bạn."}

    skip = user_id_is_admin(uid)
    if not skip:
        row = _db_query_sync(
            "SELECT skip_ip FROM users WHERE user_id=%s", (uid,), fetchone=True
        )
        skip = bool(row and row[0] == 1)

    a, b = random.randint(1, 9), random.randint(1, 9)
    st = {
        "uid": uid, "ip": ip, "ip_ok": True, "reason": "", "skip": skip,
        "tz": tz_offset, "captcha_ok": False, "photo": False, "attempts": 0,
        "answer": a + b, "ts": time.time(),
    }
    with _miniapp_state_lock:
        miniapp_state[str(token)] = st
        if len(miniapp_state) > 5000:
            cutoff = time.time() - STATE_TTL
            for k in [k for k, v in miniapp_state.items() if v["ts"] < cutoff]:
                miniapp_state.pop(k, None)

    pending_miniapp_ip[uid] = ip
    _register_ip_sync(uid, ip, notify_user=False)
    return {"ok": True, "ip": ip, "question": f"{a} + {b}"}


def _save_miniapp_token_sync(token: str, user_id: int):
    """Lưu token MiniApp -> user_id vào DB (để server nhận diện user khi họ mở MiniApp)."""
    now_ts = int(time.time())
    pool = get_pool()
    with pool.connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO miniapp_tokens (token, user_id, created_ts) VALUES (%s, %s, %s) "
                "ON CONFLICT (token) DO UPDATE SET user_id=EXCLUDED.user_id, created_ts=EXCLUDED.created_ts",
                (token, user_id, now_ts),
            )
            # dọn token cũ hơn 3 ngày
            cur.execute(
                "DELETE FROM miniapp_tokens WHERE created_ts < %s", (now_ts - 3 * 86400,)
            )
        conn.commit()


def _find_user_by_token_sync(token):
    """Tìm user_id theo token MiniApp (ưu tiên bộ nhớ, sau đó DB)."""
    if not token:
        return None
    try:
        for uid, info in list(pending_miniapp_captcha.items()):
            if info.get("token") == token:
                return uid
    except Exception:
        pass
    try:
        pool = get_pool()
        with pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT user_id FROM miniapp_tokens WHERE token=%s", (token,)
                )
                row = cur.fetchone()
        return row[0] if row else None
    except Exception as exc:
        logger.warning("Lỗi tra token MiniApp: %s", exc)
        return None


def _record_miniapp_ip_sync(token, req, client_ip=None):
    """Khi người dùng MỞ MiniApp: lấy IP từ server, ghi vào ip_logs, kiểm tra trùng."""
    uid = _find_user_by_token_sync(token)
    if not uid:
        return None
    ip = get_request_ip(req, client_ip)
    if not ip:
        return uid
    # IP được ghi ở /api/start
    return uid


async def reset_all_ip_logs():
    await db_query("DELETE FROM ip_logs", commit=True)


async def get_valid_referrals_count(user_id: int) -> int:
    res = await db_query(
        "SELECT COUNT(*) FROM transactions WHERE user_id=%s AND type='Thưởng Mời Bạn' AND status='Thành công'",
        (user_id,),
        fetchone=True,
    )
    return res[0] if res else 0


async def get_verify_setting(key: str) -> bool:
    res = await db_query(
        "SELECT value FROM settings WHERE key=%s", (key,), fetchone=True
    )
    return bool(res and res[0] == "1")


async def set_verify_setting(key: str, value: bool):
    val_str = "1" if value else "0"
    await db_query(
        "UPDATE settings SET value=%s WHERE key=%s",
        (val_str, key),
        commit=True,
    )


async def is_maintenance():
    res = await db_query(
        "SELECT value FROM settings WHERE key='maintenance'", fetchone=True
    )
    return bool(res and res[0] == "1")



# ============================================================
# THÔNG BÁO HÀNG LOẠT (/broadcast) KHÔNG LÀM LAG BOT
#   • Chạy NỀN (asyncio.create_task): admin gửi lệnh xong bot vẫn trả lời người dùng bình thường.
#   • Tối đa BROADCAST_MAX_PARALLEL bot phát cùng lúc, bot còn lại tự XẾP HÀNG chờ tới lượt.
#   • Bộ giới hạn tốc độ CHUNG cho mọi bot (BROADCAST_GLOBAL_RATE tin/giây) -> 10 bot cùng phát
#     thì tin được gửi xen kẽ luân phiên, không dồn cục làm nghẽn tiến trình.
#   • Mỗi bot còn có tốc độ riêng (BROADCAST_BOT_RATE tin/giây, dưới giới hạn 30/giây của Telegram).
#   • Tự chờ khi Telegram báo RetryAfter, tự thử lại khi lỗi mạng; mỗi bot chỉ phát 1 đợt tại 1 thời điểm.
# ============================================================
BROADCAST_MAX_PARALLEL = max(1, int(os.getenv("BROADCAST_MAX_PARALLEL", "3")))
BROADCAST_GLOBAL_RATE = max(1.0, float(os.getenv("BROADCAST_GLOBAL_RATE", "40")))
BROADCAST_BOT_RATE = max(1.0, float(os.getenv("BROADCAST_BOT_RATE", "15")))

_bc_sem = None
_bc_gate = None
_bc_next_slot = 0.0
_bc_active_bots = set()
_bc_tasks = set()


def _bc_init():
    global _bc_sem, _bc_gate
    if _bc_sem is None:
        _bc_sem = asyncio.Semaphore(BROADCAST_MAX_PARALLEL)
        _bc_gate = asyncio.Lock()


async def _bc_global_wait():
    """Xin 1 'suất gửi' từ bộ giới hạn chung (FIFO nên các bot được phục vụ luân phiên)."""
    global _bc_next_slot
    _bc_init()
    async with _bc_gate:
        now = time.monotonic()
        wait = max(0.0, _bc_next_slot - now)
        _bc_next_slot = max(now, _bc_next_slot) + 1.0 / BROADCAST_GLOBAL_RATE
    if wait > 0:
        await asyncio.sleep(wait)


def _retry_seconds(exc) -> float:
    ra = getattr(exc, "retry_after", 5)
    try:
        return float(ra.total_seconds()) if hasattr(ra, "total_seconds") else float(ra)
    except Exception:
        return 5.0


async def _bc_send(bot, chat_id, text) -> bool:
    for _ in range(4):
        await _bc_global_wait()
        try:
            await bot.send_message(
                chat_id=chat_id, text=text, parse_mode="HTML",
                disable_web_page_preview=True,
            )
            return True
        except RetryAfter as exc:
            await asyncio.sleep(_retry_seconds(exc) + 1)
        except (TimedOut, NetworkError):
            await asyncio.sleep(2)
        except Exception:
            return False   # user chặn bot / nhóm đã xóa... -> bỏ qua
    return False


async def _run_broadcast(ctx, bot, admin_chat_id, content):
    """Tác vụ nền: phát thông báo cho người dùng + nhóm CỦA BOT NÀY (schema riêng)."""
    t = CUR.set(ctx)
    ok = fail = 0
    try:
        _bc_init()
        async with _bc_sem:   # quá số bot phát cùng lúc thì chờ ở đây (xếp hàng)
            users = await db_query("SELECT user_id FROM users WHERE is_banned=0", fetchall=True) or []
            groups = await db_query("SELECT chat_id FROM groups", fetchall=True) or []
            targets = [r[0] for r in users] + [r[0] for r in groups]
            text = f"{E['SPEAKER']} <b>THÔNG BÁO HỆ THỐNG</b>\n━━━━━━━━━━━━━━━━━━\n\n{content}"
            gap = 1.0 / BROADCAST_BOT_RATE
            for tid in targets:
                if await _bc_send(bot, tid, text):
                    ok += 1
                else:
                    fail += 1
                await asyncio.sleep(gap)   # nhường vòng lặp cho người dùng đang dùng bot
        try:
            await bot.send_message(
                chat_id=admin_chat_id,
                text=(f"{E['CHECK2']} <b>ĐÃ PHÁT XONG THÔNG BÁO</b>\n"
                      f"Thành công: <b>{ok:,}</b> • Không gửi được: <b>{fail:,}</b>"),
                parse_mode="HTML",
            )
        except Exception:
            pass
    except Exception:
        logger.exception("Lỗi khi phát thông báo")
    finally:
        _bc_active_bots.discard(ctx.bot_id)
        CUR.reset(t)


def start_broadcast(ctx, bot, admin_chat_id, content):
    """Trả về 'busy' nếu bot này đang phát đợt khác, 'queued' nếu phải chờ lượt, 'started' nếu chạy ngay."""
    _bc_init()
    if ctx.bot_id in _bc_active_bots:
        return "busy"
    _bc_active_bots.add(ctx.bot_id)
    status = "queued" if _bc_sem.locked() else "started"
    task = asyncio.create_task(_run_broadcast(ctx, bot, admin_chat_id, content))
    _bc_tasks.add(task)
    task.add_done_callback(_bc_tasks.discard)
    return status


async def send_split_message(bot, chat_id, text, parse_mode="HTML"):
    MAX_LEN = 4000
    if len(text) <= MAX_LEN:
        await bot.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode=parse_mode,
            disable_web_page_preview=True,
        )
        return

    lines = text.split("\n")
    current_chunk = ""
    for line in lines:
        if len(current_chunk) + len(line) + 1 > MAX_LEN:
            await bot.send_message(
                chat_id=chat_id,
                text=current_chunk,
                parse_mode=parse_mode,
                disable_web_page_preview=True,
            )
            current_chunk = line + "\n"
            await asyncio.sleep(0.3)
        else:
            current_chunk += line + "\n"
    if current_chunk.strip():
        await bot.send_message(
            chat_id=chat_id,
            text=current_chunk,
            parse_mode=parse_mode,
            disable_web_page_preview=True,
        )


async def check_bio_flag(bot, uid: int):
    try:
        chat_full = await bot.get_chat(uid)
        return BIO_FLAG in (chat_full.bio or "").lower()
    except Exception as exc:
        logger.warning(f"Không đọc được bio user {uid}: {exc}")
        return None


async def load_code_price():
    res = await db_query(
        "SELECT value FROM settings WHERE key='code_price'", fetchone=True
    )
    cfg = cur_ctx().cfg
    if res and str(res[0]).isdigit() and int(res[0]) > 0:
        cfg["code_price"] = int(res[0])
    else:
        cfg["code_price"] = DEFAULT_CODE_PRICE


async def save_code_price(new_price: int):
    await db_query(
        "INSERT INTO settings (key, value) VALUES ('code_price', %s) "
        "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value",
        (str(new_price),),
        commit=True,
    )
    cur_ctx().cfg["code_price"] = new_price


async def load_ref_reward():
    res = await db_query(
        "SELECT value FROM settings WHERE key='ref_reward'", fetchone=True
    )
    cfg = cur_ctx().cfg
    if res and str(res[0]).isdigit() and int(res[0]) > 0:
        cfg["ref_reward"] = int(res[0])
    else:
        cfg["ref_reward"] = DEFAULT_REFERRAL_REWARD


async def save_ref_reward(new_reward: int):
    await db_query(
        "INSERT INTO settings (key, value) VALUES ('ref_reward', %s) "
        "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value",
        (str(new_reward),),
        commit=True,
    )
    cur_ctx().cfg["ref_reward"] = new_reward


def cur_min_withdraw() -> int:
    """Số tiền rút TỐI THIỂU của bot STK đang xử lý (admin đổi bằng /setminwd)."""
    return int(cur_ctx().cfg.get("min_withdraw") or DEFAULT_STK_MIN_WITHDRAW)


def cur_max_withdraw() -> int:
    """Số tiền rút TỐI ĐA / 1 lệnh của bot STK đang xử lý (admin đổi bằng /setmaxwd)."""
    return int(cur_ctx().cfg.get("max_withdraw") or DEFAULT_STK_MAX_WITHDRAW)


async def load_withdraw_limits():
    rows = await db_query(
        "SELECT key, value FROM settings WHERE key IN ('min_withdraw','max_withdraw')",
        fetchall=True,
    ) or []
    vals = {k: str(v) for k, v in rows}
    cfg = cur_ctx().cfg
    for key, default in (
        ("min_withdraw", DEFAULT_STK_MIN_WITHDRAW),
        ("max_withdraw", DEFAULT_STK_MAX_WITHDRAW),
    ):
        v = vals.get(key, "")
        cfg[key] = int(v) if v.isdigit() and int(v) > 0 else default
    if cfg["min_withdraw"] > cfg["max_withdraw"]:   # dữ liệu hỏng -> về mặc định
        cfg["min_withdraw"] = DEFAULT_STK_MIN_WITHDRAW
        cfg["max_withdraw"] = DEFAULT_STK_MAX_WITHDRAW


async def save_withdraw_limit(key: str, value: int):
    await db_query(
        "INSERT INTO settings (key, value) VALUES (%s, %s) "
        "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value",
        (key, str(value)),
        commit=True,
    )
    cur_ctx().cfg[key] = value


# ------------------------------------------------------------
# LINK GAME / LINK NHẬP CODE (mỗi bot con tự sửa trong menu admin)
# ------------------------------------------------------------
GAME_LINK_KEYS = ("game_code_url", "game_room_url", "support_group", "support_admin")


async def load_game_links():
    cfg = cur_ctx().cfg
    rows = await db_query(
        "SELECT key, value FROM settings WHERE key IN "
        "('game_code_url','game_room_url','support_group','support_admin')",
        fetchall=True,
    ) or []
    for k in GAME_LINK_KEYS:
        cfg.pop(k, None)
    for k, v in rows:
        if v and str(v).strip():
            cfg[k] = str(v).strip()


async def save_game_link(key: str, url):
    """url=None -> xoá, quay về link mặc định."""
    if key not in GAME_LINK_KEYS:
        raise ValueError("key link không hợp lệ")
    cfg = cur_ctx().cfg
    if url is None:
        await db_query("DELETE FROM settings WHERE key=%s", (key,), commit=True)
        cfg.pop(key, None)
        return
    await db_query(
        "INSERT INTO settings (key, value) VALUES (%s, %s) "
        "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value",
        (key, url),
        commit=True,
    )
    cfg[key] = url


def _parse_game_link(raw: str):
    """Trả về URL chuẩn, '__default__' (về mặc định) hoặc None nếu không hợp lệ."""
    s = (raw or "").strip()
    if s.lower() in ("macdinh", "mặc định", "mac dinh", "default", "reset"):
        return "__default__"
    if len(s) > 300 or any(ch.isspace() for ch in s):
        return None
    if re.fullmatch(r"@[A-Za-z0-9_]{4,}", s):
        return f"https://t.me/{s[1:]}"
    if re.fullmatch(r"(?:t|telegram)\.me/\S+", s, re.IGNORECASE):
        return "https://" + s
    if re.fullmatch(r"https?://[^\s/]+\.[^\s/]+\S*", s, re.IGNORECASE):
        return s
    if re.fullmatch(r"tg://\S+", s, re.IGNORECASE):
        return s
    return None


def _parse_contact_link(raw: str):
    """Như _parse_game_link nhưng cho phép nhập thẳng USER_ID số (-> tg://user?id=...)."""
    s = (raw or "").strip()
    if s.isdigit() and 5 <= len(s) <= 15:
        return f"tg://user?id={s}"
    return _parse_game_link(s)


def _parse_money(s: str):
    try:
        v = int(re.sub(r"[.,đĐ\s]", "", s))
        return v if v > 0 else None
    except (ValueError, TypeError):
        return None


CHANNEL_URLS = _Scoped("channel_urls", dict)


def _norm_chat_ref(raw: str):
    raw = (raw or "").strip()
    if "t.me/" in raw:
        tail = raw.split("t.me/")[-1].split("?")[0].strip("/")
        if not tail or tail.startswith("+") or tail.startswith("joinchat"):
            return None
        raw = "@" + tail
    if re.fullmatch(r"-?\d{6,}", raw):
        return raw
    if re.fullmatch(r"@[A-Za-z0-9_]{4,}", raw):
        return raw
    if re.fullmatch(r"[A-Za-z0-9_]{4,}", raw):
        return "@" + raw
    return None


def _api_chat_id(ref: str):
    return int(ref) if ref.lstrip("-").isdigit() else ref


async def get_required_channels():
    return (
        await db_query(
            "SELECT id, chat_ref, title, invite_url FROM required_channels ORDER BY id ASC",
            fetchall=True,
        )
        or []
    )


async def check_bot_admin(bot, ref: str):
    try:
        chat = await bot.get_chat(_api_chat_id(ref))
        me = await bot.get_me()
        m = await bot.get_chat_member(chat.id, me.id)
        return (m.status in ("administrator", "creator")), m.status, chat
    except Exception as exc:
        return False, f"lỗi: {exc}", None



# ============================================================
# BẢO VỆ KHI GỬI NÚT MINI APP (Telegram chỉ nhận link HTTPS)
# ============================================================
def miniapp_url_is_https() -> bool:
    return MINI_APP_URL.lower().startswith("https://")


async def _alert_miniapp_problem(exc):
    """Báo admin chính (tối đa 10 phút/lần) khi không gửi được nút MiniApp."""
    now = time.time()
    _al = _bot_mem("alerts")
    if now - _al.get("miniapp", 0.0) < 600:
        return
    _al["miniapp"] = now
    text = (
        "🚨 <b>KHÔNG GỬI ĐƯỢC NÚT XÁC MINH MINI APP CHO NGƯỜI DÙNG</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"Link hiện tại: <code>{_html.escape(MINI_APP_URL)}</code>\n"
        f"Lỗi: <code>{_html.escape(str(exc))[:300]}</code>\n\n"
        "Telegram CHỈ chấp nhận Mini App dùng link <b>https://</b> (có tên miền + chứng chỉ SSL). "
        "Link <code>http://IP:5000</code> sẽ bị từ chối nên người dùng thường không dùng được bot, "
        "admin thì không bị hỏi xác minh nên vẫn dùng bình thường.\n\n"
        "Cách xử lý nhanh: vào /settings tắt <b>Xác minh IP Mini App</b> để người dùng dùng được ngay. "
        "Sau đó đặt <code>MINI_APP_URL=https://ten-mien-cua-ban/miniapp</code> trong file .env rồi bật lại."
    )
    await asyncio.to_thread(_send_tg_sync, main_admin_id(), text)


async def _handle_miniapp_send_failure(message_or_bot, user_id, exc):
    logger.error("Không gửi được nút MiniApp cho user %s: %s", user_id, exc)
    await _alert_miniapp_problem(exc)
    text = (
        f"{E['WARN']} <b>Hệ thống xác minh đang bảo trì kỹ thuật.</b>\n"
        f"Vui lòng thử lại sau ít phút hoặc liên hệ admin để được hỗ trợ."
    )
    try:
        if hasattr(message_or_bot, "reply_text"):
            await message_or_bot.reply_text(text, parse_mode="HTML")
        else:
            await message_or_bot.send_message(
                chat_id=user_id, text=text, parse_mode="HTML"
            )
    except Exception:
        pass


async def prompt_ip_verification(message_or_bot, user_id):
    try:
        await _prompt_ip_verification_raw(message_or_bot, user_id)
    except Exception as exc:
        await _handle_miniapp_send_failure(message_or_bot, user_id, exc)


def _menu_btn(text: str, key: str) -> KeyboardButton:
    return KeyboardButton(
        text, api_kwargs={"icon_custom_emoji_id": MENU_ICON_IDS[key]}
    )


def get_main_keyboard(user_id=None):
    stk_mode = is_stk_bot()
    withdraw_label = "RÚT TIỀN" if stk_mode else "Rút Code"
    final_label = "Liên Kết STK" if stk_mode else "Link Game"
    final_icon = "bank" if stk_mode else "game"
    keyboard = [
        [_menu_btn("Tài Khoản", "account"), _menu_btn("Mời Bạn Bè", "invite")],
        [_menu_btn(withdraw_label, "withdraw"), _menu_btn("Top", "top")],
        [
            _menu_btn("Nhóm Hỗ Trợ", "support"),
            _menu_btn("Lịch Sử Giao Dịch", "history"),
        ],
        [_menu_btn(final_label, final_icon)],
    ]
    if user_id in ADMIN_IDS:
        keyboard.append([_menu_btn("Menu", "admin")])
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True)


def get_game_link_markup():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("Nhập Code Tại Đây", url=cur_game_code_url())],
        [InlineKeyboardButton("Link room tại đây", url=cur_game_room_url())],
    ])


def get_contact_keyboard():
    keyboard = [
        [KeyboardButton("📱 Chia sẻ số điện thoại", request_contact=True)]
    ]
    return ReplyKeyboardMarkup(
        keyboard, resize_keyboard=True, one_time_keyboard=True
    )


def get_miniapp_keyboard(token: str = None):
    url = MINI_APP_URL
    if token:
        url = f"{MINI_APP_URL}{'&' if '?' in MINI_APP_URL else '?'}t={token}"
    keyboard = [[
        KeyboardButton(
            "🌐 BẤM VÀO ĐÂY ĐỂ XÁC MINH IP",
            web_app=WebAppInfo(url=url),
        )
    ]]
    return ReplyKeyboardMarkup(
        keyboard, resize_keyboard=True, one_time_keyboard=True
    )


async def proceed_next_verification(
    update_or_msg, context: ContextTypes.DEFAULT_TYPE, user
):
    user_id = user.id

    if await get_verify_setting("verify_phone"):
        if not await check_phone_verified(user_id) and user_id not in ADMIN_IDS:
            await prompt_phone_verification(update_or_msg, user_id)
            return

    if await get_verify_setting("verify_ip"):
        if not await check_ip_verified(user_id) and user_id not in ADMIN_IDS:
            await prompt_ip_verification(update_or_msg, user_id)
            return

    if await get_verify_setting("verify_captcha"):
        if not await check_captcha_verified(user_id) and user_id not in ADMIN_IDS:
            if user_id in pending_captcha_users:
                return
            await send_captcha_challenge(update_or_msg, context, user_id)
            return

    if await get_verify_setting("verify_channel"):
        if user_id not in ADMIN_IDS:
            missing_channels = await get_missing_channels(context.bot, user_id)
            if missing_channels:
                buttons = build_channel_buttons(missing_channels)
                missing_text = "\n".join([
                    f"• <b>{ch}</b>" for ch in missing_channels
                ])
                msg = (
                    f"{E['BANDAGE']} <b>BẠN CHƯA THAM GIA ĐỦ CÁC KÊNH/NHÓM!</b>\n"
                    f"━━━━━━━━━━━━━━━━━━\n"
                    f"{E['WARN']} Bạn còn thiếu <b>{len(missing_channels)}</b> kênh/nhóm sau:\n\n"
                    f"{missing_text}\n\n"
                    f"{E['RIGHT']} Vui lòng tham gia đầy đủ rồi bấm nút <b>XÁC NHẬN ĐÃ THAM GIA</b> bên dưới!"
                )
                if hasattr(update_or_msg, "reply_text"):
                    await update_or_msg.reply_text(
                        msg,
                        reply_markup=InlineKeyboardMarkup(buttons),
                        parse_mode="HTML",
                    )
                else:
                    await context.bot.send_message(
                        chat_id=user_id,
                        text=msg,
                        reply_markup=InlineKeyboardMarkup(buttons),
                        parse_mode="HTML",
                    )
                return

    await finalize_user_registration(user, context)


async def handle_anti_spam(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    user = update.effective_user
    if not user or user.id in ADMIN_IDS:
        return False
    uid = user.id
    now = time.time()

    ban_until = temp_bans.get(uid)
    if ban_until:
        if now < ban_until:
            return True
        temp_bans.pop(uid, None)
        user_msg_tracker.pop(uid, None)

    timestamps = [t for t in user_msg_tracker[uid] if now - t <= SPAM_WINDOW_SECONDS]
    timestamps.append(now)
    user_msg_tracker[uid] = timestamps

    if len(timestamps) > SPAM_MAX_MESSAGES:
        temp_bans[uid] = now + TEMP_BAN_MINUTES * 60
        user_msg_tracker.pop(uid, None)
        try:
            await context.bot.send_message(
                chat_id=uid,
                text=(
                    f"{E['WARN']} <b>BẠN GỬI TIN NHẮN QUÁ NHANH!</b>\n"
                    f"Tạm khóa thao tác trong <b>{TEMP_BAN_MINUTES} phút</b>."
                ),
                parse_mode="HTML",
            )
        except Exception:
            pass
        return True
    return False


async def ensure_user_exists(update: Update):
    user = update.effective_user
    if not user:
        return None
    q = (
        "SELECT user_id, balance, username, is_banned, is_withdraw_banned, "
        "referrer_id, phone_number, " + IP_SUB + " FROM users WHERE user_id=%s"
    )
    row = await db_query(q, (user.id,), fetchone=True)
    if not row:
        await db_query(
            "INSERT INTO users (user_id, username, balance, joined_at) "
            "VALUES (%s, %s, 0, %s) ON CONFLICT (user_id) DO NOTHING",
            (user.id, user.username or "", get_now_str()),
            commit=True,
        )
        row = await db_query(q, (user.id,), fetchone=True)
    return row


async def _check_flag(user_id: int, column: str) -> bool:
    res = await db_query(
        f"SELECT {column} FROM users WHERE user_id=%s", (user_id,), fetchone=True
    )
    return bool(res and res[0] == 1)


async def check_phone_verified(user_id: int) -> bool:
    res = await db_query(
        "SELECT phone_number FROM users WHERE user_id=%s", (user_id,), fetchone=True
    )
    return bool(res and res[0])


async def check_ip_verified(user_id: int) -> bool:
    res = await db_query(
        "SELECT u.skip_ip, EXISTS(SELECT 1 FROM ip_logs l WHERE l.user_id=u.user_id) "
        "FROM users u WHERE u.user_id=%s",
        (user_id,),
        fetchone=True,
    )
    return bool(res and (res[0] == 1 or res[1]))


async def check_captcha_verified(user_id: int) -> bool:
    return await _check_flag(user_id, "captcha_verified")


async def _send_to(message_or_bot, user_id, text, reply_markup=None):
    if hasattr(message_or_bot, "reply_text"):
        await message_or_bot.reply_text(
            text, reply_markup=reply_markup, parse_mode="HTML"
        )
    else:
        await message_or_bot.send_message(
            chat_id=user_id, text=text, reply_markup=reply_markup, parse_mode="HTML"
        )


async def prompt_phone_verification(message_or_bot, user_id):
    await _send_to(
        message_or_bot,
        user_id,
        f"{E['PHONE']} <b>XÁC MINH SỐ ĐIỆN THOẠI</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"{E['WARN']} Bạn cần chia sẻ số điện thoại <b>Việt Nam (+84)</b> của chính mình để tiếp tục.\n"
        f"{E['RIGHT']} Nhấn nút <b>📱 Chia sẻ số điện thoại</b> bên dưới!",
        get_contact_keyboard(),
    )


async def _prompt_ip_verification_raw(message_or_bot, user_id):
    ip_token = new_miniapp_token()
    pending_miniapp_captcha[user_id] = {
        "token": ip_token,
        "expires_at": datetime.now() + timedelta(minutes=MINIAPP_CAPTCHA_TTL_MINUTES),
    }
    try:
        await asyncio.to_thread(_save_miniapp_token_sync, ip_token, user_id)
    except Exception as exc:
        logger.warning("Không lưu được token IP MiniApp: %s", exc)
        ip_token = None
    await _send_to(
        message_or_bot,
        user_id,
        f"{E['GLOBE']} <b>XÁC MINH IP</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"{E['WARN']} Bạn cần xác minh địa chỉ IP qua Mini App để tiếp tục.\n"
        f"{E['RIGHT']} Nhấn nút <b>🌐 BẤM VÀO ĐÂY ĐỂ XÁC MINH IP</b> bên dưới!",
        get_miniapp_keyboard(ip_token),
    )


def _make_captcha_image(code: str) -> io.BytesIO:
    w, h = 260, 100
    img = Image.new("RGB", (w, h), (245, 245, 245))
    draw = ImageDraw.Draw(img)
    font = None
    for path in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "DejaVuSans-Bold.ttf",
        "arial.ttf",
    ):
        try:
            font = ImageFont.truetype(path, 52)
            break
        except Exception:
            continue
    if font is None:
        font = ImageFont.load_default()

    for _ in range(8):
        draw.line(
            [(random.randint(0, w), random.randint(0, h)),
             (random.randint(0, w), random.randint(0, h))],
            fill=(random.randint(120, 200),) * 3,
            width=2,
        )
    x = 18
    for ch in code:
        y = random.randint(8, 24)
        draw.text(
            (x, y),
            ch,
            font=font,
            fill=(random.randint(0, 100), random.randint(0, 100), random.randint(0, 100)),
        )
        x += 46
    for _ in range(150):
        draw.point(
            (random.randint(0, w - 1), random.randint(0, h - 1)),
            fill=(random.randint(0, 255),) * 3,
        )
    bio = io.BytesIO()
    img.save(bio, format="PNG")
    bio.seek(0)
    bio.name = "captcha.png"
    return bio


async def send_captcha_challenge(update_or_msg, context: ContextTypes.DEFAULT_TYPE, user_id: int):
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    code = "".join(random.choice(alphabet) for _ in range(5))
    old = pending_captcha_users.get(user_id) or {}
    pending_captcha_users[user_id] = {
        "code": code,
        "expires_at": datetime.now() + timedelta(minutes=5),
        "attempts": old.get("attempts", 0),
    }
    await context.bot.send_photo(
        chat_id=user_id,
        photo=_make_captcha_image(code),
        caption=(
            f"{E['SHIELD']} <b>XÁC MINH CAPTCHA</b>\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"{E['RIGHT']} Nhập đúng <b>5 ký tự</b> trong ảnh (không phân biệt hoa/thường).\n"
            f"{E['HOURGLASS']} Hiệu lực: <b>5 phút</b>"
        ),
        parse_mode="HTML",
        reply_markup=ReplyKeyboardRemove(),
    )


async def handle_captcha_input(update: Update, context: ContextTypes.DEFAULT_TYPE, user_id: int, user_input: str) -> bool:
    pending = pending_captcha_users.get(user_id)
    message = update.effective_message
    user = update.effective_user
    if not pending or not message or not user:
        return False

    if datetime.now() > pending["expires_at"]:
        pending_captcha_users.pop(user_id, None)
        await message.reply_text(
            f"{E['HOURGLASS']} <b>Captcha đã hết hạn!</b> Đang tạo mã mới...",
            parse_mode="HTML",
        )
        await send_captcha_challenge(message, context, user_id)
        return True

    if user_input.strip().upper() == pending["code"]:
        pending_captcha_users.pop(user_id, None)
        try:
            await db_query(
                "UPDATE users SET captcha_verified=1 WHERE user_id=%s",
                (user_id,),
                commit=True,
            )
        except Exception:
            logger.exception("Lỗi lưu captcha_verified cho user %s (thử lại)", user_id)
            await asyncio.sleep(0.5)
            await db_query(
                "UPDATE users SET captcha_verified=1 WHERE user_id=%s",
                (user_id,),
                commit=True,
            )
        try:
            await message.reply_text(
                f"{E['CHECK']} Xác minh Captcha thành công!\n\n"
                f"{E['HOURGLASS']} Đang kiểm tra điều kiện tiếp theo...",
                parse_mode="HTML",
            )
        except Exception:
            logger.exception("Không gửi được tin 'Captcha thành công' cho user %s", user_id)
            try:
                await message.reply_text("✅ Xác minh Captcha thành công! Đang kiểm tra điều kiện tiếp theo...")
            except Exception:
                pass
        try:
            await proceed_next_verification(message, context, user)
        except Exception:
            # Captcha đã được lưu là đạt -> không bắt người dùng làm lại, chỉ cần /start
            logger.exception("Lỗi ở bước sau captcha của user %s", user_id)
            try:
                await message.reply_text(
                    "⚠️ Captcha đã đạt nhưng có lỗi nhỏ ở bước tiếp theo. Vui lòng bấm /start để tiếp tục."
                )
            except Exception:
                pass
        return True

    pending["attempts"] += 1
    if pending["attempts"] >= 5:
        pending_captcha_users.pop(user_id, None)
        await message.reply_text(
            f"{E['CROSS']} <b>Sai quá 5 lần!</b> Đang tạo captcha mới...",
            parse_mode="HTML",
        )
    else:
        await message.reply_text(
            f"{E['CROSS']} <b>Sai captcha!</b> Còn <b>{5 - pending['attempts']}</b> lần thử. Đang tạo mã mới...",
            parse_mode="HTML",
        )
    await send_captcha_challenge(message, context, user_id)
    return True


# ------------------------------------------------------------
# NHÓM HỆ THỐNG BẮT BUỘC (kiểm tra bằng BOT MẸ)
# ------------------------------------------------------------
_sys_ok_cache = {}      # user_id -> thời điểm hết hạn "đã tham gia đủ" (cache ngắn để đỡ gọi API)
_sys_prompt_ts = {}     # user_id -> lần cuối gửi nhắc (chống spam nhắc)
_sys_titles = {}        # ref -> tên nhóm (lấy lúc khởi động)
_sys_alert_ts = {"t": 0.0}
SYS_OK_TTL = 300


def _sys_label(ref: str) -> str:
    return _sys_titles.get(ref) or ref


async def _sys_alert_mother(text: str):
    """Báo admin bot mẹ (tối đa 10 phút/lần) khi bot mẹ không kiểm tra được nhóm hệ thống."""
    now = time.time()
    if now - _sys_alert_ts["t"] < 600 or MOTHER_BOT is None:
        return
    _sys_alert_ts["t"] = now
    for aid in MOTHER_ADMIN_IDS:
        try:
            await MOTHER_BOT.send_message(aid, text, parse_mode="HTML")
        except Exception:
            pass


async def _sys_is_member(bot, ref: str, user_id: int) -> bool:
    try:
        m = await bot.get_chat_member(ref, user_id)
    except TelegramError as exc:
        logger.warning("Bot mẹ không check được thành viên %s ở %s: %s", user_id, ref, exc)
        low = str(exc).lower()
        if any(k in low for k in ("chat not found", "not enough rights", "inaccessible", "not a member", "forbidden", "admin_required", "administrator")):
            await _sys_alert_mother(
                f"🚨 <b>BOT MẸ KHÔNG KIỂM TRA ĐƯỢC NHÓM HỆ THỐNG</b>\n━━━━━━━━━━━━━━━━━━\n"
                f"Nhóm: <code>{_html.escape(ref)}</code>\n"
                f"Lỗi: <code>{_html.escape(str(exc))[:200]}</code>\n\n"
                f"Hãy thêm <b>bot mẹ</b> làm <b>admin</b> của nhóm này. "
                f"Khi chưa sửa, người dùng sẽ bị báo \"chưa tham gia\"."
            )
        return False
    except Exception as exc:
        logger.warning("Lỗi check nhóm hệ thống %s: %s", ref, exc)
        return False
    if m.status in ("member", "administrator", "creator"):
        return True
    if m.status == "restricted":
        return bool(getattr(m, "is_member", True))
    return False


async def get_missing_system_groups(user_id: int):
    """Danh sách [(ref, url)] nhóm hệ thống mà user CHƯA tham gia (rỗng = đã đủ)."""
    if user_id in MOTHER_ADMIN_IDS or MOTHER_BOT is None or not SYSTEM_GROUPS:
        return []
    now = time.time()
    if _sys_ok_cache.get(user_id, 0) > now:
        return []
    results = await asyncio.gather(
        *[_sys_is_member(MOTHER_BOT, ref, user_id) for ref, _u in SYSTEM_GROUPS]
    )
    missing = [g for g, ok in zip(SYSTEM_GROUPS, results) if not ok]
    if not missing:
        if len(_sys_ok_cache) > 50000:
            for k in [k for k, v in _sys_ok_cache.items() if v < now]:
                _sys_ok_cache.pop(k, None)
        _sys_ok_cache[user_id] = now + SYS_OK_TTL
    return missing


def build_system_group_prompt(missing, ch_missing=()):
    """1 tin nhắn DUY NHẤT: nhóm HỆ THỐNG + các nhóm/kênh mà chủ bot đã thêm yêu cầu tham gia.

    missing: [(ref, url)] nhóm hệ thống chưa tham gia; ch_missing: [tên] nhóm của bot (url lấy ở CHANNEL_URLS).
    """
    items = [(_sys_label(r), u) for r, u in missing]
    for name in ch_missing:
        items.append((str(name), CHANNEL_URLS.get(name)))
    lines = "\n".join(f"• <b>{_html.escape(n)}</b>" for n, _u in items)
    text = (
        f"{E['BANDAGE']} <b>BẠN CẦN THAM GIA NHÓM/KÊNH BẮT BUỘC!</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"{E['WARN']} Để sử dụng bot, bạn <b>bắt buộc</b> tham gia <b>{len(items)}</b> nhóm/kênh sau:\n\n"
        f"{lines}\n\n"
        f"{E['RIGHT']} Tham gia xong hãy bấm nút <b>XÁC NHẬN ĐÃ THAM GIA</b> bên dưới!"
    )
    rows = [
        [ibtn(f"Tham gia {n}"[:60], random.choice(JOIN_BTN_EMOJI_IDS), url=u)]
        for n, u in items if u
    ]
    rows.append([ibtn("XÁC NHẬN ĐÃ THAM GIA", CONFIRM_JOIN_EMOJI_ID, callback_data="verify_sys")])
    return text, InlineKeyboardMarkup(rows)


async def _bot_channels_missing(bot, user_id: int):
    """Nhóm/kênh do CHỦ BOT CON thêm (/addgroup) mà user chưa tham gia. Bot mẹ / admin / tắt check -> rỗng."""
    c = CUR.get()
    if c is None or c.kind != "child" or user_id in ADMIN_IDS:
        return []
    try:
        if not await get_verify_setting("verify_channel"):
            return []
        return await get_missing_channels(bot, user_id)
    except Exception as exc:
        logger.warning("Không kiểm tra được nhóm bắt buộc của bot: %s", exc)
        return []


async def save_pending_ref(user_id: int, ref_id: int):
    await db_query(
        "INSERT INTO pending_refs (user_id, referrer_id, created_at) VALUES (%s,%s,%s) "
        "ON CONFLICT (user_id) DO UPDATE SET referrer_id=EXCLUDED.referrer_id, created_at=EXCLUDED.created_at",
        (user_id, ref_id, int(time.time())), commit=True,
    )


async def pop_pending_ref(user_id: int):
    row = await db_query(
        "DELETE FROM pending_refs WHERE user_id=%s RETURNING referrer_id, created_at",
        (user_id,), fetchone=True, commit=True,
    )
    if row and time.time() - int(row[1]) <= 3 * 86400:
        return int(row[0])
    return None


async def sys_group_gate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Chạy TRƯỚC mọi handler (group -2) ở bot mẹ và MỌI bot con: chưa tham gia đủ nhóm hệ thống
    thì chỉ hiện nhắc tham gia và chặn mọi thao tác khác."""
    user = update.effective_user
    chat = update.effective_chat
    if not user or not chat or chat.type != "private":
        return
    if not (update.message or update.callback_query):
        return
    if user.id in MOTHER_ADMIN_IDS or MOTHER_BOT is None:
        return
    q = update.callback_query
    if q and (q.data or "") == "verify_sys":
        return
    missing = await get_missing_system_groups(user.id)
    if not missing:
        return
    msg0 = update.message
    if msg0 and msg0.text and msg0.text.startswith("/start"):
        p = msg0.text.split()
        c0 = CUR.get()
        if len(p) > 1 and p[1].isdigit() and c0 is not None and c0.kind == "child":
            try:
                await save_pending_ref(user.id, int(p[1]))
            except Exception:
                logger.exception("Không lưu được referrer tạm")
    now = time.time()
    if now - _sys_prompt_ts.get(user.id, 0) >= 3:
        _sys_prompt_ts[user.id] = now
        if len(_sys_prompt_ts) > 50000:
            _sys_prompt_ts.clear()
        ch_missing = await _bot_channels_missing(context.bot, user.id)
        text, markup = build_system_group_prompt(missing, ch_missing)
        try:
            if q:
                await q.answer(f"Bạn cần tham gia {len(missing) + len(ch_missing)} nhóm/kênh để tiếp tục!", show_alert=True)
            await context.bot.send_message(chat.id, text, parse_mode="HTML", reply_markup=markup)
        except Exception as exc:
            logger.warning("Không gửi được nhắc nhóm hệ thống cho %s: %s", user.id, exc)
    raise ApplicationHandlerStop


async def sys_verify_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not q or not q.from_user:
        return
    uid = q.from_user.id
    missing = await get_missing_system_groups(uid)
    ch_missing = await _bot_channels_missing(context.bot, uid)
    if missing or ch_missing:
        text, markup = build_system_group_prompt(missing, ch_missing)
        try:
            await q.answer("Bạn vẫn chưa tham gia đủ nhóm!", show_alert=True)
        except Exception:
            pass
        try:
            await q.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
        except Exception:
            pass
        return
    try:
        await q.answer("✅ Đã xác nhận tham gia!")
    except Exception:
        pass
    try:
        await q.delete_message()
    except Exception:
        pass
    try:
        await context.bot.send_message(
            uid,
            f"{E['CHECK2']} <b>XÁC NHẬN THÀNH CÔNG!</b>\nBạn đã tham gia đủ nhóm/kênh bắt buộc. "
            f"Bấm /start để tiếp tục.",
            parse_mode="HTML",
        )
    except Exception:
        pass


def register_system_gate(app):
    app.add_handler(CallbackQueryHandler(sys_verify_callback, pattern=r"^verify_sys$"), group=-2)
    app.add_handler(TypeHandler(Update, sys_group_gate), group=-2)


async def check_system_groups_setup(bot, notify: bool = True) -> str:
    """Kiểm tra bot mẹ đã là admin các nhóm hệ thống chưa; lấy tên nhóm để hiển thị."""
    lines, bad = [], 0
    for ref, _u in SYSTEM_GROUPS:
        is_ad, status, chat = await check_bot_admin(bot, ref)
        if chat is not None and chat.title:
            _sys_titles[ref] = chat.title
        if is_ad:
            lines.append(f"✅ <code>{_html.escape(ref)}</code> — bot mẹ là admin")
        else:
            bad += 1
            lines.append(f"❌ <code>{_html.escape(ref)}</code> — <code>{_html.escape(str(status))[:80]}</code>")
    report = "🛡 <b>NHÓM HỆ THỐNG BẮT BUỘC</b>\n━━━━━━━━━━━━━━━━━━\n" + "\n".join(lines)
    if bad:
        report += "\n\n⚠️ Hãy thêm <b>bot mẹ</b> làm <b>admin</b> các nhóm ❌ ở trên, nếu không người dùng sẽ không xác minh được."
        if notify and MOTHER_BOT is not None:
            _sys_alert_ts["t"] = 0.0
            await _sys_alert_mother(report)
    return report


async def _is_member(bot, chat_ref: str, user_id: int) -> bool:
    try:
        m = await bot.get_chat_member(_api_chat_id(chat_ref), user_id)
        if m.status in ("member", "administrator", "creator"):
            return True
        if m.status == "restricted":
            return bool(getattr(m, "is_member", True))
        return False
    except Exception as exc:
        logger.warning("Không check được thành viên %s ở %s: %s", user_id, chat_ref, exc)
        return False


async def get_missing_channels(bot, user_id: int):
    """Kiểm tra kênh bắt buộc của từng bot bằng BOT MẸ; tuyệt đối không dùng bot con."""
    rows = await get_required_channels()
    if not rows:
        return []
    if MOTHER_BOT is None:
        return [title or ref for _rid, ref, title, _url in rows]
    results = await asyncio.gather(*[_is_member(MOTHER_BOT, r[1], user_id) for r in rows])
    missing = []
    for (rid, ref, title, url), joined in zip(rows, results):
        if not joined:
            name = title or ref
            missing.append(name)
            CHANNEL_URLS[name] = url or (
                f"https://t.me/{ref.lstrip('@')}" if ref.startswith("@") else None
            )
    return missing


def build_channel_buttons(missing_channels):
    buttons = []
    for name in missing_channels:
        url = CHANNEL_URLS.get(name)
        if url:
            buttons.append([ibtn(f"Tham gia {name}"[:60], random.choice(JOIN_BTN_EMOJI_IDS), url=url)])
    buttons.append([ibtn("XÁC NHẬN ĐÃ THAM GIA", CONFIRM_JOIN_EMOJI_ID, callback_data="verify_join")])
    return buttons


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await handle_anti_spam(update, context):
        return
    user = update.effective_user
    chat = update.effective_chat
    if not user or not chat:
        return
    user_stk_state.pop(user.id, None)   # /start luôn thoát mọi bước nhập STK đang dở
    if chat.type != "private":
        await db_query(
            "INSERT INTO groups(chat_id) VALUES(%s) ON CONFLICT (chat_id) DO NOTHING",
            (chat.id,),
            commit=True,
        )
        return
    if await is_maintenance() and user.id not in ADMIN_IDS:
        await update.message.reply_text(
            f"{E['BANDAGE']} <b>HỆ THỐNG ĐANG BẢO TRÌ</b>\n"
            f"Bot đang thực hiện nâng cấp định kỳ, vui lòng quay lại sau!",
            parse_mode="HTML",
        )
        return

    db_user = await db_query(
        "SELECT user_id, is_banned, referrer_id, phone_number, " + IP_SUB + ", skip_ip, captcha_verified FROM users WHERE user_id=%s",
        (user.id,),
        fetchone=True,
    )

    if db_user and db_user[1] == 1:
        user_ip = (
            db_user[4] if (len(db_user) > 4 and db_user[4]) else "Không xác định"
        )
        await update.message.reply_text(
            f"{E['GLOBE']} <b>PHÁT HIỆN TRÙNG IP!</b>\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"Địa chỉ IP <code>{user_ip}</code> đã được tài khoản khác sử dụng.\n"
            f"Tài khoản của bạn đã bị <b>khóa vĩnh viễn</b> do trùng IP và full thông tin!",
            parse_mode="HTML",
            reply_markup=ReplyKeyboardRemove(),
        )
        return

    ref_candidate = None
    if context.args:
        try:
            ref_candidate = int(context.args[0])
        except (ValueError, TypeError):
            pass
    saved_ref = await pop_pending_ref(user.id)
    if ref_candidate is None:
        ref_candidate = saved_ref

    async def _valid_ref(rid):
        if not rid or rid == user.id:
            return None
        r = await db_query("SELECT user_id FROM users WHERE user_id=%s", (rid,), fetchone=True)
        return rid if r else None

    if not db_user:
        referrer_id = await _valid_ref(ref_candidate)
        await db_query(
            "INSERT INTO users (user_id, username, balance, referrer_id, joined_at) "
            "VALUES (%s, %s, 0, %s, %s) ON CONFLICT (user_id) DO NOTHING",
            (user.id, user.username or "", referrer_id, get_now_str()),
            commit=True,
        )
    else:
        await db_query(
            "UPDATE users SET username=%s WHERE user_id=%s",
            (user.username or "", user.id), commit=True,
        )
        # User đã lỡ được tạo (bấm menu trước), chưa có người mời và chưa xác minh gì
        if ref_candidate and not db_user[2] and not db_user[3]:
            rid = await _valid_ref(ref_candidate)
            if rid:
                await db_query(
                    "UPDATE users SET referrer_id=%s WHERE user_id=%s AND referrer_id IS NULL",
                    (rid, user.id), commit=True,
                )

    await proceed_next_verification(update.message, context, user)


async def verify_join_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query
    if not query:
        return
    user = query.from_user
    try:
        await query.answer()
    except Exception:
        pass
    if await is_maintenance() and user.id not in ADMIN_IDS:
        try:
            await query.answer("🔴 Hệ thống đang bảo trì.", show_alert=True)
        except Exception:
            pass
        return

    missing_channels = await get_missing_channels(context.bot, user.id)
    if missing_channels:
        buttons = build_channel_buttons(missing_channels)
        missing_text = "\n".join([f"• <b>{ch}</b>" for ch in missing_channels])
        try:
            await query.edit_message_text(
                f"{E['BANDAGE']} <b>BẠN CHƯA THAM GIA ĐỦ CÁC KÊNH/NHÓM!</b>\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"{E['WARN']} Bạn vẫn chưa tham gia đủ <b>{len(missing_channels)}</b> kênh/nhóm sau:\n\n"
                f"{missing_text}\n\n"
                f"{E['RIGHT']} Vui lòng tham gia đầy đủ rồi bấm nút bên dưới để xác nhận lại!",
                reply_markup=InlineKeyboardMarkup(buttons),
                parse_mode="HTML",
            )
        except Exception:
            pass
        return

    if await get_verify_setting("verify_captcha") and not await check_captcha_verified(
        user.id
    ):
        try:
            await query.delete_message()
        except Exception:
            pass
        await send_captcha_challenge(query.message, context, user.id)
    else:
        try:
            await query.delete_message()
        except Exception:
            pass
        await finalize_user_registration(user, context)


async def contact_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    user = update.effective_user
    if not message or not message.contact or not user:
        return
    contact = message.contact
    if contact.user_id != user.id:
        await message.reply_text(
            f"{E['CROSS']} <b>Số điện thoại xác minh không thuộc về tài khoản Telegram này!</b>",
            parse_mode="HTML",
            reply_markup=get_contact_keyboard(),
        )
        return
    phone = contact.phone_number or ""
    if not (phone.startswith("84") or phone.startswith("+84")):
        await message.reply_text(
            f"{E['CROSS']} <b>Yêu cầu bị từ chối!</b>\nHệ thống chỉ chấp nhận số điện thoại Việt Nam (+84).",
            parse_mode="HTML",
            reply_markup=get_contact_keyboard(),
        )
        return
    full_name = f"{user.first_name or ''} {user.last_name or ''}".strip()
    if len(full_name) > 20:
        await message.reply_text(
            f"{E['CROSS']} <b>Tên hiển thị không hợp lệ!</b>\n"
            f"Tên tài khoản của bạn hiện dài <b>{len(full_name)}</b> ký tự (yêu cầu không quá 20 ký tự).\n"
            f"Vui lòng đổi lại tên hiển thị ngắn hơn và thử lại!",
            parse_mode="HTML",
            reply_markup=get_contact_keyboard(),
        )
        return
    if not user.username:
        await message.reply_text(
            f"{E['CROSS']} <b>Chưa thiết lập Username!</b>\n"
            f"Tài khoản của bạn chưa cài đặt username (@username).\n"
            f"Vui lòng truy cập Cài đặt Telegram -> Tạo Username rồi nhấn xác minh lại!",
            parse_mode="HTML",
            reply_markup=get_contact_keyboard(),
        )
        return
    try:
        user_photos = await context.bot.get_user_profile_photos(user.id, limit=1)
        if user_photos.total_count == 0:
            await message.reply_text(
                f"{E['CROSS']} <b>Thiếu ảnh đại diện!</b>\n"
                f"Tài khoản của bạn cần phải có ảnh đại diện (avatar).\n"
                f"Vui lòng cập nhật ảnh đại diện cho Telegram rồi thử lại!",
                parse_mode="HTML",
                reply_markup=get_contact_keyboard(),
            )
            return
    except Exception as exc:
        logger.warning(f"Lỗi kiểm tra avatar user {user.id}: {exc}")

    await db_query(
        "UPDATE users SET phone_number=%s WHERE user_id=%s",
        (phone, user.id),
        commit=True,
    )
    await message.reply_text(
        f"{E['CHECK']} Xác minh số điện thoại thành công!\n\n"
        f"{E['HOURGLASS']} Đang kiểm tra điều kiện tiếp theo...",
        parse_mode="HTML",
        reply_markup=ReplyKeyboardRemove(),
    )
    await proceed_next_verification(message, context, user)


async def web_app_data_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Nhận dữ liệu từ Mini App xác minh IP (đã bỏ Captcha/Camera/CCCAM)."""
    message = update.effective_message
    user = update.effective_user
    if not message or not message.web_app_data or not user:
        return
    try:
        try:
            data = json.loads(message.web_app_data.data)
        except Exception:
            data = {}
        if not isinstance(data, dict):
            data = {}

        token = str(data.get("token") or "")
        _st_ip = get_miniapp_state(token) if token else None
        # Chỉ chấp nhận kết quả gửi từ Mini App sau khi CAPTCHA đã được server xác nhận.
        if (
            not _st_ip
            or int(_st_ip.get("uid", 0)) != int(user.id)
            or not _st_ip.get("captcha_ok")
        ):
            await message.reply_text(
                f"{E['CROSS']} Phiên xác minh không hợp lệ hoặc CAPTCHA chưa hoàn tất. Vui lòng mở lại nút xác minh IP.",
                parse_mode="HTML",
            )
            return

        user_ip = (_st_ip or {}).get("ip") if (_st_ip and _st_ip.get("ip_ok")) else ""

        if user_ip:
            # IP lưu ở bảng ip_logs (không ghi vào thông tin tài khoản)
            result = await register_user_ip(user.id, user_ip)
            if result and result["duplicate"]:
                # Âm thầm khóa rút code + báo admin, KHÔNG báo gì cho người dùng
                for locked_id in result["locked_ids"]:
                    user_withdraw_state.pop(locked_id, None)
        elif not user_id_is_admin(user.id) and not await check_ip_verified(user.id):
            # IP có thể đã được ghi ngay lúc mở Mini App (ip_logs) -> chỉ báo lỗi nếu chưa có
            await message.reply_text(
                f"{E['CROSS']} Không lấy được thông tin IP. Vui lòng thử lại!",
                parse_mode="HTML",
            )
            return

        if await get_verify_setting("verify_captcha"):
            await db_query(
                "UPDATE users SET captcha_verified=1 WHERE user_id=%s",
                (user.id,),
                commit=True,
            )

        pending_miniapp_captcha.pop(user.id, None)
        pending_miniapp_ip.pop(user.id, None)
        if token:
            with _miniapp_state_lock:
                miniapp_state.pop(token, None)

        await message.reply_text(
            f"{E['CHECK']} Xác minh IP thành công!\n\n"
            f"{E['HOURGLASS']} Đang kiểm tra điều kiện tiếp theo...",
            parse_mode="HTML",
            reply_markup=ReplyKeyboardRemove(),
        )
        await proceed_next_verification(message, context, user)

    except Exception as exc:
        logger.exception("Lỗi khi xử lý dữ liệu từ MiniApp: %s", exc)
        try:
            await message.reply_text(
                f"{E['CROSS']} Có lỗi xảy ra trong quá trình xác minh.",
                parse_mode="HTML",
            )
        except Exception:
            logger.exception("Không gửi được thông báo lỗi xác minh MiniApp cho user %s", getattr(user, "id", "?"))


async def _unlock_ref_later(bot, uid: int, seconds: int):
    await asyncio.sleep(seconds)
    if uid in temp_locked_refs:
        temp_locked_refs.discard(uid)
        await db_query(
            "UPDATE users SET is_banned=0, is_withdraw_banned=0 WHERE user_id=%s",
            (uid,),
            commit=True,
        )
        try:
            await bot.send_message(
                chat_id=uid,
                text="✅ Tài khoản của bạn đã được mở khóa. Vui lòng không mời bạn bè quá nhanh.",
            )
        except Exception:
            pass


async def check_fast_invite(bot, ref_id: int):
    # Gọi sau khi người mời vừa nhận thưởng. Mời quá nhanh thì khóa người mời.
    if not ref_id or ref_id in ADMIN_IDS:
        return
    now = datetime.now(TIMEZONE)
    for need, window, lock_sec in FAST_INVITE_RULES:
        cutoff = (now - timedelta(seconds=window)).strftime("%Y-%m-%d %H:%M:%S")
        row = await db_query(
            "SELECT COUNT(*) FROM transactions WHERE user_id=%s "
            "AND type='Thưởng Mời Bạn' AND status='Thành công' AND created_at >= %s",
            (ref_id, cutoff),
            fetchone=True,
        )
        if not (row and row[0] >= need):
            continue

        info = await db_query(
            "SELECT username, is_banned FROM users WHERE user_id=%s",
            (ref_id,),
            fetchone=True,
        )
        if info and info[1] == 1 and ref_id not in temp_locked_refs:
            return  # đã bị khóa vĩnh viễn từ trước

        await db_query(
            "UPDATE users SET is_banned=1, is_withdraw_banned=1 WHERE user_id=%s",
            (ref_id,),
            commit=True,
        )
        user_withdraw_state.pop(ref_id, None)

        if lock_sec is None:
            temp_locked_refs.discard(ref_id)  # nâng lên khóa vĩnh viễn
            duration = "vĩnh viễn"
            user_text = (
                "🚨 <b>TÀI KHOẢN CỦA BẠN ĐÃ BỊ KHÓA!</b>\n━━━━━━━━━━━━━━━━━━\n"
                f"Lý do: mời bạn bè quá nhanh ({need} người trong {window} giây).\n"
                "Cần hỗ trợ nhắn qua @dgfrutil"
            )
        else:
            temp_locked_refs.add(ref_id)
            duration = f"{lock_sec // 60} phút" if lock_sec >= 60 else f"{lock_sec} giây"
            user_text = (
                "⚠️ <b>TÀI KHOẢN BỊ KHÓA TẠM THỜI!</b>\n━━━━━━━━━━━━━━━━━━\n"
                f"Lý do: mời bạn bè quá nhanh ({need} người trong {window} giây).\n"
                f"Thời gian khóa: <b>{duration}</b>."
            )
            asyncio.create_task(_unlock_ref_later(bot, ref_id, lock_sec))

        try:
            await bot.send_message(chat_id=ref_id, text=user_text, parse_mode="HTML")
        except Exception:
            pass

        uname = f"@{_html.escape(info[0])}" if info and info[0] else "N/A"
        admin_text = (
            "🚨 <b>MỜI BẠN BÈ QUÁ NHANH - ĐÃ TỰ KHÓA NGƯỜI MỜI</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"Người mời: {uname} | <code>{ref_id}</code>\n"
            f"Vi phạm: {need} người trong {window} giây\n"
            f"Hình thức: khóa <b>{duration}</b>\n"
            f"Mở khóa: <code>/unall {ref_id}</code>"
        )
        for admin_id in list(ADMIN_IDS):
            await asyncio.to_thread(_send_tg_sync, admin_id, admin_text)
        return


async def finalize_user_registration(user, context: ContextTypes.DEFAULT_TYPE):
    try:
        chat_full = await context.bot.get_chat(user.id)
        bio = chat_full.bio or ""
        if BIO_FLAG in bio.lower():
            db_user_info = await db_query(
                "SELECT referrer_id FROM users WHERE user_id=%s",
                (user.id,),
                fetchone=True,
            )
            referrer_id = db_user_info[0] if db_user_info else None

            await db_query(
                "UPDATE users SET is_banned=1, is_withdraw_banned=1 WHERE user_id=%s",
                (user.id,),
                commit=True,
            )

            if referrer_id:
                await db_query(
                    "UPDATE users SET is_banned=1, is_withdraw_banned=1 WHERE user_id=%s",
                    (referrer_id,),
                    commit=True,
                )
                try:
                    await context.bot.send_message(
                        chat_id=referrer_id,
                        text="🚨 <b>TÀI KHOẢN CỦA BẠN ĐÃ BỊ KHÓA VĨNH VIỄN!</b>\n━━━━━━━━━━━━━━━━━━\nBuff ref khoá vĩnh viễn, cần hỗ trợ nhắn qua @dgfrutil",
                        parse_mode="HTML",
                    )
                except Exception:
                    pass

            await context.bot.send_message(
                chat_id=user.id,
                text=f"🚨 <b>TÀI KHOẢN CỦA BẠN ĐÃ BỊ KHÓA VĨNH VIỄN!</b>\n━━━━━━━━━━━━━━━━━━\nLý do: Phát hiện tiểu sử (`bio`) chứa `@Lienminhvietnam`.",
                parse_mode="HTML",
                reply_markup=ReplyKeyboardRemove(),
            )
            return
    except Exception as exc:
        logger.warning(
            f"Lỗi kiểm tra bio khi đăng ký cho user {user.id}: {exc}"
        )

    db_user = await db_query(
        "SELECT referrer_id FROM users WHERE user_id=%s",
        (user.id,),
        fetchone=True,
    )
    if db_user and db_user[0]:
        ref_id = db_user[0]
        reward_amount = cur_ref_reward()
        try:

            def reward_referrer(cursor):
                cursor.execute("SELECT pg_advisory_xact_lock(%s)", (int(user.id),))
                detail_exact = f"Mời {user.id}"
                cursor.execute(
                    "SELECT id FROM transactions WHERE user_id=%s AND type='Thưởng Mời Bạn' AND details=%s",
                    (ref_id, detail_exact),
                )
                if cursor.fetchone():
                    return False
                cursor.execute(
                    "INSERT INTO transactions (user_id, type, amount, status, created_at, details) VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                    (
                        ref_id,
                        "Thưởng Mời Bạn",
                        reward_amount,
                        "Thành công",
                        get_now_str(),
                        detail_exact,
                    ),
                )
                if cursor.rowcount == 0:
                    return False
                cursor.execute(
                    "UPDATE users SET balance = balance + %s WHERE user_id=%s",
                    (reward_amount, ref_id),
                )
                return True

            rewarded = await db_transaction(reward_referrer)
            if rewarded:
                username_str = (
                    f"@{user.username}" if user.username else str(user.id)
                )
                try:
                    await context.bot.send_message(
                        chat_id=ref_id,
                        text=(
                            f"{E['LOVE_FACE']} <b>THƯỞNG MỜI BẠN BÈ!</b>\n"
                            f"{E['MONEY_FLY']} Bạn nhận được <b>+{reward_amount:,}đ</b>\n"
                            f"{E['RIGHT']} Từ người dùng: <b>{username_str}</b>"
                        ),
                        parse_mode="HTML",
                    )
                except Exception as exc:
                    logger.warning("Không gửi được thông báo referrer: %s", exc)

                await check_fast_invite(context.bot, ref_id)
        except Exception as exc:
            logger.exception("Lỗi transaction thưởng giới thiệu: %s", exc)

    await context.bot.send_message(
        chat_id=user.id,
        text=(
            f"{E['CHECK2']} <b>XÁC MINH THÀNH CÔNG!</b>\n"
            f"{E['TOP']} <b>Chào mừng bạn đã gia nhập hệ thống Bot VIP!</b>"
        ),
        reply_markup=get_main_keyboard(user.id),
        parse_mode="HTML",
    )


def is_stk_bot() -> bool:
    """Bot STK có menu rút tiền; bot Code giữ nguyên luồng mua code cũ."""
    try:
        return str(cur_ctx().cfg.get("bot_type") or "code").lower() == "stk"
    except RuntimeError:
        return False


async def get_withdraw_account(user_id: int):
    return await db_query(
        "SELECT bank_code, account_number, account_name FROM withdraw_accounts WHERE user_id=%s",
        (user_id,), fetchone=True,
    )


def _mask_account_number(value: str) -> str:
    value = str(value or "")
    return ("•" * max(0, len(value) - 4)) + value[-4:]


# VietQR Quick Link nhận được BIN, mã NAPAS hoặc tên viết tắt/tên thường gọi của ngân hàng.
# Người dùng chỉ cần nhập tên ngắn (ví dụ: mb), bot tự chuẩn hóa thành tên ngân hàng dùng cho QR.
_VIETQR_BANK_ALIASES = {
    "mb": "mbbank", "mbbank": "mbbank", "mb bank": "mbbank",
    "vcb": "vietcombank", "vietcombank": "vietcombank",
    "bidv": "bidv",
    "acb": "acb",
    "tcb": "techcombank", "techcombank": "techcombank",
    "icb": "vietinbank", "vietinbank": "vietinbank",
    "vba": "agribank", "agribank": "agribank",
    "vp": "vpbank", "vpbank": "vpbank", "vpb": "vpbank",
    "tpb": "tpbank", "tpbank": "tpbank",
    "stb": "sacombank", "sacombank": "sacombank",
    "msb": "msb", "maritimebank": "msb",
    "ocb": "ocb", "hdb": "hdbank", "hdbank": "hdbank",
    "vib": "vib", "shb": "shb", "eib": "eximbank", "eximbank": "eximbank",
    "seab": "seabank", "seabank": "seabank",
    "bab": "bacabank", "bacabank": "bacabank",
    "nab": "namabank", "namabank": "namabank",
    "kienlongbank": "kienlongbank", "klb": "kienlongbank",
    "pvcombank": "pvcombank", "pvcb": "pvcombank",
    "vccb": "vietcapitalbank", "vietcapitalbank": "vietcapitalbank",
    "cake": "cake", "timo": "timo",
}


def _normalize_vietqr_bank_id(value: str):
    """Chuẩn hóa tên/mã ngắn ngân hàng; không yêu cầu người dùng biết BIN."""
    raw = re.sub(r"\s+", " ", str(value or "").strip()).lower()
    if not raw:
        return None
    if raw in _VIETQR_BANK_ALIASES:
        return _VIETQR_BANK_ALIASES[raw]
    # Vẫn cho phép mã NAPAS/tên viết tắt khác để hỗ trợ ngân hàng trong danh sách VietQR.
    compact = re.sub(r"[\s_-]+", "", raw)
    if re.fullmatch(r"[a-z0-9]{2,24}", compact):
        return compact
    return None


def _make_vietqr_url(bank_code: str, account_number: str, amount: int, memo: str, account_name: str) -> str:
    """Tạo URL ảnh VietQR; BANK_ID dùng tên/mã ngắn, không cần BIN."""
    bank = urllib.parse.quote(str(bank_code).lower(), safe="")
    account = urllib.parse.quote(str(account_number), safe="")
    params = urllib.parse.urlencode({
        "amount": str(int(amount)),
        "addInfo": memo,
        "accountName": account_name,
    })
    return f"https://img.vietqr.io/image/{bank}-{account}-compact2.png?{params}"


def stk_cancel_markup() -> InlineKeyboardMarkup:
    """Nút thoát hiển thị dưới mọi bước nhập STK / số tiền rút để không bị kẹt."""
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("❌ Thoát / Hủy", callback_data="stk_flow_cancel")]]
    )


def _stk_set_state(user_id: int, action: str):
    user_stk_state[user_id] = {"action": action, "ts": time.time()}


_STK_CANCEL_WORDS = {
    "huy", "hủy", "thoat", "thoát", "cancel", "exit", "back", "quay lai", "quay lại",
    "thoát / hủy", "thoat / huy",
}


def _stk_core_text(raw: str) -> str:
    """Bỏ emoji / ký tự đầu dòng (❌, /, •...) để so khớp từ khóa."""
    return re.sub(r"^[^\w]+", "", raw or "").strip()


def _stk_is_cancel_text(raw: str) -> bool:
    return _stk_core_text(raw).lower() in _STK_CANCEL_WORDS


def _stk_is_menu_text(raw: str, user_id: int) -> bool:
    """Người dùng bấm 1 nút menu khác -> tự thoát bước nhập, không bị coi là dữ liệu nhập."""
    core = _stk_core_text(raw)
    if core in MENU_BUTTON_TEXTS or (raw or "").strip() in MENU_BUTTON_TEXTS:
        return True
    return user_id in ADMIN_IDS and is_admin_kb_text(raw or "")


def _fmt_tx_details(tx_type: str, details) -> str:
    """Hiển thị gọn chi tiết giao dịch; lệnh rút STK không lộ JSON thô / số tài khoản đầy đủ."""
    if tx_type != "Rút Tiền STK":
        return str(details or "Không có")
    try:
        d = json.loads(details or "{}")
    except Exception:
        return "Không có"
    parts = []
    if d.get("bank_code") and d.get("account_number"):
        parts.append(f"{d['bank_code']} {_mask_account_number(d['account_number'])}")
    if d.get("transfer_memo"):
        parts.append(f"ND: {d['transfer_memo']}")
    if d.get("rejection_reason"):
        parts.append(f"Lý do từ chối: {d['rejection_reason']}")
    if d.get("note"):
        parts.append(str(d["note"]))
    return " | ".join(parts) or "Không có"


async def prompt_stk_link(message, user_id: int):
    _stk_set_state(user_id, "link")
    await message.reply_text(
        f"{E['BANK']} <b>LIÊN KẾT TÀI KHOẢN NGÂN HÀNG</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "Chỉ cần nhập tên viết tắt ngân hàng, số tài khoản và tên chủ tài khoản (cách nhau bằng dấu cách):\n\n"
        "<code>TÊN NGÂN HÀNG  SỐ TÀI KHOẢN  TÊN CHỦ TÀI KHOẢN</code>\n\n"
        "Ví dụ: <code>mb 57365 nguyen van a</code>\n"
        "Ví dụ khác: <code>vcb 0123456789 nguyen van a</code>\n\n"
        "Không cần nhập mã BIN. Bot tự nhận diện tên/mã ngân hàng để tạo QR. Số tài khoản tối đa 19 ký tự.\n"
        "Hãy kiểm tra kỹ thông tin; bot không tự xác minh chủ tài khoản tại ngân hàng. Bạn có thể gửi lại để cập nhật.\n\n"
        "Bấm <b>❌ Thoát / Hủy</b> hoặc gõ <code>hủy</code> (hay bấm nút menu khác) để thoát.",
        parse_mode="HTML",
        reply_markup=stk_cancel_markup(),
    )


async def _create_stk_withdraw_order(user, amount: int, context, message):
    account = await get_withdraw_account(user.id)
    if not account:
        await prompt_stk_link(message, user.id)
        return
    bank_code, account_number, account_name = account
    # VietQR addInfo: sáu chữ cái in hoa, không dấu, không ký tự đặc biệt.
    memo = "".join(secrets.choice(string.ascii_uppercase) for _ in range(6))
    details = {
        "bank_code": bank_code,
        "account_number": account_number,
        "account_name": account_name,
        "transfer_memo": memo,
        "requested_at": get_now_str(),
    }

    def create(cursor):
        cursor.execute(
            "UPDATE users SET balance=balance-%s "
            "WHERE user_id=%s AND balance >= %s AND is_banned=0 AND is_withdraw_banned=0 "
            "RETURNING balance",
            (amount, user.id, amount),
        )
        row = cursor.fetchone()
        if not row:
            return ("INSUFFICIENT", None)
        cursor.execute(
            "INSERT INTO transactions (user_id,type,amount,status,created_at,details) "
            "VALUES (%s,'Rút Tiền STK',%s,'Chờ duyệt',%s,%s) RETURNING id",
            (user.id, amount, get_now_str(), json.dumps(details, ensure_ascii=False)),
        )
        return ("OK", cursor.fetchone()[0])

    try:
        status, order_id = await db_transaction(create)
    except Exception as exc:
        # Chỉ mục unique chặn hai lệnh rút đang chờ của cùng một người.
        pending = await db_query(
            "SELECT id FROM transactions WHERE user_id=%s AND type='Rút Tiền STK' AND status='Chờ duyệt' LIMIT 1",
            (user.id,), fetchone=True,
        )
        if pending:
            await message.reply_text(
                f"{E['HOURGLASS']} Bạn đang có lệnh rút <b>#{pending[0]}</b> chờ admin duyệt. "
                "Vui lòng đợi xử lý xong rồi tạo lệnh mới.", parse_mode="HTML",
                reply_markup=_stk_wd_cancel_markup(pending[0]),
            )
            return
        logger.exception("Không tạo được lệnh rút STK cho user %s: %s", user.id, exc)
        await message.reply_text(f"{E['CROSS']} Không tạo được lệnh rút tiền. Vui lòng thử lại.", parse_mode="HTML")
        return

    if status == "INSUFFICIENT":
        fresh = await db_query("SELECT balance FROM users WHERE user_id=%s", (user.id,), fetchone=True)
        current = int(fresh[0]) if fresh else 0
        await message.reply_text(
            f"{E['CROSS']} Số dư không đủ hoặc tài khoản đang bị khóa rút. "
            f"Số dư hiện tại: <b>{current:,}đ</b>.", parse_mode="HTML",
        )
        return

    qr_url = _make_vietqr_url(bank_code, account_number, amount, memo, account_name)
    caption = (
        f"{E['MONEY']} <b>LỆNH RÚT TIỀN STK CHỜ DUYỆT</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"{E['INBOX']} Mã lệnh: <code>#{order_id}</code>\n"
        f"{E['TARGET']} Người rút: <a href=\"tg://user?id={user.id}\">{_html.escape(user.full_name or str(user.id))}</a>\n"
        f"{E['DEV']} Username: @{_html.escape(user.username or 'Không có')}\n"
        f"{E['MONEY']} Số tiền: <b>{amount:,}đ</b>\n"
        f"{E['BANK']} Ngân hàng: <code>{_html.escape(bank_code)}</code>\n"
        f"{E['CARD']} Số tài khoản: <code>{_html.escape(account_number)}</code>\n"
        f"{E['RIGHT']} Chủ tài khoản: <b>{_html.escape(account_name)}</b>\n"
        f"{E['CLIP']} Nội dung chuyển khoản: <code>{memo}</code> (6 ký tự)\n\n"
        "Quét QR để chuyển khoản. Chỉ bấm <b>Duyệt</b> sau khi đã chuyển tiền thành công."
    )
    markup = InlineKeyboardMarkup([[
        abtn("Duyệt rút tiền", "MEDAL", callback_data=f"stk_withdraw_approve_{order_id}"),
        abtn("Từ chối", "CROSS", callback_data=f"stk_withdraw_reject_{order_id}"),
    ]])
    sent = 0
    for admin_id in order_admin_ids():
        try:
            await context.bot.send_photo(
                chat_id=admin_id, photo=qr_url, caption=caption,
                parse_mode="HTML", reply_markup=markup,
            )
            sent += 1
        except Exception as exc:
            logger.warning("Không gửi được QR rút tiền tới admin %s: %s", admin_id, exc)
            try:
                await context.bot.send_message(
                    chat_id=admin_id, text=caption + f"\n\n<a href=\"{_html.escape(qr_url, quote=True)}\">Mở ảnh QR VietQR</a>",
                    parse_mode="HTML", reply_markup=markup, disable_web_page_preview=False,
                )
                sent += 1
            except Exception as exc2:
                logger.warning("Không gửi được lệnh rút tới admin %s: %s", admin_id, exc2)

    if sent == 0:
        def refund(cursor):
            cursor.execute(
                "UPDATE transactions SET status='Đã hoàn tiền', details=%s "
                "WHERE id=%s AND status='Chờ duyệt' AND type='Rút Tiền STK'",
                (json.dumps({**details, "note": "Không gửi được tới admin; đã hoàn tiền"}, ensure_ascii=False), order_id),
            )
            if cursor.rowcount == 1:
                cursor.execute("UPDATE users SET balance=balance+%s WHERE user_id=%s", (amount, user.id))
        await db_transaction(refund)
        await message.reply_text(
            f"{E['CROSS']} Không gửi được lệnh tới admin. <b>{amount:,}đ</b> đã được hoàn lại số dư.",
            parse_mode="HTML",
        )
        return

    await message.reply_text(
        f"{E['CHECK']} Đã gửi lệnh rút <b>#{order_id}</b> tới admin.\n"
        f"Số tiền: <b>{amount:,}đ</b> · Nội dung chuyển khoản: <code>{memo}</code>.\n"
        "Số dư đã được tạm giữ trong lúc chờ duyệt. Admin sẽ chuyển khoản thủ công rồi xác nhận trên bot.",
        parse_mode="HTML",
    )


def _stk_wd_cancel_markup(order_id) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(f"🗑 Hủy lệnh rút #{order_id}", callback_data=f"stk_flow_wdcancel_{order_id}")
    ]])


async def handle_stk_user_input(update: Update, context) -> bool:
    user = update.effective_user
    message = update.effective_message
    if not user or not message or not is_stk_bot():
        return False
    state = user_stk_state.get(user.id)
    if not state:
        return False
    raw = (message.text or "").strip()

    # 1) Thoát bằng chữ: hủy / thoát / cancel / ❌ Thoát / Hủy
    if _stk_is_cancel_text(raw):
        user_stk_state.pop(user.id, None)
        await message.reply_text("✅ Đã thoát thao tác.", reply_markup=get_main_keyboard(user.id))
        return True

    # 2) Bấm nút menu khác -> tự thoát bước nhập và để menu xử lý bình thường (không bị kẹt)
    if _stk_is_menu_text(raw, user.id):
        user_stk_state.pop(user.id, None)
        return False

    # 3) Quá hạn -> thoát
    if time.time() - float(state.get("ts") or 0) > STK_FLOW_TTL:
        user_stk_state.pop(user.id, None)
        await message.reply_text(
            "⌛ Phiên nhập đã hết hạn. Hãy chọn lại <b>Liên Kết STK</b> hoặc <b>RÚT TIỀN</b> ở menu.",
            parse_mode="HTML", reply_markup=get_main_keyboard(user.id),
        )
        return True

    state["ts"] = time.time()
    cancel_kb = stk_cancel_markup()

    if state.get("action") == "link":
        # Định dạng: mb 57365 nguyen van a (tên chủ tài khoản được phép có dấu cách).
        # Vẫn nhận định dạng cũ có dấu | để người dùng cũ không bị gián đoạn.
        if "|" in raw:
            parts = [x.strip() for x in raw.split("|", 2)]
        else:
            parts = raw.split(maxsplit=2)
        if len(parts) != 3:
            await message.reply_text(
                "Sai định dạng. Hãy gửi theo mẫu: <code>mb 57365 nguyen van a</code>\n"
                "Chỉ cần tên ngân hàng + số tài khoản + tên chủ tài khoản, không cần mã BIN.",
                parse_mode="HTML", reply_markup=cancel_kb,
            )
            return True
        bank_input, account_number, account_name = parts
        bank_code = _normalize_vietqr_bank_id(bank_input)
        if not bank_code:
            await message.reply_text(
                "Tên/mã ngân hàng không hợp lệ. Ví dụ: <code>mb</code>, <code>vcb</code>, "
                "<code>bidv</code>, <code>acb</code>, <code>tcb</code>.",
                parse_mode="HTML", reply_markup=cancel_kb,
            )
            return True
        if not re.fullmatch(r"[A-Za-z0-9]{4,19}", account_number):
            await message.reply_text(
                "Số tài khoản không hợp lệ. Hãy nhập từ 4–19 ký tự chữ hoặc số.",
                reply_markup=cancel_kb,
            )
            return True
        if not (2 <= len(account_name) <= 80) or any(ord(c) < 32 or c in "<>" for c in account_name):
            await message.reply_text(
                "Tên chủ tài khoản không hợp lệ. Vui lòng nhập 2–80 ký tự.",
                reply_markup=cancel_kb,
            )
            return True
        await db_query(
            "INSERT INTO withdraw_accounts (user_id,bank_code,account_number,account_name,updated_at) "
            "VALUES (%s,%s,%s,%s,%s) ON CONFLICT (user_id) DO UPDATE SET "
            "bank_code=EXCLUDED.bank_code, account_number=EXCLUDED.account_number, "
            "account_name=EXCLUDED.account_name, updated_at=EXCLUDED.updated_at",
            (user.id, bank_code.upper(), account_number, account_name.upper(), get_now_str()),
            commit=True,
        )
        user_stk_state.pop(user.id, None)
        await message.reply_text(
            f"{E['CHECK']} <b>ĐÃ LIÊN KẾT TÀI KHOẢN!</b>\n"
            f"{E['BANK']} Ngân hàng: <code>{_html.escape(bank_code.upper())}</code>\n"
            f"{E['CARD']} Số tài khoản: <code>{_html.escape(_mask_account_number(account_number))}</code>\n"
            f"{E['RIGHT']} Chủ tài khoản: <b>{_html.escape(account_name.upper())}</b>\n\n"
            "Bạn có thể chọn <b>RÚT TIỀN</b> để tạo lệnh rút.",
            parse_mode="HTML", reply_markup=get_main_keyboard(user.id),
        )
        return True

    if state.get("action") == "amount":
        min_wd, max_wd = cur_min_withdraw(), cur_max_withdraw()
        amount = _parse_money(raw)
        if amount is None:
            await message.reply_text(
                "Số tiền không hợp lệ. Hãy nhập số tiền bằng VND, ví dụ <code>50000</code>.",
                parse_mode="HTML", reply_markup=cancel_kb,
            )
            return True
        if amount < min_wd:
            await message.reply_text(
                f"Số tiền rút tối thiểu là <b>{min_wd:,}đ</b>. Vui lòng nhập lại.",
                parse_mode="HTML", reply_markup=cancel_kb,
            )
            return True
        if amount > max_wd:
            await message.reply_text(
                f"Số tiền rút tối đa mỗi lệnh là <b>{max_wd:,}đ</b>. Vui lòng nhập lại.",
                parse_mode="HTML", reply_markup=cancel_kb,
            )
            return True
        bal_row = await db_query("SELECT balance FROM users WHERE user_id=%s", (user.id,), fetchone=True)
        balance = int(bal_row[0]) if bal_row else 0
        if amount > balance:
            await message.reply_text(
                f"{E['CROSS']} Số dư không đủ. Số dư hiện tại: <b>{balance:,}đ</b>.\n"
                "Hãy nhập số nhỏ hơn hoặc bấm Thoát.",
                parse_mode="HTML", reply_markup=cancel_kb,
            )
            return True
        user_stk_state.pop(user.id, None)
        await _create_stk_withdraw_order(user, amount, context, message)
        return True
    user_stk_state.pop(user.id, None)
    return False


async def process_withdraw_rejection_reason(update: Update, context) -> bool:
    user = update.effective_user
    message = update.effective_message
    if not user or not message or user.id not in withdraw_admin_state:
        return False
    if not perm_allowed(user.id, PERM_ORDERS):
        withdraw_admin_state.pop(user.id, None)
        await message.reply_text("Bạn không có quyền xử lý lệnh rút tiền.")
        return True
    reason = (message.text or "").strip()
    if reason.lower() in {"huy", "hủy", "/cancel"}:
        withdraw_admin_state.pop(user.id, None)
        await message.reply_text("Đã hủy thao tác từ chối. Lệnh rút vẫn đang chờ duyệt.")
        return True
    if not reason:
        await message.reply_text("Vui lòng nhập lý do từ chối.")
        return True
    if len(reason) > 500:
        await message.reply_text("Lý do tối đa 500 ký tự. Vui lòng nhập lại.")
        return True
    state = withdraw_admin_state[user.id]
    order_id = int(state["order_id"])

    def reject(cursor):
        cursor.execute(
            "SELECT user_id,amount,details,status FROM transactions "
            "WHERE id=%s AND type='Rút Tiền STK' FOR UPDATE", (order_id,),
        )
        row = cursor.fetchone()
        if not row:
            return ("MISSING", None, 0)
        target_id, amount, details_raw, status = row
        if status != "Chờ duyệt":
            return ("ALREADY", target_id, amount)
        try:
            details = json.loads(details_raw or "{}")
        except Exception:
            details = {"details": details_raw or ""}
        details["rejection_reason"] = reason
        details["rejected_by"] = user.id
        details["rejected_at"] = get_now_str()
        cursor.execute("UPDATE users SET balance=balance+%s WHERE user_id=%s", (amount, target_id))
        cursor.execute(
            "UPDATE transactions SET status='Đã từ chối',details=%s WHERE id=%s",
            (json.dumps(details, ensure_ascii=False), order_id),
        )
        return ("OK", target_id, amount)

    try:
        status, target_id, amount = await db_transaction(reject)
    except Exception as exc:
        logger.exception("Lỗi từ chối lệnh rút #%s: %s", order_id, exc)
        await message.reply_text("Không xử lý được lệnh. Vui lòng thử lại.")
        return True
    withdraw_admin_state.pop(user.id, None)
    if status == "OK":
        if state.get("chat_id") and state.get("message_id"):
            try:
                await context.bot.edit_message_reply_markup(
                    chat_id=state["chat_id"], message_id=state["message_id"], reply_markup=None
                )
            except Exception:
                pass
        try:
            await context.bot.send_message(
                chat_id=target_id,
                text=(
                    f"{E['CROSS']} <b>LỆNH RÚT TIỀN #{order_id} ĐÃ BỊ TỪ CHỐI</b>\n"
                    f"Lý do: {_html.escape(reason)}\n"
                    f"{E['MONEY']} <b>{amount:,}đ</b> đã được hoàn lại số dư của bạn."
                ), parse_mode="HTML",
            )
        except Exception:
            pass
        await message.reply_text(f"Đã từ chối lệnh #{order_id}, hoàn lại {amount:,}đ và gửi lý do cho người dùng.")
    elif status == "ALREADY":
        if state.get("chat_id") and state.get("message_id"):
            try:
                await context.bot.edit_message_reply_markup(
                    chat_id=state["chat_id"], message_id=state["message_id"], reply_markup=None
                )
            except Exception:
                pass
        await message.reply_text("Lệnh này đã được xử lý trước đó, không hoàn tiền lần nữa.")
    else:
        await message.reply_text("Không tìm thấy lệnh rút tiền.")
    return True


async def handle_stk_withdraw_callback(query, context, data: str) -> bool:
    user = query.from_user
    if data == "stk_link_start":
        if not is_stk_bot():
            await query.answer("Tính năng này chỉ có trong Bot STK.", show_alert=True)
            return True
        _stk_set_state(user.id, "link")
        await query.edit_message_text(
            f"{E['BANK']} <b>LIÊN KẾT TÀI KHOẢN NGÂN HÀNG</b>\n"
            "Gửi theo mẫu: <code>mb 57365 nguyen van a</code>\n"
            "Chỉ cần tên ngân hàng, số tài khoản và tên chủ tài khoản; không cần mã BIN.\n"
            "Bấm <b>❌ Thoát / Hủy</b> hoặc gõ <code>hủy</code> để thoát.", parse_mode="HTML",
            reply_markup=stk_cancel_markup(),
        )
        return True
    if data == "stk_flow_cancel":
        user_stk_state.pop(user.id, None)
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
        try:
            await query.message.reply_text("✅ Đã thoát thao tác.", reply_markup=get_main_keyboard(user.id))
        except Exception:
            pass
        return True

    if data.startswith("stk_flow_wdcancel_"):
        # Người dùng tự hủy lệnh rút đang chờ duyệt -> hoàn tiền ngay (chỉ khi lệnh còn "Chờ duyệt").
        try:
            order_id = int(data.rsplit("_", 1)[1])
        except ValueError:
            return True

        def cancel(cursor):
            cursor.execute(
                "SELECT user_id,amount,details,status FROM transactions "
                "WHERE id=%s AND type='Rút Tiền STK' FOR UPDATE", (order_id,),
            )
            row = cursor.fetchone()
            if not row or int(row[0]) != user.id:
                return ("MISSING", 0)
            target_id, amount, details_raw, status = row
            if status != "Chờ duyệt":
                return ("ALREADY", amount)
            try:
                details = json.loads(details_raw or "{}")
            except Exception:
                details = {"details": details_raw or ""}
            details["note"] = "Người dùng tự hủy lệnh; đã hoàn tiền"
            details["cancelled_at"] = get_now_str()
            cursor.execute("UPDATE users SET balance=balance+%s WHERE user_id=%s", (amount, user.id))
            cursor.execute(
                "UPDATE transactions SET status='Đã hủy',details=%s WHERE id=%s",
                (json.dumps(details, ensure_ascii=False), order_id),
            )
            return ("OK", amount)

        status, amount = await db_transaction(cancel)
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
        if status == "OK":
            try:
                await query.message.reply_text(
                    f"{E['CHECK']} Đã hủy lệnh rút <b>#{order_id}</b>. "
                    f"<b>{amount:,}đ</b> đã được hoàn lại số dư.", parse_mode="HTML",
                )
            except Exception:
                pass
            # Báo admin để không chuyển khoản nhầm cho lệnh đã hủy.
            for admin_id in order_admin_ids():
                try:
                    await context.bot.send_message(
                        chat_id=admin_id,
                        text=(
                            f"{E['WARN']} <b>LỆNH RÚT #{order_id} ĐÃ BỊ NGƯỜI DÙNG HỦY</b>\n"
                            f"Người dùng: <code>{user.id}</code> · Số tiền: <b>{amount:,}đ</b>\n"
                            "<b>Không chuyển khoản</b> cho lệnh này."
                        ), parse_mode="HTML",
                    )
                except Exception:
                    pass
        elif status == "ALREADY":
            try:
                await query.message.reply_text(
                    f"{E['INFO']} Lệnh #{order_id} đã được admin xử lý, không thể hủy nữa.", parse_mode="HTML",
                )
            except Exception:
                pass
        else:
            try:
                await query.message.reply_text("Không tìm thấy lệnh rút của bạn.")
            except Exception:
                pass
        return True

    if data.startswith("stk_withdraw_approve_"):
        order_id = int(data.rsplit("_", 1)[1])
        def approve(cursor):
            cursor.execute(
                "SELECT user_id,amount,details,status FROM transactions "
                "WHERE id=%s AND type='Rút Tiền STK' FOR UPDATE", (order_id,),
            )
            row = cursor.fetchone()
            if not row:
                return ("MISSING", None, 0)
            target_id, amount, details_raw, status = row
            if status != "Chờ duyệt":
                return ("ALREADY", target_id, amount)
            try:
                details = json.loads(details_raw or "{}")
            except Exception:
                details = {"details": details_raw or ""}
            details["approved_by"] = user.id
            details["approved_at"] = get_now_str()
            cursor.execute(
                "UPDATE transactions SET status='Thành công',details=%s WHERE id=%s",
                (json.dumps(details, ensure_ascii=False), order_id),
            )
            return ("OK", target_id, amount)
        status, target_id, amount = await db_transaction(approve)
        if status == "OK":
            try:
                await context.bot.send_message(
                    chat_id=target_id,
                    text=f"{E['CHECK']} <b>LỆNH RÚT TIỀN #{order_id} ĐÃ ĐƯỢC DUYỆT!</b>\nSố tiền: <b>{amount:,}đ</b>.",
                    parse_mode="HTML",
                )
            except Exception:
                pass
            await edit_admin_msg(query, f"{E['CHECK']} <b>ĐÃ DUYỆT LỆNH #{order_id}</b>. Hãy đảm bảo chuyển khoản đã hoàn tất.")
        elif status == "ALREADY":
            await edit_admin_msg(query, f"{E['INFO']} Lệnh #{order_id} đã được xử lý trước đó.")
        else:
            await edit_admin_msg(query, f"{E['CROSS']} Không tìm thấy lệnh rút tiền.")
        return True

    if data.startswith("stk_withdraw_reject_"):
        order_id = int(data.rsplit("_", 1)[1])
        pending = await db_query(
            "SELECT id FROM transactions WHERE id=%s AND type='Rút Tiền STK' AND status='Chờ duyệt'",
            (order_id,), fetchone=True,
        )
        if not pending:
            await edit_admin_msg(query, f"{E['INFO']} Lệnh #{order_id} đã được xử lý hoặc không tồn tại.")
            return True
        withdraw_admin_state[user.id] = {
            "order_id": order_id,
            "chat_id": query.message.chat_id if query.message else None,
            "message_id": query.message.message_id if query.message else None,
        }
        try:
            await query.message.reply_text(
                f"Nhập <b>lý do từ chối</b> lệnh rút <code>#{order_id}</code> cho người dùng.\n"
                "Số tiền sẽ được hoàn lại sau khi bạn gửi lý do. Gõ <code>hủy</code> để bỏ qua.",
                parse_mode="HTML",
            )
        except Exception:
            pass
        return True
    return False


def build_buy_success_text(code_val: str) -> str:
    return (
        f"{E['LOVE_FACE']} <b>MUA CODE THÀNH CÔNG!</b> {E['FIRE']}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"{E['MONEY']} Số tiền mua: <b>{cur_code_price():,}đ</b>\n"
        f"{E['CARD']} Mã Code: <code>{code_val}</code>\n"
        f"{E['STAR']} Giá trị Code: <b>7.777-15.888</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"{E['SHIELD']} <b>📌 QUY ĐỊNH SỬ DỤNG & ĐIỀU KIỆN RÚT TIỀN</b>\n\n"
        f"1️⃣ {E['TARGET']} <b>Điều kiện cược:</b> Hoàn thành đủ 1 vòng cược theo giá trị code để đáp ứng điều kiện rút tiền.\n\n"
        f"2️⃣ {E['BANK']} <b>Tài khoản chưa có lịch sử nạp trên 50K:</b> Cần nạp tối thiểu 50.000đ và hoàn thành mức cược 50.000đ (X1 vòng cược) trước khi thực hiện rút tiền.\n\n"
        f"3️⃣ {E['CHECK2']} <b>Tài khoản đã có lịch sử nạp trên 50K:</b> Được rút tiền từ code sau khi hoàn thành các điều kiện cược theo quy định.\n\n"
        f"{E['NUM_4']} {E['EXCL']} <b>Giới hạn nhập code:</b> Không cộng dồn code và chỉ được nhập tối đa 5 code từ bot mỗi ngày.\n\n"
        f"{E['NUM_5']} {E['ROCKET']} <b>Code từ sự kiện khác:</b> Không thuộc giới hạn 5 code/ngày của bot; việc sử dụng vẫn tuân theo thể lệ riêng của từng sự kiện.\n\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"{E['WARN']} <b>LƯU Ý QUAN TRỌNG</b> {E['WARN']}\n"
        f"{E['INFO']} Vui lòng đọc kỹ các điều kiện trước khi sử dụng code để nắm rõ quy định và đảm bảo quyền lợi của mình.\n\n"
        f"{E['HEART']} Chúc anh em trải nghiệm vui vẻ và may mắn! {E['CLOVER']}{E['FIRE']}"
    )


async def menu_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    user = update.effective_user
    if not message or not user:
        return
    if update.effective_chat.type != "private":
        return

    if user.id in pending_captcha_users:
        user_input = (message.text or "").strip()
        if await handle_captcha_input(update, context, user.id, user_input):
            return

    db_user = await ensure_user_exists(update)
    user_withdraw_state.pop(user.id, None)
    if await is_maintenance() and user.id not in ADMIN_IDS:
        await message.reply_text(
            f"{E['BANDAGE']} <b>HỆ THỐNG ĐANG BẢO TRÌ</b>\n"
            f"Vui lòng quay lại sau!",
            parse_mode="HTML",
        )
        return
    if not db_user or db_user[3] == 1:
        ip_val = (
            db_user[7]
            if (db_user and len(db_user) > 7 and db_user[7])
            else "Không xác định"
        )
        await message.reply_text(
            f"{E['GLOBE']} <b>PHÁT HIỆN TRÙNG IP!</b>\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"Địa chỉ IP <code>{ip_val}</code> đã được tài khoản khác sử dụng.\n"
            f"Tài khoản của bạn đã bị <b>khóa vĩnh viễn</b> do trùng IP và full thông tin!",
            parse_mode="HTML",
            reply_markup=ReplyKeyboardRemove(),
        )
        return

    if await get_verify_setting("verify_phone"):
        if not await check_phone_verified(user.id) and user.id not in ADMIN_IDS:
            await prompt_phone_verification(message, user.id)
            return

    if await get_verify_setting("verify_ip"):
        if not await check_ip_verified(user.id) and user.id not in ADMIN_IDS:
            await prompt_ip_verification(message, user.id)
            return

    if await get_verify_setting("verify_captcha"):
        if not await check_captcha_verified(user.id) and user.id not in ADMIN_IDS:
            if user.id not in pending_captcha_users:
                await send_captcha_challenge(message, context, user.id)
                return

    if await get_verify_setting("verify_channel"):
        if user.id not in ADMIN_IDS:
            missing_channels = await get_missing_channels(context.bot, user.id)
            if missing_channels:
                buttons = build_channel_buttons(missing_channels)
                missing_text = "\n".join([
                    f"• <b>{ch}</b>" for ch in missing_channels
                ])
                await message.reply_text(
                    f"{E['BANDAGE']} <b>BẠN CHƯA THAM GIA ĐỦ CÁC KÊNH/NHÓM!</b>\n"
                    f"━━━━━━━━━━━━━━━━━━\n"
                    f"{E['WARN']} Bạn còn thiếu <b>{len(missing_channels)}</b> kênh/nhóm sau:\n\n"
                    f"{missing_text}\n\n"
                    f"{E['RIGHT']} Vui lòng tham gia đầy đủ rồi bấm nút bên dưới để tiếp tục!",
                    reply_markup=InlineKeyboardMarkup(buttons),
                    parse_mode="HTML",
                )
                return

    text = (message.text or "").strip()

    if await handle_stk_user_input(update, context):
        return

    if user.id in ADMIN_IDS and is_admin_kb_text(text):
        if await admin_keyboard_handler(update, context, text):
            return

    if text in ["Menu", "⚙️ Menu"]:
        if user.id not in ADMIN_IDS:
            return
        await show_admin_page(message, user.id, 0)
        return

    if text in ["Tài Khoản", "👤 Tài Khoản"]:
        balance = db_user[1]
        phone_str = (
            db_user[6] if len(db_user) > 6 and db_user[6] else "Chưa xác minh"
        )
        invited_count = await get_valid_referrals_count(user.id)
        stk_mode = is_stk_bot()
        res_withdraw = await db_query(
            "SELECT COALESCE(SUM(amount), 0) FROM transactions WHERE user_id=%s and type LIKE %s AND status='Thành công'",
            (user.id, "Rút Tiền STK" if stk_mode else "Mua Code%"),
            fetchone=True,
        )
        total_withdraw = res_withdraw[0]
        msg = (
            f"{E['LOVE_FACE']} <b>THÔNG TIN TÀI KHOẢN VIP</b>\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"{E['RIGHT']} <b>ID:</b> <code>{user.id}</code>\n"
            f"{E['PHONE']} <b>SĐT:</b> <code>{phone_str}</code>\n"
            f"{E['MONEY']} <b>Số dư:</b> <code>{balance:,}đ</code>\n"
            f"{E['ROCKET']} <b>Đã mời thành công:</b> <code>{invited_count}</code> người\n"
            f"{E['CARD']} <b>{'Đã rút thành công' if stk_mode else 'Đã dùng mua Code'}:</b> <code>{total_withdraw:,}đ</code>"
        )
        if stk_mode:
            acc = await get_withdraw_account(user.id)
            if acc:
                msg += (
                    f"\n{E['BANK']} <b>STK nhận tiền:</b> <code>{_html.escape(acc[0])}</code> · "
                    f"<code>{_html.escape(_mask_account_number(acc[1]))}</code>"
                )
            else:
                msg += f"\n{E['BANK']} <b>STK nhận tiền:</b> <i>Chưa liên kết</i>"
        await message.reply_text(msg, parse_mode="HTML")

    elif text in ["Mời Bạn Bè", "🎁 Mời Bạn Bè"]:
        try:
            bot_info = await context.bot.get_me()
            bot_username = bot_info.username
        except Exception as exc:
            logger.exception("Không lấy được username bot: %s", exc)
            await message.reply_text(
                f"{E['CROSS']} Không lấy được thông tin bot. Vui lòng thử lại.",
                parse_mode="HTML",
            )
            return
        if not bot_username:
            await message.reply_text(
                f"{E['CROSS']} Bot chưa có username, không thể tạo link mời.",
                parse_mode="HTML",
            )
            return
        ref_link = f"https://t.me/{bot_username}?start={user.id}"
        if is_stk_bot():
            ref_tail = (
                f"Rút tối thiểu: <b>{cur_min_withdraw():,}đ</b> · "
                f"tối đa: <b>{cur_max_withdraw():,}đ</b> / lệnh"
            )
        else:
            ref_tail = f"Giá mua Code: <b>{cur_code_price():,}đ</b>"
        msg = (
            f"{E['LOVE_FACE']} <b>CHƯƠNG TRÌNH MỜI BẠN BÈ</b>\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"{E['RIGHT']} <b>Link giới thiệu của bạn:</b>\n"
            f"<code>{ref_link}</code>\n\n"
            f"{E['INFO']} <b>Thể lệ nhận thưởng:</b>\n"
            f"• {E['MONEY_FLY']} Nhận ngay: <b>+{cur_ref_reward():,}đ</b> / lượt mời thành công.\n"
            f"• {E['RIGHT']} Bạn bè phải hoàn tất các bước xác minh theo yêu cầu hệ thống.\n"
            f"• {E['TOP']} {ref_tail}"
        )
        await message.reply_text(msg, parse_mode="HTML")

    elif text in ["Top", "🔝 Top"]:
        top_users = await db_query(
            """
            SELECT t.user_id, u.username, COUNT(t.id) AS ref_count
            FROM transactions t
            JOIN users u ON u.user_id = t.user_id
            WHERE t.type = 'Thưởng Mời Bạn' AND t.status = 'Thành công' AND u.is_banned = 0
            GROUP BY t.user_id, u.username
            ORDER BY ref_count DESC
            LIMIT 10
            """,
            fetchall=True,
        )
        if not top_users:
            await message.reply_text(
                f"{E['BANDAGE']} <b>Hiện chưa có ai trong bảng xếp hạng Top tuyển ref!</b>",
                parse_mode="HTML",
            )
            return
        msg = f"{E['TOP']} <b>TOP 10 THÀNH VIÊN TUYỂN REF NHIỀU NHẤT</b>\n━━━━━━━━━━━━━━━━━━\n\n"
        medals = {
            1: E["GOLD_MEDAL"],
            2: E["SILVER_MEDAL"],
            3: E["BRONZE_MEDAL"],
        }
        for idx, (top_id, top_username, ref_count) in enumerate(
            top_users, start=1
        ):
            name_str = f"@{top_username}" if top_username else f"User {top_id}"
            icon = medals.get(idx, E["RIGHT"])
            msg += f"{icon} <b>Top {idx}:</b> {name_str} — <code>{ref_count:,}</code> bạn bè\n"
        await message.reply_text(msg, parse_mode="HTML")

    elif text in ["Nhóm Hỗ Trợ", "💬 Nhóm Hỗ Trợ"]:
        await message.reply_text(
            f"{E['PHONE']} <b>NHÓM HỖ TRỢ CHÍNH THỨC:</b>\n{E['RIGHT']} {cur_support_group()}\n\n"
            f"{E['DEV']} <b>ADMIN:</b> {cur_admin_contact()}",
            parse_mode="HTML",
        )

    elif text in ["Link Game", "🎮 Link Game"] and not is_stk_bot():
        await message.reply_text(
            f"{E['GAME_BELL']} <b>LINK GAME</b> {E['GAME_STAR']}\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"{E['GAME_STARSTRUCK']} Bấm <b>Nhập Code Tại Đây</b> để nhập code vừa mua.\n"
            f"{E['GAME_CAR']} Bấm <b>Link room tại đây</b> để vào phòng chơi game.\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"{E['GAME_STORM']} Chúc anh em chơi vui vẻ và may mắn! {E['GAME_TONGUE']}",
            reply_markup=get_game_link_markup(),
            parse_mode="HTML",
            disable_web_page_preview=True,
        )

    elif text in ["Liên Kết STK", "💳 Liên Kết STK"] and is_stk_bot():
        account = await get_withdraw_account(user.id)
        if account:
            bank_code, account_number, account_name = account
            await message.reply_text(
                f"{E['BANK']} <b>TÀI KHOẢN NHẬN TIỀN ĐÃ LIÊN KẾT</b>\n"
                f"Ngân hàng: <code>{_html.escape(bank_code)}</code>\n"
                f"Số tài khoản: <code>{_html.escape(_mask_account_number(account_number))}</code>\n"
                f"Chủ tài khoản: <b>{_html.escape(account_name)}</b>\n\n"
                "Gửi thông tin mới để cập nhật tài khoản nhận tiền.",
                parse_mode="HTML",
            )
        await prompt_stk_link(message, user.id)

    elif text in ["Lịch Sử", "Lịch Sử Giao Dịch", "📜 Lịch Sử Giao Dịch"]:
        txs = await db_query(
            "SELECT type, amount, status, created_at, details FROM transactions WHERE user_id=%s ORDER BY id DESC LIMIT 10",
            (user.id,),
            fetchall=True,
        )
        if not txs:
            await message.reply_text(
                f"{E['BANDAGE']} <b>Bạn chưa có giao dịch nào.</b>",
                parse_mode="HTML",
            )
            return
        msg = f"{E['INBOX']} <b>LỊCH SỬ GIAO DỊCH GẦN ĐÂY</b>\n━━━━━━━━━━━━━━━━━━\n\n"
        for tx_type, amount, status, created_at, details in txs:
            icon = (
                E["LIKE"] if status == "Thành công"
                else (E["HOURGLASS"] if status == "Chờ duyệt" else E["CROSS"])
            )
            msg += (
                f"{icon} <b>{tx_type}</b>: <code>{amount:,}đ</code>\n"
                f"{E['SHIELD']} Chi tiết: <code>{_html.escape(_fmt_tx_details(tx_type, details))}</code>\n"
                f"{E['HOURGLASS']} Thời gian: <code>{created_at}</code>\n"
                "----------------------------------\n"
            )
        await message.reply_text(msg, parse_mode="HTML")

    elif text in ["RÚT TIỀN", "Rút Tiền", "💳 Rút Tiền"] and is_stk_bot():
        if not await get_verify_setting("allow_withdraw") and user.id not in ADMIN_IDS:
            await message.reply_text(f"{E['CROSS']} <b>Tính năng rút tiền hiện đang TẮT bởi Quản trị viên!</b>", parse_mode="HTML")
            return
        if db_user[4] == 1:
            await message.reply_text(f"{E['CROSS']} <b>Tài khoản của bạn đang bị cấm rút tiền.</b>", parse_mode="HTML")
            return
        account = await get_withdraw_account(user.id)
        if not account:
            await message.reply_text(
                f"{E['WARN']} Bạn chưa liên kết tài khoản ngân hàng. Hãy liên kết trước khi rút tiền.",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("LIÊN KẾT STK", callback_data="stk_link_start")]]),
            )
            return
        pending = await db_query(
            "SELECT id FROM transactions WHERE user_id=%s AND type='Rút Tiền STK' AND status='Chờ duyệt' LIMIT 1",
            (user.id,), fetchone=True,
        )
        if pending:
            await message.reply_text(
                f"{E['HOURGLASS']} Bạn đang có lệnh rút <b>#{pending[0]}</b> chờ admin duyệt.\n"
                "Muốn rút số khác, hãy hủy lệnh này rồi tạo lại.", parse_mode="HTML",
                reply_markup=_stk_wd_cancel_markup(pending[0]),
            )
            return
        _stk_set_state(user.id, "amount")
        await message.reply_text(
            f"{E['MONEY']} <b>TẠO LỆNH RÚT TIỀN</b>\n"
            f"Số dư khả dụng: <b>{int(db_user[1]):,}đ</b>\n"
            f"Tối thiểu: <b>{cur_min_withdraw():,}đ</b> · Tối đa: <b>{cur_max_withdraw():,}đ</b> / lệnh\n\n"
            "Nhập số tiền muốn rút (VND). Tiền sẽ được tạm giữ khi gửi lệnh và hoàn lại nếu admin từ chối.\n"
            "Bấm <b>❌ Thoát / Hủy</b> hoặc gõ <code>hủy</code> để thoát.", parse_mode="HTML",
            reply_markup=stk_cancel_markup(),
        )

    elif text in ["Rút Code", "💳 Rút Code", "Rút Tiền", "💳 Rút Tiền"] and not is_stk_bot():
        if (
            not await get_verify_setting("allow_withdraw")
            and user.id not in ADMIN_IDS
        ):
            await message.reply_text(
                f"{E['CROSS']} <b>Tính năng rút tiền hiện đang TẮT bởi Quản trị viên!</b>",
                parse_mode="HTML",
            )
            return
        if db_user[4] == 1:
            await message.reply_text(
                f"{E['CROSS']} <b>Tài khoản của bạn đã bị CẤM RÚT CODE!</b>",
                parse_mode="HTML",
            )
            return
        buttons = [[InlineKeyboardButton(
            f"XÁC NHẬN MUA CODE (Giá {cur_code_price():,}đ)",
            callback_data=f"buycode_confirm_{cur_code_price()}",
            api_kwargs={"icon_custom_emoji_id": "6206196801775605920"},
        )]]
        await message.reply_text(
            f"{E['SHIELD']} <b>HỆ THỐNG RÚT CODE TỰ ĐỘNG</b>\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"{E['MONEY']} <b>Số dư hiện tại:</b> <code>{db_user[1]:,}đ</code>\n\n"
            f"{E['LOVE_FACE']} Nhấn nút bên dưới để xác nhận mua code giá <b>{cur_code_price():,}đ</b>:",
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode="HTML",
        )


async def edit_admin_msg(query, extra_html: str, keep_markup=None):
    msg = query.message
    try:
        if msg.text:
            await query.edit_message_text(
                f"{msg.text_html}\n\n{extra_html}",
                parse_mode="HTML",
                reply_markup=keep_markup,
            )
        else:
            await query.edit_message_caption(
                caption=f"{msg.caption_html or ''}\n\n{extra_html}",
                parse_mode="HTML",
                reply_markup=keep_markup,
            )
    except Exception as exc:
        logger.warning("Không sửa được tin nhắn admin: %s", exc)


async def code_buy_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return
    user = query.from_user
    data = query.data or ""
    if data.startswith(("stk_withdraw_approve_", "stk_withdraw_reject_")):
        withdraw_admin_state.pop(user.id, None)

    is_admin_action = data.startswith(
        ("approve_code_", "reject_code_", "approve_order_", "reject_order_",
         "stk_withdraw_approve_", "stk_withdraw_reject_")
    )
    if is_admin_action and not perm_allowed(user.id, PERM_ORDERS):
        await query.answer(
            "🔒 " + LOCKED_CMD_TEXT
            if user.id in ADMIN_IDS
            else "Bạn không có quyền thực hiện thao tác này!",
            show_alert=True,
        )
        return
    try:
        await query.answer()
    except Exception:
        pass

    if await handle_stk_withdraw_callback(query, context, data):
        return

    if data.startswith(("approve_order_", "reject_order_")):
        is_approve = data.startswith("approve_order_")
        try:
            order_id = int(data.split("_")[-1])
        except ValueError:
            return
        orig_markup = query.message.reply_markup if query.message else None
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass

        if is_approve:

            def process_order_approve(cursor):
                cursor.execute(
                    "SELECT user_id, amount, status FROM transactions "
                    "WHERE id=%s AND type='Đơn Mua Code' FOR UPDATE",
                    (order_id,),
                )
                row = cursor.fetchone()
                if not row:
                    return ("NO_ORDER", None, None)
                buyer_id, amount, status = row
                if status != "Chờ duyệt":
                    return ("ALREADY", buyer_id, None)
                cursor.execute(
                    "SELECT id, code_val FROM code_stock WHERE is_used=0 ORDER BY id ASC LIMIT 1 FOR UPDATE"
                )
                stock_item = cursor.fetchone()
                if not stock_item:
                    return ("OUT_OF_STOCK", buyer_id, None)
                stock_id, code_val = stock_item
                cursor.execute(
                    "UPDATE code_stock SET is_used=1 WHERE id=%s", (stock_id,)
                )
                cursor.execute(
                    "UPDATE transactions SET type=%s, status=%s, details=%s WHERE id=%s",
                    (f"Mua Code {amount}đ", "Thành công", f"Code: {code_val}", order_id),
                )
                return ("OK", buyer_id, code_val)

            try:
                status, buyer_id, code_val = await db_transaction(process_order_approve)
            except Exception as exc:
                logger.exception("Lỗi duyệt đơn mua code: %s", exc)
                await edit_admin_msg(
                    query,
                    f"{E['CROSS']} <b>Lỗi hệ thống khi duyệt đơn.</b>",
                    keep_markup=orig_markup,
                )
                return
            if status == "NO_ORDER":
                await edit_admin_msg(query, f"{E['CROSS']} <b>Không tìm thấy đơn này.</b>")
                return
            if status == "ALREADY":
                await edit_admin_msg(query, f"{E['INFO']} <b>Đơn này đã được xử lý trước đó.</b>")
                return
            if status == "OUT_OF_STOCK":
                await edit_admin_msg(
                    query,
                    f"{E['CROSS']} <b>Kho code đã hết!</b> Tiền của khách vẫn đang được giữ. "
                    f"Thêm code rồi bấm Duyệt lại, hoặc bấm Từ chối để hoàn tiền.",
                    keep_markup=orig_markup,
                )
                return
            try:
                await context.bot.send_message(
                    chat_id=buyer_id,
                    text=build_buy_success_text(code_val),
                    parse_mode="HTML",
                )
            except Exception as exc:
                logger.warning("Không gửi code cho user %s: %s", buyer_id, exc)
            await edit_admin_msg(
                query, f"{E['CHECK']} <b>ĐÃ ĐƯỢC ADMIN DUYỆT THÀNH CÔNG!</b>"
            )
            return

        def process_order_reject(cursor):
            cursor.execute(
                "SELECT user_id, amount, status FROM transactions "
                "WHERE id=%s AND type='Đơn Mua Code' FOR UPDATE",
                (order_id,),
            )
            row = cursor.fetchone()
            if not row:
                return ("NO_ORDER", None, 0)
            buyer_id, amount, status = row
            if status != "Chờ duyệt":
                return ("ALREADY", buyer_id, amount)
            cursor.execute(
                "UPDATE users SET balance = balance + %s WHERE user_id=%s",
                (amount, buyer_id),
            )
            cursor.execute(
                "UPDATE transactions SET status=%s, details=%s WHERE id=%s",
                ("Đã hoàn tiền", "Admin từ chối - đã hoàn tiền", order_id),
            )
            return ("OK", buyer_id, amount)

        try:
            status, buyer_id, amount = await db_transaction(process_order_reject)
        except Exception as exc:
            logger.exception("Lỗi từ chối đơn mua code: %s", exc)
            await edit_admin_msg(
                query,
                f"{E['CROSS']} <b>Lỗi hệ thống khi từ chối đơn.</b>",
                keep_markup=orig_markup,
            )
            return
        if status == "NO_ORDER":
            await edit_admin_msg(query, f"{E['CROSS']} <b>Không tìm thấy đơn này.</b>")
            return
        if status == "ALREADY":
            await edit_admin_msg(query, f"{E['INFO']} <b>Đơn này đã được xử lý trước đó.</b>")
            return
        try:
            await context.bot.send_message(
                chat_id=buyer_id,
                text=(
                    f"{E['CROSS']} <b>Đơn mua code của bạn đã bị Admin từ chối!</b>\n"
                    f"{E['MONEY']} Đã hoàn lại <b>{amount:,}đ</b> vào số dư của bạn."
                ),
                parse_mode="HTML",
            )
        except Exception:
            pass
        await edit_admin_msg(
            query,
            f"{E['CROSS']} <b>ĐÃ BỊ TỪ CHỐI BỞI ADMIN!</b> (đã hoàn {amount:,}đ cho khách)",
        )
        return

    if data.startswith("approve_code_"):
        try:
            target_user_id = int(data.replace("approve_code_", ""))
        except ValueError:
            return

        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass

        def process_admin_approve(cursor):
            cursor.execute(
                "SELECT balance FROM users WHERE user_id=%s FOR UPDATE",
                (target_user_id,),
            )
            u_row = cursor.fetchone()
            if not u_row or u_row[0] < cur_code_price():
                return "NOT_ENOUGH_BALANCE"
            cursor.execute(
                "SELECT id, code_val FROM code_stock WHERE is_used=0 ORDER BY id ASC LIMIT 1 FOR UPDATE"
            )
            stock_item = cursor.fetchone()
            if not stock_item:
                return "OUT_OF_STOCK"
            code_stock_id, code_val = stock_item
            cursor.execute(
                "UPDATE users SET balance = balance - %s WHERE user_id=%s",
                (cur_code_price(), target_user_id),
            )
            cursor.execute(
                "UPDATE code_stock SET is_used=1 WHERE id=%s", (code_stock_id,)
            )
            cursor.execute(
                "INSERT INTO transactions (user_id, type, amount, status, created_at, details) VALUES (%s, %s, %s, %s, %s, %s)",
                (
                    target_user_id,
                    f"Mua Code {cur_code_price()}đ",
                    cur_code_price(),
                    "Thành công",
                    get_now_str(),
                    f"Code: {code_val}",
                ),
            )
            return code_val

        try:
            res = await db_transaction(process_admin_approve)
        except Exception as exc:
            logger.exception("Lỗi duyệt code: %s", exc)
            await edit_admin_msg(
                query, f"{E['CROSS']} <b>Lỗi hệ thống khi duyệt đơn.</b>"
            )
            return

        if res == "NOT_ENOUGH_BALANCE":
            await edit_admin_msg(
                query,
                f"{E['CROSS']} <b>Không duyệt được: người dùng không đủ số dư.</b>",
            )
            return
        if res == "OUT_OF_STOCK":
            await edit_admin_msg(
                query, f"{E['CROSS']} <b>Kho code đã hết!</b>"
            )
            return

        try:
            await context.bot.send_message(
                chat_id=target_user_id,
                text=build_buy_success_text(res),
                parse_mode="HTML",
            )
        except Exception as exc:
            logger.warning("Không gửi code cho user %s: %s", target_user_id, exc)

        await edit_admin_msg(
            query, f"{E['CHECK']} <b>ĐÃ ĐƯỢC ADMIN DUYỆT THÀNH CÔNG!</b>"
        )
        return

    if data.startswith("reject_code_"):
        try:
            target_user_id = int(data.replace("reject_code_", ""))
        except ValueError:
            return
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
        try:
            await context.bot.send_message(
                chat_id=target_user_id,
                text=f"{E['CROSS']} <b>Đơn mua code của bạn đã bị Admin từ chối!</b>",
                parse_mode="HTML",
            )
        except Exception:
            pass
        await edit_admin_msg(
            query, f"{E['CROSS']} <b>ĐÃ BỊ TỪ CHỐI BỞI ADMIN!</b>"
        )
        return

    if (
        not await get_verify_setting("allow_withdraw")
        and user.id not in ADMIN_IDS
    ):
        await query.edit_message_text(
            f"{E['CROSS']} <b>Tính năng rút tiền đang bị khóa bởi Hệ thống!</b>",
            parse_mode="HTML",
        )
        return
    db_user = await db_query(
        "SELECT balance, is_banned, is_withdraw_banned FROM users WHERE user_id=%s",
        (user.id,),
        fetchone=True,
    )
    if not db_user or db_user[1] == 1:
        await query.edit_message_text(
            f"{E['CROSS']} <b>Tài khoản của bạn đã bị khóa vĩnh viễn!</b>",
            parse_mode="HTML",
        )
        return
    if db_user[2] == 1:
        await query.edit_message_text(
            f"{E['CROSS']} <b>Tài khoản của bạn đã bị cấm rút code!</b>",
            parse_mode="HTML",
        )
        return
    balance = db_user[0]

    if data.startswith("buycode_confirm"):
        shown = data.replace("buycode_confirm", "").lstrip("_")
        if shown.isdigit() and int(shown) != cur_code_price():
            await query.edit_message_text(
                f"{E['WARN']} <b>GIÁ CODE ĐÃ THAY ĐỔI!</b>\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"Giá hiện tại: <b>{cur_code_price():,}đ</b>\n"
                f"Vui lòng bấm lại nút <b>Rút Code</b> để xem giá mới.",
                parse_mode="HTML",
            )
            return

        if balance < cur_code_price():
            await query.edit_message_text(
                f"{E['CROSS']} <b>SỐ DƯ KHÔNG ĐỦ!</b>\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"Bạn cần tối thiểu <b>{cur_code_price():,}đ</b> để mua code. Số dư hiện tại: <b>{balance:,}đ</b>",
                parse_mode="HTML",
            )
            return

        is_auto = await get_verify_setting("auto_buy_code")
        if not is_auto:
            # TRỪ TIỀN NGAY khi gửi đơn về admin duyệt
            def create_pending_order(cursor):
                cursor.execute(
                    "UPDATE users SET balance = balance - %s WHERE user_id=%s AND balance >= %s",
                    (cur_code_price(), user.id, cur_code_price()),
                )
                if cursor.rowcount != 1:
                    return None
                cursor.execute(
                    "INSERT INTO transactions (user_id, type, amount, status, created_at, details) "
                    "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
                    (
                        user.id,
                        "Đơn Mua Code",
                        cur_code_price(),
                        "Chờ duyệt",
                        get_now_str(),
                        "Đã trừ tiền, chờ Admin duyệt",
                    ),
                )
                return cursor.fetchone()[0]

            try:
                order_id = await db_transaction(create_pending_order)
            except Exception as exc:
                logger.exception("Lỗi tạo đơn mua code: %s", exc)
                await query.edit_message_text(
                    f"{E['CROSS']} Đã xảy ra lỗi khi gửi đơn, vui lòng thử lại.",
                    parse_mode="HTML",
                )
                return
            if order_id is None:
                await query.edit_message_text(
                    f"{E['CROSS']} <b>Số dư không đủ!</b>", parse_mode="HTML"
                )
                return

            admin_markup = InlineKeyboardMarkup([[
                abtn("Duyệt", "MEDAL", callback_data=f"approve_order_{order_id}"),
                abtn("Từ chối", "CROSS", callback_data=f"reject_order_{order_id}"),
            ]])
            sent_ok = 0
            for admin_id in order_admin_ids():
                try:
                    await context.bot.send_message(
                        chat_id=admin_id,
                        text=(
                            f"{E['WARN']} <b>CÓ ĐƠN MUA CODE MỚI CHỜ DUYỆT!</b>\n"
                            f"━━━━━━━━━━━━━━━━━━\n"
                            f"{E['CARD']} <b>Mã đơn:</b> <code>#{order_id}</code>\n"
                            f"{E['TARGET']} <b>User ID:</b> <code>{user.id}</code>\n"
                            f"{E['RIGHT']} <b>Username:</b> @{user.username or 'Không có'}\n"
                            f"{E['MONEY']} <b>Số tiền:</b> <code>{cur_code_price():,}đ</code> (đã trừ khỏi số dư khách)"
                        ),
                        reply_markup=admin_markup,
                        parse_mode="HTML",
                    )
                    sent_ok += 1
                except Exception as exc:
                    logger.warning(
                        "Không gửi được đơn cho admin %s: %s", admin_id, exc
                    )

            if sent_ok == 0:
                # Không báo được cho admin nào -> hoàn tiền ngay, tránh khách mất tiền oan
                def refund_unsent(cursor):
                    cursor.execute(
                        "UPDATE transactions SET status=%s, details=%s WHERE id=%s AND status='Chờ duyệt'",
                        ("Đã hoàn tiền", "Không gửi được đơn tới Admin - đã hoàn tiền", order_id),
                    )
                    if cursor.rowcount == 1:
                        cursor.execute(
                            "UPDATE users SET balance = balance + %s WHERE user_id=%s",
                            (cur_code_price(), user.id),
                        )

                await db_transaction(refund_unsent)
                await query.edit_message_text(
                    f"{E['CROSS']} Không gửi được đơn tới Admin, tiền đã được hoàn lại. Vui lòng thử lại sau.",
                    parse_mode="HTML",
                )
                return

            await query.edit_message_text(
                f"{E['HOURGLASS']} <b>Đơn mua code của bạn đã được gửi đến Admin!</b>\n"
                f"{E['MONEY']} Đã trừ <b>{cur_code_price():,}đ</b> khỏi số dư (mã đơn <code>#{order_id}</code>).\n"
                f"Vui lòng chờ Admin duyệt. Nếu bị từ chối, tiền sẽ được hoàn lại tự động.",
                parse_mode="HTML",
            )
            return

        def process_buy_code(cursor):
            cursor.execute(
                "SELECT id, code_val FROM code_stock WHERE is_used=0 ORDER BY id ASC LIMIT 1 FOR UPDATE"
            )
            stock_item = cursor.fetchone()
            if not stock_item:
                return "OUT_OF_STOCK"
            code_stock_id, code_val = stock_item
            cursor.execute(
                "UPDATE users SET balance = balance - %s WHERE user_id=%s AND balance >= %s",
                (cur_code_price(), user.id, cur_code_price()),
            )
            if cursor.rowcount != 1:
                return "NOT_ENOUGH_BALANCE"
            cursor.execute(
                "UPDATE code_stock SET is_used=1 WHERE id=%s", (code_stock_id,)
            )
            cursor.execute(
                "INSERT INTO transactions (user_id, type, amount, status, created_at, details) VALUES (%s, %s, %s, %s, %s, %s)",
                (
                    user.id,
                    f"Mua Code {cur_code_price()}đ",
                    cur_code_price(),
                    "Thành công",
                    get_now_str(),
                    f"Code: {code_val}",
                ),
            )
            return code_val

        try:
            result = await db_transaction(process_buy_code)
        except Exception as exc:
            logger.exception("Lỗi khi mua code: %s", exc)
            await query.edit_message_text(
                f"{E['CROSS']} Đã xảy ra lỗi trong quá trình xử lý mua code.",
                parse_mode="HTML",
            )
            return
        if result == "OUT_OF_STOCK":
            await query.edit_message_text(
                f"{E['BANDAGE']} <b>RẤT TIẾC, KHO CODE HIỆN ĐÃ HẾT!</b>\nVui lòng liên hệ Admin hoặc quay lại sau.",
                parse_mode="HTML",
            )
        elif result == "NOT_ENOUGH_BALANCE":
            await query.edit_message_text(
                f"{E['CROSS']} <b>Số dư không đủ!</b>", parse_mode="HTML"
            )
        else:
            await query.edit_message_text(
                build_buy_success_text(result), parse_mode="HTML"
            )


async def build_admin_menu():
    st_phone = await get_verify_setting("verify_phone")
    st_ip = await get_verify_setting("verify_ip")
    st_lock_ip = await get_verify_setting("lock_dup_ip")
    st_channel = await get_verify_setting("verify_channel")
    st_captcha = await get_verify_setting("verify_captcha")
    st_withdraw = await get_verify_setting("allow_withdraw")
    st_auto_buy = await get_verify_setting("auto_buy_code")

    def state(v):
        return "BẬT" if v else "TẮT"

    buttons = [
        [abtn(
            f"Xác minh SĐT: {state(st_phone)}",
            "PHONE",
            callback_data="toggle_verify_phone",
        )],
        [abtn(
            f"Xác minh IP Mini App: {state(st_ip)}",
            "PC",
            callback_data="toggle_verify_ip",
        )],
        [abtn(
            f"Khóa khi trùng IP: {state(st_lock_ip)}",
            "SHIELD2",
            callback_data="toggle_lock_dup_ip",
        )],
        [abtn(
            f"Check Kênh/Nhóm: {state(st_channel)}",
            "PIN2",
            callback_data="toggle_verify_channel",
        )],
        [abtn(
            f"Check CAPTCHA: {state(st_captcha)}",
            "DICE",
            callback_data="toggle_verify_captcha",
        )],
        [abtn(
            f"Tính năng Rút Tiền: {state(st_withdraw)}",
            "CARD",
            callback_data="toggle_allow_withdraw",
        )],
        [abtn(
            f"Tự động Mua Code: {state(st_auto_buy)}",
            "BATTERY",
            callback_data="toggle_auto_buy_code",
        )],
        [abtn(
            "Xác Minh Toàn Bộ Thành Viên",
            "REFRESH",
            callback_data="admin_verify_all",
        )],
    ]
    text = (
        f"{E['GEAR']} <b>BẢNG ĐIỀU KHIỂN QUẢN TRỊ VIÊN</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"<i>Nhấn vào từng nút bấm bên dưới để Bật/Tắt cấu hình xác minh & tính năng tương ứng.</i>\n"
        f"<i>Khóa khi trùng IP: BẬT = trùng IP (trong cùng bot này) bị khóa rút code · TẮT = chỉ báo admin, không khóa.</i>"
    )
    return text, InlineKeyboardMarkup(buttons)


async def admin_menu_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    if not is_admin(update):
        return
    _uid = update.effective_user.id
    if _uid != main_admin_id():
        ok_perm, why_perm = can_use_cmd(_uid, "settings")
        if not ok_perm:
            await notify_locked(update, why_perm)
            return
    text, reply_markup = await build_admin_menu()
    await update.message.reply_text(
        text, reply_markup=reply_markup, parse_mode="HTML"
    )


async def admin_toggle_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query
    if not query:
        return
    if not is_admin(update):
        try:
            await query.answer(
                "Bạn không có quyền thực hiện thao tác này!", show_alert=True
            )
        except Exception:
            pass
        return
    data = query.data or ""

    if query.from_user.id != main_admin_id():
        _need = "resetverify" if data == "admin_verify_all" else "settings"
        ok_perm, why_perm = can_use_cmd(query.from_user.id, _need)
        if not ok_perm:
            await notify_locked(update, why_perm)
            return

    if data == "admin_verify_all":
        await db_query(
            "UPDATE users SET phone_number = NULL, ip_address = NULL, skip_ip = 0, captcha_verified = 0",
            commit=True,
        )
        await reset_all_ip_logs()
        pending_miniapp_captcha.clear()
        try:
            await query.answer(
                "Đã đặt lại xác minh toàn bộ thành công!", show_alert=True
            )
        except Exception:
            pass
        await query.message.reply_text(
            f"{E['CHECK2']} <b>ĐÃ ĐẶT LẠI TRẠNG THÁI XÁC MINH TOÀN BỘ THÀNH VIÊN!</b>\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"Tất cả người dùng sẽ phải xác minh lại từ đầu khi tương tác với Bot.",
            parse_mode="HTML",
        )
        return

    key_map = {
        "toggle_verify_phone": "verify_phone",
        "toggle_verify_ip": "verify_ip",
        "toggle_lock_dup_ip": "lock_dup_ip",
        "toggle_verify_channel": "verify_channel",
        "toggle_verify_captcha": "verify_captcha",
        "toggle_allow_withdraw": "allow_withdraw",
        "toggle_auto_buy_code": "auto_buy_code",
    }
    if data in key_map:
        setting_key = key_map[data]
        curr_val = await get_verify_setting(setting_key)
        new_val = not curr_val
        await set_verify_setting(setting_key, new_val)

        status_text = "🟢 BẬT" if new_val else "🔴 TẮT"
        try:
            await query.answer(f"Đã chuyển trạng thái sang {status_text}")
        except Exception:
            pass

        text, reply_markup = await build_admin_menu()
        try:
            await query.edit_message_text(
                text, reply_markup=reply_markup, parse_mode="HTML"
            )
        except Exception:
            pass


async def adm_panel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return

    keyboard = [
        [
            abtn(
                "/broadcast (Gửi thông báo)",
                "MONEY_FLY",
                callback_data="adm_step_broadcast",
            ),
            abtn(
                "/addstock (Thêm mã code)",
                "PLUS",
                callback_data="adm_step_addstock",
            ),
        ],
        [
            abtn(
                "/addbal (Cộng tiền user)",
                "MONEY",
                callback_data="adm_step_addbal",
            ),
            abtn(
                "/subbal (Trừ tiền user)",
                "CARD",
                callback_data="adm_step_subbal",
            ),
        ],
        [
            abtn(
                "/info (Xem chi tiết user)",
                "BULB",
                callback_data="adm_step_info",
            ),
            abtn(
                "/detail (Kiểm tra ID chi tiết)",
                "SHIELD2",
                callback_data="adm_step_detail",
            ),
        ],
        [
            abtn(
                "/ban (Cấm vĩnh viễn)",
                "CROSS",
                callback_data="adm_step_ban",
            ),
            abtn(
                "/unban (Gỡ cấm user)",
                "UNLOCK",
                callback_data="adm_step_unban",
            ),
        ],
        [
            abtn(
                "/banwd (Cấm rút code)",
                "ALERT",
                callback_data="adm_step_banwd",
            ),
            abtn(
                "/unbanwd (Gỡ cấm rút code)",
                "TARGET",
                callback_data="adm_step_unbanwd",
            ),
        ],
        [
            abtn(
                "/stock (Thống kê kho code)",
                "BATTERY",
                callback_data="adm_act_stock",
            ),
            abtn(
                "/liststock (Danh sách code)",
                "INBOX",
                callback_data="adm_act_liststock",
            ),
        ],
        [
            abtn(
                "/users (Thống kê thành viên)",
                "PC",
                callback_data="adm_act_users",
            ),
            abtn(
                "/maint (Bật/Tắt bảo trì)",
                "PICK",
                callback_data="adm_act_maint",
            ),
        ],
        [abtn(
            "/resetverify (Reset xác minh toàn bộ)",
            "REFRESH",
            callback_data="adm_act_resetverify",
        )],
    ]

    msg = (
        f"{E['SHIELD']} <b>BẢNG ĐIỀU KHIỂN LỆNH ADMIN VIP</b> {E['CROWN']}\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"<i>Bấm vào các nút bên dưới, sau đó bạn chỉ cần gửi trực tiếp nội dung/số liệu cần thao tác:</i>\n\n"
        f"{E['RIGHT']} <b>/broadcast:</b> Gửi thông báo đến toàn bộ người dùng & nhóm.\n"
        f"{E['RIGHT']} <b>/addstock:</b> Thêm mã code mới vào kho (tự lọc code trùng).\n"
        f"{E['RIGHT']} <b>/addbal / subbal:</b> Cộng hoặc trừ số dư tài khoản user.\n"
        f"{E['RIGHT']} <b>/info / detail:</b> Xem thông tin chi tiết user.\n"
        f"{E['RIGHT']} <b>/ban / unban:</b> Quản lý trạng thái khóa tài khoản.\n"
        f"{E['RIGHT']} <b>/banwd / unbanwd:</b> Quản lý trạng thái cấm rút code.\n\n"
        f"{E['STAR']} <b>LỆNH MỚI:</b>\n"
        f"{E['RIGHT']} <b>/checkip:</b> Kiểm tra toàn bộ tài khoản trùng IP / SĐT / @name.\n"
        f"{E['RIGHT']} <b>/biofriends ID:</b> Kiểm tra bạn bè được mời có tiểu sử @Lienminhvietnam.\n"
        f"{E['RIGHT']} <b>/stats:</b> Bảng thống kê tổng quan hệ thống.\n"
        f"{E['RIGHT']} <b>/find từ_khóa:</b> Tìm user theo ID / @username / SĐT / IP.\n"
        f"{E['RIGHT']} <b>/lookup IP|SĐT|@name|ID:</b> Tra cứu full thông tin user.\n"
        f"{E['RIGHT']} <b>/banlist, /wdbanlist:</b> Danh sách bị khóa / bị cấm rút code.\n"
        f"{E['RIGHT']} <b>/topbal:</b> Top số dư cao nhất.\n"
        f"{E['RIGHT']} <b>/dupip, /dupphone:</b> IP / SĐT dùng chung nhiều tài khoản.\n"
        f"{E['RIGHT']} <b>/sendmsg ID nội_dung:</b> Nhắn riêng cho 1 user.\n"
        f"{E['RIGHT']} <b>/addgroup, /delgroup, /listgroup, /checkgroup:</b> Quản lý nhóm yêu cầu tham gia.\n"
        f"{E['RIGHT']} <b>/price, /setprice, /upprice, /downprice:</b> Xem / đổi giá code.\n"
        f"{E['RIGHT']} <b>/ref, /setref:</b> Xem / đổi tiền thưởng khi mời 1 bạn bè."
    )
    await update.message.reply_text(
        msg, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode="HTML"
    )


async def adm_step_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not is_admin(update):
        return
    data = query.data or ""
    user_id = query.from_user.id
    if user_id != main_admin_id():
        _c = data.replace("adm_act_", "").replace("adm_step_", "")
        ok_perm, why_perm = can_use_cmd(user_id, _c)
        if not ok_perm:
            await notify_locked(update, why_perm)
            return
    try:
        await query.answer()
    except Exception:
        pass

    if data.startswith("adm_act_"):
        admin_input_states.pop(user_id, None)
        action = data.replace("adm_act_", "")
        if action == "stock":
            res1 = await db_query(
                "SELECT COUNT(*) FROM code_stock WHERE is_used=0",
                fetchone=True,
            )
            cnt = res1[0] if res1 else 0
            await query.message.reply_text(
                f"{E['FIRE']} <b>Thống kê kho code:</b> Tổng số code chưa sử dụng: <b>{cnt:,}</b>",
                parse_mode="HTML",
            )
        elif action == "liststock":
            codes_list = await db_query(
                "SELECT id, code_val, created_at FROM code_stock WHERE is_used=0 ORDER BY id DESC LIMIT 20",
                fetchall=True,
            )
            if not codes_list:
                await query.message.reply_text(
                    f"{E['BANDAGE']} Kho code đang trống!", parse_mode="HTML"
                )
                return
            text_res = f"{E['TOP']} <b>20 Code mới nhất trong kho:</b>\n"
            for cid, cval, cat in codes_list:
                text_res += (
                    f"• ID: <code>{cid}</code> | Code: <code>{cval}</code>\n"
                )
            await query.message.reply_text(text_res, parse_mode="HTML")
        elif action == "users":
            res = await db_query("SELECT COUNT(*) FROM users", fetchone=True)
            await query.message.reply_text(
                f"{E['RIGHT']} Tổng số thành viên trong hệ thống: <b>{res[0]:,}</b>",
                parse_mode="HTML",
            )
        elif action == "maint":
            curr = await is_maintenance()
            new_val = "0" if curr else "1"
            await db_query(
                "UPDATE settings SET value=%s WHERE key='maintenance'",
                (new_val,),
                commit=True,
            )
            status_str = (
                "BẮT ĐẦU BẢO TRÌ 🔴"
                if new_val == "1"
                else "TẮT BẢO TRÌ 🟢"
            )
            await query.message.reply_text(
                f"{E['GEAR']} Trạng thái hệ thống đã đổi thành: <b>{status_str}</b>",
                parse_mode="HTML",
            )
        elif action == "resetverify":
            await db_query(
                "UPDATE users SET phone_number = NULL, ip_address = NULL, skip_ip = 0, captcha_verified = 0",
                commit=True,
            )
            await reset_all_ip_logs()
            pending_miniapp_captcha.clear()
            await query.message.reply_text(
                f"{E['REFRESH']} Đã đặt lại trạng thái xác minh toàn bộ thành viên!",
                parse_mode="HTML",
            )
        return

    step_map = {
        "adm_step_broadcast": (
            "broadcast",
            f"{E['MONEY_FLY']} <b>Nhập nội dung thông báo bạn muốn gửi:</b>\n<i>(Chỉ cần gửi nội dung, không cần gõ /broadcast)</i>",
        ),
        "adm_step_addstock": (
            "addstock",
            f"{E['PLUS']} <b>Nhập danh sách mã code cần thêm:</b>\n<i>(Có thể nhập nhiều mã cách nhau bằng khoảng trắng hoặc xuống dòng. Code trùng sẽ tự động bị lọc)</i>",
        ),
        "adm_step_addbal": (
            "addbal",
            f"{E['CROWN']} <b>Nhập thông tin theo cú pháp:</b> <code>USER_ID SỐ_TIỀN</code>\n<i>Ví dụ: 5633649201 50000</i>",
        ),
        "adm_step_subbal": (
            "subbal",
            f"{E['WARN']} <b>Nhập thông tin theo cú pháp:</b> <code>USER_ID SỐ_TIỀN</code>\n<i>Ví dụ: 5633649201 20000</i>",
        ),
        "adm_step_info": (
            "info",
            f"{E['CLIP']} <b>Nhập USER_ID cần xem thông tin cơ bản:</b>",
        ),
        "adm_step_detail": (
            "detail",
            f"{E['SHIELD']} <b>Nhập USER_ID cần kiểm tra chi tiết đầy đủ:</b>",
        ),
        "adm_step_ban": (
            "ban",
            f"{E['CROSS']} <b>Nhập USER_ID cần cấm vĩnh viễn:</b>",
        ),
        "adm_step_unban": (
            "unban",
            f"{E['CHECK']} <b>Nhập USER_ID cần gỡ cấm:</b>",
        ),
        "adm_step_banwd": (
            "banwd",
            f"{E['WARN']} <b>Nhập USER_ID cần cấm rút code:</b>",
        ),
        "adm_step_unbanwd": (
            "unbanwd",
            f"{E['RIGHT']} <b>Nhập USER_ID cần gỡ cấm rút code:</b>",
        ),
    }

    if data in step_map:
        cmd_type, prompt_text = step_map[data]
        admin_input_states[user_id] = cmd_type
        await query.message.reply_text(prompt_text, parse_mode="HTML")


async def build_user_info_text(target_id: int):
    u = await db_query(
        "SELECT * FROM users WHERE user_id=%s", (target_id,), fetchone=True
    )
    if not u:
        return None
    invited_count = await get_valid_referrals_count(target_id)
    username = f"@{u[1]}" if u[1] else "Chưa đặt"
    referrer = u[4] if u[4] is not None else "Không có"
    phone_val = u[8] if len(u) > 8 and u[8] else "Chưa xác minh"
    # IP lưu ở bảng ip_logs (không còn nằm trong users)
    ips = await get_user_ips(target_id)
    if ips:
        ip_lines = []
        for one_ip in ips[:5]:
            others = await db_query(
                "SELECT l.user_id, u.username FROM ip_logs l "
                "JOIN users u ON u.user_id = l.user_id "
                "WHERE l.ip_address=%s AND l.user_id<>%s "
                "ORDER BY u.joined_at ASC LIMIT 10",
                (one_ip, target_id),
                fetchall=True,
            )
            line = f"<code>{_html.escape(one_ip)}</code>"
            if others:
                names = ", ".join(
                    f"{('@' + _html.escape(n)) if n else 'N/A'} (<code>{i}</code>)"
                    for i, n in others
                )
                line += f"\n   {E['WARN']} Trùng với {len(others)} TK: {names}"
            ip_lines.append(line)
        ip_block = "\n".join(ip_lines)
    else:
        ip_block = "<code>Chưa xác minh</code>"
    return (
        f"{E['LOVE_FACE']} <b>THÔNG TIN CHI TIẾT USER</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"{E['RIGHT']} ID: <code>{u[0]}</code>\n"
        f"{E['PHONE']} SĐT: <code>{phone_val}</code>\n"
        f"{E['GLOBE']} IP: {ip_block}\n"
        f"{E['CROWN2']} Username: {username}\n"
        f"{E['MONEY']} Số dư: <code>{u[2]:,}đ</code>\n"
        f"{E['RIGHT']} Khách giới thiệu: <code>{referrer}</code>\n"
        f"{E['ROCKET']} Đã mời thành công: <code>{invited_count}</code> người\n"
        f"{E['CROSS']} Khóa TK: <b>{'CÓ' if u[5] else 'KHÔNG'}</b>\n"
        f"{E['WARN']} Cấm rút code: <b>{'CÓ' if u[6] else 'KHÔNG'}</b>\n"
        f"{E['HOURGLASS']} Tham gia: <code>{u[7]}</code>"
    )


async def userinfo_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not is_admin(update):
        return
    if query.from_user.id != main_admin_id():
        ok_perm, why_perm = can_use_cmd(query.from_user.id, "info")
        if not ok_perm:
            await notify_locked(update, why_perm)
            return
    try:
        await query.answer()
    except Exception:
        pass
    try:
        target_id = int((query.data or "").replace("userinfo_", ""))
    except ValueError:
        return
    text = await build_user_info_text(target_id)
    if not text:
        await query.message.reply_text(
            f"{E['CROSS']} Không tìm thấy user này.", parse_mode="HTML"
        )
        return
    await query.message.reply_text(text, parse_mode="HTML")


ADMIN_PAGES = [
    {
        "icon": "CART",
        "title": "KHO CODE",
        "desc": (
            "• <b>/addstock</b> – thêm code (tự lọc trùng)\n"
            "• <b>/liststock</b> – 50 code mới nhất trong kho\n"
            "• <b>/stock</b> – thống kê số code còn lại\n"
            "• <b>/buyhistory</b> – 30 lượt mua code gần nhất\n"
            "• <b>/delhistory</b> – lịch sử code đã xóa\n"
            "• <b>/clearstock</b> – ⚠️ xóa TOÀN BỘ kho code"
        ),
        "items": [
            ("/addstock", "i", "addstock", "PLUS"),
            ("/liststock", "r", "liststock", "INBOX"),
            ("/stock", "r", "stock", "BATTERY"),
            ("/buyhistory", "r", "buyhistory", "CART"),
            ("/delhistory", "r", "delhistory", "TRASH"),
            ("/clearstock", "c", "clearstock", "ALERT"),
        ],
    },
    {
        "icon": "MONEY",
        "title": "SỐ DƯ & GIAO DỊCH",
        "desc": (
            "• <b>/addbal</b> – cộng tiền user\n"
            "• <b>/subbal</b> – trừ tiền user\n"
            "• <b>/topbal</b> – top 15 số dư cao nhất\n"
            "• <b>/txlog</b> – 20 giao dịch gần nhất của user\n"
            "• <b>/txfull</b> – toàn bộ lịch sử giao dịch của user\n"
            "• <b>/wdpending</b> – xem lại lệnh rút STK đang chờ (Bot STK)\n"
            "• <b>/wdlimits</b> – xem min / max rút tiền  |  <b>/setminwd</b> – đặt rút tối thiểu  |  <b>/setmaxwd</b> – đặt rút tối đa (Bot STK)\n"
            "• <b>/wdstats</b> – thống kê lệnh rút  |  <b>/wdhistory</b> – 20 lệnh rút gần nhất (Bot STK)\n"
            "• <b>/getbank</b> – xem STK đã liên kết của user  |  <b>/unlinkbank</b> – gỡ STK của user (Bot STK)\n"
            "• <b>/zerobal</b> – ⚠️ đưa số dư MỌI user về 0"
        ),
        "items": [
            ("/addbal", "i", "addbal", "MONEY_FLY"),
            ("/subbal", "i", "subbal", "MONEY2"),
            ("/topbal", "r", "topbal", "TOP"),
            ("/txlog", "i", "txlog", "CARD"),
            ("/txfull", "i", "txfull", "SCALE"),
            ("/wdpending", "r", "wdpending", "INBOX"),
            ("/wdlimits", "r", "wdlimits", "SCALE"),
            ("/setminwd", "i", "setminwd", "MONEY2"),
            ("/setmaxwd", "i", "setmaxwd", "MONEY_FLY"),
            ("/wdstats", "r", "wdstats", "TOP2"),
            ("/wdhistory", "r", "wdhistory", "CARD"),
            ("/getbank", "i", "getbank", "BANK"),
            ("/unlinkbank", "i", "unlinkbank", "TRASH"),
            ("/zerobal", "c", "zerobal", "ALERT"),
        ],
    },
    {
        "icon": "UNLOCK",
        "title": "KHÓA / MỞ KHÓA",
        "desc": (
            "• <b>/ban</b> – khóa vĩnh viễn  |  <b>/unban</b> – gỡ khóa\n"
            "• <b>/banwd</b> – cấm rút code  |  <b>/unbanwd</b> – gỡ cấm rút\n"
            "• <b>/unall</b> – mở TẤT CẢ hạn chế (khóa, cấm rút, captcha, captcha MiniApp, IP)\n"
            "• <b>/uncap</b> – mở khóa + bỏ qua captcha (cả captcha MiniApp)\n"
            "• <b>/skipip</b> – bỏ qua kiểm tra IP\n"
            "• <b>/unip</b> – mở khóa trùng IP\n"
            "• <b>/banlist</b> – DS bị khóa  |  <b>/wdbanlist</b> – DS bị cấm rút"
        ),
        "items": [
            ("/ban", "i", "ban", "CROSS"),
            ("/unban", "i", "unban", "UNLOCK"),
            ("/banwd", "i", "banwd", "SHIELD"),
            ("/unbanwd", "i", "unbanwd", "TARGET"),
            ("/unall", "i", "unall", "LOVE1"),
            ("/uncap", "i", "uncap", "DICE"),
            ("/skipip", "i", "skipip", "LINK"),
            ("/unip", "i", "unip", "REFRESH"),
            ("/banlist", "r", "banlist", "PIN2"),
            ("/wdbanlist", "r", "wdbanlist", "PIN"),
        ],
    },
    {
        "icon": "BULB",
        "title": "TRA CỨU USER",
        "desc": (
            "• <b>/info</b> – thông tin cơ bản user\n"
            "• <b>/detail</b> – thông tin chi tiết + người giới thiệu\n"
            "• <b>/lookup</b> – tra cứu IP / SĐT / @name\n"
            "• <b>/checkip</b> – ⭐ kiểm tra TOÀN BỘ tài khoản trùng IP / SĐT / @name\n"
            "• <b>/find</b> – tìm theo ID / @username / SĐT / IP\n"
            "• <b>/friends</b> – danh sách bạn bè do user mời\n"
            "• <b>/users</b> – tổng thành viên + nút xem nhanh\n"
            "• <b>/dupip</b>, <b>/dupphone</b> – IP / SĐT dùng chung nhiều tài khoản"
        ),
        "items": [
            ("/info", "i", "info", "BULB"),
            ("/detail", "i", "detail", "SHIELD2"),
            ("/lookup", "i", "lookup", "IMAGE"),
            ("/checkip", "i", "checkip", "GLOBE"),
            ("/find", "i", "find", "TARGET"),
            ("/friends", "i", "friends", "NEXT"),
            ("/users", "r", "users", "PC"),
            ("/dupip", "r", "dupip", "LINK"),
            ("/dupphone", "r", "dupphone", "PHONE"),
        ],
    },
    {
        "icon": "SHIELD",
        "title": "BUFF REF & HỆ THỐNG",
        "desc": (
            "• <b>/biofriends</b> – check bio bạn bè của 1 user\n"
            "• <b>/checkref</b> – check bio người được giới thiệu\n"
            "• <b>/scanbio</b> – quét & khóa toàn hệ thống\n"
            "• <b>/broadcast</b> – thông báo toàn bộ  |  <b>/sendmsg</b> – nhắn 1 user\n"
            "• <b>/stats</b> – thống kê tổng quan\n"
            "• <b>/maint</b> – bật/tắt bảo trì\n"
            "• <b>/resetverify</b> – ⚠️ reset xác minh toàn bộ\n"
            "• <b>/wipeall</b> – ⚠️ XÓA SẠCH dữ liệu hệ thống\n"
            "• <b>Cài đặt</b> – bật/tắt SĐT, IP, Kênh, Captcha, Rút tiền, Auto mua code"
        ),
        "items": [
            ("/biofriends", "i", "biofriends", "SHIELD2"),
            ("/checkref", "i", "checkref", "PIN2"),
            ("/scanbio", "c", "scanbio", "PICK"),
            ("/broadcast", "i", "broadcast", "BOOM"),
            ("/sendmsg", "i", "sendmsg", "MAIL"),
            ("/stats", "r", "stats", "TOP2"),
            ("/maint", "r", "maint", "PC"),
            ("/resetverify", "c", "resetverify", "REFRESH"),
            ("/wipeall", "c", "wipeall", "TRASH"),
            ("Cài đặt bật/tắt", "s", "", "LAPTOP"),
        ],
    },
    {
        "icon": "TOP",
        "title": "NHÓM YÊU CẦU, GIÁ CODE & LINK GAME",
        "desc": (
            "• <b>/addgroup</b> – thêm nhóm/kênh bắt buộc (bot phải là admin)\n"
            "• <b>/delgroup</b> – xóa nhóm (nhập ID số trong danh sách hoặc @username)\n"
            "• <b>/listgroup</b> – danh sách nhóm đang yêu cầu\n"
            "• <b>/checkgroup</b> – kiểm tra bot có là admin ở TẤT CẢ nhóm không\n"
            "• <b>/checkadmin</b> – kiểm tra bot có là admin ở 1 nhóm cụ thể không\n"
            "• <b>/clearallgroup</b> – ⚠️ xóa TẤT CẢ nhóm yêu cầu tham gia\n"
            "• <b>/price</b> – xem giá code hiện tại\n"
            "• <b>/setprice</b> – đặt giá mới  |  <b>/upprice</b> – tăng giá  |  <b>/downprice</b> – giảm giá\n"
            "• <b>/ref</b> – xem tiền thưởng mời 1 bạn bè  |  <b>/setref</b> – đổi tiền thưởng mời bạn bè\n"
            "• <b>/gamelinks</b> – xem link Nhập Code &amp; link Room hiện tại\n"
            "• <b>/setcodelink</b> – đổi link <b>Nhập Code</b> (nút trong Link Game)\n"
            "• <b>/setroomlink</b> – đổi link <b>Room</b> chơi game\n"
            "• <b>/supportinfo</b> – xem <b>nhóm hỗ trợ chính thức</b> &amp; <b>admin hỗ trợ</b> hiện tại\n"
            "• <b>/setsupportgroup</b> – đổi @ <b>nhóm hỗ trợ chính thức</b>\n"
            "• <b>/setsupportadmin</b> – đổi @ <b>admin hỗ trợ</b>"
        ),
        "items": [
            ("/addgroup", "i", "addgroup", "PLUS"),
            ("/delgroup", "i", "delgroup", "TRASH"),
            ("/listgroup", "r", "listgroup", "PIN2"),
            ("/checkgroup", "r", "checkgroup", "SHIELD2"),
            ("/checkadmin", "i", "checkadmin", "TARGET"),
            ("/clearallgroup", "c", "clearallgroup", "ALERT"),
            ("/price", "r", "price", "CARD"),
            ("/setprice", "i", "setprice", "MONEY"),
            ("/upprice", "i", "upprice", "UPRIGHT"),
            ("/downprice", "i", "downprice", "NEXT"),
            ("/ref", "r", "ref", "MONEY_FLY"),
            ("/setref", "i", "setref", "MONEY2"),
            ("/gamelinks", "r", "gamelinks", "LINK"),
            ("/setcodelink", "i", "setcodelink", "LINK"),
            ("/setroomlink", "i", "setroomlink", "PIN"),
            ("/supportinfo", "r", "supportinfo", "PHONE"),
            ("/setsupportgroup", "i", "setsupportgroup", "PIN2"),
            ("/setsupportadmin", "i", "setsupportadmin", "SHIELD"),
        ],
    },
    {
        "icon": "SHIELD2",
        "title": "QUẢN LÝ ADMIN",
        "desc": (
            "• <b>/addadmin USER_ID</b> – thêm admin (admin phụ gửi yêu cầu đến admin chính duyệt)\n"
            "• <b>/manageadmins</b> – xem danh sách admin, khóa/mở quyền admin phụ\n"
            "• Chỉ admin chính mới được duyệt yêu cầu và khóa/mở quyền admin khác."
        ),
        "items": [
            ("/addadmin", "i", "addadmin", "PLUS"),
            ("/manageadmins", "r", "manageadmins", "SHIELD"),
        ],
    },
]

ADMIN_INPUT_PROMPTS = {
    "addadmin": "Nhập <b>USER_ID</b> cần thêm làm admin. Ví dụ: <code>123456789</code>\n<i>Admin phụ sẽ gửi yêu cầu đến admin chính để duyệt.</i>",
    "addstock": "Nhập danh sách code (cách nhau bằng khoảng trắng hoặc xuống dòng):",
    "addbal": "Nhập: <code>USER_ID SỐ_TIỀN</code>\n<i>Ví dụ: 5633649201 50000</i>",
    "subbal": "Nhập: <code>USER_ID SỐ_TIỀN</code>\n<i>Ví dụ: 5633649201 20000</i>",
    "txlog": "Nhập <b>USER_ID</b> cần xem 20 giao dịch gần nhất:",
    "txfull": "Nhập <b>USER_ID</b> cần xem toàn bộ lịch sử giao dịch:",
    "ban": "Nhập <b>USER_ID</b> cần khóa vĩnh viễn:",
    "unban": "Nhập <b>USER_ID</b> cần gỡ khóa:",
    "banwd": "Nhập <b>USER_ID</b> cần cấm rút code:",
    "unbanwd": "Nhập <b>USER_ID</b> cần gỡ cấm rút code:",
    "unall": "Nhập <b>USER_ID</b> cần mở tất cả hạn chế:",
    "uncap": "Nhập <b>USER_ID</b> cần mở khóa captcha/tài khoản:",
    "skipip": "Nhập <b>USER_ID</b> cần bỏ qua kiểm tra IP:",
    "unip": "Nhập <b>USER_ID</b> cần mở khóa trùng IP:",
    "info": "Nhập <b>USER_ID</b> cần xem thông tin cơ bản:",
    "detail": "Nhập <b>USER_ID</b> cần xem thông tin chi tiết:",
    "checkip": (
        "Nhập <b>IP / Số điện thoại / @username / USER_ID</b> cần check trùng IP (hoặc gõ <code>all</code> để xem toàn bộ IP trùng):\n"
        "<i>VD: <code>113.161.1.1</code> hoặc <code>+84901234567</code> hoặc <code>@username</code></i>"
    ),
    "find": "Nhập từ khóa: <b>ID / @username / SĐT / IP</b>",
    "lookup": "Nhập <b>IP / SĐT / @username / USER_ID</b> để tra cứu:",
    "friends": "Nhập <b>USER_ID</b> cần xem danh sách bạn bè đã mời:",
    "biofriends": "Nhập <b>USER_ID</b> người mời cần check bio bạn bè:",
    "checkref": "Nhập <b>USER_ID hoặc @username</b> người giới thiệu:",
    "broadcast": "Nhập nội dung thông báo gửi toàn bộ người dùng & nhóm:",
    "sendmsg": "Nhập: <code>USER_ID Nội dung tin nhắn</code>",
    "addgroup": "Nhập: <code>@username</code> hoặc link <code>t.me/...</code>\n<i>Nhóm riêng tư:</i> <code>-100123... https://t.me/+linkmoi</code>\n⚠️ Bot phải là <b>admin</b> của nhóm trước.",
    "delgroup": "Nhập <b>ID số</b> (trong /listgroup) hoặc <b>@username</b> nhóm cần xóa:",
    "checkadmin": "Nhập <b>@username / link / ID</b> nhóm cần kiểm tra bot đã là admin chưa:",
    "setprice": "Nhập giá code mới (VD: <code>3000</code>):",
    "upprice": "Nhập số tiền muốn <b>TĂNG</b> giá (VD: <code>500</code>):",
    "downprice": "Nhập số tiền muốn <b>GIẢM</b> giá (VD: <code>500</code>):",
    "setref": "Nhập số tiền thưởng <b>mỗi 1 bạn bè mời thành công</b> (VD: <code>15000</code>):",
    "setminwd": "Nhập số tiền <b>rút TỐI THIỂU</b> mới (VD: <code>20000</code>):",
    "setmaxwd": "Nhập số tiền <b>rút TỐI ĐA / 1 lệnh</b> mới (VD: <code>5000000</code>):",
    "getbank": "Nhập <b>USER_ID</b> cần xem tài khoản ngân hàng đã liên kết:",
    "unlinkbank": "Nhập <b>USER_ID</b> cần gỡ liên kết tài khoản ngân hàng:",
    "setcodelink": "Nhập <b>link Nhập Code</b> mới (VD: <code>https://t.me/ten_bot_game</code> hoặc <code>@ten_bot_game</code>).\n<i>Gõ <code>macdinh</code> để quay về link mặc định.</i>",
    "setsupportgroup": "Nhập <b>@nhóm hỗ trợ chính thức</b> mới (VD: <code>@nhom_ho_tro</code> hoặc <code>https://t.me/nhom_ho_tro</code>).\n<i>Gõ <code>macdinh</code> để quay về mặc định.</i>",
    "setsupportadmin": "Nhập <b>@admin hỗ trợ</b> mới (VD: <code>@ten_admin</code>, link <code>https://t.me/ten_admin</code> hoặc ID số).\n<i>Gõ <code>macdinh</code> để quay về mặc định (chủ bot).</i>",
    "setroomlink": "Nhập <b>link Room</b> mới (VD: <code>https://t.me/ten_room</code> hoặc <code>@ten_room</code>).\n<i>Gõ <code>macdinh</code> để quay về link mặc định.</i>",
}

ADMIN_CONFIRM_TEXT = {
    "clearstock": "XÓA TOÀN BỘ KHO CODE",
    "zerobal": "ĐƯA SỐ DƯ CỦA TẤT CẢ USER VỀ 0",
    "scanbio": "QUÉT BIO TOÀN HỆ THỐNG VÀ KHÓA TÀI KHOẢN BUFF (mất khá nhiều thời gian)",
    "resetverify": "RESET XÁC MINH CỦA TOÀN BỘ THÀNH VIÊN",
    "wipeall": "XÓA SẠCH TOÀN BỘ NGƯỜI DÙNG, TÀI KHOẢN NHẬN TIỀN, KHO CODE VÀ GIAO DỊCH",
    "clearallgroup": "XÓA TẤT CẢ NHÓM/KÊNH YÊU CẦU THAM GIA (user sẽ không bị bắt tham gia nhóm nào nữa)",
}

_ADMIN_ALL_CMDS = {
    cmd for pg in ADMIN_PAGES for _, _, cmd, _ in pg["items"] if cmd
}

ADMIN_TAB_NAMES = [
    "Kho Code",
    "Số Dư",
    "Khóa/Mở",
    "Tra Cứu",
    "Hệ Thống",
    "Nhóm/Giá/Link",
    "Quản lý Admin",
]
ADMIN_NAV_TEXTS = {"Trang Trước", "Trang Sau", "Đóng Menu"}
admin_menu_page = _Scoped("admin_menu_page", dict)


# ============================================================
# PHÂN QUYỀN ADMIN PHỤ (do admin chính quản lý)
# - Admin chính (main_admin_id()): toàn quyền, không bị khoá.
# - Admin phụ: khoá/mở theo TỪNG LỆNH và theo TỪNG PHẦN MENU.
# - Lệnh nguy hiểm mặc định bị khoá với admin phụ (admin chính có thể mở).
# ============================================================
ADMIN_PERMS = _Scoped("admin_perms", dict)  # admin_id -> {perm_key: bool}

DANGEROUS_CMDS = {
    "setminwd", "setmaxwd",   # đổi hạn mức rút tiền: mặc định chỉ admin chính (có thể mở cho admin phụ)
    "clearstock", "zerobal", "scanbio",
    "resetverify", "wipeall", "clearallgroup",
}
CMD_ALIASES = {"clearstockall": "clearstock", "checkfriends": "friends"}
PERM_ORDERS = "orders"


def _build_perm_registry():
    page_cmds, cmd_page = [], {}
    for pi, pg in enumerate(ADMIN_PAGES):
        lst = []
        for label, mode, cmd, _icon in pg["items"]:
            key = "settings" if mode == "s" else cmd
            if not key or key == "manageadmins":
                continue
            lst.append((key, label))
            cmd_page[key] = pi
        page_cmds.append(lst)
    return page_cmds, cmd_page


PAGE_CMDS, CMD_PAGE = _build_perm_registry()
ALL_PERM_KEYS = (
    [f"page:{i}" for i in range(len(ADMIN_PAGES))]
    + [f"cmd:{k}" for lst in PAGE_CMDS for k, _ in lst]
    + [PERM_ORDERS]
)


def canon_cmd(cmd: str) -> str:
    c = (cmd or "").strip().lstrip("/").lower()
    return CMD_ALIASES.get(c, c)


def _perm_default(key: str) -> bool:
    if key.startswith("cmd:"):
        return key[4:] not in DANGEROUS_CMDS
    return True


def perm_value(admin_id: int, key: str) -> bool:
    """Giá trị quyền đã cấu hình (không quan tâm admin có đang hoạt động hay không)."""
    v = ADMIN_PERMS.get(admin_id, {}).get(key)
    return _perm_default(key) if v is None else bool(v)


def perm_allowed(admin_id: int, key: str) -> bool:
    if admin_id == main_admin_id():
        return True
    if admin_id not in ADMIN_IDS:
        return False
    return perm_value(admin_id, key)


def can_use_cmd(admin_id: int, cmd: str):
    """Trả về (được_dùng, lý_do). lý_do: '' | 'cmd' | 'page'."""
    if admin_id == main_admin_id():
        return True, ""
    if admin_id not in ADMIN_IDS:
        return False, "cmd"
    c = canon_cmd(cmd)
    if not c:
        return True, ""
    if c == "manageadmins":
        return False, "cmd"
    pg = CMD_PAGE.get(c)
    if pg is not None and not perm_allowed(admin_id, f"page:{pg}"):
        return False, "page"
    if not perm_allowed(admin_id, f"cmd:{c}"):
        return False, "cmd"
    return True, ""


def order_admin_ids():
    return [a for a in list(ADMIN_IDS) if perm_allowed(a, PERM_ORDERS)]


LOCKED_CMD_TEXT = "Bạn đã bị khoá sử dụng lệnh này. Liên hệ admin chính để được mở khoá."
LOCKED_PAGE_TEXT = "Bạn đã bị khoá sử dụng phần menu này. Liên hệ admin chính để được mở khoá."


async def notify_locked(update: Update, why: str = "cmd"):
    text = LOCKED_PAGE_TEXT if why == "page" else LOCKED_CMD_TEXT
    q = update.callback_query
    if q:
        try:
            await q.answer("🔒 " + text, show_alert=True)
            return
        except Exception:
            pass
    msg = update.effective_message
    if msg:
        try:
            await msg.reply_text(
                f"{E['CROSS']} <b>{text}</b>", parse_mode="HTML"
            )
        except Exception:
            pass


async def init_admin_perms():
    await db_query(
        """CREATE TABLE IF NOT EXISTS admin_perms (
            admin_id BIGINT NOT NULL,
            perm_key TEXT NOT NULL,
            allowed BOOLEAN NOT NULL,
            PRIMARY KEY (admin_id, perm_key)
        )""",
        commit=True,
    )
    rows = await db_query(
        "SELECT admin_id, perm_key, allowed FROM admin_perms", fetchall=True
    ) or []
    ADMIN_PERMS.clear()
    for a, k, v in rows:
        ADMIN_PERMS.setdefault(int(a), {})[k] = bool(v)


async def set_perm(admin_id: int, key: str, allowed: bool):
    await db_query(
        "INSERT INTO admin_perms (admin_id, perm_key, allowed) VALUES (%s,%s,%s) "
        "ON CONFLICT (admin_id, perm_key) DO UPDATE SET allowed=EXCLUDED.allowed",
        (admin_id, key, allowed),
        commit=True,
    )
    ADMIN_PERMS.setdefault(admin_id, {})[key] = allowed


async def set_perms_bulk(admin_id: int, keys, allowed: bool):
    keys = list(keys)

    def _cb(cur):
        for k in keys:
            cur.execute(
                "INSERT INTO admin_perms (admin_id, perm_key, allowed) VALUES (%s,%s,%s) "
                "ON CONFLICT (admin_id, perm_key) DO UPDATE SET allowed=EXCLUDED.allowed",
                (admin_id, k, allowed),
            )

    await db_transaction(_cb)
    d = ADMIN_PERMS.setdefault(admin_id, {})
    for k in keys:
        d[k] = allowed


async def reset_perms(admin_id: int):
    await db_query(
        "DELETE FROM admin_perms WHERE admin_id=%s", (admin_id,), commit=True
    )
    ADMIN_PERMS.pop(admin_id, None)

ADMIN_KB_ACTIONS = {
    label.lstrip("/"): (mode, cmd)
    for pg in ADMIN_PAGES
    for label, mode, cmd, _ in pg["items"]
}


def _akb(text: str, key: str) -> KeyboardButton:
    return KeyboardButton(
        text, api_kwargs={"icon_custom_emoji_id": AI[key][0]}
    )


def _strip_mark(txt: str) -> str:
    """Bỏ tiền tố '• ' (trang đang chọn) và '🔒 ' (bị khoá) khỏi chữ trên nút."""
    t = txt
    changed = True
    while changed:
        changed = False
        for pre in ("• ", "🔒 "):
            if t.startswith(pre):
                t = t[len(pre):]
                changed = True
    return t


def get_admin_keyboard(page: int, uid: int = None) -> ReplyKeyboardMarkup:
    last = len(ADMIN_PAGES) - 1

    def page_locked(i):
        return uid is not None and not perm_allowed(uid, f"page:{i}")

    tabs = [
        _akb(
            ("• " if i == page else "")
            + ("🔒 " if page_locked(i) else "")
            + ADMIN_TAB_NAMES[i],
            p["icon"],
        )
        for i, p in enumerate(ADMIN_PAGES)
    ]
    rows = [tabs[:3], tabs[3:]]
    row = []
    for label, mode, cmd, icon in ADMIN_PAGES[page]["items"]:
        perm_cmd = "settings" if mode == "s" else cmd
        locked = uid is not None and not can_use_cmd(uid, perm_cmd)[0]
        row.append(_akb(("🔒 " if locked else "") + label.lstrip("/"), icon))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    nav = []
    if page > 0:
        nav.append(_akb("Trang Trước", "PIN2"))
    if page < last:
        nav.append(_akb("Trang Sau", "NEXT"))
    if nav:
        rows.append(nav)
    rows.append([_akb("Đóng Menu", "CROSS")])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)


def build_admin_page_text(page: int, uid: int = None) -> str:
    pg = ADMIN_PAGES[page]
    note = ""
    if uid is not None and uid != main_admin_id():
        note = "\n<i>🔒 = lệnh / phần menu đã bị admin chính khoá.</i>"
    return (
        f"{E['GEAR']} <b>MENU QUẢN TRỊ — {ai(pg['icon'])} {pg['title']}</b>\n"
        f"Trang <b>{page + 1}/{len(ADMIN_PAGES)}</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"{pg['desc']}\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"<i>Bấm nút ở bàn phím bên dưới để thao tác. Lệnh cần dữ liệu sẽ hỏi bạn nhập.</i>"
        f"{note}"
    )


def is_admin_kb_text(txt: str) -> bool:
    raw = _strip_mark(txt)
    return (
        raw in ADMIN_TAB_NAMES
        or raw in ADMIN_NAV_TEXTS
        or raw in ADMIN_KB_ACTIONS
    )


def _find_unlocked_page(uid: int, start: int, step: int):
    i = start + step
    while 0 <= i < len(ADMIN_PAGES):
        if perm_allowed(uid, f"page:{i}"):
            return i
        i += step
    return None


async def show_admin_page(message, uid: int, page: int):
    page = max(0, min(page, len(ADMIN_PAGES) - 1))
    if not perm_allowed(uid, f"page:{page}"):
        alt = _find_unlocked_page(uid, -1, 1)
        if alt is None:
            await message.reply_text(
                f"{E['CROSS']} <b>{LOCKED_PAGE_TEXT}</b>", parse_mode="HTML"
            )
            return
        page = alt
    admin_menu_page[uid] = page
    admin_input_states.pop(uid, None)
    await message.reply_text(
        build_admin_page_text(page, uid),
        reply_markup=get_admin_keyboard(page, uid),
        parse_mode="HTML",
    )


async def admin_keyboard_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE, text: str
) -> bool:
    user = update.effective_user
    message = update.effective_message
    if not user or user.id not in ADMIN_IDS or not message:
        return False
    uid = user.id
    raw = _strip_mark(text)
    cur = admin_menu_page.get(uid, 0)

    if raw in ADMIN_TAB_NAMES:
        idx = ADMIN_TAB_NAMES.index(raw)
        if not perm_allowed(uid, f"page:{idx}"):
            await notify_locked(update, "page")
            return True
        await show_admin_page(message, uid, idx)
        return True
    if raw == "Trang Sau":
        nxt = _find_unlocked_page(uid, cur, 1)
        if nxt is None:
            await notify_locked(update, "page")
            return True
        await show_admin_page(message, uid, nxt)
        return True
    if raw == "Trang Trước":
        prv = _find_unlocked_page(uid, cur, -1)
        if prv is None:
            await notify_locked(update, "page")
            return True
        await show_admin_page(message, uid, prv)
        return True
    if raw == "Đóng Menu":
        admin_input_states.pop(uid, None)
        admin_menu_page.pop(uid, None)
        await message.reply_text(
            f"{E['CHECK2']} Đã đóng menu quản trị.",
            reply_markup=get_main_keyboard(uid),
            parse_mode="HTML",
        )
        return True

    if raw in ADMIN_KB_ACTIONS:
        mode, cmd = ADMIN_KB_ACTIONS[raw]
        if uid != main_admin_id() and cmd != "manageadmins":
            ok_perm, why_perm = can_use_cmd(
                uid, "settings" if mode == "s" else cmd
            )
            if not ok_perm:
                admin_input_states.pop(uid, None)
                await notify_locked(update, why_perm)
                return True
        if mode == "s":
            admin_input_states.pop(uid, None)
            t, markup = await build_admin_menu()
            await message.reply_text(
                t, reply_markup=markup, parse_mode="HTML"
            )
        elif mode == "i":
            admin_input_states[uid] = cmd
            prompt = ADMIN_INPUT_PROMPTS.get(cmd, "Nhập dữ liệu:")
            await message.reply_text(
                f"{E['RIGHT']} <b>/{cmd}</b>\n{prompt}", parse_mode="HTML"
            )
        elif mode == "r":
            admin_input_states.pop(uid, None)
            if cmd == "manageadmins":
                await manageadmins_command(update, context)
            else:
                await admin_commands(update, context, override_cmd=f"/{cmd}")
        elif mode == "c":
            admin_input_states.pop(uid, None)
            warn = ADMIN_CONFIRM_TEXT.get(cmd, "THỰC HIỆN LỆNH NÀY")
            markup = InlineKeyboardMarkup([[
                abtn("Xác nhận", "MEDAL", callback_data=f"amy_{cmd}"),
                abtn("Hủy", "CROSS", callback_data="amcancel"),
            ]])
            await message.reply_text(
                f"{E['WARN']} <b>XÁC NHẬN LỆNH /{cmd}</b>\n━━━━━━━━━━━━━━━━━━\n"
                f"Bạn sắp: <b>{warn}</b>\nThao tác này không thể hoàn tác!",
                reply_markup=markup,
                parse_mode="HTML",
            )
        return True
    return False


async def admin_confirm_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query
    if not query:
        return
    if not is_admin(update):
        await query.answer(
            "Bạn không có quyền thực hiện thao tác này!", show_alert=True
        )
        return
    data = query.data or ""
    if data.startswith("amy_") and query.from_user.id != main_admin_id():
        ok_perm, why_perm = can_use_cmd(query.from_user.id, data[4:])
        if not ok_perm:
            await notify_locked(update, why_perm)
            return
    try:
        await query.answer()
    except Exception:
        pass
    if data == "amcancel":
        try:
            await query.edit_message_text(
                f"{E['CROSS']} Đã hủy thao tác.", parse_mode="HTML"
            )
        except Exception:
            pass
        return
    if data.startswith("amy_"):
        cmd = data[4:]
        if cmd not in _ADMIN_ALL_CMDS:
            return
        try:
            await query.edit_message_text(
                f"{E['HOURGLASS']} Đang thực hiện /{cmd}...", parse_mode="HTML"
            )
        except Exception:
            pass
        await admin_commands(update, context, override_cmd=f"/{cmd}")


async def admin_commands(
    update: Update, context: ContextTypes.DEFAULT_TYPE, override_cmd: str = None
):
    if not is_admin(update):
        return
    message = update.effective_message
    if not message:
        return
    user_id = update.effective_user.id
    chat_id = message.chat_id

    args = list(context.args or [])
    raw_text = message.text or ""
    cmd = (raw_text.split()[0].split("@")[0].lower()) if raw_text.strip() else ""

    if override_cmd:
        cmd = override_cmd
        args = []
        raw_text = override_cmd

    elif user_id in admin_input_states and not raw_text.lstrip().startswith("/"):
        cmd_type = admin_input_states.pop(user_id)
        text_input = (message.text or "").strip()

        if cmd_type == "broadcast":
            args = text_input.split()
            raw_text = f"/broadcast {text_input}"
        elif cmd_type == "addstock":
            args = text_input.split()
            raw_text = f"/addstock {text_input}"
        elif cmd_type in ("addbal", "subbal"):
            parts = text_input.split()
            if len(parts) >= 2:
                args = parts
                raw_text = f"/{cmd_type} {parts[0]} {parts[1]}"
            else:
                admin_input_states[user_id] = cmd_type
                await message.reply_text(
                    f"{E['CROSS']} Sai cú pháp. Vui lòng nhập lại: <code>USER_ID SỐ_TIỀN</code>",
                    parse_mode="HTML",
                )
                return
        elif cmd_type in (
            "info",
            "detail",
            "ban",
            "unban",
            "banwd",
            "unbanwd",
            "checkip",
        ):
            parts = text_input.split()
            if parts:
                args = [parts[0]]
                raw_text = f"/{cmd_type} {parts[0]}"
            else:
                admin_input_states[user_id] = cmd_type
                await message.reply_text(
                    f"{E['CROSS']} Vui lòng nhập dữ liệu hợp lệ.", parse_mode="HTML"
                )
                return
        else:
            if not text_input:
                admin_input_states[user_id] = cmd_type
                await message.reply_text(
                    f"{E['CROSS']} Vui lòng nhập dữ liệu hợp lệ.",
                    parse_mode="HTML",
                )
                return
            args = text_input.split()
            raw_text = f"/{cmd_type} {text_input}"
        cmd = f"/{cmd_type}"

    if user_id != main_admin_id() and cmd:
        ok_perm, why_perm = can_use_cmd(user_id, cmd)
        if not ok_perm:
            admin_input_states.pop(user_id, None)
            await notify_locked(update, why_perm)
            return

    # Nút /addadmin trong menu dùng cùng quy trình cấp quyền như lệnh trực tiếp.
    if cmd == "/addadmin":
        if not args or not str(args[0]).isdigit():
            admin_input_states[user_id] = "addadmin"
            await message.reply_text(
                "Sai định dạng. Vui lòng nhập USER_ID dạng số, ví dụ <code>123456789</code>.",
                parse_mode="HTML",
            )
            return
        target = int(args[0])
        if target == main_admin_id():
            await message.reply_text("Đây là admin chính, không cần thêm.")
            return
        if user_id == main_admin_id():
            await db_query(
                "INSERT INTO bot_admins(user_id,is_active,added_by) VALUES(%s,TRUE,%s) "
                "ON CONFLICT(user_id) DO UPDATE SET is_active=TRUE, added_by=%s",
                (target, user_id, user_id), commit=True
            )
            if target not in ADMIN_IDS:
                ADMIN_IDS.append(target)
            await message.reply_text(
                f"Đã thêm/mở quyền admin cho ID {target}.\nBấm nút bên dưới để chọn lệnh/menu cho admin này.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⚙️ Phân quyền admin này", callback_data=f"apm_a_{target}")]]),
            )
            try:
                await context.bot.send_message(target, "Bạn đã được cấp quyền quản trị bot.")
            except Exception:
                pass
        else:
            await db_query(
                "INSERT INTO bot_admin_requests(user_id,requested_by) VALUES(%s,%s) "
                "ON CONFLICT(user_id) DO UPDATE SET requested_by=%s, requested_at=CURRENT_TIMESTAMP::text",
                (target, user_id, user_id), commit=True
            )
            keyboard = InlineKeyboardMarkup([[
                InlineKeyboardButton("✅ Duyệt thêm admin", callback_data=f"adminreq_yes_{target}"),
                InlineKeyboardButton("❌ Từ chối", callback_data=f"adminreq_no_{target}")
            ]])
            try:
                await context.bot.send_message(
                    main_admin_id(),
                    f"📨 <b>YÊU CẦU THÊM ADMIN</b>\nNgười yêu cầu: <code>{user_id}</code>\nID đề xuất: <code>{target}</code>",
                    reply_markup=keyboard, parse_mode="HTML"
                )
                await message.reply_text("Đã gửi yêu cầu thêm admin đến admin chính để duyệt.")
            except Exception:
                await message.reply_text("Không gửi được yêu cầu đến admin chính. Hãy kiểm tra bot đã được /start bởi admin chính chưa.")
        return

    try:
        if cmd == "/addstock":
            lines = raw_text.split(maxsplit=1)
            if len(lines) < 2:
                await message.reply_text(
                    f"{E['WARN']} <b>Cú pháp:</b> <code>/addstock mã_code1 mã_code2 ...</code>\n"
                    f"Hoặc xuống dòng từng mã code để thêm số lượng lớn. Bot sẽ tự động phân tích, lọc code trùng và thêm vào kho.",
                    parse_mode="HTML",
                )
                return
            codes_raw = lines[1]
            codes = re.split(r"[\s\n]+", codes_raw.strip())
            codes = [c.strip() for c in codes if c.strip()]
            if not codes:
                await message.reply_text(
                    f"{E['CROSS']} Không tìm thấy mã code hợp lệ.",
                    parse_mode="HTML",
                )
                return

            unique_codes = list(dict.fromkeys(codes))
            dup_in_input = len(codes) - len(unique_codes)

            def add_codes_auto(cursor):
                now = get_now_str()
                cursor.execute(
                    "SELECT code_val FROM code_stock WHERE code_val = ANY(%s)",
                    (unique_codes,),
                )
                existing = {r[0] for r in cursor.fetchall()}
                new_codes = [c for c in unique_codes if c not in existing]
                for c in new_codes:
                    cursor.execute(
                        "INSERT INTO code_stock (type_code, code_val, created_at) VALUES (%s, %s, %s)",
                        (1, c, now),
                    )
                return len(new_codes), len(existing)

            added_count, dup_in_stock = await db_transaction(add_codes_auto)
            total_skipped = dup_in_input + dup_in_stock
            await message.reply_text(
                f"{E['CHECK2']} <b>THÊM CODE VÀO KHO HOÀN TẤT!</b>\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"{E['PLUS']} Đã thêm mới: <b>{added_count:,}</b> mã code\n"
                f"{E['WARN']} Đã bỏ qua (trùng): <b>{total_skipped:,}</b> mã\n"
                f"   • Trùng trong danh sách nhập: <b>{dup_in_input:,}</b>\n"
                f"   • Trùng với kho hiện có: <b>{dup_in_stock:,}</b>",
                parse_mode="HTML",
            )

        elif cmd == "/liststock":
            codes_list = await db_query(
                "SELECT id, type_code, code_val, created_at FROM code_stock WHERE is_used=0 ORDER BY id DESC LIMIT 50",
                fetchall=True,
            )
            res_total = await db_query(
                "SELECT COUNT(*) FROM code_stock WHERE is_used=0",
                fetchone=True,
            )
            total_count = res_total[0] if res_total else 0
            if not codes_list:
                await message.reply_text(
                    f"{E['BANDAGE']} <b>Kho code hiện đang trống!</b>",
                    parse_mode="HTML",
                )
                return
            msg = (
                f"{E['TOP']} <b>DANH SÁCH TOÀN BỘ MÃ CODE TRONG KHO</b>\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"{E['INBOX']} Tổng số lượng chưa dùng: <b>{total_count:,}</b> code\n"
                f"{E['RIGHT']} <i>Hiển thị 50 mã code mới nhất:</i>\n\n"
            )
            for cid, tcode, cval, cat in codes_list:
                msg += f"• ID: <code>{cid}</code> | Code: <code>{cval}</code> | Thêm lúc: <code>{cat}</code>\n"
            if len(msg) > 4000:
                msg = msg[:3950] + "\n\n<i>... (Danh sách quá dài đã được rút gọn)</i>"
            await message.reply_text(msg, parse_mode="HTML")

        elif cmd == "/stock":
            res1 = await db_query(
                "SELECT COUNT(*) FROM code_stock WHERE is_used=0",
                fetchone=True,
            )
            cnt = res1[0] if res1 else 0
            await message.reply_text(
                f"{E['TOP']} <b>THỐNG KÊ KHO CODE HIỆN TẠI</b>\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"• Tổng số code chưa sử dụng: <b>{cnt:,}</b> code",
                parse_mode="HTML",
            )

        elif cmd in ("/clearstock", "/clearstockall"):

            def clear_all_codes(cursor):
                cursor.execute("SELECT code_val FROM code_stock")
                rows = cursor.fetchall()
                now = get_now_str()
                for (cval,) in rows:
                    cursor.execute(
                        "INSERT INTO code_deleted_log (code_val, deleted_at) VALUES (%s, %s)",
                        (cval, now),
                    )
                cursor.execute("DELETE FROM code_stock")
                return len(rows)

            count_deleted = await db_transaction(clear_all_codes)
            await message.reply_text(
                f"{E['CROSS']} <b>ĐÃ XÓA TOÀN BỘ KHO CODE!</b>\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"• Đã xóa sạch: <b>{count_deleted:,}</b> mã code khỏi hệ thống (Đã lưu vào lịch sử xóa).",
                parse_mode="HTML",
            )

        elif cmd == "/delhistory":
            deleted_logs = await db_query(
                "SELECT id, code_val, deleted_at FROM code_deleted_log ORDER BY id DESC LIMIT 50",
                fetchall=True,
            )
            if not deleted_logs:
                await message.reply_text(
                    f"{E['BANDAGE']} <b>Chưa có lịch sử mã code nào bị xóa!</b>",
                    parse_mode="HTML",
                )
                return
            msg = (
                f"{E['INBOX']} <b>LỊCH SỬ MÃ CODE ĐÃ XÓA</b>\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"{E['RIGHT']} <i>Hiển thị 50 mã code đã xóa gần nhất:</i>\n\n"
            )
            for cid, cval, cat in deleted_logs:
                msg += f"• ID: <code>{cid}</code> | Code: <code>{cval}</code> | Xóa lúc: <code>{cat}</code>\n"
            if len(msg) > 4000:
                msg = msg[:3950] + "\n\n<i>... (Danh sách quá dài đã được rút gọn)</i>"
            await message.reply_text(msg, parse_mode="HTML")

        elif cmd == "/buyhistory":
            rows = await db_query(
                """
                SELECT t.user_id, u.username, t.type, t.details, t.created_at
                FROM transactions t
                LEFT JOIN users u ON t.user_id = u.user_id
                WHERE t.type LIKE 'Mua Code%%' AND t.status = 'Thành công'
                ORDER BY t.id DESC LIMIT 30
                """,
                fetchall=True,
            )
            if not rows:
                await message.reply_text(
                    f"{E['BANDAGE']} <b>Chưa có người dùng nào rút code!</b>",
                    parse_mode="HTML",
                )
                return
            msg = f"{E['TOP']} <b>DANH SÁCH THÀNH VIÊN ĐÃ RÚT CODE (30 MỚI NHẤT)</b>\n━━━━━━━━━━━━━━━━━━\n\n"
            for r_user_id, username, code_type_str, details, created_at in rows:
                user_tag = (
                    f"@{username}" if username else "Chưa có @username"
                )
                msg += (
                    f"{E['RIGHT']} <b>User:</b> {user_tag} | <b>ID:</b> <code>{r_user_id}</code>\n"
                    f"{E['CARD']} <b>Loại Giao Dịch:</b> <code>{code_type_str}</code>\n"
                    f"{E['SHIELD']} <b>Nội dung:</b> <code>{_html.escape(str(details or 'Không rõ'))}</code>\n"
                    f"{E['HOURGLASS']} <b>Thời gian:</b> <code>{created_at}</code>\n"
                    "----------------------------------\n"
                )
            await message.reply_text(msg, parse_mode="HTML")

        elif cmd in ("/addbal", "/subbal"):
            if len(args) < 2:
                await message.reply_text(
                    f"Cú pháp: <code>{cmd} USER_ID SO_TIEN</code>",
                    parse_mode="HTML",
                )
                return
            target_id = int(args[0])
            amount = int(args[1])
            if amount <= 0:
                await message.reply_text(
                    f"{E['CROSS']} Số tiền phải lớn hơn 0.", parse_mode="HTML"
                )
                return
            exists = await db_query(
                "SELECT user_id FROM users WHERE user_id=%s",
                (target_id,),
                fetchone=True,
            )
            if not exists:
                await message.reply_text(
                    f"{E['CROSS']} User chưa tồn tại.", parse_mode="HTML"
                )
                return
            if cmd == "/addbal":

                def add_money(cursor):
                    cursor.execute(
                        "UPDATE users SET balance=balance+%s WHERE user_id=%s",
                        (amount, target_id),
                    )
                    cursor.execute(
                        "INSERT INTO transactions (user_id, type, amount, status, created_at, details) VALUES (%s, %s, %s, %s, %s, %s)",
                        (
                            target_id,
                            "Nạp Tiền (Admin)",
                            amount,
                            "Thành công",
                            get_now_str(),
                            "Cộng từ Admin",
                        ),
                    )
                    return True

                await db_transaction(add_money)
                await message.reply_text(
                    f"{E['CHECK2']} Đã cộng <b>+{amount:,}đ</b> cho ID <code>{target_id}</code>.",
                    parse_mode="HTML",
                )
            else:

                def deduct(cursor):
                    cursor.execute(
                        "UPDATE users SET balance=balance-%s WHERE user_id=%s AND balance>=%s",
                        (amount, target_id, amount),
                    )
                    if cursor.rowcount != 1:
                        return False
                    cursor.execute(
                        "INSERT INTO transactions (user_id, type, amount, status, created_at, details) VALUES (%s, %s, %s, %s, %s, %s)",
                        (
                            target_id,
                            "Trừ Tiền (Admin)",
                            amount,
                            "Thành công",
                            get_now_str(),
                            "Trừ từ Admin",
                        ),
                    )
                    return True

                ok = await db_transaction(deduct)
                if not ok:
                    await message.reply_text(
                        f"{E['CROSS']} Số dư user không đủ để trừ.",
                        parse_mode="HTML",
                    )
                    return
                await message.reply_text(
                    f"{E['CROSS']} Đã trừ <b>-{amount:,}đ</b> của ID <code>{target_id}</code>.",
                    parse_mode="HTML",
                )

        elif cmd == "/zerobal":
            await db_query("UPDATE users SET balance = 0", commit=True)
            await message.reply_text(
                f"{E['CHECK2']} <b>ĐÃ ĐẶT LẠI SỐ DƯ THÀNH CÔNG!</b>\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"Toàn bộ số dư của tất cả người dùng trong cơ sở dữ liệu đã được đưa về <b>0đ</b>.",
                parse_mode="HTML",
            )

        elif cmd == "/ban":
            if len(args) < 1:
                await message.reply_text(
                    "Cú pháp: <code>/ban USER_ID</code>", parse_mode="HTML"
                )
                return
            target_id = int(args[0])
            await db_query(
                "UPDATE users SET is_banned=1 WHERE user_id=%s",
                (target_id,),
                commit=True,
            )
            user_withdraw_state.pop(target_id, None)
            await message.reply_text(
                f"{E['CROSS']} Đã cấm vĩnh viễn user <code>{target_id}</code>.",
                parse_mode="HTML",
            )

        elif cmd == "/unban":
            if len(args) < 1:
                await message.reply_text(
                    f"{E['RIGHT']} <b>Cú pháp:</b> <code>/unban USER_ID</code>",
                    parse_mode="HTML",
                )
                return
            target_id = int(args[0])
            await db_query(
                "UPDATE users SET is_banned=0 WHERE user_id=%s",
                (target_id,),
                commit=True,
            )
            await message.reply_text(
                f"{E['CHECK2']} <b>Đã mở ban tài khoản cho ID:</b> <code>{target_id}</code>",
                parse_mode="HTML",
            )

        elif cmd == "/banwd":
            if len(args) < 1:
                await message.reply_text(
                    "Cú pháp: <code>/banwd USER_ID</code>", parse_mode="HTML"
                )
                return
            target_id = int(args[0])
            await db_query(
                "UPDATE users SET is_withdraw_banned=1 WHERE user_id=%s",
                (target_id,),
                commit=True,
            )
            user_withdraw_state.pop(target_id, None)
            await message.reply_text(
                f"{E['CROSS']} Đã cấm rút code ID <code>{target_id}</code>.",
                parse_mode="HTML",
            )

        elif cmd == "/unbanwd":
            if len(args) < 1:
                await message.reply_text(
                    f"{E['RIGHT']} <b>Cú pháp:</b> <code>/unbanwd USER_ID</code>",
                    parse_mode="HTML",
                )
                return
            target_id = int(args[0])
            await db_query(
                "UPDATE users SET is_withdraw_banned=0 WHERE user_id=%s",
                (target_id,),
                commit=True,
            )
            await message.reply_text(
                f"{E['CHECK2']} <b>Đã mở cấm rút code cho ID:</b> <code>{target_id}</code>",
                parse_mode="HTML",
            )

        elif cmd == "/unall":
            if not args:
                await message.reply_text(
                    f"{E['WARN']} <b>Cú pháp:</b> <code>/unall USER_ID</code>",
                    parse_mode="HTML",
                )
                return
            try:
                target_id = int(args[0])
            except ValueError:
                await message.reply_text(
                    f"{E['CROSS']} USER_ID không hợp lệ.", parse_mode="HTML"
                )
                return

            await db_query(
                "UPDATE users SET is_banned=0, is_withdraw_banned=0, skip_ip=1, captcha_verified=1 WHERE user_id=%s",
                (target_id,),
                commit=True,
            )
            pending_captcha_users.pop(target_id, None)
            pending_miniapp_captcha.pop(target_id, None)
            temp_bans.pop(target_id, None)

            await message.reply_text(
                f"{E['CHECK2']} <b>ĐÃ MỞ TẤT CẢ HẠN CHẾ CHO ID:</b> <code>{target_id}</code>\n"
                f"• Đã gỡ cấm tài khoản, gỡ cấm rút code, vượt Captcha và bỏ qua kiểm tra IP.",
                parse_mode="HTML",
            )

        elif cmd == "/uncap":
            if not args:
                await message.reply_text(
                    f"{E['WARN']} <b>Cú pháp:</b> <code>/uncap USER_ID</code>",
                    parse_mode="HTML",
                )
                return
            try:
                target_id = int(args[0])
            except ValueError:
                await message.reply_text(
                    f"{E['CROSS']} USER_ID không hợp lệ.", parse_mode="HTML"
                )
                return

            await db_query(
                "UPDATE users SET is_banned=0, captcha_verified=1 WHERE user_id=%s",
                (target_id,),
                commit=True,
            )
            pending_captcha_users.pop(target_id, None)
            pending_miniapp_captcha.pop(target_id, None)

            await message.reply_text(
                f"{E['CHECK2']} <b>ĐÃ MỞ KHÓA CAPTCHA/TÀI KHOẢN CHO ID:</b> <code>{target_id}</code>\n"
                f"• Người dùng có thể tiếp tục thao tác bình thường.",
                parse_mode="HTML",
            )

        elif cmd == "/skipip":
            if not args:
                await message.reply_text(
                    f"{E['WARN']} <b>Cú pháp:</b> <code>/skipip USER_ID</code>",
                    parse_mode="HTML",
                )
                return
            try:
                target_id = int(args[0])
            except ValueError:
                await message.reply_text(
                    f"{E['CROSS']} USER_ID không hợp lệ.", parse_mode="HTML"
                )
                return
            await db_query(
                "UPDATE users SET skip_ip=1 WHERE user_id=%s",
                (target_id,),
                commit=True,
            )
            await message.reply_text(
                f"{E['CHECK2']} Đã thiết lập bỏ qua bước xác minh IP cho ID: <code>{target_id}</code>.",
                parse_mode="HTML",
            )

        elif cmd == "/unip":
            if not args:
                await message.reply_text(
                    f"{E['WARN']} <b>Cú pháp:</b> <code>/unip USER_ID</code>",
                    parse_mode="HTML",
                )
                return
            try:
                target_id = int(args[0])
            except ValueError:
                await message.reply_text(
                    f"{E['CROSS']} USER_ID không hợp lệ.", parse_mode="HTML"
                )
                return
            await db_query(
                "UPDATE users SET is_banned=0, is_withdraw_banned=1 WHERE user_id=%s",
                (target_id,),
                commit=True,
            )
            await message.reply_text(
                f"{E['CHECK2']} Đã mở khóa trùng IP và bỏ qua bước kiểm tra IP cho ID: <code>{target_id}</code>.",
                parse_mode="HTML",
            )

        elif cmd == "/resetverify":
            await db_query(
                "UPDATE users SET phone_number = NULL, ip_address = NULL, skip_ip = 0, captcha_verified = 0",
                commit=True,
            )
            await reset_all_ip_logs()
            pending_miniapp_captcha.clear()
            await message.reply_text(
                f"{E['CHECK2']} <b>ĐÃ ĐẶT LẠI TRẠNG THÁI XÁC MINH!</b>\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"Toàn bộ thành viên trong hệ thống sẽ phải thực hiện lại các bước kiểm tra (SĐT, IP, Kênh, Captcha) khi tương tác với Bot tiếp theo.",
                parse_mode="HTML",
            )

        elif cmd == "/info":
            if len(args) < 1:
                await message.reply_text(
                    f"{E['RIGHT']} <b>Cú pháp:</b> <code>/info USER_ID</code>",
                    parse_mode="HTML",
                )
                return
            try:
                target_id = int(args[0])
            except (ValueError, TypeError):
                await message.reply_text(
                    f"{E['CROSS']} USER_ID không hợp lệ.", parse_mode="HTML"
                )
                return
            text = await build_user_info_text(target_id)
            if not text:
                await message.reply_text(
                    f"{E['CROSS']} Không tìm thấy user này.", parse_mode="HTML"
                )
                return
            await message.reply_text(text, parse_mode="HTML")

        elif cmd == "/checkip":
            if not args:
                await message.reply_text(
                    f"{E['WARN']} <b>Cú pháp:</b> <code>/checkip IP | SĐT | @username | USER_ID | all</code>",
                    parse_mode="HTML",
                )
                return
            keyword = " ".join(args).strip().lstrip("@").strip()
            if not keyword:
                await message.reply_text(
                    f"{E['CROSS']} Vui lòng nhập IP / SĐT / @username / USER_ID hợp lệ.",
                    parse_mode="HTML",
                )
                return

            if keyword.lower() in ("all", "tatca", "tất cả"):
                await admin_commands(update, context, override_cmd="/dupip")
                return

            ips_to_check = []
            searched_by = ""
            cand_ip = normalize_ip(keyword)
            try:
                ipaddress.ip_address(cand_ip)
                is_ip = True
            except ValueError:
                is_ip = False

            if is_ip:
                ips_to_check = [cand_ip]
                searched_by = "IP"
            else:
                user_row = None
                if keyword.isdigit() and len(keyword) >= 8:
                    user_row = await db_query(
                        "SELECT user_id FROM users WHERE user_id=%s",
                        (int(keyword),),
                        fetchone=True,
                    )
                    searched_by = "USER_ID"
                    if not user_row:
                        user_row = await db_query(
                            "SELECT user_id FROM users WHERE phone_number LIKE %s LIMIT 1",
                            (f"%{keyword}%",),
                            fetchone=True,
                        )
                        searched_by = "SĐT"
                else:
                    user_row = await db_query(
                        "SELECT user_id FROM users WHERE LOWER(username)=LOWER(%s) LIMIT 1",
                        (keyword,),
                        fetchone=True,
                    )
                    searched_by = "USERNAME"

                if not user_row:
                    await message.reply_text(
                        f"{E['CROSS']} Không tìm thấy tài khoản/IP tương ứng với: <code>{_html.escape(keyword)}</code>",
                        parse_mode="HTML",
                    )
                    return
                ips_to_check = await get_user_ips(user_row[0])
                if not ips_to_check:
                    await message.reply_text(
                        f"{E['WARN']} Tài khoản <code>{user_row[0]}</code> chưa xác minh IP. Không thể tìm trùng IP.",
                        parse_mode="HTML",
                    )
                    return

            blocks = []
            dup_ip_count = 0
            for one_ip in ips_to_check:
                rows = await db_query(
                    "SELECT u.user_id, u.username, u.phone_number, u.is_banned, "
                    "u.is_withdraw_banned, u.balance, u.joined_at, u.referrer_id, u.skip_ip "
                    "FROM ip_logs l JOIN users u ON u.user_id = l.user_id "
                    "WHERE l.ip_address=%s ORDER BY u.joined_at ASC",
                    (one_ip,),
                    fetchall=True,
                ) or []
                if len(rows) > 1:
                    dup_ip_count += 1
                head = (
                    f"{E['TARGET']} IP: <code>{_html.escape(one_ip)}</code>\n"
                    f"{E['CROWN']} Số tài khoản dùng IP này: <b>{len(rows)}</b> "
                    f"{'🔴 TRÙNG' if len(rows) > 1 else '🟢 không trùng'}\n"
                )
                body = ""
                for u_id, u_name, u_phone, u_ban, u_wd, u_bal, u_joined, u_ref, u_skip in rows:
                    uname_str = f"@{u_name}" if u_name else "N/A"
                    ban_str = "🔴 BỊ KHÓA" if u_ban else "🟢 BÌNH THƯỜNG"
                    wd_str = "🔴 CẤM RÚT" if u_wd else "🟢 OK"
                    skip_str = " | ⚪ MIỄN CHECK IP" if u_skip == 1 else ""
                    body += (
                        f"{E['RIGHT']} <b>{_html.escape(uname_str)}</b> | ID: <code>{u_id}</code>\n"
                        f"   {E['PHONE']} SĐT: <code>{u_phone or 'N/A'}</code>\n"
                        f"   {E['MONEY']} Số dư: <code>{u_bal:,}đ</code>\n"
                        f"   {E['CROSS']} {ban_str} | {E['WARN']} {wd_str}{skip_str}\n"
                        f"   {E['HOURGLASS']} Tham gia: <code>{u_joined or 'N/A'}</code>\n"
                        f"   {E['ROCKET']} Ref by: <code>{u_ref or 'Không'}</code>\n"
                        "   ────────────────────────────\n"
                    )
                blocks.append(head + "━━━━━━━━━━━━━━━━━━\n" + body)

            msg = (
                f"{E['GLOBE']} <b>KẾT QUẢ CHECK TRÙNG IP</b>\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"{E['INFO']} Tìm theo: <b>{searched_by}</b> — Từ khóa: <code>{_html.escape(keyword)}</code>\n"
                f"{E['WARN']} Số IP bị trùng: <b>{dup_ip_count}</b> / {len(ips_to_check)}\n"
                f"━━━━━━━━━━━━━━━━━━\n\n"
                + "\n".join(blocks)
            )
            await send_split_message(context.bot, chat_id, msg, parse_mode="HTML")

        elif cmd == "/detail":
            if not args:
                await message.reply_text(
                    f"{E['WARN']} <b>Cú pháp:</b> <code>/detail USER_ID</code>",
                    parse_mode="HTML",
                )
                return
            try:
                target_id = int(args[0])
            except (ValueError, TypeError):
                await message.reply_text(
                    f"{E['CROSS']} USER_ID không hợp lệ.", parse_mode="HTML"
                )
                return
            u = await db_query(
                "SELECT user_id, username, balance, referrer_id, is_banned, is_withdraw_banned, joined_at, phone_number, " + IP_SUB + " FROM users WHERE user_id=%s",
                (target_id,),
                fetchone=True,
            )
            if not u:
                await message.reply_text(
                    f"{E['CROSS']} Không tìm thấy ID <code>{target_id}</code> trong cơ sở dữ liệu.",
                    parse_mode="HTML",
                )
                return
            try:
                bot_info = await context.bot.get_me()
                bot_username = bot_info.username
            except Exception:
                bot_username = "Bot"
            ref_id = u[3]
            ref_info_text = f"{E['DOWN']} <b>Không có (Không bấm link của ai)</b>"
            if ref_id:
                ref_user = await db_query(
                    "SELECT user_id, username, phone_number, " + IP_SUB + " FROM users WHERE user_id=%s",
                    (ref_id,),
                    fetchone=True,
                )
                if ref_user:
                    ref_uname = (
                        f"@{ref_user[1]}"
                        if ref_user[1]
                        else "Chưa đặt username"
                    )
                    ref_phone = (
                        ref_user[2] if ref_user[2] else "Chưa xác minh SĐT"
                    )
                    ref_ip = (
                        ref_user[3]
                        if len(ref_user) > 3 and ref_user[3]
                        else "Chưa xác minh IP"
                    )
                    ref_bot_link = f"https://t.me/{bot_username}?start={ref_id}"
                    ref_info_text = (
                        f"{E['CHECK2']} <b>NGƯỜI GIỚI THIỆU:</b>\n"
                        f"{E['TARGET']} <b>ID:</b> <code>{ref_user[0]}</code>\n"
                        f"{E['PHONE']} <b>SĐT:</b> <code>{ref_phone}</code>\n"
                        f"{E['GLOBE']} <b>IP:</b> <code>{ref_ip}</code>\n"
                        f"{E['CROWN']} <b>User:</b> {ref_uname}\n"
                        f"{E['RIGHT']} <b>Link Bot Ref:</b> <code>{ref_bot_link}</code>"
                    )
                else:
                    ref_info_text = f"{E['WARN']} <b>ID Giới thiệu:</b> <code>{ref_id}</code> (Dữ liệu đã bị xoá)"
            u_uname = f"@{u[1]}" if u[1] else "Chưa đặt username"
            u_phone = u[7] if u[7] else "Chưa xác minh SĐT"
            u_ip = u[8] if len(u) > 8 and u[8] else "Chưa xác minh IP"
            u_bot_link = f"https://t.me/{bot_username}?start={u[0]}"
            invited_count = await get_valid_referrals_count(target_id)
            msg = (
                f"{E['BLUSH']} <b>KIỂM TRA THÔNG TIN ID:</b> <code>{target_id}</code>\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"{E['TOP']} <b>THÔNG TIN ĐỐI TƯỢNG:</b>\n"
                f"{E['TARGET']} <b>ID:</b> <code>{u[0]}</code>\n"
                f"{E['PHONE']} <b>SĐT:</b> <code>{u_phone}</code>\n"
                f"{E['GLOBE']} <b>IP:</b> <code>{u_ip}</code>\n"
                f"{E['CROWN']} <b>User:</b> {u_uname}\n"
                f"{E['MONEY']} <b>Số dư:</b> <code>{u[2]:,}đ</code>\n"
                f"{E['ROCKET']} <b>Đã mời thành công:</b> <code>{invited_count}</code> người\n"
                f"{E['DOWN']} <b>Link Bot Ref:</b> <code>{u_bot_link}</code>\n"
                f"{E['CROSS']} <b>Khóa TK:</b> <b>{'CÓ' if u[4] else 'KHÔNG'}</b>\n"
                f"{E['CROSS']} <b>Cấm rút:</b> <b>{'CÓ' if u[5] else 'KHÔNG'}</b>\n"
                f"{E['HOURGLASS']} <b>Tham gia:</b> <code>{u[6]}</code>\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"{ref_info_text}"
            )
            await message.reply_text(
                msg, parse_mode="HTML", disable_web_page_preview=True
            )

        elif cmd == "/find":
            if not args:
                await message.reply_text(
                    f"{E['WARN']} <b>Cú pháp:</b> <code>/find ID | @username | số điện thoại | IP</code>",
                    parse_mode="HTML",
                )
                return
            kw = args[0].replace("@", "").strip()
            like_kw = f"%{kw}%"
            if kw.isdigit() and len(kw) >= 8:
                rows = await db_query(
                    "SELECT user_id, username, balance, is_banned, is_withdraw_banned, phone_number, " + IP_SUB + " FROM users "
                    "WHERE user_id=%s OR phone_number LIKE %s LIMIT 15",
                    (int(kw), like_kw),
                    fetchall=True,
                )
            else:
                rows = await db_query(
                    "SELECT user_id, username, balance, is_banned, is_withdraw_banned, phone_number, " + IP_SUB + " FROM users "
                    "WHERE username ILIKE %s OR EXISTS (SELECT 1 FROM ip_logs l WHERE l.user_id=users.user_id AND l.ip_address LIKE %s) OR phone_number LIKE %s LIMIT 15",
                    (like_kw, like_kw, like_kw),
                    fetchall=True,
                )
            if not rows:
                await message.reply_text(
                    f"{E['BANDAGE']} Không tìm thấy kết quả cho: <code>{kw}</code>",
                    parse_mode="HTML",
                )
                return
            msg = f"{E['TOP']} <b>KẾT QUẢ TÌM KIẾM:</b> <code>{kw}</code>\n━━━━━━━━━━━━━━━━━━\n\n"
            for u_id, u_name, bal, b1, b2, ph, ip in rows:
                msg += (
                    f"{E['RIGHT']} <b>{('@' + u_name) if u_name else 'Chưa có @username'}</b> | ID: <code>{u_id}</code>\n"
                    f"   {E['MONEY']} <code>{bal:,}đ</code> | Khóa: <b>{'CÓ' if b1 else 'KHÔNG'}</b> | Cấm rút: <b>{'CÓ' if b2 else 'KHÔNG'}</b>\n"
                    f"   {E['PHONE']} <code>{ph or 'N/A'}</code> | {E['GLOBE']} <code>{ip or 'N/A'}</code>\n"
                    "----------------------------------\n"
                )
            await send_split_message(
                context.bot, chat_id, msg, parse_mode="HTML"
            )

        elif cmd == "/lookup":
            if not args:
                await message.reply_text(
                    f"{E['WARN']} <b>Cú pháp:</b> <code>/lookup IP | SĐT | @username | USER_ID</code>",
                    parse_mode="HTML",
                )
                return
            keyword = " ".join(args).strip()
            search_key = keyword.replace("@", "").strip()

            users_found = []
            if search_key.isdigit() and len(search_key) >= 8:
                users_found = await db_query(
                    "SELECT user_id, username, balance, referrer_id, is_banned, "
                    "is_withdraw_banned, joined_at, phone_number, " + IP_SUB + " "
                    "FROM users WHERE user_id=%s OR phone_number LIKE %s LIMIT 5",
                    (int(search_key), f"%{search_key}%"),
                    fetchall=True,
                ) or []
            if not users_found:
                users_found = await db_query(
                    "SELECT user_id, username, balance, referrer_id, is_banned, "
                    "is_withdraw_banned, joined_at, phone_number, " + IP_SUB + " "
                    "FROM users WHERE username ILIKE %s OR phone_number=%s OR EXISTS (SELECT 1 FROM ip_logs l WHERE l.user_id=users.user_id AND l.ip_address=%s) LIMIT 5",
                    (f"%{search_key}%", search_key, search_key),
                    fetchall=True,
                ) or []

            if not users_found:
                await message.reply_text(
                    f"{E['CROSS']} Không tìm thấy user nào khớp với: <code>{keyword}</code>",
                    parse_mode="HTML",
                )
                return

            for u in users_found:
                u_id, u_uname, bal, ref_id, ban1, ban2, joined, phone, ip = u
                invited_count = await get_valid_referrals_count(u_id)
                username_str = f"@{u_uname}" if u_uname else "Chưa có"
                ref_str = str(ref_id) if ref_id else "Không có"

                info = (
                    f"{E['CROWN']} <b>FULL THÔNG TIN USER</b>\n"
                    f"━━━━━━━━━━━━━━━━━━\n"
                    f"{E['RIGHT']} ID: <code>{u_id}</code>\n"
                    f"{E['PHONE']} SĐT: <code>{phone or 'Chưa xác minh'}</code>\n"
                    f"{E['GLOBE']} IP: <code>{ip or 'Chưa xác minh'}</code>\n"
                    f"{E['CROWN2']} Username: {username_str}\n"
                    f"{E['MONEY']} Số dư: <code>{bal:,}đ</code>\n"
                    f"{E['ROCKET']} Đã mời: <code>{invited_count}</code> người\n"
                    f"{E['RIGHT']} Người giới thiệu: <code>{ref_str}</code>\n"
                    f"{E['CROSS']} Khóa TK: <b>{'CÓ' if ban1 else 'KHÔNG'}</b>\n"
                    f"{E['WARN']} Cấm rút: <b>{'CÓ' if ban2 else 'KHÔNG'}</b>\n"
                    f"{E['HOURGLASS']} Tham gia: <code>{joined}</code>\n"
                )

                await message.reply_text(
                    info, parse_mode="HTML", disable_web_page_preview=True
                )
                await asyncio.sleep(0.3)

        elif cmd == "/txlog":
            if not args:
                await message.reply_text(
                    f"{E['WARN']} <b>Cú pháp:</b> <code>/txlog ID_USER</code>",
                    parse_mode="HTML",
                )
                return
            try:
                target_id = int(args[0])
            except ValueError:
                await message.reply_text(
                    f"{E['CROSS']} ID không hợp lệ!", parse_mode="HTML"
                )
                return
            txs = await db_query(
                "SELECT type, amount, status, created_at, details FROM transactions WHERE user_id=%s ORDER BY id DESC LIMIT 20",
                (target_id,),
                fetchall=True,
            )
            if not txs:
                await message.reply_text(
                    f"{E['BANDAGE']} Người dùng <code>{target_id}</code> chưa từng có giao dịch nào.",
                    parse_mode="HTML",
                )
                return
            msg = f"{E['INBOX']} <b>LỊCH SỬ GIAO DỊCH CỦA ID:</b> <code>{target_id}</code>\n━━━━━━━━━━━━━━━━━━\n\n"
            for tx_type, amount, status, created_at, details in txs:
                icon = E["CHECK"] if status == "Thành công" else E["CROSS"]
                msg += (
                    f"{icon} <b>Loại:</b> {tx_type}\n"
                    f"{E['MONEY']} <b>Số tiền:</b> <code>{amount:,}đ</code>\n"
                    f"{E['SHIELD']} <b>Chi tiết:</b> <code>{_html.escape(str(details or 'Không có'))}</code>\n"
                    f"{E['GLOBE']} <b>Thời gian:</b> <code>{created_at}</code>\n"
                    "----------------------------------\n"
                )
            await message.reply_text(msg, parse_mode="HTML")

        elif cmd == "/txfull":
            if not args:
                await message.reply_text(
                    f"{E['WARN']} <b>Cú pháp:</b> <code>/txfull ID_USER</code>",
                    parse_mode="HTML",
                )
                return
            try:
                target_id = int(args[0])
            except ValueError:
                await message.reply_text(
                    f"{E['CROSS']} ID không hợp lệ!", parse_mode="HTML"
                )
                return
            txs = await db_query(
                "SELECT id, type, amount, status, created_at, details FROM transactions WHERE user_id=%s ORDER BY id DESC",
                (target_id,),
                fetchall=True,
            )
            if not txs:
                await message.reply_text(
                    f"{E['BANDAGE']} Người dùng <code>{target_id}</code> không có lịch sử giao dịch nào.",
                    parse_mode="HTML",
                )
                return
            header = f"{E['INBOX']} <b>FULL LỊCH SỬ GIAO DỊCH ID:</b> <code>{target_id}</code> (Tổng: {len(txs)} giao dịch)\n━━━━━━━━━━━━━━━━━━\n\n"
            chunks = [header]
            current_chunk_idx = 0
            for tx_id, tx_type, amount, status, created_at, details in txs:
                icon = E["CHECK"] if status == "Thành công" else E["CROSS"]
                line = (
                    f"{icon} <b>Mã GD:</b> #{tx_id} | <b>Loại:</b> {tx_type}\n"
                    f"{E['MONEY']} <b>Số tiền:</b> <code>{amount:,}đ</code> | <b>Trạng thái:</b> {status}\n"
                    f"{E['SHIELD']} <b>Chi tiết:</b> <code>{_html.escape(str(details or 'Không có'))}</code>\n"
                    f"{E['GLOBE']} <b>Thời gian:</b> <code>{created_at}</code>\n"
                    "----------------------------------\n"
                )
                if len(chunks[current_chunk_idx]) + len(line) > 3900:
                    chunks.append(line)
                    current_chunk_idx += 1
                else:
                    chunks[current_chunk_idx] += line
            for chunk_content in chunks:
                await message.reply_text(chunk_content, parse_mode="HTML")
                await asyncio.sleep(0.3)

        elif cmd in ("/checkfriends", "/friends"):
            if not args:
                await message.reply_text(
                    f"{E['WARN']} <b>Cú pháp:</b> <code>/friends ID_USER</code> hoặc <code>/checkfriends ID_USER</code>",
                    parse_mode="HTML",
                )
                return
            try:
                target_id = int(args[0])
            except ValueError:
                await message.reply_text(
                    f"{E['CROSS']} ID không hợp lệ!", parse_mode="HTML"
                )
                return
            invited = await db_query(
                "SELECT user_id, username, joined_at, phone_number, " + IP_SUB + " FROM users WHERE referrer_id=%s ORDER BY user_id DESC",
                (target_id,),
                fetchall=True,
            )
            if not invited:
                await message.reply_text(
                    f"{E['BANDAGE']} Người dùng <code>{target_id}</code> chưa mời được bạn bè nào.",
                    parse_mode="HTML",
                )
                return
            total_invited = len(invited)
            header = f"{E['TOP']} <b>DANH SÁCH BẠN BÈ MỜI BỞI ID:</b> <code>{target_id}</code>\n{E['STAR']} <b>Tổng số bạn bè mời:</b> <code>{total_invited:,}</code> người\n━━━━━━━━━━━━━━━━━━\n\n"
            chunks = [header]
            current_chunk_idx = 0
            all_buttons = []
            row = []
            for u_id, username, joined_at, phone, ip_addr in invited:
                uname_str = (
                    f"@{username}" if username else "Không có @username"
                )
                phone_str = phone if phone else "Chưa xác minh SĐT"
                ip_str = ip_addr if ip_addr else "Chưa xác minh IP"
                joined_str = joined_at if joined_at else "Không rõ"
                line = (
                    f"{E['CROWN']} <b>Full @name:</b> {uname_str}\n"
                    f"{E['PLUS']} <b>ID:</b> <code>{u_id}</code>\n"
                    f"{E['PHONE']} <b>SĐT:</b> <code>{phone_str}</code>\n"
                    f"{E['GLOBE']} <b>IP:</b> <code>{ip_str}</code>\n"
                    f"{E['GLOBE']} <b>Ngày tham gia:</b> <code>{joined_str}</code>\n"
                    "----------------------------------\n"
                )
                if len(chunks[current_chunk_idx]) + len(line) > 3800:
                    chunks.append(line)
                    current_chunk_idx += 1
                else:
                    chunks[current_chunk_idx] += line
                row.append(
                    abtn(f"{u_id}", "PIN2", url=f"tg://user?id={u_id}")
                )
                if len(row) == 2:
                    all_buttons.append(row)
                    row = []
            if row:
                all_buttons.append(row)
            for idx, chunk_content in enumerate(chunks):
                markup = (
                    InlineKeyboardMarkup(all_buttons)
                    if (idx == len(chunks) - 1 and all_buttons)
                    else None
                )
                await message.reply_text(
                    chunk_content,
                    reply_markup=markup,
                    parse_mode="HTML",
                    disable_web_page_preview=True,
                )
                await asyncio.sleep(0.3)

        elif cmd == "/users":
            res = await db_query("SELECT COUNT(*) FROM users", fetchone=True)
            total_users = res[0]
            users = await db_query(
                "SELECT user_id, username FROM users ORDER BY joined_at DESC LIMIT 50",
                fetchall=True,
            )
            msg = (
                f"{E['TOP']} <b>THỐNG KÊ TỔNG NGƯỜI DÙNG</b>\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"{E['CROWN2']} Tổng số người dùng trong hệ thống: <b>{total_users:,}</b>\n\n"
                f"{E['RIGHT']} <b>Bấm vào nút ID bên dưới để kiểm tra full thông tin:</b>"
            )
            buttons = []
            row = []
            for u_id, u_name in users:
                btn_text = f"{u_id}"
                if u_name:
                    btn_text += f" (@{u_name})"
                row.append(
                    abtn(btn_text, "PIN2", callback_data=f"userinfo_{u_id}")
                )
                if len(row) == 2:
                    buttons.append(row)
                    row = []
            if row:
                buttons.append(row)
            await message.reply_text(
                msg,
                reply_markup=InlineKeyboardMarkup(buttons)
                if buttons
                else None,
                parse_mode="HTML",
            )

        elif cmd == "/stats":
            today = datetime.now(TIMEZONE).strftime("%Y-%m-%d") + "%"
            total = (
                await db_query("SELECT COUNT(*) FROM users", fetchone=True)
            )[0]
            banned = (
                await db_query(
                    "SELECT COUNT(*) FROM users WHERE is_banned=1",
                    fetchone=True,
                )
            )[0]
            wd_banned = (
                await db_query(
                    "SELECT COUNT(*) FROM users WHERE is_withdraw_banned=1 AND is_banned=0",
                    fetchone=True,
                )
            )[0]
            phone_ok = (
                await db_query(
                    "SELECT COUNT(*) FROM users WHERE phone_number IS NOT NULL AND phone_number<>''",
                    fetchone=True,
                )
            )[0]
            ip_ok = (
                await db_query(
                    "SELECT COUNT(DISTINCT user_id) FROM ip_logs",
                    fetchone=True,
                )
            )[0]
            cap_ok = (
                await db_query(
                    "SELECT COUNT(*) FROM users WHERE captcha_verified=1",
                    fetchone=True,
                )
            )[0]
            sum_bal = (
                await db_query(
                    "SELECT COALESCE(SUM(balance),0) FROM users WHERE is_banned=0",
                    fetchone=True,
                )
            )[0]
            new_today = (
                await db_query(
                    "SELECT COUNT(*) FROM users WHERE joined_at LIKE %s",
                    (today,),
                    fetchone=True,
                )
            )[0]
            ref_today = (
                await db_query(
                    "SELECT COUNT(*) FROM transactions WHERE type='Thưởng Mời Bạn' AND status='Thành công' AND created_at LIKE %s",
                    (today,),
                    fetchone=True,
                )
            )[0]
            buy_today = await db_query(
                "SELECT COUNT(*), COALESCE(SUM(amount),0) FROM transactions WHERE type LIKE 'Mua Code%%' AND status='Thành công' AND created_at LIKE %s",
                (today,),
                fetchone=True,
            )
            buy_all = (
                await db_query(
                    "SELECT COUNT(*) FROM transactions WHERE type LIKE 'Mua Code%%' AND status='Thành công'",
                    fetchone=True,
                )
            )[0]
            stock = (
                await db_query(
                    "SELECT COUNT(*) FROM code_stock WHERE is_used=0",
                    fetchone=True,
                )
            )[0]
            maint = await is_maintenance()
            await message.reply_text(
                f"{E['TOP']} <b>BẢNG THỐNG KÊ HỆ THỐNG</b>\n━━━━━━━━━━━━━━━━━━\n"
                f"{E['CROWN2']} Tổng thành viên: <b>{total:,}</b>\n"
                f"{E['GRIN']} Thành viên mới hôm nay: <b>{new_today:,}</b>\n"
                f"{E['CROSS']} Đang bị khóa: <b>{banned:,}</b>\n"
                f"{E['WARN']} Bị cấm rút code (chưa khóa): <b>{wd_banned:,}</b>\n"
                f"{E['PHONE']} Đã xác minh SĐT: <b>{phone_ok:,}</b>\n"
                f"{E['GLOBE']} Đã xác minh IP: <b>{ip_ok:,}</b>\n"
                f"{E['SHIELD']} Đã qua Captcha: <b>{cap_ok:,}</b>\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"{E['MONEY']} Tổng số dư (user không bị khóa): <b>{sum_bal:,}đ</b>\n"
                f"{E['ROCKET']} Lượt mời thành công hôm nay: <b>{ref_today:,}</b>\n"
                f"{E['CARD']} Code đã bán hôm nay: <b>{buy_today[0]:,}</b> ({buy_today[1]:,}đ)\n"
                f"{E['CARD']} Tổng code đã bán: <b>{buy_all:,}</b>\n"
                f"{E['FIRE']} Kho code còn: <b>{stock:,}</b>\n"
                f"{E['MONEY']} Giá code hiện tại: <b>{cur_code_price():,}đ</b>\n"
                f"{E['GEAR']} Bảo trì: <b>{'ĐANG BẬT 🔴' if maint else 'Tắt 🟢'}</b>",
                parse_mode="HTML",
            )

        elif cmd == "/banlist":
            total_b = (
                await db_query(
                    "SELECT COUNT(*) FROM users WHERE is_banned=1",
                    fetchone=True,
                )
            )[0]
            rows = await db_query(
                "SELECT user_id, username, " + IP_SUB + " FROM users WHERE is_banned=1 ORDER BY user_id DESC LIMIT 40",
                fetchall=True,
            )
            if not rows:
                await message.reply_text(
                    f"{E['CHECK2']} Hiện không có tài khoản nào bị khóa.",
                    parse_mode="HTML",
                )
                return
            msg = f"{E['CROSS']} <b>DANH SÁCH TÀI KHOẢN BỊ KHÓA</b> (tổng <b>{total_b:,}</b>, hiện 40 mới nhất)\n━━━━━━━━━━━━━━━━━━\n"
            for u_id, u_name, ip in rows:
                msg += f"• {('@' + u_name) if u_name else 'N/A'} | <code>{u_id}</code> | IP: <code>{ip or 'N/A'}</code>\n"
            msg += f"\n{E['INFO']} Mở khóa: <code>/unban ID</code> hoặc <code>/unall ID</code>"
            await send_split_message(
                context.bot, chat_id, msg, parse_mode="HTML"
            )

        elif cmd == "/wdbanlist":
            total_c = (
                await db_query(
                    "SELECT COUNT(*) FROM users WHERE is_withdraw_banned=1 AND is_banned=0",
                    fetchone=True,
                )
            )[0]
            rows = await db_query(
                "SELECT user_id, username, balance FROM users WHERE is_withdraw_banned=1 AND is_banned=0 ORDER BY user_id DESC LIMIT 40",
                fetchall=True,
            )
            if not rows:
                await message.reply_text(
                    f"{E['CHECK2']} Không có tài khoản nào bị cấm rút code.",
                    parse_mode="HTML",
                )
                return
            msg = f"{E['WARN']} <b>DANH SÁCH BỊ CẤM RÚT CODE</b> (tổng <b>{total_c:,}</b>)\n━━━━━━━━━━━━━━━━━━\n"
            for u_id, u_name, bal in rows:
                msg += f"• {('@' + u_name) if u_name else 'N/A'} | <code>{u_id}</code> | <code>{bal:,}đ</code>\n"
            msg += f"\n{E['INFO']} Gỡ cấm: <code>/unbanwd ID</code>"
            await send_split_message(
                context.bot, chat_id, msg, parse_mode="HTML"
            )

        elif cmd == "/topbal":
            rows = await db_query(
                "SELECT user_id, username, balance FROM users WHERE is_banned=0 AND balance>0 ORDER BY balance DESC LIMIT 15",
                fetchall=True,
            )
            if not rows:
                await message.reply_text(
                    f"{E['BANDAGE']} Chưa có user nào có số dư.",
                    parse_mode="HTML",
                )
                return
            medals = {
                1: E["GOLD_MEDAL"],
                2: E["SILVER_MEDAL"],
                3: E["BRONZE_MEDAL"],
            }
            msg = f"{E['MONEY']} <b>TOP 15 SỐ DƯ CAO NHẤT</b>\n━━━━━━━━━━━━━━━━━━\n"
            for i, (u_id, u_name, bal) in enumerate(rows, start=1):
                msg += f"{medals.get(i, E['RIGHT'])} <b>{i}.</b> {('@' + u_name) if u_name else 'N/A'} | <code>{u_id}</code> | <code>{bal:,}đ</code>\n"
            await message.reply_text(msg, parse_mode="HTML")

        elif cmd in ("/dupip", "/dupphone"):
            label = "IP" if cmd == "/dupip" else "SĐT"
            if cmd == "/dupip":
                rows = await db_query(
                    "SELECT ip_address, COUNT(*), array_agg(user_id ORDER BY user_id) FROM ip_logs "
                    "GROUP BY ip_address HAVING COUNT(*)>1 ORDER BY COUNT(*) DESC LIMIT 20",
                    fetchall=True,
                )
            else:
                rows = await db_query(
                    "SELECT phone_number, COUNT(*), array_agg(user_id) FROM users "
                    "WHERE phone_number IS NOT NULL AND phone_number<>'' "
                    "GROUP BY phone_number HAVING COUNT(*)>1 ORDER BY COUNT(*) DESC LIMIT 20",
                    fetchall=True,
                )
            if not rows:
                await message.reply_text(
                    f"{E['CHECK2']} Không có {label} nào bị dùng chung bởi nhiều tài khoản.",
                    parse_mode="HTML",
                )
                return
            msg = f"{E['GLOBE']} <b>{label} DÙNG CHUNG NHIỀU TÀI KHOẢN</b>\n━━━━━━━━━━━━━━━━━━\n\n"
            for val, cnt, ids in rows:
                ids_txt = ", ".join(f"<code>{i}</code>" for i in ids[:10])
                msg += f"{E['WARN']} <code>{val}</code> — <b>{cnt}</b> tài khoản\n   ID: {ids_txt}\n\n"
            await send_split_message(
                context.bot, chat_id, msg, parse_mode="HTML"
            )

        elif cmd == "/biofriends":
            if not args:
                await message.reply_text(
                    f"{E['WARN']} <b>Cú pháp:</b> <code>/biofriends USER_ID</code>",
                    parse_mode="HTML",
                )
                return
            try:
                target_id = int(args[0])
            except ValueError:
                await message.reply_text(
                    f"{E['CROSS']} USER_ID không hợp lệ.", parse_mode="HTML"
                )
                return
            owner = await db_query(
                "SELECT user_id, username, phone_number, " + IP_SUB + " FROM users WHERE user_id=%s",
                (target_id,),
                fetchone=True,
            )
            if not owner:
                await message.reply_text(
                    f"{E['CROSS']} Không tìm thấy ID <code>{target_id}</code> trong cơ sở dữ liệu.",
                    parse_mode="HTML",
                )
                return
            invited = await db_query(
                "SELECT user_id, username, phone_number, " + IP_SUB + ", is_banned FROM users WHERE referrer_id=%s ORDER BY joined_at DESC",
                (target_id,),
                fetchall=True,
            )
            if not invited:
                await message.reply_text(
                    f"{E['BANDAGE']} ID <code>{target_id}</code> chưa mời được bạn bè nào.",
                    parse_mode="HTML",
                )
                return
            await message.reply_text(
                f"{E['HOURGLASS']} Đang kiểm tra tiểu sử <b>{len(invited):,}</b> bạn bè được mời bởi <code>{target_id}</code>...",
                parse_mode="HTML",
            )
            matched, unreadable = [], 0
            for u_id, u_uname, u_phone, u_ip, u_banned in invited:
                res = await check_bio_flag(context.bot, u_id)
                if res is None:
                    unreadable += 1
                elif res:
                    matched.append((u_id, u_uname, u_phone, u_ip, u_banned))
                await asyncio.sleep(0.05)

            owner_name = (
                f"@{owner[1]}" if owner[1] else "Chưa đặt username"
            )
            lines = [
                f"{E['TOP']} <b>KẾT QUẢ /biofriends — ID:</b> <code>{target_id}</code>\n━━━━━━━━━━━━━━━━━━",
                f"{E['CROWN']} Người mời: {owner_name} | SĐT: <code>{owner[2] or 'N/A'}</code> | IP: <code>{owner[3] or 'N/A'}</code>",
                f"{E['RIGHT']} Tổng bạn bè đã mời: <b>{len(invited):,}</b>",
                f"{E['CROSS']} Có tiểu sử @Lienminhvietnam: <b>{len(matched):,}</b>",
                f"{E['WARN']} Không đọc được tiểu sử: <b>{unreadable:,}</b> (user đã chặn bot / lỗi)",
                "━━━━━━━━━━━━━━━━━━",
            ]
            if matched:
                lines.append(
                    "👥 <b>Danh sách bạn bè có tiểu sử @Lienminhvietnam:</b>\n"
                )
                for u_id, u_uname, u_phone, u_ip, u_banned in matched:
                    nm = f"@{u_uname}" if u_uname else f"User {u_id}"
                    lines.append(
                        f"• {nm} | ID: <code>{u_id}</code>\n"
                        f"  SĐT: <code>{u_phone or 'N/A'}</code> | IP: <code>{u_ip or 'N/A'}</code> | Khóa: <b>{'CÓ' if u_banned else 'KHÔNG'}</b>"
                    )
            else:
                lines.append(
                    f"{E['CHECK2']} Không có bạn bè nào để tiểu sử @Lienminhvietnam."
                )
            await send_split_message(
                context.bot, chat_id, "\n".join(lines), parse_mode="HTML"
            )

        elif cmd == "/scanbio":
            await message.reply_text(
                f"{E['HOURGLASS']} Đang tiến hành kiểm tra tiểu sử thành viên hệ thống...",
                parse_mode="HTML",
            )
            all_users = await db_query(
                "SELECT user_id, username, phone_number, " + IP_SUB + ", referrer_id FROM users WHERE is_banned=0",
                fetchall=True,
            )

            banned_pairs = []
            referrer_map = defaultdict(list)

            for u_id, uname, phone, ip, ref_id in all_users:
                try:
                    chat_full = await context.bot.get_chat(u_id)
                    bio = chat_full.bio or ""
                    if BIO_FLAG in bio.lower():
                        if ref_id:
                            banned_pairs.append((ref_id, u_id))
                            referrer_map[ref_id].append(u_id)
                except Exception as e:
                    logger.warning(
                        f"Không thể check bio user {u_id}: {e}"
                    )
                await asyncio.sleep(0.05)

            if not banned_pairs:
                await message.reply_text(
                    f"{E['CHECK']} Không phát hiện tài khoản nào có tiểu sử `@Lienminhvietnam` và có người giới thiệu.",
                    parse_mode="HTML",
                )
                return

            report_lines = [
                "🚨 <b>BÁO CÁO KHÓA TÀI KHOẢN BUFF / VI PHẠM</b>\n━━━━━━━━━━━━━━━━━━\n"
            ]

            for ref_id, ref_by_id in banned_pairs:
                await db_query(
                    "UPDATE users SET is_banned=1, is_withdraw_banned=1 WHERE user_id=%s",
                    (ref_by_id,),
                    commit=True,
                )
                await db_query(
                    "UPDATE users SET is_banned=1, is_withdraw_banned=1 WHERE user_id=%s",
                    (ref_id,),
                    commit=True,
                )

            for ref_id, referred_list in referrer_map.items():
                ref_info = await db_query(
                    "SELECT user_id, username, phone_number, " + IP_SUB + " FROM users WHERE user_id=%s",
                    (ref_id,),
                    fetchone=True,
                )
                ref_uname = (
                    f"@{ref_info[1]}"
                    if ref_info and ref_info[1]
                    else f"User {ref_id}"
                )
                ref_phone = (
                    ref_info[2] if ref_info and ref_info[2] else "Chưa có SĐT"
                )
                ref_ip = (
                    ref_info[3]
                    if ref_info and len(ref_info) > 3 and ref_info[3]
                    else "Chưa có IP"
                )

                report_lines.append(
                    f"{E['CROWN']} <b>Người Giới Thiệu:</b>\n• @name: {ref_uname} | ID: <code>{ref_id}</code>\n• SĐT: <code>{ref_phone}</code> | IP: <code>{ref_ip}</code>\n"
                )
                report_lines.append(
                    "👥 <b>Người Được Giới Thiệu (Có tiểu sử @Lienminhvietnam):</b>"
                )

                for r_id in referred_list:
                    r_info = await db_query(
                        "SELECT user_id, username, phone_number, " + IP_SUB + " FROM users WHERE user_id=%s",
                        (r_id,),
                        fetchone=True,
                    )
                    r_uname = (
                        f"@{r_info[1]}"
                        if r_info and r_info[1]
                        else f"User {r_id}"
                    )
                    r_phone = (
                        r_info[2] if r_info and r_info[2] else "Chưa có SĐT"
                    )
                    r_ip = (
                        r_info[3]
                        if r_info and len(r_info) > 3 and r_info[3]
                        else "Chưa có IP"
                    )
                    report_lines.append(
                        f"• @name: {r_uname} | ID: <code>{r_id}</code> | SĐT: <code>{r_phone}</code> | IP: <code>{r_ip}</code>"
                    )
                report_lines.append("----------------------------------\n")

            full_report = "\n".join(report_lines)
            await send_split_message(
                context.bot, chat_id, full_report, parse_mode="HTML"
            )

        elif cmd == "/checkref":
            if not args:
                await message.reply_text(
                    f"{E['WARN']} <b>Cú pháp:</b> <code>/checkref USER_ID_HOẶC_USERNAME</code>",
                    parse_mode="HTML",
                )
                return

            target_query = args[0].replace("@", "")
            if target_query.isdigit():
                ref_user_row = await db_query(
                    "SELECT user_id, username, phone_number, " + IP_SUB + " FROM users WHERE user_id=%s",
                    (int(target_query),),
                    fetchone=True,
                )
            else:
                ref_user_row = await db_query(
                    "SELECT user_id, username, phone_number, " + IP_SUB + " FROM users WHERE username ILIKE %s",
                    (target_query,),
                    fetchone=True,
                )

            if not ref_user_row:
                await message.reply_text(
                    f"{E['CROSS']} Không tìm thấy người giới thiệu trong cơ sở dữ liệu.",
                    parse_mode="HTML",
                )
                return

            ref_id, ref_uname_db, ref_phone, ref_ip = ref_user_row
            ref_name_display = (
                f"@{ref_uname_db}" if ref_uname_db else f"User {ref_id}"
            )

            invited_users = await db_query(
                "SELECT user_id, username, phone_number, " + IP_SUB + " FROM users WHERE referrer_id=%s",
                (ref_id,),
                fetchall=True,
            )
            if not invited_users:
                await message.reply_text(
                    f"{E['BANDAGE']} Người giới thiệu này chưa mời được thành viên nào.",
                    parse_mode="HTML",
                )
                return

            matched_referred = []
            for u_id, u_uname, u_phone, u_ip in invited_users:
                try:
                    chat_full = await context.bot.get_chat(u_id)
                    bio = chat_full.bio or ""
                    if BIO_FLAG in bio.lower():
                        matched_referred.append((u_id, u_uname, u_phone, u_ip))
                except Exception as e:
                    logger.warning(f"Lỗi check bio user {u_id}: {e}")
                await asyncio.sleep(0.05)

            if not matched_referred:
                await message.reply_text(
                    f"{E['CHECK']} Người giới thiệu này không có người được giới thiệu nào để tiểu sử `@Lienminhvietnam`.",
                    parse_mode="HTML",
                )
                return

            report_lines = [
                "📊 <b>THỐNG KÊ CHECK THÀNH VIÊN GIỚI THIỆU</b>\n━━━━━━━━━━━━━━━━━━\n",
                f"{E['CROWN']} <b>Người Giới Thiệu</b>\n• @name: {ref_name_display}\n• Full thông tin: ID `<code>{ref_id}</code>` | SĐT: `<code>{ref_phone or 'N/A'}</code>` | IP: `<code>{ref_ip or 'N/A'}</code>`\n",
                "👥 <b>Người Được Giới Thiệu (Có tiểu sử @Lienminhvietnam):</b>",
            ]

            for r_id, r_uname, r_phone, r_ip in matched_referred:
                r_name_display = f"@{r_uname}" if r_uname else f"User {r_id}"
                report_lines.append(
                    f"• @name: {r_name_display}\n  Full thông tin: ID `<code>{r_id}</code>` | SĐT: `<code>{r_phone or 'N/A'}</code>` | IP: `<code>{r_ip or 'N/A'}</code>`"
                )

            full_report = "\n".join(report_lines)
            await send_split_message(
                context.bot, chat_id, full_report, parse_mode="HTML"
            )

        elif cmd == "/broadcast":
            if not args:
                await message.reply_text(
                    "Cú pháp: <code>/broadcast Nội dung thông báo</code>",
                    parse_mode="HTML",
                )
                return
            content = " ".join(args).strip()
            st = start_broadcast(cur_ctx(), context.bot, message.chat_id, content)
            if st == "busy":
                await message.reply_text(
                    f"{E['WARN']} Bot đang phát một thông báo trước đó, vui lòng đợi phát xong rồi gửi tiếp.",
                    parse_mode="HTML",
                )
            else:
                await message.reply_text(
                    f"{E['HOURGLASS']} " + (
                        "Đang <b>xếp hàng</b> vì nhiều bot cùng phát, sẽ tự chạy tới lượt."
                        if st == "queued" else
                        "Đang phát thông báo ở <b>chế độ nền</b>, bot vẫn hoạt động bình thường."
                    ) + "\nPhát xong mình sẽ báo kết quả cho bạn.",
                    parse_mode="HTML",
                )

        elif cmd == "/sendmsg":
            if len(args) < 2:
                await message.reply_text(
                    f"{E['WARN']} <b>Cú pháp:</b> <code>/sendmsg USER_ID Nội dung tin nhắn</code>",
                    parse_mode="HTML",
                )
                return
            try:
                target_id = int(args[0])
            except ValueError:
                await message.reply_text(
                    f"{E['CROSS']} USER_ID không hợp lệ.", parse_mode="HTML"
                )
                return
            content = " ".join(args[1:]).strip()
            try:
                await context.bot.send_message(
                    chat_id=target_id,
                    text=f"{E['SPEAKER']} <b>TIN NHẮN TỪ ADMIN</b>\n━━━━━━━━━━━━━━━━━━\n\n{content}",
                    parse_mode="HTML",
                )
                await message.reply_text(
                    f"{E['CHECK2']} Đã gửi tin nhắn tới <code>{target_id}</code>.",
                    parse_mode="HTML",
                )
            except Exception as exc:
                await message.reply_text(
                    f"{E['CROSS']} Gửi thất bại: <code>{exc}</code>",
                    parse_mode="HTML",
                )

        elif cmd == "/maint":
            curr = await is_maintenance()
            new_val = "0" if curr else "1"
            await db_query(
                "UPDATE settings SET value=%s WHERE key='maintenance'",
                (new_val,),
                commit=True,
            )
            status_str = (
                "BẮT ĐẦU BẢO TRÌ 🔴"
                if new_val == "1"
                else "TẮT BẢO TRÌ 🟢"
            )
            await message.reply_text(
                f"{E['GEAR']} Trạng thái hệ thống: <b>{status_str}</b>",
                parse_mode="HTML",
            )

        elif cmd == "/wdpending":
            if not is_stk_bot():
                await message.reply_text("Lệnh này chỉ dùng trong Bot STK.")
                return
            if not perm_allowed(user_id, PERM_ORDERS):
                await message.reply_text("Bạn không có quyền xem và xử lý lệnh rút tiền.")
                return
            pending_rows = await db_query(
                "SELECT id,user_id,amount,details,created_at FROM transactions "
                "WHERE type='Rút Tiền STK' AND status='Chờ duyệt' ORDER BY id ASC LIMIT 30",
                fetchall=True,
            ) or []
            if not pending_rows:
                await message.reply_text("✅ Hiện không có lệnh rút STK nào đang chờ duyệt.")
                return
            await message.reply_text(
                f"📥 Có <b>{len(pending_rows)}</b> lệnh rút STK đang chờ (tối đa 30 lệnh gần nhất).",
                parse_mode="HTML",
            )
            for order_id, target_id, amount, details_raw, created_at in pending_rows:
                try:
                    details = json.loads(details_raw or "{}")
                except Exception:
                    details = {}
                bank_code = str(details.get("bank_code") or "")
                account_number = str(details.get("account_number") or "")
                account_name = str(details.get("account_name") or "")
                memo = str(details.get("transfer_memo") or "")
                qr_url = _make_vietqr_url(bank_code, account_number, amount, memo, account_name)
                caption = (
                    f"{E['MONEY']} <b>LỆNH RÚT TIỀN STK CHỜ DUYỆT</b>\n"
                    f"Mã lệnh: <code>#{order_id}</code>\n"
                    f"Người rút: <a href=\"tg://user?id={target_id}\">{target_id}</a>\n"
                    f"Số tiền: <b>{amount:,}đ</b>\n"
                    f"Ngân hàng: <code>{_html.escape(bank_code)}</code>\n"
                    f"Số tài khoản: <code>{_html.escape(account_number)}</code>\n"
                    f"Chủ tài khoản: <b>{_html.escape(account_name)}</b>\n"
                    f"Nội dung chuyển khoản: <code>{_html.escape(memo)}</code>\n"
                    f"Tạo lúc: <code>{_html.escape(str(created_at or ''))}</code>"
                )
                markup = InlineKeyboardMarkup([[
                    abtn("Duyệt rút tiền", "MEDAL", callback_data=f"stk_withdraw_approve_{order_id}"),
                    abtn("Từ chối", "CROSS", callback_data=f"stk_withdraw_reject_{order_id}"),
                ]])
                try:
                    await context.bot.send_photo(
                        chat_id=chat_id, photo=qr_url, caption=caption,
                        parse_mode="HTML", reply_markup=markup,
                    )
                except Exception:
                    await message.reply_text(
                        caption + f"\n<a href=\"{_html.escape(qr_url, quote=True)}\">Mở ảnh QR VietQR</a>",
                        parse_mode="HTML", reply_markup=markup, disable_web_page_preview=False,
                    )
                await asyncio.sleep(0.12)

        elif cmd in (
            "/wdlimits", "/setminwd", "/setmaxwd", "/wdstats", "/wdhistory", "/getbank", "/unlinkbank",
        ):
            if not is_stk_bot():
                await message.reply_text("Lệnh này chỉ dùng trong Bot STK.")
                return
            if cmd in ("/wdstats", "/wdhistory", "/getbank", "/unlinkbank") and not perm_allowed(user_id, PERM_ORDERS):
                await message.reply_text("Bạn không có quyền xem và xử lý lệnh rút tiền.")
                return

            if cmd == "/wdlimits":
                await message.reply_text(
                    f"{E['MONEY']} <b>HẠN MỨC RÚT TIỀN</b>\n"
                    f"━━━━━━━━━━━━━━━━━━\n"
                    f"• Tối thiểu: <b>{cur_min_withdraw():,}đ</b>\n"
                    f"• Tối đa / lệnh: <b>{cur_max_withdraw():,}đ</b>\n\n"
                    f"{E['INFO']} Đổi: <code>/setminwd SỐ_TIỀN</code> · <code>/setmaxwd SỐ_TIỀN</code>\n"
                    "Mục <b>Mời Bạn Bè</b> và <b>RÚT TIỀN</b> của người dùng tự cập nhật theo.",
                    parse_mode="HTML",
                )

            elif cmd in ("/setminwd", "/setmaxwd"):
                val = _parse_money(args[0]) if args else None
                if val is None:
                    await message.reply_text(
                        f"{E['WARN']} <b>Cú pháp:</b> <code>{cmd} SỐ_TIỀN</code> (số nguyên lớn hơn 0)\n"
                        f"VD: <code>{cmd} {'20000' if cmd == '/setminwd' else '5000000'}</code>",
                        parse_mode="HTML",
                    )
                    return
                if val > STK_ABS_MAX_WITHDRAW:
                    await message.reply_text(
                        f"{E['CROSS']} Số tiền quá lớn (tối đa <code>{STK_ABS_MAX_WITHDRAW:,}đ</code>).",
                        parse_mode="HTML",
                    )
                    return
                if cmd == "/setminwd":
                    if val > cur_max_withdraw():
                        await message.reply_text(
                            f"{E['CROSS']} Rút tối thiểu không được lớn hơn rút tối đa hiện tại "
                            f"(<code>{cur_max_withdraw():,}đ</code>). Hãy tăng tối đa trước bằng <code>/setmaxwd</code>.",
                            parse_mode="HTML",
                        )
                        return
                    old_val = cur_min_withdraw()
                    await save_withdraw_limit("min_withdraw", val)
                    label = "RÚT TỐI THIỂU"
                else:
                    if val < cur_min_withdraw():
                        await message.reply_text(
                            f"{E['CROSS']} Rút tối đa không được nhỏ hơn rút tối thiểu hiện tại "
                            f"(<code>{cur_min_withdraw():,}đ</code>). Hãy giảm tối thiểu trước bằng <code>/setminwd</code>.",
                            parse_mode="HTML",
                        )
                        return
                    old_val = cur_max_withdraw()
                    await save_withdraw_limit("max_withdraw", val)
                    label = "RÚT TỐI ĐA / LỆNH"
                await message.reply_text(
                    f"{E['CHECK2']} <b>ĐÃ CẬP NHẬT {label}!</b>\n"
                    f"━━━━━━━━━━━━━━━━━━\n"
                    f"{E['MONEY']} Cũ: <code>{old_val:,}đ</code>\n"
                    f"{E['MONEY_FLY']} Mới: <b><code>{val:,}đ</code></b>\n\n"
                    f"Hiện tại: tối thiểu <b>{cur_min_withdraw():,}đ</b> · tối đa <b>{cur_max_withdraw():,}đ</b>.\n"
                    f"{E['INFO']} Áp dụng cho lệnh rút tạo từ bây giờ; lệnh đang chờ duyệt không đổi.",
                    parse_mode="HTML",
                )

            elif cmd == "/wdstats":
                rows = await db_query(
                    "SELECT status, COUNT(*), COALESCE(SUM(amount),0) FROM transactions "
                    "WHERE type='Rút Tiền STK' GROUP BY status",
                    fetchall=True,
                ) or []
                linked = await db_query("SELECT COUNT(*) FROM withdraw_accounts", fetchone=True)
                by = {r[0]: (int(r[1]), int(r[2])) for r in rows}
                lines = []
                for st, icon in (
                    ("Chờ duyệt", E["HOURGLASS"]), ("Thành công", E["CHECK"]),
                    ("Đã từ chối", E["CROSS"]), ("Đã hủy", E["WARN"]), ("Đã hoàn tiền", E["REFRESH"]),
                ):
                    if st in by:
                        c, t = by[st]
                        lines.append(f"{icon} {st}: <b>{c:,}</b> lệnh · <b>{t:,}đ</b>")
                await message.reply_text(
                    f"{E['TOP2']} <b>THỐNG KÊ RÚT TIỀN STK</b>\n"
                    f"━━━━━━━━━━━━━━━━━━\n"
                    + ("\n".join(lines) if lines else "Chưa có lệnh rút nào.")
                    + f"\n\n{E['BANK']} Số user đã liên kết STK: <b>{int(linked[0]) if linked else 0:,}</b>\n"
                    f"{E['MONEY']} Hạn mức: <b>{cur_min_withdraw():,}đ</b> – <b>{cur_max_withdraw():,}đ</b> / lệnh",
                    parse_mode="HTML",
                )

            elif cmd == "/wdhistory":
                uid_filter = int(args[0]) if args and str(args[0]).isdigit() else None
                if uid_filter:
                    rows = await db_query(
                        "SELECT id,user_id,amount,status,created_at FROM transactions "
                        "WHERE type='Rút Tiền STK' AND user_id=%s ORDER BY id DESC LIMIT 20",
                        (uid_filter,), fetchall=True,
                    ) or []
                else:
                    rows = await db_query(
                        "SELECT id,user_id,amount,status,created_at FROM transactions "
                        "WHERE type='Rút Tiền STK' ORDER BY id DESC LIMIT 20",
                        fetchall=True,
                    ) or []
                if not rows:
                    await message.reply_text("Chưa có lệnh rút nào.")
                    return
                out = f"{E['INBOX']} <b>20 LỆNH RÚT STK GẦN NHẤT</b>" + (f" của <code>{uid_filter}</code>" if uid_filter else "") + "\n━━━━━━━━━━━━━━━━━━\n"
                for oid, tuid, amt, st, created in rows:
                    icon = E["CHECK"] if st == "Thành công" else (E["HOURGLASS"] if st == "Chờ duyệt" else E["CROSS"])
                    out += (
                        f"{icon} <code>#{oid}</code> · <code>{tuid}</code> · <b>{int(amt):,}đ</b> · {_html.escape(str(st))}\n"
                        f"    <i>{_html.escape(str(created or ''))}</i>\n"
                    )
                await message.reply_text(out, parse_mode="HTML")

            else:  # /getbank, /unlinkbank
                if not args or not str(args[0]).isdigit():
                    await message.reply_text(
                        f"{E['WARN']} <b>Cú pháp:</b> <code>{cmd} USER_ID</code>", parse_mode="HTML",
                    )
                    return
                target = int(args[0])
                acc = await get_withdraw_account(target)
                if cmd == "/getbank":
                    if not acc:
                        await message.reply_text(f"User <code>{target}</code> chưa liên kết tài khoản ngân hàng.", parse_mode="HTML")
                        return
                    urow = await db_query("SELECT balance, username FROM users WHERE user_id=%s", (target,), fetchone=True)
                    await message.reply_text(
                        f"{E['BANK']} <b>TÀI KHOẢN NHẬN TIỀN</b> của <code>{target}</code>\n"
                        f"Username: @{_html.escape((urow[1] if urow and urow[1] else 'Không có'))}\n"
                        f"Số dư: <b>{int(urow[0]) if urow else 0:,}đ</b>\n"
                        f"Ngân hàng: <code>{_html.escape(acc[0])}</code>\n"
                        f"Số tài khoản: <code>{_html.escape(acc[1])}</code>\n"
                        f"Chủ tài khoản: <b>{_html.escape(acc[2])}</b>",
                        parse_mode="HTML",
                    )
                else:
                    if not acc:
                        await message.reply_text(f"User <code>{target}</code> chưa liên kết tài khoản ngân hàng.", parse_mode="HTML")
                        return
                    await db_query("DELETE FROM withdraw_accounts WHERE user_id=%s", (target,), commit=True)
                    user_stk_state.pop(target, None)
                    await message.reply_text(
                        f"{E['CHECK2']} Đã gỡ liên kết STK của <code>{target}</code> "
                        f"({_html.escape(acc[0])} · {_html.escape(_mask_account_number(acc[1]))}).\n"
                        "Lệnh rút đang chờ duyệt (nếu có) vẫn giữ nguyên thông tin lúc tạo lệnh.",
                        parse_mode="HTML",
                    )
                    try:
                        await context.bot.send_message(
                            chat_id=target,
                            text=f"{E['WARN']} Admin đã gỡ liên kết tài khoản ngân hàng của bạn. "
                                 "Hãy chọn <b>Liên Kết STK</b> để liên kết lại trước khi rút tiền.",
                            parse_mode="HTML",
                        )
                    except Exception:
                        pass

        elif cmd == "/wipeall":
            await db_query(
                "TRUNCATE TABLE users, transactions, code_stock, code_deleted_log, withdraw_accounts RESTART IDENTITY",
                commit=True,
            )
            user_msg_tracker.clear()
            temp_bans.clear()
            user_withdraw_state.clear()
            user_stk_state.clear()
            withdraw_admin_state.clear()
            pending_captcha_users.clear()
            pending_miniapp_captcha.clear()
            await db_query(
                "INSERT INTO users (user_id, username, balance, joined_at) VALUES (%s, %s, 0, %s) ON CONFLICT (user_id) DO NOTHING",
                (
                    user_id,
                    update.effective_user.username or "",
                    get_now_str(),
                ),
                commit=True,
            )
            await message.reply_text(
                f"{E['CHECK2']} <b>ĐÃ RESET TOÀN BỘ HỆ THỐNG!</b>\n"
                f"• Toàn bộ người dùng, tài khoản nhận tiền, kho code & lịch sử giao dịch đã được xóa hoàn toàn.",
                parse_mode="HTML",
            )

        elif cmd == "/addgroup":
            if not args:
                await message.reply_text(
                    f"{E['WARN']} <b>Cú pháp:</b> <code>/addgroup @username</code>\n"
                    f"Nhóm riêng tư: <code>/addgroup -100123456 https://t.me/+linkmoi</code>",
                    parse_mode="HTML",
                )
                return
            ref = _norm_chat_ref(args[0])
            if not ref:
                await message.reply_text(
                    f"{E['CROSS']} Không nhận diện được nhóm. Hãy dùng <b>@username</b>, link công khai hoặc ID <code>-100...</code> "
                    f"(link mời dạng <code>t.me/+xxx</code> không tự kiểm tra được).",
                    parse_mode="HTML",
                )
                return
            invite_url = next(
                (a for a in args[1:] if a.startswith("http")), None
            )

            # Kênh/nhóm bắt buộc được kiểm tra DUY NHẤT bởi BOT MẸ.
            # Bot con không cần tham gia hoặc làm admin nhóm này.
            if MOTHER_BOT is None:
                await message.reply_text(
                    f"{E['CROSS']} <b>BOT MẸ CHƯA SẴN SÀNG!</b>\\n"
                    f"Vui lòng thử lại sau khi hệ thống khởi động.",
                    parse_mode="HTML",
                )
                return

            is_ad, status, chat = await check_bot_admin(MOTHER_BOT, ref)
            if chat is None or not is_ad:
                detail = (
                    f"Không truy cập được nhóm: {status}" if chat is None
                    else f"Trạng thái bot mẹ: {status}"
                )
                await message.reply_text(
                    f"{E['CROSS']} <b>CHƯA THỂ THÊM KÊNH/NHÓM!</b>\\n"
                    f"━━━━━━━━━━━━━━━━━━\\n"
                    f"{E['WARN']} Bot mẹ <b>@taobotconbot</b> chưa được thêm vào hoặc chưa có quyền quản trị nhóm này.\\n"
                    f"Vui lòng thêm bot mẹ làm <b>quản trị viên (Admin)</b> của kênh/nhóm cần tham gia, sau đó thực hiện lại lệnh.\\n"
                    f"➜ <a href=\"https://t.me/taobotconbot\">Thêm bot mẹ @taobotconbot</a>\\n"
                    f"<code>{_html.escape(str(detail))[:250]}</code>",
                    parse_mode="HTML",
                    disable_web_page_preview=True,
                )
                return

            store_ref = f"@{chat.username}" if chat.username else str(chat.id)
            if not invite_url:
                if chat.username:
                    invite_url = f"https://t.me/{chat.username}"
                else:
                    await message.reply_text(
                        f"{E['WARN']} Nhóm riêng tư cần kèm link mời:\n"
                        f"<code>/addgroup {chat.id} https://t.me/+linkmoi</code>",
                        parse_mode="HTML",
                    )
                    return
            title = chat.title or store_ref

            def add_channel(cursor):
                cursor.execute(
                    "INSERT INTO required_channels (chat_ref, title, invite_url, added_at) "
                    "VALUES (%s,%s,%s,%s) ON CONFLICT (chat_ref) DO NOTHING",
                    (store_ref, title, invite_url, get_now_str()),
                )
                return cursor.rowcount == 1

            ok = await db_transaction(add_channel)
            if not ok:
                await message.reply_text(
                    f"{E['WARN']} Nhóm <b>{_html.escape(title)}</b> đã có trong danh sách rồi.",
                    parse_mode="HTML",
                )
                return
            await message.reply_text(
                f"{E['CHECK2']} <b>ĐÃ THÊM NHÓM YÊU CẦU THAM GIA!</b>\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"{E['RIGHT']} Tên: <b>{_html.escape(title)}</b>\n"
                f"{E['TARGET']} Định danh: <code>{store_ref}</code>\n"
                f"{E['SHIELD']} Bot là admin: <b>CÓ</b>",
                parse_mode="HTML",
            )

        elif cmd == "/delgroup":
            if not args:
                await message.reply_text(
                    f"{E['WARN']} <b>Cú pháp:</b> <code>/delgroup ID_SỐ_hoặc_@username</code>",
                    parse_mode="HTML",
                )
                return
            key = args[0]

            def del_channel(cursor):
                if key.isdigit() and len(key) < 6:
                    cursor.execute(
                        "DELETE FROM required_channels WHERE id=%s RETURNING chat_ref, title",
                        (int(key),),
                    )
                else:
                    ref = _norm_chat_ref(key)
                    if not ref:
                        return None
                    cursor.execute(
                        "DELETE FROM required_channels WHERE lower(chat_ref)=lower(%s) RETURNING chat_ref, title",
                        (ref,),
                    )
                return cursor.fetchone()

            row = await db_transaction(del_channel)
            if not row:
                await message.reply_text(
                    f"{E['CROSS']} Không tìm thấy nhóm này trong danh sách.",
                    parse_mode="HTML",
                )
                return
            await message.reply_text(
                f"{E['CHECK2']} Đã xóa nhóm yêu cầu: <b>{_html.escape(row[1] or row[0])}</b> (<code>{row[0]}</code>)",
                parse_mode="HTML",
            )

        elif cmd == "/listgroup":
            rows = await get_required_channels()
            sys_note = (
                f"{E['SHIELD']} <b>Nhóm hệ thống (cố định, luôn bắt buộc):</b> "
                + ", ".join(_html.escape(r) for r, _u in SYSTEM_GROUPS)
                + "\n"
            )
            if not rows:
                await message.reply_text(
                    sys_note + f"{E['BANDAGE']} Chưa có nhóm riêng nào do admin bot thêm.",
                    parse_mode="HTML",
                )
                return
            msg = sys_note + f"{E['TOP']} <b>NHÓM ĐANG YÊU CẦU THAM GIA</b> (<b>{len(rows)}</b>)\n━━━━━━━━━━━━━━━━━━\n"
            for rid, ref, title, url in rows:
                msg += (
                    f"• ID: <code>{rid}</code> | <b>{_html.escape(title or ref)}</b>\n"
                    f"   <code>{ref}</code> | {_html.escape(url or 'không có link')}\n"
                )
            msg += f"\n{E['INFO']} Xóa: <code>/delgroup ID</code>"
            await send_split_message(
                context.bot, chat_id, msg, parse_mode="HTML"
            )

        elif cmd == "/checkgroup":
            rows = await get_required_channels()
            if not rows:
                await message.reply_text(
                    f"{E['BANDAGE']} Chưa có nhóm nào để kiểm tra.",
                    parse_mode="HTML",
                )
                return
            await message.reply_text(
                f"{E['HOURGLASS']} Đang kiểm tra quyền admin của bot ở {len(rows)} nhóm...",
                parse_mode="HTML",
            )
            results = await asyncio.gather(
                *[check_bot_admin(context.bot, r[1]) for r in rows]
            )
            ok_cnt = sum(1 for r in results if r[0])
            msg = (
                f"{E['SHIELD']} <b>KẾT QUẢ KIỂM TRA ADMIN</b>\n━━━━━━━━━━━━━━━━━━\n"
                f"{E['CHECK2']} Bot là admin: <b>{ok_cnt}</b> | {E['CROSS']} Chưa/Lỗi: <b>{len(rows) - ok_cnt}</b>\n\n"
            )
            for (rid, ref, title, url), (is_ad, status, _c) in zip(
                rows, results
            ):
                icon = E["CHECK2"] if is_ad else E["CROSS"]
                msg += f"{icon} ID <code>{rid}</code> | <b>{_html.escape(title or ref)}</b> — <code>{_html.escape(str(status))[:60]}</code>\n"
            if ok_cnt < len(rows):
                msg += (
                    f"\n{E['WARN']} Nhóm chưa có quyền admin sẽ khiến mọi user bị báo \"chưa tham gia\". "
                    f"Hãy cấp admin cho bot hoặc xóa nhóm bằng <code>/delgroup</code>."
                )
            await send_split_message(
                context.bot, chat_id, msg, parse_mode="HTML"
            )

        elif cmd == "/checkadmin":
            if not args:
                await message.reply_text(
                    f"{E['WARN']} <b>Cú pháp:</b> <code>/checkadmin @username</code>",
                    parse_mode="HTML",
                )
                return
            ref = _norm_chat_ref(args[0])
            if not ref:
                await message.reply_text(
                    f"{E['CROSS']} Nhóm không hợp lệ.", parse_mode="HTML"
                )
                return
            is_ad, status, chat = await check_bot_admin(context.bot, ref)
            name = _html.escape(chat.title) if chat and chat.title else ref
            if is_ad:
                await message.reply_text(
                    f"{E['CHECK2']} Bot <b>ĐÃ LÀ ADMIN</b> ở nhóm <b>{name}</b> ({status}).",
                    parse_mode="HTML",
                )
            else:
                await message.reply_text(
                    f"{E['CROSS']} Bot <b>CHƯA LÀ ADMIN</b> ở nhóm <b>{name}</b>.\n"
                    f"Trạng thái: <code>{_html.escape(str(status))[:80]}</code>",
                    parse_mode="HTML",
                )

        elif cmd == "/clearallgroup":

            def clear_channels(cursor):
                cursor.execute("DELETE FROM required_channels")
                return cursor.rowcount

            n_del = await db_transaction(clear_channels)
            CHANNEL_URLS.clear()
            await message.reply_text(
                f"{E['CHECK2']} <b>ĐÃ XÓA TẤT CẢ NHÓM YÊU CẦU THAM GIA!</b>\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"• Đã xóa: <b>{n_del:,}</b> nhóm/kênh.\n"
                f"{E['INFO']} Thêm nhóm mới bằng <code>/addgroup</code>.",
                parse_mode="HTML",
            )

        elif cmd == "/price":
            if is_stk_bot():
                await message.reply_text(
                    f"{E['MONEY']} <b>Hạn mức rút tiền hiện tại</b>\n"
                    f"• Tối thiểu: <code>{cur_min_withdraw():,}đ</code> (đổi: <code>/setminwd</code>)\n"
                    f"• Tối đa / lệnh: <code>{cur_max_withdraw():,}đ</code> (đổi: <code>/setmaxwd</code>)\n"
                    f"{E['MONEY_FLY']} Thưởng mời bạn bè: <code>{cur_ref_reward():,}đ</code> (đổi: <code>/setref</code>)",
                    parse_mode="HTML",
                )
                return
            await message.reply_text(
                f"{E['MONEY']} <b>Giá code hiện tại:</b> <code>{cur_code_price():,}đ</code>\n"
                f"{E['INFO']} Đổi giá: <code>/setprice</code> · <code>/upprice</code> · <code>/downprice</code>\n"
                f"{E['MONEY_FLY']} Thưởng mời bạn bè: <code>{cur_ref_reward():,}đ</code> (đổi: <code>/setref</code>)",
                parse_mode="HTML",
            )

        elif cmd in ("/setprice", "/upprice", "/downprice"):
            val = _parse_money(args[0]) if args else None
            if val is None:
                await message.reply_text(
                    f"{E['WARN']} <b>Cú pháp:</b> <code>{cmd} SỐ_TIỀN</code> (số nguyên lớn hơn 0)",
                    parse_mode="HTML",
                )
                return
            old_price = cur_code_price()
            if cmd == "/setprice":
                new_price = val
            elif cmd == "/upprice":
                new_price = old_price + val
            else:
                new_price = old_price - val
            if new_price <= 0:
                await message.reply_text(
                    f"{E['CROSS']} Giá sau khi giảm phải lớn hơn 0 (hiện tại {old_price:,}đ).",
                    parse_mode="HTML",
                )
                return
            await save_code_price(new_price)
            arrow = (
                E["UP"]
                if new_price > old_price
                else (E["DOWN"] if new_price < old_price else E["RIGHT"])
            )
            await message.reply_text(
                f"{E['CHECK2']} <b>ĐÃ CẬP NHẬT GIÁ CODE!</b>\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"{E['MONEY']} Giá cũ: <code>{old_price:,}đ</code>\n"
                f"{arrow} Giá mới: <b><code>{new_price:,}đ</code></b>\n\n"
                f"{E['INFO']} Mọi thông báo giá (menu Rút Code, Mời Bạn Bè, nút mua, đơn chờ duyệt) đã tự cập nhật. "
                f"Muốn báo user thì dùng <code>/broadcast</code>.",
                parse_mode="HTML",
            )

        elif cmd == "/ref":
            await message.reply_text(
                f"{E['MONEY_FLY']} <b>Thưởng mời 1 bạn bè hiện tại:</b> <code>{cur_ref_reward():,}đ</code>\n"
                f"{E['INFO']} Đổi bằng: <code>/setref SỐ_TIỀN</code>",
                parse_mode="HTML",
            )

        elif cmd == "/setref":
            val = _parse_money(args[0]) if args else None
            if val is None:
                await message.reply_text(
                    f"{E['WARN']} <b>Cú pháp:</b> <code>/setref SỐ_TIỀN</code> (số nguyên lớn hơn 0)\n"
                    f"VD: <code>/setref 15000</code>",
                    parse_mode="HTML",
                )
                return
            if val > 10_000_000:
                await message.reply_text(
                    f"{E['CROSS']} Số tiền thưởng quá lớn (tối đa <code>10,000,000đ</code> / lượt mời).",
                    parse_mode="HTML",
                )
                return
            old_reward = cur_ref_reward()
            await save_ref_reward(val)
            await message.reply_text(
                f"{E['CHECK2']} <b>ĐÃ CẬP NHẬT TIỀN THƯỞNG MỜI BẠN BÈ!</b>\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"{E['MONEY']} Thưởng cũ: <code>{old_reward:,}đ</code>\n"
                f"{E['MONEY_FLY']} Thưởng mới: <b><code>{val:,}đ</code></b> / 1 bạn bè mời thành công\n\n"
                f"{E['INFO']} Áp dụng cho các lượt mời <b>từ bây giờ</b>; thưởng đã trả trước đó không đổi. "
                f"Mục <b>Mời Bạn Bè</b> của người dùng đã tự cập nhật.",
                parse_mode="HTML",
            )

        elif cmd in ("/setcodelink", "/setroomlink"):
            is_code = cmd == "/setcodelink"
            key = "game_code_url" if is_code else "game_room_url"
            label = "LINK NHẬP CODE" if is_code else "LINK ROOM"
            if not args:
                await message.reply_text(
                    f"{E['WARN']} <b>Cú pháp:</b> <code>{cmd} LINK</code>\n"
                    f"VD: <code>{cmd} https://t.me/ten_bot</code> hoặc <code>{cmd} @ten_bot</code>\n"
                    f"Gõ <code>{cmd} macdinh</code> để quay về link mặc định.",
                    parse_mode="HTML",
                )
                return
            new_url = _parse_game_link(args[0])
            if new_url is None:
                await message.reply_text(
                    f"{E['CROSS']} Link không hợp lệ. Dùng dạng <code>https://t.me/...</code>, "
                    f"<code>@username</code> hoặc <code>https://...</code> (không có khoảng trắng).",
                    parse_mode="HTML",
                )
                return
            await save_game_link(key, None if new_url == "__default__" else new_url)
            now_url = cur_game_code_url() if is_code else cur_game_room_url()
            await message.reply_text(
                f"{E['CHECK2']} <b>ĐÃ CẬP NHẬT {label}!</b>\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"{E['RIGHT']} Link hiện tại: {_html.escape(now_url)}\n"
                f"{E['INFO']} Người dùng bấm <b>Link Game</b> sẽ thấy link mới ngay.",
                parse_mode="HTML",
                disable_web_page_preview=True,
            )

        elif cmd in ("/setsupportgroup", "/setsupportadmin"):
            is_group = cmd == "/setsupportgroup"
            key = "support_group" if is_group else "support_admin"
            label = "NHÓM HỖ TRỢ CHÍNH THỨC" if is_group else "ADMIN HỖ TRỢ"
            if not args:
                await message.reply_text(
                    f"{E['WARN']} <b>Cú pháp:</b> <code>{cmd} @username</code>\n"
                    f"VD: <code>{cmd} @ten_ban</code> hoặc <code>{cmd} https://t.me/ten_ban</code>\n"
                    f"Gõ <code>{cmd} macdinh</code> để quay về mặc định.",
                    parse_mode="HTML",
                )
                return
            new_url = _parse_game_link(args[0]) if is_group else _parse_contact_link(args[0])
            if new_url is None:
                await message.reply_text(
                    f"{E['CROSS']} Không hợp lệ. Dùng dạng <code>@username</code>, "
                    f"<code>https://t.me/...</code>" + ("" if is_group else " hoặc ID số") + " (không có khoảng trắng).",
                    parse_mode="HTML",
                )
                return
            await save_game_link(key, None if new_url == "__default__" else new_url)
            await message.reply_text(
                f"{E['CHECK2']} <b>ĐÃ CẬP NHẬT {label}!</b>\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"{E['PHONE']} Nhóm hỗ trợ: {_html.escape(cur_support_group())}\n"
                f"{E['DEV']} Admin hỗ trợ: {cur_admin_contact()}\n\n"
                f"{E['INFO']} Người dùng bấm <b>Nhóm Hỗ Trợ</b> sẽ thấy thông tin mới ngay. "
                f"Chỉ áp dụng cho bot này.",
                parse_mode="HTML",
                disable_web_page_preview=True,
            )

        elif cmd == "/supportinfo":
            await message.reply_text(
                f"{E['PHONE']} <b>HỖ TRỢ CỦA BOT</b>\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"{E['RIGHT']} <b>Nhóm hỗ trợ:</b> {_html.escape(cur_support_group())}\n"
                f"{E['DEV']} <b>Admin hỗ trợ:</b> {cur_admin_contact()}\n\n"
                f"{E['INFO']} Đổi: <code>/setsupportgroup</code> · <code>/setsupportadmin</code>",
                parse_mode="HTML",
                disable_web_page_preview=True,
            )

        elif cmd == "/gamelinks":
            await message.reply_text(
                f"{E['GAME_BELL']} <b>LINK GAME CỦA BOT</b>\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"{E['GAME_STARSTRUCK']} <b>Nhập Code:</b> {_html.escape(cur_game_code_url())}\n"
                f"{E['GAME_CAR']} <b>Room:</b> {_html.escape(cur_game_room_url())}\n\n"
                f"{E['INFO']} Đổi: <code>/setcodelink</code> · <code>/setroomlink</code>",
                parse_mode="HTML",
                disable_web_page_preview=True,
            )

    except Exception as ecx:
        logger.exception("Lỗi admin command %s: %s", cmd, ecx)
        await message.reply_text(
            f"{E['CROSS']} Đã xảy ra lỗi khi xử lý lệnh.", parse_mode="HTML"
        )


MENU_BUTTON_TEXTS = (
    "Tài Khoản",
    "Mời Bạn Bè",
    "Rút Code",
    "RÚT TIỀN",
    "Rút Tiền",
    "Liên Kết STK",
    "Top",
    "Nhóm Hỗ Trợ",
    "Lịch Sử Giao Dịch",
    "Link Game",
    "Menu",
)


async def user_cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/cancel, /huy: thoát mọi bước nhập đang dở (liên kết STK, nhập số tiền rút...)."""
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg or update.effective_chat.type != "private":
        return
    user_stk_state.pop(user.id, None)
    user_withdraw_state.pop(user.id, None)
    await msg.reply_text("✅ Đã thoát thao tác hiện tại.", reply_markup=get_main_keyboard(user.id))


async def stk_mybank_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/mybank: xem STK đã liên kết (Bot STK)."""
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg or update.effective_chat.type != "private":
        return
    if not is_stk_bot():
        await msg.reply_text("Lệnh này chỉ dùng trong Bot STK.")
        return
    acc = await get_withdraw_account(user.id)
    if not acc:
        await msg.reply_text(
            f"{E['WARN']} Bạn chưa liên kết tài khoản ngân hàng.", parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("LIÊN KẾT STK", callback_data="stk_link_start")]]),
        )
        return
    await msg.reply_text(
        f"{E['BANK']} <b>TÀI KHOẢN NHẬN TIỀN ĐÃ LIÊN KẾT</b>\n"
        f"Ngân hàng: <code>{_html.escape(acc[0])}</code>\n"
        f"Số tài khoản: <code>{_html.escape(_mask_account_number(acc[1]))}</code>\n"
        f"Chủ tài khoản: <b>{_html.escape(acc[2])}</b>",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔄 Đổi STK", callback_data="stk_link_start")]]),
    )


async def stk_wdinfo_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/wdinfo: xem hạn mức rút, số dư và lệnh rút đang chờ (Bot STK)."""
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg or update.effective_chat.type != "private":
        return
    if not is_stk_bot():
        await msg.reply_text("Lệnh này chỉ dùng trong Bot STK.")
        return
    row = await db_query("SELECT balance FROM users WHERE user_id=%s", (user.id,), fetchone=True)
    pending = await db_query(
        "SELECT id,amount FROM transactions WHERE user_id=%s AND type='Rút Tiền STK' AND status='Chờ duyệt' LIMIT 1",
        (user.id,), fetchone=True,
    )
    text = (
        f"{E['MONEY']} <b>THÔNG TIN RÚT TIỀN</b>\n"
        f"Số dư: <b>{int(row[0]) if row else 0:,}đ</b>\n"
        f"Rút tối thiểu: <b>{cur_min_withdraw():,}đ</b>\n"
        f"Rút tối đa / lệnh: <b>{cur_max_withdraw():,}đ</b>"
    )
    markup = None
    if pending:
        text += f"\n\n{E['HOURGLASS']} Lệnh đang chờ duyệt: <b>#{pending[0]}</b> ({int(pending[1]):,}đ)"
        markup = _stk_wd_cancel_markup(pending[0])
    await msg.reply_text(text, parse_mode="HTML", reply_markup=markup)


async def text_message_dispatcher(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    if not update.effective_message:
        return
    user = update.effective_user
    txt = (update.effective_message.text or "").strip()
    if user and user.id in withdraw_admin_state:
        if txt in MENU_BUTTON_TEXTS or is_admin_kb_text(txt):
            withdraw_admin_state.pop(user.id, None)
        elif await process_withdraw_rejection_reason(update, context):
            return
    if (
        user
        and user.id in admin_input_states
        and (txt in MENU_BUTTON_TEXTS or is_admin_kb_text(txt))
    ):
        admin_input_states.pop(user.id, None)
    if user and user.id in admin_input_states and user.id in ADMIN_IDS:
        await admin_commands(update, context)
        return
    if await handle_anti_spam(update, context):
        return
    await menu_handler(update, context)


async def clear_admin_state_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    """Chạy TRƯỚC mọi handler khác (group -1): admin gõ lệnh / bấm nút khác
    thì bỏ trạng thái 'đang chờ nhập' cũ để không bị nhận nhầm lệnh cũ."""
    user = update.effective_user
    if user and user.id in admin_input_states:
        admin_input_states.pop(user.id, None)
    if user and user.id in withdraw_admin_state:
        withdraw_admin_state.pop(user.id, None)


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    if isinstance(context.error, (NetworkError, TimedOut, RetryAfter)):
        logger.warning("Lỗi mạng Telegram (bỏ qua): %s", context.error)
        return
    logger.error("Exception khi xử lý update: %s", context.error, exc_info=context.error)
    try:
        if (
            isinstance(update, Update)
            and update.effective_chat
            and update.effective_chat.type == "private"
            and update.effective_user
            and update.effective_user.id not in ADMIN_IDS
        ):
            uid = update.effective_user.id
            now = time.time()
            if now - _err_notice_ts.get(uid, 0) > 60:
                _err_notice_ts[uid] = now
                await context.bot.send_message(
                    chat_id=update.effective_chat.id,
                    text="⚠️ Hệ thống đang gặp lỗi tạm thời, vui lòng thử lại sau ít phút.",
                )
    except Exception:
        pass




# ============================================================
# QUẢN LÝ ADMIN: 7884394252 là admin chính cố định
# ============================================================
async def init_admin_management(application):
    await db_query("""CREATE TABLE IF NOT EXISTS bot_admins (
        user_id BIGINT PRIMARY KEY, is_active BOOLEAN NOT NULL DEFAULT TRUE,
        added_by BIGINT, added_at TEXT DEFAULT CURRENT_TIMESTAMP::text
    )""", commit=True)
    await db_query("""CREATE TABLE IF NOT EXISTS bot_admin_requests (
        user_id BIGINT PRIMARY KEY, requested_by BIGINT NOT NULL,
        requested_at TEXT DEFAULT CURRENT_TIMESTAMP::text
    )""", commit=True)
    await db_query(
        "INSERT INTO bot_admins(user_id,is_active,added_by) VALUES(%s,TRUE,%s) "
        "ON CONFLICT(user_id) DO UPDATE SET is_active=TRUE",
        (main_admin_id(), main_admin_id()), commit=True
    )
    rows = await db_query(
        "SELECT user_id FROM bot_admins WHERE is_active=TRUE", fetchall=True
    ) or []
    ADMIN_IDS[:] = sorted(set([main_admin_id()] + [int(r[0]) for r in rows]))

async def addadmin_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg:
        return
    if user.id not in ADMIN_IDS:
        await msg.reply_text("Bạn không có quyền sử dụng lệnh này.")
        return
    if user.id != main_admin_id():
        ok_perm, why_perm = can_use_cmd(user.id, "addadmin")
        if not ok_perm:
            await notify_locked(update, why_perm)
            return
    if not context.args or not context.args[0].isdigit():
        await msg.reply_text("Cách dùng: /addadmin USER_ID\nVí dụ: /addadmin 123456789")
        return
    target = int(context.args[0])
    if target == main_admin_id():
        await msg.reply_text("Đây là admin chính, không cần thêm.")
        return
    if user.id == main_admin_id():
        await db_query(
            "INSERT INTO bot_admins(user_id,is_active,added_by) VALUES(%s,TRUE,%s) "
            "ON CONFLICT(user_id) DO UPDATE SET is_active=TRUE, added_by=%s",
            (target, user.id, user.id), commit=True
        )
        if target not in ADMIN_IDS: ADMIN_IDS.append(target)
        await msg.reply_text(
            f"Đã thêm/mở quyền admin cho ID {target}.\nBấm nút bên dưới để chọn lệnh/menu cho admin này.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⚙️ Phân quyền admin này", callback_data=f"apm_a_{target}")]]),
        )
        try: await context.bot.send_message(target, "Bạn đã được cấp quyền quản trị bot.")
        except Exception: pass
        return
    await db_query(
        "INSERT INTO bot_admin_requests(user_id,requested_by) VALUES(%s,%s) "
        "ON CONFLICT(user_id) DO UPDATE SET requested_by=%s, requested_at=CURRENT_TIMESTAMP::text",
        (target, user.id, user.id), commit=True
    )
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Duyệt thêm admin", callback_data=f"adminreq_yes_{target}"),
        InlineKeyboardButton("❌ Từ chối", callback_data=f"adminreq_no_{target}")
    ]])
    try:
        await context.bot.send_message(
            main_admin_id(),
            f"📨 <b>YÊU CẦU THÊM ADMIN</b>\nNgười yêu cầu: <code>{user.id}</code>\nID đề xuất: <code>{target}</code>",
            reply_markup=keyboard, parse_mode="HTML"
        )
        await msg.reply_text("Đã gửi yêu cầu thêm admin đến admin chính để duyệt.")
    except Exception:
        await msg.reply_text("Không gửi được yêu cầu đến admin chính. Hãy kiểm tra bot đã được /start bởi admin chính chưa.")

async def admin_management_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query: return
    user = update.effective_user
    if not user or user.id != main_admin_id():
        await query.answer("Chỉ admin chính mới được thao tác.", show_alert=True); return
    data = query.data or ""
    if data.startswith("adminreq_yes_") or data.startswith("adminreq_no_"):
        approve = data.startswith("adminreq_yes_")
        target = int(data.rsplit("_", 1)[1])
        if approve:
            await db_query(
                "INSERT INTO bot_admins(user_id,is_active,added_by) VALUES(%s,TRUE,%s) "
                "ON CONFLICT(user_id) DO UPDATE SET is_active=TRUE, added_by=%s",
                (target, main_admin_id(), main_admin_id()), commit=True
            )
            if target not in ADMIN_IDS: ADMIN_IDS.append(target)
            await query.edit_message_text(
                f"✅ Đã duyệt admin ID {target}.\nBấm nút bên dưới để chọn lệnh/menu cho admin này.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⚙️ Phân quyền admin này", callback_data=f"apm_a_{target}")]]),
            )
            try: await context.bot.send_message(target, "Bạn đã được cấp quyền quản trị bot.")
            except Exception: pass
        else:
            await db_query("DELETE FROM bot_admin_requests WHERE user_id=%s", (target,), commit=True)
            await query.edit_message_text(f"Đã từ chối yêu cầu thêm admin ID {target}.")
        await db_query("DELETE FROM bot_admin_requests WHERE user_id=%s", (target,), commit=True)
        return
    if data.startswith("admintoggle_"):
        target = int(data.rsplit("_", 1)[1])
        row = await db_query("SELECT is_active FROM bot_admins WHERE user_id=%s", (target,), fetchone=True)
        if not row:
            await query.answer("Không tìm thấy admin.", show_alert=True); return
        active = not bool(row[0])
        await db_query("UPDATE bot_admins SET is_active=%s WHERE user_id=%s", (active, target), commit=True)
        if active:
            if target not in ADMIN_IDS: ADMIN_IDS.append(target)
        else:
            ADMIN_IDS[:] = [x for x in ADMIN_IDS if x != target]
        await query.answer("Đã mở quyền." if active else "Đã khóa quyền.", show_alert=True)
        rows = await db_query("SELECT user_id,is_active FROM bot_admins ORDER BY user_id", fetchall=True) or []
        buttons = []
        for uid, enabled in rows:
            uid = int(uid)
            if uid == main_admin_id(): continue
            buttons.append([InlineKeyboardButton(("🔓 Mở quyền" if not enabled else "🔒 Khóa quyền") + f" · {uid}", callback_data=f"admintoggle_{uid}")])
        try: await query.edit_message_reply_markup(reply_markup=InlineKeyboardMarkup(buttons) if buttons else None)
        except Exception: pass



# ============================================================
# GIAO DIỆN PHÂN QUYỀN ADMIN PHỤ (chỉ admin chính dùng được)
# ============================================================
def _pg_name(pi: int) -> str:
    return ADMIN_TAB_NAMES[pi] if pi < len(ADMIN_TAB_NAMES) else f"Trang {pi + 1}"


def _icon(ok: bool) -> str:
    return "🔓" if ok else "🔒"


async def _admin_name(uid: int) -> str:
    row = await db_query(
        "SELECT username FROM users WHERE user_id=%s", (uid,), fetchone=True
    )
    return f"@{row[0]}" if row and row[0] else str(uid)


async def _admin_row(uid: int):
    return await db_query(
        "SELECT is_active FROM bot_admins WHERE user_id=%s", (uid,), fetchone=True
    )


async def render_admin_list():
    rows = await db_query(
        "SELECT user_id, is_active FROM bot_admins ORDER BY user_id", fetchall=True
    ) or []
    buttons = []
    count = 0
    for uid, active in rows:
        uid = int(uid)
        if uid == main_admin_id():
            continue
        count += 1
        name = await _admin_name(uid)
        buttons.append([InlineKeyboardButton(
            f"{'🟢' if active else '⛔'} {name} · {uid}"[:60],
            callback_data=f"apm_a_{uid}",
        )])
    buttons.append([InlineKeyboardButton("➕ Thêm admin", callback_data="apm_add")])
    text = (
        f"{E['CROWN']} <b>QUẢN LÝ ADMIN</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"👑 Admin chính: <code>{main_admin_id()}</code> (toàn quyền, không bị khoá)\n"
        f"👥 Số admin phụ: <b>{count}</b>\n\n"
        f"<i>Bấm vào 1 admin để khoá/mở từng lệnh, khoá cả phần menu, "
        f"tạm khoá hoặc xoá admin.</i>"
    )
    if count == 0:
        text += "\n\nChưa có admin phụ nào. Bấm <b>➕ Thêm admin</b> để thêm."
    return text, InlineKeyboardMarkup(buttons)


async def render_admin_detail(uid: int):
    row = await _admin_row(uid)
    if not row:
        return None
    active = bool(row[0])
    name = _html.escape(await _admin_name(uid))
    locked_pages = [
        _pg_name(i) for i in range(len(ADMIN_PAGES))
        if not perm_value(uid, f"page:{i}")
    ]
    all_cmds = [k for lst in PAGE_CMDS for k, _ in lst]
    locked_cmds = [k for k in all_cmds if not perm_value(uid, f"cmd:{k}")]
    text = (
        f"⚙️ <b>PHÂN QUYỀN ADMIN</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"👤 {name} — ID: <code>{uid}</code>\n"
        f"Trạng thái: {'🟢 Đang hoạt động' if active else '⛔ Đang bị tạm khoá toàn bộ'}\n"
        f"🔒 Phần menu bị khoá: <b>{', '.join(locked_pages) if locked_pages else 'Không'}</b>\n"
        f"🔒 Lệnh bị khoá: <b>{len(locked_cmds)}/{len(all_cmds)}</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"<i>🔓 = được dùng • 🔒 = bị khoá. Bấm nút để đổi ngay.\n"
        f"Bấm 📂 để khoá/mở từng lệnh trong phần menu đó.</i>"
    )
    buttons = []
    for i in range(len(ADMIN_PAGES)):
        ok = perm_value(uid, f"page:{i}")
        buttons.append([
            InlineKeyboardButton(
                f"{_icon(ok)} {_pg_name(i)}", callback_data=f"apm_tp_{uid}_{i}_a"
            ),
            InlineKeyboardButton("📂 Lệnh", callback_data=f"apm_p_{uid}_{i}"),
        ])
    ok_o = perm_value(uid, PERM_ORDERS)
    buttons.append([InlineKeyboardButton(
        f"{_icon(ok_o)} Duyệt / từ chối đơn mua code", callback_data=f"apm_to_{uid}"
    )])
    buttons.append([
        InlineKeyboardButton("✅ Mở tất cả", callback_data=f"apm_all_{uid}_1"),
        InlineKeyboardButton("⛔ Khoá tất cả", callback_data=f"apm_all_{uid}_0"),
    ])
    buttons.append([InlineKeyboardButton(
        "♻️ Về mặc định (lệnh nguy hiểm bị khoá)", callback_data=f"apm_def_{uid}"
    )])
    buttons.append([InlineKeyboardButton(
        "⏸ Tạm khoá admin này" if active else "▶️ Mở lại admin này",
        callback_data=f"apm_act_{uid}",
    )])
    buttons.append([InlineKeyboardButton("🗑 Xoá admin", callback_data=f"apm_del_{uid}")])
    buttons.append([InlineKeyboardButton("◀️ Danh sách admin", callback_data="apm_l")])
    return text, InlineKeyboardMarkup(buttons)


async def render_page_detail(uid: int, pi: int):
    name = _html.escape(await _admin_name(uid))
    page_ok = perm_value(uid, f"page:{pi}")
    text = (
        f"📂 <b>{_pg_name(pi)}</b> — admin {name}\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"Cả phần menu: <b>{'🔓 MỞ' if page_ok else '🔒 ĐANG KHOÁ'}</b>\n"
        f"<i>🔓 = được dùng • 🔒 = bị khoá • ⚠️ = lệnh nguy hiểm (mặc định khoá).\n"
        f"Nếu cả phần menu đang khoá thì mọi lệnh trong đó đều không dùng được.</i>"
    )
    buttons = [[InlineKeyboardButton(
        f"{_icon(page_ok)} Cả phần menu «{_pg_name(pi)}»",
        callback_data=f"apm_tp_{uid}_{pi}_p",
    )]]
    row = []
    for ci, (key, label) in enumerate(PAGE_CMDS[pi]):
        ok = perm_value(uid, f"cmd:{key}")
        mark = " ⚠️" if key in DANGEROUS_CMDS else ""
        row.append(InlineKeyboardButton(
            f"{_icon(ok)} {label}{mark}"[:40],
            callback_data=f"apm_tc_{uid}_{pi}_{ci}",
        ))
        if len(row) == 2:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)
    buttons.append([
        InlineKeyboardButton("✅ Mở hết", callback_data=f"apm_pall_{uid}_{pi}_1"),
        InlineKeyboardButton("⛔ Khoá hết lệnh", callback_data=f"apm_pall_{uid}_{pi}_0"),
    ])
    buttons.append([InlineKeyboardButton("◀️ Quay lại", callback_data=f"apm_a_{uid}")])
    return text, InlineKeyboardMarkup(buttons)


async def remove_admin_completely(admin_id: int):
    if admin_id == main_admin_id():
        return

    def _cb(cur):
        cur.execute("DELETE FROM bot_admins WHERE user_id=%s", (admin_id,))
        cur.execute("DELETE FROM admin_perms WHERE admin_id=%s", (admin_id,))
        cur.execute("DELETE FROM bot_admin_requests WHERE user_id=%s", (admin_id,))

    await db_transaction(_cb)
    ADMIN_IDS[:] = [x for x in ADMIN_IDS if x != admin_id]
    ADMIN_PERMS.pop(admin_id, None)
    admin_input_states.pop(admin_id, None)
    admin_menu_page.pop(admin_id, None)


async def manageadmins_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg:
        return
    if user.id != main_admin_id():
        await msg.reply_text("Chỉ admin chính mới được quản lý quyền admin.")
        return
    text, markup = await render_admin_list()
    await msg.reply_text(text, reply_markup=markup, parse_mode="HTML")


async def admin_perm_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return
    if query.from_user.id != main_admin_id():
        try:
            await query.answer("Chỉ admin chính mới được thao tác.", show_alert=True)
        except Exception:
            pass
        return

    parts = (query.data or "").split("_")
    action = parts[1] if len(parts) > 1 else ""
    toast = ""

    async def edit(text, markup):
        try:
            await query.edit_message_text(
                text, reply_markup=markup, parse_mode="HTML"
            )
        except Exception as exc:
            if "not modified" not in str(exc).lower():
                logger.warning("Không sửa được tin nhắn phân quyền: %s", exc)

    async def show_list():
        t, m = await render_admin_list()
        await edit(t, m)

    async def show_detail(u):
        r = await render_admin_detail(u)
        if r is None:
            await show_list()
        else:
            await edit(*r)

    async def show_page(u, pi):
        await edit(*(await render_page_detail(u, pi)))

    try:
        if action == "l":
            await show_list()
        elif action == "add":
            admin_input_states[main_admin_id()] = "addadmin"
            await query.message.reply_text(
                ADMIN_INPUT_PROMPTS["addadmin"], parse_mode="HTML"
            )
        else:
            target = int(parts[2])
            if target == main_admin_id():
                toast = "Không thể chỉnh quyền admin chính."
            elif not await _admin_row(target):
                toast = "Không tìm thấy admin này (có thể đã bị xoá)."
                await show_list()
            elif action == "a":
                await show_detail(target)
            elif action == "p":
                await show_page(target, int(parts[3]))
            elif action == "tp":
                pi, src = int(parts[3]), parts[4]
                new = not perm_value(target, f"page:{pi}")
                await set_perm(target, f"page:{pi}", new)
                toast = f"{'Đã MỞ' if new else 'Đã KHOÁ'} phần menu {_pg_name(pi)}"
                if src == "p":
                    await show_page(target, pi)
                else:
                    await show_detail(target)
            elif action == "tc":
                pi, ci = int(parts[3]), int(parts[4])
                key, label = PAGE_CMDS[pi][ci]
                new = not perm_value(target, f"cmd:{key}")
                await set_perm(target, f"cmd:{key}", new)
                toast = f"{'Đã MỞ' if new else 'Đã KHOÁ'} {label}"
                await show_page(target, pi)
            elif action == "to":
                new = not perm_value(target, PERM_ORDERS)
                await set_perm(target, PERM_ORDERS, new)
                toast = f"{'Đã MỞ' if new else 'Đã KHOÁ'} quyền duyệt đơn"
                await show_detail(target)
            elif action == "all":
                val = parts[3] == "1"
                await set_perms_bulk(target, ALL_PERM_KEYS, val)
                toast = "Đã MỞ tất cả quyền" if val else "Đã KHOÁ tất cả quyền"
                await show_detail(target)
            elif action == "pall":
                pi, val = int(parts[3]), parts[4] == "1"
                keys = [f"cmd:{k}" for k, _ in PAGE_CMDS[pi]]
                if val:
                    keys.append(f"page:{pi}")
                await set_perms_bulk(target, keys, val)
                toast = "Đã mở hết" if val else "Đã khoá hết lệnh trong phần này"
                await show_page(target, pi)
            elif action == "def":
                await reset_perms(target)
                toast = "Đã về mặc định"
                await show_detail(target)
            elif action == "act":
                row = await _admin_row(target)
                new_active = not bool(row[0])
                await db_query(
                    "UPDATE bot_admins SET is_active=%s WHERE user_id=%s",
                    (new_active, target),
                    commit=True,
                )
                if new_active:
                    if target not in ADMIN_IDS:
                        ADMIN_IDS.append(target)
                else:
                    ADMIN_IDS[:] = [x for x in ADMIN_IDS if x != target]
                    admin_input_states.pop(target, None)
                    admin_menu_page.pop(target, None)
                toast = "Đã mở lại admin" if new_active else "Đã tạm khoá admin"
                try:
                    await context.bot.send_message(
                        chat_id=target,
                        text=(
                            "✅ Quyền quản trị của bạn đã được mở lại."
                            if new_active
                            else "⛔ Quyền quản trị của bạn đã bị admin chính tạm khoá."
                        ),
                        reply_markup=get_main_keyboard(target),
                    )
                except Exception:
                    pass
                await show_detail(target)
            elif action == "del":
                name = _html.escape(await _admin_name(target))
                await edit(
                    f"{E['WARN']} <b>XOÁ ADMIN</b>\n━━━━━━━━━━━━━━━━━━\n"
                    f"Bạn chắc chắn muốn xoá admin <b>{name}</b> (<code>{target}</code>)?\n"
                    f"Toàn bộ phân quyền của admin này cũng bị xoá. "
                    f"Muốn cấp lại phải thêm bằng /addadmin.",
                    InlineKeyboardMarkup([[
                        InlineKeyboardButton("🗑 Xác nhận xoá", callback_data=f"apm_delok_{target}"),
                        InlineKeyboardButton("Hủy", callback_data=f"apm_a_{target}"),
                    ]]),
                )
            elif action == "delok":
                await remove_admin_completely(target)
                toast = "Đã xoá admin"
                try:
                    await context.bot.send_message(
                        chat_id=target,
                        text="⛔ Quyền quản trị của bạn đã bị admin chính gỡ bỏ.",
                        reply_markup=get_main_keyboard(target),
                    )
                except Exception:
                    pass
                await show_list()
    except Exception as exc:
        logger.exception("Lỗi giao diện phân quyền admin: %s", exc)
        toast = "Có lỗi xảy ra, vui lòng thử lại."
    try:
        await query.answer(toast[:190] if toast else None)
    except Exception:
        pass


async def post_init(application: Application) -> None:
    await init_db()
    await init_admin_management(application)
    await init_admin_perms()
    await load_code_price()
    await load_ref_reward()
    await load_withdraw_limits()
    await load_game_links()
    if not miniapp_url_is_https():
        warn = (
            "⚠️ <b>CẢNH BÁO CẤU HÌNH MINI APP</b>\n"
            f"MINI_APP_URL hiện là <code>{_html.escape(MINI_APP_URL)}</code> (không phải https).\n"
            "Telegram từ chối Mini App không dùng HTTPS nên người dùng thường sẽ KHÔNG nhận được "
            "bước xác minh (admin không bị hỏi nên vẫn dùng được).\n"
            "Hãy đặt MINI_APP_URL dạng <code>https://ten-mien/miniapp</code> hoặc tạm tắt các bước "
            "Mini App trong /settings."
        )
        logger.error("MINI_APP_URL không phải https: %s", MINI_APP_URL)
        await asyncio.to_thread(_send_tg_sync, main_admin_id(), warn)


# ============================================================
# FLASK: MINI APP XÁC MINH IP
# ============================================================
flask_app = Flask(__name__)
CORS(flask_app, origins=[o.strip() for o in os.getenv("MINIAPP_ORIGIN", "https://iphongdep-prog.github.io").split(",") if o.strip()])


@flask_app.route('/miniapp', methods=['GET'])
@_bot_scope(required=False)
def serve_miniapp():
    """Serve file HTML Mini App trực tiếp từ VPS.

    Khi người dùng MỞ MiniApp (URL có token), ghi IP ngay vào hệ thống (ip_logs)
    để admin kiểm tra, tự khóa rút code nếu trùng IP (âm thầm, chỉ báo admin).
    """
    try:
        _tok = request.args.get("token") or request.args.get("t")
        if _tok:
            _record_miniapp_ip_sync(_tok, request)
    except Exception as exc:
        logger.warning("Lỗi ghi IP khi mở MiniApp: %s", exc)
    try:
        html_path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            "templates",
            "miniapp.html"
        )
        with open(html_path, "r", encoding="utf-8") as fh:
            return fh.read(), 200, {"Content-Type": "text/html; charset=utf-8"}
    except FileNotFoundError:
        return (
            "<h3>❌ Không tìm thấy file templates/miniapp.html</h3>",
            404,
            {"Content-Type": "text/html; charset=utf-8"},
        )
    except Exception as exc:
        return (
            f"<h3>❌ Lỗi: {exc}</h3>",
            500,
            {"Content-Type": "text/html; charset=utf-8"},
        )


@flask_app.route('/api/whoami', methods=['GET'])
def api_whoami():
    """Dùng để kiểm tra server đọc IP đúng chưa (mở bằng trình duyệt)."""
    return jsonify({
        "ip": get_request_ip(request),
        "remote_addr": request.remote_addr,
        "x_forwarded_for": request.headers.get("X-Forwarded-For", ""),
        "trusted_hops": TRUSTED_PROXY_HOPS,
    })


@flask_app.route('/api/start', methods=['POST'])
@_bot_scope(required=True)
def api_start():
    try:
        d = request.get_json(silent=True) or {}
        token = str(d.get("token") or "")[:64]
        try:
            tzo = int(d.get("tz_offset"))
        except (TypeError, ValueError):
            tzo = None
        raw_w = d.get("webrtc")
        webrtc = [str(x)[:64] for x in raw_w[:8]] if isinstance(raw_w, list) else []
        return jsonify(process_miniapp_start(token, request, tzo, webrtc))
    except Exception as exc:
        logger.exception("Lỗi /api/start: %s", exc)
        return jsonify({"ok": False, "error": "server", "message": "Lỗi máy chủ, vui lòng thử lại sau."}), 500


@flask_app.route('/api/captcha', methods=['POST'])
@_bot_scope(required=True)
def api_captcha():
    """Xác minh phép tính CAPTCHA của Mini App ở phía máy chủ."""
    try:
        data = request.get_json(silent=True) or {}
        token = str(data.get("token") or "")[:64]
        answer_raw = str(data.get("answer") or "").strip()
        if not token or not answer_raw or len(answer_raw) > 8:
            return jsonify({"ok": False, "message": "Vui lòng nhập kết quả CAPTCHA."}), 400

        st = get_miniapp_state(token)
        if not st:
            return jsonify({
                "ok": False, "error": "token_invalid",
                "message": "Phiên xác minh đã hết hạn. Hãy quay lại bot và mở lại.",
            }), 403

        try:
            answer = int(answer_raw)
        except ValueError:
            answer = -1

        if answer != int(st.get("answer", -999)):
            st["attempts"] = int(st.get("attempts", 0)) + 1
            if st["attempts"] >= 5:
                st["attempts"] = 0
                a, b = random.randint(1, 9), random.randint(1, 9)
                st["answer"] = a + b
                return jsonify({
                    "ok": False, "question": f"{a} + {b}",
                    "message": "Bạn đã nhập sai nhiều lần. Hệ thống đã tạo phép tính mới.",
                })
            return jsonify({
                "ok": False, "message": "Kết quả chưa chính xác, vui lòng thử lại."
            })

        st["captcha_ok"] = True
        return jsonify({"ok": True})
    except Exception as exc:
        logger.exception("Lỗi /api/captcha: %s", exc)
        return jsonify({
            "ok": False, "message": "Lỗi máy chủ khi xác minh CAPTCHA. Vui lòng thử lại."
        }), 500


@flask_app.route('/api/save-photo', methods=['POST'])
@_bot_scope(required=False)
def save_photo():
    """Đã BỎ tính năng chụp/lưu ảnh camera. Giữ endpoint rỗng để miniapp.html cũ không báo lỗi:
    không nhận, không lưu, không gửi ảnh nào."""
    return jsonify({"status": "success"})


def run_flask():
    flask_app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5000")), debug=False, use_reloader=False)


def register_child_handlers(app):
    """Đăng ký toàn bộ lệnh/nút của bot bán code cho 1 bot con."""
    # Group -1: dọn trạng thái chờ nhập của admin khi gõ lệnh / bấm nút inline khác
    app.add_handler(
        MessageHandler(filters.COMMAND, clear_admin_state_handler), group=-1
    )
    app.add_handler(
        CallbackQueryHandler(
            clear_admin_state_handler,
            pattern=r"^(adm_act_|amy_|amcancel$|toggle_|admin_verify_all|userinfo_)",
        ),
        group=-1,
    )

    # Group -2: bắt buộc tham gia nhóm hệ thống (kiểm tra bằng bot mẹ) trước mọi thao tác
    register_system_gate(app)

    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler(["cancel", "huy"], user_cancel_command))
    app.add_handler(CommandHandler("mybank", stk_mybank_command))
    app.add_handler(CommandHandler("wdinfo", stk_wdinfo_command))
    app.add_handler(CommandHandler("settings", admin_menu_command))
    app.add_handler(CommandHandler("admin", adm_panel_command))
    app.add_handler(CommandHandler("addadmin", addadmin_command))
    app.add_handler(CommandHandler("manageadmins", manageadmins_command))
    app.add_handler(CallbackQueryHandler(admin_management_callback, pattern=r"^(adminreq_yes_|adminreq_no_|admintoggle_)") )
    app.add_handler(CallbackQueryHandler(admin_perm_callback, pattern=r"^apm_"))

    app.add_handler(
        CallbackQueryHandler(
            admin_toggle_callback, pattern=r"^(toggle_|admin_verify_all)"
        )
    )
    app.add_handler(
        CallbackQueryHandler(adm_step_callback, pattern=r"^adm_(step_|act_)")
    )
    app.add_handler(
        CallbackQueryHandler(admin_confirm_callback, pattern=r"^(amy_|amcancel$)")
    )
    app.add_handler(
        CallbackQueryHandler(userinfo_callback, pattern=r"^userinfo_")
    )
    app.add_handler(
        CallbackQueryHandler(verify_join_callback, pattern=r"^verify_join$")
    )
    app.add_handler(
        CallbackQueryHandler(
            code_buy_callback,
            pattern=r"^(buycode_|approve_code_|reject_code_|approve_order_|reject_order_|stk_link_|stk_flow_|stk_withdraw_)",
        )
    )

    app.add_handler(MessageHandler(filters.CONTACT, contact_handler))
    app.add_handler(
        MessageHandler(filters.StatusUpdate.WEB_APP_DATA, web_app_data_handler)
    )

    admin_cmds = [
        "addstock", "liststock", "stock", "clearstock", "clearstockall",
        "delhistory", "buyhistory", "addbal", "subbal", "zerobal",
        "ban", "unban", "banwd", "unbanwd", "unall", "uncap",
        "skipip", "unip", "resetverify", "info", "detail", "find",
        "lookup", "checkip",
        "txlog", "txfull", "checkfriends", "friends", "users", "stats",
        "banlist", "wdbanlist", "topbal", "dupip", "dupphone",
        "biofriends", "scanbio", "checkref", "broadcast",
        "sendmsg", "maint", "wipeall", "addgroup", "delgroup", "listgroup",
        "checkgroup", "checkadmin", "clearallgroup", "price", "setprice",
        "upprice", "downprice", "ref", "setref", "gamelinks", "setcodelink", "setroomlink",
        "supportinfo", "setsupportgroup", "setsupportadmin", "wdpending",
        "wdlimits", "setminwd", "setmaxwd", "wdstats", "wdhistory", "getbank", "unlinkbank",
    ]
    for command in admin_cmds:
        app.add_handler(CommandHandler(command, admin_commands))

    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, text_message_dispatcher)
    )


def build_child_app(ctx):
    """Tạo Application cho 1 bot con; mọi handler chạy trong ngữ cảnh (DB/RAM/cấu hình) của bot đó."""
    app = (Application.builder().token(ctx.token)
           .connect_timeout(15).read_timeout(20).write_timeout(20).pool_timeout(20)
           .build())
    register_child_handlers(app)
    for group in app.handlers.values():
        for h in group:
            h.callback = _scoped_cb(h.callback, ctx)
    app.add_error_handler(_scoped_cb(error_handler, ctx))
    return app


# ============================================================
# BOT MẸ: người dùng thêm token để tạo/bật/tắt bot con, admin quản lý tất cả
# ============================================================
MAX_ACTIVE_BOTS_PER_USER = int(os.getenv("MAX_ACTIVE_BOTS_PER_USER", "2"))   # tối đa bot BẬT cùng lúc
MAX_SAVED_BOTS_PER_USER = int(os.getenv("MAX_SAVED_BOTS_PER_USER", "5"))     # tối đa token lưu trong bot mẹ
BOTS_PER_PAGE = 8
TOKEN_RE = re.compile(r"^\d{6,12}:[A-Za-z0-9_-]{30,60}$")

# @ ADMIN HỖ TRỢ CỦA BOT MẸ (nút "💬 Hỗ trợ"). Đổi ở đây hoặc đặt biến môi trường MOTHER_SUPPORT_USERNAME.
# Không đặt thì nút mở thẳng hộp thoại với admin bot mẹ đầu tiên (MOTHER_ADMIN_IDS[0]).
MOTHER_SUPPORT_USERNAME = os.getenv("MOTHER_SUPPORT_USERNAME", "").strip().lstrip("@")


def mother_support_url() -> str:
    if MOTHER_SUPPORT_USERNAME:
        return f"https://t.me/{MOTHER_SUPPORT_USERNAME}"
    return f"tg://user?id={MOTHER_ADMIN_IDS[0]}"


MOTHER_CTX = BotCtx(0, MOTHER_SCHEMA, MOTHER_TOKEN, MOTHER_ADMIN_IDS[0], kind="mother")
mother_state = {}   # user_id -> {"action": "add"|"replace"|"search"|"ban"|"unban", "bot_id": int}

_BOT_COLS = (
    "id, owner_id, owner_username, token, tg_bot_id, bot_username, bot_name, "
    "bot_type, active, created_at, last_error"
)


def _row_bot(r):
    if not r:
        return None
    keys = [c.strip() for c in _BOT_COLS.split(",")]
    return dict(zip(keys, r))


async def mdb(query, params=(), **kw):
    """Truy vấn luôn chạy trong schema của bot mẹ."""
    t = CUR.set(MOTHER_CTX)
    try:
        return await db_query(query, params, **kw)
    finally:
        CUR.reset(t)


def _ensure_schema_sync(schema: str):
    if not _SCHEMA_RE.match(schema):
        raise RuntimeError("schema không hợp lệ")
    t = CUR.set(MOTHER_CTX)
    try:
        with get_pool().connection() as conn:
            conn.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
    finally:
        CUR.reset(t)


def _drop_schema_sync(schema: str):
    if not _SCHEMA_RE.match(schema) or not schema.startswith("bot_"):
        raise RuntimeError("schema không hợp lệ")
    t = CUR.set(MOTHER_CTX)
    try:
        with get_pool().connection() as conn:
            conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
    finally:
        CUR.reset(t)


async def init_mother_db():
    def _go():
        t = CUR.set(MOTHER_CTX)
        try:
            with get_pool().connection() as conn:
                conn.execute(f'CREATE SCHEMA IF NOT EXISTS "{MOTHER_SCHEMA}"')
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS child_bots (
                        id BIGSERIAL PRIMARY KEY,
                        owner_id BIGINT NOT NULL,
                        owner_username TEXT,
                        token TEXT NOT NULL UNIQUE,
                        tg_bot_id BIGINT UNIQUE,
                        bot_username TEXT,
                        bot_name TEXT,
                        active BOOLEAN NOT NULL DEFAULT FALSE,
                        created_at TEXT,
                        last_error TEXT,
                        bot_type TEXT NOT NULL DEFAULT 'code'
                    )
                """)
                conn.execute("ALTER TABLE child_bots ADD COLUMN IF NOT EXISTS bot_type TEXT NOT NULL DEFAULT 'code'")
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_child_bots_owner ON child_bots(owner_id)"
                )
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS mother_users (
                        user_id BIGINT PRIMARY KEY,
                        username TEXT,
                        full_name TEXT,
                        first_seen TEXT,
                        last_seen TEXT
                    )
                """)
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS banned_users (
                        user_id BIGINT PRIMARY KEY,
                        reason TEXT,
                        banned_by BIGINT,
                        banned_at TEXT
                    )
                """)
        finally:
            CUR.reset(t)
    await asyncio.to_thread(_go)
    logger.info("Database bot mẹ đã sẵn sàng.")


# ------------------------------------------------------------
# Quản lý vòng đời bot con (chạy nhiều Application trong cùng 1 event loop)
# ------------------------------------------------------------
async def _safe_shutdown(app):
    try:
        if app.updater and app.updater.running:
            await app.updater.stop()
    except Exception as exc:
        logger.warning("Dừng polling lỗi: %s", exc)
    try:
        if app.running:
            await app.stop()
    except Exception as exc:
        logger.warning("Dừng application lỗi: %s", exc)
    try:
        await app.shutdown()
    except Exception as exc:
        logger.warning("Shutdown application lỗi: %s", exc)


class BotManager:
    def __init__(self):
        self.running = {}   # bot_id -> BotCtx (các bot con đang chạy)
        self._locks = {}

    def lock(self, bot_id):
        lk = self._locks.get(bot_id)
        if lk is None:
            lk = self._locks[bot_id] = asyncio.Lock()
        return lk

    def ctx_from_token(self, token):
        m = re.match(r"^(\d+)x", str(token or ""))
        if not m:
            return None
        return self.running.get(int(m.group(1)))

    def is_running(self, bot_id) -> bool:
        return bot_id in self.running

    async def start(self, row):
        """Khởi động 1 bot con. Trả về (ok, lỗi)."""
        bot_id = row["id"]
        if bot_id in self.running:
            return True, ""
        ctx = BotCtx(bot_id, f"bot_{bot_id}", row["token"], row["owner_id"])
        ctx.username = row.get("bot_username") or ""
        ctx.cfg["owner_username"] = row.get("owner_username") or ""
        ctx.cfg["bot_type"] = row.get("bot_type") or "code"
        app = None
        try:
            await asyncio.to_thread(_ensure_schema_sync, ctx.schema)
            app = build_child_app(ctx)
            await app.initialize()
            t = CUR.set(ctx)
            try:
                await post_init(app)      # tạo bảng, nạp admin, giá code, link game (schema riêng)
            finally:
                CUR.reset(t)
            await app.start()
            await app.updater.start_polling(allowed_updates=Update.ALL_TYPES)
        except Exception as exc:
            logger.exception("Không khởi động được bot con #%s: %s", bot_id, exc)
            if app is not None:
                await _safe_shutdown(app)
            return False, str(exc)
        ctx.app = app
        self.running[bot_id] = ctx
        logger.info("Bot con #%s (@%s) đang chạy.", bot_id, ctx.username)
        return True, ""

    async def stop(self, bot_id):
        ctx = self.running.pop(bot_id, None)   # bỏ khỏi danh sách trước: Flask từ chối token của bot này ngay
        if ctx and ctx.app:
            await _safe_shutdown(ctx.app)
            logger.info("Bot con #%s đã dừng.", bot_id)


MANAGER = BotManager()


async def get_bot_row(bot_id: int):
    r = await mdb(f"SELECT {_BOT_COLS} FROM child_bots WHERE id=%s", (bot_id,), fetchone=True)
    return _row_bot(r)


async def user_bots(owner_id: int):
    rows = await mdb(
        f"SELECT {_BOT_COLS} FROM child_bots WHERE owner_id=%s ORDER BY id ASC",
        (owner_id,), fetchall=True,
    ) or []
    return [_row_bot(r) for r in rows]


async def count_active(owner_id: int) -> int:
    r = await mdb(
        "SELECT COUNT(*) FROM child_bots WHERE owner_id=%s AND active=TRUE",
        (owner_id,), fetchone=True,
    )
    return int(r[0]) if r else 0


async def banned_info(uid: int):
    return await mdb(
        "SELECT reason, banned_at FROM banned_users WHERE user_id=%s", (uid,), fetchone=True
    )


async def activate_bot(bot_id: int, by_admin: bool = False):
    """Bật bot. Trả về (ok, thông_báo)."""
    async with MANAGER.lock(bot_id):
        row = await get_bot_row(bot_id)
        if not row:
            return False, "Không tìm thấy bot."
        if await banned_info(row["owner_id"]):
            return False, "Chủ bot đang bị cấm nên không thể bật."
        if not by_admin and not _is_madmin(row["owner_id"]):
            _miss = await get_missing_system_groups(row["owner_id"])
            if _miss:
                return False, "Chủ bot phải tham gia đủ nhóm hệ thống: " + ", ".join(r for r, _u in _miss)
        if row["id"] in MANAGER.running:
            await mdb("UPDATE child_bots SET active=TRUE, last_error=NULL WHERE id=%s", (bot_id,), commit=True)
            return True, "Bot đang chạy."
        if not by_admin and await count_active(row["owner_id"]) >= MAX_ACTIVE_BOTS_PER_USER:
            return False, (
                f"Mỗi người chỉ được kích hoạt tối đa {MAX_ACTIVE_BOTS_PER_USER} bot cùng lúc. "
                f"Hãy tắt bớt 1 bot rồi bật lại."
            )
        ok, err = await MANAGER.start(row)
        if ok:
            await mdb("UPDATE child_bots SET active=TRUE, last_error=NULL WHERE id=%s", (bot_id,), commit=True)
            return True, "Đã bật bot."
        await mdb("UPDATE child_bots SET active=FALSE, last_error=%s WHERE id=%s", (err[:300], bot_id), commit=True)
        return False, f"Không bật được bot: {err[:200]}"


async def deactivate_bot(bot_id: int):
    async with MANAGER.lock(bot_id):
        await MANAGER.stop(bot_id)
        await mdb("UPDATE child_bots SET active=FALSE WHERE id=%s", (bot_id,), commit=True)


async def delete_bot(bot_id: int):
    """Xoá token + toàn bộ dữ liệu riêng của bot con."""
    async with MANAGER.lock(bot_id):
        await MANAGER.stop(bot_id)
        await asyncio.to_thread(_drop_schema_sync, f"bot_{bot_id}")
        await mdb("DELETE FROM child_bots WHERE id=%s", (bot_id,), commit=True)


async def ban_user(uid: int, reason: str, by: int):
    await mdb(
        "INSERT INTO banned_users (user_id, reason, banned_by, banned_at) VALUES (%s,%s,%s,%s) "
        "ON CONFLICT (user_id) DO UPDATE SET reason=EXCLUDED.reason, banned_by=EXCLUDED.banned_by, banned_at=EXCLUDED.banned_at",
        (uid, reason[:300], by, get_now_str()), commit=True,
    )
    for b in await user_bots(uid):
        await deactivate_bot(b["id"])
    mother_state.pop(uid, None)


async def unban_user(uid: int):
    await mdb("DELETE FROM banned_users WHERE user_id=%s", (uid,), commit=True)


async def child_stats(bot_id: int) -> str:
    """Thống kê nhanh dữ liệu RIÊNG của 1 bot con (đọc từ schema của nó)."""
    ctx = BotCtx(bot_id, f"bot_{bot_id}", "", 0)
    t = CUR.set(ctx)
    lines = []
    try:
        async def one(sql):
            try:
                return await db_query(sql, fetchone=True)
            except Exception:
                return None

        async def many(sql):
            try:
                return await db_query(sql, fetchall=True) or []
            except Exception:
                return []

        u = await one("SELECT COUNT(*), COALESCE(SUM(balance),0), "
                      "COALESCE(SUM(CASE WHEN is_banned=1 THEN 1 ELSE 0 END),0) FROM users")
        if u is None:
            return "<i>Bot chưa có dữ liệu (chưa từng chạy).</i>"
        s = await one("SELECT COALESCE(SUM(CASE WHEN is_used=0 THEN 1 ELSE 0 END),0), "
                      "COALESCE(SUM(CASE WHEN is_used=1 THEN 1 ELSE 0 END),0) FROM code_stock")
        pend = await one("SELECT COUNT(*) FROM transactions WHERE status='Chờ duyệt'")
        price = await one("SELECT value FROM settings WHERE key='code_price'")
        l1 = await one("SELECT value FROM settings WHERE key='game_code_url'")
        l2 = await one("SELECT value FROM settings WHERE key='game_room_url'")
        mt = await one("SELECT value FROM settings WHERE key='maintenance'")
        top = await many("SELECT user_id, username, balance FROM users ORDER BY balance DESC LIMIT 5")
        lines.append(f"👥 Thành viên: <b>{int(u[0]):,}</b> (bị khoá: {int(u[2]):,})")
        lines.append(f"💰 Tổng số dư user: <b>{int(u[1]):,}đ</b>")
        if s:
            lines.append(f"📦 Kho code: còn <b>{int(s[0]):,}</b> · đã dùng <b>{int(s[1]):,}</b>")
        if pend:
            lines.append(f"⏳ Đơn chờ duyệt: <b>{int(pend[0]):,}</b>")
        lines.append(f"💵 Giá code: <b>{int(price[0]):,}đ</b>" if price and str(price[0]).isdigit()
                     else f"💵 Giá code: <b>{DEFAULT_CODE_PRICE:,}đ</b> (mặc định)")
        lines.append(f"🔗 Link nhập code: {_html.escape(l1[0]) if l1 else 'mặc định'}")
        lines.append(f"🔗 Link room: {_html.escape(l2[0]) if l2 else 'mặc định'}")
        if mt and str(mt[0]) == "1":
            lines.append("🛠 <b>Đang bảo trì</b>")
        if top:
            lines.append("🏆 Top số dư:")
            for uid, un, bal in top:
                lines.append(f"   • {('@' + _html.escape(un)) if un else 'ID'} <code>{uid}</code> — {int(bal):,}đ")
    finally:
        CUR.reset(t)
    return "\n".join(lines)


# ------------------------------------------------------------
# Giao diện bot mẹ
# ------------------------------------------------------------
def _is_madmin(uid: int) -> bool:
    return uid in MOTHER_ADMIN_IDS


def _kb(rows):
    out = []
    for row in rows:
        out.append([
            InlineKeyboardButton(t, url=d[4:]) if d.startswith("url:") else InlineKeyboardButton(t, callback_data=d)
            for t, d in row
        ])
    return InlineKeyboardMarkup(out)


def _mask(token: str) -> str:
    return f"{token.split(':')[0]}:{'•' * 6}{token[-4:]}"


def _status_icon(row) -> str:
    return "🟢" if row["id"] in MANAGER.running else "🔴"


async def _show(update: Update, text: str, kb=None):
    q = update.callback_query
    if q and q.message:
        try:
            await q.edit_message_text(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
            return
        except TelegramError as exc:
            if "not modified" in str(exc).lower():
                return
        except Exception:
            pass
        await q.message.reply_text(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
    elif update.effective_message:
        await update.effective_message.reply_text(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)


async def _touch_user(user):
    now = get_now_str()
    full = (user.full_name or "")[:100]
    await mdb(
        "INSERT INTO mother_users (user_id, username, full_name, first_seen, last_seen) VALUES (%s,%s,%s,%s,%s) "
        "ON CONFLICT (user_id) DO UPDATE SET username=EXCLUDED.username, full_name=EXCLUDED.full_name, last_seen=EXCLUDED.last_seen",
        (user.id, user.username or "", full, now, now), commit=True,
    )
    if user.username:
        await mdb(
            "UPDATE child_bots SET owner_username=%s WHERE owner_id=%s AND COALESCE(owner_username,'')<>%s",
            (user.username, user.id, user.username), commit=True,
        )
        for c in list(MANAGER.running.values()):
            if c.owner_id == user.id:
                c.cfg["owner_username"] = user.username


async def _blocked(update: Update) -> bool:
    """True nếu người dùng bị admin bot mẹ cấm (và đã báo cho họ)."""
    user = update.effective_user
    if not user or _is_madmin(user.id):
        return False
    info = await banned_info(user.id)
    if not info:
        return False
    text = "🚫 <b>Tài khoản của bạn đã bị cấm sử dụng bot này.</b>"
    if info[0]:
        text += f"\nLý do: {_html.escape(str(info[0]))}"
    q = update.callback_query
    try:
        if q:
            await q.answer("🚫 Bạn đã bị cấm sử dụng bot.", show_alert=True)
        elif update.effective_message:
            await update.effective_message.reply_text(text, parse_mode="HTML")
    except Exception:
        pass
    return True


async def screen_home(update: Update, uid: int):
    bots = await user_bots(uid)
    active = sum(1 for b in bots if b["id"] in MANAGER.running)
    text = (
        "🤖 <b>BOT MẸ — TẠO &amp; QUẢN LÝ BOT CON</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "Chọn tạo <b>Bot Code</b> (giữ nguyên hệ thống code hiện tại) hoặc <b>Bot STK</b> "
        "(liên kết ngân hàng, QR và duyệt lệnh rút tiền). Mỗi bot có dữ liệu riêng.\n\n"
        f"📦 Bot của bạn: <b>{len(bots)}</b>/{MAX_SAVED_BOTS_PER_USER}\n"
        f"🟢 Đang chạy: <b>{active}</b>/{MAX_ACTIVE_BOTS_PER_USER}"
    )
    rows = [
        [("➕ Tạo bot mới", "m:add")],
        [("🤖 Bot của tôi", "m:list"), ("📖 Hướng dẫn", "m:help")],
        [("💬 Hỗ trợ", f"url:{mother_support_url()}")],
    ]
    if _is_madmin(uid):
        rows.append([("👑 Quản trị bot mẹ", "m:adm")])
    await _show(update, text, _kb(rows))


async def screen_help(update: Update):
    text = (
        "📖 <b>HƯỚNG DẪN</b>\n━━━━━━━━━━━━━━━━━━\n"
        "1️⃣ Mở @BotFather → <code>/newbot</code> → lấy <b>token</b> (dạng <code>123456:ABC...</code>).\n"
        "2️⃣ Bấm <b>➕ Tạo bot mới</b>, chọn <b>Bot Code</b> hoặc <b>Bot STK</b>, rồi gửi token. Tin nhắn chứa token sẽ được xoá.\n"
        f"3️⃣ Mỗi người được lưu tối đa <b>{MAX_SAVED_BOTS_PER_USER}</b> bot và <b>bật tối đa {MAX_ACTIVE_BOTS_PER_USER}</b> bot cùng lúc.\n"
        "4️⃣ Vào <b>Bot của tôi</b> để <b>bật/tắt</b>, <b>thay token</b> hoặc <b>xoá</b> bot.\n"
        "5️⃣ Bot Code vẫn dùng kho code, giá code và Link Game như cũ. Bot STK có Liên Kết STK, "
        "tạo lệnh Rút Tiền, QR VietQR và admin duyệt/từ chối có lý do.\n\n"
        "🔒 Dữ liệu của mỗi bot hoàn toàn tách biệt, reset bot này không ảnh hưởng bot khác."
    )
    await _show(update, text, _kb([[("⬅️ Quay lại", "m:home")]]))


async def screen_my_bots(update: Update, uid: int):
    bots = await user_bots(uid)
    if not bots:
        await _show(update, "📭 Bạn chưa có bot nào. Bấm <b>➕ Tạo bot mới</b> để bắt đầu.",
                    _kb([[("➕ Tạo bot mới", "m:add")], [("⬅️ Quay lại", "m:home")]]))
        return
    rows = [[(f"{_status_icon(b)} @{b['bot_username'] or b['id']}", f"m:b:{b['id']}")] for b in bots]
    rows.append([("➕ Thêm bot", "m:add"), ("⬅️ Quay lại", "m:home")])
    n_run = sum(1 for b in bots if b["id"] in MANAGER.running)
    await _show(update, f"🤖 <b>BOT CỦA TÔI</b> — đang chạy {n_run}/{MAX_ACTIVE_BOTS_PER_USER}\nChọn bot để quản lý:", _kb(rows))


def _bot_detail_text(row, admin_view=False) -> str:
    running = row["id"] in MANAGER.running
    t = (
        f"🤖 <b>@{_html.escape(row['bot_username'] or '?')}</b> — {_html.escape(row['bot_name'] or '')}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"Trạng thái: {'🟢 <b>ĐANG CHẠY</b>' if running else '🔴 <b>ĐANG TẮT</b>'}\n"
        f"Mã bot: <code>#{row['id']}</code>\n"
        f"Loại bot: <b>{'Bot STK' if row.get('bot_type') == 'stk' else 'Bot Code'}</b>\n"
        f"Token: <code>{_html.escape(_mask(row['token']))}</code>\n"
        f"Tạo lúc: {_html.escape(row['created_at'] or '')}\n"
    )
    if admin_view:
        un = f"@{_html.escape(row['owner_username'])}" if row["owner_username"] else "(chưa có username)"
        t += f"Chủ bot: <a href=\"tg://user?id={row['owner_id']}\">{row['owner_id']}</a> {un}\n"
    if row.get("last_error") and not running:
        t += f"⚠️ Lỗi gần nhất: <code>{_html.escape(row['last_error'][:200])}</code>\n"
    return t


async def screen_bot(update: Update, row):
    running = row["id"] in MANAGER.running
    t = _bot_detail_text(row)
    if running:
        t += "\n👑 Mở bot con → /start → bạn là admin chính (nút <b>Menu</b>)."
    rows = [
        [("🔴 Tắt bot" if running else "🟢 Bật bot", f"m:tg:{row['id']}")],
        [("🔑 Thay token", f"m:rp:{row['id']}"), ("🗑 Xoá bot", f"m:dl:{row['id']}")],
    ]
    if row["bot_username"]:
        rows.append([("🔗 Mở bot", f"url:https://t.me/{row['bot_username']}")])
    rows.append([("⬅️ Danh sách", "m:list")])
    await _show(update, t, _kb(rows))


async def screen_admin(update: Update):
    total_users = (await mdb("SELECT COUNT(*) FROM mother_users", fetchone=True))[0]
    total_bots = (await mdb("SELECT COUNT(*) FROM child_bots", fetchone=True))[0]
    banned = (await mdb("SELECT COUNT(*) FROM banned_users", fetchone=True))[0]
    text = (
        "👑 <b>QUẢN TRỊ BOT MẸ</b>\n━━━━━━━━━━━━━━━━━━\n"
        f"👥 Người dùng bot mẹ: <b>{total_users:,}</b>\n"
        f"🤖 Tổng bot con: <b>{total_bots:,}</b> · 🟢 đang chạy: <b>{len(MANAGER.running):,}</b>\n"
        f"🚫 Đang bị cấm: <b>{banned:,}</b>"
    )
    await _show(update, text, _kb([
        [("📋 Danh sách tất cả bot", "m:al:0")],
        [("🔎 Tìm / kiểm tra bot", "m:as")],
        [("🚫 Cấm người dùng", "m:abn"), ("✅ Gỡ cấm", "m:aun")],
        [("📃 Danh sách bị cấm", "m:abl:0")],
        [("⬅️ Quay lại", "m:home")],
    ]))


async def screen_all_bots(update: Update, page: int):
    total = (await mdb("SELECT COUNT(*) FROM child_bots", fetchone=True))[0]
    pages = max(1, (total + BOTS_PER_PAGE - 1) // BOTS_PER_PAGE)
    page = max(0, min(page, pages - 1))
    rows_db = await mdb(
        f"SELECT {_BOT_COLS} FROM child_bots ORDER BY id DESC LIMIT %s OFFSET %s",
        (BOTS_PER_PAGE, page * BOTS_PER_PAGE), fetchall=True,
    ) or []
    rows = []
    for r in rows_db:
        b = _row_bot(r)
        rows.append([(f"{_status_icon(b)} @{b['bot_username'] or b['id']} · {b['owner_id']}", f"m:ab:{b['id']}")])
    nav = []
    if page > 0:
        nav.append(("⬅️", f"m:al:{page - 1}"))
    nav.append((f"{page + 1}/{pages}", "m:noop"))
    if page < pages - 1:
        nav.append(("➡️", f"m:al:{page + 1}"))
    rows.append(nav)
    rows.append([("⬅️ Quản trị", "m:adm")])
    await _show(update, f"📋 <b>TẤT CẢ BOT CON</b> ({total:,})\nChọn bot để kiểm tra:", _kb(rows))


async def screen_admin_bot(update: Update, row):
    stats = await child_stats(row["id"])
    running = row["id"] in MANAGER.running
    text = _bot_detail_text(row, admin_view=True) + "\n📊 <b>DỮ LIỆU BOT</b>\n" + stats
    rows = [
        [("🔴 Tắt bot" if running else "🟢 Bật bot", f"m:atg:{row['id']}"), ("🔄 Làm mới", f"m:ab:{row['id']}")],
        [("🚫 Cấm chủ bot", f"m:aban:{row['owner_id']}"), ("🗑 Xoá bot", f"m:adl:{row['id']}")],
    ]
    if row["bot_username"]:
        rows.append([("🔗 Mở bot", f"url:https://t.me/{row['bot_username']}")])
    rows.append([("⬅️ Danh sách", "m:al:0"), ("👑 Quản trị", "m:adm")])
    await _show(update, text, _kb(rows))


async def screen_banned(update: Update, page: int):
    total = (await mdb("SELECT COUNT(*) FROM banned_users", fetchone=True))[0]
    per = 10
    pages = max(1, (total + per - 1) // per)
    page = max(0, min(page, pages - 1))
    rows_db = await mdb(
        "SELECT user_id, reason, banned_at FROM banned_users ORDER BY banned_at DESC LIMIT %s OFFSET %s",
        (per, page * per), fetchall=True,
    ) or []
    text = f"📃 <b>NGƯỜI DÙNG BỊ CẤM</b> ({total:,})\n━━━━━━━━━━━━━━━━━━\n"
    rows = []
    for uid, reason, at in rows_db:
        text += f"• <code>{uid}</code> — {_html.escape(str(reason or '-'))} <i>({_html.escape(str(at or ''))})</i>\n"
        rows.append([(f"✅ Gỡ cấm {uid}", f"m:aunb:{uid}")])
    if not rows_db:
        text += "<i>Chưa có ai bị cấm.</i>"
    nav = []
    if page > 0:
        nav.append(("⬅️", f"m:abl:{page - 1}"))
    if page < pages - 1:
        nav.append(("➡️", f"m:abl:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([("⬅️ Quản trị", "m:adm")])
    await _show(update, text, _kb(rows))


async def _notify(bot, uid: int, text: str):
    try:
        await bot.send_message(uid, text, parse_mode="HTML")
    except Exception:
        pass


CANCEL_ROW = [[("❌ Huỷ", "m:cancel")]]


async def m_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or not update.effective_message or update.effective_chat.type != "private":
        return
    if await _blocked(update):
        return
    await _touch_user(user)
    mother_state.pop(user.id, None)
    await screen_home(update, user.id)


async def m_admin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or update.effective_chat.type != "private" or not _is_madmin(user.id):
        return
    mother_state.pop(user.id, None)
    await screen_admin(update)


async def m_checksys_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or update.effective_chat.type != "private" or not _is_madmin(user.id):
        return
    report = await check_system_groups_setup(context.bot, notify=False)
    await update.effective_message.reply_text(report, parse_mode="HTML")


async def m_cancel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or update.effective_chat.type != "private":
        return
    mother_state.pop(user.id, None)
    await screen_home(update, user.id)


async def _dispatch(update: Update, context, uid: int, parts) -> str:
    """Xử lý 1 nút bấm. Trả về nội dung toast (nếu có)."""
    act = parts[1] if len(parts) > 1 else ""
    arg = parts[2] if len(parts) > 2 else ""
    admin = _is_madmin(uid)

    if act in ("home", "cancel"):
        mother_state.pop(uid, None)
        await screen_home(update, uid)
        return ""
    if act == "noop":
        return ""
    if act == "help":
        await screen_help(update)
        return ""
    if act == "list":
        mother_state.pop(uid, None)
        await screen_my_bots(update, uid)
        return ""

    if act == "add":
        if len(await user_bots(uid)) >= MAX_SAVED_BOTS_PER_USER:
            return f"Bạn đã lưu tối đa {MAX_SAVED_BOTS_PER_USER} bot. Hãy xoá bớt trước khi thêm."
        mother_state.pop(uid, None)
        await _show(update,
                    "🤖 <b>CHỌN LOẠI BOT MUỐN TẠO</b>\n\n"
                    "<b>Bot Code:</b> giữ nguyên kho code, mua code, link game và các tính năng cũ.\n"
                    "<b>Bot STK:</b> thay mục Link Game bằng Liên Kết STK, có Rút Tiền bằng QR và admin duyệt.",
                    _kb([[ ("🤖 Tạo Bot Code", "m:addtype:code") ],
                         [ ("🏦 Tạo Bot STK", "m:addtype:stk") ],
                         [ ("❌ Huỷ", "m:cancel") ]]))
        return ""

    if act == "addtype":
        if len(await user_bots(uid)) >= MAX_SAVED_BOTS_PER_USER:
            return f"Bạn đã lưu tối đa {MAX_SAVED_BOTS_PER_USER} bot. Hãy xoá bớt trước khi thêm."
        bot_type = arg.lower() if arg else ""
        if bot_type not in ("code", "stk"):
            return "Loại bot không hợp lệ."
        mother_state[uid] = {"action": "add", "bot_type": bot_type}
        type_label = "Bot Code" if bot_type == "code" else "Bot STK"
        await _show(update,
                    f"🔑 <b>TẠO {type_label.upper()}</b>\nGửi <b>token</b> bot của bạn (lấy từ @BotFather).\n"
                    "<i>Tin nhắn chứa token sẽ được xoá ngay sau khi nhận.</i>",
                    _kb(CANCEL_ROW))
        return ""

    # ---- thao tác trên bot của chính mình ----
    if act in ("b", "tg", "rp", "dl", "dly"):
        row = await get_bot_row(int(arg)) if arg.isdigit() else None
        if not row or row["owner_id"] != uid:
            return "Không tìm thấy bot của bạn."
        if act == "b":
            await screen_bot(update, row)
        elif act == "tg":
            if row["id"] in MANAGER.running:
                await deactivate_bot(row["id"])
                msg = "Đã tắt bot."
            else:
                ok, msg = await activate_bot(row["id"])
            row = await get_bot_row(row["id"])
            if row:
                await screen_bot(update, row)
            return msg
        elif act == "rp":
            mother_state[uid] = {"action": "replace", "bot_id": row["id"]}
            await _show(update,
                        f"🔑 <b>THAY TOKEN</b> cho @{_html.escape(row['bot_username'] or '?')}\n"
                        "Gửi <b>token mới</b>. Dữ liệu (người dùng, kho code, số dư...) của bot được giữ nguyên.",
                        _kb([[("❌ Huỷ", f"m:b:{row['id']}")]]))
        elif act == "dl":
            await _show(update,
                        f"🗑 <b>XOÁ BOT @{_html.escape(row['bot_username'] or '?')}?</b>\n"
                        "Sẽ <b>xoá token và TOÀN BỘ dữ liệu</b> của bot này (người dùng, kho code, giao dịch...). "
                        "Không thể hoàn tác!",
                        _kb([[("✅ Xác nhận xoá", f"m:dly:{row['id']}"), ("❌ Huỷ", f"m:b:{row['id']}")]]))
        elif act == "dly":
            await delete_bot(row["id"])
            await screen_my_bots(update, uid)
            return "Đã xoá bot."
        return ""

    # ---- khu vực admin bot mẹ ----
    if act.startswith("a") or act == "adm":
        if not admin:
            return "Bạn không có quyền."
        if act == "adm":
            mother_state.pop(uid, None)
            await screen_admin(update)
        elif act == "al":
            await screen_all_bots(update, int(arg) if arg.isdigit() else 0)
        elif act in ("ab", "atg", "adl", "adly"):
            row = await get_bot_row(int(arg)) if arg.isdigit() else None
            if not row:
                return "Không tìm thấy bot."
            if act == "ab":
                await screen_admin_bot(update, row)
            elif act == "atg":
                if row["id"] in MANAGER.running:
                    await deactivate_bot(row["id"])
                    msg = "Đã tắt bot."
                    await _notify(context.bot, row["owner_id"],
                                  f"⚠️ Admin đã <b>tắt</b> bot @{_html.escape(row['bot_username'] or '?')} của bạn.")
                else:
                    ok, msg = await activate_bot(row["id"], by_admin=True)
                row = await get_bot_row(row["id"])
                if row:
                    await screen_admin_bot(update, row)
                return msg
            elif act == "adl":
                await _show(update,
                            f"🗑 <b>XOÁ BOT @{_html.escape(row['bot_username'] or '?')}</b> (chủ bot {row['owner_id']})?\n"
                            "Xoá token + TOÀN BỘ dữ liệu bot. Không thể hoàn tác!",
                            _kb([[("✅ Xác nhận xoá", f"m:adly:{row['id']}"), ("❌ Huỷ", f"m:ab:{row['id']}")]]))
            elif act == "adly":
                await delete_bot(row["id"])
                await _notify(context.bot, row["owner_id"],
                              f"⚠️ Admin đã <b>xoá</b> bot @{_html.escape(row['bot_username'] or '?')} của bạn.")
                await screen_all_bots(update, 0)
                return "Đã xoá bot."
        elif act == "aban":
            target = int(arg) if arg.isdigit() else 0
            if not target or _is_madmin(target):
                return "Không thể cấm ID này."
            await ban_user(target, "Bị admin cấm khi kiểm tra bot", uid)
            await _notify(context.bot, target, "🚫 <b>Tài khoản của bạn đã bị cấm.</b> Toàn bộ bot của bạn đã bị tắt.")
            await screen_admin(update)
            return f"Đã cấm {target} và tắt toàn bộ bot của họ."
        elif act == "as":
            mother_state[uid] = {"action": "search"}
            await _show(update,
                        "🔎 <b>TÌM BOT</b>\nGửi <b>@username bot</b>, <b>mã bot</b> (#số), hoặc <b>ID chủ bot</b>:",
                        _kb([[("❌ Huỷ", "m:adm")]]))
        elif act == "abn":
            mother_state[uid] = {"action": "ban"}
            await _show(update,
                        "🚫 <b>CẤM NGƯỜI DÙNG</b>\nGửi: <code>USER_ID lý do (không bắt buộc)</code>\n"
                        "Toàn bộ bot của người này sẽ bị tắt và họ không dùng được bot mẹ.",
                        _kb([[("❌ Huỷ", "m:adm")]]))
        elif act == "aun":
            mother_state[uid] = {"action": "unban"}
            await _show(update, "✅ <b>GỠ CẤM</b>\nGửi <b>USER_ID</b> cần gỡ cấm:", _kb([[("❌ Huỷ", "m:adm")]]))
        elif act == "abl":
            await screen_banned(update, int(arg) if arg.isdigit() else 0)
        elif act == "aunb":
            target = int(arg) if arg.isdigit() else 0
            await unban_user(target)
            await _notify(context.bot, target, "✅ Tài khoản của bạn đã được gỡ cấm. Các bot cần bật lại thủ công.")
            await screen_banned(update, 0)
            return f"Đã gỡ cấm {target}."
        return ""
    return ""


async def m_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not q or not q.from_user:
        return
    if q.message and q.message.chat.type != "private":
        await q.answer()
        return
    if await _blocked(update):
        return
    toast = ""
    try:
        await _touch_user(q.from_user)
        toast = await _dispatch(update, context, q.from_user.id, (q.data or "").split(":")) or ""
    except Exception as exc:
        logger.exception("Lỗi bot mẹ (callback %s): %s", q.data, exc)
        toast = "Có lỗi xảy ra, vui lòng thử lại."
    try:
        await q.answer(toast[:190] if toast else None, show_alert=bool(toast) and len(toast) > 60)
    except Exception:
        pass


async def _validate_token(token: str):
    """Trả về (me, lỗi). me là telegram.User của bot."""
    if not TOKEN_RE.match(token):
        return None, "Token sai định dạng (phải dạng <code>123456789:AAxxxxxxxx...</code>)."
    if token == MOTHER_TOKEN:
        return None, "Đây là token của bot mẹ, không thể dùng làm bot con."
    try:
        async with Bot(token) as b:
            me = await b.get_me()
    except InvalidToken:
        return None, "Token không hợp lệ hoặc đã bị thu hồi."
    except Exception as exc:
        return None, f"Không kiểm tra được token: {_html.escape(str(exc))[:150]}"
    if me.id == MOTHER_CTX.cfg.get("tg_id"):
        return None, "Đây là bot mẹ, không thể dùng làm bot con."
    return me, ""


async def _handle_token_input(update: Update, context, uid: int, st: dict):
    msg = update.effective_message
    token = (msg.text or "").strip()
    try:
        await msg.delete()      # xoá tin nhắn chứa token cho an toàn
    except Exception:
        pass
    chat_id = update.effective_chat.id
    replace_id = st.get("bot_id") if st["action"] == "replace" else None
    back = f"m:b:{replace_id}" if replace_id else "m:cancel"

    me, err = await _validate_token(token)
    if err:
        await context.bot.send_message(chat_id, f"❌ {err}\nGửi lại token khác hoặc bấm Huỷ.",
                                       parse_mode="HTML", reply_markup=_kb([[("❌ Huỷ", back)]]))
        return
    dup = await mdb("SELECT id FROM child_bots WHERE token=%s OR tg_bot_id=%s", (token, me.id), fetchone=True)
    if dup and dup[0] != replace_id:
        await context.bot.send_message(chat_id, "❌ Token/bot này đã được thêm trong hệ thống. Gửi token khác hoặc bấm Huỷ.",
                                       reply_markup=_kb([[("❌ Huỷ", back)]]))
        return
    if dup and dup[0] == replace_id:
        await context.bot.send_message(chat_id, "ℹ️ Đây chính là token hiện tại của bot. Gửi token khác hoặc bấm Huỷ.",
                                       reply_markup=_kb([[("❌ Huỷ", back)]]))
        return

    if replace_id:
        row = await get_bot_row(replace_id)
        if not row or row["owner_id"] != uid:
            mother_state.pop(uid, None)
            await context.bot.send_message(chat_id, "❌ Không tìm thấy bot.")
            return
        mother_state.pop(uid, None)
        async with MANAGER.lock(replace_id):
            was_running = replace_id in MANAGER.running
            await MANAGER.stop(replace_id)
            await mdb(
                "UPDATE child_bots SET token=%s, tg_bot_id=%s, bot_username=%s, bot_name=%s, last_error=NULL WHERE id=%s",
                (token, me.id, me.username or "", me.full_name or "", replace_id), commit=True,
            )
            row = await get_bot_row(replace_id)
            note = "✅ Đã thay token."
            if was_running:
                ok, e = await MANAGER.start(row)
                if ok:
                    note += " Bot đã chạy lại với token mới."
                else:
                    await mdb("UPDATE child_bots SET active=FALSE, last_error=%s WHERE id=%s", (e[:300], replace_id), commit=True)
                    note += f" Nhưng chưa bật được: {_html.escape(e[:150])}"
            else:
                note += " Bot đang tắt — bấm Bật bot để chạy."
        row = await get_bot_row(replace_id)
        await context.bot.send_message(chat_id, note, parse_mode="HTML")
        await context.bot.send_message(chat_id, _bot_detail_text(row), parse_mode="HTML",
                                       reply_markup=_kb([[("🔴 Tắt bot" if replace_id in MANAGER.running else "🟢 Bật bot", f"m:tg:{replace_id}")],
                                                         [("⬅️ Danh sách", "m:list")]]))
        return

    # thêm mới
    if len(await user_bots(uid)) >= MAX_SAVED_BOTS_PER_USER:
        mother_state.pop(uid, None)
        await context.bot.send_message(chat_id, f"❌ Bạn đã lưu tối đa {MAX_SAVED_BOTS_PER_USER} bot.")
        return
    mother_state.pop(uid, None)
    owner_un = update.effective_user.username or ""
    bot_type = st.get("bot_type") or "code"
    r = await mdb(
        "INSERT INTO child_bots (owner_id, owner_username, token, tg_bot_id, bot_username, bot_name, bot_type, active, created_at) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,FALSE,%s) RETURNING id",
        (uid, owner_un, token, me.id, me.username or "", me.full_name or "", bot_type, get_now_str()),
        fetchone=True, commit=True,
    )
    bot_id = r[0]
    ok, text = await activate_bot(bot_id)
    row = await get_bot_row(bot_id)
    type_label = "Bot STK" if bot_type == "stk" else "Bot Code"
    head = (f"✅ Đã thêm {type_label} @{_html.escape(me.username or '')} và <b>kích hoạt</b>!\n"
            f"Mở bot → /start → bạn là admin chính." if ok else
            f"✅ Đã lưu {type_label} @{_html.escape(me.username or '')} nhưng <b>chưa bật</b>: {_html.escape(text)}")
    await context.bot.send_message(chat_id, head, parse_mode="HTML")
    await context.bot.send_message(chat_id, _bot_detail_text(row), parse_mode="HTML",
                                   reply_markup=_kb([[("🔴 Tắt bot" if bot_id in MANAGER.running else "🟢 Bật bot", f"m:tg:{bot_id}")],
                                                     [("🤖 Bot của tôi", "m:list")]]))


async def m_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg or update.effective_chat.type != "private":
        return
    if await _blocked(update):
        return
    await _touch_user(user)
    uid = user.id
    st = mother_state.get(uid)
    if not st:
        await screen_home(update, uid)
        return
    act = st["action"]
    text = (msg.text or "").strip()

    if act in ("add", "replace"):
        await _handle_token_input(update, context, uid, st)
        return

    if not _is_madmin(uid):
        mother_state.pop(uid, None)
        return

    if act == "search":
        mother_state.pop(uid, None)
        q = text.strip()
        conds, params = [], []
        if q.startswith("@") or not re.fullmatch(r"#?\d+", q):
            like = f"%{q.lstrip('@').lower()}%"
            conds.append("LOWER(bot_username) LIKE %s OR LOWER(COALESCE(owner_username,'')) LIKE %s")
            params += [like, like]
        else:
            n = int(q.lstrip("#"))
            conds.append("id=%s OR owner_id=%s OR tg_bot_id=%s")
            params += [n, n, n]
        rows_db = await mdb(
            f"SELECT {_BOT_COLS} FROM child_bots WHERE {conds[0]} ORDER BY id DESC LIMIT 10",
            tuple(params), fetchall=True,
        ) or []
        if not rows_db:
            await msg.reply_text("❌ Không tìm thấy bot nào.", reply_markup=_kb([[("👑 Quản trị", "m:adm")]]))
            return
        rows = []
        for r in rows_db:
            b = _row_bot(r)
            rows.append([(f"{_status_icon(b)} @{b['bot_username'] or b['id']} · {b['owner_id']}", f"m:ab:{b['id']}")])
        rows.append([("👑 Quản trị", "m:adm")])
        await msg.reply_text(f"🔎 Tìm thấy <b>{len(rows_db)}</b> bot:", parse_mode="HTML", reply_markup=_kb(rows))
        return

    if act == "ban":
        parts = text.split(maxsplit=1)
        if not parts or not parts[0].isdigit():
            await msg.reply_text("❌ Sai cú pháp. Gửi: <code>USER_ID lý do</code>", parse_mode="HTML",
                                 reply_markup=_kb([[("❌ Huỷ", "m:adm")]]))
            return
        target = int(parts[0])
        mother_state.pop(uid, None)
        if _is_madmin(target):
            await msg.reply_text("❌ Không thể cấm admin bot mẹ.")
            return
        reason = parts[1] if len(parts) > 1 else "Vi phạm quy định"
        await ban_user(target, reason, uid)
        await _notify(context.bot, target,
                      f"🚫 <b>Tài khoản của bạn đã bị cấm.</b>\nLý do: {_html.escape(reason)}\nToàn bộ bot của bạn đã bị tắt.")
        await msg.reply_text(f"✅ Đã cấm <code>{target}</code> và tắt toàn bộ bot của họ.", parse_mode="HTML",
                             reply_markup=_kb([[("👑 Quản trị", "m:adm")]]))
        return

    if act == "unban":
        mother_state.pop(uid, None)
        if not text.isdigit():
            await msg.reply_text("❌ USER_ID phải là số.", reply_markup=_kb([[("👑 Quản trị", "m:adm")]]))
            return
        await unban_user(int(text))
        await _notify(context.bot, int(text), "✅ Tài khoản của bạn đã được gỡ cấm. Các bot cần bật lại thủ công.")
        await msg.reply_text(f"✅ Đã gỡ cấm <code>{text}</code>.", parse_mode="HTML",
                             reply_markup=_kb([[("👑 Quản trị", "m:adm")]]))
        return


async def m_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    logger.error("Lỗi bot mẹ: %s", context.error, exc_info=context.error)


def build_mother_app():
    app = (Application.builder().token(MOTHER_TOKEN)
           .connect_timeout(15).read_timeout(20).write_timeout(20).pool_timeout(20)
           .build())
    # Group -2: ai dùng bot mẹ (kể cả người tạo bot con) cũng phải tham gia nhóm hệ thống
    register_system_gate(app)
    app.add_handler(CommandHandler("checksys", m_checksys_cmd))
    app.add_handler(CommandHandler("start", m_start))
    app.add_handler(CommandHandler("admin", m_admin_cmd))
    app.add_handler(CommandHandler("cancel", m_cancel_cmd))
    app.add_handler(CallbackQueryHandler(m_callback, pattern=r"^m:"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE, m_text))
    for group in app.handlers.values():
        for h in group:
            h.callback = _scoped_cb(h.callback, MOTHER_CTX)
    app.add_error_handler(_scoped_cb(m_error, MOTHER_CTX))
    return app


# ------------------------------------------------------------
# Khởi động
# ------------------------------------------------------------
async def _boot_children(mother_bot):
    rows = await mdb(
        f"SELECT {_BOT_COLS} FROM child_bots WHERE active=TRUE ORDER BY id ASC", fetchall=True
    ) or []
    sem = asyncio.Semaphore(4)

    async def one(r):
        row = _row_bot(r)
        async with sem:
            if await banned_info(row["owner_id"]):
                await mdb("UPDATE child_bots SET active=FALSE WHERE id=%s", (row["id"],), commit=True)
                return
            async with MANAGER.lock(row["id"]):
                ok, err = await MANAGER.start(row)
                if not ok:
                    await mdb("UPDATE child_bots SET active=FALSE, last_error=%s WHERE id=%s",
                              (err[:300], row["id"]), commit=True)
                    await _notify(
                        mother_bot, row["owner_id"],
                        f"⚠️ Bot @{_html.escape(row['bot_username'] or '?')} của bạn không khởi động được và đã bị tắt:\n"
                        f"<code>{_html.escape(err[:200])}</code>\nKiểm tra token rồi bật lại trong bot mẹ.",
                    )

    await asyncio.gather(*(one(r) for r in rows))
    logger.info("Đã khởi động %d/%d bot con.", len(MANAGER.running), len(rows))


async def amain():
    threading.Thread(target=run_flask, daemon=True).start()
    logger.info("🚀 Luồng Flask Server đã khởi động ngầm trên cổng %s", os.getenv("PORT", "5000"))

    await init_mother_db()
    mother_app = build_mother_app()
    await mother_app.initialize()
    MOTHER_CTX.cfg["tg_id"] = mother_app.bot.id
    global MOTHER_BOT
    MOTHER_BOT = mother_app.bot
    await mother_app.start()
    await mother_app.updater.start_polling(allowed_updates=Update.ALL_TYPES)
    logger.info("🤖 Bot mẹ @%s đã chạy.", mother_app.bot.username)

    # Kiểm tra bot mẹ đã là admin các nhóm hệ thống chưa (báo admin bot mẹ nếu chưa)
    try:
        logger.info("Kiểm tra nhóm hệ thống:\n%s", re.sub(r"<[^>]+>", "", await check_system_groups_setup(mother_app.bot)))
    except Exception as exc:
        logger.warning("Không kiểm tra được nhóm hệ thống lúc khởi động: %s", exc)

    await _boot_children(mother_app.bot)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            pass
    await stop.wait()

    logger.info("Đang tắt hệ thống...")
    for bot_id in list(MANAGER.running):
        await MANAGER.stop(bot_id)
    await _safe_shutdown(mother_app)


def main():
    if not MOTHER_TOKEN:
        raise RuntimeError("Chưa cấu hình BOT_TOKEN (token bot mẹ).")
    if not DATABASE_URL:
        raise RuntimeError("Chưa cấu hình DATABASE_URL.")
    asyncio.run(amain())


if __name__ == "__main__":
    main()
