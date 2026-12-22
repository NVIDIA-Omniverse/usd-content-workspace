# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Shared fixtures for tests that run the interceptors on a real gRPC server."""

from typing import NamedTuple

import grpc
import pytest
import pytest_asyncio
from opentelemetry.instrumentation import grpc as otel_grpc_instrumentation
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)

from notification_common.config.common_settings import common_settings
from notification_common.interceptors import interceptors as interceptors_module


class RunningServer(NamedTuple):
    """A started ``grpc.aio`` server and an insecure channel to it."""

    server: grpc.aio.Server
    channel: grpc.aio.Channel


@pytest.fixture
def plain_interceptors(mocker):
    """Leave tracing and metrics out of ``get_interceptors``."""
    mocker.patch.object(common_settings, "tracing_enabled", False)
    mocker.patch.object(common_settings, "metrics_enabled", False)


@pytest.fixture
def server_spans(plain_interceptors, tracing, mocker):
    """
    Turn tracing on, and return the exporter of the gRPC server spans.

    ``get_interceptors`` builds the OTel gRPC server interceptor; it is given
    a real SDK provider that exports to memory, so the global tracer provider
    is never replaced. Request it before the server is built.
    """
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    build = otel_grpc_instrumentation.aio_server_interceptor
    mocker.patch.object(
        otel_grpc_instrumentation,
        "aio_server_interceptor",
        side_effect=lambda **kwargs: build(tracer_provider=provider, **kwargs),
    )
    tracing(True)
    yield exporter
    provider.shutdown()


@pytest_asyncio.fixture
async def grpc_server():
    """
    Return an async callable that starts a real server on ``localhost:0``.

    It takes the server's generic handlers and, as keywords, the access-log
    ``hooks`` for ``get_interceptors`` and any ``grpc.aio.server`` ``options``,
    and returns a ``RunningServer``. The interceptors come from the real
    ``get_interceptors``, so pin the settings it reads before the call. Every
    server and channel is closed afterwards.
    """
    started = []

    async def _start(generic_handlers, hooks=None, options=()):
        server = grpc.aio.server(
            interceptors=await interceptors_module.get_interceptors(
                access_log_hooks=hooks
            ),
            options=options,
        )
        server.add_generic_rpc_handlers(generic_handlers)
        port = server.add_insecure_port("localhost:0")
        await server.start()
        running = RunningServer(server, grpc.aio.insecure_channel(f"localhost:{port}"))
        started.append(running)
        return running

    yield _start

    for running in started:
        await running.channel.close()
        await running.server.stop(None)
