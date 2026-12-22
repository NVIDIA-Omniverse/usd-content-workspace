# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio

import pytest
import pytest_asyncio
from notification_common.auth import principal_id

from app.lib.permissions.storage_permissions import storage_permissions
from app.lib.rabbitmq import NonDurableQueueConsumer
from app.lib.rabbitmq import non_durable_queue_consumer as ndq_module
from app.lib.queue_names import NO_PRINCIPAL
from app.lib.permissions.storage_permissions import cache_writer_registry
from app.lib.permissions.storage_permissions.cache_scope import CacheScope
from app.lib.permissions.storage_permissions.cache_writer_registry import (
    get_writer_for_queue,
)
from app.lib.rabbitmq.rabbitmq_base import RabbitMQBase
from tests.app.lib.rabbitmq.non_durable_queue_consumer.rigs import (
    CHANGED_RESOURCE_ID,
    PREVIOUS_RESOURCE_ID,
)
from tests.fixtures.cache_scope import (
    SECOND_PRINCIPAL,
    SECOND_PRINCIPAL_REF,
    TEST_PRINCIPAL,
    TEST_PRINCIPAL_REF,
)
from tests.fixtures.mock_filter_group import filter_group

# --------------------------------------------------------------------------
# CacheWriter lifecycle (Bee oo / Epic .sg)
# --------------------------------------------------------------------------


@pytest.mark.asyncio
class TestGetInstanceCacheWriterLifecycle:
    @pytest.fixture(autouse=True)
    def get_queue_returns_mock(self, mock_queue, mocker):
        mocker.patch.object(RabbitMQBase, "get_queue", return_value=mock_queue)

    async def test_constructs_writer_with_the_streams_cache_scope(
        self, redis_enabled, lifecycle_patches, expected_scope, mock_pool_channel
    ):
        await NonDurableQueueConsumer.get_instance("test-queue-id")

        lifecycle_patches.CacheWriter.assert_called_once_with(expected_scope)

    async def test_calls_start_on_constructed_writer(
        self, redis_enabled, lifecycle_patches, mock_pool_channel
    ):
        instance = await NonDurableQueueConsumer.get_instance("test-queue-id")

        assert instance._cache_writer.start_called is True

    async def test_registers_the_writer_itself(
        self, redis_enabled, lifecycle_patches, mock_pool_channel
    ):
        # The registry is keyed on the writer's own scope key, so the
        # writer is all `register_writer` takes -- passing a key beside it
        # would make a key/writer mismatch representable.
        instance = await NonDurableQueueConsumer.get_instance("test-queue-id")

        lifecycle_patches.register_writer.assert_called_once_with(
            instance._cache_writer
        )

    async def test_binds_the_scope_to_the_context_var(
        self, redis_enabled, lifecycle_patches, expected_scope, mock_pool_channel
    ):
        # The whole scope, not its key and not the queue name: the mutators
        # look the writer up by the scope's key, so a second principal on
        # this queue reaches its own writer, and a skipped Op is named by
        # the scope's redacted `queue_ref`, never by the key that embeds
        # the reconnect token.
        await NonDurableQueueConsumer.get_instance("test-queue-id")

        lifecycle_patches.set_active_queue_id.assert_called_once_with(expected_scope)

    async def test_stores_token_on_consumer(
        self, redis_enabled, lifecycle_patches, mock_pool_channel
    ):
        instance = await NonDurableQueueConsumer.get_instance("test-queue-id")

        assert instance._active_queue_id_token == "TOKEN"

    async def test_writer_lifecycle_completes_before_initialize(
        self, redis_enabled, lifecycle_patches, order_recorder, mock_pool_channel
    ):
        await NonDurableQueueConsumer.get_instance("test-queue-id")

        # ctor, start, register, set_active must all precede initialize so
        # that any mutation triggered by the storage API population emits
        # ops against the right queue.
        assert order_recorder.events == [
            "ctor",
            "start",
            "register",
            "set_active",
            "initialize",
        ]

    async def test_skips_writer_construction_when_redis_disabled(
        self, redis_disabled, lifecycle_patches, mock_pool_channel
    ):
        instance = await NonDurableQueueConsumer.get_instance("test-queue-id")

        lifecycle_patches.CacheWriter.assert_not_called()
        lifecycle_patches.register_writer.assert_not_called()
        lifecycle_patches.set_active_queue_id.assert_not_called()
        assert instance._cache_writer is None
        assert instance._active_queue_id_token is None


