from datetime import datetime
from dataclasses import replace
from urllib.parse import parse_qs
from preferences import Preferences, read_preferences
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

    def test_all_preview_once_per_game_and_skip_waiting(self):
        self.api.categories.return_value = {4: (1, "Game"), 5: (1, "Other"), 6: (2, "Third"), 7: (2, "Wait")}
        self.shop.set("wait:7", "4102444800")
        self.send("/menu")
        self.tap(self.key("📈 Поднять все"))
        confirm = self.key("✅")
        self.tap(confirm, uid=8)
        self.api.bump.assert_not_called()
        self.tap(confirm)
        self.api.bump.assert_called_once_with((4, 5), 1)
        self.tap(confirm)
        self.s.advance_batch()
        self.assertEqual(self.api.bump.call_count, 1)
        self.t += 2
        self.s.advance_batch()
        self.api.bump.assert_called_with(6, 2)
        self.assertIsNone(self.s.batch)
        self.assertIn("Поднято 3", self.tg.send.call_args.args[1])
        self.assertIn("Ожидание 1", self.tg.send.call_args.args[1])
        self.assertEqual(self.shop.options("bump:"), {})
        self.assertEqual(self.shop.get("wait:4"), self.shop.get("wait:5"))
        self.send("/raiseall")
        self.tap(self.key("✅"))
        self.assertEqual(self.api.bump.call_count, 2)

    def test_stale_catalog_requires_new_confirmation(self):
        self.send("/raiseall")
        self.api.categories.return_value = {4: (2, "Different")}
        self.tap(self.key("✅"))
        self.api.bump.assert_not_called()
        self.send("/raiseall")
        key = self.key("✅")
        self.t += 61
        self.tap(key)
        self.api.bump.assert_not_called()

    def test_cancel_stops_remaining_groups(self):
        self.api.categories.return_value = {4: (1, "One"), 5: (2, "Two")}
        self.send("/raiseall")
        self.tap(self.key("✅"))
        self.tap(self.key("Остановить очередь"))
        self.assertIsNone(self.s.batch)
        self.api.bump.assert_called_once_with(4, 1)

    def test_bulk_partial_failure_and_rate_limit(self):
        self.api.categories.return_value = {4: (1, "One"), 5: (2, "Two"), 6: (3, "Three")}
        self.api.bump.side_effect = [TimeoutError, (False, 7200)]
        self.send("/raiseall")
        self.tap(self.key("✅"))
        self.t = 2
        self.s.advance_batch()
        self.panel.account.retry_at = 900
        self.t = 4
        self.s.advance_batch()
        self.assertIsNone(self.s.batch)
        self.assertEqual(self.api.bump.call_count, 2)
        report = self.tg.send.call_args.args[1]
        self.assertIn("Ожидание 1", report)
        self.assertIn("Не подтверждено 2", report)
        self.assertFalse(self.shop.get("wait:6"))

    def test_all_schedules_wont_run_early_or_when_paused(self):
        self.api.categories.return_value = {4: (1, "One"), 5: (1, "Two")}
        self.send("/raise")
        self.tap(self.key("🗓 Все расписания"))
        self.tap(self.key("Включить для всех"))
        self.assertEqual(self.shop.options("bump:"), {})
        self.tap(self.key("✅"))
        self.assertEqual(self.shop.options("bump:"), {"bump:4": "1", "bump:5": "1"})
        self.shop.set("paused", "on")
        self.s.tick_boost(True)
        self.api.bump.assert_not_called()
        self.shop.set("paused", "")
        self.assertEqual(self.s.tick_boost(Preferences(disabled=("boost",))), [])
        self.api.bump.assert_called_once_with((4, 5), 1)
        self.assertEqual(self.s.tick_boost(True), [])
        self.send("/raise")
        self.tap(self.key("🗓 Все расписания"))
        self.tap(self.key("Отключить для всех"))
        self.tap(self.key("✅"))
        self.assertFalse(any(self.shop.options("bump:").values()))
        self.assertTrue(self.shop.get("wait:4"))

    def test_settings_persist_mute_takes_precedence(self):
        self.send("/settings")
        self.tap(self.key("🔔 Уведомления"))
        self.tap(self.key("🟢 Оплаты"))
        self.tap(self.key("🟢 Текст сообщений"))
        self.tap(self.key("🌙 23"))
        self.tap(self.key("🔕 Отключить"))
        prefs = read_preferences(self.panel.path)
        self.assertFalse(prefs.wants("chat"))
        self.tap(self.key("🔔 Включить"))
        prefs = read_preferences(self.panel.path)
        self.assertTrue(prefs.wants("chat"))
        self.assertFalse(prefs.wants("paid"))
        self.assertFalse(prefs.wants("preview"))
        self.assertEqual(prefs.sound, "night")
        self.assertTrue(prefs.silent(datetime(2026, 10, 5, 23, tzinfo=MSK)))
        self.assertTrue(prefs.silent(datetime(2026, 10, 5, 7, 59, tzinfo=MSK)))
        self.assertFalse(prefs.silent(datetime(2026, 10, 5, 8, tzinfo=MSK)))

    def test_filtering_does_not_prevent_actions(self):
        self.shop.previous, self.shop.contacts = {}, {}
        self.shop.set("hello", "on")
        self.api.history.return_value = [(CHAT.last, 83, "Hi")]
        notices, failures = self.shop.poll(Preferences(disabled=("paid", "preview")))
        self.assertFalse(failures)
        self.assertEqual(len(notices), 1)
        self.assertIn("/chat_77", notices[0])
        self.assertNotIn(CHAT.preview, notices[0])
        self.api.send.assert_called_once()
        self.shop.previous = {SALE.id: "paid"}
        self.api.orders.return_value = [replace(SALE, state="closed")]
        self.assertFalse(self.shop.poll(Preferences(disabled=("closed",)))[0])
        self.api.orders.return_value = [replace(SALE, state="refunded")]
        self.assertIn("Возврат", self.shop.poll(Preferences(disabled=("closed",)))[0][0])

    def test_no_alert_leaks_on_mute_or_lock(self):
        self.shop.previous, self.shop.contacts = {}, {}
        self.shop.set("bump:4", "1")
        self.api.bump.side_effect = TimeoutError
        self.api.orders.side_effect = TimeoutError
        self.panel.prefs = Preferences(alerts=False)
        self.s.poll()
        self.api.bump.assert_called_once()
        self.tg.send.assert_not_called()
        self.panel.prefs = Preferences(sound="silent")
        self.panel.notify("test")
        self.assertTrue(self.tg.send.call_args.kwargs["silent"])
        self.panel.access.lock()
        self.panel.notify("test")
        self.tg.send.assert_called_once()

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
    @patch("funpay.HTTPSConnection")
    def test_group_encoded_as_repeated_section_ids(self, conn):
        response = conn.return_value.getresponse.return_value
        response.status = 200
        response.read.return_value = b'{"wait":7200}'
        api = Market(FunPay("q"*32), USER)
        self.assertEqual(api.bump((4, 5, 4), 1), (True, 7200))
        body = conn.return_value.request.call_args.kwargs["body"].decode()
        self.assertEqual(parse_qs(body), {"node_id": ["4"], "game_id": ["1"], "node_ids[]": ["4", "5"]})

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
