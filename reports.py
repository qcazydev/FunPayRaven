"""Local sales history. Never cache raw API payloads, chats or delivered goods."""
import csv
import io
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from dataclasses import dataclass, astuple

from market import STATES, require

MSK = timezone(timedelta(hours=3))


def now():
    return datetime.now(MSK)


@dataclass(frozen=True)
class Record:
    key: str
    created: int
    state: str
    buyer: int
    name: str
    amount: str
    currency: str
    lot: str
    rating: int
    answered: int

    @property
    def date(self):
        return datetime.fromtimestamp(self.created, MSK)

    @classmethod
    def parse(cls, row):
        stamp = datetime.fromisoformat(row["created_at"].replace("Z", "+00:00"))
        amount = str(row["amount"])
        currency = str(row["currency"]).upper()
        currency = {"₽": "RUB", "$": "USD", "€": "EUR"}.get(currency, currency)
        key = row["order_uid"]
        require(stamp.tzinfo and re.fullmatch(r"[A-Z0-9]{4,24}", key) and row["status"] in STATES
                and re.fullmatch(r"[0-9]{1,14}(?:\.[0-9]{1,10})?", amount)
                and re.fullmatch("[A-Z]{3,6}", currency))
        buyer = int(row["buyer"]["user_id"])
        require(0 < buyer < 2**63)
        review = row.get("review") or {}
        stars = review.get("rating")
        if review.get("hidden") or type(stars) is not int or stars not in range(1, 6):
            stars = 0
        lot = str((row.get("type_data") or {}).get("offer_id") or "")
        return cls(key, int(stamp.timestamp()), row["status"], buyer, str(row["buyer"].get("name") or buyer)[:64],
                   amount, currency, lot if re.fullmatch("[0-9]{1,18}", lot) else "", stars,
                   int(bool(stars and review.get("reply"))))


def period(rows, days, at=None):
    today = (at or now()).date()
    return [s for s in rows if 0 <= (today - s.date.date()).days < days]


def totals(rows):
    amounts = Counter()
    for row in rows:
        amounts[row.currency] += Decimal(row.amount)
    return " · ".join(f"{n:.2f} {unit}" for unit, n in sorted(amounts.items())) or "—"


def summary(rows, days, at=None):
    selected = period(rows, days, at)
    finished = [s for s in selected if s.state == "closed"]
    paid = [s for s in selected if s.state == "paid"]
    refunds = [s for s in selected if s.state in ("refunded", "partially_refunded")]
    title = "Сегодня" if days == 1 else f"Последние {days} дней"
    people = Counter(s.buyer for s in finished)
    ratings = [s.rating for s in selected if s.rating]
    lines = [f"📊 {title} · {len(selected)} заказов", "По дате создания · МСК", "",
             f"Завершено {len(finished)} · {totals(finished)}",
             f"В работе {len(paid)} · {totals(paid)}",
             f"С возвратом {len(refunds)} · включая частичные",
             f"Покупателей с завершёнными заказами {len(people)} · повторных {sum(n > 1 for n in people.values())}"]
    for currency in sorted({s.currency for s in finished}):
        amounts = [Decimal(s.amount) for s in finished if s.currency == currency]
        lines.append(f"Средний чек · {sum(amounts)/len(amounts):.2f} {currency}")
    if ratings:
        lines.append(f"⭐ {sum(ratings)/len(ratings):.2f} из 5 · отзывов {len(ratings)}")
    popular = Counter(s.lot for s in finished if s.lot)
    if popular:
        lines.append("\nЧаще всего покупали")
        lines.extend(f"/lot_{lot} · {count} зак." for lot, count in popular.most_common(3))
    lines.append("\nПо сохранённым заказам Raven. Суммы до расходов.")
    return "\n".join(lines)


