# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import contextvars
import logging

import pytest
import pytest_asyncio

from app.config import settings as _settings_module
from app.lib.models.event_message import EventMessage
from app.lib.permissions import permissions
from app.lib.permissions.storage_permissions import (
    storage_permissions,
    storage_permissions_cache,
)
from app.lib.permissions.storage_permissions.storage_cache import StorageCache
from app.lib.rabbitmq import NonDurableQueueConsumer
from app.lib.rabbitmq import non_durable_queue_consumer as ndq_module
from app.lib.rabbitmq.non_durable_queue_consumer import logger
from app.lib.queue_names import queue_ref_for_name, redact_reconnect_token
from app.lib.permissions.storage_permissions.cache_scope import CacheScope
from app.lib.rabbitmq.rabbitmq_base import RabbitMQBase, rabbitmq_connector
from tests.app.lib.rabbitmq.non_durable_queue_consumer.rigs import (
    CHANGED_RESOURCE_ID,
    PREVIOUS_RESOURCE_ID,
)
from tests.fixtures.cache_scope import TEST_PRINCIPAL_REF
from tests.fixtures.dropped_storage_events import (
    DROPPED,
    unauthorized_entry_with_drops,
)
from tests.fixtures.exception_text import SENTINEL_EXCEPTION_TEXT, record_text
from tests.fixtures.mock_filter_group import filter_group
from tests.fixtures.pool_release import releases_of
from tests.fixtures.reconnect_token import RECONNECT_TOKEN as SECRET_TOKEN


