# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import logging

import pytest
import pytest_asyncio

from notification_common.config.common_settings import common_settings
from notification_common.rabbitmq.channel_pool import (
    ChannelInfo,
    ChannelPool,
    ChannelPoolConfig,
    DurableChannelPoolConfig,
)

# A per-pool wait short enough that an exhausted pool fails the test fast.
SHORT_WAIT_MS = 50

# The logger the pool emits through.
POOL_LOGGER_NAME = "notification_common.rabbitmq.channel_pool"

# mock_connection, mock_channel_factory, and mock_connection_with_factory live in
# tests/rabbitmq/conftest.py because more than one module in that directory
# needs them. The fixtures below stay local to this package on purpose:
# reset_settings is autouse and would change the conditions for the directory's
# other modules.


@pytest_asyncio.fixture
async def channel_pool(mock_connection_with_factory):
    """Create a ChannelPool instance for testing."""
    return ChannelPool(mock_connection_with_factory)


@pytest_asyncio.fixture(autouse=True)
async def reset_settings():
    """Pin a deliberate, minimal test baseline for each test.

    These are NOT the shipped configuration: the shipped non-durable defaults
    are pool_size 100, client_limit 8, prefetch 15. The values pinned below
    (pool_size 25, min_size 20, prefetch 500, wait_ms 500, client_limit 1) are
    a small, legible baseline chosen so the pool arithmetic in this package is
    easy to reason about (e.g. max_client_capacity == 25 == 25 * 1). Keep
    client_limit at 1 here: assertions like max_client_capacity == 25 are
    load-bearing on it. A test that wants the shipped packing density sets the
    global explicitly.
    """
    original_values = {}
    for attr in [
        "rabbitmq_channel_pool_size",
        "rabbitmq_channel_pool_min_size",
        "rabbitmq_channel_prefetch_count",
        "rabbitmq_channel_wait_ms",
        "rabbitmq_channel_client_limit",
        "rabbitmq_channel_overflow_enabled",
        # The durable globals are only saved and restored, never overridden:
        # TestDurableChannelPoolConfig asserts against whatever they ship as,
        # and mutates them in place, so it needs the restore but not a reset.
        "rabbitmq_durable_channel_pool_size",
        "rabbitmq_durable_channel_pool_min_size",
        "rabbitmq_durable_channel_prefetch_count",
        "rabbitmq_durable_channel_wait_ms",
        "rabbitmq_durable_channel_client_limit",
    ]:
        original_values[attr] = getattr(common_settings, attr)

    # Set test defaults
    common_settings.rabbitmq_channel_pool_size = 25
    common_settings.rabbitmq_channel_pool_min_size = 20
    common_settings.rabbitmq_channel_prefetch_count = 500
    common_settings.rabbitmq_channel_wait_ms = 500
    common_settings.rabbitmq_channel_client_limit = 1
    # Pinned to the shipped default rather than off, so the package's baseline
    # describes production: the non-durable pool is two-tier out of the box.
    # A test that wants today's one-tier semantics turns it off explicitly (see
    # strict_configured_pool). There is deliberately no durable counterpart --
    # DurableChannelPoolConfig hard-overrides the property instead.
    common_settings.rabbitmq_channel_overflow_enabled = True

    yield

    # Restore original values
    for attr, value in original_values.items():
        setattr(common_settings, attr, value)


@pytest_asyncio.fixture
async def reinitialize_pool():
    """Factory fixture to reinitialize a pool with custom settings or config."""

    async def _reinitialize(pool, config=None, **settings):
        """
        Reinitialize the pool with the given global settings or per-pool config.

        Without a config the pool itself is emptied and reinitialized, so the
        given global settings take effect. With a config a fresh pool carrying
        that config is built over the same connection and returned, leaving the
        globals untouched.
        """
        # Set any provided settings
        for key, value in settings.items():
            setattr(common_settings, key, value)

        if config is not None:
            # noinspection PyProtectedMember
            pool = ChannelPool(pool._connection, config)
        else:
            # Clear the pool
            pool._initialized = False
            # noinspection PyProtectedMember
            pool._all_channels.clear()
            # noinspection PyProtectedMember
            while not pool._available_channels.empty():
                # noinspection PyProtectedMember
                pool._available_channels.get_nowait()

        # Reinitialize
        await pool.initialize()
        return pool

    return _reinitialize


