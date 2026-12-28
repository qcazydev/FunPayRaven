"""Per-owner local store and guarded automation. Single polling process."""
import hashlib
import sqlite3
import time
from datetime import datetime
from decimal import Decimal
from http.client import HTTPException

from funpay import StoreError
from market import STATES, require
from reports import now
from preferences import wants

ERRORS = (StoreError, OSError, HTTPException, sqlite3.Error, ValueError, TypeError,
          KeyError, AttributeError, IndexError, ArithmeticError, RecursionError)
DEFAULTS = {
    "night": "Привет, {buyer}! Сейчас я не на связи. Вернусь после {end} МСК и отвечу здесь.",
    "hello": "Привет, {buyer}! Спасибо за сообщение. Напиши, пожалуйста, какой товар тебя интересует.",
    "thanks": "Спасибо за подтверждение заказа #{order}! Если появятся вопросы, напиши сюда.",
    "1": "Жаль, что заказ тебя разочаровал. Напиши в чат заказа, чтобы я мог разобраться.",
    "2": "Спасибо за обратную связь. Уточни в чате, что пошло не так. Постараюсь помочь.",
    "3": "Спасибо за отзыв! Что можно улучшить? Буду рад подробностям в чате.",
    "4": "Спасибо за покупку и оценку! Буду рад узнать, чего не хватило до пяти звёзд.",
    "5": "Спасибо за пять звёзд! Приятно, что всё понравилось. До новых встреч!",
}