@pytest.mark.asyncio
class TestConsume:
    @pytest_asyncio.fixture(autouse=True)
    async def connect(self, consumer):
        await consumer.connector.connect()

    async def test_passes_authz_check_to_consume(self, consumer, mocker):
        spy = mocker.spy(consumer, "_consume_with_delayed_acks")

        async for _ in consumer.consume():
            break

        spy.assert_called_once()
        call_args = spy.call_args
        assert call_args[0][1] == permissions.can_consume_non_durable_queue_event

    async def test_passes_no_on_denied_to_consume(self, consumer, mocker):
        # Refusal reporting is durable-only: a non-durable stream's denials
        # keep their own signal and do not share the durable one.
        spy = mocker.spy(consumer, "_consume_with_delayed_acks")

        async for _ in consumer.consume():
            break

        assert spy.call_args.kwargs.get("on_denied") is None

    async def test_does_not_set_prefetch_on_channel(
        self, consumer, mock_chan, mock_consume
    ):
        """Non-durable consumption is unaffected by the durable prefetch
        reduction: the durable ``durable_consumer_prefetch_count`` (20) must
        never leak into the non-durable path. Any ``set_qos`` call with the
        channel pool's own default (500) is orthogonal and expected, so we
        only assert the durable value never appears.
        """
        async for _ in consumer.consume():
            pass

        durable_prefetch = _settings_module.settings.durable_consumer_prefetch_count
        durable_qos_calls = [
            c
            for c in mock_chan.set_qos.call_args_list
            if c.kwargs.get("prefetch_count") == durable_prefetch
        ]
        assert durable_qos_calls == []

    async def test_yields_messages_from_consume(self, consumer, mock_consume):
        messages = []
        async for m in consumer.consume():
            messages.append(m)

        assert len(messages) == 3
        assert all(msg.message == {"a": "b"} for msg in messages)

    async def test_del_schedules_cleanup_task(
        self,
        mock_queue,
        mock_chan,
        mocker,
        mock_return_channel,
    ):
        mocked_create_task = mocker.patch.object(asyncio, "create_task")
        mock_loop = mocker.MagicMock()
        mock_loop.is_running.return_value = True
        mocker.patch.object(asyncio, "get_event_loop", return_value=mock_loop)

        consumer = NonDurableQueueConsumer(mock_queue, "test-id", mock_chan)
        consumer.__del__()

        mocked_create_task.assert_called_once()
        cleanup_coro = mocked_create_task.call_args[0][0]
        await cleanup_coro

        assert releases_of(mock_return_channel, mock_chan) == 1
        assert consumer.channel is None

    @pytest.mark.parametrize(
        "raised",
        [
            pytest.param(RuntimeError("No event loop"), id="no_event_loop"),
            pytest.param(AttributeError("no attribute"), id="attribute_error"),
        ],
    )
    async def test_del_warns_when_the_loop_lookup_raises(
        self, mock_queue, mock_chan, mocker, raised
    ):
        # `_DEL_CLEANUP_EXC` is a module-level tuple constant so the formatter
        # has no `except (A, B):` parens to strip -- the stripped form is a
        # SyntaxError under 3.13-grammar tooling (`b.8qg`). This pins the
        # second leg: narrowing it to `(RuntimeError,)` fails `attribute_error`.
        mocker.patch.object(asyncio, "get_event_loop", side_effect=raised)
        mock_warn = mocker.patch.object(logger, "warning")

        consumer = NonDurableQueueConsumer(mock_queue, "test-id", mock_chan)
        consumer.__del__()

        mock_warn.assert_called_once_with(
            "Could not return channel in __del__ for queue %s",
            redact_reconnect_token("test-id"),
        )

    async def test_del_warning_does_not_name_the_reconnect_token(
        self, mock_queue, mock_chan, mocker
    ):
        mocker.patch.object(
            asyncio,
            "get_event_loop",
            side_effect=RuntimeError("No event loop"),
        )
        mock_warn = mocker.patch.object(logger, "warning")

        consumer = NonDurableQueueConsumer(mock_queue, SECRET_TOKEN, mock_chan)
        consumer.__del__()

        assert SECRET_TOKEN not in "".join(str(a) for a in mock_warn.call_args.args)

    async def test_del_warning_falls_back_to_unknown_when_the_queue_id_is_unbound(
        self, mock_queue, mock_chan, mocker
    ):
        # The id is always set once `__del__` is reachable, so this test
        # unbinds it synthetically to pin the defensive `getattr` fallback
        # (an AttributeError raised inside `__del__` would be swallowed by
        # the interpreter, taking the warning with it).
        mocker.patch.object(
            asyncio,
            "get_event_loop",
            side_effect=RuntimeError("No event loop"),
        )
        mock_warn = mocker.patch.object(logger, "warning")

        consumer = NonDurableQueueConsumer(mock_queue, "test-id", mock_chan)
        del consumer.queue_id
        consumer.__del__()

        mock_warn.assert_called_once_with(
            "Could not return channel in __del__ for queue %s",
            "unknown",
        )

    async def test_del_warning_does_not_invent_a_reference_for_a_missing_id(
        self, mock_queue, mock_chan, mocker
    ):
        # Redacting an absent id would render the digest of the empty
        # string: one constant value shared by every such warning, reading
        # exactly like a real stream's reference and aggregating unrelated
        # failures under a queue nobody can find.
        mocker.patch.object(
            asyncio,
            "get_event_loop",
            side_effect=RuntimeError("No event loop"),
        )
        mock_warn = mocker.patch.object(logger, "warning")

        consumer = NonDurableQueueConsumer(mock_queue, "test-id", mock_chan)
        del consumer.queue_id
        consumer.__del__()

        assert redact_reconnect_token("") not in mock_warn.call_args.args

    @pytest_asyncio.fixture
    async def release_failure_records(self, mock_queue, mock_chan, mocker, caplog):
        """
        The records a cleanup writes when returning the channel fails with an
        exception whose text is a sentinel, for a stream whose reconnect token
        is a secret.
        """
        mocker.patch.object(
            rabbitmq_connector,
            "return_channel",
            side_effect=Exception(SENTINEL_EXCEPTION_TEXT),
        )

        consumer = NonDurableQueueConsumer(mock_queue, SECRET_TOKEN, mock_chan)
        await consumer.cleanup_channel()

        message = (
            "Failed to return channel in cleanup for queue "
            f"{redact_reconnect_token(SECRET_TOKEN)}"
        )
        return [r for r in caplog.records if r.getMessage() == message]

    async def test_cleanup_channel_handles_release_failure(
        self, release_failure_records
    ):
        assert [r.levelno for r in release_failure_records] == [logging.ERROR]

    async def test_cleanup_channel_release_failure_keeps_the_frames(
        self, release_failure_records
    ):
        (record,) = release_failure_records

        assert "in cleanup_channel" in record.exc_text

    async def test_cleanup_channel_release_failure_holds_no_exception_text(
        self, release_failure_records
    ):
        (record,) = release_failure_records

        assert SENTINEL_EXCEPTION_TEXT not in record_text(record)

    async def test_cleanup_channel_failure_does_not_name_the_reconnect_token(
        self, release_failure_records
    ):
        (record,) = release_failure_records

        assert SECRET_TOKEN not in record_text(record)

    async def test_cleanup_channel_is_idempotent(
        self, consumer, mock_chan, mock_return_channel
    ):
        await consumer.cleanup_channel()
        await consumer.cleanup_channel()

        assert releases_of(mock_return_channel, mock_chan) == 1


