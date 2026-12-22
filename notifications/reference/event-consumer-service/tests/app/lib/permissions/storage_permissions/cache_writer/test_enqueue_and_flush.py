# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Unit tests for how ``CacheWriter`` buffers and flushes Ops: enqueue,
debounce-or-cap batching, the Redis pipeline, drop-oldest on overflow, and a
Redis that fails or hangs.

The package conftest describes how these tests stay deterministic.
"""

from __future__ import annotations

import asyncio
import inspect
import logging

import pytest
import pytest_asyncio

from app.lib.permissions.storage_permissions import cache_writer as cache_writer_module
from app.lib.permissions.storage_permissions.cache_writer import (
    _BATCH_OP_CAP,
    _DEBOUNCE_SECONDS,
    CacheWriter,
)
from tests.fixtures.exception_text import SENTINEL_EXCEPTION_TEXT, record_text
from tests.app.lib.permissions.storage_permissions.cache_writer.samples import (
    QUEUE_REF,
    SCOPE,
    SHUTDOWN_MARGIN_SEC,
    until_flush_in_flight,
    wait_until,
)

# Every test here starts with both one-time WARNINGs unspent -- the unbound
# skip's and the abandoned-Ops stop's -- and restores the flags afterwards.
# Across this package, tests reach an unbound skip and stop writers whose
# drain times out with Ops still held, and both flags are process-global. A
# module-level ``pytestmark`` marks only its own module, so every module in
# the package repeats it.
pytestmark = pytest.mark.usefixtures("unwarned", "abandoned_unwarned")


# ---------------------------------------------------------------------------
# Behaviors
# ---------------------------------------------------------------------------


class TestEnqueueSignature:

    def test_enqueue_is_synchronous_def_not_async(self):
        assert not inspect.iscoroutinefunction(CacheWriter.enqueue)


class TestEnqueue:

    pytestmark = pytest.mark.asyncio

    async def test_enqueue_returns_none_synchronously(
        self, writer, make_op, fake_clock
    ):
        result = writer.enqueue(make_op())

        assert result is None

    async def test_enqueue_does_not_await(self, writer, make_op):
        # If enqueue were a coroutine or returned an awaitable we'd
        # see it here; assert directly.
        ret = writer.enqueue(make_op())
        assert not inspect.isawaitable(ret)

    async def test_enqueue_succeeds_when_drainer_is_paused(
        self, mock_redis_client, fake_clock, metrics, make_op
    ):
        # Construct without starting; drainer never runs.
        w = CacheWriter(SCOPE)
        try:
            for _ in range(5):
                w.enqueue(make_op())
        finally:
            await w.drain_and_stop(timeout=SHUTDOWN_MARGIN_SEC)


class TestDebounceFlush:

    pytestmark = pytest.mark.asyncio

    async def test_does_not_flush_before_debounce_elapses(
        self, writer, mock_pipeline, make_op, fake_clock
    ):
        for _ in range(3):
            writer.enqueue(make_op())

        # Exactly one yield. The enqueue woke the drainer before this test's
        # own resumption was queued, so in this one loop pass the drainer
        # takes all three Ops and starts its debounce wait, and the test
        # resumes after it. Timers run only between passes, so the debounce
        # cannot expire in between, however long the pass is stalled. More
        # yields would let a stall outlast the real 50 ms debounce timer.
        await asyncio.sleep(0)

        # Guards the assertion below: a drainer that had not yet taken the
        # batch would leave execute uncalled for the wrong reason.
        assert writer._held_ops == 3
        mock_pipeline.execute.assert_not_called()

    async def test_flushes_after_debounce_elapses(
        self, writer, mock_pipeline, make_op, fake_clock
    ):
        for _ in range(3):
            writer.enqueue(make_op())

        # Let the drainer pick up the first op.
        for _ in range(5):
            await asyncio.sleep(0)
        # Advance past the debounce deadline.
        fake_clock.advance(_DEBOUNCE_SECONDS + 0.01)

        flushed = await wait_until(lambda: mock_pipeline.execute.await_count >= 1)

        assert flushed
        assert mock_pipeline.execute.await_count == 1


class TestCapFlush:

    pytestmark = pytest.mark.asyncio

    async def test_flushes_immediately_when_op_cap_reached(
        self, writer, mock_pipeline, make_op, fake_clock
    ):
        # Enqueue exactly cap ops without advancing the clock at all.
        ops = [make_op(f"op-{i}") for i in range(_BATCH_OP_CAP)]
        for op in ops:
            writer.enqueue(op)

        flushed = await wait_until(lambda: mock_pipeline.execute.await_count >= 1)

        assert flushed

    async def test_pipeline_contains_exactly_cap_ops_on_cap_flush(
        self, writer, mock_pipeline, make_op, fake_clock
    ):
        ops = [make_op(f"op-{i}") for i in range(_BATCH_OP_CAP)]
        for op in ops:
            writer.enqueue(op)

        assert await wait_until(lambda: mock_pipeline.execute.await_count >= 1)

        applied = sum(op.apply_to.call_count for op in ops)
        assert applied == _BATCH_OP_CAP


class TestPipelineFlush:

    pytestmark = pytest.mark.asyncio

    async def test_uses_single_pipeline_per_flush(
        self, writer, mock_redis_client, mock_pipeline, make_op, fake_clock
    ):
        for _ in range(5):
            writer.enqueue(make_op())
        for _ in range(5):
            await asyncio.sleep(0)
        fake_clock.advance(_DEBOUNCE_SECONDS + 0.01)

        assert await wait_until(lambda: mock_pipeline.execute.await_count >= 1)

        assert mock_redis_client.pipeline.call_count == 1

    async def test_executes_pipeline_once_per_flush(
        self, writer, mock_pipeline, make_op, fake_clock
    ):
        for _ in range(5):
            writer.enqueue(make_op())
        for _ in range(5):
            await asyncio.sleep(0)
        fake_clock.advance(_DEBOUNCE_SECONDS + 0.01)

        assert await wait_until(lambda: mock_pipeline.execute.await_count >= 1)

        assert mock_pipeline.execute.await_count == 1

    async def test_each_op_apply_to_invoked_exactly_once(
        self, writer, mock_pipeline, make_op, fake_clock
    ):
        ops = [make_op(f"op-{i}") for i in range(7)]
        for op in ops:
            writer.enqueue(op)
        for _ in range(5):
            await asyncio.sleep(0)
        fake_clock.advance(_DEBOUNCE_SECONDS + 0.01)

        assert await wait_until(lambda: mock_pipeline.execute.await_count >= 1)

        for op in ops:
            op.apply_to.assert_called_once_with(mock_pipeline)


class TestDropOldestOnOverflow:

    pytestmark = pytest.mark.asyncio

    async def test_dropping_oldest_on_overflow_records_drop_metric(
        self, mock_redis_client, fake_clock, metrics, make_op, small_buffer
    ):
        w = CacheWriter(SCOPE)  # not started: drainer cannot drain
        try:
            w.enqueue(make_op("a"))
            w.enqueue(make_op("b"))
            w.enqueue(make_op("c"))  # overflow

            metrics.record_drop.assert_called_once_with(QUEUE_REF)
        finally:
            await w.drain_and_stop(timeout=SHUTDOWN_MARGIN_SEC)

    async def test_overflow_drops_oldest_op_from_pipeline(
        self,
        mock_redis_client,
        mock_pipeline,
        fake_clock,
        metrics,
        make_op,
        small_buffer,
    ):
        w = CacheWriter(SCOPE)  # buffer up before drainer can run
        op_a = make_op("a")
        op_b = make_op("b")
        op_c = make_op("c")
        w.enqueue(op_a)
        w.enqueue(op_b)
        w.enqueue(op_c)  # drops op_a

        w.start()
        for _ in range(5):
            await asyncio.sleep(0)
        fake_clock.advance(_DEBOUNCE_SECONDS + 0.01)
        assert await wait_until(lambda: mock_pipeline.execute.await_count >= 1)
        await w.drain_and_stop(timeout=SHUTDOWN_MARGIN_SEC)

        op_a.apply_to.assert_not_called()
        op_b.apply_to.assert_called_once()
        op_c.apply_to.assert_called_once()

    async def test_no_drop_metric_on_happy_path(
        self, writer, metrics, make_op, fake_clock, mock_pipeline
    ):
        for _ in range(3):
            writer.enqueue(make_op())
        for _ in range(5):
            await asyncio.sleep(0)
        fake_clock.advance(_DEBOUNCE_SECONDS + 0.01)
        assert await wait_until(lambda: mock_pipeline.execute.await_count >= 1)

        metrics.record_drop.assert_not_called()


class TestRedisUnavailable:

    pytestmark = pytest.mark.asyncio

    async def test_drainer_does_not_raise_when_pipeline_execute_fails(
        self,
        mock_redis_client,
        mock_pipeline,
        fake_clock,
        metrics,
        make_op,
        mocker,
    ):
        mock_pipeline.execute = mocker.AsyncMock(
            side_effect=ConnectionError("redis down")
        )

        w = CacheWriter(SCOPE)
        w.start()
        w.enqueue(make_op())
        for _ in range(5):
            await asyncio.sleep(0)
        fake_clock.advance(_DEBOUNCE_SECONDS + 0.01)
        assert await wait_until(lambda: mock_pipeline.execute.await_count >= 1)

        # Drainer must still be alive after a Redis failure.
        assert w._drainer_task is not None
        assert not w._drainer_task.done()

        await w.drain_and_stop(timeout=SHUTDOWN_MARGIN_SEC)

    async def test_continues_processing_after_recovery(
        self,
        mock_redis_client,
        mock_pipeline,
        fake_clock,
        metrics,
        make_op,
        mocker,
    ):
        # First attempt fails; subsequent succeed.
        outcomes = [ConnectionError("down"), None, None]

        async def _execute():
            r = outcomes.pop(0)
            if isinstance(r, Exception):
                raise r
            return r

        mock_pipeline.execute = mocker.AsyncMock(side_effect=_execute)

        w = CacheWriter(SCOPE)
        w.start()
        try:
            w.enqueue(make_op())
            for _ in range(5):
                await asyncio.sleep(0)
            fake_clock.advance(_DEBOUNCE_SECONDS + 0.01)
            assert await wait_until(lambda: mock_pipeline.execute.await_count >= 1)

            # Second batch should succeed.
            w.enqueue(make_op())
            for _ in range(5):
                await asyncio.sleep(0)
            fake_clock.advance(_DEBOUNCE_SECONDS + 0.01)

            ok = await wait_until(lambda: mock_pipeline.execute.await_count >= 2)
            assert ok
        finally:
            await w.drain_and_stop(timeout=SHUTDOWN_MARGIN_SEC)

    async def test_logs_first_failure_and_periodically_after(
        self,
        mock_redis_client,
        mock_pipeline,
        fake_clock,
        metrics,
        make_op,
        mocker,
        caplog,
    ):
        mock_pipeline.execute = mocker.AsyncMock(side_effect=ConnectionError("down"))

        w = CacheWriter(SCOPE)
        w.start()
        try:
            with caplog.at_level(logging.ERROR, logger=cache_writer_module.__name__):
                # Drive 3 successive failed flushes; only the 1st should log.
                for _ in range(3):
                    w.enqueue(make_op())
                    for _ in range(5):
                        await asyncio.sleep(0)
                    fake_clock.advance(_DEBOUNCE_SECONDS + 0.01)
                    prior = mock_pipeline.execute.await_count
                    assert await wait_until(
                        lambda: mock_pipeline.execute.await_count > prior
                    )
        finally:
            await w.drain_and_stop(timeout=SHUTDOWN_MARGIN_SEC)

        flush_failed_records = [
            r for r in caplog.records if "Redis flush failed" in r.message
        ]
        # First failure logs; failures 2-3 are below the 50-failure
        # log interval and should be suppressed.
        assert len(flush_failed_records) == 1

    @pytest_asyncio.fixture
    async def flush_failure_record(
        self,
        mock_redis_client,
        mock_pipeline,
        fake_clock,
        metrics,
        make_op,
        mocker,
        caplog,
    ):
        """The ERROR record for one failed flush whose error text is a sentinel."""
        mock_pipeline.execute = mocker.AsyncMock(
            side_effect=ConnectionError(SENTINEL_EXCEPTION_TEXT)
        )

        def _records():
            return [
                r
                for r in caplog.records
                if r.getMessage().startswith("CacheWriter Redis flush failed")
            ]

        w = CacheWriter(SCOPE)
        w.start()
        try:
            w.enqueue(make_op())
            for _ in range(5):
                await asyncio.sleep(0)
            fake_clock.advance(_DEBOUNCE_SECONDS + 0.01)
            assert await wait_until(lambda: len(_records()) >= 1)
        finally:
            await w.drain_and_stop(timeout=SHUTDOWN_MARGIN_SEC)

        (record,) = _records()
        return record

    async def test_the_flush_failure_is_logged_at_error(self, flush_failure_record):
        assert flush_failure_record.levelno == logging.ERROR

    async def test_the_flush_failure_log_keeps_the_frames(self, flush_failure_record):
        assert "in _flush" in flush_failure_record.exc_text

    async def test_the_flush_failure_log_holds_no_exception_text(
        self, flush_failure_record
    ):
        assert SENTINEL_EXCEPTION_TEXT not in record_text(flush_failure_record)


class TestEnqueueDuringRedisHang:

    pytestmark = pytest.mark.asyncio

    async def test_enqueue_remains_unblocked_while_pipeline_hangs(
        self,
        mock_redis_client,
        mock_pipeline,
        fake_clock,
        metrics,
        make_op,
        mocker,
        small_buffer,
        started_flushes,
    ):
        hang = asyncio.Event()

        async def _hang():
            started_flushes.put_nowait(asyncio.current_task())
            await hang.wait()

        mock_pipeline.execute = mocker.AsyncMock(side_effect=_hang)

        w = CacheWriter(SCOPE)
        w.start()
        try:
            # Force a flush attempt so the pipeline is in flight.
            w.enqueue(make_op("first"))
            for _ in range(5):
                await asyncio.sleep(0)
            fake_clock.advance(_DEBOUNCE_SECONDS + 0.01)
            await until_flush_in_flight(w, started_flushes)

            # With Redis hung, the drainer is parked on execute. Many
            # producer enqueues must still complete synchronously and
            # the buffer must start dropping the oldest op once full.
            for i in range(10):
                w.enqueue(make_op(f"hot-{i}"))

            assert metrics.record_drop.call_count >= 1
        finally:
            hang.set()
            await w.drain_and_stop(timeout=SHUTDOWN_MARGIN_SEC)
