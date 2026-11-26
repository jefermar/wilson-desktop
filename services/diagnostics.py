"""
services/diagnostics.py — Diagnóstico del PC para Wilson (todo sin admin).

  - crash_report: reinicios inesperados, pantallazos azules y fallos de hardware
    leídos del Visor de eventos, explicados en simple.
  - bluetooth_batteries: batería de audífonos / mouse / controles emparejados.
  - privacy_status / set_privacy: permiso de cámara y micrófono del usuario y
    qué programa los está usando ahora.
  - idle_seconds: tiempo sin tocar teclado ni mouse.
  - last_wake_reason: por qué se despertó el equipo la última vez.
"""

import ctypes
import json
import logging
import winreg
from ctypes import wintypes
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from services.hardware import _powershell

logger = logging.getLogger("lyra.diagnostics")


# ── Caídas y pantallazos azules ──────────────────────────────────────────────

# Códigos de pantallazo azul más comunes → (nombre, explicación, qué hacer)
BUGCHECKS = {
    0x0A: ("IRQL_NOT_LESS_OR_EQUAL", "un driver accedió a memoria que no debía",
           "actualiza drivers (sobre todo Wi-Fi y gráfica)"),
    0x1A: ("MEMORY_MANAGEMENT", "error en la gestión de la memoria RAM",
           "pasa el Diagnóstico de memoria de Windows (mdsched)"),
    0x3B: ("SYSTEM_SERVICE_EXCEPTION", "un driver o servicio del sistema falló",
           "actualiza drivers de la gráfica y del chipset AMD"),
    0x50: ("PAGE_FAULT_IN_NONPAGED_AREA", "se leyó memoria inválida (driver o RAM)",
           "actualiza drivers y pasa el Diagnóstico de memoria"),
    0x7E: ("SYSTEM_THREAD_EXCEPTION_NOT_HANDLED", "un driver se bloqueó",
           "actualiza el driver indicado o el de la gráfica"),
    0x9F: ("DRIVER_POWER_STATE_FAILURE", "un driver no respondió al suspender o despertar",
           "actualiza drivers de Wi-Fi, Bluetooth y gráfica"),
    0xA0: ("INTERNAL_POWER_ERROR", "fallo de energía interno al suspender/hibernar",
           "desactiva el inicio rápido y actualiza la BIOS"),
    0xD1: ("DRIVER_IRQL_NOT_LESS_OR_EQUAL", "un driver (a menudo de red) accedió a memoria indebida",
           "actualiza el driver de Wi-Fi / red"),
    0xEF: ("CRITICAL_PROCESS_DIED", "un proceso vital de Windows se cerró",
           "corre 'sfc /scannow' y revisa el disco"),
    0x116: ("VIDEO_TDR_FAILURE", "la tarjeta gráfica dejó de responder",
            "actualiza el driver de NVIDIA y vigila la temperatura de la GPU"),
    0x117: ("VIDEO_TDR_TIMEOUT_DETECTED", "la tarjeta gráfica tardó demasiado en responder",
            "actualiza el driver de NVIDIA"),
    0x124: ("WHEA_UNCORRECTABLE_ERROR", "error de hardware (CPU, RAM o temperatura)",
            "revisa temperaturas y quita cualquier overclock"),
    0x12B: ("FAULTY_HARDWARE_CORRUPTED_PAGE", "se detectó memoria dañada: casi siempre la RAM",
            "pasa el Diagnóstico de memoria de Windows (mdsched) y, si falla, cambia o reasienta la RAM"),
    0x133: ("DPC_WATCHDOG_VIOLATION", "un driver se quedó colgado (a menudo el del SSD)",
            "actualiza el firmware del SSD y el driver de almacenamiento"),
    0x139: ("KERNEL_SECURITY_CHECK_FAILURE", "un driver dañó datos del sistema",
            "actualiza drivers y corre 'sfc /scannow'"),
    0x154: ("UNEXPECTED_STORE_EXCEPTION", "error leyendo memoria comprimida o el disco",
            "revisa la salud del SSD"),
    0x1E: ("KMODE_EXCEPTION_NOT_HANDLED", "un driver generó un error no controlado",
           "actualiza drivers recientes"),
    0xC2: ("BAD_POOL_CALLER", "un driver usó mal la memoria", "actualiza drivers recientes"),
}

