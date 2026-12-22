# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import inspect
from unittest.mock import MagicMock

import grpc
import pytest
import pytest_asyncio
from grpc import StatusCode
from opentelemetry import metrics
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from notification_common.config.common_settings import common_settings
from notification_common.config.observability_config import (
    ACCESS_LOG_EXCLUDED_METHODS,
)
from notification_common.interceptors import interceptors as interceptors_module

SERVICE = "test.Service"
UNARY = f"/{SERVICE}/PublishEvent"
SET_CODE = f"/{SERVICE}/SetCode"
ABORT = f"/{SERVICE}/AbortCall"
RAISE = f"/{SERVICE}/RaiseError"
SERVER_STREAM = f"/{SERVICE}/WatchEvents"
FAILING_STREAM = f"/{SERVICE}/FailingStream"
HANGING_STREAM = f"/{SERVICE}/HangingStream"
CLIENT_STREAM = f"/{SERVICE}/BatchPublishEvents"
BIDI = f"/{SERVICE}/StreamEvents"
REFUSING_BIDI = f"/{SERVICE}/RefuseStream"
REJECT_BATCH = f"/{SERVICE}/RejectBatch"
HANGING_UNARY = f"/{SERVICE}/HangingPublish"
# The same kinds of method again, each with a request deserializer that refuses
# an ``UNDECODABLE`` payload.
DECODE_UNARY = f"/{SERVICE}/DecodePublish"
DECODE_SERVER_STREAM = f"/{SERVICE}/DecodeWatch"
DECODE_CLIENT_STREAM = f"/{SERVICE}/DecodeBatch"
DECODE_BIDI = f"/{SERVICE}/DecodeStream"
UNKNOWN = f"/{SERVICE}/NoSuchMethod"
# One method of each kind whose handler runs the harness's ``Inside`` action
# for each request message it receives (see ``_Inside``).
INSIDE_UNARY = f"/{SERVICE}/InsideUnary"
INSIDE_SERVER_STREAM = f"/{SERVICE}/InsideWatch"
INSIDE_CLIENT_STREAM = f"/{SERVICE}/InsideBatch"
INSIDE_BIDI = f"/{SERVICE}/InsideStream"
#: A bidirectional stream whose handler reads its two requests with
#: ``context.read()`` rather than the request iterator.
INSIDE_READ = f"/{SERVICE}/InsideRead"
#: A bidirectional stream whose handler runs the action once, with ``None`` for
#: the request, before it pulls any message, then echoes its requests.
INSIDE_EARLY = f"/{SERVICE}/InsideEarly"
REFLECTION_V1_PROBE = "/grpc.reflection.v1.ServerReflection/ServerReflectionInfo"
HEALTH_LIST_PROBE = "/grpc.health.v1.Health/List"
#: The ListServices method of each discovery capabilities version. The harness
#: serves v2alpha, as the library's server does; the others are only probed.
CAPABILITIES_V2ALPHA = (
    "/nvidia.omniverse.discovery.capabilities.v2alpha.CapabilitiesService"
    "/ListServices"
)
CAPABILITIES_V2BETA = (
    "/nvidia.omniverse.discovery.capabilities.v2beta.CapabilitiesService"
    "/ListServices"
)
CAPABILITIES_V3 = (
    "/nvidia.omniverse.discovery.capabilities.v3.CapabilitiesService/ListServices"
)
#: The default-excluded methods the library's server does not serve: each is
#: answered UNIMPLEMENTED, yet a probe of it is still an infrastructure call.
UNSERVED_PROBES = (REFLECTION_V1_PROBE, HEALTH_LIST_PROBE)

#: An abort message with a ``%``, which gRPC percent-encodes on the wire.
ABORT_MESSAGE = "denied 100% done"
#: The value a test request carries, which an extractor can report.
REQUEST_BYTES = b"payload"
#: A value an undecodable request carries, which must never reach a record.
PAYLOAD_SENTINEL = "sentinel-payload"
#: A request that ``_strict_decode`` refuses, quoting it in its exception.
UNDECODABLE = f"undecodable:{PAYLOAD_SENTINEL}".encode()


async def _publish_event(request, context):
    return b"ok"


class _UndecodableError(Exception):
    """What ``_strict_decode`` raises; its message quotes the payload."""


def _strict_decode(data):
    """A request deserializer that refuses ``UNDECODABLE`` and passes the rest."""
    if data == UNDECODABLE:
        raise _UndecodableError(data.decode())
    return data


async def _set_code(request, context):
    context.set_code(StatusCode.NOT_FOUND)
    context.set_details("missing")
    return b""


async def _abort_call(request, context):
    await context.abort(StatusCode.PERMISSION_DENIED, ABORT_MESSAGE)


