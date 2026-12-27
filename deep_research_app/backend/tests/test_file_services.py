"""Document upload and extraction services - UNIT-TEST DOUBLES.

* Blob Storage is an in-memory double (``FakeBlobService``) that enforces the two behaviours the real service
  has and the handler relies on: ``overwrite=False`` conflicts and ``ResourceNotFoundError`` for missing blobs.
* Document Intelligence is a recording stub, additionally checked against the *installed SDK's* real
  ``begin_analyze_document`` signature so the call shape cannot drift from what the SDK accepts.
* Cosmos is the shared in-memory store from ``test_research_repository`` behind the real ``ResearchRepository``.
* DOCX extraction is real (python-docx over in-memory bytes); TXT decoding is real.

A passing test here is NOT evidence about Azure Blob Storage or Azure AI Document Intelligence themselves.
"""

from __future__ import annotations

import inspect
import io
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

import pytest
from azure.ai.documentintelligence.aio import DocumentIntelligenceClient
from azure.ai.documentintelligence.models import DocumentContentFormat
from azure.core.credentials import AzureSasCredential
from azure.core.exceptions import ResourceExistsError, ResourceNotFoundError
from conftest import TokenCred, record_logs
from docx import Document as DocxDocument
from fastapi import UploadFile
from starlette.datastructures import Headers
from test_research_repository import STATE, _Account, account, make_state_only_repo  # noqa: F401

from accelerator_common.identity.credentials import KeylessCredentialRequired

from app.models.file_models import FileMetadata, FileType, ProcessingStatus
from app.persistence import PersistenceUnavailableError
from app.services import document_intelligence_service as di_module
from app.services import file_handler as handler_module
from app.services.document_intelligence_service import DocumentIntelligenceService, _docx_to_markdown
from app.services.file_handler import FileHandler, UploadValidationError

CONTAINER = "research-documents"


# ============================================================================
# Unit-test doubles
# ============================================================================


class _Downloader:
    def __init__(self, data: bytes) -> None:
        self._data = data

    async def readall(self) -> bytes:
        return self._data


class _FakeBlob:
    def __init__(self, service: "FakeBlobService", container: str, name: str) -> None:
        self._service, self._container, self._name = service, container, name

    @property
    def url(self) -> str:
        # A credential-free URL, exactly like a real blob URL without a SAS query string.
        return f"https://account.blob.invalid/{self._container}/{self._name}"

    async def upload_blob(self, data: Any, overwrite: bool = False) -> None:
        key = (self._container, self._name)
        self._service.ops.append(("upload", self._container, self._name, overwrite))
        if key in self._service.blobs and not overwrite:
            raise ResourceExistsError("the blob already exists")
        self._service.blobs[key] = bytes(data)

    async def download_blob(self) -> _Downloader:
        key = (self._container, self._name)
        self._service.ops.append(("download", self._container, self._name))
        if key not in self._service.blobs:
            raise ResourceNotFoundError("the blob does not exist")
        return _Downloader(self._service.blobs[key])

    async def delete_blob(self) -> None:
        self._service.ops.append(("delete", self._container, self._name))
        if self._service.delete_error is not None:
            raise self._service.delete_error
        self._service.blobs.pop((self._container, self._name), None)


class _FakeContainer:
    def __init__(self, service: "FakeBlobService", container: str) -> None:
        self._service, self._container = service, container

    async def list_blobs(self, name_starts_with: Optional[str] = None):
        self._service.ops.append(("list", self._container, name_starts_with))
        if self._service.list_error is not None:
            raise self._service.list_error
        for container, name in sorted(self._service.blobs):
            if container == self._container and name.startswith(name_starts_with or ""):
                yield SimpleNamespace(name=name)

    async def delete_blob(self, blob: str) -> None:
        self._service.ops.append(("delete", self._container, blob))
        self._service.blobs.pop((self._container, blob), None)


