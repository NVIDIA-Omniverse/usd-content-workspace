# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
ConsumeNonDurableEvents on a dead channel, and the cache-writer binding a
mid-stream filter update runs under.
"""

import re

import aio_pika
import pytest
from unittest.mock import MagicMock

from app.config import settings
from app.lib.permissions.storage_permissions import (
    cache_writer_registry,
    storage_permissions,
)
from app.lib.rabbitmq import NonDurableQueueConsumer
from app.lib.rabbitmq.consumer_liveness import ConsumerCancelledError
from app.lib.rabbitmq.rabbitmq_base import rabbitmq_connector
from notification_common.errors.errors import QueueNotFoundError
from nvidia.omniverse.notifications.consumer.v1beta.event_consumer_pb2 import (
    ConsumeNonDurableEventsRequest,
)
from tests.app.grpc.event_consumer_servicer.rpcs import (
    NON_DURABLE_BROKER_QUEUE_NAME,
    NON_DURABLE_QUEUE_ID,
    filter_update_rig,
    non_durable_events,
    proto_filter_group,
)
from tests.fixtures.cache_scope import TEST_PRINCIPAL_REF
from tests.fixtures.dead_channel import dead_channel_failures


async def _filter_update_requests():
    """
    A client stream that opens a non-durable stream then updates its
    filters.

    The second request CHANGES the filters, so the rebind under test is
    really issued. ``_listen_for_filter_updates`` forwards a request whose
    new groups equal its previous ones too -- the "nothing to do" verdict
    belongs to ``update_queue`` -- but such a request reaches the real
    ``update_queue`` only to be turned away by it, which is not the path
    these tests drive.
    """
    yield ConsumeNonDurableEventsRequest(filter_groups=[proto_filter_group("e1")])
    yield ConsumeNonDurableEventsRequest(
        filter_groups=[proto_filter_group("e2")],
        previous_filter_groups=[proto_filter_group("e1")],
    )


class TestConsumeNonDurableEventsChannelDeath:
    """
    The non-durable stream gets the SAME classification as the two ack
    streams, because it has the same shape: an event-producing generator
    merged with a loop that issues client-driven broker operations. Here
    the operation is the filter update's rebind, which binds and unbinds
    against the consumer's channel -- so a filter update racing the
    broker's cancellation of that channel fails inside the merge, ahead of
    the event side's next idle liveness poll.

    This stream settles nothing on the client's behalf, so it has no
    ``AckTracker``, and a rebind that fails on the dead channel records no
    cleanup verdict: the wrapper is classification only, as it is on every
    surface. The typed errors the liveness path already produces must
    survive the wrapper unchanged -- reclassifying them would turn a 404
    "your queue is gone" into "reconnect and resume", sending the client
    back for a queue that no longer exists.
    """

    @staticmethod
    async def _drive(servicer, context):
        return [
            r
            async for r in servicer.ConsumeNonDurableEvents(
                _filter_update_requests(), context
            )
        ]

    @pytest.mark.asyncio
    @dead_channel_failures
    async def test_a_filter_update_on_a_dead_channel_ends_as_consumer_cancelled(
        self, servicer, mock_context, mocker, make_failure
    ):
        filter_update_rig(mocker, update_failure=make_failure())

        with pytest.raises(ConsumerCancelledError, match="Reconnect to resume"):
            await self._drive(servicer, mock_context)

    @pytest.mark.asyncio
    async def test_a_filter_update_on_a_dead_channel_records_the_channel_as_closed(
        self, servicer, mock_context, mocker
    ):
        filter_update_rig(
            mocker, update_failure=aio_pika.exceptions.ChannelInvalidStateError()
        )

        with pytest.raises(ConsumerCancelledError) as exc_info:
            await self._drive(servicer, mock_context)

        assert exc_info.value.channel_closed is True

    @pytest.mark.asyncio
    async def test_the_mapped_error_is_chained_to_the_rebind_failure(
        self, servicer, mock_context, mocker
    ):
        # Chaining the original channel error as __cause__ is what shows the
        # except clause ran all the way through -- an error raised inside it
        # would surface instead of the classified error, as a bare INTERNAL
        # -- and it keeps the broker's own reason in the logged traceback.
        failure = aio_pika.exceptions.ChannelInvalidStateError()
        filter_update_rig(mocker, update_failure=failure)

        with pytest.raises(ConsumerCancelledError) as exc_info:
            await self._drive(servicer, mock_context)

        assert exc_info.value.__cause__ is failure

    @pytest.mark.asyncio
    async def test_the_error_names_the_broker_queue_in_redacted_form(
        self, servicer, mock_context, mocker
    ):
        # The name goes to the log-only ``internal_message``, and a
        # non-durable broker name embeds the stream's reconnect token, so
        # what is written down is the redacted spelling: the surrounding
        # shape -- prefix and `:nd` suffix -- intact, with the id replaced
        # by a stable reference an operator can still correlate on. The
        # client still gets the generic guidance.
        filter_update_rig(
            mocker, update_failure=aio_pika.exceptions.ChannelInvalidStateError()
        )

        with pytest.raises(ConsumerCancelledError) as exc_info:
            await self._drive(servicer, mock_context)

        assert re.search(
            r"queue_name: event-queue:sha256-[0-9a-f]{12}:nd", str(exc_info.value)
        )

    @pytest.mark.asyncio
    async def test_the_error_does_not_name_the_reconnect_token(
        self, servicer, mock_context, mocker
    ):
        # The queue_id IS the client's reconnect token -- the queue's
        # identifier -- and this message is re-logged by the exception
        # interceptor on every stream the broker cancels. Pinned separately
        # because the shape assertion above still passes for a message that
        # ALSO carries the raw token somewhere else in it.
        filter_update_rig(
            mocker, update_failure=aio_pika.exceptions.ChannelInvalidStateError()
        )

        with pytest.raises(ConsumerCancelledError) as exc_info:
            await self._drive(servicer, mock_context)

        assert NON_DURABLE_QUEUE_ID not in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_an_unrelated_filter_update_failure_is_not_mapped(
        self, servicer, mock_context, mocker
    ):
        # The other half of "only the dead-channel classes are mapped": a
        # genuine internal bug must still surface as itself, or every
        # server-side defect on this RPC would be reported to clients as
        # "reconnect and resume" and quietly retried forever.
        filter_update_rig(mocker, update_failure=ValueError("a genuine internal bug"))

        with pytest.raises(ValueError, match="a genuine internal bug"):
            await self._drive(servicer, mock_context)

    @pytest.mark.asyncio
    async def test_a_dead_channel_from_the_event_side_is_also_mapped(
        self, servicer, mock_context, mocker
    ):
        # The wrapper sits above the WHOLE merge, not around the
        # update_queue call: a raw channel error surfacing from the event
        # side means the same thing and gets the same classification.
        # Narrowing the wrapper to the rebind alone would pass every
        # filter-update case above while leaving this one a bare INTERNAL.
        filter_update_rig(
            mocker, event_failure=aio_pika.exceptions.ChannelInvalidStateError()
        )

        with pytest.raises(ConsumerCancelledError, match="Reconnect to resume"):
            await self._drive(servicer, mock_context)

    @pytest.mark.asyncio
    async def test_a_queue_not_found_from_the_event_side_is_not_reclassified(
        self, servicer, mock_context, mocker
    ):
        # The wrapper now spans the whole merge, so it also sits over the
        # event side -- whose liveness poll raises its OWN typed errors.
        # QueueNotFoundError means the queue is gone for good (404); mapped
        # into ConsumerCancelledError it would become INTERNAL "reconnect
        # to resume", sending the client back for a queue that will never
        # return.
        filter_update_rig(
            mocker, event_failure=QueueNotFoundError(queue_name="gone-queue")
        )

        with pytest.raises(QueueNotFoundError):
            await self._drive(servicer, mock_context)

    @pytest.mark.asyncio
    async def test_a_consumer_cancelled_from_the_event_side_keeps_its_verdict(
        self, servicer, mock_context, mocker
    ):
        # The liveness path also raises ConsumerCancelledError directly, and
        # it decides channel_closed from what it observed at the moment of
        # the loss. Re-wrapping it here would overwrite a False verdict with
        # the wrapper's unconditional True, and the consume loop's cleanup
        # reads exactly that flag to choose its teardown path.
        filter_update_rig(
            mocker,
            event_failure=ConsumerCancelledError(
                NON_DURABLE_BROKER_QUEUE_NAME, channel_closed=False
            ),
        )

        with pytest.raises(ConsumerCancelledError) as exc_info:
            await self._drive(servicer, mock_context)

        assert exc_info.value.channel_closed is False

    @pytest.mark.asyncio
    async def test_a_dead_channel_still_releases_the_consumer_channel(
        self, servicer, mock_context, mocker
    ):
        # The mapping is raised from INSIDE the try whose finally returns
        # the channel to the pool. Hoisting the wrapper above that try would
        # look harmless -- it only reclassifies an error -- but would leak
        # one pool channel per dead-channel incident, on the path where the
        # pool is already under pressure.
        _, cleanup_channel = filter_update_rig(
            mocker, update_failure=aio_pika.exceptions.ChannelInvalidStateError()
        )

        with pytest.raises(ConsumerCancelledError):
            await self._drive(servicer, mock_context)

        cleanup_channel.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_healthy_filter_update_completes_the_stream(
        self, servicer, mock_context, mocker
    ):
        # The control arm for every case above: with a live channel the
        # rebind is issued and the stream ends normally, having sent the
        # opening reconnect-token response and the acknowledgement of the
        # one update. Without it, a wrapper that swallowed the whole merge
        # would pass every raises-based test here.
        #
        # This stream opens with a fresh connect, so the verdict is the one
        # ``get_instance`` records for one. That puts the opening
        # acknowledgement ON the opening response rather than on one of its
        # own, which is why the count below is still two.
        update_queue, _ = filter_update_rig(mocker, connect_time_update_changed=True)

        responses = await self._drive(servicer, mock_context)

        assert update_queue.await_count == 1
        assert responses[0].reconnect_token == NON_DURABLE_QUEUE_ID
        assert len(responses) == 2


_MID_STREAM_QUEUE_ID = "mid-stream-filter-update"

# The broker spelling `get_instance` derives the stream's cache scope from:
# it uses `queue.name`, not the queue id.
_MID_STREAM_BROKER_QUEUE_NAME = f"event-queue:{_MID_STREAM_QUEUE_ID}:nd"

# What the writer is actually registered under, and the key of the scope the
# ContextVar is bound to: the scope key, which pairs that broker name with
# the presenting principal's reference (the autouse `mock_principal_id`
# fixture's).
_MID_STREAM_SCOPE_KEY = f"{_MID_STREAM_BROKER_QUEUE_NAME}:{TEST_PRINCIPAL_REF}"

# The failure the raising arm injects: an ordinary server-side bug, which
# `_dead_channel_mapped` deliberately leaves unmapped, so the stream dies
# with this exact error rather than a reclassified one.
_MID_STREAM_UPDATE_BUG = "a genuine bug inside the mid-stream update"


class _MidStreamUpdateCapture:
    """
    What the mid-stream ``update_queue`` saw when it ran.

    ``active`` is what a storage-permissions mutator would have found by
    calling ``writer_for_op()`` from inside that call; ``consumers_own`` is
    the writer the stream's consumer holds, so the two can be compared for
    identity rather than merely for presence.

    Both start as ``None``, which is also what they read if the update
    never ran at all -- so every assertion made against them has to carry
    an ``is not None`` of its own to mean anything.
    """

    def __init__(self):
        self.active = None
        self.consumers_own = None


def _mid_stream_update_queue(capture, failure=None):
    """
    Build the stand-in for the mid-stream ``update_queue``.

    It records into ``capture`` what a storage-permissions mutator running
    inside the update would have found, then raises ``failure`` if one was
    given -- the error arm, where the binding still has to be released on
    the way out.
    """

    async def _update_queue(consumer, *_args, **_kwargs):
        capture.active = cache_writer_registry.writer_for_op()
        capture.consumers_own = consumer._cache_writer
        if failure is not None:
            raise failure

    return _update_queue


class TestConsumeNonDurableEventsMidStreamFilterUpdateWriterBinding:
    """
    Bee b.xbb regression, second path: the MID-STREAM filter update.

    ``get_instance`` binds the CacheWriter ContextVar before its own
    ``update_queue`` call (pinned in
    ``TestGetInstanceFilterUpdateLifecycle``), but a client can also push
    new filters onto an already-open stream, and that update is issued from
    the servicer's stream body -- outside ``get_instance`` entirely. Nothing
    binds the ContextVar there. It works only because a ``ContextVar`` set
    inside an async-generator body during one ``__anext__`` is still bound
    at a later one: the bind made when the first request opened the stream
    survives the ``trace_grpc_event_stream`` wrapper generator, and is still
    live when the second request drives ``update_queue`` from the servicer's
    main generator body.

    Caveat: ``_drive`` below iterates the servicer generator with a direct
    ``async for`` inside the test coroutine, so what is pinned is the
    property under a single-task driver -- the same shape as every other
    stream test in this file -- not under grpc.aio's own driver.

    That is an implementation detail of the language, not a contract the
    code states, so it is pinned here -- at the surface where it actually
    holds. If it stops holding, ``writer_for_op()`` returns ``None`` inside
    the update and every write-through op the update's mutations would have
    emitted is silently dropped, which is exactly the failure b.xbb
    reported on the other path.

    The real ``get_instance``/``cleanup_channel`` lifecycle runs here (real
    ``CacheWriter``, real ``register_writer``, real ``set_active_queue_id``)
    -- only the broker and the storage API are mocked. A rig that bound the
    ContextVar itself would pin the test's own setup instead of the
    production sequence.
    """

    @pytest.fixture(autouse=True)
    def unbound_active_queue_id(self):
        # Explicit save/restore of the module-level ContextVar. The stream
        # binds it from inside an async-generator body, and an async
        # generator gets no context copy of its own -- which is the very
        # property under test -- so the bind is visible to this test's
        # context too, and would otherwise outlive the test.
        var = cache_writer_registry._active_queue_id_var
        token = var.set(None)
        yield
        var.reset(token)

    @pytest.fixture
    def redis_enabled(self, mocker):
        # writer_for_op() short-circuits to None when write-through is off,
        # so the whole property is unobservable without this.
        mocker.patch.object(settings.settings, "redis_enabled", True)

    @pytest.fixture
    def mid_stream_update(self, mocker, redis_enabled):
        """
        Mock the broker and storage API, then capture what
        ``writer_for_op()`` returns from inside the mid-stream
        ``update_queue``.
        """
        queue = MagicMock(spec=aio_pika.abc.AbstractQueue)
        queue.name = _MID_STREAM_BROKER_QUEUE_NAME

        mocker.patch.object(
            NonDurableQueueConsumer,
            "_create_queue",
            return_value=(_MID_STREAM_QUEUE_ID, queue),
        )
        mocker.patch.object(
            rabbitmq_connector, "get_channel_direct", return_value=MagicMock()
        )
        mocker.patch.object(rabbitmq_connector, "return_channel")
        mocker.patch.object(storage_permissions, "initialize")
        mocker.patch.object(
            NonDurableQueueConsumer,
            "consume",
            side_effect=lambda: non_durable_events(None),
        )

        capture = _MidStreamUpdateCapture()

        mocker.patch.object(
            NonDurableQueueConsumer,
            "update_queue",
            _mid_stream_update_queue(capture),
        )

        yield capture

        # Defensive: a cleanup regression must fail the assertion below,
        # not poison every later test in this worker with a live registry
        # entry. Runs after the test body, so it cannot mask the failure.
        # Unregisters by the WRITER the stream actually held -- the registry
        # takes the writer, and removes the entry only if that writer still
        # owns it.
        if capture.consumers_own is not None:
            cache_writer_registry.unregister_writer(capture.consumers_own)

    @pytest.fixture
    def failing_mid_stream_update(self, mocker, mid_stream_update):
        """
        The same rig, with the mid-stream update raising after it records
        what it saw.

        Re-patching the class attribute overrides the patch
        ``mid_stream_update`` installed; ``mocker`` unwinds both in reverse
        order at teardown.
        """
        mocker.patch.object(
            NonDurableQueueConsumer,
            "update_queue",
            _mid_stream_update_queue(
                mid_stream_update, failure=ValueError(_MID_STREAM_UPDATE_BUG)
            ),
        )
        return mid_stream_update

    @staticmethod
    async def _drive(servicer, context):
        return [
            r
            async for r in servicer.ConsumeNonDurableEvents(
                _filter_update_requests(), context
            )
        ]

    @pytest.mark.asyncio
    async def test_the_mid_stream_update_binds_the_streams_own_writer(
        self, servicer, mock_context, mid_stream_update
    ):
        # Chained on purpose. `active is consumers_own` alone is a
        # tautology -- both fields start as None and stay None if the
        # update never fires, so a stream that dropped the update entirely
        # would pass it green. The `is not None` tail makes the identity
        # claim carry the "it fired at all" claim with it. And presence
        # alone would not be enough either: a writer left registered by
        # some other stream is also non-None, and ops enqueued on it land
        # under the wrong queue's Redis keys.
        await self._drive(servicer, mock_context)

        assert mid_stream_update.active is mid_stream_update.consumers_own is not None

    @pytest.mark.asyncio
    async def test_the_active_queue_id_is_unbound_when_the_stream_ends(
        self, servicer, mock_context, mid_stream_update
    ):
        # The flip side of the bind surviving the whole stream: because the
        # generator shares its caller's context, a missed teardown leaks the
        # binding out of the RPC rather than dying with it.
        #
        # Read the ContextVar itself rather than writer_for_op(), which
        # also consults the registry and so returns None when EITHER half
        # of cleanup_channel ran -- a regression that dropped only
        # reset_active_queue_id would pass through it unnoticed.
        await self._drive(servicer, mock_context)

        # Guard, not the subject: a stream that never bound anything would
        # satisfy the release assertion for the wrong reason.
        assert mid_stream_update.active is mid_stream_update.consumers_own is not None
        assert cache_writer_registry._active_queue_id_var.get() is None

    @pytest.mark.asyncio
    async def test_the_registry_entry_is_dropped_when_the_stream_ends(
        self, servicer, mock_context, mid_stream_update
    ):
        # The other half of cleanup_channel's teardown, pinned separately
        # so neither half can stand in for the other. The registry is a
        # process-wide dict keyed by the cache-scope key, so an entry left
        # behind outlives the RPC: a later stream from the same principal
        # on the same queue would find this stream's drained, stopped
        # writer.
        await self._drive(servicer, mock_context)

        assert mid_stream_update.active is mid_stream_update.consumers_own is not None
        assert cache_writer_registry.get_writer_for_queue(_MID_STREAM_SCOPE_KEY) is None

    @pytest.mark.asyncio
    async def test_the_active_queue_id_is_unbound_when_the_update_raises(
        self, servicer, mock_context, failing_mid_stream_update
    ):
        # The release lives in the servicer's finally, so an update that
        # dies mid-stream must still leave the ContextVar clean. Teardown
        # moved onto the success path would pass every test above and leak
        # here -- and this leak escapes the RPC, since the stream generator
        # shares its caller's context.
        with pytest.raises(ValueError, match=_MID_STREAM_UPDATE_BUG):
            await self._drive(servicer, mock_context)

        assert (
            failing_mid_stream_update.active
            is failing_mid_stream_update.consumers_own
            is not None
        )
        assert cache_writer_registry._active_queue_id_var.get() is None
