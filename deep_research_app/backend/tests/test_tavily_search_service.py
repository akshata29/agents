"""Tavily web-search fallback - UNIT-TEST DOUBLES.

The HTTP layer is ``httpx.MockTransport`` (a local function standing in for ``api.tavily.com``); no request leaves
the process and no key is used. What these tests prove is the service's own contract:

* it is available only with a key AND the shared ``IQ_WEB_FALLBACK``/``ALLOW_EXTERNAL_DATA_BOUNDARY`` decision,
* when it is not available it fails loudly (``TavilyUnavailableError``) and makes NO network call - there is no
  canned, cached or replayed answer anywhere,
* failures carry the error type / HTTP status only, and nothing user-supplied (query text, URLs, the key) is
  ever logged or echoed.
"""

from __future__ import annotations

import json
from typing import Any, Callable, List, Optional

import httpx
import pytest
from conftest import record_logs

from app.models.file_models import DocumentSource
from app.services import tavily_search_service as tavily_module
from app.services.tavily_search_service import (
    ImageSource,
    Source,
    TavilySearchError,
    TavilySearchService,
    TavilyUnavailableError,
    _clip_content,
    ensure_source_dict,
    ensure_sources_dict,
)

API_KEY = "tvly-unit-test-key-0123456789"


class _Tavily:
    """A recording ``MockTransport``: ``answer`` maps a request to a response (or raises)."""

    def __init__(self, answer: Callable[[httpx.Request], httpx.Response]) -> None:
        self.requests: List[httpx.Request] = []
        self._answer = answer
        self.transport = httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self._answer(request)

    @property
    def last_body(self) -> dict:
        return json.loads(self.requests[-1].content)


def _ok(payload: Optional[dict] = None) -> _Tavily:
    return _Tavily(lambda request: httpx.Response(200, json=payload if payload is not None else {"results": []}))


def _service(tavily: _Tavily, **kwargs: Any) -> TavilySearchService:
    kwargs.setdefault("api_key", API_KEY)
    kwargs.setdefault("web_fallback_enabled", True)
    return TavilySearchService(transport=tavily.transport, **kwargs)


# ============================================================================
# Availability: real, optional, never silently canned
# ============================================================================


@pytest.mark.parametrize(
    "api_key, enabled, available",
    [(API_KEY, True, True), (API_KEY, False, False), (None, True, False), ("   ", True, False), (None, False, False)],
)
def test_it_is_available_only_with_a_key_and_the_fallback_permitted(api_key, enabled, available) -> None:
    assert TavilySearchService(api_key, web_fallback_enabled=enabled).available is available


def test_the_unavailable_reason_names_settings_never_values() -> None:
    no_key = TavilySearchService(None, web_fallback_enabled=True)
    assert "TAVILY_API_KEY" in no_key.unavailable_reason and "Key Vault" in no_key.unavailable_reason

    blocked = TavilySearchService(API_KEY, web_fallback_enabled=False)
    assert "IQ_WEB_FALLBACK=tavily" in blocked.unavailable_reason
    assert "ALLOW_EXTERNAL_DATA_BOUNDARY=true" in blocked.unavailable_reason
    assert API_KEY not in blocked.unavailable_reason

    assert TavilySearchService(API_KEY, web_fallback_enabled=True).unavailable_reason is None


@pytest.mark.parametrize(
    "env, available",
    [
        ({}, False),  # production profile: nothing external by default
        ({"IQ_WEB_FALLBACK": "tavily"}, False),  # asked for, but the data boundary was not opened
        ({"IQ_WEB_FALLBACK": "tavily", "ALLOW_EXTERNAL_DATA_BOUNDARY": "true"}, True),
        ({"IQ_WEB_FALLBACK": "none", "ALLOW_EXTERNAL_DATA_BOUNDARY": "true"}, False),
        ({"ACCEL_PROFILE": "demo"}, True),  # the demo profile opts in by default
    ],
)
def test_the_fallback_decision_comes_from_the_shared_feature_flags(monkeypatch, env, available) -> None:
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert TavilySearchService(API_KEY).available is available


@pytest.mark.asyncio
@pytest.mark.parametrize("api_key, enabled", [(None, True), (API_KEY, False)])
async def test_an_unavailable_service_raises_and_makes_no_network_call(api_key, enabled) -> None:
    tavily = _ok({"results": [{"title": "canned", "url": "https://example.invalid", "content": "canned"}]})
    service = _service(tavily, api_key=api_key, web_fallback_enabled=enabled)

    with pytest.raises(TavilyUnavailableError, match="Web search is unavailable"):
        await service.search("anything")
    with pytest.raises(TavilyUnavailableError):
        await service.search_and_format("anything", "goal")

    assert tavily.requests == []  # nothing was sent, and nothing was answered from a cache or a fixture


