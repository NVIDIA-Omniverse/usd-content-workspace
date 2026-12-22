# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Binding scaffolding for the write-through skip tests.

``writer_for_op()`` finds a writer through two pieces of process-global
state -- the ``_active_queue_id_var`` ContextVar and the module-level writer
registry -- and it counts a skip through a third, the
``cache_writer_metrics`` singleton. The fixtures below put each of those in
a known state and restore it afterwards, so a test can drive the REAL
``writer_for_op()`` without depending on what an earlier test left behind.
The two one-time WARNING flags -- the unbound skip's, and the one a writer
stop spends when its drain times out with Ops still held -- are
process-global too, and each has a fixture that resets it for the test.

The ``bound_registered`` state is left to each test module: the writer it
registers differs per module (a real ``CacheWriter`` where the writer itself
is under test, a recording fake where only the Ops it receives matter).
"""

import pytest

from app.config import settings as _settings_module
from app.lib.permissions.storage_permissions import cache_writer as cache_writer_module
from app.lib.permissions.storage_permissions import cache_writer_registry
from tests.fixtures.cache_scope import CACHE_SCOPE


@pytest.fixture
def isolated_registry(mocker):
    """
    Empty the module-level writer registry for the test and restore its
    prior contents afterwards. Returns the (now empty) registry itself.
    """
    mocker.patch.dict(cache_writer_registry._writer_registry, clear=True)
    return cache_writer_registry._writer_registry


@pytest.fixture
def unwarned(mocker):
    """
    Start the test as if no ``unbound`` skip had logged its one-time
    WARNING yet. The flag is process-global, so any earlier test in this
    worker that hit an unbound skip would otherwise have spent it.
    """
    mocker.patch.object(cache_writer_registry, "_unbound_skip_warned", False)


@pytest.fixture
def abandoned_unwarned(mocker):
    """
    Start the test as if no writer stop had logged its one-time abandoned-Ops
    WARNING yet. The flag is process-global, and any earlier test in this
    worker whose writer stop timed out with Ops still held would otherwise
    have spent it.
    """
    mocker.patch.object(cache_writer_module, "_abandoned_warned", False)


@pytest.fixture
def skip_metrics(mocker):
    """
    Replace the metrics singleton that ``writer_for_op()`` counts skips
    through, on the cache_writer and cache_writer_registry modules both, so
    ``record_skip`` calls can be asserted without OTel.
    """
    fake = mocker.MagicMock(name="cache_writer_metrics")
    mocker.patch.object(cache_writer_module, "cache_writer_metrics", fake)
    mocker.patch.object(cache_writer_registry, "cache_writer_metrics", fake)
    return fake


@pytest.fixture
def redis_enabled(mocker):
    mocker.patch.object(_settings_module.settings, "redis_enabled", True)


@pytest.fixture
def redis_disabled(mocker):
    mocker.patch.object(_settings_module.settings, "redis_enabled", False)


@pytest.fixture
def unbound():
    """
    Bind NOTHING in this context, explicitly: set the ContextVar to its
    ``None`` default and restore whatever was there afterwards, so the
    ``unbound`` state does not depend on what an earlier test left behind.
    """
    token = cache_writer_registry._active_queue_id_var.set(None)
    try:
        yield
    finally:
        cache_writer_registry._active_queue_id_var.reset(token)


@pytest.fixture
def bound_unregistered(isolated_registry):
    """Bind ``CACHE_SCOPE`` with no writer registered for it."""
    token = cache_writer_registry.set_active_queue_id(CACHE_SCOPE)
    try:
        yield
    finally:
        cache_writer_registry.reset_active_queue_id(token)


@pytest.fixture
def binding(request):
    """
    One of the binding fixtures (``unbound``, ``bound_unregistered``, or a
    module's own ``bound_registered``), named by an indirect parameter.

    Resolved here, during fixture setup, rather than inside an async test
    body: a ContextVar token set from within the test's task cannot be reset
    by the fixture's teardown, which runs in a different context.
    """
    return request.getfixturevalue(request.param)
