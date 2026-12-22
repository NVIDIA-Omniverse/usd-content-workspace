# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
A non-durable gRPC stream's filter updates, end to end: each later message
that names a filter set writes one request-message record at its stream
position, listing the new set only: a message that names only the previous
set lists no groups. A message that names no set writes none.
"""

import pytest
import pytest_asyncio

from nvidia.omniverse.notifications.consumer.v1beta.event_consumer_pb2 import (
    ConsumeNonDurableEventsRequest,
)
from tests.app.grpc.event_consumer_servicer.rpcs import filter_update_rig
from tests.app.lib.observability.access_log_hooks.calls import (
    NEVER_RECORDED,
    SENTINEL_FOLDER,
    SENTINEL_PREVIOUS_FOLDER,
    SENTINEL_PREVIOUS_USER,
    SENTINEL_USER,
    listed_groups_params,
    message_records,
    params,
    proto_filter_group,
    requests_of,
    settle,
)
from tests.fixtures.reconnect_token import RECONNECT_TOKEN

#: The folders the opening request and the second update name.
OPENING_FOLDER = f"/Projects/{SENTINEL_USER}/opening/"
SECOND_FOLDER = f"/Projects/{SENTINEL_USER}/second/"


def _update(folder: str) -> ConsumeNonDurableEventsRequest:
    """An update to watch ``folder``, as a client sends one mid-stream."""
    return ConsumeNonDurableEventsRequest(
        filter_groups=[proto_filter_group(folder)],
        previous_filter_groups=[proto_filter_group(SENTINEL_PREVIOUS_FOLDER)],
        reconnect_token=RECONNECT_TOKEN,
    )


#: A message that names no filter set: not an update.
NO_SET = ConsumeNonDurableEventsRequest(reconnect_token=RECONNECT_TOKEN)

#: An update that names only the previous set, and so no new groups.
PREVIOUS_ONLY = ConsumeNonDurableEventsRequest(
    previous_filter_groups=[proto_filter_group(SENTINEL_PREVIOUS_FOLDER)],
    reconnect_token=RECONNECT_TOKEN,
)


@pytest_asyncio.fixture
async def records(grpc_stub, access_records, mocker):
    """
    Open a stream on a working consumer, send two updates around a message
    naming no set, then an update naming only the previous set, half-close,
    and return every record the stream wrote.
    """
    filter_update_rig(mocker)

    await settle(
        grpc_stub.ConsumeNonDurableEvents(
            requests_of(
                ConsumeNonDurableEventsRequest(
                    filter_groups=[proto_filter_group(OPENING_FOLDER)]
                ),
                _update(SENTINEL_FOLDER),
                NO_SET,
                _update(SECOND_FOLDER),
                PREVIOUS_ONLY,
            )
        )
    )
    # The opening, three update records and the closing one.
    return await access_records.wait_for(5)


@pytest.mark.asyncio
class TestFilterUpdateRecords:
    """One record per update, at its position, with the new set only."""

    async def test_each_update_writes_a_record_at_its_position(self, records):
        assert [r["request"]["index"] for r in message_records(records)] == [
            1,
            3,
            4,
        ]

    async def test_a_record_lists_the_new_groups(self, records):
        assert params(message_records(records)[0]) == listed_groups_params(
            SENTINEL_FOLDER
        )

    async def test_each_record_lists_its_own_update(self, records):
        assert params(message_records(records)[1]) == listed_groups_params(
            SECOND_FOLDER
        )

    async def test_an_update_naming_only_the_previous_set_lists_no_groups(
        self, records
    ):
        assert params(message_records(records)[2]) == listed_groups_params()

    async def test_an_update_naming_only_the_previous_set_omits_it(self, records):
        assert SENTINEL_PREVIOUS_USER not in str(message_records(records)[2])

    async def test_the_stream_writes_no_other_record(self, records, access_records):
        # Guards the gap check above: the opening, the three updates and the
        # closing record are all there is.
        assert len(access_records.accesses) == 5

    @pytest.mark.parametrize("param", ["reconnect_token", "previous_filter_groups"])
    async def test_no_update_record_names_the_param(self, records, param):
        assert not any(param in params(r) for r in message_records(records))

    async def test_no_update_record_carries_a_sentinel(self, records):
        text = str(message_records(records))

        assert not any(s in text for s in NEVER_RECORDED)
