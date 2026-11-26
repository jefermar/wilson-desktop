"""
services/youtube.py — Encontrar videos reales de YouTube sin API key.

- Búsqueda: página pública de resultados (ytInitialData embebido).
- Último video de un canal: se ubica el canal por búsqueda y se lee su feed RSS
  oficial (https://www.youtube.com/feeds/videos.xml?channel_id=...), ordenado por fecha.

Si YouTube cambia el HTML de resultados, search_* devuelve lista vacía y la tool
cae a abrir la página de búsqueda.
"""

import json
import logging
import re
import xml.etree.ElementTree as ET
from urllib.parse import quote_plus

import httpx

logger = logging.getLogger("lyra.services.youtube")

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36",
    "Accept-Language": "es-CO,es;q=0.9",
}
# El VPS está en la UE: sin esto YouTube redirige a la pantalla de consentimiento
_COOKIES = {"SOCS": "CAI", "CONSENT": "YES+"}
_FILTER_CHANNELS = "EgIQAg%3D%3D"
_INITIAL_DATA_RE = re.compile(r"var ytInitialData = (\{.*?\});</script>", re.S)
_ATOM = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015"}


def search_url(query: str) -> str:
    return f"https://www.youtube.com/results?search_query={quote_plus(query)}"


def watch_url(video_id: str) -> str:
    return f"https://www.youtube.com/watch?v={video_id}"


def _text(node: dict | None) -> str:
    if not node:
        return ""
    return node.get("simpleText") or "".join(r.get("text", "") for r in node.get("runs", []))


def _walk(node, key: str):
    """Recorre el JSON y devuelve cada objeto bajo `key` (ej. videoRenderer)."""
    if isinstance(node, dict):
        for k, v in node.items():
            if k == key and isinstance(v, dict):
                yield v
            else:
                yield from _walk(v, key)
    elif isinstance(node, list):
        for item in node:
            yield from _walk(item, key)


async def _initial_data(url: str) -> dict:
    async with httpx.AsyncClient(timeout=12.0, headers=_HEADERS, cookies=_COOKIES, follow_redirects=True) as client:
        resp = await client.get(url)
    resp.raise_for_status()
    match = _INITIAL_DATA_RE.search(resp.text)
    return json.loads(match.group(1)) if match else {}


async def search_videos(query: str, limit: int = 5) -> list[dict]:
    data = await _initial_data(search_url(query))
    videos = []
    for v in _walk(data, "videoRenderer"):
        if not v.get("videoId"):
            continue
        videos.append({
            "title": _text(v.get("title")),
            "channel": _text(v.get("ownerText")),
            "duration": _text(v.get("lengthText")) or None,
            "published": _text(v.get("publishedTimeText")) or None,
            "url": watch_url(v["videoId"]),
        })
        if len(videos) >= limit:
            break
    return videos


async def find_channel(query: str) -> dict | None:
    data = await _initial_data(f"{search_url(query)}&sp={_FILTER_CHANNELS}")
    for c in _walk(data, "channelRenderer"):
        if c.get("channelId"):
            return {"id": c["channelId"], "title": _text(c.get("title"))}
    return None


async def latest_videos(channel_id: str, limit: int = 3) -> list[dict]:
    url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
    async with httpx.AsyncClient(timeout=12.0, headers=_HEADERS, follow_redirects=True) as client:
        resp = await client.get(url)
    resp.raise_for_status()
    root = ET.fromstring(resp.content)
    videos = []
    for entry in root.findall("a:entry", _ATOM)[:limit]:
        video_id = entry.findtext("yt:videoId", namespaces=_ATOM)
        videos.append({
            "title": entry.findtext("a:title", namespaces=_ATOM),
            "published": (entry.findtext("a:published", namespaces=_ATOM) or "")[:16].replace("T", " "),
            "url": watch_url(video_id),
        })
    return videos
