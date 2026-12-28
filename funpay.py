"""FunPay session restricted to a single HTTPS origin. Never send or persist raw responses or cookies."""
import json
import re
from dataclasses import dataclass
from decimal import Decimal
from http.client import HTTPSConnection, HTTPException
from http.cookies import SimpleCookie, CookieError
from time import monotonic
from urllib.parse import urlsplit, urlencode


@dataclass(frozen=True)
class Status:
    code: str
    name: str = ""
    uid: int = 0
    balances: tuple[str, ...] = ()


def format_balances(data):
    """Only total balances reported by FunPay. Never infer withdrawal limits."""
    result = []
    amounts = data.get("balances")
    if isinstance(amounts, dict):
        for currency in ("RUB", "USD", "EUR"):
            item = amounts.get(currency)
            if not isinstance(item, dict):
                continue
            raw = str(item.get("amount"))
            if not re.fullmatch(r"-?\d{1,17}(?:\.\d{1,12})?", raw):
                continue
            amount = f"{Decimal(raw):,.2f}".replace(",", " ").replace(".", ",")
            result.append(f"{amount} {currency}")
    return tuple(result)


MESSAGES = {
    "ok": "🟢 FunPay подключён",
    "missing": "⚙️ В BotHost добавь переменную golden_key и перезапусти бота.",
    "invalid": "🔑 Проверь формат golden_key в BotHost. Нужно только значение из 32 символов.",
    "denied": "🔑 FunPay не принял авторизацию. Проверь вход на сайте и обнови golden_key в BotHost.",
    "blocked": "⛔ FunPay сообщил об ограничении аккаунта. Проверь уведомления на сайте.",
    "forbidden": "🟠 FunPay отклонил запрос (403). Проверь вход на сайте и доступ с хостинга.",
    "limited": "🕒 FunPay ограничил частоту запросов. Повторю проверку позже.",
    "offline": "🟠 FunPay временно недоступен. Повторю проверку автоматически.",
    "unknown": "🟠 Не удалось распознать ответ FunPay. Повторю проверку позже.",
    "paused": "⚪ Выход выполнен. Для подключения нажми «🔐 Войти».",
}


class FunPay:
    def __init__(self, key, clock=monotonic):
        self._key = key.strip()
        self._sid = ""
        self.csrf = ""
        self._clock = clock
        self._renew_at = 0
        self.retry_at = 0

    def is_key(self, value):
        return bool(self._key and self._key in value)

    def reset_session(self):
        self._sid = ""
        self.csrf = ""
        self._renew_at = 0

    def check(self):
        if not self._key:
            return Status("missing")
        if not re.fullmatch(r"[a-zA-Z0-9_-]{32}", self._key):
            return Status("invalid")
        self.csrf = ""
        now = self._clock()
        if now < self.retry_at:
            return Status("limited")
        if now >= self._renew_at:
            self._sid = ""
        try:
            result = self._fetch()
            if result.code == "denied" and self._sid:
                # A stale session can fail even with a valid golden_key.
                self._sid = ""
                result = self._fetch()
            if result.code != "ok":
                self._sid = ""
            elif now >= self._renew_at:
                self._renew_at = now + 3600
            return result
        except (OSError, HTTPException):
            return Status("offline")
        except (ValueError, CookieError, RecursionError):
            return Status("unknown")

    def _fetch(self):
        conn = HTTPSConnection("funpay.com", timeout=12)
        cookie = "golden_key=" + self._key
        if self._sid:
            cookie += "; PHPSESSID=" + self._sid
        try:
            conn.request("GET", "/api/account/get", headers={
                "Accept": "application/json", "Cookie": cookie,
                "User-Agent": "FunPayRaven/0.1", "FunPay-Client": "FunPayRaven/0.1",
            })
            resp = conn.getresponse()
            # Do not follow redirects with credentials.
            if 300 <= resp.status < 400:
                dest = urlsplit(resp.getheader("Location", "")).path.rstrip("/")
                if dest.endswith("/account/blocked"):
                    return Status("blocked")
                return Status("denied" if dest.endswith("/account/login") else "unknown")
            if resp.status == 429:
                wait = resp.getheader("Retry-After", "")
                delay = int(wait) if re.fullmatch(r"\d{1,8}", wait) else 900
                self.retry_at = self._clock() + max(300, delay)
                return Status("limited")
            if resp.status == 401:
                return Status("denied")
            if resp.status == 403:
                return Status("forbidden")
            if resp.status != 200:
                return Status("offline")
            raw = resp.read(524289)
            if len(raw) > 524288:
                return Status("unknown")
            body = json.loads(raw)
            if not isinstance(body, dict):
                return Status("unknown")
            if body.get("status") in ("UNAUTHORIZED", "NOT_AUTHORIZED"):
                return Status("denied")
            data = body.get("data")
            if body.get("status") != "SUCCESS" or not isinstance(data, dict):
                return Status("unknown")
            if data.get("banned"):
                return Status("blocked")
            uid, name = data.get("user_id"), data.get("username")
            if uid in (0, "0") or ("user_id" in data and uid is None):
                return Status("denied")
            if not re.fullmatch(r"[1-9][0-9]{0,18}", str(uid)):
                return Status("unknown")
            if not isinstance(name, str) or not re.fullmatch(r"[\w.-]{1,64}", name):
                return Status("unknown")
            if self._key in name or (self._sid and self._sid in name):
                return Status("unknown")
            for h, v in resp.getheaders():
                if h.lower() == "set-cookie":
                    cookies = SimpleCookie()
                    cookies.load(v)
                    if "PHPSESSID" in cookies:
                        sid = cookies["PHPSESSID"].value
                        self._sid = sid if re.fullmatch(r"[\w,-]{1,128}", sid) else ""
            session = data.get("session")
            if isinstance(session, dict) and isinstance(session.get("csrf_token"), str):
                self.csrf = session["csrf_token"]
            return Status("ok", name, int(uid), format_balances(data))
        finally:
            conn.close()


    def request(self, path, form=None, *, as_json=False):
        if self._clock() < self.retry_at:
            raise StoreError(MESSAGES["limited"])
        headers = {"User-Agent": "FunPayRaven/0.4", "FunPay-Client": "FunPayRaven/0.4",
                   "Accept-Language": "ru", "Cookie": "golden_key=" + self._key}
        if self._sid:
            headers["Cookie"] += "; PHPSESSID=" + self._sid
        body = None
        if form is not None:
            headers["X-Requested-With"] = "XMLHttpRequest"
            headers["Origin"] = "https://funpay.com"
            headers["Content-Type"] = ("application/json" if as_json
                                       else "application/x-www-form-urlencoded; charset=UTF-8")
            body = (json.dumps(form) if as_json else urlencode(form, doseq=True)).encode()
        conn = HTTPSConnection("funpay.com", timeout=12)
        try:
            conn.request("GET" if body is None else "POST", path, body=body, headers=headers)
            res = conn.getresponse()
            if res.status == 429:
                wait = res.getheader("Retry-After", "")
                self.retry_at = self._clock() + max(300, int(wait) if re.fullmatch(r"\d{1,8}", wait) else 900)
                raise StoreError(MESSAGES["limited"])
            if res.status != 200:
                raise StoreError(f"FunPay ответил HTTP {res.status}. Проверь /status и сайт.")
            raw = res.read(4194305)
            if len(raw) > 4194304:
                raise StoreError("Слишком большой ответ FunPay. Открой раздел на сайте.")
            return raw.decode("utf-8")
        finally:
            conn.close()


class StoreError(Exception):
    """Only operator-safe messages, never raw exception text from upstream."""
