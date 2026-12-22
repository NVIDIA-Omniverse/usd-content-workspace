# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest

from notification_common.errors.errors import (
    ChannelNotAvailableError,
)
from tests.app.lib.rabbitmq.capacity_guard.samples import (
    BINDING_STREAM_CAP,
    DURABLE,
    MAX_STREAMS_AT_LIMIT_1,
    MAX_STREAMS_AT_LIMIT_8,
    NON_DURABLE,
    SURFACES,
    UNUSABLE_POOL_STATES,
    verdicts_by_stream_class,
    with_pool_state,
)


def _rejecting_stats(make_pool_stats_by_pool, set_stream_cap, pool_name, reason):
    """
    Build stats in which the named pool must be denied admission.

    DECIDED BEHAVIOR CHANGE (Epic 7, Task 2), ``at-capacity`` on the
    NON-DURABLE pool: filling the pool to its own ``max_client_capacity`` no
    longer denies anything there, because that number is now a report-only soft
    threshold and the memory-safe stream cap is the sole hard refusal for
    pinned traffic (SDD SR-3.1 as amended). A helper that kept handing back a
    full-but-admitting pool would have turned every ``at-capacity`` row of its
    consumers into a silent false green, so the non-durable refusal is now
    driven through a binding cap with the stream count sitting on it. The
    durable pool is untouched -- durable admission is single-tier and still
    refuses at its own pool bound.

    :param make_pool_stats_by_pool: The shared factory fixture's function.
    :param set_stream_cap: The ``set_stream_cap`` fixture, used to make the
        cap bind for the non-durable ``at-capacity`` case. Unused otherwise.
    :param pool_name: The pool to make unavailable.
    :param reason: ``at-capacity``, ``empty-stats``, or an
        ``UNUSABLE_POOL_STATES`` entry.
    :returns: A ``pool_stats_by_pool()`` return value.
    """
    if reason == "empty-stats":
        return {}

    stats = make_pool_stats_by_pool()

    if reason == "at-capacity":
        if pool_name == DURABLE:
            stats[pool_name]["total_client_count"] = MAX_STREAMS_AT_LIMIT_1
        else:
            set_stream_cap(BINDING_STREAM_CAP)
            stats[pool_name]["total_client_count"] = BINDING_STREAM_CAP
        return stats

    return with_pool_state(stats, pool_name, reason)


class TestRaiseIfAtCapacity:

    @pytest.mark.parametrize("durable_pool", SURFACES)
    def test_returns_none_when_the_checked_pool_admits(
        self, guard, mock_connector, pool_stats_by_pool, durable_pool
    ):
        mock_connector.pool_stats_by_pool.return_value = pool_stats_by_pool

        assert guard.raise_if_at_capacity(durable_pool=durable_pool) is None

    @pytest.mark.parametrize(
        "reason",
        ["at-capacity", "empty-stats"] + UNUSABLE_POOL_STATES,
    )
    @pytest.mark.parametrize("durable_pool", SURFACES)
    def test_raises_channel_not_available_on_every_rejection_reason(
        self,
        guard,
        mock_connector,
        make_pool_stats_by_pool,
        set_stream_cap,
        durable_pool,
        reason,
    ):
        # The meaning of this test is unchanged under Epic 7, Task 2; what a
        # rejecting state IS on the non-durable surface changed underneath it,
        # and ``_rejecting_stats`` absorbs that (see its docstring). Every other
        # reason -- empty stats and the three unusable pool states -- refuses on
        # both surfaces exactly as before, since lifecycle is checked ahead of
        # any threshold and is not tiered.
        pool_name = DURABLE if durable_pool else NON_DURABLE
        stats = _rejecting_stats(
            make_pool_stats_by_pool, set_stream_cap, pool_name, reason
        )
        mock_connector.pool_stats_by_pool.return_value = stats

        with pytest.raises(ChannelNotAvailableError) as exc_info:
            guard.raise_if_at_capacity(durable_pool=durable_pool)

        assert type(exc_info.value) is ChannelNotAvailableError

    @pytest.mark.parametrize("durable_pool", SURFACES)
    def test_does_not_raise_when_only_the_other_pool_is_at_capacity(
        self,
        guard,
        mock_connector,
        make_pool_stats_by_pool,
        set_stream_cap,
        durable_pool,
    ):
        # DECIDED BEHAVIOR CHANGE (Epic 2, Task 1) on the non-durable surface:
        # a saturated durable pool used to raise here. Each entry point now
        # raises only for its own pool's exhaustion.
        #
        # DECIDED BEHAVIOR CHANGE (Epic 7, Task 2) in the DRIVER, not the
        # property: the durable-surface direction used to put the non-durable
        # pool "at capacity" by filling it to its packing product, which is no
        # longer a refusing state (SDD SR-3.1 as amended) and so no longer poses
        # the question. Both directions now go through ``_rejecting_stats``, so
        # the other pool is genuinely refusing on each -- the durable pool at its
        # own bound, the non-durable pool at a binding cap.
        other_pool = NON_DURABLE if durable_pool else DURABLE
        stats = _rejecting_stats(
            make_pool_stats_by_pool, set_stream_cap, other_pool, "at-capacity"
        )
        mock_connector.pool_stats_by_pool.return_value = stats

        assert guard.raise_if_at_capacity(durable_pool=durable_pool) is None


