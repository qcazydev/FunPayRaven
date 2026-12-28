from datetime import datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import main
from funpay import FunPay, StoreError
from market import Market
from reports import MSK
from test_shop import USER, SALE, CHAT, HEADER, order


class DeskTests(unittest.TestCase):
    def setUp(self):
        path = Path(self.enterContext(TemporaryDirectory())) / "prefs"
        self.tg = Mock()
        self.tg.send.return_value = {"message_id": 41}
        self.t = 0
        self.panel = main.Panel(self.tg, FunPay("t" * 32), 7, lambda: self.t, path, store=True)
        self.panel.status = USER
        self.panel.access.open = True
        self.panel.ensure_store()
        self.addCleanup(self.panel.close_store)
        self.s = self.panel.seller
        self.shop = self.s.shop
        self.api = self.s.api = self.shop.market = Mock(uid=45)
        self.api.orders.return_value = [SALE]
        self.api.details.return_value = [order()]
        self.api.chats.return_value = [CHAT]
        self.api.peer.return_value = 83
        self.api.order.return_value = order()
        self.api.history.return_value = []
        self.api.categories.return_value = {4: (1, "Game")}
        self.api.bump.return_value = (True, 1200)
        self.chat = {"type": "private", "id": 7}

    def send(self, value):
        self.panel.handle({"message": {"chat": self.chat, "from": {"id": 7}, "text": value}})

    def key(self, prefix):
        key = next(k for k, v in self.panel.keys.items() if v.startswith(prefix))
        self.assertLessEqual(len(key.encode()), 64)
        return key

    def tap(self, key, uid=7, mid=41):
        self.panel.handle({"callback_query": {"id": "test", "data": key, "from": {"id": uid},
                          "message": {"message_id": mid, "chat": self.chat}}})

    def test_owner_bound_menu_edit_and_stale_query(self):
        self.send("/menu")
        key = self.key("📥")
        self.tap(key, 9)
        self.tap(key, mid=42)
        self.api.orders.assert_not_called()
        self.tap(key)
        self.assertEqual(self.tg.call.call_args.args[0], "editMessageText")
        self.assertIn("Входящие", self.tg.call.call_args.kwargs["text"])
        self.assertIn("inline_keyboard", self.tg.call.call_args.kwargs["reply_markup"])
        self.tap(key)
        self.assertEqual(self.tg.call.call_args.args[0], "answerCallbackQuery")
        self.api.orders.assert_called_once()
        self.tap(self.key("1 · 📦"))
        self.api.order.assert_called_once_with(SALE.id)
        self.send("/lock")
        self.tap(key)
        self.api.orders.assert_called_once()

    def test_inbox_still_shows_messages_if_sales_fail(self):
        self.api.orders.side_effect = TimeoutError
        self.send("/inbox")
        self.assertIn("Не удалось", self.tg.send.call_args.args[1])
        self.tap(self.key("1 · 💬"))
        self.api.history.assert_called_once_with(CHAT.node)

    def test_inline_confirm_once(self):
        self.send("/chats")
        self.tap(self.key("1 · Buyer"))
        self.tap(self.key("⚡ Быстрый"))
        self.tap(self.key("⚡ Ответ 1"))
        confirm = self.key("✅")
        self.api.send.assert_not_called()
        self.tap(confirm)
        self.tap(confirm)
        self.api.send.assert_called_once()

    def test_overnight_and_priority(self):
        self.shop.set("hello", "on")
        self.shop.set("night", "on")
        self.shop.set("hours", "23:00-08:30")
        self.shop.set("rule:help", "Test {buyer}")
        def plan(hour, minute, text="hey"):
            return self.shop.reply_plan(text, "Ben", datetime(2026, 8, 24, hour, minute, tzinfo=MSK))
        self.assertEqual(plan(23, 0)[0], "night")
        self.assertIn("08:30", plan(8, 29)[1])
        self.assertEqual(plan(8, 30)[0], "hello")
        self.assertEqual(plan(2, 0, "HELP"), ("rule", "Test Ben"))
        self.shop.set("hours", "12:00-16:30")
        self.assertEqual(plan(14, 0)[0], "night")
        self.assertEqual(plan(2, 0)[0], "hello")

    def test_night_and_preview(self):
        self.send("/night")
        self.tap(self.key("⏰"))
        self.send("24:00-10:00")
        self.assertFalse(self.shop.get("hours"))
        self.send("/night")
        self.tap(self.key("Включить ночь"))
        self.assertFalse(self.shop.get("night"))
        self.tap(self.key("✅"))
        self.assertTrue(self.shop.get("night"))
        self.tap(self.key("🧪"))
        self.send("hello")
        self.assertIn("02:00", self.tg.send.call_args.args[1])
        self.api.send.assert_not_called()

    def test_pause_keeps_configuration_and_blocks_jobs(self):
        for k in ("hello", "night", "thanks", "lot:34"):
            self.shop.set(k, "on")
        self.shop.set("bump:4", "1")
        self.send("/tools")
        self.tap(self.key("⏸"))
        self.shop.deliver(SALE)
        self.shop.thank(SALE)
        self.shop.respond(CHAT)
        self.s.tick_boost(True)
        self.api.send.assert_not_called()
        self.api.bump.assert_not_called()
        self.api.order.assert_not_called()
        self.tap(self.key("▶"))
        self.assertTrue(self.shop.get("paused"))
        self.tap(self.key("✅"))
        self.assertFalse(self.shop.get("paused"))
        self.assertEqual(self.shop.get("bump:4"), "1")
        self.assertIsNone(self.shop.previous)

    def test_manual_bump_confirmation_and_throttle(self):
        self.send("/raise")
        self.tap(self.key("1 · Game"))
        self.tap(self.key("Поднять один раз"))
        self.api.bump.assert_not_called()
        self.tap(self.key("✅"))
        self.api.bump.assert_called_once_with(4, 1)
        with self.assertRaises(StoreError):
            self.s.run_bump(4, 1, "Game")
        self.api.bump.assert_called_once()
        self.assertFalse(self.shop.get("bump:4"))

    def test_scheduled_bump_handles_wait_and_error(self):
        self.assertFalse(self.s.tick_boost(True))
        self.send("/raise")
        self.tap(self.key("1 · Game"))
        self.tap(self.key("Включить расписание"))
        self.tap(self.key("✅"))
        self.api.bump.return_value = (False, 1500)
        with patch("desk.time.time", return_value=1000):
            self.assertIn("подождать", self.s.tick_boost(True)[0])
            self.assertGreaterEqual(int(self.shop.get("wait:4")), 2500)
            self.assertFalse(self.s.tick_boost(True))
        self.api.bump.side_effect = TimeoutError
        with patch("desk.time.time", return_value=2550):
            self.assertIn("остановлено", self.s.tick_boost(True)[0])
            self.assertFalse(self.shop.get("bump:4"))
            self.assertFalse(self.s.tick_boost(True))
        self.assertEqual(self.api.bump.call_count, 2)

    def test_no_raise_when_category_changed(self):
        self.shop.set("bump:4", "88")
        self.s.tick_boost(True)
        self.api.bump.assert_not_called()
        self.assertFalse(self.shop.get("bump:4"))

    def test_reconcile_requires_fresh_stock(self):
        self.shop.load("34", ["a", "b"])
        self.api.editor.return_value = {"amount": "5", "active": "on"}
        self.send("/stock")
        self.tap(self.key("1 ·"))
        self.tap(self.key("🔄 Сверить"))
        self.shop.load("34", ["c"])
        self.tap(self.key("✅"))
        self.api.change.assert_not_called()
        self.send("/stock")
        self.tap(self.key("1 ·"))
        self.tap(self.key("🔄 Сверить"))
        self.tap(self.key("✅"))
        self.api.change.assert_called_once_with(self.api.editor.return_value, "amount", "3")


