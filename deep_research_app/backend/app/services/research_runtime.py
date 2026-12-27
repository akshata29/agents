"""GA Microsoft Agent Framework runtime for Deep Research (P02-T03).

One small seam between the Deep Research code and the shared ``accelerator_common`` model plumbing:

* ``FoundryRuntimeFactory`` owns the keyless Entra credential handling, the APIM AI-gateway route, the
  ``x-model-role`` header and the stateless ``store=False`` default. This module never builds a raw
  provider client, never reads an API key and never sets a role header itself.
* The user-visible ``model_deployment`` (a deployment alias chosen in the UI) is mapped onto a model *role*
  (planner / specialist / synthesizer / fast / router). Through the gateway the role selects the backend
  pool; an unknown or empty deployment falls back to the ``specialist`` role.
* Model failures surface as :class:`ResearchModelError`. The message carries the exception *type* and HTTP
  status only - never prompt text, document content, queries or model output.
"""

from __future__ import annotations

import contextlib
import inspect
import json
from typing import Any, Dict, Optional, Sequence

import structlog
from accelerator_common.foundry import FoundryRuntimeFactory, ModelAliasResolver, ModelRole
from accelerator_common.identity import build_credential

from ..maf.settings import Settings

logger = structlog.get_logger(__name__)

#: Tie-break order when several roles resolve to the same deployment alias.
_ROLE_PREFERENCE = (
    ModelRole.SPECIALIST,
    ModelRole.SYNTHESIZER,
    ModelRole.FAST,
    ModelRole.ROUTER,
    ModelRole.PLANNER,
)


class ResearchConfigError(RuntimeError):
    """Model access is not configured (no APIM gateway and no Foundry project endpoint)."""


class ResearchModelError(RuntimeError):
    """A model call failed or returned nothing usable. Never carries prompt or document content."""


def _safe_failure(purpose: str, exc: BaseException) -> str:
    status = getattr(exc, "status_code", None)
    suffix = f", HTTP {status}" if isinstance(status, int) else ""
    return f"{purpose}: model call failed ({type(exc).__name__}{suffix})"


async def _aclose(obj: Any) -> None:
    """Best-effort ``close()`` / ``aclose()`` for SDK clients (sync or async)."""
    for name in ("aclose", "close"):
        fn = getattr(obj, name, None)
        if callable(fn):
            with contextlib.suppress(Exception):
                result = fn()
                if inspect.isawaitable(result):
                    await result
            return


def parse_json_value(text: str) -> Any:
    """Parse the first JSON value (array or object) in model text; ``ValueError`` when there is none.

    Models wrap JSON in prose or code fences, so decode from the first ``[`` / ``{`` with ``raw_decode``
    (which tolerates trailing text) instead of requiring the whole reply to be valid JSON.
    """
    decoder = json.JSONDecoder()
    for index, char in enumerate(text or ""):
        if char in "[{":
            try:
                value, _ = decoder.raw_decode(text[index:])
            except ValueError:
                continue
            return value
    raise ValueError("no JSON value found in model output")


