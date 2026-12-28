from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest
from unittest.mock import Mock, patch

import main
from funpay import FunPay, StoreError
from market import Market
from reports import MSK, Record, Reports, csv_bytes, period, summary, now
from shop import Shop
from test_shop import order, SALE, CHAT, USER, PAGE


def sample(key="ABC123", when=None, **changes):
    return order() | {"order_uid": key, "created_at": (when or now()).isoformat()} | changes


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.api = Mock()
        self.api.orders.return_value = [SALE]
        self.api.details.return_value = [sample()]
        self.shop = Shop(self.api, self.folder / "db")
        self.addCleanup(self.shop.db.close)
        self.reports = Reports(self.shop)

    def test_calendar_boundaries(self):
        at = datetime(2026, 8, 21, 0, 5, tzinfo=MSK)
        rows = [Record.parse(sample(when=at - timedelta(minutes=m))) for m in (0, 6, 1440*7, 1440*30)]
        self.assertEqual([len(period(rows, n, at)) for n in (1, 7, 30)], [1, 2, 3])
        self.assertIn("0 заказов", summary([], 1, at))

    def test_stats_repeats_mixed_currencies_and_refunds(self):
        rows = [Record.parse(sample(str(i+1000), amount=a, currency=c, status=s))
                for i, (a, c, s) in enumerate([("3.01", "rub", "closed"), ("2.01", "RUB", "closed"),
                                                ("99", "USD", "refunded"), ("8", "USD", "closed")])]
        output = summary(rows, 7)
        for t in ("5.02 RUB", "2.51 RUB", "8.00 USD", "повторных 1", "С возвратом 1", "/lot_34"):
            self.assertIn(t, output)
        self.assertNotIn("99.00", output)

    def test_history_retention_and_updates(self):
        self.reports.ingest([sample(), sample("OLD123", now() - timedelta(days=93))])
        self.reports.ingest([sample(status="closed", review={"rating": 4, "reply": "ok"})])
        self.assertEqual(len(self.reports.history()), 1)
        self.assertEqual(self.reports.history(83)[0].answered, 1)
        self.assertEqual(self.reports.history(83)[0].state, "closed")
        self.assertEqual(self.reports.history(77), [])

    def test_csv_excludes_customer_data_and_formula(self):
        item = sample(buyer={"user_id": 83, "name": "=PRIVATE"}, description="SECRET",
                      type_data={"offer_id": "+formula", "secrets": ["SECRET"]}, review={"hidden": True, "rating": 1})
        r = Record.parse(item)
        self.assertEqual(r.rating, 0)
        data = csv_bytes([r]).decode("utf-8-sig")
        for t in ("PRIVATE", "formula", "SECRET"):
            self.assertNotIn(t, data)
        self.assertIn("ABC123", data)
        for bad in ({"amount": "=123"}, {"order_uid": "+ABC123"}, {"currency": "-USD"}):
            with self.assertRaises(StoreError):
                Record.parse(item | bad)

    def test_alerts_are_opt_in_and_deduplicated(self):
        at = now().replace(hour=21)
        self.assertFalse(self.reports.schedule(self.api, at))
        self.api.orders.assert_not_called()
        self.api.details.return_value = [sample(when=at-timedelta(hours=2))]
        for flag in ("digest", "late_alert", "review_alert"):
            self.shop.set(flag, "on")
        self.assertEqual(len(self.reports.schedule(self.api, at)), 3)
        self.assertEqual(self.reports.schedule(self.api, at), [])
        self.api.details.return_value = [sample(review={"rating": 2})]
        self.assertIn("2/5", self.reports.schedule(self.api, at)[0])

    def test_review_baseline_and_manual_refresh(self):
        self.reports.review_baseline(self.api)
        self.shop.set("review_alert", "on")
        self.assertFalse(self.reports.schedule(self.api))
        self.api.details.return_value = [sample(review={"rating": 3})]
        self.reports.sync(self.api)
        self.assertIn("3/5", self.reports.schedule(self.api)[0])
        self.assertFalse(self.reports.schedule(self.api))

    def test_low_stock_rearms_after_replenishment(self):
        self.shop.set("lot:34", "on")
        self.shop.set("inventory_alert", "on")
        self.assertIn("/lot_34", self.reports.schedule(self.api)[0])
        self.assertFalse(self.reports.schedule(self.api))
        self.shop.load("34", list("abcd"))
        self.assertFalse(self.reports.schedule(self.api))
        self.shop.set("minimum", "4")
        self.assertEqual(len(self.reports.schedule(self.api)), 1)
        self.api.send.assert_not_called()

    def test_quiet_buyer(self):
        self.shop.set("quiet:83", "on")
        self.shop.set("hello", "on")
        self.shop.set("thanks", "on")
        self.api.peer.return_value = 83
        self.api.order.return_value = sample(status="closed")
        self.shop.respond(CHAT)
        self.shop.thank(SALE)
        self.api.history.assert_not_called()
        self.api.send.assert_not_called()

    def test_outstanding_rechecked(self):
        self.reports.ingest([sample("XYZ789")])
        self.reports.sync(self.api)
        self.api.details.assert_called_once_with(["ABC123", "XYZ789"])

    def test_batch_ownership_and_limit(self):
        market = Market(self.api, USER)
        self.api.request.return_value = json.dumps({"status": "SUCCESS", "data": {
            "ABC123": sample(), "XYZ789": sample("XYZ789", seller={"user_id": 9})}})
        with self.assertRaises(StoreError):
            market.details(["ABC123", "XYZ789"])
        with self.assertRaises(StoreError):
            market.details(map(str, range(1000, 1101)))
        self.assertEqual(market.details([]), [])
        self.assertEqual(self.api.request.call_count, 1)

    def test_pages(self):
        market = Market(self.api, USER)
        self.api.request.side_effect = [PAGE + '<input type="hidden" name="continue" value="ABC125">',
                                        '<a class="tc-item"><div class="tc-order">#ABC126</div></a>']
        keys, cursor = market.history_page()
        self.assertEqual((len(keys), cursor), (3, "ABC125"))
        self.assertEqual(market.history_page(cursor), (["ABC126"], None))
        self.api.request.assert_called_with("/orders/trade", {"continue": "ABC125"})

    @patch("main.HTTPSConnection")
    def test_telegram_document(self, conn):
        response = conn.return_value.getresponse.return_value
        response.read.return_value = b'{"ok":true,"result":{}}'
        response.status = 200
        main.Telegram("123:"+"t"*35).sales_file(123, b"example")
        request = conn.return_value.request.call_args
        self.assertTrue(request.args[1].endswith("/sendDocument"))
        self.assertIn(b'name="chat_id"\r\n\r\n123\r\n', request.kwargs["body"])
        self.assertIn(b"raven-sales.csv", request.kwargs["body"])
        self.assertIn(b"example", request.kwargs["body"])


