# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Unit tests for ``CacheWriter.drain_and_stop``: the drain, its timeout and
idempotence, a cancelled stop, a crashed drainer, and the stop tail returning
the writer's ``cache_writer.queue_depth`` contribution to zero.

The package conftest describes how these tests stay deterministic.
"""

from __future__ import annotations

import asyncio
import logging

import pytest
import pytest_asyncio
from notification_common.redis import redis_client as redis_client_module

from app.lib.permissions.storage_permissions import cache_writer as cache_writer_module
from app.lib.permissions.storage_permissions.cache_writer import (
    _BATCH_OP_CAP,
    _DEBOUNCE_SECONDS,
    CacheWriter,
)
from tests.fixtures.exception_text import SENTINEL_EXCEPTION_TEXT, record_text
from tests.app.lib.permissions.storage_permissions.cache_writer.samples import (
    HUNG_STOP_TIMEOUT_SEC,
    OPS_PAST_CAP,
    QUEUE_REF,
    SCOPE,
    SHUTDOWN_MARGIN_SEC,
    enqueue,
    until_flush_in_flight,
)

# Every test here starts with both one-time WARNINGs unspent -- the unbound
# skip's and the abandoned-Ops stop's -- and restores the flags afterwards.
# Across this package, tests reach an unbound skip and stop writers whose
# drain times out with Ops still held, and both flags are process-global. A
# module-level ``pytestmark`` marks only its own module, so every module in
# the package repeats it.
pytestmark = pytest.mark.usefixtures("unwarned", "abandoned_unwarned")


class TestDrainAndStop:

    pytestmark = pytest.mark.asyncio

    async def test_pending_ops_are_flushed_before_returning(
        self, mock_redis_client, mock_pipeline, fake_clock, metrics, make_op
    ):
        w = CacheWriter(SCOPE)
        w.start()
        ops = [make_op(f"op-{i}") for i in range(4)]
        for op in ops:
            w.enqueue(op)

        # No pre-coordination: drain_and_stop must wait on its own
        # for the in-hand batch to flush before cancelling the drainer.
        await asyncio.wait_for(
            w.drain_and_stop(timeout=SHUTDOWN_MARGIN_SEC),
            timeout=SHUTDOWN_MARGIN_SEC + 1.0,
        )

        assert mock_pipeline.execute.await_count >= 1
        for op in ops:
            op.apply_to.assert_called_once_with(mock_pipeline)

    async def test_drain_does_not_lose_in_flight_batch(
        self, mock_redis_client, mock_pipeline, fake_clock, metrics, make_op
    ):
        # Bug-shut: with a sub-cap, sub-debounce batch sitting between
        # the drainer's first buffer.get() and pipeline.execute, the
        # earlier _wait_for_empty() condition could see an empty buffer
        # + no in-flight pipeline and let drain_and_stop cancel the
        # drainer mid-batch. The writer's count of the Ops the drainer
        # holds (`_held_ops`) closes that window. This test calls
        # drain_and_stop with no intervening yields, no clock advance, and
        # no flush coordination
        # — every op must reach the pipeline before drain returns.
        n = 7
        ops = [make_op(f"op-{i}") for i in range(n)]
        w = CacheWriter(SCOPE)
        w.start()
        for op in ops:
            w.enqueue(op)

        await asyncio.wait_for(
            w.drain_and_stop(timeout=SHUTDOWN_MARGIN_SEC),
            timeout=SHUTDOWN_MARGIN_SEC + 1.0,
        )

        assert mock_pipeline.execute.await_count == 1
        for op in ops:
            op.apply_to.assert_called_once_with(mock_pipeline)

    async def test_drainer_task_is_not_running_after_stop(
        self, mock_redis_client, fake_clock, metrics, make_op
    ):
        w = CacheWriter(SCOPE)
        w.start()
        task = w._drainer_task
        assert task is not None

        await w.drain_and_stop(timeout=SHUTDOWN_MARGIN_SEC)

        assert task.done()


class TestDrainAndStopTimeout:

    pytestmark = pytest.mark.asyncio

    async def test_returns_within_timeout_when_pipeline_hangs(
        self,
        mock_redis_client,
        mock_pipeline,
        fake_clock,
        metrics,
        make_op,
        mocker,
        started_flushes,
    ):
        # Replace execute with one that never resolves until cancelled.
        hang = asyncio.Event()
        cancelled = asyncio.Event()

        async def _hang():
            started_flushes.put_nowait(asyncio.current_task())
            try:
                await hang.wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        mock_pipeline.execute = mocker.AsyncMock(side_effect=_hang)

        w = CacheWriter(SCOPE)
        w.start()
        w.enqueue(make_op())
        # Let drainer pick op and start the (hung) pipeline.
        for _ in range(5):
            await asyncio.sleep(0)
        fake_clock.advance(_DEBOUNCE_SECONDS + 0.01)
        await until_flush_in_flight(w, started_flushes)

        # Bound the action with the hang guard so a stop that never returns
        # fails the test instead of hanging it.
        await asyncio.wait_for(
            w.drain_and_stop(timeout=0.05), timeout=SHUTDOWN_MARGIN_SEC
        )

        assert cancelled.is_set()

    async def test_returns_without_raising_when_pipeline_hangs(
        self,
        mock_redis_client,
        mock_pipeline,
        fake_clock,
        metrics,
        make_op,
        mocker,
    ):
        hang = asyncio.Event()

        async def _hang():
            await hang.wait()

        mock_pipeline.execute = mocker.AsyncMock(side_effect=_hang)

        w = CacheWriter(SCOPE)
        w.start()
        w.enqueue(make_op())
        for _ in range(5):
            await asyncio.sleep(0)
        fake_clock.advance(_DEBOUNCE_SECONDS + 0.01)

        # The action under test must not raise. wait_for guards the test.
        await asyncio.wait_for(
            w.drain_and_stop(timeout=0.05), timeout=SHUTDOWN_MARGIN_SEC
        )


class TestDrainAndStopIdempotent:

    pytestmark = pytest.mark.asyncio

    async def test_second_call_is_no_op(
        self, mock_redis_client, fake_clock, metrics, make_op
    ):
        w = CacheWriter(SCOPE)
        w.start()
        await w.drain_and_stop(timeout=SHUTDOWN_MARGIN_SEC)

        # Second call should return cleanly without raising.
        await w.drain_and_stop(timeout=SHUTDOWN_MARGIN_SEC)

    async def test_second_call_does_not_flush_again(
        self, mock_redis_client, mock_pipeline, fake_clock, metrics, make_op
    ):
        w = CacheWriter(SCOPE)
        w.start()
        w.enqueue(make_op())
        for _ in range(5):
            await asyncio.sleep(0)
        fake_clock.advance(_DEBOUNCE_SECONDS + 0.01)
        await w.drain_and_stop(timeout=SHUTDOWN_MARGIN_SEC)
        first_flush_count = mock_pipeline.execute.await_count

        await w.drain_and_stop(timeout=SHUTDOWN_MARGIN_SEC)

        assert mock_pipeline.execute.await_count == first_flush_count


class TestCancelledError:

    pytestmark = pytest.mark.asyncio

    async def test_drainer_task_exits_cleanly_on_cancellation(
        self, mock_redis_client, fake_clock, metrics, make_op
    ):
        w = CacheWriter(SCOPE)
        w.start()
        task = w._drainer_task
        assert task is not None

        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

        assert task.done()
        # Cleanup so the writer's bookkeeping is consistent.
        await w.drain_and_stop(timeout=SHUTDOWN_MARGIN_SEC)

    async def test_no_pending_tasks_after_cancellation(
        self, mock_redis_client, fake_clock, metrics, make_op
    ):
        w = CacheWriter(SCOPE)
        w.start()

        await w.drain_and_stop(timeout=SHUTDOWN_MARGIN_SEC)

        leaked = [
            t for t in asyncio.all_tasks() if "cache-writer-drainer" in (t.get_name())
        ]
        assert leaked == []


def _live_drainers():
    return [
        t
        for t in asyncio.all_tasks()
        if "cache-writer-drainer" in t.get_name() and not t.done()
    ]


# ---------------------------------------------------------------------------
# The stop tail: depth back to zero, abandoned Ops counted and logged
# ---------------------------------------------------------------------------


class TestDrainAndStopDepthBaseline:
    """
    Every writer of one queue reports ``cache_writer.queue_depth`` under the
    same ``queue_ref``, so the series is their sum. Each writer reports the
    change from its OWN last report, and its stop removes exactly what it
    added.
    """

    pytestmark = pytest.mark.asyncio

    async def test_stopping_a_replaced_writer_removes_only_its_own_depth(
        self,
        mock_redis_client,
        hung_pipeline,
        fake_clock,
        metrics,
        make_op,
        started_flushes,
    ):
        # A replaced writer still draining beside its successor on the same
        # scope. The first samples 5, the successor 3; a baseline shared
        # between them would make the first one's zero subtract 3, not 5.
        first = CacheWriter(SCOPE)
        successor = CacheWriter(SCOPE)
        first.start()
        successor.start()
        try:
            enqueue(first, make_op, _BATCH_OP_CAP + 5)
            await until_flush_in_flight(first, started_flushes)
            enqueue(successor, make_op, _BATCH_OP_CAP + 3)
            await until_flush_in_flight(successor, started_flushes)

            await first.drain_and_stop(timeout=HUNG_STOP_TIMEOUT_SEC)

            metrics.record_queue_depth.assert_called_with(
                QUEUE_REF, depth=0, previous=5
            )
        finally:
            await successor.drain_and_stop(timeout=HUNG_STOP_TIMEOUT_SEC)


class TestDrainAndStopReturnsDepthToZero:
    """
    Every exit from ``drain_and_stop`` reports the writer's depth as zero
    against the depth it last reported. The cancelled exit is covered in
    ``TestDrainAndStopCancelled``.
    """

    pytestmark = pytest.mark.asyncio

    async def test_a_timed_out_stop_returns_the_depth_to_zero(
        self,
        mock_redis_client,
        hung_pipeline,
        fake_clock,
        metrics,
        make_op,
        started_flushes,
    ):
        w = CacheWriter(SCOPE)
        w.start()
        enqueue(w, make_op, _BATCH_OP_CAP + OPS_PAST_CAP)
        await until_flush_in_flight(w, started_flushes)

        await w.drain_and_stop(timeout=HUNG_STOP_TIMEOUT_SEC)

        metrics.record_queue_depth.assert_called_with(
            QUEUE_REF, depth=0, previous=OPS_PAST_CAP
        )

    async def test_a_stop_after_the_drainer_crashed_returns_the_depth_to_zero(
        self, mock_redis_client, crashing_pipeline, fake_clock, metrics, make_op
    ):
        # The crash comes after the drainer sampled OPS_PAST_CAP, so the stop
        # finds no running drainer and must still take that sample back.
        w = CacheWriter(SCOPE)
        w.start()
        enqueue(w, make_op, _BATCH_OP_CAP + OPS_PAST_CAP)
        await asyncio.wait({w._drainer_task}, timeout=SHUTDOWN_MARGIN_SEC)
        assert w._drainer_task.done()

        await w.drain_and_stop(timeout=SHUTDOWN_MARGIN_SEC)

        metrics.record_queue_depth.assert_called_with(
            QUEUE_REF, depth=0, previous=OPS_PAST_CAP
        )

    @pytest_asyncio.fixture(params=["idle_drainer", "redis_not_configured"])
    async def never_sampled_writer(self, request, mock_redis_client, mocker):
        """
        A writer whose drainer never sampled a depth: one started with
        nothing to drain, or one whose ``start()`` created no drainer.
        """
        if request.param == "redis_not_configured":
            mocker.patch.object(redis_client_module, "redis_client", None)
        w = CacheWriter(SCOPE)
        w.start()
        return w

    async def test_a_writer_that_never_sampled_reports_zero_against_zero(
        self, never_sampled_writer, fake_clock, metrics
    ):
        # The metrics layer exports nothing for an unchanged depth (pinned in
        # test_cache_writer_metrics.py), so this call leaves the series as
        # it was.
        await never_sampled_writer.drain_and_stop(timeout=SHUTDOWN_MARGIN_SEC)

        metrics.record_queue_depth.assert_called_once_with(
            QUEUE_REF, depth=0, previous=0
        )


class TestDrainAndStopCancelled:
    """
    A stop cancelled while it waits -- on the drain, or on the drainer
    unwinding after a timed-out drain -- still runs its whole stop tail, and
    then re-raises the cancellation.
    """

    pytestmark = pytest.mark.asyncio

    @pytest.fixture
    def slow_unwinding_pipeline(self, mock_pipeline, mocker, started_flushes):
        """
        A Redis call that reports its start to ``started_flushes``, hangs
        until ``release`` is set and, once cancelled, sets ``unwinding`` and
        does not finish until ``unwind`` is set -- which holds the drainer,
        and a timed-out stop's wait on it, open while the test cancels the
        stop.
        """
        events = {
            "release": asyncio.Event(),
            "unwinding": asyncio.Event(),
            "unwind": asyncio.Event(),
        }

        async def _execute():
            started_flushes.put_nowait(asyncio.current_task())
            try:
                await events["release"].wait()
            except asyncio.CancelledError:
                events["unwinding"].set()
                await events["unwind"].wait()
                raise

        mock_pipeline.execute = mocker.AsyncMock(side_effect=_execute)
        return events

    @pytest_asyncio.fixture(params=["drain_wait", "drainer_unwind"])
    async def cancelled_stop(
        self,
        request,
        mock_redis_client,
        slow_unwinding_pipeline,
        fake_clock,
        metrics,
        make_op,
        started_flushes,
    ):
        """
        Cancel a writer's stop in one of its two waits and hand back the
        finished stop task.

        ``drain_wait``: the stop is waiting for the drain, with a timeout
        far off. ``drainer_unwind``: the drain has timed out and the stop is
        awaiting the drainer, which cannot finish until its Redis call does.

        Afterwards Redis is released and the fixture waits for the stop and
        the drainer to end. A drainer the stop left running never ends, so
        that wait runs out its hang guard while the drainer flushes and
        samples again, which the tests below then see.
        """
        w = CacheWriter(SCOPE)
        w.start()
        # Captured now: the stop clears ``_drainer_task``.
        drainer = w._drainer_task
        enqueue(w, make_op, _BATCH_OP_CAP + OPS_PAST_CAP)
        await until_flush_in_flight(w, started_flushes)

        if request.param == "drain_wait":
            stop = asyncio.create_task(w.drain_and_stop(timeout=SHUTDOWN_MARGIN_SEC))
            for _ in range(5):
                await asyncio.sleep(0)
        else:
            stop = asyncio.create_task(w.drain_and_stop(timeout=HUNG_STOP_TIMEOUT_SEC))
            await asyncio.wait_for(
                slow_unwinding_pipeline["unwinding"].wait(),
                timeout=SHUTDOWN_MARGIN_SEC,
            )

        stop.cancel()
        slow_unwinding_pipeline["unwind"].set()
        slow_unwinding_pipeline["release"].set()
        await asyncio.wait({stop, drainer}, timeout=SHUTDOWN_MARGIN_SEC)
        return stop

    async def test_the_stop_re_raises_the_cancellation(self, cancelled_stop):
        assert cancelled_stop.cancelled()

    async def test_the_depth_returns_to_zero_and_stays_there(
        self, cancelled_stop, metrics
    ):
        # The LAST depth call is the zero: no drainer sampled after it.
        metrics.record_queue_depth.assert_called_with(
            QUEUE_REF, depth=0, previous=OPS_PAST_CAP
        )

    async def test_the_held_ops_are_counted_as_abandoned(self, cancelled_stop, metrics):
        metrics.record_abandoned.assert_called_once_with(
            QUEUE_REF, _BATCH_OP_CAP + OPS_PAST_CAP
        )

    async def test_no_drainer_outlives_the_stop(self, cancelled_stop):
        assert _live_drainers() == []


class TestDrainAndStopCancellationAccounting:
    """
    ``drain_and_stop`` re-raises a ``CancelledError`` only when its own task
    was cancelled during the call. The drainer's own cancellation, which the
    stop requests, is not one; nor is a cancellation the calling task was
    already unwinding from when it called -- that caller is running its
    cleanup, and the stop must let it finish.
    """

    pytestmark = pytest.mark.asyncio

    async def _cleanup_completes_after_stop(self, w):
        """
        Run ``w``'s stop from the cleanup path of a cancelled task, and
        report whether the cleanup reached the line after the stop.
        """
        reached = asyncio.Event()

        async def consumer():
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await w.drain_and_stop(timeout=HUNG_STOP_TIMEOUT_SEC)
                reached.set()
                raise

        task = asyncio.create_task(consumer())
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.wait({task}, timeout=SHUTDOWN_MARGIN_SEC)
        return reached.is_set()

    async def test_a_caller_already_cancelled_continues_after_a_drained_stop(
        self, mock_redis_client, fake_clock, metrics
    ):
        w = CacheWriter(SCOPE)
        w.start()

        assert await self._cleanup_completes_after_stop(w)

    async def test_a_caller_already_cancelled_continues_after_a_timed_out_stop(
        self,
        mock_redis_client,
        hung_pipeline,
        fake_clock,
        metrics,
        make_op,
        started_flushes,
    ):
        # The timed-out drain is the path the consumer's error cleanup takes
        # when Redis hangs; the timeout's own cancellation of the wait must
        # not read as a new cancellation of the caller either.
        w = CacheWriter(SCOPE)
        w.start()
        enqueue(w, make_op, _BATCH_OP_CAP + OPS_PAST_CAP)
        await until_flush_in_flight(w, started_flushes)

        assert await self._cleanup_completes_after_stop(w)


class TestDrainAndStopCancelledWhileTheDrainerSwallowsItsCancel:
    """
    A cancellation of the stop is the stop's own, whatever the drainer does
    with the cancel the stop sends it. Here the drainer swallows every
    cancel and later returns normally; a stop that handed its own
    cancellation on to the drainer, or read it off the drainer's outcome,
    would lose it and return as though it had not been cancelled.
    """

    pytestmark = pytest.mark.asyncio

    @pytest_asyncio.fixture
    async def stopped_writer(self, mock_redis_client, fake_clock, metrics, mocker):
        """
        Cancel a writer's stop while it waits on a drainer that swallows its
        cancels, then let that drainer return. Hands back the writer and the
        finished stop task.
        """
        cancel_seen = asyncio.Event()
        release = asyncio.Event()

        async def _swallowing_drainer():
            while not release.is_set():
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    cancel_seen.set()

        w = CacheWriter(SCOPE)
        mocker.patch.object(w, "_drain_loop", new=_swallowing_drainer)
        w.start()
        drainer = w._drainer_task

        stop = asyncio.create_task(w.drain_and_stop(timeout=SHUTDOWN_MARGIN_SEC))
        # The drain is empty, so the stop cancels the drainer at once; the
        # drainer seeing that cancel means the stop is now waiting on it.
        await asyncio.wait_for(cancel_seen.wait(), timeout=SHUTDOWN_MARGIN_SEC)

        stop.cancel()
        release.set()
        await asyncio.wait({stop, drainer}, timeout=SHUTDOWN_MARGIN_SEC)
        return w, stop

    async def test_the_stop_re_raises_its_cancellation(self, stopped_writer):
        _, stop = stopped_writer

        assert stop.cancelled()

    async def test_the_tail_has_released_the_drainer(self, stopped_writer):
        w, _ = stopped_writer

        assert w._drainer_task is None

    async def test_the_tail_has_reported_the_depth_as_zero(
        self, stopped_writer, metrics
    ):
        metrics.record_queue_depth.assert_called_once_with(
            QUEUE_REF, depth=0, previous=0
        )


class TestDrainAndStopDrainerError:
    """
    A drainer that ends with an error rather than its cancellation is
    logged once at ERROR, with the error's frames and class but not its
    text, and the stop returns normally. ``_drain_loop`` handles every
    ``Exception`` itself, so the drainer here is a stand-in that raises when
    it is cancelled.
    """

    pytestmark = pytest.mark.asyncio

    DRAINER_ERROR_MESSAGE = "CacheWriter drainer raised on shutdown"

    @pytest.fixture(autouse=True)
    def error_logs(self, caplog):
        caplog.set_level(logging.ERROR, logger=cache_writer_module.__name__)

    @pytest.fixture
    def drainer_error(self):
        return RuntimeError(SENTINEL_EXCEPTION_TEXT)

    @pytest_asyncio.fixture
    async def stopped(
        self, mock_redis_client, fake_clock, metrics, mocker, caplog, drainer_error
    ):
        """
        Stop a writer whose drainer raises ``drainer_error`` when cancelled.
        Hands back the exception the stop raised (``None`` if it returned)
        and the records naming the drainer error.
        """

        async def _failing_drainer():
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                raise drainer_error

        w = CacheWriter(SCOPE)
        mocker.patch.object(w, "_drain_loop", new=_failing_drainer)
        w.start()

        stop = asyncio.create_task(w.drain_and_stop(timeout=SHUTDOWN_MARGIN_SEC))
        await asyncio.wait({stop}, timeout=SHUTDOWN_MARGIN_SEC)

        records = [
            r
            for r in caplog.records
            if r.name == cache_writer_module.__name__
            and r.getMessage().startswith(self.DRAINER_ERROR_MESSAGE)
        ]
        raised = None if stop.cancelled() else stop.exception()
        return raised, stop.cancelled(), records

    async def test_the_stop_returns_normally(self, stopped):
        raised, cancelled, _ = stopped

        assert (raised, cancelled) == (None, False)

    async def test_the_error_is_logged_once_at_error(self, stopped):
        _, _, records = stopped

        assert [r.levelno for r in records] == [logging.ERROR]

    async def test_the_log_carries_the_drainer_error_frames(self, stopped):
        _, _, records = stopped

        (record,) = records
        assert "in _failing_drainer" in record.exc_text

    async def test_the_log_names_the_drainer_error_class(self, stopped):
        _, _, records = stopped

        (record,) = records
        assert record.exc_text.endswith("RuntimeError")

    async def test_the_log_holds_no_drainer_error_text(self, stopped):
        _, _, records = stopped

        (record,) = records
        assert SENTINEL_EXCEPTION_TEXT not in record_text(record)
