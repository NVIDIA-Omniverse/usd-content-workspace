# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
from types import SimpleNamespace
from unittest.mock import call

import pytest
import pytest_asyncio
from notification_common.config.common_settings import common_settings
from nvidia.omniverse.notifications.consumer.v1beta.event_consumer_pb2 import (
    ConsumeDurableEventsResponse,
    ConsumeNonDurableEventsResponse,
    Event,
    ManageDeadLetteredEventsResponse,
)
from opentelemetry import trace
from opentelemetry.trace import StatusCode

from app.grpc.grpc_helpers import convert_to_event_proto

# noinspection PyProtectedMember
from app.lib.observability.tracing import (
    trace_sse_event_stream,
    trace_grpc_event_stream,
    _grpc_event_attributes,
    _published_event_type,
    _sse_event_attributes,
    _trace_message_stream,
)
from tests.fixtures.exception_text import SENTINEL_EXCEPTION_TEXT
from tests.fixtures.reconnect_token import RECONNECT_TOKEN
from tests.fixtures.span_events import streamed_event_attributes


@pytest.fixture
def mock_trace_message_stream(mocker):
    return mocker.patch("app.lib.observability.tracing._trace_message_stream")


@pytest.fixture
def sample_async_func():
    async def test_func():
        pass

    return test_func


@pytest.fixture
def sample_attributes():
    return {"key1": "value1", "key2": 123}


class AnyCallable:
    def __eq__(self, other):
        return callable(other)


class TestSseEventStreamDecorator:

    def test_calls_trace_message_stream_with_correct_args(
        self, mock_trace_message_stream, sample_async_func, sample_attributes
    ):
        decorator = trace_sse_event_stream(
            stream_name="custom_name", attributes=sample_attributes
        )
        decorator(sample_async_func)

        mock_trace_message_stream.assert_called_once_with(
            sample_async_func, "custom_name", sample_attributes, AnyCallable()
        )

    def test_decorator_uses_function_name_if_no_stream_name_provided(
        self, mock_trace_message_stream, sample_async_func
    ):
        decorator = trace_sse_event_stream()
        decorator(sample_async_func)

        mock_trace_message_stream.assert_called_once_with(
            sample_async_func, "test_func_stream", None, AnyCallable()
        )


class TestGrpcEventStreamDecorator:

    def test_calls_trace_message_stream_with_correct_args(
        self, mock_trace_message_stream, sample_async_func, sample_attributes
    ):
        decorator = trace_grpc_event_stream(
            stream_name="custom_name", attributes=sample_attributes
        )
        decorator(sample_async_func)

        mock_trace_message_stream.assert_called_once_with(
            sample_async_func, "custom_name", sample_attributes, AnyCallable()
        )

    def test_uses_function_name_if_no_stream_name_provided(
        self, mock_trace_message_stream, sample_async_func
    ):
        decorator = trace_grpc_event_stream()
        decorator(sample_async_func)

        mock_trace_message_stream.assert_called_once_with(
            sample_async_func, "grpc.test_func", None, AnyCallable()
        )