@pytest.mark.asyncio
class TestConsumeCleanupCacheWriterLifecycle:
    @pytest.fixture
    def consumer_with_writer(self, consumer, mocker):
        """
        Attach a fake CacheWriter + token directly to a consumer so we
        can exercise the consume() finally block without going through
        get_instance.
        """

        class _FakeWriter:
            scope_key = CacheScope("test-queue-name", TEST_PRINCIPAL_REF).key
            # Matches the real writer's property; the cleanup path's
            # drain-failure line names the writer by this, not by the
            # scope key.
            queue_ref = queue_ref_for_name("test-queue-name")
            drain_timeouts: list[float] = []

            async def drain_and_stop(self, timeout: float) -> None:
                _FakeWriter.drain_timeouts.append(timeout)

        # Reset shared list for each parametrization.
        _FakeWriter.drain_timeouts = []

        consumer._cache_writer = _FakeWriter()
        consumer._active_queue_id_token = "TOKEN"
        return consumer

    async def test_drain_called_once_with_one_second_timeout(
        self,
        consumer_with_writer,
        mock_consume,
        mock_return_channel,
        mocker,
    ):
        mocker.patch.object(ndq_module, "unregister_writer")
        mocker.patch.object(ndq_module, "reset_active_queue_id")

        # Capture timeout passed to drain_and_stop. The fixture-attached
        # FakeWriter records into a class-level list; capture before the
        # consumer nulls out self._cache_writer.
        writer = consumer_with_writer._cache_writer

        async for _ in consumer_with_writer.consume():
            continue

        assert writer.__class__.drain_timeouts == [1.0]

    async def test_unregisters_the_writer_itself(
        self,
        consumer_with_writer,
        mock_consume,
        mock_return_channel,
        mocker,
    ):
        # By the writer, not by its key: a same-scope re-attach may already
        # have replaced this entry, and popping by key would remove the
        # live successor instead.
        mocker.patch.object(ndq_module, "unregister_writer")
        mocker.patch.object(ndq_module, "reset_active_queue_id")
        writer = consumer_with_writer._cache_writer

        async for _ in consumer_with_writer.consume():
            continue

        ndq_module.unregister_writer.assert_called_once_with(writer)

    async def test_unregisters_and_resets_after_drain(
        self,
        consumer_with_writer,
        mock_consume,
        mock_return_channel,
        mocker,
    ):
        order: list[str] = []

        async def _drain_capture(timeout):
            order.append("drain")

        consumer_with_writer._cache_writer.drain_and_stop = _drain_capture
        mocker.patch.object(
            ndq_module,
            "unregister_writer",
            side_effect=lambda *_: order.append("unregister"),
        )
        mocker.patch.object(
            ndq_module,
            "reset_active_queue_id",
            side_effect=lambda *_: order.append("reset"),
        )

        async for _ in consumer_with_writer.consume():
            continue

        assert order == ["drain", "unregister", "reset"]

    async def test_passes_one_second_timeout_so_drain_cannot_block_release(
        self,
        consumer_with_writer,
        mock_chan,
        mock_consume,
        mock_return_channel,
        mocker,
    ):
        """
        The consumer must pass the SDD-mandated 1.0s timeout to
        ``drain_and_stop``. Bounded-timeout enforcement lives inside
        ``CacheWriter`` (covered by Epic 65 tests); here we verify the
        consumer requests the right bound so a hung Redis cannot stall
        channel release indefinitely.
        """
        mocker.patch.object(ndq_module, "unregister_writer")
        mocker.patch.object(ndq_module, "reset_active_queue_id")

        observed_timeouts: list[float] = []

        async def _drain(timeout):
            observed_timeouts.append(timeout)

        consumer_with_writer._cache_writer.drain_and_stop = _drain

        async for _ in consumer_with_writer.consume():
            continue

        assert observed_timeouts == [1.0]
        assert releases_of(mock_return_channel, mock_chan) == 1

    async def test_drain_failure_does_not_prevent_channel_release(
        self,
        consumer_with_writer,
        mock_chan,
        mock_consume,
        mock_return_channel,
        mocker,
    ):
        mocker.patch.object(ndq_module, "unregister_writer")
        mocker.patch.object(ndq_module, "reset_active_queue_id")

        async def _drain_outage(timeout):
            # Named ``timeout``, because production calls
            # ``drain_and_stop(timeout=...)`` by keyword: a positional-only
            # stand-in raises TypeError instead, and the consumer's blanket
            # ``except Exception`` swallows that just as happily -- so the
            # test would pass without ever exercising the drain failure it
            # claims to pin.
            raise Exception("redis outage")

        consumer_with_writer._cache_writer.drain_and_stop = _drain_outage

        async for _ in consumer_with_writer.consume():
            continue

        assert releases_of(mock_return_channel, mock_chan) == 1

    async def test_no_writer_branch_when_writer_is_none(
        self,
        consumer,
        mock_chan,
        mock_consume,
        mock_return_channel,
        mocker,
    ):
        """
        When redis is disabled the consumer's _cache_writer stays None;
        cleanup must skip drain/unregister entirely and still release
        the channel.
        """
        unregister_spy = mocker.patch.object(ndq_module, "unregister_writer")
        reset_spy = mocker.patch.object(ndq_module, "reset_active_queue_id")

        assert consumer._cache_writer is None
        assert consumer._active_queue_id_token is None

        async for _ in consumer.consume():
            continue

        unregister_spy.assert_not_called()
        reset_spy.assert_not_called()
        assert releases_of(mock_return_channel, mock_chan) == 1


