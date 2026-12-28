"""FunPayRaven • Telegram owner panel and FunPay connectivity monitor."""
import json
import os
import re
import secrets
import time
from datetime import datetime, timezone
from http.client import HTTPSConnection, HTTPException

from dataclasses import replace
from pathlib import Path

from access import Access
from funpay import FunPay, MESSAGES, StoreError
from preferences import CHANNELS, SOUND, Preferences, read_preferences, write_preferences

from seller import NAV, Seller, keyboard
from shop import ERRORS
from market import Market

VERSION = "0.7.0"


MENU = keyboard(("📥 Входящие", "🏠 Магазин"), ("📦 Заказы", "💬 Чаты"),
                ("🏷 Лоты", "🎁 Автовыдача"), ("📊 Статистика", "👥 Покупатели"),
                ("📈 Поднять все мои лоты",), ("⭐ Отзывы", "⚡ Автоматизация"), ("👤 Мой аккаунт", "⚙️ Настройки"))
LOGIN = keyboard(("🔗 Подключить FunPay",), ("⚙️ Настройки", "ℹ️ Помощь"), ("🚪 Выйти",))
LOCKED = {"remove_keyboard": True}
CONFIRM = keyboard(("Подтвердить выход", "Отмена"))
COMMANDS = {**NAV, "📡 Статус": "/status", "🔄 Проверить": "/check",
            "👤 Мой аккаунт": "/profile", "👤 Профиль": "/profile", "ℹ️ Помощь": "/help",
            "🔐 Войти": "/login", "🔗 Подключить FunPay": "/connect",
            "🔑 Сменить пароль": "/password", "🔒 Закрыть панель": "/lock", "🔄 Обновить сессию": "/refresh",
            "⚙️ Настройки": "/settings", "🚪 Выйти": "/logout",
            "Подтвердить выход": "/confirm", "Отмена": "/start", "↩️ В меню": "/start",
            "🔕 Отключить уведомления": "/mute", "🔔 Включить уведомления": "/unmute",
            "5 мин": "/interval5", "15 мин": "/interval15", "30 мин": "/interval30"}
COMMANDS.update({"🔔 Уведомления": "/notifications", "🔊 Обычный": "/sound_normal",
                 "🔇 Без звука": "/sound_silent", "🌙 23–8 МСК": "/sound_night"})
for key, label in CHANNELS.items():
    for icon in ("🟢", "⚪"):
        COMMANDS[f"{icon} {label}"] = "/notify_" + key

HELP = ("🐦‍⬛ FunPayRaven · Помощь\n\n"
        "/notifications — события и звук\n/raiseall — поднять все обычные лоты\n"
        "/menu — главное меню\n/inbox — требует внимания\n/tools — автоматизация и пауза\n"
        "/raise — поднятие лотов\n/night — ночной режим\n/preview — проверить автоответ\n"
        "/shop — сводка магазина\n/buyers — покупатели и заметки\n/reviews — отзывы без ответа\n"
        "/quick — быстрые ответы\n/alerts — контроль магазина\n/slow — долгие заказы\n"
        "/orders — заказы и отзывы\n/stats — статистика\n/chats — переписка\n"
        "/auto — автоответы\n/lots — цены и остатки\n/stock — автовыдача\n"
        "/login — войти в панель\n/connect — подключить FunPay по ключу из BotHost\n/profile — профиль и общий баланс\n"
        "/status — последняя проверка\n/check — проверить сейчас\n"
        "/refresh — обновить сессию\n/settings — уведомления и интервал\n"
        "/password — сменить пароль\n/lock — закрыть панель\n/logout — выйти из Raven\n/id — мой Telegram ID\n\n"
        "Вход использует golden_key из переменных хостинга. Не отправляй ключ в Telegram.")


def log(message):
    print(message, flush=True)


