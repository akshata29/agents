"""Microsoft 365 Agents SDK host that exposes the autonomous research experience."""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import sys
import uuid
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlparse

from aiohttp.web import Application, Request, Response, run_app
from accelerator_common.observability.logging import install_redacting_filter
from dotenv import load_dotenv
from microsoft_agents.hosting.aiohttp import (
    CloudAdapter,
    jwt_authorization_middleware,
    start_agent_process,
)
from microsoft_agents.hosting.core import (
    AgentApplication,
    AgentAuthConfiguration,
    MemoryStorage,
    TurnContext,
    TurnState,
)

BACKEND_ROOT = Path(__file__).resolve().parents[2] / "backend"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.infra.settings import Settings  # type: ignore[import]
from m365.host.adapters import (
    ActivityEmitter,
    ApprovalRequiredError,
    PlannerRunnerAdapter,
    SessionOwnershipError,
    host_env_is_local,
)
from m365.host.sdk_compat import (
    build_connection_manager,
    middleware_configuration,
    send_activity,
)

load_dotenv()
load_dotenv(".env.m365", override=True)

LOGGER = logging.getLogger("m365.host")
SETTINGS = Settings()
FEATURE_ENABLED = bool(os.getenv("ENABLE_M365_AGENT", str(SETTINGS.ENABLE_M365_AGENT)).lower() in {"1", "true", "yes"})


def _build_auth_configuration(settings: Settings) -> Optional[AgentAuthConfiguration]:
    client_id = settings.m365_bot_id or settings.m365_client_id
    client_secret = settings.m365_bot_password or settings.m365_client_secret
    tenant_id = settings.m365_tenant_id

    if not client_id or not client_secret:
        return None

    kwargs: Dict[str, Any] = {}
    signature = inspect.signature(AgentAuthConfiguration)
    if "client_id" in signature.parameters:
        kwargs["client_id"] = client_id
    if "client_secret" in signature.parameters:
        kwargs["client_secret"] = client_secret
    if "tenant_id" in signature.parameters and tenant_id:
        kwargs["tenant_id"] = tenant_id
    if not kwargs:
        return None
    return AgentAuthConfiguration(**kwargs)


# P02-T07: the installed SDK (>=1.11) requires a connection manager to construct both the adapter and
# the application (see ``sdk_compat``). The application is not given an adapter: its ``adapter``
# property is deprecated and ``start_agent_process`` receives the adapter explicitly.
_CONNECTION_MANAGER = build_connection_manager(
    _build_auth_configuration(SETTINGS), allow_anonymous=host_env_is_local()
)
ADAPTER = CloudAdapter(connection_manager=_CONNECTION_MANAGER)
AGENT_APP: AgentApplication[TurnState] = AgentApplication[TurnState](
    storage=MemoryStorage(),
    connection_manager=_CONNECTION_MANAGER,
)

_adapter_instance: Optional[PlannerRunnerAdapter] = None
_adapter_lock = asyncio.Lock()


class TeamsActivityEmitter(ActivityEmitter):
    """Activity emitter that forwards events back through the adapter."""

    def __init__(self, context: TurnContext) -> None:
        self._context = context

    async def send(self, name: str, payload: Dict[str, Any]) -> None:
        activity = {
            "type": "event",
            "name": name,
            "value": payload,
        }
        await send_activity(self._context, activity)


async def _resolve_adapter() -> PlannerRunnerAdapter:
    global _adapter_instance
    if _adapter_instance is not None:
        return _adapter_instance

    async with _adapter_lock:
        if _adapter_instance is None:
            LOGGER.info("Creating PlannerRunnerAdapter for Microsoft 365 host")
            _adapter_instance = PlannerRunnerAdapter(settings=Settings())
        return _adapter_instance


