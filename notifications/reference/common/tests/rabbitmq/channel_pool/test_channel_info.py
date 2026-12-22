# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from unittest.mock import AsyncMock

import pytest

from notification_common.config.common_settings import common_settings
from notification_common.rabbitmq.channel_pool import (
    ChannelInfo,
    ChannelPoolConfig,
)


class TestChannelInfo:
    """Test the ChannelInfo helper class."""

    @pytest.fixture
    def mock_channel(self):
        channel = AsyncMock()
        channel.is_closed = False
        return channel

    @pytest.fixture
    def channel_info(self, mock_channel):
        return ChannelInfo(mock_channel)

    @pytest.fixture
    def channel_info_limit_two(self, mock_channel):
        """A ChannelInfo whose config allows 2 clients while the global allows 1."""
        return ChannelInfo(mock_channel, ChannelPoolConfig(client_limit=2))

    def test_init(self, channel_info, mock_channel):
        assert channel_info.channel == mock_channel
        assert channel_info.client_count == 0
        assert channel_info.is_available is True

    def test_increment_clients(self, channel_info):
        channel_info.increment_clients()
        assert channel_info.client_count == 1
        assert channel_info.is_available is False

    def test_increment_clients_multiple_allowed(self, channel_info):
        common_settings.rabbitmq_channel_client_limit = 2
        channel_info.increment_clients()
        assert channel_info.client_count == 1
        assert channel_info.is_available is True

    def test_stays_available_below_an_explicit_client_limit(
        self, channel_info_limit_two
    ):
        channel_info_limit_two.increment_clients()

        assert channel_info_limit_two.is_available is True

    def test_becomes_unavailable_at_an_explicit_client_limit(
        self, channel_info_limit_two
    ):
        channel_info_limit_two.increment_clients()
        channel_info_limit_two.increment_clients()

        assert channel_info_limit_two.is_available is False

    def test_decrement_clients(self, channel_info):
        channel_info.increment_clients()
        result = channel_info.decrement_clients()
        assert result is True
        assert channel_info.client_count == 0
        assert channel_info.is_available is True

    def test_decrement_clients_returns_false_when_already_zero(self, channel_info):
        """Test that decrementing at 0 returns False and doesn't go negative."""
        assert channel_info.client_count == 0
        result = channel_info.decrement_clients()
        assert result is False
        assert channel_info.client_count == 0  # Should not go negative

    def test_is_closed_when_open(self, channel_info, mock_channel):
        mock_channel.is_closed = False
        assert channel_info.is_closed() is False

    def test_is_closed_when_closed(self, channel_info, mock_channel):
        mock_channel.is_closed = True
        assert channel_info.is_closed() is True