class TelegramError(Exception):
    def __init__(self, code, wait=0):
        self.code, self.wait = code, wait
        super().__init__(f"Telegram HTTP {code}")


class Telegram:
    def __init__(self, token):
        if not re.fullmatch(r"[0-9]+:[\w-]{25,}", token, re.ASCII):
            raise SystemExit("Проверь BOT_TOKEN в настройках хостинга.")
        self._token = token

    def sales_file(self, chat_id, content):
        boundary = "raven" + secrets.token_hex(18)
        header = (f'--{boundary}\r\nContent-Disposition: form-data; name="chat_id"\r\n\r\n{chat_id}\r\n'
                  f'--{boundary}\r\nContent-Disposition: form-data; name="document"; filename="raven-sales.csv"\r\n'
                  'Content-Type: text/csv; charset=utf-8\r\n\r\n')
        body = header.encode() + content + f"\r\n--{boundary}--\r\n".encode()
        return self.request("sendDocument", body, "multipart/form-data; boundary=" + boundary)

    def call(self, method, **params):
        return self.request(method, json.dumps(params).encode(), "application/json")

    def request(self, method, body, content_type):
        conn = HTTPSConnection("api.telegram.org", timeout=35)
        try:
            conn.request("POST", f"/bot{self._token}/{method}",
                         body=body, headers={"Content-Type": content_type})
            res = conn.getresponse()
            raw = res.read(4 * 1024 * 1024)
            try:
                reply = json.loads(raw)
            except ValueError:
                raise TelegramError(res.status) from None
            if not isinstance(reply, dict):
                raise TelegramError(res.status)
            if res.status != 200 or not reply.get("ok"):
                wait = (reply.get("parameters") or {}).get("retry_after", 0)
                raise TelegramError(reply.get("error_code", res.status), int(wait))
            return reply["result"]
        finally:
            conn.close()

    def send(self, chat_id, text, menu=True, silent=False):
        args = {"chat_id": chat_id, "text": text,
                "link_preview_options": {"is_disabled": True}}
        if silent:
            args["disable_notification"] = True
        if menu:
            args["reply_markup"] = MENU if menu is True else menu
        return self.call("sendMessage", **args)