class ResearchRuntime:
    """Role-bound GA ``Agent`` factory plus one-shot text calls, over ``FoundryRuntimeFactory``."""

    def __init__(
        self,
        factory: FoundryRuntimeFactory,
        *,
        via_apim: Optional[bool] = None,
        credential: Any = None,
        client: Any = None,
    ) -> None:
        """``client`` (optional) is one pre-built chat client used for every role - the same seam the
        patterns ``AgentFactory`` offers. Production code leaves it ``None`` so the factory builds the
        keyless, gateway-routed client per role; tests inject a local double. It is not closed by ``close``.
        """
        self._factory = factory
        self._via_apim = factory.gateway_enabled if via_apim is None else bool(via_apim)
        self._credential = credential
        self._injected_client = client
        self._clients: Dict[str, Any] = {}

    # ------------------------------------------------------------------ construction
    @classmethod
    def from_settings(cls, settings: Settings, *, credential: Any = None) -> "ResearchRuntime":
        """Build from :class:`Settings`; the credential is keyless (managed identity / developer login)."""
        if not settings.via_apim and not (settings.foundry_project_endpoint or "").strip():
            raise ResearchConfigError(
                "Model access is not configured: set APIM_GATEWAY_URL (and APIM_AUDIENCE_SCOPE) "
                "or AZURE_AI_PROJECT_ENDPOINT."
            )
        owned = credential is None
        cred = credential or build_credential(client_id=settings.azure_client_id)
        factory = FoundryRuntimeFactory(
            project_endpoint=settings.foundry_project_endpoint,
            credential=cred,
            resolver=ModelAliasResolver(settings.model_env()),
            apim_gateway_url=settings.apim_gateway_url,
            apim_audience_scope=settings.resolved_apim_audience_scope() if settings.via_apim else None,
            tenant_id=settings.azure_tenant_id,
        )
        return cls(factory, via_apim=factory.gateway_enabled, credential=cred if owned else None)

    # ------------------------------------------------------------------ roles / agents
    @property
    def via_apim(self) -> bool:
        return self._via_apim

    @property
    def aliases(self) -> Dict[str, str]:
        """Role -> deployment alias (public catalog; no secrets)."""
        return self._factory.resolver.all_aliases()

    def role_for_deployment(self, deployment: Optional[str]) -> ModelRole:
        """Map a UI-selected deployment alias to a role; unknown/empty -> ``specialist``.

        Several roles can share one alias (planner and specialist are both ``gpt-5.4`` by default); the
        workhorse ``specialist`` role wins such ties so a uniform run is not tagged as a planner run.
        """
        wanted = (deployment or "").strip().lower()
        if wanted:
            aliases = self.aliases
            for role in _ROLE_PREFERENCE:
                if aliases.get(role.value, "").strip().lower() == wanted:
                    return role
            with contextlib.suppress(Exception):
                coerced = ModelRole.coerce(wanted)
                if coerced is not ModelRole.UNKNOWN:
                    return coerced
        return ModelRole.SPECIALIST

    def deployment_for_role(self, role: "ModelRole | str") -> str:
        return self._factory.resolver.resolve(role)

    def is_reasoning(self, role: "ModelRole | str") -> bool:
        return self._factory.resolver.is_reasoning(role)

    def _client_for(self, role: ModelRole) -> Any:
        """One chat client (and HTTP pool) per role, shared by every agent built for that role."""
        if self._injected_client is not None:
            return self._injected_client
        key = role.value
        if key not in self._clients:
            self._clients[key] = self._factory.create_chat_client(role, via_apim=self._via_apim)
        return self._clients[key]

    def build_agent(
        self,
        role: "ModelRole | str",
        *,
        name: str,
        instructions: str,
        tools: Optional[Sequence[Any]] = None,
        **options: Any,
    ) -> Any:
        """GA ``Agent`` bound to ``role`` (``temperature`` / ``max_tokens`` go through the model rules)."""
        coerced = ModelRole.coerce(role)
        if coerced is ModelRole.UNKNOWN:
            coerced = ModelRole.SPECIALIST
        return self._factory.build_agent(
            coerced,
            name=name,
            instructions=instructions,
            tools=tools,
            via_apim=self._via_apim,
            client=self._client_for(coerced),
            **options,
        )

    # ------------------------------------------------------------------ one-shot calls
    @staticmethod
    async def run_text(agent: Any, prompt: str, *, purpose: str) -> str:
        """Run ``agent`` once; return the visible text or raise :class:`ResearchModelError`."""
        try:
            response = await agent.run(prompt)
        except Exception as exc:  # noqa: BLE001 - re-raised as a content-free, typed error
            raise ResearchModelError(_safe_failure(purpose, exc)) from exc
        text = (getattr(response, "text", "") or "").strip()
        if not text:
            raise ResearchModelError(f"{purpose}: the model returned no text")
        return text

    async def ask(
        self,
        role: "ModelRole | str",
        *,
        name: str,
        instructions: str,
        prompt: str,
        purpose: str,
        **options: Any,
    ) -> str:
        """Build a throw-away agent for ``role`` and return its text answer to ``prompt``."""
        agent = self.build_agent(role, name=name, instructions=instructions, **options)
        return await self.run_text(agent, prompt, purpose=purpose)

    # ------------------------------------------------------------------ lifecycle
    async def close(self) -> None:
        """Close cached chat clients and (when this runtime built it) the credential."""
        clients, self._clients = list(self._clients.values()), {}
        for chat_client in clients:
            await _aclose(chat_client)
            await _aclose(getattr(chat_client, "client", None))
        if self._credential is not None:
            await _aclose(self._credential)
            self._credential = None


__all__ = [
    "ResearchConfigError",
    "ResearchModelError",
    "ResearchRuntime",
    "parse_json_value",
]
