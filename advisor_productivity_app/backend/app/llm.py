"""Keyless GA Microsoft Agent Framework model seam for the Advisor app (P02-T04).

One small adapter between the Advisor agents and the shared ``accelerator_common`` model plumbing:

* ``FoundryRuntimeFactory`` owns the Entra credential handling, the APIM AI-gateway route, the factory-owned
  ``x-model-role`` header and the stateless default. This module never builds a raw provider client, never reads
  an API key and never sets a role header itself. ``store=False`` is always requested, so no transcript-derived
  content is retained in a server-side response chain even when the direct project endpoint is used.
* Agents are GA ``agent_framework.Agent`` instances; one call is ``agent.run([Message("user", [prompt])])`` which
  returns an ``AgentResponse`` (stateless: no ``AgentSession`` is ever created).
* Model failures surface as :class:`AdvisorModelError`. The message carries the exception *type* and HTTP status
  only: never prompt text, transcript content or model output.
* The agents hand this module prompts that were built from :class:`~app.privacy.redacted.RedactedText` only; the
  type guard lives in the agents (they refuse plain ``str`` transcript input before a prompt is built).
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
from typing import Any, Dict, Optional, Sequence

import structlog
from accelerator_common.foundry import FoundryRuntimeFactory, ModelAliasResolver, ModelRole

logger = structlog.get_logger(__name__)

JSON_OBJECT_FORMAT: Dict[str, str] = {"type": "json_object"}


class AdvisorConfigError(RuntimeError):
    """Model access is not configured (no APIM gateway and no Foundry project endpoint)."""


class AdvisorModelError(RuntimeError):
    """A model call failed or returned nothing usable. Never carries prompt, transcript or model content."""


def _safe_failure(purpose: str, exc: BaseException) -> str:
    status = getattr(exc, "status_code", None)
    suffix = f", HTTP {status}" if isinstance(status, int) else ""
    return f"{purpose}: model call failed ({type(exc).__name__}{suffix})"


async def _aclose(obj: Any) -> None:
    """Best-effort ``aclose()`` / ``close()`` for SDK clients (sync or async)."""
    for name in ("aclose", "close"):
        fn = getattr(obj, name, None)
        if callable(fn):
            with contextlib.suppress(Exception):
                result = fn()
                if inspect.isawaitable(result):
                    await result
            return


def parse_json_object(text: str) -> Dict[str, Any]:
    """Parse the first JSON *object* in model text (tolerates prose/code fences); ``ValueError`` when none."""
    decoder = json.JSONDecoder()
    for index, char in enumerate(text or ""):
        if char == "{":
            try:
                value, _ = decoder.raw_decode(text[index:])
            except ValueError:
                continue
            if isinstance(value, dict):
                return value
    raise ValueError("no JSON object found in model output")


class AdvisorLLM:
    """Role-bound GA ``Agent`` builder plus one-shot structured-JSON calls over ``FoundryRuntimeFactory``."""

    def __init__(
        self,
        factory: FoundryRuntimeFactory,
        *,
        via_apim: Optional[bool] = None,
        timeout_seconds: float = 90.0,
        credential: Any = None,
        client: Any = None,
    ) -> None:
        """``client`` (optional) is one pre-built chat client used for every role: the seam unit tests use to
        inject a local double. Production leaves it ``None`` so the factory builds the keyless, gateway-routed
        client per role. An injected client is not closed by :meth:`close`."""
        self._factory = factory
        self._via_apim = factory.gateway_enabled if via_apim is None else bool(via_apim)
        self._timeout = float(timeout_seconds)
        self._credential = credential
        self._injected_client = client
        self._clients: Dict[str, Any] = {}

    # ------------------------------------------------------------------ construction
    @classmethod
    def from_settings(cls, settings: Any, *, credential: Any, owns_credential: bool = False) -> "AdvisorLLM":
        """Build from :class:`~app.infra.settings.Settings` using a keyless (sync) Entra credential."""
        if not settings.via_apim and not (settings.foundry_project_endpoint or "").strip():
            raise AdvisorConfigError(
                "Model access is not configured: set APIM_GATEWAY_URL (and APIM_AUDIENCE_SCOPE) "
                "or AZURE_AI_PROJECT_ENDPOINT."
            )
        factory = FoundryRuntimeFactory(
            project_endpoint=settings.foundry_project_endpoint,
            credential=credential,
            resolver=ModelAliasResolver(settings.model_env()),
            apim_gateway_url=settings.apim_gateway_url,
            apim_audience_scope=settings.resolved_apim_audience_scope() if settings.via_apim else None,
            tenant_id=settings.azure_tenant_id,
        )
        return cls(
            factory,
            via_apim=factory.gateway_enabled,
            timeout_seconds=settings.llm_timeout_seconds,
            credential=credential if owns_credential else None,
        )

    # ------------------------------------------------------------------ roles / agents
    @property
    def via_apim(self) -> bool:
        return self._via_apim

    @property
    def aliases(self) -> Dict[str, str]:
        """Role -> deployment alias (public catalog; no secrets)."""
        return self._factory.resolver.all_aliases()

    def deployment_for_role(self, role: "ModelRole | str") -> str:
        return self._factory.resolver.resolve(role)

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
        """GA ``Agent`` bound to ``role``. ``store=False`` is always set; sampling options go through the model rules."""
        coerced = ModelRole.coerce(role)
        if coerced is ModelRole.UNKNOWN:
            coerced = ModelRole.SPECIALIST
        options.setdefault("store", False)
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
    async def run_text(self, agent: Any, prompt: str, *, purpose: str) -> str:
        """Run ``agent`` once on ``prompt``; return the visible text or raise :class:`AdvisorModelError`."""
        from agent_framework import Message

        try:
            response = await asyncio.wait_for(agent.run([Message("user", [prompt])]), timeout=self._timeout)
        except Exception as exc:  # noqa: BLE001 - re-raised as a content-free, typed error (cancellation propagates)
            raise AdvisorModelError(_safe_failure(purpose, exc)) from None
        text = (getattr(response, "text", "") or "").strip()
        if not text:
            raise AdvisorModelError(f"{purpose}: the model returned no text")
        return text

    async def run_json(self, agent: Any, prompt: str, *, purpose: str) -> Dict[str, Any]:
        """Run ``agent`` once and parse a JSON object from the reply (content-free errors)."""
        text = await self.run_text(agent, prompt, purpose=purpose)
        try:
            return parse_json_object(text)
        except ValueError:
            raise AdvisorModelError(f"{purpose}: the model did not return a JSON object") from None

    # ------------------------------------------------------------------ lifecycle
    async def close(self) -> None:
        """Close cached chat clients and (when this adapter owns it) the credential."""
        clients, self._clients = list(self._clients.values()), {}
        for chat_client in clients:
            await _aclose(chat_client)
            await _aclose(getattr(chat_client, "client", None))
        if self._credential is not None:
            await _aclose(self._credential)
            self._credential = None


__all__ = [
    "AdvisorConfigError",
    "AdvisorLLM",
    "AdvisorModelError",
    "JSON_OBJECT_FORMAT",
    "parse_json_object",
]
