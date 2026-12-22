# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from asyncio import Future

import aio_pika
import pytest
import pytest_asyncio

from notification_common.rabbitmq.rabbitmq_connector import RabbitMQConnector


@pytest_asyncio.fixture
async def mock_chan(mocker):
    return mocker.patch.object(aio_pika.robust_channel, "RobustChannel", autospec=True)


@pytest_asyncio.fixture(autouse=True)
async def mock_conn(mock_chan, mocker):
    conn = mocker.patch.object(
        aio_pika.robust_connection, "RobustConnection", autospec=True
    )
    conn.channel.return_value = Future()
    conn.channel.return_value.set_result(mock_chan)
    mocker.patch.object(aio_pika, "connect_robust", return_value=conn)

    return conn


@pytest.fixture
def rabbitmq():
    return RabbitMQConnector()
