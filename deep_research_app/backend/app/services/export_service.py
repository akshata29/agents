"""Export Service for Deep Research Application.

This service handles exporting research reports to various formats:
- Markdown (formatted)
- PDF (using ReportLab)
- HTML (with embedded CSS)

A report is model output that can be steered by uploaded documents or retrieved web pages, so it is treated
as data: the HTML export renders it with raw HTML disabled and the PDF export escapes every character
before it reaches ReportLab's paragraph parser (an unescaped ``<img src=...>`` would make ReportLab fetch
that URL while it builds the PDF). Logs carry the export id, the format and the error type only - never the
report title or content.
"""

import os
import asyncio
import html
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional
from xml.sax.saxutils import escape as _xml_escape, quoteattr as _quoteattr
import structlog
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer
from reportlab.lib.colors import HexColor
import markdown

logger = structlog.get_logger(__name__)


_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_ITALIC_RE = re.compile(r"\*(.+?)\*")
_CODE_RE = re.compile(r"`(.+?)`")
_LINK_RE = re.compile(r"\[(.+?)\]\((.+?)\)")
_SAFE_LINK_RE = re.compile(r"^https?://[^\s<>\"']+$", re.IGNORECASE)
_UNSAFE_URL_ATTR_RE = re.compile(r'\b(href|src)\s*=\s*"\s*(?:javascript|vbscript|data)\s*:[^"]*"', re.IGNORECASE)


def _utc_stamp() -> str:
    """Current UTC time for the report header."""
    return datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')


def _format_inline(text: str) -> str:
    """Escape ``text`` for the ReportLab paragraph parser, then apply the supported inline Markdown."""
    escaped = _xml_escape(text)
    escaped = _BOLD_RE.sub(r"<b>\1</b>", escaped)
    escaped = _ITALIC_RE.sub(r"<i>\1</i>", escaped)
    return _CODE_RE.sub(r'<font face="Courier" size="10">\1</font>', escaped)


def _inline_markup(text: str) -> str:
    """Convert inline Markdown to ReportLab paragraph markup.

    Every character of the report is escaped first, so only the tags generated here ever reach the paragraph
    parser; a link is kept only for an http(s) URL and its label is escaped as well.
    """
    parts: List[str] = []
    position = 0
    for match in _LINK_RE.finditer(text):
        parts.append(_format_inline(text[position:match.start()]))
        label, url = match.group(1), match.group(2).strip()
        if _SAFE_LINK_RE.match(url):
            parts.append(f"<link href={_quoteattr(url)}>{_format_inline(label)}</link>")
        else:
            parts.append(_format_inline(label))
        position = match.end()
    parts.append(_format_inline(text[position:]))
    return "".join(parts)


def _safe_paragraph(text: str, style: ParagraphStyle, prefix: str = "") -> Paragraph:
    """Build a paragraph from Markdown ``text``; misnested inline markup falls back to the escaped plain text."""
    try:
        return Paragraph(prefix + _inline_markup(text), style)
    except Exception:
        return Paragraph(prefix + _xml_escape(text), style)


