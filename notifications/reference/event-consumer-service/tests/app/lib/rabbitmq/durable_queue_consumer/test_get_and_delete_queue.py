# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
import pytest_asyncio
from notification_common.errors.errors import AuthorizationError, UnprocessableError

from app.lib.permissions import permissions
from app.lib.rabbitmq import DurableQueueConsumer
from app.lib.rabbitmq.rabbitmq_base import RabbitMQBase
from tests.fixtures.queue_id_bounds import (
    MALFORMED_QUEUE_IDS,
    MALFORMED_QUEUE_ID_IDS,
    MAX_QUEUE_ID_LENGTH,
)


@pytest.mark.asyncio
class TestGetQueue:
    """
    The one door every operation on an EXISTING durable queue goes through.

    Consume, consume-with-acks, update, and delete all resolve their queue
    here, so validating the id here makes the bound a property of the code
    rather than a claim about an enumerated list of call sites.
    """

    @pytest_asyncio.fixture(autouse=True)
    async def connect(self, consumer):
        await consumer.connector.connect()

    @pytest.mark.parametrize(
        "invalid_id", MALFORMED_QUEUE_IDS, ids=MALFORMED_QUEUE_ID_IDS
    )
    async def test_rejects_a_malformed_id(
        self, invalid_id, consumer, mock_chan, mock_temp_chan_for_queue
    ):
        with pytest.raises(UnprocessableError, match="Invalid queue_id"):
            await consumer.get_queue(mock_chan, invalid_id)

    @pytest.mark.parametrize(
        "invalid_id", MALFORMED_QUEUE_IDS, ids=MALFORMED_QUEUE_ID_IDS
    )
    async def test_does_not_reach_the_base_lookup_for_a_malformed_id(
        self, invalid_id, mocker, consumer, mock_chan, mock_temp_chan_for_queue
    ):
        base_get_queue = mocker.patch.object(
            RabbitMQBase, "get_queue", new_callable=mocker.AsyncMock
        )

        with pytest.raises(UnprocessableError):
            await consumer.get_queue(mock_chan, invalid_id)

        base_get_queue.assert_not_called()

    async def test_delegates_a_valid_id_to_the_base_lookup(
        self, consumer, mock_chan, mock_queue, mock_queue_id, mock_queue_name
    ):
        result = await consumer.get_queue(mock_chan, mock_queue_id)

        assert result is mock_queue

    async def test_delegates_using_the_durable_broker_name(
        self, consumer, mock_chan, mock_queue, mock_queue_id, mock_queue_name
    ):
        await consumer.get_queue(mock_chan, mock_queue_id)

        mock_chan.declare_queue.assert_called_once_with(
            mock_queue_name, passive=True, robust=False
        )

    async def test_accepts_an_id_at_the_length_bound(
        self, consumer, mock_chan, mock_queue, mock_temp_chan_for_queue
    ):
        result = await consumer.get_queue(mock_chan, "a" * MAX_QUEUE_ID_LENGTH)

        assert result is mock_queue


@pytest.mark.asyncio
class TestDeleteQueue:
    @pytest_asyncio.fixture(autouse=True)
    async def connect(self, consumer):
        await consumer.connector.connect()

    async def test_raises_error_if_not_allowed_to_delete_durable_queues(
        self, consumer, mocker
    ):
        mocker.patch.object(
            permissions,
            "raise_if_cant_delete_durable_queue",
            side_effect=AuthorizationError("pe"),
        )

        with pytest.raises(AuthorizationError, match="pe"):
            await consumer.delete_queue("test-queue-id")

    async def test_acquires_from_the_durable_pool(
        self, mock_chan, consumer, mock_channel_context
    ):
        await consumer.delete_queue("test-queue-id")

        # noinspection PyUnresolvedReferences
        DurableQueueConsumer.connector.get_channel.assert_called_once_with(
            durable_pool=True
        )

    async def test_gets_queue_with_name(
        self, mock_chan, consumer, mock_queue_name, mock_channel_context
    ):
        await consumer.delete_queue("test-queue-id")
        mock_chan.declare_queue.assert_called_once_with(
            mock_queue_name,
            passive=True,
            robust=False,
        )

    async def test_deletes_queue(
        self, mock_chan, mock_queue, consumer, mock_channel_context
    ):
        mock_chan.declare_queue.return_value = mock_queue

        await consumer.delete_queue("test-queue-id")
        # Regression guard: durable queues are quorum queues, which reject
        # delete with if_unused=True (aio-pika's default) -> RabbitMQ raises
        # 540 NOT_IMPLEMENTED and closes the connection. We must pass
        # if_unused=False explicitly. Dropping it (reverting to the default)
        # must fail this test.
        mock_queue.delete.assert_awaited_once_with(if_unused=False, if_empty=False)
