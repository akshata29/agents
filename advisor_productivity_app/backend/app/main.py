"""Advisor Productivity App - FastAPI backend (GA Microsoft Agent Framework, keyless, privacy-first).

Application entry point. The data order is fixed: audio -> Azure AI Speech -> managed Azure AI Language PII redaction ->
only redacted text reaches the analysis agents, the state store, the logs and the responses.

Identity is the shared bearer-token validator (``Authorization: Bearer``); there is no sample user outside explicit local
development and no spoofable EasyAuth principal header is trusted. Every secret-free client is built in the lifespan
(:class:`app.runtime.AdvisorRuntime`); a service that is not configured answers with an explicit, content-free denial.
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, Optional

import structlog
from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse

# Local development only: ``backend/.env`` feeds the process environment (never overrides a real environment value).
load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=False)

from app import __version__  # noqa: E402
from app.api import entity_pii, history, orchestration, summary  # noqa: E402
from app.errors import ContentFreeErrorMiddleware  # noqa: E402
from app.infra.settings import get_settings  # noqa: E402
from app.observability import init_observability  # noqa: E402
from app.routers import recommendations, sentiment, transcription  # noqa: E402
from app.runtime import AdvisorRuntime, peek_runtime, set_runtime  # noqa: E402
from app.services.orchestration_service import OrchestrationService, set_service  # noqa: E402

logger = structlog.get_logger(__name__)

# Fails fast: a production-like process with compliance/approval disabled (or a dev-only switch on) does not start.
settings = get_settings()

SERVICE_NAME = "Advisor Productivity API"
SERVICE_STATUS_PAYLOAD: Dict[str, str] = {"name": SERVICE_NAME, "version": __version__, "status": "running"}

# Path prefixes owned by API routers: an unknown route below them is a JSON 404, never the SPA shell.
_API_PREFIXES = (
    "api/",
    "transcription/",
    "sentiment/",
    "recommendations/",
    "summary/",
    "entity-pii/",
    "orchestration/",
    "history/",
)


def _resolve_frontend_dist_path() -> Optional[Path]:
    """Locate the built frontend assets directory for SPA hosting."""
    candidates = []

    env_path = os.getenv("FRONTEND_DIST_PATH")
    if env_path:
        candidates.append(Path(env_path))

    current_path = Path(__file__).resolve()
    lineage = [current_path.parent, *current_path.parents]
    for parent in lineage:
        candidates.append(parent / "frontend" / "dist")
        candidates.append(parent / "static")

    seen: set[str] = set()
    for candidate in candidates:
        resolved = candidate.resolve(strict=False)
        key = str(resolved)
        if key in seen:
            continue
        seen.add(key)
        if resolved.exists():
            return resolved

    return None


FRONTEND_DIST_DIR = _resolve_frontend_dist_path()
if FRONTEND_DIST_DIR:
    logger.info("advisor.frontend_dist_found")
else:
    logger.warning("advisor.frontend_dist_missing", detail="API-only responses")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Build the keyless runtime and the orchestration service; release them on shutdown."""
    logger.info("advisor.starting", version=__version__)

    # Shared telemetry initialiser (idempotent). A sensitive-data guard error aborts start-up on purpose.
    init_observability(app)

    runtime = await AdvisorRuntime.create(settings)
    set_runtime(runtime)
    set_service(OrchestrationService(runtime))
    logger.info("advisor.started")

    try:
        yield
    finally:
        logger.info("advisor.stopping")
        # New requests are answered 503 from here on; then live capture sessions and clients are released.
        set_service(None)
        set_runtime(None)
        try:
            await transcription.ws_manager.shutdown()
        except Exception as exc:  # noqa: BLE001 - shutdown must continue
            logger.warning("advisor.capture_shutdown_failed", error_type=type(exc).__name__)
        await runtime.close()


# Create FastAPI app
app = FastAPI(
    title=SERVICE_NAME,
    description=(
        "AI-powered investment advisor productivity platform: real-time transcription, managed PII redaction, "
        "advisor-coaching sentiment, supervised recommendations and persona summaries"
    ),
    version=__version__,
    lifespan=lifespan,
)

