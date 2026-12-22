# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from tests.scaler.scenario_harness import (
    ScaleEvent,
    ScenarioDriver,
    TickRecord,
    shipped_default,
)

# The harness's fixtures have to be visible to every module in this package
# for pytest to resolve them by name -- including the two ``scenario`` itself
# depends on, which pytest looks up from the requesting module (its namespace
# and the conftests above it), not in the module where ``scenario`` is defined.
# Importing them here, once, does that for the whole package.
from tests.scaler.scenario_harness import fake_clock  # noqa: F401
from tests.scaler.scenario_harness import scenario  # noqa: F401
from tests.scaler.scenario_harness import scenario_settings  # noqa: F401

# ---------------------------------------------------------------------------
# Settings-derived offsets the scenario modules share; the two only
# ``test_incident_replay.py`` reads are there. Never literals: two of these
# defaults have already been raised, and later tuning may change more.
# ``shipped_default`` reads the value DECLARED on ScalerSettings, which is
# exactly what the harness's ``scenario_settings`` fixture patches the live
# settings object to.
# ---------------------------------------------------------------------------
MIN_CAPACITY = shipped_default("scaler_min_available_capacity")
MIN_REPLICAS = shipped_default("scaler_min_replicas")
UP_COOLDOWN = shipped_default("scaler_scale_up_cooldown_seconds")
DOWN_COOLDOWN = shipped_default("scaler_scale_down_cooldown_seconds")
WINDOW = shipped_default("scaler_scale_down_window_seconds")
STABILIZATION = shipped_default("scaler_post_scale_up_stabilization_seconds")
COLD_POLL = shipped_default("scaler_poll_interval_cold_seconds")

# Every guard that can refuse a scale-down on a fleet above the floor is
# anchored at process start, so this is how long a freshly constructed scaler
# must run before any of them can permit one.
GUARD_HORIZON = max(DOWN_COOLDOWN, WINDOW, STABILIZATION)


# ---------------------------------------------------------------------------
# 1. The incident timeline, as data. The baseline and trough figures are here
# because other scenario modules replay them, and the cliff because the trough
# is its last step; the ramp, the peak and the phases are in
# ``test_incident_replay.py``. The provenance below covers all of them.
#
# Provenance. The ~8-checkout baseline, the 322->500->600 step in ~30 s, the
# 140->10 cliff in under 15 s and the directly-logged `Capacity: 600/480 used`
# peak are quoted from the incident record. The 11:12-12:12 EDT hour of 2<->4
# replica oscillation, the ~60 s peak / ~30 s trough cadence within it, and the
# healthy 5->8 scale-up in ~27 s logged with "0 starting" are from the later
# Grafana diagnosis of the incident; they are NOT in the incident record itself.
#
# All demand figures are FLEET-WIDE concurrent stream checkouts, never per-pod
# availability, so the one dataset replays unchanged at both per-pod
# capacities. All times are seconds since t0.
# ---------------------------------------------------------------------------

# Baseline concurrency -- incident record, "a baseline of ~8".
BASELINE_STREAMS = 8

# The cliff -- incident record, "140->10 in <15 s ... all 3 pods were still up;
# the scale-down came 15 s later -- load dropped on its own".
CLIFF_STREAMS = (140, 10)
TROUGH_STREAMS = CLIFF_STREAMS[-1]


# ---------------------------------------------------------------------------
# Replay arms. The arms themselves are built in ``test_incident_replay.py``;
# the values here are shared with the other scenario modules.
#
# The timeline is one shared dataset. What varies per arm is the per-pod
# capacity, the starting fleet and the pod-visibility profile -- none of which
# are part of the load shape.
#
# The starting fleet is parameterized alongside the capacity because the two
# runs legitimately produce different trajectories: at ~80 the incident's 600
# checkouts exceed a small fleet and force scale-ups, while post-packing at
# ~720 they are sub-one-pod and force nothing, so the ~720 arm needs floor
# headroom of its own for its convergence to be observable at all. 4 replicas
# at ~80 is the top of the incident's measured 2<->4 flapping band and sits
# above the new floor of 3.
#
# The visibility profile is parameterized because it decides whether the
# starting-pods gate can bind on the UP path, and that in turn decides the
# fleet the burst settles at. A pod's podIP lands within a poll or two of
# creation, so the gate normally has a real window; the harness's default of
# 25 s is fitted to the incident's "0 starting" log lines, and at that value
# the scale-up cooldown (10 s) fires up to three times before the first new
# pod is even visible. Both are replayed: the structural claims hold at both,
# and each arm's distinct outcome is asserted where it belongs.
# ---------------------------------------------------------------------------
GATED_BOOT_VISIBLE_AFTER = 2.0

# Per-arm scale-up threshold. Each replay arm carries its own
# ``scaler_min_available_capacity``, applied over the shipped default inside the
# ``replay`` fixture, so the retune is expressed entirely in this package.
#
# The service chart retuned the DEPLOYED threshold -- helm
# ``channelPoolAutoscaling.minAvailableCapacity`` -- from 30 to 800 stream
# units for the raised non-durable packing defaults (one pod's soft threshold
# = ``channel_pool_size 100 x channel_client_limit 8``). That decision was
# values-only: the notification_common library default
# (``scaler_settings.scaler_min_available_capacity``) is deliberately left at 30
# as a never-hit fallback, so ``shipped_default("scaler_min_available_capacity")``
# (== ``MIN_CAPACITY``) still reads 30 and the stream-unit arm must pin the
# retuned value explicitly. The channel-unit arms track the shipped default
# instead (``CHANNEL_UNIT_MIN_CAPACITY``, in ``test_incident_replay.py``).
STREAM_UNIT_MIN_CAPACITY = 800


def ticks_in(driver: ScenarioDriver, start: float, end: float) -> list[TickRecord]:
    """
    Every tick recorded in the half-open scenario-time interval.

    :param driver: The driver that ran the scenario
    :param start: Inclusive lower bound, in seconds since t0
    :param end: Exclusive upper bound, in seconds since t0
    :return: The matching ticks, oldest first
    """
    return [record for record in driver.ticks if start <= record.t < end]


def events_in(driver: ScenarioDriver, start: float, end: float) -> list[ScaleEvent]:
    """
    Every scale event recorded in the half-open scenario-time interval.

    :param driver: The driver that ran the scenario
    :param start: Inclusive lower bound, in seconds since t0
    :param end: Exclusive upper bound, in seconds since t0
    :return: The matching events, oldest first
    """
    return [event for event in driver.scale_events if start <= event.t < end]


def scale_downs(driver: ScenarioDriver) -> list[ScaleEvent]:
    """
    :param driver: The driver that ran the scenario
    :return: Every scale-down the scaler executed, oldest first
    """
    return [event for event in driver.scale_events if event.direction == "down"]


def scale_ups(driver: ScenarioDriver) -> list[ScaleEvent]:
    """
    :param driver: The driver that ran the scenario
    :return: Every scale-up the scaler executed, oldest first
    """
    return [event for event in driver.scale_events if event.direction == "up"]
