# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import io
import json
import logging
import os
import sys
import time

import pytest

from notification_common.config import logging_config, metadata
from notification_common.config.common_settings import common_settings
from notification_common.observability.safe_exceptions import WithholdExceptionText

# Non-zero ids, as the LoggingInstrumentor sets them on a record logged inside
# a span.
TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"
SPAN_ID = "00f067aa0ba902b7"

# The keys every JSON line carries, and the only ones a plain record outside a
# span, without exception or stack information, carries.
BASE_JSON_KEYS = {"timestamp", "level", "logger", "message", "service.name"}

# 2001-09-09T01:46:40.123456 UTC: the microseconds show that the timestamp
# carries milliseconds rather than full precision.
RECORD_CREATED = 1_000_000_000.123456
RECORD_TIMESTAMP = "2001-09-09T01:46:40.123Z"

# A POSIX TZ value for UTC+05:30, far enough from UTC that a timestamp rendered
# in local time cannot match. Spelled out so that it needs no tz database.
NON_UTC_ZONE = "XST-05:30"

# The text of an exception uvicorn logs, which the log must not carry. It is
# built from parts so that the traceback's source line cannot hold it either.
SENTINEL = "-".join(["LEAKED", "ASGI", "TEXT"])

# Settings under which the trace fields must stay off a record that carries
# trace ids, each with exactly one of the two switches off. Trace fields appear
# only when tracing and trace_context are both on.
TRACE_FIELDS_GATED_OFF = [
    pytest.param(
        {"tracing_enabled": True, "trace_context": False},
        id="tracing_on-trace_context_off",
    ),
    pytest.param(
        {"tracing_enabled": False, "trace_context": True},
        id="tracing_off-trace_context_on",
    ),
]


@pytest.fixture
def traced_record(make_record):
    """Build a record carrying the trace ids of an active span."""

    def make():
        record = make_record()
        record.otelTraceID = TRACE_ID
        record.otelSpanID = SPAN_ID
        return record

    return make


@pytest.fixture
def json_formatter(configured_formatter):
    """Return the JSON formatter that configure_logging sets up with tracing
    off."""
    return configured_formatter(tracing_enabled=False, structured=True)


@pytest.fixture
def json_line(json_formatter, configured_formatter):
    """Format a record as a JSON line and parse it.

    Without settings, it uses ``json_formatter``. Any settings, such as
    ``tracing_enabled`` or ``trace_context``, configure a JSON formatter with
    them instead (see ``configured_handler``).
    """

    def format_record(record, **settings):
        formatter = (
            configured_formatter(structured=True, **settings)
            if settings
            else json_formatter
        )
        return json.loads(formatter.format(record))

    return format_record


@pytest.fixture
def real_noisy_loggers(real_get_logger):
    """Return the real aio_pika and aiormq loggers, restoring their state."""
    loggers = [real_get_logger(name) for name in ("aio_pika", "aiormq")]
    saved = [(logger.level, logger.propagate) for logger in loggers]
    yield loggers
    for logger, (level, propagate) in zip(loggers, saved):
        logger.setLevel(level)
        logger.propagate = propagate


@pytest.fixture
def uvicorn_error_logger(real_get_logger, real_noisy_loggers):
    """
    Return the real ``uvicorn.error`` logger, without a ``WithholdExceptionText``
    filter, and put its filters and handlers back afterwards.

    ``configure_logging`` also changes the noisy library loggers, which
    ``real_noisy_loggers`` restores.
    """
    logger = real_get_logger("uvicorn.error")
    saved_filters, saved_handlers = list(logger.filters), list(logger.handlers)
    logger.filters[:] = [
        f for f in saved_filters if not isinstance(f, WithholdExceptionText)
    ]
    yield logger
    logger.filters[:] = saved_filters
    logger.handlers[:] = saved_handlers


def _withholding_filters(logger):
    return [f for f in logger.filters if isinstance(f, WithholdExceptionText)]


