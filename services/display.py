"""
services/display.py — Frecuencia de la pantalla interna (60 / 144 Hz), sin admin.

Bajar a 60 Hz con batería ahorra bastante energía; Wilson lo hace solo si el modo
automático está activo (tools/wilson.py → _power_upkeep).
"""

import ctypes
import logging
from ctypes import wintypes
from typing import Any, Dict, List

logger = logging.getLogger("lyra.display")

ENUM_CURRENT = -1
DM_DISPLAYFREQUENCY = 0x400000
CDS_UPDATEREGISTRY = 0x1
DISP_CHANGE_SUCCESSFUL = 0


class DEVMODE(ctypes.Structure):
    _fields_ = [("dmDeviceName", wintypes.WCHAR * 32), ("dmSpecVersion", wintypes.WORD),
                ("dmDriverVersion", wintypes.WORD), ("dmSize", wintypes.WORD),
                ("dmDriverExtra", wintypes.WORD), ("dmFields", wintypes.DWORD),
                ("dmPositionX", ctypes.c_long), ("dmPositionY", ctypes.c_long),
                ("dmDisplayOrientation", wintypes.DWORD), ("dmDisplayFixedOutput", wintypes.DWORD),
                ("dmColor", ctypes.c_short), ("dmDuplex", ctypes.c_short), ("dmYResolution", ctypes.c_short),
                ("dmTTOption", ctypes.c_short), ("dmCollate", ctypes.c_short),
                ("dmFormName", wintypes.WCHAR * 32), ("dmLogPixels", wintypes.WORD),
                ("dmBitsPerPel", wintypes.DWORD), ("dmPelsWidth", wintypes.DWORD),
                ("dmPelsHeight", wintypes.DWORD), ("dmDisplayFlags", wintypes.DWORD),
                ("dmDisplayFrequency", wintypes.DWORD), ("dmICMMethod", wintypes.DWORD),
                ("dmICMIntent", wintypes.DWORD), ("dmMediaType", wintypes.DWORD),
                ("dmDitherType", wintypes.DWORD), ("dmReserved1", wintypes.DWORD),
                ("dmReserved2", wintypes.DWORD), ("dmPanningWidth", wintypes.DWORD),
                ("dmPanningHeight", wintypes.DWORD)]


_user32 = ctypes.windll.user32


def _mode(index: int) -> DEVMODE:
    dm = DEVMODE()
    dm.dmSize = ctypes.sizeof(DEVMODE)
    return dm if _user32.EnumDisplaySettingsW(None, index, ctypes.byref(dm)) else None


def status() -> Dict[str, Any]:
    cur = _mode(ENUM_CURRENT)
    if not cur:
        return {"success": False, "error": "No pude leer la pantalla."}
    rates: List[int] = sorted({m.dmDisplayFrequency for i in range(512)
                               if (m := _mode(i)) and m.dmPelsWidth == cur.dmPelsWidth
                               and m.dmPelsHeight == cur.dmPelsHeight})
    return {"success": True, "hz": cur.dmDisplayFrequency, "available": rates,
            "resolution": f"{cur.dmPelsWidth}x{cur.dmPelsHeight}"}


def set_hz(hz: int) -> Dict[str, Any]:
    info = status()
    if not info["success"]:
        return info
    if int(hz) not in info["available"]:
        return {"success": False, "error": f"La pantalla no admite {hz} Hz. Opciones: {info['available']}"}
    if info["hz"] == int(hz):
        return {"success": True, "hz": int(hz), "note": "Ya estaba así."}
    dm = _mode(ENUM_CURRENT)
    dm.dmDisplayFrequency = int(hz)
    dm.dmFields = DM_DISPLAYFREQUENCY
    rc = _user32.ChangeDisplaySettingsW(ctypes.byref(dm), CDS_UPDATEREGISTRY)
    if rc != DISP_CHANGE_SUCCESSFUL:
        return {"success": False, "error": f"Windows rechazó el cambio (código {rc})."}
    return {"success": True, "hz": int(hz)}
