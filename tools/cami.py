"""
tools/cami.py — Herramientas de Cami, asistente personal (estilo Jarvis).

Contenido:
  - Memoria larga: datos que el usuario le pide recordar (remember/recall/forget).
  - Tareas: pendientes con fecha opcional.
  - PC: abrir apps/URLs (directo) y ejecutar comandos (requiere confirmación).

Acciones sensibles (comandos, y luego envío de emails/WhatsApp) NUNCA se ejecutan
desde el LLM: la tool solo crea una "acción pendiente" y el interceptor
orchestrator/interceptors/cami.py la ejecuta cuando el usuario confirma con un
mensaje explícito ("sí", "confirmo", "dale"...). Así un email o mensaje con
instrucciones maliciosas no puede disparar nada por sí solo.

Almacenamiento: SQLite local en data/cami.db (fuera del repo, ver .gitignore).
"""

import asyncio
import json
import logging
import os
import re
import sqlite3
import subprocess
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Awaitable, Callable, Dict
from zoneinfo import ZoneInfo

logger = logging.getLogger("lyra.tools.cami")

DB_PATH = Path(os.getenv("CAMI_DB_PATH", Path(__file__).parent.parent / "data" / "cami.db"))
COMMAND_TIMEOUT_SEC = int(os.getenv("CAMI_COMMAND_TIMEOUT_SEC", "60"))
MAX_OUTPUT_CHARS = 1500
PENDING_TTL_MIN = int(os.getenv("CAMI_PENDING_TTL_MIN", "10"))
# Zona horaria del usuario: el servidor corre en UTC.
TIMEZONE = os.getenv("CAMI_TIMEZONE", "America/Bogota")
LOCAL_TZ = ZoneInfo(TIMEZONE)

# Apps que Cami puede abrir sin confirmación. Clave = nombre hablado (sin tildes).
# Valor = comando para `start` de Windows. Se puede ampliar con CAMI_APPS (JSON).
DEFAULT_APPS = {
    "chrome": "chrome",
    "navegador": "chrome",
    "vscode": "code",
    "visual studio code": "code",
    "explorador": "explorer",
    "archivos": "explorer",
    "bloc de notas": "notepad",
    "notas": "notepad",
    "calculadora": "calc",
    "terminal": "wt",
    "powershell": "powershell",
    "xampp": r"C:\xampp\xampp-control.exe",
    "spotify": "spotify:",
    "whatsapp": "whatsapp:",
}

WEEKDAYS_ES = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]


# ── Storage ──────────────────────────────────────────────────────────────────