# ============================================================================
# Request shape
# ============================================================================


@pytest.mark.asyncio
async def test_the_request_is_a_bearer_authenticated_post_with_the_documented_body() -> None:
    tavily = _ok()
    await _service(tavily).search('quarterly "segment" results \\ 2025', max_results=7, search_depth="basic", topic="news")

    request = tavily.requests[0]
    assert (request.method, str(request.url)) == ("POST", "https://api.tavily.com/search")
    assert request.headers["authorization"] == f"Bearer {API_KEY}"
    assert request.headers["content-type"] == "application/json"
    assert tavily.last_body == {
        "query": "quarterly segment results  2025",  # quotes and backslashes are stripped from the query
        "search_depth": "basic",
        "topic": "news",
        "max_results": 7,
        "include_images": True,
        "include_image_descriptions": True,
        "include_answer": False,
        "include_raw_content": True,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("requested, sent", [(0, 1), (-5, 1), (3, 3), (20, 20), (500, 20)])
async def test_the_result_count_is_clamped_to_what_the_service_allows(requested, sent) -> None:
    tavily = _ok()
    await _service(tavily).search("q", max_results=requested)
    assert tavily.last_body["max_results"] == sent


@pytest.mark.asyncio
async def test_an_over_long_query_is_cut_to_the_service_limit_at_a_word_boundary() -> None:
    tavily = _ok()
    await _service(tavily).search("word " * 120)  # 600 characters

    sent = tavily.last_body["query"]
    assert len(sent) <= TavilySearchService.MAX_QUERY_LENGTH
    assert sent.endswith("word")  # cut between words, not in the middle of one


@pytest.mark.asyncio
async def test_a_custom_base_url_is_honoured_without_a_trailing_slash() -> None:
    tavily = _ok()
    await _service(tavily, base_url="https://search.gateway.invalid/").search("q")
    assert str(tavily.requests[0].url) == "https://search.gateway.invalid/search"


# ============================================================================
# Response mapping
# ============================================================================


@pytest.mark.asyncio
async def test_results_and_images_are_mapped_and_incomplete_entries_are_skipped() -> None:
    tavily = _ok(
        {
            "results": [
                {"title": "A", "url": "https://a.example/1", "content": "snippet a", "raw_content": "full page a"},
                {"title": "B", "url": "https://b.example/2", "content": "snippet b", "raw_content": None},
                {"title": "no url", "content": "text"},
                {"title": "no content", "url": "https://c.example/3", "content": ""},
            ],
            "images": [
                "https://img.example/1.png",
                {"url": "https://img.example/2.png", "description": "a chart"},
                {"description": "an image without a url"},
            ],
        }
    )

    found = await _service(tavily).search("q")

    assert [s.to_dict() for s in found["sources"]] == [
        {"title": "A", "content": "full page a", "url": "https://a.example/1", "source_type": "web"},
        {"title": "B", "content": "snippet b", "url": "https://b.example/2", "source_type": "web"},
    ]
    assert [i.to_dict() for i in found["images"]] == [
        {"url": "https://img.example/1.png", "description": "", "source_type": "image"},
        {"url": "https://img.example/2.png", "description": "a chart", "source_type": "image"},
    ]


@pytest.mark.asyncio
async def test_an_empty_answer_is_an_empty_result_not_an_error() -> None:
    found = await _service(_ok({"results": None, "images": None})).search("q")
    assert found == {"sources": [], "images": []}


@pytest.mark.asyncio
async def test_oversized_content_prefers_the_snippet_then_clips_at_a_sentence_boundary() -> None:
    huge_page = "Page text. " * 20
    tavily = _ok(
        {
            "results": [
                {"title": "snippet fits", "url": "https://a.example", "content": "Short snippet.", "raw_content": huge_page},
                {"title": "both too big", "url": "https://b.example", "content": huge_page, "raw_content": huge_page},
            ]
        }
    )
    service = _service(tavily)
    service.MAX_CONTENT_CHARS = 100

    first, second = (await service.search("q"))["sources"]

    assert first.content == "Short snippet."
    assert len(second.content) <= 101 and second.content.endswith((".", "..."))


def test_clip_content_prefers_a_sentence_end_near_the_limit() -> None:
    assert _clip_content("short", 100) == "short"
    text = "x" * 95 + ". tail that is cut"
    assert _clip_content(text, 100) == "x" * 95 + "."
    assert _clip_content("y" * 200, 100) == "y" * 100 + "..."


# ============================================================================
# Failures are explicit and content-free
# ============================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 401, 429, 500, 503])
async def test_a_non_200_answer_is_an_error_carrying_only_the_http_status(status: int) -> None:
    tavily = _Tavily(lambda request: httpx.Response(status, text=f"echoed query and key {API_KEY}"))

    with pytest.raises(TavilySearchError) as raised:
        await _service(tavily).search("confidential query")

    assert str(raised.value) == f"Tavily search failed (HTTP {status})"
    assert API_KEY not in str(raised.value) and "confidential" not in str(raised.value)


@pytest.mark.asyncio
async def test_a_transport_failure_is_an_error_carrying_only_the_exception_type() -> None:
    def _fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("could not reach host for confidential query", request=request)

    with pytest.raises(TavilySearchError) as raised:
        await _service(_Tavily(_fail)).search("confidential query")

    assert str(raised.value) == "Tavily search failed (ConnectError)"


@pytest.mark.asyncio
async def test_a_non_json_answer_is_an_error() -> None:
    tavily = _Tavily(lambda request: httpx.Response(200, content=b"<html>gateway error page</html>"))
    with pytest.raises(TavilySearchError, match=r"invalid JSON response"):
        await _service(tavily).search("q")


@pytest.mark.asyncio
async def test_nothing_user_supplied_or_secret_is_ever_logged(monkeypatch: pytest.MonkeyPatch) -> None:
    logs = record_logs(monkeypatch, tavily_module)
    secret_query = "confidential merger target " + "z" * 500  # also exercises the truncation warning
    ok = _ok({"results": [{"title": "T", "url": "https://private.example/path?token=abc", "content": "c"}]})
    await _service(ok).search(secret_query)
    for failing in (
        _Tavily(lambda request: httpx.Response(500, text=secret_query)),
        _Tavily(lambda request: httpx.Response(200, content=b"nope")),
    ):
        with pytest.raises(TavilySearchError):
            await _service(failing).search(secret_query)

    flat = logs.text()
    assert logs.records
    for secret in ("confidential", API_KEY, "private.example", "token=abc"):
        assert secret not in flat
    assert any(event == "Tavily search completed" and fields["query_chars"] == len(secret_query)
               for _, event, fields in logs.records)


# ============================================================================
# Formatting and normalisation helpers
# ============================================================================


@pytest.mark.asyncio
async def test_search_and_format_numbers_the_sources_for_citation() -> None:
    tavily = _ok(
        {
            "results": [
                {"title": "First", "url": "https://a.example", "content": "alpha"},
                {"title": "Second", "url": "https://b.example", "content": "beta"},
            ]
        }
    )

    formatted = await _service(tavily).search_and_format("the query", "the goal", max_results=2)

    assert formatted["context"] == "[1] First\nURL: https://a.example\nalpha\n\n[2] Second\nURL: https://b.example\nbeta\n"
    assert (formatted["query"], formatted["research_goal"], formatted["sources_count"]) == ("the query", "the goal", 2)
    assert [s["title"] for s in formatted["sources"]] == ["First", "Second"]


def test_format_context_handles_no_sources_and_truncates_to_the_budget() -> None:
    service = TavilySearchService(API_KEY, web_fallback_enabled=True)
    assert service.format_context_for_llm([]) == "No search results available."

    sources = [Source(title=f"T{i}", content="word " * 400, url=f"https://s{i}.example") for i in range(3)]
    context = service.format_context_for_llm(sources, max_total_chars=900)
    assert len(context) <= 900  # the whole formatted context honours the budget, headers included
    assert context.startswith("[1] T0\nURL: https://s0.example\n")


def test_ensure_source_dict_normalises_every_source_shape() -> None:
    web = Source(title="T", content="c", url="https://a.example")
    assert ensure_source_dict(web) == web.to_dict()
    assert ensure_source_dict(ImageSource("https://i.example", "d"))["source_type"] == "image"

    plain = {"title": "x", "url": "u"}
    copy = ensure_source_dict(plain)
    assert copy == plain and copy is not plain

    document = ensure_source_dict(DocumentSource(file_id="doc-1", filename="notes.pdf", content_excerpt="e"))
    assert document["source_type"] == "document" and document["title"] == "notes.pdf" and "url" not in document

    class _Legacy:
        def __init__(self) -> None:
            self.title, self.url, self._hidden = "legacy", "https://l.example", "private"

    legacy = ensure_source_dict(_Legacy())
    assert legacy["title"] == "legacy" and "_hidden" not in legacy

    assert [s["title"] for s in ensure_sources_dict([web, plain])] == ["T", "x"]
