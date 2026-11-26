"""
tools/wilson.py — Herramientas de Wilson: asistente de Cami + control térmico del PC.

Reutiliza todo lo de tools/cami.py (memoria, tareas, agenda, info, abrir apps/URLs,
comandos con confirmación) y añade:
  - get_thermal_status: temperaturas, ventiladores, carga y diagnóstico.
  - get_thermal_history: resumen de las últimas horas (muestras del monitor).
  - set_fan_mode: Silencioso / Equilibrado / Turbo (WMI de ASUS, requiere admin).
  - set_cpu_limit: límite del procesador (99% = sin turbo boost → más fresco).
  - cool_down / restore_normal: combos de enfriamiento y vuelta a lo normal.
  - list_heavy_processes / close_process: cerrar procesos (con confirmación).
  - Batería (tope de carga, desgaste), luz del teclado, perfiles automáticos.
  - Control del PC: volumen, multimedia, brillo, pantalla, bloquear, suspender, apagar.
  - Salud: discos, RAM, temporales, programas de inicio, red, informe de mantenimiento.
  - Avisos: notificación de Windows + Telegram/WhatsApp (services/notify.py).

El monitor (start_monitor) guarda una muestra cada WILSON_MONITOR_SEC segundos en
data/cami.db (tabla hw_samples) y marca alertas cuando algo se calienta.
"""

import asyncio
import json
import logging
import os
import time
from datetime import timedelta

import psutil

from services import diagnostics, display, fan_control, hardware, notify, pc_control, tray
from tools import cami
from tools.cami import (  # noqa: F401  (el registry busca cada tool por nombre en este módulo)
    remember_fact, recall_facts, forget_fact, add_task, list_tasks, complete_task,
    open_app, open_url, youtube_play, run_command, get_weather, get_news,
    lookup_wikipedia, get_exchange_rates, calendar_list, calendar_create, calendar_delete,
    _db, _now, _user_id, local_now, create_pending_action, PENDING_EXECUTORS,
)

logger = logging.getLogger("lyra.tools.wilson")

MONITOR_SEC = int(os.getenv("WILSON_MONITOR_SEC", "30"))
KEEP_DAYS = 7
# Si está activo y el equipo sigue en "crítico" dos muestras seguidas, Wilson pone
# Turbo y limita el CPU por su cuenta (y lo avisa en la página).
AUTO_COOL = os.getenv("WILSON_AUTO_COOL", "false").strip().lower() in ("1", "true", "si", "yes")

# Procesos que nunca se ofrecen para cerrar
PROTECTED = {"system", "registry", "smss.exe", "csrss.exe", "wininit.exe", "winlogon.exe",
             "services.exe", "lsass.exe", "svchost.exe", "explorer.exe", "dwm.exe",
             "fontdrvhost.exe", "memcompression", "python.exe", "pythonw.exe", "uvicorn.exe"}


