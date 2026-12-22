# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import contextlib
import logging
from types import SimpleNamespace

import pytest
import pytest_asyncio
from notification_common.auth import principal_id as principal_id_module
from notification_common.config.common_settings import common_settings
from notification_common.header_forwarding import (
    omniverse_call_headers,
    use_forwarded_headers,
)
from notification_common.errors.errors import AuthenticationError, ServerError

from opentelemetry import trace

from app.lib.models.event_message import EventMessage

from app.lib.rabbitmq import DurableQueueConsumer
from app.lib.rabbitmq import durable_queue_consumer as dqc_module
from app.lib.rabbitmq import durable_consume
from app.lib.rabbitmq.rabbitmq_base import RabbitMQBase
from tests.fixtures.pool_release import releases_of

_STREAM_QUEUE_ID = "refusals-queue"
_STREAM_QUEUE_NAME = f"event-queue:{_STREAM_QUEUE_ID}"
_STREAM_PRINCIPAL = "test_principal"
_GRANT_CHECK_TASK_PREFIX = "durable-grant-check:"
_CANCEL_WAIT_SECONDS = 1.0

# Each durable consume entry point and the consume loop it drives.
_LOOP_FOR_PATH = {
    "consume": "_consume_with_delayed_acks",
    "consume_with_acks": "_consume_with_client_acks",
}


@pytest.fixture(params=sorted(_LOOP_FOR_PATH))
def stream_path(request):
    return request.param


@pytest.fixture
def consume_loop(mocker, stream_path):
    """
    Replace the path's consume loop with one that yields three messages and
    then ends, or raises ``error`` after the first message when a test sets
    it. Its cleanup callback runs on every way out, as the real loops' does.
    """
    state = SimpleNamespace(error=None)

    async def _loop(*_args, on_cleanup_complete=None, **_kwargs):
        try:
            for i in range(3):
                yield EventMessage({"a": "b"}, delivery_tag=i + 1)
                if state.error is not None:
                    raise state.error
        finally:
            if on_cleanup_complete:
                await on_cleanup_complete()

    state.mock = mocker.patch.object(
        RabbitMQBase, _LOOP_FOR_PATH[stream_path], side_effect=_loop
    )
    return state


@pytest.fixture
def stream_queue(mocker):
    queue = mocker.MagicMock()
    queue.name = _STREAM_QUEUE_NAME
    mocker.patch.object(RabbitMQBase, "get_queue", return_value=queue)
    return queue


@pytest.fixture
def reporter_cls(mocker):
    return mocker.patch.object(durable_consume, "DurableDenialReporter", autospec=True)


@pytest.fixture
def grant_check(mocker):
    """The connect-time check, replaced with one that runs until cancelled."""

    async def _never_finishes(*_args):
        await asyncio.Event().wait()

    return mocker.patch.object(
        durable_consume, "check_storage_grants", side_effect=_never_finishes
    )


@pytest.fixture
def grant_check_tasks(mocker):
    """The connect-time check tasks created during the test."""
    spy = mocker.spy(durable_consume.asyncio, "create_task")

    def _tasks():
        return [
            task
            for task in spy.spy_return_list
            if task.get_name().startswith(_GRANT_CHECK_TASK_PREFIX)
        ]

    return _tasks


@pytest.fixture
def open_stream(
    consumer, stream_path, mock_channel_direct, mock_temp_chan, stream_queue
):
    """Open a stream on the path under test and return its generator."""

    async def _open():
        if stream_path == "consume":
            return consumer.consume(_STREAM_QUEUE_ID)
        generator, _ack_tracker = await consumer.consume_with_acks(_STREAM_QUEUE_ID)
        return generator

    return _open


@pytest.fixture
def end_stream(open_stream, consume_loop):
    """
    Open a stream, take one message and end it one of three ways: drained to
    its normal end, closed mid-stream by the client, or ended by an error the
    consume loop raised.
    """

    async def _end(how):
        generator = await open_stream()
        await anext(generator)
        if how == "drained":
            async for _ in generator:
                pass
        elif how == "closed_mid_stream":
            await generator.aclose()
        else:
            consume_loop.error = RuntimeError("the consume loop failed")
            with pytest.raises(RuntimeError, match="the consume loop failed"):
                async for _ in generator:
                    pass

    return _end


_STREAM_ENDINGS = ["drained", "closed_mid_stream", "loop_error"]

# Failures to name the consuming principal: a credential that no longer
# resolves, and an error from the token decoder on a cache miss, such as an
# unreachable user-info service.
_PRINCIPAL_FAILURES = [
    pytest.param(AuthenticationError("token expired"), id="authentication_error"),
    pytest.param(ServerError("user-info service unreachable"), id="server_error"),
]


