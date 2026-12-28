import json
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs

from bs4 import BeautifulSoup
from funpay import Status, StoreError, FunPay
from market import Market, Chat, Order, parse_form, sales, stats
from main import Panel
from shop import Shop

USER = Status("ok", "Seller", 45)
CHAT = Chat("77", "users-45-83", "Buyer", "hello", 2, True)
SALE = Order("ABC123", "paid", "Gift", "Buyer", "Today", Decimal("3"), "RUB")
HEADER = '<body><div class="user-link-name">Seller</div>'
PAGE = HEADER + """
<h1 class="page-header">Мои продажи</h1>
<a class="tc-item info"><div class="tc-order">#ABC123</div>
<div class="order-desc"><div>Code</div></div><div class="tc-price">1 234,50 <span>₽</span></div>
<div class="media-user-name"><span>Buyer</span></div></a>
<a class="tc-item warning"><div class="tc-order">#ABC124</div><div class="tc-price">1.2 $</div></a>
<a class="tc-item"><div class="tc-order">#ABC125</div><div class="tc-price">10 €</div></a>"""
FORM = HEADER + """
<form class="form-offer-editor"><input name="offer_id" value="34"><input name="node_id" value="4">
<input type="checkbox" name="active" checked><input name="price" value="11"><input name="amount" value="8">
<textarea name="fields[summary][ru]">Название</textarea><input type="checkbox" name="auto_delivery">
<select name="server"><option value="1">A</option><option value="2" selected>B</option></select></form>"""


