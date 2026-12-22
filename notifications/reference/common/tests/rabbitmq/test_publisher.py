# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import datetime
import logging
from unittest.mock import AsyncMock, call

import aio_pika
import aiormq
import pytest
import pytest_asyncio

from notification_common.observability import tracing
from notification_common.rabbitmq import routing
from notification_common.rabbitmq.omni_event import OmniEvent
from notification_common.rabbitmq.publisher import (
    SuccessfulPublishingResult,
    FailedPublishingResult,
    Publisher,
)
from tests.conftest import span_strings

#: The values a publish must never put into a span or a log line.
SENTINEL_MESSAGE = "SENTINEL-MESSAGE"
SENTINEL_PRINCIPAL = "SENTINEL-PRINCIPAL"
SENTINEL_RESOURCE_ID = "/users/SENTINEL-NAME/x.usd"
SENTINELS = (SENTINEL_MESSAGE, SENTINEL_PRINCIPAL, "SENTINEL-NAME")
#: The text of an exception that publishing raises. It is built from parts so
#: that the test's own source line, which a traceback shows, does not hold it.
SENTINEL_EXCEPTION_TEXT = "SENTINEL" + "-EXC"
SENTINEL_EVENT_TYPE = "sentinel-test-event"
BODY_SIZE_KEY = "messaging.message.body.size"
PUBLISHER_LOGGER = "notification_common.rabbitmq.publisher"


def omni_event():
    return OmniEvent(
        "test-event-type",
        datetime.datetime.now(datetime.UTC).isoformat().replace("+00:00", "Z"),
        "test-resource-id",
        {"test": "message"},
    )


@pytest.fixture
def event():
    return omni_event()


@pytest.fixture
def sentinel_event():
    """An event whose message, principal and resource id are sentinels."""
    return OmniEvent(
        SENTINEL_EVENT_TYPE,
        datetime.datetime.now(datetime.UTC).isoformat().replace("+00:00", "Z"),
        SENTINEL_RESOURCE_ID,
        {"body": SENTINEL_MESSAGE},
        principal_identity=SENTINEL_PRINCIPAL,
    )


@pytest.fixture
def publisher():
    return Publisher()


@pytest.fixture
def mock_exchange():
    return AsyncMock()


@pytest.fixture
def mock_channel():
    return AsyncMock()


@pytest.fixture
def publisher_mocks(publisher, mock_channel, mock_exchange, mocker):
    """
    Make ``get_channel`` yield ``mock_channel`` and ``get_exchange`` return
    ``mock_exchange``.
    """
    channel_context = AsyncMock()
    channel_context.__aenter__ = AsyncMock(return_value=mock_channel)
    channel_context.__aexit__ = AsyncMock(return_value=None)
    mocker.patch.object(publisher, "get_channel", return_value=channel_context)
    mocker.patch.object(publisher, "get_exchange", return_value=mock_exchange)
    return {"channel_context": channel_context, "exchange": mock_exchange}


def published_bodies(exchange):
    """Return the body of every message published on ``exchange``, in order."""
    return [c.kwargs["message"].body for c in exchange.publish.call_args_list]


def published_span_events(spans):
    """Return the attributes of every ``event_published`` span event."""
    return [
        dict(event.attributes)
        for span in spans
        for event in span.events
        if event.name == "event_published"
    ]


def publisher_records(caplog, level):
    """Return the publisher's records at ``level``."""
    return [
        record
        for record in caplog.records
        if record.name == PUBLISHER_LOGGER and record.levelno == level
    ]


def assert_no_sentinel(spans, caplog):
    """Assert that no sentinel reached a span or a log record's message."""
    texts = span_strings(spans) + [r.getMessage() for r in caplog.records]
    assert [t for t in texts if any(s in t for s in SENTINELS)] == []


class _Unserializable:
    """A message value that JSON cannot encode and that renders as a sentinel."""

    def __repr__(self):
        return SENTINEL_MESSAGE

    def __str__(self):
        return SENTINEL_MESSAGE


@pytest_asyncio.fixture(autouse=True)
async def setup(publisher):
    await publisher.connect()
    yield


@pytest.fixture
def success_response(event):
    return SuccessfulPublishingResult(event=event)


@pytest.fixture
def failed_response(event):
    reason_msg = "Failed to publish event: ValueError - test-reason"
    return FailedPublishingResult(event=event, reason=reason_msg)


