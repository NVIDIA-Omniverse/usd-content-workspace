# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The per-pool channel limits for ChannelPool.

Internal: consumers import ChannelPoolConfig and DurableChannelPoolConfig from
notification_common.rabbitmq.channel_pool, which re-exports both.
"""

from notification_common.config.common_settings import common_settings


class ChannelPoolConfig:
    """
    The per-pool channel limits for a single ChannelPool.

    Each value may be set explicitly to give one pool limits that differ from
    every other pool in the process. Any value left as None instead follows the
    process-global common_settings value, and that fallback is resolved on each
    read rather than snapshotted at construction, so a pool constructed before
    the settings are adjusted still sees the adjustment.

    An explicit value always wins over the global, including an explicit 0.

    One value is an exception to all of the above: overflow_enabled is
    global-only BY DESIGN. It takes no constructor parameter and has no
    per-pool backing field, and that absence is deliberate rather than an
    oversight to be "fixed" later. Giving the non-durable pool its own config
    object is what this design rules out, because a consuming service's stream
    memory cap couples to the process-wide globals, and that coupling holds
    only while the pool carries no per-pool overrides. The durable pool opts
    out by overriding the property, not by being constructed differently.

    :param pool_size: The maximum number of channels the pool may open.
        Defaults to common_settings.rabbitmq_channel_pool_size.
    :param min_size: The number of channels created when the pool is
        initialized. Defaults to
        common_settings.rabbitmq_channel_pool_min_size.
    :param client_limit: The maximum number of concurrent clients that may
        share a single channel. Defaults to
        common_settings.rabbitmq_channel_client_limit. This is a hard
        per-channel bound only while overflow is disabled; on an
        overflow-enabled pool it is a packing target that admission may exceed
        in the overflow band.
    :param prefetch_count: The QoS prefetch count applied to each channel in
        the pool. Defaults to
        common_settings.rabbitmq_channel_prefetch_count.
    :param wait_ms: How long, in milliseconds, a caller waits for a channel
        before the pool raises ChannelNotAvailableError. Defaults to
        common_settings.rabbitmq_channel_wait_ms.

    Not a constructor parameter:

    :ivar overflow_enabled: Whether the pool admits a checkout past
        client_limit onto the least-loaded open channel once every channel is
        open and full. Always follows
        common_settings.rabbitmq_channel_overflow_enabled; it cannot be
        overridden per pool.
    """

    def __init__(
        self,
        pool_size: int | None = None,
        min_size: int | None = None,
        client_limit: int | None = None,
        prefetch_count: int | None = None,
        wait_ms: int | None = None,
    ):
        self._pool_size = pool_size
        self._min_size = min_size
        self._client_limit = client_limit
        self._prefetch_count = prefetch_count
        self._wait_ms = wait_ms

    @property
    def pool_size(self) -> int:
        """The maximum number of channels the pool may open."""
        if self._pool_size is not None:
            return self._pool_size
        return common_settings.rabbitmq_channel_pool_size

    @property
    def min_size(self) -> int:
        """The number of channels created when the pool is initialized."""
        if self._min_size is not None:
            return self._min_size
        return common_settings.rabbitmq_channel_pool_min_size

    @property
    def client_limit(self) -> int:
        """
        The maximum number of concurrent clients sharing one channel.

        A hard per-channel bound only while overflow is disabled; on an
        overflow-enabled pool it is a packing target that admission may exceed
        in the overflow band.
        """
        if self._client_limit is not None:
            return self._client_limit
        return common_settings.rabbitmq_channel_client_limit

    @property
    def prefetch_count(self) -> int:
        """The QoS prefetch count applied to each channel in the pool."""
        if self._prefetch_count is not None:
            return self._prefetch_count
        return common_settings.rabbitmq_channel_prefetch_count

    @property
    def wait_ms(self) -> int:
        """How long, in milliseconds, a caller waits for a channel."""
        if self._wait_ms is not None:
            return self._wait_ms
        return common_settings.rabbitmq_channel_wait_ms

    @property
    def overflow_enabled(self) -> bool:
        """
        Whether the pool admits a checkout past client_limit when full.

        Global-only by design (see the class docstring): there is no
        constructor parameter and no per-pool backing field, so this always
        follows common_settings and is resolved on each read.
        """
        return common_settings.rabbitmq_channel_overflow_enabled


class DurableChannelPoolConfig(ChannelPoolConfig):
    """
    The per-pool channel limits for the durable / DLQ-browse ChannelPool.

    Identical to ChannelPoolConfig except that any value left as None follows
    the durable rabbitmq_durable_channel_* settings instead of the non-durable
    rabbitmq_channel_* ones. As with ChannelPoolConfig, that fallback is
    late-bound: it is resolved from common_settings on each read rather than
    snapshotted at construction, so a pool constructed before the durable
    settings are adjusted still sees the adjustment.

    An explicit value always wins over the global, including an explicit 0.

    The durable pool stays strict by construction: overflow_enabled is
    overridden to False unconditionally, so the overflow band never applies
    here no matter how the process-global flag is set, and there is
    deliberately no rabbitmq_durable_channel_overflow_enabled setting to make
    it configurable. The resulting contract -- client_limit of 1 keeping a
    durable checkout exclusive on its channel, and a hard refusal with
    ChannelNotAvailableError once pool_size channels are all checked out -- is
    what the durable-pool tests, in this library and in its consuming
    services, assert against; relaxing it would silently break those
    assertions.

    :param pool_size: The maximum number of channels the pool may open.
        Defaults to common_settings.rabbitmq_durable_channel_pool_size.
    :param min_size: The number of channels created when the pool is
        initialized. Defaults to
        common_settings.rabbitmq_durable_channel_pool_min_size, which is 0 so
        the durable pool opens no channels until a durable checkout needs one.
    :param client_limit: The maximum number of concurrent clients that may
        share a single channel. Defaults to
        common_settings.rabbitmq_durable_channel_client_limit, which is 1 so
        durable checkouts stay exclusive.
    :param prefetch_count: The QoS prefetch count applied to each channel in
        the pool. Defaults to
        common_settings.rabbitmq_durable_channel_prefetch_count.
    :param wait_ms: How long, in milliseconds, a caller waits for a channel
        before the pool raises ChannelNotAvailableError. Defaults to
        common_settings.rabbitmq_durable_channel_wait_ms.
    """

    @property
    def pool_size(self) -> int:
        """The maximum number of channels the pool may open."""
        if self._pool_size is not None:
            return self._pool_size
        return common_settings.rabbitmq_durable_channel_pool_size

    @property
    def min_size(self) -> int:
        """The number of channels created when the pool is initialized."""
        if self._min_size is not None:
            return self._min_size
        return common_settings.rabbitmq_durable_channel_pool_min_size

    @property
    def client_limit(self) -> int:
        """The maximum number of concurrent clients sharing one channel."""
        if self._client_limit is not None:
            return self._client_limit
        return common_settings.rabbitmq_durable_channel_client_limit

    @property
    def prefetch_count(self) -> int:
        """The QoS prefetch count applied to each channel in the pool."""
        if self._prefetch_count is not None:
            return self._prefetch_count
        return common_settings.rabbitmq_durable_channel_prefetch_count

    @property
    def wait_ms(self) -> int:
        """How long, in milliseconds, a caller waits for a channel."""
        if self._wait_ms is not None:
            return self._wait_ms
        return common_settings.rabbitmq_durable_channel_wait_ms

    @property
    def overflow_enabled(self) -> bool:
        """
        Always False: the durable pool never admits past client_limit.

        Ignores common_settings.rabbitmq_channel_overflow_enabled, which
        governs the non-durable pool only.
        """
        return False
