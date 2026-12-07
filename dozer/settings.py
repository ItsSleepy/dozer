"""Small settings changed from the app (data/settings.json)."""
import json

from . import config as C

FILE = C.ROOT / "data" / "settings.json"
DEFAULTS = {"brainIdleMin": 5}
LIMITS = {"brainIdleMin": (1, 60)}


def _load() -> dict:
    try:
        return {**DEFAULTS, **json.loads(FILE.read_text())}
    except (OSError, ValueError):
        return dict(DEFAULTS)


def get(key: str):
    return _load()[key]


def all() -> dict:
    return _load()


def update(changes: dict) -> dict:
    cur = _load()
    for k, v in changes.items():
        if k in LIMITS:
            lo, hi = LIMITS[k]
            cur[k] = max(lo, min(hi, int(v)))
    FILE.parent.mkdir(exist_ok=True)
    FILE.write_text(json.dumps(cur))
    return cur