class FakeBlobService:
    """An in-memory Blob service account: ``(container, blob name) -> bytes`` plus an operation log."""

    def __init__(self) -> None:
        self.blobs: Dict[Tuple[str, str], bytes] = {}
        self.ops: List[Tuple[Any, ...]] = []
        self.delete_error: Optional[BaseException] = None
        self.list_error: Optional[BaseException] = None
        self.closed = False

    def get_blob_client(self, container: str, blob: str) -> _FakeBlob:
        return _FakeBlob(self, container, blob)

    def get_container_client(self, container: str) -> _FakeContainer:
        return _FakeContainer(self, container)

    async def close(self) -> None:
        self.closed = True


class _RecordingIO(io.BytesIO):
    """Remembers how much each ``read`` asked for (proves the size cap is applied while reading)."""

    def __init__(self, data: bytes) -> None:
        super().__init__(data)
        self.requested: List[int] = []

    def read(self, size: Optional[int] = -1) -> bytes:
        self.requested.append(-1 if size is None else size)
        return super().read(size)


def _upload(name: Optional[str], data: bytes = b"hello world", content_type: str = "text/plain") -> UploadFile:
    return UploadFile(file=io.BytesIO(data), filename=name, headers=Headers({"content-type": content_type}))


@pytest.fixture
def blobs() -> FakeBlobService:
    return FakeBlobService()


@pytest.fixture
def handler(account: _Account, blobs: FakeBlobService) -> FileHandler:  # noqa: F811 - the fixture is imported
    return FileHandler(
        repository=make_state_only_repo(),
        azure_blob_storage_name="account",
        azure_storage_container=CONTAINER,
        blob_service_client=blobs,
    )


def _documents(account_: _Account) -> List[Dict[str, Any]]:
    return [d for d in account_.docs(STATE) if d.get("data_type") == "document"]


# ============================================================================
# FileHandler: upload
# ============================================================================


@pytest.mark.asyncio
async def test_upload_stores_the_original_blob_and_a_pending_metadata_document(
    handler: FileHandler, blobs: FakeBlobService, account: _Account  # noqa: F811
) -> None:
    metadata = await handler.save_upload(_upload("Quarterly Report.TXT", b"hello"), "session-1", "doc-1", "user-1")

    assert (metadata.id, metadata.session_id, metadata.user_id) == ("doc-1", "session-1", "user-1")
    assert metadata.filename == "Quarterly Report.TXT"
    assert metadata.file_type is FileType.TXT
    assert metadata.file_size == 5
    assert metadata.processing_status is ProcessingStatus.PENDING
    assert metadata.file_path == f"https://account.blob.invalid/{CONTAINER}/session-1/doc-1.txt"
    assert "?" not in metadata.file_path  # credential-free: no SAS token, no account key
    assert blobs.blobs == {(CONTAINER, "session-1/doc-1.txt"): b"hello"}
    stored = _documents(account)
    assert [(d["id"], d["user_id"], d["session_id"]) for d in stored] == [("doc-1", "user-1", "session-1")]
    assert stored[0]["processing_status"] == "pending"


@pytest.mark.asyncio
async def test_a_second_upload_with_the_same_id_is_a_conflict_not_an_overwrite(
    handler: FileHandler, blobs: FakeBlobService
) -> None:
    await handler.save_upload(_upload("a.txt", b"first"), "session-1", "doc-1", "user-1")
    with pytest.raises(ResourceExistsError):
        await handler.save_upload(_upload("a.txt", b"second"), "session-1", "doc-1", "user-1")
    assert blobs.blobs[(CONTAINER, "session-1/doc-1.txt")] == b"first"


@pytest.mark.parametrize(
    "content_type, stored",
    [
        ("text/plain", "text/plain"),
        ("application/vnd.openxmlformats-officedocument.wordprocessingml.document",) * 2,
        ("text/plain; charset=utf-8", "application/octet-stream"),
        ("<script>alert(1)</script>", "application/octet-stream"),
        ("", "application/octet-stream"),
    ],
)
@pytest.mark.asyncio
async def test_the_stored_mime_type_is_a_plain_type_or_the_safe_default(
    handler: FileHandler, content_type: str, stored: str
) -> None:
    metadata = await handler.save_upload(_upload("a.txt", content_type=content_type), "s1", "doc-1", "u1")
    assert metadata.mime_type == stored


