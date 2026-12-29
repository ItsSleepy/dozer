"""Dozer v1 — Discord DM interface, confirmations, watchdog, briefing, webhook."""
import asyncio
import socket
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import discord
import psutil
from aiohttp import ClientSession, ClientTimeout, web

from . import config as C
from . import biz, brutethunder, chat, convo, llm, planner, reminders, rolepicker, scheduler, tools
from .audit import audit, log
from .commands import route

TZ = ZoneInfo(C.TZ_NAME)
intents = discord.Intents.default()
intents.members = True                  # role picker: give new members their join roles
client = discord.Client(intents=intents)
alerts_since_briefing: list[str] = []


# ── helpers ─────────────────────────────────────────────────────────────────

async def owner() -> discord.User:
    return client.get_user(C.OWNER_ID) or await client.fetch_user(C.OWNER_ID)


async def send(dest, text: str, view=None):
    text = text or "(empty)"
    chunks = [text[i:i + 1900] for i in range(0, len(text), 1900)]
    msg = None
    for i, chunk in enumerate(chunks):
        msg = await dest.send(chunk, view=view if i == len(chunks) - 1 else None)
    audit("reply", to=str(getattr(dest, "id", dest)), text=text)
    return msg


async def dm(text: str, view=None):
    return await send(await owner(), text, view)


class Confirm(discord.ui.View):
    def __init__(self, timeout=90):
        super().__init__(timeout=timeout)
        self.value = None

    async def interaction_check(self, i: discord.Interaction) -> bool:
        return i.user.id == C.OWNER_ID

    @discord.ui.button(label="Yes", style=discord.ButtonStyle.success)
    async def yes(self, i: discord.Interaction, _):
        self.value = True
        await i.response.edit_message(view=None)
        self.stop()

    @discord.ui.button(label="No", style=discord.ButtonStyle.secondary)
    async def no(self, i: discord.Interaction, _):
        self.value = False
        await i.response.edit_message(view=None)
        self.stop()


async def confirm(dest, question: str) -> bool:
    view = Confirm()
    audit("confirm_request", question=question)
    await send(dest, question, view)
    await view.wait()
    audit("confirm_result", question=question, answer=view.value)
    if view.value is None:
        await send(dest, "No answer — cancelled.")
    return bool(view.value)


# ── reminders ───────────────────────────────────────────────────────────────

class ReminderView(discord.ui.View):
    def __init__(self, rid: int):
        super().__init__(timeout=6 * 3600)
        self.rid = rid

    async def interaction_check(self, i: discord.Interaction) -> bool:
        return i.user.id == C.OWNER_ID

    async def _done(self, i: discord.Interaction, note: str):
        await i.response.edit_message(content=i.message.content + f"\n*{note}*", view=None)
        self.stop()

    @discord.ui.button(label="Done", style=discord.ButtonStyle.success)
    async def done(self, i: discord.Interaction, _):
        audit("reminder_ack", id=self.rid)
        await self._done(i, "✓ done")

    @discord.ui.button(label="Snooze 10m", style=discord.ButtonStyle.secondary)
    async def s10(self, i: discord.Interaction, _):
        await self._done(i, await reminders.snooze(self.rid, 10))

    @discord.ui.button(label="Snooze 1h", style=discord.ButtonStyle.secondary)
    async def s60(self, i: discord.Interaction, _):
        await self._done(i, await reminders.snooze(self.rid, 60))


async def deliver_reminder(r: dict, late: bool):
    due = datetime.fromisoformat(r["due"]) if not r.get("repeat") else None
    tail = " *(late — Dozer was offline)*" if late else ""
    await dm(f"⏰ **Reminder:** {r['text']}{tail}", ReminderView(r["id"]))


# ── scheduled jobs ──────────────────────────────────────────────────────────

QUIET_TOOLS = {"mc_backup_now", "prune_backups"}   # nightly upkeep: no DM unless it fails
overnight: list[str] = []                          # their results, for the next briefing


