# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
import pytest_asyncio

from notification_common.scaler.scaler_settings import scaler_settings
from tests.scaler.scenario_harness import (
    CHANNEL_UNIT_POD_CAPACITY,
    POD_READY_AFTER_SECONDS,
    POD_VISIBLE_AFTER_SECONDS,
    STREAM_UNIT_POD_CAPACITY,
    LoadPoint,
    ScenarioDriver,
    TickRecord,
    shipped_default,
)
from tests.scaler.autoscaler_scenarios.conftest import (
    BASELINE_STREAMS,
    CLIFF_STREAMS,
    COLD_POLL,
    DOWN_COOLDOWN,
    GATED_BOOT_VISIBLE_AFTER,
    MIN_CAPACITY,
    MIN_REPLICAS,
    STABILIZATION,
    STREAM_UNIT_MIN_CAPACITY,
    TROUGH_STREAMS,
    UP_COOLDOWN,
    WINDOW,
    events_in,
    scale_downs,
    scale_ups,
    ticks_in,
)

# Every test here drives the async iteration seam.
pytestmark = pytest.mark.asyncio

# Settings-derived offsets only this module reads. The shared ones, and why
# none of them is a literal, are in this package's ``conftest.py``.
MAX_REPLICAS = shipped_default("scaler_max_replicas")
HOT_POLL = shipped_default("scaler_poll_interval_hot_seconds")

# ---------------------------------------------------------------------------
# 1. The incident timeline, as data: the ramp, the peak and the phases. The
# figures the other scenario modules share, and the provenance of all of them,
# are in this package's ``conftest.py``.
# ---------------------------------------------------------------------------

# The step-jump ramp: one desktop client's scene load -- incident record,
# "a 322->500->600 step in ~30 s".
RAMP_STREAMS = (322, 500, 600)

# The directly-logged peak -- incident record, `Capacity: 600/480 used`.
PEAK_STREAMS = RAMP_STREAMS[-1]

# Phase A -- baseline, held past max(window, stabilization) so the fleet enters
# the burst fully warmed: no window amnesia, no stabilization residue.
# Deliberately NOT held past the scale-down cooldown. A fleet warmed past
# 1800 s at this baseline is scale-down eligible on every Phase-A tick and
# would legitimately shed a pod BEFORE the burst even starts, which is neither
# what the incident showed nor what this replay is about; an un-elapsed
# scale-down cooldown at burst onset is the realistic entry condition.
PHASE_A_START = 0.0
PHASE_A_SECONDS = max(WINDOW, STABILIZATION) + 4 * COLD_POLL

# Phase B -- the step-jump ramp, one step per cold poll so every step of the
# ~30 s ramp is sampled at least once whatever the adaptive cadence does.
PHASE_B_START = PHASE_A_START + PHASE_A_SECONDS
RAMP_STEP_SECONDS = COLD_POLL
PHASE_B_SECONDS = len(RAMP_STREAMS) * RAMP_STEP_SECONDS

# Phase C -- the cliff. CONSTRUCTED rather than measured as a single trace:
# the record reports the 600 peak and the 140->10 cliff as two independent
# measurements. The peak is carried in from Phase B, then the load steps down
# through 140 to 10 inside the measured "under 15 s".
PHASE_C_START = PHASE_B_START + PHASE_B_SECONDS
CLIFF_STEP_SECONDS = 12.0
PHASE_C_SECONDS = 2 * CLIFF_STEP_SECONDS + COLD_POLL / 2

# Phase D -- the oscillation hour: the load returns and cliffs again, over and
# over, inside the same load phase.
#
# Each trough is SHORTER than scaler_scale_down_window_seconds. That is what
# the measured shape actually was -- tens of seconds, not minutes -- and it is
# precisely the property that makes the min-over-window damping the thing
# under test: every trailing window still contains a peak sample, so the
# window minimum never clears the deadband however often the load collapses.
# Peak and trough are whole multiples of the cold poll interval so each one is
# sampled even when the cadence is at its slowest.
PHASE_D_START = PHASE_C_START + PHASE_C_SECONDS
PHASE_D_PEAK_SECONDS = 4 * COLD_POLL
PHASE_D_TROUGH_SECONDS = 2 * COLD_POLL
PHASE_D_CYCLE_SECONDS = PHASE_D_PEAK_SECONDS + PHASE_D_TROUGH_SECONDS

