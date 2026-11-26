"""
api/routers/optimizer.py — Panel del optimizador (portado de OptimizerIA).

  GET    /wilson/optimizer                       — página
  GET    /wilson/optimizer/state                 — todo el estado del panel (ejecuta mantenimientos vencidos)
  PUT    /wilson/optimizer/config                — frecuencia, accesos directos, vista
  POST   /wilson/optimizer/performance           — guardar una muestra ahora
  POST   /wilson/optimizer/cleanup               — limpiar temporales y crear reporte
  POST   /wilson/optimizer/optimize                 — limpieza + muestra + drivers en un clic
  POST   /wilson/optimizer/drivers/backup-obsolete  — respaldar todos los obsoletos
  POST   /wilson/optimizer/drivers/sync          — leer drivers instalados
  POST   /wilson/optimizer/drivers/{id}/backup   — exportar driver con pnputil (admin)
  POST   /wilson/optimizer/maintenances          — programar {tipo, fecha_programada}
  POST   /wilson/optimizer/maintenances/{id}/run — ejecutar ya
  DELETE /wilson/optimizer/maintenances/{id}
  POST   /wilson/optimizer/alerts/read           — marcar avisos leídos ({id} opcional)
"""

import asyncio
from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import FileResponse
from pydantic import BaseModel

from services import optimizer

optimizer_router = APIRouter(prefix="/wilson/optimizer", tags=["Optimizer"])

_UI_PATH = Path(__file__).parent.parent.parent / "static" / "optimizer" / "index.html"
_heavy_lock = asyncio.Lock()  # limpieza, drivers y mantenimientos no corren en paralelo


@optimizer_router.get("", include_in_schema=False)
async def optimizer_ui():
    return FileResponse(_UI_PATH, headers={"Cache-Control": "no-cache"})


@optimizer_router.get("/state")
async def optimizer_state():
    # Si hay una tarea pesada en curso no esperamos: devolvemos el estado sin ejecutar vencidos.
    if _heavy_lock.locked():
        return await asyncio.to_thread(optimizer.state, False)
    async with _heavy_lock:
        return await asyncio.to_thread(optimizer.state)


class Shortcut(BaseModel):
    nombre: str = ""
    url: str


class ConfigIn(BaseModel):
    frecuencia_actualizacion: int | None = None
    accesos_directos: list[Shortcut] | None = None
    vista_panel: dict | None = None


@optimizer_router.put("/config")
async def optimizer_config(body: ConfigIn):
    return optimizer.update_config(body.model_dump(exclude_none=True))


@optimizer_router.post("/performance")
async def optimizer_performance():
    return await asyncio.to_thread(optimizer.record_performance)


async def _heavy(fn, *args):
    async with _heavy_lock:
        return await asyncio.to_thread(fn, *args)


@optimizer_router.post("/cleanup")
async def optimizer_cleanup():
    return await _heavy(optimizer.run_cleanup)


@optimizer_router.post("/optimize")
async def optimizer_optimize():
    return await _heavy(optimizer.optimize_all)


@optimizer_router.post("/drivers/backup-obsolete")
async def optimizer_backup_obsolete():
    return await _heavy(optimizer.backup_all_obsolete)


@optimizer_router.post("/drivers/sync")
async def optimizer_drivers_sync():
    return await _heavy(optimizer.sync_drivers)


@optimizer_router.post("/drivers/{driver_id}/backup")
async def optimizer_driver_backup(driver_id: int):
    return await _heavy(optimizer.backup_driver, driver_id)


class MaintenanceIn(BaseModel):
    tipo: str
    fecha_programada: str
    repetir: str = "no"


@optimizer_router.post("/maintenances")
async def optimizer_schedule(body: MaintenanceIn):
    return optimizer.schedule_maintenance(body.tipo, body.fecha_programada, body.repetir)


@optimizer_router.post("/maintenances/{mid}/run")
async def optimizer_run(mid: int):
    return await _heavy(optimizer.run_maintenance, mid)


@optimizer_router.delete("/maintenances/{mid}")
async def optimizer_delete(mid: int):
    optimizer.delete_maintenance(mid)
    return {"success": True}


class ReadIn(BaseModel):
    id: int | None = None


@optimizer_router.post("/alerts/read")
async def optimizer_read(body: ReadIn):
    optimizer.mark_alerts_read(body.id)
    return {"success": True}
