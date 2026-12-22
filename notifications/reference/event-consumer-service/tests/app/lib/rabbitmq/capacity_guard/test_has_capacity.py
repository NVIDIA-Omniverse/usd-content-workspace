# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import logging

import pytest

from app.lib.rabbitmq.capacity_guard import logger as capacity_guard_logger
from tests.app.lib.rabbitmq.capacity_guard.samples import (
    BINDING_STREAM_CAP,
    DURABLE,
    DURABLE_MAX_STREAMS_AT_LIMIT_2,
    DURABLE_STREAMS_BELOW_CAPACITY,
    FEW_CHANNELS_IN_USE,
    MAX_POOL_SIZE,
    MAX_STREAMS_AT_LIMIT_1,
    MAX_STREAMS_AT_LIMIT_8,
    NON_DURABLE,
    SPARSELY_PACKED_STREAMS,
    SURFACES,
    UNUSABLE_POOL_STATES,
    with_pool_state,
)


class TestHasCapacityStreamAdmission:
    """
    Non-durable admission around the non-durable pool's stream capacity.

    That capacity is the SOFT threshold: the packing density the pool is
    provisioned for and the number the autoscaler reacts to, not a refusal
    point. Streams at or above it land in the pool's overflow band and keep
    being admitted, so every row here is about the pool's own stream counting
    -- which pool's numbers are read, and in what units -- and none of them is
    about a refusal. The autouse ``non_binding_stream_memory_cap`` fixture
    parks the hard bound (and, via the clamp, the shed threshold) far out of
    reach, so nothing else can answer these rows either.
    """

    @pytest.mark.parametrize(
        "client_limit, total_client_count, expected",
        [
            pytest.param(1, 0, True, id="limit-1-idle"),
            pytest.param(1, 99, True, id="limit-1-99-of-100-streams"),
            # DECIDED BEHAVIOR CHANGE (Epic 7, Task 2): the six rows at and past
            # the packing product were False through Epic 2 -- one-tier
            # admission refused there. Under SDD SR-3.1 as amended the packing
            # product is a report-only soft threshold and the memory-safe stream
            # cap is the sole hard refusal on the non-durable path, so a stream
            # crossing this number is admitted into the overflow band (SR-1.5)
            # instead of being rejected. This is the decided inversion, not
            # drift.
            pytest.param(1, 100, True, id="limit-1-100-of-100-streams"),
            pytest.param(1, 105, True, id="limit-1-105-of-100-streams"),
            pytest.param(8, 0, True, id="limit-8-idle"),
            pytest.param(8, 799, True, id="limit-8-799-of-800-streams"),
            pytest.param(8, 800, True, id="limit-8-800-of-800-streams"),
            pytest.param(8, 805, True, id="limit-8-805-of-800-streams"),
            pytest.param(16, 0, True, id="limit-16-idle"),
            pytest.param(16, 1599, True, id="limit-16-1599-of-1600-streams"),
            pytest.param(16, 1600, True, id="limit-16-1600-of-1600-streams"),
            pytest.param(16, 1605, True, id="limit-16-1605-of-1600-streams"),
        ],
    )
    def test_admission_tracks_streams_against_stream_capacity(
        self,
        guard,
        mock_connector,
        make_pool_stats_by_pool,
        client_limit,
        total_client_count,
        expected,
    ):
        # Capacity is 100 channels times the client limit, so the number being
        # crossed moves with the limit: 105 streams is past a limit-1 pool's
        # packing product and well inside a limit-8 one. That number is the SOFT
        # threshold, so crossing it is not a refusal point at any of the three
        # sizings -- the rows walk up to it, onto it, and past it, and the answer
        # stays yes. Each expected verdict is written out against the scenario's
        # own stream number rather than recomputed from the guard.
        stats = make_pool_stats_by_pool(
            non_durable_client_limit=client_limit,
            non_durable_clients=total_client_count,
        )
        mock_connector.pool_stats_by_pool.return_value = stats

        assert guard.has_capacity() is expected

    def test_admits_at_limit_1_when_durable_use_holds_the_last_slot(
        self, guard, mock_connector, make_pool_stats_by_pool
    ):
        # DECIDED BEHAVIOR CHANGE (Epic 2, Task 1): this scenario returned False
        # under the interim combined-channel contract, where a durable checkout
        # spent a non-durable admission slot. Durable use is now accounted to the
        # durable pool alone, so 99 of 100 non-durable streams still admits.
        stats = make_pool_stats_by_pool(
            non_durable_clients=MAX_STREAMS_AT_LIMIT_1 - 1, durable_clients=1
        )
        mock_connector.pool_stats_by_pool.return_value = stats

        assert guard.has_capacity() is True

    def test_admits_at_limit_1_when_the_non_durable_pool_is_at_its_soft_threshold(
        self, guard, mock_connector, make_pool_stats_by_pool
    ):
        # DECIDED BEHAVIOR CHANGE (Epic 7, Task 2): this returned False through
        # Epic 2, and its comment claimed the non-durable boundary at
        # client_limit 1 was unchanged from pre-Task behavior. Under SDD SR-3.1
        # as amended there is no boundary here to be unchanged: 100 streams over
        # a 100-stream packing product is the soft threshold, and the stream
        # crossing it is admitted into the overflow band (SR-1.5).
        #
        # The overflow band exists because a consumer stream is PINNED to the
        # pod it landed on for its whole life (PRD FR-11), so refusing at the
        # scaling threshold cannot be rescued by adding pods -- it is a hard
        # client failure, not a rebalance. Only the memory-safe cap, which is a
        # real physical bound, is allowed to refuse this traffic.
        stats = make_pool_stats_by_pool(
            non_durable_clients=MAX_STREAMS_AT_LIMIT_1, durable_clients=0
        )
        mock_connector.pool_stats_by_pool.return_value = stats

        assert guard.has_capacity() is True


