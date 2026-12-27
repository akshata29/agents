"""Microsoft 365 Agents SDK storage adapter, lazily imported (Council ``architect`` condition #3).

``microsoft_agents`` ships only with the ``[m365]`` extra. Nothing in this module imports it at
import time, so apps that do not use Microsoft 365 never see ``ModuleNotFoundError``; the SDK
is imported inside :func:`build_m365_storage` only when an M365 host actually asks for storage.

The adapter implements the Agents SDK ``Storage`` contract (``read`` / ``write`` / ``delete`` over
string keys) on top of :class:`~accelerator_common.persistence.cosmos_store.CosmosStore`. The base
class is resolved at call time, so the contract is exercised with a stand-in base in unit tests;
the real base is verified when the ``[m365]`` extra is installed (not installed in ``.venv-maf128``).
"""

from __future__ import annotations

import importlib
import importlib.util
from typing import Any, Dict, Iterable, Mapping, Optional

from accelerator_common.persistence.cosmos_store import CosmosStore

M365_EXTRA_HINT = "pip install 'accelerator-common[m365]'"
_STORAGE_MODULE = "microsoft_agents.hosting.core.storage"


class M365ExtraNotInstalled(ImportError):
    """Raised (only when M365 storage is requested) if the ``[m365]`` extra is missing."""


def is_m365_available() -> bool:
    """True when ``microsoft_agents`` is importable. Never imports it."""
    try:
        return importlib.util.find_spec("microsoft_agents") is not None
    except (ImportError, ValueError):
        return False


def _resolve_storage_base() -> type:
    if not is_m365_available():
        raise M365ExtraNotInstalled(f"Microsoft 365 Agents SDK not installed; {M365_EXTRA_HINT}")
    module = importlib.import_module(_STORAGE_MODULE)
    return getattr(module, "Storage")


def _safe_key(key: str) -> str:
    # Cosmos ids may not contain / \ ? # ; M365 keys look like "channel/conversation/user".
    return key.replace("/", "|").replace("\\", "|").replace("?", "|").replace("#", "|")


class CosmosStorageCore:
    """SDK-independent key/value logic (documents keyed by the M365 storage key)."""

    def __init__(self, store: CosmosStore, container: str) -> None:
        self._store = store
        self._container = container

    async def read_many(self, keys: Iterable[str]) -> Dict[str, Dict[str, Any]]:
        out: Dict[str, Dict[str, Any]] = {}
        for key in keys:
            doc = await self._store.read(self._container, _safe_key(key), _safe_key(key))
            if doc is not None:
                out[key] = doc.get("data", {})
        return out

    async def write_many(self, changes: Mapping[str, Mapping[str, Any]]) -> None:
        for key, data in changes.items():
            safe = _safe_key(key)
            await self._store.upsert(self._container, {"id": safe, "pk": safe, "key": key, "data": dict(data)})

    async def delete_many(self, keys: Iterable[str]) -> None:
        for key in keys:
            await self._store.delete(self._container, _safe_key(key), _safe_key(key))


def build_m365_storage(store: CosmosStore, container: str, *, storage_base: Optional[type] = None) -> Any:
    """Return an Agents SDK ``Storage`` implementation backed by Cosmos (lazy SDK import)."""
    base = storage_base or _resolve_storage_base()
    core = CosmosStorageCore(store, container)

    class CosmosM365Storage(base):  # type: ignore[misc, valid-type]
        async def read(self, keys: list[str], **kwargs: Any) -> Dict[str, Any]:
            return await core.read_many(keys)

        async def write(self, changes: Dict[str, Any]) -> None:
            await core.write_many(changes)

        async def delete(self, keys: list[str]) -> None:
            await core.delete_many(keys)

    return CosmosM365Storage()
