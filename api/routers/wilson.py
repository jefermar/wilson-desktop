"""
api/routers/wilson.py — Interfaz web de Wilson (chat + voz + panel térmico).

  GET  /wilson               — página
  GET  /wilson/hw            — lectura de sensores (como mucho 4 s de antigüedad)
  GET  /wilson/hw/history    — serie de temperaturas para la gráfica (?minutes=30)
  POST /wilson/hw/mode       — botones rápidos: {"action": "cool" | "normal" | "silencioso" | "equilibrado" | "turbo"}

El chat usa los mismos endpoints que Cami (/chat, /voice/transcribe).
"""

import asyncio
import time
from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import FileResponse
from pydantic import BaseModel

from services import hardware
from tools import wilson

wilson_router = APIRouter(tags=["Wilson"])

_UI_PATH = Path(__file__).parent.parent.parent / "static" / "wilson" / "index.html"
_MAX_AGE_SEC = 4
_refresh_lock = asyncio.Lock()
_last_read = 0.0


@wilson_router.get("/wilson", include_in_schema=False)
async def wilson_ui():
    return FileResponse(_UI_PATH, headers={"Cache-Control": "no-cache"})


@wilson_router.get("/wilson/hw")
async def wilson_hw():
    # El monitor lee cada 30 s; la página pide cada pocos segundos, así que se
    # refresca aquí si la lectura es vieja (el lock evita lecturas en paralelo).
    global _last_read
    async with _refresh_lock:
        if not wilson.latest or time.time() - _last_read > _MAX_AGE_SEC:
            data = await hardware.snapshot_async()
            wilson.latest.clear()
            wilson.latest.update(data)
            _last_read = time.time()
    return {**wilson.latest, "admin": hardware.is_admin(), "alerts": wilson.recent_alerts(10)}


@wilson_router.get("/wilson/hw/history")
async def wilson_hw_history(minutes: int = 30):
    return {"samples": await asyncio.to_thread(wilson.history_series, min(max(minutes, 1), 24 * 60))}


@wilson_router.get("/wilson/hw/diag")
async def wilson_hw_diag():
    """Solo lectura: estado crudo de los dispositivos WMI de ASUS (para depurar el control de ventiladores)."""
    return await asyncio.to_thread(hardware.asus_diagnostics)


_battery_cache = {"t": 0.0, "data": None}
_crash_cache = {"t": 0.0, "data": None}


@wilson_router.get("/wilson/system")
async def wilson_system():
    """Datos del panel 'Sistema': audio, brillo, batería, discos, RAM, perfiles y avisos."""
    from services import diagnostics, notify, pc_control

    def collect():
        data = {}
        try:
            data["audio"] = pc_control.get_volume()
        except Exception as e:
            data["audio"] = {"success": False, "error": str(e)}
        data["brightness"] = pc_control.get_brightness()
        if time.time() - _battery_cache["t"] > 600:  # el reporte de batería tarda ~2 s
            _battery_cache.update(t=time.time(), data=pc_control.battery_health())
        data["battery_health"] = _battery_cache["data"]
        data["volumes"] = _volumes()  # sin Get-PhysicalDisk: es lento para refrescar el panel
        mem = pc_control.memory_hogs(3)
        data["ram"] = {k: mem[k] for k in ("ram_total_gb", "ram_used_pct", "ram_free_gb")}
        data["power"] = wilson.power_state()
        data["privacy"] = diagnostics.privacy_status()
        if time.time() - _crash_cache["t"] > 1800:  # leer el Visor de eventos tarda ~2 s
            _crash_cache.update(t=time.time(), data=diagnostics.crash_report(30))
        data["crashes"] = _crash_cache["data"]
        return data

    def _volumes():
        import psutil
        out = []
        for part in psutil.disk_partitions():
            try:
                u = psutil.disk_usage(part.mountpoint)
                out.append({"drive": part.mountpoint, "free_gb": round(u.free / 2**30), "used_pct": u.percent})
            except OSError:
                continue
        return out

    data = await asyncio.to_thread(collect)
    cfg = wilson.profile_config()
    data["profiles"] = {"enabled": cfg.get("enabled"), "active": wilson._active_profile,
                        "night_start": cfg.get("night_start"), "night_end": cfg.get("night_end"),
                        "manual_until": wilson.setting("manual_until")}
    data.update(wilson.battery_state())
    data["battery_trend"] = wilson.battery_trend()
    data["kb_color"] = wilson.setting("kb_color")
    data["game_mode"] = bool(wilson.setting("game_mode"))
    data["weekly"] = wilson.weekly_config()
    data["bluetooth"] = wilson._bt_cache or None
    sleep = await wilson.get_sleep_drain()
    data["sleep"] = {"avg_pct_per_hour": sleep.get("avg_pct_per_hour"), "verdict": sleep.get("verdict"),
                     "last": (sleep.get("sessions") or [None])[0]}
    bg = await wilson.get_background_activity(7)
    data["background"] = bg["detections"][:3]
    data["alerts"] = {"notify_hot": wilson.setting("notify_hot", True), "channels": notify.channels()}
    return data


