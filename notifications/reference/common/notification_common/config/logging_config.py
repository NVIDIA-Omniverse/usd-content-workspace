# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
import logging
import sys
from datetime import datetime, timezone

from notification_common.config import metadata
from notification_common.config.common_settings import common_settings
from notification_common.observability.safe_exceptions import WithholdExceptionText

# The values a record without trace context formats with. They match what the
# LoggingInstrumentor sets on a record logged outside a span.
_TRACE_CONTEXT_DEFAULTS = {"otelTraceID": "0", "otelSpanID": "0"}

# The trace id of a record that carries no active span. A real trace id is
# never this value: valid ids are non-zero and zero-padded to 32 hex digits.
_NO_TRACE_ID = _TRACE_CONTEXT_DEFAULTS["otelTraceID"]

# Third-party loggers that are held at WARNING and above. Their records still
# propagate to the root handler, so they are formatted like every other record.
_NOISY_LOGGERS = ("aio_pika", "aiormq")

# The logger uvicorn writes "Exception in ASGI application" to, with the
# exception of a request no code handled, such as a streamed body that raised.
_UVICORN_ERROR_LOGGER = "uvicorn.error"


class _JsonFormatter(logging.Formatter):
    """Format each record as one JSON object on one line.

    The keys are, in order, ``timestamp`` (ISO-8601 UTC with millisecond
    precision and a ``Z`` suffix), ``level``, ``logger``, ``message`` and
    ``service.name``; then ``trace_id`` and ``span_id`` for a record logged
    inside a span when ``include_trace_context`` is true (see
    ``configure_logging``); then ``exception`` when the record carries
    exception information and ``stack`` when it carries stack information.
    Outside a span, or with ``include_trace_context`` false, both trace keys
    are omitted rather than set to null or to the instrumentor's ``"0"``.

    ``json.dumps`` escapes newlines and non-ASCII characters, so a multi-line
    message or traceback still produces a single ASCII line.

    The formatter never emits a top-level ``type`` key. That key is reserved
    for the access records that share stdout with these records, so a log
    pipeline can tell the two streams apart on ``type`` alone.
    """

    def __init__(self, service_name: str, include_trace_context: bool) -> None:
        super().__init__()
        self._service_name = service_name
        self._include_trace_context = include_trace_context

    def format(self, record: logging.LogRecord) -> str:
        timestamp = datetime.fromtimestamp(record.created, timezone.utc)
        payload = {
            "timestamp": timestamp.isoformat(timespec="milliseconds").replace(
                "+00:00", "Z"
            ),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "service.name": self._service_name,
        }

        # The LoggingInstrumentor sets otelTraceID/otelSpanID on each record
        # once observability_config has instrumented logging. A record logged
        # before then lacks them and is treated like one outside a span.
        trace_id = getattr(record, "otelTraceID", _NO_TRACE_ID)
        if self._include_trace_context and trace_id != _NO_TRACE_ID:
            payload["trace_id"] = trace_id
            payload["span_id"] = getattr(
                record, "otelSpanID", _TRACE_CONTEXT_DEFAULTS["otelSpanID"]
            )

        # Cache the formatted traceback on the record, as logging.Formatter
        # does, so that other handlers reuse it.
        if record.exc_info and not record.exc_text:
            record.exc_text = self.formatException(record.exc_info)
        if record.exc_text:
            payload["exception"] = record.exc_text
        if record.stack_info:
            payload["stack"] = self.formatStack(record.stack_info)

        return json.dumps(payload)


def configure_logging(level: str | None = None, *, trace_context: bool = True) -> None:
    """Install the process's single root log handler, which writes to stdout.

    Both the service (through ``start_servers``) and the autoscaler (through
    ``run_autoscaler``) configure logging here.

    Args:
        level: The root log level name, such as ``"INFO"``. It defaults to
            ``common_settings.log_level``. The name is case-insensitive, so
            ``"debug"`` and ``"DEBUG"`` are equivalent.
        trace_context: Whether log lines may carry trace fields. Trace fields
            appear only when this is true and ``common_settings.tracing_enabled``
            is on, so passing ``True`` can never turn them on while tracing is
            off. A process that never calls
            ``observability_config.configure_observability``, such as the
            autoscaler, passes ``False``: nothing sets trace ids on its records,
            so its lines must not claim any.

    With ``common_settings.structured_logging`` off (the default), each record
    is written as a line of text: ``<asctime> - <level>:<logger>:<message>``,
    prefixed with ``[trace_id=<id> span_id=<id>]`` when tracing is on and
    ``trace_context`` is true. With it on, each record is written as one JSON
    object per line (see ``_JsonFormatter``). Logs are never exported over
    OTLP.

    The ``aio_pika`` and ``aiormq`` loggers are held at WARNING and above;
    their records propagate to the root handler like any other.

    The ``uvicorn.error`` logger gets one
    ``safe_exceptions.WithholdExceptionText`` filter, so the traceback of
    uvicorn's "Exception in ASGI application" record keeps its frames but not
    the exception's text. Calling this again adds no second filter.

    When the root logger already has handlers, no handler is installed and the
    root level is left unchanged, as with ``logging.basicConfig``. The
    ``aio_pika`` and ``aiormq`` WARNING floor and the ``uvicorn.error`` filter
    still apply.
    """
    for name in _NOISY_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)

    uvicorn_error = logging.getLogger(_UVICORN_ERROR_LOGGER)
    if not any(isinstance(f, WithholdExceptionText) for f in uvicorn_error.filters):
        uvicorn_error.addFilter(WithholdExceptionText())

    include_trace = trace_context and bool(common_settings.tracing_enabled)

    if common_settings.structured_logging:
        formatter = _JsonFormatter(
            service_name=metadata.telemetry_service_name(),
            include_trace_context=include_trace,
        )
    else:
        log_fmt = "%(asctime)s - " + logging.BASIC_FORMAT
        # trace_id/span_id are only populated when tracing is active and the
        # process instruments logging.
        if include_trace:
            log_fmt = f"[trace_id=%(otelTraceID)s span_id=%(otelSpanID)s] {log_fmt}"
        # The LoggingInstrumentor sets otelTraceID/otelSpanID on each record,
        # but only once observability_config has instrumented logging. The
        # defaults format a record that lacks them (one logged before then,
        # for example) as trace_id=0 instead of failing with a
        # "--- Logging error ---" traceback.
        formatter = logging.Formatter(log_fmt, defaults=_TRACE_CONTEXT_DEFAULTS)

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)

    root_level = (level if level is not None else common_settings.log_level).upper()
    logging.basicConfig(level=root_level, handlers=[handler])
