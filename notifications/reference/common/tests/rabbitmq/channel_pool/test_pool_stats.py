# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest

from notification_common.config.common_settings import common_settings
from notification_common.rabbitmq.channel_pool import (
    ChannelPool,
    DurableChannelPoolConfig,
)


class TestPoolStats:
    """Test the pool_stats method."""

    def test_returns_correct_stats_when_empty(self, channel_pool):
        stats = channel_pool.pool_stats()

        expected = {
            "min_pool_size": common_settings.rabbitmq_channel_pool_min_size,
            "max_pool_size": common_settings.rabbitmq_channel_pool_size,
            "channel_client_limit": common_settings.rabbitmq_channel_client_limit,
            "total_channel_count": 0,
            "available_channel_count": 0,
            "in_use_channel_count": 0,
            "total_client_count": 0,
            "max_client_capacity": (
                common_settings.rabbitmq_channel_pool_size
                * common_settings.rabbitmq_channel_client_limit
            ),
            "overflow_enabled": common_settings.rabbitmq_channel_overflow_enabled,
            "initialized": False,
            "closed": False,
        }
        assert stats == expected

    def test_reports_overflow_disabled_for_a_durable_pool(
        self, mock_connection_with_factory
    ):
        """The durable pool advertises its strictness to readiness callers."""
        common_settings.rabbitmq_channel_overflow_enabled = True
        pool = ChannelPool(mock_connection_with_factory, DurableChannelPoolConfig())

        assert pool.pool_stats()["overflow_enabled"] is False

    @pytest.mark.asyncio
    async def test_returns_correct_stats_after_initialization(self, channel_pool):
        await channel_pool.initialize()

        stats = channel_pool.pool_stats()

        assert stats["total_channel_count"] == 20
        assert stats["available_channel_count"] == 20
        assert stats["in_use_channel_count"] == 0
        assert stats["total_client_count"] == 0
        assert stats["max_client_capacity"] == 25  # 25 * 1 (client_limit=1)
        assert stats["initialized"] is True
        assert stats["closed"] is False

    @pytest.mark.asyncio
    async def test_returns_correct_stats_with_channels_in_use(self, channel_pool):
        await channel_pool.initialize()

        # Get some channels
        await channel_pool.get_channel()
        await channel_pool.get_channel()

        stats = channel_pool.pool_stats()

        assert stats["total_channel_count"] == 20
        assert stats["available_channel_count"] == 18
        assert stats["in_use_channel_count"] == 2
        assert stats["total_client_count"] == 2

    @pytest.mark.asyncio
    async def test_returns_correct_stats_after_close(self, channel_pool):
        await channel_pool.initialize()
        await channel_pool.close_all()

        stats = channel_pool.pool_stats()

        assert stats["total_channel_count"] == 0
        assert stats["available_channel_count"] == 0
        assert stats["in_use_channel_count"] == 0
        assert stats["total_client_count"] == 0
        assert stats["initialized"] is False
        assert stats["closed"] is True

    @pytest.mark.asyncio
    async def test_returns_correct_client_count_with_multiple_clients_per_channel(
        self, reinitialize_pool, channel_pool
    ):
        """Test that total_client_count tracks all clients, not just channels."""
        pool = await reinitialize_pool(
            channel_pool,
            rabbitmq_channel_client_limit=3,
            rabbitmq_channel_pool_min_size=1,
            rabbitmq_channel_pool_size=2,
        )

        # Get 3 connections that will share channels
        await pool.get_channel()
        await pool.get_channel()
        await pool.get_channel()

        stats = pool.pool_stats()

        assert stats["total_client_count"] == 3
        # max_client_capacity = 2 pools * 3 clients per channel = 6
        assert stats["max_client_capacity"] == 6


@pytest.mark.asyncio
class TestDefaultConfiguration:
    """Test that a pool built without a config still follows the globals."""

    @pytest.mark.parametrize(
        "stat, setting",
        [
            ("min_pool_size", "rabbitmq_channel_pool_min_size"),
            ("max_pool_size", "rabbitmq_channel_pool_size"),
            ("channel_client_limit", "rabbitmq_channel_client_limit"),
        ],
    )
    async def test_reports_the_global_setting(self, channel_pool, stat, setting):
        assert channel_pool.pool_stats()[stat] == getattr(common_settings, setting)

    async def test_derives_max_client_capacity_from_the_globals(self, channel_pool):
        expected = (
            common_settings.rabbitmq_channel_pool_size
            * common_settings.rabbitmq_channel_client_limit
        )

        assert channel_pool.pool_stats()["max_client_capacity"] == expected

    async def test_picks_up_a_global_changed_after_construction(self, channel_pool):
        """The no-config path is bound late, not snapshotted at construction."""
        common_settings.rabbitmq_channel_client_limit = 4

        assert channel_pool.pool_stats()["channel_client_limit"] == 4
