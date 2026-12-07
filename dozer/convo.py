"""One shared conversation with Isaac, whichever way he talks to Dozer (Discord DMs or the app).

Messages live in data/convo.db so the app can show the history and the brain gets the same recent
context everywhere. Anyone listening (the app's live event stream) gets every new message, the
streamed reply tokens, "thinking" status and confirmation requests as they happen.
"""
import asyncio
import json
import sqlite3
import time
from itertools import count

from . import config as C
from .audit import audit

DB = C.ROOT / "data" / "convo.db"
_ids = count(int(time.time() * 1000))


def _db() -> sqlite3.Connection:
    DB.parent.mkdir(exist_ok=True)
    c = sqlite3.connect(DB)
    c.execute("CREATE TABLE IF NOT EXISTS messages (id INTEGER PRIMARY KEY, ts REAL NOT NULL, role TEXT NOT NULL, "
              "content TEXT NOT NULL, source TEXT NOT NULL, brain TEXT)")
    return c


def add(role: str, content: str, source: str, brain: str | None = None) -> dict:
    """role: user | assistant. source: discord | app. brain: pc | phone | cmd (assistant only)."""
    content = (content or "").strip()
    with _db() as c:
        cur = c.execute("INSERT INTO messages (ts, role, content, source, brain) VALUES (?, ?, ?, ?, ?)",
                        (time.time(), role, content, source, brain))
        row = {"id": cur.lastrowid, "ts": time.time(), "role": role, "content": content, "source": source, "brain": brain}
    publish("message", row)
    return row


def recent(n: int = 50) -> list[dict]:
    with _db() as c:
        rows = c.execute("SELECT id, ts, role, content, source, brain FROM messages ORDER BY id DESC LIMIT ?", (n,)).fetchall()
    return [{"id": r[0], "ts": r[1], "role": r[2], "content": r[3], "source": r[4], "brain": r[5]} for r in reversed(rows)]


def context(n: int = 12) -> list[dict]:
    """The last few turns, shaped for the brain."""
    return [{"role": m["role"], "content": m["content"]} for m in recent(n)]


# ── live events (the app's stream) ──────────────────────────────────────────

_subscribers: set[asyncio.Queue] = set()


def subscribe() -> asyncio.Queue:
    q: asyncio.Queue = asyncio.Queue(maxsize=500)
    _subscribers.add(q)
    return q


def unsubscribe(q: asyncio.Queue) -> None:
    _subscribers.discard(q)


def listeners() -> int:
    return len(_subscribers)


def publish(kind: str, data: dict) -> None:
    payload = json.dumps({"type": kind, **data})
    for q in list(_subscribers):
        try:
            q.put_nowait(payload)
        except asyncio.QueueFull:          # a stuck client: drop it rather than block Dozer
            _subscribers.discard(q)


# ── confirmations asked through the app ─────────────────────────────────────

_pending: dict[str, tuple[asyncio.Future, str]] = {}


async def ask(question: str, timeout: int = 90) -> bool:
    """Show a Yes/No in the app and wait for the answer (False on timeout)."""
    cid = str(next(_ids))
    fut = asyncio.get_running_loop().create_future()
    _pending[cid] = (fut, question)
    audit("confirm_request", question=question, via="app", id=cid)
    publish("confirm", {"id": cid, "question": question})
    try:
        answer = bool(await asyncio.wait_for(fut, timeout))
    except asyncio.TimeoutError:
        answer = None
    finally:
        _pending.pop(cid, None)
    audit("confirm_result", question=question, answer=answer, via="app", id=cid)
    publish("confirm_done", {"id": cid, "answer": answer})
    return bool(answer)


def answer(cid: str, yes: bool) -> bool:
    fut = (_pending.get(cid) or (None,))[0]
    if not fut or fut.done():
        return False
    fut.set_result(yes)
    return True


def open_confirms() -> list[dict]:
    """Questions still waiting (shown again when the app reconnects)."""
    return [{"id": k, "question": q} for k, (_, q) in _pending.items()]