class TestHasCapacityIgnoresChannelCounts:
    """Verdicts must not be readable off channel counts in either direction."""

    @pytest.mark.parametrize("client_limit", [8, 16], ids=["limit-8", "limit-16"])
    def test_admits_when_all_channels_are_checked_out_but_streams_remain(
        self, guard, mock_connector, make_pool_stats_by_pool, client_limit
    ):
        # The case channel-keyed admission gets wrong. Every one of the 100
        # channels is checked out, so a check on in_use_channel_count would
        # report a full pool and 503 the request -- while the pool is really
        # carrying 150 streams of an 800- or 1600-stream budget.
        stats = make_pool_stats_by_pool(
            non_durable_client_limit=client_limit,
            non_durable={
                "total_channel_count": MAX_POOL_SIZE,
                "available_channel_count": 0,
                "in_use_channel_count": MAX_POOL_SIZE,
            },
            non_durable_clients=SPARSELY_PACKED_STREAMS,
        )
        mock_connector.pool_stats_by_pool.return_value = stats

        assert guard.has_capacity() is True

    @pytest.mark.parametrize("client_limit", [8, 16], ids=["limit-8", "limit-16"])
    def test_rejects_when_streams_are_at_the_hard_bound_despite_idle_channels(
        self,
        guard,
        mock_connector,
        make_pool_stats_by_pool,
        set_stream_cap,
        client_limit,
    ):
        # The mirror: 95 of 100 channels are free, so a channel-keyed check would
        # admit, but the stream count has reached the bound that refuses. The
        # channel numbers here are deliberately incoherent with the stream number
        # -- a guard that reads either channel key cannot produce the expected
        # verdict, in this direction as well as the admitting one above.
        #
        # DECIDED BEHAVIOR CHANGE (Epic 7, Task 2) in the DRIVER, not the
        # property: this used to reach False by filling the pool to its own
        # max_client_capacity, which no longer refuses anyone (SDD SR-3.1 as
        # amended). The rejecting-direction mirror is now driven through the
        # memory-safe stream cap, the bound that does refuse. The cap of 50 sits
        # far below both pool sizings, so the pool bound cannot explain the
        # verdict either.
        set_stream_cap(BINDING_STREAM_CAP)
        stats = make_pool_stats_by_pool(
            non_durable_client_limit=client_limit,
            non_durable={
                "total_channel_count": MAX_POOL_SIZE,
                "available_channel_count": MAX_POOL_SIZE - FEW_CHANNELS_IN_USE,
                "in_use_channel_count": FEW_CHANNELS_IN_USE,
            },
            non_durable_clients=BINDING_STREAM_CAP,
        )
        mock_connector.pool_stats_by_pool.return_value = stats

        assert guard.has_capacity() is False


