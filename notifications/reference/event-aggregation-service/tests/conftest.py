# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import datetime
import importlib
import json
import os
import time
from contextlib import asynccontextmanager

import aio_pika
import grpc
import pytest
import pytest_asyncio

# noinspection PyUnresolvedReferences
from google.protobuf.timestamp_pb2 import Timestamp
from grpc.aio import insecure_channel
from notification_common.auth.principal_source import PrincipalSource
from notification_common.test_tools.mock_auth_settings import mock_auth_settings

mock_auth_settings()

# mock_auth_settings() is the authenticated module-level baseline: it selects
# principal_source=jwt (a token is required) plus permissions_enabled=true.
# Because permissions_enabled=true, a permissions endpoint must be supplied
# here, before the first Settings() construction at the
# `from app.config import settings` import below, for validation to pass.
# Tokenless loads instead select principal_source=disabled plus
# permissions_enabled=false (see reset_env_vars); the two are mutually
# exclusive on a single AuthSettings load.
os.environ["OMNI_EVENTS_PERMISSIONS_ENDPOINT"] = "test-permissions-endpoint"

# flake8: noqa: E402
from notification_common.interceptors import interceptors
from notification_common.rabbitmq.omni_event import OmniEvent

from app.config import settings as settings_module


def reset_env_vars():
    # This is the tokenless reseed: principal_source=disabled means no
    # token is required. The AuthSettings validator rejects
    # permissions_enabled=true together with principal_source=disabled, so
    # permissions stay NOT enabled here. (The authenticated jwt +
    # permissions baseline lives in the module-level mock_auth_settings()
    # call above.) Aggregation is single-gate: there is no
    # storage-permissions path, so no storage env vars or YAML to seed.
    os.environ["OMNI_EVENTS_PRINCIPAL_SOURCE"] = PrincipalSource.DISABLED.value
    os.environ["OMNI_EVENTS_PERMISSIONS_ENABLED"] = "false"

    env_vars_to_del = [
        "OMNI_EVENTS_GRPC_PORT",
        "OMNI_EVENTS_PERMISSIONS_ENDPOINT",
    ]

    for env_var in env_vars_to_del:
        try:
            del os.environ[env_var]
        except KeyError:
            pass

    importlib.reload(settings_module)


from nvidia.omniverse.notifications.publisher.v1beta import event_publisher_pb2_grpc

from nvidia.omniverse.notifications.publisher.v1beta.event_publisher_pb2 import (
    Event,
    EventResource,
)

# Event types both APIs refuse for their grammar alone: each is non-empty and
# within the length limit, but is not a full match of ``EVENT_TYPE_PATTERN``.
# The unit tests of the check, of the access-log extractors and the integration
# tests of both transports share this one table, so a case added here reaches
# all of them.
OFF_GRAMMAR_TYPES = [
    pytest.param("a@b", id="at-sign"),
    pytest.param("a b", id="space"),
    pytest.param("é", id="non-ascii"),
    # notification-common's routing would refuse a "/" per event at publish,
    # leaving the rest of a batch published; the grammar refuses the whole
    # request before anything is published.
    pytest.param("a/b", id="slash"),
    # Python's ``$`` also matches before a trailing newline, so this catches
    # ``re.match`` used in place of ``re.fullmatch``.
    pytest.param("abc\n", id="trailing-newline"),
]

# An off-grammar type shaped like an email address: caller text that no
# refusal message, log line or access record may quote.
EMAIL_SHAPED_TYPE = "user@example.com"


@pytest.fixture
def message_of_size():
    """Return a builder for a message whose JSON encoding is exactly ``size`` bytes.

    The message is ``{"k": "<padding>"}``, measured as the message-size limit
    measures it (``json.dumps`` with its defaults).
    """
    overhead = len(json.dumps({"k": ""}))

    def _build(size: int) -> dict:
        return {"k": "x" * (size - overhead)}

    return _build


def make_timestamp():
    ts = Timestamp()
    ts.FromSeconds(int(time.time()))
    return ts


@pytest.fixture
def mocked_omni_event(freezer):
    freezer.move_to("2024-10-23 00:00:00")
    occurred_at = datetime.datetime.now(datetime.UTC).isoformat().replace("+00:00", "Z")

    return OmniEvent(
        event_type="test-event",
        message={"body": "test message"},
        occurred_at=occurred_at,
        resource_id="test-resource-id",
    )


@pytest.fixture
def mocked_event(freezer):
    freezer.move_to("2024-10-23")

    return Event(
        event_type="test-event",
        resource=EventResource(resource_id="test-resource-id"),
        message={"body": "test message"},
        occurred_at=make_timestamp(),
    )


@pytest_asyncio.fixture(autouse=True, scope="function")
async def before_each(mocked_omni_event, mocker):
    mocker.patch.object(aio_pika, "connect_robust", autospec=True)


def listen(server: grpc.aio.Server) -> str:
    """Add a listener on a loopback port the kernel picks; return the address
    to dial.

    The explicit IPv4 address gives one listener. `localhost:0` would give two,
    the second bound to the first's port by number, and so able to join a
    listener another process holds on that port.
    """
    port = server.add_insecure_port("127.0.0.1:0")
    return f"127.0.0.1:{port}"


@asynccontextmanager
async def serving(server_interceptors: list):
    """Serve the publishing service with the given interceptors; yield the
    address to dial.

    Several test runs share one host's loopback, so the server listens on a
    port the kernel picks rather than a fixed one, and `grpc.so_reuseport=0`
    keeps any other socket off that port. gRPC otherwise binds with
    SO_REUSEPORT, and a second server on the same port silently takes a share
    of its connections, so a test's calls could reach another run's server.
    Dial the yielded address: it is the only one the server listens on. The
    server is stopped on the way out.
    """
    from app.grpc.event_aggregation_servicer import EventAggregationServicer

    server = grpc.aio.server(
        interceptors=server_interceptors, options=[("grpc.so_reuseport", 0)]
    )

    event_publisher_pb2_grpc.add_EventPublishingServiceServicer_to_server(
        EventAggregationServicer(), server
    )

    address = listen(server)

    await server.start()
    try:
        yield address
    finally:
        await server.stop(None)


@pytest_asyncio.fixture
async def grpc_server():
    """Serve the publishing service; yield the address to dial."""
    async with serving(await interceptors.get_interceptors()) as address:
        yield address


@pytest_asyncio.fixture
async def event_aggregation_stub(grpc_server):
    async with insecure_channel(grpc_server) as c:
        yield event_publisher_pb2_grpc.EventPublishingServiceStub(c)
