# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
import pytest_asyncio
from notification_common.rabbitmq.channel_pool import ChannelPool, ChannelPoolConfig

from app.config import settings as _settings_module
from app.lib.permissions.storage_permissions import storage_permissions
from app.lib.rabbitmq import NonDurableQueueConsumer
from app.lib.rabbitmq import non_durable_queue_consumer as ndq_module
from app.lib.rabbitmq.non_durable_queue_consumer import logger
from app.lib.permissions.storage_permissions.cache_scope import CacheScope
from app.lib.rabbitmq.rabbitmq_base import RabbitMQBase, rabbitmq_connector
from tests.app.lib.rabbitmq.non_durable_queue_consumer.rigs import (
    FinalizationWitness,
    finalize_dropped_consumers,
)
from tests.fixtures.pool_release import releases_of

# --------------------------------------------------------------------------
# get_instance failures release the pool checkout exactly once (issue b.83d)
#
# A consumer ``get_instance`` built and then dropped on a failure is freed as
# soon as the last reference to that failure goes, and with the loop running
# its ``__del__`` schedules ``cleanup_channel()`` as a task at that moment.
# The task's release has not run yet when the call returns, so a count read
# straight after the failure misses it. Every release count on these paths
# therefore lets the loop turn first.
# --------------------------------------------------------------------------


class _DrainRaisingWriter:
    """
    A CacheWriter whose drain fails, as a Redis outage during teardown
    makes it.

    Shared by both error-path suites below so the two stay a faithful
    stand-in for the same class: it carries ``queue_ref`` as well as
    ``scope_key``, because the drain-failure lines the consumer logs on
    exactly this path name the writer by the reference.
    """

    def __init__(self, scope: CacheScope):
        self.scope_key = scope.key
        self.queue_ref = scope.queue_ref

    def start(self) -> None:
        pass

    async def drain_and_stop(self, timeout: float) -> None:
        raise Exception("redis outage during drain")


def _make_writer_drain_raise(mocker, lifecycle_patches) -> None:
    lifecycle_patches.CacheWriter.side_effect = _DrainRaisingWriter
    # The drain-failure line is logged with the drain's exception, whose
    # traceback holds get_instance's frame and so the consumer. pytest's log
    # capture keeps that record for the rest of the test, which would keep
    # the consumer alive, so its __del__ would never run and a release it
    # makes would go unseen.
    mocker.patch.object(logger, "exception")


@pytest.fixture
def writer_drain_raises(mocker, lifecycle_patches):
    """
    Make the writer's drain fail, as a Redis outage during the error-path
    teardown makes it, without the failure's log record keeping the
    consumer alive.
    """
    _make_writer_drain_raise(mocker, lifecycle_patches)


@pytest.fixture(params=["drain succeeds", "drain raises"])
def writer_drain_outcome(request, mocker, lifecycle_patches):
    """Each way the error path's writer drain can end."""
    if request.param == "drain raises":
        _make_writer_drain_raise(mocker, lifecycle_patches)


@pytest.fixture(params=["redis enabled", "redis disabled"])
def redis_either_way(request, mocker):
    """
    Each value of ``redis_enabled``. It is off by default in the settings
    and the Helm chart, so a default deployment reaches the error path with
    no writer to tear down.
    """
    mocker.patch.object(
        _settings_module.settings, "redis_enabled", request.param == "redis enabled"
    )


