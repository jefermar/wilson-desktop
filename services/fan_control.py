"""
services/fan_control.py — Ventiladores en vivo a través de LibreHardwareMonitor.

Las placas de escritorio no dejan mover los ventiladores en vivo desde Windows: la
interfaz WMI de ASUS (services/asus_board.py) solo guarda el perfil Q-Fan para el
próximo arranque. LibreHardwareMonitor sí escribe el PWM del chip de la placa
(Nuvoton, ITE, Fintek…) con su driver PawnIO, y su servidor web acepta órdenes:

  GET /Sensor?action=Set&id=<control>&value=60    → 60 % fijo (control por software)
  GET /Sensor?action=Set&id=<control>&value=null  → devuelve el control a la BIOS

Requisito: LHM abierto como administrador con Options → Remote Web Server activo.

Wilson aplica su propia curva (temperatura → %) cada pocos segundos:
  - equilibrado: devuelve el control a la curva automática de la BIOS;
  - silencioso / turbo: curvas SILENT / TURBO de abajo;
  - velocidad mínima: ese % como piso, sin bajar nunca de la curva de seguridad.
Solo toca los ventiladores de la placa que giran (RPM > 0 al detectarlos), no los de la GPU.

Verificado en una PRIME H510M-E (NCT6798D, 2026-10-28): Fan #2 pasa de 1380 a 1990 RPM al 100 %.
"""

import asyncio
import json
import logging
import os
import re
import subprocess
import threading
import time
import urllib.request
from typing import Any, Dict, List, Optional

logger = logging.getLogger("lyra.fan_control")

LHM_BASE = os.getenv("WILSON_LHM_URL", "http://127.0.0.1:8085/data.json").rsplit("/", 1)[0]
LHM_TASK = os.getenv("WILSON_LHM_TASK", "LibreHardwareMonitor")  # tarea programada que lo abre como admin
TICK_SEC = 3

# (°C, %) — se interpola entre puntos; por debajo del primero, su %; por encima del último, su %
SILENT = [(40, 25), (60, 35), (70, 50), (78, 75), (85, 100)]
TURBO = [(35, 55), (50, 70), (65, 85), (75, 100)]
SAFETY = [(70, 0), (78, 70), (85, 100)]
CURVES = {"silencioso": SILENT, "turbo": TURBO}

_lock = threading.Lock()
_mode: Optional[str] = None        # None = la BIOS manda (equilibrado)
_min_pct: Optional[int] = None
_applied: Dict[str, float] = {}    # último % enviado a cada control
_found: Dict[str, Any] = {"t": 0.0, "controls": None}
_DISCOVER_SEC = 30


def _num(value: str) -> Optional[float]:
    m = re.match(r"\s*(-?[\d.,]+)", value or "")
    return float(m.group(1).replace(",", ".")) if m else None


def _tree() -> Optional[Dict[str, Any]]:
    try:
        with urllib.request.urlopen(f"{LHM_BASE}/data.json", timeout=1.5) as resp:
            return json.load(resp)
    except Exception:
        return None


def _nodes(tree: Dict[str, Any]):
    stack = [tree]
    while stack:
        node = stack.pop()
        yield node
        stack.extend(node.get("Children", []))


def _discover(tree: Dict[str, Any]) -> List[Dict[str, str]]:
    sensors = {n.get("SensorId"): n for n in _nodes(tree) if n.get("SensorId")}
    found = []
    for sid, node in sensors.items():
        if not (sid.startswith("/lpc/") and node.get("Type") == "Control"):
            continue
        fan_id = sid.replace("/control/", "/fan/")
        rpm = _num((sensors.get(fan_id) or {}).get("Value"))
        if rpm:  # 0 RPM al detectar = nada conectado en ese conector
            found.append({"id": sid, "fan_id": fan_id, "name": node.get("Text") or sid})
    return sorted(found, key=lambda c: c["id"])


def controls(tree: Optional[Dict[str, Any]] = None) -> List[Dict[str, str]]:
    if _found["controls"] is None or time.time() - _found["t"] > _DISCOVER_SEC:
        tree = tree or _tree()
        _found.update(t=time.time(), controls=_discover(tree) if tree else [])
    return _found["controls"]


def available() -> bool:
    return bool(controls())


