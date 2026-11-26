"""
services/pc_control.py — Control y salud del PC (Windows) para Wilson.

  - Audio y pantalla: volumen, silencio, multimedia, brillo, apagar pantalla, bloquear.
  - Energía: suspender, apagado programado / cancelar.
  - Red: velocidad de descarga, latencia, tráfico y programas con más conexiones.
  - Salud: desgaste de batería, discos, RAM, temporales, programas de inicio.

Las funciones son síncronas (se llaman con asyncio.to_thread). Las que destruyen
algo (borrar temporales, suspender, apagar, desactivar inicio) NO se llaman
directo desde el LLM: tools/wilson.py crea una acción pendiente de confirmación.
"""

import ctypes
import json
import logging
import os
import socket
import subprocess
import tempfile
import time
import winreg
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional

import psutil

from services.hardware import _powershell, _run, is_admin

logger = logging.getLogger("lyra.pc_control")

user32 = ctypes.windll.user32

# ── Audio ────────────────────────────────────────────────────────────────────

def _endpoint_volume():
    import comtypes
    from pycaw.pycaw import AudioUtilities
    comtypes.CoInitialize()
    speakers = AudioUtilities.GetSpeakers()
    vol = getattr(speakers, "EndpointVolume", None)
    if vol is None:  # pycaw antiguo
        from ctypes import POINTER, cast
        from comtypes import CLSCTX_ALL
        from pycaw.pycaw import IAudioEndpointVolume
        iface = speakers.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
        vol = cast(iface, POINTER(IAudioEndpointVolume))
    return vol


def get_volume() -> Dict[str, Any]:
    vol = _endpoint_volume()
    return {"success": True, "volume": round(vol.GetMasterVolumeLevelScalar() * 100), "muted": bool(vol.GetMute())}


def set_volume(percent: Optional[int] = None, mute: Optional[bool] = None, change: int = 0) -> Dict[str, Any]:
    vol = _endpoint_volume()
    current = vol.GetMasterVolumeLevelScalar() * 100
    if percent is None and change:
        percent = current + change
    if percent is not None:
        vol.SetMasterVolumeLevelScalar(max(0, min(100, float(percent))) / 100, None)
        if mute is None:
            vol.SetMute(0, None)
    if mute is not None:
        vol.SetMute(1 if mute else 0, None)
    return get_volume()


_MEDIA_KEYS = {"play": 0xB3, "pausa": 0xB3, "pause": 0xB3, "siguiente": 0xB0, "next": 0xB0,
               "anterior": 0xB1, "previous": 0xB1, "stop": 0xB2, "detener": 0xB2}


def media_key(action: str) -> Dict[str, Any]:
    vk = _MEDIA_KEYS.get(action.strip().lower())
    if not vk:
        return {"success": False, "error": "Acción inválida: play, pausa, siguiente, anterior o detener"}
    user32.keybd_event(vk, 0, 0, 0)
    user32.keybd_event(vk, 0, 2, 0)
    return {"success": True, "action": action}


# ── Pantalla y sesión ────────────────────────────────────────────────────────

def get_brightness() -> Optional[int]:
    out = _powershell("(Get-CimInstance -Namespace root/wmi -ClassName WmiMonitorBrightness "
                      "-ErrorAction SilentlyContinue | Select-Object -First 1).CurrentBrightness")
    return int(out) if out.isdigit() else None


def set_brightness(percent: int) -> Dict[str, Any]:
    percent = max(0, min(100, int(percent)))
    out = _powershell(
        "try { $m = Get-CimInstance -Namespace root/wmi -ClassName WmiMonitorBrightnessMethods -ErrorAction Stop | Select-Object -First 1; "
        f"Invoke-CimMethod -InputObject $m -MethodName WmiSetBrightness -Arguments @{{Timeout=[uint32]1; Brightness=[byte]{percent}}} | Out-Null; 'ok' }} "
        "catch { $_.Exception.Message }")
    if out.strip() != "ok":
        return {"success": False, "error": f"No pude cambiar el brillo: {out.strip()}"}
    return {"success": True, "brightness": percent}