@pytest.mark.asyncio
class TestConsumeCancellationProtection:
    """
    Regression tests for the asyncio.shield() wrapping around
    cleanup_channel in consume()'s finally block. When the consumer
    task is cancelled mid-iteration, drain_and_stop AND the pool's
    return_channel must both run to completion — otherwise the channel
    leaks back to the pool un-released. asyncio.shield() detaches the cleanup
    coroutine into its own Task so it survives outer-task cancellation
    even under aggressive re-cancellation patterns from gRPC stream
    teardown.
    """

    @pytest.fixture
    def consumer_with_writer(self, consumer):
        class _TrackingWriter:
            scope_key = CacheScope("test-queue-name", TEST_PRINCIPAL_REF).key
            queue_ref = queue_ref_for_name("test-queue-name")

            def __init__(self):
                self.drain_completed = False
                self.drain_started = asyncio.Event()

            async def drain_and_stop(self, timeout: float) -> None:
                self.drain_started.set()
                # Yield to the loop so cancellation has a real chance
                # to interrupt the await if cleanup is not shielded.
                await asyncio.sleep(0.05)
                self.drain_completed = True

        consumer._cache_writer = _TrackingWriter()
        consumer._active_queue_id_token = "TOKEN"
        return consumer

    @pytest.fixture
    def stalling_consume(self, mocker):
        """
        Replace _consume_with_delayed_acks with a generator that yields
        one message then awaits forever, so the consumer's consume()
        async-generator parks at its own ``yield message`` line and the
        driving task is parked mid-iteration when the test cancels it.
        """

        async def _gen(*_args, **_kwargs):
            yield EventMessage({"a": "b"})
            await asyncio.Event().wait()

        mocker.patch.object(
            RabbitMQBase,
            "_consume_with_delayed_acks",
            side_effect=_gen,
        )

    async def test_cleanup_channel_runs_to_completion_when_consumer_task_is_cancelled(
        self,
        consumer_with_writer,
        mock_chan,
        stalling_consume,
        mock_return_channel,
        mocker,
    ):
        mocker.patch.object(ndq_module, "unregister_writer")
        mocker.patch.object(ndq_module, "reset_active_queue_id")

        writer = consumer_with_writer._cache_writer
        message_received = asyncio.Event()

        async def _drive():
            async for _ in consumer_with_writer.consume():
                # Park here until the test cancels the task; the
                # underlying generator's next iteration awaits forever.
                message_received.set()
                await asyncio.Event().wait()

        task = asyncio.create_task(_drive())

        # Wait until the consumer has yielded its first message and the
        # driver is parked, so cancellation lands during iteration (not
        # before consume() has even started).
        await asyncio.wait_for(message_received.wait(), timeout=1.0)

        # Cancel once to start cleanup, then re-cancel after the drain
        # is in flight — this is the realistic stream-close pattern
        # where a connection drops while teardown is already running.
        # asyncio.shield() must keep cleanup from being abandoned.
        task.cancel()
        await asyncio.wait_for(writer.drain_started.wait(), timeout=1.0)
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=1.0)

        # Give the loop time to finish the (shielded) cleanup. The
        # shielded inner Task may still be running after the awaiter
        # has unwound with CancelledError.
        deadline = asyncio.get_event_loop().time() + 1.0
        while asyncio.get_event_loop().time() < deadline:
            if writer.drain_completed and releases_of(mock_return_channel, mock_chan):
                break
            await asyncio.sleep(0.01)

        assert writer.drain_completed is True
        assert releases_of(mock_return_channel, mock_chan) == 1


