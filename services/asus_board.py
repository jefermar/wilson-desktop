"""
services/asus_board.py — Ventiladores de placas base ASUS de escritorio (Q-Fan por WMI).

Las placas ASUS de escritorio (PRIME, TUF GAMING, ROG STRIX…) traen en la BIOS la
clase WMI root/wmi:ASUSManagement (dispositivo ACPI PNP0C14 «AsusMbSwInterface»).
GetFanPolicy / SetFanPolicy leen y cambian el perfil Q-Fan en vivo, sin AI Suite ni
Armoury Crate. Windows solo deja usar esa clase con permisos de administrador.

Verificado en una PRIME H510M-E (2026-10-28):
  - FanType 0 = ventilador del CPU, 1 = chasis; desde ahí ErrorCode 3 (no existe).
  - Perfiles: STANDARD, SILENT, TURBO, FULLSPEED, MANUAL (otro nombre → ErrorCode 2).
  - SetFanPolicy pide también Mode (PWM / DC), LowLimit (RPM mínimas) y Source
    (sensor que sigue): se reenvían los que ya tiene cada ventilador.
  - Get/SetManualFanCurve(FanType, Mode): curva MANUAL de 3 puntos (°C / % de duty).
"""

import json
import logging
import subprocess
import time
from typing import Any, Dict, List, Optional

logger = logging.getLogger("lyra.asus_board")

PROFILES = {"silencioso": "SILENT", "equilibrado": "STANDARD", "turbo": "TURBO"}
MODE_NAMES = {v: k for k, v in PROFILES.items()}
FAN_LABELS = {0: "CPU", 1: "Chasis"}
_MAX_FANS = 8

_present: Optional[bool] = None
_cache: Dict[str, Any] = {"t": 0.0, "fans": None}
_CACHE_SEC = 60  # el perfil solo cambia desde Wilson o la BIOS; no hace falta leerlo cada 4 s
_original_curves: Dict[int, Dict[str, int]] = {}  # curva MANUAL del usuario, para devolverla al restaurar

_PS_HEAD = "$w = Get-CimInstance -Namespace root/wmi -ClassName ASUSManagement -ErrorAction Stop | Select-Object -First 1\n"

_PS_READ = _PS_HEAD + f"""
$fans = @()
foreach ($t in 0..{_MAX_FANS - 1}) {{
  $p = Invoke-CimMethod -InputObject $w -MethodName GetFanPolicy -Arguments @{{FanType=[byte]$t}}
  if ($p.ErrorCode -ne 0) {{ break }}
  $fans += @{{fan=$t; mode=$p.Mode; profile=$p.Profile; source=$p.Source; low=[int]$p.LowLimit}}
}}
ConvertTo-Json -Compress -InputObject @($fans)
"""

_PS_SET = _PS_HEAD + """
$fans = ConvertFrom-Json '{fans}'
$out = @()
foreach ($f in $fans) {{
  $a = @{{FanType=[byte]$f.fan; Mode=[string]$f.mode; Profile='{profile}'; LowLimit=[uint32]$f.low}}
  if ($f.source) {{ $a.Source = [string]$f.source }}
  $out += [int](Invoke-CimMethod -InputObject $w -MethodName SetFanPolicy -Arguments $a).ErrorCode
}}
ConvertTo-Json -Compress -InputObject @($out)
"""

_PS_GET_CURVE = _PS_HEAD + """
$c = Invoke-CimMethod -InputObject $w -MethodName GetManualFanCurve -Arguments @{{FanType=[byte]{fan}; Mode='{mode}'}}
@{{err=[int]$c.ErrorCode; low_t=[int]$c.LowTemp; low_d=[int]$c.LowDuty; mid_t=[int]$c.MidTemp;
   mid_d=[int]$c.MidDuty; high_t=[int]$c.HighTemp; high_d=[int]$c.HighDuty}} | ConvertTo-Json -Compress
"""

_PS_SET_CURVE = _PS_HEAD + """
$a = @{{FanType=[byte]{fan}; Mode='{mode}'; LowTemp=[byte]{low_t}; LowDuty=[byte]{low_d};
       MidTemp=[byte]{mid_t}; MidDuty=[byte]{mid_d}; HighTemp=[byte]{high_t}; HighDuty=[byte]{high_d}}}
[int](Invoke-CimMethod -InputObject $w -MethodName SetManualFanCurve -Arguments $a).ErrorCode
"""


