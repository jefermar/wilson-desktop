"""
services/hardware.py — Sensores, ventiladores y enfriamiento del PC.

Modos Silencioso / Equilibrado / Turbo, por la primera vía que tenga el equipo:
  1. Portátil ASUS TUF / ROG: driver ATKACPI (services/asus_atk.py), sin admin.
     Si no abre, WMI AsusAtkWmi_WMNB (pide admin).
  2. PC de escritorio con LibreHardwareMonitor abierto: Wilson mueve los ventiladores
     en vivo con sus propias curvas (services/fan_control.py). Cualquier marca de placa.
  3. Placa ASUS de escritorio sin LHM: perfil Q-Fan por WMI ASUSManagement
     (services/asus_board.py, con admin). OJO: la BIOS solo lo guarda; se aplica al reiniciar.
  4. Cualquier PC: modo de energía de Windows (services/power_mode.py), sin admin.
     En 2 y 3 también se aplica, para que el modo afecte al procesador.

Sensores, de la fuente más precisa a la más básica:
  - LibreHardwareMonitor (opcional): si su servidor web está activo
    (Opciones → Remote Web Server, puerto 8085) da la temperatura real del CPU (Tctl).
  - Zona térmica ACPI de Windows: temperatura aproximada de la placa/CPU, sin admin.
  - nvidia-smi: temperatura, uso y consumo de la RTX.
  - psutil: carga de CPU, RAM, batería y procesos que más consumen.

Enfriar sin admin: límite del procesador con powercfg (99% apaga el turbo boost,
lo que baja varios grados con poca pérdida de rendimiento en tareas normales).
"""

import asyncio
import json
import logging
import os
import platform
import re
import subprocess
import time
from typing import Any, Dict, List, Optional

import psutil

from services import asus_atk, asus_board, fan_control, power_mode

logger = logging.getLogger("lyra.hardware")

# ── Dispositivos WMI de ASUS (mismos ids que asus-wmi en Linux y G-Helper) ──
DEV_CPU_FAN = 0x00110013
DEV_GPU_FAN = 0x00110014
DEV_THERMAL_POLICY = 0x00120075   # 0 equilibrado, 1 turbo, 2 silencioso
DEV_FAN_BOOST = 0x00110018        # TUF antiguos: mismo significado
DEV_BATTERY_LIMIT = 0x00120057    # tope de carga 20-100 %
DEV_KB_BRIGHTNESS = 0x00050021    # luz del teclado: 0x80 | nivel (0-3)
# Ojo: el método DEVS de este firmware solo acepta UN valor de 32 bits, así que
# las curvas de ventilador (16 bytes) y el color RGB del teclado no son posibles por WMI.

MODES = {"equilibrado": 0, "turbo": 1, "silencioso": 2}
MODE_NAMES = {v: k for k, v in MODES.items()}

LHM_URL = os.getenv("WILSON_LHM_URL", "http://127.0.0.1:8085/data.json")
_lhm_down_until = 0.0  # si no responde, no reintentar en 60 s

# Umbrales °C (Ryzen 5 7535HS: Tjmax 95 °C · RTX 2050 laptop: ~87 °C de techo)
CPU_LIMITS = (75, 85, 92)   # tibio, caliente, crítico
GPU_LIMITS = (75, 83, 87)
LEVELS = ["normal", "tibio", "caliente", "crítico"]

_last_mode_set: Optional[str] = None   # el firmware no siempre reporta el modo actual


def _run(args: List[str], timeout: int = 15) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                          encoding="utf-8", errors="replace",
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _powershell(script: str, timeout: int = 15) -> str:
    # PowerShell 5.1 escribe en la página OEM (cp850); sin esto los acentos llegan dañados.
    script = "[Console]::OutputEncoding = [Text.Encoding]::UTF8; " + script
    proc = _run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], timeout)
    return (proc.stdout or "").strip()


def is_admin() -> bool:
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


# ── ASUS WMI ─────────────────────────────────────────────────────────────────

_ASUS_READ = f"""
$o = @{{}}
try {{
  $w = Get-CimInstance -Namespace root/wmi -ClassName AsusAtkWmi_WMNB -ErrorAction Stop | Select-Object -First 1
  if (-not $w) {{ throw 'sin instancia' }}
  foreach ($p in @(@('cpu_fan',{DEV_CPU_FAN}),@('gpu_fan',{DEV_GPU_FAN}),@('policy',{DEV_THERMAL_POLICY}),@('boost',{DEV_FAN_BOOST}))) {{
    try {{ $o[$p[0]] = [int64](Invoke-CimMethod -InputObject $w -MethodName DSTS -Arguments @{{Device_ID=[uint32]$p[1]}} -ErrorAction Stop).device_status }} catch {{ }}
  }}
}} catch {{ $o.error = $_.Exception.Message }}
$o | ConvertTo-Json -Compress
"""