async def _run_research(context: TurnContext, _: TurnState) -> None:
    if not FEATURE_ENABLED:
        await send_activity(context, "Microsoft 365 agent integration is disabled.")
        return

    payload = _extract_payload(context)
    decision = (payload.get("decision") or "").lower()
    user_id = _extract_verified_user(context)
    if user_id is None:
        # COND-SEC-01: step/follow-up turns require a verified AAD object id outside local dev.
        LOGGER.warning("Rejected turn without a verified aad_object_id")
        await send_activity(context, "Your identity could not be verified for this request.")
        return
    emitter = TeamsActivityEmitter(context)
    adapter = await _resolve_adapter()

    if decision == "continue":
        plan_id = payload.get("planId")
        session_id = payload.get("sessionId")
        if not plan_id or not session_id:
            await send_activity(context, "Missing planId or sessionId for continuation.")
            return

        try:
            await adapter.run_plan(
                plan_id=plan_id,
                session_id=session_id,
                user_id=user_id,
                emitter=emitter,
            )
        except ApprovalRequiredError:
            LOGGER.warning(
                "Step execution blocked: explicit approval required",
                extra={"plan_id": plan_id, "session_id": session_id},
            )
            await send_activity(
                context,
                "This step needs your explicit approval, which is not available in Teams yet. "
                "Approve it in the web experience.",
            )
        except SessionOwnershipError:
            LOGGER.warning(
                "Plan continuation rejected: ownership mismatch",
                extra={"plan_id": plan_id, "session_id": session_id},
            )
            await send_activity(context, "That plan was not found for your account.")
        except Exception:  # pragma: no cover - defensive logging
            correlation_id = _new_correlation_id()
            LOGGER.exception(
                "Failed to execute plan correlation_id=%s",
                correlation_id,
                extra={"plan_id": plan_id, "session_id": session_id, "correlation_id": correlation_id},
            )
            await _emit_failure(context, plan_id, session_id, correlation_id)
        return

    if decision == "modify":
        await send_activity(
            context,
            {
                "type": "message",
                "text": "Plan modification is best handled in the web experience for now.",
            },
        )
        return

    objective = payload.get("objective") or (context.activity.text or "").strip()
    if not objective:
        await send_activity(context, "Provide an objective to start the research task.")
        return

    try:
        plan = await adapter.create_plan(objective=objective, user_id=user_id, emitter=emitter)
    except Exception:  # pragma: no cover - defensive logging
        correlation_id = _new_correlation_id()
        # Never log client query text; length only.
        LOGGER.exception(
            "Failed to create plan correlation_id=%s",
            correlation_id,
            extra={"objective_len": len(objective), "correlation_id": correlation_id},
        )
        await _emit_failure(context, None, None, correlation_id)
        return

    await _send_confirm_step(context, plan)


def _register_handlers() -> None:
    if hasattr(AGENT_APP, "intent"):
        AGENT_APP.intent("runResearch")(_run_research)  # type: ignore[attr-defined]
    else:
        AGENT_APP.activity("invoke")(_run_research)


PUBLIC_FAILURE_MESSAGE = "The request could not be completed."


def _new_correlation_id() -> str:
    return uuid.uuid4().hex


async def _emit_failure(
    context: TurnContext,
    plan_id: Optional[str],
    session_id: Optional[str],
    correlation_id: str,
) -> None:
    """Report a failure to the channel WITHOUT leaking exception text (COND-SEC-01).

    A sanitized traceback is logged server-side under ``correlation_id``; the client only
    sees a generic message and that identifier.
    """
    payload = {
        "error": PUBLIC_FAILURE_MESSAGE,
        "correlationId": correlation_id,
    }
    if plan_id:
        payload["planId"] = plan_id
    if session_id:
        payload["sessionId"] = session_id

    await send_activity(
        context,
        {
            "type": "event",
            "name": "exec.failed",
            "value": payload,
        },
    )
    await send_activity(
        context,
        {
            "type": "message",
            "text": f"Execution failed. {PUBLIC_FAILURE_MESSAGE} Reference: {correlation_id}",
        },
    )


async def _send_confirm_step(context: TurnContext, plan) -> None:
    payload = {
        "planId": plan.id,
        "sessionId": plan.session_id,
        "objective": plan.initial_goal,
        "totalSteps": len(plan.steps),
    }
    await send_activity(
        context,
        {
            "type": "event",
            "name": "plan.confirm",
            "value": payload,
        },
    )
    await send_activity(
        context,
        {
            "type": "message",
            "text": "Plan ready. Modify or continue?",
            "value": payload,
        },
    )


