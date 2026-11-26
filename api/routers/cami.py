"""
api/routers/cami.py — Interfaz web de Cami (chat + voz) en GET /cami.

La página usa los endpoints existentes:
  POST /voice/transcribe  — audio del micrófono → texto
  POST /chat              — mensaje → respuesta (+ audio_url con voice=true)

Con CAMI_ACCESS_TOKEN definido, /cami/login pide la contraseña (ver api/auth.py).
"""

import asyncio
import html
import os
from pathlib import Path

from fastapi import APIRouter, Form, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse

from api.auth import COOKIE_NAME, access_token, is_valid_password, session_value

cami_router = APIRouter(tags=["Cami"])

_UI_PATH = Path(__file__).parent.parent.parent / "static" / "cami" / "index.html"
_SESSION_DAYS = 30

_LOGIN_HTML = """<!doctype html>
<html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Cami</title>
<style>
  body {{ margin:0; min-height:100vh; display:grid; place-items:center; background:#0b0f17;
         color:#e6edf7; font:15px/1.5 system-ui, "Segoe UI", sans-serif; }}
  form {{ display:flex; flex-direction:column; gap:12px; width:min(320px, calc(100vw - 32px)); }}
  h1 {{ margin:0 0 8px; letter-spacing:.5px; font-size:20px; text-align:center; }}
  input, button {{ padding:12px 14px; border-radius:12px; font:inherit; border:1px solid #1f2a3d; }}
  input {{ background:#121826; color:#e6edf7; }}
  button {{ background:#0ea5e9; color:#fff; border:0; cursor:pointer; }}
  p {{ color:#f87171; margin:0; text-align:center; }}
</style></head>
<body><form method="post" action="/cami/login">
  <h1>CAMI</h1>
  <input type="password" name="password" placeholder="Contraseña" autofocus required>
  <button>Entrar</button>{error}
</form></body></html>"""


@cami_router.get("/", include_in_schema=False)
async def root():
    return RedirectResponse("/wilson")


@cami_router.get("/cami", include_in_schema=False)
async def cami_ui():
    # no-cache: el navegador revalida siempre, así un despliegue nuevo se ve al recargar
    return FileResponse(_UI_PATH, headers={"Cache-Control": "no-cache"})


@cami_router.get("/cami/login", include_in_schema=False)
async def login_page():
    if not access_token():
        return RedirectResponse("/cami", status_code=303)
    return HTMLResponse(_LOGIN_HTML.format(error=""))


@cami_router.post("/cami/login", include_in_schema=False)
async def login(request: Request, password: str = Form("")):
    if not is_valid_password(password):
        await asyncio.sleep(1)  # frena intentos por fuerza bruta
        return HTMLResponse(_LOGIN_HTML.format(error="<p>Contraseña incorrecta</p>"), status_code=401)

    response = RedirectResponse("/cami", status_code=303)
    response.set_cookie(
        COOKIE_NAME,
        session_value(access_token()),
        max_age=_SESSION_DAYS * 86400,
        httponly=True,
        secure=request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https",
        samesite="strict",
    )
    return response


# ── Google (OAuth) ───────────────────────────────────────────────────────────

def _google_redirect_uri(request: Request) -> str:
    override = os.getenv("GOOGLE_REDIRECT_URI", "").strip()
    if override:
        return override
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme
    host = request.headers.get("host") or request.url.netloc
    return f"{proto}://{host}/google/callback"


_MESSAGE_HTML = """<!doctype html>
<html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Cami</title>
<style>
  body {{ margin:0; min-height:100vh; display:grid; place-items:center; background:#0b0f17;
         color:#e6edf7; font:15px/1.5 system-ui, "Segoe UI", sans-serif; }}
  main {{ width:min(420px, calc(100vw - 32px)); text-align:center; }}
  a {{ color:#38bdf8; }}
</style></head>
<body><main><h1>CAMI</h1><p>{message}</p><a href="/cami">Volver a Cami</a></main></body></html>"""


def _google_page(message: str) -> HTMLResponse:
    return HTMLResponse(_MESSAGE_HTML.format(message=html.escape(message)))


@cami_router.get("/google/connect", include_in_schema=False)
async def google_connect(request: Request, user_id: str = "jefer"):
    from services import google_api
    if not google_api.is_configured():
        return _google_page("Falta configurar GOOGLE_CLIENT_ID y GOOGLE_CLIENT_SECRET en el servidor.")
    return RedirectResponse(google_api.build_auth_url(user_id, _google_redirect_uri(request)))


@cami_router.get("/google/callback", include_in_schema=False)
async def google_callback(request: Request, code: str = "", state: str = "", error: str = ""):
    # Ruta pública (Google redirige sin la cookie SameSite=Strict): la protege el
    # `state`, que solo se genera desde /google/connect con sesión iniciada.
    from services import google_api
    if error:
        return _google_page(f"Google canceló la conexión ({error}).")
    user_id = google_api.consume_state(state)
    if not user_id or not code:
        return _google_page("Enlace vencido o inválido. Vuelve a intentar desde Cami.")
    try:
        email = await google_api.exchange_code(user_id, code, _google_redirect_uri(request))
    except Exception as e:
        return _google_page(f"No pude conectar la cuenta: {e}")
    return _google_page(f"✅ Google conectado: {email}. Ya puedo ver y llenar tu agenda.")


@cami_router.get("/google/status", include_in_schema=False)
async def google_status(user_id: str = "jefer"):
    from services import google_api
    return {"configured": google_api.is_configured(), "email": google_api.connected_email(user_id)}
