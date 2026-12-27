"""Password gate for the configured Telegram owner. Store only a salted verifier."""
import hashlib
import hmac
import json
import os
import secrets
import tempfile
from pathlib import Path


def verifier(secret, salt):
    return hashlib.pbkdf2_hmac("sha256", secret.encode("utf-8"), salt, 600_000)


def valid_password(text):
    return (10 <= len(text) <= 128 and text == text.strip()
            and text.isprintable() and not text.startswith("/")
            and any(c.isalpha() for c in text) and any(c.isdigit() for c in text))


class Access:
    def __init__(self, path: Path, owner, clock):
        self.path, self.owner, self.clock = path, owner, clock
        self.open = False
        self.stage = ""
        self.candidate = None
        self.deadline = 0
        self.failures = 0
        self.retry_at = 0
        self.record = None
        self.broken = False
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
            if row["owner"] != owner:
                raise ValueError
            salt, digest = bytes.fromhex(row["salt"]), bytes.fromhex(row["digest"])
            if len(salt) != 24 or len(digest) != 32:
                raise ValueError
            self.record = salt, digest
        except FileNotFoundError:
            pass
        except (ValueError, KeyError, TypeError, OSError):
            self.broken = True

    def _save(self):
        salt, digest = self.candidate
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", dir=self.path.parent,
                                         delete=False, encoding="utf-8") as tmp:
            json.dump({"owner": self.owner, "salt": salt.hex(), "digest": digest.hex()}, tmp)
            tmp.flush()
            os.fsync(tmp.fileno())
        try:
            os.replace(tmp.name, self.path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
        self.record = self.candidate

    def lock(self):
        self.open = False
        self.stage = ""
        self.candidate = None
        self.deadline = 0

    def begin(self, change=False):
        self.lock()
        if self.broken:
            return "Проверь OWNER_ID и файл data/raven-access.json на хостинге. Вход заблокирован."
        if self.clock() < self.retry_at:
            return "Слишком много попыток. Попробуй /login через 5 минут."
        self.deadline = self.clock() + 180
        if self.record:
            self.stage = "change" if change else "login"
            return ("🔐 Смена пароля\n\nВведи текущий пароль Raven." if change else
                    "🔐 Вход в FunPayRaven\n\nВведи пароль Raven отдельным сообщением. "
                    "Ключ FunPay уже берётся из настроек хостинга.")
        self.stage = "create"
        return ("🐦‍⬛ Первый вход в FunPayRaven\n\nПридумай отдельный пароль для панели. "
                "Нужно 10–128 символов, буквы и цифры. Отправь пароль отдельным сообщением.\n\n"
                "Не используй пароль FunPay, Telegram или golden_key. "
                "Бот попытается удалить сообщение с паролем.")

    def enter(self, text):
        now = self.clock()
        if now < self.retry_at:
            return "Слишком много попыток. Повтори /login через 5 минут."
        if not self.stage or now >= self.deadline:
            self.lock()
            return "Начни вход заново командой /login."
        if self.stage == "create":
            if not valid_password(text):
                return "Нужны буквы и цифры, от 10 до 128 символов. Попробуй ещё раз."
            salt = secrets.token_bytes(24)
            self.candidate = salt, verifier(text, salt)
            self.stage = "confirm"
            return "Повтори новый пароль ещё раз."
        if self.stage == "confirm":
            salt, expected = self.candidate
            if len(text) > 128 or not hmac.compare_digest(verifier(text, salt), expected):
                self.stage, self.candidate = "create", None
                return "Пароли не совпали. Введи новый пароль заново."
            try:
                self._save()
            except OSError:
                self.lock()
                return "Не удалось сохранить пароль. Проверь права на папку data и начни /login."
        else:
            salt, expected = self.record
            if len(text) > 128 or not hmac.compare_digest(verifier(text, salt), expected):
                self.failures += 1
                if self.failures >= 5:
                    self.retry_at, self.failures = now + 300, 0
                    self.lock()
                    return "Пять неверных попыток. Повтори /login через 5 минут."
                return "Неверный пароль Raven. Попробуй ещё раз."
            if self.stage == "change":
                self.stage, self.failures = "create", 0
                return "Введи новый пароль Raven из 10–128 символов с буквами и цифрами."
        self.lock()
        self.open, self.failures = True, 0
        return "✅ Доступ к панели открыт."
