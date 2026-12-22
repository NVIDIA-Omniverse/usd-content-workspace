# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Unit tests for ``CacheWriter``'s telemetry, its tuning constants, the public
``scope_key`` its callers build Ops from, and the reconnect token kept out of
everything it exports.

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
    _REDIS_FAILURE_LOG_INTERVAL,
    CacheWriter,
)
from tests.fixtures.reconnect_token import NON_DURABLE_QUEUE_NAME, RECONNECT_TOKEN
from tests.app.lib.permissions.storage_permissions.cache_writer.samples import (
    OPS_PAST_CAP,
    OTHER_SCOPE,
    QUEUE_REF,
    SCOPE,
    SCOPE_KEY,
    SHUTDOWN_MARGIN_SEC,
    wait_until,
)

# Every test here starts with both one-time WARNINGs unspent -- the unbound
# skip's and the abandoned-Ops stop's -- and restores the flags afterwards.
# Across this package, tests reach an unbound skip and stop writers whose
# drain times out with Ops still held, and both flags are process-global. A
# module-level ``pytestmark`` marks only its own module, so every module in
# the package repeats it.
pytestmark = pytest.mark.usefixtures("unwarned", "abandoned_unwarned")


class TestTelemetry:

    pytestmark = pytest.mark.asyncio

    async def test_queue_depth_recorded_by_drainer(
        self, writer, mock_pipeline, metrics, make_op, fake_clock
    ):
        # A full batch leaves OPS_PAST_CAP behind, and the drainer samples
        # that remainder right before the flush, against its own previous
        # report -- none yet, so 0.
        for _ in range(_BATCH_OP_CAP + OPS_PAST_CAP):
            writer.enqueue(make_op())

        assert await wait_until(lambda: mock_pipeline.execute.await_count >= 1)

        metrics.record_queue_depth.assert_any_call(
            QUEUE_REF, depth=OPS_PAST_CAP, previous=0
        )

    async def test_queue_depth_never_recorded_from_enqueue(
        self, mock_redis_client, fake_clock, metrics, make_op
    ):
        # Construct without start so only enqueue runs (no drainer). The
        # stop in `finally` does report a depth, after the assertion.
        w = CacheWriter(SCOPE)
        try:
            for _ in range(5):
                w.enqueue(make_op())

            metrics.record_queue_depth.assert_not_called()
        finally:
            await w.drain_and_stop(timeout=SHUTDOWN_MARGIN_SEC)

    async def test_flush_latency_recorded_on_each_successful_flush(
        self, writer, mock_pipeline, metrics, make_op, fake_clock
    ):
        for _ in range(3):
            writer.enqueue(make_op())
        for _ in range(5):
            await asyncio.sleep(0)
        fake_clock.advance(_DEBOUNCE_SECONDS + 0.01)
        assert await wait_until(lambda: mock_pipeline.execute.await_count >= 1)

        # record_flush takes (queue_ref, ops_count, latency_ms); the
        # latency arg is a float histogram value, recorded once per flush.
        assert metrics.record_flush.call_count == 1
        args, _ = metrics.record_flush.call_args
        assert args[0] == QUEUE_REF
        assert args[1] == 3
        assert isinstance(args[2], float)

    async def test_flush_ops_counter_increments_by_batch_size(
        self, writer, mock_pipeline, metrics, make_op, fake_clock
    ):
        for _ in range(7):
            writer.enqueue(make_op())
        for _ in range(5):
            await asyncio.sleep(0)
        fake_clock.advance(_DEBOUNCE_SECONDS + 0.01)
        assert await wait_until(lambda: mock_pipeline.execute.await_count >= 1)

        metrics.record_flush.assert_called_once()
        args, _ = metrics.record_flush.call_args
        assert args[1] == 7

    async def test_drops_counter_incremented_on_overflow(
        self, mock_redis_client, fake_clock, metrics, make_op, small_buffer
    ):
        w = CacheWriter(SCOPE)
        try:
            w.enqueue(make_op("a"))
            w.enqueue(make_op("b"))
            w.enqueue(make_op("c"))  # overflow -> 1 drop

            metrics.record_drop.assert_called_once_with(QUEUE_REF)
        finally:
            await w.drain_and_stop(timeout=SHUTDOWN_MARGIN_SEC)

    async def test_drops_counter_zero_on_happy_path(
        self, writer, mock_pipeline, metrics, make_op, fake_clock
    ):
        for _ in range(3):
            writer.enqueue(make_op())
        for _ in range(5):
            await asyncio.sleep(0)
        fake_clock.advance(_DEBOUNCE_SECONDS + 0.01)
        assert await wait_until(lambda: mock_pipeline.execute.await_count >= 1)

        metrics.record_drop.assert_not_called()