class TestHasCapacityPoolSeparation:
    """Each surface gates on the pool it consumes from, and only that pool."""

    def test_non_durable_soft_threshold_admits_non_durable_admission(
        self, guard, mock_connector, make_pool_stats_by_pool
    ):
        # DECIDED BEHAVIOR CHANGE (Epic 7, Task 2): this asserted False through
        # Epic 2, when the packing product was the non-durable refusal point.
        # Under SDD SR-3.1 as amended it is the report-only soft threshold, so
        # the non-durable surface keeps admitting there (SR-1.5's overflow
        # band); only the memory-safe cap refuses this traffic.
        stats = make_pool_stats_by_pool(
            non_durable_clients=MAX_STREAMS_AT_LIMIT_1, durable_clients=0
        )
        mock_connector.pool_stats_by_pool.return_value = stats

        assert guard.has_capacity() is True

    def test_non_durable_soft_threshold_leaves_durable_admission_unaffected(
        self, guard, mock_connector, make_pool_stats_by_pool
    ):
        # Renamed for accuracy under Epic 7, Task 2 -- the expectation is
        # unchanged. A non-durable pool sitting on its packing product is at its
        # soft threshold, not saturated; genuine non-durable saturation is
        # cap-driven now and its isolation from the durable surface is pinned by
        # TestMemorySafeStreamCap and TestRaiseIfAtCapacity.
        stats = make_pool_stats_by_pool(
            non_durable_clients=MAX_STREAMS_AT_LIMIT_1, durable_clients=0
        )
        mock_connector.pool_stats_by_pool.return_value = stats

        assert guard.has_capacity(durable_pool=True) is True

    def test_durable_saturation_rejects_durable_admission(
        self, guard, mock_connector, make_pool_stats_by_pool
    ):
        stats = make_pool_stats_by_pool(
            non_durable_clients=0, durable_clients=MAX_STREAMS_AT_LIMIT_1
        )
        mock_connector.pool_stats_by_pool.return_value = stats

        assert guard.has_capacity(durable_pool=True) is False

    def test_durable_saturation_leaves_non_durable_admission_unaffected(
        self, guard, mock_connector, make_pool_stats_by_pool
    ):
        # DECIDED BEHAVIOR CHANGE (Epic 2, Task 1): the interim combined view
        # rejected here, because a saturated durable pool consumed the shared
        # budget. This replaces the old
        # "returns false when only the durable pool is saturated" test -- the
        # inversion is the decided split, not drift.
        stats = make_pool_stats_by_pool(
            non_durable_clients=0, durable_clients=MAX_STREAMS_AT_LIMIT_1
        )
        mock_connector.pool_stats_by_pool.return_value = stats

        assert guard.has_capacity() is True

    def test_durable_surface_rejects_when_both_pools_are_at_their_own_numbers(
        self, guard, mock_connector, make_pool_stats_by_pool
    ):
        # DECIDED BEHAVIOR CHANGE (Epic 7, Task 2) in the TEST'S SHAPE: this and
        # the test below were one parametrize over SURFACES asserting a single
        # False. The two surfaces no longer agree -- durable admission is
        # byte-for-byte unchanged and still refuses at the durable pool bound,
        # while the non-durable surface admits at its soft threshold (SDD SR-3.1
        # as amended) -- and that asymmetry IS the point, so it is written out
        # per surface rather than hidden behind a shared expected literal.
        stats = make_pool_stats_by_pool(
            non_durable_clients=MAX_STREAMS_AT_LIMIT_1,
            durable_clients=MAX_STREAMS_AT_LIMIT_1,
        )
        mock_connector.pool_stats_by_pool.return_value = stats

        assert guard.has_capacity(durable_pool=True) is False

    def test_non_durable_surface_admits_when_both_pools_are_at_their_own_numbers(
        self, guard, mock_connector, make_pool_stats_by_pool
    ):
        # DECIDED BEHAVIOR CHANGE (Epic 7, Task 2): the non-durable half of the
        # old both-surfaces parametrize asserted False. The identical 100 streams
        # over 100 mean different things on the two surfaces now -- a hard pool
        # bound on the durable side, a report-only soft threshold on the
        # non-durable one (SDD SR-3.1 as amended, PRD FR-11) -- so a saturated
        # durable pool alongside it changes nothing here.
        stats = make_pool_stats_by_pool(
            non_durable_clients=MAX_STREAMS_AT_LIMIT_1,
            durable_clients=MAX_STREAMS_AT_LIMIT_1,
        )
        mock_connector.pool_stats_by_pool.return_value = stats

        assert guard.has_capacity() is True

    def test_durable_admission_is_read_from_the_durable_entry(
        self, guard, mock_connector, make_pool_stats_by_pool, set_stream_cap
    ):
        # The two pools differ in both usage and capacity: durable holds 150 of
        # 200 stream slots while the non-durable pool is refusing. Only the
        # durable entry explains True -- reading the non-durable entry, or any
        # combined view of the two, yields False.
        #
        # DECIDED BEHAVIOR CHANGE (Epic 7, Task 2) in the DRIVER, not the
        # property: the non-durable side used to be made refusing by filling it
        # to its own 100-stream capacity, which now admits (SDD SR-3.1 as
        # amended) and would leave this test green even for a guard that read
        # the wrong entry. It is driven through a binding cap instead, the only
        # bound that still refuses pinned non-durable traffic.
        set_stream_cap(BINDING_STREAM_CAP)
        stats = make_pool_stats_by_pool(
            non_durable_clients=BINDING_STREAM_CAP,
            durable_client_limit=2,
            durable_clients=DURABLE_STREAMS_BELOW_CAPACITY,
        )
        mock_connector.pool_stats_by_pool.return_value = stats

        assert guard.has_capacity(durable_pool=True) is True

    def test_durable_rejection_is_read_from_the_durable_entry(
        self, guard, mock_connector, make_pool_stats_by_pool
    ):
        # The converse: durable is full at its own capacity of 200 while the
        # non-durable pool is idle, so only the durable entry explains False.
        stats = make_pool_stats_by_pool(
            non_durable_clients=0,
            durable_client_limit=2,
            durable_clients=DURABLE_MAX_STREAMS_AT_LIMIT_2,
        )
        mock_connector.pool_stats_by_pool.return_value = stats

        assert guard.has_capacity(durable_pool=True) is False

    def test_admits_durable_when_the_pool_holds_no_open_channels(
        self, guard, mock_connector, make_pool_stats_by_pool
    ):
        # The min_size=0 trap. rabbitmq_durable_channel_pool_min_size is 0, so a
        # healthy idle durable pool is initialized and open while reporting zero
        # total and zero available channels. Deriving durable availability from
        # either channel key would 503 every durable RPC on a healthy service.
        stats = make_pool_stats_by_pool(
            durable={
                "total_channel_count": 0,
                "available_channel_count": 0,
            },
            durable_in_use=0,
            durable_clients=0,
        )
        mock_connector.pool_stats_by_pool.return_value = stats

        assert guard.has_capacity(durable_pool=True) is True


