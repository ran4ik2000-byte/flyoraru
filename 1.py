import os
import uuid
import time
import json
import threading
from datetime import datetime
from urllib.parse import urlparse, parse_qs
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
import urllib.request
import urllib.error

# ==============================================================================
# CONFIGURATION — SET YOUR TELEGRAM BOT TOKEN AND ADMIN CHAT ID
# ==============================================================================
BOT_TOKEN = os.environ.get("9209926069:AAFNSPprjP99OzeEQogSczUxBe2fGgnlrkA", "9209926069:AAFNSPprjP99OzeEQogSczUxBe2fGgnlrkA")
ADMIN_CHAT_ID = str(os.environ.get("6613834508", "6613834508"))
HOST = os.environ.get("FLYORA_HOST", "0.0.0.0")
PORT = int(os.environ.get("FLYORA_PORT", "8080"))
DOMAIN = os.environ.get("FLYORA_DOMAIN", "flyora.ru").strip().rstrip("/")
PUBLIC_URL = os.environ.get("FLYORA_PUBLIC_URL", f"http://{DOMAIN}").strip().rstrip("/")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
QR_DIR = os.path.join(BASE_DIR, "qr_codes")
DATA_FILE = os.path.join(BASE_DIR, "flyora_data.json")
os.makedirs(QR_DIR, exist_ok=True)

# ==============================================================================
# IN-MEMORY STATE (THREAD-SAFE + PERSISTENT JSON BACKUP)
# ==============================================================================
state_lock = threading.Lock()
active_admin_chat_id = ADMIN_CHAT_ID

orders = {}
support_sessions = {}
admin_pending_action = {}


def load_persistent_state():
    """Load saved orders and support sessions from disk if present."""
    global orders, support_sessions, active_admin_chat_id
    if not os.path.isfile(DATA_FILE):
        return
    try:
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            saved = json.load(f)
        if isinstance(saved.get("orders"), dict):
            orders = saved["orders"]
        if isinstance(saved.get("support_sessions"), dict):
            support_sessions = saved["support_sessions"]
        if saved.get("admin_chat_id") and (
            not active_admin_chat_id or active_admin_chat_id == "YOUR_ADMIN_CHAT_ID_HERE"
        ):
            active_admin_chat_id = str(saved["admin_chat_id"])
    except Exception as exc:
        print(f"[STATE LOAD ERROR] {exc}")


def save_persistent_state():
    """Persist orders and support sessions to flyora_data.json."""
    try:
        payload = {
            "admin_chat_id": active_admin_chat_id,
            "orders": orders,
            "support_sessions": support_sessions,
        }
        tmp_path = DATA_FILE + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, DATA_FILE)
    except Exception as exc:
        print(f"[STATE SAVE ERROR] {exc}")


load_persistent_state()


# ==============================================================================
# TELEGRAM BOT API HELPERS (NO EXTERNAL DEPENDENCIES REQUIRED)
# ==============================================================================
def tg_api_call(method: str, payload: dict):
    """Send a JSON request to the Telegram Bot API."""
    if not BOT_TOKEN or BOT_TOKEN == "YOUR_TELEGRAM_BOT_TOKEN_HERE":
        print(f"[WARN] BOT_TOKEN not set. Skipped Telegram call {method}: {payload}")
        return None
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        print(f"[TG ERROR] {method}: HTTP Error {exc.code}: {exc.reason}")
        return None
    except Exception as exc:
        print(f"[TG ERROR] {method}: {exc}")
        return None


def tg_download_file(file_id: str, dest_path: str) -> bool:
    """Download a photo/document sent by the admin in Telegram to local disk."""
    info = tg_api_call("getFile", {"file_id": file_id})
    if not info or not info.get("ok"):
        return False
    file_path = info["result"].get("file_path")
    if not file_path:
        return False
    download_url = f"https://api.telegram.org/file/bot{BOT_TOKEN}/{file_path}"
    try:
        urllib.request.urlretrieve(download_url, dest_path)
        return True
    except Exception as exc:
        print(f"[TG DOWNLOAD ERROR] {exc}")
        return False


