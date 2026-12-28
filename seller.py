"""Private Telegram seller workflows. No customer text is evaluated as a command."""
import re
import secrets
from decimal import Decimal
from market import Market, STATES, require
from reports import Reports
from workbench import Workbench
from desk import Desk
from shop import Shop, ERRORS
from funpay import StoreError

NAV = {"📈 Поднять все мои лоты": "/raiseall", "📥 Входящие": "/inbox", "⚡ Автоматизация": "/tools",
       "🏠 Магазин": "/shop", "👥 Покупатели": "/buyers", "⭐ Отзывы": "/reviews", "🔔 Контроль": "/alerts",
       "📦 Заказы": "/orders", "📊 Статистика": "/stats", "💬 Чаты": "/chats",
       "🤖 Автоответы": "/auto", "🏷 Лоты": "/lots", "🎁 Автовыдача": "/stock"}
HOME = "↩️ В меню"


def keyboard(*rows):
    return {"keyboard": [[{"text": item} for item in row] for row in rows],
            "resize_keyboard": True, "is_persistent": True}


class Seller(Workbench, Desk):
    def __init__(self, panel):
        self.panel = panel
        self.api = Market(panel.account, panel.status)
        self.shop = Shop(self.api, panel.path.with_name(f"shop-{panel.owner}-{self.api.uid}.sqlite3"))
        self.buttons = {}
        self.prompt = None
        self.deadline = 0
        self.next_poll = 0
        self.next_report = 0
        self.reports = Reports(self.shop)
        self.failed = []
        self.batch = None

    def clear(self):
        self.buttons.clear()
        self.prompt = None
        self.deadline = 0

    def show(self, text, *rows, prompt=None, timeout=300):
        self.clear()
        self.deadline = self.panel.clock() + timeout
        self.prompt = prompt
        labels = []
        for row in rows:
            labels.append(tuple(row))
            self.buttons.update(row)
        self.panel.reply(text[:3800], keyboard(*labels, ("Отмена" if prompt or timeout == 60 else HOME,)))

    def confirm(self, text, apply):
        button = "✅ Подтвердить " + secrets.token_hex(3)
        self.show(text + "\n\nПодтверди в течение минуты.", {button: apply}, timeout=60)

    def poll(self):
        if self.deadline and self.panel.clock() >= self.deadline:
            self.clear()
        if self.batch:
            self.advance_batch()
        if self.panel.clock() < self.next_poll:
            return
        self.next_poll = self.panel.clock() + 60
        alerts = self.panel.prefs.alerts
        if not alerts and not any(self.shop.options("bump:").values()) and not self.shop.get("night") and not any(
                self.shop.options("lot:").values()) and not any(
                self.shop.options("rule:").values()) and not (self.shop.get("hello") or self.shop.get("thanks")):
            return
        notices, failures = self.shop.poll(self.panel.prefs)
        if not self.batch:
            notices.extend(self.tick_boost(self.panel.prefs))
        if alerts and self.panel.clock() >= self.next_report:
            self.next_report = self.panel.clock() + 600
            try:
                notices.extend(self.reports.schedule(self.api))
            except ERRORS:
                failures.append("контроль магазина")
        elif alerts and "контроль магазина" in self.failed:
            failures.append("контроль магазина")
        if failures != self.failed:
            self.failed = failures
            if self.panel.prefs.wants("errors"):
                notices.append("⚠️ Не обновились разделы — " + ", ".join(failures) + ". Проверь их вручную."
                               if failures else "🟢 Магазин снова обновляется.")
        if notices:
            message = ""
            for item in notices:
                if message and len(message) + len(item) > 3700:
                    self.panel.notify(message.rstrip())
                    message = ""
                message += item[:3650] + "\n\n"
            self.panel.notify(message.rstrip())

    def handle(self, cmd, text, message):
        routes = {"/inbox": self.inbox, "/tools": self.tools, "/preview": self.preview,
                  "/night": self.night, "/raise": self.boost, "/raiseall": self.raise_all, "/orders": self.orders, "/stats": self.reports_menu, "/shop": self.dashboard,
                  "/buyers": self.customers, "/reviews": self.reviews, "/alerts": self.alerts,
                  "/quick": self.snippets, "/slow": self.slow_orders,
                  "/chats": self.chats, "/auto": self.automation, "/lots": self.lots, "/stock": self.stock}
        action = routes.get(cmd)
        match = re.fullmatch(r"/(order|chat|lot|buyer)_([a-z0-9]{1,24})", cmd)
        if match:
            route = {"order": self.order, "chat": self.chat, "lot": self.lot, "buyer": self.customer}[match[1]]
            action = lambda: route(match[2].upper())
        if not action and not cmd.startswith("/"):
            if self.panel.clock() < self.deadline:
                action = self.buttons.get(text)
                if not action and self.prompt and not text.startswith("✅ Подтвердить"):
                    prompt = self.prompt
                    action = lambda: prompt(text, message)
            if not action:
                self.panel.reply("Выбор устарел. Открой нужный раздел заново.")
                self.clear()
                return True
        self.clear()
        if not action:
            return False
        try:
            require(not self.panel.account.is_key(text) and not re.search(r"\d{6,}:[\w-]{25,}", text),
                    "Не отправляй ключи и токены. Удали сообщение.")
            action()
        except ERRORS as exc:
            self.clear()
            message = str(exc) if isinstance(exc, StoreError) else "Не удалось выполнить операцию."
            if text.startswith("✅ Подтвердить"):
                message += "\nПеред повтором проверь результат на FunPay."
            self.panel.reply("⚠️ " + message)
        return True

    def listing(self, title, rows, index, line, refresh, extra=None, pick=None):
        chunk = rows[index:index+6]
        lines = [f"{title} · {len(rows)}"]
        lines.extend(line(row) for row in chunk)
        if not chunk:
            lines.append("Здесь пока пусто.")
        buttons = {}
        if index:
            buttons["◀️ Назад"] = lambda: self.listing(title, rows, index-6, line, refresh, extra, pick)
        buttons["🔄 Обновить список"] = refresh
        if index+6 < len(rows):
            buttons["Далее ▶️"] = lambda: self.listing(title, rows, index+6, line, refresh, extra, pick)
        actions = []
        if pick:
            for i, item in enumerate(chunk, 1):
                name, fn = pick(item)
                actions.append({f"{i} · {name[:32]}": fn})
        self.show("\n\n".join(lines), *actions, *([extra] if extra else []), buttons)

    def orders(self, active=False):
        rows = self.api.orders()
        if active:
            rows = [r for r in rows if r.state == "paid"]
        def line(o):
            return (f"{STATES[o.state]} · {o.amount} {o.currency} · /order_{o.id}\n"
                    f"{o.title[:100]}\n{o.buyer[:45]} · {o.date[:50]}")
        self.listing("📦 В работе" if active else "📦 Последние продажи", rows, 0, line,
                     lambda: self.orders(active), {"Все" if active else "Только в работе": lambda: self.orders(not active),
                                                  "Найти по номеру": self.find_order},
                     pick=lambda r: (f"#{r.id} · {r.buyer}", lambda: self.order(r.id)))

    def find_order(self):
        self.show("Введи номер заказа без #.", prompt=lambda text, m: self.order(text.lstrip("#").upper()))

    def order(self, key):
        data = self.api.order(key)
        buyer, node = data["buyer"], data["chat"]["node_name"]
        require(self.api.peer(node) == int(buyer["user_id"]))
        lines = [f"📦 #{key} · {STATES.get(data['status'], 'Проверь на сайте')}",
                 str(data.get("description") or "")[:350], f"{data['amount']} {data['currency']} · {buyer['name']}",
                 "https://funpay.com/orders/" + key + "/"]
        actions = {"💬 Чат заказа": lambda: self.thread(node, buyer["name"])}
        review = data.get("review") or {}
        rating = review.get("rating")
        if rating in range(1, 6) and not review.get("hidden"):
            lines.extend(["", "⭐" * rating, str(review.get("text") or "")[:500]])
            if review.get("reply"):
                lines.append("Ответ уже есть.")
            else:
                actions["⭐ Ответить"] = lambda: self.review(key, rating)
        self.show("\n".join(lines), actions, {"👤 Покупатель": lambda: self.customer(str(buyer["user_id"]), buyer["name"]),
                                             "📦 К списку": self.orders}, {"📥 Входящие": self.inbox})

    def review(self, key, stars):
        suggestion = self.shop.template(str(stars))
        def draft(text, msg=None):
            require(1 <= len(text) <= 900)
            def post():
                self.api.review(key, stars, text)
                with self.shop.db:
                    self.shop.db.execute("UPDATE sales SET answered=1 WHERE k=?", (key,))
                self.panel.reply("✅ Ответ опубликован.")
            self.confirm(f"Опубликовать ответ на {stars} ⭐ по заказу #{key}?\n\n{text}", post)
        self.show("Предложенный ответ\n\n" + suggestion + "\n\nМожно отправить свой текст.",
                  {"Использовать шаблон": lambda: draft(suggestion)}, prompt=draft)

    def chats(self, unread=False):
        rows = [c for c in self.api.chats() if not unread or c.unread]
        def line(c):
            return f"{'🔵' if c.unread else '⚪'} {c.name[:50]} · /chat_{c.id}\n{c.preview[:160]}"
        self.listing("💬 Непрочитанные" if unread else "💬 Последние чаты", rows, 0, line,
                     lambda: self.chats(unread), {"Все" if unread else "Непрочитанные": lambda: self.chats(not unread)},
                     pick=lambda c: (c.name, lambda: self.thread(c.node, c.name)))

    def chat(self, cid):
        chat = next((c for c in self.api.chats() if c.id == cid), None)
        require(chat, "Чат уже вне списка. Открой /chats.")
        self.thread(chat.node, chat.name)

    def thread(self, node, name):
        history = self.api.history(node)
        lines = [f"💬 {name} · https://funpay.com/chat/?node={node}"]
        for _, uid, text in history[-8:]:
            who = "Я" if uid == self.api.uid else name[:40] if uid == self.api.peer(node) else "FunPay"
            lines.append(who + " › " + (text[:300] or "Вложение или событие"))
        def draft(text, msg):
            require(len(text) <= 1200, "Сократи ответ до 1200 символов.")
            def send():
                self.api.send(node, text)
                self.panel.reply("✅ Сообщение отправлено.")
            self.confirm(f"Отправить {name} в чат {node}?\n\n{text}", send)
        self.show("\n\n".join(lines), {"✍️ Ответить": lambda: self.show(f"Напиши ответ для {name}.", prompt=draft),
                                      "⚡ Быстрый ответ": lambda: self.snippets(draft, name)},
                  {"👤 Покупатель": lambda: self.customer(str(self.api.peer(node)), name),
                   "💬 К списку": self.chats}, {"📥 Входящие": self.inbox})

    def automation(self):
        def toggle(key, label):
            on = bool(self.shop.get(key))
            def change():
                if not on:
                    self.shop.baseline(key == "hello")
                self.shop.set(key, "" if on else "on")
                self.automation()
            if on:
                change()
            else:
                self.confirm(f"Включить «{label}»?\n\n{self.shop.template(key)}\n\n"
                             "Отключи такой же ответ в Cardinal, чтобы не было дублей.", change)
        def edit(key):
            def save(text, msg):
                require(len(text) <= 800, "Сократи текст до 800 символов.")
                def apply():
                    self.shop.set("template:" + key, text)
                    self.automation()
                self.confirm("Сохранить текст автоответа?\n\n" + text, apply)
            self.show("Пришли новый текст. {buyer} — имя, {order} — номер для благодарности.", prompt=save)
        rows, lines = [], ["🤖 Автоответы", "Приветствие — раз в сутки на чат. Благодарность — после подтверждения заказа."]
        for key, label in (("hello", "Приветствие"), ("thanks", "Благодарность")):
            mark = "🟢" if self.shop.get(key) else "⚪"
            lines.append(f"{mark} {label}\n{self.shop.template(key)}")
            rows.append({mark + " " + label: lambda k=key, l=label: toggle(k, l),
                         "✏️ " + label: lambda k=key: edit(k)})
        self.show("\n\n".join(lines), *rows, {"⚡ Правила": self.rules, "⭐ Шаблоны отзывов": self.templates},
                  {"🌙 Ночной режим": self.night, "🧪 Проверить ответ": self.preview})

    def templates(self):
        def edit(key):
            def save(text, msg):
                require(len(text) <= 800)
                self.shop.set("template:" + key, text)
                self.templates()
            self.show(f"Новый ответ для {key} ⭐", prompt=save)
        self.show("Выбери оценку для изменения. Публикация вручную из заказа.\n\n" +
                  "\n\n".join(k+" ⭐ "+self.shop.template(k)[:400] for k in "12345"),
                  {k+" ⭐": lambda key=k: edit(key) for k in "12345"})

    def rules(self):
        active = {k[5:]: v for k, v in self.shop.options("rule:").items() if v}
        lines = ["⚡ Точное совпадение без учёта регистра. Приоритет выше приветствия."]
        def add(text, msg):
            trigger, sep, answer = text.partition("=")
            trigger, answer = trigger.strip().casefold(), answer.strip()
            require(sep and 0 < len(trigger) <= 40 and 0 < len(answer) <= 800 and "\n" not in trigger
                    and (trigger in active or len(active) < 10), "Проверь формат. Доступно до 10 правил.")
            def apply():
                self.shop.baseline(True)
                self.shop.set("rule:" + trigger, answer)
                self.rules()
            self.confirm(f"Включить ответ на «{trigger}»?\n\n{answer}\n\nПроверь, что Cardinal не отвечает на ту же фразу.", apply)
        def remove(key):
            self.shop.set("rule:" + key, "")
            self.rules()
        rows = [{"➕ Правило": lambda: self.show("Пришли фразу и ответ в формате\n!срок = Обычно 5–10 минут.", prompt=add)}]
        for i, (k, v) in enumerate(active.items(), 1):
            lines.append(f"{i}. {k} → {v[:190]}")
            rows.append({f"Убрать правило {i}": lambda key=k: remove(key)})
        self.show("\n\n".join(lines), *rows)

    def lots(self):
        def line(item):
            key, title, price, count, native = item
            action = "⚡ FunPay" if native else "/lot_" + key
            return f"{action} · {price} · {count or '—'} шт.\n{title[:140]}\nhttps://funpay.com/lots/offer?id={key}"
        self.listing("🏷 Обычные лоты в профиле", self.api.lots(), 0, line, self.lots,
                     {"🔎 Лот по ID": lambda: self.show("Введи ID своего лота, в том числе скрытого.",
                                                        prompt=lambda t, m: self.lot(t)), "📈 Поднять": self.boost},
                     pick=lambda r: (r[1] or r[0], lambda: self.lot(r[0])))

    def lot(self, key):
        fields = self.api.editor(key)
        title = fields.get("fields[summary][ru]") or fields.get("fields[summary][en]") or ""
        active = bool(fields["active"])
        label = "Скрыть" if active else "Опубликовать"
        def change(field, value, caption):
            def apply():
                self.api.change(fields, field, value)
                self.panel.reply(f"✅ Изменение лота {key} проверено. /lot_{key}")
            self.confirm(f"Лот {key} · {title[:120]}\n{caption}", apply)
        def number(field, label):
            def draft(text, msg):
                value = text.replace(",", ".")
                require(re.fullmatch(r"\d{1,8}(\.\d{1,2})?" if field == "price" else r"\d{1,8}", value)
                        and Decimal(value) > 0, "Введи положительное число.")
                change(field, value, f"{label} · {fields[field]} → {value}")
            self.show(f"{label} сейчас — {fields[field]}. Введи новое значение.", prompt=draft)
        actions = {"💰 Цена": lambda: number("price", "Цена продавца")}
        if "amount" in fields:
            actions["📦 Остаток"] = lambda: number("amount", "Количество")
        self.show(f"🏷 Лот {key} · {'включён' if active else 'скрыт'}\n{title[:250]}\n"
                  f"Цена продавца — {fields['price']}\nКоличество — {fields.get('amount') or '—'}\n"
                  f"https://funpay.com/lots/offerEdit?offer={key}", actions,
                  {label: lambda: change("active", "" if active else "on", label + " лот?"),
                   "🎁 Склад": lambda: self.warehouse(key)})

    def stock(self):
        lots = self.shop.db.execute("SELECT DISTINCT lot FROM stock ORDER BY lot").fetchall()
        def line(lot):
            flag = "🟢" if self.shop.get("lot:" + lot) else "⚪"
            return f"{flag} /lot_{lot} · {self.shop.available(lot)} шт."
        def journal():
            rows = [f"/order_{k.split(':')[1]} · " + ("✅ отправлено" if state == "sent" else "⚠️ проверь чат")
                    for k, state in self.shop.journal()]
            self.panel.reply("Журнал выдачи\n\n" + ("\n".join(rows) or "Выдач пока нет."))
        def stop():
            for key in self.shop.options("lot:"):
                self.shop.set(key, "")
            self.stock()
        self.listing("🎁 Склад Raven · для добавления открой лот", [lot for (lot,) in lots], 0,
                     line, self.stock, {"🏷 К лотам": self.lots, "🧾 Журнал": journal,
                     "⏸ Стоп": lambda: self.confirm("Остановить выдачу по всем лотам?", stop)},
                     pick=lambda lot: (line(lot), lambda: self.warehouse(lot)))

    def warehouse(self, key):
        setting = "lot:" + key
        enabled = bool(self.shop.get(setting))
        def toggle():
            def apply():
                self.api.editor(key)
                require(self.shop.available(key), "Сначала добавь товар.")
                self.shop.baseline(False)
                self.shop.set(setting, "on")
                self.warehouse(key)
            if enabled:
                self.shop.set(setting, "")
                self.warehouse(key)
            else:
                self.confirm(f"Включить выдачу лота {key} в чат покупателя? Один код на единицу заказа. "
                             "Только новые оплаты при открытой панели. Отключи выдачу этого лота в Cardinal.", apply)
        def add(text, msg):
            self.panel.erase(msg)
            codes = [line.strip() for line in text.splitlines() if line.strip()]
            require(1 <= len(codes) <= 50 and all(len(c) <= 200 for c in codes), "До 50 строк по 200 символов.")
            def save():
                self.shop.load(key, codes)
                self.warehouse(key)
            self.confirm(f"Добавить {len(codes)} строк в лот {key}? Дубликаты пропущу. Проверь удаление сообщения.", save)
        def reconcile():
            fields = self.api.editor(key)
            count = self.shop.available(key)
            if count:
                require("amount" in fields, "У лота нет поля количества.")
                field, value = "amount", str(count)
                caption = f"Изменить остаток на FunPay с {fields['amount']} на {count} шт.?"
            else:
                require(fields["active"], "Кодов нет, лот уже скрыт.")
                field, value = "active", ""
                caption = "Свободных кодов нет. Скрыть предложение на FunPay?"
            def apply():
                require(self.shop.available(key) == count, "Остаток склада изменился. Повтори сверку.")
                self.api.change(fields, field, value)
                self.warehouse(key)
            self.confirm(f"Лот {key} · {caption}", apply)
        self.show(f"🎁 Лот {key} · {'выдача включена' if enabled else 'выдача выключена'}\n"
                  f"Свободно — {self.shop.available(key)} шт.\nОстаток на сайте регулируется отдельно.",
                  {"➕ Загрузить коды": lambda: self.show("Только товарные коды, по одному в строке. "
                    "До 50 строк. Они пройдут через Telegram и будут храниться открыто на хостинге. "
                    "Не присылай пароли, токены или ключи доступа.", prompt=add)},
                  {"⏸ Выключить" if enabled else "▶️ Включить выдачу": toggle},
                  {"🔄 Сверить с FunPay": reconcile, "🎁 К складу": self.stock})