def _ps(script: str) -> Any:
    proc = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                          capture_output=True, text=True, timeout=20, encoding="utf-8", errors="replace",
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if proc.returncode != 0 or not proc.stdout.strip():
        raise OSError((proc.stderr or "sin respuesta de ASUSManagement").strip().splitlines()[0])
    return json.loads(proc.stdout)


def present() -> bool:
    """¿La placa tiene la interfaz WMI de ASUS? Se ve sin administrador (solo usarla lo pide)."""
    global _present
    if _present is None:
        try:
            out = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                 "(Get-CimInstance Win32_PnPEntity -Filter \"PNPDeviceID LIKE 'ACPI\\\\PNP0C14\\\\%'\").PNPDeviceID"],
                capture_output=True, text=True, timeout=20, encoding="utf-8", errors="replace",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
            _present = "ASUSMBSWINTERFACE" in out.upper()
        except Exception as e:
            logger.debug(f"[asus_board] {e}")
            _present = False
    return _present


def read_fans(fresh: bool = False) -> List[Dict[str, Any]]:
    if fresh or _cache["fans"] is None or time.time() - _cache["t"] > _CACHE_SEC:
        _cache.update(t=time.time(), fans=_ps(_PS_READ))
    return _cache["fans"]


def current_mode() -> Optional[str]:
    """silencioso / equilibrado / turbo, 'manual' si hay curva propia, o el perfil tal cual."""
    profiles = {f["profile"] for f in read_fans()}
    if len(profiles) != 1:
        return None
    profile = profiles.pop()
    return MODE_NAMES.get(profile, (profile or "").lower() or None)


def _set_profile(profile: str) -> bool:
    fans = read_fans(fresh=True)
    payload = json.dumps(fans).replace("'", "''")
    errors = _ps(_PS_SET.format(fans=payload, profile=profile))
    _cache["fans"] = None
    if any(errors):
        logger.warning(f"[asus_board] SetFanPolicy {profile} devolvió {errors}")
    return not any(errors)


def set_mode(mode: str) -> bool:
    return _set_profile(PROFILES[mode])


def _curve(fan: int, mode: str) -> Dict[str, int]:
    c = _ps(_PS_GET_CURVE.format(fan=fan, mode=mode))
    if c.pop("err"):
        raise OSError(f"GetManualFanCurve falló en el ventilador {fan}")
    return c


def manual_curves() -> Dict[str, Dict[str, int]]:
    return {FAN_LABELS.get(f["fan"], f"Ventilador {f['fan']}"): _curve(f["fan"], f["mode"]) for f in read_fans()}


def set_min_speed(percent: int) -> Dict[str, Any]:
    """Curva MANUAL con la velocidad pedida, sin bajar de la curva que ya tenía la BIOS
    en ningún punto. Al 100 % usa el perfil FULLSPEED de la propia placa."""
    if percent >= 100:
        return {"ok": _set_profile("FULLSPEED"), "profile": "FULLSPEED"}
    applied = {}
    for f in read_fans(fresh=True):
        base = _original_curves.setdefault(f["fan"], _curve(f["fan"], f["mode"]))
        curve = {**base, **{k: max(percent, base[k]) for k in ("low_d", "mid_d", "high_d")}}
        err = _ps(_PS_SET_CURVE.format(fan=f["fan"], mode=f["mode"], **curve))
        applied[FAN_LABELS.get(f["fan"], f"Ventilador {f['fan']}")] = {"ok": err == 0, **curve}
    ok = all(v["ok"] for v in applied.values()) and _set_profile("MANUAL")
    return {"ok": ok, "profile": "MANUAL", "curves": applied}


def restore_curves() -> None:
    """Devuelve la curva MANUAL que tenía el usuario antes de que Wilson la tocara."""
    for f in read_fans(fresh=True):
        base = _original_curves.pop(f["fan"], None)
        if base:
            _ps(_PS_SET_CURVE.format(fan=f["fan"], mode=f["mode"], **base))
