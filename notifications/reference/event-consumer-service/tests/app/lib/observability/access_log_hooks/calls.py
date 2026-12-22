# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The capture, the requests and the shared names of the access-record tests.
pytest does not collect this module.
"""

import asyncio
import json

import grpc
import pytest

from app.lib.binding_keys import binding_keys_from_filters
from app.lib.models.filter_group import FilterGroup
from app.lib.models.filter_type import FilterType
from app.lib.models.resource_filter import ResourceFilter
from nvidia.omniverse.notifications.consumer.v1beta.event_consumer_pb2 import (
    ConsumeDurableEventsRequest,
    ConsumeDurableEventsWithAcksRequest,
    ConsumeNonDurableEventsRequest,
    CreateDurableQueueRequest,
    DeleteDurableQueueRequest,
    FilterGroup as ProtoFilterGroup,
    ManageDeadLetteredEventsRequest,
    ResourceFilter as ProtoResourceFilter,
    UpdateDurableQueueRequest,
)
from tests.app.lib.rabbitmq.mock_messages import MockMessageWithXDeath
from tests.fixtures.reconnect_token import RECONNECT_TOKEN

#: A durable queue id that passes the service's queue-id rule.
QUEUE_ID = "orders-queue.v1"

#: Ids the service refuses: a character outside the rule, and one past the
#: 200-character bound.
INVALID_QUEUE_IDS = [
    pytest.param("bad id!", id="bad-character"),
    pytest.param("q" * 201, id="too-long"),
]

#: A user name, as a storage path in a filter group can carry one. The
#: records of the operations that name filter groups list this folder.
SENTINEL_USER = "sentinel-user-name"
SENTINEL_FOLDER = f"/Users/{SENTINEL_USER}/project/"
SENTINEL_EVENT_TYPE = "omni.sentinel.access-type"

#: The folder of a filter set the records never read: a non-durable stream's
#: ``previous_filter_groups`` and a durable update's ``current_filter_groups``.
#: Finding its user anywhere in a record means the record carries that set.
SENTINEL_PREVIOUS_USER = "sentinel-previous-user"
SENTINEL_PREVIOUS_FOLDER = f"/Users/{SENTINEL_PREVIOUS_USER}/old/"

#: The principal every request in these tests resolves to.
SENTINEL_PRINCIPAL = "sentinel-principal-id"

AUTH_HEADER = {"Authorization": "Bearer test-token"}

V1BETA = "/api/v1beta"
V1 = "/api/v1"
CHANNEL_POOL_PATHS = [f"{V1}/metrics/channel-pool", f"{V1BETA}/metrics/channel-pool"]

#: The filter type every request in these tests sends, on both transports, so
#: the binding keys below are the ones those requests derive.
FILTER_TYPE = FilterType.STARTS_WITH_LAZY
PROTO_FILTER_TYPE = ProtoResourceFilter.FilterType.FILTER_TYPE_STARTS_WITH_LAZY

#: Bounds every wait for records. Each wait ends within a few loop passes;
#: this only turns a hang into a failure.
HANG_GUARD_S = 30.0


def filter_group(folder: str) -> FilterGroup:
    return FilterGroup(
        event_type=SENTINEL_EVENT_TYPE,
        filters=(ResourceFilter(filter_type=FILTER_TYPE, resource_id=folder),),
    )


def filter_groups_json(folder: str) -> list[dict]:
    """The filter groups watching ``folder``, as a REST body carries them."""
    return [filter_group(folder).model_dump(mode="json")]


def filter_groups_query(folder: str) -> str:
    return json.dumps(filter_groups_json(folder))


def proto_filter_group(folder: str, event_type=SENTINEL_EVENT_TYPE, filter_type=None):
    return ProtoFilterGroup(
        event_type=event_type,
        filters=[
            ProtoResourceFilter(
                filter_type=PROTO_FILTER_TYPE if filter_type is None else filter_type,
                resource_id=folder,
            )
        ],
    )


def listed_groups_params(*folders: str) -> dict:
    """
    The params that list one sentinel filter group per folder, in order, as
    every record that describes a filter set lists them.
    """
    return {
        "filter_groups": [
            {
                "event_type": SENTINEL_EVENT_TYPE,
                "filters": [{"filter_type": FILTER_TYPE.value, "resource_id": folder}],
            }
            for folder in folders
        ],
        "filter_group_count": len(folders),
        "filter_count": len(folders),
    }


#: The binding keys the sentinel filter groups derive. Each is a dotted run of
#: short hashes of the event type's and the folder's segments, ending in ``.*``
#: (for example ``3aa53.ecade.f05f8.1547c.0bd1e.46f86.*``). The check looks for
#: whole keys, so finding one in a record means the record carries that
#: binding key.
SENTINEL_BINDING_KEYS = tuple(
    binding_keys_from_filters(
        [filter_group(SENTINEL_FOLDER), filter_group(SENTINEL_PREVIOUS_FOLDER)]
    )
)

#: What no record may carry, on any operation.
NEVER_RECORDED = (
    SENTINEL_PREVIOUS_USER,
    SENTINEL_PRINCIPAL,
    RECONNECT_TOKEN,
    *SENTINEL_BINDING_KEYS,
)


def params(record: dict) -> dict | None:
    """A record's ``request.params``; None for a record with no request."""
    return record.get("request", {}).get("params")