@pytest_asyncio.fixture
async def configured_pool(channel_pool, reinitialize_pool):
    """
    Factory fixture for an initialized pool built from an explicit config.

    The globals stay at the defaults pinned by reset_settings, so any value a
    test passes here is honored only if the pool read its own config. Those
    defaults leave rabbitmq_channel_overflow_enabled on, so the pool this
    builds is overflow-enabled and packs past client_limit once every channel
    is open and full. Use strict_configured_pool for a non-durable pool that
    keeps the one-tier semantics, or durable_configured_pool for a durable pool
    that is strict by construction.
    """

    async def _configured_pool(**config_values):
        """Build and initialize a pool with the given per-pool config values."""
        return await reinitialize_pool(
            channel_pool, config=ChannelPoolConfig(**config_values)
        )

    return _configured_pool


@pytest_asyncio.fixture
async def strict_configured_pool(configured_pool):
    """
    Factory fixture for a configured pool with the overflow band turned off.

    Same shape as configured_pool, but the process-global overflow switch is
    off, so the pool refuses with ChannelNotAvailableError once it is full
    rather than packing past client_limit. reset_settings restores the global
    afterwards, so this fixture needs no teardown of its own.
    """

    async def _strict_configured_pool(**config_values):
        """Build and initialize an overflow-disabled pool."""
        common_settings.rabbitmq_channel_overflow_enabled = False
        return await configured_pool(**config_values)

    return _strict_configured_pool


@pytest_asyncio.fixture
async def durable_configured_pool(channel_pool, reinitialize_pool):
    """
    Factory fixture for an initialized pool built from a durable config.

    The durable pool is strict by construction -- DurableChannelPoolConfig
    hard-overrides overflow_enabled to False -- so this builds a pool that
    stays one-tier no matter how the non-durable global is set. Unset values
    follow the durable rabbitmq_durable_channel_* globals, which reset_settings
    saves and restores but never overrides.
    """

    async def _durable_configured_pool(**config_values):
        """Build and initialize a pool with the given durable config values."""
        return await reinitialize_pool(
            channel_pool, config=DurableChannelPoolConfig(**config_values)
        )

    return _durable_configured_pool


@pytest.fixture
def channel_collector():
    """Fixture that provides a helper to collect multiple channels."""

    def _collect_channels(pool, count):
        """Collect the specified number of channels from the pool."""

        async def _inner():
            channels = []
            for _ in range(count):
                channel = await pool.get_channel()
                channels.append(channel)
            return channels

        return _inner()

    return _collect_channels


@pytest.fixture
def pool_log_messages(real_get_logger, caplog):
    """
    Capture the messages the channel pool logs during the test.

    ``real_get_logger`` restores the stdlib ``logging.getLogger`` so caplog
    captures at all; this hands back a callable returning the messages logged
    so far.
    """
    # DEBUG so the capture spans every level the pool logs at, and the
    # every-line assertions really do see every line.
    caplog.set_level(logging.DEBUG, logger=POOL_LOGGER_NAME)

    def _messages():
        return [
            record.getMessage()
            for record in caplog.records
            if record.name == POOL_LOGGER_NAME
        ]

    return _messages


@pytest.fixture
def mock_channel_info_factory(mock_channel_factory):
    """Factory fixture for creating mock ChannelInfo objects."""

    def _create_channel_info(is_closed=False, client_count=0):
        """Create a mock ChannelInfo with specified properties."""
        mock_channel = mock_channel_factory()
        mock_channel.is_closed = is_closed
        channel_info = ChannelInfo(mock_channel)
        # Set client count by incrementing
        for _ in range(client_count):
            channel_info.increment_clients()
        return channel_info

    return _create_channel_info
