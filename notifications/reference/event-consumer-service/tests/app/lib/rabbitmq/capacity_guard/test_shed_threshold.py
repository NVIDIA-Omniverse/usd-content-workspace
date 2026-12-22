# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import logging

import pytest

from app.lib.rabbitmq.capacity_guard import logger as capacity_guard_logger
from tests.app.lib.rabbitmq.capacity_guard.samples import (
    DURABLE_STREAMS_BELOW_CAPACITY,
    MAX_STREAMS_AT_LIMIT_1,
    MAX_STREAMS_AT_LIMIT_8,
    NON_DURABLE,
    SHED_BAND_STREAM_CAP,
    SHED_THRESHOLD_IN_BAND,
    verdicts_by_stream_class,
)

# --- Re-routable shed threshold (Epic 7, Task 2) ----------------------------
#
# The middle tier of non-durable admission (SDD SR-3.7, PRD FR-12). Everything
# below drives it through the operator override
# (``max_re_routable_streams_per_pod``) via the ``set_shed_threshold`` fixture,
# never by letting the default midpoint fall where it may: the clamp arithmetic
# -- ``soft <= shed <= hard bound`` and the degenerate-band re-anchor -- belongs
# to ``re_routable_shed_threshold()``'s own unit tests, and re-deriving it here
# would make these verdicts restatements of the function rather than pins on
# what the GUARD does with the resolved number.
#
# The scenario is one three-tier band, sized so its three numbers are distinct
# and none can stand in for another: a ``client_limit`` 8 non-durable pool
# (soft threshold 800), the cap patched to 1000, and the shed threshold patched
# to 900, comfortably inside the band. A verdict explained by the soft
# threshold, or by the cap, cannot also be explained by the shed line.


# One stream below the shed line -- the anti-vacuity row, where both classes
# must still be admitted.
STREAMS_BELOW_THE_SHED_THRESHOLD = SHED_THRESHOLD_IN_BAND - 1

# Inside the band ABOVE the shed line and below the cap: the range in which the
# two classes disagree, used to pin the default class of an unclassified
# caller.
STREAMS_RESERVED_FOR_PINNED_STREAMS = 950

# A shed threshold below every pool bound these fixtures express. The clamp
# raises it to the pool's own ``max_client_capacity``, so it is the most
# aggressive shed line a configuration can produce -- which is exactly what the
# durable path has to be shown ignoring.
SHED_THRESHOLD_BELOW_EVERY_POOL_BOUND = 1

# A shed threshold well below the limit-8 pool's 800-stream bound, used under
# the incomputable-cap fallback where that bound is also the soft threshold.
# A configured shed line that low would bite everywhere if the degenerate band
# did not re-anchor it onto the pool bound.
SHED_THRESHOLD_BELOW_THE_POOL_BOUND = 400