# --- Draining refusal (Epic 5, Task 2 / SR-6.1) ------------------------------
#
# A draining pod refuses every NEW non-durable stream, CLASS-BLIND, ahead of
# the soft/shed/hard tiers and irrespective of ``re_routable``: the pod is
# going away, so there is no overflow band to absorb a pinned stream into and
# both classes are refused. The signal is ``connector.draining`` (Task 1: a
# plain bool on ``RabbitMQConnector``, True from ``begin_draining()`` onward and
# independent of ``closing``), consumed through that exact surface -- the same
# attribute the shared ``mock_connector`` fixture defaults to False. The
# refusal rides the existing ``ChannelNotAvailableError`` (503 / gRPC
# RESOURCE_EXHAUSTED), so only its TRIGGER gains a draining case; the contract
# shape is unchanged. The short-circuit lives INSIDE the non-durable branch, so
# the durable path is byte-for-byte unchanged and still admits while draining.
#
# The autouse ``non_binding_stream_memory_cap`` fixture parks the cap and, via
# the clamp, the shed threshold far out of reach, so every pool below admits on
# all three tiers when NOT draining. That is what makes the draining refusal
# provably the SIGNAL talking and not a tier -- the anti-vacuity rows run the
# same stats with ``draining`` False and get the opposite verdict. This axis is
# orthogonal to the tier tables in the other modules of this package, so those
# are not re-covered here.


