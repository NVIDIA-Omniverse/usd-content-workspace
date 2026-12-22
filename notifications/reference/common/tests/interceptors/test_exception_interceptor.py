# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The exception interceptor, with its real module logger and ``caplog``: on its
own, and inside the full interceptor stack of a real ``grpc.aio`` server.

Each direct ``handle_exception`` call runs in a fresh context, so the telemetry
message it records for the call never reaches another test; on the real server
each call runs in its own task.
"""

import logging
from unittest.mock import AsyncMock, MagicMock

import grpc
import pytest
import pytest_asyncio
from grpc import StatusCode
from grpc_interceptor.exceptions import GrpcException
from opentelemetry import trace

from notification_common.errors.error_details import ErrorDetails
from notification_common.errors.errors import (
    AuthenticationError,
    BadRequestError,
    ServerError,
)
from notification_common.interceptors import interceptors as interceptors_module
from notification_common.interceptors import status
from notification_common.interceptors.exception_interceptor import ExceptionInterceptor
from notification_common.observability.safe_exceptions import safe_traceback
from tests.conftest import in_fresh_context, span_strings

INTERCEPTOR_LOGGER = "notification_common.interceptors.exception_interceptor"
METHOD = "/test.Service/Method"
#: The text of a handler's exception, which telemetry must not carry. It is
#: built from parts so that a traceback's source line cannot hold it either.
SENTINEL = "-".join(["LEAKED", "HANDLER", "TEXT"])
#: A domain error's internal message: logged, by the message-safe contract.
SENTINEL_INTERNAL = "-".join(["LEAKED", "INTERNAL", "TEXT"])


def _raise(error):
    raise error


def raised(error):
    """Return ``error`` after raising it, so that it carries a traceback."""
    try:
        _raise(error)
    except BaseException as e:  # noqa: BLE001 -- any exception, as raised
        return e


@pytest.fixture
def mock_context():
    """A servicer context whose abort succeeds and whose status is NOT_FOUND."""
    context = AsyncMock()
    context.code = MagicMock(return_value=StatusCode.NOT_FOUND)
    return context


@pytest.fixture
def handle(mock_context):
    """
    Run ``handle_exception`` for ``error`` in a fresh context, with ``span``
    current when one is given, and return that context; any exception it
    raises propagates.
    """

    async def _handle(error, span=trace.INVALID_SPAN):
        async def _run():
            with trace.use_span(span):
                await ExceptionInterceptor().handle_exception(
                    error, object(), mock_context, METHOD
                )

        return await in_fresh_context(_run())

    return _handle


@pytest.fixture
def interceptor_records(debug_logs):
    """Return a callable listing the interceptor's records at ``level``."""

    def _records(level):
        return [
            record
            for record in debug_logs.records
            if record.name == INTERCEPTOR_LOGGER and record.levelno == level
        ]

    return _records


#: Exceptions a handler can raise, other than its own ``context.abort``.
UNEXPECTED_ERRORS = [
    pytest.param(lambda: ValueError(SENTINEL), "ValueError", id="value-error"),
    pytest.param(
        lambda: BadRequestError("client"),
        "BadRequestError: client",
        id="domain-error",
    ),
    pytest.param(
        lambda: GrpcException("d", StatusCode.NOT_FOUND),
        "GrpcException",
        id="grpc-exception",
    ),
]