def _init_db() -> None:
    with _db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS hw_samples (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                level TEXT NOT NULL,
                cpu_c REAL, gpu_c REAL, cpu_load REAL, gpu_load REAL,
                cpu_fan INTEGER, gpu_fan INTEGER, mode TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_hw_ts ON hw_samples(ts);
            CREATE TABLE IF NOT EXISTS hw_daily (
                day TEXT PRIMARY KEY,
                idle_cpu_sum REAL NOT NULL DEFAULT 0,
                idle_gpu_sum REAL NOT NULL DEFAULT 0,
                idle_n INTEGER NOT NULL DEFAULT 0,
                max_cpu REAL, max_gpu REAL
            );
            CREATE TABLE IF NOT EXISTS wilson_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS hw_alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                level TEXT NOT NULL,
                message TEXT NOT NULL
            );
            """
        )


_init_db()


# ── Monitor en segundo plano ─────────────────────────────────────────────────

latest: dict = {}   # última lectura, la usa la página (/wilson/hw)


def _save_sample(d: dict) -> None:
    gpu = d.get("gpu") or {}
    with _db() as conn:
        conn.execute(
            "INSERT INTO hw_samples (ts, level, cpu_c, gpu_c, cpu_load, gpu_load, cpu_fan, gpu_fan, mode)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (_now(), d["level"], d["cpu"]["c"], gpu.get("c"), d["cpu"]["load"], gpu.get("load"),
             d["fans"]["cpu_rpm"], d["fans"]["gpu_rpm"], d["fans"]["mode"]),
        )
        cutoff = (local_now() - timedelta(days=KEEP_DAYS)).isoformat(timespec="seconds")
        conn.execute("DELETE FROM hw_samples WHERE ts < ?", (cutoff,))


def _save_daily(d: dict) -> None:
    """Agregado diario (se guarda 1 año): temperatura en reposo (carga < 20 %) para
    detectar si el equipo se calienta cada vez más (polvo, pasta térmica)."""
    cpu, gpu = d["cpu"]["c"], (d.get("gpu") or {}).get("c")
    load = d["cpu"]["load"]
    idle = load is not None and load < 20 and cpu is not None
    day = local_now().date().isoformat()
    with _db() as conn:
        conn.execute("INSERT OR IGNORE INTO hw_daily (day) VALUES (?)", (day,))
        conn.execute(
            """UPDATE hw_daily SET
                 idle_cpu_sum = idle_cpu_sum + ?, idle_gpu_sum = idle_gpu_sum + ?, idle_n = idle_n + ?,
                 max_cpu = MAX(COALESCE(max_cpu, 0), ?), max_gpu = MAX(COALESCE(max_gpu, 0), ?)
               WHERE day = ?""",
            (cpu if idle else 0, (gpu or 0) if idle else 0, 1 if idle else 0, cpu or 0, gpu or 0, day))
        conn.execute("DELETE FROM hw_daily WHERE day < ?", ((local_now() - timedelta(days=365)).date().isoformat(),))


def _alert(level: str, message: str) -> None:
    with _db() as conn:
        conn.execute("INSERT INTO hw_alerts (ts, level, message) VALUES (?, ?, ?)", (_now(), level, message))
    logger.warning(f"[wilson] Alerta térmica: {message}")


# ── Ajustes persistentes ─────────────────────────────────────────────────────

def setting(key: str, default=None):
    with _db() as conn:
        row = conn.execute("SELECT value FROM wilson_settings WHERE key = ?", (key,)).fetchone()
    return json.loads(row["value"]) if row else default


def set_setting(key: str, value) -> None:
    with _db() as conn:
        conn.execute("INSERT OR REPLACE INTO wilson_settings (key, value) VALUES (?, ?)",
                     (key, json.dumps(value, ensure_ascii=False)))


# ── Perfiles automáticos ─────────────────────────────────────────────────────
# juego → Turbo + CPU 100 % · batería → Silencioso + CPU 80 % ·
# noche (enchufado) → Silencioso · resto → Equilibrado + CPU 100 %.
# Si el usuario elige un modo a mano, los perfiles se pausan MANUAL_HOLD_MIN minutos.

MANUAL_HOLD_MIN = 30
DEFAULT_GAMES = ("valorant", "fortnite", "gta5", "gtav", "cs2", "csgo", "leagueoflegends", "league of legends",
                 "robloxplayerbeta", "eldenring", "rocketleague", "overwatch", "r5apex", "cyberpunk2077",
                 "minecraft", "dota2", "eafc", "fc24", "fc25", "fc26", "rdr2", "witcher3",
                 "genshinimpact", "zenlesszonezero", "starrail", "tslgame", "cod",
                 "marvel-win64-shipping", "deltaforce")
PROFILE_SETTINGS = {
    "juego": {"mode": "turbo", "cpu": 100},
    "bateria": {"mode": "silencioso", "cpu": 80},
    "noche": {"mode": "silencioso", "cpu": 100},
    "normal": {"mode": "equilibrado", "cpu": 100},
}
_gpu_busy_streak = 0
_active_profile = None


def profile_config() -> dict:
    return setting("auto_profiles", {"enabled": False, "night_start": 22, "night_end": 7, "games": []})


def mark_manual() -> None:
    set_setting("manual_until", (local_now() + timedelta(minutes=MANUAL_HOLD_MIN)).isoformat(timespec="seconds"))


def _running_game():
    names = DEFAULT_GAMES + tuple(g.lower().removesuffix(".exe") for g in profile_config().get("games", []))
    for p in psutil.process_iter(["name"]):
        n = (p.info["name"] or "").lower().removesuffix(".exe")
        if n and any(n == g or n.startswith(g) for g in names):
            return p.info["name"]
    return None


def _decide_profile(d: dict):
    global _gpu_busy_streak
    cfg = profile_config()
    gpu_load = (d.get("gpu") or {}).get("load") or 0
    _gpu_busy_streak = _gpu_busy_streak + 1 if gpu_load >= 70 else 0
    game = _running_game()
    if game:
        return "juego", f"detecté {game}"
    if _gpu_busy_streak >= 2:
        return "juego", f"GPU al {gpu_load:.0f}% sostenido"
    battery = d.get("battery")
    if battery and not battery["plugged"]:
        return "bateria", "funcionando con batería"
    hour = local_now().hour
    start, end = int(cfg.get("night_start", 22)), int(cfg.get("night_end", 7))
    is_night = (hour >= start or hour < end) if start > end else (start <= hour < end)
    if is_night:
        return "noche", f"horario nocturno ({start}:00 a {end}:00)"
    return "normal", "uso normal"


async def _apply_auto_profile(d: dict) -> None:
    global _active_profile
    if not profile_config().get("enabled"):
        _active_profile = None
        return
    manual_until = setting("manual_until")
    if manual_until and manual_until > _now():
        return
    profile, reason = await asyncio.to_thread(_decide_profile, d)
    if profile == _active_profile:
        return
    target = PROFILE_SETTINGS[profile]
    fan = await asyncio.to_thread(hardware.set_asus_mode, target["mode"])
    await asyncio.to_thread(hardware.set_cpu_limit, target["cpu"])
    _active_profile = profile
    msg = (f"Perfil {profile} ({reason}): "
           f"{fan['summary'] if fan.get('success') else 'ventiladores sin cambio'}, CPU {target['cpu']}%.")
    logger.info(f"[wilson] {msg}")
    with _db() as conn:
        conn.execute("INSERT INTO hw_alerts (ts, level, message) VALUES (?, ?, ?)", (_now(), "perfil", msg))


async def start_monitor(app_state=None) -> None:
    """Bucle infinito: lee sensores, guarda historial y genera alertas."""
    critical_streak = 0
    last_level = "normal"
    await asyncio.to_thread(hardware.describe_machine)  # se cachea: el primer chat no espera a PowerShell
    asyncio.create_task(fan_control.run_loop())  # curvas de ventilador en vivo (solo actúa con LibreHardwareMonitor)
    while app_state is None or getattr(app_state, "is_running", True):
        try:
            d = await hardware.snapshot_async()
            latest.clear()
            latest.update(d)
            await asyncio.to_thread(_save_sample, d)
            await asyncio.to_thread(_save_daily, d)
            tray.update(d["level"], d["cpu"]["c"], (d.get("gpu") or {}).get("c"))

            if d["level"] in ("caliente", "crítico") and d["level"] != last_level:
                msg = f"CPU {d['cpu']['c']} °C, GPU {(d.get('gpu') or {}).get('c')} °C ({d['level']})"
                _alert(d["level"], msg)
                if setting("notify_hot", True):
                    await notify.send(f"PC {d['level']}", msg + ". Abre Wilson o pulsa Enfriar en el ícono.",
                                      kind=d["level"])
            last_level = d["level"]
            await _apply_auto_profile(d)
            await _battery_upkeep(d)
            await care_upkeep(d)

            critical_streak = critical_streak + 1 if d["level"] == "crítico" else 0
            if AUTO_COOL and critical_streak == 2:
                result = await cool_down()
                _alert("crítico", f"Enfriamiento automático aplicado: {result.get('done')}")
        except Exception as e:
            logger.error(f"[wilson] Monitor: {e}", exc_info=True)
        await asyncio.sleep(MONITOR_SEC)


def history_series(minutes: int = 30, max_points: int = 120) -> list:
    """Serie de temperaturas para la gráfica de la página."""
    cutoff = (local_now() - timedelta(minutes=max(1, minutes))).isoformat(timespec="seconds")
    with _db() as conn:
        rows = conn.execute("SELECT ts, cpu_c, gpu_c, cpu_load FROM hw_samples WHERE ts >= ? ORDER BY id",
                            (cutoff,)).fetchall()
    step = max(1, len(rows) // max_points)
    return [dict(r) for r in rows[::step]]


def recent_alerts(minutes: int = 10) -> list:
    cutoff = (local_now() - timedelta(minutes=minutes)).isoformat(timespec="seconds")
    with _db() as conn:
        rows = conn.execute("SELECT ts, level, message FROM hw_alerts WHERE ts >= ? AND level IN ('tibio','caliente','crítico') ORDER BY id DESC LIMIT 5",
                            (cutoff,)).fetchall()
    return [dict(r) for r in rows]


# ── Tools ────────────────────────────────────────────────────────────────────

async def get_thermal_status(include_processes: bool = True, **kwargs):
    d = await hardware.snapshot_async(with_processes=include_processes)
    latest.clear()
    latest.update(d)
    return {"success": True, **d, "running_as_admin": hardware.is_admin()}


async def get_thermal_history(hours: float = 1, **kwargs):
    hours = max(0.1, min(float(hours or 1), 24 * KEEP_DAYS))
    cutoff = (local_now() - timedelta(hours=hours)).isoformat(timespec="seconds")
    with _db() as conn:
        agg = conn.execute(
            """SELECT COUNT(*) n, ROUND(AVG(cpu_c),1) cpu_avg, MAX(cpu_c) cpu_max,
                      ROUND(AVG(gpu_c),1) gpu_avg, MAX(gpu_c) gpu_max, ROUND(AVG(cpu_load),1) load_avg,
                      MAX(cpu_fan) cpu_fan_max
               FROM hw_samples WHERE ts >= ?""", (cutoff,)).fetchone()
        levels = conn.execute("SELECT level, COUNT(*) n FROM hw_samples WHERE ts >= ? GROUP BY level",
                              (cutoff,)).fetchall()
        peak = conn.execute("SELECT ts, cpu_c, gpu_c FROM hw_samples WHERE ts >= ? ORDER BY cpu_c DESC LIMIT 1",
                            (cutoff,)).fetchone()
        alerts = conn.execute("SELECT ts, level, message FROM hw_alerts WHERE ts >= ? ORDER BY id DESC LIMIT 10",
                              (cutoff,)).fetchall()
    if not agg["n"]:
        return {"success": False, "error": "Aún no hay historial; el monitor guarda una muestra cada "
                                           f"{MONITOR_SEC} s desde que arranca Wilson."}
    total = agg["n"]
    minutes = {r["level"]: round(r["n"] * MONITOR_SEC / 60) for r in levels}
    return {
        "success": True, "hours": hours, "samples": total, **dict(agg),
        "minutes_by_level": minutes,
        "peak": dict(peak) if peak else None,
        "alerts": [dict(a) for a in alerts],
    }


async def set_fan_mode(mode: str = "", **kwargs):
    mark_manual()
    return await asyncio.to_thread(hardware.set_asus_mode, mode)


async def set_cpu_limit(percent: int = 100, **kwargs):
    return await asyncio.to_thread(hardware.set_cpu_limit, percent)


async def set_fan_speed(percent: int = 70, **kwargs):
    mark_manual()
    return await asyncio.to_thread(hardware.set_fan_speed, percent)


async def reset_fan_speed(**kwargs):
    return await asyncio.to_thread(hardware.reset_fan_curve)


async def get_fan_curves(**kwargs):
    return await asyncio.to_thread(hardware.fan_curves)


async def cool_down(**kwargs):
    """Modo Turbo (ventiladores, o modo de energía de Windows si no se pueden mover) + CPU al 99% (sin turbo boost)."""
    mark_manual()
    done, notes = [], []
    fan = await asyncio.to_thread(hardware.set_asus_mode, "turbo")
    if fan.get("success"):
        done.append(fan["summary"])
        if not fan.get("fans"):
            notes.append(fan.get("note"))
    else:
        notes.append(fan.get("note") or fan.get("error"))
    cpu = await asyncio.to_thread(hardware.set_cpu_limit, 99)
    if cpu.get("success"):
        done.append("CPU al 99% (turbo boost apagado)")
    else:
        notes.append(cpu.get("error"))
    return {"success": bool(done), "done": done, "notes": [n for n in notes if n],
            "tip": "Revisa en 1-2 minutos con get_thermal_status; para volver a lo normal usa restore_normal."}


async def restore_normal(**kwargs):
    mark_manual()
    done, notes = [], []
    fan = await asyncio.to_thread(hardware.set_asus_mode, "equilibrado")
    (done.append(fan["summary"]) if fan.get("success")
     else notes.append(fan.get("note") or fan.get("error")))
    cpu = await asyncio.to_thread(hardware.set_cpu_limit, 100)
    (done.append("CPU al 100% (turbo boost activo)") if cpu.get("success") else notes.append(cpu.get("error")))
    return {"success": bool(done), "done": done, "notes": [n for n in notes if n]}


async def list_heavy_processes(limit: int = 6, **kwargs):
    procs = await asyncio.to_thread(hardware.top_processes, int(limit or 6))
    return {"success": True, "processes": procs,
            "note": "cpu_pct es % del CPU total. Para cerrar uno usa close_process (pide confirmación)."}


async def close_process(pid: int = 0, name: str = "", **kwargs):
    """No cierra: registra la acción y espera confirmación explícita del usuario."""
    targets = []
    for p in psutil.process_iter(["pid", "name"]):
        pname = (p.info["name"] or "").lower()
        if (pid and p.pid == int(pid)) or (name and pname in (name.lower(), name.lower() + ".exe")):
            targets.append(p.info)
    if not targets:
        return {"success": False, "error": f"No encontré el proceso {pid or name}."}
    if any((t["name"] or "").lower() in PROTECTED for t in targets):
        return {"success": False, "error": f"{targets[0]['name']} es un proceso del sistema o de Wilson; no lo cierro."}
    label = targets[0]["name"] + (f" ({len(targets)} procesos)" if len(targets) > 1 else f" (PID {targets[0]['pid']})")
    summary = f"Cerrar {label}"
    action_id = create_pending_action(_user_id(kwargs), "close_process",
                                      {"pids": [t["pid"] for t in targets]}, summary)
    return {"success": True, "status": "awaiting_confirmation", "action_id": action_id, "summary": summary,
            "note": "NO se ha cerrado. Avisa que se perderá lo no guardado y pide confirmar con 'sí' o 'cancela'."}


async def _exec_close_process(payload: dict) -> str:
    closed = 0
    for pid in payload["pids"]:
        try:
            p = psutil.Process(pid)
            if (p.name() or "").lower() in PROTECTED:
                continue
            p.terminate()
            closed += 1
        except psutil.Error:
            continue
    return f"✅ Cerré {closed} proceso(s)." if closed else "No pude cerrar el proceso (ya no existe o falta permiso)."


PENDING_EXECUTORS["close_process"] = _exec_close_process


# ── Batería, teclado y perfiles ──────────────────────────────────────────────

# El firmware no deja leer el tope actual (DSTS 0x120057 no lo devuelve) y puede
# olvidarlo al reiniciar o suspender, así que se guarda en wilson_settings y el
# monitor lo vuelve a aplicar cada BATTERY_REAPPLY_SEC.
# Modo viaje: tope en 100 % hasta que el PC se desenchufa y se vuelve a enchufar
# (o pasan TRIP_MAX_HOURS); entonces vuelve solo al tope guardado.
BATTERY_REAPPLY_SEC = 600
TRIP_MAX_HOURS = 24
DEFAULT_BATTERY_LIMIT = 80
_battery_applied_at = 0.0


def battery_state() -> dict:
    trip = setting("battery_trip")
    return {"battery_limit": setting("battery_limit"), "trip": bool(trip),
            "trip_since": trip and trip.get("since")}


async def set_battery_limit(percent: int = 80, **kwargs):
    global _battery_applied_at
    res = await asyncio.to_thread(hardware.set_battery_limit, percent)
    if res.get("success"):
        set_setting("battery_limit", res["battery_limit"])
        set_setting("battery_trip", None)
        _battery_applied_at = time.time()
    return res


async def charge_for_trip(enabled: bool = True, **kwargs):
    """Carga completa para viajar; vuelve sola al tope de siempre después."""
    global _battery_applied_at
    restore = setting("battery_limit") or DEFAULT_BATTERY_LIMIT
    if not enabled:
        set_setting("battery_trip", None)
        res = await asyncio.to_thread(hardware.set_battery_limit, restore)
        res["note"] = f"Modo viaje cancelado: tope de carga de nuevo en {restore}%."
    else:
        res = await asyncio.to_thread(hardware.set_battery_limit, 100)
        if res.get("success"):
            if not setting("battery_limit"):
                set_setting("battery_limit", restore)
            set_setting("battery_trip", {"since": _now(), "unplugged": False})
            res["note"] = (f"Cargando al 100%. Cuando lo desenchufes y lo vuelvas a enchufar "
                           f"(o en {TRIP_MAX_HOURS} h) vuelvo el tope a {restore}%.")
    _battery_applied_at = time.time()
    res.update(battery_state())
    return res


async def _battery_upkeep(d: dict) -> None:
    global _battery_applied_at
    trip = setting("battery_trip")
    if trip:
        bat = d.get("battery")
        if bat and not bat["plugged"] and not trip.get("unplugged"):
            trip["unplugged"] = True
            set_setting("battery_trip", trip)
        expired = trip["since"] < (local_now() - timedelta(hours=TRIP_MAX_HOURS)).isoformat(timespec="seconds")
        back_home = trip.get("unplugged") and bat and bat["plugged"]
        if expired or back_home:
            set_setting("battery_trip", None)
            _battery_applied_at = 0.0
            restore = setting("battery_limit") or DEFAULT_BATTERY_LIMIT
            msg = f"Modo viaje terminado: tope de carga de nuevo en {restore}%."
            logger.info(f"[wilson] {msg}")
            with _db() as conn:
                conn.execute("INSERT INTO hw_alerts (ts, level, message) VALUES (?, ?, ?)", (_now(), "perfil", msg))
    target = 100 if setting("battery_trip") else setting("battery_limit")
    if target and time.time() - _battery_applied_at >= BATTERY_REAPPLY_SEC:
        _battery_applied_at = time.time()
        res = await asyncio.to_thread(hardware.set_battery_limit, target)
        if not res.get("success"):
            logger.warning(f"[wilson] No pude reaplicar el tope de carga {target}%: {res}")


async def set_keyboard_light(level: int = 2, **kwargs):
    return await asyncio.to_thread(hardware.set_keyboard_light, level)


async def get_battery_health(**kwargs):
    return await asyncio.to_thread(pc_control.battery_health)


async def set_auto_profiles(enabled: bool = True, night_start: int = -1, night_end: int = -1,
                            add_game: str = "", **kwargs):
    cfg = profile_config()
    cfg["enabled"] = bool(enabled)
    if 0 <= int(night_start) <= 23:
        cfg["night_start"] = int(night_start)
    if 0 <= int(night_end) <= 23:
        cfg["night_end"] = int(night_end)
    if add_game.strip():
        cfg.setdefault("games", [])
        cfg["games"] = sorted(set(cfg["games"] + [add_game.strip().lower()]))
    set_setting("auto_profiles", cfg)
    set_setting("manual_until", None)
    return {"success": True, **cfg, "profiles": PROFILE_SETTINGS}


async def get_auto_profiles(**kwargs):
    cfg = profile_config()
    profile, reason = await asyncio.to_thread(_decide_profile, latest or {"cpu": {}, "battery": None})
    return {"success": True, **cfg, "active": _active_profile, "would_apply_now": profile, "reason": reason,
            "manual_until": setting("manual_until"), "profiles": PROFILE_SETTINGS}


# ── Salud del PC ─────────────────────────────────────────────────────────────

async def get_disk_health(**kwargs):
    return await asyncio.to_thread(pc_control.disk_health)


async def list_memory_hogs(**kwargs):
    return await asyncio.to_thread(pc_control.memory_hogs)


async def clean_temp_files(**kwargs):
    """No borra: mide y espera confirmación."""
    scan = await asyncio.to_thread(pc_control.scan_temp_files)
    if not scan["files"]:
        return {"success": True, "note": "No hay temporales viejos que borrar."}
    summary = f"Borrar {scan['files']} archivos temporales (~{scan['size_mb']} MB) de más de 24 h"
    action_id = create_pending_action(_user_id(kwargs), "clean_temp", {}, summary)
    return {"success": True, "status": "awaiting_confirmation", "action_id": action_id, **scan,
            "note": "NO se ha borrado. Pide confirmar con 'sí' o 'cancela'."}


async def list_startup_apps(**kwargs):
    return await asyncio.to_thread(pc_control.list_startup_apps)


async def set_startup_app(name: str = "", enabled: bool = False, **kwargs):
    """No cambia: busca el programa y espera confirmación."""
    app = await asyncio.to_thread(pc_control.find_startup_app, name)
    if not app:
        return {"success": False, "error": f"No encontré '{name}' entre los programas de inicio."}
    summary = f"{'Activar' if enabled else 'Desactivar'} «{app['name']}» al iniciar Windows"
    action_id = create_pending_action(_user_id(kwargs), "startup_app",
                                      {"name": app["name"], "scope": app["scope"], "enabled": bool(enabled)}, summary)
    return {"success": True, "status": "awaiting_confirmation", "action_id": action_id, "summary": summary,
            "note": "NO se ha cambiado. Pide confirmar con 'sí' o 'cancela'."}


async def get_maintenance_report(**kwargs):
    """Tendencia de la temperatura en reposo: si sube semana a semana, toca limpiar."""
    with _db() as conn:
        rows = conn.execute(
            "SELECT day, idle_cpu_sum / idle_n AS cpu, idle_gpu_sum / idle_n AS gpu, idle_n, max_cpu "
            "FROM hw_daily WHERE idle_n >= 10 ORDER BY day").fetchall()
    days = [dict(r) for r in rows]
    battery = await asyncio.to_thread(pc_control.battery_health)
    disks = await asyncio.to_thread(pc_control.disk_health)
    result = {"success": True, "days_with_data": len(days), "battery": battery,
              "low_space": [v for v in disks["volumes"] if v["used_pct"] >= 90]}
    if len(days) < 6:
        result["trend"] = "Aún faltan datos: necesito al menos 6 días con lecturas en reposo para ver la tendencia."
        if days:
            result["idle_cpu_avg"] = round(sum(d["cpu"] for d in days) / len(days), 1)
        return result
    first = sum(d["cpu"] for d in days[:3]) / 3
    last = sum(d["cpu"] for d in days[-3:]) / 3
    delta = round(last - first, 1)
    result.update({"idle_cpu_first": round(first, 1), "idle_cpu_last": round(last, 1), "delta_c": delta,
                   "from": days[0]["day"], "to": days[-1]["day"]})
    if delta >= 5:
        result["trend"] = "Sube: el equipo se calienta más en reposo que antes. Toca limpiar ventiladores y revisar pasta térmica."
    elif last >= 75:
        result["trend"] = "Estable pero alta en reposo; conviene una limpieza."
    else:
        result["trend"] = "Estable y sana."
    return result


# ── Control del PC ───────────────────────────────────────────────────────────

async def set_volume(percent: int = -1, change: int = 0, mute: str = "", **kwargs):
    mute_v = {"si": True, "true": True, "1": True, "no": False, "false": False, "0": False}.get(str(mute).lower())
    return await asyncio.to_thread(pc_control.set_volume, None if int(percent) < 0 else int(percent),
                                   mute_v, int(change or 0))


async def media_control(action: str = "", **kwargs):
    return await asyncio.to_thread(pc_control.media_key, action)


async def set_brightness(percent: int = 50, **kwargs):
    return await asyncio.to_thread(pc_control.set_brightness, percent)


async def lock_pc(**kwargs):
    return await asyncio.to_thread(pc_control.lock_pc)


async def screen_off(**kwargs):
    return await asyncio.to_thread(pc_control.screen_off)


async def sleep_pc(**kwargs):
    action_id = create_pending_action(_user_id(kwargs), "sleep_pc", {}, "Suspender el equipo")
    return {"success": True, "status": "awaiting_confirmation", "action_id": action_id,
            "note": "NO se ha suspendido. Pide confirmar con 'sí' o 'cancela'."}


async def schedule_shutdown(minutes: float = 0, restart: bool = False, **kwargs):
    minutes = max(0.0, float(minutes or 0))
    verb = "Reiniciar" if restart else "Apagar"
    summary = f"{verb} el equipo en {minutes:g} min"
    action_id = create_pending_action(_user_id(kwargs), "shutdown",
                                      {"minutes": minutes, "restart": bool(restart)}, summary)
    return {"success": True, "status": "awaiting_confirmation", "action_id": action_id, "summary": summary,
            "note": "NO se ha programado. Avisa que se cierra todo lo no guardado y pide confirmar."}


async def cancel_shutdown(**kwargs):
    return await asyncio.to_thread(pc_control.cancel_shutdown)


async def network_status(speed_test: bool = True, **kwargs):
    return await asyncio.to_thread(pc_control.network_status, bool(speed_test))


async def configure_alerts(notify_hot: bool = True, **kwargs):
    set_setting("notify_hot", bool(notify_hot))
    return {"success": True, "notify_hot": bool(notify_hot), "channels": notify.channels()}


async def test_alert(**kwargs):
    sent = await notify.send("Prueba", "Si ves esto, los avisos de Wilson funcionan.", kind="test", force=True)
    return {"success": any(sent.values()), "sent": sent, "channels": notify.channels(),
            "note": "Para avisos al celular configura WILSON_TELEGRAM_TOKEN y WILSON_TELEGRAM_CHAT_ID en .env."}


async def _exec_clean_temp(payload: dict) -> str:
    return await asyncio.to_thread(pc_control.clean_temp_files)


async def _exec_startup(payload: dict) -> str:
    return await asyncio.to_thread(pc_control.set_startup_app, payload["name"], payload["scope"], payload["enabled"])


async def _exec_sleep(payload: dict) -> str:
    asyncio.get_running_loop().call_later(2, pc_control.sleep_pc)  # deja responder antes de dormir
    return "💤 Suspendiendo el equipo en 2 segundos…"


async def _exec_shutdown(payload: dict) -> str:
    return await asyncio.to_thread(pc_control.schedule_shutdown, payload["minutes"], payload["restart"])


PENDING_EXECUTORS.update({
    "clean_temp": _exec_clean_temp,
    "startup_app": _exec_startup,
    "sleep_pc": _exec_sleep,
    "shutdown": _exec_shutdown,
})



# ── Energía: GPU Eco, frecuencia de pantalla y potencia del CPU ──────────────
# Modo automático (por defecto activo): con batería → RTX apagada (Eco) + 60 Hz;
# enchufado o jugando → RTX encendida + 144 Hz. Si alguien usa la RTX, no la apaga.
# Elegir a mano un modo de GPU o de pantalla apaga su automático.

_power_applied = {"gpu": None, "hz": None}
_eco_blocked_logged = False


def power_auto() -> dict:
    return setting("power_auto", {"gpu": True, "hz": True})


def power_state() -> dict:
    gpu = hardware.gpu_state()
    disp = display.status()
    return {"gpu_eco": gpu.get("eco"), "hz": disp.get("hz"), "hz_options": disp.get("available"),
            "cpu_watts": hardware._cpu_watts, "auto": power_auto()}


async def _power_upkeep(d: dict, game: str | None) -> None:
    global _eco_blocked_logged
    auto = power_auto()
    if not (auto.get("gpu") or auto.get("hz")):
        return
    bat = d.get("battery")
    on_battery = bool(bat and not bat["plugged"]) and not game
    if auto.get("gpu"):
        want_eco = on_battery
        if _power_applied["gpu"] != want_eco:
            res = await asyncio.to_thread(hardware.set_gpu_eco, want_eco)
            if res.get("success"):
                _power_applied["gpu"] = want_eco
                _eco_blocked_logged = False
                if not res.get("note"):
                    _log_event("energia", "RTX apagada (Eco): funcionando con batería." if want_eco
                               else f"RTX encendida{' para ' + game if game else ''}.")
            elif res.get("error") == "gpu_ocupada" and not _eco_blocked_logged:
                _eco_blocked_logged = True
                names = ", ".join(a["name"] for a in res["apps"])
                _log_event("energia", f"No apagué la RTX porque la usa: {names}.")
    if auto.get("hz"):
        options = display.status().get("available") or []
        if options:
            want_hz = min(options) if on_battery else max(options)
            if _power_applied["hz"] != want_hz:
                res = await asyncio.to_thread(display.set_hz, want_hz)
                if res.get("success"):
                    _power_applied["hz"] = want_hz


async def set_gpu_mode(mode: str = "auto", **kwargs):
    mode = (mode or "auto").strip().lower()
    auto = power_auto()
    if mode in ("auto", "automatico", "automático"):
        auto["gpu"] = True
        set_setting("power_auto", auto)
        _power_applied["gpu"] = None   # el monitor decide en su próxima vuelta
        return {"success": True, "mode": "auto",
                "note": "Con batería apago la RTX; enchufado o jugando, la enciendo."}
    if mode not in ("eco", "estandar", "estándar", "normal", "encendida", "apagada"):
        return {"success": False, "error": "Modo no válido: eco, estandar o auto."}
    eco = mode in ("eco", "apagada")
    res = await asyncio.to_thread(hardware.set_gpu_eco, eco, bool(kwargs.get("force")))
    if res.get("success"):
        auto["gpu"] = False
        set_setting("power_auto", auto)
    return res


async def set_refresh_rate(hz: int = 0, **kwargs):
    auto = power_auto()
    if not int(hz or 0):
        auto["hz"] = True
        set_setting("power_auto", auto)
        _power_applied["hz"] = None
        return {"success": True, "mode": "auto", "note": "Con batería pongo 60 Hz; enchufado, 144 Hz."}
    res = await asyncio.to_thread(display.set_hz, int(hz))
    if res.get("success"):
        auto["hz"] = False
        set_setting("power_auto", auto)
    return res


async def set_cpu_power(watts: int = 0, **kwargs):
    return await asyncio.to_thread(hardware.set_cpu_watts, int(watts or 0))


# ── Modo juego ───────────────────────────────────────────────────────────────

# Programas que suelen quedarse abiertos de fondo y que vale la pena cerrar para jugar
BACKGROUND_HEAVY = ("chrome.exe", "msedge.exe", "firefox.exe", "opera.exe", "brave.exe", "teams.exe",
                    "ms-teams.exe", "onedrive.exe", "dropbox.exe", "spotify.exe", "slack.exe",
                    "code.exe", "cursor.exe", "photoshop.exe", "epicgameslauncher.exe", "steamwebhelper.exe",
                    "whatsapp.exe", "telegram.exe", "zoom.exe", "adobe desktop service.exe", "creative cloud.exe")


async def game_mode(enabled: bool = True, **kwargs):
    if not enabled:
        set_setting("game_mode", False)
        res = await restore_normal()
        _power_applied.update(gpu=None, hz=None)
        res["note"] = "Modo juego desactivado: vuelvo a Equilibrado y a la energía automática."
        return res
    mark_manual()
    set_setting("game_mode", True)
    done = []
    if (await asyncio.to_thread(hardware.set_asus_mode, "turbo")).get("success"):
        done.append("ventiladores en Turbo")
    if (await asyncio.to_thread(hardware.set_cpu_limit, 100)).get("success"):
        done.append("CPU al 100 %")
    if (await asyncio.to_thread(hardware.set_gpu_eco, False)).get("success"):
        done.append("RTX encendida")
    options = display.status().get("available") or []
    if options and (await asyncio.to_thread(display.set_hz, max(options))).get("success"):
        done.append(f"pantalla a {max(options)} Hz")

    def heavy():
        groups: dict = {}
        for p in psutil.process_iter(["pid", "name", "memory_info"]):
            n = (p.info["name"] or "").lower()
            if n in BACKGROUND_HEAVY and p.info["memory_info"]:
                g = groups.setdefault(n, {"name": p.info["name"], "pids": [], "ram_mb": 0})
                g["pids"].append(p.pid)
                g["ram_mb"] += p.info["memory_info"].rss // 2**20
        return sorted((g for g in groups.values() if g["ram_mb"] >= 150), key=lambda g: -g["ram_mb"])
    apps = await asyncio.to_thread(heavy)
    result = {"success": bool(done), "done": done,
              "note": "Windows 11 activa 'No molestar' solo al jugar en pantalla completa "
                      "(Configuración → Sistema → Notificaciones → Activar automáticamente)."}
    if apps:
        summary = "Cerrar para jugar: " + ", ".join(f"{a['name']} ({a['ram_mb']} MB)" for a in apps[:6])
        action_id = create_pending_action(_user_id(kwargs), "close_process",
                                          {"pids": [pid for a in apps[:6] for pid in a["pids"]]}, summary)
        result.update(status="awaiting_confirmation", action_id=action_id, background_apps=apps[:6],
                      summary=summary,
                      ask="Pregunta si cierro esos programas (se pierde lo no guardado). NO se han cerrado.")
    return result


# ── Registro de eventos de Wilson ────────────────────────────────────────────

def _log_event(level: str, message: str) -> None:
    logger.info(f"[wilson] {level}: {message}")
    with _db() as conn:
        conn.execute("INSERT INTO hw_alerts (ts, level, message) VALUES (?, ?, ?)", (_now(), level, message))


def _init_care_db() -> None:
    with _db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS battery_history (
                day TEXT PRIMARY KEY,
                health_pct REAL, full_mwh INTEGER, design_mwh INTEGER, cycles INTEGER
            );
            CREATE TABLE IF NOT EXISTS sleep_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                start TEXT NOT NULL, end TEXT NOT NULL, hours REAL NOT NULL,
                pct_start REAL, pct_end REAL, pct_per_hour REAL, wake_reason TEXT
            );
            """
        )