class TestShedThresholdRefusesReRoutableStreams:
    """
    SDD SR-3.7's core clause: the shed threshold refuses re-routable streams
    and only re-routable streams.

    Inside the pool's overflow band a RE-ROUTABLE stream -- one whose client
    retry can land on another pod -- is refused at the shed line, while a
    PINNED stream keeps being admitted up to the hard bound. That reserves the
    top of the band for traffic no amount of scale-out can rescue (PRD FR-12
    over FR-11). The hard bound itself is class-blind and refuses both.

    Each row drives ONE stats report through both classes, so the two verdicts
    of a pair differ only by the caller's class, and every expected verdict is
    written as a literal against the row's own stream count rather than
    recomputed from the guard.
    """

    def test_re_routable_is_refused_at_the_shed_threshold_while_pinned_is_admitted(
        self,
        guard,
        mock_connector,
        make_pool_stats_by_pool,
        set_stream_cap,
        set_shed_threshold,
    ):
        # The headline pair. 900 streams is past the shed line, 100 clear of
        # the soft threshold below it and 100 clear of the cap above it, so
        # neither outer tier can produce either half of this answer: the soft
        # threshold refuses nobody and the cap has not been reached.
        set_stream_cap(SHED_BAND_STREAM_CAP)
        set_shed_threshold(SHED_THRESHOLD_IN_BAND)
        stats = make_pool_stats_by_pool(
            non_durable_client_limit=8, non_durable_clients=SHED_THRESHOLD_IN_BAND
        )
        mock_connector.pool_stats_by_pool.return_value = stats

        assert verdicts_by_stream_class(guard) == (False, True)

    def test_both_classes_are_admitted_one_stream_below_the_shed_threshold(
        self,
        guard,
        mock_connector,
        make_pool_stats_by_pool,
        set_stream_cap,
        set_shed_threshold,
    ):
        # Anti-vacuity for the row above: at 899 the re-routable stream is
        # admitted, so the refusal at 900 is the shed threshold's doing and not
        # a blanket refusal of re-routable traffic. This is also the row that
        # fails if the comparison is ever written as ``>`` instead of ``>=``
        # in the wrong direction -- the shed line is inclusive of the threshold
        # and exclusive of everything under it.
        set_stream_cap(SHED_BAND_STREAM_CAP)
        set_shed_threshold(SHED_THRESHOLD_IN_BAND)
        stats = make_pool_stats_by_pool(
            non_durable_client_limit=8,
            non_durable_clients=STREAMS_BELOW_THE_SHED_THRESHOLD,
        )
        mock_connector.pool_stats_by_pool.return_value = stats

        assert verdicts_by_stream_class(guard) == (True, True)

    def test_both_classes_are_refused_at_the_cap(
        self,
        guard,
        mock_connector,
        make_pool_stats_by_pool,
        set_stream_cap,
        set_shed_threshold,
    ):
        # The hard bound is class-blind: at 1000 the pinned stream that was
        # still admitted at 900 is refused too. The shed threshold is left
        # configured at 900 here on purpose -- the cap must win over a shed
        # line that is also crossed, and it must win for BOTH classes.
        set_stream_cap(SHED_BAND_STREAM_CAP)
        set_shed_threshold(SHED_THRESHOLD_IN_BAND)
        stats = make_pool_stats_by_pool(
            non_durable_client_limit=8, non_durable_clients=SHED_BAND_STREAM_CAP
        )
        mock_connector.pool_stats_by_pool.return_value = stats

        assert verdicts_by_stream_class(guard) == (False, False)


class TestShedThresholdDoesNotTouchDurableAdmission:
    """
    SDD SR-3.7's scope clause, and the durable-untouched half of this Task's
    Success Criteria: the shed tier exists on the non-durable path only.

    Durable admission is single-tier -- gated on the durable pool's own stream
    budget, with no overflow band, no cap, and no class -- so the most
    aggressive shed threshold a configuration can produce must leave it
    admitting. Asserted at the same layer as
    ``test_durable_admission_ignores_a_cap_its_usage_already_exceeds``: a
    ``has_capacity(durable_pool=True)`` call whose durable pool has room.

    Both tests pass ``re_routable=True`` explicitly. The durable path ignores
    the argument entirely, so a guard that let the class leak across surfaces
    fails here rather than silently 503-ing durable RPCs for a non-durable
    pod's crowding.
    """

    def test_an_aggressive_shed_threshold_leaves_an_idle_durable_pool_admitting(
        self, guard, mock_connector, make_pool_stats_by_pool, set_shed_threshold
    ):
        # The shed threshold is configured below every pool bound, and the
        # non-durable pool is sitting on its own 100-stream capacity, which the
        # clamp makes the effective shed line -- so every re-routable
        # non-durable call against these same stats refuses. The durable pool
        # is idle, and idle is idle regardless.
        set_shed_threshold(SHED_THRESHOLD_BELOW_EVERY_POOL_BOUND)
        stats = make_pool_stats_by_pool(
            non_durable_clients=MAX_STREAMS_AT_LIMIT_1, durable_clients=0
        )
        mock_connector.pool_stats_by_pool.return_value = stats

        assert guard.has_capacity(durable_pool=True, re_routable=True) is True

    def test_an_aggressive_shed_threshold_leaves_a_busy_durable_pool_admitting(
        self, guard, mock_connector, make_pool_stats_by_pool, set_shed_threshold
    ):
        # The same aggressive shed line at a realistic durable load: 150 of the
        # durable pool's own 200 stream slots. The durable pool has room, so
        # the answer is yes; a shed tier that leaked onto this path would see
        # 150 over a shed line of 200 -- or, worse, over the non-durable pool's
        # 100 -- and refuse.
        set_shed_threshold(SHED_THRESHOLD_BELOW_EVERY_POOL_BOUND)
        stats = make_pool_stats_by_pool(
            non_durable_clients=MAX_STREAMS_AT_LIMIT_1,
            durable_client_limit=2,
            durable_clients=DURABLE_STREAMS_BELOW_CAPACITY,
        )
        mock_connector.pool_stats_by_pool.return_value = stats

        assert guard.has_capacity(durable_pool=True, re_routable=True) is True