def indexed(records: list[dict]) -> list[dict]:
    """The records that carry ``request.index``: an opening or a message record."""
    return [r for r in records if "index" in r.get("request", {})]


def message_records(records: list[dict]) -> list[dict]:
    """The request-message records: those at a stream position past 0."""
    return [r for r in indexed(records) if r["request"]["index"] > 0]


# --------------------------------------------------------------------------
# Capturing the records
# --------------------------------------------------------------------------


class RecordStream:
    """
    Stands in for stdout in the library's record writer: keeps each access
    record's ``access`` object, and lets an async test wait for a count.
    """

    def __init__(self) -> None:
        self.accesses: list[dict] = []
        self._buffer = ""

    def write(self, text: str) -> int:
        self._buffer += text
        *lines, self._buffer = self._buffer.split("\n")
        for line in lines:
            if line.strip():
                record = json.loads(line)
                if record.get("type") == "access":
                    self.accesses.append(record["access"])
        return len(text)

    def flush(self) -> None:
        pass

    async def wait_for(self, count: int) -> list[dict]:
        """Wait until ``count`` records are written, then return them all."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + HANG_GUARD_S
        while True:
            # The condition first, so a stall that spans the deadline still
            # sees records that arrived during it.
            if len(self.accesses) >= count:
                return self.accesses
            assert loop.time() < deadline, f"{len(self.accesses)} of {count} records"
            await asyncio.sleep(0.01)

    def text(self) -> str:
        return json.dumps(self.accesses)


# --------------------------------------------------------------------------
# REST requests
# --------------------------------------------------------------------------


def rest_consume_non_durable(client, prefix=V1BETA):
    return client.get(
        f"{prefix}/events/stream",
        params={"filter_groups": filter_groups_query(SENTINEL_FOLDER)},
        headers=AUTH_HEADER,
    )


def rest_consume_durable(client, queue_id=QUEUE_ID, prefix=V1BETA):
    return client.get(
        f"{prefix}/events/stream-durable",
        params={"queue_id": queue_id},
        headers=AUTH_HEADER,
    )


def rest_create(client, queue_id=QUEUE_ID, prefix=V1BETA):
    body = {"filter_groups": filter_groups_json(SENTINEL_FOLDER)}
    if queue_id is not None:
        body["queue_id"] = queue_id
    return client.post(f"{prefix}/queues/durable", json=body, headers=AUTH_HEADER)


def rest_delete(client, queue_id=QUEUE_ID, prefix=V1BETA):
    return client.delete(
        f"{prefix}/queues/durable", params={"queue_id": queue_id}, headers=AUTH_HEADER
    )


def rest_update(client, queue_id=QUEUE_ID, prefix=V1BETA):
    return client.patch(
        f"{prefix}/queues/durable",
        json={
            "queue_id": queue_id,
            "current_filter_groups": filter_groups_json(SENTINEL_PREVIOUS_FOLDER),
            "new_filter_groups": filter_groups_json(SENTINEL_FOLDER),
        },
        headers=AUTH_HEADER,
    )


#: Each operation's REST request, by the operation name it reports.
REST_OPERATIONS = {
    "consume_non_durable_events": rest_consume_non_durable,
    "consume_durable_events": rest_consume_durable,
    "create_durable_queue": rest_create,
    "delete_durable_queue": rest_delete,
    "update_durable_queue": rest_update,
}

#: The REST requests of the durable-queue operations, which take a queue id.
REST_DURABLE_OPERATIONS = {
    name: request
    for name, request in REST_OPERATIONS.items()
    if name != "consume_non_durable_events"
}

#: The REST requests whose records name filter groups.
REST_FILTER_SET_OPERATIONS = ("create_durable_queue", "update_durable_queue")


# --------------------------------------------------------------------------
# gRPC calls
# --------------------------------------------------------------------------


async def settle(call):
    """Finish a call, whatever its status: the records are the subject."""
    try:
        if hasattr(call, "__aiter__"):
            [_ async for _ in call]
        else:
            await call
    except grpc.aio.AioRpcError:
        pass


async def requests_of(*requests):
    """A client stream that sends ``requests``, then half-closes."""
    for request in requests:
        yield request


async def grpc_consume_non_durable(stub, queue_id=None):
    await settle(
        stub.ConsumeNonDurableEvents(
            requests_of(
                ConsumeNonDurableEventsRequest(
                    filter_groups=[proto_filter_group(SENTINEL_FOLDER)],
                    previous_filter_groups=[
                        proto_filter_group(SENTINEL_PREVIOUS_FOLDER)
                    ],
                    reconnect_token=RECONNECT_TOKEN,
                )
            )
        )
    )


async def grpc_consume_durable(stub, queue_id=QUEUE_ID):
    await settle(
        stub.ConsumeDurableEvents(ConsumeDurableEventsRequest(queue_id=queue_id))
    )


async def grpc_consume_durable_with_acks(stub, queue_id=QUEUE_ID):
    await settle(
        stub.ConsumeDurableEventsWithAcks(
            requests_of(ConsumeDurableEventsWithAcksRequest(queue_id=queue_id))
        )
    )


async def grpc_create(stub, queue_id=QUEUE_ID):
    await settle(
        stub.CreateDurableQueue(
            CreateDurableQueueRequest(
                queue_id=queue_id, filter_groups=[proto_filter_group(SENTINEL_FOLDER)]
            )
        )
    )


async def grpc_delete(stub, queue_id=QUEUE_ID):
    await settle(stub.DeleteDurableQueue(DeleteDurableQueueRequest(queue_id=queue_id)))


async def grpc_update(stub, queue_id=QUEUE_ID):
    await settle(
        stub.UpdateDurableQueue(
            UpdateDurableQueueRequest(
                queue_id=queue_id,
                current_filter_groups=[proto_filter_group(SENTINEL_PREVIOUS_FOLDER)],
                new_filter_groups=[proto_filter_group(SENTINEL_FOLDER)],
            )
        )
    )


#: Each operation's gRPC call, by the operation name it reports.
GRPC_OPERATIONS = {
    "consume_non_durable_events": grpc_consume_non_durable,
    "consume_durable_events": grpc_consume_durable,
    "consume_durable_events_with_acks": grpc_consume_durable_with_acks,
    "create_durable_queue": grpc_create,
    "delete_durable_queue": grpc_delete,
    "update_durable_queue": grpc_update,
}

#: The gRPC calls of the durable-queue operations, which take a queue id.
GRPC_DURABLE_OPERATIONS = {
    name: call
    for name, call in GRPC_OPERATIONS.items()
    if name != "consume_non_durable_events"
}

#: The gRPC calls whose records name filter groups beside a queue id.
GRPC_FILTER_SET_OPERATIONS = ("create_durable_queue", "update_durable_queue")

#: The origin queue, event type and resource id of the dead letter
#: ``dead_letter`` builds by default.
DEAD_LETTER_ORIGIN_QUEUE = "event-queue:orders-queue.v1"
DEAD_LETTER_EVENT_TYPE = "asset.updated"
DEAD_LETTER_RESOURCE_ID = f"/Users/{SENTINEL_USER}/dead/file.usd"

ACTION = ManageDeadLetteredEventsRequest.Action


def dead_letter(
    delivery_tag: int, origin_queue=DEAD_LETTER_ORIGIN_QUEUE, body=None
) -> MockMessageWithXDeath:
    """
    A dead-lettered message, as the browse holds it: dead-lettered from
    ``origin_queue``, with a body that decodes to the default event type and
    resource id unless ``body`` (raw bytes) replaces it.
    """
    if body is None:
        body = json.dumps(
            {
                "event_type": DEAD_LETTER_EVENT_TYPE,
                "resource_id": DEAD_LETTER_RESOURCE_ID,
                "principal_identity": SENTINEL_PRINCIPAL,
                "payload": {"key": "value"},
            }
        ).encode()
    message = MockMessageWithXDeath(body, delivery_tag=delivery_tag)
    message.headers["x-death"][0]["queue"] = origin_queue
    return message


def actions(*entries: tuple[int, int]) -> ManageDeadLetteredEventsRequest:
    """A request message carrying ``(action, delivery_tag)`` entries."""
    return ManageDeadLetteredEventsRequest(
        actions=[
            ManageDeadLetteredEventsRequest.ActionEntry(action=action, delivery_tag=tag)
            for action, tag in entries
        ]
    )


#: How many records each call writes: a stream that receives no message past
#: its first writes an opening and a closing one.
GRPC_RECORD_COUNTS = {
    "consume_non_durable_events": 2,
    "consume_durable_events": 2,
    "consume_durable_events_with_acks": 2,
    "create_durable_queue": 1,
    "delete_durable_queue": 1,
    "update_durable_queue": 1,
}
