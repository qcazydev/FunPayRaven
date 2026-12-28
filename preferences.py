"""Local preferences only. No account data, keys or session cookies on disk."""
import json
import os
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from datetime import datetime, timezone, timedelta


CHANNELS = {
    "paid": "Оплаты", "closed": "Подтверждения",
    "refund": "Возвраты", "chat": "Сообщения",
    "delivery": "Выдача", "thanks": "Благодарности",
    "boost": "Поднятия", "errors": "Ошибки",
    "session": "Связь с FunPay", "preview": "Текст сообщений",
}
SOUND = {"normal": "Обычный", "silent": "Без звука", "night": "Тихо с 23 до 8 МСК"}


def wants(prefs, key):
    # The low-level pollers also accept a single switch for all channels.
    return prefs if isinstance(prefs, bool) else prefs.wants(key)


@dataclass(frozen=True)
class Preferences:
    active: bool = True
    alerts: bool = True
    minutes: int = 5
    disabled: tuple[str, ...] = ()
    sound: str = "normal"

    def wants(self, key):
        return self.alerts and key not in self.disabled

    def silent(self, at=None):
        moscow = timezone(timedelta(hours=3))
        hour = (at or datetime.now(moscow)).astimezone(moscow).hour
        return self.sound == "silent" or (self.sound == "night" and (hour >= 23 or hour < 8))


def read_preferences(path: Path) -> Preferences:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return Preferences()
    except (ValueError, OSError):
        return Preferences(active=False)
    if (not isinstance(raw, dict) or type(raw.get("active")) is not bool
            or type(raw.get("alerts")) is not bool or raw.get("minutes") not in (5, 15, 30)):
        return Preferences(active=False)
    disabled, sound = raw.get("disabled", []), raw.get("sound", "normal")
    if (not isinstance(disabled, list) or not all(isinstance(k, str) for k in disabled)
            or not isinstance(sound, str) or sound not in SOUND):
        return Preferences(active=False)
    return Preferences(raw["active"], raw["alerts"], int(raw["minutes"]), tuple(disabled), sound)


def write_preferences(path: Path, prefs: Preferences):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     delete=False) as tmp:
        json.dump(asdict(prefs), tmp)
        tmp.flush()
        os.fsync(tmp.fileno())
    try:
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)
