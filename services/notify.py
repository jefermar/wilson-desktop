"""
services/notify.py — Avisos de Wilson fuera de la página.

  - Windows: notificación del sistema (siempre).
  - Telegram: si hay WILSON_TELEGRAM_TOKEN y WILSON_TELEGRAM_CHAT_ID en .env.
  - WhatsApp (Meta Cloud API): si hay WHATSAPP_API_TOKEN, WHATSAPP_PHONE_NUMBER_ID y
    WILSON_WHATSAPP_TO. Meta solo entrega texto libre si escribiste al número del bot
    en las últimas 24 h; por eso Telegram es la opción recomendada.

Para no llenar el celular, los avisos del mismo tipo se limitan a uno cada
WILSON_ALERT_COOLDOWN_MIN minutos (15 por defecto).
"""

import asyncio
import logging
import os
import time
from typing import Dict

import httpx

from services import pc_control

logger = logging.getLogger("lyra.notify")

COOLDOWN_MIN = int(os.getenv("WILSON_ALERT_COOLDOWN_MIN", "15"))
_last_sent: Dict[str, float] = {}


def channels() -> Dict[str, bool]:
    return {
        "windows": True,
        "telegram": bool(os.getenv("WILSON_TELEGRAM_TOKEN") and os.getenv("WILSON_TELEGRAM_CHAT_ID")),
        "whatsapp": bool(os.getenv("WHATSAPP_API_TOKEN") and os.getenv("WHATSAPP_PHONE_NUMBER_ID")
                         and os.getenv("WILSON_WHATSAPP_TO")),
    }


async def _telegram(text: str) -> bool:
    token, chat = os.getenv("WILSON_TELEGRAM_TOKEN"), os.getenv("WILSON_TELEGRAM_CHAT_ID")
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.post(f"https://api.telegram.org/bot{token}/sendMessage",
                              json={"chat_id": chat, "text": text})
    return r.status_code == 200


async def _whatsapp(text: str) -> bool:
    version = os.getenv("WHATSAPP_GRAPH_VERSION", "v19.0")
    url = f"https://graph.facebook.com/{version}/{os.getenv('WHATSAPP_PHONE_NUMBER_ID')}/messages"
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.post(url, headers={"Authorization": f"Bearer {os.getenv('WHATSAPP_API_TOKEN')}"},
                              json={"messaging_product": "whatsapp", "to": os.getenv("WILSON_WHATSAPP_TO"),
                                    "type": "text", "text": {"body": text}})
    return r.status_code == 200


async def send(title: str, message: str, kind: str = "general", force: bool = False) -> Dict[str, bool]:
    """Envía por todos los canales configurados. Devuelve qué canal funcionó."""
    if not force and time.time() - _last_sent.get(kind, 0) < COOLDOWN_MIN * 60:
        return {}
    _last_sent[kind] = time.time()
    available = channels()
    sent = {"windows": await asyncio.to_thread(pc_control.windows_toast, title, message)}
    text = f"🤖 Wilson — {title}\n{message}"
    for name, fn in (("telegram", _telegram), ("whatsapp", _whatsapp)):
        if available[name]:
            try:
                sent[name] = await fn(text)
            except Exception as e:
                logger.warning(f"[notify] {name}: {e}")
                sent[name] = False
    return sent