class TestUnclassifiedCallersAreTreatedAsPinned:
    """
    SDD SR-3.7's default clause: a caller that names no class is PINNED.

    The default is the conservative side of the tier. Misclassifying a
    re-routable stream as pinned costs only band fairness; misclassifying a
    pinned stream as re-routable rejects traffic nothing can rescue, which is
    the exact failure PRD FR-11 exists to prevent.

    It is also the whole suite's safety net. Every pre-existing call site in
    this package -- and every call site in the service that has not been
    classified yet -- reaches the guard as a bare ``has_capacity()``, so if the
    default were "re-routable" a configured shed threshold would silently start
    refusing all of them. Pinning the default here is what makes it a contract
    rather than an accident of the signature.
    """

    def test_a_call_with_no_class_argument_is_admitted_above_the_shed_threshold(
        self,
        guard,
        mock_connector,
        make_pool_stats_by_pool,
        set_stream_cap,
        set_shed_threshold,
    ):
        # 950 streams sits in the range where the two classes disagree: above
        # the shed line of 900 and below the cap of 1000. A re-routable stream
        # is refused here (pinned by
        # ``TestShedThresholdRefusesReRoutableStreams``), so an admitting
        # verdict from a call that passes no class argument can only mean the
        # default resolved to pinned.
        set_stream_cap(SHED_BAND_STREAM_CAP)
        set_shed_threshold(SHED_THRESHOLD_IN_BAND)
        stats = make_pool_stats_by_pool(
            non_durable_client_limit=8,
            non_durable_clients=STREAMS_RESERVED_FOR_PINNED_STREAMS,
        )
        mock_connector.pool_stats_by_pool.return_value = stats

        assert guard.has_capacity() is True


