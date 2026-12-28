"""Inbox and the shop's opt-in controls."""
from datetime import datetime
import re
import time

from market import require
from reports import MSK
from shop import ERRORS
from preferences import wants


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
                     {"📈 Поднять все мои лоты": self.raise_all, "🗓 Все расписания": self.all_schedules},
                     pick=lambda sid: (sections[sid][1][:28], lambda: self.section(sid, *sections[sid])))

    def all_schedules(self):
        def enable():
            self.raise_all(schedule=True)
        def disable():
            def apply():
                with self.shop.db:
                    self.shop.db.execute("UPDATE options SET v='' WHERE k LIKE 'bump:%'")
                self.panel.reply("Автоподнятие всех разделов отключено. Сроки ожидания сохранены.")
            self.confirm("Остановить все расписания поднятия? Разовый запуск не отменится.", apply)
        total = sum(bool(v) for v in self.shop.options("bump:").values())
        self.show(f"🗓 Автоподнятие · включено разделов {total}\n\nВключение применяется только к "
                  "показанным разделам. Новые разделы можно добавить позже. Интервалы определяет FunPay.",
                  {"Включить для всех": enable}, {"Отключить для всех": disable}, {"К разделам": self.boost})

    def waiting(self, sid):
        return int(self.shop.get(f"wait:{sid}", "0")) > time.time()

    def raise_all(self, schedule=False):
        if self.batch:
            self.batch_view()
            return
        sections = self.api.categories()
        require(sections, "В профиле нет доступных обычных разделов. Проверь лоты на FunPay.")
        ready = sum(not self.waiting(i) for i in sections)
        action = "Включить автоподнятие" if schedule else "Поднять один раз"
        title = (f"📈 {action} · {len(sections)} разд.\n"
                 f"Доступно сейчас {ready} · ожидают {len(sections)-ready}\n"
                 "Только обычные лоты в профиле. Валютные предложения не входят.")
        def line(sid):
            stamp = "✅"
            if self.waiting(sid):
                due = int(self.shop.get(f"wait:{sid}"))
                stamp = datetime.fromtimestamp(due, MSK).strftime("🕒 %d.%m %H:%M МСК")
            return f"{stamp} · {sections[sid][1][:85]} (№{sid})"
        def apply():
            require(not self.batch, "Поднятие уже выполняется.")
            require(self.api.categories() == sections, "Список разделов изменился. Открой /raiseall заново.")
            if schedule:
                with self.shop.db:
                    self.shop.db.executemany("INSERT OR REPLACE INTO options(k,v) VALUES(?,?)",
                                             [(f"bump:{i}", str(game)) for i, (game, _) in sections.items()])
                self.next_poll = 0
                state = " Действует общая пауза." if self.shop.get("paused") else ""
                self.panel.reply(f"🗓 Автоподнятие включено для {len(sections)} разделов.{state}")
                return
            groups, results = {}, []
            for sid, (game, name) in sections.items():
                if self.waiting(sid):
                    results.append(("🕒", line(sid)))
                else:
                    groups.setdefault(game, []).append(sid)
            self.batch = {"groups": list(groups.items()), "results": results, "sections": sections,
                          "next": 0}
            self.advance_batch(initial=True)
        caption = ("Расписание может запуститься сразу после подтверждения. Отключи дубли в других ботах."
                   if schedule else "Разовый запуск. Расписание не включится. Ожидающие разделы будут пропущены.")
        if len(sections) <= 16:
            preview = "\n".join(line(i) for i in sections)
            self.confirm(f"{title}\n\n{preview}\n\n{caption}", apply)
        else:
            self.listing(title, list(sections), 0, line, lambda: self.raise_all(schedule),
                         {action: lambda: self.confirm(title + "\n\n" + caption, apply)})

    def batch_view(self):
        def stop():
            require(self.batch is batch, "Очередь уже завершена.")
            self.batch = None
            self.panel.reply("Оставшиеся поднятия отменены. Выполненные запросы остаются в силе.")
        batch = self.batch
        self.show(f"📈 Поднятие выполняется · обработано {len(batch['results'])} из {len(batch['sections'])}.\n"
                  "Итог пришлю отдельным сообщением. При выходе или перезапуске очередь остановится.",
                  {"Обновить прогресс": self.raise_all, "Остановить очередь": stop})

    def advance_batch(self, initial=False):
        batch = self.batch
        if not batch or self.panel.clock() < batch["next"]:
            return
        groups, results = batch["groups"], batch["results"]
        if groups and self.panel.account.retry_at <= self.panel.clock():
            game, ids = groups.pop(0)
            try:
                status, stamp = self.bump_group(ids, game)
                flag = "✅" if status else "🕒"
                suffix = f" · после {stamp} МСК"
            except ERRORS:
                flag, suffix = "⚠️", " · проверь на сайте"
            for sid in ids:
                results.append((flag, f"{flag} {batch['sections'][sid][1][:85]} (№{sid}){suffix}"))
        if self.panel.account.retry_at > self.panel.clock():
            for _, remaining in groups:
                for sid in remaining:
                    results.append(("⚠️", f"⚠️ №{sid} · пропущено из-за ограничения FunPay"))
            groups.clear()
        if groups:
            batch["next"] = self.panel.clock() + 2
            if initial:
                self.batch_view()
            return
        self.batch = None
        counts = [sum(k == flag for k, _ in results) for flag in ("✅", "🕒", "⚠️")]
        report = (f"📈 Итог по разделам · {len(results)}\n✅ Поднято {counts[0]} · 🕒 Ожидание {counts[1]} "
                  f"· ⚠️ Не подтверждено {counts[2]}\n")
        for _, line in results:
            if len(report) + len(line) > 3600:
                self.panel.tg.send(self.panel.owner, report, menu=False)
                report = "📈 Продолжение\n"
            report += "\n" + line
        if initial:
            self.panel.reply(report)
        else:
            self.panel.tg.send(self.panel.owner, report, menu=False)

    def section(self, sid, game, title):
        key = f"bump:{sid}"
        on = self.shop.get(key)
        wait = int(self.shop.get(f"wait:{sid}", "0"))
        when = datetime.fromtimestamp(wait, MSK).strftime("%d.%m %H:%M МСК") if wait > time.time() else "можно запросить"
        def manual():
            def raise_once():
                require(not self.batch, "Уже выполняется массовое поднятие. Открой /raiseall.")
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

    def bump_group(self, ids, game):
        require(not any(self.waiting(sid) for sid in ids), "Время ожидания ещё не прошло.")
        def hold(seconds):
            due = int(time.time()) + seconds
            with self.shop.db:
                self.shop.db.executemany("INSERT OR REPLACE INTO options(k,v) VALUES(?,?)",
                                         [(f"wait:{sid}", str(due)) for sid in ids])
            return datetime.fromtimestamp(due, MSK).strftime("%d.%m %H:%M")
        hold(7200)
        try:
            success, delay = self.api.bump(ids[0] if len(ids) == 1 else tuple(ids), game)
        except ERRORS:
            for sid in ids:
                self.shop.set(f"bump:{sid}", "")
            raise
        return success, hold(max(300, delay) + 1)

    def run_bump(self, sid, game, title):
        success, stamp = self.bump_group([sid], game)
        return f"{'✅ Поднято' if success else '🕒 FunPay просит подождать'} · {title}\nСледующий запрос после {stamp} МСК."

    def tick_boost(self, alerts):
        if self.shop.get("paused") or self.batch:
            return []
        pending = {}
        for key, game in self.shop.options("bump:").items():
            if game and not self.waiting(int(key[5:])):
                pending.setdefault(int(game), []).append(int(key[5:]))
        if not pending or self.panel.account.retry_at > self.panel.clock():
            return []
        game = min(pending, key=lambda g: min(int(self.shop.get(f"wait:{sid}", "0")) for sid in pending[g]))
        ids = pending[game]
        messages = []
        try:
            current = self.api.categories()
            valid = []
            for sid in ids:
                if sid in current and current[sid][0] == game:
                    valid.append(sid)
                else:
                    self.shop.set(f"bump:{sid}", "")
                    if wants(alerts, "errors"):
                        messages.append(f"⚠️ Автоподнятие раздела {sid} остановлено. Проверь /raise.")
            if valid:
                success, stamp = self.bump_group(valid, game)
                if wants(alerts, "boost"):
                    title = current[valid[0]][1][:90]
                    state = "✅ Поднято" if success else "🕒 FunPay просит подождать"
                    messages.append(f"{state} · {title} · разделов {len(valid)}\nСледующий запрос после {stamp} МСК.")
        except ERRORS:
            for sid in ids:
                self.shop.set(f"bump:{sid}", "")
            if wants(alerts, "errors"):
                messages.append(f"⚠️ Автоподнятие остановлено для {len(ids)} разд. Проверь FunPay и /raise.")
        return messages