# Innermost user middleware first: an unhandled error is answered (and logged by type only) before CORS wraps it.
app.add_middleware(ContentFreeErrorMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ============================================================================
# Health, status and configuration
# ============================================================================


@app.get("/", include_in_schema=False)
async def root():
    """Serve the SPA shell or fall back to service status."""
    if FRONTEND_DIST_DIR:
        index_file = FRONTEND_DIST_DIR / "index.html"
        if index_file.exists():
            return FileResponse(index_file)
    return SERVICE_STATUS_PAYLOAD


@app.get("/api/status")
async def api_status():
    """Public API status endpoint providing service metadata."""
    return SERVICE_STATUS_PAYLOAD


def _service_flags() -> Dict[str, bool]:
    """Booleans only (no endpoints, ids or reason codes): what the public surface may say about readiness."""
    runtime = peek_runtime()
    if runtime is None:
        return {"model": False, "pii_redaction": False, "speech": False, "history": False}
    state = runtime.status()
    return {
        "model": bool(state["model"]["ready"]),
        "pii_redaction": bool(state["pii_redaction"]["ready"]),
        "speech": bool(state["speech"]["ready"]),
        "history": bool(state["persistence"]["ready"]),
    }


@app.get("/health")
async def health_check():
    """Liveness/readiness probe. Detailed readiness (reason codes) is on the authenticated ``/orchestration/health``."""
    base = {"service": "advisor_productivity_app", "version": __version__}
    if peek_runtime() is None:
        return JSONResponse(status_code=503, content={**base, "status": "starting"})
    degraded = not all(_service_flags().values())
    return {**base, "status": "degraded" if degraded else "healthy"}


@app.get("/api/config")
async def get_config() -> Dict[str, Any]:
    """Public configuration. Flags describe what is configured and ready; none of it is secret or content."""
    runtime = peek_runtime()
    approval_required = bool(settings.approval_required)
    services = _service_flags()
    return {
        "features": {
            "real_time_transcription": bool(settings.enable_real_time_transcription) and services["speech"],
            # Speaker labels are a keyword heuristic (advisor/client/unknown), not diarization.
            "speaker_diarization": False,
            "sentiment_analysis": bool(settings.sentiment_analysis_enabled),
            "recommendations": bool(settings.recommendation_enabled),
            # Managed Azure AI Language PII redaction is ready. ``pii_redaction_managed`` is False when only the
            # explicit local-development regex fallback is active (it is never reported as the managed service).
            "pii_detection": services["pii_redaction"],
            "pii_redaction_managed": bool(runtime is not None and runtime.pii.status.managed),
            "auto_summarization": bool(settings.enable_auto_summarization),
            "compliance_mode": bool(settings.compliance_mode_enabled),
            "recommendation_approval_required": approval_required,
        },
        "services": services,
        "settings": {
            "max_session_duration_hours": settings.max_session_duration_hours,
            "sentiment_window_seconds": settings.sentiment_window_seconds,
            "max_recommendations": settings.max_recommendations_per_session,
        },
    }


# ============================================================================
# Routers (registered before the SPA catch-all)
# ============================================================================

app.include_router(transcription.router)
app.include_router(sentiment.router)
app.include_router(recommendations.router)
app.include_router(summary.router)
app.include_router(entity_pii.router)
app.include_router(orchestration.router)
app.include_router(history.router)


def _spa_asset(full_path: str) -> Optional[Path]:
    """A file below the dist directory, or ``None`` (a path that escapes the directory is never served)."""
    if FRONTEND_DIST_DIR is None:
        return None
    try:
        root = FRONTEND_DIST_DIR.resolve()
        target = (root / full_path).resolve(strict=False)
        target.relative_to(root)
        return target if target.is_file() else None
    except (OSError, ValueError):
        return None


if FRONTEND_DIST_DIR:

    @app.get("/{full_path:path}", include_in_schema=False)
    async def serve_single_page_app(full_path: str):
        """Serve static assets or fall back to the SPA index for client routes."""
        if full_path.startswith(_API_PREFIXES):
            return JSONResponse(status_code=404, content={"error": "not_found"})

        asset = _spa_asset(full_path)
        if asset is not None:
            return FileResponse(asset)

        index_file = FRONTEND_DIST_DIR / "index.html"
        if index_file.exists():
            return FileResponse(index_file)

        return JSONResponse(SERVICE_STATUS_PAYLOAD)


# ============================================================================
# Startup
# ============================================================================

if __name__ == "__main__":
    import uvicorn

    # One process: live capture sessions are held in memory (the deployment also pins session affinity).
    uvicorn.run(
        "app.main:app",
        host=settings.backend_host,
        port=settings.backend_port,
        reload=False,
        log_level=settings.log_level.lower(),
    )