class _RegistryWriter:
    """
    A CacheWriter stand-in for the tests that drive the REAL registry.

    Carries exactly what ``register_writer`` / ``unregister_writer`` and the
    consumer read -- ``scope_key``, ``queue_ref``, ``start``,
    ``drain_and_stop`` -- and records whether it was started and drained, so
    a test can tell "registered alongside" from "replaced and drained".
    """

    def __init__(self, scope: CacheScope):
        self.scope_key = scope.key
        self.queue_ref = scope.queue_ref
        self.started = False
        self.drained = False

    def start(self) -> None:
        self.started = True

    async def drain_and_stop(self, timeout: float) -> None:
        self.drained = True


@pytest.fixture
def isolated_writer_registry():
    """
    Snapshot and restore the module-level ``_writer_registry`` around a test
    that registers writers through the real registry functions.
    """
    original = dict(cache_writer_registry._writer_registry)
    cache_writer_registry._writer_registry.clear()
    try:
        yield cache_writer_registry._writer_registry
    finally:
        cache_writer_registry._writer_registry.clear()
        cache_writer_registry._writer_registry.update(original)


@pytest.fixture
def attach_as(mocker, mock_pool_channel, redis_enabled, isolated_writer_registry):
    """
    Attach to one non-durable queue as a chosen principal, through the real
    registry.

    Only ``CacheWriter`` is faked; ``register_writer``,
    ``unregister_writer`` and ``set_active_queue_id`` run for real, because
    what these tests are about is what the registry does with two writers.
    """
    mocker.patch.object(ndq_module, "CacheWriter", side_effect=_RegistryWriter)

    async def _attach(principal):
        mocker.patch.object(principal_id, "principal_id", return_value=principal)
        return await NonDurableQueueConsumer.get_instance("test-queue-id")

    return _attach


@pytest.mark.asyncio
class TestGetInstanceSecondPrincipalIsolation:
    """
    Issue b.ize: a non-durable queue's id IS its reconnect token, so any
    authenticated principal holding one can attach to that queue. Each is
    authorized per event against its own permissions, but the
    storage-permissions cache behind those checks used to be addressed by
    the broker queue name alone -- so the second principal inherited the
    first's cached directory listings, and registering its writer under the
    same key drained and stopped the first's.

    The namespace is the queue AND the presenting principal, which makes
    the two streams peers: separate scope keys, separate writers, one
    shared ``queue_ref``.
    """

    @pytest.fixture(autouse=True)
    def get_queue_returns_mock(self, mock_queue, mocker):
        mocker.patch.object(RabbitMQBase, "get_queue", return_value=mock_queue)

    @pytest_asyncio.fixture
    async def two_principals(self, attach_as):
        """
        Two writers on one queue, one per principal, in attach order.

        The CONSUMERS are held for the fixture's lifetime, not just their
        writers: a consumer collected mid-test runs ``__del__``, which
        schedules the cleanup that unregisters and drains its writer -- the
        very things these tests are asserting did not happen.
        """
        first = await attach_as(TEST_PRINCIPAL)
        second = await attach_as(SECOND_PRINCIPAL)
        yield first._cache_writer, second._cache_writer
        del first, second

    async def test_the_second_principal_gets_its_own_scope_key(self, two_principals):
        first, second = two_principals

        assert first.scope_key != second.scope_key

    async def test_each_scope_key_carries_its_own_principal_reference(
        self, two_principals
    ):
        first, second = two_principals

        assert (first.scope_key.endswith(TEST_PRINCIPAL_REF)) and (
            second.scope_key.endswith(SECOND_PRINCIPAL_REF)
        )

    async def test_both_principals_report_the_same_queue_ref(self, two_principals):
        # Two views of ONE stream: the exported reference is queue-only, so
        # their metrics and logs still join that stream's spans.
        first, second = two_principals

        assert first.queue_ref == second.queue_ref

    async def test_the_first_principals_writer_stays_reachable(self, two_principals):
        first, second = two_principals

        assert get_writer_for_queue(first.scope_key) is first

    async def test_the_second_principals_writer_is_reachable_too(self, two_principals):
        first, second = two_principals

        assert get_writer_for_queue(second.scope_key) is second

    async def test_attaching_does_not_drain_the_first_principals_writer(
        self, two_principals
    ):
        # The regression this whole change exists for: the second attach
        # used to displace the first's registry entry, which drained and
        # stopped a writer whose stream was still live.
        first, second = two_principals
        for _ in range(5):
            await asyncio.sleep(0)

        assert first.drained is False

    async def test_the_registry_holds_both_writers(
        self, two_principals, isolated_writer_registry
    ):
        first, second = two_principals

        assert set(isolated_writer_registry) == {first.scope_key, second.scope_key}


