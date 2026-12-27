"""P02-T07 contract tests: the FinAgent Microsoft 365 host against the REAL Microsoft Agents SDK.

``test_m365_host.py`` replaces ``microsoft_agents`` with stubs in ``sys.modules`` so the host's
fail-closed logic is tested independently of the SDK. That cannot show that the host still imports
and delivers turns with the SDK that ``m365/requirements.txt`` really installs
(``accelerator_common[m365]`` -> ``microsoft-agents-*>=1.11.0,<2``). These tests import the real
distribution and are SKIPPED (not faked) where it is not installed, so the backend environment keeps
its dependency isolation. Run them in an environment built from ``m365/requirements.txt``::

    $env:PYTHONPATH = "finagent_dynamic_app;finagent_dynamic_app\\backend"
    <m365-venv>\\Scripts\\python.exe -m pytest finagent_dynamic_app\\backend\\tests\\test_m365_real_sdk_contract.py

What is real: the SDK's ``Activity`` models, ``CloudAdapter``, ``AgentApplication``,
``MsalConnectionManager``, JWT middleware, turn pipeline and connector client, the host's own
``app.py``/``sdk_compat.py``/``adapters.py``, and the aiohttp transport.

What is a double (UNIT-TEST DOUBLES, not runtime, Teams or release-gate evidence):
the ``TaskOrchestrator`` stand-in, the in-process ``127.0.0.1`` channel sink that plays the Bot
Framework service, and the counting ``start_agent_process`` in the single-dispatch test. Nothing
here reaches Azure, Teams or a model, and tokens are never issued or validated against Entra ID.
"""

from __future__ import annotations

import importlib
import inspect
import logging
import sys
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple

import pytest

pytest.importorskip(
    "microsoft_agents.activity",
    reason="real Microsoft Agents SDK not installed; see finagent_dynamic_app/m365/requirements.txt",
)
pytest.importorskip("microsoft_agents.authentication.msal")
pytest.importorskip("microsoft_agents.hosting.aiohttp")
pytest.importorskip("microsoft_agents.hosting.core")

from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402
from microsoft_agents.activity import Activity  # noqa: E402
from microsoft_agents.authentication.msal import MsalConnectionManager  # noqa: E402
from microsoft_agents.hosting.aiohttp import CloudAdapter, start_agent_process  # noqa: E402
from microsoft_agents.hosting.core import AgentApplication, AgentAuthConfiguration  # noqa: E402

from app.infra.settings import Settings  # noqa: E402
from app.models.task_models import AgentType, PlanStatus, PlanWithSteps, Step, StepStatus  # noqa: E402
from m365.host import sdk_compat  # noqa: E402
from m365.host.adapters import PlannerRunnerAdapter  # noqa: E402

PLAN_ID = "plan-contract"
SESSION_ID = "session-contract"
VERIFIED_OID = "00000000-0000-4000-8000-000000000123"


class _OrchestratorDouble:
    """UNIT-TEST DOUBLE for ``TaskOrchestrator``: one deterministic plan, no model, no storage."""

    def __init__(self) -> None:
        self.plan: Optional[PlanWithSteps] = None
        self.create_calls = 0
        self.approval_calls = 0

    async def initialize(self) -> None:
        return None

    async def shutdown(self) -> None:
        return None

    async def create_plan_from_objective(self, task: Any) -> PlanWithSteps:
        self.create_calls += 1
        step = Step(
            id="step-1",
            plan_id=PLAN_ID,
            session_id=SESSION_ID,
            user_id=task.user_id,
            action="Collect company fundamentals",
            agent=AgentType.COMPANY,
            status=StepStatus.PLANNED,
            order=1,
        )
        self.plan = PlanWithSteps(
            id=PLAN_ID,
            session_id=SESSION_ID,
            user_id=task.user_id,
            initial_goal=task.description,
            summary=None,
            overall_status=PlanStatus.IN_PROGRESS,
            human_clarification_request=None,
            human_clarification_response=None,
            total_steps=1,
            completed_steps=0,
            failed_steps=0,
            timestamp=step.timestamp,
            ticker=None,
            scope=None,
            steps=[step],
            steps_requiring_approval=0,
            completed=0,
        )
        return self.plan

    async def get_plan_with_steps(self, plan_id: str, session_id: str) -> Optional[PlanWithSteps]:
        if self.plan is not None and self.plan.id == plan_id and self.plan.session_id == session_id:
            return self.plan
        return None

    async def handle_step_approval(self, feedback: Any) -> Any:
        self.approval_calls += 1
        raise AssertionError("the host must never grant approval on the user's behalf")