class MarketBump(unittest.TestCase):
    def test_catalog_matches_only_owned_sections(self):
        client = Mock()
        game = {"game_id": 1, "name": "Game", "sections": [
            {"local_id": 4, "name": "L", "type_id": "lot"}, {"local_id": 5, "name": "Other", "type_id": "lot"},
            {"local_id": 4, "name": "Currency", "type_id": "chip"}]}
        client.request.side_effect = [
            HEADER + '<div class="offer-list-title-container"><h3><a href="/lots/4/">L</a></h3></div>',
            json.dumps({"status": "SUCCESS", "data": {"games": [game]}})]
        self.assertEqual(Market(client, USER).categories(), {4: (1, "Game · L")})
        self.assertTrue(all(len(c.args) == 1 for c in client.request.call_args_list))

    def test_server_wait_and_unexpected_reply(self):
        client = Mock()
        market = Market(client, USER)
        for reply in ({}, {"url": "https://example.org", "wait": 30}, {"error": 1, "wait": 10},
                      {"wait": -1}, {"modal": True, "wait": 10}):
            client.request.return_value = json.dumps(reply)
            with self.assertRaises(StoreError):
                market.bump(4, 1)
        client.request.return_value = json.dumps({"error": 1, "msg": "Подождите 20 мин", "wait": 1200})
        self.assertEqual(market.bump(4, 1), (False, 1200))
        client.request.assert_called_with("/lots/raise", {"game_id": 1, "node_id": 4, "node_ids[]": 4})
