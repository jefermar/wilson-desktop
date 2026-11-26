"""
services/tray.py — Ícono de Wilson junto al reloj de Windows.

Muestra la temperatura del CPU al pasar el ratón y un menú con:
Abrir Wilson · Enfriar · Normal · Silencioso / Equilibrado / Turbo · Salir.
El color del ícono cambia con el estado térmico (verde, ámbar, naranja, rojo).
"""

import logging
import os
import threading
import webbrowser

logger = logging.getLogger("lyra.tray")

COLORS = {"normal": (52, 211, 153), "tibio": (251, 191, 36), "caliente": (251, 146, 60), "crítico": (244, 63, 94)}
_icon = None


def _image(level: str = "normal"):
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((2, 2, 62, 62), fill=(6, 12, 18, 255), outline=COLORS.get(level, COLORS["normal"]), width=6)
    d.ellipse((22, 22, 42, 42), fill=COLORS.get(level, COLORS["normal"]))
    return img


def update(level: str, cpu_c, gpu_c) -> None:
    """Lo llama el monitor en cada lectura."""
    if not _icon:
        return
    try:
        _icon.icon = _image(level)
        _icon.title = f"Wilson · CPU {cpu_c if cpu_c is not None else '—'} °C · GPU {gpu_c if gpu_c is not None else '—'} °C · {level}"
    except Exception as e:
        logger.debug(f"[tray] {e}")


def start(url: str) -> None:
    global _icon
    if os.getenv("WILSON_TRAY", "true").lower() in ("0", "false", "no"):
        return
    try:
        import pystray
    except ImportError:
        logger.warning("[tray] pystray no instalado; sin ícono en la bandeja")
        return
    from services import hardware

    def run_in_bg(fn, *args):
        threading.Thread(target=fn, args=args, daemon=True).start()

    def cool(_icon_, _item):
        run_in_bg(lambda: (hardware.set_asus_mode("turbo"), hardware.set_cpu_limit(99)))

    def normal(_icon_, _item):
        run_in_bg(lambda: (hardware.set_asus_mode("equilibrado"), hardware.set_cpu_limit(100)))

    def mode(name):
        return lambda _i, _it: run_in_bg(hardware.set_asus_mode, name)

    def quit_app(icon, _item):
        icon.stop()
        os._exit(0)

    menu = pystray.Menu(
        pystray.MenuItem("Abrir Wilson", lambda *_: webbrowser.open(url), default=True),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("❄ Enfriar", cool),
        pystray.MenuItem("↺ Normal", normal),
        pystray.MenuItem("Modo", pystray.Menu(
            pystray.MenuItem("Silencioso", mode("silencioso")),
            pystray.MenuItem("Equilibrado", mode("equilibrado")),
            pystray.MenuItem("Turbo", mode("turbo")),
        )),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Salir de Wilson", quit_app),
    )
    _icon = pystray.Icon("wilson", _image(), "Wilson", menu)
    threading.Thread(target=_icon.run, daemon=True, name="wilson-tray").start()
    logger.info("[tray] Ícono de Wilson en la bandeja del sistema")
