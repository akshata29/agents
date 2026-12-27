"""Single-path logging: structlog -> stdlib -> (OTel handler), with trace ids and redaction.

* ``add_trace_context`` is a structlog processor that stamps ``trace_id`` / ``span_id`` when a
  span is active (the OTel handler does the same for exported records).
* ``redact_processor`` scrubs and drops denylisted keys before rendering.
* ``opentelemetry*`` / ``azure.monitor*`` stdlib loggers are held at WARNING (not ERROR) so
  exporter failures stay visible (replaces the legacy ``B3`` suppression).
* ``install_redacting_filter`` attaches :class:`RedactingLogFilter` to the root logger/handlers and
  to the ``uvicorn`` loggers and the MSAL OAuth, callback, and application loggers and their handlers.
"""

from __future__ import annotations

import logging
import threading
from typing import Any, MutableMapping, Optional

from opentelemetry import trace

from accelerator_common.observability.redaction import (
    MSAL_OAUTH_LOGGER,
    RedactingLogFilter,
    RedactionPolicy,
    redact_event_dict,
)

_QUIET_LOGGERS = ("opentelemetry", "azure.monitor", "azure.core.pipeline.policies.http_logging_policy")

#: uvicorn installs its own handlers with ``propagate=False``, so root-handler filters never see
#: its records (the access log carries the request path + query string). Attach directly.
SERVER_LOGGERS = ("uvicorn", "uvicorn.access", "uvicorn.error")
MSAL_AUTHCODE_LOGGER = "msal.oauth2cli.authcode"
MSAL_APPLICATION_LOGGER = "msal.application"
_FILTER_INSTALL_LOCK = threading.RLock()
_LOG_RECORD_FIELDS = frozenset(logging.LogRecord("x", 0, "x", 0, "", (), None).__dict__) | {
    "message", "asctime", "taskName",
}


def _replace_sdk_payload(record: logging.LogRecord, marker: str) -> None:
    record.msg = marker
    record.args = ()
    record.exc_info = None
    record.exc_text = None
    record.stack_info = None
    record.__dict__.pop("message", None)
    for key in [key for key in record.__dict__ if key not in _LOG_RECORD_FIELDS]:
        del record.__dict__[key]


class _MsalAuthcodeLogFilter(RedactingLogFilter):
    """Keep SDK callback material out of handlers attached directly to its logger."""

    def filter(self, record: logging.LogRecord) -> bool:
        marker = None
        if record.name == MSAL_AUTHCODE_LOGGER and isinstance(record.msg, str):
            if record.msg.startswith("Got auth response:"):
                marker = "msal.callback_response_received"
            elif record.msg.startswith("Open a browser on this device to visit:"):
                marker = "msal.browser_launch_requested"
            elif record.msg.startswith("Found no browser in current environment."):
                marker = "msal.browser_unavailable"
            elif record.msg.startswith("Invalid URI:"):
                marker = "msal.browser_uri_invalid"
            elif record.msg.startswith("_browse(...) unsuccessful"):
                marker = "msal.browser_launch_failed"
            elif record.funcName == "log_message":
                marker = "msal.callback_http_request"
        if marker:
            _replace_sdk_payload(record, marker)
        return super().filter(record)


class _MsalApplicationLogFilter(RedactingLogFilter):
    """Keep silent-refresh error descriptions out of SDK-attached handlers."""

    def filter(self, record: logging.LogRecord) -> bool:
        if (
            record.name == MSAL_APPLICATION_LOGGER
            and isinstance(record.msg, str)
            and record.msg.startswith("Refresh failed.")
        ):
            _replace_sdk_payload(record, "msal.silent_refresh_failed")
        return super().filter(record)


def add_trace_context(_logger: Any, _method: str, event_dict: MutableMapping[str, Any]) -> MutableMapping[str, Any]:
    ctx = trace.get_current_span().get_span_context()
    if ctx.is_valid:
        event_dict["trace_id"] = f"{ctx.trace_id:032x}"
        event_dict["span_id"] = f"{ctx.span_id:016x}"
    return event_dict