def screen_off() -> Dict[str, Any]:
    # WM_SYSCOMMAND / SC_MONITORPOWER / 2 = apagar. PostMessage para no bloquear.
    user32.PostMessageW(0xFFFF, 0x0112, 0xF170, 2)
    return {"success": True, "note": "Pantalla apagada; se enciende al mover el ratón o pulsar una tecla."}


def lock_pc() -> Dict[str, Any]:
    return {"success": bool(user32.LockWorkStation())}


def sleep_pc() -> str:
    ctypes.windll.powrprof.SetSuspendState(False, True, False)
    return "💤 Suspendiendo el equipo…"


def schedule_shutdown(minutes: int, restart: bool = False) -> str:
    secs = max(0, int(minutes * 60))
    proc = _run(["shutdown", "/r" if restart else "/s", "/t", str(secs)])
    if proc.returncode != 0:
        return f"No pude programarlo: {(proc.stdout + proc.stderr).strip()}"
    verb = "reiniciará" if restart else "apagará"
    return f"⏻ El equipo se {verb} en {minutes:g} min. Para cancelarlo pídeme 'cancela el apagado'."


def cancel_shutdown() -> Dict[str, Any]:
    proc = _run(["shutdown", "/a"])
    if proc.returncode != 0:
        return {"success": False, "error": "No había ningún apagado programado."}
    return {"success": True}


# ── Red ──────────────────────────────────────────────────────────────────────

