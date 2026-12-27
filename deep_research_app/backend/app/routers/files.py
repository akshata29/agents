"""
Files Router - Deep Research Application

REST API endpoints for document upload, processing, and management.

Every route authenticates the caller (``current_principal``) and is scoped to the caller's own documents:

* the owner of an upload is the authenticated principal (a client-supplied ``user_id`` form/query value is
  accepted for backwards compatibility with the existing front end but ignored),
* a client-chosen ``session_id`` is validated and must belong to the caller (it is created on first use,
  because the front end uploads before it starts a research run),
* error details are fixed, user-safe text - never exception text, file names or document content.
"""

import uuid
from typing import List, Optional

import structlog
from azure.core.exceptions import AzureError
from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, UploadFile, status

from accelerator_common.identity.easy_auth import Principal

from ..auth import assert_owner, current_principal, principal_user_id
from ..models.file_models import FileMetadata, FileUploadResponse, ProcessingStatus
from ..models.persistence_models import is_valid_session_id
from ..persistence.research_repository import PersistenceUnavailableError
from ..services.document_intelligence_service import DocumentIntelligenceService
from ..services.file_handler import FileHandler, UploadValidationError

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/files", tags=["files"])

MAX_FILES_PER_UPLOAD = 10

# Storage internals (blob URL / blob name) are not part of the client contract.
_INTERNAL_FIELDS = {"file_path", "markdown_path"}

# Dependency to get service instances
_file_handler: Optional[FileHandler] = None
_doc_intelligence: Optional[DocumentIntelligenceService] = None


def set_services(file_handler: Optional[FileHandler], doc_intelligence: Optional[DocumentIntelligenceService]):
    """Set the service instances (called from main.py)."""
    global _file_handler, _doc_intelligence
    _file_handler = file_handler
    _doc_intelligence = doc_intelligence


def get_file_handler() -> FileHandler:
    """Dependency to get file handler instance."""
    if _file_handler is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="File handler not initialized",
        )
    return _file_handler


def get_doc_intelligence() -> DocumentIntelligenceService:
    """Dependency to get document intelligence instance."""
    if _doc_intelligence is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Document intelligence service not initialized",
        )
    return _doc_intelligence


class NoExtractableTextError(RuntimeError):
    """The document was processed but contained no text (for example a scanned image without text)."""


def _failure_message(exc: BaseException) -> str:
    """A user-safe description of a processing failure (no exception text, no file names)."""
    if isinstance(exc, NoExtractableTextError):
        return "No text could be extracted from the document"
    return f"Document processing failed ({type(exc).__name__})"


async def process_document_background(
    file_id: str,
    file_handler: FileHandler,
    doc_intelligence: DocumentIntelligenceService,
):
    """Background task to process an uploaded document (download -> extract markdown -> store)."""
    try:
        logger.info("Starting background document processing", file_id=file_id)

        # Get file metadata
        metadata = await file_handler.get_metadata(file_id)
        if not metadata:
            logger.error("File metadata not found", file_id=file_id)
            return

        # Update status to processing
        metadata.processing_status = ProcessingStatus.PROCESSING
        await file_handler.update_metadata(metadata)

        # Process document (the original is read from Blob Storage with the app's own identity)
        content = await file_handler.download_original(metadata)
        result = await doc_intelligence.process_document(metadata, content)
        if not str(result.get("markdown_content") or "").strip():
            raise NoExtractableTextError()

        # Save markdown content
        await file_handler.save_markdown_content(
            file_id=file_id,
            markdown_content=result["markdown_content"],
            metadata_updates=result["metadata"],
        )

        logger.info("Document processing completed", file_id=file_id)

    except Exception as exc:
        logger.error("Document processing failed", file_id=file_id, error_type=type(exc).__name__)

        # Update metadata with a safe error description
        try:
            metadata = await file_handler.get_metadata(file_id)
            if metadata:
                metadata.processing_status = ProcessingStatus.FAILED
                metadata.error_message = _failure_message(exc)
                await file_handler.update_metadata(metadata)
        except Exception as update_exc:
            logger.error(
                "Could not record the document processing failure",
                file_id=file_id,
                error_type=type(update_exc).__name__,
            )


def _service_unavailable(exc: BaseException) -> HTTPException:
    if isinstance(exc, PersistenceUnavailableError):
        return HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="Document storage is temporarily unavailable",
    )


