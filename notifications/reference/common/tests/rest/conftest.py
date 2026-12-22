# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Common fixtures for REST tests."""

import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest
import uvicorn
from fastapi import APIRouter, FastAPI
from fastapi.responses import JSONResponse, StreamingResponse
from opentelemetry import metrics, trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)

from notification_common.access_log import record_rejection
from notification_common.auth.principal_source import PrincipalSource
from notification_common.rest import notification_rest_server
from notification_common.rest.middleware import tracing_middleware
from notification_common.rest.notification_rest_server import NotificationRestServer

# The paths, route template and media type that make_rest_app serves.
RESOURCE_PATH = "/api/v1/resource"
EVENT_TEMPLATE = "/api/v1/events/{eid}"
SSE_PATH = "/api/v1/stream"
UNAVAILABLE_PATH = "/unavailable"
SSE_MEDIA_TYPE = "text/event-stream"

#: The status that AnswerPayloadTooLarge answers with.
PAYLOAD_TOO_LARGE = 413


class AnswerPayloadTooLarge:
    """
    A pure-ASGI middleware that answers every HTTP request with a 413.

    With ``record`` true, it first calls ``record_rejection`` with the 413 and
    ``message``, as a service's own rejecting layer would.
    """

    def __init__(self, app, message=None, record=False):
        self.app = app
        self.message = message
        self.record = record

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if self.record:
            record_rejection(scope, PAYLOAD_TOO_LARGE, message=self.message)
        await JSONResponse({"detail": "too large"}, status_code=PAYLOAD_TOO_LARGE)(
            scope, receive, send
        )


