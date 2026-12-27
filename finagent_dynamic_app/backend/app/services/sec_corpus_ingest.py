"""Ingest one real public SEC filing into the approved Search corpus."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import re
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from azure.core.exceptions import ResourceExistsError
from azure.identity.aio import AzureCliCredential
from azure.search.documents.aio import SearchClient
from azure.storage.blob.aio import BlobServiceClient

from ..infra.settings import Settings
from .sec_corpus_setup import INDEX, validate_endpoint

_CIK = "0000789019"
_TICKER = "MSFT"
_MAX_SOURCE_BYTES = 20 * 1024 * 1024
_CHUNK_CHARS = 3500
_CONTAINER = "iq-sec-corpus"


class _FilingText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._ignored = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in {"script", "style", "noscript"}:
            self._ignored += 1
        elif tag.lower() in {"p", "div", "br", "tr", "h1", "h2", "h3", "h4", "li"}:
            self.parts.append("\n")
        elif tag.lower() in {"td", "th"}:
            self.parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in {"script", "style", "noscript"} and self._ignored:
            self._ignored -= 1
        elif tag.lower() in {"p", "div", "tr", "h1", "h2", "h3", "h4", "li"}:
            self.parts.append("\n")
        elif tag.lower() in {"td", "th"}:
            self.parts.append(" ")

    def handle_data(self, data: str) -> None:
        if not self._ignored:
            self.parts.append(data)


def build_documents(raw: bytes, metadata: dict[str, str]) -> list[dict[str, Any]]:
    """Validate Bronze data and construct stable, bounded Search documents."""
    url = urlsplit(metadata.get("source_uri", ""))
    if (
        metadata.get("ticker") != _TICKER
        or metadata.get("form") != "10-K"
        or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", metadata.get("filing_date", ""))
        or not re.fullmatch(r"\d{18}", metadata.get("accession", ""))
        or url.scheme != "https"
        or url.hostname != "www.sec.gov"
        or url.username or url.password
        or not url.path.startswith(f"/Archives/edgar/data/789019/{metadata['accession']}/")
        or url.query or url.fragment
        or not raw or len(raw) > _MAX_SOURCE_BYTES
    ):
        raise ValueError("Invalid public SEC source metadata")
    parser = _FilingText()
    parser.feed(raw.decode("utf-8", errors="strict"))
    paragraphs = [re.sub(r"\s+", " ", part).strip() for part in "".join(parser.parts).splitlines()]
    paragraphs = [paragraph for paragraph in paragraphs if paragraph]
    if not paragraphs:
        raise ValueError("Public SEC filing contains no extractable text")
    text = "\n".join(paragraphs)
    if not re.search(r"\b(?:FORM\s+10-K|ANNUAL REPORT)\b", text[:100_000], re.IGNORECASE):
        raise ValueError("Source does not identify an annual filing")
    chunks: list[str] = []
    while text:
        if len(text) <= _CHUNK_CHARS:
            chunks.append(text)
            break
        split = text.rfind("\n", 0, _CHUNK_CHARS)
        split = split if split >= _CHUNK_CHARS // 2 else _CHUNK_CHARS
        chunks.append(text[:split].strip())
        text = text[split:].lstrip()
    return [
        {
            "id": hashlib.sha256(f"{metadata['accession']}:{i}".encode()).hexdigest(),
            "content": chunk,
            "title": f"{_TICKER} 10-K filed {metadata['filing_date']}",
            "source_uri": metadata["source_uri"],
            "ticker": _TICKER,
            "form": "10-K",
            "filing_date": metadata["filing_date"],
            "accession": metadata["accession"],
            "chunk_id": str(i),
        }
        for i, chunk in enumerate(chunks) if chunk
    ]


async def _fetch_filing(user_agent: str) -> tuple[bytes, dict[str, str]]:
    if not user_agent or "@" not in user_agent or "example.com" in user_agent.lower():
        raise ValueError("A real SEC identification contact is required")
    headers = {"User-Agent": user_agent, "Accept-Encoding": "gzip, deflate"}
    async with httpx.AsyncClient(headers=headers, timeout=60, follow_redirects=False) as client:
        response = await client.get(f"https://data.sec.gov/submissions/CIK{_CIK}.json")
        response.raise_for_status()
        filings = response.json()["filings"]["recent"]
        row = next(i for i, value in enumerate(filings["form"]) if value == "10-K")
        accession = filings["accessionNumber"][row].replace("-", "")
        filename = filings["primaryDocument"][row]
        if not re.fullmatch(r"\d{18}", accession) or not re.fullmatch(r"[A-Za-z0-9._-]+", filename):
            raise ValueError("SEC filing identifier is invalid")
        source_uri = f"https://www.sec.gov/Archives/edgar/data/789019/{accession}/{filename}"
        await asyncio.sleep(1)
        async with client.stream("GET", source_uri) as filing:
            filing.raise_for_status()
            body = bytearray()
            async for block in filing.aiter_bytes():
                body.extend(block)
                if len(body) > _MAX_SOURCE_BYTES:
                    raise ValueError("SEC filing exceeds the approved input bound")
    return bytes(body), {
        "ticker": _TICKER, "form": "10-K", "filing_date": filings["filingDate"][row],
        "accession": accession, "source_uri": source_uri,
    }


async def ingest(search_endpoint: str, blob_endpoint: str) -> int:
    """Land the faithful source first, then validate, chunk and index it."""
    search_endpoint = validate_endpoint(search_endpoint, "search.windows.net")
    blob_endpoint = validate_endpoint(blob_endpoint, "blob.core.windows.net")
    env_file = Path(__file__).resolve().parents[2] / ".env"
    raw, metadata = await _fetch_filing(Settings(_env_file=env_file).sec_user_agent)
    digest = hashlib.sha256(raw).hexdigest()
    blob_name = f"bronze/sec/{_CIK}/{metadata['accession']}/filing.html"
    async with AzureCliCredential() as credential:
        async with BlobServiceClient(blob_endpoint, credential=credential, retry_total=0) as blobs:
            blob = blobs.get_blob_client(container=_CONTAINER, blob=blob_name)
            try:
                await blob.upload_blob(raw, overwrite=False, metadata={"sha256": digest})
            except ResourceExistsError:
                properties = await blob.get_blob_properties()
                existing = await (await blob.download_blob()).readall()
                if (
                    (properties.metadata or {}).get("sha256") != digest
                    or hashlib.sha256(existing).hexdigest() != digest
                ):
                    raise RuntimeError("Existing Bronze source differs; refusing overwrite") from None
            try:
                documents = build_documents(raw, metadata)
            except (UnicodeError, ValueError):
                malformed = blobs.get_blob_client(container=_CONTAINER, blob=f"malformed/sec/{digest}.txt")
                try:
                    await malformed.upload_blob("validation_failed", overwrite=False)
                except ResourceExistsError:
                    pass
                raise
        async with SearchClient(search_endpoint, INDEX, credential=credential, api_version="2026-10-01", retry_total=0) as search:
            for start in range(0, len(documents), 100):
                results = await search.upload_documents(documents[start:start + 100])
                if not all(item.succeeded for item in results):
                    raise RuntimeError("Search rejected at least one filing chunk")
    return len(documents)


def main() -> None:
    parser = argparse.ArgumentParser(description="Ingest the approved public SEC filing.")
    parser.add_argument("--ingest", action="store_true", help="Fetch and index the real approved public filing.")
    parser.add_argument("--search-endpoint", required=True, help="The approved Azure AI Search endpoint.")
    parser.add_argument("--blob-endpoint", required=True, help="The approved Azure Blob Storage endpoint.")
    args = parser.parse_args()
    if not args.ingest:
        parser.error("Pass --ingest only after the public corpus and Bronze access are approved")
    try:
        count = asyncio.run(ingest(args.search_endpoint, args.blob_endpoint))
        print(f"Indexed {count} public SEC filing chunks.")
    except Exception as exc:
        print(f"SEC ingestion stopped: {type(exc).__name__}; inspect live state before retry.")
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
