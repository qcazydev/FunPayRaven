"""FunPayRaven • Telegram owner panel and FunPay connectivity monitor."""
import json
import os
import re
import time
from datetime import datetime, timezone
from http.client import HTTPSConnection, HTTPException

from funpay import FunPay, MESSAGES

INTERVAL = 300
MENU = {"keyboard": [[{"text": "📡 Статус"}, {"text": "🔄 Проверить"}],
                     [{"text": "👤 Профиль"}, {"text": "ℹ️ Помощь"}]],
        "resize_keyboard": True, "is_persistent": True}
COMMANDS = {"📡 Статус": "/status", "🔄 Проверить": "/check",
            "👤 Профиль": "/profile", "ℹ️ Помощь": "/help"}
HELP = ("FunPayRaven · Помощь\n\n"
        "/status — последняя проверка\n/check — обновить сейчас\n"
        "/profile — открыть профиль FunPay\n/id — мой Telegram ID\n\n"
        "Проверяю связь каждые 5 минут. Если доступ пропадёт или вернётся, "
        "сообщу здесь. При ограничении запросов подожду дольше.\n\n"
        "Ключ и токен указывай только на хостинге. Никогда не присылай их в чат.")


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

    def call(self, method, **params):
        conn = HTTPSConnection("api.telegram.org", timeout=35)
        try:
            conn.request("POST", f"/bot{self._token}/{method}",
                         body=json.dumps(params).encode(),
                         headers={"Content-Type": "application/json"})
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

    def send(self, chat_id, text, menu=True):
        args = {"chat_id": chat_id, "text": text,
                "link_preview_options": {"is_disabled": True}}
        if menu:
            args["reply_markup"] = MENU
        self.call("sendMessage", **args)


class Panel:
    def __init__(self, tg, account, owner, clock=time.monotonic):
        self.tg, self.account, self.owner = tg, account, owner
        self.clock = clock
        self.status = None
        self.stamp = ""
        self.last = float("-inf")
        self.next_check = 0
        self.notified = None
        self.pending = False

    def refresh(self):
        self.status = self.account.check()
        self.stamp = datetime.now(timezone.utc).strftime("%d.%m %H:%M UTC")
        self.last = self.clock()
        self.next_check = max(self.last + INTERVAL, self.account.retry_at)
        log("Проверка FunPay • " + self.status.code)
        self.pending = (self.status.code != self.notified
                        and (self.notified is not None or self.status.code != "ok"))
        if self.notified is None and self.status.code == "ok":
            self.notified = "ok"

    def report(self, profile=False):
        status = self.status
        rows = ["FunPayRaven", "", MESSAGES[status.code]]
        if status.code == "ok":
            rows.append(f"👤 {status.name} · ID {status.uid}")
            if profile:
                rows.append(f"https://funpay.com/users/{status.uid}/")
        rows.extend(["", "Проверено " + self.stamp])
        return "\n".join(rows)

    def send_status(self, prefix="", profile=False):
        self.tg.send(self.owner, prefix + self.report(profile))
        self.notified = self.status.code
        self.pending = False

    def tick(self):
        if not self.owner:
            return
        if self.clock() >= self.next_check:
            self.refresh()
        if self.pending:
            try:
                self.send_status("Связь восстановлена\n" if self.status.code == "ok" else "")
            except TelegramError as exc:
                if exc.code not in (400, 403):
                    raise
                # Telegram cannot initiate a private conversation. Wait for /start.
                self.pending = False
                self.notified = self.status.code
                log("Открой личный чат бота и нажми /start для уведомлений.")

    def handle(self, update):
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
        if not self.owner:
            if cmd in ("/id", "/start"):
                self.tg.send(uid, f"Твой Telegram ID — {uid}.\n"
                             "Укажи его в OWNER_ID на хостинге и перезапусти бота. "
                             "До этого доступ к FunPay отключён.", menu=False)
            return
        if uid != self.owner:
            return
        if cmd == "/id":
            self.tg.send(uid, f"Твой Telegram ID — {uid}.")
        elif cmd in ("/start", "/check", "/status", "/profile"):
            if not self.status or (cmd == "/check" and self.clock() - self.last >= 20
                                   and self.clock() >= self.account.retry_at):
                self.refresh()
            self.send_status(profile=cmd == "/profile")
        else:
            self.tg.send(uid, HELP)


def run(env):
    token = env.get("BOT_TOKEN", "").strip() or env.get("TELEGRAM_BOT_TOKEN", "").strip()
    tg = Telegram(token)
    owner = env.get("OWNER_ID", "").strip()
    if owner and not re.fullmatch(r"[1-9][0-9]{0,15}", owner):
        raise SystemExit("OWNER_ID должен быть числовым Telegram ID владельца.")
    key = next((env[n].strip() for n in ("golden_key", "FUNPAY_GOLDEN_KEY", "GOLDEN_KEY")
                if env.get(n, "").strip()), "")
    panel = Panel(tg, FunPay(key), int(owner) if owner else None)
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
            updates = tg.call("getUpdates", offset=offset, timeout=20, limit=20,
                              allowed_updates=["message"])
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
