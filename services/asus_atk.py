"""
services/asus_atk.py — Canal directo al firmware ASUS (driver ATKACPI).

Es el mismo canal que usa G-Helper: DeviceIoControl sobre \\\\.\\ATKACPI con los
métodos DSTS (leer) y DEVS (escribir). En este TUF A15 funciona SIN administrador
y, a diferencia de WMI, acepta órdenes de varios bytes (curvas de ventilador).

Verificado en el FA506NF (2026-10-28):
  - 0x00120075 modo térmico: DEVS 0/1/2 = equilibrado/turbo/silencioso → responde 1
    (DSTS no devuelve el modo actual: siempre 3).
  - 0x00110013 / 0x00110014 RPM de ventiladores (16 bits bajos × 100).
  - 0x00110024 / 0x00110025 curvas CPU / GPU: 8 temperaturas + 8 velocidades (%),
    leídas con un buffer de 32 bytes; índice de curva 0 equilibrado, 1 silencioso, 2 turbo.
  - 0x00090020 GPU Eco: DEVS 1 apaga la RTX, 0 la enciende (tarda < 3 s). DSTS bit 0 = estado.
    Sin MUX (0x90016 no existe): la pantalla siempre va por la integrada, así que es seguro.
  - 0x001200A0 / A3 / C1 límites de potencia del CPU (SPL / sPPT / fPPT, en W). Solo escritura;
    cambiar de modo térmico los devuelve a los de fábrica.
  - 0x00100056 RGB del teclado TUF: [0xB4, efecto, R, G, B, velocidad].
"""

import ctypes
import logging
import struct
import threading
from ctypes import wintypes
from typing import Dict, List, Optional

logger = logging.getLogger("lyra.asus_atk")

IOCTL = 0x0022240C
DSTS = 0x53545344
DEVS = 0x53564544

DEV_CPU_FAN = 0x00110013
DEV_GPU_FAN = 0x00110014
DEV_MODE = 0x00120075
DEV_CPU_CURVE = 0x00110024
DEV_GPU_CURVE = 0x00110025
DEV_BATTERY_LIMIT = 0x00120057
DEV_KB_BRIGHTNESS = 0x00050021
DEV_GPU_ECO = 0x00090020
DEV_PPT_SPL = 0x001200A0
DEV_PPT_SPPT = 0x001200A3
DEV_PPT_FPPT = 0x001200C1
DEV_TUF_RGB = 0x00100056

RGB_EFFECTS = {"fijo": 0, "respirar": 1, "ciclo": 2}
RGB_SPEEDS = {"lenta": 0xE1, "media": 0xEB, "rapida": 0xF5}

MODES = {"equilibrado": 0, "turbo": 1, "silencioso": 2}
# El firmware ordena las curvas distinto que los modos (igual que G-Helper)
CURVE_INDEX = {"equilibrado": 0, "silencioso": 1, "turbo": 2}

_k = ctypes.WinDLL("kernel32", use_last_error=True)
_k.CreateFileW.restype = wintypes.HANDLE
_k.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                           wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
_k.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                               wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
_k.CloseHandle.argtypes = [wintypes.HANDLE]
_INVALID = ctypes.c_void_p(-1).value

_handle = None
_lock = threading.Lock()


def _open():
    global _handle
    if _handle is None:
        h = _k.CreateFileW(r"\\.\ATKACPI", 0xC0000000, 3, None, 3, 0x80, None)
        if not h or h == _INVALID:
            raise OSError(f"No pude abrir ATKACPI (error {ctypes.get_last_error()})")
        _handle = h
    return _handle


def available() -> bool:
    try:
        with _lock:
            _open()
        return True
    except OSError:
        return False


def _call(method: int, args: bytes, out_size: int = 16) -> bytes:
    global _handle
    with _lock:
        h = _open()
        buf = struct.pack("<II", method, len(args)) + args
        inb = ctypes.create_string_buffer(buf, len(buf))
        out = ctypes.create_string_buffer(out_size)
        ret = wintypes.DWORD()
        ok = _k.DeviceIoControl(h, IOCTL, inb, len(buf), out, out_size, ctypes.byref(ret), None)
        if not ok:
            err = ctypes.get_last_error()
            if err in (6, 1167):  # handle inválido / dispositivo desconectado: reabrir la próxima vez
                _k.CloseHandle(h)
                _handle = None
            raise OSError(f"DeviceIoControl falló (error {err})")
        return out.raw[:max(ret.value, 4)]


def dsts(device: int, arg: int = 0) -> int:
    return struct.unpack("<I", _call(DSTS, struct.pack("<II", device, arg))[:4])[0]


