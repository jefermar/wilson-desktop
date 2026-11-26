"""
services/google_api.py — OAuth de Google y cliente de Calendar para Cami.

Flujo:
  1. /google/connect   → redirige al consentimiento de Google (api/routers/cami.py)
  2. /google/callback  → canjea el code por tokens y guarda el refresh_token
  3. Las tools piden un access_token válido con get_access_token(user_id),
     que lo renueva solo cuando vence.

Tokens en SQLite (data/cami.db, tabla google_tokens), junto a la memoria de Cami.
Requiere GOOGLE_CLIENT_ID y GOOGLE_CLIENT_SECRET (cliente OAuth "Web application").
"""

import logging
import os
import secrets
import time
from datetime import date, datetime, timedelta
from typing import Optional
from urllib.parse import urlencode

import httpx

from tools.cami import LOCAL_TZ, TIMEZONE, _db

logger = logging.getLogger("lyra.services.google")

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
CALENDAR_URL = "https://www.googleapis.com/calendar/v3/calendars/primary/events"

SCOPES = [
    "openid",
    "email",
    "https://www.googleapis.com/auth/calendar.events",
]

_STATE_TTL_SEC = 600
_pending_states: dict[str, tuple[str, float]] = {}  # state -> (user_id, created)


class GoogleNotConnected(Exception):
    pass


def _client_id() -> str:
    return os.getenv("GOOGLE_CLIENT_ID", "").strip()


def _client_secret() -> str:
    return os.getenv("GOOGLE_CLIENT_SECRET", "").strip()


def is_configured() -> bool:
    return bool(_client_id() and _client_secret())