def _tcp_ping(host: str = "1.1.1.1", port: int = 443, tries: int = 4) -> Optional[float]:
    times = []
    for _ in range(tries):
        start = time.perf_counter()
        try:
            with socket.create_connection((host, port), timeout=2):
                times.append((time.perf_counter() - start) * 1000)
        except OSError:
            pass
    return round(sorted(times)[len(times) // 2], 1) if times else None


def network_status(speed_test: bool = True) -> Dict[str, Any]:
    import httpx
    result: Dict[str, Any] = {"success": True, "ping_ms": _tcp_ping()}
    if speed_test:
        # Cloudflare a veces responde 403 a algunos tamaños: se prueban varios
        for size in (25_000_000, 10_000_000, 5_000_000):
            try:
                start = time.perf_counter()
                got = 0
                with httpx.stream("GET", f"https://speed.cloudflare.com/__down?bytes={size}", timeout=20) as r:
                    if r.status_code != 200:
                        continue
                    for chunk in r.iter_bytes():
                        got += len(chunk)
                        if time.perf_counter() - start > 12:
                            break
                secs = time.perf_counter() - start
                if got > 1_000_000:
                    result["download_mbps"] = round(got * 8 / secs / 1e6, 1)
                    result.pop("download_error", None)
                    break
            except Exception as e:
                result["download_error"] = str(e)
        else:
            result.setdefault("download_error", "El servidor de prueba no respondió; intenta en un rato.")
    after = psutil.net_io_counters()
    result["session_total_mb"] = {"recibido": round(after.bytes_recv / 2**20), "enviado": round(after.bytes_sent / 2**20)}

    # Programas con más conexiones activas (Windows no da el ancho de banda por proceso sin ETW)
    counts: Dict[int, int] = {}
    try:
        for c in psutil.net_connections(kind="inet"):
            if c.pid and c.status == "ESTABLISHED":
                counts[c.pid] = counts.get(c.pid, 0) + 1
    except psutil.Error:
        pass
    by_name: Dict[str, int] = {}
    for pid, n in counts.items():
        try:
            name = psutil.Process(pid).name()
        except psutil.Error:
            continue
        by_name[name] = by_name.get(name, 0) + n
    result["top_connections"] = sorted(({"name": k, "connections": v} for k, v in by_name.items()),
                                       key=lambda r: r["connections"], reverse=True)[:6]
    return result


# ── Salud: batería ───────────────────────────────────────────────────────────

def battery_health() -> Dict[str, Any]:
    out = Path(tempfile.gettempdir()) / "wilson_battery.xml"
    proc = _run(["powercfg", "/batteryreport", "/xml", "/output", str(out)], timeout=30)
    if proc.returncode != 0 or not out.exists():
        return {"success": False, "error": "No pude generar el reporte de batería."}
    try:
        root = ET.parse(out).getroot()
    finally:
        out.unlink(missing_ok=True)

    def find(tag):
        el = next((e for e in root.iter() if e.tag.split("}")[-1] == tag), None)
        return el.text if el is not None else None
    design, full = (find("DesignCapacity") or "").strip(), (find("FullChargeCapacity") or "").strip()
    cycles = find("CycleCount")
    if not design.isdigit() or not full.isdigit() or not int(design):
        # Un PC de escritorio genera el reporte con la sección de batería vacía
        return {"success": False, "error": "Este equipo no tiene batería."}
    design, full = int(design), int(full)
    health = round(full / design * 100, 1)
    return {"success": True, "design_mwh": design, "full_charge_mwh": full, "health_pct": health,
            "wear_pct": round(100 - health, 1), "cycles": int(cycles) if cycles and cycles.isdigit() else None,
            "verdict": "buena" if health >= 85 else "desgaste moderado" if health >= 70 else "desgastada"}


# ── Salud: discos ────────────────────────────────────────────────────────────

def disk_health() -> Dict[str, Any]:
    volumes = []
    for part in psutil.disk_partitions():
        if "cdrom" in part.opts or not part.fstype:
            continue
        try:
            u = psutil.disk_usage(part.mountpoint)
        except OSError:
            continue
        volumes.append({"drive": part.mountpoint, "total_gb": round(u.total / 2**30), "free_gb": round(u.free / 2**30),
                        "used_pct": u.percent})
    script = ("Get-PhysicalDisk | ForEach-Object { $r = $null; try { $r = $_ | Get-StorageReliabilityCounter -ErrorAction Stop } catch {}; "
              "[pscustomobject]@{name=$_.FriendlyName; type=[string]$_.MediaType; health=[string]$_.HealthStatus; "
              "size_gb=[math]::Round($_.Size/1GB); temp_c=$r.Temperature; wear_pct=$r.Wear; power_on_hours=$r.PowerOnHours} } "
              "| ConvertTo-Json -Compress")
    try:
        disks = json.loads(_powershell(script, timeout=30) or "[]")
        disks = [disks] if isinstance(disks, dict) else disks
    except json.JSONDecodeError:
        disks = []
    return {"success": True, "volumes": volumes, "disks": disks,
            "note": None if is_admin() else "Sin admin no se ven temperatura ni desgaste del disco."}


# ── Salud: RAM ───────────────────────────────────────────────────────────────

def memory_hogs(limit: int = 8) -> Dict[str, Any]:
    groups: Dict[str, float] = {}
    for p in psutil.process_iter(["name", "memory_info"]):
        try:
            name = p.info["name"] or "?"
            groups[name] = groups.get(name, 0) + (p.info["memory_info"].rss if p.info["memory_info"] else 0)
        except psutil.Error:
            continue
    vm = psutil.virtual_memory()
    top = sorted(groups.items(), key=lambda kv: kv[1], reverse=True)[:limit]
    return {"success": True, "ram_total_gb": round(vm.total / 2**30, 1), "ram_used_pct": vm.percent,
            "ram_free_gb": round(vm.available / 2**30, 1),
            "top": [{"name": n, "ram_mb": round(b / 2**20)} for n, b in top]}


# ── Temporales ───────────────────────────────────────────────────────────────

def _temp_dirs() -> List[Path]:
    dirs = [Path(tempfile.gettempdir())]
    if is_admin():
        dirs.append(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "Temp")
    return dirs


def scan_temp_files(min_age_hours: int = 24) -> Dict[str, Any]:
    cutoff = time.time() - min_age_hours * 3600
    total, count = 0, 0
    for d in _temp_dirs():
        for root, _, files in os.walk(d):
            for f in files:
                try:
                    st = os.stat(os.path.join(root, f))
                    if st.st_mtime < cutoff:
                        total += st.st_size
                        count += 1
                except OSError:
                    continue
    return {"files": count, "size_mb": round(total / 2**20), "dirs": [str(d) for d in _temp_dirs()]}


def clean_temp_files(min_age_hours: int = 24) -> str:
    cutoff = time.time() - min_age_hours * 3600
    freed, removed = 0, 0
    for d in _temp_dirs():
        for root, dirs, files in os.walk(d, topdown=False):
            for f in files:
                path = os.path.join(root, f)
                try:
                    st = os.stat(path)
                    if st.st_mtime < cutoff:
                        os.remove(path)
                        freed += st.st_size
                        removed += 1
                except OSError:
                    continue  # en uso: se deja
            for sub in dirs:
                try:
                    os.rmdir(os.path.join(root, sub))  # solo si quedó vacía
                except OSError:
                    pass
    return f"🧹 Borré {removed} archivos temporales y liberé {round(freed / 2**20)} MB (los que estaban en uso se quedaron)."


# ── Programas de inicio ──────────────────────────────────────────────────────

_RUN = r"Software\Microsoft\Windows\CurrentVersion\Run"
_APPROVED = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved"
_SOURCES = [
    ("HKCU", winreg.HKEY_CURRENT_USER, _RUN, "Run"),
    ("HKLM", winreg.HKEY_LOCAL_MACHINE, _RUN, "Run"),
    ("HKLM32", winreg.HKEY_LOCAL_MACHINE, r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Run", "Run32"),
]


def _approved_state(hive, sub: str, name: str) -> bool:
    try:
        with winreg.OpenKey(hive, f"{_APPROVED}\\{sub}") as k:
            data, _ = winreg.QueryValueEx(k, name)
            return not (data and data[0] & 1)  # byte impar (03) = desactivado
    except OSError:
        return True


def list_startup_apps() -> Dict[str, Any]:
    apps = []
    for scope, hive, path, sub in _SOURCES:
        try:
            with winreg.OpenKey(hive, path) as k:
                for i in range(winreg.QueryInfoKey(k)[1]):
                    name, cmd, _ = winreg.EnumValue(k, i)
                    apps.append({"name": name, "scope": scope, "enabled": _approved_state(hive, sub, name),
                                 "command": str(cmd)[:120]})
        except OSError:
            continue
    folder = Path(os.environ["APPDATA"]) / r"Microsoft\Windows\Start Menu\Programs\Startup"
    for f in folder.glob("*"):
        if f.name.lower() == "desktop.ini":
            continue
        apps.append({"name": f.name, "scope": "HKCU_FOLDER",
                     "enabled": _approved_state(winreg.HKEY_CURRENT_USER, "StartupFolder", f.name), "command": str(f)})
    return {"success": True, "apps": apps}


def find_startup_app(name: str) -> Optional[Dict[str, Any]]:
    name_l = name.strip().lower()
    apps = list_startup_apps()["apps"]
    return next((a for a in apps if a["name"].lower() == name_l), None) or \
        next((a for a in apps if name_l in a["name"].lower()), None)


def set_startup_app(name: str, scope: str, enabled: bool) -> str:
    hive = winreg.HKEY_CURRENT_USER if scope.startswith("HKCU") else winreg.HKEY_LOCAL_MACHINE
    sub = {"HKCU": "Run", "HKLM": "Run", "HKLM32": "Run32", "HKCU_FOLDER": "StartupFolder"}[scope]
    if hive == winreg.HKEY_LOCAL_MACHINE and not is_admin():
        return "Ese programa es de todo el equipo; para cambiarlo Wilson debe correr como administrador."
    # Mismo formato que el Administrador de tareas: 02 = activo, 03 = desactivado
    data = bytes([0x02 if enabled else 0x03]) + bytes(11)
    with winreg.CreateKeyEx(hive, f"{_APPROVED}\\{sub}", 0, winreg.KEY_SET_VALUE) as k:
        winreg.SetValueEx(k, name, 0, winreg.REG_BINARY, data)
    return f"✅ {name} {'se abrirá' if enabled else 'ya no se abrirá'} al iniciar Windows."


# ── Notificaciones de Windows ────────────────────────────────────────────────

def windows_toast(title: str, message: str) -> bool:
    esc = lambda s: s.replace("'", "''").replace("<", "").replace(">", "").replace("&", "y")
    script = (
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null; "
        "$t = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02); "
        "$x = $t.GetElementsByTagName('text'); "
        f"$x.Item(0).AppendChild($t.CreateTextNode('{esc(title)}')) > $null; "
        f"$x.Item(1).AppendChild($t.CreateTextNode('{esc(message)}')) > $null; "
        "$n = [Windows.UI.Notifications.ToastNotification]::new($t); "
        "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("
        "'{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe').Show($n); 'ok'"
    )
    try:
        return _powershell(script).strip().endswith("ok")
    except Exception as e:
        logger.warning(f"[toast] {e}")
        return False

