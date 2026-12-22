# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The safe exception renderers: what each one lets an exception say in telemetry.

Every sentinel here is built from parts, so that it never appears whole in this
file's source. A rendered traceback quotes each frame's source line, and a
sentinel written as a literal would reach the output through that line rather
than through the exception's text.
"""

import asyncio
import json
import logging
import traceback
from types import SimpleNamespace
from unittest.mock import MagicMock

import aiohttp
import grpc
import pytest
import pytest_asyncio
from multidict import CIMultiDict, CIMultiDictProxy
from pydantic import BaseModel, ValidationError, create_model
from tenacity import retry, retry_if_result, stop_after_attempt, wait_none
from yarl import URL

from notification_common.config.logging_config import _JsonFormatter
from notification_common.errors.errors import ServerError
from notification_common.observability import safe_exceptions
from notification_common.observability.safe_exceptions import (
    WithholdExceptionText,
    describe_exception,
    log_before_retry,
    log_exception,
    log_unhandled_loop_exception,
    record_exception,
    safe_traceback,
)
from notification_common.permissions.models import PermissionResponseError

#: The text no rendering may contain.
SENTINEL = "-".join(["LEAKED", "EXCEPTION", "TEXT"])
#: A URL that an aiohttp error carries, which no rendering may contain.
SENTINEL_URL = "https://" + "-".join(["leaked", "host"]) + ".example/x"
#: A note added to an exception, which no rendering may contain.
SENTINEL_NOTE = "-".join(["LEAKED", "NOTE"])

TEST_LOGGER = "tests.safe_exceptions"

#: The attributes of a span's ``exception`` event that nc sets or relies on.
EXCEPTION_KEYS = ("exception.type", "exception.message", "exception.stacktrace")


class _UnprintableError(PermissionResponseError):
    """A message-safe class whose text cannot be rendered."""

    def __str__(self):
        raise RuntimeError("cannot render")


def _raise(error):
    raise error


def _raise_value_error():
    raise ValueError(SENTINEL)


def _raise_server_error_from_value_error():
    try:
        _raise_value_error()
    except ValueError as e:
        raise ServerError("SAFE") from e


def _raise_server_error_while_handling_value_error():
    try:
        _raise_value_error()
    except ValueError:
        raise ServerError("SAFE")


def caught(raiser):
    """Call ``raiser`` and return the exception it raises."""
    try:
        raiser()
    except BaseException as e:  # noqa: BLE001 -- the test wants any exception
        return e
    raise AssertionError("expected an exception")


def client_response_error(status=503):
    """An aiohttp response error whose URL and message hold sentinels."""
    url = URL(SENTINEL_URL)
    return aiohttp.ClientResponseError(
        request_info=aiohttp.RequestInfo(
            url=url, method="GET", headers=CIMultiDictProxy(CIMultiDict()), real_url=url
        ),
        history=(),
        status=status,
        message=SENTINEL,
    )


def validation_error_of(model: type[BaseModel], data) -> ValidationError:
    with pytest.raises(ValidationError) as exc_info:
        model.model_validate(data)
    return exc_info.value


class _IntModel(BaseModel):
    a: int


#: A model with twelve integer fields, ``f0`` to ``f11``.
_TwelveInts = create_model("_TwelveInts", **{f"f{i}": (int, ...) for i in range(12)})


@pytest.fixture
def test_logger(real_get_logger):
    """A real logger, which ``caplog`` can capture."""
    return real_get_logger(TEST_LOGGER)


class TestDescribeException:
    def test_other_exception_gives_its_class_only(self):
        assert describe_exception(ValueError(SENTINEL)) == "ValueError"

    def test_notification_exception_gives_its_text(self):
        error = ServerError("SAFE")

        assert describe_exception(error) == str(error)

    def test_permission_client_error_gives_class_and_text(self):
        assert (
            describe_exception(PermissionResponseError("x"))
            == "PermissionResponseError: x"
        )

    def test_message_safe_error_without_text_gives_its_class(self):
        assert describe_exception(PermissionResponseError()) == (
            "PermissionResponseError"
        )

    def test_abort_error_gives_class_and_text(self):
        assert (
            describe_exception(grpc.aio.AbortError("Locally aborted."))
            == "AbortError: Locally aborted."
        )

    def test_validation_error_gives_locations_and_types(self):
        error = validation_error_of(_IntModel, {"a": SENTINEL})

        assert describe_exception(error) == "ValidationError (a: int_parsing)"

    def test_validation_error_without_a_location_gives_its_type(self):
        error = validation_error_of(_IntModel, SENTINEL)

        assert describe_exception(error) == "ValidationError (model_type)"

    def test_validation_error_lists_ten_errors_then_a_count(self):
        error = validation_error_of(_TwelveInts, {f"f{i}": SENTINEL for i in range(12)})

        expected = "; ".join(f"f{i}: int_parsing" for i in range(10))
        assert describe_exception(error) == (
            f"ValidationError ({expected}; and 2 more)"
        )

    def test_validation_error_without_errors_gives_its_class(self):
        error = ValidationError.from_exception_data("Empty", [])

        assert describe_exception(error) == "ValidationError"

    def test_client_response_error_gives_its_status_only(self):
        assert describe_exception(client_response_error()) == (
            "ClientResponseError (HTTP 503)"
        )

    def test_exception_group_names_its_member_classes(self):
        group = ExceptionGroup(SENTINEL, [KeyError(), TypeError()])

        assert describe_exception(group) == (
            "ExceptionGroup (2 sub-exceptions: KeyError, TypeError)"
        )

    def test_exception_group_names_fifteen_classes_then_a_count(self):
        group = ExceptionGroup(SENTINEL, [KeyError()] * 17)

        expected = ", ".join(["KeyError"] * 15)
        assert describe_exception(group) == (
            f"ExceptionGroup (17 sub-exceptions: {expected}, and 2 more)"
        )

    def test_exception_whose_text_raises_gives_its_class(self):
        assert describe_exception(_UnprintableError()) == "_UnprintableError"


class TestSafeTraceback:
    def test_renders_a_textless_exception_as_the_standard_traceback_does(self):
        error = caught(lambda: _raise(ValueError()))

        assert safe_traceback(error) == "".join(
            traceback.format_exception(error)
        ).removesuffix("\n")

    def test_keeps_the_frames_of_every_chained_exception(self):
        rendered = safe_traceback(caught(_raise_server_error_from_value_error))

        assert ("_raise_value_error" in rendered) and (
            "_raise_server_error_from_value_error" in rendered
        )

    def test_renders_an_explicit_cause_with_its_separator(self):
        rendered = safe_traceback(caught(_raise_server_error_from_value_error))

        assert "The above exception was the direct cause" in rendered

    def test_describes_each_chained_exception(self):
        rendered = safe_traceback(caught(_raise_server_error_from_value_error))

        assert rendered.splitlines()[-1] == "ServerError: Internal Server Error - SAFE"
        assert "\nValueError\n" in rendered

    def test_withholds_the_text_of_a_chained_exception(self):
        rendered = safe_traceback(caught(_raise_server_error_from_value_error))

        assert SENTINEL not in rendered

    def test_renders_an_implicit_context_with_its_separator(self):
        rendered = safe_traceback(
            caught(_raise_server_error_while_handling_value_error)
        )

        assert "During handling of the above exception" in rendered

    def test_drops_a_suppressed_context(self):
        error = caught(_raise_server_error_while_handling_value_error)
        error.__suppress_context__ = True

        assert "ValueError" not in safe_traceback(error)

    def test_never_renders_notes(self):
        error = caught(_raise_value_error)
        error.add_note(SENTINEL_NOTE)

        assert SENTINEL_NOTE not in safe_traceback(error)

    def test_terminates_on_a_context_cycle(self):
        first, second = KeyError(), TypeError()
        first.__context__, second.__context__ = second, first

        assert safe_traceback(first) == (
            "TypeError\n"
            "\nDuring handling of the above exception, another exception "
            "occurred:\n\n"
            "KeyError"
        )

    def test_gives_the_description_when_rendering_fails(self, mocker):
        mocker.patch.object(
            safe_exceptions.traceback, "format_tb", side_effect=RuntimeError
        )

        assert safe_traceback(caught(_raise_value_error)) == "ValueError"


class TestLogException:
    @pytest.fixture
    def error(self):
        return caught(_raise_value_error)

    @pytest.fixture
    def record(self, test_logger, debug_logs, error):
        """Return the record that one ``log_exception`` call writes."""

        def _log():
            log_exception(test_logger, logging.ERROR, "failed: %s", "x", exc=error)
            (written,) = debug_logs.records
            return written

        return _log

    def test_record_has_no_exc_info(self, record):
        assert record().exc_info is None

    def test_record_carries_the_safe_traceback(self, record, error):
        assert record().exc_text == safe_traceback(error)

    def test_record_formats_the_message_with_its_arguments(self, record):
        assert record().getMessage() == "failed: x"

    def test_record_names_the_caller(self, test_logger, debug_logs, error):
        log_exception(test_logger, logging.ERROR, "failed", exc=error)

        (record,) = debug_logs.records
        assert record.funcName == "test_record_names_the_caller"

    def test_logged_text_holds_the_frames(self, test_logger, debug_logs, error):
        log_exception(test_logger, logging.ERROR, "failed", exc=error)

        assert "_raise_value_error" in debug_logs.text

    def test_logged_text_withholds_the_exception_text(
        self, test_logger, debug_logs, error
    ):
        log_exception(test_logger, logging.ERROR, "failed", exc=error)

        assert SENTINEL not in debug_logs.text

    def test_json_formatter_puts_the_traceback_under_exception(self, record, error):
        payload = json.loads(_JsonFormatter("svc", False).format(record()))

        assert payload["exception"] == safe_traceback(error)

    def test_logs_nothing_below_the_logger_level(self, test_logger, debug_logs, error):
        debug_logs.set_level(logging.WARNING)

        log_exception(test_logger, logging.INFO, "failed", exc=error)

        assert debug_logs.records == []

    def test_renders_nothing_below_the_logger_level(
        self, test_logger, debug_logs, error, mocker
    ):
        debug_logs.set_level(logging.WARNING)
        spy = mocker.spy(safe_exceptions, "safe_traceback")

        log_exception(test_logger, logging.INFO, "failed", exc=error)

        spy.assert_not_called()


class TestRecordException:
    @pytest.fixture
    def span(self, sdk_tracer):
        with sdk_tracer.start_as_current_span("operation") as span:
            yield span

    @pytest.fixture
    def error(self):
        return caught(_raise_value_error)

    def test_adds_one_exception_event(self, span, error):
        record_exception(span, error)

        assert [event.name for event in span.events] == ["exception"]

    def test_event_carries_type_description_and_safe_traceback(self, span, error):
        record_exception(span, error)

        (event,) = span.events
        recorded = {key: event.attributes.get(key) for key in EXCEPTION_KEYS}
        assert recorded == {
            "exception.type": "ValueError",
            "exception.message": "ValueError",
            "exception.stacktrace": safe_traceback(error),
        }

    def test_event_type_is_the_module_qualified_class(self, span):
        record_exception(span, ServerError("SAFE"))

        (event,) = span.events
        assert event.attributes["exception.type"] == (
            "notification_common.errors.errors.ServerError"
        )

    def test_no_attribute_holds_the_exception_text(self, span, error):
        record_exception(span, error)

        (event,) = span.events
        assert not any(SENTINEL in str(v) for v in event.attributes.values())

    def test_records_nothing_on_a_span_that_is_not_recording(self, sdk_tracer, error):
        span = sdk_tracer.start_span("ended")
        span.end()

        record_exception(span, error)

        assert list(span.events) == []

    def test_accepts_no_span(self, error):
        record_exception(None, error)

    def test_falls_back_to_class_and_traceback_when_the_text_raises(self, span):
        error = caught(lambda: _raise(_UnprintableError()))

        record_exception(span, error)

        (event,) = span.events
        recorded = {key: event.attributes.get(key) for key in EXCEPTION_KEYS}
        assert recorded == {
            "exception.type": f"{__name__}._UnprintableError",
            "exception.message": "_UnprintableError",
            "exception.stacktrace": safe_traceback(error),
        }

    def test_fallback_names_a_builtin_class_unqualified(self, error):
        span = MagicMock()
        span.record_exception.side_effect = RuntimeError

        record_exception(span, error)

        assert span.add_event.call_args.kwargs["attributes"]["exception.type"] == (
            "ValueError"
        )

    def test_never_raises_when_the_fallback_fails(self, error):
        span = MagicMock()
        span.record_exception.side_effect = RuntimeError
        span.add_event.side_effect = RuntimeError

        record_exception(span, error)


class TestLogBeforeRetry:
    @pytest.fixture
    def retried(self, test_logger):
        """
        Run ``fn`` under a two-attempt tenacity retry that logs through
        ``log_before_retry``, and return what it returned or raised.
        """

        async def _run(fn, **retry_kwargs):
            decorated = retry(
                stop=stop_after_attempt(2),
                wait=wait_none(),
                before_sleep=log_before_retry(test_logger, logging.WARNING),
                reraise=True,
                **retry_kwargs,
            )(fn)
            try:
                return await decorated()
            except Exception as e:  # noqa: BLE001 -- the test wants it back
                return e

        return _run

    @staticmethod
    async def fetch():
        raise client_response_error()

    @pytest.mark.asyncio
    async def test_names_the_function_and_the_description(self, retried, debug_logs):
        await retried(self.fetch)

        assert [r.getMessage() for r in debug_logs.records] == [
            "Retrying TestLogBeforeRetry.fetch in 0 seconds after "
            "ClientResponseError (HTTP 503)"
        ]

    @pytest.mark.asyncio
    async def test_logs_at_the_given_level(self, retried, debug_logs):
        await retried(self.fetch)

        assert [r.levelno for r in debug_logs.records] == [logging.WARNING]

    @pytest.mark.asyncio
    async def test_withholds_the_url_and_message(self, retried, debug_logs):
        await retried(self.fetch)

        assert (SENTINEL_URL not in debug_logs.text) and (
            SENTINEL not in debug_logs.text
        )

    @pytest.mark.asyncio
    async def test_names_a_retried_result_without_its_value(self, retried, debug_logs):
        async def returns_none():
            return None

        await retried(returns_none, retry=retry_if_result(lambda r: r is None))

        assert [r.getMessage() for r in debug_logs.records] == [
            "Retrying TestLogBeforeRetry.test_names_a_retried_result_without_its_value"
            ".<locals>.returns_none in 0 seconds after a retried result"
        ]

    def test_tolerates_a_state_without_function_or_next_action(
        self, test_logger, debug_logs
    ):
        state = SimpleNamespace(outcome=None, fn=None, next_action=None)

        log_before_retry(test_logger, logging.WARNING)(state)

        assert [r.getMessage() for r in debug_logs.records] == [
            "Retrying <unknown> in 0 seconds after a retried result"
        ]


class TestWithholdExceptionTextFilter:
    @pytest.fixture
    def error(self):
        return caught(_raise_value_error)

    def test_replaces_exc_info_with_the_safe_traceback(self, make_record, error):
        record = make_record(exc_info=(type(error), error, error.__traceback__))

        WithholdExceptionText().filter(record)

        assert (record.exc_info, record.exc_text) == (None, safe_traceback(error))

    def test_keeps_every_record(self, make_record, error):
        record = make_record(exc_info=(type(error), error, error.__traceback__))

        assert WithholdExceptionText().filter(record) is True

    def test_leaves_a_record_without_an_exception_unchanged(self, make_record):
        record = make_record()

        WithholdExceptionText().filter(record)

        assert (record.exc_info, record.exc_text) == (None, None)


@pytest.mark.asyncio
class TestLogUnhandledLoopException:
    @pytest_asyncio.fixture
    async def loop(self):
        """The running loop, with ``log_unhandled_loop_exception`` installed."""
        running = asyncio.get_running_loop()
        previous = running.get_exception_handler()
        running.set_exception_handler(log_unhandled_loop_exception)
        yield running
        running.set_exception_handler(previous)

    @pytest.fixture
    def unretrieved(self, loop):
        """A future whose exception, which holds the sentinel, nobody read."""
        future = loop.create_future()
        future.set_exception(ValueError(SENTINEL))
        yield future
        # Read it, so that the future's finalizer reports nothing.
        future.exception()

    @pytest.fixture
    def report(self, loop, unretrieved):
        """Report ``unretrieved`` to the loop as asyncio's finalizer would."""
        return lambda: loop.call_exception_handler(
            {
                "message": "Task exception was never retrieved",
                "exception": unretrieved.exception(),
                "future": unretrieved,
            }
        )

    async def test_logs_one_error_naming_the_description(self, report, debug_logs):
        report()

        assert [(r.levelno, r.getMessage()) for r in debug_logs.records] == [
            (
                logging.ERROR,
                "An exception that no code handled reached the event loop: "
                "ValueError",
            )
        ]

    async def test_withholds_the_exception_text(self, report, debug_logs):
        report()

        (record,) = debug_logs.records
        assert SENTINEL not in record.getMessage() + record.exc_text

    async def test_passes_a_context_without_an_exception_to_the_default(
        self, loop, mocker
    ):
        default = mocker.patch.object(loop, "default_exception_handler")
        context = {"message": "something odd"}

        loop.call_exception_handler(context)

        default.assert_called_once_with(context)