def _fan_rpm(status: Optional[int]) -> Optional[int]:
    # Bit 0x10000 = dispositivo presente; los 16 bits bajos = RPM / 100
    if status is None or status in (0, 0xFFFFFFFE) or not status & 0x10000:
        return None
    return (status & 0xFFFF) * 100


_fan_speed_pct: Optional[int] = None   # velocidad fija pedida por el usuario (curva personalizada)


_backend: Optional[str] = None


def _hw_backend() -> Optional[str]:
    """Hardware fijo, se detecta una vez: 'atk' (portátil ASUS), 'asus_board' (placa ASUS de escritorio) o None."""
    global _backend
    if _backend is None:
        if asus_atk.available():
            _backend = "atk"
        elif asus_board.present():
            _backend = "asus_board"
        else:
            _backend = ""
    return _backend or None


def fan_backend() -> Optional[str]:
    """Vía de control actual. 'lhm' depende de que LibreHardwareMonitor esté abierto, así que se mira cada vez."""
    backend = _hw_backend()
    if backend != "atk" and fan_control.available():
        return "lhm"
    return backend


def needs_admin() -> bool:
    """Sin LHM, la placa ASUS de escritorio solo acepta el perfil Q-Fan con administrador."""
    return fan_backend() == "asus_board" and not is_admin()


def read_asus() -> Dict[str, Any]:
    backend = fan_backend()
    # Portátil: driver ATKACPI (rápido, sin PowerShell y sin admin)
    if backend == "atk":
        try:
            fans = asus_atk.fan_rpm()
            return {"available": True, "cpu_fan_rpm": fans["cpu_rpm"], "gpu_fan_rpm": fans["gpu_rpm"],
                    "mode": _last_mode_set, "fan_speed_pct": _fan_speed_pct, "channel": "atk"}
        except OSError as e:
            logger.debug(f"[hardware] ATKACPI no disponible: {e}")
    if backend == "lhm":
        st = fan_control.status()
        fans = st["fans"] + [{}, {}]
        return {"available": True, "cpu_fan_rpm": fans[0].get("rpm"), "gpu_fan_rpm": fans[1].get("rpm"),
                "mode": st["mode"], "fan_speed_pct": st["min_pct"], "channel": "lhm",
                "labels": [f.get("name", "—") for f in fans[:2]], "fans": st["fans"]}
    if backend == "asus_board":
        labels = [asus_board.FAN_LABELS[0], asus_board.FAN_LABELS[1]]
        if not is_admin():
            return {"available": False, "reason": "sin_admin", "mode": power_mode.get_mode(), "labels": labels}
        try:
            mode = asus_board.current_mode()
        except Exception as e:
            return {"available": False, "reason": f"error: {e}", "mode": power_mode.get_mode(), "labels": labels}
        return {"available": True, "cpu_fan_rpm": None, "gpu_fan_rpm": None, "channel": "asus_board",
                "mode": mode, "fan_speed_pct": _fan_speed_pct if mode in ("manual", "fullspeed") else None,
                "labels": labels}
    if not is_admin():
        return {"available": False, "reason": "sin_asus", "mode": power_mode.get_mode()}
    try:
        raw = json.loads(_powershell(_ASUS_READ) or "{}")
    except Exception as e:
        return {"available": False, "reason": f"error: {e}", "mode": power_mode.get_mode()}
    if raw.get("error"):
        return {"available": False, "reason": "sin_asus", "mode": power_mode.get_mode()}
    mode = None
    for key in ("policy", "boost"):
        status = raw.get(key)
        if status and status & 0x10000:
            mode = MODE_NAMES.get(status & 0xFF)
            break
    return {
        "available": True,
        "cpu_fan_rpm": _fan_rpm(raw.get("cpu_fan")),
        "gpu_fan_rpm": _fan_rpm(raw.get("gpu_fan")),
        "mode": _last_mode_set or mode,
    }


_ADMIN_NOTE = ("Tu placa ASUS solo acepta el perfil Q-Fan con permiso de administrador: "
               "cierra Wilson, ábrelo con start_wilson.bat y acepta el aviso de Windows.")
_LHM_NOTE = ("Para mover los ventiladores en vivo abre LibreHardwareMonitor (como administrador, "
             "con Options → Remote Web Server activo).")


_NO_CURVES = ("Este equipo no deja fijar la velocidad de los ventiladores; "
              "solo puedo cambiar el modo térmico (silencioso, equilibrado o turbo).")


def _windows_mode(mode: str, why: str) -> Dict[str, Any]:
    """Último recurso, válido en cualquier PC: el modo de energía de Windows."""
    if power_mode.set_mode(mode):
        return {"success": True, "mode": mode, "fans": False,
                "summary": f"modo de energía de Windows en «{power_mode.NAMES[mode]}»", "note": why}
    return {"success": False, "error": why + " Tampoco pude cambiar el modo de energía de Windows "
            "(solo funciona con el plan de energía Equilibrado)."}


