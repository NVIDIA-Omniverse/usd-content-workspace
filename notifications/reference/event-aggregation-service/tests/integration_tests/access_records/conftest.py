# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The rig the access-record modules share: the entry-point table, the
servers and the readers of the records written.

With access records on, notification-common writes each record to stdout as
one JSON line, `{"type": "access", "access": {...}}`, without going through
logging, so these modules read the records from the captured stdout. The REST
app is the real one, and the gRPC server is built as the service builds it:
its interceptors come from `get_interceptors` with the access-log hooks that
`GrpcServer.access_log_hooks()` returns. The access-records switch is set
before that call, because `get_interceptors` reads it only then.

The gRPC server also carries one test-only interceptor, outside the service's
own: the `calls_finished` barrier. Every row reads a gRPC call's records only
after awaiting it, because on a refused call `context.abort` sends the status
before the outer interceptors finish, so the client can hold the status before
the record is written. See tests/integration_tests/calls_finished.py.

One table drives the four entry points (REST and gRPC, single and batch
publish), as in test_request_logging.py. The publisher is mocked, so no broker
is needed; every event publishes successfully unless a row says otherwise.
Every request's caller is the principal sentinel, and every event carries the
message and resource sentinels.
"""

import contextlib
import json
from types import SimpleNamespace
from typing import Callable, NamedTuple

import grpc
import pytest
import pytest_asyncio
from grpc.aio import AioRpcError
from notification_common.config.common_settings import common_settings
from notification_common.interceptors import interceptors
from notification_common.permissions import permissions_client

from app.config.settings import settings
from app.lib.permissions import permissions
from app.lib.rabbitmq import publisher
from app.main import GrpcServer
from tests.conftest import serving
from tests.integration_tests.calls_finished import CallsFinished

from nvidia.omniverse.notifications.publisher.v1beta.event_publisher_pb2 import (
    BatchPublishEventsRequest,
    PublishEventRequest,
)

# Grammar-valid event types, distinct so a record that names the wrong event
# shows.
EVENT_TYPE = "storage.file.created"
OTHER_EVENT_TYPE = "storage.file.deleted"
THIRD_EVENT_TYPE = "storage.folder.created"

PUBLISH_EVENT = "publish_event"
BATCH_PUBLISH_EVENTS = "batch_publish_events"

REST_PUBLISH_PATH = "/api/v1beta/events"
REST_BATCH_PATH = "/api/v1beta/events/batch"
GRPC_SERVICE = "/nvidia.omniverse.notifications.publisher.v1beta.EventPublishingService"

STATUS_OK = grpc.StatusCode.OK.value[0]
STATUS_INVALID_ARGUMENT = grpc.StatusCode.INVALID_ARGUMENT.value[0]


class EntryPoint(NamedTuple):
    """One publish entry point, described so a single table drives both
    transports.

    `send` publishes one event per given type through it; `operation` and
    `endpoint` are what its records name; `indexed` says whether its records
    carry `request.index`, which only an unwound batch does; `ok` is the
    status its records carry for a call that succeeded, and `ok_detail` the
    `response.detail` keys the library writes beside the service's own on
    such a call.
    """

    send: Callable
    operation: str
    endpoint: str
    indexed: bool
    ok: int
    ok_detail: dict


async def _rest_publish(rig: SimpleNamespace, event_types: list) -> None:
    (event_type,) = event_types
    rig.client.post(
        REST_PUBLISH_PATH,
        json={"event": rig.rest_event(event_type)},
        headers=rig.headers,
    )


async def _rest_batch_publish(rig: SimpleNamespace, event_types: list) -> None:
    rig.client.post(
        REST_BATCH_PATH,
        json={"events": [rig.rest_event(t) for t in event_types]},
        headers=rig.headers,
    )


async def _grpc_publish(rig: SimpleNamespace, event_types: list) -> None:
    (event_type,) = event_types
    request = PublishEventRequest(event=rig.grpc_event(event_type))
    # A refused call still writes its record; the refusal is not under test.
    with contextlib.suppress(AioRpcError):
        await rig.stub.PublishEvent(request, metadata=rig.metadata)


async def _grpc_batch_publish(rig: SimpleNamespace, event_types: list) -> None:
    with contextlib.suppress(AioRpcError):
        await rig.stub.BatchPublishEvents(
            grpc_batch(rig, event_types), metadata=rig.metadata
        )


def grpc_batch(rig: SimpleNamespace, event_types: list) -> BatchPublishEventsRequest:
    """A gRPC batch of one sentinel event per type."""
    return BatchPublishEventsRequest(events=[rig.grpc_event(t) for t in event_types])


async def grpc_error(call) -> AioRpcError:
    """Await a gRPC call that must fail, and return its error."""
    with pytest.raises(AioRpcError) as exc_info:
        await call
    return exc_info.value


REST_PUBLISH = EntryPoint(
    _rest_publish,
    PUBLISH_EVENT,
    f"POST {REST_PUBLISH_PATH}",
    indexed=False,
    ok=200,
    ok_detail={},
)
REST_BATCH_PUBLISH = EntryPoint(
    _rest_batch_publish,
    BATCH_PUBLISH_EVENTS,
    f"POST {REST_BATCH_PATH}",
    indexed=True,
    ok=200,
    ok_detail={},
)
GRPC_PUBLISH = EntryPoint(
    _grpc_publish,
    PUBLISH_EVENT,
    f"{GRPC_SERVICE}/PublishEvent",
    indexed=False,
    ok=STATUS_OK,
    ok_detail={"code": "OK"},
)
GRPC_BATCH_PUBLISH = EntryPoint(
    _grpc_batch_publish,
    BATCH_PUBLISH_EVENTS,
    f"{GRPC_SERVICE}/BatchPublishEvents",
    indexed=True,
    ok=STATUS_OK,
    ok_detail={"code": "OK"},
)

ENTRY_POINTS = {
    "rest publish": REST_PUBLISH,
    "rest batch publish": REST_BATCH_PUBLISH,
    "grpc PublishEvent": GRPC_PUBLISH,
    "grpc BatchPublishEvents": GRPC_BATCH_PUBLISH,
}

SINGLE_ENTRY_POINTS = {
    "rest publish": REST_PUBLISH,
    "grpc PublishEvent": GRPC_PUBLISH,
}

BATCH_ENTRY_POINTS = {
    "rest batch publish": REST_BATCH_PUBLISH,
    "grpc BatchPublishEvents": GRPC_BATCH_PUBLISH,
}

GRPC_ENTRY_POINTS = {
    "grpc PublishEvent": GRPC_PUBLISH,
    "grpc BatchPublishEvents": GRPC_BATCH_PUBLISH,
}


def oversize_body(envelope_key: str, event: dict) -> bytes:
    """Return a valid publish body one byte over the REST cap.

    The body is padded with JSON whitespace, so it is refused for its size
    alone.
    """
    events = [event] if envelope_key == "events" else event
    body = json.dumps({envelope_key: events}).encode()
    return body + b" " * (settings.rest_max_request_bytes + 1 - len(body))


def expected_request(entry_point: EntryPoint, index: int, params: dict) -> dict:
    """The `request` object of the record of the event at `index`."""
    if entry_point.indexed:
        return {"index": index, "params": params}
    return {"params": params}


def requests_of(records: list[dict]) -> list:
    """Each record's `request` object, None for a call-level record."""
    return [record.get("request") for record in records]