def make_redact_processor(policy: Optional[RedactionPolicy] = None):
    def redact_processor(_logger: Any, _method: str, event_dict: MutableMapping[str, Any]) -> MutableMapping[str, Any]:
        return redact_event_dict(dict(event_dict), policy)

    return redact_processor


def _attach(target: Any, policy: Optional[RedactionPolicy]) -> int:
    """Idempotently add a :class:`RedactingLogFilter` to a logger or handler."""
    with _FILTER_INSTALL_LOCK:
        if any(isinstance(f, RedactingLogFilter) for f in target.filters):
            return 0
        target.addFilter(RedactingLogFilter(policy))
        return 1


def _attach_msal_source(name: str, filter_type: type[RedactingLogFilter]) -> int:
    target = logging.getLogger(name)
    with _FILTER_INSTALL_LOCK:
        if any(isinstance(item, filter_type) for item in target.filters):
            return 0
        target.addFilter(filter_type())
        return 1


def install_msal_token_response_filter() -> None:
    """Protect SDK token, callback, and silent-refresh source loggers."""
    _attach(logging.getLogger(MSAL_OAUTH_LOGGER), None)
    _attach_msal_source(MSAL_AUTHCODE_LOGGER, _MsalAuthcodeLogFilter)
    _attach_msal_source(MSAL_APPLICATION_LOGGER, _MsalApplicationLogFilter)


def install_redacting_filter(policy: Optional[RedactionPolicy] = None, logger: Optional[logging.Logger] = None) -> int:
    """Attach the redacting filter and return the number of attachments made.

    * With an explicit ``logger``: the logger itself plus each of its handlers.
    * Default (``logger=None``): the root, server and MSAL source loggers and their handlers.
      Logger-level filters survive uvicorn's ``dictConfig`` re-application; call again after
      server start to also cover handlers uvicorn created.
    """
    targets = (
        [logger] if logger is not None
        else [
            logging.getLogger(),
            *(logging.getLogger(n) for n in (
                *SERVER_LOGGERS, MSAL_OAUTH_LOGGER, MSAL_AUTHCODE_LOGGER, MSAL_APPLICATION_LOGGER,
            )),
        ]
    )
    touched = 0
    for target in targets:
        if target.name == MSAL_AUTHCODE_LOGGER:
            touched += _attach_msal_source(MSAL_AUTHCODE_LOGGER, _MsalAuthcodeLogFilter)
        elif target.name == MSAL_APPLICATION_LOGGER:
            touched += _attach_msal_source(MSAL_APPLICATION_LOGGER, _MsalApplicationLogFilter)
        else:
            touched += _attach(target, policy)
        for handler in target.handlers:
            touched += _attach(handler, policy)
    return touched


def configure_logging(policy: Optional[RedactionPolicy] = None, *, level: int = logging.INFO) -> None:
    """Idempotent structlog + stdlib configuration (no second OTel handler is added here)."""
    import structlog

    for name in _QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
    root = logging.getLogger()
    if root.level == logging.NOTSET or root.level > level:
        root.setLevel(level)
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.stdlib.add_log_level,
            add_trace_context,
            make_redact_processor(policy),
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=False,
    )
    _ensure_json_formatter(root)
    install_redacting_filter(policy)


def _ensure_json_formatter(root: logging.Logger) -> None:
    """Make sure every root handler renders structlog output (idempotent)."""
    import structlog

    if not root.handlers:
        root.addHandler(logging.StreamHandler())
    for handler in root.handlers:
        if isinstance(handler.formatter, structlog.stdlib.ProcessorFormatter):
            continue
        handler.setFormatter(
            structlog.stdlib.ProcessorFormatter(
                processor=structlog.processors.JSONRenderer(),
                foreign_pre_chain=[structlog.stdlib.add_log_level, add_trace_context],
            )
        )


def get_logger(name: Optional[str] = None) -> Any:
    import structlog

    return structlog.get_logger(name)