def _import_real_host(
    monkeypatch: pytest.MonkeyPatch, *, local: bool, register: bool = True
) -> Tuple[Any, _OrchestratorDouble]:
    """Import ``m365.host.app`` fresh against the real SDK (never against another test's stubs)."""
    if local:
        monkeypatch.setenv("M365_HOST_ENV", "local")
    else:
        monkeypatch.delenv("M365_HOST_ENV", raising=False)
    monkeypatch.delitem(sys.modules, "m365.host.app", raising=False)
    module = importlib.import_module("m365.host.app")
    orchestrator = _OrchestratorDouble()
    monkeypatch.setattr(module, "FEATURE_ENABLED", True)
    monkeypatch.setattr(
        module,
        "_adapter_instance",
        PlannerRunnerAdapter(settings=Settings(), orchestrator=orchestrator),
    )
    if register:
        module._register_handlers()
    return module, orchestrator


@pytest.fixture
def local_host(monkeypatch: pytest.MonkeyPatch):
    """Host imported with explicit ``M365_HOST_ENV=local`` (the documented unauthenticated dev mode)."""
    yield _import_real_host(monkeypatch, local=True)
    sys.modules.pop("m365.host.app", None)


@pytest.fixture
def secured_host(monkeypatch: pytest.MonkeyPatch):
    """Host imported WITHOUT ``M365_HOST_ENV=local`` (the production posture)."""
    yield _import_real_host(monkeypatch, local=False)
    sys.modules.pop("m365.host.app", None)


@asynccontextmanager
async def _channel_sink() -> AsyncIterator[Tuple[str, List[Dict[str, Any]]]]:
    """In-process stand-in for the Bot Framework service the SDK's connector client replies to."""
    delivered: List[Dict[str, Any]] = []

    async def record(request: web.Request) -> web.Response:
        delivered.append(
            {
                "path": request.path,
                "authorization": request.headers.get("Authorization"),
                "activity": await request.json(),
            }
        )
        return web.json_response({"id": f"sink-{len(delivered)}"})

    sink = web.Application()
    sink.router.add_post("/v3/conversations/{conversation_id}/activities", record)
    sink.router.add_post("/v3/conversations/{conversation_id}/activities/{activity_id}", record)
    async with TestServer(sink) as server:
        yield f"http://127.0.0.1:{server.port}/", delivered


@asynccontextmanager
async def _host_client(host: Any, configuration: Any = None) -> AsyncIterator[TestClient]:
    async with TestClient(TestServer(host._build_web_app(host.AGENT_APP, configuration))) as client:
        yield client


def _invoke(
    service_url: str,
    value: Dict[str, Any],
    *,
    oid: Optional[str] = VERIFIED_OID,
    activity_id: str = "act-1",
) -> Dict[str, Any]:
    sender: Dict[str, Any] = {"id": "29:teams-channel-account"}
    if oid:
        sender["aadObjectId"] = oid
    return {
        "type": "invoke",
        "name": "runResearch",
        "id": activity_id,
        "channelId": "test",
        "serviceUrl": service_url,
        "from": sender,
        "recipient": {"id": "bot-id"},
        "conversation": {"id": "conv-1"},
        "value": value,
    }