_CRASH_PS = r"""
$since = (Get-Date).AddDays(-{days})
$f = @(
  @{{LogName='System'; Id=41; ProviderName='Microsoft-Windows-Kernel-Power'; StartTime=$since}},
  @{{LogName='System'; Id=1001; ProviderName='Microsoft-Windows-WER-SystemErrorReporting'; StartTime=$since}},
  @{{LogName='System'; Id=4101; StartTime=$since}},
  @{{LogName='System'; ProviderName='Microsoft-Windows-WHEA-Logger'; StartTime=$since}},
  @{{LogName='System'; Id=7,51,153; ProviderName='disk'; StartTime=$since}}
)
$out = foreach ($h in $f) {{
  Get-WinEvent -FilterHashtable $h -MaxEvents 40 -ErrorAction SilentlyContinue | ForEach-Object {{
    $d = @{{}}; ([xml]$_.ToXml()).Event.EventData.Data | ForEach-Object {{ if ($_.Name) {{ $d[$_.Name] = $_.'#text' }} }}
    [pscustomobject]@{{ t = $_.TimeCreated.ToString('s'); id = $_.Id; p = $_.ProviderName;
                        msg = ($_.Message -split "`n")[0]; data = $d }}
  }}
}}
@($out) | ConvertTo-Json -Depth 4 -Compress
"""


def _bugcheck_from_msg(msg: str) -> Optional[int]:
    import re
    m = re.search(r"0x([0-9a-fA-F]{8})", msg or "")
    return int(m.group(1), 16) if m else None


