# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The pool isolation tests' prefetch and sizing constants and their pool rigs;
pytest does not collect this module.
"""

from unittest.mock import AsyncMock

from tests.app.lib.rabbitmq.mock_messages import MockMessage

# The three prefetch values this package distinguishes between. They are
# deliberately distinct so an assertion about one is unambiguous: a channel
# carrying DURABLE_PREFETCH or DLQ_BROWSE_PREFETCH cannot have got there via
# pool initialization, which always applies POOL_INIT_PREFETCH. After Epic 3's
# flip the three values are 15 (pool init), 20 (durable) and 10 (DLQ browse) --
# still pairwise distinct, so every _channels_carrying(...) / prefetch_calls
# (...) assertion keeps its meaning and the constants guard
# (test_named_prefetch_constants_match_the_landed_settings) keeps its point.
# The margin is now narrow, though: 15 / 20 / 10 sit within a factor of two of
# each other, where it used to be 500 against 20 and 10, so a future
# prefetch-tuning change is materially more likely to collide them -- which is
# precisely what that guard exists to catch.
DURABLE_PREFETCH = 20  # settings.durable_consumer_prefetch_count
DLQ_BROWSE_PREFETCH = 10  # settings.dead_letter_browse_prefetch_count
POOL_INIT_PREFETCH = 15  # common_settings.rabbitmq_channel_prefetch_count

# Both pools are shrunk to these limits so "take every channel slot the pool is
# sized for" is a handful of checkouts rather than 100.
NON_DURABLE_POOL_SIZE = 4
NON_DURABLE_MIN_SIZE = 1
DURABLE_POOL_SIZE = 4
DURABLE_MIN_SIZE = 0

# The non-durable pool's SOFT THRESHOLD (packing product): NON_DURABLE_POOL_SIZE
# 4 channels x the shipped rabbitmq_channel_client_limit of 8 = 32 stream slots.
# The pool packs up to this density before entering the SR-1.5 overflow band.
NON_DURABLE_SOFT_THRESHOLD = 32

# The non-durable client limit used to prove isolation at a packing density
# deliberately DIFFERENT from both 1 and the shipped 8, so
# test_isolation_holds_when_the_non_durable_client_limit_is_above_one proves the
# property at an arbitrary shared density rather than only at whatever ships.
NON_DEFAULT_CLIENT_LIMIT = 3

# A memory-safe stream cap deliberately set ABOVE the non-durable pool's soft
# threshold (NON_DURABLE_POOL_SIZE x the shipped client_limit of 8 = 32), so the
# gap between the two IS the overflow band. A pod driven to this number has
# packed two streams past the threshold and is at the hard bound, which is the
# one tier that refuses a pinned stream. Used by the single test that opts out
# of the root autouse non_binding_stream_memory_cap fixture.
BINDING_STREAM_CAP = 34

# The fixed message set a delivering fake queue feeds a durable consumer, used
# by the AC-8 delivery arm. Distinct, deterministic bodies with a monotonic
# ``seq`` so the delivered EventMessage sequence is identical between a baseline
# run and a run under packed non-durable load -- which is exactly the
# "byte-for-byte unaffected" claim the arm compares. The delivery tags the fake
# stamps (1..N) flow through AckTracker.track into each yielded
# EventMessage.delivery_tag, so the comparison covers tags as well as bodies.
_DELIVERED_BODIES = [
    b'{"event_type": "e1", "seq": 1}',
    b'{"event_type": "e1", "seq": 2}',
    b'{"event_type": "e2", "seq": 3}',
]
DELIVERED_MESSAGE_COUNT = len(_DELIVERED_BODIES)

# A hard ceiling on any durable drain in this package so a mis-wired fake fails
# fast at ``messages_queue.get()`` instead of hanging the suite.
DURABLE_DRAIN_TIMEOUT_S = 5


def make_delivering_queue():
    """
    Build a fake queue whose ``consume(callback)`` feeds ``_DELIVERED_BODIES``.

    Mirrors the ``mock_queue`` idiom in ``tests/app/lib/rabbitmq/conftest.py``:
    ``consume`` invokes the production callback once per body -- populating the
    consumer's internal ``asyncio.Queue`` -- and returns a consumer tag. The
    other queue methods the durable CRUD paths reach (``bind`` / ``unbind`` /
    ``delete`` / ``cancel``) are the ``AsyncMock`` attributes ``AsyncMock()``
    supplies for free, so a ``create_queue`` / ``update_queue`` /
    ``delete_queue`` runs to completion against it.
    """
    queue = AsyncMock()
    queue.name = "durable-queue-under-test"

    async def _consume(callback, **_kwargs):
        for index, body in enumerate(_DELIVERED_BODIES):
            await callback(MockMessage(body, delivery_tag=index + 1))
        return "consumer-tag"

    queue.consume = _consume
    return queue


def only_durable_channel(connector):
    """
    The single channel the durable pool has opened.

    Reaches into ``_all_channels`` because channel *ownership* is not
    observable through any public surface -- ``pool_stats()`` reports counts,
    not identities -- and identity is the whole property under test. The
    durable pool starts at zero channels (``min_size`` 0, and the autouse
    ``no_op_dead_letter_topology`` in ``tests/app/lib/rabbitmq/conftest.py``
    stubs the connect-time DLQ declare), so exactly one channel exists once a
    single checkout has been taken.
    """
    channels = list(connector._durable_channel_pool._all_channels)
    assert len(channels) == 1, (
        f"expected the durable pool to own exactly 1 channel, found "
        f"{len(channels)} -- a count of 0 means the durable path checked out "
        f"of the non-durable pool"
    )
    return channels[0]


async def fill_non_durable_to_the_soft_threshold(connector):
    """
    Check out non-durable clients until the pool sits at its SOFT THRESHOLD.

    ``max_client_capacity`` is the packing product (``pool_size`` x
    ``channel_client_limit``), and on an overflow-enabled pool that number is a
    packing target rather than a wall. Filling to it opens every channel the
    pool is allowed to open and loads each one to ``client_limit``, which is
    the state every isolation assertion in this package wants: the non-durable
    pool has handed out every channel it owns, so anything a durable path
    borrowed from the wrong pool would have to show up here.

    Sizes the fill off the pool's own remaining headroom -- reported by the
    public ``pool_stats()``, which covers the non-durable pool alone -- rather
    than off its nominal maximum, so a test that already holds a non-durable
    checkout takes only the rest.

    This does NOT leave the pool unable to serve another checkout. With the
    SR-1.5 overflow band enabled (``rabbitmq_channel_overflow_enabled``, which
    ships True and which the non-durable pool takes no override of), the next
    checkout packs onto the least-loaded open channel and returns immediately
    -- see ``test_a_checkout_past_the_soft_threshold_packs_onto_an_open_channel``.
    Only the DURABLE pool, whose ``DurableChannelPoolConfig`` hard-overrides
    overflow to off, still blocks for ``rabbitmq_channel_wait_ms`` and then
    raises once it is full; that is what ``_drain_durable`` in
    ``test_pool_isolation.py`` produces.

    :returns: The list of channels handed out, one entry per checkout, so a
        shared channel appears once per client using it.
    """
    stats = connector.pool_stats()
    remaining = stats["max_client_capacity"] - stats["total_client_count"]
    return [await connector.get_channel_direct() for _ in range(remaining)]


def prefetch_calls(channel, prefetch_count):
    """Every ``set_qos`` call on ``channel`` carrying ``prefetch_count``."""
    return [
        call
        for call in channel.set_qos.call_args_list
        if call.kwargs.get("prefetch_count") == prefetch_count
    ]
