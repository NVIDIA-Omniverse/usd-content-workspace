# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Rigs and constants shared by the ``NonDurableQueueConsumer`` test modules."""

import asyncio
import gc
import weakref

from app.lib.rabbitmq import NonDurableQueueConsumer

# Fixed resource ids for the exactly-once suite in
# ``test_get_instance_lifecycle.py`` and the filter-update tests that reuse
# them. ``filter_group()`` randomizes the resource id when it is not given
# one, so a "the client re-sent the filters it already had" pair has to name
# it to really be equal.
PREVIOUS_RESOURCE_ID = "/proj/assets/before/"
CHANGED_RESOURCE_ID = "/proj/assets/after/"


# --------------------------------------------------------------------------
# Rigs for the suites pinning that get_instance failures release the pool
# checkout exactly once (issue b.83d), in ``test_get_instance_error_path.py``
# and ``test_get_instance_cancellation.py``.
#
# A consumer ``get_instance`` built and then dropped on a failure is freed as
# soon as the last reference to that failure goes, and with the loop running
# its ``__del__`` schedules ``cleanup_channel()`` as a task at that moment.
# The task's release has not run yet when the call returns, so a count read
# straight after the failure misses it. Every release count on these paths
# therefore lets the loop turn first.
# --------------------------------------------------------------------------

# Event-loop turns ``finalize_dropped_consumers`` yields. One turn runs a
# release that a finalizer scheduled; the rest are margin for a release that
# was already waiting on something the test has just unblocked.
_FINALIZER_TURNS = 5

# The longest a test waits for ``get_instance`` to reach the step it cancels
# at, so a change that never reaches that step fails instead of hanging.
STEP_TIMEOUT_SECONDS = 5


async def finalize_dropped_consumers() -> None:
    """
    Let the releases that dropped consumers' finalizers scheduled run.

    A dropped consumer is freed by reference counting once the test holds
    nothing that reaches it, and its ``__del__`` schedules
    ``cleanup_channel()`` then, but the release in that task runs only when
    the loop next turns. The turns here let it run before the caller counts.
    The caller must first drop every reference to the failure's exception:
    no ``pytest.raises(...) as``, and no log record that kept it. Its
    traceback keeps ``get_instance``'s frame, and through it the consumer,
    alive. A cancelled ``Task`` the test still holds does not: awaiting it
    hands the stored ``CancelledError`` to the awaiter, and the ``Task``
    keeps no reference to it afterwards.

    The ``gc.collect()`` only guards against a consumer caught in a
    reference cycle, which reference counting alone would not free; the
    paths tested here do not need it.
    """
    gc.collect()
    for _ in range(_FINALIZER_TURNS):
        await asyncio.sleep(0)


class FinalizationWitness(NonDurableQueueConsumer):
    """
    A consumer that records a weak reference to itself when it is built.

    ``get_instance`` builds ``cls``, so calling it on this class lets a test
    confirm the consumer it built was freed before the test reads a release
    count that depends on ``__del__`` having run. ``built`` is replaced per
    test by the ``built_consumers`` fixture.
    """

    built: list[weakref.ref] = []

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        type(self).built.append(weakref.ref(self))


def blocking_step(pending: asyncio.Event):
    """
    An async stand-in that sets ``pending`` and then never returns, holding
    ``get_instance`` at that step until the test cancels it.
    """

    async def _block(*_args, **_kwargs):
        pending.set()
        await asyncio.Event().wait()

    return _block
