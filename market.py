"""Small, strict adapters for FunPay seller pages and chat."""
import json
import re
from dataclasses import dataclass
from decimal import Decimal
from bs4 import BeautifulSoup
from funpay import StoreError

FORMAT = "FunPay не вернул ожидаемые данные. Обнови сессию или открой раздел на сайте."
STATES = {"paid": "🟡 Оплачен", "closed": "🟢 Завершён", "refunded": "🔴 Возврат",
          "partially_refunded": "🟠 Частичный возврат", "unpaid": "⚪ Не оплачен"}


def require(ok, message=FORMAT):
    if not ok:
        raise StoreError(message)


def clean(node, selector):
    part = node.select_one(selector)
    return " ".join(part.stripped_strings) if part else ""


def money(raw):
    match = re.fullmatch(r"(\d{1,15}(?:[.,]\d{1,8})?)(₽|€|\$|[A-Za-zА-Яа-я]{1,6}\.?)", "".join(raw.split()))
    require(match)
    code = match[2].upper()
    return Decimal(match[1].replace(",", ".")), {"₽": "RUB", "$": "USD", "€": "EUR"}.get(code, code)


@dataclass(frozen=True)
class Order:
    id: str
    state: str
    title: str
    buyer: str
    date: str
    amount: Decimal
    currency: str


@dataclass(frozen=True)
class Chat:
    id: str
    node: str
    name: str
    preview: str
    last: int
    unread: bool


def sales(page):
    header = clean(page, "h1.page-header").lower()
    require(header.startswith(("мои продажи", "my sales", "мої продажі")))
    result = []
    for row in page.select("a.tc-item"):
        key = clean(row, ".tc-order").lstrip("#").strip()
        require(re.fullmatch("[A-Z0-9]{4,24}", key))
        state = "refunded" if "warning" in row["class"] else "paid" if "info" in row["class"] else "closed"
        result.append(Order(key, state, clean(row, ".order-desc div"), clean(row, ".media-user-name span"),
                            clean(row, ".tc-date-time"), *money(clean(row, ".tc-price"))))
    return result


def stats(rows):
    lines = [f"📊 Последние продажи · {len(rows)}", "Первая страница FunPay. Суммы заказов до учёта расходов."]
    for state, title in (("closed", "Завершены"), ("paid", "В работе"), ("refunded", "Возвраты")):
        selected = [r for r in rows if r.state == state]
        lines.append(f"\n{title} · {len(selected)}")
        for code in sorted({r.currency for r in selected}):
            values = [r.amount for r in selected if r.currency == code]
            total = sum(values)
            lines.append(f"{total:.2f} {code} · средний чек {total/len(values):.2f} {code}")
    return "\n".join(lines)


def parse_form(page, key):
    form = page.select_one("form.form-offer-editor")
    require(form, "Лот недоступен для редактирования. Проверь номер лота.")
    fields = {}
    for item in form.select("input[name], textarea[name], select[name]"):
        name = item["name"]
        kind = item.get("type", "").lower()
        if kind in ("submit", "button", "file", "reset") or item.has_attr("disabled"):
            continue
        if kind in ("radio", "checkbox") and not item.has_attr("checked"):
            if kind == "checkbox":
                fields.setdefault(name, "")
            continue
        if item.name == "select":
            if item.find_parent(class_="hidden"):
                continue
            option = item.select_one("option[selected]") or item.select_one("option")
            require(option and not item.has_attr("multiple"))
            value = option.get("value", option.text)
        elif item.name == "textarea":
            value = item.text
        else:
            value = item.get("value", "on" if kind == "checkbox" else "")
        require(not fields.get(name) or fields[name] == value)
        fields[name] = value
    require(fields.get("offer_id") == key and fields.get("node_id") and fields.get("price")
            and not fields.get("deleted", "").strip("0") and "active" in fields and
            form.select_one('input[type="checkbox"][name="active"]'))
    require(not fields.get("auto_delivery") and not fields.get("secrets", "").strip(),
            "У лота уже есть автовыдача FunPay. Управляй им на сайте, чтобы сохранить запас.")
    return fields


