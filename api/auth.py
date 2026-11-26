"""
api/auth.py — Acceso con contraseña para despliegues públicos de Cami.

Si CAMI_ACCESS_TOKEN está definido, toda petición (salvo /health y el login)
necesita la cookie de sesión que se obtiene en /cami/login, o el header
X-Cami-Token con la contraseña (para scripts). Sin la variable, no se exige
nada: modo local.
"""

import hashlib
import hmac
import os

from fastapi import Request
from fastapi.responses import JSONResponse, RedirectResponse
from starlette.middleware.base import BaseHTTPMiddleware

COOKIE_NAME = "cami_session"
PUBLIC_PATHS = {"/health", "/cami/login", "/google/callback"}


def access_token() -> str:
    return os.getenv("CAMI_ACCESS_TOKEN", "").strip()


def session_value(token: str) -> str:
    """Valor de la cookie: derivado de la contraseña, nunca la contraseña en claro."""
    return hashlib.sha256(f"cami-session:{token}".encode()).hexdigest()


def is_valid_password(candidate: str) -> bool:
    token = access_token()
    return bool(token) and hmac.compare_digest(candidate.encode(), token.encode())


class AccessTokenMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        token = access_token()
        if not token or request.url.path in PUBLIC_PATHS or request.method == "OPTIONS":
            return await call_next(request)

        cookie = request.cookies.get(COOKIE_NAME, "")
        header = request.headers.get("x-cami-token", "")
        if hmac.compare_digest(cookie, session_value(token)) or (header and is_valid_password(header)):
            return await call_next(request)

        if request.method == "GET" and request.url.path in ("/", "/cami", "/wilson", "/wilson/optimizer"):
            return RedirectResponse("/cami/login", status_code=303)
        return JSONResponse({"detail": "No autorizado"}, status_code=401)
