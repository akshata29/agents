"""
File Handler Service for Deep Research Application

Manages uploaded research documents:

* the original upload and the extracted markdown live in Azure Blob Storage, accessed keylessly (Microsoft
  Entra ID / managed identity through the shared ``accelerator_common`` credential - no account key, no SAS,
  no client secret), and
* the document metadata lives in the Deep Research Cosmos state container (``data_type="document"``,
  partition key ``session_id``) through ``ResearchRepository``.

Nothing is written to local disk by this service (the previous implementation kept metadata JSON and markdown
under ``backend/data``), and the Blob container is never created at runtime (it is deployed by
infrastructure). File names and document content are never logged: only ids, sizes and counts.

Blob layout (inside the configured container)::

    {session_id}/{file_id}{ext}              the original upload
    {session_id}/{file_id}.extracted.md      the extracted markdown

Both live under the ``{session_id}/`` prefix so that deleting a session can remove everything with one prefix
listing.
"""

import re
from pathlib import PurePosixPath
from typing import Any, Dict, List, Optional, Tuple

import structlog
from azure.core.exceptions import ResourceNotFoundError
from azure.storage.blob.aio import BlobServiceClient
from fastapi import UploadFile

from accelerator_common.identity.credentials import build_async_credential, require_keyless_credential

from ..models.file_models import FileMetadata, FileType, ProcessingStatus
from ..models.persistence_models import ResearchSession, is_valid_session_id, utc_now
from ..persistence.research_repository import PersistenceUnavailableError, ResearchRepository

logger = structlog.get_logger(__name__)

_MIME_TYPE_PATTERN = re.compile(r"^[A-Za-z0-9][\w.+-]{0,126}/[A-Za-z0-9][\w.+-]{0,126}$")
_DEFAULT_MIME_TYPE = "application/octet-stream"
_MAX_EXTENSION_ECHO = 16
_MAX_NAME_LENGTH = 255


class UploadValidationError(ValueError):
    """A rejected upload. The message is fixed text (never a file name or content), safe to show the caller."""