@pytest.mark.asyncio
async def test_a_client_supplied_directory_part_is_dropped_and_never_reaches_the_blob_name(
    handler: FileHandler, blobs: FakeBlobService
) -> None:
    metadata = await handler.save_upload(_upload("..\\..\\etc/evil.txt"), "session-1", "doc-1", "user-1")
    assert metadata.filename == "evil.txt"
    assert list(blobs.blobs) == [(CONTAINER, "session-1/doc-1.txt")]


@pytest.mark.asyncio
async def test_a_very_long_file_name_is_shortened_before_its_extension(handler: FileHandler) -> None:
    metadata = await handler.save_upload(_upload("n" * 400 + ".txt"), "s1", "doc-1", "u1")
    assert len(metadata.filename) == 255
    assert metadata.filename.endswith(".txt")
    assert metadata.file_type is FileType.TXT


@pytest.mark.parametrize(
    "filename, session_id, user_id, message",
    [
        (None, "s1", "u1", "A file name is required"),
        ("   ", "s1", "u1", "A file name is required"),
        ("report.exe", "s1", "u1", "Unsupported file type: .exe"),
        ("no-extension", "s1", "u1", "Unsupported file type: "),
        ("report.txt", "../escape", "u1", "Invalid session id"),
        ("report.txt", "", "u1", "Invalid session id"),
        ("report.txt", "s1", "", "An authenticated user is required"),
    ],
)
@pytest.mark.asyncio
async def test_invalid_uploads_are_rejected_with_fixed_text_and_store_nothing(
    handler: FileHandler,
    blobs: FakeBlobService,
    account: _Account,  # noqa: F811
    filename: Optional[str],
    session_id: str,
    user_id: str,
    message: str,
) -> None:
    with pytest.raises(UploadValidationError) as raised:
        await handler.save_upload(_upload(filename), session_id, "doc-1", user_id)

    assert str(raised.value) == message
    assert blobs.blobs == {} and not [op for op in blobs.ops if op[0] == "upload"]
    assert _documents(account) == []


@pytest.mark.asyncio
async def test_an_oversized_upload_is_refused_after_reading_at_most_the_limit_plus_one_byte(
    handler: FileHandler, blobs: FakeBlobService
) -> None:
    handler.max_upload_size = 2 * 1024 * 1024
    data = _RecordingIO(b"x" * (handler.max_upload_size + 1))
    upload = UploadFile(file=data, filename="big.txt", headers=Headers({"content-type": "text/plain"}))

    with pytest.raises(UploadValidationError) as raised:
        await handler.save_upload(upload, "s1", "doc-1", "u1")

    assert str(raised.value) == "File exceeds the maximum upload size of 2 MB"
    assert data.requested == [handler.max_upload_size + 1]  # never reads the whole (possibly huge) body
    assert blobs.blobs == {}