# Sanity check: the module-level constants the tests pivot on are the
# ones the SDD calls out. If they change, the assertions about cap
# behavior / debounce semantics need to be revisited too.


class TestModuleConstants:

    def test_debounce_seconds_is_50ms(self):
        assert _DEBOUNCE_SECONDS == 0.050

    def test_batch_op_cap_is_100(self):
        assert _BATCH_OP_CAP == 100

    def test_redis_failure_log_interval_is_50(self):
        assert _REDIS_FAILURE_LOG_INTERVAL == 50


# ---------------------------------------------------------------------------
# Public contract
# ---------------------------------------------------------------------------


class TestCacheWriterPublicContract:
    """
    DirectoryContents mutators rely on ``writer.scope_key`` being a
    public attribute derived from the constructor's scope so they can
    build Op instances without reaching into private state.
    """

    def test_scope_key_attribute_derived_from_constructor_scope(self):
        assert CacheWriter(SCOPE).scope_key == SCOPE.key

    def test_two_principals_on_one_queue_get_distinct_scope_keys(self):
        assert CacheWriter(SCOPE).scope_key != CacheWriter(OTHER_SCOPE).scope_key

    def test_two_principals_on_one_queue_share_the_exported_reference(self):
        # Deliberate: the exported attribute stays queue-only so both
        # writers' series join the same stream's spans by exact match.
        assert CacheWriter(SCOPE).queue_ref == CacheWriter(OTHER_SCOPE).queue_ref


#: The recorders a writer calls whose first argument is exported as the
#: ``queue_ref`` metric attribute.
EXPORTING_RECORDERS = frozenset(
    {"record_flush", "record_drop", "record_queue_depth", "record_abandoned"}
)