class TestShedLogsDistinctlyFromTheCap:
    """
    JUSTIFIED LOGGING TESTS: the operator-facing half of SR-3.7.

    Justified in the sense ``test_memory_safe_stream_cap.py`` already documents
    for the cap line: the log record IS the contract here, not an
    implementation detail. The Epic 6 runbook's decision tree branches on which
    shed an operator is looking at, and the two remedies are opposite -- a
    class shed at the shed threshold is a healthy pod doing what it was
    configured to do (raise ``max_re_routable_streams_per_pod``, or accept it),
    while a cap shed means the pod is at its memory bound (more broker RAM, a
    lower prefetch, more replicas). A refusal an operator cannot attribute
    sends them to the wrong remedy, so the phrase, the level, and the fact that
    each refusal emits exactly ONE record are all pinned.

    This class is the single unconditional owner of the WARNING-versus-shed-
    INFO pairing. ``test_cap_shed_logs_the_cap_line_at_warning_and_says_nothing
    _else`` (in ``test_memory_safe_stream_cap.py``) retired the second half
    that used to contrast the cap line with non-durable pool exhaustion,
    because that call now admits and logs nothing (SDD SR-3.1 as amended).
    """

    @pytest.fixture
    def at_the_shed_threshold(self, make_pool_stats_by_pool):
        """The limit-8 pool sitting exactly on the shed line of 900."""
        return make_pool_stats_by_pool(
            non_durable_client_limit=8, non_durable_clients=SHED_THRESHOLD_IN_BAND
        )

    @pytest.fixture
    def at_the_cap(self, make_pool_stats_by_pool):
        """The same pool sitting on the cap of 1000, 100 streams higher."""
        return make_pool_stats_by_pool(
            non_durable_client_limit=8, non_durable_clients=SHED_BAND_STREAM_CAP
        )

    def test_a_class_shed_emits_only_the_shed_line_at_info(
        self,
        guard,
        mock_connector,
        set_stream_cap,
        set_shed_threshold,
        at_the_shed_threshold,
        caplog,
    ):
        # A class shed is a healthy, configured outcome on a pod that is not
        # near its memory bound, so it is INFO-grade, not a warning -- and it
        # carries all three band numbers, because the operator's next question
        # is whether to move the shed line and they cannot answer it without
        # knowing where the band's ends are.
        set_stream_cap(SHED_BAND_STREAM_CAP)
        set_shed_threshold(SHED_THRESHOLD_IN_BAND)
        mock_connector.pool_stats_by_pool.return_value = at_the_shed_threshold

        with caplog.at_level(logging.INFO, logger=capacity_guard_logger.name):
            guard.has_capacity(re_routable=True)

        assert [(record.levelno, record.getMessage()) for record in caplog.records] == [
            (
                logging.INFO,
                f"Capacity check: shedding re-routable stream at the shed "
                f"threshold (streams: {SHED_THRESHOLD_IN_BAND}, "
                f"shed threshold: {SHED_THRESHOLD_IN_BAND}, "
                f"soft threshold: {MAX_STREAMS_AT_LIMIT_8}, "
                f"hard bound: {SHED_BAND_STREAM_CAP})",
            )
        ]

    def test_a_cap_shed_emits_only_the_cap_line_at_warning(
        self,
        guard,
        mock_connector,
        set_stream_cap,
        set_shed_threshold,
        at_the_cap,
        caplog,
    ):
        # The same re-routable caller, 100 streams higher, with the shed line
        # still configured at 900 and therefore also crossed. The cap check
        # runs first precisely so this reads as a memory event: an operator
        # must see the WARNING, not an INFO that would send them to adjust a
        # threshold that is not what refused.
        set_stream_cap(SHED_BAND_STREAM_CAP)
        set_shed_threshold(SHED_THRESHOLD_IN_BAND)
        mock_connector.pool_stats_by_pool.return_value = at_the_cap

        with caplog.at_level(logging.INFO, logger=capacity_guard_logger.name):
            guard.has_capacity(re_routable=True)

        assert [(record.levelno, record.getMessage()) for record in caplog.records] == [
            (
                logging.WARNING,
                f"Capacity check: memory-safe stream cap reached "
                f"(streams: {SHED_BAND_STREAM_CAP}, cap: {SHED_BAND_STREAM_CAP})",
            )
        ]

    def test_the_two_shed_reasons_do_not_produce_the_same_message(
        self,
        guard,
        mock_connector,
        set_stream_cap,
        set_shed_threshold,
        at_the_shed_threshold,
        at_the_cap,
        caplog,
    ):
        # The property the two tests above cannot state on their own: over one
        # logger, in one test, the two refusals are DISTINGUISHABLE. The levels
        # are already pinned above, so this asserts on the text -- the stricter
        # of the two forms, since a future author who collapses the two call
        # sites into one shared line fails here even if the levels still
        # differ.
        set_stream_cap(SHED_BAND_STREAM_CAP)
        set_shed_threshold(SHED_THRESHOLD_IN_BAND)

        with caplog.at_level(logging.INFO, logger=capacity_guard_logger.name):
            mock_connector.pool_stats_by_pool.return_value = at_the_shed_threshold
            guard.has_capacity(re_routable=True)
            shed_message = caplog.records[-1].getMessage()
            mock_connector.pool_stats_by_pool.return_value = at_the_cap
            guard.has_capacity(re_routable=True)
            cap_message = caplog.records[-1].getMessage()

        assert shed_message != cap_message


