"""
services/power_mode.py — Modo de energía de Windows (Configuración → Sistema → Energía).

Funciona en cualquier PC con Windows 10/11 y sin administrador: es el mismo ajuste
que «Mejor eficiencia energética / Equilibrado / Mejor rendimiento». Wilson lo usa
junto al control de ventiladores de placas de escritorio y, si el equipo no deja
mover los ventiladores, como el único efecto de los modos.

Solo surte efecto con el plan de energía Equilibrado (con «Alto rendimiento» u otro
plan, Windows ignora el modo); por eso set_mode comprueba el resultado leyéndolo.
"""

import ctypes
import logging
import uuid
from typing import Optional

logger = logging.getLogger("lyra.power_mode")

OVERLAYS = {
    "silencioso": "961cc777-2547-4f9d-8174-7d86181b8a7a",   # Mejor eficiencia energética
    "equilibrado": "00000000-0000-0000-0000-000000000000",  # Equilibrado
    "turbo": "ded574b5-45a0-4f42-8737-46345c09c238",        # Mejor rendimiento
}
NAMES = {"silencioso": "Mejor eficiencia energética", "equilibrado": "Equilibrado", "turbo": "Mejor rendimiento"}
_BY_GUID = {v: k for k, v in OVERLAYS.items()}

try:
    _p = ctypes.WinDLL("powrprof")
except OSError:
    _p = None


def get_mode() -> Optional[str]:
    if _p is None:
        return None
    buf = (ctypes.c_byte * 16)()
    if _p.PowerGetEffectiveOverlayScheme(ctypes.byref(buf)) != 0:
        return None
    return _BY_GUID.get(str(uuid.UUID(bytes_le=bytes(buf))))


def set_mode(mode: str) -> bool:
    if _p is None or mode not in OVERLAYS:
        return False
    buf = (ctypes.c_byte * 16).from_buffer_copy(uuid.UUID(OVERLAYS[mode]).bytes_le)
    if _p.PowerSetActiveOverlayScheme(ctypes.byref(buf)) != 0:
        return False
    if get_mode() != mode:
        logger.info("[power_mode] Windows no aplicó el modo; el plan de energía activo no es Equilibrado")
        return False
    return True