_init_care_db()


# ── Consumo con la tapa cerrada (suspensión) ─────────────────────────────────
# Mientras el PC duerme Wilson también se congela; al despertar ve un salto en el
# tiempo entre lecturas y compara la batería de antes y después.

SLEEP_GAP_SEC = max(240, MONITOR_SEC * 6)
SLEEP_DRAIN_ALERT = 3.0   # %/h; el modo de espera moderno sano gasta ~1 %/h
_last_tick: dict = {}


async def _sleep_watch(d: dict) -> None:
    global _last_tick
    now, bat = time.time(), d.get("battery")
    prev, _last_tick = _last_tick, {"t": now, "ts": _now(), "bat": bat}
    if not prev or now - prev["t"] < SLEEP_GAP_SEC:
        return
    hours = (now - prev["t"]) / 3600
    before = prev.get("bat")
    if not (before and bat) or before["plugged"] or bat["plugged"]:
        return   # enchufado en algún momento: el consumo no se puede medir
    drop = max(0.0, before["pct"] - bat["pct"])
    rate = round(drop / hours, 2) if hours > 0 else 0.0
    reason = await asyncio.to_thread(diagnostics.last_wake_reason)
    with _db() as conn:
        conn.execute("INSERT INTO sleep_log (start, end, hours, pct_start, pct_end, pct_per_hour, wake_reason)"
                     " VALUES (?, ?, ?, ?, ?, ?, ?)",
                     (prev["ts"], _last_tick["ts"], round(hours, 2), before["pct"], bat["pct"], rate, reason))
        conn.execute("DELETE FROM sleep_log WHERE id NOT IN (SELECT id FROM sleep_log ORDER BY id DESC LIMIT 200)")
    if hours >= 1 and rate >= SLEEP_DRAIN_ALERT:
        msg = (f"Suspendido {hours:.1f} h gastó {drop:.0f}% de batería ({rate}%/h). "
               "Lo normal es ~1%/h: algo lo mantiene despierto.")
        _log_event("energia", msg)
        await notify.send("Batería suspendido", msg, kind="sleep_drain")


