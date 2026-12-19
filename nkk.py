#!/usr/bin/env python3
"""
Niko Digital Sale Bot
=====================
Single-file Telegram sale bot. Python standard library only — nothing to install.

Flow
----
1. /start  -> user must join the group first, then press Verify.
2. Verified users see: Outline Japan Server / Outline Singapore Server /
   CapCut Pro Private.
3. User picks a package, picks KPay or Wave, pays, sends a screenshot.
4. Admin receives the screenshot with order details and
   Approved / Reject buttons.
5. Approved -> one stock item for that exact product + package is sent to
   the user automatically. Reject -> user sees "Check Your Payment".
6. Admin-only "Added Stock" button lets the admin add stock at any time
   (Outline ss:// keys, or CapCut Email/Password accounts).
7. Stock counts are shown on product/package buttons; out-of-stock
   packages cannot be ordered. After buying, one tap on "Buy again"
   (or the persistent Main Menu keyboard) starts a new order — no
   need to type /start again.
8. Admin-only "Alert" button broadcasts Bot Off (maintenance) /
   Bot On / custom alerts to all registered users and the group.
   Every completed purchase is also announced in the group.

Setup: fill in BOT_TOKEN and ADMIN_IDS below. See README.md.
Never share this file or sale_bot.db after filling them in — the database
contains your unsold stock (keys / accounts).
"""

import hashlib
import html
import json
import logging
import os
import re
import secrets
import sqlite3
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

# ---------------------------------------------------------------------------
# CONFIG — edit these values directly in this file (no .env needed)
# ---------------------------------------------------------------------------

# Token from @BotFather. Paste it here on your own machine/server only.
BOT_TOKEN = "9017450640:AAFJLVKMKzTq9YHkmRMha1H1L5d2jXkffv8"

# Your Telegram numeric user ID(s). Run the bot once and send /myid to it
# to find yours, then put it here, e.g. ADMIN_IDS = [123456789]
ADMIN_IDS = [7413757844]

# Group users must join before they can use the bot.
# The bot must be added to this group as an administrator so it can check
# membership with getChatMember.
GROUP_USERNAME = "nikodigitalsalemanagement"
GROUP_LINK = "https://t.me/nikodigitalsalemanagement"

# Payment details shown to customers.
KPAY_NUMBER = "09660407929"
WAVE_NUMBER = "09660407929"
PAY_NAME = "Shin Thant Phyu"

# Telegram Premium custom emoji IDs used as button icons.
EMOJI_KPAY = "6201684659458280710"
EMOJI_WAVE = "6201616575636704005"
EMOJI_OUTLINE = "6073180152789997606"
EMOJI_CAPCUT = "6073467997203209643"

# Orders + stock are stored here (auto-created beside bot.py).
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sale_bot.db")

# Post a "Bot On" announcement to the group when the bot starts
# (throttled so quick restarts do not spam the group).
AUTO_ONLINE_ALERT_TO_GROUP = True

# ---------------------------------------------------------------------------
# Catalogue
# ---------------------------------------------------------------------------

PRODUCTS = {
    "jp": {
        "name": "Outline Japan Server",
        "emoji": EMOJI_OUTLINE,
        "kind": "outline",
        "packages": [
            ("50GB", 2000),
            ("100GB", 3000),
            ("300GB", 4000),
            ("500GB", 8000),
        ],
    },
    "sg": {
        "name": "Outline Singapore Server",
        "emoji": EMOJI_OUTLINE,
        "kind": "outline",
        "packages": [
            ("50GB", 2000),
            ("100GB", 3000),
            ("300GB", 4000),
            ("500GB", 8000),
        ],
    },
    "cc": {
        "name": "CapCut Pro Private",
        "emoji": EMOJI_CAPCUT,
        "kind": "capcut",
        "packages": [
            ("1 Month", 6000),
        ],
    },
}

