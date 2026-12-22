# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import logging

import pytest

from notification_common.errors.errors import (
    ChannelNotAvailableError,
)

from app.lib.rabbitmq.capacity_guard import logger as capacity_guard_logger
from tests.app.lib.rabbitmq.capacity_guard.samples import (
    BINDING_STREAM_CAP,
    DURABLE,
    DURABLE_STREAMS_BELOW_CAPACITY,
    MAX_POOL_SIZE,
    MAX_STREAMS_AT_LIMIT_8,
    NON_DURABLE,
    with_pool_state,
)

# --- Memory-safe stream cap (Epic 2, Task 4; re-scoped Epic 7, Task 2) -------
#
# Everything below drives the cap through the operator override
# (``max_non_durable_streams_per_pod``), which ``memory_safe_stream_cap()``
# returns unconditionally -- the budget-derived arithmetic is pinned in
# ``tests/app/lib/rabbitmq/test_stream_memory_cap.py``, not here. The guard
# re-reads the cap on every admission decision, so patching the setting inside a
# test takes effect on the next call and no guard has to be rebuilt. These
# patches also override the autouse ``non_binding_stream_memory_cap`` fixture in
# ``tests/app/conftest.py``, which otherwise keeps the cap out of the way of the
# pool-sizing tables in ``test_has_capacity.py``.
#
# Since Epic 7, Task 2 those patches decide the HARD threshold rather than a
# secondary one: on the non-durable path the pool's own stream capacity is a
# report-only soft threshold, so a test that sets the cap here is choosing the
# only number at which a pinned stream is refused (SDD SR-3.1 as amended). The
# same override is also the top of the band ``re_routable_shed_threshold()``
# splits, so raising it moves the shed line too -- which is why the autouse
# fixture's absolute value neutralizes both tiers at once, and why the shared
# ``set_stream_cap`` fixture and ``BINDING_STREAM_CAP`` now live with the rest of
# the shared scaffolding, in this package's ``conftest.py`` and ``samples.py``.

# Far above every capacity these fixtures can express, so nothing the cap does
# can move a boundary.
GENEROUS_STREAM_CAP = 100_000

# Channel counts chosen to be incoherent with the stream counts they accompany,
# so a guard that compared the cap against ``in_use_channel_count`` would return
# the opposite verdict in each direction.
CHANNELS_HOLDING_THE_CAPPED_STREAMS = 7
STREAMS_WELL_UNDER_THE_CAP = 10


