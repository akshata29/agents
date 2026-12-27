"""H-16: log filters reach uvicorn loggers, scrub non-string payloads; spans drop free-text messages."""

from __future__ import annotations

import io
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest
import structlog
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import Status, StatusCode

from accelerator_common.observability import logging as common_logging
from accelerator_common.observability.logging import (
    MSAL_APPLICATION_LOGGER,
    MSAL_AUTHCODE_LOGGER,
    SERVER_LOGGERS,
    install_msal_token_response_filter,
    install_redacting_filter,
)
from accelerator_common.observability.redaction import (
    FREE_TEXT_MARKER,
    MSAL_OAUTH_LOGGER,
    RedactingLogFilter,
    RedactingSpanProcessor,
    RedactionPolicy,
    redact_attributes,
    redact_event_dict,
    scrub_stacktrace,
)

SSN = "123-45-6789"
TRANSCRIPT = "client says my retirement plan is the secret sauce"


class _Capture(logging.Handler):
    """Handler that records the *post-filter* formatted output and record dict."""

    def __init__(self) -> None:
        super().__init__()
        self.stream = io.StringIO()
        self.records: list[logging.LogRecord] = []
        self.setFormatter(logging.Formatter("%(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)
        self.stream.write(self.format(record) + "\n")

    @property
    def text(self) -> str:
        return self.stream.getvalue()


@pytest.fixture()
def server_loggers():
    """Isolated uvicorn-style loggers: own handler, propagate=False (as uvicorn configures them)."""
    saved: dict[str, tuple[list[Any], list[Any], bool]] = {}
    captures: dict[str, _Capture] = {}
    for name in SERVER_LOGGERS:
        lg = logging.getLogger(name)
        saved[name] = (list(lg.handlers), list(lg.filters), lg.propagate)
        lg.handlers = []
        lg.filters = []
        lg.propagate = False
        lg.setLevel(logging.DEBUG)
        cap = _Capture()
        lg.addHandler(cap)
        captures[name] = cap
    try:
        yield captures
    finally:
        for name, (handlers, filters, propagate) in saved.items():
            lg = logging.getLogger(name)
            lg.handlers, lg.filters, lg.propagate = handlers, filters, propagate


def test_install_attaches_filter_to_uvicorn_loggers_and_their_handlers(server_loggers) -> None:
    assert install_redacting_filter() > 0
    for name in SERVER_LOGGERS:
        lg = logging.getLogger(name)
        assert any(isinstance(f, RedactingLogFilter) for f in lg.filters), name
        assert all(any(isinstance(f, RedactingLogFilter) for f in h.filters) for h in lg.handlers), name
    assert install_redacting_filter() == 0  # idempotent


def test_msal_source_filter_is_installed_idempotently_and_keeps_other_diagnostics(monkeypatch) -> None:
    logger = logging.getLogger(MSAL_OAUTH_LOGGER)
    authcode_logger = logging.getLogger(MSAL_AUTHCODE_LOGGER)
    application_logger = logging.getLogger(MSAL_APPLICATION_LOGGER)
    monkeypatch.setattr(logger, "filters", [])
    monkeypatch.setattr(authcode_logger, "filters", [])
    monkeypatch.setattr(application_logger, "filters", [])
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda _: install_msal_token_response_filter(), range(64)))
    assert sum(isinstance(item, RedactingLogFilter) for item in logger.filters) == 1
    assert sum(isinstance(item, RedactingLogFilter) for item in authcode_logger.filters) == 1
    assert sum(isinstance(item, RedactingLogFilter) for item in application_logger.filters) == 1
    record = logging.LogRecord(MSAL_OAUTH_LOGGER, logging.ERROR, __file__, 1, "safe diagnostic", (), None)
    assert logger.filter(record) and record.getMessage() == "safe diagnostic"
    record = logging.LogRecord(
        MSAL_OAUTH_LOGGER, logging.ERROR, __file__, 1,
        'Token response is not in json format: {"access_token":"opaque-unit-secret', (), None,
    )
    assert logger.filter(record) and record.getMessage() == "msal.token_response_malformed"