@router.post(
    "/upload",
    response_model=FileUploadResponse,
    response_model_exclude={"files": {"__all__": _INTERNAL_FIELDS}},
    status_code=status.HTTP_201_CREATED,
)
async def upload_files(
    background_tasks: BackgroundTasks,
    files: List[UploadFile] = File(...),
    session_id: str = Form(...),
    user_id: str = Form(default=""),  # accepted for client compatibility; the owner is always the principal
    principal: Principal = Depends(current_principal),
    file_handler: FileHandler = Depends(get_file_handler),
    doc_intelligence: DocumentIntelligenceService = Depends(get_doc_intelligence),
):
    """
    Upload one or more documents (PDF, DOCX, TXT) for research.

    Supported formats:
    - PDF: .pdf
    - Word: .docx, .doc
    - Text: .txt, .md

    Args:
        background_tasks: FastAPI background tasks
        files: List of files to upload
        session_id: Session ID for organizing files (created for the caller on first use)

    Returns:
        FileUploadResponse with file metadata
    """
    owner_id = principal_user_id(principal)
    logger.info("Uploading files", file_count=len(files or []), session_id=session_id)

    # Validate file count
    if not files:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="No files provided")
    if len(files) > MAX_FILES_PER_UPLOAD:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Maximum {MAX_FILES_PER_UPLOAD} files allowed per upload",
        )
    if not is_valid_session_id(session_id):
        raise HTTPException(status_code=422, detail="Invalid session id")

    try:
        # Reject unsupported names/types before anything is stored (no partial uploads for bad input).
        for file in files:
            file_handler.validate_upload_name(file.filename)

        # The session is created on first use; a session that belongs to someone else is refused.
        session = await file_handler.ensure_session(session_id, owner_id)
        assert_owner(session, principal, what="Session")

        uploaded_files = []
        for file in files:
            file_id = f"doc-{uuid.uuid4()}"

            # Save file to blob storage and create its metadata document
            metadata = await file_handler.save_upload(
                file=file,
                session_id=session_id,
                file_id=file_id,
                user_id=owner_id,
            )
            uploaded_files.append(metadata)

        # Queue document processing in background (only once every file is stored)
        for metadata in uploaded_files:
            background_tasks.add_task(process_document_background, metadata.id, file_handler, doc_intelligence)

        logger.info("Files uploaded successfully", file_count=len(uploaded_files), session_id=session_id)

        return FileUploadResponse(
            success=True,
            message=f"Successfully uploaded {len(uploaded_files)} file(s). Processing in background.",
            files=uploaded_files,
        )

    except HTTPException:
        raise
    except UploadValidationError as exc:
        # Fixed text built by the file handler: never a file name or content.
        logger.warning("File validation error", error_type=type(exc).__name__)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except (PersistenceUnavailableError, AzureError) as exc:
        logger.error("File upload failed: storage unavailable", error_type=type(exc).__name__)
        raise _service_unavailable(exc)
    except Exception as exc:
        logger.error("File upload failed", error_type=type(exc).__name__)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Upload failed")


@router.get(
    "/documents",
    response_model=List[FileMetadata],
    response_model_exclude={"__all__": _INTERNAL_FIELDS},
)
async def list_documents(
    user_id: Optional[str] = None,  # accepted for client compatibility and ignored: the caller's documents only
    session_id: Optional[str] = None,
    principal: Principal = Depends(current_principal),
    file_handler: FileHandler = Depends(get_file_handler),
):
    """
    List the caller's successfully processed documents, optionally for one session.

    Args:
        session_id: Filter by session ID

    Returns:
        List of FileMetadata for successfully processed documents
    """
    if session_id is not None and not is_valid_session_id(session_id):
        raise HTTPException(status_code=422, detail="Invalid session id")

    try:
        documents = await file_handler.list_documents(principal_user_id(principal), session_id)
        logger.info("Retrieved documents", count=len(documents), session_scoped=session_id is not None)
        return documents

    except (PersistenceUnavailableError, AzureError) as exc:
        logger.error("Failed to list documents: storage unavailable", error_type=type(exc).__name__)
        raise _service_unavailable(exc)
    except Exception as exc:
        logger.error("Failed to list documents", error_type=type(exc).__name__)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to list documents")


@router.get(
    "/documents/{file_id}",
    response_model=FileMetadata,
    response_model_exclude=_INTERNAL_FIELDS,
)
async def get_document(
    file_id: str,
    principal: Principal = Depends(current_principal),
    file_handler: FileHandler = Depends(get_file_handler),
):
    """
    Get metadata for a specific document the caller owns.

    Args:
        file_id: File identifier

    Returns:
        FileMetadata
    """
    try:
        metadata = await file_handler.get_metadata(file_id)
        return assert_owner(metadata, principal, what="Document")

    except HTTPException:
        raise
    except (PersistenceUnavailableError, AzureError) as exc:
        logger.error("Failed to get document: storage unavailable", file_id=file_id, error_type=type(exc).__name__)
        raise _service_unavailable(exc)
    except Exception as exc:
        logger.error("Failed to get document", file_id=file_id, error_type=type(exc).__name__)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to get document")


@router.get("/documents/{file_id}/content")
async def get_document_content(
    file_id: str,
    principal: Principal = Depends(current_principal),
    file_handler: FileHandler = Depends(get_file_handler),
):
    """
    Get processed markdown content for a document the caller owns.

    Args:
        file_id: File identifier

    Returns:
        ``{"file_id": ..., "content": <markdown>}``
    """
    try:
        metadata = assert_owner(await file_handler.get_metadata(file_id), principal, what="Document")
        content = await file_handler.get_content_for(metadata)

        if not content:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Document content not found or not yet processed",
            )

        return {"file_id": file_id, "content": content}

    except HTTPException:
        raise
    except (PersistenceUnavailableError, AzureError) as exc:
        logger.error(
            "Failed to get document content: storage unavailable", file_id=file_id, error_type=type(exc).__name__
        )
        raise _service_unavailable(exc)
    except Exception as exc:
        logger.error("Failed to get document content", file_id=file_id, error_type=type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to get document content"
        )
