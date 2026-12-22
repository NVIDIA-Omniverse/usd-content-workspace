# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Tests for TracingMiddleware.

The middleware runs for real against an SDK tracer and meter provider (the
``telemetry`` fixture). It is driven either through a ``create_app``
application and ``TestClient``, or directly as an ASGI application where a test
needs to control the client side of a streamed response.
"""

import asyncio

import pytest
import pytest_asyncio
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.testclient import TestClient
from opentelemetry import trace
from opentelemetry.semconv.attributes.error_attributes import ERROR_TYPE
from opentelemetry.semconv.attributes.http_attributes import (
    HTTP_REQUEST_METHOD,
    HTTP_RESPONSE_STATUS_CODE,
    HTTP_ROUTE,
)
from opentelemetry.trace import SpanKind, StatusCode
from starlette.requests import ClientDisconnect

from notification_common.auth import principal_id
from notification_common.auth.principal_source import PrincipalSource
from notification_common.config import metadata
from notification_common.observability.stream_duration import (
    STREAM_DURATION_BUCKETS_S,
)
from notification_common.rest import route_matching
from notification_common.rest.middleware import tracing_middleware
from notification_common.rest.middleware.tracing_middleware import (
    _DURATION_BUCKETS_S,
    HTTP_SERVER_STREAM_DURATION,
    TracingMiddleware,
)
from tests.rest.conftest import (
    EVENT_TEMPLATE,
    RESOURCE_PATH,
    SSE_MEDIA_TYPE,
    SSE_PATH,
    UNAVAILABLE_PATH,
)

REQUEST_DURATION = "http.server.request.duration"
STREAM_DURATION = HTTP_SERVER_STREAM_DURATION

# The literal project name from pyproject.toml. A test that must tell the
# project name apart from the telemetry service-name override compares against
# this rather than project_name(), which would follow such an override too.
PROJECT_NAME = "notification-common"

EVENT_ID = "abc"

DEFAULT_EXCLUDED_PATHS = [
    "/api/v1/health",
    "/api/v1beta/health",
    "/docs",
    "/openapi.json",
    "/redoc",
]

# A W3C traceparent from the trace-context specification's own example.
INBOUND_TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"
INBOUND_SPAN_ID = "00f067aa0ba902b7"
TRACEPARENT = f"00-{INBOUND_TRACE_ID}-{INBOUND_SPAN_ID}-01"

# Upper bound for each step of a directly driven streamed response.
STEP_TIMEOUT_S = 5

# The text of an exception a streamed body raises, which no span may carry.
SENTINEL = "-".join(["LEAKED", "STREAM", "TEXT"])
FAILING_STREAM_PATH = "/failing-stream"


class _Clock:
    """A settable stand-in for the wall clock the middleware reads."""

    def __init__(self):
        self.now_ns = 1_700_000_000 * 10**9

    def time_ns(self):
        return self.now_ns

    def advance(self, seconds):
        self.now_ns += int(seconds * 10**9)


@pytest.fixture
def clock(mocker):
    """Replace the middleware's ``time`` module with a clock the test moves."""
    fake_clock = _Clock()
    fake_time = mocker.patch.object(tracing_middleware, "time")
    fake_time.time_ns.side_effect = fake_clock.time_ns
    return fake_clock


class _Peer:
    """
    The client side of one directly driven ASGI request.

    ``receive`` answers the request body once, then blocks until
    ``disconnect`` is set and reports a disconnect. ``send`` records every
    message and sets ``first_chunk`` once a non-empty body chunk arrives.
    """

    def __init__(self):
        self.sent = []
        self.first_chunk = asyncio.Event()
        self.disconnect = asyncio.Event()
        self._request_received = False

    async def receive(self):
        if not self._request_received:
            self._request_received = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await self.disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(self, message):
        self.sent.append(message)
        if message["type"] == "http.response.body" and message.get("body"):
            self.first_chunk.set()


class _PeerThatDrops(_Peer):
    """A client whose connection fails on the second body chunk, as uvicorn's
    send raises an OSError (ClientDisconnected) once the client has gone."""

    async def send(self, message):
        if message["type"] == "http.response.body" and self.first_chunk.is_set():
            raise OSError("client went away")
        await super().send(message)


@pytest.fixture
def peer():
    return _Peer()


