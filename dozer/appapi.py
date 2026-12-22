"""JSON endpoints for the Command Center phone app (Home tab).

Thin wrappers around what Dozer already does (health, services, restarts, Wake-on-LAN, the gaming
PC agent), so the app and the Discord DMs share one implementation. Enabled with APP_API=1 in .env;
uses the same bearer token as the phone API (VOICE_TOKEN). Chat goes through the existing /api/text.
"""
import asyncio
import re
import json
import time

import psutil
from aiohttp import web

from . import chat, convo, llm, settings
from . import config as C
from . import pcagent, tools
from .audit import audit

DEVICES_FILE = C.ROOT / "data" / "devices.json"
MC_UNITS = {C.MC_UNIT, "eugh", "mc-party", "mc-vanilla"}   # Minecraft is controlled through mc-panel
PC_ACTIONS = {"off", "restart", "sleep", "lock", "cancel"}


def _health() -> dict:
    mem = psutil.virtual_memory()
    disk = psutil.disk_usage("/")
    swap = psutil.swap_memory()
    temp = None
    try:
        temps = psutil.sensors_temperatures()
        for name in ("k10temp", "coretemp", "acpitz"):
            if temps.get(name):
                temp = round(temps[name][0].current)
                break
    except Exception:
        pass
    return {
        "cpuPct": round(psutil.cpu_percent(interval=0.4)),
        "cores": psutil.cpu_count(),
        "load": [round(x, 2) for x in psutil.getloadavg()],
        "tempC": temp,
        "ramUsedMB": round((mem.total - mem.available) / 2**20),
        "ramTotalMB": round(mem.total / 2**20),
        "swapUsedMB": round(swap.used / 2**20),
        "diskUsedGB": round(disk.used / 2**30),
        "diskTotalGB": round(disk.total / 2**30),
        "uptimeSec": int(time.time() - psutil.boot_time()),
    }


async def _services() -> list:
    units = list(C.WATCHED_SERVICES)
    # one systemctl call for all units; it prints one state per line, in order
    _, out = await tools._run("systemctl", "is-active", *units)
    states = out.splitlines()
    return [{"unit": u, "state": states[i] if i < len(states) else "unknown",
             "minecraft": u in MC_UNITS} for i, u in enumerate(units)]


async def _pc() -> dict:
    ping_task = tools._run("ping", "-c", "1", "-W", "1", C.PC_IP, timeout=4)
    (code, _), brain = await asyncio.gather(ping_task, tools.brain_online())
    st = pcagent.state
    agent = st["last_status"] if st["last_status"] and time.time() - st["last_ok"] < 120 else None
    if (code == 0 or brain) and not agent:
        try:
            agent = await asyncio.wait_for(pcagent.status(), 4)
        except Exception:
            agent = None
    gpu = (agent or {}).get("gpu") or {}
    return {
        "on": code == 0 or brain or bool(agent),
        "brain": brain,
        "model": C.OLLAMA_MODEL,
        "agent": bool(agent),
        "uptimeSec": (agent or {}).get("uptime_s"),
        "idleSec": (agent or {}).get("idle_s"),
        "games": (agent or {}).get("games") or [],
        "gpu": {"utilPct": gpu.get("util_pct"), "tempC": gpu.get("temp_c"),
                "vramUsedMB": gpu.get("vram_used_mb"), "vramTotalMB": gpu.get("vram_total_mb")} if "util_pct" in gpu else None,
        "wokenByDozer": bool(st.get("woke_at")),
    }


def _load_devices() -> dict:
    try:
        return json.loads(DEVICES_FILE.read_text())
    except Exception:
        return {"devices": [], "low": 20, "reportedAt": None}


_devices = _load_devices()


def _juice_auth(request: web.Request) -> bool:
    """Juice on the gaming PC reports with its own token, which can only write battery readings."""
    tok = C.get("DEVICES_TOKEN")
    return bool(tok) and request.headers.get("Authorization", "") == f"Bearer {tok}"


# ── chat from the app ───────────────────────────────────────────────────────

# The phone's model is small and slow at reading long prompts, so it gets a short prompt and only the
# tools that matter on the go (~1k tokens instead of ~5k).
PHONE_TOOLS = {"get_health", "get_services", "restart_service", "pc_status", "pc_info", "pc_power", "pc_launch",
               "pc_media", "wake_pc", "mc_status", "mc_players", "weather", "remember", "recall", "set_reminder",
               "list_reminders", "web_search", "add_deadline", "list_deadlines", "habit_done"}


def phone_tools() -> list:
    out = []
    for t in llm.TOOL_SCHEMAS:
        f = t["function"]
        if f["name"] in PHONE_TOOLS:
            out.append({"type": "function", "function": {**f, "description": f["description"].split(". ")[0][:120]}})
    return out