def crash_report(days: int = 30) -> Dict[str, Any]:
    days = max(1, min(180, int(days)))
    try:
        raw = json.loads(_powershell(_CRASH_PS.format(days=days), timeout=40) or "[]")
    except Exception as e:
        return {"success": False, "error": f"No pude leer el Visor de eventos: {e}"}
    if isinstance(raw, dict):
        raw = [raw]
    incidents: List[Dict[str, Any]] = []
    hardware: List[Dict[str, Any]] = []
    gpu_resets = 0
    corrected_pcie = 0

    def near(ts: str) -> Optional[Dict[str, Any]]:
        t = datetime.fromisoformat(ts)
        for inc in incidents:
            if abs(datetime.fromisoformat(inc["time"]) - t) < timedelta(minutes=10):
                return inc
        return None

    for ev in sorted(raw, key=lambda e: e["t"]):
        eid, prov, data = ev["id"], ev["p"] or "", ev.get("data") or {}
        if eid == 41 and "Kernel-Power" in prov:
            code = int(data.get("BugcheckCode") or 0)
            sleep = data.get("SleepInProgress") not in (None, "0")
            inc = near(ev["t"]) or {"time": ev["t"]}
            inc.setdefault("kind", "apagón inesperado")
            if code:
                inc["bugcheck"] = code
                inc["kind"] = "pantallazo azul"
            if sleep:
                inc["during_sleep"] = True
            if inc not in incidents:
                incidents.append(inc)
        elif eid == 1001 and "WER" in prov:
            code = _bugcheck_from_msg(ev["msg"])
            inc = near(ev["t"]) or {"time": ev["t"]}
            inc["kind"] = "pantallazo azul"
            if code:
                inc["bugcheck"] = code
            if inc not in incidents:
                incidents.append(inc)
        elif eid == 4101:
            gpu_resets += 1
        elif "WHEA" in prov and eid == 17:
            corrected_pcie += 1   # PCIe corregido: casi siempre ahorro de energía del Wi-Fi/SSD, inofensivo
        elif "WHEA" in prov or prov == "disk":
            source = {47: "memoria RAM (corregido)", 18: "hardware (fatal)", 19: "CPU/caché (corregido)"}.get(
                eid, "disco" if prov == "disk" else "hardware (WHEA)")
            hardware.append({"time": ev["t"], "id": eid, "source": source, "message": ev["msg"][:160]})

    for inc in incidents:
        code = inc.get("bugcheck")
        if code:
            name, why, fix = BUGCHECKS.get(code, (f"0x{code:X}", "error del sistema no catalogado",
                                                  "busca el código en Google o actualiza drivers"))
            inc.update(code=f"0x{code:X}", name=name, cause=why, fix=fix)
        elif inc.get("during_sleep"):
            inc.update(cause="se apagó al entrar o salir de suspensión/hibernación",
                       fix="actualiza drivers de gráfica, Wi-Fi y la BIOS; si se repite, desactiva el inicio rápido")
        else:
            inc.update(cause="se cortó la energía o se forzó el apagado (botón mantenido, batería agotada o cuelgue total)",
                       fix="si no lo apagaste tú, revisa temperaturas y la batería")
        inc.pop("bugcheck", None)

    incidents.sort(key=lambda i: i["time"], reverse=True)
    sleep_crashes = sum(1 for i in incidents if i.get("during_sleep"))
    if not incidents and not hardware and not gpu_resets:
        verdict = f"Sin caídas ni errores de hardware en los últimos {days} días."
    else:
        parts = []
        if incidents:
            parts.append(f"{len(incidents)} caída(s)")
        if gpu_resets:
            parts.append(f"{gpu_resets} reinicio(s) del driver de la gráfica")
        if hardware:
            parts.append(f"{len(hardware)} error(es) de hardware/disco")
        verdict = f"En {days} días: " + ", ".join(parts) + "."
        codes = {i.get("code") for i in incidents}
        if "0x12B" in codes or "0x1A" in codes or any(h["id"] == 47 for h in hardware):
            verdict += " Hay señales de RAM con fallas: conviene pasar el Diagnóstico de memoria de Windows."
        if sleep_crashes >= 3:
            verdict += (f" {sleep_crashes} caídas fueron al suspender/despertar: suele ser un driver"
                        " (gráfica, Wi-Fi) o la BIOS; actualízalos desde MyASUS.")
    return {"success": True, "days": days, "verdict": verdict, "incidents": incidents[:10],
            "gpu_driver_resets": gpu_resets, "hardware_errors": hardware[:8],
            "corrected_pcie_errors": corrected_pcie,
            "corrected_pcie_note": "Errores de PCIe que el hardware corrigió solo; normales en muchos portátiles." if corrected_pcie else None}


def last_wake_reason() -> Optional[str]:
    """Motivo del último despertar de modo de espera (evento 507), ej. 'Power Button'."""
    try:
        msg = _powershell("(Get-WinEvent -FilterHashtable @{LogName='System'; "
                          "ProviderName='Microsoft-Windows-Kernel-Power'; Id=507} -MaxEvents 1 "
                          "-ErrorAction SilentlyContinue).Message", timeout=15)
    except Exception:
        return None
    for line in (msg or "").splitlines():
        low = line.lower()
        if ":" in line and ("motiv" in low or "reason" in low):
            return line.split(":", 1)[1].strip().rstrip(".") or None
    return None


# ── Bluetooth ────────────────────────────────────────────────────────────────

_BT_PS = r"""
$d = @(Get-PnpDevice -PresentOnly -ErrorAction SilentlyContinue | Where-Object { $_.InstanceId -match '^(BTHENUM|BTHLE|BTHLEDEVICE)' })
$names = @{}; foreach ($x in $d) { $names[$x.InstanceId] = $x.FriendlyName }
$res = @()
if ($d.Count) {
  Get-PnpDeviceProperty -InstanceId $d.InstanceId -KeyName '{104EA319-6EE2-4701-BD47-8DDBF425BBE5} 2' -ErrorAction SilentlyContinue |
    Where-Object { $_.Data -ne $null } | ForEach-Object { $res += [pscustomobject]@{ name = $names[$_.InstanceId]; pct = [int]$_.Data } }
}
$paired = @(Get-PnpDevice -Class Bluetooth -PresentOnly -ErrorAction SilentlyContinue |
  Where-Object { $_.InstanceId -match '^BTH(ENUM|LE)\\DEV_' } | ForEach-Object { $_.FriendlyName })
[pscustomobject]@{ batteries = @($res); paired = $paired } | ConvertTo-Json -Depth 3 -Compress
"""