def set_asus_mode(mode: str) -> Dict[str, Any]:
    """Cambia el modo térmico (como Fn+F5 / Armoury Crate / Q-Fan de la BIOS)."""
    global _last_mode_set, _fan_speed_pct, _cpu_watts
    mode = mode.strip().lower()
    if mode not in MODES:
        return {"success": False, "error": f"Modo inválido. Opciones: {', '.join(MODES)}"}
    backend = fan_backend()
    if backend == "atk":
        try:
            if _cpu_watts is not None:
                # Repetir el mismo modo no devuelve los watts de fábrica; pasar por otro sí.
                asus_atk.set_mode("equilibrado" if mode != "equilibrado" else "silencioso")
            if asus_atk.set_mode(mode):
                _last_mode_set = mode
                _fan_speed_pct = None  # cambiar de modo restablece la curva de fábrica
                _cpu_watts = None      # ...y los límites de potencia del CPU
                return {"success": True, "mode": mode, "fans": True, "summary": f"ventiladores en {mode.capitalize()}"}
            return {"success": False, "error": "El firmware no aceptó el cambio de modo."}
        except OSError as e:
            logger.debug(f"[hardware] ATKACPI: {e}; pruebo por WMI")
    if backend == "lhm":
        if not fan_control.set_mode(mode):
            return _windows_mode(mode, "LibreHardwareMonitor no aceptó la orden para los ventiladores.")
        _last_mode_set, _fan_speed_pct = mode, None
        power_mode.set_mode(mode)
        how = "curva automática de la BIOS" if mode == "equilibrado" else "curva de Wilson"
        return {"success": True, "mode": mode, "fans": True, "summary": f"ventiladores en {mode.capitalize()} ({how})"}
    if backend == "asus_board":
        if not is_admin():
            return _windows_mode(mode, _ADMIN_NOTE + " " + _LHM_NOTE)
        try:
            asus_board.restore_curves()
            ok = asus_board.set_mode(mode)
        except Exception as e:
            logger.warning(f"[hardware] Q-Fan: {e}")
            ok = False
        res = _windows_mode(mode, ("Perfil Q-Fan guardado en la BIOS: tu placa lo aplica al reiniciar el PC. "
                                   if ok else "La placa no aceptó el perfil Q-Fan. ") + _LHM_NOTE)
        if ok:
            _last_mode_set, _fan_speed_pct = mode, None
            res.update(success=True, mode=mode)
        return res
    if not is_admin():
        return _windows_mode(mode, "Este equipo no deja mover los ventiladores desde Windows.")
    value = MODES[mode]
    tried = [_devs(dev, value) for dev in (DEV_THERMAL_POLICY, DEV_FAN_BOOST)]
    if any(t.get("result") == 1 for t in tried):
        _last_mode_set = mode
        return {"success": True, "mode": mode, "fans": True, "summary": f"ventiladores en {mode.capitalize()}"}
    logger.warning(f"[hardware] Cambio de modo rechazado: {tried}")
    return _windows_mode(mode, "Este equipo no deja mover los ventiladores desde Windows.")


UNSUPPORTED = (0xFFFFFFFE, 0xFFFFFFFF)

# DSTS/DEVS con captura de errores. En este TUF la consulta (DSTS) de algunos
# dispositivos lanza error aunque la orden (DEVS) sí exista, como hace G-Helper:
# solo se descarta un dispositivo si DSTS responde explícitamente "no soportado".
_PS_DEVS = """
$w = Get-CimInstance -Namespace root/wmi -ClassName AsusAtkWmi_WMNB | Select-Object -First 1
$o = @{{dev=('0x{{0:X8}}' -f {dev})}}
try {{ $o.status = [int64](Invoke-CimMethod -InputObject $w -MethodName DSTS -Arguments @{{Device_ID=[uint32]{dev}}} -ErrorAction Stop).device_status }}
catch {{ $o.status_error = $_.Exception.Message }}
if ($o.status -ne 4294967294 -and $o.status -ne 4294967295) {{
  try {{
    $res = Invoke-CimMethod -InputObject $w -MethodName DEVS -Arguments @{{Device_ID=[uint32]{dev}; Control_status=[uint32]{value}}} -ErrorAction Stop
    $o.result = if ($res.result -ne $null) {{ [int64]$res.result }} else {{ $null }}
  }} catch {{ $o.devs_error = $_.Exception.Message }}
}} else {{ $o.skipped = 'no soportado' }}
$o | ConvertTo-Json -Compress
"""