class TestHasCapacityFailsClosed:
    """An unusable pool denies its own surface and only its own surface."""

    @pytest.mark.parametrize("state", UNUSABLE_POOL_STATES)
    @pytest.mark.parametrize("durable_pool", SURFACES)
    def test_rejects_when_the_checked_pool_is_unusable(
        self, guard, mock_connector, make_pool_stats_by_pool, durable_pool, state
    ):
        # DECIDED BEHAVIOR CHANGE (Epic 2, Task 1) on the durable surface: a
        # missing or closed durable pool used to leave the combined view
        # admitting, since only the non-durable entry carried capacity. Each
        # pool now fails closed on its own surface.
        pool_name = DURABLE if durable_pool else NON_DURABLE
        stats = with_pool_state(make_pool_stats_by_pool(), pool_name, state)
        mock_connector.pool_stats_by_pool.return_value = stats

        assert guard.has_capacity(durable_pool=durable_pool) is False

    @pytest.mark.parametrize(
        "by_pool",
        [pytest.param({}, id="empty-stats"), pytest.param(None, id="no-stats")],
    )
    @pytest.mark.parametrize("durable_pool", SURFACES)
    def test_rejects_when_no_pool_stats_are_reported(
        self, guard, mock_connector, durable_pool, by_pool
    ):
        mock_connector.pool_stats_by_pool.return_value = by_pool

        assert guard.has_capacity(durable_pool=durable_pool) is False

    @pytest.mark.parametrize("state", UNUSABLE_POOL_STATES)
    @pytest.mark.parametrize("durable_pool", SURFACES)
    def test_admits_when_only_the_other_pool_is_unusable(
        self, guard, mock_connector, make_pool_stats_by_pool, durable_pool, state
    ):
        # Lifecycle is per pool: a not-initialized, closed, or absent durable
        # pool must not deny non-durable admission, and the same in reverse.
        other_pool = NON_DURABLE if durable_pool else DURABLE
        stats = with_pool_state(make_pool_stats_by_pool(), other_pool, state)
        mock_connector.pool_stats_by_pool.return_value = stats

        assert guard.has_capacity(durable_pool=durable_pool) is True