# --------------------------------------------------------------------------
# Reporting the storage events dropped against unauthorized entries when the
# stream ends (b.54z)
# --------------------------------------------------------------------------


#: The client folder the unauthorized entry is for.
STORAGE_DIR = "/tenant-x/private-project/new-folder/"


def _seed_unauthorized_entry(cache: StorageCache) -> None:
    """Put a 403 entry with ``DROPPED`` unreported drops into ``cache``."""
    cache[storage_permissions_cache._cache_key(STORAGE_DIR)] = (
        unauthorized_entry_with_drops(STORAGE_DIR)
    )


async def _consume_to_end(consumer: NonDurableQueueConsumer) -> list[EventMessage]:
    return [message async for message in consumer.consume()]


@pytest.mark.asyncio
class TestConsumeReportsDroppedStorageEvents:
    """
    When the stream ends, consume's teardown reports the drops against every
    unauthorized entry still in the stream's storage-permissions cache. A
    reporting failure never stops the channel cleanup that follows it.
    """

    @pytest.fixture
    def consumer_with_drops(self, consumer, expected_scope):
        cache = StorageCache(expected_scope)
        _seed_unauthorized_entry(cache)
        consumer._storage_cache = cache
        return consumer

    @pytest.fixture
    def reporting_fails(self, mocker):
        return mocker.patch.object(
            storage_permissions_cache,
            "report_dropped_events_at_stream_end",
            side_effect=RuntimeError("report failed"),
        )

    async def test_reports_the_drops_at_stream_end(
        self, consumer_with_drops, mock_consume, mock_return_channel, drop_reports
    ):
        await _consume_to_end(consumer_with_drops)

        [record] = drop_reports()
        assert record.dropped_events == DROPPED

    async def test_a_second_teardown_reports_nothing_more(
        self, consumer_with_drops, mock_consume, mock_return_channel, drop_reports
    ):
        await _consume_to_end(consumer_with_drops)
        await _consume_to_end(consumer_with_drops)

        assert len(drop_reports()) == 1

    async def test_reports_before_the_channel_is_released(
        self, consumer_with_drops, mock_chan, mock_consume, mock_return_channel, mocker
    ):
        order: list[str] = []
        mocker.patch.object(
            storage_permissions_cache,
            "report_dropped_events_at_stream_end",
            side_effect=lambda _cache: order.append("report"),
        )

        def _release(channel):
            # Only this stream's channel: the patched connector is
            # process-wide, so a leaked consumer's release can land here too.
            if channel is mock_chan:
                order.append("release")

        mock_return_channel.side_effect = _release

        await _consume_to_end(consumer_with_drops)

        assert order == ["report", "release"]

    async def test_a_reporting_failure_does_not_raise_out_of_teardown(
        self, consumer_with_drops, mock_consume, mock_return_channel, reporting_fails
    ):
        messages = await _consume_to_end(consumer_with_drops)

        assert len(messages) == 3

    async def test_a_reporting_failure_still_releases_the_channel(
        self,
        consumer_with_drops,
        mock_chan,
        mock_consume,
        mock_return_channel,
        reporting_fails,
    ):
        await _consume_to_end(consumer_with_drops)

        assert releases_of(mock_return_channel, mock_chan) == 1

    async def test_a_reporting_failure_line_does_not_name_the_reconnect_token(
        self,
        mock_queue,
        mock_chan,
        expected_scope,
        mock_consume,
        mock_return_channel,
        reporting_fails,
        mocker,
    ):
        mock_debug = mocker.patch.object(logger, "debug")
        consumer = NonDurableQueueConsumer(mock_queue, SECRET_TOKEN, mock_chan)
        consumer._storage_cache = StorageCache(expected_scope)

        await _consume_to_end(consumer)

        [failure_line] = mock_debug.call_args_list
        assert SECRET_TOKEN not in str(failure_line)

    async def test_reports_nothing_without_a_storage_cache(
        self, consumer, mock_consume, mock_return_channel, mocker
    ):
        # Storage permissions disabled: get_instance captured no cache.
        report = mocker.patch.object(
            storage_permissions_cache, "report_dropped_events_at_stream_end"
        )

        await _consume_to_end(consumer)

        report.assert_not_called()


