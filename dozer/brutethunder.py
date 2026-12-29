"""Isaac's YouTube community server (BruteThunder): posts new uploads and gives people their own voice rooms.

Everything for that server is in this file, so it can move to a bot of its own later. Members cannot talk to
Dozer through it: it only reacts to someone joining the "create a room" voice channel, and to new videos.

data/brutethunder.json (written by the server setup, ids as strings):
  {"guild", "youtube", "uploads", "ping", "lobby"}
data/brutethunder-state.json (written here):
  {"seen": [video ids], "rooms": [channel ids]}
"""
import asyncio
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from xml.etree import ElementTree

import discord
from aiohttp import ClientSession, ClientTimeout

from .audit import audit

DATA = Path(__file__).resolve().parent.parent / "data"
FILE, STATE = DATA / "brutethunder.json", DATA / "brutethunder-state.json"
FEED = "https://www.youtube.com/feeds/videos.xml?channel_id="
EVERY = 300                       # seconds between looks at the feed
FRESH = timedelta(days=3)         # older than this is never announced (a video made public again, a lost state file)
NS = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015"}


def _read(f: Path) -> dict:
    try:
        return json.loads(f.read_text())
    except (OSError, ValueError):
        return {}


def _save(state: dict) -> None:
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    tmp.replace(STATE)


# ── uploads ─────────────────────────────────────────────────────────────────

def parse_feed(xml: str) -> list[dict]:
    """The channel's latest videos, oldest first."""
    out = []
    for e in ElementTree.fromstring(xml).findall("a:entry", NS):
        vid, at = e.findtext("yt:videoId", "", NS), e.findtext("a:published", "", NS)
        if vid and at:
            out.append({"id": vid, "title": e.findtext("a:title", "", NS), "at": datetime.fromisoformat(at)})
    return sorted(out, key=lambda v: v["at"])


def to_announce(videos: list[dict], seen: list[str] | None, now: datetime) -> list[dict]:
    """The videos to post. The first look ever (no list yet) only learns what is there."""
    return [] if seen is None else [v for v in videos if v["id"] not in seen and now - v["at"] < FRESH]


def clean_title(title: str) -> str:
    """Without the hashtags at its end."""
    return discord.utils.escape_markdown(re.sub(r"(\s*#\w+)+\s*$", "", title).strip() or title)


async def check_uploads(client: discord.Client) -> None:
    conf, state = _read(FILE), _read(STATE)
    chan = client.get_channel(int(conf["uploads"]))
    if chan is None:
        raise RuntimeError("the uploads channel is gone")
    async with ClientSession(timeout=ClientTimeout(total=20)) as s, s.get(FEED + conf["youtube"]) as r:
        r.raise_for_status()
        videos = parse_feed(await r.text())
    seen = state.get("seen")
    for v in to_announce(videos, seen, datetime.now(timezone.utc)):
        await chan.send(f"<@&{conf['ping']}> New video: **{clean_title(v['title'])}**\nhttps://youtu.be/{v['id']}",
                        allowed_mentions=discord.AllowedMentions(roles=True, everyone=False, users=False))
        audit("upload_posted", video=v["id"], title=v["title"])
        state = {**_read(STATE), "seen": [*seen, v["id"]]}   # kept at once: a crash after this must not post it twice
        seen = state["seen"]
        _save(state)
    ids = list(dict.fromkeys([*(seen or []), *(v["id"] for v in videos)]))[-200:]
    if ids != seen:
        _save({**_read(STATE), "seen": ids})


async def loop(client: discord.Client) -> None:
    if not FILE.exists():
        return
    await tidy_rooms(client)
    failed = 0
    while True:
        try:
            await check_uploads(client)
            failed = 0
        except Exception as e:
            failed += 1
            # YouTube's feed fails for a few minutes now and then: worth a line only when it lasts
            if failed in (6, 288):
                audit("error", where="uploads", error=repr(e), times=failed)
        await asyncio.sleep(EVERY)


# ── voice rooms ─────────────────────────────────────────────────────────────

_lock = asyncio.Lock()


def _rooms(change=None) -> list[int]:
    state = _read(STATE)
    rooms = state.get("rooms", [])
    if change:
        rooms = change(rooms)
        _save({**state, "rooms": rooms})
    return rooms


async def _close_if_empty(chan) -> None:
    if chan is None or chan.id not in _rooms() or chan.members:
        return
    try:
        await chan.delete(reason="Voice room is empty")
    except discord.NotFound:
        pass
    _rooms(lambda r: [x for x in r if x != chan.id])


async def tidy_rooms(client: discord.Client) -> None:
    """Rooms that emptied while Dozer was off."""
    for cid in _rooms():
        chan = client.get_channel(cid)
        try:
            if chan is None:
                _rooms(lambda r: [x for x in r if x != cid])
            else:
                await _close_if_empty(chan)
        except discord.HTTPException as e:
            audit("error", where="tidy_rooms", error=repr(e))


async def on_voice(member: discord.Member, before: discord.VoiceState, after: discord.VoiceState) -> None:
    conf = _read(FILE)
    if str(member.guild.id) != conf.get("guild") or before.channel == after.channel:
        return
    async with _lock:
        try:
            if after.channel and str(after.channel.id) == conf["lobby"]:
                room = await member.guild.create_voice_channel(
                    f"🔊・{member.display_name[:80]}'s room", category=after.channel.category, reason="Voice room",
                    bitrate=int(min(after.channel.bitrate, member.guild.bitrate_limit)),   # the lobby's own; less again if the boosts end
                    # the person may rename it and set a limit from Discord's own channel settings
                    overwrites={**after.channel.category.overwrites, member: discord.PermissionOverwrite(manage_channels=True, move_members=True)})
                _rooms(lambda r: [*r, room.id])
                try:
                    await member.move_to(room, reason="Voice room")
                except discord.HTTPException:      # left again already
                    await _close_if_empty(room)
            await _close_if_empty(before.channel)
        except discord.HTTPException as e:
            audit("error", where="voice_room", error=repr(e))