class TestShedUnderTheIncomputableCapFallback:
    """
    SDD SR-3.7's documented exception, at the guard layer: under the
    incomputable-cap fallback the refusal is CLASS-BLIND.

    When the prefetch is 0 the per-stream broker footprint is undefined, no cap
    can be computed, and the non-durable pool's own bound becomes the hard
    bound so admission stays bounded by a real number (SR-3.5's always-on
    invariant, satisfied by falling back rather than falling through). The pool
    bound and the soft threshold are the SAME number there, so the overflow
    band is degenerate: there is no room between them to reserve for pinned
    streams, the shed threshold re-anchors onto the hard bound, and both
    classes refuse at that one value. That is the documented exception to PRD
    FR-5, and the price of never running unbounded on a pod whose memory cost
    per stream is unknown.

    Both tests configure an aggressive shed threshold of 400, far below the
    pool bound. If the degenerate band did not re-anchor it, that number would
    refuse re-routable streams 400 deep into a pool that is still admitting
    pinned ones -- so the class-blindness asserted here is a real outcome of
    the re-anchor and not a vacuous one.

    The ``no_stream_memory_cap`` fixture drives the real production route to a
    None cap through the prefetch setting rather than stubbing the cap
    function, which is what makes these pins on the fallback rather than
    restatements of the guard's own branch.
    """

    @pytest.mark.parametrize(
        "total_client_count, expected",
        [
            pytest.param(
                MAX_STREAMS_AT_LIMIT_8 - 1, (True, True), id="799-of-800-streams"
            ),
            pytest.param(
                MAX_STREAMS_AT_LIMIT_8, (False, False), id="800-of-800-streams"
            ),
        ],
    )
    def test_both_classes_receive_the_same_verdict_under_the_fallback(
        self,
        guard,
        mock_connector,
        make_pool_stats_by_pool,
        no_stream_memory_cap,
        set_shed_threshold,
        total_client_count,
        expected,
    ):
        # Both halves of each pair are written out as literals: below the pool
        # bound both classes are admitted, and AT it both are refused -- a
        # pinned stream included, which is the FR-5 exception. There is no
        # stream count under this fallback at which the two classes disagree,
        # because there is no band for them to disagree in.
        set_shed_threshold(SHED_THRESHOLD_BELOW_THE_POOL_BOUND)
        stats = make_pool_stats_by_pool(
            non_durable_client_limit=8, non_durable_clients=total_client_count
        )
        mock_connector.pool_stats_by_pool.return_value = stats

        assert verdicts_by_stream_class(guard) == expected

    def test_the_fallback_refusal_says_pool_exhausted_and_never_the_shed_line(
        self,
        guard,
        mock_connector,
        make_pool_stats_by_pool,
        no_stream_memory_cap,
        set_shed_threshold,
        caplog,
    ):
        # The operator-facing half of the same exception, and the reason this
        # is not just a verdict test: a re-routable caller refused at the
        # fallback bound must be told the POOL is exhausted, because the
        # remedy is capacity, not the shed threshold they configured at 400.
        # Emitting the shed line here would point them at a knob that cannot
        # move this refusal. The record list is asserted whole, so "no shed
        # INFO line" is stated rather than inferred.
        #
        # Records are filtered to the guard's own logger: the fallback path
        # necessarily also emits the unbounded-prefetch WARNING from
        # ``stream_memory_cap``, which is that module's contract and is pinned
        # in ``tests/app/lib/rabbitmq/test_stream_memory_cap.py``.
        set_shed_threshold(SHED_THRESHOLD_BELOW_THE_POOL_BOUND)
        stats = make_pool_stats_by_pool(
            non_durable_client_limit=8, non_durable_clients=MAX_STREAMS_AT_LIMIT_8
        )
        mock_connector.pool_stats_by_pool.return_value = stats

        with caplog.at_level(logging.INFO, logger=capacity_guard_logger.name):
            guard.has_capacity(re_routable=True)

        guard_records = [
            record
            for record in caplog.records
            if record.name == capacity_guard_logger.name
        ]

        assert [(record.levelno, record.getMessage()) for record in guard_records] == [
            (
                logging.INFO,
                f"Capacity check: {NON_DURABLE} pool exhausted "
                f"(streams in use: {MAX_STREAMS_AT_LIMIT_8}, "
                f"max streams: {MAX_STREAMS_AT_LIMIT_8})",
            )
        ]