@pytest.fixture
def middleware(telemetry):
    """Build a TracingMiddleware around an ASGI app, under telemetry."""

    def _build(app, excluded_paths=None):
        return TracingMiddleware(app, excluded_paths=excluded_paths)

    return _build


def http_scope(path="/stream", method="GET", headers=(), spec_version=None):
    """Build the ASGI scope of an HTTP request that carries no app."""
    asgi = {"version": "3.0"}
    if spec_version is not None:
        asgi["spec_version"] = spec_version
    return {
        "type": "http",
        "asgi": asgi,
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "server": ("testserver", 80),
        "client": ("127.0.0.1", 50000),
        "root_path": "",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": list(headers),
    }


def streaming_response(release, media_type=SSE_MEDIA_TYPE):
    """A streamed response that sends one chunk, waits for ``release``, then
    sends a second chunk and ends."""

    async def body():
        yield b"data: one\n\n"
        await release.wait()
        yield b"data: two\n\n"

    return StreamingResponse(body(), media_type=media_type)


def recorded(telemetry):
    """Count the duration points recorded in each REST histogram."""
    return {
        name: sum(point.count for point in telemetry.points(name))
        for name in (REQUEST_DURATION, STREAM_DURATION)
    }


def observed(telemetry):
    """Count the spans, and the duration points in both REST histograms."""
    return len(telemetry.spans()), sum(recorded(telemetry).values())


def stream_ending(telemetry):
    """Summarize how a streamed request ended, in span and metrics."""
    span = telemetry.span()
    return {
        "span status": span.status.status_code,
        "span error.type": span.attributes.get(ERROR_TYPE),
        "span events": [event.name for event in span.events],
        "stream points (count, error.type)": [
            (point.count, point.attributes.get(ERROR_TYPE))
            for point in telemetry.points(STREAM_DURATION)
        ],
        "request points": telemetry.points(REQUEST_DURATION),
    }


# A server-sent-event response that ended without an error.
CLEAN_STREAM_ENDING = {
    "span status": StatusCode.UNSET,
    "span error.type": None,
    "span events": [],
    "stream points (count, error.type)": [(1, None)],
    "request points": [],
}


@pytest.fixture
def client(make_rest_app):
    """A client for an auth-free create_app application."""
    return TestClient(make_rest_app())


@pytest.fixture
def authenticated(mocker):
    """Resolve every bearer token to a principal, and return the headers of an
    authenticated request."""
    mocker.patch.object(
        principal_id, "principal_id", autospec=True, return_value="principal"
    )
    return {"Authorization": "Bearer token"}


@pytest.fixture
def service_name_override(mocker):
    """Set the telemetry service-name override that metadata reads."""
    mocker.patch.object(metadata.common_settings, "service_name", "svc-override")


class TestInit:
    def test_meter_scope_is_the_project_name_despite_a_service_name(
        self, telemetry, service_name_override
    ):
        TracingMiddleware(None)

        telemetry.get_meter.assert_called_once_with(PROJECT_NAME)


class TestStartSpan:
    def test_tracer_scope_is_the_project_name_despite_a_service_name(
        self, client, telemetry, service_name_override
    ):
        client.get(RESOURCE_PATH)

        telemetry.get_tracer.assert_called_once_with(PROJECT_NAME)