async def run_job(job: dict):
    cmd = job["command"]
    r = route(cmd)
    quiet = bool(r and r.tool in QUIET_TOOLS)
    if quiet and r.tool == "mc_backup_now":
        tools.ops.quiet_backup = True
    try:
        if r and r.tool == "briefing":
            text = await briefing_text()
        elif r and r.tool in tools.REGISTRY:
            text = await tools.call(r.tool, **r.args)          # confirmed once, at creation
        else:
            async def read_only(name, args):
                if name in tools.CONFIRM_TOOLS:
                    return "Not allowed in a scheduled task (needs confirmation)."
                return await tools.call(name, **args)
            text = (await llm.run([], cmd, read_only, keep_alive="30s")) if await tools.brain_online() else "Brain offline — skipped."
    except Exception as e:
        text = f"Failed: {e.__class__.__name__}: {e}"
        audit("error", where="run_job", id=job["id"], error=repr(e))
    audit("schedule_result", id=job["id"], result=text)
    failed = text.startswith(("Failed", "Refused", "❌", "A backup is already"))
    if quiet and not failed:
        if r.tool == "prune_backups":
            overnight.append(text)
        return
    await dm(f"⏰ `#{job['id']}` {cmd}\n{text}")


def backup_age_line() -> str:
    files = sorted(tools.ops.BACKUP_DIR.glob("world-*.tar.gz"), key=lambda f: f.stat().st_mtime)
    if not files:
        return "⚠️ no world backups found"
    age = datetime.now().timestamp() - files[-1].stat().st_mtime
    days = age / 86400
    txt = f"{files[-1].name} ({days * 24:.0f} h ago)" if days < 2 else f"⚠️ {files[-1].name} ({days:.0f} days ago)"
    return txt


# ── briefing ────────────────────────────────────────────────────────────────

INBOX_BRIEF = C.ROOT / "data" / "inbox_brief.md"   # written each weekday morning by Claude (Gmail + Calendar)


def inbox_brief() -> str:
    """Today's email/calendar summary from Claude's morning run, or "" if there isn't a fresh one."""
    try:
        st = INBOX_BRIEF.stat()
        if datetime.fromtimestamp(st.st_mtime, TZ).date() != datetime.now(TZ).date():
            return ""
        return INBOX_BRIEF.read_text(encoding="utf-8").strip()[:1500]
    except OSError:
        return ""


site_errors: list[str] = []   # from the website, shown in the next briefing


async def briefing_text() -> str:
    now = datetime.now(TZ)
    states = await tools.service_states()
    down = [u for u, s in states.items() if s != "active"]
    due = await planner.briefing_line()
    parts = [
        f"☀️ **Morning briefing — {now:%A %d %B}**",
        f"**Weather:** {await tools.weather()}",
        *([f"**Calendar & inbox:**\n{inbox_brief()}"] if inbox_brief() else []),
        *([due] if due else []),
        f"**Box:**\n{await tools.get_health()}",
        f"**Services:** {'all up' if not down else 'down: ' + ', '.join(down)}",
        f"**Minecraft:** {await tools.mc_status()}",
        f"**Last world backup:** {backup_age_line()}"
        + (f" · {'✅' if tools.ops.last_backup['ok'] else '❌ failed'}" if tools.ops.last_backup else "")
        + ("".join(f"\n• {o}" for o in overnight[-3:]) if overnight else ""),
        *([f"**Site errors since last briefing:** {len(site_errors)}" + "".join(f"\n• {e}" for e in site_errors[-5:])] if site_errors else []),
        *([f"**Today's reminders:**\n" + "\n".join(f"• {l}" for l in reminders.today_lines())] if reminders.today_lines() else []),
        *(["⚠️ **Minecraft is running an outdated Java** — `restart mc` when nobody's on."] if tools.java_stale() else []),
        f"**Gaming PC:** {(await tools.pc_status()).replace(chr(10), ' · ')}",
        f"**Alerts since last briefing:** {len(alerts_since_briefing)}"
        + ("".join(f"\n• {a}" for a in alerts_since_briefing[-10:]) if alerts_since_briefing else ""),
    ]
    return "\n".join(parts)


async def briefing_loop():
    hh, mm = map(int, C.BRIEFING_TIME.split(":"))
    last_date = None
    while True:
        now = datetime.now(TZ)
        if now.hour == hh and now.minute == mm and last_date != now.date():
            last_date = now.date()
            try:
                audit("briefing", scheduled=True)
                await dm(await briefing_text())
                alerts_since_briefing.clear()
                overnight.clear()
                site_errors.clear()
            except Exception as e:
                audit("error", where="briefing", error=repr(e))
        await asyncio.sleep(20)


# ── watchdog ────────────────────────────────────────────────────────────────

