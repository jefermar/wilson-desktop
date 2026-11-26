"""
wilson_service.pyw — Arranca Wilson sin ventana de consola.

Con consola visible, un clic dentro de ella congela el servidor (modo selección de
Windows) y cerrarla lo apaga. Así corre en segundo plano: se controla desde el
ícono junto al reloj (Salir de Wilson) y la salida queda en logs/wilson_console.log.
"""

import os
import runpy
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
os.chdir(ROOT)
sys.path.insert(0, ROOT)
os.makedirs("logs", exist_ok=True)

# pythonw no tiene stdout/stderr: uvicorn y el logging fallarían al escribir
log = open(os.path.join("logs", "wilson_console.log"), "a", encoding="utf-8", buffering=1)
sys.stdout = sys.stderr = log

# En PCs de escritorio los ventiladores se mueven en vivo con LibreHardwareMonitor:
# si no está abierto, se lanza su tarea programada (corre como admin sin aviso).
# Sin LHM, una placa ASUS solo acepta el perfil Q-Fan como administrador: se pide
# con el aviso de Windows. Si se rechaza, Wilson arranca igual con control limitado.
if "--elevated" not in sys.argv:
    from dotenv import load_dotenv
    load_dotenv()
    from services import fan_control, hardware
    if hardware._hw_backend() != "atk" and fan_control.ensure_running():
        print("LibreHardwareMonitor activo: control de ventiladores en vivo.")
    if os.getenv("WILSON_ELEVATE", "true").lower() not in ("0", "false", "no"):
        if hardware.needs_admin():
            import ctypes
            args = f'"{os.path.abspath(__file__)}" --elevated'
            if ctypes.windll.shell32.ShellExecuteW(None, "runas", sys.executable, args, ROOT, 0) > 32:
                sys.exit(0)
            print("Permiso de administrador rechazado: Wilson sigue sin mover los ventiladores de la placa.")

runpy.run_path("main.py", run_name="__main__")
