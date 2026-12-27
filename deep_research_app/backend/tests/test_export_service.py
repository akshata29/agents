"""Export service tests: the report is model output, so it is treated as data.

No double is involved: these exercise the real Markdown/ReportLab code paths in a temporary directory.
"""

import pathlib

import pytest
import structlog

from app.services.export_service import ExportService, _inline_markup

HOSTILE_REPORT = (
    "# Heading <b>x</b>\n\n"
    "Hello <script>alert(1)</script> <img src=\"http://127.0.0.1:9/x.png\" onerror=\"x()\"> "
    "**bold** [ok](https://example.com/a?b=1&c=2) [bad](javascript:alert(1))\n\n"
    "- item <i>q</i>\n"
    "1. num & more\n\n"
    "```\n<div>code</div>\n```\n"
)


@pytest.fixture()
def service(tmp_path: pathlib.Path) -> ExportService:
    return ExportService(tmp_path)


async def test_html_export_does_not_render_raw_html(service: ExportService):
    path = await service.export_html(HOSTILE_REPORT, "<script>title</script>", "e1")
    text = pathlib.Path(path).read_text(encoding="utf-8")

    assert "<script>" not in text
    assert "<img" not in text
    assert "&lt;img" in text  # raw HTML is shown as inert text, never rendered
    assert "&lt;script&gt;title&lt;/script&gt;" in text  # the title is escaped in <title> and <h1>
    assert "javascript:" not in text  # script-capable URL schemes are neutralised
    assert "<strong>bold</strong>" in text  # real Markdown still renders
    assert 'href="https://example.com/a?b=1&amp;c=2"' in text


async def test_pdf_export_escapes_markup_and_builds(service: ExportService):
    path = await service.export_pdf(HOSTILE_REPORT, "T & <u>", "e2")
    data = pathlib.Path(path).read_bytes()
    assert data.startswith(b"%PDF")  # builds; the hostile <img> was text, so nothing was fetched


async def test_markdown_export_is_plain_text(service: ExportService):
    path = await service.export_markdown("body text", "Title", "e3")
    text = pathlib.Path(path).read_text(encoding="utf-8")
    assert text.startswith("# Title")
    assert "body text" in text
    assert "UTC" in text


def test_inline_markup_escapes_everything_but_its_own_tags():
    out = _inline_markup("a & b <c> **d** [x](https://e.com/?q=1&r=2) [y](ftp://nope) [z](https://e.com/?q=\"1\")")
    assert "&amp;" in out and "&lt;c&gt;" in out
    assert "<b>d</b>" in out
    assert out.count("<link href=") == 1 and "https://e.com/?q=1&amp;r=2" in out
    assert "ftp://nope" not in out  # only http(s) links are kept; the label stays as text
    assert "q=\"1\"" not in out  # a URL carrying a quote is not turned into a link
    assert "<c>" not in out


async def test_export_logs_carry_no_title_or_content(service: ExportService):
    with structlog.testing.capture_logs() as logs:
        await service.export_markdown("SECRET-BODY", "SECRET-TITLE", "e4")
        await service.export_html("SECRET-BODY", "SECRET-TITLE", "e5")
        await service.export_pdf("SECRET-BODY", "SECRET-TITLE", "e6")
    flat = repr(logs)
    assert "SECRET-TITLE" not in flat
    assert "SECRET-BODY" not in flat


async def test_cleanup_removes_the_file_and_tolerates_a_missing_one(service: ExportService):
    path = await service.export_markdown("x", "t", "e7")
    assert pathlib.Path(path).exists()
    service.cleanup_export_file(path)
    assert not pathlib.Path(path).exists()
    service.cleanup_export_file(path)  # a second call is a no-op