def phone_system(text: str) -> str:
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from . import memory
    now = datetime.now(ZoneInfo(C.TZ_NAME)).strftime("%A %d %B %Y, %H:%M")
    mem = memory.context_for(text)
    return ("You are Dozer, Isaac's personal assistant. You're running on his phone (a small model). "
            "Talk to him directly as \"you\". Be short and plain. Use a tool for anything about the real state of "
            "his server, PC, Minecraft, weather or reminders; never guess it. If a tool fails, say so. "
            "For long writing or deep reasoning, say it's a job for the PC brain.\n"
            f"Now (Malta): {now}" + (f"\n{mem}" if mem else ""))


_busy = {"n": 0}


class AppIO:
    """A message sent from the app. Replies, live tokens, status and Yes/No questions go out on the
    event stream (GET /api/app/events); the request that sent the message returns straight away."""
    source = "app"

    def __init__(self, brain: str, phone_ready: bool):
        self.brain = brain if brain in ("auto", "pc", "phone") else "auto"
        self.phone_ready = phone_ready

    async def say(self, text: str, brain: str = "cmd"):
        convo.add("assistant", text, "app", brain)

    async def ask(self, question: str) -> bool:
        return await convo.ask(question)

    async def status(self, text: str):
        convo.publish("status", {"text": text, "source": "app"})

    async def token(self, text: str):
        convo.publish("token", {"text": text})

    def typing(self):
        import contextlib
        return contextlib.nullcontext()

    async def phone_turn(self, history: list, text: str):
        """The phone's own model answers: it gets the same prompt, notes and tools as the PC brain,
        calls tools through POST /api/app/tool and posts the answer to /api/app/turn."""
        convo.publish("phone_turn", {"text": text, "history": history[-6:],
                                     "system": phone_system(text), "tools": phone_tools()})


async def _run_turn(text: str, io: AppIO):
    _busy["n"] += 1
    try:
        await chat.handle(text, io)
    except Exception as e:
        audit("error", where="app_chat", error=repr(e))
        convo.add("assistant", f"Something broke: {e.__class__.__name__}. It's logged.", "app", "cmd")
    finally:
        _busy["n"] -= 1
        convo.publish("status", {"text": "", "source": "app"})