@pytest.mark.asyncio
class TestGetInstanceSamePrincipalFanOut:
    """
    The supported same-principal fan-out is unaffected: two streams from
    ONE principal still share a scope, so the second registration replaces
    the first and drains it, exactly as it did before scopes existed.
    """

    @pytest.fixture(autouse=True)
    def get_queue_returns_mock(self, mock_queue, mocker):
        mocker.patch.object(RabbitMQBase, "get_queue", return_value=mock_queue)

    @pytest_asyncio.fixture
    async def two_streams(self, attach_as):
        # Both consumers stay alive for the test: see the sibling suite's
        # ``two_principals`` for why that matters.
        first = await attach_as(TEST_PRINCIPAL)
        second = await attach_as(TEST_PRINCIPAL)
        yield first._cache_writer, second._cache_writer
        del first, second

    async def test_both_streams_share_one_scope_key(self, two_streams):
        first, second = two_streams

        assert first.scope_key == second.scope_key

    async def test_the_second_registration_takes_over_the_entry(self, two_streams):
        first, second = two_streams

        assert get_writer_for_queue(second.scope_key) is second

    async def test_the_replaced_writer_is_drained(self, two_streams):
        # Otherwise the replaced writer's drainer task leaks.
        first, second = two_streams
        for _ in range(5):
            await asyncio.sleep(0)

        assert first.drained is True


@pytest.mark.asyncio
class TestGetInstanceWithAuthenticationDisabled:
    """
    With authentication off there is no principal to name, so every stream
    on a queue is the same anonymous caller and they share one scope --
    exactly as they shared one before the scope existed.
    """

    @pytest.fixture(autouse=True)
    def get_queue_returns_mock(self, mock_queue, mocker):
        mocker.patch.object(RabbitMQBase, "get_queue", return_value=mock_queue)

    @pytest.fixture(autouse=True)
    def no_principal(self, mocker):
        mocker.patch.object(principal_id, "principal_id", return_value=None)

    async def test_builds_the_scope_with_the_no_principal_constant(
        self, redis_enabled, lifecycle_patches, mock_queue, mock_pool_channel
    ):
        await NonDurableQueueConsumer.get_instance("test-queue-id")

        lifecycle_patches.CacheWriter.assert_called_once_with(
            CacheScope(mock_queue.name, NO_PRINCIPAL)
        )

    async def test_two_anonymous_streams_share_one_scope_key(self, attach_as):
        first = await attach_as(None)
        second = await attach_as(None)

        assert first._cache_writer.scope_key == second._cache_writer.scope_key