@pytest.mark.asyncio
class TestPublish:
    async def test_publishes_message(
        self, publisher, event, mock_channel, mocker, publisher_mocks
    ):
        message = aio_pika.Message(b"Test Message Value")
        mocker.patch.object(publisher, "_message", return_value=message)
        mocker.patch.object(routing, "routing_key", return_value="test-key")

        await publisher.publish(event)

        publisher_mocks["exchange"].publish.assert_called_once_with(
            message=message,
            routing_key="test-key",
            mandatory=False,
        )
        publisher.get_exchange.assert_called_once_with(mock_channel)

    async def test_returns_success_response(self, publisher, event, publisher_mocks):
        results = await publisher.publish(event)
        assert results.success is True

    async def test_returns_failed_response_if_error_raised(
        self, publisher, event, publisher_mocks
    ):
        publisher_mocks["exchange"].publish.side_effect = Exception()

        results = await publisher.publish(event)
        assert results.success is False

    async def test_returns_the_fixed_reason_when_the_broker_nacks_the_event(
        self, publisher, event, publisher_mocks
    ):
        nack = aiormq.exceptions.DeliveryError(None, aiormq.spec.Basic.Nack())
        publisher_mocks["exchange"].publish.side_effect = nack

        result = await publisher.publish(event)

        assert result.reason == (
            "Failed to publish event: the broker did not accept the event"
        )

    async def test_makes_routing_key_from_event_type_and_resource_id(
        self, publisher, event, mocker, publisher_mocks
    ):
        spy = mocker.spy(routing, "routing_key")
        await publisher.publish(event)

        spy.assert_called_once_with("test-event-type", "test-resource-id")

    class TestWhileClosing:
        async def test_returns_failure_if_closes_before_publish(self, event, publisher):
            publisher.closing = True
            results = await publisher.publish(event)
            assert results.success is False

        async def test_does_not_get_channel_when_closing(
            self, event, publisher, mocker
        ):
            publisher.closing = True
            spy = mocker.patch.object(publisher, "get_channel")

            await publisher.publish(event)

            spy.assert_not_called()

        async def test_does_not_publish_if_closes_during_channel_access(
            self, event, publisher, mock_exchange, mock_channel, mocker
        ):
            # Mock context manager that sets closing during execution
            async def mock_context():
                publisher.closing = True
                return mock_channel

            async_context_mock = AsyncMock()
            async_context_mock.__aenter__ = mock_context
            async_context_mock.__aexit__ = AsyncMock(return_value=None)
            mocker.patch.object(
                publisher, "get_channel", return_value=async_context_mock
            )
            mocker.patch.object(publisher, "get_exchange", return_value=mock_exchange)

            result = await publisher.publish(event)

            assert result.success is False
            mock_exchange.publish.assert_not_called()

    class TestTracing:
        async def test_creates_span_during_publish(self, publisher, event, mocker):
            spy_trace_operation = mocker.spy(tracing, "trace_operation")

            await publisher.publish(event)

            spy_trace_operation.assert_called_once_with("publish_event")

        async def test_does_not_add_span_event_when_publish_fails(
            self, publisher, event, mocker, publisher_mocks
        ):
            publisher_mocks["exchange"].publish.side_effect = Exception(
                "Publish failed"
            )
            spy_add_event = mocker.spy(tracing, "add_current_span_event")

            await publisher.publish(event)

            spy_add_event.assert_not_called()

    class TestTelemetry:
        """Tracing on, logs at DEBUG: what a publish puts into telemetry."""

        @pytest.fixture
        def publish(self, publisher, sentinel_event, publisher_mocks, sdk_spans):
            """Publish ``sentinel_event`` and return the finished spans."""

            async def _publish():
                await publisher.publish(sentinel_event)
                return sdk_spans.get_finished_spans()

            return _publish

        async def test_event_published_carries_type_and_body_size_only(
            self, publish, mock_exchange
        ):
            spans = await publish()

            (body,) = published_bodies(mock_exchange)
            assert published_span_events(spans) == [
                {"event_type": SENTINEL_EVENT_TYPE, BODY_SIZE_KEY: len(body)}
            ]

        async def test_no_sentinel_reaches_a_span_or_a_log_record(
            self, publish, debug_logs
        ):
            spans = await publish()

            assert_no_sentinel(spans, debug_logs)

        async def test_debug_line_names_the_event_type_and_body_size(
            self, publish, mock_exchange, debug_logs
        ):
            await publish()

            (body,) = published_bodies(mock_exchange)
            (record,) = publisher_records(debug_logs, logging.DEBUG)

            assert record.getMessage() == (
                f"Published an event of type {SENTINEL_EVENT_TYPE!r} "
                f"({len(body)} bytes)"
            )

    class TestWhenTheEventCannotBeSerialized:
        """
        A message that JSON cannot encode fails inside the ``publish_event``
        span. The ``TypeError`` names the value's type, never the value, which
        is why the publisher keeps its failure tracebacks.
        """

        @pytest.fixture(autouse=True)
        def unserializable(self, sentinel_event):
            sentinel_event.message = {"body": _Unserializable()}

        async def test_no_sentinel_reaches_the_logs(
            self, publisher, sentinel_event, publisher_mocks, debug_logs
        ):
            await publisher.publish(sentinel_event)

            assert SENTINEL_MESSAGE not in debug_logs.text

        async def test_no_sentinel_reaches_the_span_exception_event(
            self, publisher, sentinel_event, publisher_mocks, sdk_spans
        ):
            await publisher.publish(sentinel_event)

            (span,) = sdk_spans.get_finished_spans()
            (exception_event,) = span.events

            assert not any(
                SENTINEL_MESSAGE in str(value)
                for value in exception_event.attributes.values()
            )