def test_uvicorn_access_log_is_scrubbed(server_loggers) -> None:
    install_redacting_filter()
    access = logging.getLogger("uvicorn.access")
    # uvicorn.access format args: (client_addr, method, full_path, http_version, status_code)
    access.info(
        '%s - "%s %s HTTP/%s" %d',
        "10.0.0.4:5555",
        "GET",
        f"/api/search?code=SECRETAUTHCODE&ssn={SSN}&mail=a.b@example.com",
        "1.1",
        200,
    )
    text = server_loggers["uvicorn.access"].text
    assert "SECRETAUTHCODE" not in text and SSN not in text and "a.b@example.com" not in text
    assert "GET" in text and "200" in text  # ints / method preserved


def test_uvicorn_error_and_root_children_are_scrubbed(server_loggers) -> None:
    install_redacting_filter()
    logging.getLogger("uvicorn.error").error("Exception in ASGI app for %s", f"user {SSN}")
    logging.getLogger("uvicorn").info("started with token=Bearer abcdefgh12345678")
    assert SSN not in server_loggers["uvicorn.error"].text
    assert "abcdefgh12345678" not in server_loggers["uvicorn"].text


def _logger_with_filter() -> tuple[logging.Logger, _Capture]:
    lg = logging.getLogger("h16.test")
    lg.handlers = []
    lg.propagate = False
    lg.setLevel(logging.DEBUG)
    cap = _Capture()
    cap.addFilter(RedactingLogFilter())
    lg.addHandler(cap)
    return lg, cap


def test_non_string_msg_is_scrubbed() -> None:
    lg, cap = _logger_with_filter()
    lg.info({"note": f"ssn {SSN}", "n": 3})
    lg.info(ValueError(f"bad ssn {SSN}"))
    assert SSN not in cap.text


def test_tuple_and_dict_args_with_non_string_values_are_scrubbed() -> None:
    lg, cap = _logger_with_filter()
    lg.info("payload=%s", {"inner": [SSN, {"deep": f"x {SSN}"}], "count": 2})
    lg.info("exc=%s", RuntimeError(f"boom {SSN}"))
    lg.info("%(who)s / %(n)d", {"who": f"user {SSN}", "n": 5})
    lg.info("tuple=%s", (SSN, "ok"))
    assert SSN not in cap.text
    assert "5" in cap.text  # %d formatting still works with a preserved int


def test_extra_attributes_are_scrubbed_including_non_strings() -> None:
    lg, cap = _logger_with_filter()
    lg.info("m", extra={"payload": {"ssn_value": SSN, "x": f"a {SSN}"}, "items": [SSN], "obj": ValueError(SSN)})
    record = cap.records[-1]
    assert SSN not in json.dumps({k: str(v) for k, v in record.__dict__.items()})


def test_exception_free_text_is_reduced_to_type() -> None:
    lg, cap = _logger_with_filter()
    try:
        raise ValueError(f"transcript: {TRANSCRIPT}")
    except ValueError:
        lg.exception("failed")
    record = cap.records[-1]
    assert TRANSCRIPT not in (record.exc_text or "")
    assert "ValueError" in (record.exc_text or "")


def test_stack_trace_helper_keeps_frames_drops_message() -> None:
    text = 'Traceback (most recent call last):\n  File "a.py", line 1, in f\n    raise X\nMyError: client SSN 123-45-6789\ncontinued free text'
    out = scrub_stacktrace(text)
    assert "MyError: [REDACTED]" in out and "123-45-6789" not in out and "continued free text" not in out
    assert 'File "a.py"' in out


