# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import logging
import uuid
from unittest.mock import call

import pytest
import pytest_asyncio
from notification_common.errors.errors import UnprocessableError

from app.lib.queue_names import redact_reconnect_token
from app.lib.rabbitmq import rabbitmq_base
from app.lib.rabbitmq.rabbitmq_base import RabbitMQBase
from app.lib.rabbitmq.stream_queue_shape import stream_queue_arguments
from tests.app.lib.rabbitmq.rabbitmq_base.samples import (
    SENTINEL_FOLDER,
    binding_key,
    storage_group,
    texts,
)


class TestCreateQueue:
    @pytest_asyncio.fixture(autouse=True)
    async def connect(self):
        await RabbitMQBase.connector.connect()

    @pytest.mark.parametrize("durable", [True, False])
    @pytest.mark.asyncio
    async def test_creates_queue_with_channel_parameter(
        self, mock_chan, filter_groups, durable, mocker
    ):
        mocker.patch.object(RabbitMQBase.connector, "get_exchange")
        await RabbitMQBase._create_queue(mock_chan, filter_groups, durable)
        # Channel should be used for queue operations
        mock_chan.declare_queue.assert_called_once()

    @pytest.mark.parametrize("durable", [True, False])
    @pytest.mark.asyncio
    async def test_declares_broker_durable_with_the_class_arguments(
        self, mock_chan, mocker, mock_queue_name, filter_groups, mock_queue_id, durable
    ):
        # Never durable=False (RabbitMQ 4.3 refuses a transient non-exclusive
        # queue) and never exclusive (reconnect by token from another
        # connection); test_stream_queue_shape pins the arguments.
        mocker.patch.object(uuid, "uuid4", return_value=mock_queue_id)
        await RabbitMQBase._create_queue(mock_chan, filter_groups, durable=durable)

        mock_chan.declare_queue.assert_called_once_with(
            mock_queue_name,
            arguments=stream_queue_arguments(durable),
            durable=True,
            robust=False,
        )

    @pytest.mark.parametrize("durable", [True, False])
    @pytest.mark.asyncio
    async def test_gets_exchange(self, mock_chan, filter_groups, durable, mocker):
        mock_get_exchange = mocker.patch.object(RabbitMQBase.connector, "get_exchange")
        await RabbitMQBase._create_queue(mock_chan, filter_groups, durable)
        mock_get_exchange.assert_called_once_with(mock_chan)

    @pytest.mark.parametrize("durable", [True, False])
    @pytest.mark.asyncio
    async def test_makes_binding_keys(self, mock_chan, filter_groups, durable, mocker):
        spy = mocker.patch.object(rabbitmq_base, "binding_keys_from_filters")
        await RabbitMQBase._create_queue(mock_chan, filter_groups, durable)
        spy.assert_called_once_with(filter_groups)

    @pytest.mark.parametrize("durable", [True, False])
    @pytest.mark.asyncio
    async def test_binds_queues(
        self, mock_chan, mock_queue, filter_groups, durable, mocker
    ):
        mocker.patch.object(
            rabbitmq_base,
            "binding_keys_from_filters",
            return_value=["k1", "k2"],
        )
        mock_chan.declare_queue.return_value = mock_queue
        mocker.patch.object(
            RabbitMQBase.connector, "get_exchange", return_value="test-exchange"
        )
        await RabbitMQBase._create_queue(mock_chan, filter_groups, durable)

        mock_queue.bind.assert_has_calls(
            [call("test-exchange", "k1"), call("test-exchange", "k2")]
        )

    @pytest.mark.parametrize("durable", [True, False])
    @pytest.mark.asyncio
    async def test_returns_queue_and_id(
        self, mock_chan, mock_queue, filter_groups, durable, mocker
    ):
        test_uuid = "some-test-uuid"
        mocker.patch.object(uuid, "uuid4", return_value=test_uuid)
        mock_chan.declare_queue.return_value = mock_queue

        returned_queue_id, returned_queue_obj = await RabbitMQBase._create_queue(
            mock_chan, filter_groups, durable
        )
        assert returned_queue_id == test_uuid
        assert returned_queue_obj == mock_queue

    @pytest.mark.parametrize("durable", [True, False])
    @pytest.mark.asyncio
    async def test_declares_queue_name_from_supplied_id(
        self, mock_chan, mocker, mock_queue_name, filter_groups, mock_queue_id, durable
    ):
        sentinel = mocker.patch.object(uuid, "uuid4", return_value="unused-uuid")
        await RabbitMQBase._create_queue(
            mock_chan, filter_groups, durable, queue_id=mock_queue_id
        )

        assert mock_chan.declare_queue.call_args.args[0] == mock_queue_name
        assert "unused-uuid" not in mock_chan.declare_queue.call_args.args[0]
        sentinel.assert_not_called()

    @pytest.mark.parametrize("durable", [True, False])
    @pytest.mark.asyncio
    async def test_returns_supplied_queue_id(
        self, mock_chan, mock_queue, filter_groups, mock_queue_id, durable, mocker
    ):
        mocker.patch.object(uuid, "uuid4", return_value="unused-uuid")
        mock_chan.declare_queue.return_value = mock_queue

        returned_queue_id, _ = await RabbitMQBase._create_queue(
            mock_chan, filter_groups, durable, queue_id=mock_queue_id
        )
        assert returned_queue_id == mock_queue_id

    @pytest.mark.parametrize("durable", [True, False])
    @pytest.mark.asyncio
    async def test_mints_uuid_when_no_queue_id_supplied(
        self, mock_chan, filter_groups, durable, mocker
    ):
        spy = mocker.patch.object(uuid, "uuid4", return_value="minted-uuid")
        await RabbitMQBase._create_queue(mock_chan, filter_groups, durable)
        spy.assert_called_once()

    @pytest.mark.parametrize("durable", [True, False])
    @pytest.mark.asyncio
    async def test_uses_robust_false_to_prevent_zombie_queues(
        self, mock_chan, filter_groups, durable, mocker
    ):
        """
        declare_queue must use robust=False so that aio_pika's
        RobustChannel does not store the queue in its internal
        _queues dict. Without this, channel recovery re-declares
        every queue that was ever created through the channel —
        even ones that were already deleted — because
        queue.delete() does not remove the _queues entry.
        """
        mocker.patch.object(RabbitMQBase.connector, "get_exchange")
        await RabbitMQBase._create_queue(mock_chan, filter_groups, durable)

        call_kwargs = mock_chan.declare_queue.call_args.kwargs
        assert call_kwargs.get("robust") is False

    @pytest.mark.asyncio
    async def test_raises_error_with_empty_filter_groups(self, mock_chan):
        with pytest.raises(
            UnprocessableError, match="Cannot consume events without any filters"
        ):
            await RabbitMQBase._create_queue(mock_chan, [], True)