class TestCall:
    class TestTraceContext:
        def test_span_joins_the_inbound_trace(self, client, telemetry):
            client.get(RESOURCE_PATH, headers={"traceparent": TRACEPARENT})

            span = telemetry.span()
            assert (span.context.trace_id, span.parent.span_id, span.kind) == (
                int(INBOUND_TRACE_ID, 16),
                int(INBOUND_SPAN_ID, 16),
                SpanKind.SERVER,
            )

        def test_span_without_traceparent_has_no_parent(self, client, telemetry):
            client.get(RESOURCE_PATH)

            assert telemetry.span().parent is None

        @pytest.mark.asyncio
        async def test_span_is_current_inside_the_application(
            self, middleware, peer, telemetry
        ):
            seen = []

            async def app(scope, receive, send):
                seen.append(trace.get_current_span().get_span_context().span_id)
                await JSONResponse({})(scope, receive, send)

            await middleware(app)(http_scope(), peer.receive, peer.send)

            assert seen == [telemetry.span().context.span_id]

    class TestStreamedBody:
        @pytest.mark.asyncio
        async def test_span_stays_open_until_the_body_ends(
            self, middleware, peer, telemetry
        ):
            release = asyncio.Event()
            app = middleware(streaming_response(release))

            task = asyncio.create_task(app(http_scope(), peer.receive, peer.send))
            await asyncio.wait_for(peer.first_chunk.wait(), STEP_TIMEOUT_S)
            spans_while_streaming = len(telemetry.spans())
            release.set()
            await asyncio.wait_for(task, STEP_TIMEOUT_S)

            assert (spans_while_streaming, len(telemetry.spans())) == (0, 1)

        @pytest.mark.asyncio
        async def test_disconnect_reported_by_receive_is_not_an_error(
            self, middleware, peer, telemetry
        ):
            app = middleware(streaming_response(asyncio.Event()))

            task = asyncio.create_task(app(http_scope(), peer.receive, peer.send))
            await asyncio.wait_for(peer.first_chunk.wait(), STEP_TIMEOUT_S)
            peer.disconnect.set()
            await asyncio.wait_for(task, STEP_TIMEOUT_S)

            assert stream_ending(telemetry) == CLEAN_STREAM_ENDING

        @pytest.mark.asyncio
        async def test_disconnect_raised_by_send_is_not_an_error(
            self, middleware, telemetry
        ):
            released = asyncio.Event()
            released.set()
            dropping_peer = _PeerThatDrops()
            app = middleware(streaming_response(released))

            with pytest.raises(ClientDisconnect):
                await app(
                    http_scope(spec_version="2.4"),
                    dropping_peer.receive,
                    dropping_peer.send,
                )

            assert stream_ending(telemetry) == CLEAN_STREAM_ENDING

        @pytest.mark.asyncio
        async def test_cancellation_is_not_an_error(self, middleware, peer, telemetry):
            app = middleware(streaming_response(asyncio.Event()))

            task = asyncio.create_task(
                app(http_scope(spec_version="2.4"), peer.receive, peer.send)
            )
            await asyncio.wait_for(peer.first_chunk.wait(), STEP_TIMEOUT_S)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

            assert stream_ending(telemetry) == CLEAN_STREAM_ENDING

    class TestDurationEnd:
        @staticmethod
        def app_that_ends_then_lingers(clock, final_message):
            """An app that answers after 2 s, then keeps running for 5 s."""

            async def app(scope, receive, send):
                await send({"type": "http.response.start", "status": 200})
                clock.advance(2)
                await send(final_message)
                clock.advance(5)

            return app

        @pytest.mark.asyncio
        @pytest.mark.parametrize(
            "final_message",
            [
                {"type": "http.response.body", "body": b"{}", "more_body": False},
                {"type": "http.response.pathsend", "path": "/srv/file.txt"},
            ],
            ids=["final-body", "pathsend"],
        )
        async def test_duration_ends_at_the_final_response_message(
            self, middleware, peer, telemetry, clock, final_message
        ):
            app = middleware(self.app_that_ends_then_lingers(clock, final_message))

            await app(http_scope(), peer.receive, peer.send)

            assert telemetry.point(REQUEST_DURATION).sum == 2

    class TestRouteTemplate:
        @pytest.fixture
        def event_request(self, client, telemetry):
            client.get(f"/api/v1/events/{EVENT_ID}")
            return telemetry

        def test_span_name_is_the_method_and_full_template(self, event_request):
            assert event_request.span().name == f"GET {EVENT_TEMPLATE}"

        def test_span_route_is_the_full_template(self, event_request):
            assert event_request.span().attributes[HTTP_ROUTE] == EVENT_TEMPLATE

        def test_metric_route_is_the_full_template(self, event_request):
            point = event_request.point(REQUEST_DURATION)

            assert point.attributes[HTTP_ROUTE] == EVENT_TEMPLATE

        def test_path_parameter_value_stays_out_of_name_route_and_metric(
            self, event_request
        ):
            span = event_request.span()
            point = event_request.point(REQUEST_DURATION)
            values = [
                span.name,
                span.attributes[HTTP_ROUTE],
                *(str(value) for value in point.attributes.values()),
            ]

            assert [value for value in values if EVENT_ID in value] == []

    class TestUnmatchedRequest:
        @pytest.fixture(
            params=[("GET", "/nope"), ("POST", RESOURCE_PATH)],
            ids=["404", "405"],
        )
        def unmatched_request(self, request, client, telemetry):
            method, path = request.param
            client.request(method, path)
            return method, telemetry

        def test_span_carries_no_route(self, unmatched_request):
            _, telemetry = unmatched_request

            assert HTTP_ROUTE not in telemetry.span().attributes

        def test_metric_carries_no_route(self, unmatched_request):
            _, telemetry = unmatched_request

            assert HTTP_ROUTE not in telemetry.point(REQUEST_DURATION).attributes

        def test_span_name_is_the_method_alone(self, unmatched_request):
            method, telemetry = unmatched_request

            assert telemetry.span().name == method

    class TestQueryString:
        """
        The query string never reaches REST telemetry.

        The query deliberately carries a credential-shaped parameter: this
        middleware is shared, it cannot know what any one service puts in a
        query, and a query routinely carries a bearer token, a signed-URL
        signature or a reconnect token.
        """

        SECRET = "s3cr3t"

        @pytest.fixture
        def query_request(self, client, telemetry):
            client.get(f"{RESOURCE_PATH}?reconnect_token={self.SECRET}&x=1")
            return telemetry

        def test_url_attribute_drops_the_query(self, query_request):
            assert (
                query_request.span().attributes["http.url"]
                == f"http://testserver{RESOURCE_PATH}"
            )

        def test_no_query_value_reaches_the_span(self, query_request):
            span = query_request.span()
            values = [span.name, *(str(v) for v in span.attributes.values())]

            assert [value for value in values if self.SECRET in value] == []

        def test_no_query_value_reaches_the_metric(self, query_request):
            point = query_request.point(REQUEST_DURATION)
            values = [str(value) for value in point.attributes.values()]

            assert [value for value in values if self.SECRET in value] == []

        def test_method_route_and_status_are_unchanged_by_the_query(
            self, query_request
        ):
            attributes = query_request.span().attributes

            assert (
                attributes[HTTP_REQUEST_METHOD],
                attributes[HTTP_ROUTE],
                attributes[HTTP_RESPONSE_STATUS_CODE],
            ) == ("GET", RESOURCE_PATH, 200)

    class TestExclusions:
        @pytest.mark.parametrize("path", DEFAULT_EXCLUDED_PATHS)
        def test_default_path_is_neither_traced_nor_measured(
            self, client, telemetry, path
        ):
            client.get(path)

            assert observed(telemetry) == (0, 0)

        @pytest.mark.parametrize("path", ["/docsx", "/api/v1/health/x"])
        def test_path_extending_an_excluded_path_is_traced_and_measured(
            self, client, telemetry, path
        ):
            client.get(path)

            assert observed(telemetry) == (1, 1)

        def test_create_app_paths_are_neither_traced_nor_measured(
            self, make_rest_app, telemetry
        ):
            app = make_rest_app(tracing_excluded_paths=[RESOURCE_PATH])

            TestClient(app).get(RESOURCE_PATH)

            assert observed(telemetry) == (0, 0)

        def test_create_app_paths_replace_the_defaults(self, make_rest_app, telemetry):
            app = make_rest_app(tracing_excluded_paths=[RESOURCE_PATH])

            TestClient(app).get("/docs")

            assert observed(telemetry) == (1, 1)

    class TestMetrics:
        @pytest.fixture
        def json_request(self, client, telemetry):
            client.get(RESOURCE_PATH)
            return telemetry

        def test_json_response_records_only_a_request_duration(self, json_request):
            assert recorded(json_request) == {REQUEST_DURATION: 1, STREAM_DURATION: 0}

        def test_request_duration_carries_exactly_method_route_and_status(
            self, json_request
        ):
            assert dict(json_request.point(REQUEST_DURATION).attributes) == {
                HTTP_REQUEST_METHOD: "GET",
                HTTP_ROUTE: RESOURCE_PATH,
                HTTP_RESPONSE_STATUS_CODE: 200,
            }

        def test_request_duration_is_in_seconds(self, json_request):
            assert json_request.metric(REQUEST_DURATION).unit == "s"

        def test_request_duration_uses_request_scale_buckets(self, json_request):
            point = json_request.point(REQUEST_DURATION)

            assert tuple(point.explicit_bounds) == _DURATION_BUCKETS_S

        def test_server_error_response_adds_the_status_as_error_type(
            self, client, telemetry
        ):
            client.get(UNAVAILABLE_PATH)

            assert telemetry.point(REQUEST_DURATION).attributes[ERROR_TYPE] == "503"

        def test_metrics_off_still_traces(self, mocker, client, telemetry):
            mocker.patch.object(
                tracing_middleware.common_settings, "metrics_enabled", False
            )

            client.get(RESOURCE_PATH)

            assert observed(telemetry) == (1, 0)

        def test_tracing_off_still_measures(self, mocker, client, telemetry):
            mocker.patch.object(
                tracing_middleware.common_settings, "tracing_enabled", False
            )

            client.get(RESOURCE_PATH)

            assert observed(telemetry) == (0, 1)

        @pytest.mark.asyncio
        @pytest.mark.parametrize(
            "media_type",
            [None, "application/octet-stream"],
            ids=["no-content-type", "octet-stream"],
        )
        async def test_non_event_stream_body_is_a_request_measured_to_its_end(
            self, middleware, peer, telemetry, clock, media_type
        ):
            async def body():
                yield b"one"
                clock.advance(42)
                yield b"two"

            app = middleware(StreamingResponse(body(), media_type=media_type))

            await app(http_scope(), peer.receive, peer.send)

            assert (
                telemetry.point(REQUEST_DURATION).sum,
                recorded(telemetry)[STREAM_DURATION],
            ) == (42, 0)

        @pytest.mark.asyncio
        async def test_event_stream_media_type_is_matched_case_insensitively(
            self, middleware, peer, telemetry
        ):
            async def app(scope, receive, send):
                await send(
                    {
                        "type": "http.response.start",
                        "status": 200,
                        "headers": [
                            (b"Content-Type", b"Text/Event-Stream; charset=UTF-8")
                        ],
                    }
                )
                await send({"type": "http.response.body", "body": b""})

            await middleware(app)(http_scope(), peer.receive, peer.send)

            assert recorded(telemetry) == {REQUEST_DURATION: 0, STREAM_DURATION: 1}

        def test_sse_through_the_full_stack_records_only_a_stream_duration(
            self, make_rest_app, telemetry, authenticated
        ):
            app = make_rest_app(PrincipalSource.JWT)

            TestClient(app).get(SSE_PATH, headers=authenticated)

            assert recorded(telemetry) == {REQUEST_DURATION: 0, STREAM_DURATION: 1}

        def test_json_through_auth_and_error_handling_is_a_request(
            self, make_rest_app, telemetry, authenticated
        ):
            """The auth and error-handling BaseHTTPMiddleware layers re-emit
            the body as more_body=True chunks, so a more_body heuristic would
            take this ordinary response for a stream."""
            app = make_rest_app(PrincipalSource.JWT)

            TestClient(app).get(RESOURCE_PATH, headers=authenticated)

            assert recorded(telemetry) == {REQUEST_DURATION: 1, STREAM_DURATION: 0}

        def test_auth_rejection_on_an_sse_route_is_a_request(
            self, make_rest_app, telemetry
        ):
            app = make_rest_app(PrincipalSource.JWT)

            TestClient(app).get(SSE_PATH)

            assert recorded(telemetry) == {REQUEST_DURATION: 1, STREAM_DURATION: 0}

    class TestFiveMinuteEventStream:
        """A 5-minute server-sent-event stream must land in a finite bucket of
        the stream histogram, never in the 10 s request histogram."""

        @pytest_asyncio.fixture
        async def five_minute_stream(self, middleware, peer, telemetry, clock):
            async def app(scope, receive, send):
                await send(
                    {
                        "type": "http.response.start",
                        "status": 200,
                        "headers": [
                            (b"content-type", b"text/event-stream; charset=utf-8")
                        ],
                    }
                )
                await send(
                    {
                        "type": "http.response.body",
                        "body": b"data: one\n\n",
                        "more_body": True,
                    }
                )
                clock.advance(300)
                await send({"type": "http.response.body", "body": b""})

            await middleware(app)(http_scope(), peer.receive, peer.send)
            return telemetry

        @pytest.mark.asyncio
        async def test_lands_in_a_finite_stream_bucket(self, five_minute_stream):
            metric = five_minute_stream.metric(STREAM_DURATION)
            (point,) = metric.data.data_points

            assert (
                metric.unit,
                tuple(point.explicit_bounds),
                point.count,
                point.sum,
                point.bucket_counts[-1],
            ) == ("s", STREAM_DURATION_BUCKETS_S, 1, 300, 0)

        @pytest.mark.asyncio
        async def test_records_no_request_duration(self, five_minute_stream):
            assert five_minute_stream.points(REQUEST_DURATION) == []

    class TestMethod:
        @pytest.fixture
        def unknown_method_request(self, client, telemetry):
            client.request("FOO", RESOURCE_PATH)
            return telemetry

        def test_unknown_method_is_reported_as_other(self, unknown_method_request):
            span = unknown_method_request.span()
            point = unknown_method_request.point(REQUEST_DURATION)

            assert (
                span.attributes[HTTP_REQUEST_METHOD],
                point.attributes[HTTP_REQUEST_METHOD],
            ) == ("_OTHER", "_OTHER")

        def test_unknown_method_span_is_named_http(self, unknown_method_request):
            assert unknown_method_request.span().name == "HTTP"

    class TestErrors:
        def test_server_error_response_marks_the_span_as_an_error(
            self, client, telemetry
        ):
            client.get(UNAVAILABLE_PATH)

            span = telemetry.span()
            assert (span.status.status_code, span.attributes[ERROR_TYPE]) == (
                StatusCode.ERROR,
                "503",
            )

        def test_client_error_response_is_not_a_span_error(self, client, telemetry):
            client.get("/nope")

            span = telemetry.span()
            assert (span.status.status_code, span.attributes.get(ERROR_TYPE)) == (
                StatusCode.UNSET,
                None,
            )

        @pytest.fixture
        def failed_mid_stream(self, make_rest_app, telemetry):
            """Request a create_app route whose body raises after one chunk."""
            app = make_rest_app()

            async def body():
                yield b"data: one\n\n"
                raise ValueError(SENTINEL)

            @app.get(FAILING_STREAM_PATH)
            def failing_stream():
                return StreamingResponse(body(), media_type=SSE_MEDIA_TYPE)

            with pytest.raises(ValueError):
                TestClient(app).get(FAILING_STREAM_PATH)
            return telemetry.span()

        def test_mid_stream_exception_is_recorded_once_by_class(
            self, failed_mid_stream
        ):
            assert [
                (event.name, event.attributes["exception.message"])
                for event in failed_mid_stream.events
            ] == [("exception", "ValueError")]

        def test_mid_stream_exception_text_reaches_no_span(self, failed_mid_stream):
            assert [
                value
                for event in failed_mid_stream.events
                for value in event.attributes.values()
                if SENTINEL in str(value)
            ] == []

        @pytest_asyncio.fixture
        async def failed_before_response(self, middleware, peer, telemetry):
            async def app(scope, receive, send):
                raise ValueError("handler failure")

            with pytest.raises(ValueError, match="handler failure"):
                await middleware(app)(http_scope(), peer.receive, peer.send)
            return telemetry

        @pytest.mark.asyncio
        async def test_exception_marks_the_span_as_an_error(
            self, failed_before_response
        ):
            span = failed_before_response.span()

            assert (
                span.status.status_code,
                span.attributes[ERROR_TYPE],
                [event.name for event in span.events],
            ) == (StatusCode.ERROR, "ValueError", ["exception"])

        @pytest.mark.asyncio
        async def test_exception_records_exactly_one_request_duration(
            self, failed_before_response
        ):
            assert recorded(failed_before_response) == {
                REQUEST_DURATION: 1,
                STREAM_DURATION: 0,
            }

        @pytest.mark.asyncio
        async def test_exception_before_a_response_records_no_status(
            self, failed_before_response
        ):
            point = failed_before_response.point(REQUEST_DURATION)

            assert dict(point.attributes) == {
                HTTP_REQUEST_METHOD: "GET",
                ERROR_TYPE: "ValueError",
            }

    class TestPassThrough:
        @pytest.mark.asyncio
        async def test_lifespan_scope_reaches_the_app_untraced(
            self, middleware, telemetry
        ):
            received = []

            async def app(scope, receive, send):
                received.append(scope)

            lifespan_scope = {"type": "lifespan", "asgi": {"version": "3.0"}}
            await middleware(app)(lifespan_scope, None, None)

            assert (received, telemetry.spans()) == ([lifespan_scope], [])

        def test_both_signals_off_skips_route_lookup(self, mocker, client, telemetry):
            mocker.patch.object(
                tracing_middleware.common_settings, "tracing_enabled", False
            )
            mocker.patch.object(
                tracing_middleware.common_settings, "metrics_enabled", False
            )
            lookup = mocker.spy(route_matching, "matched_route_template")

            client.get(RESOURCE_PATH)

            lookup.assert_not_called()