@pytest.mark.asyncio
class TestDurableStreamsReportRefusals:
    """
    With permissions enabled, both durable consume paths give the consume
    loop the stream's refusal reporter, start the connect-time grant check,
    and tear both down however the stream ends.
    """

    @pytest_asyncio.fixture(autouse=True)
    async def connect_rabbitmq(self, consumer):
        await consumer.connector.connect()

    @pytest.fixture(autouse=True)
    def permissions_on(self, mocker, authentication_enabled):
        authentication_enabled(True)
        mocker.patch.object(common_settings, "permissions_enabled", True)

    async def test_the_reporter_names_the_queue_and_principal(
        self, open_stream, consume_loop, reporter_cls, grant_check
    ):
        generator = await open_stream()
        await anext(generator)
        await generator.aclose()

        reporter_cls.assert_called_once_with(_STREAM_QUEUE_ID, _STREAM_PRINCIPAL)

    async def test_on_denied_is_the_reporters_record(
        self, open_stream, consume_loop, reporter_cls, grant_check
    ):
        generator = await open_stream()
        await anext(generator)
        await generator.aclose()

        on_denied = consume_loop.mock.call_args.kwargs["on_denied"]
        assert on_denied == reporter_cls.return_value.record

    async def test_starts_the_grant_check_for_the_queue_and_principal(
        self, open_stream, consume_loop, reporter_cls, grant_check
    ):
        generator = await open_stream()
        await anext(generator)
        await generator.aclose()

        grant_check.assert_called_once_with(
            _STREAM_QUEUE_ID, _STREAM_QUEUE_NAME, _STREAM_PRINCIPAL
        )

    async def test_runs_the_grant_check_as_one_background_task(
        self, open_stream, consume_loop, reporter_cls, grant_check, grant_check_tasks
    ):
        generator = await open_stream()
        await anext(generator)
        await generator.aclose()

        assert len(grant_check_tasks()) == 1

    @pytest.mark.parametrize("how", _STREAM_ENDINGS)
    async def test_closes_the_reporter_however_the_stream_ends(
        self, end_stream, reporter_cls, grant_check, how
    ):
        await end_stream(how)

        reporter_cls.return_value.close.assert_called_once_with()

    @pytest.mark.parametrize("how", _STREAM_ENDINGS)
    async def test_cancels_the_grant_check_however_the_stream_ends(
        self, end_stream, reporter_cls, grant_check, grant_check_tasks, how
    ):
        await end_stream(how)
        (task,) = grant_check_tasks()
        # Bounded, because a check that was not cancelled never finishes.
        await asyncio.wait([task], timeout=_CANCEL_WAIT_SECONDS)

        assert task.cancelled()

    @pytest.mark.parametrize("how", _STREAM_ENDINGS)
    async def test_returns_the_channel_however_the_stream_ends(
        self, end_stream, reporter_cls, grant_check, mock_channel_direct, how
    ):
        await end_stream(how)

        return_channel = DurableQueueConsumer.connector.return_channel
        assert releases_of(return_channel, mock_channel_direct) == 1

    @pytest.mark.parametrize("error", _PRINCIPAL_FAILURES)
    async def test_an_unresolvable_principal_does_not_fail_the_stream(
        self, open_stream, consume_loop, reporter_cls, grant_check, mocker, error
    ):
        mocker.patch.object(principal_id_module, "principal_id", side_effect=error)

        generator = await open_stream()
        messages = [message async for message in generator]

        assert len(messages) == 3

    @pytest.mark.parametrize("error", _PRINCIPAL_FAILURES)
    async def test_an_unresolvable_principal_is_reported_as_unresolved(
        self, open_stream, consume_loop, reporter_cls, grant_check, mocker, error
    ):
        mocker.patch.object(principal_id_module, "principal_id", side_effect=error)

        generator = await open_stream()
        async for _ in generator:
            pass

        reporter_cls.assert_called_once_with(_STREAM_QUEUE_ID, "unresolved")

    @pytest.mark.parametrize("error", _PRINCIPAL_FAILURES)
    async def test_an_unresolvable_principal_logs_one_debug_line(
        self,
        open_stream,
        consume_loop,
        reporter_cls,
        grant_check,
        mocker,
        caplog,
        error,
    ):
        mocker.patch.object(principal_id_module, "principal_id", side_effect=error)

        with caplog.at_level(logging.DEBUG, logger=dqc_module.logger.name):
            generator = await open_stream()
            async for _ in generator:
                pass

        (line,) = [
            r.getMessage()
            for r in caplog.records
            if r.name == dqc_module.logger.name
            and r.levelno == logging.DEBUG
            and "unresolved" in r.getMessage()
        ]
        assert type(error).__name__ in line

    async def test_a_cancellation_while_naming_the_principal_propagates(
        self, open_stream, consume_loop, reporter_cls, grant_check, mocker
    ):
        mocker.patch.object(
            principal_id_module, "principal_id", side_effect=asyncio.CancelledError()
        )

        with pytest.raises(asyncio.CancelledError):
            generator = await open_stream()
            await anext(generator)

    async def test_a_cancellation_while_naming_the_principal_takes_no_channel(
        self, open_stream, consume_loop, reporter_cls, grant_check, mocker
    ):
        mocker.patch.object(
            principal_id_module, "principal_id", side_effect=asyncio.CancelledError()
        )
        DurableQueueConsumer.connector.get_channel_direct.reset_mock()

        with pytest.raises(asyncio.CancelledError):
            generator = await open_stream()
            await anext(generator)

        DurableQueueConsumer.connector.get_channel_direct.assert_not_called()


