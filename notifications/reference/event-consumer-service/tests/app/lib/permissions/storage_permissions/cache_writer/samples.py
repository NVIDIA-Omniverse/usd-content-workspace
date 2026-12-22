# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Scopes, timeouts and drivers shared by the ``CacheWriter`` tests."""

from __future__ import annotations

import asyncio

from app.lib.queue_names import redact_reconnect_token
from app.lib.permissions.storage_permissions import cache_writer as cache_writer_module
from tests.fixtures.cache_scope import CACHE_SCOPE, SECOND_CACHE_SCOPE
from tests.fixtures.reconnect_token import RECONNECT_TOKEN

#: What a writer is really constructed with: the cache scope of a
#: non-durable stream, whose queue name embeds the stream's reconnect
#: token. These writers exist for no other kind of queue, so an id-shaped
#: stand-in here would let every telemetry assertion in these tests pass
#: whether or not the writer redacts anything.
SCOPE = CACHE_SCOPE

#: The same queue as seen by a SECOND principal. Its writer is a peer of
#: ``SCOPE``'s, not a replacement for it.
OTHER_SCOPE = SECOND_CACHE_SCOPE

#: What addresses that scope's storage -- the Redis keys and the registry
#: key (the ContextVar holds the scope itself and the lookup reads this key
#: from it). It carries the raw queue name, so it embeds the reconnect token
#: and is never exported.
SCOPE_KEY = SCOPE.key

#: The redacted reference the writer exports in place of that name. Metric
#: attributes, log lines, and the drainer task name all carry this.
#:
#: It is derived from the TOKEN, not from the name: the same bare
#: ``sha256-<12 hex>`` value the stream's spans carry as ``queue_ref``, which
#: is what lets a metric series join its trace by exact match. Spelling it
#: as ``queue_ref_for_name(NON_DURABLE_QUEUE_NAME)`` would let the writer and
#: the helper agree on a wrapped form and still miss that join.
QUEUE_REF = redact_reconnect_token(RECONNECT_TOKEN)
# The bound on every wait in these tests for the writer to reach a state -- a
# drain finishing, a flush starting, a task ending -- and the drain timeout
# of every stop expected to drain or return at once. It is a hang guard that
# a passing run never waits out, sized far above the multi-second stalls a
# heavily parallel CI runner can impose on a worker rather than near how
# long the step takes, so it never decides whether a test passes.
SHUTDOWN_MARGIN_SEC = 30.0

# The stop timeout for a drain that is meant to time out against a hung
# pipeline: short, because the test waits it out in real time.
HUNG_STOP_TIMEOUT_SEC = 0.05

# A first batch fills to the cap without the debounce clock moving, so a
# writer handed this many Ops holds a full batch and samples a depth of
# exactly the remainder.
OPS_PAST_CAP = 5


async def wait_until(predicate, timeout=SHUTDOWN_MARGIN_SEC, step=0.001):
    """
    Poll ``predicate`` on the event loop until it returns truthy, for a
    wait with no signal the test owns, such as a mock's call count.

    ``predicate`` is checked after every wake, before the deadline, so a
    stall that spans the deadline cannot report a condition that already
    holds as unmet. ``timeout`` is a hang guard, not the oracle; callers
    assert the result, so a condition never reached fails the test.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            return False
        await asyncio.sleep(step)
    return True


def enqueue(w, make_op, count):
    for _ in range(count):
        w.enqueue(make_op())


async def until_flush_in_flight(w, started_flushes):
    """
    Wait until ``w``'s drainer has sampled its depth and handed its batch to
    a pipeline that has not returned.

    Waits on the next start reported to ``started_flushes`` and checks it is
    ``w``'s own in-flight pipeline task, so a start from another writer on
    the same hung pipeline cannot stand in for it. The guard only turns a
    drainer that never flushes into a failure; it never decides a pass.
    """
    pipeline_task = await asyncio.wait_for(
        started_flushes.get(), timeout=SHUTDOWN_MARGIN_SEC
    )
    assert pipeline_task is w._current_pipeline_task
    assert not pipeline_task.done()


def skip_records(caplog):
    return [r for r in caplog.records if r.name == cache_writer_module.__name__]