class TestDrainingRefusesAdmission:
    """
    SR-6.1 at the guard layer: the draining signal refuses NEW non-durable
    streams, class-blind, and leaves the durable path and the non-draining
    tiers untouched.
    """

    @pytest.mark.parametrize(
        "client_limit, total_client_count",
        [
            pytest.param(1, 0, id="limit-1-idle"),
            pytest.param(8, 0, id="limit-8-idle"),
            pytest.param(8, MAX_STREAMS_AT_LIMIT_8, id="limit-8-at-soft-threshold"),
        ],
    )
    def test_draining_refuses_both_classes_over_an_otherwise_admitting_pool(
        self,
        guard,
        mock_connector,
        make_pool_stats_by_pool,
        client_limit,
        total_client_count,
    ):
        # Across two pool sizings (limit-1 and packed limit-8) and both stream
        # classes: a pool that admits on every tier when not draining -- idle,
        # or sitting on its report-only soft threshold, both well below the
        # parked cap and shed line -- is refused for the re-routable AND the
        # pinned (default-arg) call once draining is engaged. The (False, False)
        # tuple is the class-blindness: the verdict cannot be a tier's, because
        # the identical stats admit both classes when not draining (pinned by
        # ``test_the_same_pool_admits_both_classes_when_not_draining`` below).
        mock_connector.draining = True
        stats = make_pool_stats_by_pool(
            non_durable_client_limit=client_limit,
            non_durable_clients=total_client_count,
        )
        mock_connector.pool_stats_by_pool.return_value = stats

        assert verdicts_by_stream_class(guard) == (False, False)

    @pytest.mark.parametrize(
        "re_routable", [True, False], ids=["re-routable", "pinned"]
    )
    def test_draining_raises_channel_not_available_for_both_classes(
        self, guard, mock_connector, make_pool_stats_by_pool, re_routable
    ):
        # The draining refusal reaches the client as the SAME 503 /
        # RESOURCE_EXHAUSTED contract as pool exhaustion, exact type asserted
        # for both classes -- draining adds a trigger, not a new error shape. A
        # draining-specific subclass would be an API-visible change this Task
        # did not authorize.
        mock_connector.draining = True
        stats = make_pool_stats_by_pool(
            non_durable_client_limit=8, non_durable_clients=0
        )
        mock_connector.pool_stats_by_pool.return_value = stats

        with pytest.raises(ChannelNotAvailableError) as exc_info:
            guard.raise_if_at_capacity(re_routable=re_routable)

        assert type(exc_info.value) is ChannelNotAvailableError

    def test_the_same_pool_admits_both_classes_when_not_draining(
        self, guard, mock_connector, make_pool_stats_by_pool
    ):
        # Anti-vacuity for the refusal rows above. The SAME otherwise-admitting
        # pool, with draining NOT engaged (the shared fixture's default),
        # admits both classes and raises nothing -- so the (False, False)
        # verdict above is the draining signal talking and not a pool that was
        # refusing anyway. This is also the row that would fail if the shared
        # not-draining default were ever dropped.
        stats = make_pool_stats_by_pool(
            non_durable_client_limit=8, non_durable_clients=0
        )
        mock_connector.pool_stats_by_pool.return_value = stats

        assert verdicts_by_stream_class(guard) == (True, True)
        assert guard.raise_if_at_capacity() is None
        assert guard.raise_if_at_capacity(re_routable=True) is None

    def test_not_draining_still_admits_at_the_soft_threshold(
        self, guard, mock_connector, make_pool_stats_by_pool
    ):
        # Tier-independence, admitting side: the draining short-circuit must not
        # perturb the non-draining tiers. With draining not engaged, the
        # non-durable surface still admits at its report-only soft threshold
        # (SDD SR-3.1 as amended) exactly as ``TestHasCapacityStreamAdmission``
        # pins it -- one row is enough here, since the full tables live in
        # ``test_has_capacity.py``.
        stats = make_pool_stats_by_pool(
            non_durable_client_limit=8, non_durable_clients=MAX_STREAMS_AT_LIMIT_8
        )
        mock_connector.pool_stats_by_pool.return_value = stats

        assert guard.has_capacity() is True

    def test_not_draining_still_refuses_at_the_hard_cap(
        self, guard, mock_connector, make_pool_stats_by_pool, set_stream_cap
    ):
        # Tier-independence, refusing side: with draining not engaged the
        # memory-safe cap still refuses at its bound, so the short-circuit did
        # not swallow the hard tier. The pool is 800 streams wide and the cap
        # binds at 50, so only the cap can explain the refusal -- the same
        # driver ``TestMemorySafeStreamCap`` uses.
        set_stream_cap(BINDING_STREAM_CAP)
        stats = make_pool_stats_by_pool(
            non_durable_client_limit=8, non_durable_clients=BINDING_STREAM_CAP
        )
        mock_connector.pool_stats_by_pool.return_value = stats

        assert guard.has_capacity() is False

    def test_draining_does_not_refuse_durable_admission(
        self, guard, mock_connector, make_pool_stats_by_pool
    ):
        # DURABLE-PATH PIN: the draining short-circuit lives inside the
        # non-durable branch (``if not durable_pool:``), so the durable path is
        # byte-for-byte unchanged and keeps admitting while the connector is
        # draining. Durable queues are long-lived and not the stop-new-arrivals
        # concern SR-6.1 addresses. ``re_routable=True`` is passed to prove the
        # durable path ignores both the class and the draining signal, and the
        # refusal that would fire on the non-durable surface for these same
        # engaged-draining stats is exactly what this asserts does NOT happen
        # here. ``raise_if_at_capacity(durable_pool=True)`` returning None is
        # the same statement in the raising contract.
        mock_connector.draining = True
        stats = make_pool_stats_by_pool(durable_clients=0)
        mock_connector.pool_stats_by_pool.return_value = stats

        assert guard.has_capacity(durable_pool=True, re_routable=True) is True
        assert guard.has_capacity(durable_pool=True) is True
        assert guard.raise_if_at_capacity(durable_pool=True) is None