async def alert(text: str):
    alerts_since_briefing.append(f"{datetime.now(TZ):%H:%M} {text}")
    audit("alert", text=text)
    await dm(f"⚠️ {text}")


async def watchdog_loop():
    prev = await tools.service_states()
    reported_down: set[str] = set()   # only say "back up" for something we said went down
    disk_alerted = False
    java_alerted = False
    audit("watchdog_start", states=prev)
    while True:
        await asyncio.sleep(60)
        try:
            cur = await tools.service_states()
            for u, s in cur.items():
                p = prev.get(u)
                if p == "active" and s != "active":
                    reported_down.add(u)
                    await alert(f"**{u}** went {s}. Reply `logs {u}` or `restart {u}`.")
                elif s == "active" and u in reported_down:
                    reported_down.discard(u)
                    await alert(f"**{u}** is back up.")
            prev = cur
            stale = tools.java_stale()
            if stale and not java_alerted:
                java_alerted = True
                await alert("Java was updated on disk but Minecraft is still running the old version. "
                            "Its next stop may not save cleanly unless it goes through RCON. "
                            "When nobody's on (`who's on`), run `restart mc`.")
            elif not stale:
                java_alerted = False
            pct = psutil.disk_usage("/").percent
            if pct >= C.DISK_ALERT_PCT and not disk_alerted:
                disk_alerted = True
                await alert(f"Disk is {pct:.0f}% full.")
            elif pct < C.DISK_ALERT_PCT - 3:
                disk_alerted = False
        except Exception as e:
            audit("error", where="watchdog", error=repr(e))


# ── public IP / DNS watch ───────────────────────────────────────────────────

async def _public_ip() -> str | None:
    try:
        async with ClientSession(timeout=ClientTimeout(total=8)) as s:
            async with s.get("https://api.ipify.org") as r:
                ip = (await r.text()).strip()
                return ip if ip.count(".") == 3 else None
    except Exception:
        return None


async def _resolve(host: str) -> str | None:
    try:
        return await asyncio.get_running_loop().run_in_executor(None, socket.gethostbyname, host)
    except Exception:
        return None


async def ip_watch_loop():
    """DM when the home public IP changes, and again once the DNS-only records
    (mc, mcp) match it. ~/cf-ddns-extra.sh updates them every 5 minutes."""
    last_ip = await _public_ip()
    drifted_since = None
    still_alerted = False
    audit("ip_watch_start", ip=last_ip)
    while True:
        await asyncio.sleep(300)
        try:
            ip = await _public_ip()
            if not ip:
                continue  # offline or ipify unreachable: nothing to compare against
            if last_ip is not None and ip != last_ip:
                await alert(f"Public IP changed {last_ip} → {ip}. mc / mcp DNS should follow within ~5 min.")
                last_ip = ip
                drifted_since = drifted_since or time.time()
                still_alerted = False
            last_ip = last_ip or ip
            stale = []
            for h in C.DDNS_WATCHED_HOSTS:
                r = await _resolve(h)
                if r != ip:
                    stale.append(f"{h} → {r or 'no answer'}")
            if stale:
                if drifted_since is None:
                    drifted_since = time.time()
                    await alert(f"DNS out of sync with {ip}: " + ", ".join(stale))
                elif time.time() - drifted_since > 900 and not still_alerted:
                    still_alerted = True
                    await alert("Still out of sync after 15 min, check the DDNS cron "
                                "(~/cf-ddns-extra.log): " + ", ".join(stale))
            elif drifted_since is not None:
                drifted_since = None
                still_alerted = False
                await alert(f"✅ DNS back in sync with {ip} ({', '.join(h.split('.')[0] for h in C.DDNS_WATCHED_HOSTS)}).")
        except Exception as e:
            audit("error", where="ip_watch", error=repr(e))


# ── website watch ───────────────────────────────────────────────────────────

async def _site_status(url: str) -> tuple[bool, str]:
    try:
        async with ClientSession(timeout=ClientTimeout(total=30)) as s:
            async with s.get(url, allow_redirects=True) as r:
                bad = r.status >= 400 and r.status not in (401, 403)
                return (not bad), f"HTTP {r.status}"
    except asyncio.TimeoutError:
        return False, "timed out"
    except Exception as e:
        return False, e.__class__.__name__