async def get_sleep_drain(**kwargs):
    with _db() as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM sleep_log ORDER BY id DESC LIMIT 10").fetchall()]
    if not rows:
        return {"success": True, "sessions": [],
                "note": "Aún no he medido ninguna suspensión con batería. Se registra cuando el PC duerme "
                        "desenchufado con Wilson abierto."}
    long_rows = [r for r in rows if r["hours"] >= 1]
    avg = round(sum(r["pct_per_hour"] for r in long_rows) / len(long_rows), 2) if long_rows else None
    verdict = ("sin datos suficientes" if avg is None else "normal" if avg < 1.5
               else "algo alto" if avg < SLEEP_DRAIN_ALERT else "alto: algo no deja dormir al PC")
    return {"success": True, "sessions": rows, "avg_pct_per_hour": avg, "verdict": verdict,
            "tip": "Si es alto: desactiva 'Permitir que este dispositivo reactive el equipo' en el mouse/red, "
                   "o usa hibernar en vez de suspender."}


# ── Historial de salud de la batería ─────────────────────────────────────────

async def _battery_history_upkeep() -> None:
    today = local_now().date().isoformat()
    if setting("battery_hist_day") == today:
        return
    set_setting("battery_hist_day", today)
    h = await asyncio.to_thread(pc_control.battery_health)
    if h.get("success"):
        with _db() as conn:
            conn.execute("INSERT OR REPLACE INTO battery_history (day, health_pct, full_mwh, design_mwh, cycles)"
                         " VALUES (?, ?, ?, ?, ?)",
                         (today, h["health_pct"], h["full_charge_mwh"], h["design_mwh"], h.get("cycles")))


