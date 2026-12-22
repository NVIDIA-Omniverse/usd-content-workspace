# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Fixtures shared by the tests of ``CacheWriter``, the per-scope auth-cache
write-through batcher, in this package.

The tests stay deterministic under ``pytest-xdist`` and
``pytest-random-order``, including on a heavily parallel CI runner that
can stall a worker for seconds at a time. A test passes or fails on what
the writer does, never on how much wall-clock time a step took:

* ``fake_clock`` patches ``time.monotonic`` inside the cache_writer
  module, so the test drives the deadline the drainer checks between
  Ops. Held still, it keeps a full batch from being cut short. Advancing
  it does not end a debounce wait already in progress: that wait is a
  loop timer and ends on the loop's real clock after
  ``_DEBOUNCE_SECONDS``. A flush that follows a debounce is therefore
  waited for, never assumed from the advance.
* Every wait for the writer to reach a state waits on a signal the test
  owns: a started pipeline's task, which the execute stand-ins report to
  ``started_flushes``; the drainer or stop task itself; or an Event a
  stand-in sets. A mock's call count, which has no such signal, is polled
  with ``wait_until``.
* Each such wait is bounded by ``SHUTDOWN_MARGIN_SEC``, a hang guard that
  a passing run never waits out and never what a test asserts.
* Yields to the drainer use ``asyncio.sleep(0)``, never real-clock sleeps
  timed against the 50 ms debounce.

Pipelines are mocked via ``AsyncMock`` and patched onto
``notification_common.redis.redis_client.redis_client``.
"""

from __future__ import annotations

import asyncio

import pytest
import pytest_asyncio
from notification_common.redis import redis_client as redis_client_module

from app.config import settings as _settings_module
from app.lib.observability.cache_writer_metrics import CacheWriterMetrics
from app.lib.permissions.storage_permissions import cache_writer as cache_writer_module
from app.lib.permissions.storage_permissions import cache_writer_registry
from app.lib.permissions.storage_permissions.cache_writer import CacheWriter
from tests.app.lib.permissions.storage_permissions.cache_writer.samples import (
    SCOPE,
    SHUTDOWN_MARGIN_SEC,
)


@pytest.fixture
def fake_clock(mocker):
    """
    Substitute the ``time`` module reference inside the cache_writer
    module so the debounce deadline is driven by the test rather than
    the wall clock — without affecting the asyncio loop's monotonic
    clock (which would deadlock ``await asyncio.sleep`` and similar).

    The drainer checks this deadline between Ops, so a clock held still
    keeps a full batch from being cut short. Advancing it does NOT end a
    debounce wait already in progress: the drainer waits for its next Op
    on a loop timer, which fires on the loop's real clock after
    ``_DEBOUNCE_SECONDS``. A test that needs the flush that follows a
    debounce waits for it rather than assuming it from the advance.

    Returns a tiny driver: ``clock.now`` reads, ``clock.advance(s)``
    moves forward by ``s`` seconds.
    """

    class _Clock:
        def __init__(self):
            self.now = 1000.0

        def advance(self, seconds):
            self.now += seconds

    clock = _Clock()

    class _FakeTimeModule:
        @staticmethod
        def monotonic():
            return clock.now

    mocker.patch.object(cache_writer_module, "time", _FakeTimeModule)
    return clock


@pytest.fixture
def mock_pipeline(mocker):
    """A fresh pipeline mock per test, with execute as an AsyncMock."""
    pipeline = mocker.MagicMock(name="pipeline")
    pipeline.execute = mocker.AsyncMock(name="pipeline.execute")
    return pipeline


@pytest.fixture
def started_flushes():
    """
    Where the execute stand-ins report each flush they start: each puts its
    own task here as its first statement, and ``until_flush_in_flight``
    takes the oldest one per call. A start left over at the end of a test is
    discarded with the fixture, but one left before a later wait in the same
    test is what that wait takes, so its identity check fails.
    """
    return asyncio.Queue()


@pytest.fixture
def mock_redis_client(mocker, mock_pipeline):
    client = mocker.MagicMock(name="redis_client")
    client.pipeline = mocker.MagicMock(return_value=mock_pipeline)
    mocker.patch.object(redis_client_module, "redis_client", client)
    return client


@pytest.fixture
def make_op(mocker):
    """
    Op factory. The Op type is a presumed Epic 1 contract not yet
    implemented; tests stub it as a Mock with an ``apply_to`` method.
    """

    def _factory(name="op"):
        op = mocker.Mock(name=name)
        op.apply_to = mocker.Mock(name=f"{name}.apply_to")
        return op

    return _factory


@pytest.fixture
def metrics(mocker):
    """
    Replace the singleton on the cache_writer and cache_writer_registry
    modules so metric calls can be asserted without touching OTel.

    Specced on ``CacheWriterMetrics``, so a call to a recorder that does not
    exist, or in a shape its signature rejects, fails the test instead of
    being recorded.
    """
    fake = mocker.create_autospec(CacheWriterMetrics, instance=True)
    mocker.patch.object(cache_writer_module, "cache_writer_metrics", fake)
    mocker.patch.object(cache_writer_registry, "cache_writer_metrics", fake)
    return fake


@pytest.fixture
def small_buffer(mocker):
    """Override the buffer cap on settings for overflow tests."""
    mocker.patch.object(_settings_module.settings, "cache_writer_buffer_cap", 2)


@pytest_asyncio.fixture
async def writer(mock_redis_client, fake_clock, metrics):
    """
    A started writer with a clean shutdown via drain_and_stop().
    """
    w = CacheWriter(SCOPE)
    w.start()
    try:
        yield w
    finally:
        await w.drain_and_stop(timeout=SHUTDOWN_MARGIN_SEC)


@pytest.fixture
def hung_pipeline(mock_pipeline, mocker, started_flushes):
    """
    A Redis that hangs: every pipeline ``execute`` reports its start to
    ``started_flushes`` and then waits until the returned Event is set, so
    a flush stays in flight until it is cancelled. A cancelled ``execute``
    unwinds at once.
    """
    release = asyncio.Event()

    async def _execute():
        started_flushes.put_nowait(asyncio.current_task())
        await release.wait()

    mock_pipeline.execute = mocker.AsyncMock(side_effect=_execute)
    return release


@pytest.fixture
def crashing_pipeline(mock_redis_client):
    """
    Make the drainer crash once it has sampled its depth.

    ``pipeline()`` is called outside ``_flush``'s error handling, so its
    error is not a logged Redis failure: it ends the drainer, leaving the
    batch it took and the buffer behind it unwritten.
    """
    mock_redis_client.pipeline.side_effect = RuntimeError("drainer defect")