def order():
    return dict(order_uid=SALE.id, seller={"user_id": 45}, buyer={"user_id": 83, "name": "Buyer"},
                chat={"node_name": CHAT.node}, type_data={"offer_id": 34, "amount": 2},
                created_at=(datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat(), status="paid", currency="RUB", amount="3",
                section={"type_id": "lot"}, review={"rating": 5})


class Protocol(unittest.TestCase):
    def setUp(self):
        self.api = Mock(csrf="test")
        self.market = Market(self.api, USER)

    def test_sales_and_stats(self):
        self.api.request.return_value = PAGE
        rows = self.market.orders()
        self.assertEqual([x.state for x in rows], ["paid", "refunded", "closed"])
        self.assertEqual(rows[0].title, "Code")
        summary = stats(rows)
        for value in ("1234.50 RUB", "1.20 USD", "10.00 EUR"):
            self.assertIn(value, summary)
        with self.assertRaises(StoreError):
            sales(BeautifulSoup(HEADER, "html.parser"))

    def test_profile(self):
        self.api.request.return_value = HEADER + '<a href="https://funpay.com/lots/offer?id=34" class="tc-item"></a>'
        self.assertEqual(self.market.lots()[0][0], "34")
        self.api.request.return_value = HEADER.replace("Seller", "Other")
        with self.assertRaises(StoreError):
            self.market.lots()

    def test_owner_check(self):
        row = order()
        row["seller"]["user_id"] = 46
        self.api.request.return_value = json.dumps({"status": "SUCCESS", "data": {SALE.id: row}})
        with self.assertRaises(StoreError):
            self.market.order(SALE.id)
        with self.assertRaises(StoreError):
            self.market.send("users-35-83", "test")

    def test_bookmarks_history_send(self):
        snippet = """<a class="contact-item unread" data-name="users-45-83" data-id="77" data-node-msg="2">
          <div class="media-user-name">Buyer</div><div class="contact-item-message">hello</div></a>"""
        item = {"id": 2, "author": 83, "html": '<div class="chat-msg-text">hello</div>'}
        self.api.request.side_effect = [
            json.dumps({"objects": [{"type": "chat_bookmarks", "data": {"html": snippet}}]}),
            json.dumps({"objects": [{"type": "chat_node", "data": {"node": {"name": CHAT.node}, "messages": [item]}}]}),
            json.dumps({"response": {"error": None}}), json.dumps({"response": {"error": "limit"}})]
        self.assertEqual(self.market.chats(), [CHAT])
        self.assertEqual(self.market.history(CHAT.node), [(2, 83, "hello")])
        self.market.send(CHAT.node, "yes")
        with self.assertRaises(StoreError):
            self.market.send(CHAT.node, "no")

    def test_lot_change_preserves_fields_and_verifies(self):
        self.api.request.side_effect = [FORM, FORM, "{}", FORM.replace('value="11"', 'value="15"')]
        self.market.change(self.market.editor("34"), "price", "15")
        fields = self.api.request.call_args_list[2].args[1]
        self.assertEqual((fields["server"], fields["active"], fields["price"]), ("2", "on", "15"))

    def test_lot_stale_and_native_delivery(self):
        self.api.request.side_effect = [FORM, FORM.replace('value="11"', 'value="16"')]
        with self.assertRaises(StoreError):
            self.market.change(self.market.editor("34"), "active", "")
        self.assertEqual(self.api.request.call_count, 2)
        for raw in (FORM.replace('name="auto_delivery"', 'name="auto_delivery" checked'),
                    FORM.replace('value="34"', 'value="99"')):
            with self.assertRaises(StoreError):
                parse_form(BeautifulSoup(raw, "html.parser"), "34")

    def test_no_overwriting_review(self):
        row = order()
        row["review"]["reply"] = "Already done"
        self.api.request.return_value = json.dumps({"status": "SUCCESS", "data": {SALE.id: row}})
        with self.assertRaises(StoreError):
            self.market.review(SALE.id, 5, "ok")
        self.assertEqual(self.api.request.call_count, 1)

    @patch("funpay.HTTPSConnection")
    def test_restricted_origin_and_throttle(self, conn):
        api = FunPay("t" * 32)
        resp = conn.return_value.getresponse.return_value
        resp.status = 200
        resp.read.return_value = b"{}"
        api.request("/runner/", {"x": "value"})
        self.assertEqual(conn.call_args.args[0], "funpay.com")
        self.assertEqual(parse_qs(conn.return_value.request.call_args.kwargs["body"]), {b"x": [b"value"]})
        resp.status = 429
        resp.getheader.return_value = "301"
        with self.assertRaises(StoreError):
            api.request("/orders/trade")
        with self.assertRaises(StoreError):
            api.request("/orders/trade")
        self.assertEqual(conn.call_count, 2)


class Actions(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.api = Mock()
        self.api.orders.return_value = [SALE]
        self.api.chats.return_value = [CHAT]
        self.api.peer.return_value = 83
        self.path = self.folder / "db"
        self.shop = Shop(self.api, self.path)
        self.addCleanup(self.shop.db.close)
        self.api.order.return_value = order()

    def stock(self):
        self.shop.load("34", ["a", "b", "a"])
        self.shop.set("lot:34", "on")

    def test_no_automatic_writes_on_first_poll_or_by_default(self):
        self.assertEqual(self.shop.poll(True), ([], []))
        self.shop.previous, self.shop.contacts = {}, {}
        notices, failures = self.shop.poll(True)
        self.assertEqual((len(notices), failures), (2, []))
        self.api.order.assert_not_called()
        self.api.history.assert_not_called()
        self.api.send.assert_not_called()

    def test_stock_once_and_only_after_payment(self):
        self.stock()
        self.shop.poll(True)
        self.api.send.assert_not_called()
        self.shop.previous = {}
        self.shop.poll(True)
        self.shop.deliver(SALE)
        self.assertEqual(self.api.send.call_count, 1)
        self.assertEqual(self.api.send.call_args.args[0], CHAT.node)
        self.assertTrue(self.api.send.call_args.args[1].endswith("a\nb"))
        self.shop.load("34", ["a"])
        self.assertEqual(self.shop.available("34"), 0)
        self.assertEqual(self.shop.journal()[0][1], "sent")

    def test_timeout_preserves_reservation(self):
        self.stock()
        self.api.send.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.shop.deliver(SALE)
        fresh = Shop(self.api, self.path)
        self.addCleanup(fresh.db.close)
        self.api.order.return_value = order()
        self.assertFalse(fresh.deliver(SALE))
        self.assertEqual(fresh.journal()[0][1], "pending")
        self.assertEqual(fresh.available("34"), 0)
        self.assertEqual(self.api.send.call_count, 1)

    def test_wrong_state_quantity_recipient_and_native_delivery(self):
        self.stock()
        for change in ({"status": "closed"}, {"buyer": {"user_id": 88}}, {"created_at": "2021-01-01T01:00:00Z"},
                       {"type_data": {"offer_id": 34, "amount": 3}},
                       {"type_data": {"offer_id": 34, "amount": 1.2}},
                       {"type_data": {"offer_id": 34, "amount": 1, "secrets": ["native"]}}):
            self.api.order.return_value = order() | change
            with self.assertRaises(StoreError):
                self.shop.deliver(SALE)
        self.assertEqual(self.shop.available("34"), 2)
        self.api.send.assert_not_called()

    def test_greeting_cooldown_and_author(self):
        self.shop.set("hello", "on")
        for mid, uid in ((2, 0), (2, 45), (9, 83)):
            self.api.history.return_value = [(mid, uid, "Hi")]
            self.shop.respond(CHAT)
        self.api.send.assert_not_called()
        self.api.history.return_value = [(2, 83, "Hi")]
        self.shop.respond(CHAT)
        self.shop.respond(CHAT)
        self.api.send.assert_called_once()

    def test_exact_rule_priority(self):
        self.shop.set("rule:help", "Test")
        self.shop.set("hello", "on")
        self.api.history.return_value = [(2, 83, "Help")]
        self.shop.respond(CHAT)
        self.api.send.assert_called_once_with(CHAT.node, "Test")

    def test_thanks_only_paid_to_closed(self):
        self.shop.set("thanks", "on")
        self.shop.poll(True)
        self.api.orders.return_value = [Order("ABC123", "closed", "", "Buyer", "", Decimal(3), "RUB")]
        self.api.order.return_value = order() | {"status": "closed"}
        self.shop.poll(True)
        self.shop.poll(True)
        self.api.send.assert_called_once()


class Menu(unittest.TestCase):
    def setUp(self):
        path = Path(self.enterContext(TemporaryDirectory())) / "prefs"
        self.now = 0
        self.tg = Mock()
        self.panel = Panel(self.tg, FunPay("k"*32), 7, lambda: self.now, path, store=True)
        self.panel.status = USER
        self.panel.access.open = True
        self.panel.ensure_store()
        self.addCleanup(self.panel.close_store)
        self.api = Mock(uid=45)
        self.panel.seller.api = self.api
        self.api.chats.return_value = [CHAT]
        self.api.history.return_value = [(2, 83, "Hello")]
        self.api.order.return_value = order()
        self.api.peer.return_value = 83

    def send(self, text, uid=7):
        self.panel.handle({"message": {"chat": {"type": "private", "id": uid}, "from": {"id": uid},
                                       "message_id": 1, "text": text}})

    def button(self):
        return self.tg.send.call_args.kwargs["menu"]["inline_keyboard"][0][0]["text"]

    def test_private_and_confirm(self):
        self.send("/chat_77", 39)
        self.api.chats.assert_not_called()
        self.send("/chat_77")
        self.send("✍️ Ответить")
        self.send("Hello")
        self.api.send.assert_not_called()
        button = self.button()
        self.send(button)
        self.send(button)
        self.api.send.assert_called_once_with(CHAT.node, "Hello")
        self.send("/lock")
        self.send("/orders")
        self.api.orders.assert_not_called()

    def test_review_confirm_expires(self):
        self.send("/order_abc123")
        self.send("⭐ Ответить")
        self.send("Использовать шаблон")
        button = self.button()
        self.assertIn("Подтвердить", button)
        self.now = 61
        self.send(button)
        self.api.review.assert_not_called()

    def test_stock_prompt(self):
        self.api.editor.return_value = {"active": "on", "price": "5"}
        self.send("/lot_34")
        self.send("🎁 Склад")
        self.send("➕ Загрузить коды")
        self.send("product1\nproduct2")
        self.tg.call.assert_called_once()
        self.assertNotIn("product1", str(self.tg.send.call_args_list))
        self.send(self.button())
        self.assertEqual(self.panel.seller.shop.available("34"), 2)
        self.assertFalse(self.panel.seller.shop.get("lot:34"))
