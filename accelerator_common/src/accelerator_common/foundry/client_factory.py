"""Foundry client factory and versioned-agent guard (P01-T02).

* :func:`build_project_client` / :func:`build_async_project_client` - ``AIProjectClient`` with a
  keyless credential.
* :class:`FoundryRuntimeFactory` - builds MAF ``FoundryChatClient`` and ``Agent`` objects for a
  :class:`~accelerator_common.foundry.models.ModelRole`. It is the **only** code that sets the
  APIM ``x-model-role`` header (seam S-02); the policy allow-lists it again on the gateway.
* :func:`ensure_versioned_agent` - hashes ``(model, instructions, tool names/descriptions/schema)``
  with SHA-256 and
  only calls ``create_version`` when the hash changed, so per-start churn cannot reach the
  1,000-version cap.

Signatures were taken from ``docs/architecture/verified-surface-2026-12.json`` (P00). All SDK
imports are lazy so importing this module never needs a preview package.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, Mapping, Optional, Sequence

from accelerator_common.foundry.models import ModelAliasResolver, ModelRole
from accelerator_common.identity.credentials import require_keyless_credential

logger = logging.getLogger(__name__)

AGENT_HASH_METADATA_KEY = "accel_definition_sha256"
AGENT_VERSION_SOFT_LIMIT = 900  # hard cap is 1,000 versions per agent
MODEL_ROLE_HEADER = "x-model-role"
GATEWAY_OPENAI_PATH = "/foundry/openai/v1"


# ----------------------------------------------------------------------------------------
# APIM AI-gateway client (shared by patterns/ and every app)
# ----------------------------------------------------------------------------------------


def resolve_apim_audience_scope(scope: Optional[str] = None, audience: Optional[str] = None) -> str:
    """Entra v2 scope for the gateway app (``Gateway.Invoke``): ``<app-id>/.default``.

    ``scope`` wins; otherwise ``audience`` (``api://<app-id>`` or ``<app-id>``) is converted.
    """
    explicit = (scope or "").strip()
    if explicit:
        if not explicit.endswith("/.default"):
            raise ValueError("APIM audience scope must end with '/.default'")
        return explicit
    aud = (audience or "").strip().rstrip("/")
    if not aud:
        raise ValueError("APIM gateway use requires an audience scope (APIM_AUDIENCE_SCOPE or APIM_GATEWAY_AUDIENCE)")
    return f"{aud}/.default"


def normalize_gateway_openai_url(gateway_url: str) -> str:
    """``https://<apim>[/foundry[/openai/v1]]`` -> ``https://<apim>/foundry/openai/v1`` (https only)."""
    url = (gateway_url or "").strip().rstrip("/")
    if not url.lower().startswith("https://"):
        raise ValueError("APIM gateway URL must be an https:// URL")
    if url.endswith(GATEWAY_OPENAI_PATH):
        return url
    if url.endswith("/foundry"):
        return url + "/openai/v1"
    return url + GATEWAY_OPENAI_PATH


def build_gateway_token_provider(
    credential: Any, scope: str, *, tenant_id: Optional[str] = None
) -> Callable[[], Awaitable[str]]:
    """Async bearer-token provider for the OpenAI SDK ``api_key`` callable.

    Works with sync (``DefaultAzureCredential`` / ``AzureCliCredential``; run in a worker thread so
    the event loop never blocks) and async credentials. ``tenant_id`` is forwarded to
    ``get_token`` so a multi-tenant developer login mints a token for the right tenant.
    """
    require_keyless_credential(credential, component="gateway token provider")
    kwargs: Dict[str, Any] = {"tenant_id": tenant_id} if tenant_id else {}
    get_token = getattr(credential, "get_token", None)
    is_async = inspect.iscoroutinefunction(get_token)

    async def provider() -> str:
        if get_token is None:  # pragma: no cover - get_token_info-only credentials
            raise RuntimeError("credential does not expose get_token")
        if is_async:
            token = await get_token(scope, **kwargs)
        else:
            token = await asyncio.to_thread(get_token, scope, **kwargs)
        return token.token

    return provider


def build_apim_openai_client(
    *,
    gateway_url: str,
    credential: Any,
    scope: str,
    model: str,
    role: "ModelRole | str",
    tenant_id: Optional[str] = None,
    default_headers: Optional[Mapping[str, str]] = None,
    **client_kwargs: Any,
) -> Any:
    """MAF ``OpenAIChatClient`` (Responses API) routed through the APIM AI gateway.

    * base URL ``<gateway>/foundry/openai/v1`` (stateless pool route; gateway rewrites ``store=false``)
    * ``Authorization: Bearer`` minted per call for ``scope`` (``<gateway-app-id>/.default``)
    * ``x-model-role`` is set here and nowhere else; caller-supplied copies are dropped (seam S-02)
    """
    from agent_framework.openai import OpenAIChatClient
    from openai import AsyncOpenAI

    base_url = normalize_gateway_openai_url(gateway_url)
    headers = {k: v for k, v in dict(default_headers or {}).items() if str(k).lower() != MODEL_ROLE_HEADER}
    headers[MODEL_ROLE_HEADER] = ModelRole.coerce(role).value
    async_client = AsyncOpenAI(
        base_url=base_url,
        api_key=build_gateway_token_provider(credential, scope, tenant_id=tenant_id),
        default_headers=headers,
    )
    return OpenAIChatClient(model=model, async_client=async_client, **client_kwargs)


def build_project_client(endpoint: str, credential: Any, *, allow_preview: bool = False) -> Any:
    require_keyless_credential(credential, component="AIProjectClient")
    from azure.ai.projects import AIProjectClient

    return AIProjectClient(endpoint=endpoint, credential=credential, allow_preview=allow_preview)


def build_async_project_client(endpoint: str, credential: Any, *, allow_preview: bool = False) -> Any:
    require_keyless_credential(credential, component="AIProjectClient")
    from azure.ai.projects.aio import AIProjectClient

    return AIProjectClient(endpoint=endpoint, credential=credential, allow_preview=allow_preview)


class FoundryRuntimeFactory:
    """Builds role-bound MAF chat clients and agents."""

    def __init__(
        self,
        *,
        project_endpoint: Optional[str],
        credential: Any,
        resolver: Optional[ModelAliasResolver] = None,
        apim_endpoint: Optional[str] = None,
        project_client: Any = None,
        apim_gateway_url: Optional[str] = None,
        apim_audience_scope: Optional[str] = None,
        tenant_id: Optional[str] = None,
    ) -> None:
        self._project_endpoint = project_endpoint
        self._credential = require_keyless_credential(credential, component="FoundryRuntimeFactory")
        self._resolver = resolver or ModelAliasResolver()
        self._apim_endpoint = apim_endpoint
        self._project_client = project_client
        self._apim_gateway_url = (apim_gateway_url or "").strip() or None
        self._tenant_id = (tenant_id or "").strip() or None
        # Fail at construction (not first call) when the gateway is configured without a scope.
        self._apim_scope = resolve_apim_audience_scope(apim_audience_scope) if self._apim_gateway_url else None

    @classmethod
    def from_settings(
        cls, settings: Any, credential: Any, *, resolver: Optional[ModelAliasResolver] = None, **kwargs: Any
    ) -> "FoundryRuntimeFactory":
        """Build from :class:`~accelerator_common.settings.AcceleratorSettings`.

        ``APIM_GATEWAY_URL`` set => ``via_apim=True`` clients go through the gateway using the
        ``APIM_AUDIENCE_SCOPE`` (or ``APIM_GATEWAY_AUDIENCE``) token scope.
        """
        gateway = getattr(settings, "apim_gateway_url", None)
        scope = None
        if gateway:
            scope = resolve_apim_audience_scope(
                getattr(settings, "apim_audience_scope", None), getattr(settings, "apim_gateway_audience", None)
            )
        return cls(
            project_endpoint=getattr(settings, "foundry_project_endpoint", None),
            credential=credential,
            resolver=resolver,
            apim_gateway_url=gateway,
            apim_audience_scope=scope,
            tenant_id=getattr(settings, "azure_tenant_id", None),
            **kwargs,
        )

    @property
    def resolver(self) -> ModelAliasResolver:
        return self._resolver

    @property
    def gateway_enabled(self) -> bool:
        return self._apim_gateway_url is not None

    def headers_for(self, role: "ModelRole | str", *, via_apim: bool) -> Dict[str, str]:
        if not via_apim:
            return {}
        return {MODEL_ROLE_HEADER: ModelRole.coerce(role).value}

    def create_chat_client(self, role: "ModelRole | str", *, via_apim: bool = False, **kwargs: Any) -> Any:
        """Chat client for ``role``.

        * ``via_apim=True`` with ``apim_gateway_url`` -> ``OpenAIChatClient`` over the gateway
          (``/foundry/openai/v1``, Entra bearer for the gateway audience, ``x-model-role``).
        * otherwise ``FoundryChatClient`` (``agent_framework.foundry``, verified in P00).
        """
        coerced = ModelRole.coerce(role)
        if via_apim and self._apim_gateway_url:
            chat_kwargs_gw: Dict[str, Any] = dict(kwargs)
            credential = chat_kwargs_gw.pop("credential", None) or self._credential
            require_keyless_credential(credential, component="gateway chat client")
            return build_apim_openai_client(
                gateway_url=self._apim_gateway_url,
                credential=credential,
                scope=self._apim_scope or "",
                model=self._resolver.resolve(coerced),
                role=coerced,
                tenant_id=self._tenant_id,
                default_headers=chat_kwargs_gw.pop("default_headers", None),
                **chat_kwargs_gw,
            )
        from agent_framework.foundry import FoundryChatClient

        endpoint = self._apim_endpoint if (via_apim and self._apim_endpoint) else self._project_endpoint
        if via_apim and not self._apim_endpoint:
            raise ValueError("via_apim=True requires apim_endpoint")
        # Caller headers first, then drop ANY caller-supplied x-model-role (case-insensitive) and
        # apply the factory-owned role header last: callers cannot spoof the role (seam S-02).
        caller_headers = {
            k: v
            for k, v in dict(kwargs.pop("default_headers", {}) or {}).items()
            if str(k).lower() != MODEL_ROLE_HEADER
        }
        headers = {**caller_headers, **self.headers_for(coerced, via_apim=via_apim)}
        chat_kwargs: Dict[str, Any] = {
            "model": self._resolver.resolve(coerced),
            "credential": self._credential,
            "default_headers": headers or None,
        }
        if self._project_client is not None and not via_apim:
            chat_kwargs["project_client"] = self._project_client
        else:
            chat_kwargs["project_endpoint"] = endpoint
        chat_kwargs.update(kwargs)
        # kwargs must not smuggle in a key credential or re-introduce a spoofed role header
        require_keyless_credential(chat_kwargs.get("credential"), component="FoundryChatClient")
        chat_kwargs["default_headers"] = headers or None
        return FoundryChatClient(**chat_kwargs)

    def default_options(self, role: "ModelRole | str", **options: Any) -> Dict[str, Any]:
        """MAF ``default_options`` honoring the reasoning-model rule (no temperature)."""
        return self._resolver.params_for(role, api="maf", **options)

    def build_agent(
        self,
        role: "ModelRole | str",
        *,
        name: str,
        instructions: str,
        tools: Optional[Sequence[Any]] = None,
        via_apim: bool = False,
        client: Any = None,
        middleware: Optional[Sequence[Any]] = None,
        agent_kwargs: Optional[Mapping[str, Any]] = None,
        **options: Any,
    ) -> Any:
        """MAF ``Agent(client, instructions, name=..., tools=..., middleware=..., default_options=...)``.

        * Through the APIM gateway the pool is stateless (``store=false`` is rewritten server-side), so
          ``store=False`` is set in ``default_options``: MAF then sends the full local history instead of a
          ``previous_response_id`` the stateless pool could never resolve (HTTP 400 "Previous response ... not
          found" on any agent that is invoked more than once, e.g. group chat / magentic / handoff).
        * ``agent_kwargs`` forwards extra ``Agent`` constructor arguments, e.g.
          ``require_per_service_call_history_persistence=True`` (mandatory for ``HandoffBuilder`` participants).
        """
        from agent_framework import Agent

        chat_client = client or self.create_chat_client(role, via_apim=via_apim)
        kwargs: Dict[str, Any] = {"name": name}
        if tools:
            kwargs["tools"] = list(tools)
        if middleware:
            kwargs["middleware"] = list(middleware)
        if via_apim and self._apim_gateway_url:
            options.setdefault("store", False)
        opts = self.default_options(role, **options)
        if opts:
            kwargs["default_options"] = opts
        kwargs.update(dict(agent_kwargs or {}))
        return Agent(chat_client, instructions, **kwargs)


# ----------------------------------------------------------------------------------------
# Versioned agent guard
# ----------------------------------------------------------------------------------------


def _tool_descriptor(tool: Any) -> Any:
    """Stable, JSON-able fingerprint of one tool: includes its name, description and schema."""
    if isinstance(tool, Mapping):
        return {str(k): _tool_descriptor(v) for k, v in sorted(tool.items(), key=lambda kv: str(kv[0]))}
    if isinstance(tool, (list, tuple)):
        return [_tool_descriptor(t) for t in tool]
    if tool is None or isinstance(tool, (str, int, float, bool)):
        return tool
    for attr in ("as_dict", "to_dict", "model_dump"):
        fn = getattr(tool, attr, None)
        if callable(fn):
            try:
                return _tool_descriptor(fn())
            except Exception:  # fall through to attribute fingerprint
                break
    return {
        "type": type(tool).__name__,
        "name": getattr(tool, "name", None),
        "description": getattr(tool, "description", None),
        "parameters": _tool_descriptor(getattr(tool, "parameters", None) or getattr(tool, "input_schema", None)),
    }


def definition_hash(model: str, instructions: str, tools_schema: Any = None, tools: Any = None) -> str:
    """SHA-256 over the canonical JSON of ``(model, instructions, tool schema + tool definitions)``.

    Tool names and descriptions are part of the digest whether supplied as a schema (dicts) or as
    SDK tool objects, so editing a tool description produces a new agent version.
    """
    body: Dict[str, Any] = {
        "model": model,
        "instructions": instructions,
        "tools": _tool_descriptor(tools_schema) if tools_schema is not None else [],
    }
    if tools:
        body["tool_definitions"] = _tool_descriptor(tools)
    payload = json.dumps(body, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class EnsureResult:
    name: str
    version: Optional[str]
    definition_sha256: str
    created: bool
    reason: str  # "cache_hit" | "unchanged" | "created"


class AgentVersionCache:
    """In-process memo of the last ensured hash per agent (avoids even the list call)."""

    def __init__(self) -> None:
        self._entries: Dict[str, EnsureResult] = {}

    def get(self, name: str, digest: str) -> Optional[EnsureResult]:
        entry = self._entries.get(name)
        return entry if entry and entry.definition_sha256 == digest else None

    def put(self, result: EnsureResult) -> None:
        self._entries[result.name] = result


_DEFAULT_CACHE = AgentVersionCache()


def _prompt_definition(model: str, instructions: str, tools: Any) -> Any:
    from azure.ai.projects.models import PromptAgentDefinition

    kwargs: Dict[str, Any] = {"model": model, "instructions": instructions}
    if tools:
        kwargs["tools"] = tools
    return PromptAgentDefinition(**kwargs)


def _version_meta(version_obj: Any) -> tuple[Optional[str], Optional[str]]:
    metadata = getattr(version_obj, "metadata", None) or {}
    return (str(getattr(version_obj, "version", "") or "") or None, metadata.get(AGENT_HASH_METADATA_KEY))


def ensure_versioned_agent(
    project_client: Any,
    *,
    name: str,
    model: str,
    instructions: str,
    tools_schema: Any = None,
    tools: Any = None,
    cache: Optional[AgentVersionCache] = None,
) -> EnsureResult:
    """Create a new agent version only when the definition hash changed (sync client)."""
    store = cache or _DEFAULT_CACHE
    digest = definition_hash(model, instructions, tools_schema, tools)
    hit = store.get(name, digest)
    if hit is not None:
        return EnsureResult(hit.name, hit.version, digest, False, "cache_hit")

    latest = next(iter(project_client.agents.list_versions(name, limit=1, order="desc")), None)
    if latest is not None:
        version, existing = _version_meta(latest)
        if existing == digest:
            result = EnsureResult(name, version, digest, False, "unchanged")
            store.put(result)
            return result
        _warn_if_near_cap(version)

    created = project_client.agents.create_version(
        name,
        definition=_prompt_definition(model, instructions, tools if tools is not None else tools_schema),
        metadata={AGENT_HASH_METADATA_KEY: digest},
    )
    result = EnsureResult(name, _version_meta(created)[0], digest, True, "created")
    store.put(result)
    logger.info("foundry.agent.version.created name=%s version=%s", name, result.version)
    return result


async def ensure_versioned_agent_async(
    project_client: Any,
    *,
    name: str,
    model: str,
    instructions: str,
    tools_schema: Any = None,
    tools: Any = None,
    cache: Optional[AgentVersionCache] = None,
) -> EnsureResult:
    """Async twin of :func:`ensure_versioned_agent` for ``azure.ai.projects.aio`` clients."""
    store = cache or _DEFAULT_CACHE
    digest = definition_hash(model, instructions, tools_schema, tools)
    hit = store.get(name, digest)
    if hit is not None:
        return EnsureResult(hit.name, hit.version, digest, False, "cache_hit")

    latest = None
    pager = project_client.agents.list_versions(name, limit=1, order="desc")
    if hasattr(pager, "__aiter__"):
        async for item in pager:
            latest = item
            break
    else:
        latest = next(iter(pager), None)
    if latest is not None:
        version, existing = _version_meta(latest)
        if existing == digest:
            result = EnsureResult(name, version, digest, False, "unchanged")
            store.put(result)
            return result
        _warn_if_near_cap(version)

    created = project_client.agents.create_version(
        name,
        definition=_prompt_definition(model, instructions, tools if tools is not None else tools_schema),
        metadata={AGENT_HASH_METADATA_KEY: digest},
    )
    if inspect.isawaitable(created):
        created = await created
    result = EnsureResult(name, _version_meta(created)[0], digest, True, "created")
    store.put(result)
    logger.info("foundry.agent.version.created name=%s version=%s", name, result.version)
    return result


def _warn_if_near_cap(version: Optional[str]) -> None:
    try:
        if version is not None and int(version) >= AGENT_VERSION_SOFT_LIMIT:
            logger.warning("foundry.agent.version.near_cap version=%s cap=1000", version)
    except ValueError:
        pass


def tools_to_schema(tools: Optional[Sequence[Mapping[str, Any]]]) -> list[Any]:
    """Normalise tool dicts for hashing (stable ordering by name)."""
    items = [dict(t) for t in (tools or [])]
    return sorted(items, key=lambda t: json.dumps(t, sort_keys=True, default=str))