@pytest.mark.asyncio
class TestHandleException:
    class TestWhenTheHandlerRaises:
        @pytest.mark.parametrize("make_error,description", UNEXPECTED_ERRORS)
        async def test_logs_one_error_naming_the_method_and_description(
            self, handle, interceptor_records, make_error, description
        ):
            await handle(raised(make_error()))

            assert [r.getMessage() for r in interceptor_records(logging.ERROR)] == [
                f"Exception while handling the gRPC call {METHOD}: {description}"
            ]

        @pytest.mark.parametrize("make_error,description", UNEXPECTED_ERRORS)
        async def test_error_record_carries_the_safe_traceback(
            self, handle, interceptor_records, make_error, description
        ):
            error = raised(make_error())
            # Rendered before the call: the interceptor re-raises the error
            # after logging it, which extends its traceback.
            expected = safe_traceback(error)

            await handle(error)

            (record,) = interceptor_records(logging.ERROR)
            assert (record.exc_info, record.exc_text) == (None, expected)

        async def test_error_record_holds_the_frames(self, handle, debug_logs):
            await handle(raised(ValueError(SENTINEL)))

            assert _raise.__name__ in debug_logs.text

        async def test_logs_no_exception_text(self, handle, debug_logs):
            await handle(raised(ValueError(SENTINEL)))

            assert SENTINEL not in debug_logs.text

        @pytest.mark.parametrize("make_error,description", UNEXPECTED_ERRORS)
        async def test_records_the_exception_on_the_current_span(
            self, handle, sdk_tracer, make_error, description
        ):
            span = sdk_tracer.start_span("server")

            await handle(raised(make_error()), span=span)

            assert [
                (event.name, event.attributes["exception.message"])
                for event in span.events
            ] == [("exception", description)]

    class TestWhenTheHandlerAborted:
        """A ``grpc.aio.AbortError`` is the handler's own ``context.abort``."""

        @pytest.fixture
        def abort_error(self):
            return raised(grpc.aio.AbortError("Locally aborted."))

        async def test_logs_no_error(self, handle, interceptor_records, abort_error):
            await handle(abort_error)

            assert interceptor_records(logging.ERROR) == []

        async def test_logs_one_debug_record_naming_the_method_and_status(
            self, handle, interceptor_records, abort_error
        ):
            await handle(abort_error)

            assert [r.getMessage() for r in interceptor_records(logging.DEBUG)] == [
                f"The gRPC call {METHOD} was aborted with NOT_FOUND"
            ]

        async def test_debug_record_carries_no_traceback(
            self, handle, interceptor_records, abort_error
        ):
            await handle(abort_error)

            (record,) = interceptor_records(logging.DEBUG)
            assert (record.exc_info, record.exc_text) == (None, None)

        async def test_does_not_abort_again(self, handle, mock_context, abort_error):
            await handle(abort_error)

            mock_context.abort.assert_not_called()

        async def test_records_no_telemetry_message(self, handle, abort_error):
            context = await handle(abort_error)

            assert context.run(status.telemetry_message) is None

    class TestWhenErrorIsAGrpcException:
        async def test_aborts_with_its_code_and_details(self, handle, mock_context):
            await handle(raised(GrpcException("d", StatusCode.NOT_FOUND)))

            mock_context.abort.assert_called_once_with(StatusCode.NOT_FOUND, "d")

        async def test_records_no_telemetry_message(self, handle):
            context = await handle(raised(GrpcException("d", StatusCode.NOT_FOUND)))

            assert context.run(status.telemetry_message) is None

    class TestWhenErrorIsNotGrpcExceptionOrAbortError:
        async def test_uses_error_details_to_abort(self, handle, mock_context, mocker):
            mocker.patch.object(ErrorDetails, "grpc_code", StatusCode.UNAUTHENTICATED)
            mocker.patch.object(ErrorDetails, "_message", return_value="test-m")

            await handle(AuthenticationError("ae"))

            mock_context.abort.assert_called_once_with(
                StatusCode.UNAUTHENTICATED, "test-m"
            )

        async def test_aborts_with_the_exception_text_for_the_client(
            self, handle, mock_context
        ):
            await handle(raised(ValueError(SENTINEL)))

            mock_context.abort.assert_called_once_with(
                StatusCode.INVALID_ARGUMENT, SENTINEL
            )

        @pytest.mark.parametrize(
            "error",
            [ValueError(SENTINEL), AuthenticationError("ae"), RuntimeError(SENTINEL)],
            ids=["value-error", "domain-error", "runtime-error"],
        )
        async def test_records_the_telemetry_message_of_its_error_details(
            self, handle, error
        ):
            context = await handle(raised(error))

            assert context.run(status.telemetry_message) == (
                ErrorDetails(error).telemetry_message
            )

    class TestWhenTheAbortRaises:
        @pytest.mark.parametrize(
            "error",
            [GrpcException("d", StatusCode.NOT_FOUND), ValueError(SENTINEL)],
            ids=["grpc-exception", "value-error"],
        )
        async def test_raised_exception_propagates_with_its_context_suppressed(
            self, handle, mock_context, error
        ):
            mock_context.abort.side_effect = grpc.aio.AbortError("Locally aborted.")

            with pytest.raises(grpc.aio.AbortError) as exc_info:
                await handle(raised(error))

            assert exc_info.value.__suppress_context__ is True