def test_structlog_event_dict_scrubs_non_string_values() -> None:
    out = redact_event_dict(
        {
            "event": f"hello {SSN}",
            "detail": {"k": SSN},
            "items": [SSN],
            "error": ValueError(SSN),
            "exception": f"Traceback\nValueError: {TRANSCRIPT}",
            "exception.message": TRANSCRIPT,
            "count": 3,
        }
    )
    blob = json.dumps(out, default=str)
    assert SSN not in blob and TRANSCRIPT not in blob
    assert out["count"] == 3 and out["exception.message"] == FREE_TEXT_MARKER


def test_configured_structlog_and_stdlib_logs_render_with_redaction(monkeypatch, capsys) -> None:
    root = logging.getLogger()
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    original_config = structlog.get_config()
    monkeypatch.setattr(root, "handlers", [handler])
    monkeypatch.setattr(root, "filters", [])
    monkeypatch.setattr(root, "level", logging.INFO)
    monkeypatch.setattr(
        common_logging,
        "install_redacting_filter",
        lambda policy=None: install_redacting_filter(policy, logger=root),
    )
    try:
        common_logging.configure_logging()
        structlog.get_logger("h16.structured").info(
            "structured", detail={"ssn": SSN, "safe": "kept"}, authorization="secret"
        )
        logging.getLogger("h16.stdlib").info("ordinary %s", SSN)
        structured, ordinary = [json.loads(line) for line in stream.getvalue().splitlines()]
        assert structured["event"] == "structured"
        assert structured["detail"]["safe"] == "kept"
        assert structured["level"] == "info"
        assert "authorization" not in structured
        assert SSN not in stream.getvalue()
        assert ordinary["event"].startswith("ordinary ")
        assert "Logging error" not in capsys.readouterr().err
    finally:
        structlog.configure(**original_config)


# --------------------------------------------------------------------------- spans


def _provider() -> tuple[TracerProvider, InMemorySpanExporter]:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(RedactingSpanProcessor(RedactionPolicy()))  # BEFORE the exporter
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    return provider, exporter


def test_span_exception_message_and_status_description_are_dropped() -> None:
    provider, exporter = _provider()
    tracer = provider.get_tracer("t")
    with tracer.start_as_current_span("op") as span:
        try:
            raise ValueError(f"transcript: {TRANSCRIPT} ssn {SSN}")
        except ValueError as exc:
            span.record_exception(exc)
        span.set_status(Status(StatusCode.ERROR, f"failed for {TRANSCRIPT}"))
    (finished,) = exporter.get_finished_spans()
    dumped = json.dumps(
        {
            "attrs": dict(finished.attributes or {}),
            "events": [dict(e.attributes or {}) for e in finished.events],
            "status": finished.status.description,
        },
        default=str,
    )
    assert TRANSCRIPT not in dumped and SSN not in dumped
    assert finished.status.description == FREE_TEXT_MARKER
    event_attrs = dict(finished.events[0].attributes)
    assert event_attrs["exception.type"] == "ValueError"
    assert event_attrs["exception.message"] == FREE_TEXT_MARKER


def test_redact_attributes_free_text_keys_and_sensitive_policy() -> None:
    attrs = {"exception.message": TRANSCRIPT, "otel.status_description": TRANSCRIPT, "exception.type": "E"}
    clean, stats = redact_attributes(attrs, RedactionPolicy())
    assert clean["exception.message"] == FREE_TEXT_MARKER and clean["otel.status_description"] == FREE_TEXT_MARKER
    assert clean["exception.type"] == "E" and stats["free_text"] == 2
    local, _ = redact_attributes(attrs, RedactionPolicy(sensitive_data=True))
    assert local["exception.message"] == TRANSCRIPT  # local-only sensitive capture still allowed


def test_exception_stacktrace_attribute_keeps_frames_only() -> None:
    attrs = {"exception.stacktrace": f'Traceback (most recent call last):\n  File "x.py", line 2, in f\nValueError: {TRANSCRIPT}'}
    clean, _ = redact_attributes(attrs, RedactionPolicy())
    assert TRANSCRIPT not in clean["exception.stacktrace"] and "ValueError: [REDACTED]" in clean["exception.stacktrace"]