def battery_trend() -> dict:
    with _db() as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM battery_history ORDER BY day").fetchall()]
    out = {"points": [{"day": r["day"], "health_pct": r["health_pct"]} for r in rows[-120:]]}
    if len(rows) >= 2:
        first, last = rows[0], rows[-1]
        days = (local_now().date().fromisoformat(last["day"]) - local_now().date().fromisoformat(first["day"])).days
        if days >= 7:
            per_month = round((first["health_pct"] - last["health_pct"]) / days * 30, 2)
            out.update(days=days, loss_per_month=per_month,
                       verdict=("estable" if per_month < 0.5 else "desgaste normal" if per_month < 1.5
                                else "se desgasta rápido: usa el tope de carga y evita el calor"))
    return out


async def get_battery_history(**kwargs):
    trend = battery_trend()
    if not trend["points"]:
        await _battery_history_upkeep()
        trend = battery_trend()
    if "loss_per_month" not in trend:
        trend["note"] = "Guardo la salud una vez al día; en una semana podré decir qué tan rápido se desgasta."
    return {"success": True, **trend}


# ── Procesos sospechosos con el PC sin usar ──────────────────────────────────
# Si nadie toca el PC hace IDLE_SEC y un programa usa mucho CPU (o la GPU trabaja
# sin juego), se avisa una vez cada 6 h por programa. Lo de Windows se ignora.

IDLE_SEC = 300
BG_CPU_PCT = 25
BG_STREAK = 3
WINDOWS_MAINTENANCE = {"msmpeng.exe", "tiworker.exe", "trustedinstaller.exe", "searchindexer.exe",
                       "mousocoreworker.exe", "compattelrunner.exe", "wuauclt.exe", "svchost.exe",
                       "msiexec.exe", "defrag.exe", "musnotification.exe", "wsappx", "sihclient.exe",
                       "system", "registry", "memcompression", "python.exe", "pythonw.exe"}
_bg_streak: dict = {}
_bg_notified: dict = {}


async def _background_watch(d: dict, game: str | None) -> None:
    idle = diagnostics.idle_seconds()
    if idle < IDLE_SEC or game:
        _bg_streak.clear()
        return
    hot = {}
    if (d["cpu"].get("load") or 0) >= BG_CPU_PCT:
        for p in await asyncio.to_thread(hardware.top_processes, 3):
            if p["cpu_pct"] >= BG_CPU_PCT and p["name"].lower() not in WINDOWS_MAINTENANCE:
                hot[p["name"]] = f"{p['name']} usa {p['cpu_pct']:.0f}% del CPU"
    gpu_load = (d.get("gpu") or {}).get("load") or 0
    if gpu_load >= 40:
        apps = await asyncio.to_thread(hardware.gpu_apps)
        who = ", ".join(a["name"] for a in apps) or "un programa desconocido"
        hot["__gpu__"] = f"la RTX trabaja al {gpu_load:.0f}% ({who})"
    for name in list(_bg_streak):
        if name not in hot:
            del _bg_streak[name]
    for name, desc in hot.items():
        _bg_streak[name] = _bg_streak.get(name, 0) + 1
        if _bg_streak[name] == BG_STREAK and time.time() - _bg_notified.get(name, 0) > 6 * 3600:
            _bg_notified[name] = time.time()
            msg = f"Con el PC sin usar ({idle / 60:.0f} min), {desc}. Si no lo reconoces, revísalo."
            _log_event("proceso", msg)
            await notify.send("Actividad en segundo plano", msg, kind="background")


async def get_background_activity(days: int = 7, **kwargs):
    cutoff = (local_now() - timedelta(days=max(1, int(days or 7)))).isoformat(timespec="seconds")
    with _db() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT ts, message FROM hw_alerts WHERE level = 'proceso' AND ts >= ? ORDER BY id DESC LIMIT 20",
            (cutoff,)).fetchall()]
    return {"success": True, "detections": rows, "idle_min": round(diagnostics.idle_seconds() / 60, 1),
            "how": f"Vigilo cuando no tocas el PC por {IDLE_SEC // 60} min: programas con más de {BG_CPU_PCT}% "
                   "de CPU o la RTX trabajando sin juego. Ignoro el mantenimiento de Windows.",
            "note": None if rows else "Nada sospechoso en ese periodo."}


