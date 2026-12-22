# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
import pytest_asyncio

from notification_common.rabbitmq.channel_pool import (
    ChannelPool,
    ChannelPoolConfig,
)


@pytest.mark.asyncio
class TestPoolNameLogPrefix:
    """
    Test that a named pool labels its log lines and an unnamed one does not.

    A process running two pools is only reconstructable from an incident
    timeline if each pool's lines say which pool emitted them. An unnamed pool
    must keep logging exactly the messages operators already grep for.
    """

    @pytest_asyncio.fixture
    async def named_pool(self, mock_connection_with_factory):
        return ChannelPool(
            mock_connection_with_factory, ChannelPoolConfig(min_size=1), name="durable"
        )

    @pytest_asyncio.fixture
    async def unnamed_pool(self, mock_connection_with_factory):
        return ChannelPool(mock_connection_with_factory, ChannelPoolConfig(min_size=1))

    async def test_named_pool_prefixes_its_initialize_lines(
        self, named_pool, pool_log_messages
    ):
        await named_pool.initialize()

        assert "[durable] Channel pool initialized" in pool_log_messages()

    async def test_named_pool_prefixes_its_close_lines(
        self, named_pool, pool_log_messages
    ):
        await named_pool.initialize()

        await named_pool.close_all()

        assert "[durable] All channels closed" in pool_log_messages()

    async def test_named_pool_prefixes_every_line_it_emits(
        self, named_pool, pool_log_messages
    ):
        await named_pool.initialize()
        await named_pool.close_all()

        assert all(message.startswith("[durable] ") for message in pool_log_messages())

    async def test_named_pool_prefixes_its_double_return_warning(
        self, named_pool, pool_log_messages
    ):
        """The line most worth attributing to a pool is the bug warning."""
        await named_pool.initialize()
        channel = await named_pool.get_channel()
        await named_pool.return_channel(channel)

        await named_pool.return_channel(channel)

        assert any(
            message.startswith("[durable] Attempted to return a channel")
            for message in pool_log_messages()
        )

    async def test_unnamed_pool_initialize_lines_are_unchanged(
        self, unnamed_pool, pool_log_messages
    ):
        await unnamed_pool.initialize()

        assert "Channel pool initialized" in pool_log_messages()

    async def test_unnamed_pool_close_lines_are_unchanged(
        self, unnamed_pool, pool_log_messages
    ):
        await unnamed_pool.initialize()

        await unnamed_pool.close_all()

        assert "All channels closed" in pool_log_messages()

    async def test_unnamed_pool_emits_no_bracket_prefix_at_all(
        self, unnamed_pool, pool_log_messages
    ):
        await unnamed_pool.initialize()
        await unnamed_pool.close_all()

        assert not any(message.startswith("[") for message in pool_log_messages())