@pytest.mark.asyncio
class TestGetInstanceErrorPath:
    @pytest.fixture(autouse=True)
    def make_initialize_raise(self, mocker, lifecycle_patches):
        async def _boom(*_a, **_kw):
            raise RuntimeError("init boom")

        lifecycle_patches.initialize.side_effect = _boom
        return lifecycle_patches

    @pytest.fixture(autouse=True)
    def get_queue_returns_mock(self, mock_queue, mocker):
        mocker.patch.object(RabbitMQBase, "get_queue", return_value=mock_queue)

    async def test_unregisters_writer_on_error(
        self,
        redis_enabled,
        lifecycle_patches,
        mock_queue,
        mock_pool_channel,
        mock_return_channel,
    ):
        with pytest.raises(RuntimeError, match="init boom"):
            await NonDurableQueueConsumer.get_instance("test-queue-id")

        lifecycle_patches.unregister_writer.assert_called_once_with(
            lifecycle_patches.created_writers[0]
        )

    async def test_drains_writer_with_one_second_timeout_on_error(
        self,
        redis_enabled,
        mocker,
        mock_pool_channel,
        mock_return_channel,
        mock_queue,
    ):
        # Re-patch CacheWriter with a fake whose drain_and_stop captures
        # the timeout argument so we can assert SDD value of 1.0s.
        recorded_timeouts: list[float] = []

        class _CapturingWriter:
            def __init__(self, scope: CacheScope):
                self.scope_key = scope.key

            def start(self) -> None:
                pass

            async def drain_and_stop(self, timeout: float) -> None:
                recorded_timeouts.append(timeout)

        mocker.patch.object(ndq_module, "CacheWriter", side_effect=_CapturingWriter)
        mocker.patch.object(ndq_module, "register_writer")
        mocker.patch.object(ndq_module, "unregister_writer")
        mocker.patch.object(ndq_module, "set_active_queue_id", return_value="TOKEN")
        mocker.patch.object(ndq_module, "reset_active_queue_id")

        async def _boom(*_a, **_kw):
            raise RuntimeError("init boom")

        mocker.patch.object(storage_permissions, "initialize", side_effect=_boom)

        with pytest.raises(RuntimeError, match="init boom"):
            await NonDurableQueueConsumer.get_instance("test-queue-id")

        assert recorded_timeouts == [1.0]

    async def test_resets_context_var_token_on_error(
        self,
        redis_enabled,
        lifecycle_patches,
        mock_pool_channel,
        mock_return_channel,
    ):
        with pytest.raises(RuntimeError, match="init boom"):
            await NonDurableQueueConsumer.get_instance("test-queue-id")

        lifecycle_patches.reset_active_queue_id.assert_called_once_with("TOKEN")

    async def test_releases_channel_on_error(
        self,
        redis_either_way,
        lifecycle_patches,
        mock_pool_channel,
        mock_return_channel,
    ):
        with pytest.raises(RuntimeError, match="init boom"):
            await NonDurableQueueConsumer.get_instance("test-queue-id")
        await finalize_dropped_consumers()

        assert releases_of(mock_return_channel, mock_pool_channel) == 1

    async def test_a_reset_that_raises_still_releases_channel(
        self,
        redis_enabled,
        lifecycle_patches,
        mock_pool_channel,
        mock_return_channel,
    ):
        lifecycle_patches.reset_active_queue_id.side_effect = RuntimeError("reset boom")

        # ``excinfo`` is held until after the count on purpose, unlike the
        # counts above: it keeps the consumer alive, so ``__del__`` cannot
        # make the release and only one the error path made itself counts.
        with pytest.raises(RuntimeError, match="reset boom") as excinfo:
            await NonDurableQueueConsumer.get_instance("test-queue-id")
        await finalize_dropped_consumers()
        released = releases_of(mock_return_channel, mock_pool_channel)
        del excinfo

        assert released == 1

    async def test_drain_failure_does_not_block_channel_release(
        self,
        redis_enabled,
        writer_drain_raises,
        mock_pool_channel,
        mock_return_channel,
    ):
        with pytest.raises(RuntimeError, match="init boom"):
            await NonDurableQueueConsumer.get_instance("test-queue-id")
        await finalize_dropped_consumers()

        assert releases_of(mock_return_channel, mock_pool_channel) == 1

    @pytest.fixture(
        params=[
            "redis disabled",
            "redis enabled, drain succeeds",
            "redis enabled, drain raises",
        ]
    )
    def error_path_teardown(self, request, mocker, lifecycle_patches):
        """Each writer teardown the release counts in this class run through."""
        mocker.patch.object(
            _settings_module.settings,
            "redis_enabled",
            request.param != "redis disabled",
        )
        if request.param == "redis enabled, drain raises":
            _make_writer_drain_raise(mocker, lifecycle_patches)

    async def test_the_built_consumer_is_freed_before_the_release_count(
        self,
        error_path_teardown,
        lifecycle_patches,
        mock_pool_channel,
        mock_return_channel,
        built_consumers,
    ):
        # Precondition of the release counts above that drop the failure:
        # they can see a second release from ``__del__`` only if the
        # consumer is freed.
        with pytest.raises(RuntimeError, match="init boom"):
            await FinalizationWitness.get_instance("test-queue-id")
        await finalize_dropped_consumers()

        assert [ref() for ref in built_consumers] == [None]

    async def test_a_co_tenants_checkout_on_the_shared_channel_stays_counted(
        self,
        redis_either_way,
        lifecycle_patches,
        shared_channel_pool,
    ):
        await shared_channel_pool.get_channel()

        with pytest.raises(RuntimeError, match="init boom"):
            await NonDurableQueueConsumer.get_instance("test-queue-id")
        await finalize_dropped_consumers()

        assert shared_channel_pool.pool_stats()["total_client_count"] == 1


