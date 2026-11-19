"""JSON endpoints for the Command Center phone app (Home tab).

Thin wrappers around what Dozer already does (health, services, restarts, Wake-on-LAN, the gaming
PC agent), so the app and the Discord DMs share one implementation. Enabled with APP_API=1 in .env;
uses the same bearer token as the phone API (VOICE_TOKEN). Chat goes through the existing /api/text.
"""
import asyncio
import json
import time

import psutil
from aiohttp import web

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

    app.router.add_get("/api/app/devices", guarded(devices_get))
    app.router.add_post("/api/app/devices", devices_post)
    app.router.add_get("/api/app/home", guarded(home))
    app.router.add_post("/api/app/service/restart", guarded(restart))
    app.router.add_post("/api/app/pc/wake", guarded(wake))
    app.router.add_post("/api/app/pc/power", guarded(pc_power))