async def _raise_error(request, context):
    raise RuntimeError("handler failure")


async def _reject_batch(request, context):
    await context.abort(StatusCode.INVALID_ARGUMENT, ABORT_MESSAGE)


async def _watch_events(request, context):
    yield b"one"
    yield b"two"


async def _failing_stream(request, context):
    yield b"one"
    raise RuntimeError("stream failure")


class _Hang:
    """
    Handlers that never finish; ``entered`` is set once one is waiting.

    Called, it is a server-streaming handler that yields once, then waits;
    ``unary`` is a unary-unary handler that waits.
    """

    def __init__(self):
        self.entered = asyncio.Event()

    async def __call__(self, request, context):
        yield b"one"
        self.entered.set()
        await asyncio.Event().wait()

    async def unary(self, request, context):
        self.entered.set()
        await asyncio.Event().wait()


async def _batch_publish_events(request_iterator, context):
    count = 0
    async for _ in request_iterator:
        count += 1
    return str(count).encode()


async def _stream_events(request_iterator, context):
    async for request in request_iterator:
        yield request


async def _refuse_stream(request_iterator, context):
    await context.abort(StatusCode.FAILED_PRECONDITION, "not now")
    # Never reached; the yield makes this a response-streaming handler.
    yield b"never"


class _Inside:
    """
    What the ``INSIDE_*`` handlers run inside the handler, set by a test.

    ``action`` is called with a request message and the servicer context, in
    the handler's own task, and an awaitable it returns is awaited. Most
    handlers call it with each request message they receive; ``INSIDE_EARLY``
    calls it once, with ``None`` for the message, before it reads any. Unset,
    the handlers do nothing more than answer: ``b"ok"`` for the unary and
    client-streaming ones, ``b"one"`` for the server stream, and an echo of
    each request for the bidirectional ones (``INSIDE_BIDI``, ``INSIDE_READ``
    and ``INSIDE_EARLY``).
    """

    def __init__(self):
        self.action = None

    async def run(self, request, context):
        if self.action is None:
            return
        result = self.action(request, context)
        if inspect.isawaitable(result):
            await result


def _inside_handlers(inside):
    """Return the ``INSIDE_*`` method handlers, by method name."""

    async def unary(request, context):
        await inside.run(request, context)
        return b"ok"

    async def watch(request, context):
        await inside.run(request, context)
        yield b"one"

    async def batch(request_iterator, context):
        async for request in request_iterator:
            await inside.run(request, context)
        return b"ok"

    async def stream(request_iterator, context):
        async for request in request_iterator:
            await inside.run(request, context)
            yield request

    async def early(request_iterator, context):
        await inside.run(None, context)
        async for request in request_iterator:
            yield request

    async def read(request_iterator, context):
        for _ in range(2):
            request = await context.read()
            await inside.run(request, context)
            yield request

    return {
        "InsideUnary": grpc.unary_unary_rpc_method_handler(unary),
        "InsideWatch": grpc.unary_stream_rpc_method_handler(watch),
        "InsideBatch": grpc.stream_unary_rpc_method_handler(batch),
        "InsideStream": grpc.stream_stream_rpc_method_handler(stream),
        "InsideRead": grpc.stream_stream_rpc_method_handler(read),
        "InsideEarly": grpc.stream_stream_rpc_method_handler(early),
    }


def _bytes_service(method):
    """Return a generic handler serving ``method`` as a unary bytes method."""
    service_name, method_name = method.lstrip("/").split("/")
    return grpc.method_handlers_generic_handler(
        service_name,
        {method_name: grpc.unary_unary_rpc_method_handler(_publish_event)},
    )