async def get_crash_report(days: int = 30, **kwargs):
    return await asyncio.to_thread(diagnostics.crash_report, int(days or 30))


# ── Informe semanal ──────────────────────────────────────────────────────────

def weekly_config() -> dict:
    return setting("weekly_report", {"enabled": True, "weekday": 6, "hour": 20})


async def build_weekly_report() -> dict:
    since = (local_now() - timedelta(days=7))
    since_s = since.isoformat(timespec="seconds")
    with _db() as conn:
        temps = conn.execute(
            "SELECT ROUND(AVG(cpu_c),1) cpu_avg, MAX(cpu_c) cpu_max, MAX(gpu_c) gpu_max, COUNT(*) n "
            "FROM hw_samples WHERE ts >= ?", (since_s,)).fetchone()
        hot = conn.execute("SELECT COUNT(*) FROM hw_alerts WHERE ts >= ? AND level IN ('caliente','crítico')",
                           (since_s,)).fetchone()[0]
        procs = conn.execute("SELECT COUNT(*) FROM hw_alerts WHERE ts >= ? AND level = 'proceso'",
                             (since_s,)).fetchone()[0]
        sleeps = conn.execute("SELECT AVG(pct_per_hour) FROM sleep_log WHERE start >= ? AND hours >= 1",
                              (since_s,)).fetchone()[0]
    crashes = await asyncio.to_thread(diagnostics.crash_report, 7)
    battery = await asyncio.to_thread(pc_control.battery_health)
    trend = battery_trend()
    disks = await asyncio.to_thread(pc_control.disk_health)
    lines = []
    if temps["n"]:
        lines.append(f"🌡️ CPU promedio {temps['cpu_avg']} °C, máx {temps['cpu_max']} °C; GPU máx {temps['gpu_max']} °C."
                     + (f" {hot} aviso(s) de calor." if hot else " Sin avisos de calor."))
    if battery.get("success"):
        b = f"🔋 Batería al {battery['health_pct']}% de salud"
        if trend.get("loss_per_month") is not None:
            b += f" (pierde {trend['loss_per_month']}%/mes, {trend['verdict']})"
        lines.append(b + f". Tope de carga: {setting('battery_limit') or 'sin tope'}%.")
    if sleeps is not None:
        lines.append(f"💤 Suspendido gastó {sleeps:.1f}%/h en promedio.")
    if crashes.get("success"):
        lines.append(("✅ " if not crashes["incidents"] else "⚠️ ") + crashes["verdict"])
    if procs:
        lines.append(f"🕵️ {procs} actividad(es) sospechosa(s) con el PC sin usar.")
    low = [v for v in disks.get("volumes", []) if v["used_pct"] >= 90]
    if low:
        lines.append("💾 Poco espacio en " + ", ".join(v["drive"] for v in low) + ".")
    text = "\n".join(lines) or "Sin datos de esta semana."
    return {"success": True, "since": since.date().isoformat(), "text": text}


async def _weekly_upkeep() -> None:
    cfg = weekly_config()
    now = local_now()
    week = f"{now.isocalendar().year}-W{now.isocalendar().week}"
    if not cfg.get("enabled") or now.weekday() != int(cfg["weekday"]) or now.hour < int(cfg["hour"]):
        return
    if setting("weekly_sent") == week:
        return
    set_setting("weekly_sent", week)
    report = await build_weekly_report()
    await notify.send("Informe semanal", report["text"], kind="weekly", force=True)
    _log_event("perfil", "Informe semanal enviado.")


_WEEKDAYS = ["lunes", "martes", "miercoles", "jueves", "viernes", "sabado", "domingo"]


async def weekly_report(action: str = "ver", weekday: str = "", hour: int = -1, **kwargs):
    action = (action or "ver").lower()
    cfg = weekly_config()
    if action in ("activar", "desactivar", "configurar"):
        if action != "configurar":
            cfg["enabled"] = action == "activar"
        wd = (weekday or "").lower().replace("é", "e").replace("á", "a")
        if wd in _WEEKDAYS:
            cfg["weekday"] = _WEEKDAYS.index(wd)
        if 0 <= int(hour) <= 23:
            cfg["hour"] = int(hour)
        set_setting("weekly_report", cfg)
        return {"success": True, **cfg, "day_name": _WEEKDAYS[cfg["weekday"]], "channels": notify.channels()}
    report = await build_weekly_report()
    if action == "enviar":
        report["sent"] = await notify.send("Informe semanal", report["text"], kind="weekly", force=True)
    report["config"] = {**cfg, "day_name": _WEEKDAYS[cfg["weekday"]]}
    return report


# ── Teclado RGB, Bluetooth y privacidad ──────────────────────────────────────

async def set_keyboard_color(color: str = "", effect: str = "fijo", speed: str = "media", **kwargs):
    res = await asyncio.to_thread(hardware.set_keyboard_color, color, (effect or "fijo").lower(),
                                  (speed or "media").lower().replace("á", "a"))
    if res.get("success"):
        set_setting("kb_color", {k: res[k] for k in ("color", "effect", "speed")})
    return res


BT_LOW_PCT = 15
_bt_checked_at = 0.0
_bt_cache: dict = {}


async def get_bluetooth_batteries(**kwargs):
    global _bt_checked_at, _bt_cache
    _bt_cache = await asyncio.to_thread(diagnostics.bluetooth_batteries)
    _bt_checked_at = time.time()
    return _bt_cache


async def _bluetooth_upkeep() -> None:
    if time.time() - _bt_checked_at < 900:
        return
    res = await get_bluetooth_batteries()
    for dev in res.get("devices", []):
        if dev["battery_pct"] <= BT_LOW_PCT:
            await notify.send("Batería baja", f"{dev['name']} tiene {dev['battery_pct']}% de batería.",
                              kind=f"bt_{dev['name']}")


async def privacy(device: str = "ambos", allow: str = "", **kwargs):
    """Sin 'allow' solo informa. allow = si/no bloquea o permite cámara/micrófono."""
    device = (device or "ambos").lower().replace("á", "a").replace("ó", "o")
    device = {"camera": "camara", "webcam": "camara", "mic": "microfono", "microphone": "microfono"}.get(device, device)
    choice = {"si": True, "true": True, "1": True, "permitir": True,
              "no": False, "false": False, "0": False, "bloquear": False}.get(str(allow).lower())
    if choice is None:
        return await asyncio.to_thread(diagnostics.privacy_status)
    return await asyncio.to_thread(diagnostics.set_privacy, device, choice)


# ── Mantenimiento del monitor (una vuelta) ───────────────────────────────────

async def care_upkeep(d: dict) -> None:
    """Lo llama start_monitor en cada vuelta; cada tarea se aísla para que un fallo no frene las demás."""
    game = await asyncio.to_thread(_running_game) or ("modo juego" if setting("game_mode") else None)
    jobs = (lambda: _sleep_watch(d), lambda: _power_upkeep(d, game), lambda: _background_watch(d, game),
            _battery_history_upkeep, _weekly_upkeep, _bluetooth_upkeep)
    for job in jobs:
        try:
            await job()
        except Exception as e:
            logger.error(f"[wilson] Mantenimiento: {e}", exc_info=True)


def build_prompt_context(user_id: str) -> str:
    base = cami.build_prompt_context(user_id)
    lines = [base, "\n### EQUIPO DEL USUARIO ###", f"- {hardware.describe_machine()}"]
    if latest:
        gpu = latest.get("gpu") or {}
        lines.append(f"- Última lectura ({latest['time']}): CPU {latest['cpu']['c']} °C, GPU {gpu.get('c')} °C, "
                     f"estado {latest['level']}. Para datos al momento usa get_thermal_status.")
    for a in recent_alerts():
        lines.append(f"- ALERTA reciente {a['ts']}: {a['message']}")
    return "\n".join(lines)


# ── Schemas para el LLM ──────────────────────────────────────────────────────