def bluetooth_batteries() -> Dict[str, Any]:
    try:
        raw = json.loads(_powershell(_BT_PS, timeout=30) or "{}")
    except Exception as e:
        return {"success": False, "error": f"No pude leer Bluetooth: {e}"}
    seen, devices = set(), []
    for b in raw.get("batteries") or []:
        if b.get("name") and b["name"] not in seen:
            seen.add(b["name"])
            devices.append({"name": b["name"], "battery_pct": b["pct"]})
    paired = sorted({p for p in (raw.get("paired") or []) if p})
    return {"success": True, "devices": devices, "paired": paired,
            "note": None if devices else ("No hay dispositivos Bluetooth conectados que informen batería."
                                          if not paired else "Los dispositivos emparejados no informan su batería a Windows.")}


# ── Privacidad: cámara y micrófono ───────────────────────────────────────────

_CONSENT = r"Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore"
PRIVACY_DEVICES = {"camara": "webcam", "microfono": "microphone"}


def _in_use(cap: str) -> List[str]:
    """Programas usando el dispositivo ahora (LastUsedTimeStop = 0)."""
    users = []

    def scan(path: str, prefix: str = ""):
        try:
            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, path)
        except OSError:
            return
        i = 0
        while True:
            try:
                sub = winreg.EnumKey(key, i)
            except OSError:
                break
            i += 1
            if sub == "NonPackaged":
                scan(path + "\\" + sub, "np")
                continue
            try:
                k = winreg.OpenKey(key, sub)
                start = winreg.QueryValueEx(k, "LastUsedTimeStart")[0]
                stop = winreg.QueryValueEx(k, "LastUsedTimeStop")[0]
            except OSError:
                continue
            if start and not stop:
                name = sub.split("#")[-1] if prefix == "np" else sub.split("_")[0]
                users.append(name.replace(".exe", ""))
    scan(f"{_CONSENT}\\{cap}")
    return users


def privacy_status() -> Dict[str, Any]:
    out = {"success": True}
    for label, cap in PRIVACY_DEVICES.items():
        try:
            k = winreg.OpenKey(winreg.HKEY_CURRENT_USER, f"{_CONSENT}\\{cap}")
            allowed = winreg.QueryValueEx(k, "Value")[0] != "Deny"
        except OSError:
            allowed = True
        out[label] = {"allowed": allowed, "in_use_by": _in_use(cap)}
    return out


def set_privacy(device: str, allow: bool) -> Dict[str, Any]:
    targets = list(PRIVACY_DEVICES) if device in ("ambos", "todo", "todos") else [device]
    for label in targets:
        cap = PRIVACY_DEVICES.get(label)
        if not cap:
            return {"success": False, "error": "Dispositivo no válido: usa camara, microfono o ambos."}
        k = winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, f"{_CONSENT}\\{cap}", 0, winreg.KEY_SET_VALUE)
        winreg.SetValueEx(k, "Value", 0, winreg.REG_SZ, "Allow" if allow else "Deny")
    res = privacy_status()
    res["note"] = ("Bloqueado para todos los programas de tu usuario. Un programa que ya la tenía abierta "
                   "puede seguir hasta que la cierre." if not allow else "Permitido de nuevo.")
    return res


# ── Inactividad ──────────────────────────────────────────────────────────────

class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]


def idle_seconds() -> float:
    info = _LASTINPUTINFO(cbSize=ctypes.sizeof(_LASTINPUTINFO))
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
        return 0.0
    return ((ctypes.windll.kernel32.GetTickCount() - info.dwTime) & 0xFFFFFFFF) / 1000.0