class Shop:
    def __init__(self, market, path):
        self.market = market
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.executescript("""
            PRAGMA secure_delete=ON;
            CREATE TABLE IF NOT EXISTS options(k TEXT PRIMARY KEY, v TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS stock(id INTEGER PRIMARY KEY, lot TEXT, code TEXT,
                fingerprint TEXT UNIQUE, sale TEXT);
            CREATE TABLE IF NOT EXISTS actions(k TEXT PRIMARY KEY, stamp INTEGER, state TEXT);
        """)
        self.reset()

    def reset(self):
        self.since = time.time()
        self.previous = self.contacts = None

    def baseline(self, chats):
        # Exclude existing unread messages and orders when first enabling a feature.
        if chats and not (self.get("hello") or self.get("night") or any(self.options("rule:").values())):
            self.contacts = {c.id: c.last for c in self.market.chats()}
        if not chats and not (self.get("thanks") or any(self.options("lot:").values())):
            self.previous = {s.id: s.state for s in self.market.orders()}
            self.since = time.time()

    def get(self, key, default=""):
        row = self.db.execute("SELECT v FROM options WHERE k=?", (key,)).fetchone()
        return row[0] if row else default

    def set(self, key, value):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO options VALUES(?,?)", (key, value))
            if key.startswith("lot:") and value:
                self.db.execute("INSERT OR REPLACE INTO options VALUES(?,?)",
                                ("since:" + key[4:], str(time.time())))

    def options(self, prefix):
        return dict(self.db.execute("SELECT k,v FROM options WHERE k LIKE ? ORDER BY k", (prefix + "%",)))

    def template(self, key):
        return self.get("template:" + key, DEFAULTS[key])

    def available(self, lot):
        return self.db.execute("SELECT COUNT(*) FROM stock WHERE lot=? AND sale IS NULL", (lot,)).fetchone()[0]

    def load(self, lot, codes):
        with self.db:
            for code in codes:
                self.db.execute("INSERT OR IGNORE INTO stock(lot,code,fingerprint) VALUES(?,?,?)",
                                (lot, code, hashlib.sha256(code.encode()).hexdigest()))

    def reserve(self, key, seconds=None):
        with self.db:
            if seconds:
                self.db.execute("DELETE FROM actions WHERE k=? AND stamp<?", (key, time.time()-seconds))
            return self.db.execute("INSERT OR IGNORE INTO actions VALUES(?,?,'pending')",
                                   (key, int(time.time()))).rowcount == 1

    def finish(self, key):
        with self.db:
            self.db.execute("UPDATE actions SET state='sent' WHERE k=?", (key,))
            self.db.execute("UPDATE stock SET code=NULL WHERE sale=?", (key,))

    def journal(self):
        return list(self.db.execute("SELECT k,state FROM actions WHERE k LIKE 'delivery:%' ORDER BY stamp DESC LIMIT 15"))

    def deliver(self, sale):
        if self.get("paused") or not any(self.options("lot:").values()):
            return ""
        row = self.market.order(sale.id)
        details = row.get("type_data") or {}
        lot = str(details.get("offer_id") or "")
        if self.get("lot:" + lot) != "on":
            return ""
        node = row["chat"]["node_name"]
        count = Decimal(str(details.get("amount")))
        created = datetime.fromisoformat(row["created_at"].replace("Z", "+00:00"))
        require(created.tzinfo and max(self.since, float(self.get("since:" + lot, "0"))) <= created.timestamp() <= time.time()+30
                and row["status"] == "paid" and row["section"]["type_id"] == "lot"
                and not details.get("secrets") and 1 <= count <= 50 and count == int(count)
                and self.market.peer(node) == int(row["buyer"]["user_id"]),
                "Проверь оплату, количество и способ выдачи на сайте.")
        # Refuse orders that already use native FunPay delivery.
        self.market.editor(lot)
        fresh = self.market.order(sale.id)
        require(fresh["status"] == "paid" and fresh.get("type_data") == details
                and fresh["chat"]["node_name"] == node and fresh["buyer"]["user_id"] == row["buyer"]["user_id"])
        key = "delivery:" + sale.id
        # Commit before the network call. An ambiguous timeout never recycles a code.
        with self.db:
            if not self.db.execute("INSERT OR IGNORE INTO actions VALUES(?,?,'pending')",
                                   (key, int(time.time()))).rowcount:
                return ""
            items = self.db.execute("SELECT id,code FROM stock WHERE lot=? AND sale IS NULL ORDER BY id LIMIT ?",
                                    (lot, int(count))).fetchall()
            require(len(items) == count, "Недостаточно кодов. Обработай заказ вручную.")
            message = f"Заказ #{sale.id} · твой товар\n" + "\n".join(code for _, code in items)
            require(len(message) <= 1500, "Слишком длинная выдача. Обработай заказ вручную.")
            self.db.executemany("UPDATE stock SET sale=? WHERE id=?", [(key, i) for i, _ in items])
        self.market.send(node, message)
        self.finish(key)
        return f"✅ Выдано {int(count)} шт. по #{sale.id}. Остаток лота {lot} — {self.available(lot)}."

    def thank(self, sale):
        if self.get("paused") or not self.get("thanks"):
            return ""
        row = self.market.order(sale.id)
        node = row["chat"]["node_name"]
        require(row["status"] == "closed" and self.market.peer(node) == int(row["buyer"]["user_id"]))
        if self.get("quiet:" + str(row["buyer"]["user_id"])):
            return ""
        key = "thanks:" + sale.id
        if self.reserve(key):
            self.market.send(node, self.template("thanks").replace("{order}", sale.id).replace("{buyer}", sale.buyer))
            self.finish(key)
            return f"✅ Благодарность за #{sale.id} отправлена."
        return ""

    def check_orders(self, notices, alerts):
        rows = self.market.orders()
        old = self.previous
        self.previous = {s.id: s.state for s in rows}
        if old is None:
            return
        for sale in rows:
            before = old.get(sale.id)
            if before == sale.state:
                continue
            event = "refund" if sale.state in ("refunded", "partially_refunded") else sale.state
            if wants(alerts, event):
                notices.append(f"{STATES[sale.state]} · {sale.amount} {sale.currency} · /order_{sale.id}")
            try:
                if not before and sale.state == "paid":
                    delivered = self.deliver(sale)
                    if delivered and wants(alerts, "delivery"):
                        notices.append(delivered)
                elif before == "paid" and sale.state == "closed":
                    thanked = self.thank(sale)
                    if thanked and wants(alerts, "thanks"):
                        notices.append(thanked)
            except ERRORS as exc:
                why = str(exc) if isinstance(exc, StoreError) else "Проверь заказ и чат вручную."
                if wants(alerts, "errors"):
                    notices.append(f"⚠️ /order_{sale.id} · {why} Автоповтора нет.")

    def reply_plan(self, text, buyer, at=None):
        if self.get("paused"):
            return "", ""
        start, end = self.get("hours", "23:00-09:00").split("-")
        clock = (at or now()).strftime("%H:%M")
        night = start <= clock < end if start < end else clock >= start or clock < end
        answer = self.get("rule:" + text.strip().casefold())
        if answer:
            source = "rule"
        elif self.get("night") and night:
            source, answer = "night", self.template("night")
        elif self.get("hello"):
            source, answer = "hello", self.template("hello")
        else:
            return "", ""
        return source, answer.replace("{end}", end).replace("{buyer}", buyer)

    def respond(self, chat):
        if self.get("quiet:" + str(self.market.peer(chat.node))):
            return
        if self.get("paused"):
            return
        enabled = self.get("hello") or self.get("night")
        rules = self.options("rule:")
        if not enabled and not any(rules.values()):
            return
        history = self.market.history(chat.node)
        if not history:
            return
        mid, author, text = history[-1]
        if mid != chat.last or author != self.market.peer(chat.node) or not text:
            return
        source, answer = self.reply_plan(text, chat.name)
        if not answer:
            return
        if not self.reserve(f"reply:{chat.id}:{mid}"):
            return
        if not self.reserve(f"cooldown:{chat.id}", 60):
            return
        if source != "rule" and not self.reserve(f"{source}:{chat.id}", 86400):
            return
        self.market.send(chat.node, answer)
        self.finish(f"reply:{chat.id}:{mid}")

    def check_chats(self, notices, alerts):
        chats = self.market.chats()
        old = self.contacts
        self.contacts = {c.id: c.last for c in chats}
        if old is None:
            return
        high = max(old.values(), default=0)
        for c in chats:
            if not c.unread or not c.last or c.last <= old.get(c.id, high):
                continue
            if wants(alerts, "chat"):
                preview = f"\n{c.preview[:110]}" if wants(alerts, "preview") else ""
                notices.append(f"💬 {c.name[:50]} · /chat_{c.id}{preview}")
            try:
                self.respond(c)
            except ERRORS:
                if wants(alerts, "errors"):
                    notices.append(f"⚠️ Проверь ответ вручную · /chat_{c.id}")

    def poll(self, alerts):
        notices, failures = [], []
        for name, check in (("заказы", self.check_orders), ("чаты", self.check_chats)):
            try:
                check(notices, alerts)
            except ERRORS:
                failures.append(name)
        return [s for s in notices if s], failures