class TestTraceMessageStream:
    @pytest.fixture
    def event_handler(self):
        return lambda x: {"content": str(x)}

    @pytest.fixture
    def make_generator(self):
        def _make_generator(items):
            async def gen():
                for item in items:
                    yield item

            return gen

        return _make_generator

    @pytest.fixture
    def wrap_stream(self):
        def _wrap_stream(
            generator, stream_name="test_stream", attributes=None, event_handler=None
        ):
            return _trace_message_stream(
                generator, stream_name, attributes, event_handler
            )

        return _wrap_stream

    async def collect_results(self, async_gen):
        results = []

        async for item in async_gen():
            results.append(item)

        return results

    @pytest.fixture
    def setup_span_context(self, mock_tracer, mock_span):
        mock_tracer.start_as_current_span.return_value.__enter__.return_value = (
            mock_span
        )
        mock_tracer.start_as_current_span.return_value.__exit__.return_value = None

        return mock_span

    @pytest.mark.asyncio
    async def test_no_tracing_when_telemetry_disabled(
        self, mock_tracer, make_generator, event_handler, wrap_stream, mocker
    ):
        mocker.patch.object(common_settings, "tracing_enabled", False)

        generator = make_generator(["item1", "item2"])
        wrapped_func = wrap_stream(generator, event_handler=event_handler)

        results = await self.collect_results(wrapped_func)

        assert results == ["item1", "item2"]

        mock_tracer.start_as_current_span.assert_not_called()

    @pytest.mark.asyncio
    async def test_tracer_initialized_with_service_name(
        self,
        mock_telemetry_enabled,
        mock_tracer,
        make_generator,
        event_handler,
        wrap_stream,
    ):
        generator = make_generator(["item1"])
        wrapped_func = wrap_stream(generator, event_handler=event_handler)

        async for _ in wrapped_func():
            pass

        trace.get_tracer.assert_called_once_with("event-consumer-service")

    @pytest.mark.asyncio
    async def test_telemetry_enabled_creates_span(
        self,
        mock_telemetry_enabled,
        mock_tracer,
        setup_span_context,
        make_generator,
        event_handler,
        wrap_stream,
    ):
        generator = make_generator(["item1"])
        wrapped_func = wrap_stream(generator, event_handler=event_handler)

        async for _ in wrapped_func():
            pass

        mock_tracer.start_as_current_span.assert_called_once_with(
            "test_stream", record_exception=False, set_status_on_exception=False
        )

    @pytest.mark.asyncio
    async def test_span_attributes_are_set(
        self,
        mock_telemetry_enabled,
        mock_tracer,
        setup_span_context,
        sample_attributes,
        make_generator,
        event_handler,
        wrap_stream,
    ):
        generator = make_generator(["item1"])
        wrapped_func = wrap_stream(
            generator, attributes=sample_attributes, event_handler=event_handler
        )

        async for _ in wrapped_func():
            pass

        expected_calls = [
            call("key1", "value1"),
            call("key2", "123"),
        ]

        setup_span_context.set_attribute.assert_has_calls(expected_calls)

    @pytest.mark.asyncio
    async def test_message_events_are_added(
        self,
        mock_telemetry_enabled,
        mock_tracer,
        setup_span_context,
        make_generator,
        event_handler,
        wrap_stream,
    ):
        generator = make_generator(["item1", "item2"])
        wrapped_func = wrap_stream(generator, event_handler=event_handler)

        async for _ in wrapped_func():
            pass

        expected_event_calls = [
            call("message_streamed", {"content": "item1"}),
            call("message_streamed", {"content": "item2"}),
        ]

        setup_span_context.add_event.assert_has_calls(expected_event_calls)

    @pytest.mark.asyncio
    async def test_count_is_tracked(
        self,
        mock_telemetry_enabled,
        mock_tracer,
        setup_span_context,
        make_generator,
        event_handler,
        wrap_stream,
    ):
        generator = make_generator(["item1", "item2"])
        wrapped_func = wrap_stream(generator, event_handler=event_handler)

        async for _ in wrapped_func():
            pass

        setup_span_context.set_attribute.assert_any_call("message_count", 2)

    @pytest.mark.asyncio
    async def test_reraises_the_stream_exception(
        self,
        mock_telemetry_enabled,
        mock_tracer,
        setup_span_context,
        make_generator,
        event_handler,
        wrap_stream,
    ):
        async def gen():
            yield "item1"
            raise ValueError("Test error")

        wrapped_func = wrap_stream(gen, event_handler=event_handler)

        with pytest.raises(ValueError, match="Test error"):
            async for _ in wrapped_func():
                pass


