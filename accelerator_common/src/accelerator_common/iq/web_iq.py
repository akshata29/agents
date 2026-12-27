"""Foundry Web Search Grounding using the live Responses API."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from accelerator_common.foundry.models import REASONING_MAX_COMPLETION_FLOOR

from .interfaces import AclMode, DataBoundary, IQCallContext, IQProvider, IQRequest, IQUnavailable, SourcePassage
from .tool_registry import ToolClass, register_tool

register_tool("web_iq.search", ToolClass.WEB_IQ)


def _mapping(value: Any) -> dict:
    if isinstance(value, dict):
        return value
    dump = getattr(value, "model_dump", None)
    return dump(exclude_none=True) if callable(dump) else {}


class WebIQAdapter:
    """Return actual search snippets, never model-generated text as a source excerpt."""

    provider = IQProvider.WEB_IQ
    backend = "foundry-web-search-responses"
    boundary = DataBoundary.PUBLIC_WEB_EXTERNAL
    acl_mode = AclMode.NONE_PUBLIC_WEB
    kb_or_index = None
    api_version = "v1"

    def __init__(self, *, client: Any, model: str) -> None:
        self._client = client
        self._model = model

    async def retrieve(self, req: IQRequest, ctx: IQCallContext) -> list[SourcePassage]:
        try:
            response = await self._client.responses.create(
                model=self._model,
                input=req.query,
                tools=[{"type": "web_search"}],
                tool_choice="required",
                include=["web_search_call.results"],
                reasoning={"effort": "low"},
                max_output_tokens=REASONING_MAX_COMPLETION_FLOOR,
                store=False,
            )
        except Exception as exc:
            raise IQUnavailable("web_search_unavailable") from exc

        calls = [item for item in map(_mapping, response.output) if item.get("type") == "web_search_call"]
        if not calls or not any(call.get("status") == "completed" for call in calls):
            raise IQUnavailable("web_search_not_executed")
        passages: list[SourcePassage] = []
        seen: set[str] = set()
        for call in calls:
            if call.get("status") != "completed":
                continue
            results = call.get("results")
            if not isinstance(results, list):
                continue
            for result in results:
                item = _mapping(result)
                url, snippet = item.get("url"), item.get("snippet")
                if not isinstance(url, str) or not isinstance(snippet, str) or not snippet.strip():
                    continue
                parsed = urlsplit(url)
                if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or url in seen:
                    continue
                seen.add(url)
                passages.append(
                    SourcePassage(
                        text=snippet[:4000],
                        source_uri=url,
                        source_title=item.get("title") if isinstance(item.get("title"), str) else None,
                    )
                )
                if len(passages) >= req.top_k:
                    return passages
        if passages:
            return passages
        # A generated answer or a citation URL alone is not an extractive source passage.
        raise IQUnavailable("web_search_snippets_unavailable")