class _FakePoolChannel:
    """The part of a broker channel a ``ChannelPool`` reads and calls."""

    is_closed = False

    async def set_qos(self, prefetch_count: int) -> None:
        pass

    async def close(self) -> None:
        self.is_closed = True


class _FakePoolConnection:
    """A broker connection that opens a fresh ``_FakePoolChannel`` per call."""

    async def channel(self) -> _FakePoolChannel:
        return _FakePoolChannel()


@pytest_asyncio.fixture
async def shared_channel_pool(mocker):
    """
    A real non-durable ``ChannelPool`` that holds one channel and packs up to
    eight checkouts onto it, wired in as the connector's checkout and release.

    Every checkout shares that one channel, so a second release of any of
    them takes a co-tenant's place in the client count. A foreign channel
    that a leaked consumer releases is not the pool's and is ignored.
    """
    pool = ChannelPool(
        _FakePoolConnection(),
        ChannelPoolConfig(pool_size=1, min_size=1, client_limit=8),
    )
    await pool.initialize()
    mocker.patch.object(rabbitmq_connector, "get_channel_direct", pool.get_channel)
    mocker.patch.object(rabbitmq_connector, "return_channel", pool.return_channel)
    return pool


@pytest.mark.asyncio
class TestGetInstanceErrorPathUpdateQueueRaises:
    """
    Bee b.xbb regression: hoisting CacheWriter setup before update_queue
    creates a NEW failure surface — update_queue may raise AFTER the
    writer ContextVar is live. Verify that the error-path teardown still
    unregisters the writer, drains it, resets the ContextVar token, and
    releases the channel, exactly as it does for the pre-existing
    initialize-raises path.
    """

    @pytest.fixture(autouse=True)
    def get_queue_returns_mock(self, mock_queue, mocker):
        mocker.patch.object(RabbitMQBase, "get_queue", return_value=mock_queue)

    @pytest.fixture(autouse=True)
    def make_update_queue_raise(self, mocker):
        async def _boom(self, *_a, **_kw):
            raise RuntimeError("update_queue boom")

        return mocker.patch.object(NonDurableQueueConsumer, "update_queue", _boom)

    async def test_propagates_exception_out_of_get_instance(
        self,
        redis_enabled,
        lifecycle_patches,
        mock_pool_channel,
        mock_return_channel,
    ):
        with pytest.raises(RuntimeError, match="update_queue boom"):
            await NonDurableQueueConsumer.get_instance(
                queue_id="test-queue-id",
                filter_groups=["new"],
                previous_filter_groups=["old"],
            )

    async def test_unregisters_writer_on_error(
        self,
        redis_enabled,
        lifecycle_patches,
        mock_queue,
        mock_pool_channel,
        mock_return_channel,
    ):
        with pytest.raises(RuntimeError, match="update_queue boom"):
            await NonDurableQueueConsumer.get_instance(
                queue_id="test-queue-id",
                filter_groups=["new"],
                previous_filter_groups=["old"],
            )

        lifecycle_patches.unregister_writer.assert_called_once_with(
            lifecycle_patches.created_writers[0]
        )

    async def test_drains_writer_with_one_second_timeout_on_error(
        self,
        redis_enabled,
        mocker,
        mock_pool_channel,
        mock_return_channel,
        mock_queue,
    ):
        # Re-patch CacheWriter with a fake whose drain_and_stop captures
        # the timeout argument so we can assert the SDD value of 1.0s.
        recorded_timeouts: list[float] = []

        class _CapturingWriter:
            def __init__(self, scope: CacheScope):
                self.scope_key = scope.key

            def start(self) -> None:
                pass

            async def drain_and_stop(self, timeout: float) -> None:
                recorded_timeouts.append(timeout)

        mocker.patch.object(ndq_module, "CacheWriter", side_effect=_CapturingWriter)
        mocker.patch.object(ndq_module, "register_writer")
        mocker.patch.object(ndq_module, "unregister_writer")
        mocker.patch.object(ndq_module, "set_active_queue_id", return_value="TOKEN")
        mocker.patch.object(ndq_module, "reset_active_queue_id")

        with pytest.raises(RuntimeError, match="update_queue boom"):
            await NonDurableQueueConsumer.get_instance(
                queue_id="test-queue-id",
                filter_groups=["new"],
                previous_filter_groups=["old"],
            )

        assert recorded_timeouts == [1.0]

    async def test_resets_context_var_token_on_error(
        self,
        redis_enabled,
        lifecycle_patches,
        mock_pool_channel,
        mock_return_channel,
    ):
        with pytest.raises(RuntimeError, match="update_queue boom"):
            await NonDurableQueueConsumer.get_instance(
                queue_id="test-queue-id",
                filter_groups=["new"],
                previous_filter_groups=["old"],
            )

        lifecycle_patches.reset_active_queue_id.assert_called_once_with("TOKEN")

    async def test_releases_channel_on_error(
        self,
        redis_enabled,
        lifecycle_patches,
        mock_pool_channel,
        mock_return_channel,
    ):
        with pytest.raises(RuntimeError, match="update_queue boom"):
            await NonDurableQueueConsumer.get_instance(
                queue_id="test-queue-id",
                filter_groups=["new"],
                previous_filter_groups=["old"],
            )
        await finalize_dropped_consumers()

        assert releases_of(mock_return_channel, mock_pool_channel) == 1

    async def test_the_built_consumer_is_freed_before_the_release_count(
        self,
        redis_enabled,
        lifecycle_patches,
        mock_pool_channel,
        mock_return_channel,
        built_consumers,
        writer_drain_outcome,
    ):
        # Precondition of the release counts in this class: they can see a
        # second release from ``__del__`` only if the consumer is freed.
        with pytest.raises(RuntimeError, match="update_queue boom"):
            await FinalizationWitness.get_instance(
                queue_id="test-queue-id",
                filter_groups=["new"],
                previous_filter_groups=["old"],
            )
        await finalize_dropped_consumers()

        assert [ref() for ref in built_consumers] == [None]

    async def test_drain_failure_does_not_block_channel_release(
        self,
        redis_enabled,
        writer_drain_raises,
        mock_pool_channel,
        mock_return_channel,
    ):
        # The channel must still be released even though both update_queue
        # and the drain raise.
        with pytest.raises(RuntimeError, match="update_queue boom"):
            await NonDurableQueueConsumer.get_instance(
                queue_id="test-queue-id",
                filter_groups=["new"],
                previous_filter_groups=["old"],
            )
        await finalize_dropped_consumers()

        assert releases_of(mock_return_channel, mock_pool_channel) == 1