@pytest.mark.asyncio
class TestTraceMessageStreamFailure:
    """
    A stream that raises records the failure on its span, recorded with the
    OTel SDK, by the exception's class and frames, never its text.
    """

    @pytest_asyncio.fixture
    async def failed_span(self, recorded_spans):
        @trace_sse_event_stream(stream_name="failing_stream")
        async def frames():
            yield _event_frame(json.dumps({"event_type": "omni.before"}))
            raise ValueError(SENTINEL_EXCEPTION_TEXT)

        with pytest.raises(ValueError):
            [_ async for _ in frames()]

        [span] = recorded_spans.get_finished_spans()
        return span

    @staticmethod
    def _exception_events(span):
        return [event for event in span.events if event.name == "exception"]

    async def test_records_exactly_one_exception_event(self, failed_span):
        assert len(self._exception_events(failed_span)) == 1

    async def test_the_exception_event_names_the_class(self, failed_span):
        [event] = self._exception_events(failed_span)

        assert event.attributes["exception.message"] == "ValueError"

    async def test_the_exception_event_keeps_the_frames(self, failed_span):
        [event] = self._exception_events(failed_span)

        assert "in frames" in event.attributes["exception.stacktrace"]

    async def test_the_exception_event_holds_no_exception_text(self, failed_span):
        [event] = self._exception_events(failed_span)

        assert not any(
            SENTINEL_EXCEPTION_TEXT in str(value) for value in event.attributes.values()
        )

    async def test_the_span_status_is_error(self, failed_span):
        assert failed_span.status.status_code == StatusCode.ERROR

    async def test_the_span_status_holds_no_exception_text(self, failed_span):
        assert SENTINEL_EXCEPTION_TEXT not in failed_span.status.description

    async def test_the_span_status_names_the_class(self, failed_span):
        assert failed_span.status.description == "ValueError"

    async def test_the_message_count_is_still_set(self, failed_span):
        assert failed_span.attributes["message_count"] == 1


#: SSE ``data`` nested deeper than the JSON parser recurses: parsing it raises
#: RecursionError, not a JSON decode error. The published type is at the top
#: level, so a reader that recursed far enough would find it.
DEEPLY_NESTED_DATA = (
    '{"event_type": "omni.deep", "body": ' + "[" * 100_000 + "]" * 100_000 + "}"
)


def _event_frame(data: str) -> dict:
    """An SSE ``event`` frame carrying ``data``, as the stream yields it."""
    return {"event": "event", "data": data}


class TestSseEventAttributes:
    """
    The span-event attributes of one SSE frame: its kind, the published type
    of the event it carries, and the byte size of its data. Nothing else from
    the frame, and never a raise.
    """

    def test_an_event_frame_reports_kind_type_and_size(self):
        data = json.dumps({"event_type": "omni.t", "message": {"k": "body"}})

        assert _sse_event_attributes(_event_frame(data)) == {
            "sse_event": "event",
            "event_type": "omni.t",
            "data_bytes": len(data),
        }

    def test_a_connected_frame_reports_kind_and_size_only(self):
        # Its id and data hold the reconnect token; neither is read.
        data = json.dumps({"message": "ok", "reconnect_token": RECONNECT_TOKEN})
        frame = {"event": "connected", "data": data, "id": RECONNECT_TOKEN}

        assert _sse_event_attributes(frame) == {
            "sse_event": "connected",
            "data_bytes": len(data),
        }

    def test_an_error_frame_reports_no_published_type(self):
        data = json.dumps({"event_type": "not-an-event"})

        assert "event_type" not in _sse_event_attributes(
            {"event": "error", "data": data}
        )

    def test_the_size_counts_utf8_bytes(self):
        data = json.dumps({"event_type": "omni.t", "note": "é"}, ensure_ascii=False)

        assert _sse_event_attributes(_event_frame(data))["data_bytes"] == len(
            data.encode("utf-8")
        )

    def test_unparseable_data_reports_kind_and_size(self):
        assert _sse_event_attributes(_event_frame("not json")) == {
            "sse_event": "event",
            "data_bytes": len("not json"),
        }

    def test_deeply_nested_data_reports_kind_and_size(self):
        # The parser raises RecursionError, which must not end the stream.
        assert _sse_event_attributes(_event_frame(DEEPLY_NESTED_DATA)) == {
            "sse_event": "event",
            "data_bytes": len(DEEPLY_NESTED_DATA),
        }

    def test_non_string_data_reports_the_kind_only(self):
        assert _sse_event_attributes({"event": "event", "data": {"a": 1}}) == {
            "sse_event": "event"
        }

    def test_a_frame_with_no_string_kind_reports_no_kind(self):
        assert "sse_event" not in _sse_event_attributes({"event": 7, "data": "x"})

    def test_a_frame_that_is_not_a_mapping_reports_nothing(self):
        assert _sse_event_attributes("a frame") == {}


