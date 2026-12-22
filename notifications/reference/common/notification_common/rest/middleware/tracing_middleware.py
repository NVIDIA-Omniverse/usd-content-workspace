# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""REST tracing and request-duration metrics, as one pure-ASGI layer."""

import contextlib
import time
from collections.abc import Sequence
from typing import Final

from opentelemetry import metrics, propagate, trace
from opentelemetry.semconv.attributes.error_attributes import ERROR_TYPE
from opentelemetry.semconv.attributes.http_attributes import (
    HTTP_REQUEST_METHOD,
    HTTP_RESPONSE_STATUS_CODE,
    HTTP_ROUTE,
)
from opentelemetry.semconv.metrics.http_metrics import HTTP_SERVER_REQUEST_DURATION
from opentelemetry.trace import SpanKind, Status, StatusCode
from starlette.datastructures import URL
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from notification_common.config.common_settings import common_settings
from notification_common.config.metadata import project_name
from notification_common.observability import safe_exceptions
from notification_common.observability.stream_duration import (
    create_stream_duration_histogram,
)
from notification_common.rest import route_matching
from notification_common.rest.event_stream import is_event_stream

HTTP_SERVER_STREAM_DURATION: Final = "http.server.stream.duration"

# The boundaries OpenTelemetry's HTTP semantic conventions recommend for
# http.server.request.duration, in seconds. The SDK default boundaries are
# shaped for milliseconds, so without this advisory nearly every request would
# land in the first bucket.
_DURATION_BUCKETS_S: Final = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.075,
    0.1,
    0.25,
    0.5,
    0.75,
    1,
    2.5,
    5,
    7.5,
    10,
)

_DEFAULT_EXCLUDED_PATHS: Final = (
    "/api/v1/health",
    "/api/v1beta/health",
    "/docs",
    "/openapi.json",
    "/redoc",
)

# The methods the HTTP semantic conventions name; any other method is reported
# as "_OTHER", which keeps the attribute's cardinality bounded.
_KNOWN_METHODS: Final = frozenset(
    {"CONNECT", "DELETE", "GET", "HEAD", "OPTIONS", "PATCH", "POST", "PUT", "TRACE"}
)
_OTHER_METHOD: Final = "_OTHER"