SCHEMAS = {
    **cami.SCHEMAS,
    "get_thermal_status": {
        "name": "get_thermal_status",
        "description": "Lee AHORA las temperaturas de CPU y GPU, RPM de ventiladores, modo térmico, carga, límite de CPU, batería, procesos que más consumen, nivel (normal/tibio/caliente/crítico) y consejos. Úsala para '¿se está calentando?', '¿cómo está el PC?', 'temperatura', 'ventiladores'.",
        "parameters": {"include_processes": {"type": "boolean", "description": "Incluir procesos pesados (tarda ~3 s). Por defecto true"}},
    },
    "get_thermal_history": {
        "name": "get_thermal_history",
        "description": "Resumen de temperaturas de las últimas horas: promedio, máximo, minutos en cada nivel, pico y alertas. Úsala para 'resumen', '¿se calentó hoy?', '¿cómo estuvo mientras jugaba?'.",
        "parameters": {"hours": {"type": "number", "description": "Horas hacia atrás (por defecto 1, máx 168)"}},
    },
    "set_fan_mode": {
        "name": "set_fan_mode",
        "description": "Cambia el modo de los ventiladores/rendimiento del PC: 'silencioso' (menos ruido, menos potencia), 'equilibrado' (normal) o 'turbo' (más refrigeración y potencia). Si el equipo no deja mover los ventiladores, cambia el modo de energía de Windows; el resultado ('summary', 'note') dice qué se aplicó. Hazlo directamente cuando el usuario lo pida.",
        "parameters": {"mode": {"type": "string", "description": "Uno de: silencioso, equilibrado, turbo"}},
        "required": ["mode"],
    },
    "set_fan_speed": {
        "name": "set_fan_speed",
        "description": "Fija una velocidad mínima de los ventiladores en % (curva personalizada), ej. 'ventilador al 70%' o 'al máximo' (100). Nunca baja de la curva de fábrica, así que es seguro. Hazlo directo cuando lo pidan.",
        "parameters": {"percent": {"type": "integer", "description": "0-100"}},
        "required": ["percent"],
    },
    "reset_fan_speed": {
        "name": "reset_fan_speed",
        "description": "Quita la velocidad fija y vuelve a la curva automática de fábrica del modo actual.",
        "parameters": {},
    },
    "get_fan_curves": {
        "name": "get_fan_curves",
        "description": "Muestra las curvas de fábrica de los ventiladores (temperatura → velocidad %) de cada modo.",
        "parameters": {},
    },
    "set_cpu_limit": {
        "name": "set_cpu_limit",
        "description": "Fija el estado máximo del procesador (50-100%). 99 apaga el turbo boost: baja bastante la temperatura con poca pérdida de rendimiento. 100 = normal.",
        "parameters": {"percent": {"type": "integer", "description": "Porcentaje 50-100"}},
        "required": ["percent"],
    },
    "cool_down": {
        "name": "cool_down",
        "description": "Modo enfriamiento: ventiladores en Turbo + CPU al 99% (sin boost). Úsala cuando el usuario pida enfriar el PC o cuando esté caliente/crítico y él acepte.",
        "parameters": {},
    },
    "restore_normal": {
        "name": "restore_normal",
        "description": "Deshace el enfriamiento: ventiladores en Equilibrado y CPU al 100%.",
        "parameters": {},
    },
    "list_heavy_processes": {
        "name": "list_heavy_processes",
        "description": "Lista los procesos que más CPU consumen en este momento.",
        "parameters": {"limit": {"type": "integer", "description": "Cuántos (por defecto 6)"}},
    },
    "close_process": {
        "name": "close_process",
        "description": "Propone cerrar un proceso por PID o por nombre (todas sus instancias). NO se cierra hasta que el usuario confirme.",
        "parameters": {
            "pid": {"type": "integer", "description": "PID del proceso"},
            "name": {"type": "string", "description": "Nombre del ejecutable, ej. chrome.exe"},
        },
    },
    "set_battery_limit": {
        "name": "set_battery_limit",
        "description": "Pone un tope de carga a la batería (40-100 %). 60 u 80 alarga mucho su vida si el PC pasa enchufado; 100 = carga completa (para viajar).",
        "parameters": {"percent": {"type": "integer", "description": "Tope de carga, ej. 60, 80 o 100"}},
        "required": ["percent"],
    },
    "charge_for_trip": {
        "name": "charge_for_trip",
        "description": "Modo viaje: sube el tope de carga al 100 % y lo devuelve solo al tope de siempre cuando el PC se desenchufa y se vuelve a enchufar (o a las 24 h). enabled=false lo cancela.",
        "parameters": {"enabled": {"type": "boolean", "description": "true = cargar al 100 % para salir, false = cancelar"}},
    },
    "set_keyboard_light": {
        "name": "set_keyboard_light",
        "description": "Brillo de la luz del teclado: 0 apagada, 1 baja, 2 media, 3 alta. (El color RGB no se puede cambiar desde Wilson.)",
        "parameters": {"level": {"type": "integer", "description": "0 a 3"}},
        "required": ["level"],
    },
    "get_battery_health": {
        "name": "get_battery_health",
        "description": "Salud de la batería: capacidad original vs. actual, % de desgaste y ciclos.",
        "parameters": {},
    },
    "set_auto_profiles": {
        "name": "set_auto_profiles",
        "description": "Activa o desactiva los perfiles automáticos: juego → Turbo, batería → Silencioso + CPU 80 %, noche → Silencioso, resto → Equilibrado. También cambia el horario nocturno o agrega un juego a detectar.",
        "parameters": {
            "enabled": {"type": "boolean", "description": "true = activar"},
            "night_start": {"type": "integer", "description": "Hora de inicio de la noche 0-23 (opcional)"},
            "night_end": {"type": "integer", "description": "Hora de fin de la noche 0-23 (opcional)"},
            "add_game": {"type": "string", "description": "Nombre del .exe de un juego a detectar (opcional)"},
        },
        "required": ["enabled"],
    },
    "get_auto_profiles": {
        "name": "get_auto_profiles",
        "description": "Estado de los perfiles automáticos: si están activos, cuál se aplica ahora y por qué.",
        "parameters": {},
    },
    "get_disk_health": {
        "name": "get_disk_health",
        "description": "Espacio libre de cada unidad y salud de los discos (estado, temperatura y desgaste si hay admin).",
        "parameters": {},
    },
    "list_memory_hogs": {
        "name": "list_memory_hogs",
        "description": "Uso de RAM y los programas que más memoria ocupan.",
        "parameters": {},
    },
    "clean_temp_files": {
        "name": "clean_temp_files",
        "description": "Propone borrar archivos temporales viejos (más de 24 h). Mide cuánto libera; NO borra hasta que el usuario confirme.",
        "parameters": {},
    },
    "list_startup_apps": {
        "name": "list_startup_apps",
        "description": "Lista los programas que se abren al iniciar Windows y si están activos.",
        "parameters": {},
    },
    "set_startup_app": {
        "name": "set_startup_app",
        "description": "Propone activar o desactivar un programa al iniciar Windows. NO cambia nada hasta que el usuario confirme.",
        "parameters": {
            "name": {"type": "string", "description": "Nombre del programa (de list_startup_apps)"},
            "enabled": {"type": "boolean", "description": "true = que arranque con Windows, false = que no"},
        },
        "required": ["name", "enabled"],
    },
    "get_maintenance_report": {
        "name": "get_maintenance_report",
        "description": "Informe de mantenimiento: tendencia de la temperatura en reposo por días (si sube, toca limpiar), salud de batería y discos casi llenos.",
        "parameters": {},
    },
    "set_volume": {
        "name": "set_volume",
        "description": "Volumen del PC: fija un porcentaje, súbelo/bájalo con change (+10 / -10) o silencia con mute ('si'/'no').",
        "parameters": {
            "percent": {"type": "integer", "description": "0-100; omitir si usas change o mute"},
            "change": {"type": "integer", "description": "Cambio relativo, ej. 10 o -10"},
            "mute": {"type": "string", "description": "'si' para silenciar, 'no' para quitar silencio"},
        },
    },
    "media_control": {
        "name": "media_control",
        "description": "Controla la música o video que suena: play, pausa, siguiente, anterior, detener.",
        "parameters": {"action": {"type": "string", "description": "play, pausa, siguiente, anterior o detener"}},
        "required": ["action"],
    },
    "set_brightness": {
        "name": "set_brightness",
        "description": "Brillo de la pantalla del portátil (0-100).",
        "parameters": {"percent": {"type": "integer", "description": "0-100"}},
        "required": ["percent"],
    },
    "lock_pc": {"name": "lock_pc", "description": "Bloquea la sesión de Windows.", "parameters": {}},
    "screen_off": {"name": "screen_off", "description": "Apaga la pantalla (se enciende al mover el ratón).", "parameters": {}},
    "sleep_pc": {"name": "sleep_pc", "description": "Propone suspender el equipo. NO se suspende hasta que el usuario confirme.", "parameters": {}},
    "schedule_shutdown": {
        "name": "schedule_shutdown",
        "description": "Propone apagar o reiniciar el PC en X minutos (0 = ya). NO se programa hasta que el usuario confirme.",
        "parameters": {
            "minutes": {"type": "number", "description": "Minutos de espera"},
            "restart": {"type": "boolean", "description": "true = reiniciar en vez de apagar"},
        },
        "required": ["minutes"],
    },
    "cancel_shutdown": {"name": "cancel_shutdown", "description": "Cancela un apagado o reinicio programado.", "parameters": {}},
    "network_status": {
        "name": "network_status",
        "description": "Estado de internet: velocidad de descarga (tarda ~10 s), latencia (ping) y programas con más conexiones.",
        "parameters": {"speed_test": {"type": "boolean", "description": "false = solo ping, sin test de velocidad"}},
    },
    "configure_alerts": {
        "name": "configure_alerts",
        "description": "Activa o desactiva los avisos cuando el PC se calienta (Windows y, si están configurados, Telegram/WhatsApp).",
        "parameters": {"notify_hot": {"type": "boolean", "description": "true = avisar"}},
        "required": ["notify_hot"],
    },
    "test_alert": {"name": "test_alert", "description": "Envía un aviso de prueba por todos los canales configurados.", "parameters": {}},
    "set_gpu_mode": {
        "name": "set_gpu_mode",
        "description": "Gráfica RTX: 'eco' la apaga (mucha más batería y menos calor; los juegos irían por la integrada), 'estandar' la enciende, 'auto' = apagada con batería y encendida enchufado o jugando. Si un programa usa la RTX no la apaga y devuelve cuáles (pide cerrarlos o usa force=true solo si el usuario insiste).",
        "parameters": {"mode": {"type": "string", "description": "eco, estandar o auto"},
                       "force": {"type": "boolean", "description": "Apagar aunque haya programas usándola (pueden cerrarse)"}},
        "required": ["mode"],
    },
    "set_refresh_rate": {
        "name": "set_refresh_rate",
        "description": "Frecuencia de la pantalla: 60 Hz (ahorra batería) o 144 Hz (más fluido). 0 = automático (60 con batería, 144 enchufado).",
        "parameters": {"hz": {"type": "integer", "description": "60, 144 o 0 para automático"}},
        "required": ["hz"],
    },
    "set_cpu_power": {
        "name": "set_cpu_power",
        "description": "Límite de potencia del procesador en watts (15-54). Menos watts = más fresco, silencioso y más batería, pero más lento (25 W es buen equilibrio; 15 W muy fresco). 0 = los de fábrica. Cambiar el modo de ventiladores lo devuelve a fábrica.",
        "parameters": {"watts": {"type": "integer", "description": "15 a 54, o 0 para automático"}},
        "required": ["watts"],
    },
    "game_mode": {
        "name": "game_mode",
        "description": "Modo juego: Turbo, CPU al 100 %, RTX encendida, pantalla a 144 Hz y propone cerrar programas pesados de fondo (navegadores, Teams, Spotify…) con confirmación. enabled=false vuelve a lo normal.",
        "parameters": {"enabled": {"type": "boolean", "description": "true activar, false desactivar"}},
    },
    "get_crash_report": {
        "name": "get_crash_report",
        "description": "Por qué el PC se reinició, se apagó solo o dio pantallazo azul: lee el Visor de eventos y explica cada caída con su causa probable y qué hacer. También errores de hardware/disco y reinicios del driver de la gráfica.",
        "parameters": {"days": {"type": "integer", "description": "Días hacia atrás (por defecto 30)"}},
    },
    "get_sleep_drain": {
        "name": "get_sleep_drain",
        "description": "Cuánta batería gasta el PC suspendido (tapa cerrada): sesiones medidas, %/hora y por qué despertó.",
        "parameters": {},
    },
    "get_battery_history": {
        "name": "get_battery_history",
        "description": "Historial de la salud de la batería día a día y cuánto se desgasta por mes.",
        "parameters": {},
    },
    "get_background_activity": {
        "name": "get_background_activity",
        "description": "Programas que usaron mucho CPU o la gráfica mientras el PC estaba sin usar (posibles mineros, actualizaciones atascadas o programas raros).",
        "parameters": {"days": {"type": "integer", "description": "Días hacia atrás (por defecto 7)"}},
    },
    "weekly_report": {
        "name": "weekly_report",
        "description": "Informe semanal del PC (temperaturas, batería, caídas, suspensión, actividad rara, discos). action: 'ver' lo muestra, 'enviar' lo manda ya a Windows/Telegram/WhatsApp, 'activar'/'desactivar' el envío automático, 'configurar' cambia día y hora.",
        "parameters": {"action": {"type": "string", "description": "ver, enviar, activar, desactivar o configurar"},
                       "weekday": {"type": "string", "description": "Día de envío: lunes…domingo"},
                       "hour": {"type": "integer", "description": "Hora de envío 0-23"}},
    },
    "set_keyboard_color": {
        "name": "set_keyboard_color",
        "description": "Color RGB del teclado: nombre (rojo, verde, azul, blanco, morado, rosa, amarillo, naranja, cian, celeste, turquesa, dorado) o hex '#00ffaa'. Efecto: fijo, respirar o ciclo (arcoíris). Velocidad: lenta, media, rapida.",
        "parameters": {"color": {"type": "string", "description": "Nombre o hex"},
                       "effect": {"type": "string", "description": "fijo, respirar o ciclo"},
                       "speed": {"type": "string", "description": "lenta, media o rapida"}},
        "required": ["color"],
    },
    "get_bluetooth_batteries": {
        "name": "get_bluetooth_batteries",
        "description": "Batería de los audífonos, mouse, teclados o controles Bluetooth conectados.",
        "parameters": {},
    },
    "privacy": {
        "name": "privacy",
        "description": "Cámara y micrófono: sin 'allow' dice si están permitidos y qué programa los usa AHORA. allow='no' los bloquea para todos los programas; allow='si' los permite. Hazlo directo cuando lo pidan.",
        "parameters": {"device": {"type": "string", "description": "camara, microfono o ambos"},
                       "allow": {"type": "string", "description": "si / no; vacío = solo consultar"}},
    },
}