def _init_db() -> None:
    with _db() as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS google_tokens (
                user_id TEXT PRIMARY KEY,
                email TEXT,
                refresh_token TEXT NOT NULL,
                access_token TEXT,
                expires_at REAL,
                scopes TEXT,
                updated_at TEXT NOT NULL
            )"""
        )


_init_db()


# ── OAuth ────────────────────────────────────────────────────────────────────

def build_auth_url(user_id: str, redirect_uri: str) -> str:
    now = time.time()
    for s, (_, created) in list(_pending_states.items()):
        if now - created > _STATE_TTL_SEC:
            _pending_states.pop(s, None)
    state = secrets.token_urlsafe(24)
    _pending_states[state] = (user_id, now)
    params = {
        "client_id": _client_id(),
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "access_type": "offline",
        "prompt": "consent",  # garantiza refresh_token aunque ya se haya autorizado antes
        "include_granted_scopes": "true",
        "state": state,
    }
    return f"{AUTH_URL}?{urlencode(params)}"


def consume_state(state: str) -> Optional[str]:
    entry = _pending_states.pop(state, None)
    if not entry or time.time() - entry[1] > _STATE_TTL_SEC:
        return None
    return entry[0]


async def exchange_code(user_id: str, code: str, redirect_uri: str) -> str:
    """Canjea el code, guarda los tokens y devuelve el email de la cuenta."""
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(TOKEN_URL, data={
            "code": code,
            "client_id": _client_id(),
            "client_secret": _client_secret(),
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        })
        resp.raise_for_status()
        tokens = resp.json()
        info = await client.get(USERINFO_URL, headers={"Authorization": f"Bearer {tokens['access_token']}"})
        email = info.json().get("email", "") if info.status_code == 200 else ""

    if not tokens.get("refresh_token"):
        raise RuntimeError("Google no devolvió refresh_token")
    with _db() as conn:
        conn.execute(
            """INSERT INTO google_tokens (user_id, email, refresh_token, access_token, expires_at, scopes, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(user_id) DO UPDATE SET email=excluded.email, refresh_token=excluded.refresh_token,
                 access_token=excluded.access_token, expires_at=excluded.expires_at,
                 scopes=excluded.scopes, updated_at=excluded.updated_at""",
            (user_id, email, tokens["refresh_token"], tokens["access_token"],
             time.time() + tokens.get("expires_in", 3600) - 60, tokens.get("scope", ""),
             datetime.now().isoformat(timespec="seconds")),
        )
    logger.info(f"[google] Cuenta conectada para {user_id}: {email}")
    return email


async def get_access_token(user_id: str) -> str:
    with _db() as conn:
        row = conn.execute("SELECT * FROM google_tokens WHERE user_id = ?", (user_id,)).fetchone()
    if not row:
        raise GoogleNotConnected()
    if row["access_token"] and (row["expires_at"] or 0) > time.time():
        return row["access_token"]

    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(TOKEN_URL, data={
            "client_id": _client_id(),
            "client_secret": _client_secret(),
            "refresh_token": row["refresh_token"],
            "grant_type": "refresh_token",
        })
    if resp.status_code in (400, 401):
        # refresh_token revocado o vencido: hay que volver a conectar
        logger.warning(f"[google] refresh falló para {user_id}: {resp.text[:200]}")
        with _db() as conn:
            conn.execute("DELETE FROM google_tokens WHERE user_id = ?", (user_id,))
        raise GoogleNotConnected()
    resp.raise_for_status()
    tokens = resp.json()
    with _db() as conn:
        conn.execute(
            "UPDATE google_tokens SET access_token = ?, expires_at = ?, updated_at = ? WHERE user_id = ?",
            (tokens["access_token"], time.time() + tokens.get("expires_in", 3600) - 60,
             datetime.now().isoformat(timespec="seconds"), user_id),
        )
    return tokens["access_token"]


def connected_email(user_id: str) -> Optional[str]:
    with _db() as conn:
        row = conn.execute("SELECT email FROM google_tokens WHERE user_id = ?", (user_id,)).fetchone()
    return (row["email"] or "conectada") if row else None


# ── Calendar ─────────────────────────────────────────────────────────────────

def parse_local(value: str) -> datetime | date:
    """'YYYY-MM-DD' → date (todo el día); 'YYYY-MM-DD HH:MM' o ISO → datetime en LOCAL_TZ."""
    value = value.strip().replace("T", " ")
    if len(value) == 10:
        return date.fromisoformat(value)
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=LOCAL_TZ)


def _event_time(value: datetime | date) -> dict:
    if isinstance(value, datetime):
        return {"dateTime": value.isoformat(), "timeZone": TIMEZONE}
    return {"date": value.isoformat()}


def _simplify(event: dict) -> dict:
    start, end = event.get("start", {}), event.get("end", {})
    return {
        "id": event.get("id"),
        "title": event.get("summary", "(sin título)"),
        "start": start.get("dateTime", start.get("date")),
        "end": end.get("dateTime", end.get("date")),
        "all_day": "date" in start,
        "location": event.get("location"),
        "description": (event.get("description") or "")[:300] or None,
        "link": event.get("htmlLink"),
    }


async def _request(user_id: str, method: str, url: str, **kwargs) -> httpx.Response:
    token = await get_access_token(user_id)
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.request(method, url, headers={"Authorization": f"Bearer {token}"}, **kwargs)
    resp.raise_for_status()
    return resp


async def list_events(user_id: str, start: datetime, end: datetime, query: str = "") -> list[dict]:
    params = {
        "timeMin": start.isoformat(),
        "timeMax": end.isoformat(),
        "singleEvents": "true",
        "orderBy": "startTime",
        "maxResults": 50,
        "timeZone": TIMEZONE,
    }
    if query:
        params["q"] = query
    resp = await _request(user_id, "GET", CALENDAR_URL, params=params)
    return [_simplify(e) for e in resp.json().get("items", [])]


async def create_event(user_id: str, title: str, start: datetime | date, end: datetime | date,
                       description: str = "", location: str = "") -> dict:
    body = {"summary": title, "start": _event_time(start), "end": _event_time(end)}
    if description:
        body["description"] = description
    if location:
        body["location"] = location
    resp = await _request(user_id, "POST", CALENDAR_URL, json=body)
    return _simplify(resp.json())


async def get_event(user_id: str, event_id: str) -> dict:
    resp = await _request(user_id, "GET", f"{CALENDAR_URL}/{event_id}")
    return _simplify(resp.json())


async def delete_event(user_id: str, event_id: str) -> None:
    await _request(user_id, "DELETE", f"{CALENDAR_URL}/{event_id}")


def day_bounds(day: date) -> tuple[datetime, datetime]:
    start = datetime(day.year, day.month, day.day, tzinfo=LOCAL_TZ)
    return start, start + timedelta(days=1)