class FileHandler:
    """
    Service for handling document operations in deep research.

    Responsibilities:
    - File upload to Azure Blob Storage (keyless)
    - File type detection and validation
    - Document metadata persistence (Cosmos, through the repository)
    - Document retrieval (original bytes and extracted markdown)
    """

    def __init__(
        self,
        *,
        repository: Optional[ResearchRepository],
        azure_blob_storage_name: Optional[str] = None,
        azure_storage_container: str = "research-documents",
        azure_client_id: Optional[str] = None,
        credential: Any = None,
        blob_service_client: Any = None,
    ) -> None:
        """
        Args:
            repository: Deep Research state repository (document metadata). ``None`` means persistence is
                not configured; operations that need it raise ``PersistenceUnavailableError``.
            azure_blob_storage_name: Storage account name (``https://<name>.blob.core.windows.net``).
            azure_storage_container: Blob container (must already exist; never created here).
            azure_client_id: Client id of a user-assigned managed identity (optional).
            credential: An Entra async token credential (optional; the shared default credential otherwise).
            blob_service_client: An already built Blob service client (tests).
        """
        self._repository = repository
        self.container_name = azure_storage_container
        self.storage_name = azure_blob_storage_name or ""
        self._blob_service: Any = blob_service_client
        self._credential: Any = None
        self._owns_credential = False

        if self._blob_service is None and self.storage_name:
            if credential is None:
                credential = build_async_credential(client_id=azure_client_id)
                self._owns_credential = True
            self._credential = require_keyless_credential(credential, component="FileHandler")
            self._blob_service = BlobServiceClient(
                account_url=f"https://{self.storage_name}.blob.core.windows.net",
                credential=self._credential,
            )

        # File extension mappings
        self.pdf_extensions = {".pdf"}
        self.docx_extensions = {".docx", ".doc"}
        self.txt_extensions = {".txt", ".text", ".md"}

        # Max file size (50 MB)
        self.max_upload_size = 50 * 1024 * 1024

        logger.info(
            "File handler initialized",
            container=self.container_name,
            storage_configured=self.storage_configured,
            persistence_configured=self._repository is not None,
        )

    # ------------------------------------------------------------------ lifecycle / readiness
    @property
    def storage_configured(self) -> bool:
        return self._blob_service is not None

    @property
    def persistence_configured(self) -> bool:
        return self._repository is not None

    async def shutdown(self) -> None:
        """Release the Blob client and, when owned, the credential."""
        service, self._blob_service = self._blob_service, None
        credential, self._credential = self._credential, None
        try:
            if service is not None:
                await service.close()
        finally:
            if self._owns_credential and credential is not None:
                await credential.close()
        logger.info("File handler shutdown")

    def _require_storage(self) -> Any:
        if self._blob_service is None:
            raise PersistenceUnavailableError("Document storage is not configured")
        return self._blob_service

    def _require_repository(self) -> ResearchRepository:
        if self._repository is None:
            raise PersistenceUnavailableError("Document metadata persistence is not configured")
        return self._repository

    # ------------------------------------------------------------------ validation helpers
    @staticmethod
    def _display_name(filename: Optional[str]) -> str:
        """The base name of an uploaded file (any client-supplied directory part is dropped).

        A name longer than the stored limit is shortened *before its extension*, so that the type check still
        sees the real extension of a very long file name.
        """
        name = PurePosixPath((filename or "").replace("\\", "/")).name.strip()
        if not name:
            raise UploadValidationError("A file name is required")
        if len(name) > _MAX_NAME_LENGTH:
            suffix = PurePosixPath(name).suffix
            if len(suffix) > _MAX_EXTENSION_ECHO:
                suffix = ""
            name = name[: _MAX_NAME_LENGTH - len(suffix)] + suffix
        return name

    def _detect_file_type(self, filename: str) -> FileType:
        """
        Detect file type from the filename extension.

        Raises:
            UploadValidationError: If the file type is not supported.
        """
        ext = PurePosixPath(filename).suffix.lower()

        if ext in self.pdf_extensions:
            return FileType.PDF
        if ext in self.docx_extensions:
            return FileType.DOCX
        if ext in self.txt_extensions:
            return FileType.TXT
        raise UploadValidationError(f"Unsupported file type: {ext[:_MAX_EXTENSION_ECHO]}")

    def validate_upload_name(self, filename: Optional[str]) -> Tuple[str, FileType]:
        """Cheap pre-flight check of an upload's name and type (before anything is read or stored)."""
        display_name = self._display_name(filename)
        return display_name, self._detect_file_type(display_name)

    @staticmethod
    def _original_blob_name(session_id: str, file_id: str, filename: str) -> str:
        return f"{session_id}/{file_id}{PurePosixPath(filename).suffix.lower()}"

    @staticmethod
    def _markdown_blob_name(session_id: str, file_id: str) -> str:
        return f"{session_id}/{file_id}.extracted.md"

    async def _read_bounded(self, file: UploadFile) -> bytes:
        """Read an upload, refusing anything larger than the maximum without reading all of it."""
        content = await file.read(self.max_upload_size + 1)
        if len(content) > self.max_upload_size:
            raise UploadValidationError(
                f"File exceeds the maximum upload size of {self.max_upload_size // (1024 * 1024)} MB"
            )
        return content

    # ------------------------------------------------------------------ sessions
    async def ensure_session(self, session_id: str, user_id: str) -> ResearchSession:
        """Return the session (created for ``user_id`` on first use). The caller checks the owner."""
        return await self._require_repository().ensure_session(session_id, user_id)

    # ------------------------------------------------------------------ upload / metadata
    async def save_upload(
        self,
        file: UploadFile,
        session_id: str,
        file_id: str,
        user_id: str,
    ) -> FileMetadata:
        """
        Save an uploaded file to Azure Blob Storage and create its metadata document.

        Raises:
            UploadValidationError: invalid session id / file name / file type / size (safe to show the caller).
            PersistenceUnavailableError: storage or metadata persistence is not configured.
        """
        blob_service = self._require_storage()
        repository = self._require_repository()
        if not is_valid_session_id(session_id):
            raise UploadValidationError("Invalid session id")
        if not user_id:
            raise UploadValidationError("An authenticated user is required")

        display_name, file_type = self.validate_upload_name(file.filename)
        content = await self._read_bounded(file)

        blob_name = self._original_blob_name(session_id, file_id, display_name)
        blob_client = blob_service.get_blob_client(container=self.container_name, blob=blob_name)
        await blob_client.upload_blob(content, overwrite=False)

        content_type = (file.content_type or "").strip()
        metadata = FileMetadata(
            id=file_id,
            session_id=session_id,
            user_id=user_id,
            filename=display_name,
            file_type=file_type,
            file_size=len(content),
            mime_type=content_type if _MIME_TYPE_PATTERN.match(content_type) else _DEFAULT_MIME_TYPE,
            file_path=blob_client.url,
            processing_status=ProcessingStatus.PENDING,
        )
        try:
            await repository.create_document(metadata)
        except Exception:
            # Do not leave an unreferenced copy of the upload behind.
            try:
                await blob_client.delete_blob()
            except Exception as cleanup_exc:
                logger.warning("Orphan blob cleanup failed", error_type=type(cleanup_exc).__name__)
            raise

        logger.info("File uploaded to blob storage", file_id=file_id, size_bytes=len(content))
        return metadata

    async def get_metadata(self, file_id: str) -> Optional[FileMetadata]:
        """Retrieve file metadata by ID (the caller enforces ownership)."""
        return await self._require_repository().get_document(file_id)

    async def update_metadata(self, metadata: FileMetadata) -> None:
        """Persist a changed metadata document."""
        await self._require_repository().save_document(metadata)

    async def list_documents(self, user_id: str, session_id: Optional[str] = None) -> List[FileMetadata]:
        """The caller's successfully processed documents (newest first), optionally for one session."""
        return await self._require_repository().list_documents(
            user_id, session_id, processing_status=ProcessingStatus.COMPLETED.value
        )

    # ------------------------------------------------------------------ content
    async def _download(self, blob_name: str) -> Optional[bytes]:
        blob_client = self._require_storage().get_blob_client(container=self.container_name, blob=blob_name)
        try:
            downloader = await blob_client.download_blob()
            return await downloader.readall()
        except ResourceNotFoundError:
            return None

    async def download_original(self, metadata: FileMetadata) -> bytes:
        """The original upload (the blob name is derived, never read from a stored path)."""
        content = await self._download(
            self._original_blob_name(metadata.session_id, metadata.id, metadata.filename)
        )
        if content is None:
            raise FileNotFoundError("The uploaded document is no longer in storage")
        return content

    async def save_markdown_content(
        self,
        file_id: str,
        markdown_content: str,
        metadata_updates: Optional[Dict[str, Any]] = None,
    ) -> FileMetadata:
        """Store the extracted markdown in Blob Storage and mark the document completed."""
        blob_service = self._require_storage()
        metadata = await self.get_metadata(file_id)
        if not metadata:
            raise ValueError(f"File metadata not found: {file_id}")

        blob_name = self._markdown_blob_name(metadata.session_id, file_id)
        blob_client = blob_service.get_blob_client(container=self.container_name, blob=blob_name)
        await blob_client.upload_blob(markdown_content.encode("utf-8"), overwrite=True)

        metadata.markdown_path = blob_name
        metadata.processing_status = ProcessingStatus.COMPLETED
        metadata.processed_timestamp = utc_now()
        metadata.error_message = None
        if metadata_updates:
            metadata.metadata.update(metadata_updates)

        await self.update_metadata(metadata)
        logger.info("Saved markdown content", file_id=file_id, size_chars=len(markdown_content))
        return metadata

    async def get_document_content(self, file_id: str) -> Optional[str]:
        """The extracted markdown of a processed document, or ``None`` when absent / not yet processed."""
        metadata = await self.get_metadata(file_id)
        if not metadata or not metadata.markdown_path:
            return None
        return await self.get_content_for(metadata)

    async def get_content_for(self, metadata: FileMetadata) -> Optional[str]:
        """The extracted markdown for an already loaded (and ownership-checked) metadata document."""
        if not metadata.markdown_path:
            return None
        content = await self._download(self._markdown_blob_name(metadata.session_id, metadata.id))
        return None if content is None else content.decode("utf-8")

    # ------------------------------------------------------------------ cleanup
    async def delete_session_files(self, session_id: str) -> int:
        """
        Best-effort removal of every blob of a session. Failures are logged (type only) and never raised:
        the caller has already deleted the session's documents.
        """
        if self._blob_service is None or not is_valid_session_id(session_id):
            return 0
        deleted = 0
        try:
            container = self._blob_service.get_container_client(self.container_name)
            async for blob in container.list_blobs(name_starts_with=f"{session_id}/"):
                await container.delete_blob(blob.name)
                deleted += 1
        except Exception as exc:
            logger.warning("Session blob cleanup failed", error_type=type(exc).__name__, deleted=deleted)
        return deleted
