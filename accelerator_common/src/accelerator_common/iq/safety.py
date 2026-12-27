"""Keyless managed PII redaction and Prompt Shields for retrieved content."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

import httpx

from accelerator_common.identity.credentials import SCOPE_COGNITIVE_SERVICES, require_keyless_credential

from .interfaces import IQDenied, IQUnavailable


def _azure_endpoint(value: str) -> str:
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or not parsed.hostname.endswith((".cognitiveservices.azure.com", ".services.ai.azure.com"))
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.username
        or parsed.password
    ):
        raise ValueError("A trusted Azure AI service endpoint is required")
    return value.rstrip("/")


class ManagedIQSafety:
    """No passthrough when managed redaction or document screening fails."""

    def __init__(self, *, language_endpoint: str, safety_endpoint: str, credential: Any) -> None:
        self._language_endpoint = _azure_endpoint(language_endpoint)
        self._safety_endpoint = _azure_endpoint(safety_endpoint)
        self._credential = require_keyless_credential(credential, component="IQ safety")

    async def _post(self, url: str, payload: dict) -> dict:
        try:
            token = await self._credential.get_token(SCOPE_COGNITIVE_SERVICES)
            async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
                response = await client.post(url, headers={"Authorization": f"Bearer {token.token}"}, json=payload)
                response.raise_for_status()
                data = response.json()
            if not isinstance(data, dict):
                raise ValueError("Invalid managed safety response")
            return data
        except httpx.HTTPStatusError as exc:
            raise IQUnavailable(f"safety_service_http_{exc.response.status_code}") from exc
        except Exception as exc:
            raise IQUnavailable("safety_service_unavailable") from exc

    async def redact(self, text: str) -> str:
        data = await self._post(
            f"{self._language_endpoint}/language/:analyze-text?api-version=2023-04-01",
            {
                "kind": "PiiEntityRecognition",
                "analysisInput": {"documents": [{"id": "1", "language": "en", "text": text}]},
                "parameters": {"modelVersion": "latest"},
            },
        )
        result = data.get("results")
        if not isinstance(result, dict) or result.get("errors"):
            raise IQUnavailable("pii_redaction_failed")
        documents = result.get("documents")
        if not isinstance(documents, list) or len(documents) != 1:
            raise IQUnavailable("pii_redaction_failed")
        document = documents[0]
        if (
            not isinstance(document, dict)
            or document.get("id") != "1"
            or document.get("warnings")
            or not isinstance(document.get("redactedText"), str)
        ):
            raise IQUnavailable("pii_redaction_failed")
        return document["redactedText"]

    async def screen(self, query: str, passages: list[str]) -> None:
        if not passages:
            return
        # Prompt Shields accepts at most five documents totalling 10,000 characters.
        batches: list[list[str]] = []
        current: list[str] = []
        units = 0
        for passage in passages:
            size = len(passage.encode("utf-16-le")) // 2
            if size > 9000:
                raise IQUnavailable("prompt_shield_document_too_large")
            if current and (len(current) == 5 or units + size > 9000):
                batches.append(current)
                current, units = [], 0
            current.append(passage)
            units += size
        if current:
            batches.append(current)
        for batch in batches:
            data = await self._post(
                f"{self._safety_endpoint}/contentsafety/text:shieldPrompt?api-version=2024-09-01",
                {"userPrompt": query, "documents": batch},
            )
            prompt = data.get("userPromptAnalysis")
            documents = data.get("documentsAnalysis")
            if (
                not isinstance(prompt, dict)
                or type(prompt.get("attackDetected")) is not bool
                or not isinstance(documents, list)
                or len(documents) != len(batch)
                or any(not isinstance(item, dict) or type(item.get("attackDetected")) is not bool for item in documents)
            ):
                raise IQUnavailable("prompt_shield_failed")
            if prompt["attackDetected"] or any(item["attackDetected"] for item in documents):
                raise IQDenied("denied_boundary", "prompt_attack_detected")