def _raise_sentinel():
    raise ValueError(SENTINEL)


@pytest.fixture
def uvicorn_exception_output(configured_formatter, uvicorn_error_logger):
    """
    Configure logging, then log uvicorn's "Exception in ASGI application" with
    a ``ValueError`` whose text is ``SENTINEL``, as uvicorn does, through a
    handler that uses the configured formatter. Returns what it wrote.
    """

    def _log():
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.setFormatter(configured_formatter(tracing_enabled=False))
        uvicorn_error_logger.addHandler(handler)
        try:
            _raise_sentinel()
        except ValueError:
            uvicorn_error_logger.error(
                "Exception in ASGI application", exc_info=sys.exc_info()
            )
        return stream.getvalue()

    return _log


@pytest.fixture
def non_utc_local_time():
    """Run the test with the process's local time zone set away from UTC."""
    saved = os.environ.get("TZ")
    os.environ["TZ"] = NON_UTC_ZONE
    time.tzset()
    yield
    if saved is None:
        del os.environ["TZ"]
    else:
        os.environ["TZ"] = saved
    time.tzset()


class TestConfigureLogging:
    def test_defaults_to_the_upper_cased_common_settings_log_level(
        self, mocker, mock_basic_config
    ):
        mocker.patch.object(common_settings, "log_level", "debug")

        logging_config.configure_logging()

        assert mock_basic_config.call_args.kwargs["level"] == "DEBUG"

    def test_upper_cases_the_given_level(self, mock_basic_config):
        logging_config.configure_logging(level="warning")

        assert mock_basic_config.call_args.kwargs["level"] == "WARNING"

    @pytest.mark.parametrize("structured", [False, True], ids=["text", "json"])
    def test_writes_to_stdout(self, configured_handler, structured):
        handler = configured_handler(tracing_enabled=False, structured=structured)

        assert handler.stream is sys.stdout

    def test_formats_a_text_record_unchanged_without_tracing(
        self, configured_formatter, make_record
    ):
        formatter = configured_formatter(tracing_enabled=False)
        record = make_record()

        assert formatter.format(record) == f"{record.asctime} - INFO:test:message"

    def test_formats_a_record_with_trace_context(
        self, configured_formatter, traced_record
    ):
        formatter = configured_formatter(tracing_enabled=True)

        assert formatter.format(traced_record()).startswith(
            f"[trace_id={TRACE_ID} span_id={SPAN_ID}] "
        )

    def test_formats_a_record_without_trace_context(
        self, configured_formatter, make_record
    ):
        formatter = configured_formatter(tracing_enabled=True)

        assert formatter.format(make_record()).startswith("[trace_id=0 span_id=0] ")

    @pytest.mark.parametrize("settings", TRACE_FIELDS_GATED_OFF)
    def test_leaves_the_text_trace_prefix_out_unless_both_switches_are_on(
        self, configured_formatter, traced_record, settings
    ):
        formatter = configured_formatter(**settings)

        assert "[trace_id=" not in formatter.format(traced_record())

    @pytest.mark.parametrize(
        "settings",
        [
            *TRACE_FIELDS_GATED_OFF,
            # Tracing off with trace_context left at its default.
            pytest.param({"tracing_enabled": False}, id="tracing_off"),
        ],
    )
    def test_leaves_json_trace_ids_out_unless_both_switches_are_on(
        self, json_line, traced_record, settings
    ):
        line = json_line(traced_record(), **settings)

        assert {"trace_id", "span_id"}.isdisjoint(line)

    def test_reports_the_telemetry_service_name_in_json(
        self, mocker, configured_formatter, make_record
    ):
        mocker.patch.object(metadata, "telemetry_service_name", return_value="svc-x")
        formatter = configured_formatter(tracing_enabled=False, structured=True)

        assert json.loads(formatter.format(make_record()))["service.name"] == "svc-x"

    def test_reports_the_service_name_override_in_json(
        self, mocker, configured_formatter, make_record
    ):
        mocker.patch.object(metadata.common_settings, "service_name", "svc-override")
        formatter = configured_formatter(tracing_enabled=False, structured=True)

        line = json.loads(formatter.format(make_record()))

        assert line["service.name"] == "svc-override"

    @pytest.mark.parametrize("name", ["aio_pika", "aiormq"])
    def test_holds_a_noisy_library_logger_at_warning(
        self, mock_basic_config, real_noisy_loggers, real_get_logger, name
    ):
        logging_config.configure_logging()

        assert real_get_logger(name).level == logging.WARNING

    @pytest.mark.parametrize("name", ["aio_pika", "aiormq"])
    def test_lets_a_noisy_library_logger_propagate_to_root(
        self, mock_basic_config, real_noisy_loggers, real_get_logger, name
    ):
        logging_config.configure_logging()

        assert real_get_logger(name).propagate is True

    def test_withholds_the_text_of_an_exception_uvicorn_logs(
        self, uvicorn_exception_output
    ):
        written = uvicorn_exception_output()

        assert ("ValueError" in written) and (SENTINEL not in written)

    def test_keeps_the_frames_of_an_exception_uvicorn_logs(
        self, uvicorn_exception_output
    ):
        assert _raise_sentinel.__name__ in uvicorn_exception_output()

    def test_adds_one_uvicorn_filter_however_often_it_runs(
        self, mock_basic_config, uvicorn_error_logger
    ):
        logging_config.configure_logging()
        logging_config.configure_logging()

        assert len(_withholding_filters(uvicorn_error_logger)) == 1


