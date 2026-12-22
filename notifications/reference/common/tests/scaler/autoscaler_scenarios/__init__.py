# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Scenario-level tests: the 2026-08-11 incident load shape, replayed.

These are load-shape tests, not unit tests. They drive the real
``Autoscaler._scaling_iteration`` through the scenario harness against a
simulated fleet on a simulated clock, and assert STRUCTURAL properties of the
resulting trajectory -- did the fleet reverse direction mid-burst, did it hand
a pod back while it was still growing, did it converge once the load was
durably gone -- rather than a fixed replica sequence per capacity. The
fine-grained unit coverage of the individual gates lives in
``tests/scaler/autoscaler/`` and is not duplicated here.

**Non-vacuity is the whole game.** "No scale-down happened" is worthless
unless the scenario actually reached a state the legacy scale-down logic would
have acted on. Every no-scale-down claim here is paired with an assertion over
``TickRecord.unsmoothed_scale_down_eligible`` -- the legacy predicate,
``total_available >= min_capacity + pod_capacity`` -- and the headline replay
claim strengthens that pairing to ticks that were also above the replica floor
and past the process-start-anchored scale-down cooldown, so it cannot be
satisfied by ticks some OTHER gate would have refused anyway.

These tests run with the SHIPPED defaults (floor 3, scale-down cooldown 1800,
window 300, stabilization 600), pinned by the harness's ``scenario_settings``
fixture. The ``mock_settings`` fixture of ``tests/scaler/autoscaler/``
deliberately pins the OLD defaults and is deliberately not used here.
"""