@pytest.fixture(autouse=True)
def caller_is_the_principal_sentinel(sentinel_principal):
    """Resolve every request's caller to the principal sentinel."""


@pytest.fixture
def access_records_enabled():
    """Whether access records are on; a class overrides it to turn them off."""
    return True


@pytest.fixture(autouse=True)
def access_records(mocker, access_records_enabled):
    """Turn access records on, or off, for the whole test.

    The REST layer reads the switch on every request; the gRPC interceptors
    read it once, when `grpc_server` builds them, which depends on this.
    """
    mocker.patch.object(common_settings, "access_log_enabled", access_records_enabled)


@pytest.fixture
def calls_finished():
    """Return the barrier a test awaits before reading a gRPC call's records."""
    return CallsFinished()


@pytest_asyncio.fixture
async def grpc_server(access_records, calls_finished):
    """Serve gRPC with the interceptors and hooks the service builds itself,
    inside the test's `calls_finished` barrier; yield the address to dial."""
    server_interceptors = await interceptors.get_interceptors(
        access_log_hooks=GrpcServer.access_log_hooks()
    )
    async with serving([calls_finished, *server_interceptors]) as address:
        yield address


@pytest.fixture
def access_lines(capsys):
    """Return a reader of the access-record lines written to stdout so far."""

    def _read() -> list[str]:
        lines = []
        for line in capsys.readouterr().out.splitlines():
            try:
                parsed = json.loads(line)
            except ValueError:
                continue
            if isinstance(parsed, dict) and parsed.get("type") == "access":
                lines.append(line)
        return lines

    return _read


@pytest.fixture
def access_records_written(access_lines):
    """Return a reader of the `access` objects written to stdout so far."""

    def _read() -> list[dict]:
        return [json.loads(line)["access"] for line in access_lines()]

    return _read


@pytest.fixture(autouse=True)
def broker(mocker, successful_result):
    """Publish every event successfully on both paths; return the two mocks."""
    return SimpleNamespace(
        publish=mocker.patch.object(
            publisher, "publish", autospec=True, return_value=successful_result
        ),
        batch_publish=mocker.patch.object(
            publisher,
            "batch_publish",
            autospec=True,
            side_effect=lambda events: [successful_result] * len(events),
        ),
    )


@pytest.fixture
def publishing_refused(mocker, broker):
    """Refuse every publish for permission, on both publish paths.

    The service's own permission check runs, with permissions on and every
    event type refused, ahead of the mocked broker.
    """

    async def _check_then_publish(event):
        await permissions.raise_if_cant_publish({event.event_type})

    async def _check_then_batch_publish(events):
        await permissions.raise_if_cant_publish({e.event_type for e in events})

    mocker.patch.object(common_settings, "permissions_enabled", True)
    mocker.patch.object(permissions_client, "can", return_value=False)
    broker.publish.side_effect = _check_then_publish
    broker.batch_publish.side_effect = _check_then_batch_publish


@pytest.fixture
def send(rig, access_records_written, calls_finished):
    """Return a sender that publishes through an entry point and returns the
    access records the call wrote, once the server has finished the call."""

    async def _send(entry_point: EntryPoint, event_types: list) -> list[dict]:
        await entry_point.send(rig, event_types)
        await calls_finished.wait()
        return access_records_written()

    return _send