@pytest.mark.asyncio
class TestGetInstanceCapturesTheStreamsStorageCache:
    """
    get_instance holds on to the cache the stream's authorization checks
    use, so consume's teardown reaches it even from a context where the
    cache's ContextVar is not set (an async generator closed by the event
    loop's finalizer, for one).
    """

    @pytest.fixture
    def initialize_builds_a_cache_with_drops(self, mocker):
        """
        Make storage-permissions initialization create the stream's cache in
        the ContextVar, as the real one does, and seed it with drops.
        """

        async def _initialize(scope, _filter_groups):
            _seed_unauthorized_entry(await StorageCache.get_instance(scope))

        mocker.patch.object(storage_permissions, "initialize", side_effect=_initialize)

    @pytest.fixture
    def reconnected_consumer(
        self,
        mock_queue,
        mock_pool_channel,
        redis_disabled,
        initialize_builds_a_cache_with_drops,
        mocker,
    ):
        """
        Reconnect through get_instance in its own task, so the ContextVar it
        sets stays in that task's context and out of the test's. Keyword
        arguments are passed through, so a test can make the reconnect a
        filter update.
        """
        mocker.patch.object(RabbitMQBase, "get_queue", return_value=mock_queue)
        # The only part of the real update_queue that needs a broker.
        mocker.patch.object(RabbitMQBase, "_update_bindings")

        async def _run(**filter_update):
            return await asyncio.create_task(
                NonDurableQueueConsumer.get_instance("test-queue-id", **filter_update)
            )

        return _run

    async def test_stream_end_reports_the_drops_in_the_streams_cache(
        self, reconnected_consumer, mock_consume, mock_return_channel, drop_reports
    ):
        consumer = await reconnected_consumer()

        # An empty context: no storage-permissions cache is reachable
        # through the ContextVar while the teardown runs.
        await asyncio.create_task(
            _consume_to_end(consumer), context=contextvars.Context()
        )

        [record] = drop_reports()
        assert record.dropped_events == DROPPED

    async def test_stream_end_reports_the_drops_after_a_filter_update_reconnect(
        self, reconnected_consumer, mock_consume, mock_return_channel, drop_reports
    ):
        # The filters changed, so the real update_queue initializes the cache
        # and get_instance's own initialize call is skipped. The cache is
        # captured on this path too.
        consumer = await reconnected_consumer(
            filter_groups=[filter_group(resource_id=CHANGED_RESOURCE_ID)],
            previous_filter_groups=[filter_group(resource_id=PREVIOUS_RESOURCE_ID)],
        )

        await asyncio.create_task(
            _consume_to_end(consumer), context=contextvars.Context()
        )

        [record] = drop_reports()
        assert record.dropped_events == DROPPED