class TestPublishedEventType:
    """The ``event_type`` of an SSE frame's JSON data, or None; never raises."""

    def test_reads_the_published_type(self):
        assert _published_event_type(json.dumps({"event_type": "omni.t"})) == "omni.t"

    @pytest.mark.parametrize(
        "data",
        [
            pytest.param("not json", id="not-json"),
            pytest.param("[1, 2]", id="not-an-object"),
            pytest.param(json.dumps({"other": 1}), id="no-type"),
            pytest.param(json.dumps({"event_type": 7}), id="non-string-type"),
        ],
    )
    def test_is_none_when_there_is_no_readable_type(self, data):
        assert _published_event_type(data) is None

    def test_is_none_for_data_nested_past_the_recursion_limit(self):
        assert _published_event_type(DEEPLY_NESTED_DATA) is None


def _event_proto(event_type: str) -> Event:
    return convert_to_event_proto(
        {"event_type": event_type, "principal_identity": "p", "message": {"k": "v"}}
    )


class _UnreadableEvents:
    """A response whose ``events`` field raises when it is read."""

    @property
    def events(self):
        raise RuntimeError("unreadable")

    def ByteSize(self) -> int:
        return 5


class TestGrpcEventAttributes:
    """
    The span-event attributes of one gRPC stream response: its event count,
    their published types, and its serialized size. Nothing else from the
    response, and never a raise.
    """

    @pytest.fixture
    def response(self):
        response = ConsumeDurableEventsResponse()
        response.events.extend([_event_proto("omni.a"), _event_proto("omni.b")])
        return response

    def test_reports_the_event_count(self, response):
        assert _grpc_event_attributes(response)["event_count"] == 2

    def test_reports_each_published_type_in_order(self, response):
        assert _grpc_event_attributes(response)["event_types"] == ["omni.a", "omni.b"]

    def test_reports_the_serialized_size(self, response):
        assert _grpc_event_attributes(response)["response_bytes"] == (
            response.ByteSize()
        )

    def test_reports_nothing_else(self, response):
        assert set(_grpc_event_attributes(response)) == {
            "event_count",
            "event_types",
            "response_bytes",
        }

    def test_an_empty_response_reports_a_zero_count_and_no_types(self):
        assert _grpc_event_attributes(ConsumeDurableEventsResponse()) == {
            "event_count": 0,
            "response_bytes": 0,
        }

    def test_a_response_with_no_events_field_reports_a_zero_count(self):
        # A dead-letter browse response carries one dead-lettered event, not
        # an ``events`` field.
        attributes = _grpc_event_attributes(ManageDeadLetteredEventsResponse())

        assert attributes["event_count"] == 0

    def test_a_response_carrying_a_reconnect_token_reports_its_size_only(self):
        response = ConsumeNonDurableEventsResponse(reconnect_token=RECONNECT_TOKEN)

        assert _grpc_event_attributes(response) == {
            "event_count": 0,
            "response_bytes": response.ByteSize(),
        }

    def test_unreadable_events_report_the_size_only(self):
        assert _grpc_event_attributes(_UnreadableEvents()) == {"response_bytes": 5}

    def test_events_without_a_type_report_the_count_only(self):
        response = SimpleNamespace(events=[object()], ByteSize=lambda: 3)

        assert _grpc_event_attributes(response) == {
            "event_count": 1,
            "response_bytes": 3,
        }

    def test_a_response_with_no_size_reports_the_count(self):
        assert _grpc_event_attributes(SimpleNamespace(events=[])) == {"event_count": 0}


@pytest.mark.asyncio
class TestTraceSseEventStreamWithAnUnreadableFrame:
    """A frame the reader cannot parse is still streamed, and so is the next."""

    @pytest.fixture
    def stream(self):
        @trace_sse_event_stream(stream_name="test_stream")
        async def frames():
            yield _event_frame(DEEPLY_NESTED_DATA)
            yield _event_frame(json.dumps({"event_type": "omni.next"}))

        return frames

    async def test_every_frame_is_streamed(self, recorded_spans, stream):
        frames = [frame async for frame in stream()]

        assert len(frames) == 2

    async def test_each_frame_adds_its_span_event(self, recorded_spans, stream):
        [_ async for _ in stream()]

        event_types = [
            e.get("event_type") for e in streamed_event_attributes(recorded_spans)
        ]
        assert event_types == [None, "omni.next"]
