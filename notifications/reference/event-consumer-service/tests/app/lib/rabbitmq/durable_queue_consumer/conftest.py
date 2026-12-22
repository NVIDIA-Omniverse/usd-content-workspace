# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The channel mocks, consume-loop stand-ins and consumer fixture the durable
queue consumer tests share.
"""

import pytest

from app.lib.models.event_message import EventMessage

from app.lib.rabbitmq import DurableQueueConsumer
from app.lib.rabbitmq.rabbitmq_base import RabbitMQBase


@pytest.fixture
def mock_temp_chan(mocker):
    """Create a separate mock channel for temporary channel existence checks."""
    temp_chan = mocker.MagicMock()
    temp_chan.declare_queue = mocker.AsyncMock()
    return temp_chan


@pytest.fixture
def mock_channel_context(mocker, mock_chan, mock_temp_chan):
    """
    Fixture to mock both get_channel and get_temporary_channel context managers.

    The get_queue method first checks queue existence with a temporary channel,
    then uses the pool channel. Both need to be mocked for tests that call
    methods using get_queue.
    """
    # Mock the pool channel context manager. autospec pins the mock to the
    # connector's real get_channel signature, so a production call with a
    # misspelled pool kwarg (durable=True) raises TypeError instead of
    # silently satisfying the durable_pool=True assertions of the tests
    # that use this fixture.
    mock_pool_context = mocker.AsyncMock()
    mock_pool_context.__aenter__.return_value = mock_chan
    mock_get_channel = mocker.patch.object(
        DurableQueueConsumer.connector, "get_channel", autospec=True
    )
    mock_get_channel.return_value = mock_pool_context

    # Mock the temporary channel context manager
    mock_temp_context = mocker.AsyncMock()
    mock_temp_context.__aenter__.return_value = mock_temp_chan
    mocker.patch.object(
        DurableQueueConsumer.connector,
        "get_temporary_channel",
        return_value=mock_temp_context,
    )
    return mock_chan


@pytest.fixture
def consumer():
    return DurableQueueConsumer


@pytest.fixture
def mock_channel_direct(mocker, mock_chan, mock_temp_chan):
    """Mock get_channel_direct, return_channel, and get_temporary_channel
    for consume_with_acks tests."""
    # autospec (rather than a bare AsyncMock, which accepts any kwarg) pins
    # the mock to the connector's real get_channel_direct signature, so a
    # production call with a misspelled pool kwarg (durable=True) raises
    # TypeError instead of silently satisfying the durable_pool=True
    # assertions of the tests that use this fixture.
    mock_get_channel_direct = mocker.patch.object(
        DurableQueueConsumer.connector,
        "get_channel_direct",
        autospec=True,
    )
    mock_get_channel_direct.return_value = mock_chan
    mocker.patch.object(
        DurableQueueConsumer.connector,
        "return_channel",
    )
    # Mock get_temporary_channel so get_queue -> _assert_queue_exists
    # doesn't hit the real connector (which can trigger pool channel
    # creation and a spurious set_qos call on mock_chan).
    mock_temp_context = mocker.AsyncMock()
    mock_temp_context.__aenter__.return_value = mock_temp_chan
    mocker.patch.object(
        DurableQueueConsumer.connector,
        "get_temporary_channel",
        return_value=mock_temp_context,
    )
    return mock_chan


@pytest.fixture
def mock_consume_with_acks(mocker):
    """Mock _consume_with_client_acks to yield test messages."""

    async def mock_gen(
        _queue, _authz_check, _ack_tracker, on_cleanup_complete=None, **_kwargs
    ):
        try:
            for i in range(3):
                yield EventMessage({"a": "b"}, delivery_tag=i + 1)
        finally:
            if on_cleanup_complete:
                await on_cleanup_complete()

    mocker.patch.object(
        RabbitMQBase,
        "_consume_with_client_acks",
        side_effect=mock_gen,
    )


@pytest.fixture
def mock_consume_delayed(mocker):
    """Mock _consume_with_delayed_acks to yield test messages and run cleanup."""

    async def mock_gen(_queue, _authz_check, on_cleanup_complete=None, **_kwargs):
        try:
            for i in range(3):
                yield EventMessage({"a": "b"}, delivery_tag=i + 1)
        finally:
            if on_cleanup_complete:
                await on_cleanup_complete()

    mocker.patch.object(
        RabbitMQBase,
        "_consume_with_delayed_acks",
        side_effect=mock_gen,
    )


@pytest.fixture
def every_channel_source(mock_channel_context, mock_channel_direct):
    """
    Mock every way an operation can reach the broker: the pooled checkout,
    the direct checkout and the temporary channel the existence probe uses.
    The probe's passive declare succeeds, so a create that got that far
    would find the queue already there.
    """
    return DurableQueueConsumer.connector