class TestHasCapacityExhaustionLog:
    """
    The refusal log is the operator-facing statement of the re-key.

    DECIDED BEHAVIOR CHANGE (Epic 7, Task 2): the two surfaces no longer share
    one fingerprint, so this class no longer parametrizes over them. The
    durable surface still refuses at its pool bound and still says so with the
    ``pool exhausted`` line. The non-durable surface cannot reach that line at
    its packing product any more -- it admits there under SDD SR-3.1 as amended
    -- so the fingerprint of a non-durable refusal is now the memory-safe cap
    line, and that is what the second test pins.
    """

    def test_logs_the_durable_pool_and_its_stream_counts_when_exhausted(
        self, guard, mock_connector, make_pool_stats_by_pool, caplog
    ):
        # Both pools are saturated and identically sized, so the emitted line
        # differs only by pool name -- naming the wrong pool fails this. The
        # numbers are streams, not channels: 800 of 800 over 100 channels.
        stats = make_pool_stats_by_pool(
            non_durable_client_limit=8,
            non_durable_clients=MAX_STREAMS_AT_LIMIT_8,
            durable_client_limit=8,
            durable_clients=MAX_STREAMS_AT_LIMIT_8,
        )
        mock_connector.pool_stats_by_pool.return_value = stats

        with caplog.at_level(logging.INFO, logger=capacity_guard_logger.name):
            guard.has_capacity(durable_pool=True)

        assert (
            f"Capacity check: {DURABLE} pool exhausted "
            f"(streams in use: {MAX_STREAMS_AT_LIMIT_8}, "
            f"max streams: {MAX_STREAMS_AT_LIMIT_8})" in caplog.text
        )

    def test_logs_the_cap_and_the_stream_count_when_non_durable_refuses(
        self, guard, mock_connector, make_pool_stats_by_pool, set_stream_cap, caplog
    ):
        # The non-durable half of the old two-row table, re-keyed to the line a
        # non-durable refusal now emits. An operator reading a 503 on this
        # surface has to be told which number was hit, and past the soft
        # threshold that number is the cap, not the pool's capacity: the pool is
        # deliberately 800 streams wide here while the refusal happens at 50.
        set_stream_cap(BINDING_STREAM_CAP)
        stats = make_pool_stats_by_pool(
            non_durable_client_limit=8, non_durable_clients=BINDING_STREAM_CAP
        )
        mock_connector.pool_stats_by_pool.return_value = stats

        with caplog.at_level(logging.INFO, logger=capacity_guard_logger.name):
            guard.has_capacity()

        assert (
            f"Capacity check: memory-safe stream cap reached "
            f"(streams: {BINDING_STREAM_CAP}, cap: {BINDING_STREAM_CAP})" in caplog.text
        )
