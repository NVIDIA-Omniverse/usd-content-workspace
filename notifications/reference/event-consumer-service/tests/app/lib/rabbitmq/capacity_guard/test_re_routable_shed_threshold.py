# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest

from notification_common.config.common_settings import (
    CommonSettings,
    common_settings,
)

from app.config import settings
from app.lib.rabbitmq import stream_memory_cap
from app.lib.rabbitmq.capacity_guard import re_routable_shed_threshold
from tests.app.lib.rabbitmq.capacity_guard.samples import MAX_STREAMS_AT_LIMIT_8

# --- Shed-threshold clamp arithmetic (Epic 7, Task 2) ------------------------
#
# ``re_routable_shed_threshold()`` on its own: arithmetic over three inputs --
# the soft threshold, the hard bound, and the operator override -- with no
# guard, no pool stats, and no admission verdict in between. The behavioral
# classes in ``test_shed_threshold.py`` deliberately configure a shed line
# strictly inside the band so the clamp never moves it, and say so; this is the
# one place the clamp itself is pinned, so a formula change lands here and
# nowhere else.
#
# Every expectation below is a literal reasoned from that row's own three
# inputs. No test here re-evaluates the clamp expression, because a test that
# recomputes a formula agrees with the formula whatever the formula says.
#
# The rows are pure arithmetic and pass their bounds in directly, which is what
# lets them state bands the fixtures cannot express -- notably the inverted one.
# Only the two rows whose INPUT is itself a production number reach for
# plumbing: the incomputable-cap fallback (driven through the real prefetch-0
# route) and the shipped-default pin (driven through the real cap computation).

# The band the in-band rows clamp into. Both ends are the numbers the
# behavioral classes in ``test_shed_threshold.py`` run on -- the limit-8 pool's
# 800-stream packing product under a hard bound of 1000 -- so the two halves of
# the tier are reasoned about on one band.
CLAMP_SOFT_THRESHOLD = 800
CLAMP_HARD_BOUND = 1000

# Overrides outside that band, one on each side, each far enough out that a
# clamp applied in the wrong direction cannot land on the expected answer by
# coincidence.
OVERRIDE_BELOW_THE_SOFT_THRESHOLD = 500
OVERRIDE_ABOVE_THE_HARD_BOUND = 5000

# Overrides one stream inside each end of the band. They are the rows that
# separate ``<`` from ``<=`` in either comparison: an off-by-one at the bottom
# moves 801 and leaves 999 alone, and one at the top does the reverse.
OVERRIDE_JUST_INSIDE_THE_SOFT_THRESHOLD = 801
OVERRIDE_JUST_INSIDE_THE_HARD_BOUND = 999

# A band with an ODD width (800..1001, 201 wide), used to pin the direction the
# unset-override midpoint rounds. Floor division puts it at 900; rounding up
# would put it at 901.
ODD_WIDTH_BAND_HARD_BOUND = 1001
ODD_WIDTH_BAND_MIDPOINT = 900

# A degenerate band: the soft threshold and the hard bound are the same number,
# reachable whenever the computed cap lands exactly on the packing product.
DEGENERATE_BAND_VALUE = 300

# A WIDTH-1 band: the hard bound is exactly one stream above the soft threshold.
# The floor-division midpoint degenerates here to the soft threshold itself
# (800 + (801 - 800) // 2 = 800 + 0 = 800), so an unset override sheds
# re-routable traffic right at the packing product.
WIDTH_1_BAND_SOFT_THRESHOLD = 800
WIDTH_1_BAND_HARD_BOUND = 801

# An INVERTED band: a soft threshold of 800 ABOVE a hard bound of 118. This is
# the SR-3.5 operator-set-absolute-cap case -- an operator may cap the pod below
# the packing product outright when pod compute rather than broker memory is the
# binding constraint. It is NO LONGER the shipped configuration: at the packed
# defaults the computed cap is 3,342 (prefetch 15), well ABOVE the 800 packing
# product, so the shipped band is not inverted. The synthetic 800/118 numbers
# are kept because the resolver's inverted-band behavior still needs covering.
INVERTED_BAND_SOFT_THRESHOLD = 800
INVERTED_BAND_HARD_BOUND = 118

# The non-durable pool bound under the incomputable-cap fallback, where it is
# both the soft threshold and the hard bound.
FALLBACK_POOL_BOUND = MAX_STREAMS_AT_LIMIT_8