async def site_watch_loop():
    """DM when a website stops loading (5xx, Cloudflare 522, timeout, DNS failure)
    and again when it recovers. Two failed checks in a row, so one blip doesn't page you."""
    fails = {n: 0 for n in C.WATCHED_SITES}
    down = {n: False for n in C.WATCHED_SITES}
    audit("site_watch_start", sites=list(C.WATCHED_SITES))
    while True:
        await asyncio.sleep(120)
        try:
            results = await asyncio.gather(*(_site_status(u) for u in C.WATCHED_SITES.values()))
            for (name, url), (ok, detail) in zip(C.WATCHED_SITES.items(), results):
                fails[name] = 0 if ok else fails[name] + 1
                if fails[name] >= 2 and not down[name]:
                    down[name] = True
                    await alert(f"🌐 **{name}** isn't loading ({detail}): {url}")
                elif ok and down[name]:
                    down[name] = False
                    await alert(f"🌐 **{name}** is back up.")
        except Exception as e:
            audit("error", where="site_watch", error=repr(e))


# ── quote webhook (called by isaac-dev.eu api/send-quote.php) ───────────────

async def quote_hook(request: web.Request):
    if request.headers.get("X-Dozer-Secret") != C.HOOK_SECRET:
        audit("webhook_rejected", path="/hooks/quote", remote=request.remote)
        return web.json_response({"ok": False}, status=403)
    data = await request.json()
    audit("webhook_quote", data=data)
    items = data.get("items", "")
    text = (f"💼 **New IV Studio quote {data.get('ref', '')}**\n"
            f"From: {data.get('who', '?')}\n{items}\n{data.get('totals', '')}")
    await dm(text)
    return web.json_response({"ok": True})


# ── generic notification webhook (isaac-dev.eu access requests, etc.) ───────

async def notify_hook(request: web.Request):
    if request.headers.get("X-Dozer-Secret") != C.HOOK_SECRET or not C.HOOK_SECRET:
        audit("webhook_rejected", path="/hooks/notify", remote=request.remote)
        return web.json_response({"ok": False}, status=403)
    data = await request.json()
    text = str(data.get("text", "")).strip()[:1800]
    if not text:
        return web.json_response({"ok": False}, status=400)
    audit("webhook_notify", text=text, quiet=bool(data.get("quiet")))
    if data.get("quiet"):
        site_errors.append(f"{datetime.now(TZ):%d %b %H:%M} {text[:200]}")
        del site_errors[:-20]
        return web.json_response({"ok": True, "queued": True})
    await dm(text)
    return web.json_response({"ok": True})


def _voice_auth(request: web.Request) -> bool:
    ok = request.headers.get("Authorization", "") == f"Bearer {C.get('VOICE_TOKEN')}" and bool(C.get("VOICE_TOKEN"))
    if not ok:
        got = request.headers.get("Authorization", "")
        tok = got[7:] if got.startswith("Bearer ") else got
        audit("voice_rejected", path=request.path, remote=request.headers.get("X-Real-IP", request.remote),
              sent_len=len(tok), expected_len=len(C.get("VOICE_TOKEN")), has_bars="|" in tok, has_space=" " in tok.strip() or tok != tok.strip())
    return ok


async def _voice_reply(transcript: str, reply: str, speak: bool = True) -> web.Response:
    import base64
    from . import voice
    audio = (base64.b64encode(await voice.synthesize(reply)).decode() or None) if speak else None
    audit("voice_reply", transcript=transcript, reply=reply)
    return web.json_response({"ok": True, "transcript": transcript, "reply": reply,
                              "speech": voice.speakable(reply), "audio_wav_b64": audio})


async def api_voice(request: web.Request):
    """Phone app: raw audio in (wav/ogg/m4a/webm), transcript + reply text + spoken reply out."""
    if not _voice_auth(request):
        return web.json_response({"ok": False}, status=401)
    from . import voice
    audio = await request.read()
    if not audio or len(audio) > 8_000_000:
        return web.json_response({"ok": False, "error": "no audio or too large"}, status=400)
    t0 = datetime.now()
    text = await voice.transcribe(audio)
    reply = await voice.respond(text) if text else "Sorry, I didn't catch that."
    audit("voice_timing", stt_and_reply_s=round((datetime.now() - t0).total_seconds(), 1), bytes=len(audio))
    return await _voice_reply(text, reply)


