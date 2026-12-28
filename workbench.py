"""Owner-only workflows shared by sales, customer cards and chat."""
import re
from market import STATES, require, stats
from reports import period, summary, csv_bytes, totals, now

QUICK = {
    "1": "Привет, {buyer}! Я на связи. Чем могу помочь?",
    "2": "Спасибо за заказ, {buyer}! Сейчас проверю детали и вернусь с ответом.",
    "3": "Уточни, пожалуйста, номер заказа и на каком шаге возникла проблема.",
    "4": "Спасибо за ожидание! Если остались вопросы по заказу, напиши сюда.",
}
ALERTS = {"late_alert": "Долгие заказы", "inventory_alert": "Мало кодов",
          "review_alert": "Новые оценки", "digest": "Сводка с 21 ч"}


class Workbench:
    def update_history(self):
        self.reports.sync(self.api)
        return self.reports.history()

    def dashboard(self):
        rows = self.update_history()
        today = period(rows, 1)
        closed = [s for s in today if s.state == "closed"]
        paid = [s for s in rows if s.state == "paid"]
        reviews = [s for s in rows if s.rating and not s.answered]
        low = self.reports.low()
        lines = [f"🐦‍⬛ Магазин · {now():%d.%m %H:%M} МСК", "",
                 f"Сегодня {len(today)} заказов · завершено {len(closed)}",
                 f"Сумма завершённых · {totals(closed)}", "",
                 f"⏳ В работе {len(paid)} · дольше {self.shop.get('delay', '60')} мин — {len(self.reports.slow(rows))}",
                 f"⭐ Отзывов без ответа · {len(reviews)}", f"🎁 Мало кодов · {len(low)} лотов"]
        lines.extend(f"/lot_{lot} · {count} шт." for lot, count in low[:5])
        lines.append(f"\nИстория Raven · {len(rows)} загруженных заказов")
        self.show("\n".join(lines), {"⏳ Долгие заказы": self.slow_orders, "⭐ Без ответа": self.reviews},
                  {"👥 Покупатели": self.customers, "📈 Отчёты": self.reports_menu},
                  {"⚡ Быстрые ответы": self.snippets, "🔔 Контроль": self.alerts},
                  {"🔄 Обновить сводку": self.dashboard})

    def reports_menu(self, days=1, rows=None):
        rows = self.update_history() if rows is None else rows
        def export():
            selected = period(rows, days)
            require(selected, "За этот период заказов пока нет.")
            def send():
                self.panel.tg.sales_file(self.panel.owner, csv_bytes(selected))
                self.panel.reply("✅ Отчёт отправлен в этот чат.")
            self.confirm(f"Отправить в Telegram CSV за {days} дн.? Заказов — {len(selected)}. "
                         "В файл войдут номера, даты, статусы, суммы, валюты, лоты и оценки.", send)
        def last_page():
            self.panel.reply(stats(self.api.orders()))
        text = summary(rows, days)
        if rows:
            text += f"\nСамый ранний в истории · {rows[-1].date:%d.%m.%Y}"
        self.show(text, {label: lambda n=n: self.reports_menu(n, rows)
                         for label, n in (("Сегодня", 1), ("7 дней", 7), ("30 дней", 30))},
                  {"📥 Скачать CSV": export, "📄 Первая страница": last_page},
                  {"📚 Загрузить историю": self.import_history, "🔄 Пересчитать": lambda: self.reports_menu(days)})

    def import_history(self, cursor=None):
        keys, following = self.api.history_page(cursor)
        rows = self.reports.ingest(self.api.details(keys))
        lines = [f"📚 Обработано заказов · {len(rows)}", f"В истории Raven · {len(self.reports.history())}",
                 "Повторные заказы обновлены. Сохраняются последние 90 дней."]
        buttons = {"📈 К отчётам": self.reports_menu}
        if following and following != cursor and rows and period(rows, 90):
            buttons["📚 Ещё старше"] = lambda: self.import_history(following)
        self.show("\n".join(lines), buttons)

    def sale_list(self, title, rows, refresh, extra=None):
        def line(s):
            stars = f" · {s.rating} ⭐" if s.rating else ""
            return (f"/order_{s.key} · {STATES[s.state]}{stars}\n"
                    f"{s.name} · {s.amount} {s.currency} · {s.date:%d.%m %H:%M}")
        self.listing(title, rows, 0, line, refresh, extra,
                     pick=lambda r: (f"#{r.key} · {r.name}", lambda: self.order(r.key)))

    def slow_orders(self):
        rows = self.reports.slow(self.update_history())
        self.sale_list("⏳ Открытые дольше порога · МСК", rows, self.slow_orders, {"🔔 Изменить порог": self.alerts})

    def reviews(self, critical=False):
        rows = [s for s in self.update_history() if s.rating and not s.answered and (not critical or s.rating <= 3)]
        rows.sort(key=lambda s: s.rating)
        self.sale_list("⭐ Отзывы без ответа", rows, lambda: self.reviews(critical),
                       {"Все оценки" if critical else "Только 1–3 ⭐": lambda: self.reviews(not critical),
                        "✏️ Шаблоны": self.templates})

    def customers(self, query="", favorites=False):
        rows = self.reports.history() if query else self.update_history()
        groups = {}
        for row in rows:
            groups.setdefault(row.buyer, []).append(row)
        vip = {k[4:] for k, v in self.shop.options("vip:").items() if v}
        matches = [items for buyer, items in groups.items()
                   if (not favorites or str(buyer) in vip) and
                   (not query or query.casefold() in items[0].name.casefold() or str(buyer) == query)]
        matches.sort(key=lambda g: (str(g[0].buyer) not in vip, -len(g)))
        def line(group):
            first = group[0]
            flag = "🌟 " if str(first.buyer) in vip else ""
            return (f"{flag}{first.name} · /buyer_{first.buyer}\n"
                    f"Заказов {len(group)} · завершено на {totals(s for s in group if s.state == 'closed')}")
        def search():
            self.show("Введи часть ника или ID покупателя.", prompt=lambda text, m: self.customers(text))
        self.listing("👥 Покупатели из истории", matches, 0, line, lambda: self.customers(query, favorites),
                     {"🔍 Найти": search, "Все покупатели" if favorites else "🌟 Избранные":
                      lambda: self.customers(favorites=not favorites)},
                     pick=lambda g: (g[0].name, lambda: self.customer(str(g[0].buyer))))

    def customer(self, uid, name=None):
        require(uid.isascii() and uid.isdigit() and 0 < int(uid) < 2**63)
        rows = self.reports.history(int(uid))
        require(rows or name, "Покупатель ещё не загружен. Открой /buyers.")
        name = rows[0].name if rows else name
        vip, quiet, note = ("vip:" + uid, "quiet:" + uid, "note:" + uid)
        def refresh():
            self.customer(uid, name)
        def toggle(key):
            self.shop.set(key, "" if self.shop.get(key) else "on")
            refresh()
        def edit(text, msg):
            require(len(text) <= 400, "Сократи заметку до 400 символов.")
            self.shop.set(note, "" if text == "-" else text)
            refresh()
        lines = [f"👤 {name} · {uid}", f"https://funpay.com/users/{uid}/",
                 f"Заказов {len(rows)} · завершено на {totals(s for s in rows if s.state == 'closed')}",
                 "\n📝 " + (self.shop.get(note) or "Заметок нет")]
        lines.extend(f"/order_{r.key} · {r.date:%d.%m} · {STATES[r.state]}" for r in rows[:5])
        lines.append("\nПауза отключает приветствия, правила и благодарности. Выдача продолжает работать.")
        self.show("\n".join(lines),
                  {"📝 Заметка": lambda: self.show("Заметка только для тебя. Для очистки пришли знак минус.",
                                                   prompt=edit),
                   "Убрать из избранных" if self.shop.get(vip) else "🌟 В избранные": lambda: toggle(vip)},
                  {"▶️ Вернуть автоответы" if self.shop.get(quiet) else "⏸ Пауза автоответов": lambda: toggle(quiet)},
                  {"📦 Все покупки": lambda: self.sale_list(name, rows, refresh), "👥 К покупателям": self.customers})

    def snippets(self, draft=None, name=""):
        rows, lines = [], ["⚡ Выбери ответ для предпросмотра." if draft else "⚡ Выбери номер, чтобы изменить текст."]
        def choose(k, value):
            if draft:
                draft(value.replace("{buyer}", name), None)
            else:
                def save(text, msg):
                    require(len(text) <= 800, "Сократи ответ до 800 символов.")
                    self.shop.set("quick:" + k, text)
                    self.snippets()
                self.show("Новый текст до 800 символов. {buyer} подставит ник.", prompt=save)
        for k, default in QUICK.items():
            value = self.shop.get("quick:" + k, default)
            lines.append(k + ". " + value)
            rows.append({f"⚡ Ответ {k}": lambda key=k, text=value: choose(key, text)})
        self.show("\n\n".join(lines), *rows)

    def alerts(self):
        def switch(key):
            if key == "review_alert" and not self.shop.get(key):
                self.reports.review_baseline(self.api)
            self.shop.set(key, "" if self.shop.get(key) else "on")
            self.next_report = 0
            self.alerts()
        def number(key):
            def save(text, msg):
                require(re.fullmatch(r"[1-9][0-9]{0,3}", text), "Нужно число от 1 до 9999.")
                self.shop.set(key, text)
                self.next_report = 0
                self.alerts()
            self.show("Введи число от 1 до 9999.", prompt=save)
        buttons = [{("🟢 " if self.shop.get(k) else "⚪ ") + label: lambda key=k: switch(key)}
                   for k, label in ALERTS.items()]
        self.show("🔔 Контроль магазина\n\n" +
                  ("Уведомления отключены в /settings.\n" if not self.panel.prefs.alerts else "") +
                  "Проверка раз в 10 минут при открытой панели. Вечерняя сводка приходит один раз после 21 ч МСК. "
                  "Долгие заказы считаются от создания. Порог склада относится к включённой выдаче Raven.",
                  buttons[0] | buttons[1], buttons[2] | buttons[3],
                  {"🔔 Уведомления": self.panel.notifications},
                  {f"⏳ {self.shop.get('delay', '60')} мин": lambda: number("delay"),
                   f"🎁 {self.shop.get('minimum', '3')} шт.": lambda: number("minimum")})
