"""Loopback-only guard for explicitly approved local interactive delegation."""

from __future__ import annotations

import ipaddress

from accelerator_common.settings.feature_flags import FeatureFlags

from ..infra.settings import Settings


def is_loopback(host: str | None) -> bool:
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def local_public_client_allowed(settings: Settings, flags: FeatureFlags) -> bool:
    if not settings.iq_local_public_client_enabled:
        return False
    if (
        flags.profile != "local"
        or not is_loopback(settings.backend_host)
        or not settings.iq_local_public_client_approval_ref
        or not settings.iq_local_public_client_approval_ref.strip()
    ):
        raise ValueError("Local delegated sign-in requires local profile, loopback and recorded approval")
    return True