# Run the oscillation past the process-start-anchored scale-down cooldown plus
# a full window beyond it, so the phase contains ticks on which nothing but
# the window minimum is left to refuse a scale-down. Without that, a "no
# scale-down during the burst" claim would pass on the cooldown alone.
PHASE_D_CYCLES = int(
    -(-(DOWN_COOLDOWN + WINDOW - PHASE_D_START) // PHASE_D_CYCLE_SECONDS)
)
PHASE_D_SECONDS = PHASE_D_CYCLES * PHASE_D_CYCLE_SECONDS

# Phase E -- the quiet tail. Load settles back to baseline and stays there for
# two scale-down cooldowns, so a LEGITIMATE convergence is allowed to happen
# and can be checked for monotonicity and cooldown spacing.
PHASE_E_START = PHASE_D_START + PHASE_D_SECONDS
PHASE_E_SECONDS = 2 * DOWN_COOLDOWN
REPLAY_END = PHASE_E_START + PHASE_E_SECONDS


def _incident_load() -> list[LoadPoint]:
    """
    Build the shared incident timeline.

    :return: The fleet-wide demand steps for Phases A-E, in time order
    """
    points = [LoadPoint(PHASE_A_START, BASELINE_STREAMS)]
    for step, streams in enumerate(RAMP_STREAMS):
        points.append(LoadPoint(PHASE_B_START + step * RAMP_STEP_SECONDS, streams))
    for step, streams in enumerate(CLIFF_STREAMS):
        points.append(LoadPoint(PHASE_C_START + step * CLIFF_STEP_SECONDS, streams))
    for cycle in range(PHASE_D_CYCLES):
        cycle_start = PHASE_D_START + cycle * PHASE_D_CYCLE_SECONDS
        points.append(LoadPoint(cycle_start, PEAK_STREAMS))
        trough_start = cycle_start + PHASE_D_PEAK_SECONDS
        points.append(LoadPoint(trough_start, TROUGH_STREAMS))
    points.append(LoadPoint(PHASE_E_START, BASELINE_STREAMS))
    return points


INCIDENT_LOAD: list[LoadPoint] = _incident_load()

# The phases, for the sampling self-check and for scoping assertions.
PHASES = (
    ("A-baseline", PHASE_A_START, PHASE_B_START),
    ("B-ramp", PHASE_B_START, PHASE_C_START),
    ("C-cliff", PHASE_C_START, PHASE_D_START),
    ("D-oscillation", PHASE_D_START, PHASE_E_START),
    ("E-tail", PHASE_E_START, REPLAY_END),
)

# ---------------------------------------------------------------------------
# Replay arms. What each arm varies and why, and the values the arms share
# with the other scenario modules, are in this package's ``conftest.py``.
# ---------------------------------------------------------------------------

# The top of the incident's measured 2<->4 replica flapping band, and the
# fleet the burst is entered with at channel-unit capacity.
INCIDENT_FLAP_BAND_TOP = 4

# Floor headroom for the stream-unit arm: three pods' worth, so the fleet has
# somewhere to converge to and the convergence claims are not answered by the
# replica floor alone.
STREAM_UNIT_FLOOR_HEADROOM = 3

# The channel-unit arms' scale-up threshold: the shipped default, so a later
# default change flows through without a literal here. The stream-unit arm's
# retuned threshold, and why it differs, are in this package's ``conftest.py``.
CHANNEL_UNIT_MIN_CAPACITY = MIN_CAPACITY

CHANNEL_UNIT_ARM = (
    CHANNEL_UNIT_POD_CAPACITY,
    INCIDENT_FLAP_BAND_TOP,
    GATED_BOOT_VISIBLE_AFTER,
    CHANNEL_UNIT_MIN_CAPACITY,
)
CHANNEL_UNIT_LATE_ARM = (
    CHANNEL_UNIT_POD_CAPACITY,
    INCIDENT_FLAP_BAND_TOP,
    POD_VISIBLE_AFTER_SECONDS,
    CHANNEL_UNIT_MIN_CAPACITY,
)
# The visibility profile is immaterial on the stream-unit arm: even at the
# retuned 800 threshold the burst never drives availability below the minimum
# (600 concurrent streams are sub-one-pod at 720 per pod), so it never scales up
# and no pod ever boots.
STREAM_UNIT_ARM = (
    STREAM_UNIT_POD_CAPACITY,
    MIN_REPLICAS + STREAM_UNIT_FLOOR_HEADROOM,
    POD_VISIBLE_AFTER_SECONDS,
    STREAM_UNIT_MIN_CAPACITY,
)

REPLAY_ARMS = [CHANNEL_UNIT_ARM, CHANNEL_UNIT_LATE_ARM, STREAM_UNIT_ARM]
REPLAY_ARM_IDS = [
    "channel-unit-gated-boot",
    "channel-unit-late-visibility",
    "stream-unit-gated-boot",
]

# The channel-unit arm polls hot through most of the burst, so a whole replay
# costs far more iterations than it has phases.
REPLAY_MAX_TICKS = 4000


def unrefusable_ticks(
    driver: ScenarioDriver, start: float, end: float
) -> list[TickRecord]:
    """
    Ticks the legacy rule would have scaled down on, for its own reason.

    The strengthened non-vacuity discriminator: eligible under the old
    predicate, above the replica floor, and past the process-start-anchored
    scale-down cooldown -- so neither the floor nor the cooldown can be the
    reason nothing happened, and only the smoothing window is left.

    :param driver: The driver that ran the scenario
    :param start: Inclusive lower bound, in seconds since t0
    :param end: Exclusive upper bound, in seconds since t0
    :return: The discriminating ticks, oldest first
    """
    return [
        record
        for record in ticks_in(driver, start, end)
        if record.unsmoothed_scale_down_eligible
        and record.replicas > MIN_REPLICAS
        and record.t >= DOWN_COOLDOWN
    ]


@pytest_asyncio.fixture
async def replay(request, mocker, scenario) -> ScenarioDriver:
    """
    Drive the whole incident timeline at one arm's capacity and fleet.

    Parameterized indirectly with a
    ``(pod_capacity, initial_replicas, visible_after, min_available_capacity)``
    tuple. The per-arm ``min_available_capacity`` is patched over the shipped
    default that ``scenario_settings`` (pulled in via ``scenario``) has already
    pinned, so the stream-unit arm re-drives the incident at the chart's
    retuned threshold while the channel-unit arms stay at the shipped default
    -- the same per-arm ``mocker.patch.object`` idiom ``restart_driver`` and
    ``undamped_settings`` use. The autoscaler reads ``scaler_settings`` live at
    decision time, and the harness computes each ``TickRecord``'s predicate
    flags against the same live value, so the override flows through both.
    """
    pod_capacity, initial_replicas, visible_after, min_capacity = request.param
    mocker.patch.object(scaler_settings, "scaler_min_available_capacity", min_capacity)
    driver = scenario(
        pod_capacity=pod_capacity,
        load=INCIDENT_LOAD,
        initial_replicas=initial_replicas,
        visible_after=visible_after,
    )

    await driver.run_until(REPLAY_END, max_ticks=REPLAY_MAX_TICKS)
    return driver


class TestIncidentTimeline:
    """
    The dataset's own preconditions, which the replay claims depend on.

    Declared as tests rather than as comments because they are derived from
    settings that later tuning is expected to change: a retune that inverts
    one of these relationships silently turns a replay claim vacuous, and
    should fail here instead.

    These five are synchronous checks over module constants; they carry the
    module's asyncio marker only because it is applied module-wide.
    """

    async def test_the_troughs_are_shorter_than_the_smoothing_window(self):
        assert PHASE_D_TROUGH_SECONDS < WINDOW

    async def test_the_oscillation_outlasts_the_scale_down_cooldown(self):
        assert PHASE_E_START >= DOWN_COOLDOWN + WINDOW

    async def test_the_baseline_outlasts_the_window_and_the_stabilization(self):
        assert PHASE_A_SECONDS > max(WINDOW, STABILIZATION)

    async def test_the_baseline_stops_short_of_the_scale_down_cooldown(self):
        assert PHASE_B_START < DOWN_COOLDOWN

    async def test_the_tail_spans_two_scale_down_cooldowns(self):
        assert PHASE_E_SECONDS >= 2 * DOWN_COOLDOWN


@pytest.mark.parametrize("replay", REPLAY_ARMS, ids=REPLAY_ARM_IDS, indirect=True)
class TestIncidentLoadShapeReplay:
    """
    The capacity-invariant structural claims, asserted at every arm.

    None of these encode a replica sequence: they are properties of the shape
    of the trajectory, which is what the autoscaler hardening actually
    promises.
    """

    async def test_every_phase_is_sampled(self, replay):
        assert all(ticks_in(replay, start, end) for _, start, end in PHASES)

    async def test_every_oscillation_trough_is_sampled(self, replay):
        troughs = [
            (
                PHASE_D_START + cycle * PHASE_D_CYCLE_SECONDS + PHASE_D_PEAK_SECONDS,
                PHASE_D_START + (cycle + 1) * PHASE_D_CYCLE_SECONDS,
            )
            for cycle in range(PHASE_D_CYCLES)
        ]

        assert all(ticks_in(replay, start, end) for start, end in troughs)

    async def test_the_fleet_never_reverses_direction_twice(self, replay):
        # The headline claim in one observable: the fleet grows, then
        # once the load is durably gone it shrinks. It never reverses twice.
        assert replay.direction_changes() <= 1

    async def test_no_scale_down_inside_a_stabilization_window(self, replay):
        forbidden = [
            event
            for up in scale_ups(replay)
            for event in events_in(replay, up.t, up.t + STABILIZATION)
            if event.direction == "down"
        ]

        assert forbidden == []

    async def test_the_tail_converges(self, replay):
        assert scale_downs(replay)

    async def test_the_tail_only_ever_scales_down(self, replay):
        tail = events_in(replay, PHASE_E_START, REPLAY_END)

        assert {event.direction for event in tail} == {"down"}

    async def test_the_convergence_has_more_than_one_step(self, replay):
        # Non-vacuity for the two pairwise claims below. Both iterate over
        # CONSECUTIVE PAIRS of scale-downs, so a trajectory with a single
        # scale-down makes each of them an empty ``all()`` and passes them
        # without ever comparing anything. Every arm currently converges in
        # more than one step; if a later retune collapses one of them to a
        # single step, this fails here rather than quietly hollowing
        # out the two claims that follow.
        assert len(scale_downs(replay)) >= 2

    async def test_scale_downs_are_strictly_monotone(self, replay):
        replicas = [event.to_replicas for event in scale_downs(replay)]

        assert len(replicas) >= 2 and all(
            later < earlier for earlier, later in zip(replicas, replicas[1:])
        )

    async def test_scale_downs_are_cooldown_spaced(self, replay):
        moments = [event.t for event in scale_downs(replay)]
        gaps = [later - earlier for earlier, later in zip(moments, moments[1:])]

        assert gaps and all(gap >= DOWN_COOLDOWN for gap in gaps)

    async def test_the_fleet_never_drops_below_the_floor(self, replay):
        assert min(record.replicas for record in replay.ticks) >= MIN_REPLICAS

    async def test_churn_stays_bounded(self, replay):
        # A structural bound, not a fitted one: the fleet cannot grow past
        # max_replicas from where it started, and the process-start-anchored
        # cooldown admits at most one scale-down per cooldown of scenario
        # time. The measured incident put roughly a dozen replica changes into
        # its oscillation hour alone, so a flapping implementation blows past
        # this even when it somehow satisfies the direction-change count.
        initial_replicas = replay.ticks[0].replicas
        bound = (MAX_REPLICAS - initial_replicas) + int(REPLAY_END // DOWN_COOLDOWN)

        assert len(replay.scale_events) <= bound


@pytest.mark.parametrize(
    "replay", [CHANNEL_UNIT_ARM], ids=REPLAY_ARM_IDS[:1], indirect=True
)
class TestIncidentLoadShapeReplayUnderPressure:
    """
    The pressure-conditional half of the replay: the incident-closure claim.

    Asserted only where the burst actually creates capacity pressure. This
    stays gated to the channel-unit arm even after the chart's
    min_available_capacity retune (30 -> 800 stream units) landed: 600
    concurrent streams are sub-one-pod at ~720 per pod (600 < 720), so at the
    retuned 800 threshold the burst STILL never makes the stream-unit fleet
    tight -- and converging toward the replica floor under the baseline tail is
    CORRECT behavior there, not the incoherent collapse that the retune
    fixes. That collapse pathology needs sustained ABOVE-one-pod load, which the
    incident's sub-one-pod profile does not contain; the retuned-threshold
    re-derivation for this arm is pinned in
    TestStreamUnitReplayAtRetunedThreshold so the gating is justified by running
    assertions rather than silently left weakened. It is also asserted at the
    gated-boot arm rather than the late-visibility one:
    with pod visibility fitted at 25 s the up path outruns its own gate and
    overshoots the fleet past what the peak needs, which makes a later trim
    correct rather than a regression. That arm's outcome is pinned separately
    in TestLateVisibilityOvershootTrim.
    """

    async def test_no_scale_down_during_the_burst_and_the_oscillation(self, replay):
        burst = events_in(replay, PHASE_B_START, PHASE_E_START)

        assert [event for event in burst if event.direction == "down"] == []

    async def test_the_burst_reached_a_state_the_old_rule_would_have_acted_on(
        self, replay
    ):
        # The pairing that makes the claim above worth anything: the old rule
        # WOULD have given a pod back here, and neither the floor nor the
        # cooldown was standing in its way.
        assert unrefusable_ticks(replay, PHASE_C_START, PHASE_E_START)

    async def test_the_window_minimum_is_what_refused_the_scale_down(self, replay):
        # ... and this is the mechanism. On those same ticks the trailing
        # minimum sits below the deadband the instantaneous reading cleared,
        # because every window still contains a peak sample.
        refused = unrefusable_ticks(replay, PHASE_C_START, PHASE_E_START)

        assert all(
            record.windowed_available < MIN_CAPACITY + record.pod_capacity_reported
            for record in refused
        )

    async def test_the_burst_forced_the_fleet_to_grow(self, replay):
        assert scale_ups(replay)


@pytest.mark.parametrize(
    "replay", [STREAM_UNIT_ARM], ids=REPLAY_ARM_IDS[2:3], indirect=True
)
class TestStreamUnitReplayAtRetunedThreshold:
    """
    The stream-unit arm re-driven at the chart's retuned min_available_capacity.

    The service chart retuned the deployed
    ``channelPoolAutoscaling.minAvailableCapacity`` from 30 to 800 stream units,
    values-only -- the notification_common library default stays 30, so the
    ``replay`` fixture pins 800 on this arm explicitly. Re-driven at 800, the
    incident's ~600-stream burst is still sub-one-pod at 720 per pod
    (600 < 720): it never drives fleet-wide availability below the 800 threshold
    and forces no growth, which is exactly the condition
    ``TestIncidentLoadShapeReplayUnderPressure`` is gated away from this arm for.

    These are the running assertions behind that gating decision -- the
    re-derivation that ensures no capacity-conditional claim is left silently
    weakened. The convergence-above-floor picture the retune produces
    for a genuinely above-one-pod sustained load is NOT reachable from this
    sub-one-pod incident profile (8 baseline streams need a single pod, so the
    coherent level here IS the replica floor); that above-floor coherence is
    exercised by the deadband unit tests in ``tests/scaler/autoscaler/``, not by
    this replay. What this arm proves is the no-oscillation tuning half at the
    retuned threshold: re-driven at 800, the fleet still never oscillates.
    """

    async def test_the_retuned_threshold_is_live_on_this_arm(self, replay):
        # The per-arm override reached the live settings object the decision
        # reads, so this really is the 800-unit re-drive, not the 30 default.
        assert scaler_settings.scaler_min_available_capacity == STREAM_UNIT_MIN_CAPACITY

    async def test_the_burst_never_read_below_the_retuned_threshold(self, replay):
        # Non-vacuity for the gating: at 720 per pod the incident load genuinely
        # stayed at or above the retuned 800 threshold on every tick, which is
        # WHY the pressure-conditional claims stay channel-unit-only rather than
        # being re-gated onto this arm.
        assert not any(record.below_min_capacity for record in replay.ticks)

    async def test_the_burst_forced_no_growth(self, replay):
        # ... and the direct consequence: a sub-one-pod burst adds no pod even
        # at the retuned threshold.
        assert scale_ups(replay) == []

    async def test_the_fleet_converges_without_oscillating(self, replay):
        # The no-oscillation tuning half at the retuned threshold: the fleet
        # only ever gives pods back once the load is durably gone, never
        # interleaving a scale-up, so the direction never reverses.
        assert replay.direction_changes() == 0 and scale_downs(replay)

    async def test_the_convergence_target_is_the_sub_one_pod_floor(self, replay):
        # The coherent convergence target at the retuned threshold for this
        # sub-one-pod load: the baseline tail (8 streams) needs a single pod, so
        # the fleet trims its floor headroom back down to the replica floor.
        # This is correct convergence, not the pre-retune deadband-[30, 750]
        # collapse -- the two are indistinguishable ON THIS LOAD because the
        # load never justifies staying above the floor. Re-derived from the
        # retuned value rather than restated from the legacy before-picture.
        assert replay.ticks[-1].replicas == MIN_REPLICAS


@pytest.mark.parametrize(
    "replay", [CHANNEL_UNIT_LATE_ARM], ids=REPLAY_ARM_IDS[1:2], indirect=True
)
class TestLateVisibilityOvershootTrim:
    """
    What the fitted 25 s pod-visibility profile costs, measured.

    With the scale-up cooldown (10 s) well below the delay before a new pod
    appears in ``list_pods``, the up path fires several times before its own
    starting-pods gate can bind and the fleet lands one pod above what the
    burst needs. The landed scale-down logic then trims exactly that surplus,
    once, at the first cooldown boundary -- and the surviving fleet still
    holds the phase's own peak. That is convergence from an overshoot, not the
    flap the hardened scale-down logic closes, and these are the claims that
    separate the two. Recorded here as the gate-cost before-picture for later
    tuning.
    """

    async def test_no_scale_down_leaves_the_fleet_short_of_the_peak(self, replay):
        pod_capacity = replay.pod_capacity
        burst = events_in(replay, PHASE_B_START, PHASE_E_START)

        assert all(
            event.to_replicas * pod_capacity >= PEAK_STREAMS + MIN_CAPACITY
            for event in burst
            if event.direction == "down"
        )

    async def test_no_trough_ever_bought_a_scale_down(self, replay):
        # The distinguishing property. A trough-bought deletion is one decided
        # on a reading taken while the load was collapsed; every deletion here
        # is decided on a window minimum strictly below the instantaneous
        # reading, which means the window carried a peak sample into it.
        deciding = [
            record
            for event in events_in(replay, PHASE_B_START, PHASE_E_START)
            if event.direction == "down"
            for record in replay.ticks
            if record.t == event.t
        ]

        assert deciding and all(
            record.windowed_available < record.total_available for record in deciding
        )

    async def test_the_surplus_is_trimmed_no_faster_than_the_cooldown(self, replay):
        # At most one deletion per cooldown boundary inside the phase, which
        # is what makes this a trim and not a flap.
        burst = events_in(replay, PHASE_B_START, PHASE_E_START)
        boundaries = int((PHASE_E_START - PHASE_B_START) // DOWN_COOLDOWN) + 1

        assert len([e for e in burst if e.direction == "down"]) <= boundaries

    async def test_the_overshoot_is_what_made_the_trim_legitimate(self, replay):
        # Non-vacuity for the three claims above: the fleet really did grow
        # past what the peak needed, so there really was a surplus to trim.
        needed = -(-(PEAK_STREAMS + MIN_CAPACITY) // replay.pod_capacity)

        assert max(record.replicas for record in replay.ticks) > needed


# ---------------------------------------------------------------------------
# 3. Scale-up promptness: the good behaviour has to survive the damping.
# ---------------------------------------------------------------------------

# A fleet that comfortably holds the ramp's first step and is one step below
# what the peak needs -- the incident's own 5-replica starting point.
LATENCY_START_REPLICAS = 5

# What the ~600-checkout peak actually needs at channel-unit capacity, with
# the minimum buffer still intact: ceil((600 + 30) / 80) = 8, the incident's
# measured 5->8.
LATENCY_TARGET_REPLICAS = -(-(PEAK_STREAMS + MIN_CAPACITY) // CHANNEL_UNIT_POD_CAPACITY)
LATENCY_GROWTH_STEPS = LATENCY_TARGET_REPLICAS - LATENCY_START_REPLICAS

# The peak arrives a few cold polls in, so the run has a settled before-state.
LATENCY_PEAK_AT = 4 * COLD_POLL

# Deadlines, measured from the first tick that reads below the minimum.
#
# At the fitted 25 s visibility the incident's own cadence applies: one
# scale-up per scale-up cooldown, nothing gating them, so three steps cost
# three cooldowns plus the poll that carries the last one. The incident
# measured this real-world 5->8 at roughly 27 s with "0 starting" logged
# throughout, which is exactly this profile.
#
# At a realistic 2 s visibility the starting-pods gate binds instead, and
# every step after the first waits out a full pod boot -- the up-path cost of
# the now-symmetric gates, and an input to later tuning.
LATENCY_LATE_DEADLINE = LATENCY_GROWTH_STEPS * UP_COOLDOWN + HOT_POLL
LATENCY_GATED_DEADLINE = (
    (LATENCY_GROWTH_STEPS - 1) * POD_READY_AFTER_SECONDS + UP_COOLDOWN + 2 * HOT_POLL
)

LATENCY_ARMS = [
    (POD_VISIBLE_AFTER_SECONDS, LATENCY_LATE_DEADLINE),
    (GATED_BOOT_VISIBLE_AFTER, LATENCY_GATED_DEADLINE),
]
LATENCY_ARM_IDS = ["late-visibility", "gated-boot"]


@pytest_asyncio.fixture
async def latency_driver(request, scenario) -> ScenarioDriver:
    """Replay the ramp's tail: a settled fleet, then the ~600 peak."""
    visible_after = request.param
    driver = scenario(
        pod_capacity=CHANNEL_UNIT_POD_CAPACITY,
        load=[
            LoadPoint(0, RAMP_STREAMS[0]),
            LoadPoint(LATENCY_PEAK_AT, PEAK_STREAMS),
        ],
        initial_replicas=LATENCY_START_REPLICAS,
        visible_after=visible_after,
    )

    await driver.run_until(
        LATENCY_PEAK_AT + max(deadline for _, deadline in LATENCY_ARMS)
    )
    return driver


def first_below_min(driver: ScenarioDriver) -> TickRecord:
    """
    The first tick that read below the minimum available capacity.

    :param driver: The driver that ran the scenario
    :return: That tick
    """
    for record in driver.ticks:
        if record.below_min_capacity:
            return record
    raise AssertionError("No tick ever read below the minimum available capacity")


@pytest.mark.parametrize(
    "latency_driver, deadline",
    LATENCY_ARMS,
    ids=LATENCY_ARM_IDS,
    indirect=["latency_driver"],
)
class TestScaleUpLatencyUnderReplay:
    """
    The direct rebuttal to "the fix made us slower".

    Nothing added on the scale-down side may damp the up path: it reads the
    instantaneous capacity, and it reacts on the tick that reading first goes
    short.
    """

    async def test_the_first_scale_up_lands_on_the_first_short_tick(
        self, latency_driver, deadline
    ):
        assert latency_driver.scale_events[0].t == first_below_min(latency_driver).t

    async def test_the_first_scale_event_is_a_scale_up(self, latency_driver, deadline):
        assert latency_driver.scale_events[0].direction == "up"

    async def test_the_fleet_reaches_what_the_peak_needs_within_the_deadline(
        self, latency_driver, deadline
    ):
        grown = [
            record
            for record in latency_driver.ticks
            if record.replicas >= LATENCY_TARGET_REPLICAS
        ]

        assert grown and grown[0].t <= first_below_min(latency_driver).t + deadline

    async def test_no_scale_down_interleaves_the_growth(self, latency_driver, deadline):
        # A guard rather than a discriminator, and deliberately so: on a
        # horizon this short the process-start-anchored cooldown would forbid
        # a deletion by itself. It is here to catch a future change that makes
        # the up path hand a pod back mid-climb through some other route.
        assert scale_downs(latency_driver) == []