# ── Selección de herramientas por mensaje ────────────────────────────────────
# Mandar las ~45 herramientas en cada llamada agota el cupo de tokens del LLM gratis.
# Se envían siempre las térmicas + básicas y el resto según palabras del mensaje
# (y del último mensaje de Wilson, para que "sí, hazlo" siga teniendo la tool).

import re as _re

_ALWAYS = {"get_thermal_status", "get_thermal_history", "set_fan_mode", "set_fan_speed", "reset_fan_speed",
           "get_fan_curves", "set_cpu_limit", "cool_down",
           "restore_normal", "list_heavy_processes", "close_process", "remember_fact", "open_url",
           "youtube_play", "run_command", "get_maintenance_report"}
_GROUPS = [
    (r"bater|carga|enchuf|cargador|viaj|salir|desgast", {"set_battery_limit", "charge_for_trip", "get_battery_health",
                                                       "get_battery_history", "get_sleep_drain", "set_auto_profiles",
                                                       "set_gpu_mode", "set_refresh_rate"}),
    (r"teclado|luz|luces|rgb|retroilumin|color", {"set_keyboard_light", "set_keyboard_color"}),
    (r"perfil|automatic|juego|jugar|gaming|noche|dormir", {"set_auto_profiles", "get_auto_profiles", "game_mode"}),
    (r"grafica|gpu|nvidia|rtx|eco|hz|hercio|refresco|fluid|watt|vatio|potencia|ahorr|rendimiento",
     {"set_gpu_mode", "set_refresh_rate", "set_cpu_power"}),
    (r"reinici|colg|pantallazo|azul|crash|se apago|apago solo|bloque|congel|error|fallo|ram",
     {"get_crash_report"}),
    (r"suspend|tapa|dormid|descarg", {"get_sleep_drain"}),
    (r"segundo plano|sospech|minero|raro|extran|virus|sin usar", {"get_background_activity"}),
    (r"informe|reporte|semanal|semana", {"weekly_report"}),
    (r"bluetooth|audifono|auricular|cascos|mouse|raton|control|mando", {"get_bluetooth_batteries"}),
    (r"camara|microfono|privacidad|webcam|espia|me escuchan|me ven", {"privacy"}),
    (r"disco|espacio|almacen|ssd|temporal|limpi|basura", {"get_disk_health", "clean_temp_files"}),
    (r"ram|memoria|lento|lenta", {"list_memory_hogs"}),
    (r"inicio|arranque|arranca|startup|al prender|al encender", {"list_startup_apps", "set_startup_app"}),
    (r"mantenimiento|salud|polvo|pasta|revision|diagnostic", {"get_battery_health", "get_disk_health",
                                                             "get_crash_report", "get_battery_history"}),
    (r"volumen|sonido|audio|silencia|mute|sube|baja|musica|cancion|play|pausa|siguiente|anterior",
     {"set_volume", "media_control"}),
    (r"brillo|pantalla|monitor", {"set_brightness", "screen_off"}),
    (r"bloque|suspend|hibern|apaga|reinicia|cancela", {"lock_pc", "sleep_pc", "schedule_shutdown", "cancel_shutdown"}),
    (r"internet|red|wifi|velocidad|ping|conexion|descarga|lag", {"network_status"}),
    (r"aviso|alerta|notific|telegram|whatsapp|celular", {"configure_alerts", "test_alert"}),
    (r"recuerd|olvid|sabes de mi|dato", {"recall_facts", "forget_fact"}),
    (r"tarea|pendiente|hacer", {"add_task", "list_tasks", "complete_task"}),
    (r"agenda|calendario|evento|reunion|cita|manana|semana|hoy tengo|que tengo", {"calendar_list", "calendar_create", "calendar_delete"}),
    (r"clima|tiempo|llover|lluvia|temperatura afuera|pronostico", {"get_weather"}),
    (r"noticia|titular|paso hoy", {"get_news"}),
    (r"quien es|que es|historia|wikipedia", {"lookup_wikipedia"}),
    (r"dolar|euro|divisa|tasa|cambio|peso", {"get_exchange_rates"}),
    (r"abre|abrir|app|aplicacion|programa", {"open_app"}),
]


def select_schemas(schemas: list, messages: list) -> list:
    import unicodedata
    texts = [m.get("content") or "" for m in messages[-3:] if m.get("role") in ("user", "assistant")]
    text = unicodedata.normalize("NFD", " ".join(texts).lower())
    text = "".join(c for c in text if unicodedata.category(c) != "Mn")
    wanted = set(_ALWAYS)
    for pattern, names in _GROUPS:
        if _re.search(pattern, text):
            wanted |= names
    return [sc for sc in schemas if sc.get("name") in wanted]