def csv_bytes(rows):
    # Only validated numeric values, order keys, fixed labels and currency codes.
    result = io.StringIO(newline="")
    writer = csv.writer(result, delimiter=";")
    writer.writerow(["Заказ", "Создан (МСК)", "Статус", "Сумма", "Валюта", "Лот", "Оценка"])
    for row in rows:
        writer.writerow([row.key, row.date.strftime("%Y-%m-%d %H:%M"), STATES[row.state].split(" ", 1)[1],
                         row.amount.replace(".", ","), row.currency, row.lot, row.rating or ""])
    return result.getvalue().encode("utf-8-sig")


class Reports:
    def __init__(self, shop):
        self.shop = shop
        self.db = shop.db
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS sales(
                k TEXT PRIMARY KEY, created INTEGER, state TEXT, buyer INTEGER, name TEXT, amount TEXT,
                currency TEXT, lot TEXT, rating INTEGER, answered INTEGER);
            CREATE INDEX IF NOT EXISTS sales_time ON sales(created);
            CREATE INDEX IF NOT EXISTS sales_buyer ON sales(buyer);
        """)

    def history(self, buyer=None):
        where, values = (" WHERE buyer=?", (buyer,)) if buyer else ("", ())
        query = "SELECT * FROM sales" + where + " ORDER BY created DESC, k"
        return [Record(*r) for r in self.db.execute(query, values)]

    def sync(self, market):
        current = [r.id for r in market.orders()][:100]
        # Refresh outstanding orders even after they leave the first page.
        outstanding = [r[0] for r in self.db.execute(
            "SELECT k FROM sales WHERE state='paid' ORDER BY created ASC") if r[0] not in current]
        keys = (current + outstanding)[:100]
        return self.ingest(market.details(keys))

    def ingest(self, payload):
        records = [Record.parse(row) for row in payload]
        cutoff = (now().date() - timedelta(days=89))
        with self.db:
            self.db.executemany("INSERT OR REPLACE INTO sales VALUES(?,?,?,?,?,?,?,?,?,?)",
                                [astuple(r) for r in records])
            self.db.execute("DELETE FROM sales WHERE created < ?",
                            (datetime.combine(cutoff, datetime.min.time(), MSK).timestamp(),))
        return records

    def slow(self, rows, at=None):
        threshold = int(self.shop.get("delay", "60"))
        return [s for s in rows if s.state == "paid" and
                (at or now()).timestamp() - s.created >= threshold * 60]

    def low(self):
        threshold = int(self.shop.get("minimum", "3"))
        return [(k[4:], count) for k, v in self.shop.options("lot:").items()
                if v and (count := self.shop.available(k[4:])) <= threshold]

    def review_baseline(self, market):
        # A manual report refresh must not swallow a later review notification.
        for r in self.sync(market):
            if r.rating:
                self.shop.reserve(f"review:{r.key}:{r.rating}")

    def schedule(self, market, at=None):
        at = at or now()
        notices = []
        if self.shop.get("inventory_alert"):
            low = dict(self.low())
            for key, value in self.shop.options("short:").items():
                if value and key[6:] not in low:
                    self.shop.set(key, "")
            for lot, count in low.items():
                flag = "short:" + lot
                if not self.shop.get(flag) or (not count and self.shop.get(flag) != "empty"):
                    notices.append(f"🎁 /lot_{lot} · осталось кодов {count}")
                    self.shop.set(flag, "low" if count else "empty")
        daily = self.shop.get("digest") and at.hour >= 21 and self.shop.get("last_day") != str(at.date())
        monitor = self.shop.get("late_alert") or self.shop.get("review_alert")
        if not daily and not monitor:
            return notices
        fresh = self.sync(market)
        if self.shop.get("late_alert"):
            for r in self.slow(fresh, at):
                if self.shop.reserve("late:" + r.key):
                    notices.append(f"⏳ /order_{r.key} · открыт с {r.date:%d.%m %H:%M} МСК")
        if self.shop.get("review_alert"):
            for r in fresh:
                if r.rating and not r.answered and self.shop.reserve(f"review:{r.key}:{r.rating}"):
                    notices.append(f"⭐ {r.rating}/5 · /order_{r.key} · нет ответа")
        if daily:
            notices.insert(0, summary(self.history(), 1, at))
            self.shop.set("last_day", str(at.date()))
        return notices