class TestMemorySafeStreamCap:
    """
    The hard bound on non-durable admission: the memory-safe stream cap.

    DECIDED BEHAVIOR CHANGE (Epic 7, Task 2): the cap is no longer a BACKSTOP
    behind the pool bound. Under SDD SR-3.1 as amended it is the SOLE hard
    refusal on the non-durable path -- the pool's own stream capacity became a
    report-only soft threshold, so there is nothing left for the cap to sit
    behind and no case in which a smaller pool bound hides it. What must hold
    now is that it binds wherever it is configured, that it refuses ALONE (the
    pool bound below it refuses nobody), and that it stays invisible on the
    durable path, which is single-tier and uncapped.

    The one surviving pool-bound refusal is the incomputable-cap fallback, and
    it is pinned by ``test_incomputable_cap_falls_back_to_the_strict_pool_bound``
    below.
    """

    @pytest.mark.parametrize(
        "total_client_count, expected",
        [
            pytest.param(BINDING_STREAM_CAP - 1, True, id="49-under-a-cap-of-50"),
            pytest.param(BINDING_STREAM_CAP, False, id="50-at-a-cap-of-50"),
            pytest.param(BINDING_STREAM_CAP + 10, False, id="60-over-a-cap-of-50"),
        ],
    )
    def test_cap_binds_when_it_is_below_the_pool_bound(
        self,
        guard,
        mock_connector,
        make_pool_stats_by_pool,
        set_stream_cap,
        total_client_count,
        expected,
    ):
        # The pool has 800 stream slots and every row here is nowhere near them,
        # so the pool bound admits throughout and only the cap can produce the
        # False rows. Each verdict is written against the row's own stream count
        # and the configured cap of 50, not recomputed from the guard.
        set_stream_cap(BINDING_STREAM_CAP)
        stats = make_pool_stats_by_pool(
            non_durable_client_limit=8, non_durable_clients=total_client_count
        )
        mock_connector.pool_stats_by_pool.return_value = stats

        assert guard.has_capacity() is expected

    @pytest.mark.parametrize(
        "total_client_count, expected",
        [
            pytest.param(MAX_STREAMS_AT_LIMIT_8 - 1, True, id="799-of-800-streams"),
            pytest.param(MAX_STREAMS_AT_LIMIT_8, True, id="800-of-800-streams"),
        ],
    )
    def test_generous_cap_leaves_nothing_refusing_below_it(
        self,
        guard,
        mock_connector,
        make_pool_stats_by_pool,
        set_stream_cap,
        total_client_count,
        expected,
    ):
        # DECIDED BEHAVIOR CHANGE (Epic 7, Task 2): the 800-of-800 row was False
        # and this test was named for the backstop property -- a generous cap
        # left the pool's own 800 as the reject boundary. Under SDD SR-3.1 as
        # amended the pool bound refuses nobody while a cap is computable, so
        # with the cap at 100,000 there is nothing left below it that can refuse:
        # both rows admit, and a pod carrying 800 streams against a cap of
        # 100,000 keeps taking clients into its overflow band.
        set_stream_cap(GENEROUS_STREAM_CAP)
        stats = make_pool_stats_by_pool(
            non_durable_client_limit=8, non_durable_clients=total_client_count
        )
        mock_connector.pool_stats_by_pool.return_value = stats

        assert guard.has_capacity() is expected

    @pytest.mark.parametrize(
        "total_client_count, expected",
        [
            pytest.param(MAX_STREAMS_AT_LIMIT_8 - 1, True, id="799-of-800-streams"),
            pytest.param(MAX_STREAMS_AT_LIMIT_8, False, id="800-of-800-streams"),
        ],
    )
    def test_cap_equal_to_the_pool_bound_refuses_at_that_shared_number(
        self,
        guard,
        mock_connector,
        make_pool_stats_by_pool,
        set_stream_cap,
        total_client_count,
        expected,
    ):
        # RE-JUSTIFIED (Epic 7, Task 2), rows unchanged. The old name and
        # rationale said the cap "behaves like no cap" here because the two
        # bounds coincide at 800 and either could account for the rejection.
        # That is now false in the other direction: with a computable cap the
        # pool bound refuses nobody, so the CAP is what rejects at 800 and it is
        # the only thing that can. The rows survive the re-tiering by
        # coincidence of value, not because the pool bound still has a say.
        set_stream_cap(MAX_STREAMS_AT_LIMIT_8)
        stats = make_pool_stats_by_pool(
            non_durable_client_limit=8, non_durable_clients=total_client_count
        )
        mock_connector.pool_stats_by_pool.return_value = stats

        assert guard.has_capacity() is expected

    @pytest.mark.parametrize(
        "total_client_count, expected",
        [
            pytest.param(MAX_STREAMS_AT_LIMIT_8 - 1, True, id="799-of-800-streams"),
            pytest.param(MAX_STREAMS_AT_LIMIT_8, False, id="800-of-800-streams"),
        ],
    )
    def test_incomputable_cap_falls_back_to_the_strict_pool_bound(
        self,
        guard,
        mock_connector,
        make_pool_stats_by_pool,
        no_stream_memory_cap,
        total_client_count,
        expected,
    ):
        # PROMOTED (Epic 7, Task 2), rows unchanged. This was the fall-through
        # case -- "no computable cap must not fail closed" -- back when the pool
        # bound refused on every non-durable request. It is now the ONLY
        # surviving pool-bound refusal on this path: with a prefetch of 0 the
        # per-stream broker footprint is undefined and no cap can be computed,
        # so the pool bound becomes the hard bound and 800 of 800 rejects (SDD
        # SR-3.5's always-on invariant).
        #
        # The point is fail-safe, never unbounded. Admission on a pod whose
        # memory cost per stream is unknown has to stay bounded by a real
        # number, so the guard falls BACK to the pool's own capacity rather than
        # falling THROUGH to no bound at all -- and the band is degenerate
        # there, so that refusal is class-blind, the documented exception to
        # PRD FR-5.
        #
        # The ``no_stream_memory_cap`` fixture drives the real production route
        # to a None cap through the prefetch setting rather than stubbing the
        # cap function, which is what makes this the fallback's pin rather than
        # a restatement of the guard's own branch.
        stats = make_pool_stats_by_pool(
            non_durable_client_limit=8, non_durable_clients=total_client_count
        )
        mock_connector.pool_stats_by_pool.return_value = stats

        assert guard.has_capacity() is expected

    def test_cap_counts_streams_not_the_channels_holding_them(
        self, guard, mock_connector, make_pool_stats_by_pool, set_stream_cap
    ):
        # The discriminating case. 50 streams packed 8 to a channel occupy 7 of
        # 100 channels, so a cap compared against in_use_channel_count would see
        # 7 against 50 and admit. The cap is in stream units, so this rejects.
        set_stream_cap(BINDING_STREAM_CAP)
        stats = make_pool_stats_by_pool(
            non_durable_client_limit=8,
            non_durable={
                "total_channel_count": MAX_POOL_SIZE,
                "available_channel_count": (
                    MAX_POOL_SIZE - CHANNELS_HOLDING_THE_CAPPED_STREAMS
                ),
                "in_use_channel_count": CHANNELS_HOLDING_THE_CAPPED_STREAMS,
            },
            non_durable_clients=BINDING_STREAM_CAP,
        )
        mock_connector.pool_stats_by_pool.return_value = stats

        assert guard.has_capacity() is False

    def test_cap_admits_when_channels_reach_it_but_streams_do_not(
        self, guard, mock_connector, make_pool_stats_by_pool, set_stream_cap
    ):
        # The mirror, which a channel-keyed cap gets wrong in the other
        # direction: 50 channels checked out against a cap of 50 would reject,
        # while the 10 streams they carry are far under it.
        set_stream_cap(BINDING_STREAM_CAP)
        stats = make_pool_stats_by_pool(
            non_durable_client_limit=8,
            non_durable={
                "total_channel_count": MAX_POOL_SIZE,
                "available_channel_count": MAX_POOL_SIZE - BINDING_STREAM_CAP,
                "in_use_channel_count": BINDING_STREAM_CAP,
            },
            non_durable_clients=STREAMS_WELL_UNDER_THE_CAP,
        )
        mock_connector.pool_stats_by_pool.return_value = stats

        assert guard.has_capacity() is True

    def test_durable_admission_ignores_a_cap_its_usage_already_exceeds(
        self, guard, mock_connector, make_pool_stats_by_pool, set_stream_cap
    ):
        # DECIDED SCOPE (Epic 2, Task 4): the memory-safe backstop applies to the
        # NON-DURABLE path only. The handful of long-lived durable queues are not
        # the fan-out memory risk the cap exists to contain, and durable clients
        # are gated on the durable pool's own budget -- capping them would 503
        # durable RPCs for a reason that has nothing to do with them, the exact
        # coupling Task 1 removed. A cap of 1 against one durable client would
        # reject on the non-durable side; here it must admit.
        set_stream_cap(1)
        stats = make_pool_stats_by_pool(durable_clients=1)
        mock_connector.pool_stats_by_pool.return_value = stats

        assert guard.has_capacity(durable_pool=True) is True

    def test_durable_admission_ignores_the_cap_well_inside_its_own_budget(
        self, guard, mock_connector, make_pool_stats_by_pool, set_stream_cap
    ):
        # The same decided scope at a realistic durable load: 150 of the durable
        # pool's own 200 stream slots, against a cap of 50. The durable pool has
        # room, so the answer is yes; a cap that leaked onto this path would see
        # 150 over 50 and reject.
        set_stream_cap(BINDING_STREAM_CAP)
        stats = make_pool_stats_by_pool(
            durable_client_limit=2, durable_clients=DURABLE_STREAMS_BELOW_CAPACITY
        )
        mock_connector.pool_stats_by_pool.return_value = stats

        assert guard.has_capacity(durable_pool=True) is True

    def test_generous_cap_does_not_rescue_an_unusable_non_durable_pool(
        self, guard, mock_connector, make_pool_stats_by_pool, set_stream_cap
    ):
        # Lifecycle still wins: the cap is a ceiling on admission, never a
        # licence to admit against a pool that cannot serve.
        set_stream_cap(GENEROUS_STREAM_CAP)
        stats = with_pool_state(make_pool_stats_by_pool(), NON_DURABLE, "closed")
        mock_connector.pool_stats_by_pool.return_value = stats

        assert guard.has_capacity() is False

    def test_binding_cap_does_not_change_durable_fail_closed(
        self, guard, mock_connector, make_pool_stats_by_pool, set_stream_cap
    ):
        # And the cap changes nothing on the durable surface in either
        # direction: an uninitialized durable pool still rejects.
        set_stream_cap(BINDING_STREAM_CAP)
        stats = with_pool_state(make_pool_stats_by_pool(), DURABLE, "not-initialized")
        mock_connector.pool_stats_by_pool.return_value = stats

        assert guard.has_capacity(durable_pool=True) is False

    def test_cap_driven_rejection_raises_channel_not_available(
        self, guard, mock_connector, make_pool_stats_by_pool, set_stream_cap
    ):
        # Shedding for memory has to reach the client as the same 503 /
        # RESOURCE_EXHAUSTED retry-with-backoff contract as pool exhaustion, so
        # the exact type is asserted -- a cap-specific subclass would be an
        # API-visible change this Task did not authorize.
        set_stream_cap(BINDING_STREAM_CAP)
        stats = make_pool_stats_by_pool(
            non_durable_client_limit=8, non_durable_clients=BINDING_STREAM_CAP
        )
        mock_connector.pool_stats_by_pool.return_value = stats

        with pytest.raises(ChannelNotAvailableError) as exc_info:
            guard.raise_if_at_capacity()

        assert type(exc_info.value) is ChannelNotAvailableError

    def test_cap_shed_logs_the_cap_line_at_warning_and_says_nothing_else(
        self, guard, mock_connector, make_pool_stats_by_pool, set_stream_cap, caplog
    ):
        """
        JUSTIFIED LOGGING TEST: pin the cap shed's own operator-facing line.

        The runbook's first move on a shed is to tell one refusal reason from
        another, because the remedies are opposite -- add pods for saturation,
        raise the budget (or accept the shed) for the configured backstop. The
        cap line is what carries that for a cap shed, so its phrase, its level,
        and the fact that it is the ONLY record emitted are all pinned here.

        DECIDED BEHAVIOR CHANGE (Epic 7, Task 2): this test used to carry a
        second half that drove the non-durable ``pool exhausted`` INFO line at
        800 of 800 and contrasted the two. That call now ADMITS and logs
        nothing (SDD SR-3.1 as amended), and the two lines an operator must
        tell apart on this surface are no longer the cap and pool exhaustion --
        they are the cap WARNING and the new shed INFO. That second half is
        RETIRED here rather than re-pointed: the WARNING-versus-shed-INFO
        pairing has a single unconditional owner in
        ``TestShedLogsDistinctlyFromTheCap``, so asserting it here as well would
        pin it twice, and dropping it without that owner would pin it zero
        times.
        """
        set_stream_cap(BINDING_STREAM_CAP)
        capped = make_pool_stats_by_pool(
            non_durable_client_limit=8, non_durable_clients=BINDING_STREAM_CAP
        )
        mock_connector.pool_stats_by_pool.return_value = capped

        with caplog.at_level(logging.INFO, logger=capacity_guard_logger.name):
            guard.has_capacity()

        assert [(record.levelno, record.getMessage()) for record in caplog.records] == [
            (
                logging.WARNING,
                f"Capacity check: memory-safe stream cap reached "
                f"(streams: {BINDING_STREAM_CAP}, cap: {BINDING_STREAM_CAP})",
            )
        ]