def _temperature(tree: Dict[str, Any]) -> Optional[float]:
    """La más alta entre el CPU (Package / Tctl) y el núcleo de la GPU: los ventiladores
    del gabinete enfrían ambos."""
    temps = []
    for n in _nodes(tree):
        sid, text = n.get("SensorId") or "", n.get("Text") or ""
        if n.get("Type") != "Temperature":
            continue
        if re.match(r"/(intel|amd)cpu/", sid) and ("Package" in text or "Tctl" in text):
            temps.append(_num(n.get("Value")))
        elif sid.startswith("/gpu-") and text == "GPU Core":
            temps.append(_num(n.get("Value")))
    temps = [t for t in temps if t is not None]
    return max(temps) if temps else None


def _interp(curve, temp: float) -> float:
    if temp <= curve[0][0]:
        return curve[0][1]
    for (t0, p0), (t1, p1) in zip(curve, curve[1:]):
        if temp <= t1:
            return p0 + (p1 - p0) * (temp - t0) / (t1 - t0)
    return curve[-1][1]


def _send(control_id: str, value: Optional[float]) -> bool:
    v = "null" if value is None else f"{value:.0f}"
    try:
        with urllib.request.urlopen(f"{LHM_BASE}/Sensor?action=Set&id={control_id}&value={v}", timeout=2) as resp:
            return resp.status == 200
    except Exception as e:
        logger.warning(f"[fan_control] {control_id}={v}: {e}")
        return False


def _release_all() -> bool:
    ok = all([_send(c["id"], None) for c in controls()])
    _applied.clear()
    return ok


def target_pct(temp: Optional[float]) -> Optional[float]:
    """% que pide el modo actual a esta temperatura (None = la BIOS manda)."""
    if _mode is None and _min_pct is None:
        return None
    if temp is None:
        return 100.0  # sin temperatura no hay forma de saber si es seguro bajar
    pct = max(_interp(CURVES.get(_mode, SAFETY), temp), _interp(SAFETY, temp), _min_pct or 0)
    return min(100.0, pct)


def tick() -> None:
    """Un paso del bucle: lee la temperatura y ajusta los ventiladores si hace falta."""
    with _lock:
        if _mode is None and _min_pct is None:
            return
        tree = _tree()
        if tree is None:
            logger.warning("[fan_control] LibreHardwareMonitor no responde; los ventiladores siguen en el último %")
            return
        pct = target_pct(_temperature(tree))
        for c in controls(tree):
            if abs(_applied.get(c["id"], -100) - pct) >= 2 and _send(c["id"], pct):
                _applied[c["id"]] = pct


def set_mode(mode: str) -> bool:
    global _mode, _min_pct
    with _lock:
        _min_pct = None
        if mode == "equilibrado":
            _mode = None
            return _release_all()
        _mode = mode
        _applied.clear()
    tick()
    return True


def set_min_speed(percent: int) -> bool:
    global _min_pct
    with _lock:
        _min_pct = max(0, min(100, int(percent)))
        _applied.clear()
    tick()
    return True


def status() -> Dict[str, Any]:
    tree = _tree()
    fans = []
    if tree:
        sensors = {n.get("SensorId"): n for n in _nodes(tree) if n.get("SensorId")}
        for c in controls(tree):
            fans.append({"name": c["name"], "rpm": _num((sensors.get(c["fan_id"]) or {}).get("Value")),
                         "pct": _num((sensors.get(c["id"]) or {}).get("Value"))})
    return {"mode": _mode or "equilibrado", "min_pct": _min_pct, "fans": fans,
            "temp": _temperature(tree) if tree else None}


def curves() -> Dict[str, Any]:
    return {"silencioso": SILENT, "turbo": TURBO, "seguridad": SAFETY,
            "equilibrado": "curva automática de la BIOS"}


def ensure_running(wait_sec: int = 20) -> bool:
    """Si LHM no responde, abre su tarea programada (corre como admin sin aviso de Windows)."""
    if _tree() is not None:
        return True
    proc = subprocess.run(["schtasks", "/Run", "/TN", LHM_TASK], capture_output=True, text=True,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if proc.returncode != 0:
        return False
    for _ in range(wait_sec):
        time.sleep(1)
        if _tree() is not None:
            _found["controls"] = None
            return True
    return False


async def run_loop() -> None:
    while True:
        try:
            await asyncio.to_thread(tick)
        except Exception as e:
            logger.error(f"[fan_control] {e}", exc_info=True)
        await asyncio.sleep(TICK_SEC)