def _extract_payload(context: TurnContext) -> Dict[str, Any]:
    value = context.activity.value or {}
    if isinstance(value, dict):
        return value
    return {}


def _extract_verified_user(context: TurnContext) -> Optional[str]:
    """Return the verified AAD object id of the sender, or ``None`` when it cannot be verified.

    The dev fallback (channel account id, then a static id) is permitted only when the host-local
    ``M365_HOST_ENV`` is ``local``.
    """
    sender = getattr(context.activity, "from_property", None)
    oid = getattr(sender, "aad_object_id", None) if sender is not None else None
    if oid:
        return str(oid)
    if host_env_is_local():
        fallback = getattr(sender, "id", None) if sender is not None else None
        return str(fallback) if fallback else "m365-user"
    return None


def require_auth_configuration(auth_config: Optional[AgentAuthConfiguration]) -> None:
    """Fail fast when the host would start without authentication outside local dev (COND-SEC-01)."""
    if auth_config is None and not host_env_is_local():
        raise RuntimeError(
            "M365 host authentication is not configured (client id/secret missing). "
            "Refusing to start outside M365_HOST_ENV=local."
        )


async def _health(_: Request) -> Response:
    # aiohttp (>=3.14) deprecates bare (sync) handler functions; behaviour is unchanged.
    return Response(status=200)


def _build_web_app(
    agent_application: AgentApplication[TurnState],
    auth_configuration: Optional[AgentAuthConfiguration],
) -> Application:
    async def entry_point(req: Request) -> Response:
        agent: AgentApplication[TurnState] = req.app["agent_app"]
        adapter: CloudAdapter = req.app["adapter"]
        # The installed SDK (>=1.11,<2) exposes exactly ``(request, agent_application, adapter)``.
        # The former 4-arg call with a ``TypeError`` fallback could process one turn twice when the
        # handler itself raised ``TypeError``; the request is now processed exactly once.
        return await start_agent_process(req, agent, adapter)

    app = Application(middlewares=[jwt_authorization_middleware])
    app.router.add_post("/api/messages", entry_point)
    app.router.add_get("/api/messages", _health)
    app["agent_app"] = agent_application
    app["adapter"] = ADAPTER
    # ``None`` keeps the SDK middleware fail-closed (HTTP 500 for every request); an anonymous
    # configuration is produced only for explicit M365_HOST_ENV=local development.
    app["agent_configuration"] = middleware_configuration(
        auth_configuration, allow_anonymous=host_env_is_local()
    )

    async def _cleanup(_: Application) -> None:
        if _adapter_instance is not None:
            await _adapter_instance.shutdown()

    app.on_cleanup.append(_cleanup)
    return app


def _resolve_binding(settings: Settings) -> Tuple[str, int]:
    base_url = settings.m365_host_base_url
    if base_url:
        parsed = urlparse(base_url)
        host = parsed.hostname or "0.0.0.0"
        port = parsed.port or 3978
        return host, port

    host = os.getenv("M365_HOST_BIND_ADDRESS", "0.0.0.0")
    port = int(os.getenv("M365_HOST_PORT", "3978"))
    return host, port


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    install_redacting_filter(logger=logging.getLogger())
    install_redacting_filter(logger=LOGGER)

    if not FEATURE_ENABLED:
        LOGGER.warning("ENABLE_M365_AGENT is disabled; skipping Microsoft 365 host startup.")
        return

    auth_config = _build_auth_configuration(SETTINGS)
    require_auth_configuration(auth_config)
    if auth_config is None:
        LOGGER.warning("M365 host running WITHOUT authentication (M365_HOST_ENV=local only).")
    _register_handlers()

    host, port = _resolve_binding(SETTINGS)
    LOGGER.info("Starting Microsoft 365 Agents host", extra={"host": host, "port": port})

    web_app = _build_web_app(AGENT_APP, auth_config)
    run_app(web_app, host=host, port=port)


if __name__ == "__main__":
    main()
