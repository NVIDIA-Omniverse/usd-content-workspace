# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Integration tests for UpdateDurableQueue over gRPC, in both modes of the
RabbitMQ management API switch. The suite runs at the product default, off;
the switch-on tests opt in with ``management_api_on``.
"""

import aio_pika
import grpc
import pytest
from grpc.aio import AioRpcError
from notification_common.errors.errors import QueueNotFoundError

from app.grpc import event_consumer_servicer
from app.lib.rabbitmq import DurableQueueConsumer
from app.lib.binding_keys import binding_keys_from_filters
from app.grpc.grpc_helpers import convert_to_models
from app.lib.rabbitmq import durable_update as durable_update_module
from app.lib.rabbitmq.management_api import ManagementApiReadError
from nvidia.omniverse.notifications.consumer.v1beta.event_consumer_pb2 import (
    UpdateDurableQueueRequest,
    UpdateDurableQueueResponse,
    FilterGroup,
    ResourceFilter,
)
from tests.integration_tests.conftest import filter_group

QUEUE_ID = "test-id"


@pytest.fixture
def req() -> UpdateDurableQueueRequest:
    request = UpdateDurableQueueRequest(queue_id=QUEUE_ID)
    request.current_filter_groups.append(filter_group(event_type="current"))
    request.new_filter_groups.append(filter_group(event_type="new"))
    return request


@pytest.fixture
def queue(mocker):
    """The broker queue the id resolves to, with ``bind``/``unbind`` spies."""
    queue = mocker.MagicMock(spec=aio_pika.queue.Queue)
    queue.name = f"event-queue:{QUEUE_ID}"
    mocker.patch.object(DurableQueueConsumer, "get_queue", return_value=queue)
    return queue


@pytest.fixture
def broker_keys(mocker):
    """
    The management API bindings reader, reporting a queue with no bindings;
    read only with the switch on.
    """
    return mocker.patch.object(
        durable_update_module,
        "read_queue_binding_keys",
        autospec=True,
        return_value=frozenset(),
    )


@pytest.mark.asyncio
async def test_validates_filter_groups(event_consumer_stub, metadata):
    invalid_request = UpdateDurableQueueRequest(queue_id=QUEUE_ID)
    invalid_request.current_filter_groups.append(filter_group())

    invalid_filter_group = FilterGroup(
        event_type="test-event",
        filters=[
            ResourceFilter(
                filter_type=ResourceFilter.FilterType.FILTER_TYPE_EQ, resource_id=""
            ),
        ],
    )
    invalid_request.new_filter_groups.append(invalid_filter_group)

    with pytest.raises(AioRpcError) as exc_info:
        await event_consumer_stub.UpdateDurableQueue(invalid_request, metadata=metadata)

    assert exc_info.value.code() == grpc.StatusCode.INVALID_ARGUMENT

    details = exc_info.value.details()
    expected_error_msg = "Resource id is required when filter type is EQ"

    assert details is not None and expected_error_msg in details


@pytest.mark.asyncio
async def test_validates_current_filter_groups(req, event_consumer_stub, metadata):
    # With the switch off the current set drives the diff, so it is
    # validated as the new set is.
    req.current_filter_groups.append(
        FilterGroup(
            event_type="test-event",
            filters=[
                ResourceFilter(
                    filter_type=ResourceFilter.FilterType.FILTER_TYPE_EQ,
                    resource_id="",
                ),
            ],
        )
    )

    with pytest.raises(AioRpcError) as exc_info:
        await event_consumer_stub.UpdateDurableQueue(req, metadata=metadata)

    assert exc_info.value.code() == grpc.StatusCode.INVALID_ARGUMENT


@pytest.mark.asyncio
async def test_updates_queue_bindings(req, event_consumer_stub, metadata, mocker):
    # Restored from before 1.13: both sets are converted and passed on.
    mocker.patch.object(
        event_consumer_servicer,
        "convert_to_models",
        side_effect=["current-filter-groups", "new-filter-groups"],
    )
    spy = mocker.patch.object(DurableQueueConsumer, "update_queue")

    await event_consumer_stub.UpdateDurableQueue(req, metadata=metadata)

    spy.assert_called_once_with(
        QUEUE_ID, "new-filter-groups", current_filter_groups="current-filter-groups"
    )


@pytest.mark.asyncio
async def test_returns_response(req, event_consumer_stub, metadata, queue, broker_keys):
    assert isinstance(
        await event_consumer_stub.UpdateDurableQueue(req, metadata=metadata),
        UpdateDurableQueueResponse,
    )


@pytest.mark.asyncio
class TestWithoutTheManagementApi:
    """
    With the switch off, the update runs for real against a stand-in broker
    and moves the bindings from the client's current set to the new one.
    """

    async def test_binds_the_new_filters(
        self, req, event_consumer_stub, metadata, queue, broker_keys
    ):
        await event_consumer_stub.UpdateDurableQueue(req, metadata=metadata)

        assert [c.args[1] for c in queue.bind.await_args_list] == (
            binding_keys_from_filters(convert_to_models(req.new_filter_groups))
        )

    async def test_unbinds_the_current_filters(
        self, req, event_consumer_stub, metadata, queue, broker_keys
    ):
        await event_consumer_stub.UpdateDurableQueue(req, metadata=metadata)

        assert [c.args[1] for c in queue.unbind.await_args_list] == (
            binding_keys_from_filters(convert_to_models(req.current_filter_groups))
        )

    async def test_never_reads_the_bindings(
        self, req, event_consumer_stub, metadata, queue, broker_keys
    ):
        await event_consumer_stub.UpdateDurableQueue(req, metadata=metadata)

        broker_keys.assert_not_called()

    async def test_accepts_an_empty_new_filter_set(
        self, event_consumer_stub, metadata, queue, broker_keys
    ):
        # As before 1.13: the update unbinds what the current set names.
        request = UpdateDurableQueueRequest(queue_id=QUEUE_ID)
        request.current_filter_groups.append(filter_group())

        response = await event_consumer_stub.UpdateDurableQueue(
            request, metadata=metadata
        )

        assert isinstance(response, UpdateDurableQueueResponse)

    async def test_an_unknown_queue_is_not_found(
        self, req, event_consumer_stub, metadata, mocker, broker_keys
    ):
        # Nothing is read first, so even with the management API unreachable
        # the lookup decides.
        broker_keys.side_effect = ManagementApiReadError("HTTP 503: down")
        mocker.patch.object(
            DurableQueueConsumer, "get_queue", side_effect=QueueNotFoundError(QUEUE_ID)
        )

        with pytest.raises(AioRpcError) as exc_info:
            await event_consumer_stub.UpdateDurableQueue(req, metadata=metadata)

        assert exc_info.value.code() == grpc.StatusCode.NOT_FOUND


@pytest.mark.asyncio
@pytest.mark.usefixtures("management_api_on")
class TestWithTheManagementApi:
    """
    With the switch on, ``current_filter_groups`` is ignored: it is not
    converted, so not validated either, and not passed on.
    """

    async def test_passes_only_the_new_filter_groups_on(
        self, req, event_consumer_stub, metadata, mocker
    ):
        # The current set names a filter the queue never had.
        mocker.patch.object(
            event_consumer_servicer,
            "convert_to_models",
            side_effect=["new-filter-groups"],
        )
        spy = mocker.patch.object(DurableQueueConsumer, "update_queue")

        await event_consumer_stub.UpdateDurableQueue(req, metadata=metadata)

        spy.assert_called_once_with(
            QUEUE_ID, "new-filter-groups", current_filter_groups=[]
        )

    async def test_a_malformed_current_filter_set_is_ignored(
        self, req, event_consumer_stub, metadata, queue, broker_keys
    ):
        req.current_filter_groups.append(
            FilterGroup(
                event_type="test-event",
                filters=[
                    ResourceFilter(
                        filter_type=ResourceFilter.FilterType.FILTER_TYPE_EQ,
                        resource_id="",
                    ),
                ],
            )
        )

        response = await event_consumer_stub.UpdateDurableQueue(req, metadata=metadata)

        assert isinstance(response, UpdateDurableQueueResponse)


@pytest.mark.asyncio
@pytest.mark.usefixtures("management_api_on")
class TestAnEmptyNewFilterSet:
    """
    With the switch on, an empty ``new_filter_groups`` is refused before any
    broker work.
    """

    @pytest.fixture
    def empty_request(self) -> UpdateDurableQueueRequest:
        return UpdateDurableQueueRequest(queue_id=QUEUE_ID)

    async def test_is_invalid_argument(
        self, empty_request, event_consumer_stub, metadata, queue, broker_keys
    ):
        with pytest.raises(AioRpcError) as exc_info:
            await event_consumer_stub.UpdateDurableQueue(
                empty_request, metadata=metadata
            )

        assert exc_info.value.code() == grpc.StatusCode.INVALID_ARGUMENT

    async def test_never_reads_the_bindings(
        self, empty_request, event_consumer_stub, metadata, queue, broker_keys
    ):
        with pytest.raises(AioRpcError):
            await event_consumer_stub.UpdateDurableQueue(
                empty_request, metadata=metadata
            )

        broker_keys.assert_not_awaited()

    async def test_never_looks_up_the_queue(
        self, empty_request, event_consumer_stub, metadata, queue, broker_keys
    ):
        with pytest.raises(AioRpcError):
            await event_consumer_stub.UpdateDurableQueue(
                empty_request, metadata=metadata
            )

        DurableQueueConsumer.get_queue.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.usefixtures("management_api_on")
@pytest.mark.parametrize(
    "sends_current", [False, True], ids=["without-current", "with-current"]
)
class TestAFailedBindingsRead:
    """
    With the switch on, a bindings read that fails ends the update as
    INTERNAL with nothing changed, whether or not the request carries
    ``current_filter_groups`` -- the client's own record is never a fallback.
    """

    @pytest.fixture
    def failing_read(self, broker_keys):
        broker_keys.side_effect = ManagementApiReadError("HTTP 401: the cause")
        return broker_keys

    @pytest.fixture
    def request_(self, req, sends_current):
        if not sends_current:
            del req.current_filter_groups[:]
        return req

    async def test_is_internal(
        self, request_, event_consumer_stub, metadata, queue, failing_read
    ):
        with pytest.raises(AioRpcError) as exc_info:
            await event_consumer_stub.UpdateDurableQueue(request_, metadata=metadata)

        assert exc_info.value.code() == grpc.StatusCode.INTERNAL

    async def test_tells_the_client_nothing_was_changed(
        self, request_, event_consumer_stub, metadata, queue, failing_read
    ):
        with pytest.raises(AioRpcError) as exc_info:
            await event_consumer_stub.UpdateDurableQueue(request_, metadata=metadata)

        assert "could not read the queue's current filters" in (
            exc_info.value.details()
        )

    @pytest.mark.parametrize("broker_call", ["bind", "unbind"])
    async def test_changes_no_binding(
        self,
        request_,
        event_consumer_stub,
        metadata,
        queue,
        failing_read,
        broker_call,
    ):
        with pytest.raises(AioRpcError):
            await event_consumer_stub.UpdateDurableQueue(request_, metadata=metadata)

        getattr(queue, broker_call).assert_not_awaited()