class ExportService:
    """Service for exporting research reports to various formats."""
    
    def __init__(self, export_dir: Optional[Path] = None):
        """Initialize export service.
        
        Args:
            export_dir: Directory for temporary export files
        """
        self.export_dir = export_dir or Path(tempfile.gettempdir()) / "deep_research_exports"
        self.export_dir.mkdir(parents=True, exist_ok=True)
        logger.info("Export service initialized", export_dir=str(self.export_dir))
    
    async def export_markdown(
        self,
        report_content: str,
        title: str,
        export_id: str,
        include_metadata: bool = True
    ) -> str:
        """Export research report as Markdown.
        
        Args:
            report_content: The markdown content of the report
            title: Report title
            export_id: Export task identifier
            include_metadata: Whether to include report metadata
            
        Returns:
            Path to the generated Markdown file
        """
        try:
            logger.info("Exporting report as Markdown", export_id=export_id)
            
            # Prepare markdown content
            lines = []
            
            if include_metadata:
                lines.append(f"# {title}\n")
                lines.append(f"**Generated**: {_utc_stamp()}\n")
                lines.append(f"**Export ID**: {export_id}\n")
                lines.append("\n---\n\n")
            
            lines.append(report_content)
            
            markdown_content = "\n".join(lines)
            
            # Save to file
            file_path = self.export_dir / f"report_{export_id}.md"
            
            with open(file_path, 'w', encoding='utf-8') as f:
                f.write(markdown_content)
            
            logger.info("Markdown export completed", export_id=export_id)
            return str(file_path)
            
        except Exception as e:
            logger.error("Markdown export failed", export_id=export_id, error_type=type(e).__name__)
            raise
    
    async def export_pdf(
        self,
        report_content: str,
        title: str,
        export_id: str,
        include_metadata: bool = True
    ) -> str:
        """Export research report as PDF.
        
        Args:
            report_content: The markdown content of the report
            title: Report title
            export_id: Export task identifier
            include_metadata: Whether to include report metadata
            
        Returns:
            Path to the generated PDF file
        """
        try:
            logger.info("Exporting report as PDF", export_id=export_id)
            
            file_path = self.export_dir / f"report_{export_id}.pdf"
            
            await asyncio.to_thread(
                self._generate_pdf_with_reportlab,
                report_content,
                title,
                str(file_path),
                include_metadata,
            )
            
            logger.info("PDF export completed", export_id=export_id)
            return str(file_path)
            
        except Exception as e:
            logger.error("PDF export failed", export_id=export_id, error_type=type(e).__name__)
            raise
    
    async def export_html(
        self,
        report_content: str,
        title: str,
        export_id: str,
        include_metadata: bool = True,
        custom_css: Optional[str] = None
    ) -> str:
        """Export research report as HTML.
        
        Args:
            report_content: The markdown content of the report
            title: Report title
            export_id: Export task identifier
            include_metadata: Whether to include report metadata
            custom_css: Trusted, server-supplied CSS for styling (never request data)
            
        Returns:
            Path to the generated HTML file
        """
        try:
            logger.info("Exporting report as HTML", export_id=export_id)
            
            file_path = self.export_dir / f"report_{export_id}.html"
            
            html_content = await self._generate_html_content(
                report_content, title, include_metadata, custom_css
            )
            
            with open(file_path, 'w', encoding='utf-8') as f:
                f.write(html_content)
            
            logger.info("HTML export completed", export_id=export_id)
            return str(file_path)
            
        except Exception as e:
            logger.error("HTML export failed", export_id=export_id, error_type=type(e).__name__)
            raise
    
    def _generate_pdf_with_reportlab(
        self,
        report_content: str,
        title: str,
        file_path: str,
        include_metadata: bool
    ) -> None:
        """Generate PDF using ReportLab from Markdown content.

        The report text is escaped before it reaches ReportLab's paragraph parser (see ``_inline_markup``).
        """
        doc = SimpleDocTemplate(file_path, pagesize=A4)
        story = []
        
        # Get styles
        styles = getSampleStyleSheet()
        
        # Custom styles
        title_style = ParagraphStyle(
            'CustomTitle',
            parent=styles['Heading1'],
            fontSize=24,
            spaceAfter=30,
            textColor=HexColor('#1a365d'),
            alignment=1  # Center alignment
        )
        
        heading_style = ParagraphStyle(
            'CustomHeading',
            parent=styles['Heading2'],
            fontSize=16,
            spaceAfter=12,
            spaceBefore=20,
            textColor=HexColor('#2d3748')
        )
        
        subheading_style = ParagraphStyle(
            'CustomSubheading',
            parent=styles['Heading3'],
            fontSize=13,
            spaceAfter=10,
            spaceBefore=15,
            textColor=HexColor('#4a5568'),
            fontName='Helvetica-Bold'
        )
        
        body_style = ParagraphStyle(
            'CustomBody',
            parent=styles['Normal'],
            fontSize=11,
            spaceAfter=10,
            leading=16
        )
        
        bullet_style = ParagraphStyle(
            'BulletStyle',
            parent=styles['Normal'],
            fontSize=11,
            leftIndent=20,
            spaceAfter=6,
            leading=14,
            bulletIndent=10
        )
        
        # Add title
        story.append(Paragraph(_xml_escape(title), title_style))
        story.append(Spacer(1, 12))
        
        # Add metadata
        if include_metadata:
            metadata_text = f"<i>Generated: {_utc_stamp()}</i>"
            story.append(Paragraph(metadata_text, body_style))
            story.append(Spacer(1, 20))
        
        current_paragraph: List[str] = []
        in_list = False
        
        def flush_paragraph(spacer: int = 0) -> None:
            """Emit the accumulated plain-text lines as one paragraph."""
            if current_paragraph:
                story.append(_safe_paragraph(' '.join(current_paragraph), body_style))
                if spacer:
                    story.append(Spacer(1, spacer))
                current_paragraph.clear()

        for line in report_content.split('\n'):
            line_stripped = line.strip()
            
            if not line_stripped:
                # Empty line - end current paragraph
                flush_paragraph(spacer=6)
                if in_list:
                    story.append(Spacer(1, 10))
                    in_list = False
                continue
            
            # Handle headings
            if line_stripped.startswith('# ') and not line_stripped.startswith('## '):
                flush_paragraph()
                story.append(Paragraph(_xml_escape(line_stripped[2:].strip()), title_style))
                story.append(Spacer(1, 12))
                continue
            elif line_stripped.startswith('## ') and not line_stripped.startswith('### '):
                flush_paragraph()
                story.append(Paragraph(_xml_escape(line_stripped[3:].strip()), heading_style))
                story.append(Spacer(1, 10))
                continue
            elif line_stripped.startswith('### '):
                flush_paragraph()
                story.append(Paragraph(_xml_escape(line_stripped[4:].strip()), subheading_style))
                story.append(Spacer(1, 8))
                continue
            
            # Handle bullet points
            if line_stripped.startswith('- ') or line_stripped.startswith('* '):
                flush_paragraph()
                story.append(_safe_paragraph(line_stripped[2:].strip(), bullet_style, prefix='• '))
                in_list = True
                continue
            
            # Handle numbered lists
            numbered_match = re.match(r'^(\d+)\.\s+(.+)$', line_stripped)
            if numbered_match:
                flush_paragraph()
                story.append(
                    _safe_paragraph(
                        numbered_match.group(2).strip(), bullet_style, prefix=f'{numbered_match.group(1)}. '
                    )
                )
                in_list = True
                continue
            
            # Regular text - accumulate into paragraph
            current_paragraph.append(line_stripped)
        
        # Add any remaining paragraph
        flush_paragraph()
        
        # Build PDF
        doc.build(story)
    
    @staticmethod
    def _render_markdown(report_content: str) -> str:
        """Render Markdown to HTML with raw HTML disabled and script-capable URL schemes neutralised."""
        converter = markdown.Markdown(extensions=['fenced_code', 'tables', 'nl2br'])
        converter.preprocessors.deregister('html_block')
        converter.inlinePatterns.deregister('html')
        rendered = converter.convert(report_content)
        return _UNSAFE_URL_ATTR_RE.sub(r'\1="#"', rendered)

    async def _generate_html_content(
        self,
        report_content: str,
        title: str,
        include_metadata: bool,
        custom_css: Optional[str] = None
    ) -> str:
        """Generate HTML content for the report."""
        try:
            # Default CSS
            default_css = """
            <style>
                body { 
                    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Arial, sans-serif; 
                    line-height: 1.6; 
                    margin: 40px auto; 
                    max-width: 900px;
                    padding: 0 20px;
                    color: #333;
                }
                h1 { 
                    color: #1a365d; 
                    border-bottom: 3px solid #3182ce;
                    padding-bottom: 10px; 
                    margin-top: 30px;
                }
                h2 { 
                    color: #2d3748; 
                    border-bottom: 1px solid #cbd5e0;
                    padding-bottom: 5px; 
                    margin-top: 25px;
                }
                h3 { 
                    color: #4a5568; 
                    margin-top: 20px;
                }
                .metadata { 
                    background-color: #f7fafc; 
                    padding: 15px;
                    border-radius: 8px; 
                    margin: 20px 0;
                    border-left: 4px solid #3182ce;
                }
                code {
                    background-color: #edf2f7;
                    padding: 2px 6px;
                    border-radius: 3px;
                    font-family: 'Courier New', monospace;
                }
                pre {
                    background-color: #2d3748;
                    color: #e2e8f0;
                    padding: 15px;
                    border-radius: 8px;
                    overflow-x: auto;
                }
                blockquote {
                    border-left: 4px solid #cbd5e0;
                    padding-left: 20px;
                    margin-left: 0;
                    color: #4a5568;
                    font-style: italic;
                }
                a {
                    color: #3182ce;
                    text-decoration: none;
                }
                a:hover {
                    text-decoration: underline;
                }
                ul, ol {
                    padding-left: 25px;
                }
                li {
                    margin: 8px 0;
                }
            </style>
            """
            
            css = custom_css if custom_css else default_css
            safe_title = html.escape(title)
            
            html_lines = [
                "<!DOCTYPE html>",
                "<html lang='en'>",
                "<head>",
                "<meta charset='utf-8'>",
                "<meta name='viewport' content='width=device-width, initial-scale=1.0'>",
                f"<title>{safe_title}</title>",
                css,
                "</head>",
                "<body>",
                f"<h1>{safe_title}</h1>"
            ]
            
            # Add metadata if requested
            if include_metadata:
                html_lines.extend([
                    "<div class='metadata'>",
                    "<p><strong>Generated:</strong> " + _utc_stamp() + "</p>",
                    "</div>"
                ])
            
            # Convert markdown to HTML (raw HTML in the report is escaped, not rendered)
            html_lines.append(self._render_markdown(report_content))
            
            html_lines.extend([
                "</body>",
                "</html>"
            ])
            
            return "\n".join(html_lines)
            
        except Exception as e:
            logger.error("Failed to generate HTML content", error_type=type(e).__name__)
            raise
    
    def cleanup_export_file(self, file_path: str) -> None:
        """Clean up temporary export file."""
        try:
            if os.path.exists(file_path):
                os.remove(file_path)
                logger.debug("Export file cleaned up")
        except Exception as e:
            logger.warning("Failed to cleanup export file", error_type=type(e).__name__)


# Global export service instance
_export_service: Optional[ExportService] = None


def get_export_service() -> ExportService:
    """Get or create the global export service instance."""
    global _export_service
    if _export_service is None:
        _export_service = ExportService()
    return _export_service
