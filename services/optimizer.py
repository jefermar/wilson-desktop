"""
services/optimizer.py — Optimizador del PC (portado de OptimizerIA, Laravel).

Mismo modelo de datos que OptimizerIA, pero en la SQLite de Wilson (data/cami.db)
y para un solo equipo, así que no hay tabla de usuarios:

  opt_performance  ← performance_histories   (CPU, RAM, disco libre)
  opt_alerts       ← notifications/alerts    (avisos del optimizador, Pendiente/Leida)
  opt_maintenances ← maintenances            (tareas programadas, Pendiente/Completado)
  opt_drivers      ← drivers                 (inventario real de Windows, Actualizado/Obsoleto)
  opt_driver_backups ← backup_drivers        (exportaciones con pnputil)
  opt_reports      ← optimization_reports    (MB liberados por cada limpieza)
  configurations   → wilson_settings (clave "optimizer")

Las tareas vencidas se ejecutan solas cuando el panel pide el estado (run_due).
"""

import json
import logging
import os
import shutil
import subprocess
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import psutil

from services import hardware, pc_control
from tools.cami import _db, _now, local_now

logger = logging.getLogger("lyra.services.optimizer")

BACKUP_ROOT = Path(os.getenv("WILSON_DRIVER_BACKUP_DIR", Path(__file__).parent.parent / "data" / "driver_backups"))
OBSOLETE_YEARS = 3
MAINTENANCE_TYPES = {
    "limpieza": "Limpiar temporales",
    "rendimiento": "Guardar muestra de rendimiento",
    "drivers": "Revisar drivers",
    "respaldo_drivers": "Respaldar drivers obsoletos",
}
DEFAULT_CONFIG = {"frecuencia_actualizacion": 30, "accesos_directos": [], "vista_panel": {}}
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _init_db() -> None:
    with _db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS opt_performance (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                fecha TEXT NOT NULL,
                uso_cpu REAL NOT NULL,
                uso_ram REAL NOT NULL,
                espacio_disco REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_opt_perf_fecha ON opt_performance(fecha);
            CREATE TABLE IF NOT EXISTS opt_alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tipo TEXT NOT NULL,
                mensaje TEXT NOT NULL,
                fecha TEXT NOT NULL,
                estado TEXT NOT NULL DEFAULT 'Pendiente' CHECK (estado IN ('Pendiente', 'Leida'))
            );
            CREATE TABLE IF NOT EXISTS opt_maintenances (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tipo TEXT NOT NULL,
                fecha_programada TEXT NOT NULL,
                estado TEXT NOT NULL DEFAULT 'Pendiente' CHECK (estado IN ('Pendiente', 'Completado')),
                resultado TEXT
            );
            CREATE TABLE IF NOT EXISTS opt_drivers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                nombre TEXT NOT NULL,
                version TEXT NOT NULL,
                fabricante TEXT,
                inf TEXT UNIQUE,
                fecha_instalacion TEXT,
                estado TEXT NOT NULL DEFAULT 'Actualizado' CHECK (estado IN ('Actualizado', 'Obsoleto'))
            );
            CREATE TABLE IF NOT EXISTS opt_driver_backups (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                driver_id INTEGER NOT NULL REFERENCES opt_drivers(id) ON DELETE CASCADE,
                fecha TEXT NOT NULL,
                ruta TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS opt_reports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                fecha TEXT NOT NULL,
                impacto_limpieza REAL NOT NULL,
                detalles TEXT NOT NULL
            );
            """
        )


_init_db()
with _db() as _c:  # columna nueva en bases creadas por la primera versión
    if "repetir" not in {r[1] for r in _c.execute("PRAGMA table_info(opt_maintenances)")}:
        _c.execute("ALTER TABLE opt_maintenances ADD COLUMN repetir TEXT NOT NULL DEFAULT 'no'")

REPEAT = {"no": None, "diario": timedelta(days=1), "semanal": timedelta(weeks=1), "mensual": timedelta(days=30)}
SAMPLE_EVERY = timedelta(minutes=10)
DRIVER_STORE = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "DriverStore" / "FileRepository"
INF_DIR = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "INF"
_temp_cache: dict = {"t": 0.0, "v": None}
_temp_lock = threading.Lock()


def _rows(sql: str, args: tuple = ()) -> list:
    with _db() as conn:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]


# ── Configuración ────────────────────────────────────────────────────────────

def get_config() -> dict:
    from tools import wilson
    return {**DEFAULT_CONFIG, **(wilson.setting("optimizer") or {})}


def update_config(data: dict) -> dict:
    from tools import wilson
    cfg = get_config()
    if "frecuencia_actualizacion" in data:
        cfg["frecuencia_actualizacion"] = min(max(int(data["frecuencia_actualizacion"]), 5), 3600)
    if "accesos_directos" in data:
        cfg["accesos_directos"] = [
            {"nombre": str(a.get("nombre", ""))[:40], "url": str(a.get("url", ""))[:300]}
            for a in data["accesos_directos"] or []
            if str(a.get("url", "")).lower().startswith(("http://", "https://"))
        ][:12]
    if "vista_panel" in data and isinstance(data["vista_panel"], dict):
        cfg["vista_panel"] = data["vista_panel"]
    wilson.set_setting("optimizer", cfg)
    return cfg


# ── Avisos ───────────────────────────────────────────────────────────────────

def add_alert(tipo: str, mensaje: str, dedupe_hours: int = 0) -> None:
    """dedupe_hours > 0: no repite el aviso si ya hay uno pendiente del mismo tipo en ese plazo."""
    with _db() as conn:
        if dedupe_hours:
            since = (local_now() - timedelta(hours=dedupe_hours)).isoformat(timespec="seconds")
            if conn.execute("SELECT 1 FROM opt_alerts WHERE tipo = ? AND estado = 'Pendiente' AND fecha >= ?",
                            (tipo, since)).fetchone():
                return
        conn.execute("INSERT INTO opt_alerts (tipo, mensaje, fecha) VALUES (?, ?, ?)", (tipo, mensaje, _now()))


def list_alerts(limit: int = 30) -> list:
    return _rows("SELECT * FROM opt_alerts ORDER BY id DESC LIMIT ?", (limit,))


def mark_alerts_read(alert_id: int | None = None) -> None:
    with _db() as conn:
        if alert_id is None:
            conn.execute("UPDATE opt_alerts SET estado = 'Leida' WHERE estado = 'Pendiente'")
        else:
            conn.execute("UPDATE opt_alerts SET estado = 'Leida' WHERE id = ?", (alert_id,))


# ── Rendimiento ──────────────────────────────────────────────────────────────

def _system_drive() -> str:
    return os.environ.get("SystemDrive", "C:") + "\\"


def record_performance() -> dict:
    row = {
        "fecha": _now(),
        "uso_cpu": psutil.cpu_percent(interval=0.5),
        "uso_ram": psutil.virtual_memory().percent,
        "espacio_disco": round(psutil.disk_usage(_system_drive()).free / 2**30, 2),
    }
    with _db() as conn:
        conn.execute("INSERT INTO opt_performance (fecha, uso_cpu, uso_ram, espacio_disco) VALUES (?, ?, ?, ?)",
                     tuple(row.values()))
        conn.execute("DELETE FROM opt_performance WHERE fecha < ?",
                     ((local_now() - timedelta(days=90)).isoformat(timespec="seconds"),))
    if row["uso_ram"] >= 90:
        add_alert("rendimiento", f"La RAM está al {row['uso_ram']:.0f}%. Cierra programas que no uses.", dedupe_hours=6)
    if row["espacio_disco"] < 10:
        add_alert("disco", f"Quedan {row['espacio_disco']:.1f} GB libres en {_system_drive()}.", dedupe_hours=24)
    return row


def live() -> dict:
    vm, du = psutil.virtual_memory(), psutil.disk_usage(_system_drive())
    return {
        "cpu": psutil.cpu_percent(interval=0.3),
        "ram": vm.percent, "ram_used_gb": round(vm.used / 2**30, 1), "ram_total_gb": round(vm.total / 2**30, 1),
        "disk_free_gb": round(du.free / 2**30, 1), "disk_total_gb": round(du.total / 2**30, 1), "disk_pct": du.percent,
        "drive": _system_drive(), "uptime_h": round((time.time() - psutil.boot_time()) / 3600, 1),
    }


def top_processes(n: int = 6) -> list:
    procs = []
    for p in psutil.process_iter(["name", "memory_info"]):
        try:
            procs.append({"nombre": p.info["name"], "ram_mb": round(p.info["memory_info"].rss / 2**20)})
        except (psutil.Error, AttributeError, TypeError):
            continue
    merged: dict = {}
    for p in procs:  # Chrome y similares abren decenas de procesos: se agrupan por nombre
        m = merged.setdefault(p["nombre"], {"nombre": p["nombre"], "ram_mb": 0, "procesos": 0})
        m["ram_mb"] += p["ram_mb"]; m["procesos"] += 1
    return sorted(merged.values(), key=lambda x: -x["ram_mb"])[:n]


def _auto_sample() -> None:
    last = _rows("SELECT fecha FROM opt_performance ORDER BY id DESC LIMIT 1")
    if not last or datetime.fromisoformat(last[0]["fecha"]) < local_now() - SAMPLE_EVERY:
        record_performance()


def temp_scan(force: bool = False) -> dict:
    with _temp_lock:
        if force or not _temp_cache["v"] or time.time() - _temp_cache["t"] > 300:
            _temp_cache.update(t=time.time(), v=pc_control.scan_temp_files())
        return _temp_cache["v"]


def performance_history(days: int = 7) -> list:
    since = (local_now() - timedelta(days=days)).isoformat(timespec="seconds")
    return _rows("SELECT fecha, uso_cpu, uso_ram, espacio_disco FROM opt_performance WHERE fecha >= ? ORDER BY fecha",
                 (since,))


# ── Limpieza y reportes ──────────────────────────────────────────────────────

def run_cleanup() -> dict:
    before = pc_control.scan_temp_files()
    msg = pc_control.clean_temp_files()
    after = pc_control.scan_temp_files()
    freed = max(before["size_mb"] - after["size_mb"], 0)
    with _temp_lock:
        _temp_cache.update(t=time.time(), v=after)
    detalles = (f"{before['files'] - after['files']} archivos borrados de {', '.join(before['dirs'])}. "
                f"Quedaron {after['files']} en uso o recientes.")
    with _db() as conn:
        conn.execute("INSERT INTO opt_reports (fecha, impacto_limpieza, detalles) VALUES (?, ?, ?)",
                     (_now(), freed, detalles))
    add_alert("limpieza", f"Limpieza terminada: {freed} MB liberados.")
    return {"success": True, "impacto_limpieza": freed, "detalles": detalles, "message": msg}


def list_reports(limit: int = 20) -> list:
    return _rows("SELECT * FROM opt_reports ORDER BY id DESC LIMIT ?", (limit,))


# ── Drivers ──────────────────────────────────────────────────────────────────

_DRIVER_PS = (
    "[Console]::OutputEncoding=[Text.Encoding]::UTF8; Get-CimInstance Win32_PnPSignedDriver | Where-Object { $_.DeviceName -and $_.InfName -like 'oem*' } | "
    "Select-Object DeviceName, DriverVersion, Manufacturer, InfName, "
    "@{n='Date';e={ if ($_.DriverDate) { $_.DriverDate.ToString('yyyy-MM-dd') } }} | ConvertTo-Json -Compress"
)


def sync_drivers() -> dict:
    """Lee los drivers de terceros instalados (oem*.inf) y marca los de más de 3 años como Obsoleto."""
    out = subprocess.run(["powershell", "-NoProfile", "-Command", _DRIVER_PS], capture_output=True,
                         text=True, encoding="utf-8", errors="replace", timeout=90, creationflags=_NO_WINDOW)
    if out.returncode != 0:
        return {"success": False, "error": out.stderr.strip()[:300]}
    data = json.loads(out.stdout or "[]")
    data = data if isinstance(data, list) else [data]
    data = list({d["InfName"]: d for d in data}.values())  # un mismo INF puede cubrir varios dispositivos
    limit = (local_now() - timedelta(days=365 * OBSOLETE_YEARS)).date().isoformat()
    obsolete = 0
    with _db() as conn:
        for d in data:
            estado = "Obsoleto" if d.get("Date") and d["Date"] < limit else "Actualizado"
            obsolete += estado == "Obsoleto"
            conn.execute(
                """INSERT INTO opt_drivers (nombre, version, fabricante, inf, fecha_instalacion, estado)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(inf) DO UPDATE SET nombre = excluded.nombre, version = excluded.version,
                     fabricante = excluded.fabricante, fecha_instalacion = excluded.fecha_instalacion,
                     estado = excluded.estado""",
                (d["DeviceName"], d.get("DriverVersion") or "?", d.get("Manufacturer"), d["InfName"],
                 d.get("Date"), estado))
        infs = [d["InfName"] for d in data]
        if infs:  # drivers desinstalados desde la última revisión
            conn.execute(f"DELETE FROM opt_drivers WHERE inf NOT IN ({','.join('?' * len(infs))})", infs)
    if obsolete:
        add_alert("drivers", f"{obsolete} drivers tienen más de {OBSOLETE_YEARS} años. Conviene respaldarlos y actualizarlos.", dedupe_hours=24)
    return {"success": True, "total": len(data), "obsoletos": obsolete}


def list_drivers() -> list:
    return _rows(
        """SELECT d.*, (SELECT MAX(b.fecha) FROM opt_driver_backups b WHERE b.driver_id = d.id) AS ultimo_respaldo
           FROM opt_drivers d ORDER BY d.estado DESC, d.nombre""")


def _driver_store_folder(inf: str) -> Path | None:
    """Carpeta del DriverStore que contiene el oemNN.inf publicado (se compara byte a byte)."""
    src = INF_DIR / inf
    try:
        data = src.read_bytes()
    except OSError:
        return None
    for cand in DRIVER_STORE.glob("*/*.inf"):
        try:
            if cand.stat().st_size == len(data) and cand.read_bytes() == data:
                return cand.parent
        except OSError:
            continue
    return None


def backup_driver(driver_id: int) -> dict:
    """Con admin usa pnputil /export-driver; sin admin copia la carpeta del DriverStore (es de lectura pública)."""
    rows = _rows("SELECT * FROM opt_drivers WHERE id = ?", (driver_id,))
    if not rows:
        return {"success": False, "error": "Driver no encontrado."}
    d = rows[0]
    dest = BACKUP_ROOT / f"{d['inf'].removesuffix('.inf')}_{datetime.now():%Y%m%d_%H%M%S}"
    try:
        if hardware.is_admin():
            dest.mkdir(parents=True, exist_ok=True)
            out = subprocess.run(["pnputil", "/export-driver", d["inf"], str(dest)], capture_output=True, text=True,
                                 timeout=120, creationflags=_NO_WINDOW)
            if out.returncode != 0:
                raise RuntimeError((out.stdout or out.stderr).strip()[:300])
        else:
            folder = _driver_store_folder(d["inf"])
            if not folder:
                return {"success": False, "error": "No encontré los archivos del driver en el DriverStore."}
            shutil.copytree(folder, dest)
    except Exception as e:
        shutil.rmtree(dest, ignore_errors=True)
        return {"success": False, "error": str(e)[:300]}
    with _db() as conn:
        conn.execute("INSERT INTO opt_driver_backups (driver_id, fecha, ruta) VALUES (?, ?, ?)",
                     (driver_id, _now(), str(dest)))
    return {"success": True, "ruta": str(dest)}


def backup_all_obsolete() -> dict:
    res = [backup_driver(d["id"]) for d in list_drivers() if d["estado"] == "Obsoleto"]
    return {"success": True, "ok": sum(r["success"] for r in res), "total": len(res)}


def list_backups(limit: int = 30) -> list:
    return _rows(
        """SELECT b.*, d.nombre, d.version FROM opt_driver_backups b JOIN opt_drivers d ON d.id = b.driver_id
           ORDER BY b.id DESC LIMIT ?""", (limit,))


# ── Mantenimientos ───────────────────────────────────────────────────────────

def schedule_maintenance(tipo: str, fecha_programada: str, repetir: str = "no") -> dict:
    if repetir not in REPEAT:
        return {"success": False, "error": "Repetición inválida."}
    if tipo not in MAINTENANCE_TYPES:
        return {"success": False, "error": f"Tipo inválido. Usa: {', '.join(MAINTENANCE_TYPES)}"}
    try:
        when = datetime.fromisoformat(fecha_programada).isoformat(timespec="minutes")
    except ValueError:
        return {"success": False, "error": "Fecha inválida."}
    with _db() as conn:
        conn.execute("INSERT INTO opt_maintenances (tipo, fecha_programada, repetir) VALUES (?, ?, ?)",
                     (tipo, when, repetir))
    return {"success": True}


def delete_maintenance(mid: int) -> None:
    with _db() as conn:
        conn.execute("DELETE FROM opt_maintenances WHERE id = ?", (mid,))


def list_maintenances() -> list:
    return _rows("SELECT * FROM opt_maintenances ORDER BY estado DESC, fecha_programada LIMIT 50")


def _execute(tipo: str) -> str:
    if tipo == "limpieza":
        return f"{run_cleanup()['impacto_limpieza']} MB liberados"
    if tipo == "rendimiento":
        r = record_performance()
        return f"CPU {r['uso_cpu']:.0f}%, RAM {r['uso_ram']:.0f}%, {r['espacio_disco']} GB libres"
    if tipo == "drivers":
        r = sync_drivers()
        return f"{r.get('total', 0)} drivers, {r.get('obsoletos', 0)} obsoletos" if r["success"] else r["error"]
    if tipo == "respaldo_drivers":
        r = backup_all_obsolete()
        return f"{r['ok']} de {r['total']} drivers obsoletos respaldados"
    return "Tipo desconocido"


def run_maintenance(mid: int) -> dict:
    rows = _rows("SELECT * FROM opt_maintenances WHERE id = ?", (mid,))
    if not rows:
        return {"success": False, "error": "Mantenimiento no encontrado."}
    try:
        result = _execute(rows[0]["tipo"])
    except Exception as e:  # una tarea rota no debe tumbar el panel
        logger.exception("Mantenimiento %s falló", mid)
        result = f"Error: {e}"
    m = rows[0]
    step = REPEAT.get(m.get("repetir") or "no")
    with _db() as conn:
        conn.execute("UPDATE opt_maintenances SET estado = 'Completado', resultado = ? WHERE id = ?", (result, mid))
        if step:  # la siguiente vez, saltando las fechas que ya pasaron
            nxt = datetime.fromisoformat(m["fecha_programada"])
            while nxt <= local_now():
                nxt += step
            conn.execute("INSERT INTO opt_maintenances (tipo, fecha_programada, repetir) VALUES (?, ?, ?)",
                         (m["tipo"], nxt.isoformat(timespec="minutes"), m["repetir"]))
    add_alert("mantenimiento", f"{MAINTENANCE_TYPES.get(rows[0]['tipo'], rows[0]['tipo'])}: {result}")
    return {"success": True, "resultado": result}


def run_due() -> int:
    due = _rows("SELECT id FROM opt_maintenances WHERE estado = 'Pendiente' AND fecha_programada <= ?",
                (local_now().isoformat(timespec="minutes"),))
    for m in due:
        run_maintenance(m["id"])
    return len(due)


def optimize_all() -> dict:
    """Botón de un clic: limpieza + muestra + revisión de drivers."""
    c = run_cleanup()
    record_performance()
    d = sync_drivers()
    return {"success": True, "impacto_limpieza": c["impacto_limpieza"],
            "drivers": d.get("total", 0), "obsoletos": d.get("obsoletos", 0)}


# ── Estado completo para el panel ────────────────────────────────────────────

def state(run_pending: bool = True) -> dict:
    ran = run_due() if run_pending else 0
    _auto_sample()
    return {
        "config": get_config(),
        "admin": hardware.is_admin(),
        "ran_due": ran,
        "maintenance_types": MAINTENANCE_TYPES,
        "performance": performance_history(7),
        "alerts": list_alerts(),
        "maintenances": list_maintenances(),
        "drivers": list_drivers(),
        "backups": list_backups(),
        "reports": list_reports(),
        "temp_scan": temp_scan(),
        "live": live(),
        "top": top_processes(),
        "repeat_types": list(REPEAT),
    }