@pytest.mark.asyncio
async def test_a_failed_metadata_write_removes_the_orphan_blob(
    handler: FileHandler, blobs: FakeBlobService, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _boom(_metadata: FileMetadata) -> None:
        raise RuntimeError("cosmos is down")

    monkeypatch.setattr(handler._repository, "create_document", _boom)

    with pytest.raises(RuntimeError, match="cosmos is down"):
        await handler.save_upload(_upload("a.txt"), "session-1", "doc-1", "user-1")

    assert blobs.blobs == {}
    assert ("delete", CONTAINER, "session-1/doc-1.txt") in blobs.ops


@pytest.mark.asyncio
async def test_a_failed_orphan_cleanup_never_masks_the_original_error_or_logs_its_text(
    handler: FileHandler, blobs: FakeBlobService, monkeypatch: pytest.MonkeyPatch
) -> None:
    logs = record_logs(monkeypatch, handler_module)

    async def _boom(_metadata: FileMetadata) -> None:
        raise RuntimeError("cosmos is down")

    monkeypatch.setattr(handler._repository, "create_document", _boom)
    blobs.delete_error = ConnectionError("storage secret detail")

    with pytest.raises(RuntimeError, match="cosmos is down"):
        await handler.save_upload(_upload("a.txt"), "session-1", "doc-1", "user-1")

    assert ("warning", "Orphan blob cleanup failed", {"error_type": "ConnectionError"}) in logs.records
    assert "storage secret detail" not in logs.text()


@pytest.mark.asyncio
async def test_uploads_never_log_file_names_or_content(
    handler: FileHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    logs = record_logs(monkeypatch, handler_module)
    await handler.save_upload(_upload("confidential-merger-memo.txt", b"secret figures"), "s1", "doc-1", "u1")
    assert logs.records
    assert "confidential" not in logs.text() and "secret figures" not in logs.text()


# ============================================================================
# FileHandler: content, listing, cleanup
# ============================================================================


@pytest.mark.asyncio
async def test_the_original_can_be_downloaded_and_a_missing_blob_is_file_not_found(
    handler: FileHandler, blobs: FakeBlobService
) -> None:
    metadata = await handler.save_upload(_upload("a.txt", b"original bytes"), "s1", "doc-1", "u1")
    assert await handler.download_original(metadata) == b"original bytes"

    blobs.blobs.clear()
    with pytest.raises(FileNotFoundError):
        await handler.download_original(metadata)


@pytest.mark.asyncio
async def test_the_blob_name_is_derived_never_read_from_the_stored_path(
    handler: FileHandler, blobs: FakeBlobService
) -> None:
    metadata = await handler.save_upload(_upload("a.txt", b"original bytes"), "s1", "doc-1", "u1")
    blobs.blobs[(CONTAINER, "elsewhere/other.txt")] = b"somebody else's data"
    metadata.file_path = f"https://account.blob.invalid/{CONTAINER}/elsewhere/other.txt"
    assert await handler.download_original(metadata) == b"original bytes"


@pytest.mark.asyncio
async def test_markdown_is_stored_beside_the_original_and_the_document_is_marked_completed(
    handler: FileHandler, blobs: FakeBlobService, account: _Account  # noqa: F811
) -> None:
    await handler.save_upload(_upload("a.txt", b"original bytes"), "s1", "doc-1", "u1")

    updated = await handler.save_markdown_content("doc-1", "# Extracted\n\nText.", {"word_count": 2})

    assert updated.processing_status is ProcessingStatus.COMPLETED
    assert updated.markdown_path == "s1/doc-1.extracted.md"
    assert updated.processed_timestamp is not None and updated.error_message is None
    assert updated.metadata["word_count"] == 2
    # The extracted markdown cannot collide with (or replace) the original upload.
    assert blobs.blobs[(CONTAINER, "s1/doc-1.txt")] == b"original bytes"
    assert blobs.blobs[(CONTAINER, "s1/doc-1.extracted.md")] == b"# Extracted\n\nText."
    assert _documents(account)[0]["processing_status"] == "completed"
    assert await handler.get_document_content("doc-1") == "# Extracted\n\nText."


@pytest.mark.asyncio
async def test_content_is_absent_until_processed_and_for_unknown_documents(handler: FileHandler) -> None:
    await handler.save_upload(_upload("a.txt"), "s1", "doc-1", "u1")
    assert await handler.get_document_content("doc-1") is None  # uploaded but not processed yet
    assert await handler.get_document_content("no-such-document") is None
    with pytest.raises(ValueError, match="File metadata not found"):
        await handler.save_markdown_content("no-such-document", "text")


@pytest.mark.asyncio
async def test_listing_returns_only_the_callers_completed_documents(handler: FileHandler) -> None:
    await handler.save_upload(_upload("done.txt"), "s1", "doc-done", "u1")
    await handler.save_upload(_upload("pending.txt"), "s1", "doc-pending", "u1")
    await handler.save_upload(_upload("other.txt"), "s2", "doc-other", "u2")
    await handler.save_markdown_content("doc-done", "text")
    await handler.save_markdown_content("doc-other", "text")

    assert [m.id for m in await handler.list_documents("u1")] == ["doc-done"]
    assert [m.id for m in await handler.list_documents("u1", "s1")] == ["doc-done"]
    assert await handler.list_documents("u1", "s2") == []
    assert [m.id for m in await handler.list_documents("u2")] == ["doc-other"]


@pytest.mark.asyncio
async def test_deleting_a_session_removes_only_that_sessions_blobs(handler: FileHandler, blobs: FakeBlobService) -> None:
    for name in ("s1/doc-1.txt", "s1/doc-1.extracted.md", "s10/doc-2.txt", "s2/doc-3.txt"):
        blobs.blobs[(CONTAINER, name)] = b"x"
    blobs.blobs[("other-container", "s1/doc-9.txt")] = b"x"

    assert await handler.delete_session_files("s1") == 2

    assert sorted(blobs.blobs) == [
        ("other-container", "s1/doc-9.txt"),
        (CONTAINER, "s10/doc-2.txt"),
        (CONTAINER, "s2/doc-3.txt"),
    ]  # the prefix ends with "/", so "s1" never matches "s10"


@pytest.mark.asyncio
async def test_session_cleanup_is_best_effort_and_logs_only_the_error_type(
    handler: FileHandler, blobs: FakeBlobService, monkeypatch: pytest.MonkeyPatch
) -> None:
    logs = record_logs(monkeypatch, handler_module)
    blobs.list_error = ConnectionError("private account detail")

    assert await handler.delete_session_files("s1") == 0

    assert logs.records[-1][:2] == ("warning", "Session blob cleanup failed")
    assert "private account detail" not in logs.text()


@pytest.mark.asyncio
async def test_session_cleanup_refuses_an_invalid_session_id_without_touching_storage(
    handler: FileHandler, blobs: FakeBlobService
) -> None:
    assert await handler.delete_session_files("../escape") == 0
    assert blobs.ops == []


# ============================================================================
# FileHandler: configuration and identity
# ============================================================================


@pytest.mark.asyncio
async def test_without_storage_or_persistence_the_handler_says_so_instead_of_writing_locally(
    blobs: FakeBlobService, account: _Account  # noqa: F811
) -> None:
    no_storage = FileHandler(repository=make_state_only_repo())
    assert (no_storage.storage_configured, no_storage.persistence_configured) == (False, True)
    with pytest.raises(PersistenceUnavailableError, match="Document storage is not configured"):
        await no_storage.save_upload(_upload("a.txt"), "s1", "doc-1", "u1")
    assert await no_storage.delete_session_files("s1") == 0

    no_persistence = FileHandler(repository=None, blob_service_client=blobs)
    assert (no_persistence.storage_configured, no_persistence.persistence_configured) == (True, False)
    with pytest.raises(PersistenceUnavailableError, match="Document metadata persistence is not configured"):
        await no_persistence.save_upload(_upload("a.txt"), "s1", "doc-1", "u1")
    assert blobs.blobs == {}


@pytest.mark.asyncio
async def test_the_blob_client_is_built_keylessly_from_the_account_name_and_released_on_shutdown() -> None:
    built = FileHandler(repository=None, azure_blob_storage_name="myaccount", credential=TokenCred())

    assert built.storage_configured
    assert built._blob_service.url.startswith("https://myaccount.blob.core.windows.net")
    await built.shutdown()
    assert not built.storage_configured


@pytest.mark.parametrize("credential", ["a-storage-account-key", {"token": "resource-token"}, AzureSasCredential("sig=x")])
def test_account_keys_sas_tokens_and_resource_tokens_are_refused(credential: Any) -> None:
    with pytest.raises(KeylessCredentialRequired):
        FileHandler(repository=None, azure_blob_storage_name="myaccount", credential=credential)


@pytest.mark.asyncio
async def test_shutdown_closes_the_injected_blob_service(handler: FileHandler, blobs: FakeBlobService) -> None:
    await handler.shutdown()
    assert blobs.closed is True
    assert handler.storage_configured is False


# ============================================================================
# DocumentIntelligenceService
# ============================================================================


class _FakePoller:
    def __init__(self, result: Any) -> None:
        self._result = result

    async def result(self) -> Any:
        return self._result


class _FakeDocumentIntelligence:
    """Records ``begin_analyze_document`` calls and answers with a canned ``AnalyzeResult``-shaped object."""

    def __init__(self, result: Any) -> None:
        self._result = result
        self.calls: List[Tuple[str, bytes, Dict[str, Any]]] = []
        self.closed = False

    async def begin_analyze_document(self, model_id: str, body: Any, **kwargs: Any) -> _FakePoller:
        self.calls.append((model_id, body.read(), kwargs))
        return _FakePoller(self._result)

    async def close(self) -> None:
        self.closed = True


def _meta(file_type: FileType, filename: str = "confidential-board-minutes") -> FileMetadata:
    return FileMetadata(
        id="doc-1", session_id="s1", user_id="u1", filename=f"{filename}.{file_type.value}", file_type=file_type,
        file_size=1, mime_type="application/octet-stream", file_path="https://blob.invalid/s1/doc-1",
    )


def _docx_bytes() -> bytes:
    document = DocxDocument()
    document.add_heading("Annual Report", level=1)
    document.add_paragraph("Revenue grew steadily.")
    document.add_heading("Outlook", level=2)
    document.add_paragraph("")  # blank paragraphs are skipped
    table = document.add_table(rows=2, cols=2)
    for row, values in enumerate((("Metric", "Value"), ("Segments", "3"))):
        for column, value in enumerate(values):
            table.cell(row, column).text = value
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


@pytest.mark.asyncio
async def test_a_pdf_is_analysed_with_the_layout_model_and_markdown_output() -> None:
    result = SimpleNamespace(content="# Title\n\nSome text here.", pages=[1, 2], tables=[1], figures=[])
    client = _FakeDocumentIntelligence(result)
    service = DocumentIntelligenceService("https://di.invalid", client=client)

    extracted = await service.process_document(_meta(FileType.PDF), b"%PDF-1.7 bytes")

    assert client.calls == [
        (
            "prebuilt-layout",
            b"%PDF-1.7 bytes",
            {"content_type": "application/octet-stream", "output_content_format": DocumentContentFormat.MARKDOWN},
        )
    ]
    assert extracted["markdown_content"] == "# Title\n\nSome text here."
    assert extracted["metadata"] == {
        "page_count": 2, "word_count": 5, "has_tables": True, "table_count": 1,
        "has_figures": False, "figure_count": 0,
    }


def test_the_pdf_call_shape_is_accepted_by_the_installed_sdk_signature() -> None:
    signature = inspect.signature(DocumentIntelligenceClient.begin_analyze_document)
    # Raises TypeError if the SDK does not accept the arguments the service passes.
    signature.bind(
        None, "prebuilt-layout", io.BytesIO(b""), content_type="application/octet-stream",
        output_content_format=DocumentContentFormat.MARKDOWN,
    )
    assert "output_content_format" in signature.parameters


@pytest.mark.asyncio
async def test_a_pdf_without_pages_tables_or_text_yields_empty_but_well_formed_output() -> None:
    result = SimpleNamespace(content=None, pages=None, tables=None, figures=None)
    service = DocumentIntelligenceService("https://di.invalid", client=_FakeDocumentIntelligence(result))

    extracted = await service.process_document(_meta(FileType.PDF), b"%PDF")

    assert extracted["markdown_content"] == ""
    assert extracted["metadata"]["page_count"] == 0 and extracted["metadata"]["has_tables"] is False


@pytest.mark.asyncio
async def test_a_docx_is_converted_in_memory_with_headings_and_tables() -> None:
    service = DocumentIntelligenceService("https://di.invalid", client=_FakeDocumentIntelligence(None))

    extracted = await service.process_document(_meta(FileType.DOCX), _docx_bytes())

    markdown = extracted["markdown_content"]
    assert "# Annual Report" in markdown and "## Outlook" in markdown
    assert "Revenue grew steadily." in markdown
    assert "## Tables" in markdown and "### Table 1" in markdown
    assert "| Metric | Value |" in markdown and "| Segments | 3 |" in markdown
    assert extracted["metadata"]["table_count"] == 1
    assert extracted["metadata"]["section_count"] == 2
    assert extracted["metadata"]["word_count"] == 6  # "Annual Report" + the sentence + "Outlook"


def test_a_corrupt_docx_raises_instead_of_returning_empty_text() -> None:
    with pytest.raises(Exception):
        _docx_to_markdown(b"this is not a zip archive")


@pytest.mark.asyncio
async def test_text_is_decoded_as_utf8_dropping_a_byte_order_mark_and_replacing_bad_bytes() -> None:
    service = DocumentIntelligenceService("https://di.invalid", client=_FakeDocumentIntelligence(None))

    bom = await service.process_document(_meta(FileType.TXT), b"\xef\xbb\xbfhello world\nsecond line")
    assert bom["markdown_content"] == "hello world\nsecond line"
    assert bom["metadata"] == {"line_count": 2, "word_count": 4, "char_count": 23}

    broken = await service.process_document(_meta(FileType.TXT), b"caf\xe9 au lait")
    assert broken["markdown_content"] == "caf\ufffd au lait"


@pytest.mark.asyncio
async def test_processing_logs_ids_sizes_and_error_types_but_never_names_or_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    logs = record_logs(monkeypatch, di_module)
    client = _FakeDocumentIntelligence(SimpleNamespace(content="secret figures", pages=[1], tables=[], figures=[]))
    service = DocumentIntelligenceService("https://di.invalid", client=client)

    await service.process_document(_meta(FileType.PDF), b"%PDF")
    await service.process_document(_meta(FileType.TXT), b"secret figures")
    with pytest.raises(Exception):
        await service.process_document(_meta(FileType.DOCX), b"not a zip secret figures")

    assert logs.records
    flat = logs.text()
    assert "confidential" not in flat and "secret figures" not in flat
    assert any(event == "Failed to process document" and "error_type" in fields for _, event, fields in logs.records)


@pytest.mark.asyncio
async def test_an_unsupported_type_is_an_error() -> None:
    service = DocumentIntelligenceService("https://di.invalid", client=_FakeDocumentIntelligence(None))
    # ``FileType`` has exactly three members, so the guard is only reachable by a future, not yet handled member.
    unknown = SimpleNamespace(id="doc-1", file_type=SimpleNamespace(value="xlsx"))
    with pytest.raises(ValueError, match="Unsupported file type"):
        await service.process_document(unknown, b"x")


def test_an_endpoint_is_required_unless_a_client_is_injected() -> None:
    with pytest.raises(ValueError, match="endpoint is required"):
        DocumentIntelligenceService("", credential=TokenCred())
    DocumentIntelligenceService("", client=_FakeDocumentIntelligence(None))  # an injected client needs none


@pytest.mark.asyncio
async def test_the_client_is_built_keylessly_and_closed_with_the_service() -> None:
    service = DocumentIntelligenceService("https://di.invalid", credential=TokenCred())
    assert isinstance(service.client, DocumentIntelligenceClient)
    await service.close()


@pytest.mark.parametrize("credential", ["an-api-key", AzureSasCredential("sig=x")])
def test_document_intelligence_refuses_keys_and_sas_tokens(credential: Any) -> None:
    with pytest.raises(KeylessCredentialRequired):
        DocumentIntelligenceService("https://di.invalid", credential=credential)


@pytest.mark.asyncio
async def test_close_closes_the_injected_client() -> None:
    client = _FakeDocumentIntelligence(None)
    await DocumentIntelligenceService("https://di.invalid", client=client).close()
    assert client.closed is True