def register(app: web.Application, auth) -> None:
    def guarded(fn):
        async def h(request: web.Request):
            if not auth(request):
                return web.json_response({"ok": False, "error": "Signed out.", "code": "SIGNED_OUT"}, status=401)
            try:
                return await fn(request)
            except Exception as e:
                audit("error", where=f"appapi{request.path}", error=repr(e))
                return web.json_response({"ok": False, "error": f"{e.__class__.__name__}: {e}", "code": "ERROR"}, status=500)
        return h

    async def home(request):
        health, services, pc = await asyncio.gather(asyncio.to_thread(_health), _services(), _pc())
        return web.json_response({"ok": True, "health": health, "services": services, "pc": pc,
                                  "restartable": [s["unit"] for s in services if not s["minecraft"]]})

    async def restart(request):
        body = await request.json()
        unit = str(body.get("unit", ""))
        if unit not in C.WATCHED_SERVICES:
            return web.json_response({"ok": False, "error": "That service isn't on the list.", "code": "NOT_ALLOWED"}, status=400)
        if unit in MC_UNITS:
            return web.json_response({"ok": False, "error": "Restart Minecraft from the Servers tab.", "code": "USE_PANEL"}, status=400)
        msg = await tools.call("restart_service", unit=unit)
        _, state = await tools._run("systemctl", "is-active", unit)
        ok = not msg.lower().startswith(("restart failed", "not allowed", "invalid"))
        audit("app_restart", unit=unit, ok=ok)
        return web.json_response({"ok": ok, "message": msg, "state": state.splitlines()[0] if state else "unknown"},
                                 status=200 if ok else 500)

    async def wake(request):
        msg = await tools.call("wake_pc")
        ok = msg.startswith("Wake-on-LAN packet sent")
        return web.json_response({"ok": ok, "message": msg}, status=200 if ok else 500)

    async def pc_power(request):
        body = await request.json()
        action = str(body.get("action", "")).lower()
        if action not in PC_ACTIONS:
            return web.json_response({"ok": False, "error": "Unknown action.", "code": "BAD_ACTION"}, status=400)
        if action == "cancel":
            msg = await tools.call("pc_cancel_power")
        else:
            delay = max(0, min(600, int(body.get("delay", 60))))
            msg = await tools.call("pc_power", action=action, delay=delay)
        ok = "not reachable" not in msg.lower()
        return web.json_response({"ok": ok, "message": msg}, status=200 if ok else 502)

    async def devices_get(request):
        at = _devices.get("reportedAt")
        age = int(time.time() - at / 1000) if at else None
        return web.json_response({"ok": True, **_devices, "ageSec": age})

    async def devices_post(request):
        global _devices
        if not _juice_auth(request):
            return web.json_response({"ok": False, "error": "Signed out.", "code": "SIGNED_OUT"}, status=401)
        body = await request.json()
        rows = body.get("devices")
        if not isinstance(rows, list) or len(rows) > 32:
            return web.json_response({"ok": False, "error": "devices must be a list", "code": "BAD_REQUEST"}, status=400)
        keep = ("id", "name", "kind", "percent", "connected", "charging", "asleep", "reportsBattery", "lastRead", "lastActive", "status")
        clean = [{k: r.get(k) for k in keep} for r in rows if isinstance(r, dict)]
        _devices = {"devices": clean, "low": int(body.get("low") or 20), "reportedAt": int(time.time() * 1000),
                    "source": str(body.get("source") or "Juice")[:40]}
        try:
            DEVICES_FILE.parent.mkdir(exist_ok=True)
            DEVICES_FILE.write_text(json.dumps(_devices))
        except Exception as e:
            audit("error", where="devices_save", error=repr(e))
        return web.json_response({"ok": True})

    async def chat_send(request):
        body = await request.json()
        text = str(body.get("text", "")).strip()[:4000]
        if not text:
            return web.json_response({"ok": False, "error": "Empty message.", "code": "EMPTY"}, status=400)
        audit("app_in", text=text, brain=body.get("brain"))
        asyncio.create_task(_run_turn(text, AppIO(str(body.get("brain") or "auto"), bool(body.get("phoneReady")))))
        return web.json_response({"ok": True})

    async def chat_history(request):
        n = max(1, min(200, int(request.query.get("limit", "60"))))
        return web.json_response({"ok": True, "messages": convo.recent(n), "confirms": convo.open_confirms(),
                                  "busy": _busy["n"] > 0})

    async def chat_confirm(request):
        body = await request.json()
        ok = convo.answer(str(body.get("id", "")), bool(body.get("yes")))
        return web.json_response({"ok": ok, **({} if ok else {"error": "That question already closed.", "code": "GONE"})},
                                 status=200 if ok else 410)

    async def events(request):
        """Server-sent events: message, token, status, confirm, confirm_done, phone_turn."""
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache",
                                           "X-Accel-Buffering": "no"})
        await resp.prepare(request)
        q = convo.subscribe()
        try:
            await resp.write(b": hi\n\n")
            while True:
                try:
                    payload = await asyncio.wait_for(q.get(), 15)
                    await resp.write(f"data: {payload}\n\n".encode())
                except asyncio.TimeoutError:
                    await resp.write(b": ping\n\n")
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            convo.unsubscribe(q)
        return resp

    async def tool(request):
        """The phone's model calling one of Dozer's tools. Actions that need a Yes come back with
        needsConfirm; the app asks Isaac and calls again with confirmed: true."""
        body = await request.json()
        name = str(body.get("name", ""))
        args = body.get("args") if isinstance(body.get("args"), dict) else {}
        if name not in tools.REGISTRY or name not in PHONE_TOOLS:
            return web.json_response({"ok": True, "result": f"Unknown tool {name}."})
        if name in tools.CONFIRM_TOOLS and not body.get("confirmed"):
            desc = ", ".join(f"{k}={v}" for k, v in args.items())
            return web.json_response({"ok": True, "needsConfirm": True, "question": f"Dozer wants to run **{name}** ({desc}). OK?"})
        convo.publish("status", {"text": f"Running {name}…", "source": "app"})
        result = await tools.call(name, **args)
        audit("phone_tool", tool=name, confirmed=bool(body.get("confirmed")))
        return web.json_response({"ok": True, "result": result})

    async def turn(request):
        """The phone's model finished: save its answer into the shared conversation."""
        body = await request.json()
        reply = re.sub(r"<think>[\s\S]*?</think>\s*", "", str(body.get("reply", ""))).strip()[:8000]
        if not reply:
            return web.json_response({"ok": False, "error": "Empty reply.", "code": "EMPTY"}, status=400)
        convo.add("assistant", reply, "app", "phone")
        convo.publish("status", {"text": "", "source": "app"})
        return web.json_response({"ok": True})

    async def settings_get(request):
        return web.json_response({"ok": True, **settings.all()})

    async def settings_post(request):
        return web.json_response({"ok": True, **settings.update(await request.json())})

    app.router.add_post("/api/app/chat", guarded(chat_send))
    app.router.add_get("/api/app/chat", guarded(chat_history))
    app.router.add_post("/api/app/confirm", guarded(chat_confirm))
    app.router.add_get("/api/app/events", guarded(events))
    app.router.add_post("/api/app/tool", guarded(tool))
    app.router.add_post("/api/app/turn", guarded(turn))
    app.router.add_get("/api/app/settings", guarded(settings_get))
    app.router.add_post("/api/app/settings", guarded(settings_post))
    app.router.add_get("/api/app/devices", guarded(devices_get))
    app.router.add_post("/api/app/devices", devices_post)
    app.router.add_get("/api/app/home", guarded(home))
    app.router.add_post("/api/app/service/restart", guarded(restart))
    app.router.add_post("/api/app/pc/wake", guarded(wake))
    app.router.add_post("/api/app/pc/power", guarded(pc_power))