class Panel:
    def __init__(self, tg, account, owner, clock=time.monotonic, path=None, store=False):
        self.tg, self.account, self.owner = tg, account, owner
        self.path = path
        self.store = store
        self.seller = None
        self.probed = False
        self.keys = {}
        self.menu_id = None
        self.edit_id = None
        self.access = Access((path or Path("data/raven-settings.json")).with_name("raven-access.json"),
                             owner, clock)
        self.prefs = read_preferences(path) if path else Preferences()
        self.confirm_until = 0
        self.clock = clock
        self.status = None
        self.stamp = ""
        self.last = float("-inf")
        self.next_check = 0
        self.notified = None
        self.pending = False

    def menu(self):
        if not self.access.open:
            return LOCKED
        return MENU if self.prefs.active and self.status and self.status.code == "ok" else LOGIN

    def reply(self, text, menu=None):
        menu = menu or self.menu()
        self.keys.clear()
        self.menu_id = None
        if not (self.store and self.access.open and "keyboard" in menu):
            self.tg.send(self.owner, text, menu=menu)
            return
        nonce = secrets.token_urlsafe(9)
        buttons = []
        for row in menu["keyboard"]:
            buttons.append([])
            for item in row:
                label = item["text"]
                key = f"{nonce}.{len(self.keys)}"
                self.keys[key] = label
                buttons[-1].append({"text": label, "callback_data": key})
        markup = {"inline_keyboard": buttons}
        if self.edit_id:
            try:
                self.tg.call("editMessageText", chat_id=self.owner, message_id=self.edit_id,
                             text=text, reply_markup=markup, link_preview_options={"is_disabled": True})
                self.menu_id = self.edit_id
                return
            except TelegramError as exc:
                if exc.code != 400:
                    raise
        sent = self.tg.send(self.owner, text, menu=markup)
        if isinstance(sent, dict):
            self.menu_id = sent.get("message_id")

    def callback(self, query):
        msg, sender = query.get("message") or {}, query.get("from") or {}
        chat = msg.get("chat") or {}
        if (not self.owner or sender.get("id") != self.owner or sender.get("is_bot")
                or chat.get("type") != "private" or chat.get("id") != self.owner or not query.get("id")):
            return
        key = query.get("data")
        label = self.keys.get(key) if self.access.open and isinstance(key, str) else None
        if not label or not self.menu_id or msg.get("message_id") != self.menu_id:
            self.tg.call("answerCallbackQuery", callback_query_id=query["id"],
                         text="Открой актуальное меню командой /menu.")
            return
        self.tg.call("answerCallbackQuery", callback_query_id=query["id"])
        self.keys.clear()
        self.edit_id = self.menu_id
        try:
            self.handle({"message": {"chat": chat, "from": sender, "text": label}})
        finally:
            self.edit_id = None

    def save(self, **changes):
        updated = replace(self.prefs, **changes)
        try:
            if self.path:
                write_preferences(self.path, updated)
        except OSError:
            self.reply("Не удалось сохранить настройки. Проверь доступ к папке data на хостинге.")
            return False
        self.prefs = updated
        return True

    def settings(self):
        toggle = "🔕 Отключить уведомления" if self.prefs.alerts else "🔔 Включить уведомления"
        state = "включены" if self.prefs.alerts else "отключены"
        mode = "активны" if self.prefs.active else "приостановлены"
        self.reply(f"⚙️ FunPayRaven {VERSION}\n\nПроверки {mode} · каждые {self.prefs.minutes} мин\n"
                   f"Уведомления {state} · магазин обновляется раз в минуту при открытой панели\n\nВыбери интервал или измени уведомления.",
                   keyboard(("🔔 Уведомления", toggle), ("5 мин", "15 мин", "30 мин"),
                            ("🔔 Контроль", "📡 Статус"), ("🔄 Обновить сессию", "ℹ️ Помощь"),
                            ("🔑 Сменить пароль", "🔒 Закрыть панель"), ("🚪 Выйти", "↩️ В меню")))

    def notifications(self):
        prefs = self.prefs
        toggle = "🔕 Отключить уведомления" if prefs.alerts else "🔔 Включить уведомления"
        labels = [("⚪ " if k in prefs.disabled else "🟢 ") + label for k, label in CHANNELS.items()]
        rows = [labels[i:i+2] for i in range(0, len(labels), 2)]
        self.reply("🔔 Уведомления · " + ("включены" if prefs.alerts else "отключены") +
                   "\nЗвук · " + SOUND[prefs.sound] +
                   "\n\n🟢 Включено   ⚪ Выключено\n"
                   "Нажми на событие для переключения. «Текст сообщений» управляет предпросмотром сообщения покупателя. "
                   "В тихие часы уведомления приходят без звука.\n\n"
                   "В «Контроле» доступны отзывы, склад, долгие заказы и вечерняя сводка. "
                   "Общий выключатель сохраняет выбор. Автоматизация продолжает работать.",
                   keyboard((toggle,), *rows, ("🔊 Обычный", "🔇 Без звука", "🌙 23–8 МСК"),
                            ("🔔 Контроль", "⚙️ Настройки"), ("↩️ В меню",)))

    def notify(self, text):
        if self.prefs.alerts and self.access.open:
            self.tg.send(self.owner, text, menu=False, silent=self.prefs.silent())

    def refresh(self):
        self.status = self.account.check()
        if self.seller and (self.status.code != "ok" or self.status.uid != self.seller.api.uid):
            self.close_store()
        if self.store and self.status.code == "ok" and not self.probed:
            self.probed = True
            market = Market(self.account, self.status)
            for name, read in (("Заказы", market.orders), ("Чаты", market.chats), ("Лоты", market.lots)):
                try:
                    read()
                    log(name + " • ok")
                except ERRORS as exc:
                    reason = str(exc) if isinstance(exc, StoreError) else type(exc).__name__
                    log(name + " • нет данных · " + reason)
        self.stamp = datetime.now(timezone.utc).strftime("%d.%m %H:%M UTC")
        self.last = self.clock()
        self.next_check = max(self.last + self.prefs.minutes * 60, self.account.retry_at)
        log("Проверка FunPay • " + self.status.code)
        self.pending = (self.prefs.wants("session") and self.status.code != self.notified
                        and (self.notified is not None or self.status.code != "ok"))
        if self.notified is None and self.status.code == "ok":
            self.notified = "ok"

    def report(self, profile=False):
        status = self.status
        rows = [f"🐦‍⬛ FunPayRaven · {VERSION}", "", MESSAGES[status.code]]
        if status.code == "ok":
            rows.append(f"👤 {status.name} · ID {status.uid}")
            if self.store and not profile:
                rows.append("\n📥 Входящие — заказы, чаты и отзывы")
                rows.append("⚡ Автоматизация — ответы, выдача и поднятие")
                if self.seller and self.seller.shop.get("paused"):
                    rows.append("⏸ Автоматические действия на паузе")
            if profile:
                amounts = "  ·  ".join(status.balances) or "нет данных"
                rows.extend(["", "Общий баланс", amounts, "", f"https://funpay.com/users/{status.uid}/"])
        rows.extend(["", "Проверено " + self.stamp])
        return "\n".join(rows)

    def send_status(self, prefix="", profile=False):
        self.reply(prefix + self.report(profile))
        self.notified = self.status.code
        self.pending = False

    def close_store(self):
        if self.seller:
            self.seller.shop.db.close()
            self.seller = None

    def erase(self, msg):
        if msg.get("message_id"):
            try:
                return self.tg.call("deleteMessage", chat_id=self.owner, message_id=msg["message_id"])
            except (TelegramError, HTTPException, OSError, ValueError):
                pass
        return False

    def ensure_store(self):
        if self.store and self.access.open and self.prefs.active and self.status and self.status.code == "ok":
            if self.seller is None:
                self.seller = Seller(self)
            return True
        return False

    def tick(self):
        if not self.owner or not self.prefs.active:
            return
        if self.clock() >= self.next_check:
            self.refresh()
        try:
            if self.ensure_store():
                self.seller.poll()
        except ERRORS:
            log("Магазин • проверка недоступна")
        if self.pending and self.access.open:
            try:
                self.notify(("Связь восстановлена\n" if self.status.code == "ok" else "") + self.report())
                self.notified = self.status.code
                self.pending = False
            except TelegramError as exc:
                if exc.code not in (400, 403):
                    raise
                # Telegram cannot initiate a private conversation. Wait for /start.
                self.pending = False
                self.notified = self.status.code
                log("Открой личный чат бота и нажми /start для уведомлений.")

    def handle(self, update):
        if update.get("callback_query"):
            self.callback(update["callback_query"])
            return
        msg = update.get("message") or {}
        chat, sender = msg.get("chat") or {}, msg.get("from") or {}
        uid = sender.get("id")
        if (chat.get("type") != "private" or type(uid) is not int or uid <= 0
                or chat.get("id") != uid or sender.get("is_bot")):
            return
        text = (msg.get("text") or "").strip()
        if not text:
            return
        cmd = COMMANDS.get(text, text.split()[0].split("@")[0].lower())
        if cmd == "/menu":
            cmd = "/start"
        if not self.owner:
            if cmd in ("/id", "/start"):
                self.tg.send(uid, f"Твой Telegram ID — {uid}.\n"
                             "Укажи его в OWNER_ID на хостинге и перезапусти бота. "
                             "До этого доступ к FunPay отключён.", menu=False)
            return
        if uid != self.owner:
            if cmd == "/id":
                self.tg.send(uid, f"Твой Telegram ID — {uid}.", menu=False)
            return
        if cmd == "/id":
            if self.seller:
                self.seller.clear()
            self.reply(f"Твой Telegram ID — {uid}.")
            return
        if not self.access.open:
            if (not self.access.stage or text.startswith("/") or text in COMMANDS):
                self.reply(self.access.begin())
                return
            deleted = self.erase(msg)
            if self.account.is_key(text) or re.fullmatch(r"[0-9]+:[\w-]{25,}", text):
                result = "Не отправляй ключи и токены. Введи отдельный пароль Raven."
            else:
                result = self.access.enter(msg["text"])
            if not deleted:
                result += "\nУдали сообщение с паролем вручную."
            if not self.access.open:
                self.reply(result)
                return
            if not self.prefs.active and not self.save(active=True):
                return
            if self.status is None or self.clock() - self.last >= 20:
                self.refresh()
            self.send_status(result + "\n\n")
            return
        if cmd != "/confirm":
            self.confirm_until = 0
        if self.store:
            try:
                if self.ensure_store() and self.seller.handle(cmd, text, msg):
                    return
            except ERRORS:
                log("Магазин • проверь папку data")
                if cmd in NAV.values():
                    self.reply("Магазин недоступен. Проверь папку data.")
                    return
            if cmd in NAV.values():
                self.reply("Сначала подключи FunPay через /connect.")
                return
            if cmd in ("/lock", "/password", "/confirm"):
                self.close_store()
        if cmd == "/lock":
            self.access.lock()
            self.reply("🔒 Панель закрыта. Автоответы и выдача приостановлены. Войти снова — /login.")
        elif cmd == "/password":
            self.reply(self.access.begin(change=True))
        elif cmd == "/settings":
            self.settings()
        elif cmd == "/notifications":
            self.notifications()
        elif cmd.startswith("/notify_") and cmd[8:] in CHANNELS:
            key = cmd[8:]
            disabled = set(self.prefs.disabled) ^ {key}
            if self.save(disabled=tuple(sorted(disabled))):
                if key == "session":
                    self.pending = False
                    self.notified = self.status.code if self.status else None
                self.notifications()
        elif cmd.startswith("/sound_") and cmd[7:] in SOUND:
            if self.save(sound=cmd[7:]):
                self.notifications()
        elif cmd in ("/mute", "/unmute"):
            if self.save(alerts=cmd == "/unmute"):
                self.pending = False
                if self.seller:
                    self.seller.next_poll = 0
                    self.seller.next_report = 0
                self.notified = self.status.code if self.status else None
                self.notifications()
        elif cmd in ("/interval5", "/interval15", "/interval30"):
            if self.save(minutes=int(cmd.removeprefix("/interval"))):
                self.next_check = max(self.last + self.prefs.minutes * 60, self.account.retry_at)
                self.settings()
        elif cmd == "/logout":
            if not self.prefs.active:
                self.reply(MESSAGES["paused"])
                return
            self.confirm_until = self.clock() + 60
            self.reply("Выйти из FunPay в Raven?\n\nПроверки остановятся. Сессия Raven будет "
                       "очищена. Ключ в BotHost и другие устройства останутся без изменений.\n\n"
                       "Подтверди выход в течение минуты.", CONFIRM)
        elif cmd == "/confirm":
            if not self.confirm_until or self.clock() >= self.confirm_until:
                self.reply("Нет активного подтверждения. Для выхода нажми /logout.")
                return
            self.confirm_until = 0
            if self.save(active=False):
                self.account.reset_session()
                self.status, self.notified, self.pending = None, None, False
                self.stamp = ""
                self.last = float("-inf")
                self.access.lock()
                self.reply("Выход выполнен. Проверки остановлены. Чтобы войти снова, нажми /login.")
        elif cmd in ("/start", "/login", "/connect", "/refresh", "/check", "/status", "/profile", "/balance"):
            if cmd == "/connect":
                cmd = "/login"
            if not self.prefs.active and cmd != "/login":
                self.reply(MESSAGES["paused"])
                return
            force = cmd in ("/login", "/refresh")
            now = self.clock()
            if now < self.account.retry_at and cmd in ("/login", "/refresh", "/check"):
                self.reply(MESSAGES["limited"])
                return
            if force and now - self.last < 20 and self.status and self.status.code == "ok":
                self.reply("Повтори обновление через 20 секунд.\n\n" + self.report())
                return
            if not self.prefs.active and not self.save(active=True):
                return
            if not self.status or (cmd in ("/check", "/refresh", "/login")
                                   and now - self.last >= 20 and now >= self.account.retry_at):
                if force:
                    self.account.reset_session()
                self.refresh()
            self.send_status(profile=cmd in ("/profile", "/balance", "/login"))
        else:
            self.reply(HELP)