# Overrides spanning that fallback bound -- under it, on it, and over it.
OVERRIDE_UNDER_THE_FALLBACK_BOUND = 400
OVERRIDE_OVER_THE_FALLBACK_BOUND = 1600

# The shipped configuration's band and the shed line the shipped default puts in it. The
# soft threshold is the shipped PACKED packing product (``rabbitmq_channel_pool_size``
# 100 x the flipped ``rabbitmq_channel_client_limit`` 8 = 800), the hard bound is the
# cap computed at the shipped budget, prefetch 15 and replica count -- 3,342, the number
# pinned in ``tests/app/lib/rabbitmq/test_stream_memory_cap.py`` -- and 2,071 is the
# midpoint of 800..3,342 that an unset override lands on. Hand-check (not computed in
# code): 800 + (3342 - 800) // 2 = 800 + 1271 = 2071. That 2,071 is the number Task 6's
# operator docs and the Epic 6 runbook quote (the runbook currently quotes the pre-flip
# 109), so it is written here as a literal rather than derived.
SHIPPED_SOFT_THRESHOLD = 800
SHIPPED_SHED_THRESHOLD = 2071


class TestReRoutableShedThreshold:
    """
    The shed threshold's own arithmetic: the operator override clamped into
    ``[soft threshold, hard bound]``, and the default that sits in the middle.

    Neither end of the band is knowable when settings are validated -- the soft
    threshold comes from live pool stats and the hard bound from the prefetch,
    budget and replica settings -- so an out-of-band value is ACCEPTED and moved
    at admission rather than rejected at startup (SDD SR-3.7). That makes the
    clamp the only thing standing between a plausible-looking configmap line and
    a shed line that refuses traffic the pod would otherwise have carried, which
    is why it is pinned at both ends, inside, and in both collapsed bands.

    Two of the clamped results are load-bearing postures rather than mere
    corrections:

    - ``shed == soft threshold`` is the floor. The shed tier lives in the
      OVERFLOW band; a shed line under the packing product would refuse
      re-routable streams the pod admitted happily before the band existed,
      turning an availability feature into a regression.
    - ``shed == hard bound`` is a supported configuration, not an error
      (SR-3.7 audit addition (c)): it disables the shed tier for a fleet with
      nowhere to re-route to -- a single-replica deployment, or one that is
      uniformly hot -- and every class then refuses together at the cap.
    """

    @pytest.fixture
    def fallback_hard_bound(self, no_stream_memory_cap):
        """
        The hard bound the guard hands the resolver when the cap is incomputable.

        Produced the way production produces it: ``no_stream_memory_cap``
        configures the prefetch of 0 that leaves the per-stream footprint
        undefined, ``memory_safe_stream_cap()`` really returns None over that
        configuration, and the non-durable pool's own bound takes the cap's
        place (SDD SR-3.7 audit addition (b), Epic audit note 4). A stubbed
        None would prove nothing about the route that produces it, so the
        precondition is asserted here rather than assumed.

        :returns: The pool bound, standing in for the cap.
        """
        assert stream_memory_cap.memory_safe_stream_cap() is None

        return FALLBACK_POOL_BOUND

    @pytest.fixture
    def shipped_hard_bound(self, mocker):
        """
        The hard bound at the shipped configuration, with BOTH operator
        overrides cleared and the computed-cap inputs pinned to their DECLARED
        defaults.

        Clearing ``max_non_durable_streams_per_pod`` undoes the autouse
        neutralizer in ``tests/app/conftest.py`` so the cap is really computed
        from the shipped budget, prefetch and replica count instead of being
        read back off a fixture; clearing ``max_re_routable_streams_per_pod``
        is what puts the resolver on its default branch at all. Without both,
        the shipped-default pin would assert on fixture values and could not
        catch the regression it exists to catch.

        The three computed-cap inputs (prefetch, budget, replica divisor) are
        additionally patched to their DECLARED defaults, read from ``model_fields``
        rather than the resolved settings: an untracked developer ``.env`` can set any
        of them (the hazard ``tests/app/lib/rabbitmq/test_stream_memory_cap.py``
        documents), which would make this pin machine-dependent. The cap is still
        genuinely COMPUTED -- from pinned inputs, not stubbed.

        :returns: The computed memory-safe stream cap at shipped defaults.
        """
        mocker.patch.object(settings.settings, "max_re_routable_streams_per_pod", None)
        mocker.patch.object(settings.settings, "max_non_durable_streams_per_pod", None)
        mocker.patch.object(
            common_settings,
            "rabbitmq_channel_prefetch_count",
            CommonSettings.model_fields["rabbitmq_channel_prefetch_count"].default,
        )
        mocker.patch.object(
            settings.settings,
            "broker_stream_memory_budget_mib",
            settings.Settings.model_fields["broker_stream_memory_budget_mib"].default,
        )
        mocker.patch.object(
            settings.settings,
            "scaler_max_replicas",
            settings.Settings.model_fields["scaler_max_replicas"].default,
        )

        return stream_memory_cap.memory_safe_stream_cap()

    def test_an_override_below_the_soft_threshold_resolves_up_to_it(
        self, set_shed_threshold
    ):
        # A shed line of 500 under a packing product of 800 would shed
        # re-routable streams 300 deep inside the density the pool is
        # PROVISIONED to pack at -- traffic the pod admitted before the
        # overflow band existed. The shed tier is a rule about the band, so the
        # floor is the band's own bottom: 800.
        set_shed_threshold(OVERRIDE_BELOW_THE_SOFT_THRESHOLD)

        assert re_routable_shed_threshold(CLAMP_SOFT_THRESHOLD, CLAMP_HARD_BOUND) == 800

    def test_an_override_above_the_hard_bound_resolves_down_to_it(
        self, set_shed_threshold
    ):
        # A shed line of 5000 over a hard bound of 1000 is unreachable: every
        # class already refuses at 1000, so nothing would ever be measured
        # against it. Rather than leave a dead number configured, the clamp
        # resolves it onto the bound, which is the same value an operator gets
        # by asking for the shed tier off -- a supported posture per SR-3.7
        # audit addition (c), and therefore a resolved value rather than an
        # error.
        set_shed_threshold(OVERRIDE_ABOVE_THE_HARD_BOUND)

        assert (
            re_routable_shed_threshold(CLAMP_SOFT_THRESHOLD, CLAMP_HARD_BOUND) == 1000
        )

    @pytest.mark.parametrize(
        "override, expected",
        [
            pytest.param(
                OVERRIDE_JUST_INSIDE_THE_SOFT_THRESHOLD, 801, id="801-just-above-800"
            ),
            pytest.param(
                OVERRIDE_JUST_INSIDE_THE_HARD_BOUND, 999, id="999-just-below-1000"
            ),
        ],
    )
    def test_an_override_inside_the_band_passes_through_untouched(
        self, set_shed_threshold, override, expected
    ):
        # Both ends of the open interval, one stream in from each. An off-by-one
        # in the lower comparison moves the 801 row and leaves 999 alone; one in
        # the upper comparison does the reverse -- so exactly one row flips,
        # which names the broken end.
        set_shed_threshold(override)

        assert (
            re_routable_shed_threshold(CLAMP_SOFT_THRESHOLD, CLAMP_HARD_BOUND)
            == expected
        )

    def test_an_unset_override_lands_on_the_midpoint_without_rounding_up(
        self, set_shed_threshold
    ):
        # Unset means "split the band evenly between the two classes". Over the
        # 800..1001 band, 201 wide, the exact midpoint is 900.5, and the answer
        # is 900: the midpoint floors, so it can never step past the hard bound
        # on an odd-width band and turn the shed tier into a second hard
        # refusal.
        set_shed_threshold(None)

        assert (
            re_routable_shed_threshold(CLAMP_SOFT_THRESHOLD, ODD_WIDTH_BAND_HARD_BOUND)
            == ODD_WIDTH_BAND_MIDPOINT
        )

    def test_a_width_1_band_sheds_at_the_soft_threshold_when_unset(
        self, set_shed_threshold
    ):
        # The operationally load-bearing case the settings description now warns
        # about (see max_re_routable_streams_per_pod's Field description): on a
        # band one stream wide the floor-division midpoint is the soft threshold
        # itself, so an operator who sets nothing sheds re-routable traffic right
        # at the packing product -- the shed tier is effectively at the soft
        # threshold. 800 + (801 - 800) // 2 = 800.
        set_shed_threshold(None)

        assert (
            re_routable_shed_threshold(
                WIDTH_1_BAND_SOFT_THRESHOLD, WIDTH_1_BAND_HARD_BOUND
            )
            == WIDTH_1_BAND_SOFT_THRESHOLD
        )

    @pytest.mark.parametrize(
        "override",
        [
            pytest.param(None, id="unset"),
            pytest.param(100, id="below-the-band"),
            pytest.param(DEGENERATE_BAND_VALUE, id="on-the-band"),
            pytest.param(900, id="above-the-band"),
        ],
    )
    def test_a_degenerate_band_collapses_every_override_onto_its_one_value(
        self, set_shed_threshold, override
    ):
        # When the computed cap lands exactly on the packing product there is no
        # overflow band to reserve, so there is nothing for the shed line to be
        # except that single value -- for every configured input, the unset one
        # included. The unset row is the one that matters most: a midpoint taken
        # over a zero-width band is 300 too, but only because the collapse
        # happens BEFORE the override is ever read.
        set_shed_threshold(override)

        assert (
            re_routable_shed_threshold(DEGENERATE_BAND_VALUE, DEGENERATE_BAND_VALUE)
            == 300
        )

    @pytest.mark.parametrize(
        "override",
        [
            pytest.param(None, id="unset"),
            pytest.param(50, id="below-the-hard-bound"),
            pytest.param(400, id="between-the-hard-bound-and-the-soft-threshold"),
            pytest.param(900, id="above-the-soft-threshold"),
        ],
    )
    def test_an_inverted_band_resolves_every_override_to_the_hard_bound(
        self, set_shed_threshold, override
    ):
        # The ordering pathology: a soft threshold of 800 ABOVE a hard bound of
        # 118 (an operator's absolute cap set below the packing product because
        # pod compute binds first -- NOT the shipped configuration, whose packed
        # cap of 3,342 sits above the 800 product and does not invert).
        # Every row resolves to 118, which is both halves of what this case
        # needs: deterministic, and never ABOVE the hard bound. The unset row is
        # the trap -- a midpoint over an inverted band takes a negative width,
        # 800 + (118 - 800) // 2 = 459, a shed line 341 streams past a bound at
        # which everything already refuses.
        set_shed_threshold(override)

        assert (
            re_routable_shed_threshold(
                INVERTED_BAND_SOFT_THRESHOLD, INVERTED_BAND_HARD_BOUND
            )
            == 118
        )

    @pytest.mark.parametrize(
        "override",
        [
            pytest.param(OVERRIDE_UNDER_THE_FALLBACK_BOUND, id="400-under-the-bound"),
            pytest.param(FALLBACK_POOL_BOUND, id="800-on-the-bound"),
            pytest.param(OVERRIDE_OVER_THE_FALLBACK_BOUND, id="1600-over-the-bound"),
        ],
    )
    def test_the_incomputable_cap_re_anchors_the_clamp_onto_the_pool_bound(
        self, set_shed_threshold, fallback_hard_bound, override
    ):
        # With no computable cap the pool bound takes the cap's place as the
        # clamp's upper end -- and it is ALSO the soft threshold, so the band is
        # degenerate and every configured override, wherever it sits, resolves
        # to that one number. There is deliberately no "passes through" row
        # here: the interval to pass through in is empty.
        #
        # That is the arithmetic half of the class-blind fallback refusal (PRD
        # FR-5's documented exception): the class shed is structurally
        # unreachable on this path, so a 400 an operator configured cannot bite
        # 400 streams into a pool that is still admitting pinned traffic.
        set_shed_threshold(override)

        assert (
            re_routable_shed_threshold(FALLBACK_POOL_BOUND, fallback_hard_bound) == 800
        )

    def test_the_shipped_default_resolves_to_the_shipped_shed_line(
        self, shipped_hard_bound
    ):
        # The pin on the shipped number, in the same spirit as the shipped-cap pin of
        # 118 in ``tests/app/lib/rabbitmq/test_stream_memory_cap.py``: at the shipped
        # packing product of 100 streams (pool size 100 x client limit 1) under the
        # shipped computed cap, an operator who configures nothing gets a shed line of
        # 109. Both inputs are real -- the cap is computed here, not patched -- so a
        # change to the budget, the prefetch, the replica divisor, or the midpoint rule
        # moves this number and fails here, which is what stops the docs and the runbook
        # quoting a shed line the code no longer produces.
        assert (
            re_routable_shed_threshold(SHIPPED_SOFT_THRESHOLD, shipped_hard_bound)
            == SHIPPED_SHED_THRESHOLD
        )