def _devs(device: int, value: int) -> Dict[str, Any]:
    try:
        return json.loads(_powershell(_PS_DEVS.format(dev=device, value=value)) or "{}")
    except Exception as e:
        return {"dev": hex(device), "error": str(e)}


def asus_set(device: int, value: int) -> Dict[str, Any]:
    """DEVS genérico. El firmware devuelve 1 si aceptó el valor."""
    if _hw_backend() == "asus_board":
        return {"success": False, "error": "Esa función es de portátiles ASUS; este equipo es de escritorio."}
    try:
        if asus_atk.devs(device, value) == 1:
            return {"success": True}
        return {"success": False, "error": "El firmware no aceptó el valor."}
    except OSError as e:
        logger.debug(f"[hardware] ATKACPI: {e}; pruebo por WMI")
    if not is_admin():
        return {"success": False, "error": "sin_admin",
                "note": "Hace falta abrir Wilson con start_wilson.bat (administrador)."}
    res = _devs(device, value)
    if res.get("skipped"):
        return {"success": False, "error": "Este equipo no tiene esa función por WMI."}
    if res.get("result") != 1:
        logger.warning(f"[hardware] DEVS {hex(device)}={value} rechazado: {res}")
        return {"success": False, "error": "El firmware no aceptó el valor.", "debug": res}
    return {"success": True}


_battery_limit: Optional[int] = None


def set_battery_limit(percent: int) -> Dict[str, Any]:
    global _battery_limit
    percent = max(40, min(100, int(percent)))
    res = asus_set(DEV_BATTERY_LIMIT, percent)
    if res.get("success"):
        _battery_limit = percent
        res["battery_limit"] = percent
    return res


# ── Gráfica (GPU Eco), potencia del CPU y RGB del teclado ────────────────────

_cpu_watts: Optional[int] = None
# Ryzen 5 7535HS: 35 W nominal, hasta 54 W. Intel H de 12.ª gen (FX507): 45 W base, se queda ahí por seguridad.
# shortcut: solo distingue AMD/Intel, revisar si llega otro modelo con CPU de otra potencia.
CPU_WATTS_RANGE = (15, 45) if "Intel" in platform.processor() else (15, 54)
_GPU_PROC = re.compile(r"^\|\s+\d+\s+\S+\s+\S+\s+(\d+)\s+(C\+G|C|G)\s+(.+?)\s+\S+\s*\|$")
# Procesos que siempre tocan la RTX pero no se cuelgan si se apaga
_GPU_HARMLESS = {"explorer.exe", "dwm.exe", "searchhost.exe", "startmenuexperiencehost.exe",
                 "shellexperiencehost.exe", "textinputhost.exe", "nvcontainer.exe", "nvidia overlay.exe",
                 "nvidia share.exe", "nvdisplay.container.exe", "widgets.exe", "phoneexperiencehost.exe"}


def gpu_apps() -> List[Dict[str, Any]]:
    """Programas usando la RTX (según nvidia-smi). Vacío si está apagada o sin procesos."""
    try:
        out = _run(["nvidia-smi"], timeout=8).stdout or ""
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return []
    apps = []
    for line in out.splitlines():
        m = _GPU_PROC.match(line.strip())
        if m:
            name = m.group(3).replace("/", "\\").split("\\")[-1].strip()
            if name.lower() not in _GPU_HARMLESS:
                apps.append({"pid": int(m.group(1)), "name": name})
    return apps


def gpu_state() -> Dict[str, Any]:
    try:
        return {"success": True, "eco": asus_atk.gpu_eco()}
    except OSError as e:
        return {"success": False, "error": str(e)}


def set_gpu_eco(on: bool, force: bool = False) -> Dict[str, Any]:
    """Apaga (Eco) o enciende la RTX. Si hay programas usándola y no se fuerza, no la apaga."""
    try:
        if asus_atk.gpu_eco() == on:
            return {"success": True, "eco": on, "note": "Ya estaba así."}
        if on and not force:
            busy = gpu_apps()
            if busy:
                return {"success": False, "error": "gpu_ocupada", "apps": busy,
                        "note": "Estos programas usan la RTX; si la apago se pueden cerrar. Ciérralos primero."}
        if asus_atk.set_gpu_eco(on):
            return {"success": True, "eco": on}
        return {"success": False, "error": "El firmware no aceptó el cambio de GPU."}
    except OSError as e:
        return {"success": False, "error": str(e)}


def set_cpu_watts(watts: int) -> Dict[str, Any]:
    """Límite de potencia del CPU. 0 = volver a los de fábrica del modo actual."""
    global _cpu_watts
    if not watts:
        if _cpu_watts is None:
            return {"success": True, "cpu_watts": None, "note": "Ya estaba en automático."}
        res = set_asus_mode(_last_mode_set or "equilibrado")
        res["cpu_watts"] = None
        return res
    lo, hi = CPU_WATTS_RANGE
    watts = max(lo, min(hi, int(watts)))
    try:
        if asus_atk.set_cpu_watts(watts):
            _cpu_watts = watts
            return {"success": True, "cpu_watts": watts,
                    "note": "Cambiar el modo de ventiladores devuelve los watts de fábrica."}
        return {"success": False, "error": "El firmware no aceptó el límite."}
    except OSError as e:
        return {"success": False, "error": str(e)}