def _names(delivered: List[Dict[str, Any]]) -> List[Tuple[str, Optional[str]]]:
    return [(item["activity"].get("type"), item["activity"].get("name")) for item in delivered]


class _RecordingContext:
    """Minimal turn context double: records what the host sends."""

    def __init__(self, activity: Activity) -> None:
        self.activity = activity
        self.sent: List[Any] = []

    async def send_activity(self, activity: Any) -> None:
        self.sent.append(activity)


# --------------------------------------------------------------------------------------
# Import / construction contract
# --------------------------------------------------------------------------------------


def test_host_imports_and_constructs_with_real_sdk_types(local_host) -> None:
    host, _ = local_host
    assert type(host.ADAPTER) is CloudAdapter
    assert isinstance(host.AGENT_APP, AgentApplication)
    assert isinstance(host._CONNECTION_MANAGER, MsalConnectionManager)


def test_host_imports_without_credentials_outside_local(secured_host) -> None:
    """Import stays side-effect free; refusing to start is ``main()``'s job (COND-SEC-01)."""
    host, _ = secured_host
    assert isinstance(host.AGENT_APP, AgentApplication)
    with pytest.raises(RuntimeError, match="authentication is not configured"):
        host.require_auth_configuration(None)


def test_sdk_entry_point_signature_is_the_three_argument_form_the_host_calls() -> None:
    """Drift tripwire: ``entry_point`` calls ``start_agent_process(request, agent_application, adapter)``."""
    assert list(inspect.signature(start_agent_process).parameters) == [
        "request",
        "agent_application",
        "adapter",
    ]


def test_host_auth_configuration_introspection_works_against_the_real_class(secured_host) -> None:
    host, _ = secured_host
    client_id, tenant_id = str(uuid.uuid4()), str(uuid.uuid4())
    settings = SimpleNamespace(
        m365_bot_id=client_id,
        m365_client_id=None,
        m365_bot_password=uuid.uuid4().hex,
        m365_client_secret=None,
        m365_tenant_id=tenant_id,
    )
    configuration = host._build_auth_configuration(settings)
    assert isinstance(configuration, AgentAuthConfiguration)
    assert (configuration.CLIENT_ID, configuration.TENANT_ID) == (client_id, tenant_id)
    assert configuration.ANONYMOUS_ALLOWED is False
    assert host._build_auth_configuration(SimpleNamespace(
        m365_bot_id=None, m365_client_id=None, m365_bot_password=None,
        m365_client_secret=None, m365_tenant_id=None,
    )) is None
    # A configured manager builds lazily, so import/startup never needs the network.
    manager = sdk_compat.build_connection_manager(configuration, allow_anonymous=False)
    assert isinstance(manager, MsalConnectionManager)


# --------------------------------------------------------------------------------------
# Activity normalisation (dict payloads fail inside the real TurnContext.send_activities)
# --------------------------------------------------------------------------------------


def test_to_activity_converts_dict_payloads_to_real_activity_models() -> None:
    event = sdk_compat.to_activity({"type": "event", "name": "plan.confirm", "value": {"planId": "p1"}})
    assert isinstance(event, Activity)
    assert (event.type, event.name, event.value) == ("event", "plan.confirm", {"planId": "p1"})

    message = sdk_compat.to_activity({"type": "message", "text": "Plan ready.", "value": {"totalSteps": 2}})
    assert isinstance(message, Activity)
    assert (message.type, message.text, message.value) == ("message", "Plan ready.", {"totalSteps": 2})

    assert sdk_compat.to_activity("plain text") == "plain text"
    assert sdk_compat.to_activity(event) is event


