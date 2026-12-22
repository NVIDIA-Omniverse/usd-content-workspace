# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The publish entry points log no event payload and no principal.

An event's message and resource can carry user identifiers and paths, and the
principal identifies the caller, so none of them may reach the logs, even at
DEBUG. Each entry point logs a summary instead: the first
`SUMMARY_EVENT_TYPE_CHARS` characters of the event type for a single publish,
and the event count for a batch.

One table drives the four entry points (REST and gRPC, single and batch
publish), as in test_authenticated_entry_points.py. The publisher is mocked,
so these rows pin the service's own logging, not notification-common's
Publisher's. Every captured record is checked, whichever logger wrote it.

A gRPC publish refused for its event type logs nothing that quotes the type,
which can be any text a caller sent: the summary is written only for a
validated event, and the refusal, which notification-common logs at ERROR,
names the field and the rule but not the type.

The gRPC server carries the test-only `calls_finished` barrier outside the
shared interceptor stack, and every row reads the logs only after awaiting it:
`context.abort` sends a refused call's status before the outer interceptors
finish, so without it a check that nothing logged quotes the type could read
too early and pass vacuously. See tests/integration_tests/calls_finished.py.
"""

import contextlib
import logging
from types import SimpleNamespace
from typing import Callable, NamedTuple

import pytest
import pytest_asyncio
from grpc.aio import AioRpcError
from notification_common.interceptors import interceptors

from app.grpc import event_aggregation_servicer
from app.lib.rabbitmq import publisher
from app.rest import routes
from tests.conftest import EMAIL_SHAPED_TYPE, serving
from tests.integration_tests.calls_finished import CallsFinished
from tests.integration_tests.conftest import (
    MESSAGE_SENTINEL,
    PRINCIPAL_SENTINEL,
    RESOURCE_SENTINEL,
    entry_point_params,
)

from nvidia.omniverse.notifications.publisher.v1beta.event_publisher_pb2 import (
    BatchPublishEventsRequest,
    PublishEventRequest,
)

# Every request's caller is the principal sentinel.
pytestmark = pytest.mark.usefixtures("sentinel_principal")

# The single-publish summary names only this many leading characters of the
# event type.
SUMMARY_EVENT_TYPE_CHARS = 64

# An event type longer than the summary keeps, so a summary that keeps more
# than the cap is told apart from one that cuts at it.
EVENT_TYPE = "logged." + "x" * 80 + ".event-type-tail"
assert len(EVENT_TYPE) > SUMMARY_EVENT_TYPE_CHARS


class Sentinel(NamedTuple):
    """One sentinel, and where it lands on the published event."""

    value: str
    published: Callable
    expected: object


SENTINELS = {
    "message": Sentinel(
        MESSAGE_SENTINEL, lambda event: event.message, {"note": MESSAGE_SENTINEL}
    ),
    "resource": Sentinel(
        RESOURCE_SENTINEL, lambda event: event.resource_id, RESOURCE_SENTINEL
    ),
    "principal": Sentinel(
        PRINCIPAL_SENTINEL,
        lambda event: event.principal_identity,
        PRINCIPAL_SENTINEL,
    ),
}


class EntryPoint(NamedTuple):
    """One publish entry point, described so a single table drives both
    transports.

    `call` sends the sentinel event through it; `publisher_method` names the
    broker call it publishes through; `logger` is the logger its summary is
    written to.
    """

    call: Callable
    publisher_method: str
    logger: logging.Logger


async def _rest_publish_event(rig: SimpleNamespace) -> None:
    rig.client.post(
        "/api/v1beta/events",
        json={"event": rig.rest_event(EVENT_TYPE)},
        headers=rig.headers,
    )


async def _rest_batch_publish_events(rig: SimpleNamespace) -> None:
    rig.client.post(
        "/api/v1beta/events/batch",
        json={"events": [rig.rest_event(EVENT_TYPE)]},
        headers=rig.headers,
    )


async def _grpc_publish_event(rig: SimpleNamespace) -> None:
    await rig.stub.PublishEvent(
        PublishEventRequest(event=rig.grpc_event(EVENT_TYPE)), metadata=rig.metadata
    )


async def _grpc_batch_publish_events(rig: SimpleNamespace) -> None:
    await rig.stub.BatchPublishEvents(
        BatchPublishEventsRequest(events=[rig.grpc_event(EVENT_TYPE)]),
        metadata=rig.metadata,
    )


SINGLE_ENTRY_POINTS = {
    "rest publish": EntryPoint(_rest_publish_event, "publish", routes.logger),
    "grpc PublishEvent": EntryPoint(
        _grpc_publish_event, "publish", event_aggregation_servicer.logger
    ),
}

BATCH_ENTRY_POINTS = {
    "rest batch publish": EntryPoint(
        _rest_batch_publish_events, "batch_publish", routes.logger
    ),
    "grpc BatchPublishEvents": EntryPoint(
        _grpc_batch_publish_events,
        "batch_publish",
        event_aggregation_servicer.logger,
    ),
}

ENTRY_POINTS = {**SINGLE_ENTRY_POINTS, **BATCH_ENTRY_POINTS}


@pytest.fixture
def broker(mocker, successful_result):
    """Publish successfully on both paths, and return the two mocks."""
    return {
        "publish": mocker.patch.object(
            publisher, "publish", autospec=True, return_value=successful_result
        ),
        "batch_publish": mocker.patch.object(
            publisher,
            "batch_publish",
            autospec=True,
            return_value=[successful_result],
        ),
    }


@pytest.fixture
def calls_finished():
    """Return the barrier a test awaits before reading a gRPC call's logs."""
    return CallsFinished()


