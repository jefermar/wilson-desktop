"""
main.py — Lyra Microservice Entry Point

... [TRUNCATED FOR BREVITY - ANALISIS COMMENTS] ...
"""

import logging
import sys
from pathlib import Path
from contextlib import asynccontextmanager

from dotenv import load_dotenv
load_dotenv()  # Must be before any os.getenv() calls in other modules

import httpx
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from core.config import settings
from api.routers.main import router
from api.routers.admin import admin_router
from api.routers.browser_voice import browser_voice_router
from api.routers.tts import router as tts_router
from api.routers.cami import cami_router
from api.routers.wilson import wilson_router
from api.routers.optimizer import optimizer_router
from api.middleware import RateLimitMiddleware
from api.auth import AccessTokenMiddleware

# ── Logging ──────────────────────────────────────────────────────
from core.logger import setup_logger

logger = setup_logger("lyra.main")


# ── Lifespan: load model once at startup ─────────────────────────
@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    FastAPI lifespan event.
    Loads the GGUF model into memory at startup.
    """
    model_path = settings.get_absolute_model_path()
    model_file = Path(model_path)

    from core.llm_engine import LLMEngine

    if not model_file.exists():
        logger.warning(f"Model file not found: {model_path}. Lyra will run in API-only mode (OpenRouter/OpenAI).")

    engine = LLMEngine(
        model_path=str(model_file),
        n_ctx=settings.MODEL_N_CTX,
        n_gpu_layers=settings.MODEL_N_GPU_LAYERS,
        n_threads=settings.MODEL_N_THREADS,
    )
    app.state.llm_engine = engine

    # ── Tool Registries: initialize once for each project ──
    from orchestrator.tool_registry import ToolRegistry
    app.state.tool_registries = {
        "cami": ToolRegistry.for_project("cami"),
        "wilson": ToolRegistry.for_project("wilson"),
    }
    logger.info(f"Tool Registries initialized: {list(app.state.tool_registries.keys())}")

    logger.info(f"LLM Provider: {settings.LLM_PROVIDER} | Model: {settings.OPENAI_MODEL}")

    # Fail-fast: detectar credencial LLM ausente al arrancar, no en la primera
    # llamada real de un usuario (causa del 401 "Missing Authentication header").
    if not settings.llm_api_key():
        expected = settings.llm_api_key_name()
        logger.error(
            "LLM_PROVIDER=%s pero %s esta vacio/ausente. Las llamadas al LLM "
            "fallaran con 401. Configura %s en el .env del servidor.",
            settings.LLM_PROVIDER, expected, expected,
        )
    elif settings.LLM_PROVIDER == "openrouter" and not settings.OPENROUTER_API_KEY.startswith("sk-or"):
        logger.error(
            "LLM_PROVIDER=openrouter pero OPENROUTER_API_KEY no parece una key de "
            "OpenRouter (esperado prefijo 'sk-or-'). Revisa que no sea una key de OpenAI."
        )

    logger.info(f"Lyra running on http://{settings.HOST}:{settings.PORT}")
    
    app.state.is_running = True

    # ── Wilson: monitor térmico en segundo plano (historial + alertas) ──
    import asyncio as _asyncio
    from tools.wilson import start_monitor
    from services import hardware
    _asyncio.create_task(start_monitor(app.state))
    from services import tray
    tray.start(f"http://127.0.0.1:{settings.PORT}/wilson")
    logger.info(f"[Wilson] Monitor térmico activo | ventiladores: {hardware.fan_backend() or 'sin control'} "
                f"| admin={hardware.is_admin()}")

    # Initialize TTS cache for generated audio files
    app.state.tts_cache = {}

    # ── Shared httpx client for backend calls (reuses TCP connections) ──
    app.state.http_client = httpx.AsyncClient(timeout=60.0)
    
    # ── PUSHER: TRANSMITIR LA PERSONALIDAD EN TIEMPO REAL ──
    try:
        import asyncio
        from orchestrator.context_builder import load_project_config
        from core.voice_engine import get_voice_engine
        from core.pusher import get_pusher_client
        
        pusher_client = get_pusher_client()
        
        # ── PRE-WARM VOICES (Lyra & Nexo) ──
        async def warm_voices():
            engine = get_voice_engine()
            # Inicializamos ambas voces (Lyra: es-BO-SofiaNeural, Nexo: es-CL-LorenzoNeural)
            # Simplemente hacemos un stream corto vacío para "despertar" la conexión con edge-tts
            voices_to_warm = ["es-BO-SofiaNeural", "es-CL-LorenzoNeural"]
            for v in voices_to_warm:
                try:
                    async for _ in engine.synthesize_stream(" ", voice=v):
                        break
                    logger.info(f"[VoiceEngine] Voz pre-calentada: {v}")
                except Exception:
                    pass

        asyncio.create_task(warm_voices())

        # ── INITIAL POWER STATUS BROADCAST ──
        try:
            from api.routers.admin.config import _get_config_value
            is_maintenance = _get_config_value("maintenance_mode", False)
            if pusher_client:
                pusher_client.trigger('lyra-channel', 'power_status_updated', {
                    'isPoweredOn': not is_maintenance,
                    'status': 'maintenance' if is_maintenance else 'online'
                })
                logger.info(f"[Pusher] Estado inicial emitido: {'OFF' if is_maintenance else 'ON'}")
        except Exception:
            pass

    except Exception as e:
        logger.warning(f"[Pusher] Error al configurar websocket: {e}")

    yield

    # Cleanup
    logger.info("Shutting down Lyra...")
    
    # ── SHUTDOWN BROADCAST ──
    try:
        pusher_client = get_pusher_client()
        if pusher_client:
            pusher_client.trigger('lyra-channel', 'power_status_updated', {
                'isPoweredOn': False,
                'status': 'offline'
            })
    except Exception:
        pass

    app.state.is_running = False
    app.state.llm_engine = None
    if hasattr(app.state, "http_client"):
        await app.state.http_client.aclose()


# ── FastAPI app ──────────────────────────────────────────────────
app = FastAPI(
    title="Lyra — AI Microservice",
    description="Autonomous AI assistant with built-in admin, LLM engine, and tool calling",
    version="1.0.0",
    lifespan=lifespan,
)

# Rate limiting (inner middleware)
app.add_middleware(RateLimitMiddleware, max_requests=100, window_seconds=60)

# Contraseña de acceso si CAMI_ACCESS_TOKEN está definido (despliegue público)
app.add_middleware(AccessTokenMiddleware)

# CORS — outermost middleware to ensure headers are present even on errors
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Routes
app.include_router(router)
app.include_router(admin_router)
app.include_router(browser_voice_router)   # Browser voice STT/TTS (/voice/transcribe, /voice/synthesize)
app.include_router(tts_router)             # Serve generated MP3 files (/tts/{audio_id})
app.include_router(cami_router)            # Cami personal assistant UI (/cami)
app.include_router(wilson_router)          # Wilson: asistente + control térmico (/wilson)
app.include_router(optimizer_router)       # Optimizador del PC (/wilson/optimizer)
@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    import json
    body = await request.body()
    try:
        body_str = body.decode()
    except:
        body_str = str(body)
    
    logger.error(f"❌ 422 VALIDATION ERROR: {exc.errors()}")
    logger.error(f"👉 REQUEST BODY: {body_str}")
    
    return JSONResponse(
        status_code=422,
        content={"detail": exc.errors(), "body": body_str},
    )


# ── Run with uvicorn ─────────────────────────────────────────────
if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "main:app",
        host=settings.HOST,
        port=settings.PORT,
        reload=False,
        log_level="info",
    )
