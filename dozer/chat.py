"""One message from Isaac, handled the same way whichever way it came in (Discord DM or the app).

The transport is an IO object:
  source            "discord" | "app"
  say(text, brain)  send a reply (brain: "pc" for the model, "cmd" for fixed commands)
  ask(question)     Yes/No confirmation -> bool
  status(text)      what Dozer is doing right now (thinking, running a tool...)
  token(text)       a piece of the reply as the model writes it (may be a no-op)
  typing()          async context manager while working
App only (optional on other transports):
  brain             "auto" | "pc" | "phone": which brain Isaac picked
  phone_ready       the phone has a model downloaded
  phone_turn(history, text)  hand the thinking to the phone's own model
Everything said both ways lands in the shared conversation (convo).
"""
import asyncio
import re
from datetime import datetime

from . import convo, llm, pcagent, reminders, scheduler, tools
from .audit import audit
from .commands import HELP, route


# Long or "do some real work" questions go to the PC in Auto mode, even if it has to be woken.
_BIG = re.compile(r"\b(plan|write|draft|summar|explain|compare|analy[sz]|research|essay|email|code|step[- ]by[- ]step|pros and cons)", re.I)


def _big(text: str) -> bool:
    return len(text) > 280 or bool(_BIG.search(text))


async def handle(text: str, io) -> None:
    text = text.strip()
    history = convo.context(12)          # before this message, so it isn't in the context twice
    convo.add("user", text, io.source)
    r = route(text)
    audit("route", text=text, route=r.tool if r else "llm", via=io.source)

    if r and r.tool == "help":
        return await io.say(HELP)
    if r and r.tool == "briefing":
        from .bot import briefing_text
        return await io.say(await briefing_text())
    if r and r.tool == "remind":
        parts = reminders.split_request(r.args["text"])
        if parts and reminders.parse_when(parts[0]):
            return await io.say(await tools.call("set_reminder", when=parts[0], text=parts[1]))
        r = None                     # vague time ("after dinner") -> let the brain interpret it
    if r and r.label == "memory":
        r.label = f"Forget memory #{r.args['rid']}?"
    if r and r.label == "discord":
        r.label = await tools.discordmsg.describe(r.args["server"], r.args["channel"], r.args["text"])
    if r and r.tool == "forget_search":
        hits = tools.memory.matches_for_forget(r.args["text"])
        if not hits:
            return await io.say(f"Nothing in memory matches '{r.args['text']}'.")
        if len(hits) > 1:
            return await io.say("Which one? Reply `forget <id>`:\n" + "\n".join(f"`#{h[0]}` {h[1]}" for h in hits))
        if not await io.ask(f"Forget `#{hits[0][0]}`: {hits[0][1]}?"):
            return await io.say("Kept it.")
        return await io.say(await tools.call("forget_memory", rid=hits[0][0]))
    if r and r.tool == "schedules":
        return await io.say(scheduler.describe())
    if r and r.tool == "schedule_add":
        spec, cmd = r.args["spec"], r.args["command"]
        if not scheduler.valid_spec(spec):
            return await io.say("Invalid schedule. Use `daily HH:MM`, `weekly sun HH:MM` or `every 6h` / `every 30m` (min 15m).")
        if not await io.ask(f"Schedule **{spec}** → `{cmd}`?\nIt will run on its own without asking each time."):
            return await io.say("Cancelled.")
        job = scheduler.add(spec, cmd)
        nxt = datetime.fromisoformat(job["next"]).strftime("%a %d %b %H:%M")
        return await io.say(f"Scheduled `#{job['id']}` — first run {nxt}.")
    if r and r.tool == "schedule_remove":
        return await io.say("Removed." if scheduler.remove(r.args["jid"]) else "No such task.")
    if r and r.tool == "schedule_toggle":
        ok = scheduler.set_enabled(r.args["jid"], r.args["on"])
        return await io.say(("Resumed." if r.args["on"] else "Paused.") if ok else "No such task.")
    if r:
        if r.tool in tools.CONFIRM_TOOLS and not await io.ask(r.label or f"Run {r.tool}?"):
            return await io.say("Cancelled.")
        await io.status(f"Running {r.tool}…")
        return await io.say(await tools.call(r.tool, **r.args))

    # Anything else needs a brain: the gaming PC's, or (in the app) the phone's own model
    pref = getattr(io, "brain", "pc")
    phone = getattr(io, "phone_ready", False)
    pc_up = await tools.brain_online()
    pc_free = pc_up and not pcagent.state["gaming"]
    if phone and (pref == "phone" or (pref == "auto" and not pc_free and not _big(text))):
        return await io.phone_turn(history, text)
    if phone and pref == "auto" and not pc_free:
        why = "a game is running on the PC" if pc_up else "the PC is asleep"
        if not await io.ask(f"This looks like a bigger job and {why}. Use the PC brain for it? (No = answer on the phone)"):
            return await io.phone_turn(history, text)
    if not pc_up:
        if not await io.ask("🧠 The brain (gaming PC) is offline. Wake it and ask? (~30–60 s)"):
            return await io.say("OK — fixed commands still work. Type `help`.")
        await io.say(await tools.call("wake_pc"))
        async with io.typing():
            await io.status("Waking the PC…")
            for _ in range(36):                      # up to ~3 min
                await asyncio.sleep(5)
                if await tools.brain_online():
                    break
            else:
                audit("error", where="wake_wait", error="brain did not come online")
                return await io.say("PC didn't come online in 3 minutes. Is Ollama installed and set to start with Windows?")

    async def execute(name: str, args: dict) -> str:
        if name in tools.CONFIRM_TOOLS:
            desc = ", ".join(f"{k}={v}" for k, v in args.items())
            if not await io.ask(f"Dozer wants to run **{name}** ({desc}). OK?"):
                return "Isaac declined."
        return await tools.call(name, **args)

    async def on_status(msg: str, tool: str = "") -> None:
        await io.status(msg)

    async with io.typing():
        await io.status("Thinking…")
        try:
            answer = await llm.run(history, text, execute, on_token=io.token, on_status=on_status)
        except Exception as e:
            audit("error", where="llm", error=repr(e))
            return await io.say(f"Brain error: {e.__class__.__name__}. Check `pc`.")
    await io.say(answer, brain="pc")
