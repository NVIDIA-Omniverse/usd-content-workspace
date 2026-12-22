# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
from unittest.mock import AsyncMock, Mock

import aio_pika
import aiormq
import pytest
import pytest_asyncio

#: The broker that the library objects below are built for. No broker is ever
#: contacted there.
BROKER_HOST = "broker.example"
BROKER_URL = f"amqp://guest:guest@{BROKER_HOST}:5672/"
#: The text of the OSError that a refused TCP connect to the broker raises.
CONNECT_REFUSED_TEXT = f"Connect call failed ('{BROKER_HOST}', 5672)"


@pytest_asyncio.fixture
async def mock_connection():
    """Mock RabbitMQ connection."""
    return Mock()


@pytest_asyncio.fixture
async def mock_channel_factory():
    """Mock RabbitMQ channel factory that creates fresh channels."""

    def create_mock_channel():
        channel = AsyncMock()
        channel.is_closed = False
        channel.set_qos = AsyncMock()
        channel.close = AsyncMock()
        return channel

    return create_mock_channel


@pytest_asyncio.fixture
async def mock_connection_with_factory(mock_connection, mock_channel_factory):
    """Mock connection that creates fresh channels on each call."""
    mock_connection.channel = AsyncMock(side_effect=mock_channel_factory)
    return mock_connection


# The fixtures below return what aio-pika and aiormq themselves raise, from
# their own raise sites, on library objects built without a broker, so that a
# reword of any of those texts fails a test of the publish reasons.


@pytest_asyncio.fixture
async def exchange_publish_closed_error():
    """
    Return what aio-pika's ``Exchange.publish`` raises on a closed channel.

    The channel was never opened, which aio-pika reports as closed.
    """
    channel = aio_pika.Channel(aio_pika.Connection(BROKER_URL))
    exchange = aio_pika.Exchange(channel, "events")
    with pytest.raises(aiormq.exceptions.ChannelInvalidStateError) as raised:
        await exchange.publish(aio_pika.Message(b"event"), routing_key="key")
    return raised.value


@pytest_asyncio.fixture
async def channel_lock_closed_error():
    """Return what aiormq's ``Channel.lock`` raises on a closed channel."""
    connection = aiormq.Connection(BROKER_URL)
    # A connected broker's Connection.Tune sets this; aiormq's Channel reads it.
    connection.connection_tune = aiormq.spec.Connection.Tune(frame_max=131072)
    channel = aiormq.Channel(connection, 1, publisher_confirms=False)
    await channel.close()
    with pytest.raises(aiormq.exceptions.ChannelInvalidStateError) as raised:
        _ = channel.lock
    await connection.close()
    return raised.value


@pytest_asyncio.fixture
async def connection_closed_error():
    """
    Return what aiormq's ``Connection.channel`` raises on a closed connection.

    The channel pool reaches it when it opens a new channel.
    """
    connection = aiormq.Connection(BROKER_URL)
    # Connection.channel first waits until the connection was made.
    connection.connected.set()
    await connection.close()
    with pytest.raises(RuntimeError) as raised:
        await connection.channel()
    return raised.value


@pytest_asyncio.fixture
async def connect_failed_error(mocker):
    """
    Return what aiormq's ``Connection.connect`` raises when the broker refuses
    the TCP connect, which puts the broker's address into the exception's text.
    """
    mocker.patch.object(
        asyncio,
        "open_connection",
        side_effect=ConnectionRefusedError(111, CONNECT_REFUSED_TEXT),
    )
    connection = aiormq.Connection(BROKER_URL)
    with pytest.raises(aiormq.exceptions.AMQPConnectionError) as raised:
        await connection.connect()
    await connection.close()
    return raised.value