@pytest_asyncio.fixture
async def grpc_server(calls_finished):
    """Serve gRPC with the shared fixture's interceptors, inside the test's
    `calls_finished` barrier; yield the address to dial."""
    server_interceptors = await interceptors.get_interceptors()
    async with serving([calls_finished, *server_interceptors]) as address:
        yield address


@pytest.fixture
def send_at_debug(caplog, rig, broker, calls_finished):
    """Return a sender that runs a driver with DEBUG logs captured.

    The driver takes the rig and sends one call, such as an entry point's
    `call`; the sender returns the records captured once the server has
    finished the call.
    """

    async def _send(driver: Callable) -> list[logging.LogRecord]:
        caplog.set_level(logging.DEBUG)
        await driver(rig)
        await calls_finished.wait()
        return caplog.records

    return _send


def _summary_messages(records, entry_point: EntryPoint) -> list[str]:
    """The messages the entry point's own logger wrote."""
    return [r.getMessage() for r in records if r.name == entry_point.logger.name]


def _published_event(broker, entry_point: EntryPoint):
    """The one event the entry point handed to the publisher."""
    published = broker[entry_point.publisher_method].call_args[0][0]
    return published if entry_point.publisher_method == "publish" else published[0]


@pytest.mark.asyncio
class TestPublishEntryPointLogging:
    @pytest.mark.parametrize("entry_point", entry_point_params(ENTRY_POINTS))
    @pytest.mark.parametrize("sentinel", SENTINELS.values(), ids=list(SENTINELS))
    async def test_no_record_carries_the_sentinel(
        self, send_at_debug, entry_point, sentinel
    ):
        records = await send_at_debug(entry_point.call)

        assert [
            r.getMessage() for r in records if sentinel.value in r.getMessage()
        ] == []

    @pytest.mark.parametrize("entry_point", entry_point_params(ENTRY_POINTS))
    @pytest.mark.parametrize("sentinel", SENTINELS.values(), ids=list(SENTINELS))
    async def test_published_event_carries_the_sentinel(
        self, send_at_debug, broker, entry_point, sentinel
    ):
        # Keeps the row above from passing because the sentinel never reached
        # the handler, for example if the principal seam moved.
        await send_at_debug(entry_point.call)

        assert sentinel.published(_published_event(broker, entry_point)) == (
            sentinel.expected
        )

    @pytest.mark.parametrize("entry_point", entry_point_params(ENTRY_POINTS))
    async def test_entry_point_logs_a_summary(self, send_at_debug, entry_point):
        # Keeps the sentinel rows above from passing on a capture that saw
        # nothing at all.
        records = await send_at_debug(entry_point.call)

        assert _summary_messages(records, entry_point) != []

    @pytest.mark.parametrize("entry_point", entry_point_params(SINGLE_ENTRY_POINTS))
    async def test_summary_names_the_leading_event_type_characters(
        self, send_at_debug, entry_point
    ):
        records = await send_at_debug(entry_point.call)
        leading = EVENT_TYPE[:SUMMARY_EVENT_TYPE_CHARS]

        assert any(leading in m for m in _summary_messages(records, entry_point))

    @pytest.mark.parametrize("entry_point", entry_point_params(SINGLE_ENTRY_POINTS))
    async def test_summary_omits_characters_past_the_cap(
        self, send_at_debug, entry_point
    ):
        # One character past the cap: any cut longer than the cap keeps it.
        # With the row above, which catches a shorter cut, this pins the cap.
        records = await send_at_debug(entry_point.call)
        past_the_cap = EVENT_TYPE[: SUMMARY_EVENT_TYPE_CHARS + 1]

        assert [
            m for m in _summary_messages(records, entry_point) if past_the_cap in m
        ] == []


async def _grpc_refused_publish_event(rig: SimpleNamespace) -> None:
    request = PublishEventRequest(event=rig.grpc_event(EMAIL_SHAPED_TYPE))
    with contextlib.suppress(AioRpcError):
        await rig.stub.PublishEvent(request, metadata=rig.metadata)


async def _grpc_refused_batch_publish_events(rig: SimpleNamespace) -> None:
    request = BatchPublishEventsRequest(events=[rig.grpc_event(EMAIL_SHAPED_TYPE)])
    with contextlib.suppress(AioRpcError):
        await rig.stub.BatchPublishEvents(request, metadata=rig.metadata)


REFUSED_GRPC_CALLS = {
    "grpc PublishEvent": _grpc_refused_publish_event,
    "grpc BatchPublishEvents": _grpc_refused_batch_publish_events,
}


@pytest.mark.asyncio
@pytest.mark.parametrize("call", entry_point_params(REFUSED_GRPC_CALLS))
class TestRefusedGrpcPublishLogging:
    """A gRPC call carrying an off-grammar type, which the servicer refuses."""

    async def test_no_record_quotes_the_type(self, send_at_debug, call):
        records = await send_at_debug(call)

        assert [
            r.getMessage() for r in records if EMAIL_SHAPED_TYPE in r.getMessage()
        ] == []

    async def test_the_refusal_is_logged(self, send_at_debug, call):
        # Keeps the row above from passing on a capture that never saw the
        # refusal, whose text is where a quoting message would show.
        records = await send_at_debug(call)

        assert any("event_type must match" in r.getMessage() for r in records)
