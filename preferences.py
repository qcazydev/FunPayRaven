"""Local preferences only. No account data, keys or session cookies on disk."""
import json
import os
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path


@dataclass(frozen=True)
class Preferences:
    active: bool = True
    alerts: bool = True
    minutes: int = 5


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
    return Preferences(raw["active"], raw["alerts"], int(raw["minutes"]))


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
