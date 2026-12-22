# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The API access records the publish entry points write, end to end.

The rig, the entry-point table and the readers of the records are shared by
this package's modules and live in its conftest.py. The extractor rules are
pinned row by row by the unit tests in
tests/app/lib/observability/test_access_log_hooks.py; these rows pin that the
hooks are registered on both transports and what the records hold. The
per-event outcomes are pinned in test_publishing_outcomes.py, the operation
filter in test_operation_filter.py, and the calls that write no record in
test_unlogged_calls.py.
"""

import contextlib
import json
from types import SimpleNamespace
from typing import NamedTuple

import grpc
import pytest
import pytest_asyncio
from grpc.aio import AioRpcError
from notification_common.access_log import headers as access_headers
from notification_common.config.common_settings import common_settings

from app.lib.limits import MAX_BATCH_EVENTS
from tests.conftest import EMAIL_SHAPED_TYPE
from tests.integration_tests.access_records.conftest import (
    BATCH_ENTRY_POINTS,
    BATCH_PUBLISH_EVENTS,
    ENTRY_POINTS,
    EVENT_TYPE,
    GRPC_BATCH_PUBLISH,
    GRPC_ENTRY_POINTS,
    GRPC_PUBLISH,
    OTHER_EVENT_TYPE,
    PUBLISH_EVENT,
    REST_BATCH_PATH,
    REST_BATCH_PUBLISH,
    REST_PUBLISH_PATH,
    STATUS_INVALID_ARGUMENT,
    THIRD_EVENT_TYPE,
    expected_request,
    grpc_batch,
    grpc_error,
    oversize_body,
    requests_of,
)
from tests.integration_tests.conftest import (
    MESSAGE_SENTINEL,
    PRINCIPAL_SENTINEL,
    RESOURCE_SENTINEL,
    entry_point_params,
)

from nvidia.omniverse.notifications.publisher.v1beta.event_publisher_pb2 import (
    PublishEventRequest,
)

# The gRPC core's default cap on an inbound message, which neither the service
# nor notification-common raises.
GRPC_MAX_RECEIVE_BYTES = 4 * 1024 * 1024

# The chunk size of a chunked REST body.
STREAM_CHUNK_BYTES = 1024 * 1024

# What gRPC core says when it refuses an inbound message over its cap. A cap on
# the client's own send would refuse with the same status but other text.
GRPC_RECEIVE_CAP_DETAIL = "Received message larger than max"

# A header map with a credential entry, which the library drops, beside an
# ordinary one, which it copies. Both transports send a user agent.
CREDENTIAL_FIELD = "auth"
COPIED_FIELD = "ua"
HEADER_MAP = {CREDENTIAL_FIELD: "authorization", COPIED_FIELD: "user-agent"}

# The params of a sentinel event whose type is left out: its resource ID,
# which is the resource sentinel.
RESOURCE_ONLY_PARAMS = {"resource_id": RESOURCE_SENTINEL}


def _params(event_type: str) -> dict:
    """The params of a sentinel event of a grammar-valid type."""
    return {"event_type": event_type, **RESOURCE_ONLY_PARAMS}


def _without_resource_id(record: dict) -> dict:
    """The record with its `request.params.resource_id` taken out."""
    params = record.get("request", {}).get("params", {})
    params.pop("resource_id", None)
    return record


@pytest.mark.asyncio
@pytest.mark.parametrize("entry_point", entry_point_params(ENTRY_POINTS))
class TestRecordOfAPublish:
    """A publish of one valid event writes one record naming it.

    The record names the same operation on both transports, and its params
    hold the event's type and resource ID, and nothing else of the event.
    """

    async def test_names_the_operation(self, send, entry_point):
        records = await send(entry_point, [EVENT_TYPE])

        assert [r["operation"] for r in records] == [entry_point.operation]

    async def test_names_the_endpoint(self, send, entry_point):
        records = await send(entry_point, [EVENT_TYPE])

        assert [r["endpoint"] for r in records] == [entry_point.endpoint]

    async def test_records_the_event_type_and_resource_id(self, send, entry_point):
        records = await send(entry_point, [EVENT_TYPE])

        assert requests_of(records) == [
            expected_request(entry_point, 0, _params(EVENT_TYPE))
        ]

    async def test_records_the_call_s_success(self, send, entry_point):
        records = await send(entry_point, [EVENT_TYPE])

        assert [r["response"]["status"] for r in records] == [entry_point.ok]

    @pytest.mark.parametrize(
        "sentinel",
        [MESSAGE_SENTINEL, PRINCIPAL_SENTINEL],
        ids=["message", "principal"],
    )
    async def test_no_record_carries_the_sentinel(
        self, rig, access_lines, calls_finished, entry_point, sentinel
    ):
        # The rows above keep this from passing on a call that wrote nothing.
        await entry_point.send(rig, [EVENT_TYPE])
        await calls_finished.wait()

        assert [line for line in access_lines() if sentinel in line] == []

    async def test_carries_the_resource_sentinel_only_as_the_resource_id(
        self, send, entry_point
    ):
        # The resource ID is recorded, by a user decision of 2026-11-17, but
        # only as `request.params.resource_id`. The row that records the type
        # and resource ID keeps this from passing on a call that wrote nothing.
        records = await send(entry_point, [EVENT_TYPE])

        assert [
            RESOURCE_SENTINEL in json.dumps(_without_resource_id(r)) for r in records
        ] == [False]


@pytest.mark.asyncio
@pytest.mark.parametrize("entry_point", entry_point_params(ENTRY_POINTS))
class TestRecordHeaderFields:
    """A header map entry copies its header onto the call's records, except a
    credential header, which is never copied, even when mapped."""

    @pytest.fixture(autouse=True)
    def header_map(self, mocker):
        # The library reads the map once and caches it, so the cache is
        # cleared around the patch.
        mocker.patch.object(common_settings, "access_log_headers", HEADER_MAP)
        access_headers.effective_header_map.cache_clear()
        yield
        access_headers.effective_header_map.cache_clear()

    async def test_copies_the_mapped_header(self, send, entry_point):
        # Keeps the row below from passing because no header was copied at all.
        records = await send(entry_point, [EVENT_TYPE])

        assert [COPIED_FIELD in r for r in records] == [True]

    async def test_no_record_carries_the_credential(
        self, rig, access_lines, calls_finished, mock_auth_token, entry_point
    ):
        await entry_point.send(rig, [EVENT_TYPE])
        await calls_finished.wait()

        assert [line for line in access_lines() if mock_auth_token in line] == []


@pytest.mark.asyncio
class TestRecordsOfABatch:
    """A batch within the cap writes one record per event, in order."""

    @pytest.mark.parametrize("entry_point", entry_point_params(BATCH_ENTRY_POINTS))
    async def test_writes_one_record_per_event_indexed_by_position(
        self, send, entry_point
    ):
        records = await send(
            entry_point, [EVENT_TYPE, OTHER_EVENT_TYPE, THIRD_EVENT_TYPE]
        )

        assert requests_of(records) == [
            {"index": 0, "params": _params(EVENT_TYPE)},
            {"index": 1, "params": _params(OTHER_EVENT_TYPE)},
            {"index": 2, "params": _params(THIRD_EVENT_TYPE)},
        ]

    async def test_requests_are_the_same_on_both_transports(self, send):
        event_types = [EVENT_TYPE, OTHER_EVENT_TYPE]
        rest = requests_of(await send(REST_BATCH_PUBLISH, event_types))
        grpc_requests = requests_of(await send(GRPC_BATCH_PUBLISH, event_types))

        assert rest == grpc_requests

    @pytest.mark.parametrize("entry_point", entry_point_params(BATCH_ENTRY_POINTS))
    async def test_empty_batch_writes_one_record_with_empty_params(
        self, send, entry_point
    ):
        # Both transports answer an empty batch from the handler, so the call
        # writes one combined record, with no index.
        records = await send(entry_point, [])

        assert requests_of(records) == [{"params": {}}]


# Resource IDs the API accepts, at exactly the longest a record holds as
# written (8192 characters, each astral character written as a twelve-
# character pair of escapes) and one character over it.
AT_WRITTEN_LIMIT_ID = "\U0001f600" * 682 + "r" * 8
OVER_WRITTEN_LIMIT_ID = AT_WRITTEN_LIMIT_ID + "r"


@pytest.fixture
def rig_with_resource_id(rig):
    """Return a builder of the rig whose events carry the given resource ID."""

    def _build(resource_id: str) -> SimpleNamespace:
        def rest_event(event_type: str) -> dict:
            return {
                **rig.rest_event(event_type),
                "resource": {"resource_id": resource_id},
            }

        def grpc_event(event_type: str):
            event = rig.grpc_event(event_type)
            event.resource.resource_id = resource_id
            return event

        return SimpleNamespace(
            **{**vars(rig), "rest_event": rest_event, "grpc_event": grpc_event}
        )

    return _build


@pytest.mark.asyncio
@pytest.mark.parametrize("entry_point", entry_point_params(ENTRY_POINTS))
class TestRecordOfALongResourceId:
    """The written-length gate, against the line notification-common writes:
    an ID at the limit as written is recorded whole, one over it is left out.
    The rule's boundary cases are pinned row by row by the unit tests in
    tests/app/lib/observability/test_access_log_hooks.py."""

    async def test_records_an_id_at_the_written_limit_verbatim(
        self, rig_with_resource_id, access_lines, calls_finished, entry_point
    ):
        # The record writes the ID with its escapes, as json.dumps does.
        await entry_point.send(rig_with_resource_id(AT_WRITTEN_LIMIT_ID), [EVENT_TYPE])
        await calls_finished.wait()

        assert [json.dumps(AT_WRITTEN_LIMIT_ID) in line for line in access_lines()] == [
            True
        ]

    async def test_omits_an_id_one_over_the_written_limit(
        self, rig_with_resource_id, access_records_written, calls_finished, entry_point
    ):
        await entry_point.send(
            rig_with_resource_id(OVER_WRITTEN_LIMIT_ID), [EVENT_TYPE]
        )
        await calls_finished.wait()

        assert requests_of(access_records_written()) == [
            expected_request(entry_point, 0, {"event_type": EVENT_TYPE})
        ]


@pytest.mark.asyncio
class TestRecordOfAnOffGrammarGrpcEvent:
    """gRPC refuses an event type outside the grammar, and the call still
    writes its records: they leave the type out, keep the event's resource ID,
    and carry the refusal.

    The gRPC extractor runs before the servicer refuses the call, so it is
    what keeps the type out. REST refuses such a type in its model, before the
    handler, so its record carries no request at all.
    """

    async def test_publish_records_no_type(self, send):
        records = await send(GRPC_PUBLISH, [EMAIL_SHAPED_TYPE])

        assert requests_of(records) == [{"params": RESOURCE_ONLY_PARAMS}]

    async def test_publish_records_the_refusal(self, send):
        records = await send(GRPC_PUBLISH, [EMAIL_SHAPED_TYPE])

        assert [r["response"]["status"] for r in records] == [STATUS_INVALID_ARGUMENT]

    async def test_batch_keeps_the_event_s_place(self, send):
        records = await send(GRPC_BATCH_PUBLISH, [EVENT_TYPE, EMAIL_SHAPED_TYPE])

        assert requests_of(records) == [
            {"index": 0, "params": _params(EVENT_TYPE)},
            {"index": 1, "params": RESOURCE_ONLY_PARAMS},
        ]

    async def test_record_carries_the_error_the_client_reads(
        self, rig, access_records_written, calls_finished
    ):
        # The servicer refuses with a domain error (BadRequestError), whose
        # telemetry copy notification-common keeps equal to the client's
        # message, so the message must not quote the type; the row below
        # checks that it does not.
        error = await grpc_error(
            rig.stub.PublishEvent(
                PublishEventRequest(event=rig.grpc_event(EMAIL_SHAPED_TYPE)),
                metadata=rig.metadata,
            )
        )
        await calls_finished.wait()

        assert [
            r["response"]["detail"]["message"] for r in access_records_written()
        ] == [error.details()]

    @pytest.mark.parametrize("entry_point", entry_point_params(GRPC_ENTRY_POINTS))
    async def test_no_record_quotes_the_type(
        self, rig, access_lines, calls_finished, entry_point
    ):
        # Each call writes exactly one record, so this fails on a call that
        # wrote none as well as on a record that quotes the type.
        await entry_point.send(rig, [EMAIL_SHAPED_TYPE])
        await calls_finished.wait()

        assert [EMAIL_SHAPED_TYPE in line for line in access_lines()] == [False]


@pytest.mark.asyncio
class TestRecordOfAnOverCapBatch:
    """A batch over the cap writes one record, not one per event."""

    async def test_grpc_writes_one_record_with_empty_params(self, send):
        # The servicer refuses the call, so its record carries the refusal.
        records = await send(GRPC_BATCH_PUBLISH, [EVENT_TYPE] * (MAX_BATCH_EVENTS + 1))

        assert [(r.get("request"), r["response"]["status"]) for r in records] == [
            ({"params": {}}, STATUS_INVALID_ARGUMENT)
        ]

    async def test_grpc_record_carries_the_error_the_client_reads(
        self, rig, access_records_written, calls_finished
    ):
        # The servicer refuses with a domain error (BadRequestError), whose
        # telemetry copy notification-common keeps equal to the client's
        # message.
        error = await grpc_error(
            rig.stub.BatchPublishEvents(
                grpc_batch(rig, [EVENT_TYPE] * (MAX_BATCH_EVENTS + 1)),
                metadata=rig.metadata,
            )
        )
        await calls_finished.wait()

        assert [
            r["response"]["detail"]["message"] for r in access_records_written()
        ] == [error.details()]

    async def test_rest_writes_one_call_level_record(self, send):
        # The model refuses the body before the handler, so the record carries
        # no request at all.
        records = await send(REST_BATCH_PUBLISH, [EVENT_TYPE] * (MAX_BATCH_EVENTS + 1))

        assert [(r.get("request"), r["response"]["status"]) for r in records] == [
            (None, 422)
        ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("publishing_refused")
class TestRecordOfAGrpcPermissionRefusal:
    """A gRPC call refused for permission records the exception's class, not
    the text the client reads.

    The client's text quotes the refused event type. Only a type within the
    grammar reaches the permission check, but whatever the text holds, for a
    non-domain `PermissionError` notification-common gives the record a
    telemetry copy of the message that names only the exception's class
    (`ErrorDetails.telemetry_message`). What the client receives is unchanged.
    """

    @pytest_asyncio.fixture
    async def refused(self, rig, access_records_written, calls_finished):
        error = await grpc_error(
            rig.stub.PublishEvent(
                PublishEventRequest(event=rig.grpc_event(EVENT_TYPE)),
                metadata=rig.metadata,
            )
        )
        await calls_finished.wait()
        return error, access_records_written()

    async def test_record_carries_the_exception_class(self, refused):
        _, records = refused

        assert [r["response"]["detail"]["message"] for r in records] == [
            "PermissionError"
        ]

    async def test_response_does_not_quote_the_event_type(self, refused):
        # Only the response is checked: the record's request params hold the
        # type on purpose, and only when it is grammar-valid.
        _, records = refused

        assert [EVENT_TYPE in json.dumps(r["response"]) for r in records] == [False]

    async def test_client_still_reads_the_full_text(self, refused):
        # Keeps the rows above from passing because the refusal lost its text.
        error, _ = refused

        assert error.details() == f"Not allowed to publish events of type {EVENT_TYPE}"


@pytest.mark.asyncio
class TestWhenAccessRecordsAreOff:
    @pytest.fixture
    def access_records_enabled(self):
        return False

    @pytest.mark.parametrize("entry_point", entry_point_params(ENTRY_POINTS))
    async def test_writes_no_record(self, send, entry_point):
        assert await send(entry_point, [EVENT_TYPE]) == []


def _chunks(body: bytes):
    """Yield the body in chunks, so the client sends it with no content-length."""
    for start in range(0, len(body), STREAM_CHUNK_BYTES):
        end = start + STREAM_CHUNK_BYTES
        yield body[start:end]


class OversizeRoute(NamedTuple):
    path: str
    envelope_key: str
    operation: str


OVERSIZE_ROUTES = {
    "publish": OversizeRoute(REST_PUBLISH_PATH, "event", PUBLISH_EVENT),
    "batch": OversizeRoute(REST_BATCH_PATH, "events", BATCH_PUBLISH_EVENTS),
}


class TestRecordOfAnOversizeRestBody:
    """A body over the cap writes one call-level record carrying the 413's
    detail, whether its size is declared or counted as it arrives."""

    @pytest.mark.parametrize("chunked", [False, True], ids=["declared", "chunked"])
    @pytest.mark.parametrize(
        "route", list(OVERSIZE_ROUTES.values()), ids=list(OVERSIZE_ROUTES)
    )
    def test_writes_one_record_with_the_413_detail(
        self,
        post_raw_body,
        sentinel_rest_event,
        auth_headers,
        access_records_written,
        route,
        chunked,
    ):
        body = oversize_body(route.envelope_key, sentinel_rest_event(EVENT_TYPE))
        response = post_raw_body(
            route.path, _chunks(body) if chunked else body, auth_headers
        )

        assert access_records_written() == [
            {
                "transport": "REST",
                "operation": route.operation,
                "endpoint": f"POST {route.path}",
                "response": {
                    "status": 413,
                    "detail": {"message": response.json()["detail"]},
                },
            }
        ]


@pytest.mark.asyncio
class TestRecordOfAnOversizeGrpcMessage:
    """A request over gRPC's inbound cap writes no record: the gRPC core
    refuses it before the request deserializer and the handler run, which is
    where the library writes a unary call's record."""

    @pytest.fixture
    def oversize_request(self, sentinel_grpc_event) -> PublishEventRequest:
        event = sentinel_grpc_event(EVENT_TYPE)
        event.message.update({"padding": "x" * GRPC_MAX_RECEIVE_BYTES})
        return PublishEventRequest(event=event)

    async def test_is_refused_by_the_server_s_receive_cap(self, rig, oversize_request):
        # Keeps the row below from passing on a call that never reached the
        # server: a cap on the client's own send gives the same status, but
        # not this text.
        with pytest.raises(AioRpcError) as exc_info:
            await rig.stub.PublishEvent(oversize_request, metadata=rig.metadata)

        assert (
            exc_info.value.code(),
            GRPC_RECEIVE_CAP_DETAIL in exc_info.value.details(),
        ) == (
            grpc.StatusCode.RESOURCE_EXHAUSTED,
            True,
        )

    async def test_writes_no_record(
        self, rig, oversize_request, access_records_written, calls_finished
    ):
        with contextlib.suppress(AioRpcError):
            await rig.stub.PublishEvent(oversize_request, metadata=rig.metadata)
        await calls_finished.wait()

        assert access_records_written() == []
