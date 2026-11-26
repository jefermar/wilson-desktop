"""
services/info_api.py — Fuentes de información para que Cami responda directamente.

Todas gratuitas y sin API key:
  - Clima: Open-Meteo (geocoding + forecast)
  - Noticias: Google News RSS (español, Colombia)
  - Conocimiento general: Wikipedia en español
  - Divisas: open.er-api.com
"""

import logging
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from urllib.parse import quote

import httpx

logger = logging.getLogger("lyra.services.info")

_HEADERS = {"User-Agent": "Cami/1.0 (asistente personal; https://cami.changosdev.com)"}
_TIMEOUT = 10.0

# Códigos WMO de Open-Meteo → descripción
_WMO_ES = {
    0: "despejado", 1: "mayormente despejado", 2: "parcialmente nublado", 3: "nublado",
    45: "niebla", 48: "niebla con escarcha",
    51: "llovizna ligera", 53: "llovizna", 55: "llovizna intensa",
    56: "llovizna helada", 57: "llovizna helada intensa",
    61: "lluvia ligera", 63: "lluvia", 65: "lluvia fuerte",
    66: "lluvia helada", 67: "lluvia helada fuerte",
    71: "nieve ligera", 73: "nieve", 75: "nieve fuerte", 77: "granizo fino",
    80: "chubascos ligeros", 81: "chubascos", 82: "chubascos fuertes",
    85: "chubascos de nieve", 86: "chubascos de nieve fuertes",
    95: "tormenta", 96: "tormenta con granizo", 99: "tormenta fuerte con granizo",
}


async def _get(url: str, **params) -> httpx.Response:
    async with httpx.AsyncClient(timeout=_TIMEOUT, headers=_HEADERS, follow_redirects=True) as client:
        resp = await client.get(url, params=params or None)
    resp.raise_for_status()
    return resp


async def weather(city: str) -> dict:
    geo = (await _get("https://geocoding-api.open-meteo.com/v1/search",
                      name=city, count=1, language="es", format="json")).json()
    places = geo.get("results") or []
    if not places:
        return {"success": False, "error": f"No encontré la ciudad '{city}'"}
    place = places[0]
    data = (await _get(
        "https://api.open-meteo.com/v1/forecast",
        latitude=place["latitude"], longitude=place["longitude"], timezone="auto", forecast_days=3,
        current="temperature_2m,apparent_temperature,relative_humidity_2m,precipitation,weather_code,wind_speed_10m",
        daily="weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,uv_index_max",
    )).json()
    cur, daily = data.get("current", {}), data.get("daily", {})
    forecast = [
        {
            "date": day,
            "condition": _WMO_ES.get(daily["weather_code"][i], "variable"),
            "max_c": daily["temperature_2m_max"][i],
            "min_c": daily["temperature_2m_min"][i],
            "rain_probability_pct": daily["precipitation_probability_max"][i],
            "uv_max": daily["uv_index_max"][i],
        }
        for i, day in enumerate(daily.get("time", []))
    ]
    return {
        "success": True,
        "place": ", ".join(p for p in (place.get("name"), place.get("admin1"), place.get("country")) if p),
        "now": {
            "time": cur.get("time"),
            "condition": _WMO_ES.get(cur.get("weather_code"), "variable"),
            "temperature_c": cur.get("temperature_2m"),
            "feels_like_c": cur.get("apparent_temperature"),
            "humidity_pct": cur.get("relative_humidity_2m"),
            "precipitation_mm": cur.get("precipitation"),
            "wind_kmh": cur.get("wind_speed_10m"),
        },
        "forecast": forecast,
    }


async def news(topic: str = "", limit: int = 5) -> dict:
    if topic:
        url = f"https://news.google.com/rss/search?q={quote(topic)}&hl=es-419&gl=CO&ceid=CO:es-419"
    else:
        url = "https://news.google.com/rss?hl=es-419&gl=CO&ceid=CO:es-419"
    root = ET.fromstring((await _get(url)).content)
    items = []
    for item in root.iter("item"):
        title = item.findtext("title") or ""
        source = item.findtext("source") or ""
        # Google News añade " - Fuente" al título
        if source and title.endswith(f" - {source}"):
            title = title[: -len(source) - 3]
        pub = item.findtext("pubDate")
        try:
            pub = parsedate_to_datetime(pub).strftime("%Y-%m-%d %H:%M") if pub else None
        except (TypeError, ValueError):
            pass
        # Sin el link: las URLs de Google News son largas y gastan tokens del LLM
        items.append({"title": title, "source": source, "published": pub})
        if len(items) >= limit:
            break
    return {"success": True, "topic": topic or "titulares Colombia", "items": items}


async def wikipedia(query: str) -> dict:
    search = (await _get("https://es.wikipedia.org/w/api.php", action="query", list="search",
                         srsearch=query, srlimit=1, format="json")).json()
    hits = search.get("query", {}).get("search", [])
    if not hits:
        return {"success": False, "error": f"Sin resultados en Wikipedia para '{query}'"}
    title = hits[0]["title"]
    summary = (await _get(f"https://es.wikipedia.org/api/rest_v1/page/summary/{quote(title)}")).json()
    return {
        "success": True,
        "title": summary.get("title", title),
        "summary": (summary.get("extract") or "")[:800],
        "url": summary.get("content_urls", {}).get("desktop", {}).get("page"),
    }


async def exchange_rates(base: str = "USD", targets: str = "COP,EUR,USD") -> dict:
    base = base.upper().strip() or "USD"
    data = (await _get(f"https://open.er-api.com/v6/latest/{quote(base)}")).json()
    if data.get("result") != "success":
        return {"success": False, "error": f"No tengo tasas para {base}"}
    wanted = [t.strip().upper() for t in targets.split(",") if t.strip() and t.strip().upper() != base]
    rates = {t: data["rates"][t] for t in wanted if t in data.get("rates", {})}
    return {"success": True, "base": base, "rates": rates, "updated": data.get("time_last_update_utc")}
