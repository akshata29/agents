"""
Document Intelligence Service for Deep Research Application

Processes uploaded documents (PDF, DOCX, TXT) and extracts their content as markdown.

* PDF  - Azure AI Document Intelligence ``prebuilt-layout`` with markdown output.
* DOCX - python-docx (text, headings and tables).
* TXT  - UTF-8 decoding.

Authentication is keyless (Microsoft Entra ID / managed identity through the shared
``accelerator_common`` credential). There is no API key, no SAS token and no temporary file on local disk:
the caller (``FileHandler``) downloads the original from Blob Storage with the same keyless identity and passes
the *bytes* in, so this service has no storage dependency at all. Entra authentication needs a
custom-subdomain Document Intelligence endpoint (``https://<name>.cognitiveservices.azure.com``).

Nothing user-supplied (file names, document text) is logged: only ids, sizes, counts and error types.
"""

import asyncio
import io
from typing import Any, Dict, Optional

import structlog
from azure.ai.documentintelligence.aio import DocumentIntelligenceClient
from azure.ai.documentintelligence.models import DocumentContentFormat
from docx import Document as DocxDocument

from accelerator_common.identity.credentials import build_async_credential, require_keyless_credential

from ..models.file_models import FileMetadata, FileType

logger = structlog.get_logger(__name__)


def _docx_to_markdown(content: bytes) -> Dict[str, Any]:
    """Blocking python-docx conversion (run in a worker thread)."""
    doc = DocxDocument(io.BytesIO(content))

    markdown_lines = []
    word_count = 0
    heading_count = 0

    for paragraph in doc.paragraphs:
        text = paragraph.text.strip()
        style_name = paragraph.style.name if paragraph.style is not None and paragraph.style.name else ""
        is_heading = style_name.startswith("Heading")
        if is_heading:
            heading_count += 1
        if not text:
            continue
        if is_heading:
            # "Heading 2" -> "##"; anything without a trailing number is treated as level 1.
            try:
                level = int(style_name.split()[-1])
            except ValueError:
                level = 1
            level = min(max(level, 1), 6)
            markdown_lines.append(f"{'#' * level} {text}\n")
        else:
            markdown_lines.append(f"{text}\n")
        word_count += len(text.split())

    table_count = len(doc.tables)
    if table_count > 0:
        markdown_lines.append("\n## Tables\n")
        for index, table in enumerate(doc.tables):
            markdown_lines.append(f"\n### Table {index + 1}\n")
            for row in table.rows:
                cells = [cell.text.strip() for cell in row.cells]
                markdown_lines.append("| " + " | ".join(cells) + " |\n")

    return {
        "markdown_content": "\n".join(markdown_lines),
        "metadata": {
            "paragraph_count": len(doc.paragraphs),
            "word_count": word_count,
            "table_count": table_count,
            "section_count": heading_count,
        },
    }


class DocumentIntelligenceService:
    """Extract markdown from PDF (Document Intelligence), DOCX (python-docx) and TXT documents."""

    def __init__(
        self,
        endpoint: str,
        *,
        azure_client_id: Optional[str] = None,
        credential: Any = None,
        client: Any = None,
    ) -> None:
        """
        Args:
            endpoint: Document Intelligence endpoint (custom subdomain, required for Entra auth).
            azure_client_id: Client id of a user-assigned managed identity (optional).
            credential: An Entra async token credential (optional; the shared default credential otherwise).
            client: An already built Document Intelligence client (tests); never combined with ``credential``.
        """
        self.endpoint = endpoint
        self._credential: Any = None
        self._owns_credential = False
        if client is None:
            if not endpoint:
                raise ValueError("A Document Intelligence endpoint is required")
            if credential is None:
                credential = build_async_credential(client_id=azure_client_id)
                self._owns_credential = True
            self._credential = require_keyless_credential(credential, component="DocumentIntelligenceService")
            client = DocumentIntelligenceClient(endpoint=endpoint, credential=self._credential)
        self.client = client
        logger.info("Document Intelligence service initialized")

    async def close(self) -> None:
        """Close the Document Intelligence client and, when owned, the credential."""
        try:
            await self.client.close()
        finally:
            if self._owns_credential and self._credential is not None:
                await self._credential.close()
                self._credential = None

    async def process_document(self, file_metadata: FileMetadata, content: bytes) -> Dict[str, Any]:
        """
        Extract the content of a document as markdown.

        Args:
            file_metadata: Metadata of the document (the file type selects the extractor).
            content: The original document bytes.

        Returns:
            ``{"markdown_content": str, "metadata": {...}}``
        """
        logger.info(
            "Processing document",
            file_id=file_metadata.id,
            file_type=file_metadata.file_type.value,
            size_bytes=len(content),
        )

        try:
            if file_metadata.file_type == FileType.PDF:
                return await self._process_pdf(file_metadata, content)
            if file_metadata.file_type == FileType.DOCX:
                return await self._process_docx(file_metadata, content)
            if file_metadata.file_type == FileType.TXT:
                return await self._process_txt(file_metadata, content)
            raise ValueError(f"Unsupported file type: {file_metadata.file_type}")
        except Exception as exc:
            logger.error("Failed to process document", file_id=file_metadata.id, error_type=type(exc).__name__)
            raise

    async def _process_pdf(self, file_metadata: FileMetadata, content: bytes) -> Dict[str, Any]:
        """PDF through Azure Document Intelligence (layout model, markdown output)."""
        logger.info("Processing PDF with Document Intelligence", file_id=file_metadata.id)

        poller = await self.client.begin_analyze_document(
            "prebuilt-layout",
            io.BytesIO(content),
            content_type="application/octet-stream",
            output_content_format=DocumentContentFormat.MARKDOWN,
        )
        result = await poller.result()

        markdown_content = result.content or ""
        metadata = {
            "page_count": len(result.pages) if result.pages else 0,
            "word_count": len(markdown_content.split()),
            "has_tables": bool(result.tables),
            "table_count": len(result.tables) if result.tables else 0,
            "has_figures": bool(result.figures),
            "figure_count": len(result.figures) if result.figures else 0,
        }

        logger.info(
            "PDF processing completed",
            file_id=file_metadata.id,
            page_count=metadata["page_count"],
            word_count=metadata["word_count"],
        )
        return {"markdown_content": markdown_content, "metadata": metadata}

    async def _process_docx(self, file_metadata: FileMetadata, content: bytes) -> Dict[str, Any]:
        """DOCX through python-docx, in memory (no temporary file)."""
        logger.info("Processing DOCX file", file_id=file_metadata.id)

        result = await asyncio.to_thread(_docx_to_markdown, content)

        logger.info(
            "DOCX processing completed",
            file_id=file_metadata.id,
            word_count=result["metadata"]["word_count"],
            table_count=result["metadata"]["table_count"],
        )
        return result

    async def _process_txt(self, file_metadata: FileMetadata, content: bytes) -> Dict[str, Any]:
        """Plain text / markdown: decoded as UTF-8 (a leading BOM is dropped; undecodable bytes are replaced)."""
        logger.info("Processing text file", file_id=file_metadata.id)

        text = content.decode("utf-8-sig", errors="replace")
        words = text.split()
        metadata = {
            "line_count": len(text.split("\n")),
            "word_count": len(words),
            "char_count": len(text),
        }

        logger.info("Text file processing completed", file_id=file_metadata.id, word_count=len(words))
        return {"markdown_content": text, "metadata": metadata}