#: The header the operator lists for forwarding, and the value the request
#: that opens the stream carries in it.
_FORWARDED_HEADER = "x-request-id"
_FORWARDED_VALUE = "request-7f3a"


@pytest.mark.asyncio
class TestTheGrantCheckCarriesTheServingContext:
    """
    The connect-time grant check is created inside the stream, so the
    permission-service calls it makes carry the forwarded headers and trace
    context of the request that opened the stream, as the stream's own calls
    do (PD9). The check is replaced with one that records the headers an
    Omniverse-bound call would send from inside it.
    """

    @pytest_asyncio.fixture(autouse=True)
    async def connect_rabbitmq(self, consumer):
        await consumer.connector.connect()

    @pytest.fixture(autouse=True)
    def permissions_on(self, mocker, authentication_enabled):
        authentication_enabled(True)
        mocker.patch.object(common_settings, "permissions_enabled", True)

    @pytest.fixture
    def grant_check_headers(self, mocker, forwarded_header_names):
        """The headers an Omniverse-bound call made by the check would send."""
        forwarded_header_names(_FORWARDED_HEADER)
        recorded = []

        async def _record(*_args):
            recorded.append(omniverse_call_headers())

        mocker.patch.object(
            durable_consume, "check_storage_grants", side_effect=_record
        )
        return recorded

    @pytest.fixture
    def opened_stream(self, open_stream, consume_loop, reporter_cls, grant_check_tasks):
        """
        Open a stream and take one message, inside ``serving`` (a context
        manager), let the grant check finish, and close the stream.
        """

        async def _open(serving):
            with serving:
                generator = await open_stream()
                await anext(generator)
            (task,) = grant_check_tasks()
            await asyncio.wait([task], timeout=_CANCEL_WAIT_SECONDS)
            await generator.aclose()

        return _open

    async def test_the_check_carries_the_forwarded_header(
        self, opened_stream, grant_check_headers
    ):
        await opened_stream(
            use_forwarded_headers({_FORWARDED_HEADER: _FORWARDED_VALUE})
        )

        [headers] = grant_check_headers
        assert headers[_FORWARDED_HEADER] == _FORWARDED_VALUE

    async def test_a_stream_opened_outside_a_request_forwards_nothing(
        self, opened_stream, grant_check_headers
    ):
        await opened_stream(contextlib.nullcontext())

        [headers] = grant_check_headers
        assert headers == {}

    async def test_the_check_continues_the_streams_trace(
        self, opened_stream, grant_check_headers, recorded_spans
    ):
        span_context = trace.get_tracer("test").start_as_current_span("serving")

        with span_context as span:
            await opened_stream(contextlib.nullcontext())
        trace_id = format(span.get_span_context().trace_id, "032x")

        [headers] = grant_check_headers
        assert headers["traceparent"].split("-")[1] == trace_id


@pytest.mark.asyncio
class TestDurableStreamsReportNothingWithPermissionsOff:
    @pytest_asyncio.fixture(autouse=True)
    async def connect_rabbitmq(self, consumer):
        await consumer.connector.connect()

    @pytest.fixture(autouse=True)
    def permissions_off(self, mocker):
        mocker.patch.object(common_settings, "permissions_enabled", False)

    async def test_on_denied_is_none(
        self, open_stream, consume_loop, reporter_cls, grant_check
    ):
        generator = await open_stream()
        await anext(generator)
        await generator.aclose()

        assert consume_loop.mock.call_args.kwargs["on_denied"] is None

    async def test_builds_no_reporter(
        self, open_stream, consume_loop, reporter_cls, grant_check
    ):
        generator = await open_stream()
        await anext(generator)
        await generator.aclose()

        reporter_cls.assert_not_called()

    async def test_starts_no_grant_check(
        self, open_stream, consume_loop, reporter_cls, grant_check
    ):
        generator = await open_stream()
        await anext(generator)
        await generator.aclose()

        grant_check.assert_not_called()

    async def test_creates_no_grant_check_task(
        self, open_stream, consume_loop, reporter_cls, grant_check, grant_check_tasks
    ):
        generator = await open_stream()
        await anext(generator)
        await generator.aclose()

        assert grant_check_tasks() == []

    async def test_does_not_resolve_the_principal(
        self, open_stream, consume_loop, reporter_cls, grant_check, mocker
    ):
        resolve = mocker.patch.object(principal_id_module, "principal_id")

        generator = await open_stream()
        await anext(generator)
        await generator.aclose()

        resolve.assert_not_called()
