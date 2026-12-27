"""Keyless credential factory (P01-T02).

* Azure-hosted: user-assigned managed identity selected with ``AZURE_CLIENT_ID``.
* Development: the ``DefaultAzureCredential`` developer chain (Azure CLI, VS Code, azd, ...).
* No API keys and no client secrets are ever read: ``EnvironmentCredential`` is excluded, so a
  stray ``AZURE_CLIENT_SECRET`` in the environment is ignored, and :func:`detect_secret_env`
  reports (names only, never values) any secret-class variable so startup can warn.
"""

from __future__ import annotations

import logging
import os
from typing import TYPE_CHECKING, Any, Callable, Mapping, Optional

if TYPE_CHECKING:  # pragma: no cover
    from azure.core.credentials import TokenCredential
    from azure.core.credentials_async import AsyncTokenCredential

logger = logging.getLogger(__name__)


class KeylessCredentialRequired(TypeError):
    """Raised when an account key / SAS / resource token is supplied instead of an Entra credential."""


#: azure-core credential types that carry shared secrets and are never acceptable here.
_KEY_CREDENTIAL_NAMES = ("AzureKeyCredential", "AzureSasCredential", "AzureNamedKeyCredential")

SCOPE_COGNITIVE_SERVICES = "https://cognitiveservices.azure.com/.default"
SCOPE_AI_FOUNDRY = "https://ai.azure.com/.default"
SCOPE_COSMOS = "https://cosmos.azure.com/.default"
SCOPE_SEARCH = "https://search.azure.com/.default"
SCOPE_MONITOR = "https://monitor.azure.com//.default"

#: Environment variable name fragments that identify secret-class settings.
_SECRET_SUFFIXES = ("_API_KEY", "_CLIENT_SECRET", "_ACCESS_KEY", "_SUBSCRIPTION_KEY", "_ACCOUNT_KEY")
_SECRET_NAMES = {"AZURE_CLIENT_SECRET", "COSMOSDB_KEY", "COSMOS_KEY", "AZURE_SPEECH_KEY", "TAVILY_API_KEY"}


def detect_secret_env(env: Optional[Mapping[str, str]] = None) -> list[str]:
    """Return the *names* of secret-class variables that are set (never their values)."""
    source = os.environ if env is None else env
    found = []
    for name, value in source.items():
        if not value:
            continue
        upper = name.upper()
        if upper in _SECRET_NAMES or upper.endswith(_SECRET_SUFFIXES):
            found.append(name)
    return sorted(found)


def _is_key_credential(credential: Any) -> Optional[str]:
    """Return the class name when ``credential`` is a shared-key / SAS style credential."""
    for cls in type(credential).__mro__:
        if cls.__name__ in _KEY_CREDENTIAL_NAMES:
            return cls.__name__
    try:  # also catch azure-core types by identity (covers aliasing / subclassing)
        from azure.core import credentials as _core

        for name in _KEY_CREDENTIAL_NAMES:
            klass = getattr(_core, name, None)
            if klass is not None and isinstance(credential, klass):
                return name
    except ImportError:  # pragma: no cover - azure-core is a base dependency
        pass
    return None


def require_keyless_credential(credential: Any, *, component: str = "client") -> Any:
    """Return ``credential`` iff it is an Entra ``TokenCredential`` / ``AsyncTokenCredential``.

    Rejects ``None``, raw keys/tokens (``str``/``bytes``), resource-token dicts and the azure-core
    key credentials ``AzureKeyCredential``, ``AzureSasCredential`` and ``AzureNamedKeyCredential``;
    anything else must implement the token-credential protocol (``get_token`` or
    ``get_token_info``).
    """
    if credential is None or isinstance(credential, (str, bytes, bytearray, Mapping)):
        raise KeylessCredentialRequired(
            f"{component} requires an Entra token credential; keys, tokens and resource-token dicts are not allowed"
        )
    key_type = _is_key_credential(credential)
    if key_type is not None:
        raise KeylessCredentialRequired(
            f"{component} requires an Entra token credential; {key_type} (shared key / SAS) is not allowed"
        )
    if not (callable(getattr(credential, "get_token", None)) or callable(getattr(credential, "get_token_info", None))):
        raise KeylessCredentialRequired(
            f"{component} credential must implement the TokenCredential / AsyncTokenCredential protocol"
        )
    return credential


def _credential_kwargs(client_id: Optional[str]) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "exclude_environment_credential": True,  # never use AZURE_CLIENT_SECRET / certificate env
        "exclude_interactive_browser_credential": True,
    }
    if client_id:
        kwargs["managed_identity_client_id"] = client_id
    return kwargs


def build_credential(*, client_id: Optional[str] = None, env: Optional[Mapping[str, str]] = None) -> "TokenCredential":
    """Synchronous keyless credential (UAMI in Azure, developer chain locally)."""
    from azure.identity import DefaultAzureCredential

    source = os.environ if env is None else env
    resolved = client_id or source.get("AZURE_CLIENT_ID") or None
    secrets = detect_secret_env(source)
    if secrets:
        logger.warning("identity.secret_env.ignored names=%s", secrets)
    return DefaultAzureCredential(**_credential_kwargs(resolved))


def build_async_credential(
    *, client_id: Optional[str] = None, env: Optional[Mapping[str, str]] = None
) -> "AsyncTokenCredential":
    """Async keyless credential for ``azure.*.aio`` clients (caller closes it)."""
    from azure.identity.aio import DefaultAzureCredential

    source = os.environ if env is None else env
    resolved = client_id or source.get("AZURE_CLIENT_ID") or None
    secrets = detect_secret_env(source)
    if secrets:
        logger.warning("identity.secret_env.ignored names=%s", secrets)
    return DefaultAzureCredential(**_credential_kwargs(resolved))


def build_token_provider(credential: "TokenCredential", scope: str = SCOPE_COGNITIVE_SERVICES) -> Callable[[], str]:
    """Bearer-token provider for SDKs that accept ``azure_ad_token_provider`` callables."""
    from azure.identity import get_bearer_token_provider

    return get_bearer_token_provider(credential, scope)