def _generic_handlers(hang, inside, discovery=True):
    """
    Return the generic handlers of the test service and the excluded ones.

    The excluded ones are every default-excluded method the library's server
    serves, and, unless ``discovery`` is false, the v2alpha discovery method.
    """
    service = grpc.method_handlers_generic_handler(
        SERVICE,
        {
            "PublishEvent": grpc.unary_unary_rpc_method_handler(_publish_event),
            "SetCode": grpc.unary_unary_rpc_method_handler(_set_code),
            "AbortCall": grpc.unary_unary_rpc_method_handler(_abort_call),
            "RaiseError": grpc.unary_unary_rpc_method_handler(_raise_error),
            "RejectBatch": grpc.unary_unary_rpc_method_handler(_reject_batch),
            "HangingPublish": grpc.unary_unary_rpc_method_handler(hang.unary),
            "WatchEvents": grpc.unary_stream_rpc_method_handler(_watch_events),
            "FailingStream": grpc.unary_stream_rpc_method_handler(_failing_stream),
            "HangingStream": grpc.unary_stream_rpc_method_handler(hang),
            "BatchPublishEvents": grpc.stream_unary_rpc_method_handler(
                _batch_publish_events
            ),
            "StreamEvents": grpc.stream_stream_rpc_method_handler(_stream_events),
            "RefuseStream": grpc.stream_stream_rpc_method_handler(_refuse_stream),
            "DecodePublish": grpc.unary_unary_rpc_method_handler(
                _publish_event, request_deserializer=_strict_decode
            ),
            "DecodeWatch": grpc.unary_stream_rpc_method_handler(
                _watch_events, request_deserializer=_strict_decode
            ),
            "DecodeBatch": grpc.stream_unary_rpc_method_handler(
                _batch_publish_events, request_deserializer=_strict_decode
            ),
            "DecodeStream": grpc.stream_stream_rpc_method_handler(
                _stream_events, request_deserializer=_strict_decode
            ),
            **_inside_handlers(inside),
        },
    )
    served = [
        method
        for method in ACCESS_LOG_EXCLUDED_METHODS
        if method not in UNSERVED_PROBES
    ]
    if discovery:
        served.append(CAPABILITIES_V2ALPHA)
    return [service, *(_bytes_service(method) for method in served)]


class GrpcHarness:
    """A running server with the library's interceptors, and a channel to it."""

    def __init__(self, server, channel, hang, inside):
        self.server = server
        self.channel = channel
        self.hang = hang
        self.inside = inside

    def unary(self, method):
        return self.channel.unary_unary(method)

    def unary_stream(self, method):
        return self.channel.unary_stream(method)

    def stream_unary(self, method):
        return self.channel.stream_unary(method)

    def stream_stream(self, method):
        return self.channel.stream_stream(method)


@pytest.fixture
def authentication(mocker):
    """
    Pin whether ``get_interceptors`` installs the authentication interceptor.

    Returns a callable taking a bool. With it true, a call without a token is
    refused with UNAUTHENTICATED before its handler runs.
    """

    def _pin(enabled):
        mock_settings = mocker.Mock()
        mock_settings.authentication_enabled.return_value = enabled
        mocker.patch.object(interceptors_module, "auth_settings", mock_settings)

    _pin(False)
    return _pin


@pytest.fixture
def grpc_metrics(plain_interceptors, mocker):
    """
    Turn gRPC metrics on, exported to an in-memory reader, and return the reader.

    ``get_interceptors`` asks the global meter provider for its meter, so this
    fixture must be requested before the server is built. The global provider
    is never replaced.
    """
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    mocker.patch.object(common_settings, "metrics_enabled", True)
    mocker.patch.object(metrics, "get_meter_provider", return_value=provider)
    yield reader
    provider.shutdown()


@pytest_asyncio.fixture
async def serve(access_log_enabled, authentication, grpc_server):
    """
    Start a real server on ``localhost:0`` built through ``get_interceptors``.

    Returns an async callable taking the optional ``AccessLogHooks`` and, as
    ``options``, any ``grpc.aio.server`` channel options, and, as ``discovery``,
    whether the v2alpha discovery method is served (it is by default); it
    returns a ``GrpcHarness``. Every server and channel is closed afterwards.
    """

    async def _serve(hooks=None, options=(), discovery=True):
        hang = _Hang()
        inside = _Inside()
        running = await grpc_server(
            _generic_handlers(hang, inside, discovery), hooks=hooks, options=options
        )
        return GrpcHarness(running.server, running.channel, hang, inside)

    return _serve


@pytest_asyncio.fixture
async def harness(serve):
    """A server with the library's default hooks."""
    return await serve()


async def _rpc_error(call):
    """Await a call that must fail, and return its error."""
    with pytest.raises(grpc.aio.AioRpcError) as error:
        await call
    return error.value


async def _drain(call):
    """Read a response stream to its end."""
    return [response async for response in call]


# Each makes one call of its kind to ``method`` with the single request
# message ``request``, and returns an awaitable of its result.


def _call_unary(harness, method, request):
    return harness.unary(method)(request)


def _call_unary_stream(harness, method, request):
    return _drain(harness.unary_stream(method)(request))


def _call_stream_unary(harness, method, request):
    return harness.stream_unary(method)(iter([request]))


def _call_stream_stream(harness, method, request):
    return _drain(harness.stream_stream(method)(iter([request])))


def _call_details(method, metadata=()):
    """Return the ``HandlerCallDetails`` of a call to ``method``."""
    details = MagicMock(spec=grpc.HandlerCallDetails)
    details.method = method
    details.invocation_metadata = metadata
    return details
