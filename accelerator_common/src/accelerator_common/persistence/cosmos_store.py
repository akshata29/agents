"""Keyless async Cosmos DB store (P01-T02).

* Authentication is Entra only: the constructor requires an async token credential and refuses
  a string (account key) or a dict (resource token) credential.
* Documents are plain dicts; ``id`` and the partition key are explicit. The store never logs
  queries, parameters or partition-key values (they embed user/session ids; ``db.query.text`` is
  also scrubbed by the telemetry redaction layer).
"""

from __future__ import annotations

import logging
from typing import Any, AsyncIterator, Callable, Dict, List, Mapping, Optional

from accelerator_common.identity.credentials import KeylessCredentialRequired, require_keyless_credential

logger = logging.getLogger(__name__)

__all__ = ["CosmosStore", "KeylessCredentialRequired"]


class CosmosStore:
    """Thin async wrapper over ``azure.cosmos.aio`` with an injectable client factory."""

    def __init__(
        self,
        endpoint: str,
        database: str,
        credential: Any,
        *,
        client_factory: Optional[Callable[[str, Any], Any]] = None,
    ) -> None:
        # Entra only: rejects str/bytes/dict/None and AzureKeyCredential / AzureSasCredential /
        # AzureNamedKeyCredential; requires the (Async)TokenCredential protocol.
        require_keyless_credential(credential, component="CosmosStore")
        if not endpoint:
            raise ValueError("Cosmos endpoint is required")
        self._endpoint = endpoint
        self._database_name = database
        self._credential = credential
        self._client_factory = client_factory
        self._client: Any = None
        self._database: Any = None
        self._containers: Dict[str, Any] = {}

    @classmethod
    def from_settings(cls, settings: Any, credential: Any, **kwargs: Any) -> "CosmosStore":
        return cls(settings.cosmos_endpoint or "", settings.cosmos_database, credential, **kwargs)

    # -- lifecycle ---------------------------------------------------------------------------
    async def __aenter__(self) -> "CosmosStore":
        await self.open()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()

    async def open(self) -> None:
        if self._client is not None:
            return
        if self._client_factory is not None:
            self._client = self._client_factory(self._endpoint, self._credential)
        else:
            from azure.cosmos.aio import CosmosClient

            self._client = CosmosClient(self._endpoint, credential=self._credential)
        self._database = self._client.get_database_client(self._database_name)

    async def close(self) -> None:
        if self._client is not None:
            await self._client.close()
        self._client = None
        self._database = None
        self._containers.clear()

    def _container(self, name: str) -> Any:
        if self._database is None:
            raise RuntimeError("CosmosStore is not open")
        if name not in self._containers:
            self._containers[name] = self._database.get_container_client(name)
        return self._containers[name]

    # -- operations --------------------------------------------------------------------------
    async def upsert(self, container: str, item: Mapping[str, Any]) -> Dict[str, Any]:
        if "id" not in item:
            raise ValueError("Cosmos items require an 'id'")
        return await self._container(container).upsert_item(dict(item))

    async def create(self, container: str, item: Mapping[str, Any]) -> Dict[str, Any]:
        if "id" not in item:
            raise ValueError("Cosmos items require an 'id'")
        return await self._container(container).create_item(body=dict(item))

    async def replace_if_match(
        self, container: str, item: Mapping[str, Any], etag: str
    ) -> Dict[str, Any]:
        """Replace an existing item only if its Cosmos ETag still matches."""
        from azure.core import MatchConditions

        if "id" not in item or not etag:
            raise ValueError("Conditional replacement requires an item id and ETag")
        return await self._container(container).replace_item(
            item=item["id"],
            body=dict(item),
            etag=etag,
            match_condition=MatchConditions.IfNotModified,
        )

    async def read(self, container: str, item_id: str, partition_key: Any) -> Optional[Dict[str, Any]]:
        from_exc = _not_found_type()
        try:
            return await self._container(container).read_item(item=item_id, partition_key=partition_key)
        except from_exc:
            return None

    async def delete(self, container: str, item_id: str, partition_key: Any) -> bool:
        from_exc = _not_found_type()
        try:
            await self._container(container).delete_item(item=item_id, partition_key=partition_key)
            return True
        except from_exc:
            return False

    async def query(
        self,
        container: str,
        query: str,
        parameters: Optional[List[Dict[str, Any]]] = None,
        *,
        partition_key: Any = None,
    ) -> List[Dict[str, Any]]:
        kwargs: Dict[str, Any] = {"query": query, "parameters": parameters or []}
        if partition_key is not None:
            kwargs["partition_key"] = partition_key
        iterator: AsyncIterator[Dict[str, Any]] = self._container(container).query_items(**kwargs)
        return [item async for item in iterator]


def _not_found_type() -> type:
    try:
        from azure.cosmos.exceptions import CosmosResourceNotFoundError

        return CosmosResourceNotFoundError
    except ImportError:  # pragma: no cover - azure-cosmos is a base dependency
        return KeyError
