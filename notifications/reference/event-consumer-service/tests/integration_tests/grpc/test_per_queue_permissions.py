# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Durable-queue permission checks over gRPC, from the RPC down to the request
the permissions client is asked to make.

The real gates, the real ``_can_or_raise`` and the real consume entry points
run; only ``permissions_client.can`` is replaced. It refuses one queue,
``DurableQueue::"<REFUSED_QUEUE_ID>"``, and allows anything else, which is
the shape of a per-queue policy that grants a principal some queues and not
others. Every refusal happens before the broker is reached, so nothing below
the gates needs a broker stub.
"""

import grpc
import pytest
from notification_common.permissions import permissions_client
from notification_common.permissions.models import Resource

from app.config import settings as settings_module
from app.lib.permissions import permissions
from app.lib.rabbitmq import DurableQueueConsumer
from app.lib.rabbitmq.durable_consume import DurableConsume
from nvidia.omniverse.notifications.consumer.v1beta.event_consumer_pb2 import (
    ConsumeDurableEventsRequest,
    ConsumeDurableEventsWithAcksRequest,
    CreateDurableQueueRequest,
    DeleteDurableQueueRequest,
    UpdateDurableQueueRequest,
)
from tests.integration_tests.conftest import filter_group

#: The real objects, captured at import time: the suite's autouse fixtures
#: replace ``_can_or_raise`` and both durable consume entry points for every
#: test, and these tests need the genuine ones.
_REAL_CAN_OR_RAISE = permissions._can_or_raise
_REAL_CONSUME = vars(DurableConsume)["consume"]
_REAL_CONSUME_WITH_ACKS = vars(DurableConsume)["consume_with_acks"]

#: The queue the policy does not grant.
REFUSED_QUEUE_ID = "team-b.orders"

#: The resource the per-queue check names for it.
REFUSED_RESOURCE = Resource(type="DurableQueue", id=REFUSED_QUEUE_ID)


async def _create(stub, metadata):
    request = CreateDurableQueueRequest(queue_id=REFUSED_QUEUE_ID)
    request.filter_groups.append(filter_group())
    await stub.CreateDurableQueue(request, metadata=metadata)


async def _consume(stub, metadata):
    request = ConsumeDurableEventsRequest(queue_id=REFUSED_QUEUE_ID)
    async for _ in stub.ConsumeDurableEvents(request, metadata=metadata):
        pass


async def _consume_with_acks(stub, metadata):
    def requests():
        yield ConsumeDurableEventsWithAcksRequest(queue_id=REFUSED_QUEUE_ID)

    async for _ in stub.ConsumeDurableEventsWithAcks(requests(), metadata=metadata):
        pass


async def _update(stub, metadata):
    request = UpdateDurableQueueRequest(queue_id=REFUSED_QUEUE_ID)
    request.new_filter_groups.append(filter_group())
    await stub.UpdateDurableQueue(request, metadata=metadata)


async def _delete(stub, metadata):
    request = DeleteDurableQueueRequest(queue_id=REFUSED_QUEUE_ID)
    await stub.DeleteDurableQueue(request, metadata=metadata)


#: Each durable RPC, the action it is checked under, and its refusal with
#: per-queue checks on and off. The create names an id that may well exist:
#: the check runs before anything looks, so the answer is the same.
DURABLE_RPCS = [
    pytest.param(
        _create,
        "create-durable-queues",
        f"Not allowed to create durable queue '{REFUSED_QUEUE_ID}'",
        "Not allowed to create durable queues",
        id="create",
    ),
    pytest.param(
        _consume,
        "consume-durable-queues",
        f"Not allowed to consume from durable queue '{REFUSED_QUEUE_ID}'",
        "Not allowed to consume from durable queue",
        id="consume",
    ),
    pytest.param(
        _consume_with_acks,
        "consume-durable-queues",
        f"Not allowed to consume from durable queue '{REFUSED_QUEUE_ID}'",
        "Not allowed to consume from durable queue",
        id="consume-with-acks",
    ),
    pytest.param(
        _update,
        "create-durable-queues",
        f"Not allowed to update durable queue '{REFUSED_QUEUE_ID}'",
        "Not allowed to create durable queues",
        id="update",
    ),
    pytest.param(
        _delete,
        "delete-durable-queues",
        f"Not allowed to delete durable queue '{REFUSED_QUEUE_ID}'",
        "Not allowed to delete durable queues",
        id="delete",
    ),
]


@pytest.fixture
def real_gates(mocker, mock_queue_iterator):
    """
    Put the real permission check and consume entry points back.

    Depends on ``mock_queue_iterator`` so these patches land after that
    autouse fixture's stand-in consume methods.
    """
    mocker.patch.object(permissions, "_can_or_raise", _REAL_CAN_OR_RAISE)
    mocker.patch.object(DurableQueueConsumer, "consume", _REAL_CONSUME)
    mocker.patch.object(
        DurableQueueConsumer, "consume_with_acks", _REAL_CONSUME_WITH_ACKS
    )


@pytest.fixture
def policy(mocker, real_gates):
    """The permissions client: refuses the one queue, allows anything else."""

    async def _can(_action, resource=None):
        return resource != REFUSED_RESOURCE

    return mocker.patch.object(permissions_client, "can", side_effect=_can)


@pytest.fixture
def per_queue_on(mocker):
    mocker.patch.object(settings_module.settings, "per_queue_permissions_enabled", True)


@pytest.fixture
def per_queue_off(mocker):
    mocker.patch.object(
        settings_module.settings, "per_queue_permissions_enabled", False
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("rpc, action, on_message, off_message", DURABLE_RPCS)
class TestPerQueueChecksOn:
    async def test_refused_queue_is_permission_denied(
        self,
        event_consumer_stub,
        metadata,
        policy,
        per_queue_on,
        rpc,
        action,
        on_message,
        off_message,
    ):
        with pytest.raises(grpc.aio.AioRpcError) as refused:
            await rpc(event_consumer_stub, metadata)

        assert refused.value.code() == grpc.StatusCode.PERMISSION_DENIED

    async def test_refusal_names_the_queue(
        self,
        event_consumer_stub,
        metadata,
        policy,
        per_queue_on,
        rpc,
        action,
        on_message,
        off_message,
    ):
        with pytest.raises(grpc.aio.AioRpcError) as refused:
            await rpc(event_consumer_stub, metadata)

        assert on_message in refused.value.details()

    async def test_checks_the_action_on_the_queue(
        self,
        event_consumer_stub,
        metadata,
        policy,
        per_queue_on,
        rpc,
        action,
        on_message,
        off_message,
    ):
        with pytest.raises(grpc.aio.AioRpcError):
            await rpc(event_consumer_stub, metadata)

        policy.assert_awaited_once_with(action, resource=REFUSED_RESOURCE)


@pytest.mark.asyncio
@pytest.mark.parametrize("rpc, action, on_message, off_message", DURABLE_RPCS)
class TestPerQueueChecksOff:
    """
    With the switch off the checks name no resource, so the per-queue policy
    above never matches them. The client here refuses everything, so each
    RPC still stops at its gate and the request it made can be read off.
    """

    @pytest.fixture(autouse=True)
    def refuses_everything(self, policy):
        policy.side_effect = None
        policy.return_value = False

    async def test_checks_the_action_with_no_resource(
        self,
        event_consumer_stub,
        metadata,
        policy,
        per_queue_off,
        rpc,
        action,
        on_message,
        off_message,
    ):
        with pytest.raises(grpc.aio.AioRpcError):
            await rpc(event_consumer_stub, metadata)

        policy.assert_awaited_once_with(action, resource=None)

    async def test_refusal_keeps_the_deployment_wide_message(
        self,
        event_consumer_stub,
        metadata,
        policy,
        per_queue_off,
        rpc,
        action,
        on_message,
        off_message,
    ):
        with pytest.raises(grpc.aio.AioRpcError) as refused:
            await rpc(event_consumer_stub, metadata)

        assert refused.value.details() == off_message
