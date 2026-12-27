"""Azure Web PubSub integration helpers for the autonomous chat feature."""

from __future__ import annotations

import json
import logging
from typing import Dict, Optional

from azure.messaging.webpubsubservice.aio import WebPubSubServiceClient

from accelerator_common.identity.credentials import build_async_credential

from ..infra.settings import Settings
from ..models.chat_models import ChatEventPayload

logger = logging.getLogger(__name__)


_GROUP_PREFIX = "task"


class ChatPubSubPublisher:
    """Lightweight wrapper around Azure Web PubSub for chat streaming."""

    def __init__(self, settings: Settings) -> None:
        self._hub = settings.web_pubsub_hub
        self._endpoint = settings.web_pubsub_endpoint
        self._client: Optional[WebPubSubServiceClient] = None
        self._credential = None

        if not self._endpoint:
            logger.info("Web PubSub is disabled because WEB_PUBSUB_ENDPOINT is not configured")
            return

        self._credential = build_async_credential(client_id=settings.azure_client_id)
        self._client = WebPubSubServiceClient(
            endpoint=self._endpoint,
            hub=self._hub,
            credential=self._credential,
        )
        logger.info(
            "Web PubSub client initialized with Entra credentials",
            extra={"hub": self._hub},
        )

    @property
    def is_enabled(self) -> bool:
        """Whether Web PubSub streaming is available."""
        return self._client is not None

    async def shutdown(self) -> None:
        """Dispose the underlying client."""
        client, self._client = self._client, None
        credential, self._credential = self._credential, None
        try:
            if client is not None:
                await client.close()
        finally:
            if credential is not None:
                await credential.close()

    async def get_client_access(
        self,
        *,
        user_id: str,
        task_id: str,
    ) -> Optional[Dict[str, str]]:
        """Generate a client access token and WebSocket URL for the caller."""
        if self._client is None:
            return None

        group_name = self._group_name(task_id)
        try:
            token = await self._client.get_client_access_token(
                user_id=user_id,
                roles=[f"webpubsub.joinLeaveGroup.{group_name}"],
                groups=[group_name],
            )
            if not token:
                raise RuntimeError("Web PubSub token request returned an empty payload")

            return {
                "url": token["url"],
                "group": group_name,
            }
        except Exception as exc:
            logger.warning(
                "Web PubSub unavailable; chat will use status polling",
                extra={"error_type": type(exc).__name__},
            )
            return None

    async def send_event(self, payload: ChatEventPayload) -> None:
        """Publish an event payload to the task group."""
        if self._client is None:
            return

        group_name = self._group_name(payload.task_id)
        message = json.dumps(payload.model_dump(mode="json"))

        logger.info(
            "Publishing chat event to Web PubSub",
            extra={
                "group_name": group_name,
                "event_type": payload.type,
                "task_id": payload.task_id,
            },
        )

        try:
            await self._client.send_to_group(
                group_name,
                message,
                content_type="application/json",
            )
            logger.info(
                "Chat event published to Web PubSub",
                extra={"group_name": group_name, "event_type": payload.type},
            )
        except Exception as exc:
            logger.warning(
                "Web PubSub event unavailable; persisted status remains available for polling",
                extra={"error_type": type(exc).__name__, "event_type": payload.type},
            )

    def _group_name(self, task_id: str) -> str:
        return f"{_GROUP_PREFIX}:{task_id}"