@pytest.mark.asyncio
class TestGetInstanceFilterUpdateLifecycle:
    """
    Bee b.xbb regression: on the filter-update reconnect path
    (queue_id + filter_groups + previous_filter_groups), the writer
    construction + ContextVar bind must complete BEFORE update_queue
    runs — otherwise mutations driven by update_queue (e.g.
    _fetch_dir_contents -> replace_dir Op) silently skip enqueue
    because writer_for_op() returns None.
    """

    @pytest.fixture(autouse=True)
    def get_queue_returns_mock(self, mock_queue, mocker):
        mocker.patch.object(RabbitMQBase, "get_queue", return_value=mock_queue)

    @pytest.fixture
    def recording_update_queue(self, mocker, order_recorder):
        """
        Install an ``update_queue`` that records when it ran and reports a
        chosen "did I re-initialize the cache?" answer.

        The answer matters to the sequence, not just to ``update_queue``'s
        own contract: ``get_instance`` skips its trailing ``initialize``
        when the update already primed the cache (issue b.czw), so a fake
        that always returned ``None`` would keep producing a trailing
        ``initialize`` that production no longer emits. The same value is
        also what ``get_instance`` records as
        ``connect_time_update_changed`` (issue b.yvu), pinned on its own in
        ``TestGetInstanceRecordsTheConnectTimeUpdateVerdict`` in
        ``test_get_instance.py``.
        """

        def _install(cache_initialized: bool):
            async def _fake_update_queue(self, *_a, **_kw):
                order_recorder("update_queue")
                return cache_initialized

            mocker.patch.object(
                NonDurableQueueConsumer, "update_queue", _fake_update_queue
            )

        return _install

    async def test_writer_active_before_update_queue_runs(
        self,
        redis_enabled,
        lifecycle_patches,
        order_recorder,
        mock_pool_channel,
        recording_update_queue,
    ):
        recording_update_queue(True)

        await NonDurableQueueConsumer.get_instance(
            queue_id="test-queue-id",
            filter_groups=["new"],
            previous_filter_groups=["old"],
        )

        # set_active must precede update_queue — i.e., the writer
        # ContextVar is already bound when update_queue's mutations run.
        # Nothing follows it here: the update re-initialized the cache, so
        # get_instance leaves the storage API alone.
        assert order_recorder.events == [
            "ctor",
            "start",
            "register",
            "set_active",
            "update_queue",
        ]

    async def test_writer_active_before_the_trailing_initialize_runs(
        self,
        redis_enabled,
        lifecycle_patches,
        order_recorder,
        mock_pool_channel,
        recording_update_queue,
    ):
        recording_update_queue(False)

        await NonDurableQueueConsumer.get_instance(
            queue_id="test-queue-id",
            filter_groups=["new"],
            previous_filter_groups=["old"],
        )

        # An update that changed nothing leaves the cache unprimed, so the
        # trailing initialize still runs — and still runs after the bind,
        # which is the b.xbb ordering property on this arm of the path.
        assert order_recorder.events == [
            "ctor",
            "start",
            "register",
            "set_active",
            "update_queue",
            "initialize",
        ]


