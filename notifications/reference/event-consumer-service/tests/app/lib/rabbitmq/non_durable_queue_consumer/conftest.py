# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Fixtures shared by the ``NonDurableQueueConsumer`` test modules in this package."""

import weakref

import pytest
import pytest_asyncio

from app.config import settings as _settings_module
from app.lib.permissions.storage_permissions import storage_permissions
from app.lib.rabbitmq import NonDurableQueueConsumer
from app.lib.rabbitmq import non_durable_queue_consumer as ndq_module
from app.lib.permissions.storage_permissions.cache_scope import CacheScope
from app.lib.rabbitmq.rabbitmq_base import rabbitmq_connector
from tests.app.lib.rabbitmq.non_durable_queue_consumer.rigs import FinalizationWitness
from tests.fixtures.cache_scope import TEST_PRINCIPAL_REF


@pytest_asyncio.fixture(autouse=True)
async def setup(mocker):
    mocker.patch.object(storage_permissions, "initialize")


@pytest.fixture
def expected_scope(mock_queue):
    """
    The cache scope ``get_instance`` derives under the suite's default
    fixtures: the broker queue name the queue fixture reports, paired with
    the redacted reference of the principal the autouse ``mock_principal_id``
    fixture resolves.
    """
    return CacheScope(mock_queue.name, TEST_PRINCIPAL_REF)


@pytest.fixture
def mock_pool_channel(mocker):
    """
    Mock ``rabbitmq_connector.get_channel_direct`` to return a mock
    channel — one direct checkout from the non-durable pool.
    """
    mock_channel = mocker.MagicMock()
    mocker.patch.object(
        rabbitmq_connector,
        "get_channel_direct",
        return_value=mock_channel,
    )
    return mock_channel


@pytest.fixture
def mock_return_channel(mocker):
    """Mock ``rabbitmq_connector.return_channel`` (the pool release)."""
    return mocker.patch.object(
        rabbitmq_connector,
        "return_channel",
    )


@pytest.fixture
def consumer(mock_queue, mock_chan):
    consumer = NonDurableQueueConsumer(mock_queue, "test-queue-id", mock_chan)
    yield consumer
    # Held as a fixture value, this consumer outlives the conftest's
    # post-test garbage collection. Drop the channel so that when it is
    # freed, its ``__del__`` has nothing to release into a later test's loop.
    consumer.channel = None


class _OrderedRecorder:
    """
    Captures the order in which CacheWriter lifecycle hooks fire so the
    test can assert that writer construction + register + ContextVar set
    all complete BEFORE storage_permissions.initialize is awaited.
    """

    def __init__(self):
        self.events: list[str] = []

    def __call__(self, name: str):
        self.events.append(name)


@pytest.fixture
def order_recorder():
    return _OrderedRecorder()


@pytest.fixture
def lifecycle_patches(mocker, order_recorder):
    """
    Patch every CacheWriter-side symbol on the consumer module so we can
    drive lifecycle assertions without spawning a real drainer task.
    Returns a namespace exposing the patched mocks.
    """

    created_writers: list = []

    class _FakeWriter:
        def __init__(self, scope: CacheScope):
            self.scope_key = scope.key
            # The real writer exposes this alongside `scope_key`, and the
            # consumer's drain-failure log lines read it rather than the
            # scope. Derived the same way the real one derives it, so the
            # fake cannot quietly diverge into a shape that hides a leak.
            self.queue_ref = scope.queue_ref
            self.start_called = False
            self.drain_calls: list[float] = []
            created_writers.append(self)
            order_recorder("ctor")

        def start(self) -> None:
            self.start_called = True
            order_recorder("start")

        async def drain_and_stop(self, timeout: float) -> None:
            self.drain_calls.append(timeout)

    cache_writer_cls = mocker.patch.object(
        ndq_module, "CacheWriter", side_effect=_FakeWriter
    )

    register = mocker.patch.object(
        ndq_module,
        "register_writer",
        side_effect=lambda *a, **k: order_recorder("register"),
    )
    unregister = mocker.patch.object(ndq_module, "unregister_writer")
    set_active = mocker.patch.object(
        ndq_module,
        "set_active_queue_id",
        side_effect=lambda qid: (order_recorder("set_active") or "TOKEN"),
    )
    reset_active = mocker.patch.object(ndq_module, "reset_active_queue_id")

    async def fake_initialize(*args, **kwargs):
        order_recorder("initialize")

    initialize = mocker.patch.object(
        storage_permissions, "initialize", side_effect=fake_initialize
    )

    class _Namespace:
        pass

    ns = _Namespace()
    ns.CacheWriter = cache_writer_cls
    ns.register_writer = register
    ns.unregister_writer = unregister
    ns.set_active_queue_id = set_active
    ns.reset_active_queue_id = reset_active
    ns.initialize = initialize
    # Every writer the patched class handed out, in construction order, so
    # a test can assert the registry calls carry the WRITER itself rather
    # than something merely shaped like it.
    ns.created_writers = created_writers
    return ns


@pytest.fixture
def redis_enabled(mocker):
    """Enable the redis path for lifecycle tests."""
    mocker.patch.object(_settings_module.settings, "redis_enabled", True)


@pytest.fixture
def redis_disabled(mocker):
    mocker.patch.object(_settings_module.settings, "redis_enabled", False)


@pytest.fixture
def built_consumers(mocker):
    """Weak references to every ``FinalizationWitness`` this test builds."""
    built: list[weakref.ref] = []
    mocker.patch.object(FinalizationWitness, "built", built)
    return built