def send_admin_message(text: str, reply_markup: dict = None):
    """Send a notification message with optional inline keyboard to the admin."""
    target_chat = active_admin_chat_id
    if not target_chat or target_chat == "YOUR_ADMIN_CHAT_ID_HERE":
        print(f"[WARN] ADMIN_CHAT_ID not set. Send /start to your bot in Telegram. Message:\n{text}")
        return
    payload = {
        "chat_id": target_chat,
        "text": text,
        "parse_mode": "HTML",
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    res = tg_api_call("sendMessage", payload)
    if res is None and BOT_TOKEN and BOT_TOKEN != "YOUR_TELEGRAM_BOT_TOKEN_HERE":
        print(
            f"[HINT] Если Telegram вернул 403 Forbidden для chat_id={target_chat}: "
            f"откройте вашего бота в Telegram, нажмите /start (или напишите ему сообщение) "
            f"и убедитесь, что бот не заблокирован."
        )


def telegram_polling_loop():
    """Background thread polling Telegram getUpdates for admin callbacks & replies."""
    if not BOT_TOKEN or BOT_TOKEN == "YOUR_TELEGRAM_BOT_TOKEN_HERE":
        print("[TG] Polling skipped: BOT_TOKEN is not configured.")
        return

    # Delete any webhook so getUpdates works cleanly
    tg_api_call("deleteWebhook", {"drop_pending_updates": False})

    offset = None
    conflict_count = 0
    print("[TG] Telegram polling thread started.")

    while True:
        try:
            params = {"timeout": 25, "allowed_updates": ["message", "callback_query"]}
            if offset is not None:
                params["offset"] = offset
            url = f"https://api.telegram.org/bot{BOT_TOKEN}/getUpdates"
            req = urllib.request.Request(
                url,
                data=json.dumps(params).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=35) as resp:
                data = json.loads(resp.read().decode("utf-8"))

            conflict_count = 0
            if data.get("ok") and isinstance(data.get("result"), list):
                for upd in data["result"]:
                    offset = upd["update_id"] + 1
                    try:
                        handle_telegram_update(upd)
                    except Exception as exc:
                        print(f"[TG HANDLE ERROR] {exc}")
        except urllib.error.HTTPError as exc:
            if exc.code == 409:
                conflict_count += 1
                backoff = min(30, 5 * conflict_count)
                print(
                    f"[TG POLLING] HTTP Error 409: Conflict (возможно, запущен ещё один экземпляр "
                    f"скрипта/бота с этим токеном). Повтор через {backoff} сек..."
                )
                time.sleep(backoff)
            else:
                print(f"[TG POLLING] HTTP Error {exc.code}: {exc.reason}")
                time.sleep(3)
        except Exception as exc:
            print(f"[TG POLLING] {exc}")
            time.sleep(3)


def handle_telegram_update(upd: dict):
    """Process inline button callbacks and admin messages (QR photo or reply text)."""
    global active_admin_chat_id

    # 1. Handle Inline Keyboard Button Clicks
    if "callback_query" in upd:
        cq = upd["callback_query"]
        cq_id = cq["id"]
        chat_id = str(cq["message"]["chat"]["id"])
        data = cq.get("data", "")

        tg_api_call("answerCallbackQuery", {"callback_query_id": cq_id})

        if (
            active_admin_chat_id
            and active_admin_chat_id != "YOUR_ADMIN_CHAT_ID_HERE"
            and chat_id != active_admin_chat_id
        ):
            return

        # Order: Admin wants to send QR code
        if data.startswith("qr_send:"):
            order_id = data.split(":", 1)[1]
            with state_lock:
                if order_id not in orders:
                    send_admin_message(f"❌ Заказ <code>{order_id}</code> не найден.")
                    return
                admin_pending_action[chat_id] = {"type": "await_qr", "targetId": order_id}
            send_admin_message(
                f"📷 Отправьте <b>фото QR-кода</b> (или изображение файлом) для заказа <code>{order_id}</code>."
            )

        # Order: Admin rejects/cancels payment
        elif data.startswith("qr_cancel:"):
            order_id = data.split(":", 1)[1]
            with state_lock:
                if order_id in orders:
                    orders[order_id]["status"] = "cancelled"
                admin_pending_action.pop(chat_id, None)
                save_persistent_state()
            send_admin_message(f"🚫 Оплата по заказу <code>{order_id}</code> отклонена.")

        # Support: Admin wants to reply to user
        elif data.startswith("sup_reply:"):
            session_id = data.split(":", 1)[1]
            with state_lock:
                admin_pending_action[chat_id] = {"type": "await_reply", "targetId": session_id}
            send_admin_message(
                f"✍️ Напишите текст ответа для пользователя (сессия <code>{session_id}</code>):"
            )

        # Support: Admin chooses NOT to reply / closes ticket
        elif data.startswith("sup_close:"):
            session_id = data.split(":", 1)[1]
            with state_lock:
                if session_id in support_sessions:
                    support_sessions[session_id]["closed"] = True
                admin_pending_action.pop(chat_id, None)
                save_persistent_state()
            send_admin_message(f"🔕 Обращение <code>{session_id}</code> закрыто без ответа.")

        return

    # 2. Handle incoming messages from Admin
    if "message" in upd:
        msg = upd["message"]
        chat_id = str(msg["chat"]["id"])
        text = (msg.get("text") or "").strip()

        if text == "/start":
            with state_lock:
                if (
                    not active_admin_chat_id
                    or active_admin_chat_id == "YOUR_ADMIN_CHAT_ID_HERE"
                    or active_admin_chat_id != chat_id
                ):
                    active_admin_chat_id = chat_id
                    save_persistent_state()
            send_admin_message(
                f"✅ <b>Flyora Admin Bot подключён</b>\nВаш Chat ID: <code>{chat_id}</code>\n"
                f"Сюда будут приходить запросы на оплату билетов (для отправки QR) и сообщения из чата поддержки."
            )
            return

        if (
            active_admin_chat_id
            and active_admin_chat_id != "YOUR_ADMIN_CHAT_ID_HERE"
            and chat_id != active_admin_chat_id
        ):
            return

        with state_lock:
            pending = admin_pending_action.get(chat_id)

        if not pending:
            return

        # Admin sends QR photo or image document
        if pending["type"] == "await_qr":
            order_id = pending["targetId"]
            file_id = None
            ext = ".jpg"

            if "photo" in msg and msg["photo"]:
                file_id = msg["photo"][-1]["file_id"]
                ext = ".jpg"
            elif "document" in msg and msg["document"]:
                doc = msg["document"]
                mime = doc.get("mime_type", "")
                if mime.startswith("image/"):
                    file_id = doc["file_id"]
                    ext = ".png" if "png" in mime else ".jpg"

            if not file_id:
                send_admin_message("⚠️ Пожалуйста, отправьте именно картинку/фото с QR-кодом.")
                return

            filename = f"{order_id}_{int(time.time())}{ext}"
            dest_path = os.path.join(QR_DIR, filename)
            if tg_download_file(file_id, dest_path):
                with state_lock:
                    if order_id in orders:
                        orders[order_id]["qrUrl"] = f"/qr/{filename}"
                        orders[order_id]["status"] = "qr_ready"
                    admin_pending_action.pop(chat_id, None)
                    save_persistent_state()
                send_admin_message(
                    f"✅ QR-код загружен и отображён на сайте для заказа <code>{order_id}</code>!"
                )
            else:
                send_admin_message("❌ Не удалось скачать изображение QR-кода из Telegram.")

        # Admin sends text reply to support chat
        elif pending["type"] == "await_reply":
            session_id = pending["targetId"]
            if not text:
                send_admin_message("⚠️ Отправьте текстовый ответ.")
                return

            now_str = datetime.now().strftime("%H:%M")
            with state_lock:
                sess = support_sessions.setdefault(
                    session_id, {"sessionId": session_id, "messages": [], "closed": False}
                )
                sess["closed"] = False
                sess["messages"].append(
                    {
                        "id": "bot_" + uuid.uuid4().hex[:10],
                        "from": "bot",
                        "text": text,
                        "time": now_str,
                    }
                )
                admin_pending_action.pop(chat_id, None)
                save_persistent_state()

            send_admin_message(f"✅ Ответ отправлен пользователю на сайт (<code>{session_id}</code>).")


# ==============================================================================
# HTTP SERVER FOR INDEX.HTML, QR IMAGES & REST API
# ==============================================================================
class FlyoraRequestHandler(BaseHTTPRequestHandler):
    def _send_json(self, code: int, payload: dict):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.end_headers()

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        # 1. Poll order status & QR URL
        if path == "/api/order-status":
            order_id = (qs.get("orderId") or [""])[0]
            with state_lock:
                order = orders.get(order_id)
            if not order:
                self._send_json(404, {"error": "Order not found"})
                return
            self._send_json(
                200,
                {
                    "orderId": order["orderId"],
                    "status": order["status"],
                    "qrUrl": order["qrUrl"],
                },
            )
            return

        # 2. Poll support chat messages
        if path == "/api/support-messages":
            session_id = (qs.get("sessionId") or [""])[0]
            with state_lock:
                sess = support_sessions.get(session_id)
                msgs = list(sess["messages"]) if sess else []
                closed = bool(sess["closed"]) if sess else False
            self._send_json(200, {"sessionId": session_id, "messages": msgs, "closed": closed})
            return

        # 3. Serve uploaded QR images
        if path.startswith("/qr/"):
            safe_name = os.path.basename(path)
            file_path = os.path.join(QR_DIR, safe_name)
            if os.path.isfile(file_path):
                ctype = "image/png" if safe_name.lower().endswith(".png") else "image/jpeg"
                with open(file_path, "rb") as f:
                    data = f.read()
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            self.send_error(404, "QR not found")
            return

        # 4. Serve static files (index.html, local flags, background)
        rel_path = "index.html" if path in ("/", "") else path.lstrip("/")
        safe_static = os.path.normpath(os.path.join(BASE_DIR, rel_path))
        if safe_static.startswith(BASE_DIR) and os.path.isfile(safe_static):
            ext = os.path.splitext(safe_static)[1].lower()
            mime_map = {
                ".html": "text/html; charset=utf-8",
                ".js": "application/javascript; charset=utf-8",
                ".css": "text/css; charset=utf-8",
                ".png": "image/png",
                ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg",
                ".webp": "image/webp",
                ".svg": "image/svg+xml",
            }
            ctype = mime_map.get(ext, "application/octet-stream")
            with open(safe_static, "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        if path.startswith("/assets/fonts/") or path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return

        self.send_error(404, "Not found")

    def log_message(self, format, *args):
        """Hide noisy 404 asset probe errors while keeping normal request logs."""
        if len(args) >= 2 and str(args[1]) in ("404", "204"):
            req_line = str(args[0])
            if any(token in req_line for token in ("zadni_fone", "flag_", "place_", "/assets/fonts/", "favicon.ico")):
                return
        super().log_message(format, *args)

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        content_len = int(self.headers.get("Content-Length", "0"))
        raw_body = self.rfile.read(content_len) if content_len > 0 else b"{}"
        try:
            body = json.loads(raw_body.decode("utf-8"))
        except Exception:
            body = {}

        # 1. User clicked "Оплатить" -> Create order & notify Telegram bot
        if path == "/api/create-order":
            order_id = "FLY-" + str(uuid.uuid4().int)[:6]
            amount = body.get("amount", 0)
            currency = body.get("currency", "RUB")
            fio = body.get("fio", "—")
            phone = body.get("phone", "—")
            email = body.get("email", "—")
            passengers = body.get("passengers", [])
            description = body.get("description", "Авиабилет Flyora")

            with state_lock:
                orders[order_id] = {
                    "orderId": order_id,
                    "amount": amount,
                    "currency": currency,
                    "fio": fio,
                    "phone": phone,
                    "email": email,
                    "passengers": passengers,
                    "description": description,
                    "status": "pending_qr",
                    "qrUrl": None,
                    "createdAt": datetime.now().strftime("%d.%m.%Y %H:%M"),
                }
                save_persistent_state()

            pax_lines = "\n".join(
                [
                    f"  {idx+1}. {p.get('fio','—')} | {p.get('phone','—')} | {p.get('email','—')}"
                    for idx, p in enumerate(passengers)
                ]
            ) or f"  1. {fio} | {phone} | {email}"

            tg_text = (
                f"💳 <b>Пользователь хочет оплатить билеты!</b>\n\n"
                f"🆔 Заказ: <code>{order_id}</code>\n"
                f"✈️ Рейс: <b>{description}</b>\n"
                f"💰 Сумма: <b>{amount} RUB</b> (валюта на сайте: {currency})\n"
                f"👤 Пассажиры:\n{pax_lines}\n\n"
                f"Нажмите кнопку ниже, чтобы отправить QR-код для оплаты на сайт:"
            )
            keyboard = {
                "inline_keyboard": [
                    [
                        {"text": "📷 Отправить QR-код", "callback_data": f"qr_send:{order_id}"},
                        {"text": "❌ Отклонить", "callback_data": f"qr_cancel:{order_id}"},
                    ]
                ]
            }
            send_admin_message(tg_text, keyboard)

            self._send_json(200, {"ok": True, "orderId": order_id, "status": "pending_qr"})
            return

        # 2. User clicked "Я оплатил" -> Notify Telegram bot
        if path == "/api/confirm-paid":
            order_id = body.get("orderId", "")
            with state_lock:
                order = orders.get(order_id)
                if order:
                    order["status"] = "paid"
                    save_persistent_state()
            if order:
                send_admin_message(
                    f"✅ <b>Пользователь нажал «Я оплатил»!</b>\n"
                    f"🆔 Заказ: <code>{order_id}</code>\n"
                    f"✈️ Рейс: <b>{order.get('description')}</b>\n"
                    f"💰 Сумма: <b>{order.get('amount')} RUB</b>\n"
                    f"👤 ФИО: {order.get('fio')} ({order.get('phone')})"
                )
            self._send_json(200, {"ok": True})
            return

        # 3. User wrote a message in Support Chat -> Forward to Telegram bot
        if path == "/api/support-send":
            session_id = body.get("sessionId") or "u_guest"
            text = (body.get("text") or "").strip()
            lang = body.get("lang", "ru")
            currency = body.get("currency", "RUB")

            if not text:
                self._send_json(400, {"error": "Empty message"})
                return

            now_str = datetime.now().strftime("%H:%M")
            with state_lock:
                sess = support_sessions.setdefault(
                    session_id, {"sessionId": session_id, "messages": [], "closed": False}
                )
                sess["closed"] = False
                sess["messages"].append(
                    {
                        "id": "usr_" + uuid.uuid4().hex[:10],
                        "from": "user",
                        "text": text,
                        "time": now_str,
                    }
                )
                save_persistent_state()

            tg_text = (
                f"💬 <b>Новое сообщение в поддержку Flyora</b>\n"
                f"🆔 Сессия: <code>{session_id}</code> | Язык: {lang.upper()} | Валюта: {currency}\n\n"
                f"📝 Сообщение:\n<blockquote>{text}</blockquote>"
            )
            keyboard = {
                "inline_keyboard": [
                    [
                        {"text": "✍️ Ответить", "callback_data": f"sup_reply:{session_id}"},
                        {"text": "🔕 Не отвечать / Закрыть", "callback_data": f"sup_close:{session_id}"},
                    ]
                ]
            }
            send_admin_message(tg_text, keyboard)

            self._send_json(200, {"ok": True})
            return

        self.send_error(404, "Endpoint not found")


def main():
    t_poll = threading.Thread(target=telegram_polling_loop, daemon=True)
    t_poll.start()

    server = ThreadingHTTPServer((HOST, PORT), FlyoraRequestHandler)
    print(f"============================================================")
    print(f"Flyora Server running on http://{HOST}:{PORT}")
    print(f"Domain URL: {PUBLIC_URL}/ (проксируйте порт 80 на {HOST}:{PORT})")
    print(f"Make sure BOT_TOKEN and ADMIN_CHAT_ID are configured.")
    print(f"============================================================")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down Flyora Server...")
        server.server_close()


if __name__ == "__main__":
    main()