@pytest.mark.asyncio
class TestBatchPublish:
    async def test_returns_empty_list_for_empty_events(self, publisher):
        results = await publisher.batch_publish([])
        assert results == []

    async def test_returns_list_of_results(self, publisher, event, publisher_mocks):
        results = await publisher.batch_publish([event, event])

        assert len(results) == 2
        assert all(result.success for result in results)
        assert all(result.event == event for result in results)

    async def test_publishes_all_events_in_order(
        self, publisher, event, mock_channel, mocker, publisher_mocks
    ):
        message = aio_pika.Message(b"Test Message Value")
        mocker.patch.object(publisher, "_message", return_value=message)
        mocker.patch.object(routing, "routing_key", return_value="test-key")

        other_event = omni_event()
        await publisher.batch_publish([event, other_event])

        # Verify all events were published in order
        assert publisher_mocks["exchange"].publish.call_count == 2
        publisher_mocks["exchange"].publish.assert_has_calls(
            [
                call(message=message, routing_key="test-key", mandatory=False),
                call(message=message, routing_key="test-key", mandatory=False),
            ]
        )

    async def test_continues_processing_after_individual_event_failure(
        self, publisher, event, publisher_mocks
    ):
        # Make the first publish fail, second succeed
        publisher_mocks["exchange"].publish.side_effect = [
            Exception("First event failed"),
            None,  # Second event succeeds
        ]

        results = await publisher.batch_publish([event, event])

        assert len(results) == 2
        assert results[0].success is False
        assert results[1].success is True
        assert "First event failed" in results[0].reason

    async def test_returns_all_failed_results_when_channel_access_fails(
        self, publisher, event, mocker
    ):
        mocker.patch.object(
            publisher, "get_channel", side_effect=Exception("Channel failed")
        )

        results = await publisher.batch_publish([event, event])

        assert len(results) == 2
        assert all(not result.success for result in results)
        assert all("Channel failed" in result.reason for result in results)

    async def test_fails_every_event_after_the_channel_closes(
        self, publisher, event, publisher_mocks, exchange_publish_closed_error
    ):
        # aio-pika raises the same error on every publish once the channel is
        # closed; the batch keeps publishing on it.
        publisher_mocks["exchange"].publish.side_effect = [
            None,
            exchange_publish_closed_error,
            exchange_publish_closed_error,
        ]

        results = await publisher.batch_publish([event, event, event])

        assert [result.reason for result in results] == [
            None,
            "Failed to publish event: the channel was closed",
            "Failed to publish event: the channel was closed",
        ]

    class TestTelemetry:
        """Tracing on, logs at DEBUG: what a batch publish puts into telemetry."""

        BATCH_SIZE = 3

        @pytest.fixture
        def publish(self, publisher, sentinel_event, publisher_mocks, sdk_spans):
            """Batch-publish ``BATCH_SIZE`` sentinel events; return the spans."""

            async def _publish():
                await publisher.batch_publish([sentinel_event] * self.BATCH_SIZE)
                return sdk_spans.get_finished_spans()

            return _publish

        async def test_each_event_published_carries_type_and_body_size_only(
            self, publish, mock_exchange
        ):
            spans = await publish()

            expected = [
                {"event_type": SENTINEL_EVENT_TYPE, BODY_SIZE_KEY: len(body)}
                for body in published_bodies(mock_exchange)
            ]
            assert published_span_events(spans) == expected

        async def test_publishes_one_span_event_per_event(self, publish):
            spans = await publish()

            assert len(published_span_events(spans)) == self.BATCH_SIZE

        async def test_no_sentinel_reaches_a_span_or_a_log_record(
            self, publish, debug_logs
        ):
            spans = await publish()

            assert_no_sentinel(spans, debug_logs)

        async def test_debug_lines_name_the_event_type_and_body_size(
            self, publish, mock_exchange, debug_logs
        ):
            await publish()

            expected = [
                f"Published an event of type {SENTINEL_EVENT_TYPE!r} "
                f"({len(body)} bytes)"
                for body in published_bodies(mock_exchange)
            ]

            messages = [
                r.getMessage() for r in publisher_records(debug_logs, logging.DEBUG)
            ]

            assert messages == expected

    class TestWhenTheChannelFails:
        BATCH_SIZE = 2

        @pytest.fixture
        def channel_error(self, request):
            """
            Return the error that ``get_channel`` raises: a RuntimeError with the
            sentinel text, or, where a test parametrizes this fixture with a
            fixture name, the error that fixture returns.
            """
            fixture_name = getattr(request, "param", None)
            if fixture_name is None:
                return RuntimeError(SENTINEL_EXCEPTION_TEXT)
            return request.getfixturevalue(fixture_name)

        @pytest.fixture
        def publish(self, publisher, sentinel_event, mocker, channel_error):
            """Batch-publish ``BATCH_SIZE`` events with no channel to be had."""
            mocker.patch.object(publisher, "get_channel", side_effect=channel_error)
            return lambda: publisher.batch_publish([sentinel_event] * self.BATCH_SIZE)

        async def test_error_record_names_the_class_and_count_only(
            self, publish, debug_logs
        ):
            await publish()

            (record,) = publisher_records(debug_logs, logging.ERROR)

            assert record.getMessage() == (
                f"Failed to get a channel for a batch publish of {self.BATCH_SIZE} "
                "events: RuntimeError"
            )

        async def test_error_record_carries_the_traceback(self, publish, debug_logs):
            await publish()

            (record,) = publisher_records(debug_logs, logging.ERROR)
            assert isinstance(record.exc_info[1], RuntimeError)

        async def test_reasons_keep_the_exception_text(self, publish):
            results = await publish()

            assert all(SENTINEL_EXCEPTION_TEXT in r.reason for r in results)

        @pytest.mark.parametrize(
            "channel_error, detail",
            [
                ("connection_closed_error", "the connection was closed"),
                ("connect_failed_error", "the connection to the broker failed"),
            ],
            indirect=["channel_error"],
            ids=["connection-closed", "connect-failed"],
        )
        async def test_a_failed_connection_gives_every_event_the_fixed_reason(
            self, publish, detail
        ):
            results = await publish()

            assert [r.reason for r in results] == [
                f"Failed to get channel for batch publish: {detail}"
            ] * self.BATCH_SIZE