class SystemAction(BaseModel):
    action: str
    value: float | bool | None = None


class KeyboardColor(BaseModel):
    color: str
    effect: str = "fijo"
    speed: str = "media"


@wilson_router.post("/wilson/keyboard-color")
async def wilson_keyboard_color(body: KeyboardColor):
    return await wilson.set_keyboard_color(body.color, body.effect, body.speed)


@wilson_router.post("/wilson/system")
async def wilson_system_action(body: SystemAction):
    a, v = body.action, body.value
    if a == "battery_limit":
        return await wilson.set_battery_limit(int(v))
    if a == "battery_trip":
        return await wilson.charge_for_trip(enabled=bool(v))
    if a == "gpu":
        return await wilson.set_gpu_mode({0: "estandar", 1: "eco", 2: "auto"}.get(int(v), "auto"))
    if a == "hz":
        return await wilson.set_refresh_rate(int(v or 0))
    if a == "cpu_watts":
        return await wilson.set_cpu_power(int(v or 0))
    if a == "game_mode":
        return await wilson.game_mode(enabled=bool(v))
    if a == "camera":
        return await wilson.privacy("camara", "si" if v else "no")
    if a == "microphone":
        return await wilson.privacy("microfono", "si" if v else "no")
    if a == "weekly":
        return await wilson.weekly_report("activar" if v else "desactivar")
    if a == "weekly_send":
        return await wilson.weekly_report("enviar")
    if a == "bluetooth":
        return await wilson.get_bluetooth_batteries()
    if a == "crash_refresh":
        _crash_cache["t"] = 0.0
        return {"success": True}
    if a == "fan_speed":
        return await wilson.set_fan_speed(int(v))
    if a == "fan_auto":
        return await wilson.reset_fan_speed()
    if a == "keyboard":
        return await wilson.set_keyboard_light(int(v))
    if a == "profiles":
        return await wilson.set_auto_profiles(enabled=bool(v))
    if a == "volume":
        return await wilson.set_volume(percent=int(v))
    if a == "mute":
        return await wilson.set_volume(mute="si" if v else "no")
    if a == "brightness":
        return await wilson.set_brightness(int(v))
    if a == "media":
        return await wilson.media_control({0: "anterior", 1: "play", 2: "siguiente"}.get(int(v), "play"))
    if a == "notify_hot":
        return await wilson.configure_alerts(bool(v))
    if a == "test_alert":
        return await wilson.test_alert()
    return {"success": False, "error": f"Acción desconocida: {a}"}


class QuickAction(BaseModel):
    action: str


@wilson_router.post("/wilson/hw/mode")
async def wilson_quick_action(body: QuickAction):
    global _last_read
    action = body.action.strip().lower()
    if action == "cool":
        result = await wilson.cool_down()
    elif action == "normal":
        result = await wilson.restore_normal()
    else:
        result = await wilson.set_fan_mode(action)
    _last_read = 0.0  # la próxima lectura muestra el cambio
    return result
