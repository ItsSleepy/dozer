"""venv/bin/python -m unittest tests.test_brutethunder"""
import asyncio, json, tempfile, unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

from dozer import brutethunder as b

XML = """<feed xmlns="http://www.w3.org/2005/Atom" xmlns:yt="http://www.youtube.com/xml/schemas/2015">
<entry><yt:videoId>new</yt:videoId><title>CS2 | Ace  #cs2 #gaming</title><published>2026-12-29T10:00:00+00:00</published></entry>
<entry><yt:videoId>old</yt:videoId><title>Old</title><published>2026-01-01T10:00:00+00:00</published></entry></feed>"""
NOW = datetime(2026, 12, 29, 12, tzinfo=timezone.utc)


class T(unittest.TestCase):
    def test_uploads(self):
        v = b.parse_feed(XML)
        self.assertEqual([x["id"] for x in v], ["old", "new"])
        self.assertEqual(b.to_announce(v, None, NOW), [])                    # first look
        self.assertEqual([x["id"] for x in b.to_announce(v, [], NOW)], ["new"])   # the old one is never news
        self.assertEqual(b.to_announce(v, ["new"], NOW), [])
        self.assertEqual(b.to_announce(v, [], NOW + timedelta(days=4)), [])
        self.assertEqual(b.clean_title("CS2 | Ace  #cs2 #gaming"), "CS2 \\| Ace")   # (Discord shows it without the backslash)
        self.assertEqual(b.clean_title("#shorts").lstrip("\\"), "#shorts")

    def test_rooms(self):
        d = Path(tempfile.mkdtemp())
        b.FILE, b.STATE = d / "c.json", d / "s.json"
        b.FILE.write_text(json.dumps({"guild": "1", "lobby": "5"}))
        cat = N(overwrites={})
        room = N(id=9, members=[], delete=AsyncMock())
        guild = N(id=1, bitrate_limit=128000.0, create_voice_channel=AsyncMock(return_value=room))
        lobby = N(id=5, bitrate=128000, category=cat, members=[], delete=AsyncMock())
        class M(N): __hash__ = object.__hash__
        m = M(guild=guild, display_name="Sam", move_to=AsyncMock())
        go = lambda x, y: asyncio.run(b.on_voice(m, N(channel=x), N(channel=y)))
        go(None, lobby)
        m.move_to.assert_awaited_once(); self.assertEqual(b._rooms(), [9])
        room.members = [1]; go(room, None); room.delete.assert_not_awaited()   # someone is still in it
        room.members = []; go(room, None); room.delete.assert_awaited_once(); self.assertEqual(b._rooms(), [])
        go(lobby, None); lobby.delete.assert_not_awaited()                     # only rooms made here are ever deleted
        m.guild = N(id=2); go(None, lobby); m.move_to.assert_awaited_once()    # another server


unittest.main() if __name__ == "__main__" else None