async def api_text(request: web.Request):
    if not _voice_auth(request):
        return web.json_response({"ok": False}, status=401)
    from . import voice
    body = await request.json()
    text = (body.get("text") or "").strip()
    reply = await voice.respond(text)
    return await _voice_reply(text, reply, speak=bool(body.get("speak", True)))


async def api_ping(request: web.Request):
    if not _voice_auth(request):
        return web.json_response({"ok": False}, status=401)
    brain = await tools.brain_online()
    if brain and request.query.get("warm", "1") == "1":
        asyncio.create_task(tools.pcagent.warm_brain("app opened"))   # ready by the time a question is typed
    return web.json_response({"ok": True, "brain": brain})


async def start_webhook():
    app = web.Application(client_max_size=8_500_000)
    app.router.add_post("/hooks/quote", quote_hook)
    app.router.add_post("/hooks/notify", notify_hook)
    if C.MOBILE_API:
        app.router.add_post("/api/voice", api_voice)
    if C.MOBILE_API or C.APP_API:
        app.router.add_post("/api/text", api_text)
        app.router.add_get("/api/ping", api_ping)
    if C.APP_API:
        from . import appapi
        appapi.register(app, _voice_auth)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", C.HOOK_PORT).start()
    audit("webhook_listening", port=C.HOOK_PORT)


# ── message handling ────────────────────────────────────────────────────────

class DiscordIO:
    """A DM conversation, for chat.handle. The app sees these turns live too (shared conversation)."""
    source = "discord"
    token = None                       # Discord gets the finished reply, not a stream

    def __init__(self, dest):
        self.dest = dest

    async def say(self, text: str, brain: str = "cmd"):
        await send(self.dest, text)
        convo.add("assistant", text, "discord", brain)

    async def ask(self, question: str) -> bool:
        return await confirm(self.dest, question)

    async def status(self, text: str):
        convo.publish("status", {"text": text, "source": "discord"})

    def typing(self):
        return self.dest.typing()


async def handle(message: discord.Message):
    try:
        await chat.handle(message.content, DiscordIO(message.channel))
    finally:
        convo.publish("status", {"text": "", "source": "discord"})


@client.event
async def on_ready():
    audit("startup", user=str(client.user), guilds=[g.name for g in client.guilds])
    if not getattr(client, "_bg", False):
        client._bg = True
        tools.ops.set_notifier(dm)
        scheduler.set_runner(run_job)
        reminders.set_deliver(deliver_reminder)
        asyncio.create_task(reminders.loop())
        tools.pcagent.set_notifier(dm)
        from . import voice
        asyncio.create_task(voice.warm_up())
        asyncio.create_task(tools.pcagent.loop())
        asyncio.create_task(tools.pcagent.brain_watch())
        asyncio.create_task(scheduler.loop())
        asyncio.create_task(watchdog_loop())
        asyncio.create_task(ip_watch_loop())
        asyncio.create_task(site_watch_loop())
        asyncio.create_task(briefing_loop())
        biz.set_notifier(dm)
        # IV Studio lead watching stopped (Dec 2026): Isaac moved to Entity Client
        asyncio.create_task(biz.cs2_loop())
        asyncio.create_task(brutethunder.loop(client))
        await start_webhook()
        audit("online")   # no DM: restarts are routine; the watchdog speaks up if something's wrong


@client.event
async def on_interaction(i: discord.Interaction):
    await rolepicker.on_interaction(i)


@client.event
async def on_member_join(member: discord.Member):
    await rolepicker.on_member_join(member)


@client.event
async def on_voice_state_update(member: discord.Member, before: discord.VoiceState, after: discord.VoiceState):
    await brutethunder.on_voice(member, before, after)


@client.event
async def on_message(message: discord.Message):
    if message.author.bot:
        return
    if not isinstance(message.channel, discord.DMChannel):
        return
    if message.author.id != C.OWNER_ID:
        audit("dm_ignored", author=str(message.author), author_id=message.author.id)
        return
    audit("dm_in", text=message.content)
    try:
        await handle(message)
    except Exception as e:
        audit("error", where="handle", error=repr(e))
        log.exception("handle failed")
        await send(message.channel, f"Something broke: {e.__class__.__name__}. It's logged.")


def main():
    if not C.DISCORD_TOKEN:
        raise SystemExit("DISCORD_TOKEN missing in .env")
    client.run(C.DISCORD_TOKEN, log_handler=None)