class Market:
    def __init__(self, account, profile):
        self.api = account
        self.uid, self.name = profile.uid, profile.name

    def page(self, url):
        doc = BeautifulSoup(self.api.request(url), "html.parser")
        require(clean(doc, ".user-link-name") == self.name)
        body = doc.find("body")
        if body and body.get("data-app-data"):
            token = json.loads(body["data-app-data"]).get("csrf-token")
            if token:
                self.api.csrf = token
        return doc

    def orders(self):
        return sales(self.page("/orders/trade"))

    def history_page(self, cursor=None):
        if cursor is None:
            doc = self.page("/orders/trade")
            sales(doc)
        else:
            require(re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", cursor))
            doc = BeautifulSoup(self.api.request("/orders/trade", {"continue": cursor}), "html.parser")
        keys = [clean(r, ".tc-order").lstrip("#").strip() for r in doc.select("a.tc-item")]
        field = doc.select_one('input[type="hidden"][name="continue"]')
        require(keys or cursor is None or not doc.select_one('input[type="password"]'))
        return keys, field.get("value") if field else None

    def details(self, keys):
        keys = list(dict.fromkeys(keys))
        if not keys:
            return []
        require(len(keys) <= 100 and all(re.fullmatch("[A-Z0-9]{4,24}", k) for k in keys))
        obj = json.loads(self.api.request("/api/orders/get", {
            "order_uids": keys, "include": ["details", "users", "review"]}, as_json=True))
        require(obj.get("status") == "SUCCESS" and isinstance(obj.get("data"), dict))
        result = []
        for key in keys:
            row = obj["data"].get(key)
            require(row and row["order_uid"] == key and int(row["seller"]["user_id"]) == self.uid)
            result.append(row)
        return result

    def order(self, key):
        return self.details([key])[0]

    def peer(self, node):
        m = re.fullmatch(r"users-([1-9]\d{0,18})-([1-9]\d{0,18})", node)
        if m:
            a, b = map(int, m.groups())
            if a < b and self.uid in (a, b):
                return b if a == self.uid else a
        return None

    def runner(self, objects, action=None):
        require(self.api.csrf)
        result = json.loads(self.api.request("/runner/", {
            "objects": json.dumps(objects), "csrf_token": self.api.csrf,
            "request": json.dumps(action) if action else "false"}))
        if action:
            reply = result.get("response")
            require(reply and isinstance(reply, dict) and reply.get("error") is None)
            return
        for obj in result["objects"]:
            if obj.get("type") == objects[0]["type"] and isinstance(obj.get("data"), dict):
                return obj["data"]
        raise StoreError(FORMAT)

    def chats(self):
        data = self.runner([{"type": "chat_bookmarks", "id": self.uid, "tag": "", "data": False}])
        page = BeautifulSoup(data["html"], "html.parser")
        result = []
        for item in page.select("a.contact-item"):
            node, cid = item.get("data-name", ""), item.get("data-id", "")
            if not self.peer(node) or not re.fullmatch(r"\d{1,19}", cid):
                continue
            result.append(Chat(cid, node, clean(item, ".media-user-name"), clean(item, ".contact-item-message"),
                               int(item.get("data-node-msg") or 0), "unread" in item["class"]))
        return result

    def history(self, node):
        require(self.peer(node))
        data = self.runner([{"type": "chat_node", "id": node, "tag": "",
                             "data": {"node": node, "last_message": 0, "content": ""}}])
        require(data["node"]["name"] == node)
        result = []
        for message in data["messages"][-10:]:
            part = BeautifulSoup(message["html"].replace("<br>", "\n"), "html.parser")
            result.append((int(message["id"]), int(message["author"]), clean(part, ".chat-msg-text")))
        return result

    def send(self, node, text):
        require(self.peer(node) and text.strip() and len(text) <= 1500)
        self.runner([], {"action": "chat_message", "data": {"node": node, "last_message": 0, "content": text}})

    def review(self, key, rating, text):
        row = self.order(key)
        review = row.get("review") or {}
        require(review.get("rating") == rating and rating in range(1, 6)
                and not review.get("reply") and not review.get("hidden") and self.api.csrf,
                "Отзыв изменился или на него уже ответили. Обнови заказ.")
        result = json.loads(self.api.request("/orders/review", {
            "authorId": self.uid, "orderId": key, "text": text, "rating": rating, "csrf_token": self.api.csrf}))
        require(result.get("content") and not result.get("error"))

    def categories(self):
        profile = self.page(f"/users/{self.uid}/")
        sections = set()
        for link in profile.select(".offer-list-title-container h3 a[href]"):
            match = re.search(r"/lots/([1-9]\d*)/?$", link["href"])
            if match:
                sections.add(int(match[1]))
        if not sections:
            return {}
        catalog = json.loads(self.api.request("/api/catalog/get"))
        require(catalog.get("status") == "SUCCESS")
        result = {}
        for game in catalog["data"]["games"]:
            for section in game.get("sections", []):
                if section.get("type_id") != "lot":
                    continue
                sid = int(section["local_id"])
                if sid in sections:
                    result[sid] = (int(game["game_id"]), f"{game['name']} · {section['name']}")
        return result

    def bump(self, sid, game):
        # A modal request can itself raise offers. Make just one explicit request.
        ids = (sid,) if type(sid) is int else tuple(dict.fromkeys(sid))
        require(ids and all(type(i) is int and i > 0 for i in ids) and type(game) is int and game > 0)
        data = json.loads(self.api.request("/lots/raise", {"game_id": game, "node_id": ids[0],
                                                          "node_ids[]": ids if len(ids) > 1 else ids[0]}))
        require(isinstance(data, dict) and not data.get("url") and not data.get("modal")
                and not data.get("html"), "Поднятие требует проверки на сайте FunPay.")
        wait = data.get("wait")
        require(str(wait).isascii() and str(wait).isdigit() and 0 < int(wait) < 31536000,
                "FunPay не указал срок ожидания. Проверь раздел на сайте.")
        if data.get("error"):
            require(str(data.get("msg", "")).startswith(("Подождите", "Please wait", "Зачекайте")),
                    "FunPay отклонил поднятие. Проверь раздел на сайте.")
            return False, int(wait)
        return True, int(wait)

    def lots(self):
        page = self.page(f"/users/{self.uid}/")
        result = []
        for item in page.select('a.tc-item[href*="/lots/"]'):
            key = re.search(r"[?&]id=([1-9]\d{0,17})(?:&|$)", item["href"])
            if key:
                result.append((key[1], clean(item, ".tc-desc-text") or clean(item, ".tc-server"),
                               clean(item, ".tc-price"), clean(item, ".tc-amount"),
                               bool(item.select_one(".auto-dlv-icon"))))
        return result

    def editor(self, key):
        require(re.fullmatch(r"[1-9]\d{0,17}", key))
        return parse_form(self.page("/lots/offerEdit?offer=" + key), key)

    def change(self, before, field, value):
        key = before["offer_id"]
        current = self.editor(key)
        def stable(fields):
            return {k: v for k, v in fields.items() if k != "csrf_token"}
        require(stable(before) == stable(current), "Лот уже изменился. Открой его заново.")
        require(field in ("active", "price", "amount") and field in current and self.api.csrf)
        current.update({field: value, "csrf_token": self.api.csrf})
        reply = json.loads(self.api.request("/lots/offerSave", current))
        require(not reply.get("error") and not reply.get("errors"))
        check = self.editor(key)
        require((bool(check[field]) == bool(value)) if field == "active" else Decimal(check[field]) == Decimal(value))