_COLORS = {"rojo": "ff0000", "verde": "00ff00", "azul": "0000ff", "blanco": "ffffff", "morado": "8000ff",
           "violeta": "8000ff", "rosa": "ff1493", "amarillo": "ffd000", "naranja": "ff5000",
           "cian": "00ffff", "celeste": "00b4ff", "turquesa": "00e0b0", "dorado": "ffa000"}


def set_keyboard_color(color: str, effect: str = "fijo", speed: str = "media") -> Dict[str, Any]:
    c = (color or "").strip().lower().lstrip("#")
    c = _COLORS.get(c, c)
    if not re.fullmatch(r"[0-9a-f]{6}", c):
        return {"success": False, "error": f"Color no válido. Usa un nombre ({', '.join(_COLORS)}) o un hex como #00ffaa."}
    effect = effect if effect in asus_atk.RGB_EFFECTS else "fijo"
    speed = speed if speed in asus_atk.RGB_SPEEDS else "media"
    r, g, b = (int(c[i:i + 2], 16) for i in (0, 2, 4))
    try:
        if asus_atk.set_keyboard_rgb(r, g, b, effect, speed):
            return {"success": True, "color": "#" + c, "effect": effect, "speed": speed}
        return {"success": False, "error": "El firmware no aceptó el color."}
    except OSError as e:
        return {"success": False, "error": str(e)}


def set_keyboard_light(level: int) -> Dict[str, Any]:
    level = max(0, min(3, int(level)))
    res = asus_set(DEV_KB_BRIGHTNESS, 0x80 | level)
    if res.get("success"):
        res["keyboard_level"] = level
    return res


def set_fan_speed(percent: int) -> Dict[str, Any]:
    """Velocidad mínima fija de los ventiladores (curva personalizada). Nunca baja de la
    curva de fábrica del modo actual, así que pedir poco no puede recalentar el equipo."""
    global _fan_speed_pct
    percent = max(0, min(100, int(percent)))
    backend = fan_backend()
    if backend == "lhm":
        ok = fan_control.set_min_speed(percent)
        if ok:
            _fan_speed_pct = percent
        return {"success": ok, "fan_speed_pct": percent,
                "note": "Es un mínimo: con calor la curva de seguridad sube más (100 % a 85 °C)."}
    if backend == "asus_board":
        if not is_admin():
            return {"success": False, "error": "sin_admin", "note": _ADMIN_NOTE + " " + _LHM_NOTE}
        try:
            applied = asus_board.set_min_speed(percent)
        except Exception as e:
            return {"success": False, "error": f"No pude escribir la curva: {e}"}
        if applied["ok"]:
            _fan_speed_pct = percent
        return {"success": applied["ok"], "fan_speed_pct": percent, **applied, "fans": False,
                "note": "Curva guardada en la BIOS: tu placa la aplica al reiniciar el PC. " + _LHM_NOTE}
    if backend != "atk":
        return {"success": False, "error": "Este equipo no deja fijar la velocidad de los ventiladores desde Windows."}
    if not asus_atk.curves_supported():
        return {"success": False, "error": _NO_CURVES}
    base = _last_mode_set or "equilibrado"
    try:
        applied = asus_atk.set_flat_speed(percent, base)
    except OSError as e:
        return {"success": False, "error": f"No pude escribir la curva: {e}"}
    ok = all(v["ok"] for v in applied.values())
    if ok:
        _fan_speed_pct = percent
    return {"success": ok, "fan_speed_pct": percent, "base_mode": base, "curves": applied,
            "note": "En temperaturas altas el firmware puede subir más si su curva de fábrica lo pide."}


def reset_fan_curve() -> Dict[str, Any]:
    """Vuelve a la curva de fábrica reaplicando el modo actual."""
    res = set_asus_mode(_last_mode_set or "equilibrado")
    if res.get("success"):
        res["note"] = "Curva de fábrica restaurada."
    return res


def fan_curves() -> Dict[str, Any]:
    try:
        if fan_backend() == "lhm":
            return {"success": True, "curves": fan_control.curves(), "custom_pct": _fan_speed_pct,
                    "note": "Temperatura (°C) → velocidad (%), según la más alta entre CPU y GPU."}
        if fan_backend() == "asus_board":
            if not is_admin():
                return {"success": False, "error": "sin_admin", "note": _ADMIN_NOTE}
            return {"success": True, "curves": {"manual": asus_board.manual_curves()}, "custom_pct": _fan_speed_pct}
        if not asus_atk.curves_supported():
            return {"success": False, "error": _NO_CURVES}
        return {"success": True, "curves": asus_atk.all_curves(), "custom_pct": _fan_speed_pct}
    except OSError as e:
        return {"success": False, "error": str(e)}


