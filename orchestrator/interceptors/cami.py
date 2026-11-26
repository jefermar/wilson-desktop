"""
orchestrator/interceptors/cami.py — Confirmación determinista de acciones de Cami.

Si hay una acción pendiente (comando, email, WhatsApp...) y el usuario responde
con una confirmación o cancelación explícita, se resuelve aquí sin pasar por el
LLM. El LLM solo puede *proponer* acciones; ejecutarlas depende del usuario.
"""

import json
import logging
import re
import unicodedata
from typing import Any, Dict, Optional

from tools import cami as cami_tools

logger = logging.getLogger("lyra.interceptors.cami")

_CONFIRM_RE = re.compile(
    r"^(si|sip|confirmo|confirmado|dale|hazlo|ejecuta(lo)?|envia(lo|la)?|manda(lo|la)?|"
    r"adelante|de una|ok|okay|listo|claro|por favor)\b"
)
_CANCEL_RE = re.compile(r"^(no|cancela(r|lo|la)?|olvida(lo|la)?|detente|para|mejor no)\b")


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFD", text.lower())
    text = "".join(c for c in text if unicodedata.category(c) != "Mn")
    return re.sub(r"[^\w\s]", "", text).strip()


_CURRENCY_RE = re.compile(r"\b(dolar|dolares|euro|euros|divisa|divisas|trm|tasa de cambio)\b")


_WEATHER_RE = re.compile(r"\b(clima|tiempo hace|temperatura|llover|llueve|lluvia|pronostico|calor|frio)\b")


def _inject_verified(context: Dict[str, Any], content: str) -> None:
    messages = context.get("messages")
    if messages and messages[-1].get("role") == "user":
        messages.insert(len(messages) - 1, {"role": "system", "content": content})


async def _prefetch_verified_data(text: str, context: Dict[str, Any]) -> None:
    """Para preguntas de cifras volátiles, consulta la fuente antes del LLM e inyecta
    el dato: los modelos pequeños a veces responden de memoria con cifras inventadas."""
    if _WEATHER_RE.search(text):
        data = await cami_tools.get_weather("")
        if data.get("success"):
            _inject_verified(context, "DATO VERIFICADO del clima en la ciudad del usuario (get_weather): "
                             + json.dumps(data, ensure_ascii=False)
                             + ". Si pregunta por OTRA ciudad, llama get_weather con esa ciudad; si no, usa este dato.")
    if not _CURRENCY_RE.search(text):
        return
    data = await cami_tools.get_exchange_rates("USD", "COP,EUR")
    rates = data.get("rates") or {}
    if not data.get("success") or "COP" not in rates:
        return
    # Cifras ya formateadas (punto de miles, sin decimales): con el float crudo
    # (3182.996886) los modelos confundían el separador y decían "31.830".
    def cop(value: float) -> str:
        return f"{round(value):,}".replace(",", ".")
    lines = [f"1 dólar (USD) = {cop(rates['COP'])} pesos colombianos"]
    if rates.get("EUR"):
        lines.append(f"1 euro (EUR) = {cop(rates['COP'] / rates['EUR'])} pesos colombianos")
    _inject_verified(context, f"DATO VERIFICADO de tasas de cambio ({data.get('updated')}): " + "; ".join(lines)
                     + ". Cita estas cifras tal cual; para conversiones multiplica por ellas.")


_THERMAL_RE = re.compile(
    r"\b(temperaturas?|cali?ent\w*|calor|sobrecali?ent\w*|ventilador(es)?|enfri\w*|grados|termic\w*|"
    r"cpu|gpu|procesador|grafica|rpm|turbo|fans?)\b"
)


_HISTORY_RE = re.compile(
    r"\b(resumen|resume|historial|ultima hora|ultimas? \d+ horas?|como (estuvo|ha estado|le fue))\b"
)


async def _prefetch_thermal(text: str, context: Dict[str, Any]) -> None:
    """Wilson: ante preguntas térmicas, lee los sensores antes del LLM para que
    nunca responda temperaturas de memoria."""
    from tools import wilson
    if _HISTORY_RE.search(text):
        m = re.search(r"(\d+)\s*horas?", text)
        if m:
            hours = float(m.group(1))
        elif re.search(r"\bhoy\b", text):
            now = wilson.local_now()
            hours = max(0.5, now.hour + now.minute / 60)
        else:
            hours = 1.0
        hist = await wilson.get_thermal_history(hours=hours)
        _inject_verified(context, f"DATO VERIFICADO del historial térmico de las últimas {hours:g} h "
                         "(get_thermal_history): " + json.dumps(hist, ensure_ascii=False)
                         + ". Resume SOLO con estas cifras; si un dato es null o no aparece, no lo menciones "
                           "ni lo inventes. Si hay pocas muestras, dilo.")
    if not _THERMAL_RE.search(text):
        return
    data = await wilson.get_thermal_status(include_processes=False)
    _inject_verified(context, "DATO VERIFICADO del estado térmico AHORA (get_thermal_status): "
                     + json.dumps(data, ensure_ascii=False)
                     + ". Usa estas cifras; llama herramientas solo si hace falta actuar o ver procesos/historial.")


async def pre_llm_interceptor(project_id: str, intent_name: str, args: Dict[str, Any], context: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if project_id not in ("cami", "wilson"):
        return None

    user_id = str((context.get("user_data") or {}).get("external_user_id") or "default")
    pending = cami_tools.get_latest_pending(user_id)
    if not pending:
        await _prefetch_verified_data(_normalize(context.get("user_text") or ""), context)
        if project_id == "wilson":
            await _prefetch_thermal(_normalize(context.get("user_text") or ""), context)
        return None

    text = _normalize(context.get("user_text") or "")
    # Solo respuestas cortas cuentan como confirmación: "sí, pero cambia X" va al LLM.
    if len(text.split()) > 4:
        return None

    if _CONFIRM_RE.match(text):
        logger.info(f"[cami] Usuario confirmó acción #{pending['id']} ({pending['kind']})")
        result = await cami_tools.execute_pending(pending)
        return {"reply": result}

    if _CANCEL_RE.match(text):
        cami_tools.resolve_pending(pending["id"], "cancelled")
        logger.info(f"[cami] Usuario canceló acción #{pending['id']}")
        return {"reply": "Cancelado, no hice nada."}

    return None
