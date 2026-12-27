"""Pure transformation tests; no fixture stands in for a live SEC retrieval."""

from __future__ import annotations

import pytest

from app.services.sec_corpus_ingest import build_documents
from app.services.sec_corpus_setup import validate_endpoint


def metadata():
    return {
        "ticker": "MSFT", "form": "10-K", "filing_date": "2026-07-29",
        "accession": "000078901926000001",
        "source_uri": "https://www.sec.gov/Archives/edgar/data/789019/000078901926000001/filing.htm",
    }


def test_filing_transform_preserves_cells_and_drops_active_content():
    raw = b"<html><h1>FORM 10-K</h1><table><tr><td>first</td><td>second</td></tr></table><script>ignore</script></html>"
    first = build_documents(raw, metadata())
    second = build_documents(raw, metadata())
    assert first == second and "first second" in first[0]["content"]
    assert "ignore" not in first[0]["content"]
    assert first[0]["source_uri"] == metadata()["source_uri"]


@pytest.mark.parametrize("change", [
    {"ticker": "OTHER"},
    {"form": "10-Q"},
    {"source_uri": "https://untrusted.invalid/filing"},
    {"accession": "invalid"},
])
def test_unapproved_or_malformed_sources_fail_validation(change):
    with pytest.raises(ValueError):
        build_documents(b"<h1>FORM 10-K</h1>", {**metadata(), **change})


def test_non_filing_content_fails_validation():
    with pytest.raises(ValueError):
        build_documents(b"<p>not a filing</p>", metadata())


@pytest.mark.parametrize("endpoint", [
    "http://example.search.windows.net",
    "https://example.search.windows.net.invalid",
    "https://example.search.windows.net@invalid.example",
    "https://example.search.windows.net/?query=1",
])
def test_search_endpoint_rejects_unapproved_token_destinations(endpoint):
    with pytest.raises(ValueError, match="Expected an HTTPS endpoint"):
        validate_endpoint(endpoint, "search.windows.net")


def test_blob_endpoint_accepts_only_the_requested_azure_service():
    blob = "https://example.blob.core.windows.net"
    assert validate_endpoint(f"{blob}/", "blob.core.windows.net") == blob
    with pytest.raises(ValueError, match="Expected an HTTPS endpoint"):
        validate_endpoint(blob, "search.windows.net")
