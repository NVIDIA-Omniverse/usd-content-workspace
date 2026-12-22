# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The capacity guard tests' pool-sizing table, pool states, shed band and
helpers; pytest does not collect this module.
"""

import pytest

from notification_common.rabbitmq.rabbitmq_connector import (
    RabbitMQConnector,
)

NON_DURABLE = RabbitMQConnector.NON_DURABLE_POOL_NAME
DURABLE = RabbitMQConnector.DURABLE_POOL_NAME

# Admission is keyed to STREAMS (clients), not channels: the guard compares one
# pool's ``total_client_count`` against that same pool's ``max_client_capacity``.
# The constants below are therefore stream counts unless named otherwise, and
# each equals ``max_pool_size * channel_client_limit`` for the sizing its name
# gives -- the same derivation ``ChannelPool.pool_stats()`` makes.
MAX_STREAMS_AT_LIMIT_1 = 100
MAX_STREAMS_AT_LIMIT_8 = 800
MAX_STREAMS_AT_LIMIT_16 = 1600

# The durable pool sized to 2 clients per channel, used where the two pools must
# be told apart by capacity as well as by usage.
DURABLE_MAX_STREAMS_AT_LIMIT_2 = 200
DURABLE_STREAMS_BELOW_CAPACITY = 150

# The factory's default ``max_pool_size``, in CHANNELS. It appears only in
# scenarios that deliberately set channel counts at odds with stream counts;
# no verdict in this package is derived from a channel number.
MAX_POOL_SIZE = 100
FEW_CHANNELS_IN_USE = 5

# A stream count comfortably below capacity at every packed sizing this package
# tests, used for the "all channels checked out, streams still free" case.
SPARSELY_PACKED_STREAMS = 150

# A memory-safe stream cap well below the limit-8 pool's 800-stream capacity, so
# a rejection at this number cannot be explained by the pool bound.
#
# It lives here with the shared constants rather than with the cap tests in
# ``test_memory_safe_stream_cap.py`` because, from Epic 7 Task 2 on, the cap is
# the ONLY bound that refuses a pinned non-durable stream (SDD SR-3.1 as
# amended): any test anywhere in this package that needs a genuine non-durable
# refusal has to drive one through a cap, not through the pool's own stream
# capacity.
BINDING_STREAM_CAP = 50

# Lifecycle states in which a pool cannot serve, whichever pool holds them.
UNUSABLE_POOL_STATES = ["missing-entry", "not-initialized", "closed"]

SURFACES = [
    pytest.param(False, id="non-durable-surface"),
    pytest.param(True, id="durable-surface"),
]


def with_pool_state(stats, pool_name, state):
    """
    Put one pool of a ``pool_stats_by_pool()`` mapping into an unusable state.

    :param stats: The mapping to modify; the factory hands out a fresh deep
        copy per call, so mutating it in place cannot leak across tests.
    :param pool_name: The pool to break.
    :param state: One of ``UNUSABLE_POOL_STATES``.
    :returns: The same mapping.
    """
    if state == "missing-entry":
        stats.pop(pool_name)
    elif state == "not-initialized":
        stats[pool_name]["initialized"] = False
    elif state == "closed":
        stats[pool_name]["closed"] = True
    else:
        raise ValueError(f"unknown pool state: {state}")

    return stats


# The hard bound of the shed-tier scenario. Above the limit-8 pool's 800-stream
# packing product, so the overflow band it tops is real rather than inverted.
SHED_BAND_STREAM_CAP = 1000

# The shed line inside that band: 100 streams above the soft threshold and 100
# below the cap, so neither outer tier can account for a refusal here.
SHED_THRESHOLD_IN_BAND = 900


def verdicts_by_stream_class(guard):
    """
    Return ``(re_routable_verdict, pinned_verdict)`` for the current stats.

    Both calls read the same ``pool_stats_by_pool()`` return value and differ
    in exactly one argument, so a pair whose halves disagree can only be the
    caller's stream class talking -- and a pair whose halves agree is a
    class-blind bound. That contrast is the property every class that calls
    this is about, which is why the two verdicts are compared as a tuple
    rather than asserted one per test.

    :param guard: The ``CapacityGuard`` under test.
    :returns: ``(has_capacity(re_routable=True), has_capacity())`` -- the
        second call passing no class argument on purpose, so the pinned half
        of every pair also exercises the parameter's default.
    """
    return (guard.has_capacity(re_routable=True), guard.has_capacity())
