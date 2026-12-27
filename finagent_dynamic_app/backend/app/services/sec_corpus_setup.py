"""Create only the approved, initially empty public SEC Search objects."""

from __future__ import annotations

import argparse
import asyncio
import re

from azure.core.exceptions import ResourceNotFoundError
from azure.identity.aio import AzureCliCredential
from azure.search.documents.indexes.aio import SearchIndexClient
from azure.search.documents.indexes.models import (
    KnowledgeBase,
    KnowledgeSourceReference,
    SearchableField,
    SearchIndex,
    SearchIndexFieldReference,
    SearchIndexKnowledgeSource,
    SearchIndexKnowledgeSourceParameters,
    SemanticConfiguration,
    SemanticField,
    SemanticPrioritizedFields,
    SemanticSearch,
    SimpleField,
)
from azure.search.documents.knowledgebases.models import KnowledgeRetrievalMinimalReasoningEffort

INDEX = "idx-finagent-sec-public"
SOURCE = "ks-finagent-filings"
KNOWLEDGE_BASE = "kb-finagent-public"
SEMANTIC = "sec-semantic"


def validate_endpoint(endpoint: str, service_suffix: str) -> str:
    if not re.fullmatch(rf"https://[a-z0-9-]+\.{re.escape(service_suffix)}/?", endpoint):
        raise ValueError(f"Expected an HTTPS endpoint under {service_suffix}")
    return endpoint.rstrip("/")


def build_objects() -> tuple[SearchIndex, SearchIndexKnowledgeSource, KnowledgeBase]:
    index = SearchIndex(
        name=INDEX,
        description="Public SEC filings for FinAgent; no customer or licensed transcript content.",
        fields=[
            SimpleField(name="id", type="Edm.String", key=True, filterable=True),
            SearchableField(name="content", analyzer_name="en.microsoft"),
            SearchableField(name="title"),
            SimpleField(name="source_uri", type="Edm.String"),
            SimpleField(name="ticker", type="Edm.String", filterable=True),
            SimpleField(name="form", type="Edm.String", filterable=True),
            SimpleField(name="filing_date", type="Edm.String", filterable=True),
            SimpleField(name="accession", type="Edm.String", filterable=True),
            SimpleField(name="chunk_id", type="Edm.String"),
        ],
        semantic_search=SemanticSearch(
            default_configuration_name=SEMANTIC,
            configurations=[
                SemanticConfiguration(
                    name=SEMANTIC,
                    prioritized_fields=SemanticPrioritizedFields(
                        title_field=SemanticField(field_name="title"),
                        content_fields=[SemanticField(field_name="content")],
                    ),
                )
            ],
        ),
    )
    source = SearchIndexKnowledgeSource(
        name=SOURCE,
        description="Public SEC filing text indexed for FinAgent.",
        search_index_parameters=SearchIndexKnowledgeSourceParameters(
            search_index_name=INDEX,
            semantic_configuration_name=SEMANTIC,
            source_data_fields=[
                SearchIndexFieldReference(name=name)
                for name in ("id", "content", "title", "source_uri", "ticker", "form", "filing_date", "accession", "chunk_id")
            ],
            search_fields=[SearchIndexFieldReference(name="content"), SearchIndexFieldReference(name="title")],
        ),
    )
    kb = KnowledgeBase(
        name=KNOWLEDGE_BASE,
        description="Extractive retrieval over public SEC filings only.",
        knowledge_sources=[KnowledgeSourceReference(name=SOURCE)],
        retrieval_reasoning_effort=KnowledgeRetrievalMinimalReasoningEffort(),
        output_mode="extractiveData",
    )
    return index, source, kb


def _matches_existing(name: str, actual: object, desired: object) -> bool:
    if name == INDEX:
        fields = {field.name: field for field in actual.fields}
        expected = {field.name: field for field in desired.fields}
        if set(fields) != set(expected):
            return False
        if any(
            (fields[key].key, fields[key].hidden, fields[key].searchable)
            != (expected[key].key, expected[key].hidden, expected[key].searchable)
            for key in fields
        ):
            return False
        semantic = actual.semantic_search
        return bool(
            semantic
            and semantic.default_configuration_name == SEMANTIC
            and any(config.name == SEMANTIC for config in semantic.configurations)
            and not actual.vector_search
        )
    if name == SOURCE:
        params = actual.search_index_parameters
        expected_fields = {field.name for field in desired.search_index_parameters.source_data_fields}
        return bool(
            actual.kind == "searchIndex"
            and params.search_index_name == INDEX
            and params.semantic_configuration_name == SEMANTIC
            and {field.name for field in params.source_data_fields or []} == expected_fields
            and {field.name for field in params.search_fields or []} == {"content", "title"}
            and not params.base_filter
        )
    return bool(
        [source.name for source in actual.knowledge_sources or []] == [SOURCE]
        and not actual.models
        and getattr(actual.retrieval_reasoning_effort, "kind", None) in (None, "minimal")
        and actual.output_mode == "extractiveData"
        and not actual.retrieval_instructions
        and not actual.answer_instructions
    )


async def initialize(search_endpoint: str) -> None:
    """Create missing objects and validate existing ones, never replacing them."""
    search_endpoint = validate_endpoint(search_endpoint, "search.windows.net")
    index, source, kb = build_objects()
    async with AzureCliCredential() as credential:
        async with SearchIndexClient(endpoint=search_endpoint, credential=credential, api_version="2026-10-01", retry_total=0) as client:
            for name, get, create, desired in (
                (INDEX, client.get_index, client.create_index, index),
                (SOURCE, client.get_knowledge_source, client.create_knowledge_source, source),
                (KNOWLEDGE_BASE, client.get_knowledge_base, client.create_knowledge_base, kb),
            ):
                try:
                    existing = await get(name)
                except ResourceNotFoundError:
                    await create(desired)
                    print(f"Created {name}; document ingestion has not run.")
                else:
                    if not _matches_existing(name, existing, desired):
                        raise RuntimeError(f"{name} differs from the approved definition")
                    print(f"Verified existing {name}.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Initialize the approved empty public SEC Search objects.")
    parser.add_argument("--initialize", action="store_true", help="Create missing objects; never overwrite existing ones.")
    parser.add_argument("--search-endpoint", required=True, help="The approved Azure AI Search endpoint.")
    args = parser.parse_args()
    if not args.initialize:
        parser.error("Pass --initialize only after approving the public SEC corpus setup")
    try:
        asyncio.run(initialize(args.search_endpoint))
    except Exception as exc:
        print(f"Search setup stopped: {type(exc).__name__}; inspect live objects before any retry.")
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
