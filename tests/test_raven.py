"""Offline checks. No real credentials or network connections are used."""
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest
from unittest.mock import Mock, patch

import main
import funpay

KEY = "a" * 32
TOKEN = "1234:" + "x" * 35
OWNER = 734
ACCOUNT = {"status": "SUCCESS", "data": {"user_id": 45, "username": "Shop_Test"}}


def response(status=200, data=ACCOUNT, **headers):
    reply = Mock(status=status)
    reply.read.return_value = data if isinstance(data, bytes) else json.dumps(data).encode()
    reply.getheaders.return_value = list(headers.items())
    reply.getheader.side_effect = headers.get
    return reply


def msg(text, uid=OWNER, kind="private"):
    return {"update_id": 10, "message": {"chat": {"type": kind, "id": uid},
                                        "from": {"id": uid}, "text": text}}


class TestRaven(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.http = self.enterContext(patch("funpay.HTTPSConnection"))
        self.tg_http = self.enterContext(patch("main.HTTPSConnection"))
        self.output = self.enterContext(patch("sys.stdout", new_callable=StringIO))
        self.conn = self.http.return_value
        self.conn.getresponse.return_value = response()
        self.api = funpay.FunPay(KEY, lambda: self.now)
        self.tg = Mock()
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.panel = main.Panel(self.tg, self.api, OWNER, lambda: self.now, self.folder / "prefs.json")
        self.panel.access.open = True

    def tearDown(self):
        for secret in (KEY, TOKEN, "session_id_xyz"):
            self.assertNotIn(secret, self.output.getvalue() + str(self.tg.send.call_args_list))

    def test_owner_panel(self):
        self.panel.tick()
        self.tg.send.assert_not_called()
        self.panel.handle(msg("/start"))
        self.panel.handle(msg("👤 Профиль"))
        self.assertIn("https://funpay.com/users/45/", self.tg.send.call_args.args[1])
        self.assertEqual(self.tg.send.call_args.args[0], OWNER)
        self.http.assert_called_once_with("funpay.com", timeout=12)
        self.assertEqual(self.conn.request.call_args.args, ("GET", "/api/account/get"))
        self.assertEqual(self.conn.request.call_args.kwargs["headers"]["Cookie"], "golden_key=" + KEY)

    def test_no_access_from_groups_or_strangers(self):
        for event in (msg("/start", 777), msg("/check", kind="supergroup"),
                      msg("/profile", kind="channel"), msg("/id", 1, "group"), {"callback_query": {}}):
            self.panel.handle(event)
        spoof = msg("/start")
        spoof["message"]["chat"]["id"] = 777
        self.panel.handle(spoof)
        self.http.assert_not_called()
        self.tg.send.assert_not_called()

    def test_setup_never_grants_first_user_access(self):
        self.panel.owner = None
        self.panel.tick()
        self.panel.handle(msg("/id", 55))
        self.panel.handle(msg("/profile", 55))
        self.assertIsNone(self.panel.owner)
        self.tg.send.assert_called_once()
        self.assertIn("55", self.tg.send.call_args.args[1])
        self.http.assert_not_called()

    def test_missing_and_malformed_credentials(self):
        for k in ("", "short", KEY + "\r\nInjected:x", "a" * 31 + ";"):
            self.assertIn(funpay.FunPay(k).check().code, ("missing", "invalid"))
        self.http.assert_not_called()
        for env in ({}, {"BOT_TOKEN": TOKEN, "OWNER_ID": "-1"}):
            with self.assertRaises(SystemExit):
                main.run(env)
        self.tg_http.assert_not_called()

    def test_session_rotation(self):
        self.conn.getresponse.return_value = response(**{"Set-Cookie": "PHPSESSID=session_id_xyz; Secure; HttpOnly"})
        for now, expected in ((0, False), (300, True), (3600, False)):
            self.now = now
            self.assertEqual(self.api.check().code, "ok")
            sent = self.conn.request.call_args.kwargs["headers"]["Cookie"]
            self.assertEqual("PHPSESSID=" in sent, expected)

    def test_recover_stale_session_once(self):
        self.conn.getresponse.side_effect = [
            response(**{"Set-Cookie": "PHPSESSID=session_id_xyz"}), response(401), response()]
        self.api.check()
        self.assertEqual(self.api.check().code, "ok")
        self.assertEqual(self.conn.request.call_count, 3)
        self.assertNotIn("PHPSESSID", self.conn.request.call_args.kwargs["headers"]["Cookie"])

    def test_notification_on_failure_and_recovery(self):
        self.conn.getresponse.side_effect = [response(), response(401), response(401), response()]
        for t in (0, 301, 602, 903):
            self.now = t
            self.panel.tick()
        self.assertEqual(self.tg.send.call_count, 2)
        self.assertIn("не принял", self.tg.send.call_args_list[0].args[1])
        self.assertIn("восстановлена", self.tg.send.call_args.args[1])

    def test_unknown_responses_and_redirects(self):
        pairs = [(response(302, Location="https://example.org/"), "unknown"),
                 (response(302, Location="/account/login/"), "denied"),
                 (response(403), "forbidden"), (response(502), "offline"),
                 (response(data={"status": "SUCCESS", "data": {"banned": True}}), "blocked"),
                 (response(data=b"<html/>"), "unknown"), (response(data={}), "unknown"),
                 (response(data={"status": "SUCCESS", "data": {"user_id": 0}}), "denied"),
                 (response(data={"status": "SUCCESS","data": {"user_id": 5, "username": KEY}}), "unknown")]
        for reply, code in pairs:
            self.conn.getresponse.return_value = reply
            self.assertEqual(self.api.check().code, code)
        self.assertEqual(self.http.call_count, len(pairs))

    def test_timeout_and_retry_after(self):
        self.conn.getresponse.side_effect = [TimeoutError(KEY), response(429, **{"Retry-After": "650"}), response()]
        self.panel.tick()
        self.now = 301
        self.panel.tick()
        self.now = 700
        self.panel.handle(msg("/check"))
        self.panel.tick()
        self.assertEqual(self.http.call_count, 2)
        self.now = 960
        self.panel.tick()
        self.assertEqual(self.panel.status.code, "ok")

    def test_cooldown(self):
        self.panel.handle(msg("/check"))
        self.panel.handle(msg("🔄 Проверить"))
        self.assertEqual(self.http.call_count, 1)
        self.now = 21
        self.panel.handle(msg("/check"))
        self.assertEqual(self.http.call_count, 2)

    def test_protect_existing_webhook(self):
        self.tg_http.return_value.getresponse.side_effect = [
            response(data={"ok": True, "result": {}}),
            response(data={"ok": True, "result": {"url": "https://example.org"}})]
        with self.assertRaisesRegex(SystemExit, "webhook"):
            main.run({"BOT_TOKEN": TOKEN, "OWNER_ID": str(OWNER), "golden_key": KEY})
        self.http.assert_not_called()

    def test_end_to_end_mock_telegram(self):
        def tg_ok(value):
            return response(data={"ok": True, "result": value})
        conn = self.tg_http.return_value
        conn.getresponse.side_effect = [
            tg_ok({"id": 123}), tg_ok({"url": ""}), tg_ok([msg("/profile")]),
            tg_ok({"message_id": 12}), response(409, {"ok": False, "error_code": 409})]
        with self.assertRaisesRegex(SystemExit, "Токен уже"):
            main.run({"BOT_TOKEN": TOKEN, "OWNER_ID": str(OWNER), "golden_key": KEY})
        calls = conn.request.call_args_list
        self.assertEqual([c.args[1].split("/")[-1] for c in calls],
                         ["getMe", "getWebhookInfo", "getUpdates", "sendMessage", "getUpdates"])
        self.assertEqual(json.loads(calls[-1].kwargs["body"])["offset"], 11)
        sent = json.loads(calls[-2].kwargs["body"])
        self.assertNotIn("Shop_Test", sent["text"])
        self.assertIn("пароль", sent["text"].lower())
        self.assertEqual(sent["chat_id"], OWNER)
        self.assertNotIn(KEY, str(calls))
        self.assertNotIn(TOKEN, str(self.conn.request.call_args_list))


    def test_profile_balance_missing_currency_and_zero(self):
        data = dict(ACCOUNT["data"], balances={"USD": {"amount": 0}, "RUB": {"amount": "1289.45"},
                                             "EUR": {"amount": "nan"}})
        self.conn.getresponse.return_value = response(data={"status": "SUCCESS", "data": data})
        self.panel.handle(msg("👤 Мой аккаунт"))
        text = self.tg.send.call_args.args[1]
        self.assertIn("1 289,45 RUB", text)
        self.assertIn("0,00 USD", text)
        self.assertNotIn("EUR", text)
        self.assertNotIn("баланс", self.output.getvalue())

    def test_logout_persists_until_login(self):
        folder = self.enterContext(TemporaryDirectory())
        path = Path(folder) / "data" / "prefs.json"
        self.panel.path = path
        self.panel.handle(msg("/start"))
        self.panel.handle(msg("/logout"))
        self.panel.handle(msg("Подтвердить выход", 812))
        self.assertTrue(self.panel.prefs.active)
        self.panel.handle(msg("Подтвердить выход"))
        self.assertFalse(self.panel.prefs.active)
        self.assertIsNone(self.panel.status)
        self.assertNotIn(KEY, path.read_text())
        other = main.Panel(self.tg, self.api, OWNER, lambda: self.now, path)
        self.now = 700
        other.tick()
        other.handle(msg("/profile"))
        self.assertNotIn("Shop_Test", self.tg.send.call_args.args[1])
        self.assertEqual(self.http.call_count, 1)
        other.handle(msg("🔐 Войти"))
        self.assertFalse(other.access.open)
        other.handle(msg("Example-Pass-846"))
        other.handle(msg("Example-Pass-846"))
        self.assertTrue(other.prefs.active)
        self.assertEqual(self.http.call_count, 2)
        self.assertEqual(other.status.code, "ok")

    def test_logout_timeout_and_cancel(self):
        self.panel.handle(msg("/logout"))
        self.now = 61
        self.panel.handle(msg("/confirm"))
        self.assertTrue(self.panel.prefs.active)
        self.panel.handle(msg("/logout"))
        self.panel.handle(msg("Отмена"))
        self.panel.handle(msg("/confirm"))
        self.assertTrue(self.panel.prefs.active)

    def test_mute_and_interval(self):
        self.panel.tick()
        self.panel.handle(msg("🔕 Отключить уведомления"))
        self.panel.handle(msg("15 мин"))
        self.assertFalse(self.panel.prefs.alerts)
        self.assertEqual(self.panel.next_check, 900)
        self.tg.send.reset_mock()
        self.now = 901
        self.conn.getresponse.return_value = response(401)
        self.panel.tick()
        self.assertEqual(self.panel.status.code, "denied")
        self.tg.send.assert_not_called()
        self.panel.handle(msg("🔔 Включить уведомления"))
        self.assertTrue(self.panel.prefs.alerts)

    def test_manual_refresh_drops_cookie(self):
        self.conn.getresponse.return_value = response(**{"Set-Cookie": "PHPSESSID=session_id_xyz"})
        self.panel.tick()
        self.now = 25
        self.panel.handle(msg("🔄 Обновить сессию"))
        self.assertEqual(self.conn.request.call_count, 2)
        self.assertNotIn("PHPSESSID", self.conn.request.call_args.kwargs["headers"]["Cookie"])

    def test_private_settings_and_safe_input(self):
        for command in ["/logout", "/confirm", "/login", "/mute", "/interval30", "/balance"]:
            self.panel.handle(msg(command, 999))
        self.tg.send.assert_not_called()
        self.panel.handle(msg("/login " + KEY))
        self.assertNotIn(KEY, self.tg.send.call_args.args[1])
        self.assertTrue(self.panel.prefs.active)
        self.assertTrue(self.panel.prefs.alerts)
        self.assertEqual(self.panel.prefs.minutes, 5)

    def test_self_id_does_not_grant_access(self):
        self.panel.handle(msg("/id", 17))
        self.tg.send.assert_called_once_with(17, "Твой Telegram ID — 17.", menu=False)
        self.panel.handle(msg("/profile", 17))
        self.panel.handle(msg("/start", 17))
        self.assertEqual(self.tg.send.call_count, 1)
        self.assertEqual(self.panel.owner, OWNER)
        self.http.assert_not_called()


    def test_password_setup_persistence_and_login(self):
        p = self.panel
        p.access.lock()
        p.handle(msg("/start"))
        secret = "Example-test-only74"
        for _ in range(2):
            event = msg(secret)
            event["message"]["message_id"] = 41
            p.handle(event)
        self.assertTrue(p.access.open)
        self.tg.call.assert_called_with("deleteMessage", chat_id=OWNER, message_id=41)
        self.assertNotIn(secret, p.access.path.read_text())
        self.assertNotIn(secret, self.output.getvalue() + str(self.tg.send.call_args_list))
        new = main.Panel(self.tg, self.api, OWNER, lambda: self.now, p.path)
        new.handle(msg("/profile"))
        self.assertFalse(new.access.open)
        self.assertNotIn("Shop_Test", self.tg.send.call_args.args[1])
        new.handle(msg(secret, 991))
        self.assertFalse(new.access.open)
        new.handle(msg(secret))
        self.assertTrue(new.access.open)
        new.handle(msg("/lock"))
        self.assertFalse(new.access.open)

    def test_password_retry_limit_and_change(self):
        p = self.panel
        p.access.lock()
        secret = "Example-Bot-396"
        for text in ["/start", secret, secret, "/lock", "/login"] + ["Wrong"] * 5:
            p.handle(msg(text))
        self.assertFalse(p.access.open)
        p.handle(msg("/login"))
        p.handle(msg(secret))
        self.assertFalse(p.access.open)
        self.now += 301
        for text in ["/login", secret, "/password", secret, "Change-Raven-123", "Change-Raven-123"]:
            p.handle(msg(text))
        self.assertTrue(p.access.open)
        p.handle(msg("/lock"))
        p.handle(msg("/login"))
        p.handle(msg(secret))
        self.assertFalse(p.access.open)
        p.handle(msg("Change-Raven-123"))
        self.assertTrue(p.access.open)

    def test_password_denies_key_and_corrupt_state(self):
        p = self.panel
        p.access.lock()
        p.handle(msg("/login"))
        p.handle(msg(KEY))
        self.assertIsNone(p.access.candidate)
        p.handle(msg("New-password-764"))
        p.handle(msg("Wrong-repeat"))
        self.assertFalse(p.access.open)
        p.access.path.write_text("invalid")
        new = main.Panel(self.tg, self.api, OWNER, lambda: self.now, p.path)
        new.handle(msg("/login"))
        self.assertTrue(new.access.broken)
        self.assertFalse(new.access.open)

    def test_locked_panel_no_alert_leaks(self):
        p = self.panel
        p.access.lock()
        self.conn.getresponse.side_effect = [response(401), response()]
        p.tick()
        self.now = 400
        p.tick()
        self.tg.send.assert_not_called()
        p.handle(msg("/balance"))
        self.assertNotIn("Shop_Test", self.tg.send.call_args.args[1])