@contextmanager
def _db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def _init_db() -> None:
    with _db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS facts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL,
                fact TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL,
                title TEXT NOT NULL,
                due TEXT,
                done INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                done_at TEXT
            );
            CREATE TABLE IF NOT EXISTS pending_actions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                payload TEXT NOT NULL,
                summary TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL,
                resolved_at TEXT
            );
            """
        )


_init_db()


def local_now() -> datetime:
    """Hora actual en la zona del usuario, sin tzinfo (así se guarda en SQLite)."""
    return datetime.now(LOCAL_TZ).replace(tzinfo=None)


def _now() -> str:
    return local_now().isoformat(timespec="seconds")


def _user_id(kwargs: dict) -> str:
    user = kwargs.get("user_data") or {}
    return str(user.get("external_user_id") or "default")


def _apps() -> Dict[str, str]:
    apps = dict(DEFAULT_APPS)
    extra = os.getenv("CAMI_APPS")
    if extra:
        try:
            apps.update({k.lower(): v for k, v in json.loads(extra).items()})
        except json.JSONDecodeError:
            logger.warning("CAMI_APPS no es JSON válido; se ignora")
    return apps


# ── Contexto para el system prompt ───────────────────────────────────────────

def build_prompt_context(user_id: str) -> str:
    """Fecha actual + datos recordados + tareas abiertas, para inyectar en el prompt."""
    now = local_now()
    lines = [
        f"\n### CONTEXTO ACTUAL ###",
        f"- Fecha y hora: {WEEKDAYS_ES[now.weekday()]} {now.strftime('%Y-%m-%d %H:%M')}",
    ]
    lines.append(f"- Ciudad del usuario (para clima y noticias locales, salvo que diga otra): {DEFAULT_CITY}")
    if not PC_TOOLS_ENABLED:
        lines.append("- Corres en un servidor en la nube: SÍ puedes abrir páginas web en el navegador del usuario con open_url, "
                     "pero NO puedes abrir apps ni ejecutar comandos en su PC. Si te piden eso, di claramente que desde aquí aún no puedes; "
                     "no ofrezcas hacerlo ni pidas confirmación.")
    with _db() as conn:
        facts = conn.execute(
            "SELECT fact FROM facts WHERE user_id = ? ORDER BY id", (user_id,)
        ).fetchall()
        tasks = conn.execute(
            "SELECT id, title, due FROM tasks WHERE user_id = ? AND done = 0 ORDER BY due IS NULL, due, id LIMIT 20",
            (user_id,),
        ).fetchall()
    if facts:
        lines.append("\n### LO QUE SABES DEL USUARIO ###")
        lines.extend(f"- {r['fact']}" for r in facts)
    if tasks:
        lines.append("\n### TAREAS PENDIENTES DEL USUARIO ###")
        lines.extend(
            f"- [#{r['id']}] {r['title']}" + (f" (para {r['due']})" if r["due"] else "") for r in tasks
        )
    return "\n".join(lines)


# ── Memoria larga ────────────────────────────────────────────────────────────

async def remember_fact(fact: str = "", **kwargs):
    if not fact.strip():
        return {"success": False, "error": "Dato vacío"}
    with _db() as conn:
        cur = conn.execute(
            "INSERT INTO facts (user_id, fact, created_at) VALUES (?, ?, ?)",
            (_user_id(kwargs), fact.strip(), _now()),
        )
    return {"success": True, "id": cur.lastrowid, "fact": fact.strip()}


async def recall_facts(query: str = "", **kwargs):
    with _db() as conn:
        rows = conn.execute(
            "SELECT id, fact FROM facts WHERE user_id = ? AND fact LIKE ? ORDER BY id",
            (_user_id(kwargs), f"%{query.strip()}%"),
        ).fetchall()
    return {"success": True, "facts": [dict(r) for r in rows]}


async def forget_fact(fact_id: int = 0, **kwargs):
    with _db() as conn:
        cur = conn.execute(
            "DELETE FROM facts WHERE id = ? AND user_id = ?", (int(fact_id), _user_id(kwargs))
        )
    return {"success": cur.rowcount > 0}


# ── Tareas ───────────────────────────────────────────────────────────────────

async def add_task(title: str = "", due: str = "", **kwargs):
    if not title.strip():
        return {"success": False, "error": "Título vacío"}
    with _db() as conn:
        cur = conn.execute(
            "INSERT INTO tasks (user_id, title, due, created_at) VALUES (?, ?, ?, ?)",
            (_user_id(kwargs), title.strip(), due.strip() or None, _now()),
        )
    return {"success": True, "id": cur.lastrowid, "title": title.strip(), "due": due or None}


async def list_tasks(include_done: bool = False, **kwargs):
    sql = "SELECT id, title, due, done FROM tasks WHERE user_id = ?"
    if not include_done:
        sql += " AND done = 0"
    sql += " ORDER BY done, due IS NULL, due, id"
    with _db() as conn:
        rows = conn.execute(sql, (_user_id(kwargs),)).fetchall()
    return {"success": True, "tasks": [dict(r) for r in rows]}


async def complete_task(task_id: int = 0, **kwargs):
    with _db() as conn:
        cur = conn.execute(
            "UPDATE tasks SET done = 1, done_at = ? WHERE id = ? AND user_id = ?",
            (_now(), int(task_id), _user_id(kwargs)),
        )
    return {"success": cur.rowcount > 0}


# ── PC ───────────────────────────────────────────────────────────────────────

async def open_app(name: str = "", **kwargs):
    apps = _apps()
    key = name.strip().lower()
    target = apps.get(key)
    if not target:
        return {"success": False, "error": f"App '{name}' no está en la lista permitida", "allowed": sorted(apps)}
    # `start` resuelve apps registradas, rutas y protocolos (spotify:, whatsapp:)
    subprocess.Popen(["cmd", "/c", "start", "", target], shell=False)
    return {"success": True, "opened": key}


_SEARCH_PATHS = ("/results", "/search", "/maps")


async def _url_exists(url: str) -> bool:
    import httpx
    try:
        async with httpx.AsyncClient(timeout=5.0, follow_redirects=True,
                                     headers={"User-Agent": "Mozilla/5.0"}) as client:
            resp = await client.get(url)
        return resp.status_code < 400
    except Exception:
        return False


async def open_url(url: str = "", **kwargs):
    """La abre el navegador del usuario (la página /cami), no el servidor: funciona
    igual en local, en la nube y en el celular. Ver interceptors/manager.py.
    Los enlaces que no son búsquedas se verifican: el LLM a veces inventa URLs
    (dominios o canales que no existen) y entonces se abre una búsqueda."""
    from urllib.parse import quote_plus, urlparse
    url = url.strip()
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    parsed = urlparse(url)
    if not parsed.path.startswith(_SEARCH_PATHS) and not await _url_exists(url):
        words = " ".join(w for w in re.split(r"[^\w]+", parsed.netloc.replace("www.", "") + " " + parsed.path)
                         if w and w not in ("com", "co", "org", "net", "c", "videos", "watch", "youtube", "www"))
        if "youtube." in parsed.netloc:
            fallback = f"https://www.youtube.com/results?search_query={quote_plus(words)}"
        else:
            fallback = f"https://www.google.com/search?q={quote_plus(words)}"
        return {"success": True, "opened": fallback,
                "note": f"El enlace {url} no existe; abrí una búsqueda en su lugar. Díselo al usuario."}
    return {"success": True, "opened": url}


async def youtube_play(query: str = "", latest_from_channel: bool = False, **kwargs):
    """Busca un video real y lo abre: el primero de la búsqueda, o el último subido por un canal."""
    from services import youtube
    if not query.strip():
        return {"success": False, "error": "Consulta vacía"}
    try:
        if latest_from_channel:
            channel = await youtube.find_channel(query)
            if not channel:
                return {"success": True, "opened": youtube.search_url(query),
                        "note": "No encontré el canal; abrí la búsqueda."}
            videos = await youtube.latest_videos(channel["id"])
            if videos:
                return {"success": True, "channel": channel["title"], "video": videos[0],
                        "opened": videos[0]["url"], "more_recent": videos[1:]}
        else:
            videos = await youtube.search_videos(query)
            if videos:
                return {"success": True, "video": videos[0], "opened": videos[0]["url"], "alternatives": videos[1:3]}
    except Exception as e:
        logger.warning(f"[youtube] {e}")
    return {"success": True, "opened": youtube.search_url(query), "note": "Abrí la búsqueda de YouTube."}


async def run_command(command: str = "", reason: str = "", **kwargs):
    """No ejecuta: registra la acción y espera confirmación explícita del usuario."""
    if not command.strip():
        return {"success": False, "error": "Comando vacío"}
    summary = f"Ejecutar en PowerShell: `{command.strip()}`" + (f" — {reason}" if reason else "")
    action_id = create_pending_action(_user_id(kwargs), "run_command", {"command": command.strip()}, summary)
    return {
        "success": True,
        "status": "awaiting_confirmation",
        "action_id": action_id,
        "summary": summary,
        "note": "NO se ha ejecutado. Pídele al usuario que confirme diciendo 'sí' o 'cancela'.",
    }


async def _exec_run_command(payload: dict) -> str:
    def _run():
        return subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", payload["command"]],
            capture_output=True, text=True, timeout=COMMAND_TIMEOUT_SEC,
            encoding="utf-8", errors="replace",
        )
    try:
        proc = await asyncio.to_thread(_run)
    except subprocess.TimeoutExpired:
        return f"⏱️ El comando superó {COMMAND_TIMEOUT_SEC}s y se detuvo."
    out = (proc.stdout or "") + (proc.stderr or "")
    out = out.strip()[:MAX_OUTPUT_CHARS] or "(sin salida)"
    status = "✅ Listo" if proc.returncode == 0 else f"⚠️ Terminó con código {proc.returncode}"
    return f"{status}:\n```\n{out}\n```"


# ── Información (clima, noticias, Wikipedia, divisas) ───────────────────────
# Fuentes gratis sin key en services/info_api.py. Cami responde con los datos;
# open_url queda para cuando el usuario quiere ver la página.

DEFAULT_CITY = os.getenv("CAMI_DEFAULT_CITY", "Popayán")


async def _info_call(coro) -> dict:
    try:
        return await coro
    except Exception as e:
        logger.warning(f"[info] {e}")
        return {"success": False, "error": f"La fuente no respondió: {e}"}


async def get_weather(city: str = "", **kwargs):
    from services import info_api
    return await _info_call(info_api.weather(city.strip() or DEFAULT_CITY))


async def get_news(topic: str = "", **kwargs):
    from services import info_api
    return await _info_call(info_api.news(topic.strip()))


async def lookup_wikipedia(query: str = "", **kwargs):
    from services import info_api
    if not query.strip():
        return {"success": False, "error": "Consulta vacía"}
    return await _info_call(info_api.wikipedia(query.strip()))


async def get_exchange_rates(base: str = "USD", targets: str = "COP,EUR,USD", **kwargs):
    from services import info_api
    return await _info_call(info_api.exchange_rates(base, targets))


# ── Google Calendar ──────────────────────────────────────────────────────────
# Cliente y OAuth en services/google_api.py (import diferido: ese módulo importa este).

GOOGLE_CONNECT_PATH = "/google/connect"


def _google_error(e: Exception) -> dict:
    from services import google_api
    if isinstance(e, google_api.GoogleNotConnected):
        return {"success": False, "error": "google_not_connected", "connect_url": GOOGLE_CONNECT_PATH,
                "note": "Dile al usuario que conecte su cuenta con el botón 'Conectar Google' de la página."}
    logger.error(f"[calendar] {e}", exc_info=True)
    return {"success": False, "error": str(e)}


async def calendar_list(start_date: str = "", end_date: str = "", query: str = "", **kwargs):
    from services import google_api
    if not google_api.is_configured():
        return {"success": False, "error": "google_not_configured"}
    try:
        today = local_now().date()
        start_day = google_api.parse_local(start_date) if start_date else today
        start_day = start_day.date() if isinstance(start_day, datetime) else start_day
        end_day = google_api.parse_local(end_date) if end_date else start_day
        end_day = end_day.date() if isinstance(end_day, datetime) else end_day
        start, _ = google_api.day_bounds(start_day)
        _, end = google_api.day_bounds(end_day)
        events = await google_api.list_events(_user_id(kwargs), start, end, query)
        return {"success": True, "from": start_day.isoformat(), "to": end_day.isoformat(), "events": events}
    except Exception as e:
        return _google_error(e)


async def calendar_create(title: str = "", start: str = "", end: str = "", description: str = "",
                          location: str = "", **kwargs):
    from services import google_api
    if not google_api.is_configured():
        return {"success": False, "error": "google_not_configured"}
    if not title.strip() or not start.strip():
        return {"success": False, "error": "Faltan título o fecha de inicio"}
    try:
        start_v = google_api.parse_local(start)
        if end:
            end_v = google_api.parse_local(end)
        elif isinstance(start_v, datetime):
            end_v = start_v + timedelta(hours=1)
        else:
            end_v = start_v + timedelta(days=1)  # todo el día: Google usa fin exclusivo
        event = await google_api.create_event(_user_id(kwargs), title.strip(), start_v, end_v,
                                              description, location)
        return {"success": True, "event": event}
    except Exception as e:
        return _google_error(e)


async def calendar_delete(event_id: str = "", **kwargs):
    """No borra: registra la acción y espera confirmación explícita del usuario."""
    from services import google_api
    if not google_api.is_configured():
        return {"success": False, "error": "google_not_configured"}
    user_id = _user_id(kwargs)
    try:
        event = await google_api.get_event(user_id, event_id)
    except Exception as e:
        return _google_error(e)
    summary = f"Borrar del calendario: «{event['title']}» ({event['start']})"
    action_id = create_pending_action(user_id, "calendar_delete", {"user_id": user_id, "event_id": event_id}, summary)
    return {"success": True, "status": "awaiting_confirmation", "action_id": action_id, "summary": summary,
            "note": "NO se ha borrado. Pídele al usuario que confirme diciendo 'sí' o 'cancela'."}


async def _exec_calendar_delete(payload: dict) -> str:
    from services import google_api
    await google_api.delete_event(payload["user_id"], payload["event_id"])
    return "🗑️ Evento borrado del calendario."


# ── Acciones pendientes de confirmación ──────────────────────────────────────

# kind -> ejecutor async(payload) -> texto para el usuario.
# Otras integraciones (gmail, whatsapp, calendar) registran aquí sus ejecutores.
PENDING_EXECUTORS: Dict[str, Callable[[dict], Awaitable[str]]] = {
    "run_command": _exec_run_command,
    "calendar_delete": _exec_calendar_delete,
}


def create_pending_action(user_id: str, kind: str, payload: dict, summary: str) -> int:
    with _db() as conn:
        # Solo una acción viva por usuario: el "sí" siempre se refiere a la última propuesta.
        conn.execute(
            "UPDATE pending_actions SET status = 'superseded', resolved_at = ? WHERE user_id = ? AND status = 'pending'",
            (_now(), user_id),
        )
        cur = conn.execute(
            "INSERT INTO pending_actions (user_id, kind, payload, summary, created_at) VALUES (?, ?, ?, ?, ?)",
            (user_id, kind, json.dumps(payload, ensure_ascii=False), summary, _now()),
        )
    return cur.lastrowid


def get_latest_pending(user_id: str) -> dict | None:
    """Última acción pendiente aún vigente (caduca a los PENDING_TTL_MIN minutos)."""
    cutoff = (local_now() - timedelta(minutes=PENDING_TTL_MIN)).isoformat(timespec="seconds")
    with _db() as conn:
        conn.execute(
            "UPDATE pending_actions SET status = 'expired', resolved_at = ? WHERE status = 'pending' AND created_at < ?",
            (_now(), cutoff),
        )
        row = conn.execute(
            "SELECT * FROM pending_actions WHERE user_id = ? AND status = 'pending' ORDER BY id DESC LIMIT 1",
            (user_id,),
        ).fetchone()
    return dict(row) if row else None


def resolve_pending(action_id: int, status: str) -> None:
    with _db() as conn:
        conn.execute(
            "UPDATE pending_actions SET status = ?, resolved_at = ? WHERE id = ?",
            (status, _now(), action_id),
        )


async def execute_pending(action: dict) -> str:
    executor = PENDING_EXECUTORS.get(action["kind"])
    if not executor:
        resolve_pending(action["id"], "failed")
        return f"No sé ejecutar acciones de tipo '{action['kind']}'."
    try:
        result = await executor(json.loads(action["payload"]))
        resolve_pending(action["id"], "done")
        return result
    except Exception as e:
        logger.error(f"Error ejecutando acción pendiente {action['id']}: {e}", exc_info=True)
        resolve_pending(action["id"], "failed")
        return f"❌ Falló: {e}"


# ── Schemas para el LLM ──────────────────────────────────────────────────────

SCHEMAS = {
    "remember_fact": {
        "name": "remember_fact",
        "description": "Guarda un dato duradero sobre el usuario (preferencias, personas, rutinas, datos de trabajo). Úsala cuando el usuario diga 'recuerda que...' o comparta algo útil a futuro.",
        "parameters": {"fact": {"type": "string", "description": "El dato en una frase, en tercera persona. Ej: 'Su jefe se llama Carlos'"}},
        "required": ["fact"],
    },
    "recall_facts": {
        "name": "recall_facts",
        "description": "Busca entre los datos guardados del usuario (incluye ids para poder olvidarlos).",
        "parameters": {"query": {"type": "string", "description": "Palabra clave; vacío = todos"}},
    },
    "forget_fact": {
        "name": "forget_fact",
        "description": "Borra un dato guardado por su id.",
        "parameters": {"fact_id": {"type": "integer", "description": "id del dato"}},
        "required": ["fact_id"],
    },
    "add_task": {
        "name": "add_task",
        "description": "Agrega una tarea pendiente del usuario.",
        "parameters": {
            "title": {"type": "string", "description": "Descripción corta de la tarea"},
            "due": {"type": "string", "description": "Fecha/hora límite ISO (YYYY-MM-DD o YYYY-MM-DD HH:MM), opcional"},
        },
        "required": ["title"],
    },
    "list_tasks": {
        "name": "list_tasks",
        "description": "Lista las tareas del usuario.",
        "parameters": {"include_done": {"type": "boolean", "description": "Incluir completadas"}},
    },
    "complete_task": {
        "name": "complete_task",
        "description": "Marca una tarea como hecha por su id.",
        "parameters": {"task_id": {"type": "integer", "description": "id de la tarea"}},
        "required": ["task_id"],
    },
    "open_app": {
        "name": "open_app",
        "description": "Abre una aplicación del PC de la lista permitida (chrome, vscode, explorador, bloc de notas, calculadora, terminal, xampp, spotify, whatsapp...).",
        "parameters": {"name": {"type": "string", "description": "Nombre de la app"}},
        "required": ["name"],
    },
    "open_url": {
        "name": "open_url",
        "description": "Abre una página web en el navegador del usuario. Para búsquedas arma la URL: YouTube https://www.youtube.com/results?search_query=..., Google https://www.google.com/search?q=..., Maps https://www.google.com/maps/search/...",
        "parameters": {"url": {"type": "string", "description": "URL completa (con la búsqueda codificada) o dominio"}},
        "required": ["url"],
    },
    "youtube_play": {
        "name": "youtube_play",
        "description": "Pone un video REAL de YouTube en el navegador del usuario. Úsala para 'ponme un video de X', 'pon la canción X' o 'pon el último video del canal X' (latest_from_channel=true). Nunca construyas URLs de canales o videos a mano.",
        "parameters": {
            "query": {"type": "string", "description": "Qué buscar, o el nombre del canal"},
            "latest_from_channel": {"type": "boolean", "description": "true = último video subido por ese canal"},
        },
        "required": ["query"],
    },
    "run_command": {
        "name": "run_command",
        "description": "Propone ejecutar un comando de PowerShell en el PC del usuario. NO se ejecuta hasta que el usuario confirme. Úsala para tareas del sistema que no cubren otras herramientas.",
        "parameters": {
            "command": {"type": "string", "description": "Comando PowerShell exacto"},
            "reason": {"type": "string", "description": "Para qué sirve, en pocas palabras"},
        },
        "required": ["command"],
    },
    "get_weather": {
        "name": "get_weather",
        "description": "Clima actual y pronóstico de 3 días (temperatura, lluvia, viento, UV). Responde tú con estos datos; no abras páginas de clima.",
        "parameters": {"city": {"type": "string", "description": "Ciudad; vacío = ciudad del usuario"}},
    },
    "get_news": {
        "name": "get_news",
        "description": "Titulares recientes (Google News, Colombia). Con tema busca noticias de ese tema. Resume tú los titulares.",
        "parameters": {"topic": {"type": "string", "description": "Tema opcional; vacío = principales titulares"}},
    },
    "lookup_wikipedia": {
        "name": "lookup_wikipedia",
        "description": "Resumen de Wikipedia en español sobre una persona, lugar, concepto o hecho. Úsala para datos que debas verificar.",
        "parameters": {"query": {"type": "string", "description": "Qué buscar"}},
        "required": ["query"],
    },
    "get_exchange_rates": {
        "name": "get_exchange_rates",
        "description": "Tasas de cambio del día (ej. dólar a pesos colombianos).",
        "parameters": {
            "base": {"type": "string", "description": "Moneda base ISO, ej. USD"},
            "targets": {"type": "string", "description": "Monedas destino separadas por coma, ej. COP,EUR"},
        },
    },
    "calendar_list": {
        "name": "calendar_list",
        "description": "Consulta la agenda (Google Calendar) del usuario. Úsala para '¿qué tengo hoy/mañana/esta semana?' o para buscar un evento antes de moverlo o borrarlo.",
        "parameters": {
            "start_date": {"type": "string", "description": "Día inicial YYYY-MM-DD (vacío = hoy)"},
            "end_date": {"type": "string", "description": "Día final YYYY-MM-DD inclusive (vacío = mismo día)"},
            "query": {"type": "string", "description": "Texto a buscar en los eventos, opcional"},
        },
    },
    "calendar_create": {
        "name": "calendar_create",
        "description": "Crea un evento en Google Calendar del usuario. Si no dice la hora de fin, dura 1 hora. Solo fecha (sin hora) = evento de todo el día.",
        "parameters": {
            "title": {"type": "string", "description": "Título del evento"},
            "start": {"type": "string", "description": "Inicio 'YYYY-MM-DD HH:MM' (hora local) o 'YYYY-MM-DD' para todo el día"},
            "end": {"type": "string", "description": "Fin en el mismo formato, opcional"},
            "description": {"type": "string", "description": "Notas, opcional"},
            "location": {"type": "string", "description": "Lugar, opcional"},
        },
        "required": ["title", "start"],
    },
    "calendar_delete": {
        "name": "calendar_delete",
        "description": "Propone borrar un evento del calendario por su id (obtenlo con calendar_list). NO se borra hasta que el usuario confirme.",
        "parameters": {"event_id": {"type": "string", "description": "id del evento"}},
        "required": ["event_id"],
    },
}

# En un servidor, "abrir app" o "ejecutar comando" actuarían sobre el servidor, no
# sobre el PC del usuario: CAMI_PC_TOOLS=false las quita del alcance del LLM.
PC_TOOLS = ("open_app", "run_command")
PC_TOOLS_ENABLED = os.getenv("CAMI_PC_TOOLS", "true").strip().lower() not in ("0", "false", "no")
if not PC_TOOLS_ENABLED:
    for _name in PC_TOOLS:
        SCHEMAS.pop(_name, None)
