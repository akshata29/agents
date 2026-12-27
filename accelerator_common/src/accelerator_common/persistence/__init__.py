"""Persistence: keyless Cosmos store and lazily-imported M365 storage adapter."""

from accelerator_common.persistence.cosmos_store import CosmosStore, KeylessCredentialRequired
from accelerator_common.persistence.m365_storage import (
    M365ExtraNotInstalled,
    build_m365_storage,
    is_m365_available,
)

__all__ = [
    "CosmosStore",
    "KeylessCredentialRequired",
    "M365ExtraNotInstalled",
    "build_m365_storage",
    "is_m365_available",
]