class TestCacheWriterSecretHygiene:
    """
    A writer's queue name embeds the stream's reconnect token.

    Token hygiene: the token is the queue's identifier, kept out of
    telemetry as defense in depth. The name has to stay exact where Redis
    keys and the writer registry are built from it, and must never appear
    where it is exported: metric attributes, log lines, and the drainer's
    task name (which surfaces in ``asyncio`` diagnostics and in any task
    dump).
    """

    pytestmark = pytest.mark.asyncio

    async def test_the_scope_key_keeps_the_exact_broker_name(self):
        # The Redis keys and the registry are built from this; redacting it
        # would point the cache at a queue that does not exist.
        assert CacheWriter(SCOPE).scope_key.startswith(NON_DURABLE_QUEUE_NAME)

    async def test_the_exported_reference_is_the_bare_token_reference(self):
        # Bare, not wrapped back into `event-queue:...:nd`: this value has
        # to be byte-identical to the `queue_ref` span attribute the same
        # stream carries, or the metric series joins its trace by nothing.
        assert CacheWriter(SCOPE)._queue_ref == QUEUE_REF

    async def test_the_exported_reference_does_not_contain_the_token(self):
        assert RECONNECT_TOKEN not in CacheWriter(SCOPE)._queue_ref

    async def test_the_public_queue_ref_property_is_the_bare_reference(self):
        # `register_writer` and the non-durable consumer both log about a
        # writer they hold, through this property; it must name the stream
        # the same way the writer's own lines do.
        assert CacheWriter(SCOPE).queue_ref == QUEUE_REF

    async def test_the_public_queue_ref_property_does_not_contain_the_token(self):
        assert RECONNECT_TOKEN not in CacheWriter(SCOPE).queue_ref

    @pytest_asyncio.fixture
    async def exercised_metrics(
        self, mock_redis_client, fake_clock, metrics, make_op, small_buffer
    ):
        """
        Drive every metric call site the writer has -- a drop, a flush, the
        drainer's depth sample, a stop's return to zero, and an abandoning
        stop -- and hand back the recorder.
        """
        w = CacheWriter(SCOPE)
        w.start()
        try:
            for _ in range(3):  # enough to overflow the 2-op buffer
                w.enqueue(make_op())
        finally:
            await w.drain_and_stop(timeout=SHUTDOWN_MARGIN_SEC)

        # Never started, so its Op is still buffered when it stops.
        abandoning = CacheWriter(SCOPE)
        abandoning.enqueue(make_op())
        await abandoning.drain_and_stop(timeout=SHUTDOWN_MARGIN_SEC)

        return metrics

    async def test_no_exported_metric_reference_carries_the_token(
        self, exercised_metrics
    ):
        # Every recorder takes the value it EXPORTS as an OTel attribute
        # first; that is the one that must be redacted.
        exported = [
            c.args[0]
            for c in exercised_metrics.mock_calls
            if c[0] in EXPORTING_RECORDERS
        ]

        assert [ref for ref in exported if RECONNECT_TOKEN in ref] == []

    async def test_every_exported_metric_reference_is_the_bare_reference(
        self, exercised_metrics
    ):
        exported = {
            c.args[0]
            for c in exercised_metrics.mock_calls
            if c[0] in EXPORTING_RECORDERS
        }

        assert exported == {QUEUE_REF}

    async def test_every_exporting_recorder_was_exercised(self, exercised_metrics):
        # Guards the two guards above: a recorder the fixture never reached
        # would be vacuously clean.
        called = {c[0] for c in exercised_metrics.mock_calls}

        assert EXPORTING_RECORDERS <= called

    async def test_no_metrics_call_carries_the_scope_key(self, exercised_metrics):
        # The writer keeps its depth baseline itself, so nothing it hands the
        # metrics layer needs the scope key -- which embeds the raw name.
        assert SCOPE_KEY not in str(exercised_metrics.mock_calls)

    @pytest.fixture
    def redis_not_configured_records(self, mocker, caplog):
        """
        The INFO line ``start()`` emits when Redis is not configured.

        The only line this class writes on a HEALTHY deployment that has
        simply left Redis off -- so it is the one an operator is most likely
        to see, and the one most likely to be read by someone who is not
        looking for a leak.
        """

        def _run():
            mocker.patch.object(redis_client_module, "redis_client", None)

            with caplog.at_level(logging.INFO, logger=cache_writer_module.__name__):
                CacheWriter(SCOPE).start()

            return caplog.records

        return _run

    async def test_the_redis_not_configured_line_is_emitted(
        self, redis_not_configured_records
    ):
        # Guards the two guards below: an empty capture would make them
        # vacuous.
        assert redis_not_configured_records() != []

    async def test_the_redis_not_configured_line_names_the_reference(
        self, redis_not_configured_records
    ):
        records = redis_not_configured_records()

        assert any(QUEUE_REF in record.getMessage() for record in records)

    async def test_the_redis_not_configured_line_does_not_carry_the_token(
        self, redis_not_configured_records
    ):
        records = redis_not_configured_records()

        assert [r for r in records if RECONNECT_TOKEN in str(r.__dict__)] == []

    async def test_the_drainer_task_name_does_not_carry_the_token(
        self, mock_redis_client, fake_clock, metrics
    ):
        w = CacheWriter(SCOPE)
        w.start()
        try:
            assert RECONNECT_TOKEN not in w._drainer_task.get_name()
        finally:
            await w.drain_and_stop(timeout=SHUTDOWN_MARGIN_SEC)

    @pytest.fixture
    def failed_flush_records(
        self,
        mock_redis_client,
        mock_pipeline,
        fake_clock,
        metrics,
        make_op,
        mocker,
        caplog,
    ):
        """
        Drive a failed flush and hand back what it logged.

        The Redis-failure path is chosen because that is where this module
        logs; a guard driven over the healthy path would capture nothing
        and pass no matter what the code did.
        """

        async def _run():
            mock_pipeline.execute = mocker.AsyncMock(
                side_effect=ConnectionError("down")
            )

            w = CacheWriter(SCOPE)
            w.start()
            try:
                with caplog.at_level(
                    logging.DEBUG, logger=cache_writer_module.__name__
                ):
                    w.enqueue(make_op())
                    for _ in range(5):
                        await asyncio.sleep(0)
                    fake_clock.advance(_DEBOUNCE_SECONDS + 0.01)
                    assert await wait_until(
                        lambda: mock_pipeline.execute.await_count >= 1
                    )
            finally:
                await w.drain_and_stop(timeout=SHUTDOWN_MARGIN_SEC)
            return caplog.records

        return _run

    async def test_the_failure_path_logs_something_to_inspect(
        self, failed_flush_records
    ):
        # Guards the guard below: an empty capture would make it vacuous.
        assert await failed_flush_records() != []

    async def test_no_log_record_names_the_token(self, failed_flush_records):
        records = await failed_flush_records()

        assert [r for r in records if RECONNECT_TOKEN in str(r.__dict__)] == []