_machine: Optional[str] = None


def describe_machine() -> str:
    """Placa / modelo, procesador y vía de control, para el contexto del LLM. El modelo se lee una vez."""
    global _machine
    if _machine is None:
        # Separador ASCII: PowerShell escribe en la página de códigos de la consola, no en UTF-8
        raw = _powershell("$b = Get-CimInstance Win32_BaseBoard; $s = Get-CimInstance Win32_ComputerSystem; "
                          "$c = Get-CimInstance Win32_Processor | Select-Object -First 1; "
                          "'{0} {1}|{2} {3}|{4}' -f $b.Manufacturer, $b.Product, $s.Manufacturer, $s.Model, $c.Name.Trim()")
        board, system, cpu = (raw.split("|") + ["", "", ""])[:3]
        _machine = " · ".join(x for x in (board.strip() and f"Placa {board.strip()}",
                                          system.strip() and f"Equipo {system.strip()}", cpu.strip()) if x)
    channel = {
        "atk": "portátil ASUS: modos, curvas, tope de batería y luz del teclado por el driver ATKACPI (sin admin)",
        "lhm": "ventiladores de la placa en vivo con curvas de Wilson a través de LibreHardwareMonitor, "
               "más el modo de energía de Windows; no hay tope de batería ni luz de teclado",
        "asus_board": "placa ASUS de escritorio SIN LibreHardwareMonitor: el perfil Q-Fan solo se guarda en la BIOS "
                      "y se aplica al reiniciar; en vivo solo cambia el modo de energía de Windows",
        None: "sin control de ventiladores desde Windows: los modos cambian el modo de energía de Windows",
    }[fan_backend()]
    return f"{_machine or 'Equipo sin identificar'}. Control: {channel}."


def asus_diagnostics() -> Dict[str, Any]:
    """Solo lectura: estado crudo (DSTS) de los dispositivos ASUS conocidos, con el error si falla."""
    if fan_backend() == "asus_board":
        if not is_admin():
            return {"admin": False, "backend": "asus_board"}
        try:
            return {"admin": True, "backend": "asus_board", "fans": asus_board.read_fans(fresh=True)}
        except OSError as e:
            return {"admin": True, "backend": "asus_board", "error": str(e)}
    if not is_admin():
        return {"admin": False}
    ids = [0x00120075, 0x00110018, 0x00110019, 0x00120057, 0x00050021, 0x00110013, 0x00110014,
           0x00110024, 0x00110025, 0x00110031, 0x00120096, 0x00120097, 0x00120098]
    script = ("$w = Get-CimInstance -Namespace root/wmi -ClassName AsusAtkWmi_WMNB | Select-Object -First 1; $o = @{}; "
              f"foreach ($id in @({','.join(str(i) for i in ids)})) {{ $k = '{{0:X8}}' -f $id; "
              "try { $v = (Invoke-CimMethod -InputObject $w -MethodName DSTS -Arguments @{Device_ID=[uint32]$id} -ErrorAction Stop).device_status; "
              "$o[$k] = if ($v -ne $null) { '{0:X8}' -f [int64]$v } else { 'null' } } "
              "catch { $o[$k] = 'error: ' + $_.Exception.Message.Trim() } }; "
              "$o | ConvertTo-Json -Compress")
    try:
        return {"admin": True, "dsts": json.loads(_powershell(script) or "{}")}
    except Exception as e:
        return {"admin": True, "error": str(e)}


# ── Otros sensores ───────────────────────────────────────────────────────────

def read_acpi_zones() -> List[Dict[str, Any]]:
    out = _powershell(
        "Get-CimInstance Win32_PerfFormattedData_Counters_ThermalZoneInformation | "
        "Select-Object Name, HighPrecisionTemperature | ConvertTo-Json -Compress"
    )
    try:
        data = json.loads(out or "[]")
    except json.JSONDecodeError:
        return []
    if isinstance(data, dict):
        data = [data]
    zones = []
    for z in data:
        kelvin10 = z.get("HighPrecisionTemperature") or 0
        if kelvin10 > 2731:  # 0 °C
            zones.append({"name": z.get("Name"), "c": round(kelvin10 / 10 - 273.15, 1)})
    return zones