class TracingMiddleware:
    """
    Trace every REST request and record its duration, around the whole stack.

    ``NotificationRestServer.build_middleware_stack`` installs this layer as
    the outermost one, so it covers the access-log layer, the header-forwarding
    layer when it is installed, ``ServerErrorMiddleware``, CORS,
    authentication (a 401 is traced), error
    handling, any middleware a service adds after ``create_app``, the route,
    and a streamed or server-sent-event body until that body ends.

    **Exclusions.** A request whose path exactly equals one of
    ``excluded_paths`` passes straight through: no span, no duration point and
    no route lookup. ``None`` means the defaults (the health, docs,
    ``/openapi.json`` and ``/redoc`` paths); any other list replaces the
    defaults. Matching is exact, never by prefix or pattern. Requests also pass
    straight through when both tracing and metrics are off, which is read from
    ``common_settings`` on every request, and for non-HTTP scopes (lifespan and
    websocket).

    **Span.** With tracing on, each request gets one SERVER span that continues
    the inbound W3C ``traceparent``/``tracestate`` when the request carries one
    and starts a new trace otherwise. It is named ``{method} {route template}``,
    or ``{method}`` alone when no route matched (``HTTP`` stands in for a method
    reported as ``_OTHER``). Its attributes are ``http.request.method``,
    ``http.url`` (scheme, host and path, never the query string),
    ``http.route`` (the template, only when a route fully matched; see
    ``route_matching``) and ``http.response.status_code``. A 5xx response or an
    exception adds ``error.type`` and the ERROR status. An exception is also
    recorded as an ``exception`` event without its text (see
    ``observability.safe_exceptions.record_exception``).

    **Metrics.** With metrics on, each request records exactly one duration
    point, in seconds, with the attributes ``http.request.method``,
    ``http.route`` (when matched), ``http.response.status_code`` (when a
    response started) and ``error.type`` (when set). A response that starts
    with ``content-type: text/event-stream`` is recorded in
    ``http.server.stream.duration``, which has lifetime-scale buckets (see
    ``notification_common.observability.stream_duration``); every other
    response is recorded in ``http.server.request.duration``. A route's rate
    and error rate are therefore the sum of the two histograms' counts. The
    classification is ``notification_common.rest.event_stream.is_event_stream``,
    which the access-log layer shares and whose docstring gives the reasons
    for reading the media type at response start. Other streamed bodies are
    measured as ordinary requests.

    **Disconnects and cancellation.** The span and the duration end at the
    final response message, or when the application returns or raises. A
    client disconnect -- an application that returns without sending its final
    message, or an ``OSError`` from ``send`` -- and ``asyncio.CancelledError``
    are not errors: the span ends with no error status, ``error.type`` is left
    unset, and the exception is re-raised. The span is made current with
    ``trace.use_span``'s exception defaults turned off, because those defaults
    would record every ``Exception``, a disconnect included, as an error; this
    layer classifies exceptions itself.
    """

    def __init__(
        self, app: ASGIApp, excluded_paths: Sequence[str] | None = None
    ) -> None:
        self.app = app
        if excluded_paths is None:
            excluded_paths = _DEFAULT_EXCLUDED_PATHS
        self._excluded_paths = frozenset(excluded_paths)

        meter = metrics.get_meter_provider().get_meter(project_name())
        self._request_duration = meter.create_histogram(
            HTTP_SERVER_REQUEST_DURATION,
            unit="s",
            description="Duration of HTTP server requests.",
            explicit_bucket_boundaries_advisory=_DURATION_BUCKETS_S,
        )
        self._stream_duration = create_stream_duration_histogram(
            meter,
            HTTP_SERVER_STREAM_DURATION,
            "Lifetime of server-sent-event (text/event-stream) responses.",
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        tracing = common_settings.tracing_enabled
        measuring = common_settings.metrics_enabled
        if (
            scope["type"] != "http"
            or not (tracing or measuring)
            or scope["path"] in self._excluded_paths
        ):
            await self.app(scope, receive, send)
            return

        # Resolved before the application runs, so a request that an inner
        # middleware rejects still carries its template.
        route = route_matching.matched_route_template(scope)
        method = _normalize_method(scope["method"])

        # One clock for the span start, the span end and the metric duration.
        start = time.time_ns()
        end: int | None = None
        status: int | None = None
        event_stream = False
        disconnected = False
        error_type: str | None = None

        span = None
        activation = contextlib.nullcontext()
        if tracing:
            span = self._start_span(scope, method, route, start)
            activation = trace.use_span(
                span,
                end_on_exit=False,
                record_exception=False,
                set_status_on_exception=False,
            )

        async def send_wrapper(message: Message) -> None:
            nonlocal end, status, event_stream, disconnected
            if message["type"] == "http.response.start":
                status = message["status"]
                event_stream = is_event_stream(message.get("headers", ()))
                if span is not None:
                    span.set_attribute(HTTP_RESPONSE_STATUS_CODE, status)
            try:
                await send(message)
            except OSError:
                # uvicorn's ClientDisconnected subclasses OSError.
                disconnected = True
                raise
            if _is_final_message(message):
                end = time.time_ns()

        try:
            with activation:
                await self.app(scope, receive, send_wrapper)
        except BaseException as exc:
            # A disconnect and asyncio.CancelledError (a BaseException) are not
            # errors; any other Exception is.
            if isinstance(exc, Exception) and not disconnected:
                if span is not None:
                    safe_exceptions.record_exception(span, exc)
                error_type = type(exc).__qualname__
            raise
        finally:
            # An application that returns without sending its final message
            # has lost its client; the request ends now, cleanly.
            if end is None:
                end = time.time_ns()
            if error_type is None and status is not None and status >= 500:
                error_type = str(status)

            if span is not None:
                if error_type is not None:
                    span.set_attribute(ERROR_TYPE, error_type)
                    span.set_status(Status(StatusCode.ERROR))
                span.end(end_time=end)

            if measuring:
                attributes = {HTTP_REQUEST_METHOD: method}
                if status is not None:
                    attributes[HTTP_RESPONSE_STATUS_CODE] = status
                if route is not None:
                    attributes[HTTP_ROUTE] = route
                if error_type is not None:
                    attributes[ERROR_TYPE] = error_type
                histogram = (
                    self._stream_duration if event_stream else self._request_duration
                )
                histogram.record((end - start) / 1e9, attributes)

    @staticmethod
    def _start_span(
        scope: Scope, method: str, route: str | None, start: int
    ) -> trace.Span:
        """Start the request's SERVER span as a child of the inbound context."""
        carrier: dict[str, list[str]] = {}
        for name, value in scope["headers"]:
            carrier.setdefault(name.decode("latin-1").lower(), []).append(
                value.decode("latin-1")
            )
        context = propagate.extract(carrier)

        name_method = "HTTP" if method == _OTHER_METHOD else method
        span_name = f"{name_method} {route}" if route is not None else name_method

        attributes = {
            HTTP_REQUEST_METHOD: method,
            # Scheme, host and path only. A query string routinely carries
            # credentials -- a bearer token, a signed-URL signature, a
            # reconnect token -- and OpenTelemetry's own semantic conventions
            # warn that `http.url`/`url.full` may hold sensitive values, so a
            # shared middleware that cannot know what any one service puts in
            # a query defaults to leaving it out rather than exporting it to
            # the trace backend. `replace(query="")` drops the `?` with it.
            "http.url": str(URL(scope=scope).replace(query="")),
        }
        if route is not None:
            attributes[HTTP_ROUTE] = route

        return trace.get_tracer(project_name()).start_span(
            span_name,
            context=context,
            kind=SpanKind.SERVER,
            attributes=attributes,
            start_time=start,
        )


def _normalize_method(method: str) -> str:
    """Return the method as reported in telemetry, ``_OTHER`` if unknown."""
    return method if method in _KNOWN_METHODS else _OTHER_METHOD


def _is_final_message(message: Message) -> bool:
    """Return whether the message is the last one of the response."""
    if message["type"] == "http.response.body":
        return not message.get("more_body", False)
    return message["type"] == "http.response.pathsend"