class TestJsonFormatterFormat:
    def test_writes_exactly_the_base_keys_for_a_plain_record(
        self, json_line, make_record
    ):
        assert set(json_line(make_record())) == BASE_JSON_KEYS

    def test_writes_the_record_fields(self, json_line, make_record):
        line = json_line(make_record())

        assert (line["level"], line["logger"], line["message"]) == (
            "INFO",
            "test",
            "message",
        )

    def test_writes_a_utc_timestamp_with_milliseconds(
        self, json_line, make_record, non_utc_local_time
    ):
        record = make_record()
        record.created = RECORD_CREATED

        assert json_line(record)["timestamp"] == RECORD_TIMESTAMP

    def test_writes_a_multi_line_message_on_one_line(self, json_formatter, make_record):
        line = json_formatter.format(make_record(msg="first\nsecond"))

        assert "\n" not in line
        assert json.loads(line)["message"] == "first\nsecond"

    def test_writes_non_ascii_text_as_ascii(self, json_formatter, make_record):
        line = json_formatter.format(make_record(msg="café"))

        assert line.isascii()
        assert json.loads(line)["message"] == "café"

    def test_writes_the_traceback_on_one_line(self, json_formatter, make_record):
        try:
            raise ValueError("boom")
        except ValueError:
            exc_info = sys.exc_info()

        line = json_formatter.format(make_record(exc_info=exc_info))

        assert "\n" not in line
        assert json.loads(line)["exception"] == logging.Formatter().formatException(
            exc_info
        )

    def test_writes_the_stack(self, json_line, make_record):
        record = make_record()
        record.stack_info = "Stack (most recent call last):\n  frame"

        assert json_line(record)["stack"] == record.stack_info

    def test_writes_the_trace_ids_of_a_record_inside_a_span(
        self, json_line, traced_record
    ):
        line = json_line(traced_record(), tracing_enabled=True)

        assert (line["trace_id"], line["span_id"]) == (TRACE_ID, SPAN_ID)

    def test_formats_a_record_that_was_never_instrumented(self, json_line, make_record):
        # A record logged before observability_config instruments logging
        # carries no otelTraceID/otelSpanID; it is treated like one logged
        # outside a span.
        line = json_line(make_record(), tracing_enabled=True)

        assert {"trace_id", "span_id"}.isdisjoint(line)
