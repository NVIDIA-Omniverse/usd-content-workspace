# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Durable consumer behavior under packed non-durable load (AC-8 under packing).

Task 4 (t3.tj2.xn.ax.mh) EXTENDED the pool isolation tests in
``test_pool_isolation.py`` with the AC-8-under-packing coverage that only
becomes testable at ``client_limit > 1``. That extension is
``TestDurablePathUnderPackedNonDurableLoad``: it proves durable prefetch
(byte-for-byte), durable delivery, and durable queue CRUD are all unaffected
while the non-durable pool is genuinely PACKED (several borrowers per channel,
loaded to the shipped client_limit of 8 and into the SR-1.5 overflow band),
including one arm that runs both paths CONCURRENTLY via ``asyncio.gather``.

Like the isolation tests, it runs two REAL ``ChannelPool`` instances over the
package's ``mock_conn`` override, which hands out a fresh channel per call.
"""

import asyncio
from collections import Counter

import pytest
import pytest_asyncio
from notification_common.config.common_settings import common_settings

from app.lib.rabbitmq.durable_queue_consumer import DurableQueueConsumer
from tests.fixtures.mock_filter_group import filter_group
from tests.app.lib.rabbitmq.durable_pool_isolation.rigs import (
    DELIVERED_MESSAGE_COUNT,
    DURABLE_DRAIN_TIMEOUT_S,
    DURABLE_PREFETCH,
    NON_DURABLE_SOFT_THRESHOLD,
    fill_non_durable_to_the_soft_threshold,
    only_durable_channel,
    prefetch_calls,
)

# --- AC-8 under packing (t3.tj2.xn.ax.mh) --------------------------------
#
# Everything below extends the isolation coverage of ``test_pool_isolation.py``
# to AC-8's full form:
# "Durable-consumer behavior (prefetch, delivery, queue CRUD) is byte-for-byte
# unaffected by non-durable load in tests exercising both paths concurrently."
# Epic 1 deferred it here because it only becomes testable at client_limit > 1,
# which the packing flip now ships (8). The helpers and fixture here drive the
# non-durable pool into a genuinely PACKED state -- several borrowers per
# channel, each open channel loaded to the shipped client_limit, and a couple
# of checkouts into the SR-1.5 overflow band -- and then prove the durable path
# behaves identically to the way it does against an empty non-durable pool.


def _durable_channels(connector):
    """The channels the durable pool currently owns, as a list."""
    return list(connector._durable_channel_pool._all_channels)


async def _drain_durable_consume(connector, queue_id):
    """
    Drive ``DurableQueueConsumer.consume_with_acks`` to completion, once.

    Iterates exactly ``DELIVERED_MESSAGE_COUNT`` events -- everything the
    delivering fake queue feeds -- then closes the generator so its pool
    checkout is released. Each ``__anext__`` is wrapped in ``asyncio.wait_for``
    so a mis-wired fake fails fast at ``messages_queue.get()`` rather than
    hanging.

    :returns: The delivered sequence as ``(message dict, delivery_tag)`` tuples,
        the observable shape ``EventMessage`` carries (it defines no ``__eq__``,
        so the two fields the durable path actually sets are compared directly).
    """
    generator, _ack_tracker = await DurableQueueConsumer.consume_with_acks(queue_id)
    delivered = []
    try:
        for _unused_event in range(DELIVERED_MESSAGE_COUNT):
            message = await asyncio.wait_for(
                anext(generator), timeout=DURABLE_DRAIN_TIMEOUT_S
            )
            delivered.append((message.message, message.delivery_tag))
    finally:
        await generator.aclose()
    return delivered


def _assert_non_durable_is_packed(connector, drained):
    """
    Fail unless the non-durable pool is genuinely packed, not merely busy.

    Three independent signals, so removing the packing setup in a scratch edit
    turns this red: a channel handed to more than one borrower, the pool at or
    past its soft threshold, and at least one open channel loaded to the shipped
    client_limit (8). Together they rule out the client_limit-1 configuration in
    which AC-8's inheritance risk cannot even arise.
    """
    per_channel = Counter(drained)
    assert len(drained) > len(set(drained))
    assert connector.pool_stats()["total_client_count"] >= NON_DURABLE_SOFT_THRESHOLD
    assert max(per_channel.values()) >= common_settings.rabbitmq_channel_client_limit


@pytest_asyncio.fixture
async def packed_non_durable_pool(connected_connector):
    """
    Pack the non-durable pool to its soft threshold and a little past it.

    Fills every channel the pool is sized for to the shipped ``client_limit``
    (that is ``NON_DURABLE_SOFT_THRESHOLD`` = 32 stream slots across
    ``NON_DURABLE_POOL_SIZE`` = 4 channels), then takes two more checkouts so
    the pool sits inside the SR-1.5 overflow band rather than merely at its
    edge. Asserts the packing held before yielding, so any test that depends on
    this fixture starts from a provably packed pool.

    :returns: The list of channels handed out, one entry per borrower, so a
        shared channel appears once per client using it.
    """
    drained = await fill_non_durable_to_the_soft_threshold(connected_connector)
    # Two checkouts past the soft threshold: each packs onto the least-loaded
    # open channel (the overflow tier), so the pool is provably in the band.
    drained.append(await connected_connector.get_channel_direct())
    drained.append(await connected_connector.get_channel_direct())

    _assert_non_durable_is_packed(connected_connector, drained)
    return drained


class TestDurablePathUnderPackedNonDurableLoad:
    """
    AC-8 under packing: durable behavior is unaffected by packed non-durable load.

    Every arm here drives the REAL durable consume / CRUD paths through the two
    real pools of ``connected_connector`` while the non-durable pool is packed
    to (and past) its soft threshold, and asserts the durable side behaves
    exactly as it does against an empty non-durable pool. The three AC-8 clauses
    -- prefetch, delivery and queue CRUD -- get one arm each, plus a concurrency
    arm that runs a durable operation and the non-durable pack together.
    """

    @pytest.mark.asyncio
    async def test_durable_prefetch_is_byte_for_byte_unaffected_by_packed_load(
        self, connected_connector
    ):
        """
        AC-8 clause "prefetch ... byte-for-byte unaffected".

        Differential, not a spot check: capture the durable consumer's whole
        ``set_qos`` call list on a checkout taken against an EMPTY non-durable
        pool, then pack the non-durable pool and capture the same list on a
        fresh durable checkout. The two must be equal call-for-call. Because the
        durable pool has ``client_limit`` 1 and ``min_size`` 0, each checkout
        opens its own channel, so the two lists come off two distinct channels
        and the equality is a genuine before/after comparison.
        """
        baseline_gen, _ = await DurableQueueConsumer.consume_with_acks("q-baseline")
        baseline_channel = only_durable_channel(connected_connector)
        baseline_qos = list(baseline_channel.set_qos.call_args_list)

        drained = await fill_non_durable_to_the_soft_threshold(connected_connector)
        _assert_non_durable_is_packed(connected_connector, drained)

        under_load_gen, _ = await DurableQueueConsumer.consume_with_acks("q-under-load")
        under_load_channel = next(
            channel
            for channel in _durable_channels(connected_connector)
            if channel is not baseline_channel
        )
        under_load_qos = list(under_load_channel.set_qos.call_args_list)

        # Non-vacuity: the durable prefetch really was applied on the under-load
        # channel, so an equal-lists pass cannot be two empty lists.
        assert prefetch_calls(under_load_channel, DURABLE_PREFETCH)

        assert under_load_qos == baseline_qos

        await baseline_gen.aclose()
        await under_load_gen.aclose()

    @pytest.mark.asyncio
    async def test_durable_delivery_sequence_is_identical_under_packed_load(
        self, connected_connector
    ):
        """
        AC-8 clause "delivery ... byte-for-byte unaffected".

        Drive a durable consume to completion against an empty non-durable pool,
        then again with the non-durable pool packed, and assert the delivered
        ``(message, delivery_tag)`` sequence is identical. The drain is bounded
        by ``asyncio.wait_for`` so a mis-wired fake fails fast rather than
        hanging at ``messages_queue.get()``.
        """
        baseline = await _drain_durable_consume(connected_connector, "q-baseline")

        drained = await fill_non_durable_to_the_soft_threshold(connected_connector)
        _assert_non_durable_is_packed(connected_connector, drained)

        under_load = await _drain_durable_consume(connected_connector, "q-under-load")

        # Non-vacuity: the run really delivered the full message set, so an
        # equal-sequences pass cannot be two empty lists.
        assert len(under_load) == DELIVERED_MESSAGE_COUNT
        assert under_load == baseline

    @pytest.mark.asyncio
    async def test_queue_crud_succeeds_from_the_durable_pool_under_packed_load(
        self, connected_connector, packed_non_durable_pool
    ):
        """
        AC-8 clause "queue CRUD ... byte-for-byte unaffected".

        ``create_queue`` / ``update_queue`` / ``delete_queue`` each run while the
        non-durable pool is packed, and each must (a) complete without raising,
        (b) draw its channel from the DURABLE pool, and (c) leave the non-durable
        pool's stream count untouched -- a durable operation must never consume a
        non-durable admission slot. The non-durable count is captured before the
        operations and re-checked after each one.

        The update runs with the management API switch at its default, off, so
        it diffs the client's record of the filters and reads nothing over
        HTTP; with the switch on its channel comes from the same durable-pool
        checkout.
        """
        non_durable_streams_before = connected_connector.pool_stats()[
            "total_client_count"
        ]
        groups = [filter_group()]
        new_groups = [filter_group()]

        queue_id, created = await DurableQueueConsumer.create_queue(groups)
        assert created is True
        assert queue_id
        assert _durable_channels(connected_connector)
        assert (
            connected_connector.pool_stats()["total_client_count"]
            == non_durable_streams_before
        )

        await DurableQueueConsumer.update_queue(
            queue_id, new_groups, current_filter_groups=groups
        )
        assert _durable_channels(connected_connector)
        assert (
            connected_connector.pool_stats()["total_client_count"]
            == non_durable_streams_before
        )

        await DurableQueueConsumer.delete_queue(queue_id)
        assert _durable_channels(connected_connector)
        assert (
            connected_connector.pool_stats()["total_client_count"]
            == non_durable_streams_before
        )

    @pytest.mark.asyncio
    async def test_durable_create_and_non_durable_pack_run_concurrently(
        self, connected_connector
    ):
        """
        AC-8 clause "in tests exercising both paths concurrently".

        Run a durable ``create_queue`` and the non-durable pack together under a
        single ``asyncio.gather`` rather than one after the other, and assert
        BOTH sides landed: the durable create returned a fresh queue id, and the
        non-durable pool ended up genuinely packed. Asserting both is what keeps
        neither side from being a silent no-op.
        """
        (queue_id, created), drained = await asyncio.gather(
            DurableQueueConsumer.create_queue([filter_group()]),
            fill_non_durable_to_the_soft_threshold(connected_connector),
        )

        assert created is True
        assert queue_id
        assert _durable_channels(connected_connector)
        _assert_non_durable_is_packed(connected_connector, drained)