_CREATE_QUEUE_ID = "some-client-chosen-id"


@pytest.mark.asyncio
class TestDurableCreateQueueLogHygiene:
    """
    A durable create writes its id and broker name down verbatim, and counts
    its filter groups rather than naming them.

    A durable queue id authorizes nothing on its own and an operator needs
    it exactly as spelled to correlate a log line with a queue in the
    broker, so redaction must NOT reach this arm. The non-durable arm,
    where the id is the stream's reconnect token, is pinned in
    ``non_durable_queue_consumer/test_queue.py`` -- against the subclass, because
    only its ``_queue_name`` override produces a name the redaction
    recognises.

    The filter groups carry the client's resource ids (folder paths), so the
    INFO line reports how many there are and never what they are.
    """

    @pytest_asyncio.fixture(autouse=True)
    async def connect(self):
        await RabbitMQBase.connector.connect()

    @pytest.fixture
    def create_records(self, caplog, mock_chan, mock_queue, filter_groups, mocker):
        async def _run():
            mocker.patch.object(RabbitMQBase.connector, "get_exchange")
            mock_chan.declare_queue.return_value = mock_queue

            with caplog.at_level(logging.DEBUG, logger=rabbitmq_base.logger.name):
                await RabbitMQBase._create_queue(
                    mock_chan, filter_groups, True, queue_id=_CREATE_QUEUE_ID
                )
            return caplog.records

        return _run

    async def test_a_create_logs_something_to_inspect(self, create_records):
        # Guards the guards below: an empty capture would make them vacuous.
        assert await create_records() != []

    async def test_logs_the_queue_id_verbatim(self, create_records):
        records = await create_records()

        assert any(f"id {_CREATE_QUEUE_ID}" in r.getMessage() for r in records)

    async def test_does_not_redact_the_durable_broker_name(self, create_records):
        records = await create_records()
        redacted_marker = redact_reconnect_token(_CREATE_QUEUE_ID)

        assert not any(redacted_marker in r.getMessage() for r in records)

    async def test_logs_the_durable_broker_name_verbatim(self, create_records):
        # The positive half of the guard above: an operator pastes this
        # spelling straight into the broker's management UI.
        records = await create_records()
        expected = f"name event-queue:{_CREATE_QUEUE_ID}"

        assert any(expected in r.getMessage() for r in records)

    async def test_counts_the_filter_groups_rather_than_naming_them(
        self, create_records
    ):
        records = await create_records()

        assert any("filter_groups=1" in r.getMessage() for r in records)

    async def test_does_not_name_a_resource_at_info(
        self, create_records, filter_groups
    ):
        # The groups carry the client's resource ids (folder paths). DEBUG
        # lines are opt-in diagnostics; INFO and above reach production logs.
        resource_id = filter_groups[0].filters[0].resource_id
        records = await create_records()

        assert [
            r
            for r in records
            if r.levelno >= logging.INFO and resource_id in str(r.__dict__)
        ] == []


# --------------------------------------------------------------------------
# Binding keys and resource ids stay out of the log lines (b.ezn)
# --------------------------------------------------------------------------


@pytest.mark.asyncio
class TestCreateQueueBindingLog:
    """
    The line written when a queue is bound reports how many keys it bound,
    not the keys: each key segment is a short hash of a path segment, which
    a list of candidate names reverses.
    """

    @pytest_asyncio.fixture(autouse=True)
    async def connect(self, mocker):
        await RabbitMQBase.connector.connect()
        mocker.patch.object(RabbitMQBase.connector, "get_exchange")

    @pytest.fixture
    def binding_records(self, mock_chan, caplog):
        async def _run():
            with caplog.at_level(logging.DEBUG, logger=rabbitmq_base.logger.name):
                await RabbitMQBase._create_queue(
                    mock_chan, [storage_group(SENTINEL_FOLDER)], durable=False
                )
            return caplog.records

        return _run

    async def test_no_record_carries_a_binding_key(self, binding_records):
        records = await binding_records()

        assert binding_key(SENTINEL_FOLDER) not in texts(records)

    async def test_the_line_counts_the_bindings(self, binding_records):
        records = await binding_records()

        assert any(
            r.getMessage().endswith(" bound to exchange with 1 bindings")
            for r in records
        )