PAYMENT_METHODS = {
    "kpay": {"name": "KPay", "number": KPAY_NUMBER, "emoji": EMOJI_KPAY},
    "wave": {"name": "Wave", "number": WAVE_NUMBER, "emoji": EMOJI_WAVE},
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("niko-sale-bot")


def esc(value):
    return html.escape(str(value), quote=False)


def money(amount):
    return f"{amount} Ks"


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# Telegram API (raw Bot API over HTTPS, stdlib only)
# ---------------------------------------------------------------------------

class TelegramError(Exception):
    def __init__(self, description, error_code=None):
        super().__init__(description)
        self.description = description
        self.error_code = error_code


def _strip_button_icons(obj):
    """Return a copy of params with icon_custom_emoji_id removed."""
    if isinstance(obj, dict):
        return {
            k: _strip_button_icons(v)
            for k, v in obj.items()
            if k != "icon_custom_emoji_id"
        }
    if isinstance(obj, list):
        return [_strip_button_icons(v) for v in obj]
    return obj


def _has_button_icons(obj):
    if isinstance(obj, dict):
        return "icon_custom_emoji_id" in obj or any(
            _has_button_icons(v) for v in obj.values()
        )
    if isinstance(obj, list):
        return any(_has_button_icons(v) for v in obj)
    return False


class TelegramAPI:
    def __init__(self, token):
        self.token = token
        # Custom-emoji button icons only work when the bot owner has
        # Telegram Premium (or the bot bought a Fragment username).
        # If Telegram rejects them once, fall back to plain buttons so
        # the bot keeps working either way.
        self.icons_supported = True

    def call(self, method, params=None):
        params = params or {}
        if not self.icons_supported and _has_button_icons(params):
            params = _strip_button_icons(params)
        try:
            return self._request(method, params)
        except TelegramError as exc:
            desc = exc.description.lower()
            if _has_button_icons(params) and any(
                word in desc for word in ("emoji", "icon", "premium", "fragment")
            ):
                log.warning(
                    "Custom emoji button icons rejected (%s); "
                    "falling back to plain buttons. The bot owner needs "
                    "Telegram Premium for premium emoji buttons.",
                    exc.description,
                )
                self.icons_supported = False
                return self._request(method, _strip_button_icons(params))
            raise

    def _request(self, method, params):
        url = f"https://api.telegram.org/bot{self.token}/{method}"
        data = json.dumps(params).encode("utf-8")
        req = urllib.request.Request(
            url, data=data, headers={"Content-Type": "application/json"}
        )
        try:
            with urllib.request.urlopen(req, timeout=45) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                payload = json.loads(exc.read().decode("utf-8"))
            except Exception:
                raise TelegramError(f"HTTP {exc.code}", exc.code)
        except urllib.error.URLError as exc:
            raise TelegramError(f"Network error: {exc.reason}")
        if not payload.get("ok"):
            raise TelegramError(
                payload.get("description", "Unknown Telegram error"),
                payload.get("error_code"),
            )
        return payload.get("result")


# ---------------------------------------------------------------------------
# Keyboards
# ---------------------------------------------------------------------------

def btn(text, callback_data=None, url=None, emoji_id=None):
    button = {"text": text}
    if url:
        button["url"] = url
    else:
        button["callback_data"] = callback_data
    if emoji_id:
        button["icon_custom_emoji_id"] = str(emoji_id)
    return button


def keyboard(rows):
    return {"inline_keyboard": rows}


# ---------------------------------------------------------------------------
# Stock parsing
# ---------------------------------------------------------------------------

SS_KEY_RE = re.compile(r"ss://[^\s<>\"']+")
CAPCUT_RE = re.compile(
    r"email\s*[-:]\s*(\S+)\s+password\s*[-:]\s*(\S+)",
    re.IGNORECASE,
)


def parse_stock(kind, text):
    """Parse admin-supplied stock text into a list of secret strings.

    Outline: one ss:// key per line (several lines = several keys).
    CapCut:  blocks of  Email - xxx / Password - yyy  (blank line between
             accounts when adding several at once).
    """
    items = []
    if kind == "outline":
        for match in SS_KEY_RE.findall(text or ""):
            key = match.rstrip(").,]")
            if "@" in key and ":" in key.split("@", 1)[1]:
                items.append(key)
    elif kind == "capcut":
        for email, password in CAPCUT_RE.findall(text or ""):
            items.append(
                json.dumps(
                    {"email": email.strip(), "password": password.strip()},
                    ensure_ascii=False,
                )
            )
    return items


# ---------------------------------------------------------------------------
# Bot
# ---------------------------------------------------------------------------

class SaleBot:
    def __init__(self, api, db_path=DB_PATH, admin_ids=None,
                 group_username=GROUP_USERNAME, group_link=GROUP_LINK):
        self.api = api
        self.admin_ids = list(ADMIN_IDS if admin_ids is None else admin_ids)
        self.group_username = group_username
        self.group_link = group_link
        self.sessions = {}  # user_id -> dict(state=..., ...)
        self.db = sqlite3.connect(db_path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self._init_db()

    # -- database ----------------------------------------------------------

    def _init_db(self):
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS orders (
                id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                username TEXT,
                full_name TEXT,
                product TEXT NOT NULL,
                package_label TEXT NOT NULL,
                amount INTEGER NOT NULL,
                payment_method TEXT NOT NULL,
                screenshot_file_id TEXT,
                status TEXT NOT NULL DEFAULT 'pending',
                stock_id INTEGER,
                created_at TEXT NOT NULL,
                decided_by INTEGER,
                decided_at TEXT
            );
            CREATE TABLE IF NOT EXISTS stock (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product TEXT NOT NULL,
                package_label TEXT NOT NULL,
                secret TEXT NOT NULL,
                secret_hash TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL DEFAULT 'available',
                order_id TEXT,
                created_at TEXT NOT NULL,
                delivered_at TEXT
            );
            CREATE TABLE IF NOT EXISTS order_admin_messages (
                order_id TEXT NOT NULL,
                admin_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT
            );
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                full_name TEXT,
                first_seen TEXT NOT NULL,
                last_seen TEXT NOT NULL
            );
            """
        )

    def get_offset(self):
        row = self.db.execute(
            "SELECT value FROM meta WHERE key = 'update_offset'"
        ).fetchone()
        return int(row["value"]) if row else 0

    def set_offset(self, offset):
        self.set_meta("update_offset", str(offset))

    def get_meta(self, key, default=None):
        row = self.db.execute(
            "SELECT value FROM meta WHERE key = ?", (key,)
        ).fetchone()
        return row["value"] if row else default

    def set_meta(self, key, value):
        self.db.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def register_user(self, user):
        """Remember everyone who talks to the bot (for admin alerts).
        Returns True the first time a user is seen."""
        if not user or not user.get("id"):
            return False
        full_name = " ".join(
            p for p in [user.get("first_name"), user.get("last_name")] if p
        )
        existed = self.db.execute(
            "SELECT 1 FROM users WHERE user_id = ?", (user["id"],)
        ).fetchone()
        self.db.execute(
            "INSERT INTO users(user_id, username, full_name, first_seen, "
            "last_seen) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET username = excluded.username, "
            "full_name = excluded.full_name, last_seen = excluded.last_seen",
            (user["id"], user.get("username"), full_name,
             now_iso(), now_iso()),
        )
        return existed is None

    def registered_user_ids(self):
        rows = self.db.execute("SELECT user_id FROM users").fetchall()
        return [r["user_id"] for r in rows
                if r["user_id"] not in self.admin_ids]

    # -- maintenance mode + alerts ------------------------------------------

    def maintenance_on(self):
        return self.get_meta("maintenance", "0") == "1"

    def set_maintenance(self, on):
        self.set_meta("maintenance", "1" if on else "0")

    MAINTENANCE_TEXT = (
        "🔴 <b>Bot Off / Maintenance</b>\n\n"
        "Bot ကို ခဏ ပိတ်ထားပါတယ်။ ပြန် On တဲ့အခါ Alert ပို့ပေးပါမယ်။ "
        "ခဏ စောင့်ပေးပါ 🙏"
    )
    ONLINE_TEXT = (
        "🟢 <b>Bot On</b>\n\n"
        "Bot ပြန်ဖွင့်ပါပြီ။ အခု ဝယ်ယူနိုင်ပါပြီ 🛍"
    )

    def post_to_group(self, text):
        try:
            self.api.call("sendMessage", {
                "chat_id": f"@{self.group_username}",
                "text": text,
                "parse_mode": "HTML",
            })
            return True
        except TelegramError as exc:
            log.warning("Could not post to group @%s: %s",
                        self.group_username, exc.description)
            return False

    def broadcast_alert(self, text=None, photo_file_id=None, caption=None):
        """Send an alert to every registered user and to the group.
        Returns (sent_count, failed_count, group_ok)."""
        sent = failed = 0
        for user_id in self.registered_user_ids():
            try:
                if photo_file_id:
                    self.api.call("sendPhoto", {
                        "chat_id": user_id,
                        "photo": photo_file_id,
                        "caption": caption or "",
                        "parse_mode": "HTML",
                    })
                else:
                    self.send(user_id, text)
                sent += 1
            except TelegramError:
                failed += 1
            time.sleep(0.05)  # stay well under Telegram broadcast limits
        if photo_file_id:
            try:
                self.api.call("sendPhoto", {
                    "chat_id": f"@{self.group_username}",
                    "photo": photo_file_id,
                    "caption": caption or "",
                    "parse_mode": "HTML",
                })
                group_ok = True
            except TelegramError as exc:
                log.warning("Could not post alert photo to group: %s",
                            exc.description)
                group_ok = False
        else:
            group_ok = self.post_to_group(text)
        return sent, failed, group_ok

    def announce_online_if_needed(self):
        """Group 'Bot On' announcement on startup, throttled to once
        per 10 minutes so restart loops do not spam the group."""
        if not AUTO_ONLINE_ALERT_TO_GROUP or self.maintenance_on():
            return False
        last = self.get_meta("last_online_alert_at")
        now = time.time()
        if last:
            try:
                if now - float(last) < 600:
                    return False
            except ValueError:
                pass
        self.set_meta("last_online_alert_at", str(now))
        return self.post_to_group(self.ONLINE_TEXT)

    def stock_count(self, product, package_label=None):
        if package_label is None:
            row = self.db.execute(
                "SELECT COUNT(*) AS c FROM stock "
                "WHERE product = ? AND status = 'available'",
                (product,),
            ).fetchone()
        else:
            row = self.db.execute(
                "SELECT COUNT(*) AS c FROM stock WHERE product = ? "
                "AND package_label = ? AND status = 'available'",
                (product, package_label),
            ).fetchone()
        return row["c"]

    def add_stock(self, product, package_label, secrets_list):
        added = duplicates = 0
        for secret in secrets_list:
            digest = hashlib.sha256(secret.encode("utf-8")).hexdigest()
            cur = self.db.execute(
                "INSERT OR IGNORE INTO stock"
                "(product, package_label, secret, secret_hash, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (product, package_label, secret, digest, now_iso()),
            )
            if cur.rowcount:
                added += 1
            else:
                duplicates += 1
        return added, duplicates

    # -- small helpers -----------------------------------------------------

    def is_admin(self, user_id):
        return user_id in self.admin_ids

    def send(self, chat_id, text, reply_markup=None):
        params = {"chat_id": chat_id, "text": text, "parse_mode": "HTML"}
        if reply_markup:
            params["reply_markup"] = reply_markup
        return self.api.call("sendMessage", params)

    def edit_or_send(self, chat_id, message_id, text, reply_markup=None):
        params = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
            "parse_mode": "HTML",
        }
        if reply_markup:
            params["reply_markup"] = reply_markup
        try:
            return self.api.call("editMessageText", params)
        except TelegramError as exc:
            if "message is not modified" in exc.description.lower():
                return None
            return self.send(chat_id, text, reply_markup)

    def answer(self, callback_id, text=None, show_alert=False):
        params = {"callback_query_id": callback_id}
        if text:
            params["text"] = text
            params["show_alert"] = show_alert
        try:
            self.api.call("answerCallbackQuery", params)
        except TelegramError:
            pass

    def is_group_member(self, user_id):
        """True only if the user has actually joined the group."""
        try:
            member = self.api.call(
                "getChatMember",
                {"chat_id": f"@{self.group_username}", "user_id": user_id},
            )
        except TelegramError as exc:
            log.warning("getChatMember failed for %s: %s", user_id, exc.description)
            return False
        status = (member or {}).get("status")
        if status in ("creator", "administrator", "member"):
            return True
        if status == "restricted":
            return bool(member.get("is_member"))
        return False  # left / kicked / anything else

    # -- screens -----------------------------------------------------------

    def join_gate_keyboard(self):
        return keyboard([
            [btn("👥 Group Join", url=self.group_link)],
            [btn("✅ Verify", callback_data="verify")],
        ])

    def show_join_gate(self, chat_id, message_id=None):
        text = (
            "🔒 <b>Bot ကို အသုံးပြုရန် Group အရင် Join ပေးပါ</b>\n\n"
            "1️⃣ <b>Group Join</b> button ကို နှိပ်ပြီး Group ကို Join ပါ\n"
            "2️⃣ Join ပြီးရင် <b>Verify</b> button ကို နှိပ်ပါ\n\n"
            "Group မ Join ရသေးရင် Bot ကို ဆက်သုံးလို့ မရပါ။"
        )
        if message_id:
            return self.edit_or_send(chat_id, message_id, text,
                                     self.join_gate_keyboard())
        return self.send(chat_id, text, self.join_gate_keyboard())

    def send_quick_keyboard(self, chat_id):
        """Persistent bottom keyboard so users never need to type /start
        again — one tap on Main Menu / ဝယ်ယူမယ် brings the menu back."""
        markup = {
            "keyboard": [[
                {"text": "🏠 Main Menu"},
                {"text": "🛍 ဝယ်ယူမယ်"},
            ]],
            "resize_keyboard": True,
            "is_persistent": True,
        }
        try:
            return self.api.call("sendMessage", {
                "chat_id": chat_id,
                "text": "👇 နောက်တစ်ခါ /start နှိပ်စရာမလိုဘဲ အောက်က "
                        "button တွေနဲ့ တိုက်ရိုက် ဝင်နိုင်ပါတယ်။",
                "reply_markup": markup,
            })
        except TelegramError:
            return None

    def main_menu_keyboard(self, user_id):
        rows = []
        for key in ("jp", "sg", "cc"):
            product = PRODUCTS[key]
            count = self.stock_count(key)
            label = f"{product['name']} (Stock: {count})"
            if count == 0:
                label += " ❌"
            rows.append([btn(label, f"prod:{key}",
                             emoji_id=product["emoji"])])
        if self.is_admin(user_id):
            rows.append([
                btn("➕ Added Stock", "stock"),
                btn("📢 Alert", "alert"),
            ])
        return keyboard(rows)

    def show_main_menu(self, chat_id, user_id, message_id=None):
        text = (
            "🎉 <b>Welcome To Niko Digital Sale Bot</b>\n\n"
            "ဝယ်ယူလိုတဲ့ service ကို ရွေးချယ်ပါ 👇"
        )
        markup = self.main_menu_keyboard(user_id)
        if message_id:
            return self.edit_or_send(chat_id, message_id, text, markup)
        return self.send(chat_id, text, markup)

    def show_packages(self, chat_id, message_id, product_key):
        product = PRODUCTS[product_key]
        rows = []
        for idx, (label, price) in enumerate(product["packages"]):
            count = self.stock_count(product_key, label)
            if count > 0:
                text_label = f"{label} - {money(price)} (Stock: {count})"
            else:
                text_label = f"{label} - {money(price)} ❌ Out of Stock"
            rows.append([
                btn(text_label,
                    f"pkg:{product_key}:{idx}",
                    emoji_id=product["emoji"])
            ])
        rows.append([btn("⬅️ Back", "menu")])
        text = f"<b>{esc(product['name'])}</b>\n\nPackage ရွေးချယ်ပါ 👇"
        return self.edit_or_send(chat_id, message_id, text, keyboard(rows))

    def show_payment(self, chat_id, message_id, product_key, pkg_idx):
        product = PRODUCTS[product_key]
        label, price = product["packages"][pkg_idx]
        text = (
            "💳 <b>Payment Method</b>\n\n"
            f"📦 {esc(product['name'])}\n"
            f"🎁 Package: <b>{esc(label)}</b>\n"
            f"💰 Amount: <b>{money(price)}</b>\n\n"
            f"KPay - <code>{KPAY_NUMBER}</code>\n"
            f"Wave - <code>{WAVE_NUMBER}</code>\n"
            f"Pay Name - <b>{esc(PAY_NAME)}</b>\n\n"
            "ငွေလွှဲပြီးရင် အသုံးပြုခဲ့တဲ့ Payment Method ကို ရွေးပြီး "
            "<b>Screenshot ပို့ပေးပါ</b> 📸"
        )
        rows = [
            [btn("KPay", f"pay:{product_key}:{pkg_idx}:kpay",
                 emoji_id=EMOJI_KPAY)],
            [btn("Wave", f"pay:{product_key}:{pkg_idx}:wave",
                 emoji_id=EMOJI_WAVE)],
            [btn("⬅️ Back", f"prod:{product_key}")],
        ]
        return self.edit_or_send(chat_id, message_id, text, keyboard(rows))

    # -- admin stock screens ------------------------------------------------

    def show_stock_menu(self, chat_id, message_id=None):
        rows = []
        for key in ("jp", "sg", "cc"):
            product = PRODUCTS[key]
            count = self.stock_count(key)
            rows.append([
                btn(f"{product['name']} (Stock: {count})",
                    f"stockprod:{key}", emoji_id=product["emoji"])
            ])
        rows.append([btn("⬅️ Back", "menu")])
        text = (
            "➕ <b>Added Stock</b> (Admin Only)\n\n"
            "Stock ထည့်လိုတဲ့ product ကို ရွေးပါ 👇"
        )
        if message_id:
            return self.edit_or_send(chat_id, message_id, text, keyboard(rows))
        return self.send(chat_id, text, keyboard(rows))

    def show_stock_packages(self, chat_id, message_id, product_key):
        product = PRODUCTS[product_key]
        rows = []
        for idx, (label, price) in enumerate(product["packages"]):
            count = self.stock_count(product_key, label)
            rows.append([
                btn(f"{label} - {money(price)} (Stock: {count})",
                    f"stockpkg:{product_key}:{idx}",
                    emoji_id=product["emoji"])
            ])
        rows.append([btn("⬅️ Back", "stock")])
        text = (
            f"➕ <b>Added Stock — {esc(product['name'])}</b>\n\n"
            "Stock ထည့်လိုတဲ့ package ကို ရွေးပါ 👇"
        )
        return self.edit_or_send(chat_id, message_id, text, keyboard(rows))

    def show_admin_menu(self, chat_id, message_id=None):
        status = "🔴 Off (Maintenance)" if self.maintenance_on() \
            else "🟢 On"
        text = (
            "🛠 <b>Admin Menu</b>\n\n"
            f"Bot Status: <b>{status}</b>\n"
            f"Registered Users: <b>{len(self.registered_user_ids())}</b>"
        )
        rows = [
            [btn("➕ Added Stock", "stock"), btn("📢 Alert", "alert")],
            [btn("🏠 Main Menu", "menu")],
        ]
        if message_id:
            return self.edit_or_send(chat_id, message_id, text, keyboard(rows))
        return self.send(chat_id, text, keyboard(rows))

    def show_alert_menu(self, chat_id, message_id=None):
        status = "🔴 Off (Maintenance)" if self.maintenance_on() \
            else "🟢 On"
        text = (
            "📢 <b>Alert</b> (Admin Only)\n\n"
            f"Bot Status: <b>{status}</b>\n"
            f"Alert ရမယ့် Registered Users: "
            f"<b>{len(self.registered_user_ids())}</b>\n\n"
            "Alert ကို user တိုင်းဆီ DM နဲ့ရော Group ထဲမှာပါ ပို့ပေးပါမယ်။\n"
            "• <b>Bot Off</b> — Maintenance mode ဖွင့်ပြီး Alert ပို့မယ်\n"
            "• <b>Bot On</b> — Maintenance mode ပိတ်ပြီး Alert ပို့မယ်\n"
            "• <b>Custom Alert</b> — ကိုယ်ရေးတဲ့ စာ/ဓာတ်ပုံ ပို့မယ်"
        )
        rows = [
            [btn("🔴 Bot Off Alert", "alert:off"),
             btn("🟢 Bot On Alert", "alert:on")],
            [btn("✍️ Custom Alert", "alert:custom")],
            [btn("⬅️ Back", "adminmenu")],
        ]
        if message_id:
            return self.edit_or_send(chat_id, message_id, text, keyboard(rows))
        return self.send(chat_id, text, keyboard(rows))

    def prompt_stock_input(self, chat_id, message_id, user_id,
                           product_key, pkg_idx):
        product = PRODUCTS[product_key]
        label, _price = product["packages"][pkg_idx]
        self.sessions[user_id] = {
            "state": "awaiting_stock",
            "product": product_key,
            "pkg_idx": pkg_idx,
        }
        if product["kind"] == "outline":
            example = (
                "Outline key ကို တစ်ကြောင်းလျှင် တစ်ခုနှုန်း ပို့ပါ။\n"
                "ဥပမာ:\n"
                "<code>ss://xxxxxxxx@host:port/?outline=1</code>\n\n"
                "Key အများကြီးကို တစ်ခါတည်း အကြောင်းများများ ပို့နိုင်ပါတယ်။"
            )
        else:
            example = (
                "CapCut account ကို အောက်ပါ format အတိုင်း ပို့ပါ။\n"
                "ဥပမာ:\n"
                "<code>Email - example@gmail.com\n"
                "Password - yourpassword</code>\n\n"
                "Account အများကြီးဆိုရင် တစ်ခုနဲ့တစ်ခု ကြားမှာ "
                "အလွတ်တစ်ကြောင်း ခြားပြီး ပို့နိုင်ပါတယ်။"
            )
        text = (
            f"➕ <b>Added Stock — {esc(product['name'])} / {esc(label)}</b>\n\n"
            f"လက်ရှိ Stock: <b>{self.stock_count(product_key, label)}</b>\n\n"
            f"{example}"
        )
        rows = [[btn("❌ Cancel", "stockcancel")]]
        return self.edit_or_send(chat_id, message_id, text, keyboard(rows))

    # -- orders --------------------------------------------------------------

    def order_summary_lines(self, order):
        product = PRODUCTS[order["product"]]
        return (
            f"🧾 Order: <b>#{esc(order['id'])}</b>\n"
            f"📦 Product: <b>{esc(product['name'])}</b>\n"
            f"🎁 Package: <b>{esc(order['package_label'])}</b>\n"
            f"💰 Amount: <b>{money(order['amount'])}</b>\n"
            f"💳 Payment Method: "
            f"<b>{esc(PAYMENT_METHODS[order['payment_method']]['name'])}</b>"
        )

    def create_order(self, user, session, screenshot_file_id):
        product_key = session["product"]
        label, price = PRODUCTS[product_key]["packages"][session["pkg_idx"]]
        order_id = "NDS-" + secrets.token_hex(3).upper()
        full_name = " ".join(
            p for p in [user.get("first_name"), user.get("last_name")] if p
        )
        self.db.execute(
            "INSERT INTO orders(id, user_id, username, full_name, product, "
            "package_label, amount, payment_method, screenshot_file_id, "
            "status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, "
            "'pending', ?)",
            (
                order_id, user["id"], user.get("username"), full_name,
                product_key, label, price, session["payment"],
                screenshot_file_id, now_iso(),
            ),
        )
        return self.get_order(order_id)

    def get_order(self, order_id):
        return self.db.execute(
            "SELECT * FROM orders WHERE id = ?", (order_id,)
        ).fetchone()

    def notify_admins_new_order(self, order):
        username = f"@{order['username']}" if order["username"] else "—"
        caption = (
            "🛒 <b>New Order</b>\n\n"
            f"👤 Username: <b>{esc(username)}</b>\n"
            f"🙋 Name: {esc(order['full_name'] or '—')}\n"
            f"🆔 User ID: <code>{order['user_id']}</code>\n"
            f"{self.order_summary_lines(order)}\n\n"
            "Screenshot ကို စစ်ဆေးပြီး Approved / Reject နှိပ်ပါ 👇"
        )
        markup = keyboard([[
            btn("✅ Approved", f"approve:{order['id']}"),
            btn("❌ Reject", f"reject:{order['id']}"),
        ]])
        delivered = 0
        for admin_id in self.admin_ids:
            try:
                msg = self.api.call("sendPhoto", {
                    "chat_id": admin_id,
                    "photo": order["screenshot_file_id"],
                    "caption": caption,
                    "parse_mode": "HTML",
                    "reply_markup": markup,
                })
                if msg and msg.get("message_id"):
                    self.db.execute(
                        "INSERT INTO order_admin_messages"
                        "(order_id, admin_id, message_id) VALUES (?, ?, ?)",
                        (order["id"], admin_id, msg["message_id"]),
                    )
                delivered += 1
            except TelegramError as exc:
                log.warning("Could not notify admin %s: %s",
                            admin_id, exc.description)
        return delivered

    def update_admin_order_messages(self, order, status_text):
        username = f"@{order['username']}" if order["username"] else "—"
        caption = (
            f"{status_text}\n\n"
            f"👤 Username: <b>{esc(username)}</b>\n"
            f"🆔 User ID: <code>{order['user_id']}</code>\n"
            f"{self.order_summary_lines(order)}"
        )
        rows = self.db.execute(
            "SELECT admin_id, message_id FROM order_admin_messages "
            "WHERE order_id = ?", (order["id"],)
        ).fetchall()
        for row in rows:
            try:
                self.api.call("editMessageCaption", {
                    "chat_id": row["admin_id"],
                    "message_id": row["message_id"],
                    "caption": caption,
                    "parse_mode": "HTML",
                    "reply_markup": {"inline_keyboard": []},
                })
            except TelegramError:
                pass

    @staticmethod
    def package_index(product_key, package_label):
        for idx, (label, _price) in enumerate(PRODUCTS[product_key]["packages"]):
            if label == package_label:
                return idx
        return 0

    def post_purchase_to_group(self, order):
        """Announce every completed purchase in the group."""
        product = PRODUCTS[order["product"]]
        if order["username"]:
            username = f"@{order['username']}"
        else:
            username = order["full_name"] or str(order["user_id"])
        text = (
            "🛒 <b>New Purchase</b>\n\n"
            f"username - {esc(username)}\n"
            f"product name - {esc(product['name'])} "
            f"({esc(order['package_label'])})\n"
            f"pay method - "
            f"{esc(PAYMENT_METHODS[order['payment_method']]['name'])}\n"
            f"pay amount - {money(order['amount'])}"
        )
        return self.post_to_group(text)

    def delivery_text(self, order, secret):
        product = PRODUCTS[order["product"]]
        header = (
            "✅ <b>Payment Approved</b>\n\n"
            f"{self.order_summary_lines(order)}\n\n"
        )
        if product["kind"] == "outline":
            body = (
                "🔑 <b>Your Outline Access Key:</b>\n"
                f"<code>{esc(secret)}</code>\n\n"
                "👆 Key ကို နှိပ်ပြီး copy ယူပါ။\n"
                "Outline App ထဲမှာ <b>Add Server</b> → key ကို paste "
                "လုပ်ပြီး Connect လုပ်နိုင်ပါပြီ။\n\n"
                "⚠️ ဒီ key ကို သူများကို မမျှဝေပါနှင့်။"
            )
        else:
            account = json.loads(secret)
            body = (
                "🎬 <b>Your CapCut Pro Private Account:</b>\n\n"
                f"📧 Email: <code>{esc(account['email'])}</code>\n"
                f"🔑 Password: <code>{esc(account['password'])}</code>\n\n"
                "👆 Email / Password ကို နှိပ်ပြီး copy ယူနိုင်ပါတယ်။\n\n"
                "⚠️ ဒီ account info ကို သူများကို မမျှဝေပါနှင့်။"
            )
        return header + body + "\n\nကျေးဇူးတင်ပါတယ် 🙏"

    # -- update handling -----------------------------------------------------

    def handle_update(self, update):
        if "callback_query" in update:
            self.handle_callback(update["callback_query"])
        elif "message" in update:
            self.handle_message(update["message"])

    def handle_message(self, message):
        chat = message.get("chat", {})
        if chat.get("type") != "private":
            return  # ignore group messages; bot only serves private chats
        user = message.get("from", {})
        user_id = user.get("id")
        chat_id = chat.get("id")
        text = (message.get("text") or "").strip()
        is_new_user = self.register_user(user)

        if text.startswith("/myid"):
            self.send(chat_id, f"🆔 Your Telegram ID: <code>{user_id}</code>")
            return

        if text.startswith("/cancel"):
            self.sessions.pop(user_id, None)
            self.send(chat_id, "❌ Cancel လုပ်ပြီးပါပြီ။ အောက်က "
                               "🏠 Main Menu button နှိပ်ပြီး "
                               "အစက ပြန်စတင်နိုင်ပါတယ်။")
            return

        if text.startswith("/admin"):
            if self.is_admin(user_id):
                self.show_admin_menu(chat_id)
            else:
                self.send(chat_id, "⛔ Admin only ဖြစ်ပါတယ်။")
            return

        # Maintenance mode: customers are paused, admin keeps working.
        if self.maintenance_on() and not self.is_admin(user_id):
            self.send(chat_id, self.MAINTENANCE_TEXT)
            return

        if text.startswith("/start") or text.startswith("/menu") \
                or text in ("🏠 Main Menu", "🛍 ဝယ်ယူမယ်", "Main Menu"):
            self.sessions.pop(user_id, None)
            if not self.is_group_member(user_id):
                self.show_join_gate(chat_id)
            else:
                self.show_main_menu(chat_id, user_id)
                if is_new_user:
                    self.send_quick_keyboard(chat_id)
            return

        session = self.sessions.get(user_id)

        # Admin sending a custom alert
        if session and session.get("state") == "awaiting_alert":
            if not self.is_admin(user_id):
                self.sessions.pop(user_id, None)
                self.send(chat_id, "⛔ Admin only ဖြစ်ပါတယ်။")
                return
            self.handle_alert_input(chat_id, user_id, message)
            return

        # Admin adding stock
        if session and session.get("state") == "awaiting_stock":
            if not self.is_admin(user_id):
                self.sessions.pop(user_id, None)
                self.send(chat_id, "⛔ Admin only ဖြစ်ပါတယ်။")
                return
            self.handle_stock_input(chat_id, user_id, session, text)
            return

        # Customer sending payment screenshot
        if session and session.get("state") == "awaiting_screenshot":
            photos = message.get("photo") or []
            if not photos:
                self.send(
                    chat_id,
                    "📸 Payment <b>Screenshot (ဓာတ်ပုံ)</b> ကို ပို့ပေးပါ။\n"
                    "Cancel လုပ်လိုရင် /cancel နှိပ်ပါ။",
                )
                return
            if not self.is_group_member(user_id):
                self.sessions.pop(user_id, None)
                self.show_join_gate(chat_id)
                return
            if not self.admin_ids:
                self.send(chat_id, "⚠️ Admin setup မပြီးသေးပါ။ "
                                   "ခဏနေမှ ပြန်ကြိုးစားပေးပါ။")
                return
            screenshot_file_id = photos[-1]["file_id"]  # largest size
            order = self.create_order(user, session, screenshot_file_id)
            self.sessions.pop(user_id, None)
            notified = self.notify_admins_new_order(order)
            if notified == 0:
                log.warning("Order %s created but no admin could be "
                            "notified (admin must /start the bot first).",
                            order["id"])
            self.send(
                chat_id,
                "⏳ <b>Waiting for admin approved.......</b>\n\n"
                f"{self.order_summary_lines(order)}\n\n"
                "Admin စစ်ဆေးပြီးရင် info ကို ဒီ Bot ကနေ "
                "အလိုအလျောက် ပို့ပေးပါမယ်။",
                keyboard([[btn("🏠 Main Menu", "menu")]]),
            )
            return

        # Anything else
        if not self.is_group_member(user_id):
            self.show_join_gate(chat_id)
        else:
            self.show_main_menu(chat_id, user_id)

    def handle_stock_input(self, chat_id, user_id, session, text):
        product_key = session["product"]
        product = PRODUCTS[product_key]
        label, _price = product["packages"][session["pkg_idx"]]
        items = parse_stock(product["kind"], text)
        if not items:
            if product["kind"] == "outline":
                hint = ("❌ ss:// key မတွေ့ပါ။\n"
                        "Key ကို တစ်ကြောင်းလျှင် တစ်ခုနှုန်း "
                        "ပြန်ပို့ပေးပါ။ Cancel ဆိုရင် /cancel ပါ။")
            else:
                hint = ("❌ Format မှားနေပါတယ်။\n"
                        "<code>Email - example@gmail.com\n"
                        "Password - yourpassword</code>\n"
                        "ဒီ format အတိုင်း ပြန်ပို့ပေးပါ။ "
                        "Cancel ဆိုရင် /cancel ပါ။")
            self.send(chat_id, hint)
            return
        added, duplicates = self.add_stock(product_key, label, items)
        self.sessions.pop(user_id, None)
        text_out = (
            f"✅ <b>Stock Added</b>\n\n"
            f"📦 {esc(product['name'])} / {esc(label)}\n"
            f"➕ Added: <b>{added}</b>\n"
        )
        if duplicates:
            text_out += f"♻️ Duplicate (skip): <b>{duplicates}</b>\n"
        text_out += (
            f"📊 လက်ရှိ Stock: "
            f"<b>{self.stock_count(product_key, label)}</b>"
        )
        rows = [
            [btn("➕ Add More", f"stockpkg:{product_key}:{session['pkg_idx']}")],
            [btn("➕ Added Stock Menu", "stock")],
            [btn("🏠 Main Menu", "menu")],
        ]
        self.send(chat_id, text_out, keyboard(rows))

    def handle_alert_input(self, chat_id, user_id, message):
        text = (message.get("text") or "").strip()
        photos = message.get("photo") or []
        caption = (message.get("caption") or "").strip()
        if photos:
            alert_caption = "📢 <b>Alert</b>"
            if caption:
                alert_caption += f"\n\n{esc(caption)}"
            sent, failed, group_ok = self.broadcast_alert(
                photo_file_id=photos[-1]["file_id"],
                caption=alert_caption,
            )
        elif text:
            sent, failed, group_ok = self.broadcast_alert(
                text=f"📢 <b>Alert</b>\n\n{esc(text)}"
            )
        else:
            self.send(chat_id, "📢 Alert စာ သို့မဟုတ် ဓာတ်ပုံ ပို့ပေးပါ။ "
                               "Cancel ဆိုရင် /cancel ပါ။")
            return
        self.sessions.pop(user_id, None)
        self.send(
            chat_id,
            f"✅ <b>Alert ပို့ပြီးပါပြီ</b>\n\n"
            f"👥 User DM: <b>{sent}</b> ယောက်"
            + (f" (မရောက်: {failed})" if failed else "")
            + f"\n📌 Group post: <b>{'အောင်မြင်' if group_ok else 'မအောင်မြင်'}</b>",
            keyboard([
                [btn("📢 Alert Menu", "alert")],
                [btn("🏠 Main Menu", "menu")],
            ]),
        )

    def handle_callback(self, callback):
        callback_id = callback["id"]
        user = callback.get("from", {})
        user_id = user.get("id")
        self.register_user(user)
        message = callback.get("message", {})
        chat_id = message.get("chat", {}).get("id")
        message_id = message.get("message_id")
        data = callback.get("data", "")

        # --- admin order decisions (admin authority is enough) ---
        if data.startswith("approve:") or data.startswith("reject:"):
            if not self.is_admin(user_id):
                self.answer(callback_id, "⛔ Admin only ဖြစ်ပါတယ်။", True)
                return
            order_id = data.split(":", 1)[1]
            if data.startswith("approve:"):
                self.handle_approve(callback_id, chat_id, user_id, order_id)
            else:
                self.handle_reject(callback_id, user_id, order_id)
            return

        # --- admin stock management + alerts ---
        if data == "stock" or data.startswith("stockprod:") \
                or data.startswith("stockpkg:") or data == "stockcancel" \
                or data == "alert" or data.startswith("alert:") \
                or data == "adminmenu":
            if not self.is_admin(user_id):
                self.answer(callback_id, "⛔ Admin only ဖြစ်ပါတယ်။", True)
                return
            if data == "alert:off":
                self.set_maintenance(True)
                sent, failed, group_ok = self.broadcast_alert(
                    text=self.MAINTENANCE_TEXT)
                self.answer(callback_id,
                            f"🔴 Bot Off Alert ပို့ပြီး — User {sent} ယောက်")
                self.show_alert_menu(chat_id, message_id)
                return
            if data == "alert:on":
                self.set_maintenance(False)
                sent, failed, group_ok = self.broadcast_alert(
                    text=self.ONLINE_TEXT)
                self.answer(callback_id,
                            f"🟢 Bot On Alert ပို့ပြီး — User {sent} ယောက်")
                self.show_alert_menu(chat_id, message_id)
                return
            self.answer(callback_id)
            if data == "adminmenu":
                self.sessions.pop(user_id, None)
                self.show_admin_menu(chat_id, message_id)
            elif data == "alert":
                self.sessions.pop(user_id, None)
                self.show_alert_menu(chat_id, message_id)
            elif data == "alert:custom":
                self.sessions[user_id] = {"state": "awaiting_alert"}
                self.edit_or_send(
                    chat_id, message_id,
                    "✍️ <b>Custom Alert</b>\n\n"
                    "User တိုင်းနဲ့ Group ထဲ ပို့ချင်တဲ့ စာ သို့မဟုတ် "
                    "ဓာတ်ပုံကို အခု ပို့ပေးပါ။",
                    keyboard([[btn("❌ Cancel", "alert")]]),
                )
            elif data == "stock":
                self.sessions.pop(user_id, None)
                self.show_stock_menu(chat_id, message_id)
            elif data == "stockcancel":
                self.sessions.pop(user_id, None)
                self.show_stock_menu(chat_id, message_id)
            elif data.startswith("stockprod:"):
                self.show_stock_packages(chat_id, message_id,
                                         data.split(":", 1)[1])
            else:
                _tag, product_key, pkg_idx = data.split(":")
                self.prompt_stock_input(chat_id, message_id, user_id,
                                        product_key, int(pkg_idx))
            return

        # --- maintenance mode pauses customers ---
        if self.maintenance_on() and not self.is_admin(user_id):
            self.answer(
                callback_id,
                "🔴 Bot ကို ခဏ ပိတ်ထားပါတယ် (Maintenance)။ "
                "ပြန် On ရင် Alert ပို့ပေးပါမယ်။",
                show_alert=True,
            )
            return

        # --- verify button ---
        if data == "verify":
            if not self.is_group_member(user_id):
                self.answer(
                    callback_id,
                    "❌ Group မ Join ရသေးပါ။ အရင် Group Join ပြီးမှ "
                    "Verify နှိပ်ပါ။",
                    show_alert=True,
                )
                return
            self.answer(callback_id, "✅ Verified!")
            self.show_main_menu(chat_id, user_id, message_id)
            self.send_quick_keyboard(chat_id)
            return

        # --- everything below requires group membership ---
        if not self.is_group_member(user_id):
            self.answer(
                callback_id,
                "❌ Group မ Join ရသေးပါ။ အရင် Group Join ပေးပါ။",
                show_alert=True,
            )
            self.show_join_gate(chat_id, message_id)
            return

        # Out-of-stock packages cannot be ordered (check before
        # answering the callback so the alert popup can be shown).
        if data.startswith("pkg:") or data.startswith("pay:"):
            parts = data.split(":")
            product_key, pkg_idx = parts[1], int(parts[2])
            label = PRODUCTS[product_key]["packages"][pkg_idx][0]
            if self.stock_count(product_key, label) == 0:
                self.answer(
                    callback_id,
                    "❌ ဒီ package stock ကုန်နေပါတယ်။ ငွေ မလွှဲပါနှင့်ဦး။ "
                    "တခြား package ရွေးပါ သို့မဟုတ် stock "
                    "ပြန်ဖြည့်တာ စောင့်ပေးပါ။",
                    show_alert=True,
                )
                self.show_packages(chat_id, message_id, product_key)
                return

        self.answer(callback_id)

        if data == "menu":
            self.sessions.pop(user_id, None)
            self.show_main_menu(chat_id, user_id, message_id)
        elif data.startswith("prod:"):
            self.show_packages(chat_id, message_id, data.split(":", 1)[1])
        elif data.startswith("pkg:"):
            _tag, product_key, pkg_idx = data.split(":")
            self.show_payment(chat_id, message_id, product_key, int(pkg_idx))
        elif data.startswith("pay:"):
            _tag, product_key, pkg_idx, method = data.split(":")
            pkg_idx = int(pkg_idx)
            product = PRODUCTS[product_key]
            label, price = product["packages"][pkg_idx]
            pay = PAYMENT_METHODS[method]
            self.sessions[user_id] = {
                "state": "awaiting_screenshot",
                "product": product_key,
                "pkg_idx": pkg_idx,
                "payment": method,
            }
            text = (
                f"💳 <b>{pay['name']}</b> ဖြင့် ငွေလွှဲပါ\n\n"
                f"📦 {esc(product['name'])} / {esc(label)}\n"
                f"💰 Amount: <b>{money(price)}</b>\n"
                f"📱 {pay['name']} - <code>{pay['number']}</code>\n"
                f"👤 Pay Name - <b>{esc(PAY_NAME)}</b>\n\n"
                "ငွေလွှဲပြီးရင် <b>Screenshot ပို့ပေးပါ</b> 📸"
            )
            rows = [[btn("❌ Cancel Order", "menu")]]
            self.edit_or_send(chat_id, message_id, text, keyboard(rows))
        else:
            self.show_main_menu(chat_id, user_id, message_id)

    def handle_approve(self, callback_id, admin_chat_id, admin_id, order_id):
        # Atomically claim one stock item for this order.
        self.db.execute("BEGIN IMMEDIATE")
        try:
            order = self.get_order(order_id)
            if order is None:
                self.db.execute("ROLLBACK")
                self.answer(callback_id, "Order မတွေ့ပါ။", True)
                return
            if order["status"] != "pending":
                self.db.execute("ROLLBACK")
                self.answer(callback_id,
                            f"ဒီ order က {order['status']} ဖြစ်ပြီးသားပါ။",
                            True)
                return
            stock = self.db.execute(
                "SELECT * FROM stock WHERE product = ? AND "
                "package_label = ? AND status = 'available' "
                "ORDER BY id LIMIT 1",
                (order["product"], order["package_label"]),
            ).fetchone()
            if stock is None:
                self.db.execute("ROLLBACK")
                self.answer(
                    callback_id,
                    "❌ Stock ကုန်နေပါတယ်။ Added Stock မှာ အရင် "
                    "ထည့်ပြီးမှ Approved ပြန်နှိပ်ပါ။ Order က "
                    "pending အတိုင်း ကျန်နေပါမယ်။",
                    show_alert=True,
                )
                pkg_idx = next(
                    i for i, (label, _p)
                    in enumerate(PRODUCTS[order["product"]]["packages"])
                    if label == order["package_label"]
                )
                self.send(
                    admin_chat_id,
                    f"⚠️ <b>Stock ကုန်နေပါတယ်</b>\n\n"
                    f"{self.order_summary_lines(order)}\n\n"
                    "Stock ထည့်ပြီးမှ အပေါ်က order message မှာ "
                    "Approved ပြန်နှိပ်ပါ။",
                    keyboard([[
                        btn("➕ Added Stock",
                            f"stockpkg:{order['product']}:{pkg_idx}")
                    ]]),
                )
                return
            self.db.execute(
                "UPDATE stock SET status = 'delivered', order_id = ?, "
                "delivered_at = ? WHERE id = ?",
                (order_id, now_iso(), stock["id"]),
            )
            self.db.execute(
                "UPDATE orders SET status = 'approved', stock_id = ?, "
                "decided_by = ?, decided_at = ? WHERE id = ?",
                (stock["id"], admin_id, now_iso(), order_id),
            )
            self.db.execute("COMMIT")
        except Exception:
            try:
                self.db.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise

        order = self.get_order(order_id)
        pkg_idx = self.package_index(order["product"],
                                     order["package_label"])
        try:
            self.send(
                order["user_id"],
                self.delivery_text(order, stock["secret"]),
                keyboard([
                    [btn("🔁 ဒီ Package ကိုပဲ ပြန်ဝယ်မယ်",
                         f"pkg:{order['product']}:{pkg_idx}")],
                    [btn("🛍 နောက်ထပ်ဝယ်မယ်", "menu")],
                ]),
            )
        except TelegramError as exc:
            # User could not be reached (e.g. blocked the bot):
            # put the stock back and leave the order pending.
            self.db.execute(
                "UPDATE stock SET status = 'available', order_id = NULL, "
                "delivered_at = NULL WHERE id = ?", (stock["id"],))
            self.db.execute(
                "UPDATE orders SET status = 'pending', stock_id = NULL, "
                "decided_by = NULL, decided_at = NULL WHERE id = ?",
                (order_id,))
            self.answer(callback_id,
                        "⚠️ User ဆီ ပို့လို့မရပါ (bot ကို block ထားနိုင်ပါတယ်)။ "
                        "Stock ပြန်သိမ်းပြီး order ကို pending "
                        "ပြန်ထားလိုက်ပါတယ်။", True)
            log.warning("Delivery to %s failed: %s",
                        order["user_id"], exc.description)
            return

        self.answer(callback_id, "✅ Approved — info ပို့ပြီးပါပြီ။")
        self.update_admin_order_messages(order, "✅ <b>Approved</b>")
        # Announce the completed purchase in the group, and make sure
        # the buyer has the persistent quick keyboard for next time.
        self.post_purchase_to_group(order)
        self.send_quick_keyboard(order["user_id"])

    def handle_reject(self, callback_id, admin_id, order_id):
        order = self.get_order(order_id)
        if order is None:
            self.answer(callback_id, "Order မတွေ့ပါ။", True)
            return
        if order["status"] != "pending":
            self.answer(callback_id,
                        f"ဒီ order က {order['status']} ဖြစ်ပြီးသားပါ။", True)
            return
        self.db.execute(
            "UPDATE orders SET status = 'rejected', decided_by = ?, "
            "decided_at = ? WHERE id = ?",
            (admin_id, now_iso(), order_id),
        )
        order = self.get_order(order_id)
        try:
            self.send(
                order["user_id"],
                "❌ <b>Check Your Payment</b>\n\n"
                f"{self.order_summary_lines(order)}\n\n"
                "Payment ကို ပြန်စစ်ဆေးပြီး မှန်ကန်ရင် Screenshot "
                "အသစ်နဲ့ ပြန်လည် order တင်ပေးပါ။",
                keyboard([[btn("🏠 Main Menu", "menu")]]),
            )
        except TelegramError as exc:
            log.warning("Reject notice to %s failed: %s",
                        order["user_id"], exc.description)
        self.answer(callback_id, "❌ Rejected")
        self.update_admin_order_messages(order, "❌ <b>Rejected</b>")

    # -- polling -------------------------------------------------------------

    def run(self):
        me = self.api.call("getMe")
        log.info("Bot started: @%s (id %s)", me.get("username"), me.get("id"))
        if not self.admin_ids:
            log.warning("ADMIN_IDS is empty — send /myid to the bot, put "
                        "your ID in ADMIN_IDS in bot.py, then restart.")
        self.announce_online_if_needed()
        offset = self.get_offset()
        while True:
            try:
                updates = self.api.call("getUpdates", {
                    "offset": offset,
                    "timeout": 30,
                    "allowed_updates": ["message", "callback_query"],
                }) or []
            except TelegramError as exc:
                log.error("getUpdates failed: %s", exc.description)
                if exc.error_code == 409:
                    log.error("Another instance/webhook is using this token. "
                              "Stop the other copy, or use a dedicated "
                              "BotFather token for this bot.")
                time.sleep(5)
                continue
            for update in updates:
                offset = update["update_id"] + 1
                try:
                    self.handle_update(update)
                except Exception:
                    log.exception("Failed to handle update %s",
                                  update.get("update_id"))
                self.set_offset(offset)


def main():
    if BOT_TOKEN == "PASTE_BOT_TOKEN_HERE":
        print("BOT_TOKEN မထည့်ရသေးပါ။ bot.py အပေါ်ဆုံးက "
              "BOT_TOKEN နေရာမှာ @BotFather က ရတဲ့ token ကို "
              "ထည့်ပြီးမှ ပြန် run ပါ။")
        return
    bot = SaleBot(TelegramAPI(BOT_TOKEN))
    bot.run()


if __name__ == "__main__":
    main()