def read_nvidia() -> Optional[Dict[str, Any]]:
    try:
        proc = _run(["nvidia-smi", "--query-gpu=name,temperature.gpu,utilization.gpu,power.draw",
                     "--format=csv,noheader,nounits"], timeout=8)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    line = (proc.stdout or "").strip().splitlines()
    if proc.returncode != 0 or not line:
        return None
    name, temp, util, power = [p.strip() for p in line[0].split(",")]

    def num(v):
        try:
            return float(v)
        except ValueError:
            return None
    watts = num(power)
    if watts is not None and watts > 200:  # nvidia-smi a veces da lecturas basura en portátiles
        watts = None
    return {"name": name, "c": num(temp), "load": num(util), "watts": watts}


def read_lhm() -> Optional[Dict[str, Any]]:
    """Temperaturas de LibreHardwareMonitor si su servidor web está activo."""
    import urllib.request
    global _lhm_down_until
    if time.time() < _lhm_down_until:
        return None
    try:
        with urllib.request.urlopen(LHM_URL, timeout=1.5) as resp:
            tree = json.load(resp)
    except Exception:
        _lhm_down_until = time.time() + 60
        return None
    cpu_temps, fans = [], []

    def walk(node, hw=""):
        text = node.get("Text", "")
        hw = text if node.get("ImageURL", "").endswith(("cpu.png", "nvidia.png", "ati.png", "mainboard.png")) else hw
        value = node.get("Value", "")
        m = re.match(r"([\d.,]+)", value or "")
        is_temp = node.get("Type") == "Temperature" or "°C" in (value or "")
        # El SensorId (/intelcpu/…, /amdcpu/…) identifica el CPU aunque el ícono del nodo no lo haga
        is_cpu = (re.match(r"/(intel|amd)cpu/", node.get("SensorId") or "")
                  or "cpu" in hw.lower() or "ryzen" in hw.lower() or "Tctl" in text)
        if m and is_temp and is_cpu and "Distance" not in text:  # "Distance to TjMax" es margen, no temperatura
            cpu_temps.append((text, float(m.group(1).replace(",", "."))))
        if m and node.get("Type") == "Fan":
            fans.append({"name": text, "rpm": float(m.group(1).replace(",", "."))})
        for child in node.get("Children", []):
            walk(child, hw)
    walk(tree)
    if not cpu_temps:
        return None
    preferred = [t for n, t in cpu_temps if "Tctl" in n or "Package" in n]
    return {"cpu_c": max(preferred or [t for _, t in cpu_temps]), "fans": fans}


_cpu_last = {"t": 0.0, "busy": 0.0, "total": 0.0, "val": 0.0}


def _cpu_load() -> float:
    """Carga promedio desde la lectura anterior, con referencia propia: el monitor y la
    página leen casi a la vez y psutil.cpu_percent(None) comparte una sola referencia
    global, así que la segunda lectura salía en 0 %."""
    t = psutil.cpu_times()
    total = sum(t)
    busy = total - t.idle
    now = time.time()
    last = _cpu_last
    if not last["t"]:
        time.sleep(0.5)
        last.update(t=now, busy=busy, total=total)
        return _cpu_load()
    if now - last["t"] < 1.0:
        return last["val"]
    dt = total - last["total"]
    val = round(max(0.0, min(100.0, (busy - last["busy"]) / dt * 100)), 1) if dt > 0 else last["val"]
    last.update(t=now, busy=busy, total=total, val=val)
    return val


def read_system() -> Dict[str, Any]:
    battery = psutil.sensors_battery()
    return {
        # Promedio desde la lectura anterior: medir 0.5 s aquí coincidía con el arranque
        # de PowerShell/nvidia-smi de la propia lectura e inflaba la carga.
        "cpu_load": _cpu_load(),
        "ram_pct": psutil.virtual_memory().percent,
        "battery": None if not battery else {
            "pct": round(battery.percent), "plugged": battery.power_plugged},
    }


def top_processes(limit: int = 5) -> List[Dict[str, Any]]:
    procs = list(psutil.process_iter(["pid", "name"]))
    for p in procs:
        try:
            p.cpu_percent(None)
        except psutil.Error:
            pass
    time.sleep(1.0)
    cores = psutil.cpu_count() or 1
    rows = []
    for p in procs:
        try:
            cpu = p.cpu_percent(None) / cores
            name = p.info["name"] or "?"
            if p.pid in (0, 4) or name.lower() in ("system idle process", "idle"):
                continue
            rows.append({"proc": p, "pid": p.pid, "name": name, "cpu_pct": round(cpu, 1)})
        except psutil.Error:
            continue
    rows.sort(key=lambda r: r["cpu_pct"], reverse=True)
    top = rows[:limit]
    for r in top:
        try:
            r["ram_mb"] = round(r["proc"].memory_info().rss / 2**20)
        except psutil.Error:
            r["ram_mb"] = None
        del r["proc"]
    return top


# ── Límite del procesador (powercfg, sin admin) ──────────────────────────────