class RaiseRuntimeError:
    """A pure-ASGI middleware that raises on every HTTP request."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        raise RuntimeError("middleware failure")


class Telemetry:
    """
    The spans and metric points the REST layer exported to a real SDK.

    ``get_tracer`` and ``get_meter`` are the spied entry points the tracing
    middleware reached the SDK through, so a test can check which
    instrumentation scope it asked for.
    """

    def __init__(self, span_exporter, metric_reader, get_tracer, get_meter):
        self._span_exporter = span_exporter
        self._metric_reader = metric_reader
        self.get_tracer = get_tracer
        self.get_meter = get_meter

    def spans(self):
        """Return every finished span."""
        return list(self._span_exporter.get_finished_spans())

    def span(self):
        """Return the one finished span, failing if there is not exactly one."""
        (span,) = self.spans()
        return span

    def metric(self, name):
        """Return the exported metric called ``name``, or None."""
        data = self._metric_reader.get_metrics_data()
        for resource_metrics in data.resource_metrics if data else ():
            for scope_metrics in resource_metrics.scope_metrics:
                for metric in scope_metrics.metrics:
                    if metric.name == name:
                        return metric
        return None

    def points(self, name):
        """Return the data points of the metric called ``name``, if any."""
        metric = self.metric(name)
        return [] if metric is None else list(metric.data.data_points)

    def point(self, name):
        """Return the one data point of ``name``, failing unless exactly one."""
        (point,) = self.points(name)
        return point


@pytest.fixture
def telemetry(mocker):
    """
    Route the REST layer's tracer and meter to a real SDK, tracing and metrics on.

    The tracing middleware creates its histograms when Starlette builds the
    middleware stack, on the application's first ASGI call -- the lifespan
    startup under ``with TestClient(app)``, otherwise the first request -- and
    asks for its tracer on every request. Both lookups are patched here, so
    this fixture must be requested before that first call. The global
    providers are never replaced.
    """
    span_exporter = InMemorySpanExporter()
    tracer_provider = TracerProvider()
    tracer_provider.add_span_processor(SimpleSpanProcessor(span_exporter))
    metric_reader = InMemoryMetricReader()
    meter_provider = MeterProvider(metric_readers=[metric_reader])

    get_tracer = mocker.patch.object(
        trace, "get_tracer", side_effect=tracer_provider.get_tracer
    )
    mocker.patch.object(metrics, "get_meter_provider", return_value=meter_provider)
    get_meter = mocker.spy(meter_provider, "get_meter")
    mocker.patch.object(tracing_middleware.common_settings, "tracing_enabled", True)
    mocker.patch.object(tracing_middleware.common_settings, "metrics_enabled", True)

    yield Telemetry(span_exporter, metric_reader, get_tracer, get_meter)

    meter_provider.shutdown()
    tracer_provider.shutdown()


@pytest.fixture
def make_rest_app(telemetry, auth_source):
    """
    Build a create_app application, under telemetry, with the test routes.

    The routes are an included router with prefix ``/api/v1`` holding
    ``/events/{eid}`` (``EVENT_TEMPLATE``), a plain JSON route
    (``RESOURCE_PATH``), a server-sent-event route (``SSE_PATH``) and a route
    that answers 503 (``UNAVAILABLE_PATH``). Authentication is off unless a
    principal source is given; any other keyword goes to ``create_app``.
    """

    def _build(principal_source=PrincipalSource.DISABLED, **create_app_kwargs):
        auth_source(principal_source)
        app = NotificationRestServer.create_app(
            title="Test API", description="Test Description", **create_app_kwargs
        )

        router = APIRouter()

        @router.get("/events/{eid}")
        def get_event(eid: str):
            return {"eid": eid}

        app.include_router(router, prefix="/api/v1")

        @app.get(RESOURCE_PATH)
        def get_resource():
            return {"ok": True}

        @app.get(SSE_PATH)
        def get_stream():
            return StreamingResponse(
                iter([b"data: one\n\n"]), media_type=SSE_MEDIA_TYPE
            )

        @app.get(UNAVAILABLE_PATH)
        def get_unavailable():
            return JSONResponse({"detail": "down"}, status_code=503)

        return app

    return _build


@pytest.fixture
def auth_source(mocker):
    """
    Pin the principal source that ``create_app`` sees.

    Returns a callable taking a ``PrincipalSource``. It replaces the
    ``auth_settings`` that ``notification_rest_server`` reads with a mock whose
    ``authentication_enabled()`` follows the real gate (``principal_source !=
    DISABLED``), and returns that mock.
    """

    def _pin(principal_source):
        mock_settings = mocker.Mock()
        mock_settings.principal_source = principal_source
        mock_settings.authentication_enabled.side_effect = (
            lambda: mock_settings.principal_source != PrincipalSource.DISABLED
        )
        mocker.patch.object(notification_rest_server, "auth_settings", mock_settings)
        return mock_settings

    return _pin


@pytest.fixture
def basic_app():
    """Create a basic NotificationRestServer app with standard test parameters."""
    return NotificationRestServer.create_app(
        title="Test API",
        description="Test Description",
    )


@pytest.fixture
def mock_common_settings(mocker):
    """Mock common settings with standard test values."""
    from notification_common.config.common_settings import common_settings

    mocker.patch.object(common_settings, "rest_port", 8001)
    mocker.patch.object(common_settings, "log_level", "INFO")
    return common_settings


@pytest.fixture
def mock_uvicorn_components(mocker):
    """
    Mock the uvicorn Config and the server class that start_server instantiates.

    The server class has to be patched at its definition site -- the
    notification_rest_server module -- and not as uvicorn.Server: start_server
    calls the _NoSignalUvicornServer subclass, which was bound to the real
    uvicorn.Server at import time, so rebinding uvicorn.Server here would leave
    a real server to be constructed and served.
    """
    config_spy = mocker.patch.object(uvicorn, "Config")

    mock_server = MagicMock()
    mock_server.serve = AsyncMock()
    # A real server starts out with should_exit False, so that the tests can
    # tell "not asked to stop yet" from "asked to stop".
    mock_server.should_exit = False
    server_spy = mocker.patch.object(
        notification_rest_server,
        "_NoSignalUvicornServer",
        return_value=mock_server,
    )

    return {
        "config_spy": config_spy,
        "server_spy": server_spy,
        "mock_server": mock_server,
    }


class UnboundRestServer:
    """A handle on the real uvicorn server that start_server is running."""

    def __init__(self):
        self.started = asyncio.Event()
        self.server = None


@pytest.fixture
def unbound_rest_server(mocker):
    """
    Let start_server run the real _NoSignalUvicornServer without a socket.

    Only ``startup()`` is patched out, so no port is bound and no lifespan
    runs, while ``serve()`` -- and therefore ``capture_signals()``, the method
    the no-signal subclass overrides -- executes for real. The handle's
    ``started`` event is set once the server has reached its startup phase,
    which is strictly after ``capture_signals()`` has been entered, and its
    ``server`` attribute is the running instance.
    """
    handle = UnboundRestServer()

    async def _startup(server, *_args, **_kwargs):
        handle.server = server
        handle.started.set()

    mocker.patch.object(
        notification_rest_server._NoSignalUvicornServer,
        "startup",
        autospec=True,
        side_effect=_startup,
    )
    return handle


@pytest.fixture
def shutdown_event():
    """Create a shutdown event for testing server lifecycle."""
    return asyncio.Event()


@pytest.fixture
def immediate_shutdown_event():
    """Create a shutdown event that is immediately set for testing."""
    event = asyncio.Event()
    event.set()
    return event


@pytest.fixture
def mock_lifespan_app():
    """Create a mock FastAPI app for lifespan testing."""
    return MagicMock(spec=FastAPI)


@pytest.fixture
def lifespan_function():
    """Get the default lifespan function for testing."""
    # noinspection PyProtectedMember
    return NotificationRestServer._default_lifespan()


@pytest.fixture
def custom_lifespan():
    """Create a custom lifespan handler for testing."""

    @asynccontextmanager
    async def custom_lifespan(_app: FastAPI):
        yield

    return custom_lifespan


@pytest.fixture
def cors_middleware_spy(mocker):
    """Create a spy for FastAPI add_middleware calls and CORS checking helper."""
    spy = mocker.spy(FastAPI, "add_middleware")

    def check_cors_added():
        """Check if CORS middleware was added to the spy calls."""
        from fastapi.middleware.cors import CORSMiddleware

        calls = spy.call_args_list
        return any(CORSMiddleware in (call[0] if call[0] else []) for call in calls)

    spy.check_cors_added = check_cors_added
    return spy