class SellerViews(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(TemporaryDirectory()))
        self.tg = Mock()
        self.panel = main.Panel(self.tg, FunPay("z"*32), 7, path=self.tmp / "prefs", store=True)
        self.panel.status = USER
        self.panel.access.open = True
        self.panel.ensure_store()
        self.addCleanup(self.panel.close_store)
        self.s = self.panel.seller
        self.api = self.s.api = Mock(uid=45)
        self.api.orders.return_value = [SALE]
        self.api.details.return_value = [sample()]
        self.api.peer.return_value = 83
        self.api.chats.return_value = [CHAT]
        self.api.history.return_value = []

    def send(self, text, uid=7):
        self.panel.handle({"message": {"chat": {"type": "private", "id": uid}, "from": {"id": uid}, "text": text}})
        return self.tg.send.call_args.args[1] if self.tg.send.called else ""

    def yes(self):
        return self.tg.send.call_args.kwargs["menu"]["inline_keyboard"][0][0]["text"]

    def test_summary_and_csv_confirmation(self):
        self.send("/shop", 8)
        self.api.orders.assert_not_called()
        self.assertIn("Сегодня", self.send("🏠 Магазин"))
        self.send("📈 Отчёты")
        self.assertIn("30 дней", self.send("30 дней"))
        self.send("📥 Скачать CSV")
        button = self.yes()
        self.send(button, 8)
        self.tg.sales_file.assert_not_called()
        self.send(button)
        self.send(button)
        self.tg.sales_file.assert_called_once()
        self.assertEqual(self.tg.sales_file.call_args.args[0], 7)

    def test_notes_and_search(self):
        self.send("/buyers")
        self.send("🔍 Найти")
        self.assertIn("/buyer_83", self.send("BUy"))
        self.send("/buyer_83")
        self.send("📝 Заметка")
        self.assertIn("my note", self.send("my note"))
        self.send("🌟 В избранные")
        self.send("⏸ Пауза автоответов")
        self.assertEqual(self.s.shop.get("vip:83"), "on")
        self.assertEqual(self.s.shop.get("quiet:83"), "on")
        self.api.send.assert_not_called()

    def test_quick_reply_requires_confirmation(self):
        self.send("/quick")
        self.send("⚡ Ответ 1")
        self.send("Hi, {buyer}")
        self.send("/chat_77")
        self.send("⚡ Быстрый ответ")
        self.assertIn("Hi, Buyer", self.send("⚡ Ответ 1"))
        self.api.send.assert_not_called()
        self.send(self.yes())
        self.api.send.assert_called_once_with(CHAT.node, "Hi, Buyer")

    def test_filter_reviews_and_configure(self):
        self.assertIn("ABC123", self.send("⭐ Отзывы"))
        self.assertNotIn("ABC123", self.send("Только 1–3 ⭐"))
        self.send("🔔 Контроль")
        self.send("⚪ Долгие заказы")
        self.send("⏳ 60 мин")
        self.send("120")
        self.assertEqual(self.s.shop.get("delay"), "120")
        self.assertEqual(self.s.shop.get("late_alert"), "on")