@pytest.mark.asyncio
class TestGetInstanceInitializesStorageCacheExactlyOnce:
    """
    Issue b.czw regression: the filter-update reconnect path used to fetch
    the same listing from the Storage API twice — once inside
    ``update_queue`` and once again from ``get_instance``'s trailing
    ``initialize`` call, with identical arguments.

    These drive the REAL ``update_queue`` (only the broker rebind is
    mocked out), because the redundancy lived in how ``get_instance`` and
    ``update_queue`` compose. A suite that stubbed ``update_queue`` would
    pin the stub instead: the stub decides whether the cache was primed,
    which is the very thing under test.

    Both arms are needed. Skipping the trailing call whenever
    ``previous_filter_groups`` was set — the shape the ticket first
    suggested — would leave the cache unprimed on the documented reconnect
    where a client re-sends its current filters, since ``update_queue``
    returns early there without touching the cache.
    """

    @pytest.fixture(autouse=True)
    def get_queue_returns_mock(self, mock_queue, mocker):
        mocker.patch.object(RabbitMQBase, "get_queue", return_value=mock_queue)

    @pytest.fixture(autouse=True)
    def no_broker_rebind(self, mocker):
        """
        Stub the only part of the real ``update_queue`` that needs a broker,
        so everything else in it — including its own ``initialize`` call —
        runs for real.
        """
        return mocker.patch.object(RabbitMQBase, "_update_bindings")

    @pytest.fixture
    def mocked_initialize(self, mocker):
        return mocker.patch.object(storage_permissions, "initialize")

    @pytest.fixture
    def previous_filter_groups(self):
        return [filter_group(resource_id=PREVIOUS_RESOURCE_ID)]

    @pytest.fixture
    def changed_filter_groups(self):
        return [filter_group(resource_id=CHANGED_RESOURCE_ID)]

    @pytest.fixture
    def unchanged_filter_groups(self):
        # A separate list object carrying equal content — what a client that
        # re-sends its current filters on reconnect actually produces.
        return [filter_group(resource_id=PREVIOUS_RESOURCE_ID)]

    async def test_initializes_once_when_the_filters_changed(
        self,
        redis_disabled,
        expected_scope,
        mock_pool_channel,
        mocked_initialize,
        previous_filter_groups,
        changed_filter_groups,
    ):
        await NonDurableQueueConsumer.get_instance(
            queue_id="test-queue-id",
            filter_groups=changed_filter_groups,
            previous_filter_groups=previous_filter_groups,
        )

        mocked_initialize.assert_called_once_with(expected_scope, changed_filter_groups)

    async def test_initializes_once_when_the_filters_are_unchanged(
        self,
        redis_disabled,
        expected_scope,
        mock_pool_channel,
        mocked_initialize,
        previous_filter_groups,
        unchanged_filter_groups,
    ):
        await NonDurableQueueConsumer.get_instance(
            queue_id="test-queue-id",
            filter_groups=unchanged_filter_groups,
            previous_filter_groups=previous_filter_groups,
        )

        mocked_initialize.assert_called_once_with(
            expected_scope, unchanged_filter_groups
        )

    async def test_does_not_rebind_when_the_filters_are_unchanged(
        self,
        redis_disabled,
        mock_pool_channel,
        no_broker_rebind,
        previous_filter_groups,
        unchanged_filter_groups,
    ):
        # Pins WHICH branch the arm above took. Its single ``initialize``
        # call looks the same either way — ``update_queue``'s own call
        # carries those very arguments — so only the absent rebind
        # distinguishes the early return from the changed-filters path.
        await NonDurableQueueConsumer.get_instance(
            queue_id="test-queue-id",
            filter_groups=unchanged_filter_groups,
            previous_filter_groups=previous_filter_groups,
        )

        no_broker_rebind.assert_not_called()

    async def test_rebinds_the_queue_when_the_filters_changed(
        self,
        redis_disabled,
        mock_queue,
        mock_pool_channel,
        no_broker_rebind,
        previous_filter_groups,
        changed_filter_groups,
    ):
        # The control arm: collapsing the two calls into one must not have
        # cost the path its rebind, which is the rest of what update_queue
        # is for.
        await NonDurableQueueConsumer.get_instance(
            queue_id="test-queue-id",
            filter_groups=changed_filter_groups,
            previous_filter_groups=previous_filter_groups,
        )

        no_broker_rebind.assert_called_once_with(
            mock_pool_channel,
            mock_queue,
            previous_filter_groups,
            changed_filter_groups,
        )
