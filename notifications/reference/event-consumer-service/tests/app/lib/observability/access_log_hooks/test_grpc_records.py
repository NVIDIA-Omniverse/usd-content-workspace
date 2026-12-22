# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The service's gRPC access records, end to end through an in-process server.

They pin what an operator reads on gRPC:

- the durable-queue operations record a valid ``queue_id`` in
  ``request.params``, and the durable consume streams nothing else;
- the non-durable stream's opening record lists the filter groups its first
  message names, never its ``reconnect_token`` or ``previous_filter_groups``,
  and lists a group with no filters only when the group names none;
- create lists the groups it creates the queue with, and update its
  ``new_filter_groups``, never its ``current_filter_groups``;
- no record carries a principal or a binding key.
"""

import pytest

from nvidia.omniverse.notifications.consumer.v1beta.event_consumer_pb2 import (
    ConsumeNonDurableEventsRequest,
    FilterGroup as ProtoFilterGroup,
    ResourceFilter as ProtoResourceFilter,
)
from tests.app.lib.observability.access_log_hooks.calls import (
    GRPC_DURABLE_OPERATIONS,
    GRPC_FILTER_SET_OPERATIONS,
    GRPC_OPERATIONS,
    GRPC_RECORD_COUNTS,
    INVALID_QUEUE_IDS,
    NEVER_RECORDED,
    QUEUE_ID,
    SENTINEL_EVENT_TYPE,
    SENTINEL_FOLDER,
    SENTINEL_PREVIOUS_FOLDER,
    SENTINEL_PREVIOUS_USER,
    listed_groups_params,
    params,
    proto_filter_group,
    requests_of,
    settle,
)
from tests.fixtures.reconnect_token import RECONNECT_TOKEN

_FILTER_TYPE = ProtoResourceFilter.FilterType

#: The gRPC calls whose records carry the queue id and nothing else.
QUEUE_ID_ONLY_OPERATIONS = (
    "consume_durable_events",
    "consume_durable_events_with_acks",
    "delete_durable_queue",
)


@pytest.fixture
def grpc_records(grpc_stub, access_records):
    """Make one call of ``operation`` and return the records it wrote."""

    async def _run(operation: str, **kwargs) -> list[dict]:
        await GRPC_OPERATIONS[operation](grpc_stub, **kwargs)
        return await access_records.wait_for(GRPC_RECORD_COUNTS[operation])

    return _run


@pytest.mark.asyncio
class TestGrpcQueueIdParams:
    """The durable-queue operations record a valid queue id on gRPC."""

    @pytest.mark.parametrize("operation", list(GRPC_DURABLE_OPERATIONS))
    async def test_the_params_carry_the_queue_id(self, grpc_records, operation):
        records = await grpc_records(operation)

        assert params(records[0])["queue_id"] == QUEUE_ID

    @pytest.mark.parametrize("operation", QUEUE_ID_ONLY_OPERATIONS)
    async def test_the_params_carry_nothing_else(self, grpc_records, operation):
        records = await grpc_records(operation)

        assert params(records[0]) == {"queue_id": QUEUE_ID}

    @pytest.mark.parametrize("queue_id", INVALID_QUEUE_IDS)
    @pytest.mark.parametrize("operation", QUEUE_ID_ONLY_OPERATIONS)
    async def test_an_invalid_id_records_no_params(
        self, grpc_records, operation, queue_id
    ):
        records = await grpc_records(operation, queue_id=queue_id)

        assert params(records[0]) == {}

    @pytest.mark.parametrize("operation", QUEUE_ID_ONLY_OPERATIONS)
    async def test_an_absent_id_records_no_params(self, grpc_records, operation):
        records = await grpc_records(operation, queue_id="")

        assert params(records[0]) == {}

    @pytest.mark.parametrize("queue_id", INVALID_QUEUE_IDS)
    @pytest.mark.parametrize("operation", GRPC_FILTER_SET_OPERATIONS)
    async def test_an_invalid_id_is_not_recorded_beside_the_groups(
        self, grpc_records, operation, queue_id
    ):
        # The exact params are pinned in TestGrpcFilterSetParams.
        records = await grpc_records(operation, queue_id=queue_id)

        assert "queue_id" not in params(records[0])

    @pytest.mark.parametrize("operation", GRPC_FILTER_SET_OPERATIONS)
    async def test_an_absent_id_is_not_recorded_beside_the_groups(
        self, grpc_records, operation
    ):
        records = await grpc_records(operation, queue_id="")

        assert "queue_id" not in params(records[0])


@pytest.mark.asyncio
class TestGrpcFilterSetParams:
    """
    Create lists the groups it creates the queue with, and update its
    ``new_filter_groups``, under ``filter_groups`` beside the queue id.
    """

    @pytest.mark.parametrize("operation", GRPC_FILTER_SET_OPERATIONS)
    async def test_the_params_list_the_groups(self, grpc_records, operation):
        records = await grpc_records(operation)

        assert params(records[0]) == {
            "queue_id": QUEUE_ID,
            **listed_groups_params(SENTINEL_FOLDER),
        }

    @pytest.mark.parametrize("operation", GRPC_FILTER_SET_OPERATIONS)
    async def test_an_invalid_id_still_lists_the_groups(self, grpc_records, operation):
        records = await grpc_records(operation, queue_id="bad id!")

        assert params(records[0]) == listed_groups_params(SENTINEL_FOLDER)

    async def test_an_update_never_records_its_current_groups(
        self, grpc_records, access_records
    ):
        await grpc_records("update_durable_queue")

        assert SENTINEL_PREVIOUS_FOLDER not in access_records.text()


async def _open_non_durable(stub, access_records, request) -> dict:
    """Open a non-durable stream with ``request``; return its opening record."""
    await settle(stub.ConsumeNonDurableEvents(requests_of(request)))
    records = await access_records.wait_for(2)
    return records[0]


@pytest.mark.asyncio
class TestGrpcNonDurableOpeningParams:
    """
    The non-durable stream's opening record lists the groups its first
    message names, in order, with the REST spelling of each filter type, and
    never the reconnect token or the previous groups.
    """

    async def test_the_opening_lists_the_groups(self, grpc_records):
        records = await grpc_records("consume_non_durable_events")

        assert params(records[0]) == listed_groups_params(SENTINEL_FOLDER)

    async def test_each_filter_type_is_spelled_as_on_rest(
        self, grpc_stub, access_records
    ):
        request = ConsumeNonDurableEventsRequest(
            filter_groups=[
                proto_filter_group("/eq/", filter_type=_FILTER_TYPE.FILTER_TYPE_EQ),
                proto_filter_group(
                    "/greedy/", filter_type=_FILTER_TYPE.FILTER_TYPE_STARTS_WITH_GREEDY
                ),
                proto_filter_group(
                    "/unspecified/", filter_type=_FILTER_TYPE.FILTER_TYPE_UNSPECIFIED
                ),
            ]
        )

        opening = await _open_non_durable(grpc_stub, access_records, request)

        assert [
            group["filters"][0]["filter_type"]
            for group in params(opening)["filter_groups"]
        ] == ["eq", "starts_with_greedy", "unspecified"]

    async def test_an_unknown_filter_type_is_left_out_and_counted(
        self, grpc_stub, access_records
    ):
        # The group's only filter is left out, so the group is not listed: a
        # group listed with no filters would read as the event type alone.
        request = ConsumeNonDurableEventsRequest(
            filter_groups=[proto_filter_group("/unknown/", filter_type=99)]
        )

        opening = await _open_non_durable(grpc_stub, access_records, request)

        assert params(opening) == {
            "filter_groups": [],
            "filter_group_count": 1,
            "filter_count": 1,
        }

    async def test_an_over_long_event_type_is_left_out_and_counted(
        self, grpc_stub, access_records
    ):
        request = ConsumeNonDurableEventsRequest(
            filter_groups=[proto_filter_group("/a/", event_type="e" * 1025)]
        )

        opening = await _open_non_durable(grpc_stub, access_records, request)

        assert params(opening) == {
            "filter_groups": [],
            "filter_group_count": 1,
            "filter_count": 1,
        }

    async def test_an_over_long_resource_id_is_left_out_and_counted(
        self, grpc_stub, access_records
    ):
        request = ConsumeNonDurableEventsRequest(
            filter_groups=[proto_filter_group("r" * 4097)]
        )

        opening = await _open_non_durable(grpc_stub, access_records, request)

        assert params(opening) == {
            "filter_groups": [],
            "filter_group_count": 1,
            "filter_count": 1,
        }

    async def test_a_group_naming_no_filters_is_listed_with_none(
        self, grpc_stub, access_records
    ):
        request = ConsumeNonDurableEventsRequest(
            filter_groups=[ProtoFilterGroup(event_type=SENTINEL_EVENT_TYPE)]
        )

        opening = await _open_non_durable(grpc_stub, access_records, request)

        assert params(opening) == {
            "filter_groups": [{"event_type": SENTINEL_EVENT_TYPE, "filters": []}],
            "filter_group_count": 1,
            "filter_count": 0,
        }

    @pytest.fixture
    def previous_only(self):
        """A first message that names only the previous set."""
        return ConsumeNonDurableEventsRequest(
            previous_filter_groups=[proto_filter_group(SENTINEL_PREVIOUS_FOLDER)],
            reconnect_token=RECONNECT_TOKEN,
        )

    async def test_an_opening_naming_only_the_previous_set_lists_no_groups(
        self, grpc_stub, access_records, previous_only
    ):
        opening = await _open_non_durable(grpc_stub, access_records, previous_only)

        assert params(opening) == listed_groups_params()

    async def test_an_opening_naming_only_the_previous_set_omits_it(
        self, grpc_stub, access_records, previous_only
    ):
        await _open_non_durable(grpc_stub, access_records, previous_only)

        assert SENTINEL_PREVIOUS_USER not in access_records.text()

    @pytest.mark.parametrize("param", ["reconnect_token", "previous_filter_groups"])
    async def test_the_opening_names_no_reconnect_param(self, grpc_records, param):
        records = await grpc_records("consume_non_durable_events")

        assert param not in params(records[0])

    async def test_the_token_appears_in_no_record(self, grpc_records, access_records):
        await grpc_records("consume_non_durable_events")

        assert RECONNECT_TOKEN not in access_records.text()


@pytest.mark.asyncio
class TestGrpcRecordsCarryNoSentinel:
    """
    No gRPC record carries the token, a set the records never read, a
    binding key or a principal.
    """

    @pytest.mark.parametrize("operation", list(GRPC_OPERATIONS))
    async def test_no_record_carries_a_sentinel(
        self, grpc_records, access_records, operation
    ):
        await grpc_records(operation)

        assert not any(s in access_records.text() for s in NEVER_RECORDED)
