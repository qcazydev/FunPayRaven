"""Inbox and the shop's opt-in controls."""
from datetime import datetime
import re
import time

from market import require
from reports import MSK
from shop import ERRORS


class Desk:
    def inbox(self):
        items = []
        unavailable = []
        try:
            rows = self.update_history()
            for row in rows:
                if row.state == "paid":
                    items.append((f"📦 #{row.key}", f"{row.name} · {row.amount} {row.currency}",
                                  lambda k=row.key: self.order(k)))
                if row.rating and not row.answered:
                    items.append((f"⭐ {row.rating}/5 · #{row.key}", row.name,
                                  lambda k=row.key: self.order(k)))
        except ERRORS:
            unavailable.append("продажи и отзывы")
        try:
            for c in self.api.chats():
                if c.unread:
                    items.append((f"💬 {c.name[:28]}", c.preview[:110],
                                  lambda chat=c: self.thread(chat.node, chat.name)))
        except ERRORS:
            unavailable.append("чаты")
        for key, state in self.shop.journal():
            if state == "pending":
                order = key.partition(":")[2]
                items.insert(0, (f"⚠️ Выдача #{order}", "Сверь отправку с чатом",
                                 lambda k=order: self.order(k)))
        for lot, count in self.reports.low():
            items.append((f"🎁 Лот {lot}", f"Осталось кодов · {count}", lambda k=lot: self.warehouse(k)))
        title = "📥 Входящие"
        if unavailable:
            title += "\nНе удалось обновить — " + ", ".join(unavailable)
        self.listing(title, items, 0, lambda item: f"{item[0]}\n{item[1]}", self.inbox,
                     pick=lambda item: (item[0], item[2]))

    def tools(self):
        paused = self.shop.get("paused")
        active = lambda name: "🟢" if self.shop.get(name) else "⚪"
        counts = {prefix: sum(bool(v) for v in self.shop.options(prefix).values())
                  for prefix in ("rule:", "lot:", "bump:")}
        title = "⏸ Автоматизация на паузе" if paused else "⚡ Автоматизация"
        text = (f"{title}\n\n{active('hello')} Приветствие   {active('night')} Ночной ответ\n"
                f"{active('thanks')} Благодарность   ·   правил {counts['rule:']}\n"
                f"Автовыдача · {counts['lot:']} лотов\nАвтоподнятие · {counts['bump:']} разделов\n\n"
                "Пауза останавливает все автоматические действия на FunPay. Чтение и ручное управление остаются.")
        def toggle():
            if paused:
                def apply():
                    self.shop.reset()
                    self.shop.set("paused", "")
                    self.next_poll = 0
                    self.tools()
                self.confirm("Возобновить включённые функции? Старые заказы и сообщения будут пропущены. "
                             "Поднятие может сработать сразу.", apply)
            else:
                self.shop.set("paused", "on")
                self.tools()
        self.show(text, {"🤖 Автоответы": self.automation, "🌙 Ночной режим": self.night},
                  {"🧪 Проверить ответ": self.preview, "📈 Поднятие": self.boost},
                  {"🎁 Автовыдача": self.stock, "🔔 Контроль": self.alerts},
                  {"▶️ Возобновить" if paused else "⏸ Пауза всех автоматизаций": toggle})

    def night(self):
        on = self.shop.get("night")
        hours = self.shop.get("hours", "23:00-09:00")
        def update(key, value):
            def apply():
                if key == "night" and value:
                    self.shop.baseline(True)
                self.shop.set(key, value)
                self.night()
            caption = self.shop.template("night") if key == "night" else value
            self.confirm("Применить ночную настройку?\n\n" + caption, apply)
        def toggle():
            if on:
                self.shop.set("night", "")
                self.night()
            else:
                update("night", "on")
        def schedule(text, msg):
            value = text.replace(" ", "").replace("–", "-")
            hour = r"(?:[01]\d|2[0-3]):[0-5]\d"
            require(re.fullmatch(hour + "-" + hour, value) and value[:5] != value[-5:],
                    "Нужны два разных времени, например 22:30-08:00.")
            update("hours", value)
        def edit(text, msg):
            require(len(text) <= 800, "Сократи текст до 800 символов.")
            update("template:night", text)
        self.show(f"🌙 Ночной режим · {'включён' if on else 'выключен'}\n{hours} МСК\n\n"
                  f"{self.shop.template('night')}\n\nТочная фраза важнее ночного ответа. "
                  "Ночной ответ заменяет приветствие и срабатывает раз в сутки на чат.",
                  {"⏰ Время": lambda: self.show("Часы по Москве, например 23:00-09:00.", prompt=schedule),
                   "✏️ Текст": lambda: self.show("Введи текст. {buyer} — имя, {end} — время возвращения.", prompt=edit)},
                  {"Отключить ночь" if on else "Включить ночь": toggle, "🧪 Проверить ответ": self.preview},
                  {"⚡ Автоматизация": self.tools})

    def preview(self):
        def simulate(text, msg):
            require(len(text) <= 300, "Сократи пример до 300 символов.")
            lines = ["🧪 Проверка без отправки", f"Покупатель › {text}"]
            for hour in (14, 2):
                at = datetime.now(MSK).replace(hour=hour, minute=0)
                source, reply = self.shop.reply_plan(text, "Алекс", at)
                label = {"rule": "правило", "hello": "приветствие", "night": "ночь", "": "нет ответа"}[source]
                lines.append(f"{hour:02d}:00 МСК · {label}\n{reply}")
            lines.append("Для нового чата без персональных ограничений. На FunPay ничего не отправлено.")
            self.show("\n\n".join(lines), {"🧪 Ещё пример": self.preview, "⚡ Автоматизация": self.tools})
        self.show("Напиши пример сообщения покупателя. Покажу дневной и ночной ответ без отправки.", prompt=simulate)

    def boost(self):
        sections = self.api.categories()
        options = self.shop.options("bump:")
        for k, game in options.items():
            if game:
                sections.setdefault(int(k[5:]), (int(game), "Нет в профиле"))
        def line(sid):
            flag = "🟢" if options.get(f"bump:{sid}") else "⚪"
            return f"{flag} {sections[sid][1]} · раздел {sid}"
        self.listing("📈 Поднятие · обычные разделы", list(sections), 0, line, self.boost,
                     pick=lambda sid: (sections[sid][1][:28], lambda: self.section(sid, *sections[sid])))

    def section(self, sid, game, title):
        key = f"bump:{sid}"
        on = self.shop.get(key)
        wait = int(self.shop.get(f"wait:{sid}", "0"))
        when = datetime.fromtimestamp(wait, MSK).strftime("%d.%m %H:%M МСК") if wait > time.time() else "можно запросить"
        def manual():
            def raise_once():
                require(self.api.categories().get(sid) == (game, title), "Раздел изменился. Открой /raise.")
                self.panel.reply(self.run_bump(sid, game, title))
            self.confirm(f"Поднять все свои предложения в разделе {title} ({sid}) один раз?", raise_once)
        def toggle():
            if on:
                self.shop.set(key, "")
                self.boost()
            else:
                def enable():
                    require(self.api.categories().get(sid) == (game, title), "Раздел изменился. Открой /raise.")
                    self.shop.set(key, str(game))
                    self.section(sid, game, title)
                self.confirm(f"Включить регулярное поднятие всех своих лотов в разделе {title} ({sid})? "
                             "Первый запрос возможен сразу. Выключи дублирующее поднятие у других ботов.", enable)
        self.show(f"📈 {title} · {sid}\nАвтоподнятие {'включено' if on else 'выключено'}\n"
                  f"Следующий запрос · {when}\n\nИнтервал определяет FunPay. При ошибке расписание раздела остановится.",
                  {"Поднять один раз": manual}, {"Остановить расписание" if on else "Включить расписание": toggle},
                  {"📈 К разделам": self.boost})

    def run_bump(self, sid, game, title):
        key = f"wait:{sid}"
        require(int(self.shop.get(key, "0")) <= time.time(), "Время ожидания ещё не прошло.")
        # Persist an initial hold so a lost response cannot cause an immediate second request.
        self.shop.set(key, str(int(time.time()) + 7200))
        try:
            success, delay = self.api.bump(sid, game)
        except ERRORS:
            self.shop.set(f"bump:{sid}", "")
            raise
        due = int(time.time()) + max(300, delay) + 1
        self.shop.set(key, str(due))
        stamp = datetime.fromtimestamp(due, MSK).strftime("%d.%m %H:%M")
        return f"{'✅ Поднято' if success else '🕒 FunPay просит подождать'} · {title}\nСледующий запрос после {stamp} МСК."

    def tick_boost(self, alerts):
        if self.shop.get("paused"):
            return []
        for key, game in self.shop.options("bump:").items():
            if not game:
                continue
            sid = int(key[5:])
            if int(self.shop.get(f"wait:{sid}", "0")) > time.time():
                continue
            try:
                current = self.api.categories().get(sid)
                require(current and current[0] == int(game))
                result = self.run_bump(sid, *current)
                return [result] if alerts else []
            except ERRORS:
                self.shop.set(key, "")
                return [f"⚠️ Автоподнятие раздела {sid} остановлено. Проверь FunPay и /raise."]
        return []