_supported: Dict[int, bool] = {}


def supported(device: int) -> bool:
    """El firmware marca con el bit 16 de DSTS las funciones que existen (varía por modelo:
    el FX507ZC4 no tiene curvas ni fPPT)."""
    if device not in _supported:
        try:
            _supported[device] = bool(dsts(device) & 0x10000)
        except OSError:
            _supported[device] = False
    return _supported[device]


def curves_supported() -> bool:
    """Las curvas no responden con el bit de estado (devuelven 16 bytes): se prueba leyendo una."""
    if DEV_CPU_CURVE not in _supported:
        try:
            _supported[DEV_CPU_CURVE] = any(fan_curve(DEV_CPU_CURVE, "equilibrado")["speeds"])
        except OSError:
            _supported[DEV_CPU_CURVE] = False
    return _supported[DEV_CPU_CURVE]


def devs(device: int, value: int) -> int:
    return struct.unpack("<i", _call(DEVS, struct.pack("<II", device, value))[:4])[0]


def devs_bytes(device: int, payload: bytes) -> int:
    return struct.unpack("<i", _call(DEVS, struct.pack("<I", device) + payload)[:4])[0]


# ── Lecturas ─────────────────────────────────────────────────────────────────

def fan_rpm() -> Dict[str, Optional[int]]:
    def one(dev):
        v = dsts(dev)
        return None if v in (0, 0xFFFFFFFE) or not v & 0x10000 else (v & 0xFFFF) * 100
    return {"cpu_rpm": one(DEV_CPU_FAN), "gpu_rpm": one(DEV_GPU_FAN)}


def fan_curve(device: int, mode: str) -> Dict[str, List[int]]:
    raw = _call(DSTS, struct.pack("<II", device, CURVE_INDEX[mode]), out_size=32)
    return {"temps": list(raw[:8]), "speeds": list(raw[8:16])}


def all_curves() -> Dict[str, Dict]:
    return {mode: {"cpu": fan_curve(DEV_CPU_CURVE, mode), "gpu": fan_curve(DEV_GPU_CURVE, mode)}
            for mode in MODES}


# ── Escrituras ───────────────────────────────────────────────────────────────

def set_mode(mode: str) -> bool:
    return devs(DEV_MODE, MODES[mode]) == 1


def set_curve(device: int, temps: List[int], speeds: List[int]) -> bool:
    payload = bytes(max(0, min(110, t)) for t in temps) + bytes(max(0, min(100, s)) for s in speeds)
    return devs_bytes(device, payload) == 1


def set_flat_speed(percent: int, base_mode: str) -> Dict[str, object]:
    """Curva con la velocidad pedida, pero nunca por debajo de la curva de fábrica
    del modo actual en ningún punto (así no se puede recalentar el equipo)."""
    percent = max(0, min(100, int(percent)))
    applied = {}
    for name, dev in (("cpu", DEV_CPU_CURVE), ("gpu", DEV_GPU_CURVE)):
        base = fan_curve(dev, base_mode)
        speeds = [max(percent, s) for s in base["speeds"]]
        ok = set_curve(dev, base["temps"], speeds)
        applied[name] = {"ok": ok, "temps": base["temps"], "speeds": speeds}
    return applied


def set_battery_limit(percent: int) -> bool:
    return devs(DEV_BATTERY_LIMIT, percent) == 1


def set_keyboard_brightness(level: int) -> bool:
    return devs(DEV_KB_BRIGHTNESS, 0x80 | level) == 1


def gpu_eco() -> bool:
    return bool(dsts(DEV_GPU_ECO) & 1)


def set_gpu_eco(on: bool) -> bool:
    return devs(DEV_GPU_ECO, 1 if on else 0) == 1


def set_cpu_watts(watts: int) -> bool:
    """Sostenido y ráfaga corta = watts; ráfaga rápida un 25 % más (como hace el firmware)."""
    fast = min(65, round(watts * 1.25))
    results = [devs(DEV_PPT_SPL, watts), devs(DEV_PPT_SPPT, watts)]
    if supported(DEV_PPT_FPPT):  # solo AMD; los TUF Intel no lo tienen
        results.append(devs(DEV_PPT_FPPT, fast))
    return all(r == 1 for r in results)


def set_keyboard_rgb(r: int, g: int, b: int, effect: str = "fijo", speed: str = "media") -> bool:
    payload = bytes([0xB4, RGB_EFFECTS[effect], r & 0xFF, g & 0xFF, b & 0xFF, RGB_SPEEDS[speed]])
    return devs_bytes(DEV_TUF_RGB, payload) == 1