@pytest.mark.asyncio
class TestWhenAnEventFailsToPublish:
    """
    ``publish`` and ``batch_publish`` log one event's failure the same way:
    the class and the event type only, with the traceback, while the result's
    ``reason`` keeps the exception's text for the caller. (Where that text would
    carry an object repr or the broker's address, the reason is a fixed message
    instead; ``test_publish_failure`` covers those.)
    """

    @pytest.fixture(autouse=True)
    def publish_raises(self, mock_exchange, publisher_mocks):
        mock_exchange.publish.side_effect = RuntimeError(SENTINEL_EXCEPTION_TEXT)

    @pytest.fixture(params=["publish", "batch_publish"])
    def publish_one(self, request, publisher, sentinel_event):
        """Publish ``sentinel_event`` alone, and return its one result."""

        async def _publish():
            if request.param == "publish":
                return await publisher.publish(sentinel_event)
            (result,) = await publisher.batch_publish([sentinel_event])
            return result

        return _publish

    async def test_error_record_names_the_class_and_event_type_only(
        self, publish_one, debug_logs
    ):
        await publish_one()

        (record,) = publisher_records(debug_logs, logging.ERROR)
        assert record.getMessage() == (
            f"Failed to publish an event of type {SENTINEL_EVENT_TYPE!r}: "
            "RuntimeError"
        )

    async def test_error_record_carries_the_traceback(self, publish_one, debug_logs):
        await publish_one()

        (record,) = publisher_records(debug_logs, logging.ERROR)
        assert isinstance(record.exc_info[1], RuntimeError)

    async def test_reason_keeps_the_exception_text(self, publish_one):
        result = await publish_one()

        assert result.reason == (
            f"Failed to publish event: RuntimeError - {SENTINEL_EXCEPTION_TEXT}"
        )


class TestMessage:
    def test_uses_encoded_event_to_create_message(self, event, freezer, mocker):
        freezer.move_to(datetime.datetime.now())
        spy = mocker.spy(aio_pika, "Message")
        Publisher._message(event)
        spy.assert_called_once_with(
            event.encoded_for_publish(),
            delivery_mode=aio_pika.DeliveryMode.NOT_PERSISTENT,
        )

    def test_publishes_the_event_non_persistent(self, event):
        message = Publisher._message(event)

        assert message.delivery_mode == aio_pika.DeliveryMode.NOT_PERSISTENT

    def test_returns_api_pika_message_object(self, publisher, event, mocker):
        mocker.patch.object(aio_pika, "Message", return_value="Test Message Value")
        assert publisher._message(event) == "Test Message Value"