@pytest.mark.asyncio
async def test_send_activity_hands_the_sdk_an_activity_object_not_a_dict() -> None:
    context = _RecordingContext(Activity.model_validate({"type": "invoke"}))
    await sdk_compat.send_activity(context, {"type": "event", "name": "exec.failed", "value": {"k": "v"}})
    await sdk_compat.send_activity(context, "plain text")
    assert isinstance(context.sent[0], Activity) and context.sent[0].name == "exec.failed"
    assert context.sent[1] == "plain text"


# --------------------------------------------------------------------------------------
# Identity extraction against the real Activity model (fail-closed behaviour unchanged)
# --------------------------------------------------------------------------------------


def test_verified_user_comes_from_the_real_activity_aad_object_id(
    local_host, monkeypatch: pytest.MonkeyPatch
) -> None:
    host, _ = local_host
    verified = SimpleNamespace(activity=Activity.model_validate(_invoke("http://unused/", {}, oid=VERIFIED_OID)))
    unverified = SimpleNamespace(activity=Activity.model_validate(_invoke("http://unused/", {}, oid=None)))

    assert host._extract_verified_user(verified) == VERIFIED_OID
    assert host._extract_verified_user(unverified) == "29:teams-channel-account"  # local dev fallback only
    monkeypatch.delenv("M365_HOST_ENV")
    assert host._extract_verified_user(unverified) is None  # fail closed outside local


@pytest.mark.asyncio
async def test_turn_without_aad_object_id_is_refused_for_a_real_activity(
    local_host, monkeypatch: pytest.MonkeyPatch
) -> None:
    host, orchestrator = local_host
    monkeypatch.delenv("M365_HOST_ENV")
    context = _RecordingContext(
        Activity.model_validate(_invoke("http://unused/", {"objective": "Research MSFT"}, oid=None))
    )

    await host._run_research(context, None)

    assert context.sent == ["Your identity could not be verified for this request."]
    assert orchestrator.create_calls == 0


# --------------------------------------------------------------------------------------
# End-to-end turns through the real aiohttp middleware, adapter and connector client
# --------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_local_invoke_turn_delivers_real_serialised_activities(local_host) -> None:
    host, orchestrator = local_host
    async with _channel_sink() as (service_url, delivered):
        async with _host_client(host) as client:
            response = await client.post(
                "/api/messages", json=_invoke(service_url, {"objective": "Research MSFT"})
            )

    # The status is not asserted exactly: with SDK 1.11 an invoke turn that sent no ``InvokeResponse``
    # answers 501 even though every outbound activity was delivered (a P05 finding, not a contract).
    assert response.status in (200, 202, 501)
    assert orchestrator.create_calls == 1
    assert _names(delivered) == [
        ("event", "plan.created"),
        ("event", "plan.confirm"),
        ("message", None),
    ]
    assert {item["path"] for item in delivered} == {"/v3/conversations/conv-1/activities/act-1"}
    created, confirm, message = (item["activity"] for item in delivered)
    assert created["value"]["planId"] == PLAN_ID
    assert created["value"]["userId"] == VERIFIED_OID  # real ``from.aadObjectId`` reached the planner
    assert confirm["value"] == {
        "planId": PLAN_ID,
        "sessionId": SESSION_ID,
        "objective": "Research MSFT",
        "totalSteps": 1,
    }
    assert message["text"] == "Plan ready. Modify or continue?"
    # Anonymous local mode: the SDK sends no bearer token to the channel.
    assert all(not (item["authorization"] or "").lower().startswith("bearer ey") for item in delivered)


@pytest.mark.asyncio
async def test_continue_turn_stays_fail_closed_through_the_real_sdk(local_host) -> None:
    host, orchestrator = local_host
    async with _channel_sink() as (service_url, delivered):
        async with _host_client(host) as client:
            await client.post("/api/messages", json=_invoke(service_url, {"objective": "Research MSFT"}))
            delivered.clear()
            response = await client.post(
                "/api/messages",
                json=_invoke(
                    service_url,
                    {"decision": "continue", "planId": PLAN_ID, "sessionId": SESSION_ID},
                    activity_id="act-2",
                ),
            )

    assert response.status in (200, 202, 501)
    assert _names(delivered) == [
        ("event", "exec.step.started"),
        ("event", "exec.approval.required"),
        ("message", None),
    ]
    assert "explicit approval" in delivered[-1]["activity"]["text"]
    assert orchestrator.approval_calls == 0  # the host never approves on the user's behalf