# The real-server tests below run the interceptor inside the full stack that
# ``get_interceptors`` builds: the access-log pair, the OTel server interceptor
# and the exception interceptor, without authentication.

E2E_SERVICE = "test.Failing"
RAISE_VALUE = f"/{E2E_SERVICE}/RaiseValue"
RAISE_SERVER = f"/{E2E_SERVICE}/RaiseServer"
RAISE_RUNTIME = f"/{E2E_SERVICE}/RaiseRuntime"
STREAM_THEN_RAISE = f"/{E2E_SERVICE}/StreamThenRaise"
ABORT_NOT_FOUND = f"/{E2E_SERVICE}/AbortNotFound"
ABORT_WHILE_HANDLING = f"/{E2E_SERVICE}/AbortWhileHandling"


async def _raise_value(request, context):
    _raise(ValueError(SENTINEL))


async def _raise_server(request, context):
    _raise(ServerError(SENTINEL_INTERNAL))


async def _raise_runtime(request, context):
    _raise(RuntimeError(SENTINEL))


async def _stream_then_raise(request, context):
    yield b"one"
    _raise(ValueError(SENTINEL))


async def _abort_not_found(request, context):
    await context.abort(StatusCode.NOT_FOUND, "not found")


async def _abort_while_handling(request, context):
    # The abort's AbortError has the caught ValueError as its context.
    try:
        _raise(ValueError(SENTINEL))
    except ValueError:
        await context.abort(StatusCode.NOT_FOUND, "not found")


E2E_HANDLERS = [
    grpc.method_handlers_generic_handler(
        E2E_SERVICE,
        {
            "RaiseValue": grpc.unary_unary_rpc_method_handler(_raise_value),
            "RaiseServer": grpc.unary_unary_rpc_method_handler(_raise_server),
            "RaiseRuntime": grpc.unary_unary_rpc_method_handler(_raise_runtime),
            "StreamThenRaise": grpc.unary_stream_rpc_method_handler(_stream_then_raise),
            "AbortNotFound": grpc.unary_unary_rpc_method_handler(_abort_not_found),
            "AbortWhileHandling": grpc.unary_unary_rpc_method_handler(
                _abort_while_handling
            ),
        },
    )
]


@pytest.fixture
def no_authentication(mocker):
    """Leave the authentication interceptor out of ``get_interceptors``."""
    settings = mocker.Mock()
    settings.authentication_enabled.return_value = False
    mocker.patch.object(interceptors_module, "auth_settings", settings)


@pytest_asyncio.fixture
async def failing_channel(
    server_spans,
    access_log_enabled,
    access_records,
    no_authentication,
    grpc_server,
):
    """A channel to a real server, tracing and access logs on, of E2E_HANDLERS."""
    return (await grpc_server(E2E_HANDLERS)).channel


async def call_unary(channel, method):
    """Make a unary call that must fail, and return its error."""
    with pytest.raises(grpc.aio.AioRpcError) as error:
        await channel.unary_unary(method)(b"request")
    return error.value