def get_cpu_limit() -> Optional[int]:
    out = _run(["powercfg", "/query", "scheme_current", "sub_processor", "PROCTHROTTLEMAX"]).stdout or ""
    values = re.findall(r"0x([0-9a-fA-F]{8})", out)
    return int(values[-2], 16) if len(values) >= 2 else None   # índice AC (enchufado)


def set_cpu_limit(percent: int) -> Dict[str, Any]:
    percent = max(50, min(100, int(percent)))
    for flag in ("/setacvalueindex", "/setdcvalueindex"):
        proc = _run(["powercfg", flag, "scheme_current", "sub_processor", "PROCTHROTTLEMAX", str(percent)])
        if proc.returncode != 0:
            return {"success": False, "error": (proc.stdout + proc.stderr).strip()}
    _run(["powercfg", "/setactive", "scheme_current"])
    return {"success": True, "cpu_max_pct": percent, "turbo_boost": percent >= 100}


# ── Lectura completa + diagnóstico ───────────────────────────────────────────

def _level(temp: Optional[float], limits) -> int:
    if temp is None:
        return 0
    return sum(temp >= x for x in limits)


def snapshot(with_processes: bool = False) -> Dict[str, Any]:
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=6) as pool:
        jobs = {name: pool.submit(fn) for name, fn in (
            ("lhm", read_lhm), ("zones", read_acpi_zones), ("gpu", read_nvidia),
            ("asus", read_asus), ("system", read_system), ("limit", get_cpu_limit))}
        procs = pool.submit(top_processes) if with_processes else None
        lhm, zones, gpu, asus, system, cpu_limit = (jobs[k].result() for k in
                                                    ("lhm", "zones", "gpu", "asus", "system", "limit"))

    if lhm:
        cpu_c, cpu_src = lhm["cpu_c"], "CPU (LibreHardwareMonitor)"
    elif zones:
        cpu_c, cpu_src = max(z["c"] for z in zones), "zona térmica ACPI (aprox. CPU)"
    else:
        cpu_c, cpu_src = None, None

    cpu_lvl, gpu_lvl = _level(cpu_c, CPU_LIMITS), _level(gpu and gpu["c"], GPU_LIMITS)
    level = max(cpu_lvl, gpu_lvl)
    data = {
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "level": LEVELS[level],
        "cpu": {"c": cpu_c, "source": cpu_src, "load": system["cpu_load"], "level": LEVELS[cpu_lvl]},
        "gpu": gpu and {**gpu, "level": LEVELS[gpu_lvl]},
        "fans": {
            "cpu_rpm": asus.get("cpu_fan_rpm"), "gpu_rpm": asus.get("gpu_fan_rpm"),
            "mode": asus.get("mode"), "control": asus["available"], "speed_pct": asus.get("fan_speed_pct"),
            "labels": asus.get("labels") or ["CPU", "GPU"],
            "note": None if asus["available"] else {
                "sin_admin": "Placa de escritorio: para mover los ventiladores en vivo abre LibreHardwareMonitor "
                             "(como administrador, con Remote Web Server activo). Mientras tanto los modos "
                             "cambian el modo de energía de Windows.",
                "sin_asus": "Este equipo no deja mover los ventiladores desde Windows; los modos cambian "
                            "el modo de energía de Windows.",
            }.get(asus.get("reason"), f"Control de ventiladores no disponible ({asus.get('reason')})."),
        },
        "cpu_max_pct": cpu_limit,
        "ram_pct": system["ram_pct"],
        "battery": system["battery"],
        "battery_limit": _battery_limit,
    }
    if procs:
        data["top_processes"] = procs.result()
    data["advice"] = advice(data)
    return data


def advice(d: Dict[str, Any]) -> List[str]:
    tips = []
    level = LEVELS.index(d["level"])
    if level == 0:
        return ["Temperaturas normales; no hace falta hacer nada."]
    if d["fans"]["mode"] != "turbo":
        tips.append("Poner el modo Turbo (set_fan_mode).")
    if (d.get("cpu_max_pct") or 100) >= 100 and LEVELS.index(d["cpu"]["level"]) >= 1:
        tips.append("Limitar el CPU al 99% para apagar el turbo boost (set_cpu_limit 99).")
    if d.get("battery") and d["battery"]["plugged"] and level >= 2:
        tips.append("Si está jugando o renderizando, bajar FPS / calidad o activar V-Sync.")
    tips.append("Revisar qué procesos consumen más CPU (list_heavy_processes).")
    if level >= 2:
        tips.append("Portátil: elevar la parte trasera o usar base refrigerante. Escritorio: revisar que el gabinete respire.")
        tips.append("Si pasa a menudo con poca carga: limpiar el polvo de los ventiladores y revisar la pasta térmica.")
    return tips


async def snapshot_async(with_processes: bool = False) -> Dict[str, Any]:
    return await asyncio.to_thread(snapshot, with_processes)
