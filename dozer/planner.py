"""Deadlines, habits and the daily log. The website's /2027 page owns the data; Dozer reads and
changes it through the site on this machine, so the page and the chat always agree."""
import aiohttp

from . import config as C
from .audit import audit

URL = C.get("PLANNER_URL", "http://127.0.0.1:3100/2027/dozer")
PAGE = "https://isaac-dev.eu/2027"


async def _call(**body) -> dict:
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as s:
        async with s.post(URL, json=body, headers={"x-dozer-secret": C.get("HOOK_SECRET")}) as r:
            if r.status != 200:
                raise RuntimeError(f"the website said {r.status}")
            return await r.json()


async def _do(**body) -> str:
    try:
        return (await _call(**body)).get("message") or "Done."
    except (aiohttp.ClientError, TimeoutError, RuntimeError) as e:
        audit("error", where="planner", error=repr(e))
        return "Couldn't reach the planner on the website, so nothing was saved."


async def add_deadline(text: str, when: str = "") -> str:
    return await _do(type="addDeadline", text=text, when=when)


async def finish_deadline(name: str) -> str:
    return await _do(type="doneDeadline", name=name)


async def list_deadlines() -> str:
    try:
        d = (await _call(type="summary"))["deadlines"]
    except (aiohttp.ClientError, TimeoutError, RuntimeError) as e:
        return f"Couldn't reach the planner on the website ({e.__class__.__name__})."
    return "**Deadlines:**\n" + "\n".join(f"• {x}" for x in d) if d else "No deadlines. Add one: `deadline SCS assignment due 15 january`"


async def habit_done(name: str) -> str:
    return await _do(type="tick", name=name)


async def list_habits() -> str:
    try:
        s = await _call(type="summary")
    except (aiohttp.ClientError, TimeoutError, RuntimeError) as e:
        return f"Couldn't reach the planner on the website ({e.__class__.__name__})."
    if not s["habits"]:
        return f"No habits for today. Add them at {PAGE}"
    return "**Today:**\n" + "\n".join(s["habits"]) + f"\nWater: {s['water']} · Sleep: {str(s['sleep']) + ' h' if s['sleep'] is not None else 'not logged'}"


async def log_water(glasses: int = 1) -> str:
    return await _do(type="water", delta=glasses)


async def log_sleep(hours: float) -> str:
    return await _do(type="sleep", hours=hours)


async def day_note(text: str) -> str:
    return await _do(type="note", text=text)


async def brain_dump(text: str) -> str:
    return await _do(type="dump", text=text)


async def briefing_line() -> str:
    """Only what's late or due within two weeks; empty when there's nothing, so the briefing stays short."""
    try:
        d = (await _call(type="summary"))["soon"]
    except Exception as e:
        audit("error", where="planner_briefing", error=repr(e))
        return "**Deadlines:** couldn't read them from the website"
    return "**Deadlines:**\n" + "\n".join(f"• {x}" for x in d) if d else ""


TOOLS = {"add_deadline": add_deadline, "finish_deadline": finish_deadline, "list_deadlines": list_deadlines,
         "habit_done": habit_done, "list_habits": list_habits, "log_water": log_water, "log_sleep": log_sleep,
         "day_note": day_note, "brain_dump": brain_dump}
