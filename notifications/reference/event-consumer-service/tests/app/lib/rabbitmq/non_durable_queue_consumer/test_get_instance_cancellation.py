# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio

import pytest

from app.lib.rabbitmq import NonDurableQueueConsumer
from app.lib.permissions.storage_permissions.cache_scope import CacheScope
from app.lib.rabbitmq.rabbitmq_base import RabbitMQBase, rabbitmq_connector
from tests.app.lib.rabbitmq.non_durable_queue_consumer.rigs import (
    STEP_TIMEOUT_SECONDS,
    FinalizationWitness,
    blocking_step,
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


class _DrainBlockingWriter:
    """
    A CacheWriter whose drain sets ``pending`` and then never finishes, so a
    test can cancel ``get_instance``'s error path inside the writer teardown.
    """

    def __init__(self, scope: CacheScope, pending: asyncio.Event):
        self.scope_key = scope.key
        self.queue_ref = scope.queue_ref
        self.pending = pending

    def start(self) -> None:
        pass

    async def drain_and_stop(self, timeout: float) -> None:
        await blocking_step(self.pending)()


def _block_writer_drain(lifecycle_patches) -> asyncio.Event:
    """
    Make the error path's writer drain hang until it is cancelled. Returns
    the event set once the drain is pending.
    """
    pending = asyncio.Event()
    lifecycle_patches.CacheWriter.side_effect = lambda scope: _DrainBlockingWriter(
        scope, pending
    )
    return pending


@pytest.fixture
def initialize_pending(lifecycle_patches):
    """
    Hold ``storage_permissions.initialize`` pending, which is after
    ``get_instance`` has built its consumer and started its writer. Returns
    the event set once the call is pending.
    """
    pending = asyncio.Event()
    lifecycle_patches.initialize.side_effect = blocking_step(pending)
    return pending


@pytest.fixture
def writer_drain_pending(lifecycle_patches):
    """Hold the error path's writer drain pending; see ``_block_writer_drain``."""
    return _block_writer_drain(lifecycle_patches)


async def _cancel_when_pending(task: asyncio.Task, pending: asyncio.Event) -> None:
    """Cancel ``task`` once it is held at the step that sets ``pending``."""
    async with asyncio.timeout(STEP_TIMEOUT_SECONDS):
        await pending.wait()
    task.cancel()


class _GatedRelease:
    """
    A pool release of one channel that completes only once ``gate`` opens.

    It counts a release of that channel only after the gate opens, which
    models the pool taking the return, so a release a cancellation abandons
    is not counted. A bare ``AsyncMock`` cannot tell the two apart: it
    records the await as the call starts. A release of any other channel,
    such as one a leaked consumer schedules, completes at once uncounted.
    """

    def __init__(self, channel):
        self._channel = channel
        self.waiting = asyncio.Event()
        self.gate = asyncio.Event()
        self.completed = 0

    async def __call__(self, channel) -> None:
        if channel is not self._channel:
            return
        self.waiting.set()
        await self.gate.wait()
        self.completed += 1


@pytest.fixture
def gated_release(mocker, mock_pool_channel):
    """A ``_GatedRelease`` of the test's own channel, as the pool release."""
    release = _GatedRelease(mock_pool_channel)
    mocker.patch.object(rabbitmq_connector, "return_channel", release)
    return release


@pytest.mark.asyncio
class TestGetInstanceCancelledAfterConstruction:
    @pytest.fixture(autouse=True)
    def get_queue_returns_mock(self, mock_queue, mocker):
        mocker.patch.object(RabbitMQBase, "get_queue", return_value=mock_queue)

    async def test_releases_channel_once(
        self,
        redis_enabled,
        initialize_pending,
        mock_pool_channel,
        mock_return_channel,
    ):
        task = asyncio.create_task(
            NonDurableQueueConsumer.get_instance("test-queue-id")
        )
        async with asyncio.timeout(STEP_TIMEOUT_SECONDS):
            await initialize_pending.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await finalize_dropped_consumers()

        assert releases_of(mock_return_channel, mock_pool_channel) == 1

    @pytest.fixture(
        params=[
            "cancelled once",
            "cancelled again in the drain",
            "cancelled again in the drain and in the release",
        ]
    )
    def cancellation_points(
        self, request, lifecycle_patches, initialize_pending, mock_return_channel
    ):
        """
        The steps ``get_instance`` is cancelled at, in order, and the gate
        of the release the last cancellation leaves waiting, or None when no
        release is held. ``initialize`` comes first; the error path's writer
        drain follows in the last two cases, and the release in the last.

        Requests ``mock_return_channel`` so that the gated release patched
        here lands over it rather than under it.
        """
        points = [initialize_pending]
        if request.param != "cancelled once":
            points.append(_block_writer_drain(lifecycle_patches))
        if request.param == "cancelled again in the drain and in the release":
            release = request.getfixturevalue("gated_release")
            points.append(release.waiting)
            return points, release.gate
        return points, None

    async def test_the_built_consumer_is_freed_before_the_release_count(
        self,
        redis_enabled,
        cancellation_points,
        mock_pool_channel,
        mock_return_channel,
        built_consumers,
    ):
        # Precondition of the release counts in this class that drop the
        # failure's exception, for each cancellation sequence they run: they
        # can see a second release from ``__del__`` only if the consumer is
        # freed.
        points, release_gate = cancellation_points
        task = asyncio.create_task(FinalizationWitness.get_instance("test-queue-id"))
        for pending in points:
            await _cancel_when_pending(task, pending)
        with pytest.raises(asyncio.CancelledError):
            await task
        if release_gate is not None:
            release_gate.set()
        await finalize_dropped_consumers()

        assert [ref() for ref in built_consumers] == [None]

    async def test_cancelled_again_in_the_drain_releases_before_any_finalizer(
        self,
        redis_enabled,
        initialize_pending,
        writer_drain_pending,
        mock_pool_channel,
        mock_return_channel,
    ):
        task = asyncio.create_task(
            NonDurableQueueConsumer.get_instance("test-queue-id")
        )
        await _cancel_when_pending(task, initialize_pending)
        await _cancel_when_pending(task, writer_drain_pending)
        # ``excinfo`` is held until after the count on purpose, the opposite
        # of the other counts here: it keeps the consumer alive, so
        # ``__del__`` cannot make the release and only one the error path
        # made itself counts.
        with pytest.raises(asyncio.CancelledError) as excinfo:
            await task
        await finalize_dropped_consumers()
        released = releases_of(mock_return_channel, mock_pool_channel)
        del excinfo

        assert released == 1

    async def test_cancelled_again_in_the_writer_drain_releases_channel_once(
        self,
        redis_enabled,
        initialize_pending,
        writer_drain_pending,
        mock_pool_channel,
        mock_return_channel,
    ):
        task = asyncio.create_task(
            NonDurableQueueConsumer.get_instance("test-queue-id")
        )
        await _cancel_when_pending(task, initialize_pending)
        await _cancel_when_pending(task, writer_drain_pending)
        with pytest.raises(asyncio.CancelledError):
            await task
        await finalize_dropped_consumers()

        assert releases_of(mock_return_channel, mock_pool_channel) == 1

    async def test_cancelled_again_in_the_writer_drain_resets_the_binding(
        self,
        redis_enabled,
        lifecycle_patches,
        initialize_pending,
        writer_drain_pending,
        mock_pool_channel,
        mock_return_channel,
    ):
        task = asyncio.create_task(
            NonDurableQueueConsumer.get_instance("test-queue-id")
        )
        await _cancel_when_pending(task, initialize_pending)
        await _cancel_when_pending(task, writer_drain_pending)
        with pytest.raises(asyncio.CancelledError):
            await task

        lifecycle_patches.reset_active_queue_id.assert_called_once_with("TOKEN")

    async def test_cancelled_in_the_drain_and_again_in_the_release_releases_once(
        self,
        redis_enabled,
        initialize_pending,
        writer_drain_pending,
        gated_release,
    ):
        task = asyncio.create_task(
            NonDurableQueueConsumer.get_instance("test-queue-id")
        )
        await _cancel_when_pending(task, initialize_pending)
        await _cancel_when_pending(task, writer_drain_pending)
        await _cancel_when_pending(task, gated_release.waiting)
        with pytest.raises(asyncio.CancelledError):
            await task
        gated_release.gate.set()
        await finalize_dropped_consumers()

        assert gated_release.completed == 1


@pytest.mark.asyncio
class TestGetInstanceCancelledAgainDuringTheRelease:
    """
    A second cancellation that lands while the error path's release is
    waiting on the pool must not abandon that release, nor leave a second
    one to ``__del__``. Both cases end with exactly one completed release:
    the consumer built (cancelled in ``initialize``) and not yet built
    (cancelled in the queue lookup).
    """

    @pytest.fixture(params=["consumer built", "consumer not built"])
    def first_cancellation_pending(
        self, request, mocker, lifecycle_patches, mock_queue
    ):
        pending = asyncio.Event()
        if request.param == "consumer built":
            mocker.patch.object(RabbitMQBase, "get_queue", return_value=mock_queue)
            lifecycle_patches.initialize.side_effect = blocking_step(pending)
        else:
            mocker.patch.object(
                RabbitMQBase, "get_queue", side_effect=blocking_step(pending)
            )
        return pending

    async def test_releases_channel_once(
        self,
        redis_enabled,
        first_cancellation_pending,
        gated_release,
    ):
        task = asyncio.create_task(
            NonDurableQueueConsumer.get_instance("test-queue-id")
        )
        async with asyncio.timeout(STEP_TIMEOUT_SECONDS):
            await first_cancellation_pending.wait()
        task.cancel()
        async with asyncio.timeout(STEP_TIMEOUT_SECONDS):
            await gated_release.waiting.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        gated_release.gate.set()
        await finalize_dropped_consumers()

        assert gated_release.completed == 1

    async def test_the_binding_is_reset_ahead_of_the_release(
        self,
        redis_enabled,
        lifecycle_patches,
        initialize_pending,
        gated_release,
        mock_queue,
        mocker,
    ):
        # Cancelled again while the release waits, so a reset placed after
        # the release would never run.
        mocker.patch.object(RabbitMQBase, "get_queue", return_value=mock_queue)
        task = asyncio.create_task(
            NonDurableQueueConsumer.get_instance("test-queue-id")
        )
        await _cancel_when_pending(task, initialize_pending)
        await _cancel_when_pending(task, gated_release.waiting)
        with pytest.raises(asyncio.CancelledError):
            await task
        gated_release.gate.set()

        lifecycle_patches.reset_active_queue_id.assert_called_once_with("TOKEN")