@pytest.mark.asyncio
async def test_continue_turn_by_another_verified_user_is_not_found(local_host) -> None:
    host, orchestrator = local_host
    async with _channel_sink() as (service_url, delivered):
        async with _host_client(host) as client:
            await client.post("/api/messages", json=_invoke(service_url, {"objective": "Research MSFT"}))
            delivered.clear()
            await client.post(
                "/api/messages",
                json=_invoke(
                    service_url,
                    {"decision": "continue", "planId": PLAN_ID, "sessionId": SESSION_ID},
                    oid="00000000-0000-4000-8000-0000000000ff",
                    activity_id="act-2",
                ),
            )

    assert _names(delivered) == [("message", None)]
    assert delivered[0]["activity"]["text"] == "That plan was not found for your account."
    assert orchestrator.approval_calls == 0


# --------------------------------------------------------------------------------------
# The SDK middleware stays fail-closed
# --------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unconfigured_host_outside_local_is_rejected_by_the_sdk_middleware(secured_host) -> None:
    host, orchestrator = secured_host
    async with _channel_sink() as (service_url, delivered):
        async with _host_client(host, None) as client:
            response = await client.post(
                "/api/messages", json=_invoke(service_url, {"objective": "Research MSFT"})
            )

    assert response.status == 500  # SDK: "Agent Authentication configuration not found"
    assert orchestrator.create_calls == 0
    assert delivered == []


@pytest.mark.asyncio
async def test_configured_host_rejects_missing_and_malformed_bearer_tokens(secured_host) -> None:
    host, orchestrator = secured_host
    configuration = host._build_auth_configuration(
        SimpleNamespace(
            m365_bot_id=str(uuid.uuid4()),
            m365_client_id=None,
            m365_bot_password=uuid.uuid4().hex,
            m365_client_secret=None,
            m365_tenant_id=str(uuid.uuid4()),
        )
    )
    async with _channel_sink() as (service_url, delivered):
        async with _host_client(host, configuration) as client:
            payload = _invoke(service_url, {"objective": "Research MSFT"})
            missing = await client.post("/api/messages", json=payload)
            malformed = await client.post(
                "/api/messages", json=payload, headers={"Authorization": "Bearer not-a-jwt"}
            )

    assert (missing.status, malformed.status) == (401, 401)
    assert orchestrator.create_calls == 0
    assert delivered == []


def test_unauthenticated_configuration_is_produced_only_for_explicit_local_mode(
    local_host, monkeypatch: pytest.MonkeyPatch
) -> None:
    host, _ = local_host
    local_app = host._build_web_app(host.AGENT_APP, None)
    assert local_app["agent_configuration"].ANONYMOUS_ALLOWED is True
    assert local_app["adapter"] is host.ADAPTER

    monkeypatch.delenv("M365_HOST_ENV")
    assert host._build_web_app(host.AGENT_APP, None)["agent_configuration"] is None


@pytest.mark.asyncio
async def test_get_messages_route_answers_in_local_mode(local_host) -> None:
    host, _ = local_host
    async with _host_client(host) as client:
        response = await client.get("/api/messages")
    assert response.status == 200


