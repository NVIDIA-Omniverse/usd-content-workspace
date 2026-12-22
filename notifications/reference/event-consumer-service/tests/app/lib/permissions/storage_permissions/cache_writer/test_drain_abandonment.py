# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Unit tests for the Ops a stopping ``CacheWriter`` abandons: how they are
counted in ``cache_writer.abandoned`` and logged.

The package conftest describes how these tests stay deterministic.
"""

from __future__ import annotations

import asyncio
import logging

import pytest
import pytest_asyncio

from app.lib.permissions.storage_permissions import cache_writer as cache_writer_module
from app.lib.permissions.storage_permissions.cache_writer import (
    _BATCH_OP_CAP,
    _DEBOUNCE_SECONDS,
    CacheWriter,
)
from app.lib.permissions.storage_permissions.cache_writer_registry import writer_for_op
from tests.fixtures.reconnect_token import RECONNECT_TOKEN
from tests.app.lib.permissions.storage_permissions.cache_writer.samples import (
    HUNG_STOP_TIMEOUT_SEC,
    OPS_PAST_CAP,
    OTHER_SCOPE,
    QUEUE_REF,
    SCOPE,
    SHUTDOWN_MARGIN_SEC,
    enqueue,
    skip_records,
    until_flush_in_flight,
    wait_until,
)

# The prefix every abandoned-Ops log line from a writer stop starts with.
ABANDONED_MESSAGE_PREFIX = (
    "CacheWriter stopped with auth-cache Ops not confirmed written to Redis"
)

# Every test here starts with both one-time WARNINGs unspent -- the unbound
# skip's and the abandoned-Ops stop's -- and restores the flags afterwards.
# Across this package, tests reach an unbound skip and stop writers whose
# drain times out with Ops still held, and both flags are process-global. A
# module-level ``pytestmark`` marks only its own module, so every module in
# the package repeats it.
pytestmark = pytest.mark.usefixtures("unwarned", "abandoned_unwarned")


def _abandoned_records(caplog):
    return [
        r
        for r in caplog.records
        if r.name == cache_writer_module.__name__
        and r.getMessage().startswith(ABANDONED_MESSAGE_PREFIX)
    ]


async def _stop_holding(make_op, count, scope=SCOPE):
    """
    Stop a never-started writer that holds ``count`` buffered Ops, all of
    which it abandons.
    """
    w = CacheWriter(scope)
    enqueue(w, make_op, count)
    await w.drain_and_stop(timeout=SHUTDOWN_MARGIN_SEC)


class TestDrainAndStopRecordsAbandonedOps:
    """
    The Ops a writer still holds when it stops -- buffered, or in a batch
    whose flush has not returned -- are counted once, in
    ``cache_writer.abandoned``, under the writer's ``queue_ref``.
    """

    pytestmark = pytest.mark.asyncio

    async def test_a_timed_out_stop_counts_the_buffer_and_the_held_batch(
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

        metrics.record_abandoned.assert_called_once_with(
            QUEUE_REF, _BATCH_OP_CAP + OPS_PAST_CAP
        )

    async def test_a_timed_out_stop_counts_an_op_held_only_in_the_hung_batch(
        self,
        mock_redis_client,
        hung_pipeline,
        fake_clock,
        metrics,
        make_op,
        started_flushes,
    ):
        # The buffer is empty here, so counting the buffer alone reports 0.
        w = CacheWriter(SCOPE)
        w.start()
        w.enqueue(make_op())
        for _ in range(5):
            await asyncio.sleep(0)
        fake_clock.advance(_DEBOUNCE_SECONDS + 0.01)
        await until_flush_in_flight(w, started_flushes)

        await w.drain_and_stop(timeout=HUNG_STOP_TIMEOUT_SEC)

        metrics.record_abandoned.assert_called_once_with(QUEUE_REF, 1)

    async def test_a_never_started_writer_counts_its_buffered_ops(
        self, mock_redis_client, fake_clock, metrics, make_op
    ):
        await _stop_holding(make_op, 3)

        metrics.record_abandoned.assert_called_once_with(QUEUE_REF, 3)

    async def test_a_stop_after_the_drainer_crashed_counts_the_buffer_and_the_batch(
        self, mock_redis_client, crashing_pipeline, fake_clock, metrics, make_op
    ):
        w = CacheWriter(SCOPE)
        w.start()
        enqueue(w, make_op, _BATCH_OP_CAP + OPS_PAST_CAP)
        await asyncio.wait({w._drainer_task}, timeout=SHUTDOWN_MARGIN_SEC)
        assert w._drainer_task.done()

        await w.drain_and_stop(timeout=SHUTDOWN_MARGIN_SEC)

        metrics.record_abandoned.assert_called_once_with(
            QUEUE_REF, _BATCH_OP_CAP + OPS_PAST_CAP
        )

    async def test_a_clean_stop_records_nothing(
        self, mock_redis_client, fake_clock, metrics, make_op
    ):
        w = CacheWriter(SCOPE)
        w.start()
        enqueue(w, make_op, 3)

        await w.drain_and_stop(timeout=SHUTDOWN_MARGIN_SEC)

        metrics.record_abandoned.assert_not_called()

    async def test_a_stop_after_a_failed_flush_records_nothing(
        self, mock_redis_client, mock_pipeline, fake_clock, metrics, make_op, mocker
    ):
        # A flush that FAILED returned: its Ops are a logged Redis failure,
        # not Ops the writer still held when it stopped.
        mock_pipeline.execute = mocker.AsyncMock(side_effect=ConnectionError("down"))
        w = CacheWriter(SCOPE)
        w.start()
        w.enqueue(make_op())
        for _ in range(5):
            await asyncio.sleep(0)
        fake_clock.advance(_DEBOUNCE_SECONDS + 0.01)
        assert await wait_until(lambda: mock_pipeline.execute.await_count >= 1)

        await w.drain_and_stop(timeout=SHUTDOWN_MARGIN_SEC)

        metrics.record_abandoned.assert_not_called()

    async def test_a_second_stop_records_nothing_more(
        self, mock_redis_client, fake_clock, metrics, make_op
    ):
        w = CacheWriter(SCOPE)
        enqueue(w, make_op, 3)
        await w.drain_and_stop(timeout=SHUTDOWN_MARGIN_SEC)

        await w.drain_and_stop(timeout=SHUTDOWN_MARGIN_SEC)

        metrics.record_abandoned.assert_called_once()


async def _stop_timing_out(make_op, started_flushes, scope=SCOPE):
    """
    Stop a started writer whose flush is hung, so its drain times out and
    it abandons ``_BATCH_OP_CAP + OPS_PAST_CAP`` Ops. Needs ``hung_pipeline``
    and ``started_flushes``.
    """
    w = CacheWriter(scope)
    w.start()
    enqueue(w, make_op, _BATCH_OP_CAP + OPS_PAST_CAP)
    await until_flush_in_flight(w, started_flushes)
    await w.drain_and_stop(timeout=HUNG_STOP_TIMEOUT_SEC)


class TestDrainAndStopAbandonmentLog:
    """
    A stop that abandons Ops logs one line naming the stream by its redacted
    ``queue_ref`` and saying whether the drain timed out. The first stop in
    the process whose drain TIMED OUT logs at WARNING, and every later one
    at DEBUG. A stop that abandons Ops without a timed-out drain logs at
    DEBUG and leaves that WARNING unspent. The WARNING is also separate
    from the unbound skip's.
    """

    pytestmark = pytest.mark.asyncio

    @pytest.fixture(autouse=True)
    def debug_logs(self, caplog):
        caplog.set_level(logging.DEBUG, logger=cache_writer_module.__name__)

    @pytest_asyncio.fixture
    async def abandoned_record(
        self, mock_redis_client, fake_clock, metrics, make_op, caplog
    ):
        """The one record a never-started writer's stop logs for its 3 Ops."""
        await _stop_holding(make_op, 3)

        (record,) = _abandoned_records(caplog)
        return record

    async def test_the_first_timed_out_stop_warns_and_the_next_logs_at_debug(
        self,
        mock_redis_client,
        hung_pipeline,
        fake_clock,
        metrics,
        make_op,
        caplog,
        started_flushes,
    ):
        await _stop_timing_out(make_op, started_flushes)
        await _stop_timing_out(make_op, started_flushes, scope=OTHER_SCOPE)

        levels = [r.levelno for r in _abandoned_records(caplog)]
        assert levels == [logging.WARNING, logging.DEBUG]

    async def test_a_stop_that_did_not_time_out_logs_at_debug(self, abandoned_record):
        assert abandoned_record.levelno == logging.DEBUG

    async def test_a_stop_that_did_not_time_out_leaves_the_warning_unspent(
        self,
        mock_redis_client,
        hung_pipeline,
        fake_clock,
        metrics,
        make_op,
        caplog,
        started_flushes,
    ):
        await _stop_holding(make_op, 1, scope=OTHER_SCOPE)
        await _stop_timing_out(make_op, started_flushes)

        levels = [r.levelno for r in _abandoned_records(caplog)]
        assert levels == [logging.DEBUG, logging.WARNING]

    async def test_a_timed_out_stop_reports_that_the_drain_timed_out(
        self,
        mock_redis_client,
        hung_pipeline,
        fake_clock,
        metrics,
        make_op,
        caplog,
        started_flushes,
    ):
        w = CacheWriter(SCOPE)
        w.start()
        enqueue(w, make_op, _BATCH_OP_CAP + OPS_PAST_CAP)
        await until_flush_in_flight(w, started_flushes)

        await w.drain_and_stop(timeout=HUNG_STOP_TIMEOUT_SEC)

        (record,) = _abandoned_records(caplog)
        assert record.drain_timed_out is True

    async def test_a_stop_with_no_running_drainer_reports_no_timeout(
        self, abandoned_record
    ):
        assert abandoned_record.drain_timed_out is False

    async def test_a_drainer_dying_during_the_drain_ends_the_wait_without_a_timeout(
        self, mock_redis_client, crashing_pipeline, fake_clock, metrics, make_op, caplog
    ):
        # No yield between the enqueues and the stop, so the drainer first
        # runs -- and crashes -- while the stop is already waiting on it. A
        # crashed drainer will never empty the buffer, so the stop must end
        # its wait then rather than spend the whole timeout.
        w = CacheWriter(SCOPE)
        w.start()
        enqueue(w, make_op, _BATCH_OP_CAP + OPS_PAST_CAP)

        await w.drain_and_stop(timeout=SHUTDOWN_MARGIN_SEC)

        (record,) = _abandoned_records(caplog)
        assert record.drain_timed_out is False

    async def test_the_record_carries_the_abandoned_op_count(self, abandoned_record):
        assert abandoned_record.abandoned_ops == 3

    async def test_the_record_carries_the_queue_ref(self, abandoned_record):
        assert abandoned_record.queue_ref == QUEUE_REF

    @pytest_asyncio.fixture(
        params=[logging.WARNING, logging.DEBUG], ids=["warning", "debug"]
    )
    async def logged_abandoned_record(
        self,
        request,
        mock_redis_client,
        hung_pipeline,
        fake_clock,
        metrics,
        make_op,
        caplog,
        started_flushes,
    ):
        """
        One abandoned-Ops record at the parametrized level, with the Op
        count and timeout flag it was logged for. The WARNING and the DEBUG
        lines are formatted from separate strings, so each is checked: the
        WARNING from a timed-out stop of ``_BATCH_OP_CAP + OPS_PAST_CAP``
        Ops, the DEBUG from a never-started writer's stop of 3.
        """
        if request.param == logging.WARNING:
            await _stop_timing_out(make_op, started_flushes)
            ops, timed_out = _BATCH_OP_CAP + OPS_PAST_CAP, True
        else:
            await _stop_holding(make_op, 3)
            ops, timed_out = 3, False

        (record,) = _abandoned_records(caplog)
        return record, ops, timed_out

    async def test_the_logged_record_is_at_the_parametrized_level(
        self, logged_abandoned_record, request
    ):
        # Guards the message test below: a DEBUG case that logged at WARNING
        # would check the same format string twice.
        record, _, _ = logged_abandoned_record
        expected = request.node.callspec.params["logged_abandoned_record"]

        assert record.levelno == expected

    @pytest.mark.parametrize(
        "fragment",
        [
            lambda ops, timed_out: QUEUE_REF,
            lambda ops, timed_out: f"ops={ops}",
            lambda ops, timed_out: f"drain_timed_out={timed_out}",
        ],
        ids=["queue_ref", "ops", "drain_timed_out"],
    )
    async def test_the_message_states_the_queue_count_and_timeout(
        self, logged_abandoned_record, fragment
    ):
        # Pod stdout shows only the message, not the `extra` fields.
        record, ops, timed_out = logged_abandoned_record

        assert fragment(ops, timed_out) in record.getMessage()

    @pytest.mark.parametrize("secret", [RECONNECT_TOKEN, SCOPE.key])
    async def test_the_record_never_names_the_token_or_scope_key(
        self, abandoned_record, secret
    ):
        # `__dict__` covers the formatted message's inputs and every `extra`
        # field the record carries.
        assert (
            secret not in f"{abandoned_record.getMessage()} {abandoned_record.__dict__}"
        )

    async def test_a_clean_stop_logs_nothing(
        self, mock_redis_client, fake_clock, metrics, make_op, caplog
    ):
        w = CacheWriter(SCOPE)
        w.start()
        enqueue(w, make_op, 3)

        await w.drain_and_stop(timeout=SHUTDOWN_MARGIN_SEC)

        assert _abandoned_records(caplog) == []

    async def test_an_unbound_skip_does_not_spend_the_abandoned_warning(
        self,
        redis_enabled,
        mock_redis_client,
        hung_pipeline,
        fake_clock,
        metrics,
        make_op,
        isolated_registry,
        unbound,
        caplog,
        started_flushes,
    ):
        writer_for_op()  # spends the unbound skip's one-time WARNING
        await _stop_timing_out(make_op, started_flushes)

        (record,) = _abandoned_records(caplog)
        assert record.levelno == logging.WARNING

    async def test_an_abandoning_stop_does_not_spend_the_unbound_warning(
        self,
        redis_enabled,
        mock_redis_client,
        hung_pipeline,
        fake_clock,
        metrics,
        make_op,
        isolated_registry,
        unbound,
        caplog,
        started_flushes,
    ):
        # Spends the abandoned one-time WARNING.
        await _stop_timing_out(make_op, started_flushes)
        writer_for_op()

        abandoned = _abandoned_records(caplog)
        (skip,) = [r for r in skip_records(caplog) if r not in abandoned]
        assert skip.levelno == logging.WARNING
