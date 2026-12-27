"""Compatibility seam between the FinAgent Microsoft 365 host and the installed Microsoft Agents SDK.

P02-T07. The host was written against an SDK surface that the declared
``microsoft-agents-*>=1.11,<2`` releases no longer offer. This module adapts the *shape* of
three SDK calls and nothing else; it adds no behaviour:

* ``build_connection_manager``: ``CloudAdapter`` and ``AgentApplication`` cannot be constructed
  without a connection manager (``ValueError`` / ``ApplicationError`` at import time).
* ``to_activity`` / ``send_activity``: ``TurnContext.send_activity`` accepts only ``str`` or an
  ``Activity``; a plain ``dict`` fails inside ``TurnContext.send_activities``.
* ``middleware_configuration``: the SDK's JWT middleware answers HTTP 500 to every request when
  ``app["agent_configuration"]`` is ``None``, which also breaks the documented
  ``M365_HOST_ENV=local`` no-auth development mode.

Policy stays in ``app.py`` / ``adapters.py``: approval is still fail-closed (P00-T04), the
anonymous-local decision is made by the caller (``allow_anonymous``) and never defaulted here.
The keyless rebuild (UAMI / federated credential, message routing, invoke responses and the
non-deprecated configuration classes) belongs to P05 and replaces this module.

Every SDK import is lazy so this module binds whichever SDK the interpreter resolves at call
time (the real package, or the clearly labelled test doubles in ``test_m365_host.py``).
"""

from __future__ import annotations

from typing import Any, Optional

SERVICE_CONNECTION = "SERVICE_CONNECTION"
"""Reserved name of the SDK's default (service) connection."""


def _placeholder_configuration(allow_anonymous: bool) -> Any:
    from microsoft_agents.hosting.core import AgentAuthConfiguration

    return AgentAuthConfiguration(anonymous_allowed=allow_anonymous)


def build_connection_manager(auth_configuration: Optional[Any], *, allow_anonymous: bool) -> Any:
    """Return the connection manager the SDK requires to construct its adapter and application.

    The manager is built from the host's own ``AgentAuthConfiguration`` so inbound validation and
    outbound replies share one credential. Without credentials a placeholder is used:

    * ``allow_anonymous=True`` (the caller established explicit ``M365_HOST_ENV=local``): the SDK
      serves anonymous turns and uses its anonymous token provider for replies.
    * otherwise the placeholder cannot authenticate anything. ``main()`` refuses to start
      (``require_auth_configuration``) and ``middleware_configuration`` stays ``None``, so the SDK
      middleware rejects every request.
    """
    from microsoft_agents.authentication.msal import MsalConnectionManager

    configuration = (
        auth_configuration
        if auth_configuration is not None
        else _placeholder_configuration(allow_anonymous)
    )
    return MsalConnectionManager(
        connections_configurations={SERVICE_CONNECTION: configuration},
        connections_map=[{"CONNECTION": SERVICE_CONNECTION, "SERVICE_URL": "*"}],
    )


def middleware_configuration(auth_configuration: Optional[Any], *, allow_anonymous: bool) -> Optional[Any]:
    """Return the object for ``app["agent_configuration"]``, the JWT middleware's validation config.

    A configured host passes through unchanged (credentials are required, anonymous stays off).
    With no configuration the SDK middleware returns HTTP 500 for every request, which is
    fail-closed but makes local development unusable; only a caller that established explicit
    local development (``allow_anonymous=True``) receives an anonymous-allowed configuration.
    """
    if auth_configuration is not None:
        return auth_configuration
    if allow_anonymous:
        return _placeholder_configuration(True)
    return None


def to_activity(activity: Any) -> Any:
    """Return an SDK ``Activity`` for a ``dict`` payload; strings and typed activities pass through.

    When the SDK's ``Activity`` model cannot be imported (only the unit-test doubles in
    ``test_m365_host.py`` run without the SDK) the payload is returned unchanged.
    """
    if not isinstance(activity, dict):
        return activity
    try:
        from microsoft_agents.activity import Activity
    except ImportError:
        return activity
    return Activity.model_validate(activity)


async def send_activity(context: Any, activity: Any) -> Any:
    """Send ``activity`` through ``context.send_activity`` after normalising it for the SDK."""
    return await context.send_activity(to_activity(activity))