@pytest.mark.asyncio
class TestHandleExceptionOnARealServer:
    class TestWhenTheHandlerRaisesValueError:
        @pytest.fixture
        def call(self, failing_channel, debug_logs):
            """Call the handler that raises ``ValueError``; return the error."""
            return lambda: call_unary(failing_channel, RAISE_VALUE)

        async def test_client_receives_the_exception_text(self, call):
            error = await call()

            assert (error.code(), error.details()) == (
                StatusCode.INVALID_ARGUMENT,
                SENTINEL,
            )

        async def test_no_span_carries_the_exception_text(self, call, server_spans):
            await call()

            texts = span_strings(server_spans.get_finished_spans())
            assert [t for t in texts if SENTINEL in t] == []

        async def test_server_span_records_the_handler_exception(
            self, call, server_spans
        ):
            await call()

            (span,) = server_spans.get_finished_spans()
            assert "ValueError" in [
                event.attributes.get("exception.type") for event in span.events
            ]

        async def test_error_record_names_the_method_and_class(
            self, call, interceptor_records
        ):
            await call()

            assert [r.getMessage() for r in interceptor_records(logging.ERROR)] == [
                f"Exception while handling the gRPC call {RAISE_VALUE}: ValueError"
            ]

        async def test_error_record_holds_the_frames(self, call, interceptor_records):
            await call()

            (record,) = interceptor_records(logging.ERROR)
            assert _raise_value.__name__ in record.exc_text

        async def test_no_log_record_carries_the_exception_text(self, call, debug_logs):
            await call()

            assert SENTINEL not in debug_logs.text

        async def test_access_record_carries_the_description(
            self, call, access_records
        ):
            await call()

            (record,) = await access_records.wait_for(1)
            assert record["response"]["detail"] == {
                "code": "INVALID_ARGUMENT",
                "message": "ValueError",
            }

    class TestWhenTheHandlerRaisesADomainError:
        """A ``ServerError``: its internal message is logged, by its contract."""

        @pytest.fixture
        def call(self, failing_channel, debug_logs):
            return lambda: call_unary(failing_channel, RAISE_SERVER)

        async def test_client_receives_the_generic_message(self, call):
            error = await call()

            assert (error.code(), error.details()) == (
                StatusCode.INTERNAL,
                "Internal Server Error",
            )

        async def test_access_record_carries_the_client_message(
            self, call, access_records
        ):
            await call()

            (record,) = await access_records.wait_for(1)
            assert record["response"]["detail"] == {
                "code": "INTERNAL",
                "message": "Internal Server Error",
            }

        async def test_error_record_carries_the_internal_message(
            self, call, interceptor_records
        ):
            await call()

            assert [r.getMessage() for r in interceptor_records(logging.ERROR)] == [
                f"Exception while handling the gRPC call {RAISE_SERVER}: "
                f"ServerError: Internal Server Error - {SENTINEL_INTERNAL}"
            ]

    class TestWhenTheHandlerRaisesAnotherError:
        """A ``RuntimeError``: its text reaches neither client nor telemetry."""

        @pytest.fixture
        def call(self, failing_channel, debug_logs):
            return lambda: call_unary(failing_channel, RAISE_RUNTIME)

        async def test_client_receives_the_generic_message(self, call):
            error = await call()

            assert (error.code(), error.details()) == (
                StatusCode.INTERNAL,
                "Internal Server Error",
            )

        async def test_no_telemetry_carries_the_exception_text(
            self, call, server_spans, access_records, debug_logs
        ):
            await call()

            await access_records.wait_for(1)
            texts = span_strings(server_spans.get_finished_spans()) + [
                access_records.text(),
                debug_logs.text,
            ]
            assert [t for t in texts if SENTINEL in t] == []

    class TestWhenAStreamRaisesAfterAResponse:
        async def test_closing_record_carries_the_description(
            self, failing_channel, access_records
        ):
            call = failing_channel.unary_stream(STREAM_THEN_RAISE)(b"request")
            with pytest.raises(grpc.aio.AioRpcError):
                async for _ in call:
                    pass

            *_, closing = await access_records.wait_for(2)
            assert closing["response"]["detail"] == {
                "code": "INVALID_ARGUMENT",
                "message": "ValueError",
            }

    class TestWhenTheHandlerAbortsWhileHandlingAnException:
        """
        The handler's own abort, raised inside its ``except``: the interceptor
        returns without re-raising, so neither the ``AbortError`` nor the
        exception it chains reaches the OTel server interceptor.
        """

        async def test_no_span_carries_the_handled_exception_text(
            self, failing_channel, server_spans
        ):
            await call_unary(failing_channel, ABORT_WHILE_HANDLING)

            texts = span_strings(server_spans.get_finished_spans())
            assert [t for t in texts if SENTINEL in t] == []

    class TestTwoCallsOnOneServer:
        async def test_a_later_handler_abort_keeps_its_own_message(
            self, failing_channel, access_records
        ):
            await call_unary(failing_channel, RAISE_VALUE)
            await call_unary(failing_channel, ABORT_NOT_FOUND)

            _, second = await access_records.wait_for(2)
            assert second["response"]["detail"] == {
                "code": "NOT_FOUND",
                "message": "not found",
            }