# --------------------------------------------------------------------------------------
# Single dispatch and startup
# --------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_entry_point_processes_each_request_once_with_the_three_argument_call(
    local_host, monkeypatch: pytest.MonkeyPatch
) -> None:
    host, _ = local_host
    calls: List[Tuple[tuple, dict]] = []

    async def failing_start_agent_process(*args: Any, **kwargs: Any) -> None:
        calls.append((args, kwargs))
        raise TypeError("raised while processing the turn, not a signature mismatch")

    # UNIT-TEST DOUBLE: replaces only the SDK entry point to count dispatches.
    monkeypatch.setattr(host, "start_agent_process", failing_start_agent_process)
    async with _host_client(host) as client:
        response = await client.post("/api/messages", json={"type": "message"})

    assert response.status == 500  # the error propagates; it is not retried
    assert len(calls) == 1  # the former TypeError fallback processed one turn twice
    args, kwargs = calls[0]
    assert kwargs == {}
    assert len(args) == 3 and args[1] is host.AGENT_APP and args[2] is host.ADAPTER


def test_main_builds_the_real_web_app_without_binding_a_port(monkeypatch: pytest.MonkeyPatch) -> None:
    host, _ = _import_real_host(monkeypatch, local=True, register=False)
    captured: Dict[str, Any] = {}
    monkeypatch.setattr(host, "run_app", lambda app, **kwargs: captured.update(app=app, **kwargs))
    try:
        host.main()
    finally:
        sys.modules.pop("m365.host.app", None)

    web_app = captured["app"]
    assert web_app["agent_app"] is host.AGENT_APP
    assert web_app["adapter"] is host.ADAPTER
    assert web_app["agent_configuration"].ANONYMOUS_ALLOWED is True
    assert {resource.canonical for resource in web_app.router.resources()} == {"/api/messages"}


@pytest.mark.asyncio
async def test_real_sdk_host_startup_installs_logging_redaction(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Real SDK and host startup; only the network server and failing backend are doubles."""
    host, _ = _import_real_host(monkeypatch, local=True, register=False)
    root = logging.getLogger()
    monkeypatch.setattr(root, "filters", [])
    for handler in root.handlers:
        monkeypatch.setattr(handler, "filters", [])
    monkeypatch.setattr(host.LOGGER, "filters", [])
    caplog.set_level(logging.INFO, logger="m365.host")
    monkeypatch.setattr(host, "run_app", lambda *args, **kwargs: None)
    secret = "RV009-INTERNAL-SECRET-CANARY"
    query = "RV009-PRIVATE-QUERY-CANARY"

    class FailingBackend:
        def __init__(self) -> None:
            self.error = RuntimeError(secret)

        async def create_plan(self, **kwargs):
            raise self.error

    monkeypatch.setattr(host, "_adapter_instance", FailingBackend())
    context = _RecordingContext(Activity.model_validate(_invoke("http://unused/", {"objective": query})))
    try:
        host.main()
        await host._run_research(context, None)
    finally:
        sys.modules.pop("m365.host.app", None)

    failure = next(activity for activity in context.sent if getattr(activity, "name", None) == "exec.failed")
    correlation_id = failure.value["correlationId"]
    record = next(record for record in caplog.records if record.getMessage().startswith("Failed to create plan"))
    assert record.correlation_id == correlation_id and record.objective_len == len(query)
    assert correlation_id in record.getMessage()
    assert record.exc_info is None
    assert record.exc_text and "Traceback (most recent call last):" in record.exc_text
    assert "RuntimeError" in record.exc_text
    assert secret not in caplog.text and query not in caplog.text
    assert secret not in repr(context.sent) and query not in repr(context.sent)


def test_main_refuses_to_start_without_credentials_outside_local(monkeypatch: pytest.MonkeyPatch) -> None:
    host, _ = _import_real_host(monkeypatch, local=False, register=False)
    started: List[Any] = []
    monkeypatch.setattr(host, "_build_auth_configuration", lambda _settings: None)
    monkeypatch.setattr(host, "run_app", lambda *a, **k: started.append(True))
    try:
        with pytest.raises(RuntimeError, match="authentication is not configured"):
            host.main()
    finally:
        sys.modules.pop("m365.host.app", None)
    assert started == []
