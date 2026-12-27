"""
Financial Research Backend API - Dynamic Planning

FastAPI application for multi-agent financial research with dynamic planning and approval workflow.
"""

from contextlib import AsyncExitStack, asynccontextmanager
from datetime import datetime
import hashlib
import hmac
import os
from pathlib import Path
import re
from typing import Optional

import structlog
from accelerator_common.observability import configure_accelerator_observability, shutdown_observability

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from .routers import orchestration
from .routers import chat
from .routers import iq
from .services.task_orchestrator import TaskOrchestrator
from .services.iq_runtime import clear_native_public_clients
from .infra.settings import Settings, load_iq_flags_environment, load_observability_settings
from .services.local_iq_guard import is_loopback, local_public_client_allowed

logger = structlog.get_logger(__name__)

# Global state
task_orchestrator: Optional[TaskOrchestrator] = None


async def _shutdown_chat_publisher() -> None:
    publisher, chat._chat_publisher = chat._chat_publisher, None
    if publisher:
        await publisher.shutdown()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan manager."""
    global task_orchestrator
    app.state.ready = False
    async with AsyncExitStack() as cleanup:
        cleanup.callback(shutdown_observability)
        cleanup.callback(clear_native_public_clients)
        task_orchestrator = TaskOrchestrator(app.state.settings)
        cleanup.push_async_callback(task_orchestrator.shutdown)
        cleanup.push_async_callback(_shutdown_chat_publisher)
        cleanup.push_async_callback(chat._chat_run_manager.shutdown)
        try:
            await task_orchestrator.initialize()
            app.state.task_orchestrator = task_orchestrator
            orchestration._task_orchestrator = task_orchestrator
            app.state.ready = True
            logger.info("Application startup complete")
            yield
        finally:
            app.state.ready = False
            app.state.task_orchestrator = None
            orchestration._task_orchestrator = None
            task_orchestrator = None


# ============= Health & Status =============

async def health_check(request: Request):
    """Health check endpoint."""
    ready = getattr(request.app.state, "ready", False)
    return JSONResponse(status_code=200 if ready else 503, content={
        "status": "healthy" if ready else "not_ready",
        "service": "financial-research-api-dynamic",
        "timestamp": datetime.utcnow().isoformat()
    })


async def api_info():
    """API information endpoint."""
    return {
        "name": "Financial Research API - Dynamic Planning",
        "version": "2.0.0",
        "description": "Multi-agent financial research with framework-based orchestration",
        "features": [
            "Dynamic plan generation using ReAct pattern",
            "Human-in-the-loop approval workflow",
            "Group chat pattern for multi-agent execution",
            "CosmosDB persistence for plans and conversations",
            "Microsoft Agent Framework integration"
        ],
        "endpoints": {
            "health": "/health",
            "create_plan": "POST /api/input_task",
            "get_plan": "GET /api/plans/{session_id}/{plan_id}",
            "list_plans": "GET /api/plans/{session_id}",
            "approve_step": "POST /api/approve_step",
            "approve_steps": "POST /api/approve_steps",
            "get_steps": "GET /api/steps/{session_id}/{plan_id}",
            "get_messages": "GET /api/messages/{session_id}",
            "docs": "/docs"
        }
    }


# ============= Error Handlers =============

async def value_error_handler(request, exc):
    """Handle ValueError exceptions."""
    logger.warning("ValueError occurred", error_type=type(exc).__name__, path=request.url.path)
    return JSONResponse(
        status_code=400,
        content={"detail": "Invalid request"}
    )


async def general_exception_handler(request, exc):
    """Handle general exceptions."""
    logger.error(
        "Unhandled exception",
        error_type=type(exc).__name__,
        path=request.url.path,
        exc_info=True
    )
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error"}
    )


def create_app() -> FastAPI:
    """Configure instrumentation before Starlette constructs its middleware stack."""
    settings = Settings()
    app = FastAPI(
        title="Financial Research API - Dynamic Planning",
        description="Multi-agent financial research with dynamic planning and approval workflow",
        version="2.0.0",
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.ready = False
    backend_secret = os.environ.get("FINAGENT_LOCAL_BACKEND_SECRET", "")
    if backend_secret:
        if not re.fullmatch(r"[0-9a-fA-F]{64}", backend_secret):
            raise ValueError("Invalid local backend identity configuration")

        @app.get("/_finagent/local-proof", include_in_schema=False)
        async def local_backend_proof(request: Request):
            nonce = request.headers.get("x-finagent-backend-nonce", "")
            if (
                not getattr(request.app.state, "ready", False)
                or not is_loopback(request.client.host if request.client else None)
                or not is_loopback(request.url.hostname)
                or not re.fullmatch(r"[0-9a-f]{64}", nonce)
            ):
                return PlainTextResponse("unavailable", status_code=503)
            proof = hmac.new(
                bytes.fromhex(backend_secret),
                f"finagent-local-backend-v1:{nonce}".encode("ascii"),
                hashlib.sha256,
            ).hexdigest()
            return PlainTextResponse(proof, headers={"Cache-Control": "no-store"})

    if settings.iq_local_public_client_enabled:
        from accelerator_common.settings.feature_flags import load_feature_flags

        local_public_client_allowed(settings, load_feature_flags(load_iq_flags_environment()))

        @app.middleware("http")
        async def restrict_local_delegation_transport(request: Request, call_next):
            if request.url.path.startswith("/api") and (
                not is_loopback(request.client.host if request.client else None)
                or not is_loopback(request.url.hostname)
            ):
                return JSONResponse(status_code=403, content={"detail": "Local delegated sign-in requires loopback."})
            return await call_next(request)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.include_router(orchestration.router)
    app.include_router(chat.router)
    app.include_router(iq.router)
    app.add_api_route("/health", health_check, methods=["GET"])
    app.add_api_route("/api", api_info, methods=["GET"])
    app.add_exception_handler(ValueError, value_error_handler)
    app.add_exception_handler(Exception, general_exception_handler)

    static_dir = Path(__file__).parent.parent / "static"
    if static_dir.exists() and static_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=str(static_dir / "assets")), name="assets")

        @app.get("/{full_path:path}")
        async def serve_spa(full_path: str):
            """Serve the React SPA for all non-API routes."""
            if full_path.startswith("api/") or full_path in ["health", "docs", "redoc", "openapi.json"]:
                raise HTTPException(status_code=404)
            index_file = static_dir / "index.html"
            if index_file.exists():
                return FileResponse(index_file)
            raise HTTPException(status_code=404)

    app.state.observability = configure_accelerator_observability(
        app="finagent",
        service_name="finagent-backend",
        service_version="2.0.0",
        fastapi_app=app,
        settings=load_observability_settings(),
    )
    return app


app = create_app()


if __name__ == "__main__":
    import uvicorn
    settings = app.state.settings
    uvicorn.run(
        "app.main:app",
        host=settings.backend_host,
        port=settings.backend_port,
        reload=True
    )
