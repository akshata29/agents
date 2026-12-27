"""Tavily web-search fallback for Deep Research.

Tavily is a REAL, optional third-party web search used only until the P04 IQ gateway replaces it. It sends
free-text queries outside the Azure boundary, so it is available only when BOTH hold:

* ``TAVILY_API_KEY`` is set (a Key Vault reference at deployment; never a default and never committed), and
* the shared accelerator flag resolves ``IQ_WEB_FALLBACK=tavily`` (which itself requires
  ``ALLOW_EXTERNAL_DATA_BOUNDARY=true``; see ``accelerator_common.settings.feature_flags``).

When it is not available, :meth:`TavilySearchService.search` raises :class:`TavilyUnavailableError` with the
reason. It never returns canned, cached or replayed content, so a missing web source can never be mistaken
for "the web had nothing to say". Failures of an available service raise :class:`TavilySearchError`.

Privacy: query text, URLs and response bodies are never logged (only lengths and counts), and error
messages carry the exception type and HTTP status only.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional

import httpx
import structlog
from accelerator_common.settings import load_feature_flags

logger = structlog.get_logger(__name__)


def _strip_private_keys(data: Dict[str, Any]) -> Dict[str, Any]:
    """Return a shallow copy without private keys."""
    return {k: v for k, v in data.items() if not k.startswith("_")}


class TavilyUnavailableError(RuntimeError):
    """The optional Tavily web fallback is not configured or not permitted (never a silent no-op)."""


class TavilySearchError(RuntimeError):
    """An available Tavily call failed. The message carries the error type / HTTP status only."""


class Source:
    """Represents a text search result source"""

    def __init__(self, title: str, content: str, url: str):
        self._data: Dict[str, Any] = {
            "title": title,
            "content": content,
            "url": url,
            "source_type": "web"
        }

    @property
    def title(self) -> str:
        return self._data["title"]

    @title.setter
    def title(self, value: str) -> None:
        self._data["title"] = value

    @property
    def content(self) -> str:
        return self._data["content"]

    @content.setter
    def content(self, value: str) -> None:
        self._data["content"] = value

    @property
    def url(self) -> str:
        return self._data["url"]

    @url.setter
    def url(self, value: str) -> None:
        self._data["url"] = value

    @property
    def source_type(self) -> str:
        return self._data["source_type"]

    def to_dict(self) -> Dict[str, Any]:
        """Return a serializable representation."""
        return dict(self._data)

    def get(self, key: str, default: Optional[Any] = None) -> Any:
        return self._data.get(key, default)

    def __getitem__(self, key: str) -> Any:
        return self._data[key]

    def __iter__(self):
        return iter(self._data)

    def items(self):
        return self._data.items()

    def __len__(self) -> int:
        return len(self._data)

    def __repr__(self) -> str:
        return f"Source(title={self.title!r}, url={self.url!r})"


class ImageSource:
    """Represents an image search result"""

    def __init__(self, url: str, description: Optional[str] = None):
        self._data: Dict[str, Any] = {
            "url": url,
            "description": description,
            "source_type": "image"
        }

    @property
    def url(self) -> str:
        return self._data["url"]

    @url.setter
    def url(self, value: str) -> None:
        self._data["url"] = value

    @property
    def description(self) -> Optional[str]:
        return self._data["description"]

    @description.setter
    def description(self, value: Optional[str]) -> None:
        self._data["description"] = value

    @property
    def source_type(self) -> str:
        return self._data["source_type"]

    def to_dict(self) -> Dict[str, Any]:
        return dict(self._data)

    def get(self, key: str, default: Optional[Any] = None) -> Any:
        return self._data.get(key, default)

    def __getitem__(self, key: str) -> Any:
        return self._data[key]

    def __iter__(self):
        return iter(self._data)

    def items(self):
        return self._data.items()

    def __len__(self) -> int:
        return len(self._data)

    def __repr__(self) -> str:
        return f"ImageSource(url={self.url!r})"


def _clip_content(content: str, limit: int) -> str:
    """Clip ``content`` to ``limit`` characters, preferring a sentence boundary."""
    if len(content) <= limit:
        return content
    truncated = content[:limit]
    last_period = truncated.rfind(".")
    if last_period > limit * 0.9:
        return truncated[: last_period + 1]
    return truncated + "..."


class TavilySearchService:
    """Optional web search via the Tavily API (real service; explicit unavailability)."""

    MAX_QUERY_LENGTH = 400  # Tavily API limit
    MAX_CONTENT_CHARS = 80000  # per-source cap
    DEFAULT_BASE_URL = "https://api.tavily.com"

    def __init__(
        self,
        api_key: Optional[str] = None,
        *,
        web_fallback_enabled: Optional[bool] = None,
        base_url: Optional[str] = None,
        timeout_seconds: float = 30.0,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ):
        self.api_key = (api_key or "").strip() or None
        if web_fallback_enabled is None:
            # The shared flag resolves profile + ALLOW_EXTERNAL_DATA_BOUNDARY + IQ_WEB_FALLBACK.
            web_fallback_enabled = load_feature_flags().iq_web_fallback == "tavily"
        self._web_fallback_enabled = bool(web_fallback_enabled)
        self.base_url = (base_url or self.DEFAULT_BASE_URL).rstrip("/")
        self._timeout = timeout_seconds
        self._transport = transport

    # ------------------------------------------------------------------ availability
    @property
    def available(self) -> bool:
        """True only when a key is configured AND the web fallback is permitted."""
        return self.api_key is not None and self._web_fallback_enabled

    @property
    def unavailable_reason(self) -> Optional[str]:
        """Why the fallback is off (setting names only; no values), or ``None`` when available."""
        if self.api_key is None:
            return "TAVILY_API_KEY is not configured (set it as a Key Vault reference)"
        if not self._web_fallback_enabled:
            return (
                "the web fallback is disabled (set IQ_WEB_FALLBACK=tavily and "
                "ALLOW_EXTERNAL_DATA_BOUNDARY=true to permit sending queries to Tavily)"
            )
        return None

    def _truncate_query(self, query: str) -> str:
        """
        Truncate query to fit within Tavily's 400-character limit.

        Args:
            query: Original query string

        Returns:
            Truncated query that fits within API limits
        """
        if len(query) <= self.MAX_QUERY_LENGTH:
            return query

        # Try to truncate at word boundaries when possible
        truncated = query[:self.MAX_QUERY_LENGTH]

        # Find the last space to avoid cutting off mid-word
        last_space = truncated.rfind(' ')
        if last_space > self.MAX_QUERY_LENGTH * 0.8:  # Only if we don't lose too much
            truncated = truncated[:last_space]

        # Lengths only: the query text is user-supplied content and is never logged.
        logger.warning(
            "Query truncated for Tavily API",
            original_length=len(query),
            truncated_length=len(truncated),
        )

        return truncated

    async def search(
        self,
        query: str,
        max_results: int = 5,
        search_depth: str = "advanced",
        topic: str = "general",
        include_images: bool = True
    ) -> Dict[str, Any]:
        """
        Perform a web search using Tavily API

        Args:
            query: The search query
            max_results: Maximum number of results to return
            search_depth: Search depth ('basic' or 'advanced')
            topic: Search topic/category
            include_images: Whether to include image results

        Returns:
            Dictionary containing search results with 'sources' and 'images' keys

        Raises:
            TavilyUnavailableError: the web fallback is not configured or not permitted.
            TavilySearchError: the call failed (type / HTTP status only in the message).
        """
        if not self.available:
            raise TavilyUnavailableError(f"Web search is unavailable: {self.unavailable_reason}")

        truncated_query = self._truncate_query(query)
        search_params = {
            "query": truncated_query.replace("\\", "").replace('"', ""),
            "search_depth": search_depth,
            "topic": topic,
            "max_results": max(1, min(int(max_results), 20)),
            "include_images": include_images,
            "include_image_descriptions": True,
            "include_answer": False,
            "include_raw_content": True
        }
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}"
        }

        try:
            async with httpx.AsyncClient(timeout=self._timeout, transport=self._transport) as client:
                response = await client.post(f"{self.base_url}/search", json=search_params, headers=headers)
        except httpx.HTTPError as exc:
            logger.error("Tavily search failed", error_type=type(exc).__name__)
            raise TavilySearchError(f"Tavily search failed ({type(exc).__name__})") from exc

        if response.status_code != 200:
            logger.error("Tavily API request failed", status=response.status_code)
            raise TavilySearchError(f"Tavily search failed (HTTP {response.status_code})")

        try:
            data = response.json()
        except ValueError as exc:
            logger.error("Tavily returned a non-JSON response")
            raise TavilySearchError("Tavily search failed (invalid JSON response)") from exc

        sources: List[Source] = []
        for result in data.get("results", []) or []:
            if not (result.get("content") and result.get("url")):
                continue
            # Prefer whole raw page content when it fits the per-source cap, then the snippet; only
            # clip (at a sentence boundary where possible) when neither fits.
            raw_content = result.get("raw_content") or ""
            regular_content = result.get("content") or ""
            if raw_content and len(raw_content) <= self.MAX_CONTENT_CHARS:
                content = raw_content
            elif regular_content and len(regular_content) <= self.MAX_CONTENT_CHARS:
                content = regular_content
            else:
                content = _clip_content(raw_content or regular_content, self.MAX_CONTENT_CHARS)
            sources.append(
                Source(
                    title=result.get("title", ""),
                    content=content,
                    url=result.get("url", ""),
                )
            )

        image_sources: List[ImageSource] = []
        for image in data.get("images", []) or []:
            # Tavily returns plain URL strings unless image descriptions are requested.
            if isinstance(image, str):
                image = {"url": image, "description": ""}
            if image.get("url"):
                image_sources.append(
                    ImageSource(url=image.get("url", ""), description=image.get("description", ""))
                )

        logger.info(
            "Tavily search completed",
            query_chars=len(query),
            results_count=len(sources),
            images_count=len(image_sources),
        )
        return {"sources": sources, "images": image_sources}

    def format_context_for_llm(self, sources: List[Source], max_total_chars: int = 240000) -> str:
        """
        Format search results as context for LLM processing with content length limits

        Args:
            sources: List of search result sources
            max_total_chars: Maximum total characters for all content combined

        Returns:
            Formatted context string with citations, truncated if necessary
        """
        if not sources:
            return "No search results available."

        context_parts = []
        total_chars = 0
        max_chars_per_source = max_total_chars // max(len(sources), 1)  # Distribute evenly

        for idx, source in enumerate(sources, 1):
            # Calculate remaining space
            remaining_chars = max_total_chars - total_chars
            if remaining_chars <= 0:
                logger.warning(
                    "Context truncated - reached maximum character limit",
                    sources_processed=idx-1,
                    total_sources=len(sources),
                    total_chars=total_chars
                )
                break

            # Limit this source's content to available space or per-source limit
            source_char_limit = min(max_chars_per_source, remaining_chars - 100)  # Reserve space for metadata

            # Truncate content if necessary
            content = source.content
            if len(content) > source_char_limit:
                # Try to truncate at sentence boundary
                truncated = content[:source_char_limit]
                last_period = truncated.rfind('.')
                last_newline = truncated.rfind('\n')
                last_boundary = max(last_period, last_newline)

                if last_boundary > source_char_limit * 0.7:  # Only if we don't lose too much
                    content = truncated[:last_boundary + 1]
                else:
                    content = truncated + "..."

                logger.debug(
                    "Source content truncated",
                    source_index=idx,
                    original_length=len(source.content),
                    truncated_length=len(content)
                )

            # Format with citation number
            source_text = f"[{idx}] {source.title}\nURL: {source.url}\n{content}\n"
            context_parts.append(source_text)
            total_chars += len(source_text)

        return "\n".join(context_parts)

    async def search_and_format(
        self,
        query: str,
        research_goal: str,
        max_results: int = 5
    ) -> Dict[str, Any]:
        """
        Perform search and format results for LLM consumption

        Args:
            query: The search query
            research_goal: The research goal/objective
            max_results: Maximum number of results

        Returns:
            Dictionary with formatted context and metadata
        """
        search_results = await self.search(query, max_results=max_results)

        context = self.format_context_for_llm(search_results["sources"])

        return {
            "query": query,
            "research_goal": research_goal,
            "context": context,
            "sources": search_results["sources"],
            "images": search_results["images"],
            "sources_count": len(search_results["sources"])
        }


def ensure_source_dict(source: Any) -> Dict[str, Any]:
    """Normalize a source-like object into a dictionary."""
    if isinstance(source, Source):
        return source.to_dict()

    if isinstance(source, ImageSource):
        return source.to_dict()

    if isinstance(source, dict):
        return dict(source)

    # Support Pydantic/BaseModel style objects
    if hasattr(source, "model_dump"):
        try:
            dumped = source.model_dump()
            dumped = dict(dumped)  # type: ignore[arg-type]
        except TypeError:
            dumped = dict(getattr(source, "dict")())  # type: ignore[call-arg]
        dumped = _strip_private_keys(dumped)
        if "source_type" not in dumped:
            if "file_id" in dumped:
                dumped["source_type"] = dumped.get("source_type", "document")
        if "title" not in dumped and "filename" in dumped:
            dumped["title"] = dumped["filename"]
        if "url" not in dumped and "file_path" in dumped:
            dumped["url"] = dumped["file_path"]
        return dumped

    if hasattr(source, "dict") and callable(getattr(source, "dict")):
        dumped = dict(source.dict())  # type: ignore[attr-defined]
        dumped = _strip_private_keys(dumped)
        if "title" not in dumped and "filename" in dumped:
            dumped["title"] = dumped["filename"]
        return dumped

    if hasattr(source, "__dict__"):
        raw = _strip_private_keys(dict(vars(source)))
        raw.setdefault("title", raw.get("filename", "Unknown Source"))
        return raw

    # Fallback to basic representation
    return {
        "title": getattr(source, "title", "Unknown Source"),
        "content": getattr(source, "content", ""),
        "url": getattr(source, "url", ""),
        "source_type": getattr(source, "source_type", "unknown")
    }


def ensure_sources_dict(sources: Iterable[Any]) -> List[Dict[str, Any]]:
    """Normalize a collection of source-like objects into dictionaries."""
    return [ensure_source_dict(source) for source in sources]