def run(env):
    token = env.get("BOT_TOKEN", "").strip() or env.get("TELEGRAM_BOT_TOKEN", "").strip()
    tg = Telegram(token)
    owner = env.get("OWNER_ID", "").strip()
    if owner and not re.fullmatch(r"[1-9][0-9]{0,15}", owner):
        raise SystemExit("OWNER_ID должен быть числовым Telegram ID владельца.")
    key = next((env[n].strip() for n in ("golden_key", "FUNPAY_GOLDEN_KEY", "GOLDEN_KEY")
                if env.get(n, "").strip()), "")
    prefs = Path(__file__).resolve().parent / "data" / "raven-settings.json"
    panel = Panel(tg, FunPay(key), int(owner) if owner else None, path=prefs, store=True)
    log(f"FunPayRaven {VERSION} • " + ("владелец задан" if owner else "ожидаю привязку"))
    if owner:
        log("Панель закрыта • для входа отправь /start.")
    if not owner:
        log("Режим настройки. Отправь /id в личном чате и сохрани OWNER_ID в BotHost.")
    offset, delay, ready = 0, 2, False
    while True:
        try:
            if not ready:
                identity = tg.call("getMe")
                if tg.call("getWebhookInfo").get("url"):
                    raise SystemExit("У этого токена есть webhook. Используй отдельного Telegram-бота.")
                username = identity.get("username", "")
                label = " @" + username if re.fullmatch(r"[a-zA-Z0-9_]{5,32}", username) else ""
                log(f"FunPayRaven • Telegram подключён{label}.")
                ready = True
            panel.tick()
            timeout = 2 if panel.seller and panel.seller.batch else 20
            updates = tg.call("getUpdates", offset=offset, timeout=timeout, limit=20,
                              allowed_updates=["message", "callback_query"])
            for update in updates:
                offset = update["update_id"] + 1
                panel.handle(update)
            delay = 2
        except (OSError, HTTPException, TelegramError, ValueError, KeyError, TypeError) as exc:
            code = getattr(exc, "code", 0)
            if code == 409:
                raise SystemExit("Токен уже используется. Останови вторую копию или укажи отдельный BOT_TOKEN.") from None
            if code in (401, 404):
                raise SystemExit("Telegram отклонил BOT_TOKEN. Проверь токен в BotHost.") from None
            # Exceptions may contain request URLs with credentials. Never print them.
            wait = max(delay, getattr(exc, "wait", 0))
            log(f"Ошибка связи с Telegram. Повтор через {wait} с.")
            time.sleep(wait)
            delay = min(delay * 2, 60)


if __name__ == "__main__":
    try:
        run(os.environ)
    except KeyboardInterrupt:
        pass
    except Exception:
        raise SystemExit("Не удалось запустить FunPayRaven. Проверь настройки и доступ к сети.") from None
